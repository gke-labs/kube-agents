/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"bytes"
	"context"
	"errors"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// The policy source the chart's copy is generated from, relative to this package.
var operatorRBACPolicyFile = filepath.Join("..", "..", "config", "admission", "operator-rbac-policy.yaml")

const (
	// The kustomize path's operator identity, the first username the policy selects.
	operatorRBACPolicyOperatorNS = "kubeagents-system"
	operatorRBACPolicyOperatorSA = "kubeagents-controller"
	operatorRBACPolicyAgentNS    = "acme-agents"
	operatorRBACPolicyAgent      = "acme"
	operatorRBACPolicyActivation = 30 * time.Second
)

// The operator RBAC policy, in a real API server: every RBAC object the
// operator renders for an agent is admitted when the operator's ServiceAccount
// writes it, updates it and deletes it, legacy kubeagents: objects included;
// a delete or rewrite of an RBAC object the operator does not manage, a
// binding to another role, a binding naming a User or a Group, and an object
// without the operator's label are refused. Another identity is unaffected.
func TestTheOperatorRBACPolicyHoldsTheOperatorToItsOwnObjects(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	applyAdmissionPolicyFile(ctx, t, admin, operatorRBACPolicyFile)

	agent := a2aTestAgent()
	agent.Namespace, agent.Name = operatorRBACPolicyAgentNS, operatorRBACPolicyAgent
	for _, ns := range []string{operatorRBACPolicyOperatorNS, agent.Namespace, profileNamespaceName(agent)} {
		mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	}
	mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: operatorRBACPolicyOperatorSA, Namespace: operatorRBACPolicyOperatorNS}})
	// A stored agent of the same name, for the UID the owner references the
	// operator sets carry; the builders read the test agent's spec.
	stored := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name, Namespace: agent.Namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, admin, stored)
	agent.UID = stored.UID
	// Every permission, so the escalation check never decides an outcome
	// here: what is admitted or refused below is the policy's doing.
	mustCreate(ctx, t, admin, &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "test-operator-cluster-admin"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "cluster-admin"},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: operatorRBACPolicyOperatorSA, Namespace: operatorRBACPolicyOperatorNS}},
	})
	// RBAC objects someone else wrote.
	foreignRole := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "customer-reader"}}
	foreignBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "customer-reader"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "customer-reader"},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.GroupKind, APIGroup: rbacv1.GroupName, Name: "customer-team"}},
	}
	foreignRoleBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "customer-view", Namespace: agent.Namespace},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "view"},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.UserKind, APIGroup: rbacv1.GroupName, Name: "someone@example.com"}},
	}
	for _, obj := range []client.Object{foreignRole, foreignBinding, foreignRoleBinding} {
		mustCreate(ctx, t, admin, obj)
	}
	operator := impersonatedClientWith(t, cfg, scheme, operatorRBACPolicyOperatorNS, operatorRBACPolicyOperatorSA)

	// The policy is stored before it is enforced; wait until the operator's
	// delete of a throwaway foreign ClusterRole is refused, re-creating it
	// while the delete still goes through.
	deadline := time.Now().Add(operatorRBACPolicyActivation)
	for {
		probe := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "activation-probe"}}
		if err := admin.Create(ctx, probe.DeepCopy()); err != nil && !apierrors.IsAlreadyExists(err) {
			t.Fatal(err)
		}
		err := operator.Delete(ctx, probe)
		if refusedByThePolicy(err) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last delete: %v)", operatorRBACPolicyActivation, err)
		}
		time.Sleep(time.Second)
	}

	r := &PlatformAgentReconciler{Client: operator, Scheme: scheme}
	// Legacy objects the reconcile sweep removes: kubeagents: names, written
	// before the operator stamped its managed-by label.
	legacyLabels := map[string]string{labelInstance: instanceLabel(agent.Namespace, agent.Name), labelPartOf: partOfKubeAgents}
	legacyName := "kubeagents:explorer:" + agent.Namespace + ":" + agent.Name
	legacyRole := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: legacyName, Labels: legacyLabels}}
	legacyBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: legacyName, Labels: legacyLabels},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: legacyName},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
	}
	mustCreate(ctx, t, admin, legacyRole)
	mustCreate(ctx, t, admin, legacyBinding)
	// A legacy kubeagents- binding with the agent's labels and no managed-by
	// label, which the sweep removes on every reconcile and in the finalizer:
	// its delete must pass, or an upgraded install's reconcile fails on it.
	legacyHyphenBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-legacy-" + agent.Name, Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name": agent.Name, "kubeagents.x-k8s.io/agent-namespace": agent.Namespace,
		}},
		RoleRef:  rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: legacyName},
		Subjects: []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
	}
	mustCreate(ctx, t, admin, legacyHyphenBinding)

	// Every RBAC object the operator renders for an agent, through the code
	// that writes it where that code takes nothing but the agent, and through
	// its builder and applyManaged otherwise.
	for name, reconcile := range map[string]func(context.Context, *agentv1alpha1.PlatformAgent) error{
		"reconcileRBAC (minimal, local and leader; the legacy sweep)": r.reconcileRBAC,
		"reconcileCredentialBrokerTokenReviewRBAC":                    r.reconcileCredentialBrokerTokenReviewRBAC,
		"reconcileCredentialBrokerPodReadRBAC":                        r.reconcileCredentialBrokerPodReadRBAC,
	} {
		for pass := 1; pass <= 2; pass++ {
			if err := reconcile(ctx, agent); err != nil {
				t.Errorf("%s, pass %d: %v", name, pass, err)
			}
		}
	}
	for _, obj := range []client.Object{legacyRole, legacyBinding, legacyHyphenBinding} {
		if err := admin.Get(ctx, client.ObjectKeyFromObject(obj), obj.DeepCopyObject().(client.Object)); !apierrors.IsNotFound(err) {
			t.Errorf("the reconcile sweep left the legacy %T %s: %v", obj, obj.GetName(), err)
		}
	}
	profileNS := profileNamespaceName(agent)
	// The same agent with the schedule writer on, so its gateway Role
	// carries create, update and delete on AgentSchedules.
	writer := scheduleWriterOnAgent(t, agent)
	rendered := []client.Object{
		buildA2ACalloutClusterRoleBinding(agent),
		buildA2ACalloutRole(agent, 1),
		buildA2ACalloutRoleBinding(agent),
		buildA2AGatewayRole(agent),
		// The same Role with the schedule writer's rules, as it renders
		// with run claims on while the creator policy's uid is known.
		withA2AGatewayScheduleCreate(writer, buildA2AGatewayRole(writer), "creator-policy-uid"),
		buildA2AGatewayRoleBinding(agent),
		buildA2ADispatcherConfigRole(agent),
		buildA2ADispatcherConfigRoleBinding(agent),
		buildA2ADispatcherPodsRole(agent),
		buildA2ADispatcherPodsRoleBinding(agent),
		buildA2ADispatcherJobsRole(agent),
		buildA2ADispatcherJobsRoleBinding(agent),
		buildScopePublisherRole(agent),
		buildScopePublisherRoleBinding(agent),
		buildKubeProxyPodReadRole(agent),
		buildKubeProxyPodReadRoleBinding(agent),
		buildKubeProxyProfilePodReadRole(agent),
		buildKubeProxyProfilePodReadRoleBinding(agent),
		buildCredentialBrokerPodReadRole(agent, profileNS),
		buildCredentialBrokerPodReadRoleBinding(agent, profileNS),
	}
	for _, obj := range rendered {
		for pass := 1; pass <= 2; pass++ {
			if err := r.applyManaged(ctx, agent, obj.DeepCopyObject().(client.Object)); err != nil {
				t.Errorf("apply %T %s/%s, pass %d: refused, want admitted: %v", obj, obj.GetNamespace(), obj.GetName(), pass, err)
			}
		}
	}

	// An agent whose namespace and name join past a label value's 63
	// characters: instanceLabel truncates its instance label, and its
	// ClusterRoles are still its own.
	// Joined lengths of 63 (kept whole), 64 (one past the limit) and well past.
	for _, joined := range []int{63, 64, 0} {
		long := agent.DeepCopy()
		long.Name = "an-agent-whose-name-runs-well-past-the-label-value-limit"
		if joined > 0 {
			long.Name = strings.Repeat("b", joined-len(long.Namespace)-1)
		}
		full := long.Namespace + "-" + long.Name
		if got := instanceLabel(long.Namespace, long.Name); (len(full) > 63) == (got == full) {
			t.Fatalf("agent %q: instance label %q; want it cut only past 63 characters", long.Name, got)
		}
		for _, obj := range []client.Object{buildMinimalPlatformRole(long), buildCredentialBrokerTokenReviewRole(long)} {
			if err := r.applyManaged(ctx, long, obj); err != nil {
				t.Errorf("apply %T %s for a long agent name: refused, want admitted: %v", obj, obj.GetName(), err)
			}
			if err := operator.Delete(ctx, obj); err != nil {
				t.Errorf("delete %T %s for a long agent name: %v", obj, obj.GetName(), err)
			}
		}
	}

	// A label someone else adds to an operator ClusterRole stays through the
	// operator's next reconcile (server-side apply keeps it), and a label new
	// to the object is still refused, named in the message.
	{
		role := &rbacv1.ClusterRole{}
		key := client.ObjectKey{Name: "kubeagents:minimal:" + agent.Namespace + ":" + agent.Name}
		if err := admin.Get(ctx, key, role); err != nil {
			t.Fatal(err)
		}
		role.Labels["cost-center"] = "team-a"
		if err := admin.Update(ctx, role); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileRBAC(ctx, agent); err != nil {
			t.Errorf("reconcileRBAC with another manager's label on the minimal ClusterRole: %v", err)
		}
		if err := admin.Get(ctx, key, role); err != nil {
			t.Fatal(err)
		}
		role.Labels["rbac.authorization.k8s.io/aggregate-to-view"] = "true"
		err := operator.Update(ctx, role)
		if !refusedByThePolicy(err) || !strings.Contains(err.Error(), "rbac.authorization.k8s.io/aggregate-to-view") || strings.Contains(err.Error(), "cost-center") {
			t.Errorf("a new aggregation label on an update: %v, want refused naming that label alone", err)
		}
		// An aggregate-to- label someone else added isn't kept: the
		// operator's next write to that role is refused.
		if err := admin.Get(ctx, key, role); err != nil {
			t.Fatal(err)
		}
		role.Labels["rbac.authorization.k8s.io/aggregate-to-edit"] = "true"
		if err := admin.Update(ctx, role); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileRBAC(ctx, agent); !refusedByThePolicy(err) {
			t.Errorf("reconcileRBAC with another manager's aggregate-to-edit label: %v, want refused", err)
		}
		// Restore: the label removed again.
		if err := admin.Get(ctx, key, role); err != nil {
			t.Fatal(err)
		}
		delete(role.Labels, "rbac.authorization.k8s.io/aggregate-to-edit")
		if err := admin.Update(ctx, role); err != nil {
			t.Fatal(err)
		}
	}

	// What the operator does not manage, refused.
	labelled := func(obj client.Object) client.Object {
		withCommonLabels(obj, agent)
		return obj
	}
	takeOver := foreignRole.DeepCopy()
	if err := admin.Get(ctx, client.ObjectKeyFromObject(takeOver), takeOver); err != nil {
		t.Fatal(err)
	}
	withCommonLabels(takeOver, agent)
	for name, write := range map[string]func() error{
		"deleting a foreign ClusterRole":        func() error { return operator.Delete(ctx, foreignRole.DeepCopy()) },
		"deleting a foreign ClusterRoleBinding": func() error { return operator.Delete(ctx, foreignBinding.DeepCopy()) },
		"deleting a foreign RoleBinding":        func() error { return operator.Delete(ctx, foreignRoleBinding.DeepCopy()) },
		"labelling a foreign ClusterRole as its own": func() error {
			return operator.Update(ctx, takeOver)
		},
		"a ClusterRole without its label": func() error {
			return operator.Create(ctx, &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:unlabelled:" + agent.Namespace + ":" + agent.Name}})
		},
		"a ClusterRoleBinding to cluster-admin": func() error {
			return operator.Create(ctx, labelled(&rbacv1.ClusterRoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:minimal:" + agent.Namespace + ":other"},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "cluster-admin"},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
			}))
		},
		"a RoleBinding to another agent's role": func() error {
			return operator.Create(ctx, labelled(&rbacv1.RoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-borrowed", Namespace: agent.Namespace},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: a2aGatewayName(agent)},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
			}))
		},
		"a RoleBinding named after the view ClusterRole, to it": func() error {
			return operator.Create(ctx, labelled(&rbacv1.RoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: "view", Namespace: agent.Namespace},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "view"},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
			}))
		},
		"a ClusterRoleBinding named after the view ClusterRole, to it": func() error {
			return operator.Create(ctx, labelled(&rbacv1.ClusterRoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: "view"},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "view"},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
			}))
		},
		"a ClusterRole carrying another app.kubernetes.io label": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"app.kubernetes.io/component": "aggregate-me"}
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole carrying a custom aggregation label": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"example.com/aggregate-to-ops": "true"}
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole aggregated into view": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"rbac.authorization.k8s.io/aggregate-to-view": "true"}
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole that aggregates others": func() error {
			role := buildMinimalPlatformRole(agent)
			role.Name = "kubeagents:aggregating:" + agent.Namespace + ":" + agent.Name
			role.AggregationRule = &rbacv1.AggregationRule{ClusterRoleSelectors: []metav1.LabelSelector{{MatchLabels: map[string]string{"rbac.authorization.k8s.io/aggregate-to-admin": "true"}}}}
			return r.applyManaged(ctx, agent, role)
		},
		// A foreign Role whose own binding has another name, as the chart's
		// operator Role does: a labelled RoleBinding of the Role's name would
		// pass check 3, so the name check refuses it.
		"a RoleBinding to a foreign Role that shares its name": func() error {
			foreign := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: "release-operator-namespaced-role", Namespace: agent.Namespace}}
			if err := admin.Create(ctx, foreign); err != nil && !apierrors.IsAlreadyExists(err) {
				return err
			}
			return operator.Create(ctx, labelled(&rbacv1.RoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: foreign.Name, Namespace: agent.Namespace},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: foreign.Name},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: agent.Name, Namespace: agent.Namespace}},
			}))
		},
		"a labelled ClusterRole under a name the operator does not render": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Name = "customer-reader-next"
			return r.applyManaged(ctx, agent, role)
		},
		"a system:auth-delegator ClusterRoleBinding under a name the operator does not render": func() error {
			b := buildA2ACalloutClusterRoleBinding(agent)
			b.Name = "customer-tokenreview"
			return r.applyManaged(ctx, agent, b)
		},
		"a ClusterRole whose app.kubernetes.io/name is another app's": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"app.kubernetes.io/name": "other-app"}
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole carrying a kubeagents.x-k8s.io label": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"kubeagents.x-k8s.io/aggregate": "true"}
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole whose instance label is not its own name's": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"app.kubernetes.io/instance": "someone-else"}
			return r.applyManaged(ctx, agent, role)
		},
		// A prefix of the name's own value is another agent's label: agent
		// "<ns>/<name>x" carrying "<ns>-<name>" would pass for agent <name>.
		// Check 6 alone: four colon parts, so the instance label matches the
		// name, but not a kubeagents: name.
		// The legacy kubeagents- delete reaches the sweep's bindings only: not
		// a kustomize install's kubeagents-manager-role, and not a binding
		// without the agent's labels.
		"deleting a kubeagents- ClusterRole that isn't the operator's": func() error {
			cr := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-manager-role"}}
			if err := admin.Create(ctx, cr); err != nil && !apierrors.IsAlreadyExists(err) {
				return err
			}
			return operator.Delete(ctx, cr)
		},
		"deleting a kubeagents- binding without the agent's labels": func() error {
			b := &rbacv1.ClusterRoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-manager-rolebinding"},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "kubeagents-manager-role"},
				Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: "kubeagents-controller", Namespace: "kubeagents-system"}},
			}
			if err := admin.Create(ctx, b); err != nil && !apierrors.IsAlreadyExists(err) {
				return err
			}
			return operator.Delete(ctx, b)
		},
		"a labelled ClusterRole under a four-part name that isn't kubeagents:": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Name = "customer:tokenreview:" + agent.Namespace + ":" + agent.Name
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole whose part-of label is another app's": func() error {
			role := buildCredentialBrokerTokenReviewRole(agent)
			role.Labels = map[string]string{"app.kubernetes.io/part-of": "other-app"}
			return r.applyManaged(ctx, agent, role)
		},
		"a labelled Role under a name the operator does not render": func() error {
			role := buildA2AGatewayRole(agent)
			role.Name = "customer-role"
			return r.applyManaged(ctx, agent, role)
		},
		"a ClusterRole whose instance label is a shorter agent's": func() error {
			other := agent.DeepCopy()
			other.Name = agent.Name + "x"
			// The longer agent's ClusterRole with this agent's labels, its
			// instance among them.
			return operator.Create(ctx, labelled(buildCredentialBrokerTokenReviewRole(other)))
		},
		"a binding naming a Group": func() error {
			b := buildA2AGatewayRoleBinding(agent)
			b.Name = b.RoleRef.Name
			b.Subjects = []rbacv1.Subject{{Kind: rbacv1.GroupKind, APIGroup: rbacv1.GroupName, Name: "system:authenticated"}}
			return r.applyManaged(ctx, agent, b)
		},
	} {
		if err := write(); !refusedByThePolicy(err) {
			t.Errorf("%s: %v, want refused by kube-agents-operator-rbac", name, err)
		}
	}

	// Every object it rendered, deleted by the operator: the finalizer's sweep
	// for the cluster-scoped ones and the agent namespace's, and the
	// profile namespace's by name. A legacy kubeagents- binding made after the
	// last reconcile is the finalizer's to remove.
	legacyHyphenBinding.ResourceVersion, legacyHyphenBinding.UID, legacyHyphenBinding.CreationTimestamp = "", "", metav1.Time{}
	legacyHyphenBinding.ManagedFields = nil
	mustCreate(ctx, t, admin, legacyHyphenBinding)
	if err := r.cleanupAgentRBAC(ctx, agent, true); err != nil {
		t.Errorf("cleanupAgentRBAC(deleteAll): %v", err)
	}
	if err := admin.Get(ctx, client.ObjectKeyFromObject(legacyHyphenBinding), &rbacv1.ClusterRoleBinding{}); !apierrors.IsNotFound(err) {
		t.Errorf("the finalizer's sweep left the legacy kubeagents- binding: %v", err)
	}
	for _, obj := range rendered {
		if err := client.IgnoreNotFound(operator.Delete(ctx, obj.DeepCopyObject().(client.Object))); err != nil {
			t.Errorf("delete %T %s/%s: refused, want admitted: %v", obj, obj.GetNamespace(), obj.GetName(), err)
		}
	}

	// Another identity is not the policy's concern.
	for _, obj := range []client.Object{foreignRole, foreignBinding, foreignRoleBinding} {
		if err := admin.Delete(ctx, obj.DeepCopyObject().(client.Object)); err != nil {
			t.Errorf("an administrator's delete of %T %s: %v", obj, obj.GetName(), err)
		}
	}
}

// refusedByThePolicy reports whether err is this policy's refusal: the API
// server names the policy in the message, which an RBAC Forbidden does not.
func refusedByThePolicy(err error) bool {
	return (apierrors.IsForbidden(err) || apierrors.IsInvalid(err)) && strings.Contains(err.Error(), "kube-agents-operator-rbac")
}

// The operator's own RBAC cannot write admission policies, so it cannot edit
// or remove the policy that constrains it.
func TestTheOperatorCannotWriteAdmissionPolicies(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "config", "rbac", "role.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	decoder := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), len(raw))
	for {
		// The file holds a ClusterRole and a Role; both carry .rules, read alike.
		var role rbacv1.ClusterRole
		if err := decoder.Decode(&role); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		for _, rule := range role.Rules {
			for _, group := range rule.APIGroups {
				if group != "admissionregistration.k8s.io" && group != "*" {
					continue
				}
				for _, verb := range rule.Verbs {
					if verb != "get" && verb != "list" && verb != "watch" {
						t.Errorf("%s %s grants %q on %v in %s", role.Kind, role.Name, verb, rule.Resources, group)
					}
				}
			}
		}
	}
}

// The policy envtest lists, by hand, the builders it applies as the operator
// and the reconcilers it runs. Every function in this package that builds an
// RBAC object has to be one of them, so a new builder fails here until the
// envtest covers it (and the policy admits it).
func TestThePolicyEnvtestCoversEveryRBACBuilder(t *testing.T) {
	// Built and applied through the reconcilers the envtest runs.
	throughReconcile := map[string]string{
		"buildMinimalPlatformRole":             "reconcileRBAC, through buildMinimalPlatformRoleWithSecrets",
		"buildMinimalPlatformRoleWithSecrets":  "reconcileRBAC",
		"buildClusterRoleBinding":              "reconcileRBAC and reconcileCredentialBrokerTokenReviewRBAC",
		"buildPlatformLocalRole":               "reconcileRBAC",
		"buildRoleBinding":                     "reconcileRBAC",
		"buildPlatformLeaderRole":              "reconcileRBAC",
		"buildLeaderRoleBinding":               "reconcileRBAC",
		"buildCredentialBrokerTokenReviewRole": "reconcileCredentialBrokerTokenReviewRBAC",
	}
	// Built only to be written into a ConfigMap as YAML, never applied by the
	// operator: the customer's provisioning applies it on a target cluster.
	neverApplied := map[string]string{
		"tierClusterRole": "serialized into <agent>-tier-rbac by buildTierRBACConfigMap",
	}
	src, err := os.ReadFile("operator_rbac_policy_envtest_test.go")
	if err != nil {
		t.Fatal(err)
	}
	start := bytes.Index(src, []byte("rendered := []client.Object{"))
	if start < 0 {
		t.Fatal("the envtest's rendered list is gone; update this test with it")
	}
	end := bytes.Index(src[start:], []byte("\n\t}\n"))
	listed := string(src[start : start+end])

	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	found := 0
	for _, f := range files {
		if strings.HasSuffix(f, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, f, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, d := range file.Decls {
			fn, ok := d.(*ast.FuncDecl)
			if !ok || fn.Recv != nil || fn.Type.Results == nil || len(fn.Type.Results.List) != 1 {
				continue
			}
			star, ok := fn.Type.Results.List[0].Type.(*ast.StarExpr)
			if !ok {
				continue
			}
			sel, ok := star.X.(*ast.SelectorExpr)
			if !ok {
				continue
			}
			if pkg, ok := sel.X.(*ast.Ident); !ok || pkg.Name != "rbacv1" {
				continue
			}
			found++
			name := fn.Name.Name
			if _, ok := throughReconcile[name]; ok {
				continue
			}
			if _, ok := neverApplied[name]; ok {
				continue
			}
			if !strings.Contains(listed, "\t\t"+name+"(") {
				t.Errorf("%s (%s) builds a %s the policy envtest doesn't apply as the operator: add it to the envtest's rendered list, or to throughReconcile here if a reconciler the envtest runs applies it", name, f, sel.Sel.Name)
			}
		}
	}
	if found < len(throughReconcile) {
		t.Fatalf("found %d RBAC builders, fewer than the %d listed as reconciled; the scan is broken", found, len(throughReconcile))
	}
}

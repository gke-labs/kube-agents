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
	"context"
	"reflect"
	"testing"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// What the callout's worker key check needs from the operator. The a2a module
// has the same strings (a2a/authcallout/calloutpeers.go, a2a/cmd/authcallout),
// and the two modules cannot import each other, so each side pins them.

// The callout's pod template carries the worker key label with its value, so
// each replica can see that every callout pod runs the check. The
// Deployment's selector, which is immutable, does not carry it, and neither
// does anything else that selects the callout's pods.
func TestTheCalloutPodTemplateCarriesTheWorkerKeyLabelAndTheSelectorDoesNot(t *testing.T) {
	agent := a2aTestAgent()
	dep := buildA2ACalloutDeployment(agent, "", 1)

	const label, value = "kubeagents.x-k8s.io/a2a-callout-worker-key", "v1"
	if got, ok := dep.Spec.Template.Labels[label]; !ok || got != value {
		t.Errorf("the callout's pod template has %s=%q (set: %v), want %q", label, got, ok, value)
	}
	wantSelector := map[string]string{"app": "test-agent-a2a-callout"}
	if !reflect.DeepEqual(dep.Spec.Selector.MatchLabels, wantSelector) || len(dep.Spec.Selector.MatchExpressions) != 0 {
		t.Errorf("the callout Deployment's selector is %+v, want %v unchanged: a selector is immutable", dep.Spec.Selector, wantSelector)
	}
	for name, selector := range map[string]map[string]string{
		"the Service's selector": buildA2ACalloutService(agent).Spec.Selector,
		"the budget's selector":  buildA2ACalloutPDB(agent).Spec.Selector.MatchLabels,
		"the spread's selector":  dep.Spec.Template.Spec.TopologySpreadConstraints[0].LabelSelector.MatchLabels,
	} {
		if _, ok := selector[label]; ok {
			t.Errorf("%s carries %s; the label is on the pod template alone", name, label)
		}
	}
}

// The callout container gets its own pod name from the downward API and the
// label selector of the callout's pods, which is the Deployment's selector
// as text. The callout refuses to start without either.
func TestTheCalloutContainerGetsItsPodNameAndItsPeerSelector(t *testing.T) {
	agent := a2aTestAgent()
	dep := buildA2ACalloutDeployment(agent, "", 1)
	if len(dep.Spec.Template.Spec.Containers) != 1 || dep.Spec.Template.Spec.Containers[0].Name != "callout" {
		t.Fatalf("the callout pod's containers are %+v, want the one container named callout, which a replica reads the image of", dep.Spec.Template.Spec.Containers)
	}
	env := map[string]corev1.EnvVar{}
	for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
		if _, twice := env[e.Name]; twice {
			t.Errorf("%s is set twice on the callout container", e.Name)
		}
		env[e.Name] = e
	}

	podName, ok := env["POD_NAME"]
	switch {
	case !ok:
		t.Error("the callout container has no POD_NAME")
	case podName.Value != "" || podName.ValueFrom == nil || podName.ValueFrom.FieldRef == nil || podName.ValueFrom.FieldRef.FieldPath != "metadata.name":
		t.Errorf("POD_NAME is %+v, want the downward API's metadata.name", podName)
	}

	selector, ok := env["A2A_CALLOUT_PEER_SELECTOR"]
	if !ok {
		t.Fatal("the callout container has no A2A_CALLOUT_PEER_SELECTOR")
	}
	if want := "app=test-agent-a2a-callout"; selector.Value != want || selector.ValueFrom != nil {
		t.Errorf("A2A_CALLOUT_PEER_SELECTOR is %+v, want the value %q", selector, want)
	}
	// And that text is the Deployment's selector, read off the Deployment.
	if want := metav1.FormatLabelSelector(dep.Spec.Selector); selector.Value != want {
		t.Errorf("A2A_CALLOUT_PEER_SELECTOR = %q, and the Deployment selects %q; a replica would list other pods than its own Deployment's", selector.Value, want)
	}
}

// The callout's Role in its own namespace reads the identity map as before,
// and lists pods: the list of the callout's own pods. It gets no other verb
// on pods and no other new rule.
func TestTheCalloutRoleListsPodsInItsOwnNamespaceAndNothingMore(t *testing.T) {
	agent := a2aTestAgent()
	role := buildA2ACalloutRole(agent, 1)
	if role.Namespace != agent.Namespace || role.Name != "test-agent-a2a-callout" {
		t.Errorf("the Role is %s/%s, want test-agent-a2a-callout in the agent's namespace", role.Namespace, role.Name)
	}
	want := []rbacv1.PolicyRule{
		{APIGroups: []string{""}, Resources: []string{"configmaps"}, ResourceNames: a2aAuthMapShardNames(agent, 1), Verbs: []string{"get", "list", "watch"}},
		{APIGroups: []string{""}, Resources: []string{"pods"}, Verbs: []string{"list"}},
	}
	if !reflect.DeepEqual(role.Rules, want) {
		t.Errorf("the callout's Role grants %+v, want %+v", role.Rules, want)
	}
}

// The callout's Role in the profile namespace: get on pods, and get, create
// and update on leases, under the callout's name, bound to the callout's
// ServiceAccount in the agent's namespace and to nothing else.
func TestTheCalloutWorkerKeyRoleReadsPodsAndWritesLeasesInTheProfileNamespace(t *testing.T) {
	agent := a2aTestAgent()
	const name, profileNamespace = "test-agent-a2a-callout", "test-ns-profiles"

	role := buildA2ACalloutWorkerKeyRole(agent)
	want := []rbacv1.PolicyRule{
		{APIGroups: []string{""}, Resources: []string{"pods"}, Verbs: []string{"get"}},
		{APIGroups: []string{"coordination.k8s.io"}, Resources: []string{"leases"}, Verbs: []string{"get", "create", "update"}},
	}
	if !reflect.DeepEqual(role.Rules, want) {
		t.Errorf("the worker key Role grants %+v, want %+v", role.Rules, want)
	}
	if role.Kind != "Role" || role.Name != name || role.Namespace != profileNamespace {
		t.Errorf("rendered as %s %s/%s, want Role %s/%s", role.Kind, role.Namespace, role.Name, profileNamespace, name)
	}

	binding := buildA2ACalloutWorkerKeyRoleBinding(agent)
	if binding.Kind != "RoleBinding" || binding.Name != name || binding.Namespace != profileNamespace {
		t.Errorf("rendered as %s %s/%s, want RoleBinding %s/%s", binding.Kind, binding.Namespace, binding.Name, profileNamespace, name)
	}
	// To the Role of its own name: the operator's RBAC admission policy
	// admits no other reference.
	if want := (rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: name}); binding.RoleRef != want {
		t.Errorf("the binding refers to %+v, want %+v", binding.RoleRef, want)
	}
	wantSubjects := []rbacv1.Subject{{Kind: "ServiceAccount", Name: name, Namespace: "test-ns"}}
	if !reflect.DeepEqual(binding.Subjects, wantSubjects) {
		t.Errorf("the binding's subjects are %+v, want only the callout's ServiceAccount %+v", binding.Subjects, wantSubjects)
	}
	if sa := buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec.ServiceAccountName; sa != name {
		t.Errorf("the callout runs as %q, and the binding names %q", sa, name)
	}
	// No owner reference, which can't cross namespaces: the agent's labels
	// are the mark the delete reads.
	for _, obj := range []client.Object{role, binding} {
		if len(obj.GetOwnerReferences()) != 0 {
			t.Errorf("the profile namespace's %T has an owner reference", obj)
		}
		if !agentLabelsMarkComponent(obj, agent, "callout") {
			t.Errorf("the profile namespace's %T lacks the agent's callout labels: %v", obj, obj.GetLabels())
		}
	}
}

// The pair is applied in the profile namespace only once that namespace is
// ready, marked by the agent's labels and with no owner reference.
func TestTheCalloutWorkerKeyRBACRendersOnceTheProfileNamespaceIsReady(t *testing.T) {
	ctx := context.Background()
	for _, ready := range []bool{false, true} {
		scheme := setupScheme()
		agent := a2aTestAgent()
		agent.UID = "agent-uid"
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent)).
			WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileA2ACalloutWorkerKeyRBAC(ctx, agent, ready); err != nil {
			t.Fatal(err)
		}
		key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aCalloutName(agent)}
		for _, obj := range []client.Object{&rbacv1.Role{}, &rbacv1.RoleBinding{}} {
			err := cl.Get(ctx, key, obj)
			switch {
			case ready && err != nil:
				t.Errorf("the profile namespace's %T is missing once the namespace is ready: %v", obj, err)
			case ready && !agentLabelsMarkComponent(obj, agent, "callout"):
				t.Errorf("the profile namespace's %T lacks the agent's labels: %v", obj, obj.GetLabels())
			case ready && len(obj.GetOwnerReferences()) != 0:
				t.Errorf("the profile namespace's %T has an owner reference, which can't cross namespaces", obj)
			case !ready && !apierrors.IsNotFound(err):
				t.Errorf("the profile namespace's %T rendered before the namespace is ready: %v", obj, err)
			}
		}
	}
}

// A whole reconcile applies the pair where the chart's profile namespace
// exists, beside the callout's Role in the agent's namespace, and applies
// nothing in a namespace of that name without the chart's markers.
func TestReconcileAppliesTheCalloutWorkerKeyRBACInTheChartsProfileNamespace(t *testing.T) {
	for name, marked := range map[string]bool{"the chart's profile namespace": true, "a namespace without the chart's markers": false} {
		t.Run(name, func(t *testing.T) {
			scheme := setupScheme()
			agent := a2aTestAgent()
			namespace := chartProfileNamespace(agent)
			if !marked {
				namespace = &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: profileNamespaceName(agent)}}
			}
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(agent, namespace).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
			ctx := context.Background()
			for i := 0; i < 2; i++ {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("Reconcile %d: %v", i+1, err)
				}
			}
			if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aCalloutName(agent)}, &rbacv1.Role{}); err != nil {
				t.Fatalf("the callout's Role in the agent's namespace: %v", err)
			}
			key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aCalloutName(agent)}
			for _, obj := range []client.Object{&rbacv1.Role{}, &rbacv1.RoleBinding{}} {
				err := cl.Get(ctx, key, obj)
				switch {
				case marked && err != nil:
					t.Errorf("the reconcile left no worker key %T in the profile namespace: %v", obj, err)
				case !marked && !apierrors.IsNotFound(err):
					t.Errorf("the reconcile applied a worker key %T in a namespace that is not the chart's: %v", obj, err)
				}
			}
		})
	}
}

// Deleting the PlatformAgent removes the callout's worker key Role and
// binding in the profile namespace, which have no owner reference. A pair
// under that name without this agent's labels is someone else's, and stays.
func TestHandleDeletionRemovesTheCalloutsWorkerKeyRBAC(t *testing.T) {
	for _, own := range []bool{true, false} {
		scheme := setupScheme()
		agent := a2aTestAgent()
		agent.Finalizers = []string{platformAgentFinalizer}
		now := metav1.Now()
		agent.DeletionTimestamp = &now
		role, binding := buildA2ACalloutWorkerKeyRole(agent), buildA2ACalloutWorkerKeyRoleBinding(agent)
		if own {
			withCommonLabels(role, agent)
			withCommonLabels(binding, agent)
		} else {
			role.Labels = map[string]string{labelInstance: "foreign-agent"}
			binding.Labels = map[string]string{labelInstance: "foreign-agent"}
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).
			WithObjects(agent.DeepCopy(), role, binding).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		ctx := context.Background()
		current := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name}, current); err != nil {
			t.Fatal(err)
		}
		if _, err := r.handleDeletion(ctx, current); err != nil {
			t.Fatalf("handleDeletion (own=%v): %v", own, err)
		}
		key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aCalloutName(agent)}
		for _, obj := range []client.Object{&rbacv1.Role{}, &rbacv1.RoleBinding{}} {
			err := cl.Get(ctx, key, obj)
			switch {
			case own && !apierrors.IsNotFound(err):
				t.Errorf("this agent's callout worker key %T survived deletion: %v", obj, err)
			case !own && err != nil:
				t.Errorf("a foreign %T under the callout's name was deleted: %v", obj, err)
			}
		}
	}
}

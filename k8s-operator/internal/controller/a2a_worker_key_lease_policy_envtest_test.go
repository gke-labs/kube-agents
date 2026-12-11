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
	"fmt"
	"path/filepath"
	"strings"
	"testing"
	"time"

	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// The policy source the chart's copy is generated from, relative to this package.
var workerKeyLeasePolicyFile = filepath.Join("..", "..", "config", "admission", "a2a-worker-key-lease-policy.yaml")

const (
	// What every refusal of the policy says, on a create, an update or a delete.
	workerKeyLeasePolicyRefusal    = "only the A2A auth callout of this profile namespace's install"
	workerKeyLeasePolicyActivation = 30 * time.Second
	// A second install, whose callout is another release namespace's.
	workerKeyLeaseOtherNamespace = "other-ns"
	workerKeyLeaseOtherCallout   = "other-agent-a2a-callout"
)

// TestTheWorkerKeyLeasePolicyLeavesProfileLeasesToTheCallout runs the shipped
// policy in a real API server. Every requester here holds every verb on
// leases by RBAC, so the policy alone tells them apart: in a profile
// namespace the callout of that namespace's install creates, updates and
// deletes a Lease; the garbage collector and the namespace controller delete
// one and write none; and every other requester (the operator, another
// ServiceAccount, a person, the cluster's admin, a callout of another
// install) is refused all three. A Lease outside a profile namespace is not
// held.
func TestTheWorkerKeyLeasePolicyLeavesProfileLeasesToTheCallout(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := a2aTestAgent()
	ns, pns := agent.Namespace, profileNamespaceName(agent)
	otherNS, otherPNS := workerKeyLeaseOtherNamespace, workerKeyLeaseOtherNamespace+profileNamespaceSuffix
	// Profile namespaces labelled as the chart labels them: the binding
	// selects them by those labels.
	profileLabels := map[string]string{profileNamespaceComponentLabel: profileNamespaceComponent, labelPartOf: partOfKubeAgents}
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pns, Labels: profileLabels}})
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: otherNS}})
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: otherPNS, Labels: profileLabels}})

	// Every verb on leases, for every requester, in each namespace the test
	// writes in.
	subjects := []rbacv1.Subject{
		{Kind: rbacv1.ServiceAccountKind, Name: a2aCalloutName(agent), Namespace: ns},
		{Kind: rbacv1.ServiceAccountKind, Name: "kube-agents-operator-sa", Namespace: ns},
		{Kind: rbacv1.ServiceAccountKind, Name: "kubeagents-controller", Namespace: ns},
		{Kind: rbacv1.ServiceAccountKind, Name: a2aDispatcherName(agent), Namespace: ns},
		{Kind: rbacv1.ServiceAccountKind, Name: workerKeyLeaseOtherCallout, Namespace: otherNS},
		// A ServiceAccount of the callout's name in the profile namespace
		// itself.
		{Kind: rbacv1.ServiceAccountKind, Name: a2aCalloutName(agent), Namespace: pns},
		{Kind: rbacv1.ServiceAccountKind, Name: "generic-garbage-collector", Namespace: "kube-system"},
		{Kind: rbacv1.ServiceAccountKind, Name: "namespace-controller", Namespace: "kube-system"},
		{Kind: rbacv1.UserKind, APIGroup: rbacv1.GroupName, Name: "a-person"},
	}
	for _, namespace := range []string{ns, pns, otherPNS} {
		mustCreate(ctx, t, admin, &rbacv1.Role{
			ObjectMeta: metav1.ObjectMeta{Name: "leases", Namespace: namespace},
			Rules: []rbacv1.PolicyRule{{
				APIGroups: []string{coordinationv1.GroupName}, Resources: []string{"leases"},
				Verbs: []string{"get", "create", "update", "patch", "delete"},
			}},
		})
		mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
			ObjectMeta: metav1.ObjectMeta{Name: "leases", Namespace: namespace},
			RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "leases"},
			Subjects:   subjects,
		})
	}
	applyAdmissionPolicyFile(ctx, t, admin, workerKeyLeasePolicyFile)

	callout := impersonatedClientWith(t, cfg, scheme, ns, a2aCalloutName(agent))
	person := rest.CopyConfig(cfg)
	person.Impersonate = rest.ImpersonationConfig{UserName: "a-person", Groups: []string{"system:authenticated"}}
	personClient, err := client.New(person, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	// Everyone the policy refuses a write.
	others := map[string]client.Client{
		"the operator (chart)":                                            impersonatedClientWith(t, cfg, scheme, ns, "kube-agents-operator-sa"),
		"the operator (kustomize)":                                        impersonatedClientWith(t, cfg, scheme, ns, "kubeagents-controller"),
		"another ServiceAccount of the install":                           impersonatedClientWith(t, cfg, scheme, ns, a2aDispatcherName(agent)),
		"a callout of another install":                                    impersonatedClientWith(t, cfg, scheme, otherNS, workerKeyLeaseOtherCallout),
		"a ServiceAccount of the callout's name in the profile namespace": impersonatedClientWith(t, cfg, scheme, pns, a2aCalloutName(agent)),
		"a person":            personClient,
		"the cluster's admin": admin,
	}
	// The two controllers that remove a Lease and write none.
	controllers := map[string]client.Client{
		"the garbage collector":    impersonatedClientWith(t, cfg, scheme, "kube-system", "generic-garbage-collector"),
		"the namespace controller": impersonatedClientWith(t, cfg, scheme, "kube-system", "namespace-controller"),
	}

	lease := func(namespace, name string) *coordinationv1.Lease {
		return &coordinationv1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec:       coordinationv1.LeaseSpec{HolderIdentity: ptr.To("a-key")},
		}
	}
	refused := func(err error, what string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), workerKeyLeasePolicyRefusal) {
			t.Errorf("%s: %v, want the policy's refusal", what, err)
		}
	}
	allowed := func(err error, what string) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: %v", what, err)
		}
	}
	update := func(c client.Client, namespace, name, holder string) error {
		var l coordinationv1.Lease
		if err := admin.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &l); err != nil {
			t.Fatal(err)
		}
		l.Spec.HolderIdentity = ptr.To(holder)
		return c.Update(ctx, &l)
	}

	// The policy takes a moment to be enforced after it's stored. The callout
	// removes a probe Lease that was created in that time.
	deadline := time.Now().Add(workerKeyLeasePolicyActivation)
	for n := 0; ; n++ {
		probe := lease(pns, fmt.Sprintf("probe-%d", n))
		err := personClient.Create(ctx, probe)
		if err != nil && strings.Contains(err.Error(), workerKeyLeasePolicyRefusal) {
			break
		}
		if err == nil {
			_ = callout.Delete(ctx, probe)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", workerKeyLeasePolicyActivation, err)
		}
		time.Sleep(250 * time.Millisecond)
	}

	// The callout of this namespace's install: create, update, delete.
	allowed(callout.Create(ctx, lease(pns, "record")), "the callout creating a Lease in its profile namespace")
	allowed(update(callout, pns, "record", "the-callouts-update"), "the callout updating a Lease in its profile namespace")
	allowed(callout.Create(ctx, lease(pns, "record-to-delete")), "the callout creating a second Lease")
	allowed(callout.Delete(ctx, lease(pns, "record-to-delete")), "the callout deleting a Lease in its profile namespace")

	// Every other requester: no create, no update, no delete.
	for who, c := range others {
		refused(c.Create(ctx, lease(pns, "by-another")), who+" creating a Lease in the profile namespace")
		refused(update(c, pns, "record", "by-another"), who+" updating a Lease in the profile namespace")
		refused(c.Patch(ctx, lease(pns, "record"), client.RawPatch(types.MergePatchType,
			[]byte(`{"spec":{"holderIdentity":"by-another"}}`))), who+" patching a Lease in the profile namespace")
		refused(c.Delete(ctx, lease(pns, "record")), who+" deleting a Lease in the profile namespace")
	}

	// The two controllers: a delete, and neither a create nor an update.
	for who, c := range controllers {
		name := "for-" + strings.ReplaceAll(strings.TrimPrefix(who, "the "), " ", "-")
		refused(c.Create(ctx, lease(pns, name)), who+" creating a Lease in the profile namespace")
		refused(update(c, pns, "record", "by-another"), who+" updating a Lease in the profile namespace")
		allowed(callout.Create(ctx, lease(pns, name)), "the callout creating a Lease for "+who+" to delete")
		allowed(c.Delete(ctx, lease(pns, name)), who+" deleting a Lease in the profile namespace")
	}

	// The same expression for another install: its callout writes in its own
	// profile namespace, and this install's callout does not.
	otherCallout := others["a callout of another install"]
	allowed(otherCallout.Create(ctx, lease(otherPNS, "record")), "another install's callout creating a Lease in its own profile namespace")
	refused(callout.Create(ctx, lease(otherPNS, "by-another")), "this install's callout creating a Lease in another install's profile namespace")
	refused(callout.Delete(ctx, lease(otherPNS, "record")), "this install's callout deleting a Lease in another install's profile namespace")

	// The policy applies in a profile namespace only: the operator keeps its
	// Leases in the agent's namespace.
	operator := others["the operator (chart)"]
	allowed(operator.Create(ctx, lease(ns, "election")), "the operator creating a Lease in the agent's namespace")
	allowed(update(operator, ns, "election", "the-operator"), "the operator updating a Lease in the agent's namespace")
	allowed(operator.Delete(ctx, lease(ns, "election")), "the operator deleting a Lease in the agent's namespace")

	// The record is still the callout's.
	var record coordinationv1.Lease
	if err := admin.Get(ctx, client.ObjectKey{Namespace: pns, Name: "record"}, &record); err != nil {
		t.Fatalf("the callout's Lease: %v", err)
	}
	if record.Spec.HolderIdentity == nil || *record.Spec.HolderIdentity != "the-callouts-update" {
		t.Errorf("the Lease holds %v, want the callout's update", record.Spec.HolderIdentity)
	}
}

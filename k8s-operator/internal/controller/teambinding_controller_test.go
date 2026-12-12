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
	"errors"
	"fmt"
	"strings"
	"testing"

	authorizationv1 "k8s.io/api/authorization/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const teamBindingInstallNamespace = "kubeagents-system"

// teamBindingWith is a binding in namespace with one cluster for each list of
// team namespaces.
func teamBindingWith(namespace, name string, clusters ...[]agentv1alpha1.TeamBindingNamespace) *agentv1alpha1.TeamBinding {
	b := &agentv1alpha1.TeamBinding{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.TeamBindingSpec{
			Members: []agentv1alpha1.TeamBindingMember{{Backend: "slack", User: "U0ABC123"}},
		},
	}
	for i, namespaces := range clusters {
		b.Spec.Clusters = append(b.Spec.Clusters, agentv1alpha1.TeamBindingCluster{
			Name:       fmt.Sprintf("cluster-%d", i),
			Cluster:    agentv1alpha1.ScopeClusterRef{ProjectID: "team-project", Location: "us-central1", ClusterName: fmt.Sprintf("cluster-%d", i)},
			Namespaces: namespaces,
		})
	}
	return b
}

func teamBindingTestAgent(namespace, name string) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, Generation: 4}}
}

func teamBindingTestReconciler(objects ...client.Object) (*TeamBindingReconciler, client.Client) {
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objects...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	return &TeamBindingReconciler{Client: c, Scheme: setupScheme(), APIReader: c}, c
}

func reconcileTeamBindings(t *testing.T, r *TeamBindingReconciler, namespace string) {
	t.Helper()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Namespace: namespace}}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatal(err)
	}
}

func getTeamBindingTestAgent(t *testing.T, c client.Client, namespace, name string) *agentv1alpha1.PlatformAgent {
	t.Helper()
	var agent agentv1alpha1.PlatformAgent
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: namespace, Name: name}, &agent); err != nil {
		t.Fatal(err)
	}
	return &agent
}

// The operator refuses a binding that lists the namespace of the install on
// any of its clusters: the CRD cannot name that namespace, so no CRD rule
// holds it. The refusal is a condition on the PlatformAgent that names the
// binding and the namespace, and the operator writes nothing to a binding.
func TestABindingThatListsTheInstallNamespaceIsRefused(t *testing.T) {
	accepted := teamBindingWith(teamBindingInstallNamespace, "team-a", []agentv1alpha1.TeamBindingNamespace{"payments"})
	// The install's namespace is on the second cluster, after an accepted one.
	refused := teamBindingWith(teamBindingInstallNamespace, "team-b",
		[]agentv1alpha1.TeamBindingNamespace{"orders"},
		[]agentv1alpha1.TeamBindingNamespace{"billing", teamBindingInstallNamespace})
	r, c := teamBindingTestReconciler(teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent"), accepted, refused)
	var before agentv1alpha1.TeamBindingList
	if err := c.List(context.Background(), &before); err != nil {
		t.Fatal(err)
	}

	reconcileTeamBindings(t, r, teamBindingInstallNamespace)

	agent := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
	cond := meta.FindStatusCondition(agent.Status.Conditions, teamBindingsConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != teamBindingsReasonRefused || cond.ObservedGeneration != 4 {
		t.Fatalf("condition = %+v, want TeamBindings=False with the reason BindingsRefused at generation 4", cond)
	}
	if !strings.Contains(cond.Message, "team-b") || !strings.Contains(cond.Message, `"`+teamBindingInstallNamespace+`"`) {
		t.Errorf("the message names neither the refused binding nor the namespace: %q", cond.Message)
	}
	if strings.Contains(cond.Message, "team-a") {
		t.Errorf("the message names an accepted binding: %q", cond.Message)
	}

	// A second pass with nothing changed writes nothing.
	rv := agent.ResourceVersion
	reconcileTeamBindings(t, r, teamBindingInstallNamespace)
	if got := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent").ResourceVersion; got != rv {
		t.Error("a second reconcile rewrote a status that already had the condition")
	}

	// No binding was written: each is at the version it had before.
	var after agentv1alpha1.TeamBindingList
	if err := c.List(context.Background(), &after); err != nil {
		t.Fatal(err)
	}
	for i := range after.Items {
		if after.Items[i].ResourceVersion != before.Items[i].ResourceVersion {
			t.Errorf("the operator wrote to the binding %q", after.Items[i].Name)
		}
	}
}

// The condition goes when the refused binding no longer lists the namespace,
// and when the binding is deleted.
func TestTheConditionIsRemovedWhenNoBindingIsRefused(t *testing.T) {
	for name, repair := range map[string]func(*testing.T, client.Client, *agentv1alpha1.TeamBinding){
		"the binding is corrected": func(t *testing.T, c client.Client, b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"payments"}
			if err := c.Update(context.Background(), b); err != nil {
				t.Fatal(err)
			}
		},
		"the binding is deleted": func(t *testing.T, c client.Client, b *agentv1alpha1.TeamBinding) {
			if err := c.Delete(context.Background(), b); err != nil {
				t.Fatal(err)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			refused := teamBindingWith(teamBindingInstallNamespace, "team-b", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace})
			r, c := teamBindingTestReconciler(teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent"), refused)
			reconcileTeamBindings(t, r, teamBindingInstallNamespace)
			agent := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
			if meta.FindStatusCondition(agent.Status.Conditions, teamBindingsConditionType) == nil {
				t.Fatal("the refused binding gave no condition")
			}

			var stored agentv1alpha1.TeamBinding
			if err := c.Get(context.Background(), client.ObjectKeyFromObject(refused), &stored); err != nil {
				t.Fatal(err)
			}
			repair(t, c, &stored)
			reconcileTeamBindings(t, r, teamBindingInstallNamespace)

			agent = getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
			if cond := meta.FindStatusCondition(agent.Status.Conditions, teamBindingsConditionType); cond != nil {
				t.Fatalf("the condition stayed: %+v", cond)
			}
		})
	}
}

// With no refused binding the operator writes no status at all: an install
// with accepted bindings, or with none, gets no TeamBindings condition, and a
// condition of another type stays.
func TestAcceptedBindingsWriteNoStatus(t *testing.T) {
	agent := teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent")
	agent.Status.Conditions = []metav1.Condition{{Type: readyConditionType, Status: metav1.ConditionTrue, Reason: "Ready", LastTransitionTime: metav1.Now()}}
	accepted := teamBindingWith(teamBindingInstallNamespace, "team-a", []agentv1alpha1.TeamBindingNamespace{"payments"})
	r, c := teamBindingTestReconciler(agent, accepted)
	rv := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent").ResourceVersion

	reconcileTeamBindings(t, r, teamBindingInstallNamespace)

	got := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
	if got.ResourceVersion != rv {
		t.Error("the operator wrote a status with no refused binding")
	}
	if len(got.Status.Conditions) != 1 || got.Status.Conditions[0].Type != readyConditionType {
		t.Errorf("conditions = %+v, want only Ready", got.Status.Conditions)
	}
}

// A pass compares with the live PlatformAgent and not with the cache's copy.
// Just after this controller's own write the cache still has the status from
// before it; a pass that compared with that status would see nothing to
// change and skip the write that the live object needs. Nothing would start a
// later pass, because a status write changes no generation. Both directions:
// the condition is owed, and the condition is to go.
func TestThePassComparesWithTheLivePlatformAgent(t *testing.T) {
	withCondition := func() *agentv1alpha1.PlatformAgent {
		agent := teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent")
		agent.Status.Conditions = []metav1.Condition{{
			Type:               teamBindingsConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             teamBindingsReasonRefused,
			Message:            teamBindingsRefusedMessage([]string{"team-b"}, teamBindingInstallNamespace),
			ObservedGeneration: 4,
			LastTransitionTime: metav1.Now(),
		}}
		return agent
	}
	refused := teamBindingWith(teamBindingInstallNamespace, "team-b", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace})
	for name, tc := range map[string]struct {
		live     []client.Object
		cached   *agentv1alpha1.PlatformAgent
		wantOwed bool
	}{
		"a refused binding, a live agent with no condition, a cache that still has it": {
			live:     []client.Object{teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent"), refused},
			cached:   withCondition(),
			wantOwed: true,
		},
		"no refused binding, a live agent with the condition, a cache that has none yet": {
			live:     []client.Object{withCondition()},
			cached:   teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent"),
			wantOwed: false,
		},
	} {
		t.Run(name, func(t *testing.T) {
			live := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(tc.live...).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
			// The cache: each read of PlatformAgents gives the old copy, and
			// each other call goes to the live objects.
			cache := interceptor.NewClient(live, interceptor.Funcs{
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
					if agents, ok := list.(*agentv1alpha1.PlatformAgentList); ok {
						agents.Items = []agentv1alpha1.PlatformAgent{*tc.cached.DeepCopy()}
						return nil
					}
					return c.List(ctx, list, opts...)
				},
			})
			r := &TeamBindingReconciler{Client: cache, Scheme: setupScheme(), APIReader: live}

			reconcileTeamBindings(t, r, teamBindingInstallNamespace)

			got := getTeamBindingTestAgent(t, live, teamBindingInstallNamespace, "platform-agent")
			if has := meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType) != nil; has != tc.wantOwed {
				t.Fatalf("the live agent has the condition: %v, want %v", has, tc.wantOwed)
			}
		})
	}
}

// A refusal keeps each other condition of the PlatformAgent.
func TestARefusalKeepsTheOtherConditions(t *testing.T) {
	agent := teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent")
	agent.Status.Conditions = []metav1.Condition{{Type: readyConditionType, Status: metav1.ConditionTrue, Reason: "Ready", LastTransitionTime: metav1.Now()}}
	refused := teamBindingWith(teamBindingInstallNamespace, "team-b", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace})
	r, c := teamBindingTestReconciler(agent, refused)

	reconcileTeamBindings(t, r, teamBindingInstallNamespace)

	got := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
	if meta.FindStatusCondition(got.Status.Conditions, readyConditionType) == nil ||
		meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType) == nil {
		t.Errorf("conditions = %+v, want Ready and TeamBindings", got.Status.Conditions)
	}
}

// The operator reads the bindings of a PlatformAgent's own namespace. A
// binding in another namespace is not read for that agent, also when it
// lists the agent's namespace; and a namespace with no PlatformAgent gets no
// write.
func TestOnlyTheBindingsOfThePlatformAgentsNamespaceAreRead(t *testing.T) {
	const other = "team-tools"
	// In the other namespace: one binding that lists the install's namespace,
	// and one that lists its own namespace.
	listsInstall := teamBindingWith(other, "lists-install", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace})
	listsOwn := teamBindingWith(other, "lists-own", []agentv1alpha1.TeamBindingNamespace{other})
	r, c := teamBindingTestReconciler(teamBindingTestAgent(teamBindingInstallNamespace, "platform-agent"), listsInstall, listsOwn)
	rv := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent").ResourceVersion

	reconcileTeamBindings(t, r, teamBindingInstallNamespace)
	reconcileTeamBindings(t, r, other)

	got := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, "platform-agent")
	if got.ResourceVersion != rv || meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType) != nil {
		t.Errorf("a binding of another namespace changed the agent: %+v", got.Status.Conditions)
	}
}

// Each PlatformAgent of the namespace gets the condition.
func TestEachPlatformAgentOfTheNamespaceGetsTheCondition(t *testing.T) {
	refused := teamBindingWith(teamBindingInstallNamespace, "team-b", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace})
	r, c := teamBindingTestReconciler(
		teamBindingTestAgent(teamBindingInstallNamespace, "agent-one"),
		teamBindingTestAgent(teamBindingInstallNamespace, "agent-two"),
		refused)

	reconcileTeamBindings(t, r, teamBindingInstallNamespace)

	for _, name := range []string{"agent-one", "agent-two"} {
		agent := getTeamBindingTestAgent(t, c, teamBindingInstallNamespace, name)
		if meta.FindStatusCondition(agent.Status.Conditions, teamBindingsConditionType) == nil {
			t.Errorf("%s has no TeamBindings condition", name)
		}
	}
}

// The refused names are in name order, whatever the order of the list.
func TestTheRefusedBindingsAreInNameOrder(t *testing.T) {
	bindings := []agentv1alpha1.TeamBinding{
		*teamBindingWith(teamBindingInstallNamespace, "zeta", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace}),
		*teamBindingWith(teamBindingInstallNamespace, "ok", []agentv1alpha1.TeamBindingNamespace{"payments"}),
		*teamBindingWith(teamBindingInstallNamespace, "alpha", []agentv1alpha1.TeamBindingNamespace{teamBindingInstallNamespace}),
	}
	got := refusedTeamBindings(bindings, teamBindingInstallNamespace)
	if len(got) != 2 || got[0] != "alpha" || got[1] != "zeta" {
		t.Fatalf("refused = %v, want [alpha zeta]", got)
	}
}

// The message names the first refused bindings up to its limit and counts the
// rest, so that it stays below the size limit of a condition message with
// names of the greatest length.
func TestTheRefusedMessageNamesUpToItsLimitAndCountsTheRest(t *testing.T) {
	const maxNameBytes, maxConditionMessageBytes = 253, 32768
	var refused []string
	for i := range teamBindingRefusedNamesLimit + 3 {
		refused = append(refused, fmt.Sprintf("%04d-%s", i, strings.Repeat("n", maxNameBytes-5)))
	}
	message := teamBindingsRefusedMessage(refused, strings.Repeat("s", 63))
	if len(message) > maxConditionMessageBytes {
		t.Fatalf("the message has %d bytes, over the %d of a condition message", len(message), maxConditionMessageBytes)
	}
	if !strings.Contains(message, fmt.Sprintf("refuses %d TeamBindings", len(refused))) || !strings.Contains(message, "and 3 more") {
		t.Errorf("the message has not the whole count and the rest: %q", message[:120])
	}
	if !strings.Contains(message, refused[teamBindingRefusedNamesLimit-1]) || strings.Contains(message, refused[teamBindingRefusedNamesLimit]) {
		t.Error("the message does not name exactly the first names up to the limit")
	}
	if short := teamBindingsRefusedMessage(refused[:2], "ns"); strings.Contains(short, "more") {
		t.Errorf("a message below the limit counts a rest: %q", short)
	}
}

// The helper that the start gate reads counts the boot probe's denials on
// teambindings and on no other kind. (The gate itself is in cmd/main.go, and
// cmd/manager_wiring_test.go reads it.)
func TestTeamBindingAccessDeniedCountsOnlyTeamBindings(t *testing.T) {
	denies := func(resource string) *RBACChecker {
		c := NewRBACChecker((&fakeAuthorizer{deny: func(a *authorizationv1.ResourceAttributes) bool {
			return a.Resource == resource && a.Verb == "list"
		}}).reviews(), "")
		if _, err := c.Probe(context.Background()); err != nil {
			t.Fatal(err)
		}
		return c
	}
	if got := TeamBindingAccessDenied(denies("teambindings")); len(got) != 1 {
		t.Fatalf("a list denial on teambindings = %v, want it", got)
	}
	if got := TeamBindingAccessDenied(denies("tiers")); len(got) != 0 {
		t.Fatalf("a denial on tiers counts for teambindings: %v", got)
	}
	if got := TeamBindingAccessDenied(nil); len(got) != 0 {
		t.Fatalf("no checker = %v, want no denial", got)
	}
}

// A boot probe that cannot run gives the gate no denial, so the gate starts
// the controller. This is the gate's known limit, and it is the same for the
// gates of the other kinds: a role that is also short then leaves an informer
// that never syncs, and the operator restarts until a probe runs. The test
// holds what the helper returns in that state, also for a role that would
// deny the read.
func TestAProbeThatCannotRunGivesTheGateNoDenial(t *testing.T) {
	c := NewRBACChecker((&fakeAuthorizer{
		deny: func(a *authorizationv1.ResourceAttributes) bool { return a.Resource == "teambindings" },
		err:  errors.New("the API server is not reachable"),
	}).reviews(), "")
	if _, err := c.Probe(context.Background()); err == nil {
		t.Fatal("the probe ran: the test does not reach the state it is for")
	}
	if got := TeamBindingAccessDenied(c); len(got) != 0 {
		t.Fatalf("a probe that could not run = %v, want no denial", got)
	}
}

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
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// ceilingProfiles is n profiles at two tiers with topic grants: the fleet-scale
// shape, in which the dispatcher's entry grows about 1.15 KB per profile.
func ceilingProfiles(agent *agentv1alpha1.PlatformAgent, n int) []agentv1alpha1.AgentProfile {
	profiles := make([]agentv1alpha1.AgentProfile, 0, n)
	for i := 0; i < n; i++ {
		name := fmt.Sprintf("cluster-%04d", i)
		profiles = append(profiles, testAgentProfile(agent.Namespace, name, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
			p.Spec.Bus.PublishTopics = []string{"agent." + name + ".findings"}
			p.Spec.Bus.SubscribeTopics = []string{"shared.blueprint"}
		}))
	}
	return profiles
}

// TestTheDispatcherCeiling: the dispatcher's identity entry is measured as a
// shard carries it. Well under the budget the condition says so; at four
// fifths of it the condition warns, naming the profile count and #5381; past
// what the live profiles may take, the newest profiles are refused and the
// dispatcher serves the rest, with every shard under the budget
// (gke-labs/kube-agents#5381).
func TestTheDispatcherCeiling(t *testing.T) {
	// The identity ceiling is the unbucketed entry's; with bucketed grants,
	// #5381's default, the entry doesn't grow (TestBucketedGrantsLiftTheIdentityCeiling).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	agent := authMapTestAgent()
	for _, tc := range []struct {
		profiles int
		reason   string
		status   metav1.ConditionStatus
	}{
		{100, dispatcherCeilingReasonWithin, metav1.ConditionTrue},
		{600, dispatcherCeilingReasonNear, metav1.ConditionTrue},
		{800, dispatcherCeilingReasonRefused, metav1.ConditionFalse},
	} {
		t.Run(fmt.Sprint(tc.profiles), func(t *testing.T) {
			profiles := ceilingProfiles(agent, tc.profiles)
			cond, over, err := a2aDispatcherCeiling(agent, profiles, nil)
			if err != nil {
				t.Fatal(err)
			}
			if cond.Type != dispatcherCeilingCondition || cond.Reason != tc.reason || cond.Status != tc.status || over {
				t.Fatalf("at %d profiles: %s/%s over=%v, want %s/%s", tc.profiles, cond.Status, cond.Reason, over, tc.status, tc.reason)
			}
			if tc.reason != dispatcherCeilingReasonWithin && !strings.Contains(cond.Message, dispatcherCeilingIssue) {
				t.Errorf("the message doesn't name %s: %q", dispatcherCeilingIssue, cond.Message)
			}
			refused := a2aDispatcherCeilingRefused(agent, profiles)
			if (len(refused) > 0) != (tc.reason == dispatcherCeilingReasonRefused) {
				t.Errorf("at %d profiles %d are refused", tc.profiles, len(refused))
			}
			doc, err := renderA2AAuthMap(agent, profiles)
			if err != nil {
				t.Fatal(err)
			}
			users := map[string]bool{}
			for _, id := range doc.Identities {
				users[id.User] = true
			}
			if !users[a2aDispatcherUser] {
				t.Errorf("at %d profiles the dispatcher isn't in the map; past the ceiling it serves the bound profiles", tc.profiles)
			}
			for _, name := range refused {
				for user := range users {
					if strings.HasPrefix(user, "profile-"+name+"-") {
						t.Errorf("refused profile %s still has identity %s in the map", name, user)
					}
				}
			}
			cms, _, err := buildA2AAuthMapConfigMaps(agent, profiles, nil)
			if err != nil {
				t.Fatal(err)
			}
			for _, cm := range cms {
				if len(cm.Data[a2aAuthMapKey]) > a2aAuthMapShardByteBudget {
					t.Errorf("a shard is %d bytes, over the budget", len(cm.Data[a2aAuthMapKey]))
				}
			}
		})
	}
}

// The cut measures each profile's share on its own; the shares have to add up
// to the entry the map writes for the same profiles, or the cut is wrong.
func TestTheDispatcherProfileSharesAddUp(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	agent := authMapTestAgent()
	profiles := ceilingProfiles(agent, 40)
	profiles[3].Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	sorted := sortedOldestFirst(profiles)
	ptrs := make([]*agentv1alpha1.AgentProfile, len(sorted))
	for i := range sorted {
		ptrs[i] = &sorted[i]
	}
	base, shares, err := a2aDispatcherProfileShares(agent, ptrs)
	if err != nil {
		t.Fatal(err)
	}
	want := base
	for _, s := range shares {
		want += s
	}
	entry, _ := a2aDispatcherMapEntry(agent, profiles, nil)
	got, err := a2aAuthMapEntryBytes(entry)
	if err != nil {
		t.Fatal(err)
	}
	if got != want {
		t.Errorf("the entry is %d bytes, base plus shares %d", got, want)
	}
}

// The newest profiles are the ones refused, by creation time with name
// breaking ties, so a pass never reshuffles which; deleting an older profile
// readmits the oldest refused one.
func TestTheCeilingRefusesTheNewestProfiles(t *testing.T) {
	// The identity ceiling is the unbucketed entry's; with bucketed grants,
	// #5381's default, the entry doesn't grow (TestBucketedGrantsLiftTheIdentityCeiling).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	agent := authMapTestAgent()
	profiles := ceilingProfiles(agent, 800)
	start := metav1.Now()
	for i := range profiles {
		// Created in reverse name order, so creation time, not name, decides.
		profiles[i].CreationTimestamp = metav1.NewTime(start.Add(time.Duration(len(profiles)-i) * time.Second))
	}
	refused := a2aDispatcherCeilingRefused(agent, profiles)
	if len(refused) == 0 {
		t.Fatal("800 profiles fit; the fixture no longer crosses the ceiling")
	}
	newest := sortedOldestFirst(profiles)
	newest = newest[len(newest)-len(refused):]
	for i, p := range newest {
		if refused[i] != p.Name {
			t.Fatalf("refused %v, want the newest %d", refused[:min(3, len(refused))], len(refused))
		}
	}
	// Shuffled input, same answer.
	shuffled := append([]agentv1alpha1.AgentProfile(nil), profiles...)
	slices.Reverse(shuffled)
	if again := a2aDispatcherCeilingRefused(agent, shuffled); !slices.Equal(again, refused) {
		t.Error("the refused set depends on list order")
	}
	// Deleting the oldest profile readmits the oldest refused one.
	oldest := sortedOldestFirst(profiles)[0].Name
	var rest []agentv1alpha1.AgentProfile
	for _, p := range profiles {
		if p.Name != oldest {
			rest = append(rest, p)
		}
	}
	if after := a2aDispatcherCeilingRefused(agent, rest); slices.Contains(after, refused[0]) {
		t.Errorf("deleting the oldest profile didn't readmit %s", refused[0])
	}
}

// The condition is written on the way out, and a move into NearBudget or
// OverBudget is a Warning event once, not on every pass.
func TestTheDispatcherCeilingWarnsOncePerTransition(t *testing.T) {
	scheme := setupScheme()
	agent := a2aTestAgent()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec}
	ctx := context.Background()
	write := func(reason string, status metav1.ConditionStatus, msg string) {
		t.Helper()
		if err := r.syncDispatcherCeiling(ctx, agent, &metav1.Condition{Type: dispatcherCeilingCondition, Status: status, Reason: reason, Message: msg}); err != nil {
			t.Fatal(err)
		}
	}
	events := func() int { return len(rec.Events) }

	write(dispatcherCeilingReasonWithin, metav1.ConditionTrue, "a")
	if events() != 0 {
		t.Fatalf("WithinBudget recorded %d events", events())
	}
	write(dispatcherCeilingReasonNear, metav1.ConditionTrue, "b")
	write(dispatcherCeilingReasonNear, metav1.ConditionTrue, "c")
	if events() != 1 {
		t.Fatalf("two NearBudget passes recorded %d events, want 1", events())
	}
	write(dispatcherCeilingReasonOver, metav1.ConditionFalse, "d")
	if got := <-rec.Events; !strings.Contains(got, "Warning DispatcherNearBudget") {
		t.Errorf("first event %q", got)
	}
	if got := <-rec.Events; !strings.Contains(got, "Warning DispatcherOverBudget") {
		t.Errorf("second event %q", got)
	}
	if c := meta.FindStatusCondition(agent.Status.Conditions, dispatcherCeilingCondition); c == nil || c.Reason != dispatcherCeilingReasonOver {
		t.Errorf("condition %+v, want OverBudget", c)
	}
	if err := r.syncDispatcherCeiling(ctx, agent, dispatcherCeilingRemoved); err != nil {
		t.Fatal(err)
	}
	if meta.FindStatusCondition(agent.Status.Conditions, dispatcherCeilingCondition) != nil {
		t.Error("switched off, the condition stayed")
	}
}

func TestSyncDispatcherCeilingSkipsWarningOnConflict(t *testing.T) {
	t.Parallel()
	scheme := setupScheme()
	agent := a2aTestAgent()
	conflicts := 1
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{
			SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
				if conflicts > 0 {
					conflicts--
					return apierrors.NewConflict(platformAgentGroupResource, obj.GetName(), nil)
				}
				return c.SubResource(sub).Update(ctx, obj, opts...)
			},
		}).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec}
	ctx := context.Background()
	verdict := &metav1.Condition{
		Type:    dispatcherCeilingCondition,
		Status:  metav1.ConditionTrue,
		Reason:  dispatcherCeilingReasonNear,
		Message: "near budget",
	}

	if err := r.syncDispatcherCeiling(ctx, agent, verdict); !apierrors.IsConflict(err) {
		t.Fatalf("first sync err = %v, want conflict", err)
	}
	if got := len(rec.Events); got != 0 {
		t.Fatalf("conflicting sync recorded %d events, want 0", got)
	}

	// Next reconcile reads the unchanged stored object without the condition.
	fresh := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), fresh); err != nil {
		t.Fatal(err)
	}
	for i := range 2 {
		if err := r.syncDispatcherCeiling(ctx, fresh, verdict); err != nil {
			t.Fatalf("sync %d after conflict: %v", i, err)
		}
	}
	if got := len(rec.Events); got != 1 {
		t.Fatalf("recorded %d events after retry, want 1", got)
	}
	if got := <-rec.Events; !strings.Contains(got, "Warning DispatcherNearBudget") {
		t.Errorf("event = %q, want Warning DispatcherNearBudget", got)
	}
	if c := meta.FindStatusCondition(fresh.Status.Conditions, dispatcherCeilingCondition); c == nil || c.Reason != dispatcherCeilingReasonNear {
		t.Errorf("condition = %+v, want %s", c, dispatcherCeilingReasonNear)
	}
}

func TestSyncDispatcherCeilingRollsBackStatusOnTransientError(t *testing.T) {
	t.Parallel()
	ctx := context.Background()

	t.Run("set condition rolls back so a trailing writer does not persist an unwarned transition", func(t *testing.T) {
		t.Parallel()
		scheme := setupScheme()
		agent := a2aTestAgent()
		failFirst := true
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{
				SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
					if failFirst {
						failFirst = false
						return apierrors.NewServiceUnavailable("transient")
					}
					return c.SubResource(sub).Update(ctx, obj, opts...)
				},
			}).Build()
		rec := record.NewFakeRecorder(16)
		r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec}
		verdict := &metav1.Condition{
			Type:    dispatcherCeilingCondition,
			Status:  metav1.ConditionTrue,
			Reason:  dispatcherCeilingReasonNear,
			Message: "near budget",
		}

		if err := r.syncDispatcherCeiling(ctx, agent, verdict); !apierrors.IsServiceUnavailable(err) {
			t.Fatalf("first sync err = %v, want ServiceUnavailable", err)
		}
		if got := len(rec.Events); got != 0 {
			t.Fatalf("failed sync recorded %d events, want 0", got)
		}
		if c := meta.FindStatusCondition(agent.Status.Conditions, dispatcherCeilingCondition); c != nil {
			t.Fatalf("in-memory condition leaked after failed update: %+v", c)
		}

		// Simulate a trailing deferred writer succeeding on the same instance at the same RV.
		meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type:    dispatcherJobModeCondition,
			Status:  metav1.ConditionTrue,
			Reason:  "PerProfile",
			Message: "job mode",
		})
		if err := cl.Status().Update(ctx, agent); err != nil {
			t.Fatalf("trailing status update: %v", err)
		}
		stored := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
			t.Fatal(err)
		}
		if c := meta.FindStatusCondition(stored.Status.Conditions, dispatcherCeilingCondition); c != nil {
			t.Fatalf("trailing writer persisted unwarned DispatcherCeiling: %+v", c)
		}

		// The requeued reconcile stores the condition and records the transition Warning once.
		if err := r.syncDispatcherCeiling(ctx, stored, verdict); err != nil {
			t.Fatalf("requeued sync: %v", err)
		}
		if got := len(rec.Events); got != 1 {
			t.Fatalf("recorded %d events after requeue, want 1", got)
		}
		if got := <-rec.Events; !strings.Contains(got, "Warning DispatcherNearBudget") {
			t.Errorf("event = %q, want Warning DispatcherNearBudget", got)
		}
	})

	t.Run("remove condition rolls back on update error", func(t *testing.T) {
		t.Parallel()
		scheme := setupScheme()
		agent := a2aTestAgent()
		meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type:    dispatcherCeilingCondition,
			Status:  metav1.ConditionTrue,
			Reason:  dispatcherCeilingReasonNear,
			Message: "near budget",
		})
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{
				SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
					return apierrors.NewServiceUnavailable("transient")
				},
			}).Build()
		r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}

		if err := r.syncDispatcherCeiling(ctx, agent, dispatcherCeilingRemoved); !apierrors.IsServiceUnavailable(err) {
			t.Fatalf("remove sync err = %v, want ServiceUnavailable", err)
		}
		if c := meta.FindStatusCondition(agent.Status.Conditions, dispatcherCeilingCondition); c == nil || c.Reason != dispatcherCeilingReasonNear {
			t.Fatalf("in-memory condition after failed removal = %+v, want %s preserved", c, dispatcherCeilingReasonNear)
		}
	})
}

// Past the ceiling the dispatcher keeps serving the bound profiles; only the
// draining profiles' grants can push the entry past the budget, and then the
// dispatcher step tears it down rather than leave it without a map entry.
func TestTheDispatcherOutlivesTheCeilingAndOnlyDrainingTearsItDown(t *testing.T) {
	// The identity ceiling is the unbucketed entry's; with bucketed grants,
	// #5381's default, the entry doesn't grow (TestBucketedGrantsLiftTheIdentityCeiling).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	withDispatcher(t)
	agent := a2aTestAgent()
	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	ctx := context.Background()
	key := types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatcherName(agent)}
	// Rendered first with no profiles, as its sibling tests do (with some, the
	// step also copies the bus CA bundle, which this fixture doesn't carry).
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, nil, true); err != nil || profileErr != nil {
		t.Fatalf("render: %v / %v", err, profileErr)
	}
	if err := c.Get(ctx, key, &appsv1.Deployment{}); err != nil {
		t.Fatalf("precondition: no dispatcher: %v", err)
	}
	over := ceilingProfiles(agent, 800)
	if len(a2aDispatcherCeilingRefused(agent, over)) == 0 {
		t.Fatal("800 profiles fit; the fixture no longer crosses the ceiling")
	}
	if _, isOver, err := a2aDispatcherCeiling(agent, over, nil); err != nil || isOver {
		t.Fatalf("with the newest refused, the entry still reads as over the budget (%v)", err)
	}
	// Draining profiles past the reserve the cut leaves them, each with the
	// deadline drainingDispatchProfiles gives every one it returns.
	until := time.Now().Add(a2aDrainingWindow).Truncate(time.Second).UTC()
	var draining []a2aDispatchProfile
	for i := 0; i < 600; i++ {
		draining = append(draining, a2aDispatchProfile{Name: fmt.Sprintf("gone-%04d", i), Tiers: []string{agentv1alpha1.AgentProfileTierRead}, DrainingUntil: until})
	}
	if _, isOver, err := a2aDispatcherCeiling(agent, over, draining); err != nil || !isOver {
		t.Fatalf("600 draining profiles don't push the entry over (%v); the fixture no longer reaches the backstop", err)
	}
	if profileErr, err := r.reconcileA2ADispatcherDraining(ctx, agent, over, true, draining); err != nil || profileErr != nil {
		t.Fatalf("past the budget: %v / %v", err, profileErr)
	}
	if err := c.Get(ctx, key, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Errorf("the dispatcher's Deployment survived an entry past the budget: %v", err)
	}
	// The teardown lasts as long as the drains do, not one pass: the
	// dispatch config keeps the draining profiles, with deadlines, so the
	// next pass reads the same backstop and the dispatcher stays down.
	next, err := r.dispatchDraining(ctx, agent, over)
	if err != nil {
		t.Fatalf("reading the draining profiles back: %v", err)
	}
	if len(next) != len(draining) {
		t.Fatalf("the pass after the teardown reads %d draining profiles, want %d: the dispatcher would come back while they still drain", len(next), len(draining))
	}
	if _, isOver, err := a2aDispatcherCeiling(agent, over, next); err != nil || !isOver {
		t.Errorf("the pass after the teardown reads as under the budget (%v); the dispatcher would flap", err)
	}
	cm := &corev1.ConfigMap{}
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		t.Fatalf("the teardown deleted the dispatch config: %v", err)
	}
	var applied a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &applied); err != nil {
		t.Fatal(err)
	}
	live := map[string]bool{}
	for _, p := range over {
		live[p.Name] = true
	}
	// Once the drains run out the entry fits and the dispatcher comes back.
	if gone := drainingDispatchProfiles(&applied, live, time.Now().Add(a2aDrainingWindow+time.Minute)); len(gone) != 0 {
		t.Errorf("%d draining profiles outlast the drain window, so the teardown would never end", len(gone))
	}
}

// A profile refused for a foreign ServiceAccount takes no room under the
// ceiling on either side: the PlatformAgent renders without it, so the
// AgentProfile controller has to cut without it too, or the profile at the
// boundary is rendered by one and refused by the other.
func TestBothControllersCutAtTheSameProfile(t *testing.T) {
	// The identity ceiling is the unbucketed entry's; with bucketed grants,
	// #5381's default, the entry doesn't grow (TestBucketedGrantsLiftTheIdentityCeiling).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	withOperatorBusPrincipal(t)
	withDispatcher(t)
	agent := a2aTestAgent()
	profiles := ceilingProfiles(agent, 800)
	start := metav1.Now()
	for i := range profiles {
		profiles[i].CreationTimestamp = metav1.NewTime(start.Add(time.Duration(i) * time.Second))
	}
	oldest := &profiles[0]
	foreign := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{
		Namespace: profileNamespaceOf(oldest),
		Name:      agentProfileServiceAccountName(oldest, oldest.AllowedTierList()[0]),
	}}
	refused := a2aDispatcherCeilingRefused(agent, profiles[1:])
	if len(refused) == 0 {
		t.Fatal("800 profiles fit; the fixture no longer crosses the ceiling")
	}
	// The newest profile the PlatformAgent binds, which counting the foreign
	// profile would push out.
	boundary := profiles[len(profiles)-len(refused)-1].Name
	if !slices.Contains(a2aDispatcherCeilingRefused(agent, profiles), boundary) {
		t.Fatalf("%s is bound even with the foreign profile counted; the fixture no longer tests the boundary", boundary)
	}
	objs := []client.Object{agent, foreign}
	for i := range profiles {
		objs = append(objs, &profiles[i])
	}
	h := newProfileHarness(t, objs...)
	h.reconcile(agent.Namespace, boundary)
	if c := condition(h.profile(agent.Namespace, boundary), agentv1alpha1.AgentProfileConditionIdentityReady); c.Reason == reasonAgentProfileDispatcherCeiling {
		t.Errorf("the AgentProfile controller refused %s, which the PlatformAgent renders: %s", boundary, c.Message)
	}
}

// twoTierProfiles is n profiles that allow read and unattended, created a
// second apart in name order, so oldest first is name order.
func twoTierProfiles(agent *agentv1alpha1.PlatformAgent, n int) []agentv1alpha1.AgentProfile {
	profiles := ceilingProfiles(agent, n)
	start := metav1.Now()
	for i := range profiles {
		profiles[i].CreationTimestamp = metav1.NewTime(start.Add(time.Duration(i) * time.Second))
	}
	return profiles
}

// parameterHeavyProfiles is twoTierProfiles with each profile declaring the
// most parameters it can, at the longest names, each required. A parameter
// costs the dispatch config bytes and the dispatcher's identity entry
// nothing, so the config's limit cuts before the identity's. Since #5485 a
// Job template is a reference in the config, not the template itself, so Job
// mode alone no longer reaches that limit first, and since #5479 the config
// doesn't list durables, so only parameters at their largest still do.
func parameterHeavyProfiles(agent *agentv1alpha1.PlatformAgent, n int) []agentv1alpha1.AgentProfile {
	profiles := twoTierProfiles(agent, n)
	for i := range profiles {
		for j := 0; j < 16; j++ {
			name := fmt.Sprintf("p%02d_%s", j, strings.Repeat("x", 59))
			profiles[i].Spec.Parameters = append(profiles[i].Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: name, Required: true})
		}
	}
	return profiles
}

// The dispatch config's shares, summed, are at least the ConfigMap the
// operator writes for the same profiles, and only a little over: the first
// entry is charged one comma it doesn't take (gke-labs/kube-agents#5479).
// TestTheDispatchConfigMeasureIsTheWrittenShape covers the other shapes.
func TestTheDispatchConfigSharesCoverTheConfigMap(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "false") // no cut: measure all of them
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	agent := a2aTestAgent()
	profiles := twoTierProfiles(agent, 40)
	profiles[3].Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	var ptrs []*agentv1alpha1.AgentProfile
	for i := range profiles {
		ptrs = append(ptrs, &profiles[i])
	}
	base, shares, err := a2aDispatchConfigShares(agent, ptrs)
	if err != nil {
		t.Fatal(err)
	}
	estimate := base
	for _, n := range shares {
		estimate += n
	}
	largest := 0
	for _, imageVolumes := range []bool{true, false} {
		cm, err := buildA2ADispatchConfigMapWith(agent, profiles, dispatchJobTemplates(agent, profiles, imageVolumes, a2aTaskSigningKeyPlaceholder), nil)
		if err != nil {
			t.Fatal(err)
		}
		actual := len(cm.Data[a2aDispatchConfigKey])
		if estimate < actual {
			t.Errorf("imageVolumes=%v: the shares sum to %d bytes, under the %d the ConfigMap holds", imageVolumes, estimate, actual)
		}
		largest = max(largest, actual)
	}
	// A template is referenced by a fixed-width hash, so at either rendering
	// the sum is over by the first entry's comma alone.
	if estimate-largest > 1 {
		t.Errorf("the shares sum to %d bytes, %d over the larger ConfigMap's %d", estimate, estimate-largest, largest)
	}
}

// With a script share in the written config (#9351), set on the CR or
// defaulted from a profile that declares spec.scripts, the shares still
// cover the ConfigMap, over by the first entry's comma alone: the measure
// resolves the share as the written config does.
func TestTheDispatchConfigSharesCoverTheScriptShare(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "false")
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	for _, share := range []*int{nil, ptr.To(1), ptr.To(agentv1alpha1.MaxProfileScriptReserve)} {
		name := "defaulted"
		if share != nil {
			name = fmt.Sprint(*share)
		}
		agent := profileTunedAgent(nil, nil)
		agent.Spec.Harness.Tuning.Profiles.ScriptReserve = share
		profiles := twoTierProfiles(agent, 5)
		profiles[0].Spec.Scripts = []agentv1alpha1.AgentProfileScript{{Name: "stall-scan", Path: "/opt/scripts/stall_scan.py"}}
		if resolveProfileScriptReserve(agent, profiles) == 0 {
			t.Fatalf("share %s: the written config has no script share; the test proves nothing", name)
		}
		var ptrs []*agentv1alpha1.AgentProfile
		for i := range profiles {
			ptrs = append(ptrs, &profiles[i])
		}
		base, shares, err := a2aDispatchConfigShares(agent, ptrs)
		if err != nil {
			t.Fatal(err)
		}
		estimate := base
		for _, n := range shares {
			estimate += n
		}
		cm, err := buildA2ADispatchConfigMapWith(agent, profiles, dispatchJobTemplates(agent, profiles, true, a2aTaskSigningKeyPlaceholder), nil)
		if err != nil {
			t.Fatal(err)
		}
		if actual := len(cm.Data[a2aDispatchConfigKey]); estimate < actual || estimate-actual > 1 {
			t.Errorf("share %s: the shares sum to %d bytes against the %d the ConfigMap holds; want at most 1 over", name, estimate, actual)
		}
	}
}

// When the dispatch config fills before the identity entry does (here,
// profiles heavy with parameters, under Job mode), the cut refuses the newest
// at the ConfigMap's limit, names #5479, and what the operator writes fits in
// one ConfigMap. Job mode alone no longer gets there first: since #5485 the
// config carries a reference to each Job template, not the template
// (TestJobModeAloneNoLongerFillsTheConfig).
func TestUnderJobModeTheConfigLimitCutsFirst(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	agent := a2aTestAgent()
	profiles := parameterHeavyProfiles(agent, 700)
	resolved := resolveAgentProfileIdentities(agent, profiles)
	refused := a2aDispatcherCeilingRefused(agent, profiles)
	if len(refused) == 0 {
		t.Fatal("700 parameter-heavy profiles under Job mode fit; the fixture no longer crosses the config limit")
	}
	if r := resolved[refused[0]].refused; r == nil || !strings.Contains(r.Error(), "ConfigMap") {
		t.Fatalf("the first refusal isn't the config's: %v", r)
	}
	fit := len(profiles) - len(refused)
	msg := resolved[refused[0]].refused.Error()
	if !strings.Contains(msg, "ConfigMap") || !strings.Contains(msg, "#5479") {
		t.Errorf("the refusal doesn't name the config limit and #5479: %s", msg)
	}
	// What the operator writes for the bound profiles fits one ConfigMap at
	// either rendering, and at the larger it uses most of the budget: the cut
	// is safe and not far early.
	for _, imageVolumes := range []bool{true, false} {
		cm, err := buildA2ADispatchConfigMapWith(agent, profiles, dispatchJobTemplates(agent, profiles, imageVolumes, a2aTaskSigningKeyPlaceholder), nil)
		if err != nil {
			t.Fatal(err)
		}
		n := len(cm.Data[a2aDispatchConfigKey])
		if n > a2aDispatchConfigLimitBytes {
			t.Errorf("imageVolumes=%v: the dispatch config for the %d bound profiles is %d bytes, over one ConfigMap", imageVolumes, fit, n)
		}
		if !imageVolumes && n < a2aDispatchConfigProfileBudget*9/10 {
			t.Errorf("the dispatch config for the %d bound profiles is %d bytes, under nine tenths of the %d budget: the cut is early", fit, n, a2aDispatchConfigProfileBudget)
		}
	}
	cond, over, err := a2aDispatcherCeiling(agent, profiles, nil)
	if err != nil || over {
		t.Fatalf("over=%v err=%v", over, err)
	}
	if cond.Reason != dispatcherCeilingReasonRefused || !strings.Contains(cond.Message, "ConfigMap") || !strings.Contains(cond.Message, "#5479") {
		t.Errorf("condition %s: %s", cond.Reason, cond.Message)
	}
	// Short of the cut but past four fifths of the config, the warning
	// names the config.
	near, _, err := a2aDispatcherCeiling(agent, profiles[:fit*9/10], nil)
	if err != nil {
		t.Fatal(err)
	}
	if near.Reason != dispatcherCeilingReasonNear || !strings.Contains(near.Message, "ConfigMap") {
		t.Errorf("%d profiles: %s: %s", fit*9/10, near.Reason, near.Message)
	}
}

// The draining profiles' entries go into the dispatch config as well as their
// grants into the identity. With the live profiles at the config's cut, enough
// of them push the config past what one ConfigMap holds while the identity is
// still well under its ceiling: that is OverBudget too, and the teardown
// writes a config, with the drains alone, that fits and that the agent owns.
func TestDrainingPastTheConfigLimitTearsDownWithAConfigThatFits(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	t.Setenv(a2aDispatcherImageEnvVar, testDispatcherImage)
	agent := a2aTestAgent()
	profiles := parameterHeavyProfiles(agent, 700)
	profiles = profiles[:len(profiles)-len(a2aDispatcherCeilingRefused(agent, profiles))]
	until := time.Now().Add(a2aDrainingWindow).Truncate(time.Second).UTC()
	var draining []a2aDispatchProfile
	// 240: enough to take the config past one ConfigMap while the identity
	// entry stays under its own ceiling. Each profile's grant names both
	// supervisor forms since #5301, so the entry grows faster per drain
	// than it did at 300.
	for i := 0; i < 240; i++ {
		draining = append(draining, a2aDispatchProfile{Name: fmt.Sprintf("gone-%04d", i), Tiers: []string{agentv1alpha1.AgentProfileTierRead}, DrainingUntil: until})
	}
	entry, _ := a2aDispatcherMapEntry(agent, profiles, draining)
	if size, _ := a2aAuthMapEntryBytes(entry); size > a2aDispatcherCeilingBytes {
		t.Fatalf("the identity entry is %d bytes, over its own ceiling: the fixture no longer isolates the config side", size)
	}
	cond, over, err := a2aDispatcherCeiling(agent, profiles, draining)
	if err != nil || !over {
		t.Fatalf("over=%v err=%v: 240 draining entries past the config's reserve didn't read as over", over, err)
	}
	if cond.Reason != dispatcherCeilingReasonOver || !strings.Contains(cond.Message, "ConfigMap") || !strings.Contains(cond.Message, "#5479") {
		t.Errorf("condition %s: %s", cond.Reason, cond.Message)
	}

	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	ctx := context.Background()
	if profileErr, err := r.reconcileA2ADispatcherDraining(ctx, agent, profiles, true, draining); err != nil || profileErr != nil {
		t.Fatalf("past the config limit: %v / %v", err, profileErr)
	}
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatcherName(agent)}, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Errorf("the dispatcher's Deployment survived a config past the limit: %v", err)
	}
	cm := &corev1.ConfigMap{}
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		t.Fatalf("the teardown wrote no dispatch config: %v", err)
	}
	if n := len(cm.Data[a2aDispatchConfigKey]); n > a2aDispatchConfigLimitBytes {
		t.Errorf("the teardown's dispatch config is %d bytes, over one ConfigMap", n)
	}
	if !metav1.IsControlledBy(cm, agent) {
		t.Error("the teardown's dispatch config has no controller reference to the agent, so cleanup would leave it")
	}
	// The drains alone: live entries would grow it with the profile count,
	// past one ConfigMap at fleet scale, and nothing dispatches for them.
	var applied a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &applied); err != nil {
		t.Fatal(err)
	}
	for _, p := range applied.Profiles {
		if p.DrainingUntil.IsZero() {
			t.Fatalf("the teardown's dispatch config lists live profile %s; it should carry the drains alone", p.Name)
		}
	}
	next, err := r.dispatchDraining(ctx, agent, profiles)
	if err != nil || len(next) != len(draining) {
		t.Errorf("the next pass reads %d draining profiles (%v), want %d", len(next), err, len(draining))
	}
}

// The cut is cached by what decides it, a profile's spec among it, so a spec
// change moves the cut even where nothing bumps the generation.
func TestTheCutFollowsAProfileSpecChange(t *testing.T) {
	// The identity ceiling is the unbucketed entry's; with bucketed grants,
	// #5381's default, the entry doesn't grow (TestBucketedGrantsLiftTheIdentityCeiling).
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	agent := a2aTestAgent()
	profiles := twoTierProfiles(agent, 800)
	before := a2aDispatcherCeilingRefused(agent, profiles)
	if len(before) == 0 {
		t.Fatal("800 profiles fit; the fixture no longer crosses the ceiling")
	}
	// The ten oldest drop a tier, so their shares shrink and newer ones fit.
	for i := 0; i < 10; i++ {
		profiles[i].Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	}
	after := a2aDispatcherCeilingRefused(agent, profiles)
	if slices.Equal(before, after) {
		t.Errorf("the cut didn't move when the ten oldest profiles dropped a tier (%d refused both times): a cached cut outlived the spec it was made for", len(after))
	}
}

// The dispatcher's ServiceAccount is reserved like the operator's other
// accounts: an override naming it would put the credential broker and the
// dispatcher on one ServiceAccount, each with the other's identity, and a
// profile naming it is refused too.
func TestTheDispatchersServiceAccountIsReserved(t *testing.T) {
	agent := a2aTestAgent()
	sa := a2aDispatcherName(agent)
	p := testAgentProfile(agent.Namespace, "sneaky", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Identity.ServiceAccountName = sa
	})
	if got := resolveAgentProfileIdentities(agent, []agentv1alpha1.AgentProfile{p})["sneaky"]; got.refused == nil {
		t.Errorf("a profile naming %q resolved to %+v, want refused", sa, got)
	}
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: sa}
	if msg := ReservedServiceAccountOverride(agent); msg == "" {
		t.Errorf("an override naming %q is not refused", sa)
	}
}

// Since #5485 the dispatch config carries a reference to each unattended
// profile's Job template (its DispatchJobTemplate), not the template, so Job
// mode alone no longer fills the config before the identity entry: 400
// two-tier unattended profiles fit the config.
func TestJobModeAloneNoLongerFillsTheConfig(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(a2aProfileDispatcherEnvVar, "")
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	agent := a2aTestAgent()
	profiles := twoTierProfiles(agent, 400)
	if refused := a2aDispatcherCeilingRefused(agent, profiles); len(refused) != 0 {
		t.Errorf("%d of 400 two-tier profiles under Job mode were refused", len(refused))
	}
	cm, err := buildA2ADispatchConfigMapWith(agent, profiles, dispatchJobTemplates(agent, profiles, false, a2aTaskSigningKeyPlaceholder), nil)
	if err != nil {
		t.Fatal(err)
	}
	if n := len(cm.Data[a2aDispatchConfigKey]); n > a2aDispatchConfigProfileBudget {
		t.Errorf("400 profiles' dispatch config is %d bytes, over the %d budget", n, a2aDispatchConfigProfileBudget)
	}
}

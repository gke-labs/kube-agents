package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// profileNamespaceFlipReader is a reader whose reads of the profile namespace
// answer NotFound while absent says so, and counts them; every other read
// goes to the API server.
type profileNamespaceFlipReader struct {
	client.Reader
	name   string
	reads  atomic.Int32
	absent func(read int32) bool
}

func (f *profileNamespaceFlipReader) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if _, ok := obj.(*corev1.Namespace); ok && key.Name == f.name {
		if f.absent(f.reads.Add(1)) {
			return apierrors.NewNotFound(schema.GroupResource{Resource: "namespaces"}, key.Name)
		}
	}
	return f.Reader.Get(ctx, key, obj, opts...)
}

// profileNamespaceSnapshotFixture is an install with one bound profile whose
// read-tier warm pool runs and whose dispatch config lists it live, rendered
// by full passes against a real API server with the profile namespace in
// place.
func profileNamespaceSnapshotFixture(t *testing.T) (context.Context, *PlatformAgentReconciler, client.Client, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	return profileNamespaceSnapshotFixtureOf(t, "auditor")
}

// profileNamespaceSnapshotFixtureOf is profileNamespaceSnapshotFixture with
// a profile of each name bound, all live.
func profileNamespaceSnapshotFixtureOf(t *testing.T, names ...string) (context.Context, *PlatformAgentReconciler, client.Client, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	withDispatcher(t)
	c, scheme := startEnvtest(t)
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}}); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	for _, name := range names {
		p := testAgentProfile(agent.Namespace, name, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
		})
		p.ResourceVersion, p.Generation, p.UID = "", 0, ""
		if err := c.Create(ctx, &p); err != nil {
			t.Fatal(err)
		}
	}
	r := &PlatformAgentReconciler{Client: c, APIReader: c, Scheme: scheme}
	// The first pass renders the stack (the CA bundle among it); the bus
	// never loads the profile here, so the dispatcher's own step takes it
	// live, as a pass on a running install would have, and the next full
	// pass keeps it.
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	profiles, err := boundAgentProfiles(ctx, c, agent, false)
	if err != nil || len(profiles) != len(names) {
		t.Fatalf("bound profiles %d, %v", len(profiles), err)
	}
	if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, profiles, true); err != nil || profileErr != nil {
		t.Fatalf("seeding the dispatcher: %v / %v", err, profileErr)
	}
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "the fixture's full pass")
	return ctx, r, c, agent
}

// assertProfileWorkHeld fails unless the auditor's warm pool, the profile
// namespace's CA bundle and the dispatch config's live entry for it are all
// in place.
func assertProfileWorkHeld(t *testing.T, ctx context.Context, c client.Client, agent *agentv1alpha1.PlatformAgent, when string) {
	t.Helper()
	pns := profileNamespaceName(agent)
	if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: profilePoolName("auditor", agentv1alpha1.AgentProfileTierRead)}, &appsv1.Deployment{}); err != nil {
		t.Errorf("%s: the warm pool is gone: %v", when, err)
	}
	if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: a2aNATSCABundleName(agent)}, &corev1.ConfigMap{}); err != nil {
		t.Errorf("%s: the profile namespace's CA bundle is gone: %v", when, err)
	}
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, &cm); err != nil {
		t.Fatalf("%s: no dispatch config: %v", when, err)
	}
	var cfg a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &cfg); err != nil {
		t.Fatalf("%s: the dispatch config doesn't decode: %v", when, err)
	}
	for _, p := range cfg.Profiles {
		if p.Name == "auditor" && p.DrainingUntil.IsZero() {
			return
		}
	}
	t.Errorf("%s: the dispatch config no longer lists the auditor live: %+v", when, cfg.Profiles)
}

// The profile namespace turning ready partway through a pass (#9533): the
// pass reads it once, so a first answer of absent holds for the whole pass.
// Read again at the fences, the second answer opened the pool gate on a pass
// that had dropped its profiles, and the pool step deleted every warm pool and
// the dispatch config lost its profiles.
func TestAProfileNamespaceTurningReadyMidPassDeletesNoPool(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	flip := &profileNamespaceFlipReader{Reader: c, name: profileNamespaceName(agent), absent: func(read int32) bool { return read == 1 }}
	r.APIReader = flip
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	if flip.reads.Load() == 0 {
		t.Fatal("the pass never read the profile namespace")
	}
	assertProfileWorkHeld(t, ctx, c, agent, "a pass whose first read found the namespace absent")
	if n := flip.reads.Load(); n != 1 {
		t.Errorf("the pass read the profile namespace's readiness %d times, want once", n)
	}
}

// A pass that finds the profile namespace absent throughout holds what is
// there: the pools, their CA bundle and the dispatch config's profiles. Their
// absence from the pass is the namespace's, not theirs.
func TestAnAbsentProfileNamespaceHoldsThePoolsAndTheDispatchConfig(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	r.APIReader = &profileNamespaceFlipReader{Reader: c, name: profileNamespaceName(agent), absent: func(int32) bool { return true }}
	for range 2 {
		_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	}
	assertProfileWorkHeld(t, ctx, c, agent, "passes with the namespace absent")
	// Back, the next pass renders from the profiles as before.
	r.APIReader = c
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "the pass after the namespace is back")
}

// dispatchConfigAbsentSince is the dispatch config's hold annotation, and
// whether it is set.
func dispatchConfigAbsentSince(t *testing.T, ctx context.Context, c client.Client, agent *agentv1alpha1.PlatformAgent) (string, bool) {
	t.Helper()
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, &cm); err != nil {
		t.Fatal(err)
	}
	v, ok := cm.Annotations[profileNamespaceAbsentSinceAnnotation]
	return v, ok
}

// setDispatchConfigAbsentSince writes the hold annotation, as an earlier pass
// (or an earlier operator process) would have.
func setDispatchConfigAbsentSince(t *testing.T, ctx context.Context, c client.Client, agent *agentv1alpha1.PlatformAgent, v string) {
	t.Helper()
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, &cm); err != nil {
		t.Fatal(err)
	}
	base := cm.DeepCopy()
	if cm.Annotations == nil {
		cm.Annotations = map[string]string{}
	}
	cm.Annotations[profileNamespaceAbsentSinceAnnotation] = v
	if err := c.Patch(ctx, &cm, client.MergeFrom(base)); err != nil {
		t.Fatal(err)
	}
}

// assertAuditorDraining fails unless the dispatch config lists the auditor
// draining, with a deadline.
func assertAuditorDraining(t *testing.T, ctx context.Context, c client.Client, agent *agentv1alpha1.PlatformAgent, when string) {
	t.Helper()
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, &cm); err != nil {
		t.Fatal(err)
	}
	var cfg a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &cfg); err != nil {
		t.Fatal(err)
	}
	for _, p := range cfg.Profiles {
		if p.Name == "auditor" && !p.DrainingUntil.IsZero() {
			return
		}
	}
	t.Errorf("%s: the dispatch config doesn't list the auditor draining: %+v", when, cfg.Profiles)
}

func absentReader(c client.Client, agent *agentv1alpha1.PlatformAgent) client.Reader {
	return &profileNamespaceFlipReader{Reader: c, name: profileNamespaceName(agent), absent: func(int32) bool { return true }}
}

// A blip: one pass with the namespace absent holds the config and starts the
// window on it; the namespace back, the window ends, so a later blip gets a
// fresh one, and the config still lists the profile.
func TestAProfileNamespaceBlipStartsAndEndsTheHoldWindow(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	t0 := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	r.profileHoldNow = func() time.Time { return t0 }
	r.APIReader = absentReader(c, agent)
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "the absent pass")
	if v, _ := dispatchConfigAbsentSince(t, ctx, c, agent); v != t0.Format(time.RFC3339) {
		t.Errorf("the absent pass set the window's start to %q, want %q", v, t0.Format(time.RFC3339))
	}
	r.APIReader = c
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "the pass after the namespace is back")
	if v, ok := dispatchConfigAbsentSince(t, ctx, c, agent); ok {
		t.Errorf("the namespace back left the window's start %q on the config", v)
	}
}

// A namespace gone for good: the hold ends at a2aDrainingWindow and the
// profiles drain as for a removal. An operator restarted mid-window (a fresh
// reconciler, the annotation already on the config) continues the same
// window rather than starting it again.
func TestTheDispatchConfigHoldEndsAfterTheWindowAcrossARestart(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	t0 := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	start := t0.Format(time.RFC3339)
	r.profileHoldNow = func() time.Time { return t0 }
	r.APIReader = absentReader(c, agent)
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "the first absent pass")

	restarted := &PlatformAgentReconciler{Client: c, APIReader: absentReader(c, agent), Scheme: r.Scheme,
		profileHoldNow: func() time.Time { return t0.Add(a2aDrainingWindow - time.Minute) }}
	_, _ = restarted.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "a restarted operator's pass inside the window")
	if v, _ := dispatchConfigAbsentSince(t, ctx, c, agent); v != start {
		t.Errorf("the restarted operator moved the window's start to %q, want %q", v, start)
	}

	restarted.profileHoldNow = func() time.Time { return t0.Add(a2aDrainingWindow + time.Minute) }
	_, _ = restarted.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertAuditorDraining(t, ctx, c, agent, "a pass past the window")
	if err := c.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profilePoolName("auditor", agentv1alpha1.AgentProfileTierRead)}, &appsv1.Deployment{}); err != nil {
		t.Errorf("past the window the pool hold still stands (the not-ready gate), but the pool is gone: %v", err)
	}
}

// A malformed or future window start is read as now and rewritten to it,
// never as a hold without end.
func TestABadHoldWindowStartIsTakenAsNow(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	t0 := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	r.profileHoldNow = func() time.Time { return t0 }
	r.APIReader = absentReader(c, agent)
	for _, bad := range []string{"not-a-time", t0.Add(24 * time.Hour).Format(time.RFC3339)} {
		setDispatchConfigAbsentSince(t, ctx, c, agent, bad)
		_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
		if v, _ := dispatchConfigAbsentSince(t, ctx, c, agent); v != t0.Format(time.RFC3339) {
			t.Errorf("window start %q: the pass left %q, want now (%s)", bad, v, t0.Format(time.RFC3339))
		}
		assertProfileWorkHeld(t, ctx, c, agent, "a pass over window start "+bad)
	}
	// And the window then runs from now: just short of it still holds, and
	// past it the profiles drain.
	r.profileHoldNow = func() time.Time { return t0.Add(a2aDrainingWindow - time.Second) }
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "just inside the window started now")
	r.profileHoldNow = func() time.Time { return t0.Add(a2aDrainingWindow) }
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertAuditorDraining(t, ctx, c, agent, "at the end of the window started now")
}

// dispatchConfigEntry is the dispatch config's entry for a profile, if any.
func dispatchConfigEntry(t *testing.T, ctx context.Context, c client.Client, agent *agentv1alpha1.PlatformAgent, name string) (a2aDispatchProfile, bool) {
	t.Helper()
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, &cm); err != nil {
		t.Fatal(err)
	}
	var cfg a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &cfg); err != nil {
		t.Fatal(err)
	}
	for _, p := range cfg.Profiles {
		if p.Name == name {
			return p, true
		}
	}
	return a2aDispatchProfile{}, false
}

// A hold keeps only what the absence takes. A profile removed while the
// namespace reads absent drains as on any pass, and the one still bound stays
// live: the hold renders the config from the bound profiles, not the applied
// copy.
func TestAProfileRemovedDuringAHoldDrains(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixtureOf(t, "auditor", "keeper")
	if _, ok := dispatchConfigEntry(t, ctx, c, agent, "keeper"); !ok {
		t.Fatal("the fixture's config doesn't list the keeper")
	}
	r.APIReader = absentReader(c, agent)
	if err := c.Delete(ctx, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: "auditor"}}); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	}
	assertAuditorDraining(t, ctx, c, agent, "the removed profile during a hold")
	if keeper, ok := dispatchConfigEntry(t, ctx, c, agent, "keeper"); !ok || !keeper.DrainingUntil.IsZero() {
		t.Errorf("the profile still bound left the held config or drains: %+v (listed %v)", keeper, ok)
	}
}

// A profile narrowed while the namespace reads absent reaches the held
// config with its current settings.
func TestAProfileNarrowedDuringAHoldReachesTheConfig(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	if before, _ := dispatchConfigEntry(t, ctx, c, agent, "auditor"); before.Concurrency != 2 {
		t.Fatalf("the fixture's auditor runs %d at once, want 2", before.Concurrency)
	}
	r.APIReader = absentReader(c, agent)
	var p agentv1alpha1.AgentProfile
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: "auditor"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.Concurrency = 1
	if err := c.Update(ctx, &p); err != nil {
		t.Fatal(err)
	}
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	assertProfileWorkHeld(t, ctx, c, agent, "a narrowed profile's held pass")
	if after, _ := dispatchConfigEntry(t, ctx, c, agent, "auditor"); after.Concurrency != 1 {
		t.Errorf("the held config runs the auditor %d at once, want the narrowed 1", after.Concurrency)
	}
}

// failingCredsReader fails the read of the bus credentials Secret, the first
// fallible step of a pass after the profile namespace read.
type failingCredsReader struct {
	client.Reader
	name string
}

func (f *failingCredsReader) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if _, ok := obj.(*corev1.Secret); ok && key.Name == f.name {
		return fmt.Errorf("the API server timed out")
	}
	return f.Reader.Get(ctx, key, obj, opts...)
}

// A pass that reads the namespace present ends any recorded window even when
// it stops before the dispatcher step, so a stale start can't cut a later
// absence's window short.
func TestAPresentPassThatStopsEarlyStillEndsTheHoldWindow(t *testing.T) {
	ctx, r, c, agent := profileNamespaceSnapshotFixture(t)
	t0 := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	r.profileHoldNow = func() time.Time { return t0 }
	setDispatchConfigAbsentSince(t, ctx, c, agent, t0.Add(-10*time.Hour).Format(time.RFC3339))
	r.APIReader = &failingCredsReader{Reader: c, name: a2aCredsSecretName(agent)}
	if _, err := r.reconcileA2A(ctx, agent, homeChannelRecord{}); err == nil {
		t.Fatal("the pass didn't stop at the credentials read")
	}
	if v, ok := dispatchConfigAbsentSince(t, ctx, c, agent); ok {
		t.Errorf("a present pass that stopped early left the window's start %q", v)
	}
	r.APIReader = absentReader(c, agent)
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	if v, _ := dispatchConfigAbsentSince(t, ctx, c, agent); v != t0.Format(time.RFC3339) {
		t.Errorf("the next absence's window starts %q, want now (%s)", v, t0.Format(time.RFC3339))
	}
	assertProfileWorkHeld(t, ctx, c, agent, "the absence after the stale start was cleared")
}

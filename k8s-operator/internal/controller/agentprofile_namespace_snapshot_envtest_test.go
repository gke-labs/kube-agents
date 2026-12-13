package controller

import (
	"context"
	"encoding/json"
	"sync/atomic"
	"testing"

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
	p := testAgentProfile(agent.Namespace, "auditor", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	})
	p.ResourceVersion, p.Generation, p.UID = "", 0, ""
	if err := c.Create(ctx, &p); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, APIReader: c, Scheme: scheme}
	// The first pass renders the stack (the CA bundle among it); the bus
	// never loads the profile here, so the dispatcher's own step takes it
	// live, as a pass on a running install would have, and the next full
	// pass keeps it.
	_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
	profiles, err := boundAgentProfiles(ctx, c, agent, false)
	if err != nil || len(profiles) != 1 {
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

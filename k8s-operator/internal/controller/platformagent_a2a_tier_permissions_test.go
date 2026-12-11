package controller

import (
	"context"
	"encoding/json"
	"path/filepath"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The tiers-file fixtures the other modules read. tiers.json is what
// capability.ParseTierFile must keep accepting (a2a/capability's
// TestTheOperatorsTiersFileStillParses reads it); tier-permissions.json is
// the contract the broker builds against (#9367).
var (
	operatorTiersFixture           = filepath.Join("..", "..", "..", "a2a", "capability", "testdata", "operator-tiers.json")
	operatorTierPermissionsFixture = filepath.Join("..", "..", "..", "agents", "platform", "scripts", "testdata", "operator-tier-permissions.json")
)

func tierWithPermissions(name string, rules ...agentv1alpha1.TierRule) agentv1alpha1.Tier {
	t := testTier(name, agentv1alpha1.TierModeInteractive)
	t.Spec.Permissions = &agentv1alpha1.TierPermissions{Kubernetes: &agentv1alpha1.TierKubernetesPermissions{Rules: rules}}
	return t
}

func sreRules() []agentv1alpha1.TierRule {
	return []agentv1alpha1.TierRule{
		{APIGroups: []string{"apps", ""}, Resources: []string{"pods", "deployments", "pods/log"}, Verbs: []string{"list", "get"}},
		{APIGroups: []string{""}, Resources: []string{"events"}, Verbs: []string{"watch", "list", "list"}},
	}
}

// fixtureTiers is the set both fixtures are rendered from: a tier with
// permissions, one without, and an unattended tier.
func fixtureTiers() []agentv1alpha1.Tier {
	return []agentv1alpha1.Tier{
		tierWithPermissions("sre", sreRules()...),
		testTier("oncall", agentv1alpha1.TierModeInteractive),
		testTier("nightly", agentv1alpha1.TierModeUnattended),
		tierWithPermissions("auditor", agentv1alpha1.TierRule{
			APIGroups: []string{"rbac.authorization.k8s.io"}, Resources: []string{"roles"}, ResourceNames: []string{"b", "a"}, Verbs: []string{"get"},
		}),
	}
}

// TestTheTiersFileIsUnchangedByPermissions: a tier's permissions never reach
// tiers.json, which stays byte-for-byte what it is without them, since
// capability.ParseTierFile refuses unknown fields. They go to their own key.
func TestTheTiersFileIsUnchangedByPermissions(t *testing.T) {
	agent := a2aTestAgent()
	with, err := buildA2ATiersConfigMap(agent, fixtureTiers())
	if err != nil {
		t.Fatal(err)
	}
	var plain []agentv1alpha1.Tier
	for _, tier := range fixtureTiers() {
		tier.Spec.Permissions = nil
		plain = append(plain, tier)
	}
	without, err := buildA2ATiersConfigMap(agent, plain)
	if err != nil {
		t.Fatal(err)
	}
	if with.Data[a2aTiersKey] != without.Data[a2aTiersKey] {
		t.Fatalf("tiers.json changed with permissions:\n%s\nwithout:\n%s", with.Data[a2aTiersKey], without.Data[a2aTiersKey])
	}
	if _, ok := without.Data[a2aTierPermissionsKey]; ok {
		t.Errorf("an install where no tier sets permissions renders %s", a2aTierPermissionsKey)
	}
	if _, ok := with.Data[a2aTierPermissionsKey]; !ok {
		t.Errorf("tiers with permissions render no %s", a2aTierPermissionsKey)
	}
	checkFixture(t, operatorTiersFixture, with.Data[a2aTiersKey])
	checkFixture(t, operatorTierPermissionsFixture, with.Data[a2aTierPermissionsKey])
}

// TestTheTierPermissionsFileIsCanonical: only tiers that set permissions are
// listed, sorted by name, each with its rules in one order (lists sorted and
// deduplicated) and the hash of that order. The same rules written in
// another order hash the same; different rules don't.
func TestTheTierPermissionsFileIsCanonical(t *testing.T) {
	agent := a2aTestAgent()
	gone := tierWithPermissions("gone", sreRules()...)
	gone.DeletionTimestamp = &metav1.Time{Time: time.Now()}
	cm, err := buildA2ATiersConfigMap(agent, append(fixtureTiers(), gone))
	if err != nil {
		t.Fatal(err)
	}
	var f a2aTierPermissionsFile
	if err := json.Unmarshal([]byte(cm.Data[a2aTierPermissionsKey]), &f); err != nil {
		t.Fatal(err)
	}
	if len(f.Tiers) != 2 || f.Tiers[0].Name != "auditor" || f.Tiers[1].Name != "sre" {
		t.Fatalf("tiers = %+v, want auditor then sre (no oncall, nightly or gone)", f.Tiers)
	}
	sre := f.Tiers[1]
	// Sorted by each rule's JSON, so `["","apps"]` comes before `[""]`.
	want := []a2aTierRule{
		{APIGroups: []string{"", "apps"}, Resources: []string{"deployments", "pods", "pods/log"}, Verbs: []string{"get", "list"}},
		{APIGroups: []string{""}, Resources: []string{"events"}, Verbs: []string{"list", "watch"}},
	}
	gotRaw, _ := json.Marshal(sre.Kubernetes.Rules)
	wantRaw, _ := json.Marshal(want)
	if string(gotRaw) != string(wantRaw) {
		t.Errorf("sre's rules = %s, want %s", gotRaw, wantRaw)
	}
	if sre.Hash != tierRulesHash(want) {
		t.Errorf("sre's hash = %s, want the hash of its canonical rules", sre.Hash)
	}
	reordered := sreRules()
	reordered[0], reordered[1] = reordered[1], reordered[0]
	if got := tierRulesHash(canonicalTierRules(reordered)); got != sre.Hash {
		t.Errorf("the same rules in another order hash %s, want %s", got, sre.Hash)
	}
	narrower := sreRules()[:1]
	if got := tierRulesHash(canonicalTierRules(narrower)); got == sre.Hash {
		t.Error("different rules hash the same")
	}
}

// TestEachTierRendersAClusterRoleAndNoBinding: <agent>-tier-rbac carries one
// ClusterRole per tier with permissions, its rules the canonical ones and
// the hash annotated, and no binding: phase one binds nothing.
func TestEachTierRendersAClusterRoleAndNoBinding(t *testing.T) {
	agent := a2aTestAgent()
	entries := tierPermissionsEntries(fixtureTiers())
	cm, err := buildTierRBACConfigMap(agent, entries)
	if err != nil {
		t.Fatal(err)
	}
	if len(cm.Data) != 2 {
		t.Fatalf("keys = %v, want auditor.yaml and sre.yaml", cm.Data)
	}
	for _, e := range entries {
		raw := cm.Data[e.Name+".yaml"]
		var role rbacv1.ClusterRole
		if err := yaml.UnmarshalStrict([]byte(raw), &role); err != nil {
			t.Fatalf("%s.yaml: %v\n%s", e.Name, err, raw)
		}
		if role.Kind != "ClusterRole" || role.Name != tierRBACClusterRolePrefix+e.Name {
			t.Errorf("%s.yaml is %s %s, want ClusterRole %s", e.Name, role.Kind, role.Name, tierRBACClusterRolePrefix+e.Name)
		}
		if role.Annotations[tierPermissionsHashAnnotation] != e.Hash {
			t.Errorf("%s's ClusterRole hash = %q, want %q", e.Name, role.Annotations[tierPermissionsHashAnnotation], e.Hash)
		}
		if len(role.Rules) != len(e.Kubernetes.Rules) {
			t.Fatalf("%s's ClusterRole has %d rules, want %d", e.Name, len(role.Rules), len(e.Kubernetes.Rules))
		}
		for i, r := range role.Rules {
			c := e.Kubernetes.Rules[i]
			if !equalStrings(r.APIGroups, c.APIGroups) || !equalStrings(r.Resources, c.Resources) ||
				!equalStrings(r.ResourceNames, c.ResourceNames) || !equalStrings(r.Verbs, c.Verbs) {
				t.Errorf("%s rule %d = %+v, want %+v", e.Name, i, r, c)
			}
		}
	}
	if cm, err := buildTierRBACConfigMap(agent, nil); err != nil || cm != nil {
		t.Errorf("no tier with permissions renders %v, %v; want no ConfigMap", cm, err)
	}
}

func equalStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// TestTheTierRBACConfigMapFollowsTheTiers: the reconcile writes the bundle
// when a tier sets permissions and removes it once none does.
func TestTheTierRBACConfigMapFollowsTheTiers(t *testing.T) {
	agent := a2aTestAgent()
	r, c, _ := a2aGateTestReconciler(t, agent)
	ctx := context.Background()
	key := client.ObjectKey{Namespace: agent.Namespace, Name: tierRBACName(agent)}

	if err := r.applyTierRBAC(ctx, agent, []agentv1alpha1.Tier{testTier("oncall", agentv1alpha1.TierModeInteractive)}); err != nil {
		t.Fatal(err)
	}
	if err := c.Get(ctx, key, &corev1.ConfigMap{}); !apierrors.IsNotFound(err) {
		t.Fatalf("with no tier setting permissions the bundle = %v, want none", err)
	}
	if err := r.applyTierRBAC(ctx, agent, fixtureTiers()); err != nil {
		t.Fatal(err)
	}
	var got corev1.ConfigMap
	if err := c.Get(ctx, key, &got); err != nil {
		t.Fatalf("the bundle after a tier set permissions: %v", err)
	}
	if len(got.Data) != 2 || len(got.OwnerReferences) != 1 || got.OwnerReferences[0].Name != agent.Name {
		t.Errorf("bundle = data %v owners %v, want 2 keys owned by the agent", got.Data, got.OwnerReferences)
	}
	if err := r.applyTierRBAC(ctx, agent, nil); err != nil {
		t.Fatal(err)
	}
	if err := c.Get(ctx, key, &corev1.ConfigMap{}); !apierrors.IsNotFound(err) {
		t.Fatalf("after the last tier dropped its permissions the bundle = %v, want it deleted", err)
	}
}

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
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

// fixtureTiers is the set the fixtures are rendered from: two tiers with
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

// bigTier is a tier whose rules render to about n bytes.
func bigTier(name string, n int) agentv1alpha1.Tier {
	var names []string
	for i := 0; len(strings.Join(names, "")) < n; i++ {
		names = append(names, fmt.Sprintf("%s-%06d-%s", name, i, strings.Repeat("x", 200)))
	}
	var rules []agentv1alpha1.TierRule
	for len(names) > 0 {
		k := min(32, len(names))
		rules = append(rules, agentv1alpha1.TierRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, ResourceNames: names[:k], Verbs: []string{"get"}})
		names = names[k:]
	}
	return tierWithPermissions(name, rules...)
}

// TestTheTiersFileIsUnchangedByPermissions: a tier's permissions never reach
// the tiers ConfigMap, which stays byte-for-byte what it is without them,
// since capability.ParseTierFile refuses unknown fields. They go to a
// ConfigMap of their own, rendered only while some tier sets them.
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
	if len(with.Data) != 1 || with.Data[a2aTiersKey] != without.Data[a2aTiersKey] {
		t.Fatalf("the tiers ConfigMap changed with permissions:\n%v\nwithout:\n%v", with.Data, without.Data)
	}
	entries, _ := tierPermissionsEntries(agent.Namespace, plain)
	if cm, err := buildA2ATierPermissionsConfigMap(agent, entries); err != nil || cm != nil {
		t.Errorf("no tier with permissions renders %v, %v; want no ConfigMap", cm, err)
	}
	entries, _ = tierPermissionsEntries(agent.Namespace, fixtureTiers())
	perms, err := buildA2ATierPermissionsConfigMap(agent, entries)
	if err != nil || perms == nil || perms.Name != a2aTierPermissionsName(agent) {
		t.Fatalf("tiers with permissions render %v, %v; want %s", perms, err, a2aTierPermissionsName(agent))
	}
	checkFixture(t, operatorTiersFixture, with.Data[a2aTiersKey])
	checkFixture(t, operatorTierPermissionsFixture, perms.Data[a2aTierPermissionsKey])
}

// TestTheTierPermissionsFileIsCanonical: only tiers that set permissions are
// listed, sorted by name, each with its rules in one order (lists sorted and
// deduplicated) and the hash of that order. The same rules written in
// another order hash the same; different rules don't.
func TestTheTierPermissionsFileIsCanonical(t *testing.T) {
	agent := a2aTestAgent()
	gone := tierWithPermissions("gone", sreRules()...)
	gone.DeletionTimestamp = &metav1.Time{Time: time.Now()}
	entries, denied := tierPermissionsEntries(agent.Namespace, append(fixtureTiers(), gone))
	if len(denied) != 0 {
		t.Fatalf("denied %v, want none", denied)
	}
	cm, err := buildA2ATierPermissionsConfigMap(agent, entries)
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
	if sre.Hash != tierRulesHash(want) || sre.Error != "" {
		t.Errorf("sre = hash %s error %q, want the hash of its canonical rules and no error", sre.Hash, sre.Error)
	}
	reordered := sreRules()
	reordered[0], reordered[1] = reordered[1], reordered[0]
	if got := tierRulesHash(canonicalTierRules(reordered)); got != sre.Hash {
		t.Errorf("the same rules in another order hash %s, want %s", got, sre.Hash)
	}
	if got := tierRulesHash(canonicalTierRules(sreRules()[:1])); got == sre.Hash {
		t.Error("different rules hash the same")
	}
}

// TestEachTierRendersAClusterRoleAndNoBinding: <agent>-tier-rbac carries one
// ClusterRole per tier with permissions, named for the install's namespace
// and the tier, its rules the canonical ones and the hash annotated, and no
// binding: phase one binds nothing.
func TestEachTierRendersAClusterRoleAndNoBinding(t *testing.T) {
	agent := a2aTestAgent()
	entries, _ := tierPermissionsEntries(agent.Namespace, fixtureTiers())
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
		wantName := "kubeagents-tier." + agent.Namespace + "." + e.Name
		if role.Kind != "ClusterRole" || role.Name != wantName {
			t.Errorf("%s.yaml is %s %s, want ClusterRole %s", e.Name, role.Kind, role.Name, wantName)
		}
		if role.Labels[tierPermissionsTierLabel] != e.Name {
			t.Errorf("%s's ClusterRole tier label = %q, want %q", e.Name, role.Labels[tierPermissionsTierLabel], e.Name)
		}
		if role.Annotations[tierPermissionsHashAnnotation] != e.Hash {
			t.Errorf("%s's ClusterRole hash = %q, want %q", e.Name, role.Annotations[tierPermissionsHashAnnotation], e.Hash)
		}
		gotRaw, _ := json.Marshal(role.Rules)
		var want []rbacv1.PolicyRule
		for _, r := range e.Kubernetes.Rules {
			want = append(want, rbacv1.PolicyRule{APIGroups: r.APIGroups, Resources: r.Resources, ResourceNames: r.ResourceNames, Verbs: r.Verbs})
		}
		wantRaw, _ := json.Marshal(want)
		if string(gotRaw) != string(wantRaw) {
			t.Errorf("%s's rules = %s, want %s", e.Name, gotRaw, wantRaw)
		}
	}
	if cm, err := buildTierRBACConfigMap(agent, nil); err != nil || cm != nil {
		t.Errorf("no tier with permissions renders %v, %v; want no ConfigMap", cm, err)
	}
}

// TestTiersPastTheBudgetRenderDenyAll: tiers are taken in name order until
// the budget is spent. Tiers that each fit alone but together don't: the
// ones past the budget render with no rules and an error, get no ClusterRole,
// and the condition names them. Both ConfigMaps stay under 1 MiB.
func TestTiersPastTheBudgetRenderDenyAll(t *testing.T) {
	agent := a2aTestAgent()
	// Each tier costs a little under a quarter of the budget once rendered
	// (quotes, indentation and YAML add about 7% to the raw names), so four
	// fit and the fifth doesn't.
	var tiers []agentv1alpha1.Tier
	for _, name := range []string{"e", "a", "d", "c", "b"} {
		tiers = append(tiers, bigTier(name, tierPermissionsBudget*10/46))
	}
	for _, tier := range tiers[:1] {
		entries, _ := tierPermissionsEntries(agent.Namespace, []agentv1alpha1.Tier{tier})
		if c := tierPermissionsCost(agent.Namespace, entries[0]); c >= tierPermissionsBudget/4 || c*5 <= tierPermissionsBudget {
			t.Fatalf("a test tier costs %d, want between a fifth and a quarter of %d", c, tierPermissionsBudget)
		}
	}
	entries, denied := tierPermissionsEntries(agent.Namespace, tiers)
	if strings.Join(denied, ",") != "e" {
		t.Fatalf("denied %v, want only e (a-d fit, in name order)", denied)
	}
	for _, e := range entries {
		if (e.Error != "") != (e.Name == "e") {
			t.Errorf("tier %s: error %q", e.Name, e.Error)
		}
	}
	last := entries[len(entries)-1]
	if last.Name != "e" || len(last.Kubernetes.Rules) != 0 || last.Error == "" {
		t.Errorf("e = %+v, want no rules and an error", last)
	}
	perms, err := buildA2ATierPermissionsConfigMap(agent, entries)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(perms.Data[a2aTierPermissionsKey], `"rules": []`) {
		t.Error("the deny-all tier's rules aren't an empty list in tier-permissions.json")
	}
	bundle, err := buildTierRBACConfigMap(agent, entries)
	if err != nil {
		t.Fatal(err)
	}
	// The deny-all tier keeps its key, as a ClusterRole with no rules, so a
	// bundle applied without pruning overwrites a role applied earlier.
	if len(bundle.Data) != 5 {
		t.Errorf("bundle keys = %d, want a-e", len(bundle.Data))
	}
	var denyRole rbacv1.ClusterRole
	if err := yaml.UnmarshalStrict([]byte(bundle.Data["e.yaml"]), &denyRole); err != nil {
		t.Fatal(err)
	}
	if denyRole.Name != "kubeagents-tier."+agent.Namespace+".e" || len(denyRole.Rules) != 0 || denyRole.Annotations[tierPermissionsHashAnnotation] != last.Hash {
		t.Errorf("e's ClusterRole = %s with %d rules and hash %q, want the same name with no rules and the deny-all hash", denyRole.Name, len(denyRole.Rules), denyRole.Annotations[tierPermissionsHashAnnotation])
	}
	for _, cm := range []*corev1.ConfigMap{perms, bundle} {
		size := 0
		for k, v := range cm.Data {
			size += len(k) + len(v)
		}
		if size >= 1<<20 {
			t.Errorf("%s is %d bytes, over a ConfigMap's 1 MiB", cm.Name, size)
		}
	}
	if c := wantTierPermissionsCondition(agent, len(entries), denied); c == nil || c.Status != metav1.ConditionFalse || c.Reason != tierPermissionsOverBudget || !strings.Contains(c.Message, "tier(s) e render deny-all") {
		t.Errorf("condition = %+v, want False OverBudget naming e", c)
	}
	if c := wantTierPermissionsCondition(agent, 2, nil); c == nil || c.Status != metav1.ConditionTrue {
		t.Errorf("condition with every tier rendered = %+v, want True", c)
	}
	if c := wantTierPermissionsCondition(agent, 0, nil); c != nil {
		t.Errorf("condition with no tier setting permissions = %+v, want removed", c)
	}
}

// TestTheTierPermissionConfigMapsFollowTheTiers: the reconcile writes both
// ConfigMaps when a tier sets permissions and removes them once none does.
// With Tiers unreadable it leaves them alone, since an empty list would read
// as every tier dropping its narrowing. It never deletes a ConfigMap of that
// name the agent doesn't own.
func TestTheTierPermissionConfigMapsFollowTheTiers(t *testing.T) {
	agent := a2aTestAgent()
	r, c, _ := a2aGateTestReconciler(t, agent)
	ctx := context.Background()
	keys := []client.ObjectKey{
		{Namespace: agent.Namespace, Name: a2aTierPermissionsName(agent)},
		{Namespace: agent.Namespace, Name: tierRBACName(agent)},
	}
	present := func() []bool {
		var out []bool
		for _, k := range keys {
			err := c.Get(ctx, k, &corev1.ConfigMap{})
			if err != nil && !apierrors.IsNotFound(err) {
				t.Fatal(err)
			}
			out = append(out, err == nil)
		}
		return out
	}
	if _, err := r.applyTierPermissions(ctx, agent, []agentv1alpha1.Tier{testTier("oncall", agentv1alpha1.TierModeInteractive)}); err != nil {
		t.Fatal(err)
	}
	if got := present(); got[0] || got[1] {
		t.Fatalf("with no tier setting permissions, present = %v, want neither", got)
	}
	if _, err := r.applyTierPermissions(ctx, agent, fixtureTiers()); err != nil {
		t.Fatal(err)
	}
	if got := present(); !got[0] || !got[1] {
		t.Fatalf("after a tier set permissions, present = %v, want both", got)
	}
	// Tiers unreadable: applyA2ATiers lists nothing and must leave both.
	r.Client = &listFailsOnTiers{Client: c}
	r.tiersUnreadable = true
	outcome, err := r.applyA2ATiers(ctx, agent, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := present(); !got[0] || !got[1] {
		t.Fatalf("with Tiers unreadable, present = %v, want both kept", got)
	}
	if outcome.decided {
		t.Error("with Tiers unreadable, the pass decided the condition; it must leave it as it is")
	}
	r.Client, r.tiersUnreadable = c, false
	if _, err := r.applyTierPermissions(ctx, agent, nil); err != nil {
		t.Fatal(err)
	}
	if got := present(); got[0] || got[1] {
		t.Fatalf("after the last tier dropped its permissions, present = %v, want neither", got)
	}
	// A ConfigMap of that name the agent doesn't own is left alone.
	mustCreate(ctx, t, c, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: tierRBACName(agent), Namespace: agent.Namespace}})
	if _, err := r.applyTierPermissions(ctx, agent, nil); err != nil {
		t.Fatal(err)
	}
	if got := present(); !got[1] {
		t.Fatal("deleted a ConfigMap the agent doesn't own")
	}
}

// TestTheTierPermissionsConditionMovesOnASettledCR: a Tier edit changes no
// other status field, so updateStatusReady's early return has to count the
// condition, or a settled install never writes it. Settles first, then moves
// only the tier outcome, and reads the persisted CR, as
// TestTheVerifierConditionMovesOnASettledCR does.
func TestTheTierPermissionsConditionMovesOnASettledCR(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := splitReadinessNextAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1),
			credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1),
			a2aCallout(agent, 1), a2aProvisionJob(agent, true), a2aVerifierWorkload(agent, 1)).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	state := a2aStateFrom(t, ctx, r, agent)

	settle := func(outcome tierPermissionsOutcome) {
		t.Helper()
		state.tierPermissions = outcome
		if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), state); err != nil {
			t.Fatal(err)
		}
	}
	persisted := func() *metav1.Condition {
		t.Helper()
		live := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), live); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(live.Status.Conditions, tierPermissionsRenderedCondition)
	}

	none := tierPermissionsOutcome{decided: true}
	settle(none)
	settle(none)
	if meta.FindStatusCondition(agent.Status.Conditions, "Ready") == nil {
		t.Fatal("precondition: the CR did not settle with a Ready condition, so the early return is not reachable")
	}
	if persisted() != nil {
		t.Fatal("precondition: no tier sets permissions, so no condition")
	}

	overBudget := tierPermissionsOutcome{condition: wantTierPermissionsCondition(agent, 5, []string{"e"}), decided: true}
	settle(overBudget)
	if c := persisted(); c == nil || c.Reason != tierPermissionsOverBudget {
		t.Fatalf("a tier went over the budget on a settled CR and the persisted condition is %+v, want OverBudget: the early return skipped the write", c)
	}
	allRendered := tierPermissionsOutcome{condition: wantTierPermissionsCondition(agent, 5, nil), decided: true}
	settle(allRendered)
	if c := persisted(); c == nil || c.Reason != tierPermissionsAllRendered {
		t.Fatalf("the persisted condition is %+v after every tier fit again, want AllRendered", c)
	}
	// Tiers unreadable: the pass decides nothing and the condition stays.
	settle(tierPermissionsOutcome{})
	if c := persisted(); c == nil || c.Reason != tierPermissionsAllRendered {
		t.Fatalf("with Tiers unreadable the persisted condition is %+v, want it kept", c)
	}
	settle(none)
	if c := persisted(); c != nil {
		t.Fatalf("the last tier dropped its permissions and the persisted condition is %+v, want removed", c)
	}
}

// A Tier every other reader skips (tierSkipReason) renders nothing: not a
// legacy name, and not a built-in name at the wrong mode. The built-in read
// tier at its own mode renders as any other.
func TestATierOtherReadersSkipRendersNoPermissions(t *testing.T) {
	agent := a2aTestAgent()
	unattendedRead := tierWithPermissions("read", sreRules()...)
	unattendedRead.Spec.Mode = agentv1alpha1.TierModeUnattended
	tiers := []agentv1alpha1.Tier{
		tierWithPermissions("cluster-admin", sreRules()...),
		tierWithPermissions("developer-team", sreRules()...),
		unattendedRead,
		tierWithPermissions("sre", sreRules()...),
	}
	entries, denied := tierPermissionsEntries(agent.Namespace, tiers)
	if len(entries) != 1 || entries[0].Name != "sre" || len(denied) != 0 {
		t.Errorf("entries = %+v, denied = %v, want sre alone", entries, denied)
	}
	entries, _ = tierPermissionsEntries(agent.Namespace, []agentv1alpha1.Tier{tierWithPermissions("read", sreRules()...)})
	if len(entries) != 1 || entries[0].Name != "read" {
		t.Errorf("the built-in read tier at its own mode: entries = %+v, want it rendered", entries)
	}
}

// Deny-all entries past the budget aren't charged against it, so the file has
// a cap of its own: past it the render fails with an error naming the count,
// not at the ConfigMap's 1 MiB with an opaque apply error.
func TestTheTierPermissionsFileHasACap(t *testing.T) {
	agent := a2aTestAgent()
	var entries []a2aTierPermissionsEntry
	for i := range 5000 {
		entries = append(entries, a2aTierPermissionsEntry{
			Name: fmt.Sprintf("tier-%04d", i), Hash: tierRulesHash([]a2aTierRule{}),
			Error:      "its rules don't fit the space left for tier permissions, so it renders with none",
			Kubernetes: a2aTierKubernetesRules{Rules: []a2aTierRule{}},
		})
	}
	if _, err := buildA2ATierPermissionsConfigMap(agent, entries); err == nil || !strings.Contains(err.Error(), "5000 tiers") {
		t.Errorf("a file over the cap: err = %v, want one naming the 5000 tiers", err)
	}
	if _, err := buildA2ATierPermissionsConfigMap(agent, entries[:100]); err != nil {
		t.Errorf("a file under the cap: %v", err)
	}
}

// A rule given twice is one rule in the file, with the hash of one: rules are
// listType=atomic, so the CRD lets a tier repeat one.
func TestARepeatedRuleRendersOnce(t *testing.T) {
	agent := a2aTestAgent()
	rule := agentv1alpha1.TierRule{APIGroups: []string{""}, Resources: []string{"pods"}, Verbs: []string{"get"}}
	once, _ := tierPermissionsEntries(agent.Namespace, []agentv1alpha1.Tier{tierWithPermissions("sre", rule)})
	twice, _ := tierPermissionsEntries(agent.Namespace, []agentv1alpha1.Tier{tierWithPermissions("sre", rule, rule)})
	if len(twice[0].Kubernetes.Rules) != 1 {
		t.Errorf("a rule given twice renders %d rules, want 1", len(twice[0].Kubernetes.Rules))
	}
	if twice[0].Hash != once[0].Hash {
		t.Errorf("a rule given twice hashes %s, want %s as given once", twice[0].Hash, once[0].Hash)
	}
}

// failsOnConfigMap refuses writes of the ConfigMap called name.
type failsOnConfigMap struct {
	client.Client
	name string
}

func (c *failsOnConfigMap) Patch(ctx context.Context, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
	if _, ok := obj.(*corev1.ConfigMap); ok && obj.GetName() == c.name {
		return apierrors.NewForbidden(schema.GroupResource{Resource: "configmaps"}, c.name, errors.New("refused by a test webhook"))
	}
	return c.Client.Patch(ctx, obj, patch, opts...)
}

func (c *failsOnConfigMap) Create(ctx context.Context, obj client.Object, opts ...client.CreateOption) error {
	if _, ok := obj.(*corev1.ConfigMap); ok && obj.GetName() == c.name {
		return apierrors.NewForbidden(schema.GroupResource{Resource: "configmaps"}, c.name, errors.New("refused by a test webhook"))
	}
	return c.Client.Create(ctx, obj, opts...)
}

// A tier permissions render that fails stays inside tier permissions: the
// tiers file is still applied, the pass goes on (no error), and the condition
// is False/RenderFailed with the cause.
func TestAFailedTierPermissionsRenderDoesNotStopTheReconcile(t *testing.T) {
	agent := a2aTestAgent()
	r, c, _ := a2aGateTestReconciler(t, agent)
	ctx := context.Background()
	for _, tier := range fixtureTiers() {
		tier := tier
		mustCreate(ctx, t, c, &tier)
	}
	r.Client = &failsOnConfigMap{Client: c, name: a2aTierPermissionsName(agent)}
	outcome, err := r.applyA2ATiers(ctx, agent, nil)
	if err != nil {
		t.Fatalf("a refused tier permissions write failed the pass: %v", err)
	}
	if !outcome.decided || outcome.condition == nil || outcome.condition.Status != metav1.ConditionFalse ||
		outcome.condition.Reason != tierPermissionsRenderFailed || !strings.Contains(outcome.condition.Message, "refused by a test webhook") {
		t.Errorf("outcome = %+v, want a decided False RenderFailed condition naming the cause", outcome)
	}
	if err := c.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aTiersName(agent)}, &corev1.ConfigMap{}); err != nil {
		t.Errorf("the tiers file wasn't applied: %v", err)
	}
}

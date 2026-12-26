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
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	apivalidation "k8s.io/apimachinery/pkg/api/validation"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The minter policy ConfigMap near and past the API server's size limits
// (#9647). Every repository here is synthetic, and content is compared by
// hash, never printed.

const minterLimitOrg = "limit-org"

// minterLimitTinyTemplate is the smallest base template the sync renders:
// one scope, one repository line. With long repository names it reaches the
// annotation limit before the data limit.
const minterLimitTinyTemplate = `version: 'minty.abcxyz.dev/v2'
scope:
  platform-agent-scope:
    repositories:
      - 'x'
`

func minterLimitAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: minterLimitOrg}},
			},
		},
	}
}

// minterLimitRepos is n synthetic repository names, from first, padded to
// width characters where width is above the natural length.
func minterLimitRepos(first, n, width int) []string {
	names := make([]string, 0, n)
	for i := first; i < first+n; i++ {
		name := fmt.Sprintf("repo-%05d", i)
		if pad := width - len(name); pad > 0 {
			name += "-" + strings.Repeat("a", pad-1)
		}
		names = append(names, name)
	}
	return names
}

func minterLimitList(t *testing.T, names []string) string {
	t.Helper()
	entries := make([]map[string]string, 0, len(names))
	for _, name := range names {
		entries = append(entries, map[string]string{
			"type": string(agentv1alpha1.GitProviderGitHub),
			"url":  "https://github.com/" + minterLimitOrg + "/" + name,
		})
	}
	body, err := json.Marshal(entries)
	if err != nil {
		t.Fatalf("building the repository list: %v", err)
	}
	return string(body)
}

// minterLimitSync runs one sync against a fake client holding cm and returns
// the stored ConfigMap after it.
func minterLimitSync(t *testing.T, cm *corev1.ConfigMap, managed []string) *corev1.ConfigMap {
	t.Helper()
	scheme := setupScheme()
	agent := minterLimitAgent()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, minterLimitList(t, managed), "", ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap: %v", err)
	}
	stored := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, stored); err != nil {
		t.Fatalf("reading the synced ConfigMap: %v", err)
	}
	return stored
}

func minterLimitBase(template string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: minterConfigMapName, Namespace: "test-ns"},
		Data:       map[string]string{minterBaseTemplateKey: template},
	}
}

// minterLimitKeyHashes is each policy key's content hash.
func minterLimitKeyHashes(cm *corev1.ConfigMap) map[string][32]byte {
	out := make(map[string][32]byte, len(cm.Data))
	for k, v := range cm.Data {
		if k != minterBaseTemplateKey {
			out[k] = sha256.Sum256([]byte(v))
		}
	}
	return out
}

// Under the limits the plan is exactly what the sync writes, and nothing is
// withheld: the split into planning and applying changes no policy.
func TestTheMinterPolicyPlanIsWhatTheSyncWrites(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 50, 0)
	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), minterLimitBase(policy), minterLimitList(t, repos), "", "")
	if !ok || !plan.updated || plan.withheld != 0 || plan.repositories != len(repos) {
		t.Fatalf("plan for %d repositories: ok=%v updated=%v withheld=%d repositories=%d", len(repos), ok, plan.updated, plan.withheld, plan.repositories)
	}
	stored := minterLimitSync(t, minterLimitBase(policy), repos)
	got, want := minterLimitKeyHashes(stored), minterLimitKeyHashes(plan.object)
	if len(got) != len(repos) || len(got) != len(want) {
		t.Fatalf("the sync wrote %d policy keys and the plan has %d, for %d repositories", len(got), len(want), len(repos))
	}
	for k, h := range want {
		if got[k] != h {
			t.Fatalf("key %s: the sync wrote other content than the plan holds", k)
		}
	}
	if stored.Annotations[AnnotationManagedMinterKeys] != plan.object.Annotations[AnnotationManagedMinterKeys] {
		t.Fatalf("the sync's managed-keys annotation differs from the plan's")
	}
	if minterConfigMapDataBytes(stored) != plan.dataBytes || minterConfigMapAnnotationBytes(stored) != plan.annotationBytes {
		t.Fatalf("stored sizes %d/%d, planned %d/%d", minterConfigMapDataBytes(stored), minterConfigMapAnnotationBytes(stored), plan.dataBytes, plan.annotationBytes)
	}
	if msg := minterPolicyNearLimitMessage(plan, ok); msg != "" {
		t.Fatalf("%d repositories are far from the limit, yet the near-limit message is %q", len(repos), msg)
	}
	// A second sync on the stored object plans nothing.
	again, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), stored, minterLimitList(t, repos), "", "")
	if !ok || again.updated {
		t.Fatalf("a sync on its own result plans an update (ok=%v)", ok)
	}
}

// The sizes are the ones the API server validates: the values of data and
// binaryData (not their keys), and the keys and values of the annotations.
func TestTheMinterConfigMapSizesAreTheAPIServersMeasure(t *testing.T) {
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{"ab": "cde"}},
		Data:       map[string]string{"key": "12345"},
		BinaryData: map[string][]byte{"bin": []byte("123")},
	}
	if got := minterConfigMapDataBytes(cm); got != 8 {
		t.Fatalf("data bytes %d, want 8 (values only)", got)
	}
	if got := minterConfigMapAnnotationBytes(cm); got != 5 {
		t.Fatalf("annotation bytes %d, want 5 (keys and values)", got)
	}
	at := &corev1.ConfigMap{Data: map[string]string{"k": strings.Repeat("x", corev1.MaxSecretSize)}}
	if !minterConfigMapFits(at) {
		t.Fatalf("data of exactly the limit does not fit")
	}
	at.Data["k"] += "x"
	if minterConfigMapFits(at) {
		t.Fatalf("data one byte past the limit fits")
	}
	ann := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{"k": strings.Repeat("x", apivalidation.TotalAnnotationSizeLimitB-1)}}}
	if !minterConfigMapFits(ann) {
		t.Fatalf("annotations of exactly the limit do not fit")
	}
	ann.Annotations["k"] += "x"
	if minterConfigMapFits(ann) {
		t.Fatalf("annotations one byte past the limit fit")
	}
}

// Past 75% of the data limit, and under it, every repository still gets its
// policy and the near-limit message names the sizes.
func TestTheMinterPolicyNearTheDataLimitWarnsAndWritesEverything(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 1100, 0)
	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), minterLimitBase(policy), minterLimitList(t, repos), "", "")
	if !ok || plan.withheld != 0 {
		t.Fatalf("%d repositories: ok=%v withheld=%d", len(repos), ok, plan.withheld)
	}
	if plan.dataBytes*100 <= corev1.MaxSecretSize*minterPolicyNearLimitPercent || plan.dataBytes > corev1.MaxSecretSize {
		t.Fatalf("fixture: %d data bytes is not between %d%% of the limit and the limit", plan.dataBytes, minterPolicyNearLimitPercent)
	}
	msg := minterPolicyNearLimitMessage(plan, ok)
	if !strings.Contains(msg, fmt.Sprintf("%d bytes of data", plan.dataBytes)) || !strings.Contains(msg, fmt.Sprintf("for the %d active", len(repos))) || !strings.Contains(msg, "new repositories it would hold") {
		t.Fatalf("near-limit message does not give the size and count: %q", msg)
	}
	stored := minterLimitSync(t, minterLimitBase(policy), repos)
	if got := len(minterLimitKeyHashes(stored)); got != len(repos) {
		t.Fatalf("near the limit the sync wrote %d of %d policies", got, len(repos))
	}
	if msg := minterPolicyNearLimitMessage(plan, false); msg != "" {
		t.Fatalf("with no sync to plan, the near-limit message is %q", msg)
	}
}

// Past the data limit: the policies the ConfigMap holds are kept and
// rewritten, a repository removed from the list loses its policy, and the new
// repositories get none. The object stays under the limit, and the Degraded
// message counts what is withheld.
func TestTheMinterPolicyPastTheDataLimitWithholdsNewRepositoriesAndStillPrunes(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	held := minterLimitRepos(0, 1200, 0)
	start := minterLimitSync(t, minterLimitBase(policy), held)
	if got := len(minterLimitKeyHashes(start)); got != len(held) {
		t.Fatalf("fixture: %d of %d policies written before the limit test", got, len(held))
	}
	before := minterLimitKeyHashes(start)

	removed := held[:10]
	kept := held[10:]
	added := minterLimitRepos(5000, 400, 0)
	listed := append(append([]string{}, kept...), added...)

	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start.DeepCopy(), minterLimitList(t, listed), "", "")
	if !ok {
		t.Fatalf("no plan")
	}
	if plan.dataBytes <= corev1.MaxSecretSize {
		t.Fatalf("fixture: %d data bytes with every policy is not past the limit", plan.dataBytes)
	}
	if plan.repositories != len(listed) || plan.withheld != len(added) {
		t.Fatalf("repositories=%d withheld=%d, want %d and %d", plan.repositories, plan.withheld, len(listed), len(added))
	}
	msg := minterPolicyOverLimitMessage(plan)
	if !strings.Contains(msg, fmt.Sprintf("%d of them have no minter policy", len(added))) {
		t.Fatalf("over-limit message does not count the withheld repositories: %q", msg)
	}
	for _, name := range append(append([]string{}, removed...), added...) {
		if strings.Contains(msg, name) {
			t.Fatalf("over-limit message names a repository")
		}
	}

	stored := minterLimitSync(t, start, listed)
	if !minterConfigMapFits(stored) {
		t.Fatalf("the stored ConfigMap is past a limit")
	}
	after := minterLimitKeyHashes(stored)
	for _, name := range removed {
		if _, ok := after[name+minterPolicyKeySuffix]; ok {
			t.Fatalf("a repository removed from the list kept its policy past the limit")
		}
	}
	for _, name := range added {
		if _, ok := after[name+minterPolicyKeySuffix]; ok {
			t.Fatalf("a new repository got a policy past the limit")
		}
	}
	for _, name := range kept {
		key := name + minterPolicyKeySuffix
		if h, ok := after[key]; !ok || h != before[key] {
			t.Fatalf("a held repository's policy changed or went past the limit")
		}
	}
	// Held policies are rewritten past the limit, not frozen: a held
	// repository moved to project_repos gets the read-only rendering.
	moved := kept[0]
	movedPlan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start.DeepCopy(), minterLimitList(t, listed), "", minterLimitList(t, []string{moved}))
	if !ok || movedPlan.rewritesHeld || movedPlan.object == nil {
		t.Fatalf("moving a held repository: ok=%v rewritesHeld=%v object=%v", ok, movedPlan.rewritesHeld, movedPlan.object != nil)
	}
	readOnly, ok := renderReadOnlyPolicy(policy, []string{moved})
	if !ok {
		t.Fatalf("the chart's default.yaml has no read-only scope")
	}
	if got := movedPlan.object.Data[moved+minterPolicyKeySuffix]; sha256.Sum256([]byte(got)) != sha256.Sum256([]byte(readOnly)) {
		t.Fatalf("past the limit, a held repository moved to project_repos kept its write policy")
	}

	managed := parseManagedKeysAnnotation(stored.Annotations[AnnotationManagedMinterKeys])
	if len(managed) != len(kept) {
		t.Fatalf("the managed-keys annotation tracks %d keys, want %d", len(managed), len(kept))
	}
}

// An unreadable entry holds every prune past the limit as it does under it.
func TestTheMinterPolicyPastTheLimitKeepsThePruningHold(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	held := minterLimitRepos(0, 1200, 0)
	start := minterLimitSync(t, minterLimitBase(policy), held)
	added := minterLimitRepos(5000, 400, 0)
	list := minterLimitList(t, append(append([]string{}, held[10:]...), added...))
	// One entry this release cannot read, appended as raw JSON.
	list = strings.TrimSuffix(list, "]") + `,{"type":"github","url":"not a url"}]`
	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start.DeepCopy(), list, "", "")
	if !ok || plan.withheld != len(added) {
		t.Fatalf("ok=%v withheld=%d, want %d", ok, plan.withheld, len(added))
	}
	got := minterLimitKeyHashes(plan.object)
	for _, name := range held[:10] {
		if _, ok := got[name+minterPolicyKeySuffix]; !ok {
			t.Fatalf("past the limit, a policy was pruned while an entry cannot be read")
		}
	}
}

// Long repository names reach the annotation limit before the data limit,
// and the plan withholds on that limit too.
func TestTheMinterPolicyPastTheAnnotationLimitWithholds(t *testing.T) {
	repos := minterLimitRepos(0, 2600, 100)
	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), minterLimitBase(minterLimitTinyTemplate), minterLimitList(t, repos), "", "")
	if !ok {
		t.Fatalf("no plan")
	}
	if plan.annotationBytes <= apivalidation.TotalAnnotationSizeLimitB || plan.dataBytes > corev1.MaxSecretSize {
		t.Fatalf("fixture: annotation bytes %d not past the limit, or data bytes %d past theirs", plan.annotationBytes, plan.dataBytes)
	}
	if plan.withheld != len(repos) || plan.updated {
		t.Fatalf("from an empty ConfigMap every repository is new: withheld=%d updated=%v", plan.withheld, plan.updated)
	}
	if msg := minterPolicyNearLimitMessage(plan, ok); !strings.Contains(msg, fmt.Sprintf("%d bytes of annotations", plan.annotationBytes)) {
		t.Fatalf("near-limit message does not give the annotation size: %q", msg)
	}
}

// A base template that grows near the limit: rewriting the held policies
// would not fit, so they keep their content, and a repository removed from
// the list still loses its policy. Degraded says so even with nothing new
// withheld.
func TestTheMinterPolicyStillPrunesWhenEvenTheHeldPoliciesDoNotFit(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	held := minterLimitRepos(0, 1200, 0)
	start := minterLimitSync(t, minterLimitBase(policy), held)
	before := minterLimitKeyHashes(start)
	// A chart upgrade that grows default.yaml by 200 bytes: the stored object
	// still fits, and every rewritten policy would be 200 bytes longer.
	start.Data[minterBaseTemplateKey] = policy + "# " + strings.Repeat("x", 197) + "\n"
	if !minterConfigMapFits(start) {
		t.Fatalf("fixture: the stored object does not fit")
	}
	kept := held[2:]
	plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start.DeepCopy(), minterLimitList(t, kept), "", "")
	if !ok || !plan.rewritesHeld || plan.withheld != 0 || !plan.updated || plan.object == nil {
		t.Fatalf("ok=%v rewritesHeld=%v withheld=%d updated=%v object=%v, want a prune-only plan", ok, plan.rewritesHeld, plan.withheld, plan.updated, plan.object != nil)
	}
	if !strings.Contains(minterPolicyOverLimitMessage(plan), "only removals are written") {
		t.Fatalf("over-limit message does not say rewrites are held")
	}
	stored := minterLimitSync(t, start, kept)
	after := minterLimitKeyHashes(stored)
	for _, name := range held[:2] {
		if _, ok := after[name+minterPolicyKeySuffix]; ok {
			t.Fatalf("a removed repository kept its policy while rewrites were held")
		}
	}
	for _, name := range kept {
		key := name + minterPolicyKeySuffix
		if after[key] != before[key] {
			t.Fatalf("a held policy changed while rewrites were held")
		}
	}
	// Nothing removed: nothing to write.
	same, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), stored, minterLimitList(t, kept), "", "")
	if !ok || same.updated || !same.rewritesHeld {
		t.Fatalf("ok=%v updated=%v rewritesHeld=%v, want no write and rewrites still held", ok, same.updated, same.rewritesHeld)
	}

	// An unreadable entry holds the prune here too.
	unreadable := strings.TrimSuffix(minterLimitList(t, kept), "]") + `,{"type":"github","url":"not a url"}]`
	heldPlan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start.DeepCopy(), unreadable, "", "")
	if !ok || !heldPlan.rewritesHeld || heldPlan.object == nil {
		t.Fatalf("with an unreadable entry: ok=%v rewritesHeld=%v object=%v", ok, heldPlan.rewritesHeld, heldPlan.object != nil)
	}
	for _, name := range held[:2] {
		if _, ok := heldPlan.object.Data[name+minterPolicyKeySuffix]; !ok {
			t.Fatalf("with rewrites held, a policy was pruned while an entry cannot be read")
		}
	}

	// The status pass reports it, with nothing new withheld.
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: minterLimitOrg}},
	}
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, kept)},
	}
	stored.ResourceVersion = ""
	r, cl := sizeFixture(t, agent, state, stored)
	ctx := context.Background()
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	if _, _, err := r.updateStatusReady(ctx, got, "", otlpSourceNone, r.resolveNetpolProfile(ctx, got), a2aStateFrom(t, ctx, r, got)); err != nil {
		t.Fatalf("updateStatusReady: %v", err)
	}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	if d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType); d == nil || d.Status != metav1.ConditionTrue || d.Reason != conditionReasonMinterPolicyOverLimit {
		t.Fatalf("rewrites held, nothing withheld: Degraded = %+v", d)
	}
}

// The near-limit condition is written and cleared on its message.
func TestTheMinterPolicyNearLimitConditionFollowsItsMessage(t *testing.T) {
	agent := minterLimitAgent()
	now := metav1.Now()
	if !minterPolicyNearLimitConditionCurrent(agent, "") {
		t.Fatalf("an absent condition is not current for an empty message")
	}
	setMinterPolicyNearLimitCondition(agent, "near", now)
	if !minterPolicyNearLimitConditionCurrent(agent, "near") || minterPolicyNearLimitConditionCurrent(agent, "nearer") || minterPolicyNearLimitConditionCurrent(agent, "") {
		t.Fatalf("the written condition is not current for its own message only")
	}
	setMinterPolicyNearLimitCondition(agent, "", now)
	if len(agent.Status.Conditions) != 0 {
		t.Fatalf("an empty message left the condition in place")
	}
}

// The status pass reads the plan: MinterPolicyNearLimit near the limit, and
// Degraded/MinterPolicyOverLimit past it, cleared again when repositories
// leave the lists. A pass over unchanged state writes nothing.
func TestTheStatusPassReportsTheMinterPolicyLimits(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: minterLimitOrg}},
	}
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{},
	}
	held := minterLimitRepos(0, 1200, 0)
	start := minterLimitSync(t, minterLimitBase(policy), held)
	start.ResourceVersion = ""
	r, cl := sizeFixture(t, agent, state, start)
	ctx := context.Background()

	pass := func(listed []string) *agentv1alpha1.PlatformAgent {
		t.Helper()
		cm := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(state), cm); err != nil {
			t.Fatalf("get state: %v", err)
		}
		if cm.Data == nil {
			cm.Data = map[string]string{}
		}
		cm.Data[gitopsStateManagedReposKey] = minterLimitList(t, listed)
		if err := cl.Update(ctx, cm); err != nil {
			t.Fatalf("update state: %v", err)
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		if _, _, err := r.updateStatusReady(ctx, got, "", otlpSourceNone, r.resolveNetpolProfile(ctx, got), a2aStateFrom(t, ctx, r, got)); err != nil {
			t.Fatalf("updateStatusReady: %v", err)
		}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		return got
	}

	// Under: 100 listed, settled, so the next pass changes nothing but the
	// near-limit condition.
	pass(held[:100])
	under := pass(held[:100])
	if c := meta.FindStatusCondition(under.Status.Conditions, minterPolicyNearLimitConditionType); c != nil {
		t.Fatalf("100 repositories: %s is present", minterPolicyNearLimitConditionType)
	}

	// Near: the 1,200 the ConfigMap holds.
	got := pass(held)
	near := meta.FindStatusCondition(got.Status.Conditions, minterPolicyNearLimitConditionType)
	if near == nil || near.Status != metav1.ConditionTrue || near.Reason != minterPolicyNearLimitReason {
		t.Fatalf("near the limit: %s = %+v", minterPolicyNearLimitConditionType, near)
	}
	if d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType); d != nil && d.Status == metav1.ConditionTrue {
		t.Fatalf("near the limit, Degraded is %s/%s", d.Status, d.Reason)
	}
	settled := got.ResourceVersion
	if again := pass(held); again.ResourceVersion != settled {
		t.Fatalf("a status pass over unchanged state wrote the CR")
	}

	// Over: 400 more.
	got = pass(append(append([]string{}, held...), minterLimitRepos(5000, 400, 0)...))
	d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType)
	if d == nil || d.Status != metav1.ConditionTrue || d.Reason != conditionReasonMinterPolicyOverLimit {
		t.Fatalf("past the limit: Degraded = %+v", d)
	}
	if !strings.Contains(d.Message, "400 of them have no minter policy") {
		t.Fatalf("Degraded message does not count the withheld repositories: %q", d.Message)
	}

	// Back under: 100 repositories, and both clear.
	got = pass(held[:100])
	if c := meta.FindStatusCondition(got.Status.Conditions, minterPolicyNearLimitConditionType); c != nil {
		t.Fatalf("under the limit, %s is still present", minterPolicyNearLimitConditionType)
	}
	if d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType); d != nil && d.Reason == conditionReasonMinterPolicyOverLimit && d.Status == metav1.ConditionTrue {
		t.Fatalf("under the limit, Degraded still reads %s", d.Reason)
	}
}

// The near-limit line is 75% of each limit, exclusive: a ConfigMap at the
// line is not near it, and one byte past it is.
func TestTheMinterPolicyNearLimitLineIsThreeQuartersOfEachLimit(t *testing.T) {
	dataLine := corev1.MaxSecretSize * 3 / 4
	annotationLine := apivalidation.TotalAnnotationSizeLimitB * 3 / 4
	for _, tc := range []struct {
		name        string
		data, annot int
		near        bool
	}{
		{"data at the line", dataLine, 0, false},
		{"data one byte past the line", dataLine + 1, 0, true},
		{"annotations at the line", 0, annotationLine, false},
		{"annotations one byte past the line", 0, annotationLine + 1, true},
	} {
		msg := minterPolicyNearLimitMessage(minterPolicyPlan{dataBytes: tc.data, annotationBytes: tc.annot, repositories: 1}, true)
		if (msg != "") != tc.near {
			t.Errorf("%s: near=%v, want %v", tc.name, msg != "", tc.near)
		}
	}
}

// A ready pass that cannot plan the sync measures the ConfigMap as it
// stands: a corrupt repository list keeps the warning, and a deleted
// ConfigMap clears it. A pass that cannot read the ConfigMap leaves the
// condition as it was.
func TestTheMinterPolicyNearLimitConditionSurvivesAPassThatCannotPlan(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: minterLimitOrg}},
	}
	held := minterLimitRepos(0, 1200, 0)
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, held)},
	}
	start := minterLimitSync(t, minterLimitBase(policy), held)
	start.ResourceVersion = ""
	r, cl := sizeFixture(t, agent, state, start)
	ctx := context.Background()

	pass := func(list string) *agentv1alpha1.PlatformAgent {
		t.Helper()
		cm := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(state), cm); err != nil {
			t.Fatalf("get state: %v", err)
		}
		cm.Data[gitopsStateManagedReposKey] = list
		if err := cl.Update(ctx, cm); err != nil {
			t.Fatalf("update state: %v", err)
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		if _, _, err := r.updateStatusReady(ctx, got, "", otlpSourceNone, r.resolveNetpolProfile(ctx, got), a2aStateFrom(t, ctx, r, got)); err != nil {
			t.Fatalf("updateStatusReady: %v", err)
		}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		return got
	}
	present := func(a *agentv1alpha1.PlatformAgent) bool {
		c := meta.FindStatusCondition(a.Status.Conditions, minterPolicyNearLimitConditionType)
		return c != nil && c.Status == metav1.ConditionTrue
	}

	if !present(pass(minterLimitList(t, held))) {
		t.Fatalf("near the limit, %s is absent", minterPolicyNearLimitConditionType)
	}
	if !present(pass("not a repository list")) {
		t.Fatalf("a corrupt repository list cleared %s while the ConfigMap is still near the limit", minterPolicyNearLimitConditionType)
	}

	// A pass whose read of the minter policy ConfigMap fails knows nothing
	// of its size: the condition stays, even where the pass writes other
	// status (the corrupt list read as JSON, then a valid one).
	if !present(pass(minterLimitList(t, held))) {
		t.Fatalf("near the limit again, %s is absent", minterPolicyNearLimitConditionType)
	}
	failingClient := interceptor.NewClient(cl.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, isCM := obj.(*corev1.ConfigMap); isCM && key.Name == minterConfigMapName {
				return fmt.Errorf("injected read failure")
			}
			return c.Get(ctx, key, obj, opts...)
		},
	})
	failing := &PlatformAgentReconciler{Client: failingClient, APIReader: failingClient, Scheme: r.Scheme, Recorder: r.Recorder}
	if _, known := failing.minterPolicyNearLimitStatus(ctx, agent, minterPolicyPlan{}, false); known {
		t.Fatalf("a failed read of the minter policy ConfigMap counts as knowing its size")
	}
	stateCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(state), stateCM); err != nil {
		t.Fatalf("get state: %v", err)
	}
	stateCM.Data[gitopsStateManagedReposKey] = "not a repository list"
	if err := cl.Update(ctx, stateCM); err != nil {
		t.Fatalf("update state: %v", err)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	before := got.ResourceVersion
	if _, _, err := failing.updateStatusReady(ctx, got, "", otlpSourceNone, failing.resolveNetpolProfile(ctx, got), a2aStateFrom(t, ctx, failing, got)); err != nil {
		t.Fatalf("updateStatusReady with a failing read: %v", err)
	}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	if got.ResourceVersion == before {
		t.Fatalf("fixture: the pass with a failing read wrote no status, so it cannot show the condition kept")
	}
	if !present(got) {
		t.Fatalf("a pass that could not read the minter policy ConfigMap cleared %s", minterPolicyNearLimitConditionType)
	}

	if err := cl.Delete(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: minterConfigMapName, Namespace: agent.Namespace}}); err != nil {
		t.Fatalf("delete minter ConfigMap: %v", err)
	}
	if present(pass("not a repository list")) {
		t.Fatalf("with no minter policy ConfigMap, %s is still present", minterPolicyNearLimitConditionType)
	}
}

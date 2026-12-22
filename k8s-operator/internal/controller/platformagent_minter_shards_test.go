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
	"fmt"
	"strings"
	"testing"

	"github.com/go-logr/logr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

// The minter policies across shard 0 and the hashed shards (#9647). Every
// repository is synthetic, and content is compared by hash, never printed.

// minterChartShards is the hashed shards as the chart renders them: empty,
// labelled with their number.
func minterChartShards() []client.Object {
	out := make([]client.Object, 0, minterPolicyShardCount)
	for n := 1; n <= minterPolicyShardCount; n++ {
		out = append(out, newMinterPolicyShard("test-ns", n))
	}
	return out
}

// minterShardDeployment is the minter Deployment: projecting every shard and
// rolled out where projects is set, the single-ConfigMap volume otherwise.
func minterShardDeployment(projects bool) *appsv1.Deployment {
	one := int32(1)
	volume := corev1.Volume{Name: minterConfigVolumeName}
	if projects {
		var sources []corev1.VolumeProjection
		for i, name := range minterPolicyShardNames() {
			src := corev1.VolumeProjection{ConfigMap: &corev1.ConfigMapProjection{LocalObjectReference: corev1.LocalObjectReference{Name: name}}}
			if i > 0 {
				optional := true
				src.ConfigMap.Optional = &optional
			}
			sources = append(sources, src)
		}
		volume.Projected = &corev1.ProjectedVolumeSource{Sources: sources}
	} else {
		volume.ConfigMap = &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: minterConfigMapName}}
	}
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: minterDeploymentName, Namespace: "test-ns", Generation: 2},
		Spec: appsv1.DeploymentSpec{
			Replicas: &one,
			Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Volumes: []corev1.Volume{volume}}},
		},
		Status: appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 1, UpdatedReplicas: 1},
	}
}

// minterShardSync runs one sync against a fake client holding objs and
// returns all nine ConfigMaps after it (nil where absent) and the names
// written, in order.
func minterShardSync(t *testing.T, objs []client.Object, list string) ([minterPolicyShardCount + 1]*corev1.ConfigMap, []string) {
	t.Helper()
	scheme := setupScheme()
	agent := minterLimitAgent()
	var writes []string
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent}, objs...)...).
		WithInterceptorFuncs(interceptor.Funcs{
			Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
				writes = append(writes, obj.GetName())
				return c.Create(ctx, obj, opts...)
			},
			Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				writes = append(writes, obj.GetName())
				return c.Update(ctx, obj, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, list, "", ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap: %v", err)
	}
	return minterShardsStored(t, cl), writes
}

func minterShardsStored(t *testing.T, cl client.Client) [minterPolicyShardCount + 1]*corev1.ConfigMap {
	t.Helper()
	var out [minterPolicyShardCount + 1]*corev1.ConfigMap
	for n, name := range minterPolicyShardNames() {
		cm := &corev1.ConfigMap{}
		if err := cl.Get(context.Background(), client.ObjectKey{Name: name, Namespace: "test-ns"}, cm); err == nil {
			cm.ResourceVersion = ""
			out[n] = cm
		}
	}
	return out
}

// minterShardObjects is the nine stored ConfigMaps (those that exist) and
// extra, as client objects for the next sync.
func minterShardObjects(stored [minterPolicyShardCount + 1]*corev1.ConfigMap, extra ...client.Object) []client.Object {
	out := append([]client.Object{}, extra...)
	for _, cm := range stored {
		if cm != nil {
			out = append(out, cm.DeepCopy())
		}
	}
	return out
}

// minterProjectedView is what the minter reads through a projected volume
// listing the given ConfigMaps in order: a later source's path replaces an
// earlier one's.
func minterProjectedView(cms ...*corev1.ConfigMap) map[string][32]byte {
	view := map[string][32]byte{}
	for _, cm := range cms {
		if cm == nil {
			continue
		}
		for k, v := range cm.Data {
			view[k] = sha256.Sum256([]byte(v))
		}
	}
	return view
}

func minterShardKey(name string) string { return name + minterPolicyKeySuffix }

// assertMinterShardsAgree checks the layout's invariant: every policy key on
// a hashed shard is on its own shard only, no hashed shard holds a key the
// operator does not track there, and a key on shard 0 and its hashed shard
// has the same bytes on both.
func assertMinterShardsAgree(t *testing.T, stored [minterPolicyShardCount + 1]*corev1.ConfigMap) {
	t.Helper()
	for n := 1; n <= minterPolicyShardCount; n++ {
		cm := stored[n]
		if cm == nil {
			continue
		}
		tracked := parseManagedKeysAnnotation(cm.Annotations[AnnotationManagedMinterKeys])
		for key, content := range cm.Data {
			if got := minterPolicyShardOf(key); got != n {
				t.Fatalf("hashed shard %d holds a key that belongs on shard %d", n, got)
			}
			if _, ok := tracked[key]; !ok {
				t.Fatalf("hashed shard %d holds a key the operator does not track there", n)
			}
			if kept, ok := stored[0].Data[key]; ok && sha256.Sum256([]byte(kept)) != sha256.Sum256([]byte(content)) {
				t.Fatalf("a key on shard 0 and hashed shard %d has different bytes on each", n)
			}
		}
	}
}

// A key's hashed shard is fixed by its repository name in lower case, lies in
// 1 to minterPolicyShardCount, and the shards fill evenly.
func TestTheMinterPolicyShardOfAKeyIsStableAndEven(t *testing.T) {
	for i := 0; i < 64; i++ {
		lower := fmt.Sprintf("repo-%02d-abc.yaml", i)
		if minterPolicyShardOf(strings.ToUpper(lower[:len(lower)-len(minterPolicyKeySuffix)])+minterPolicyKeySuffix) != minterPolicyShardOf(lower) {
			t.Fatalf("two spellings of one repository land on different shards")
		}
	}
	counts := make([]int, minterPolicyShardCount+1)
	const keys = 8000
	for i := 0; i < keys; i++ {
		n := minterPolicyShardOf(minterShardKey(fmt.Sprintf("repo-%05d", i)))
		if n < 1 || n > minterPolicyShardCount {
			t.Fatalf("shard %d is outside 1 to %d", n, minterPolicyShardCount)
		}
		counts[n]++
	}
	for n := 1; n <= minterPolicyShardCount; n++ {
		if mean := keys / minterPolicyShardCount; counts[n] < mean*85/100 || counts[n] > mean*115/100 {
			t.Fatalf("shard %d holds %d of %d keys, more than 15%% from the mean", n, counts[n], keys)
		}
	}
	names := minterPolicyShardNames()
	if len(names) != minterPolicyShardCount+1 || names[0] != minterConfigMapName || names[1] != minterConfigMapName+"-1" {
		t.Fatalf("shard names %v", names)
	}
}

// Where a key lands is fixed once written: a change to the hash, the bytes
// taken from it, the mapping or the shard count moves every key that was
// stored. These pairs were computed apart from this code, from the rule the
// comment on minterPolicyShardOf states (SHA-256 of the lower-case name,
// first four bytes big-endian, mod 8, plus 1).
func TestTheMinterPolicyShardOfAKeyIsPinned(t *testing.T) {
	for _, c := range []struct {
		key   string
		shard int
	}{
		{"acme/gitops.yaml", 3},
		{"Acme/GitOps.yaml", 3},
		{"gke-labs/kube-agents.yaml", 7},
		{"acme/payments-infra.yaml", 1},
		{"org/a.yaml", 8},
		{"example-org/project-records.yaml", 2},
		{"x/y.yaml", 8},
		{"acme/web.yaml", 7},
	} {
		if got := minterPolicyShardOf(c.key); got != c.shard {
			t.Errorf("%s lands on shard %d, want %d", c.key, got, c.shard)
		}
	}
}

// Under the limits, shard 0 is exactly PR 1's ConfigMap, and every policy is
// also on its hashed shard with the same bytes.
func TestTheMinterPolicyShardsCopyShardZeroByteForByte(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 50, 0)
	list := minterLimitList(t, repos)
	stored, writes := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), list)

	single, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), minterLimitBase(policy), list, "", "")
	if !ok {
		t.Fatalf("no single-ConfigMap plan")
	}
	got, want := minterLimitKeyHashes(stored[0]), minterLimitKeyHashes(single.object)
	if len(got) != len(want) || len(got) != len(repos) {
		t.Fatalf("shard 0 holds %d policies, the single-ConfigMap sync %d, for %d repositories", len(got), len(want), len(repos))
	}
	for k, h := range want {
		if got[k] != h {
			t.Fatalf("shard 0 differs from what the single-ConfigMap sync writes")
		}
	}
	if stored[0].Annotations[AnnotationManagedMinterKeys] != single.object.Annotations[AnnotationManagedMinterKeys] {
		t.Fatalf("shard 0's managed-keys annotation differs from the single-ConfigMap sync's")
	}
	onHashed := 0
	for n := 1; n <= minterPolicyShardCount; n++ {
		onHashed += len(stored[n].Data)
		if _, ok := stored[n].Data[minterBaseTemplateKey]; ok {
			t.Fatalf("hashed shard %d holds the base template", n)
		}
	}
	if onHashed != len(repos) {
		t.Fatalf("the hashed shards hold %d policies, want %d", onHashed, len(repos))
	}
	assertMinterShardsAgree(t, stored)

	// Every hashed shard is written before shard 0.
	if len(writes) == 0 || writes[len(writes)-1] != minterConfigMapName {
		t.Fatalf("writes %v: shard 0 is not written last", writes)
	}
	for _, name := range writes[:len(writes)-1] {
		if name == minterConfigMapName {
			t.Fatalf("writes %v: shard 0 written before a hashed shard", writes)
		}
	}

	// A second sync writes nothing.
	if _, again := minterShardSync(t, minterShardObjects(stored, minterShardDeployment(true)), list); len(again) != 0 {
		t.Fatalf("a sync on its own result writes %v", again)
	}
}

// The operator never creates a hashed shard: the chart renders them, and a
// rollback that deleted them must not find them recreated. Without them, a
// repository shard 0 holds is still served, and one only its absent hashed
// shard would hold counts as withheld.
func TestTheMinterPolicySyncNeverCreatesAHashedShard(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 20, 0)
	stored, writes := minterShardSync(t, []client.Object{minterLimitBase(policy), minterShardDeployment(true)}, minterLimitList(t, repos))
	for n := 1; n <= minterPolicyShardCount; n++ {
		if stored[n] != nil {
			t.Fatalf("the sync created hashed shard %d", n)
		}
	}
	if len(writes) != 1 || writes[0] != minterConfigMapName || len(minterLimitKeyHashes(stored[0])) != len(repos) {
		t.Fatalf("writes %v, shard 0 holds %d of %d policies", writes, len(minterLimitKeyHashes(stored[0])), len(repos))
	}

	held := minterLimitRepos(0, 1200, 0)
	start, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, held))
	added := minterLimitRepos(5000, 400, 0)
	list := minterLimitList(t, append(append([]string{}, held...), added...))
	var copied [minterPolicyShardCount + 1]*corev1.ConfigMap
	for n, cm := range start {
		copied[n] = cm.DeepCopy()
	}
	const gone = 3
	copied[gone] = nil
	plan, ok := planMinterPolicyShards(logr.Discard(), minterLimitAgent(), copied, true, list, "", "")
	if !ok {
		t.Fatalf("no plan")
	}
	want := 0
	for _, name := range added {
		if minterPolicyShardOf(minterShardKey(name)) == gone {
			want++
		}
	}
	s := plan.summary()
	if want == 0 || s.withheld != want || s.missing != want || len(s.missingShards) != 1 || s.missingShards[0] != minterPolicyShardName(gone) {
		t.Fatalf("with hashed shard %d absent, %d withheld, %d missing on %q, want %d on %s", gone, s.withheld, s.missing, s.missingShards, want, minterPolicyShardName(gone))
	}
	// The status names the missing ConfigMap, not a size limit no shard is past.
	if msg := minterPolicyShardMissingMessage(s); !strings.Contains(msg, minterPolicyShardName(gone)+",") || !strings.Contains(msg, fmt.Sprintf("%d of the %d", want, len(held)+len(added))) {
		t.Fatalf("shard-missing message %q", msg)
	}
	if s.withheld > s.missing || s.rewritesHeld {
		t.Fatalf("an absent shard reads as over a size limit: withheld %d, missing %d, rewrites held %v", s.withheld, s.missing, s.rewritesHeld)
	}
}

// A repository removed from the list leaves all nine ConfigMaps; while an
// entry cannot be read, it stays on both.
func TestARemovedRepositoryLeavesEveryMinterPolicyShard(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 50, 0)
	start, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, repos))
	removed, kept := repos[:10], repos[10:]

	unreadable := strings.TrimSuffix(minterLimitList(t, kept), "]") + `,{"type":"github","url":"not a url"}]`
	held, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), unreadable)
	for _, name := range removed {
		key := minterShardKey(name)
		if _, ok := held[0].Data[key]; !ok {
			t.Fatalf("shard 0 pruned a policy while an entry cannot be read")
		}
		if _, ok := held[minterPolicyShardOf(key)].Data[key]; !ok {
			t.Fatalf("a hashed shard pruned a policy while an entry cannot be read")
		}
	}
	assertMinterShardsAgree(t, held)

	after, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), minterLimitList(t, kept))
	for _, name := range removed {
		key := minterShardKey(name)
		for n, cm := range after {
			if _, ok := cm.Data[key]; ok {
				t.Fatalf("a removed repository's policy is still on shard %d", n)
			}
			if _, ok := parseManagedKeysAnnotation(cm.Annotations[AnnotationManagedMinterKeys])[key]; ok {
				t.Fatalf("shard %d still tracks a removed repository", n)
			}
		}
	}
	assertMinterShardsAgree(t, after)
}

// Past shard 0's data limit, shard 0 withholds new repositories as PR 1
// does, and their hashed shards serve them once the minter projects them.
func TestTheHashedShardsServeRepositoriesShardZeroCannotHold(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	held := minterLimitRepos(0, 1200, 0)
	start, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, held))
	added := minterLimitRepos(5000, 400, 0)
	list := minterLimitList(t, append(append([]string{}, held...), added...))

	single, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), start[0].DeepCopy(), list, "", "")
	if !ok || single.withheld != len(added) {
		t.Fatalf("fixture: the single-ConfigMap plan withholds %d, want %d", single.withheld, len(added))
	}
	for _, projects := range []bool{true, false} {
		var copied [minterPolicyShardCount + 1]*corev1.ConfigMap
		for n, cm := range start {
			copied[n] = cm.DeepCopy()
		}
		plan, ok := planMinterPolicyShards(logr.Discard(), minterLimitAgent(), copied, projects, list, "", "")
		if !ok {
			t.Fatalf("no plan")
		}
		want := 0
		if !projects {
			want = len(added)
		}
		if s := plan.summary(); s.withheld != want || s.repositories != len(held)+len(added) {
			t.Fatalf("reader projects=%v: withheld=%d repositories=%d, want %d and %d", projects, s.withheld, s.repositories, want, len(held)+len(added))
		}
		// The status names the ConfigMap that bounds what the minter
		// serves: shard 0 while it reads shard 0 alone, else the fullest
		// hashed shard, far from its limits here, so no near-limit warning.
		s := plan.summary()
		if projects {
			if s.configMapName() == minterConfigMapName || minterPolicyNearLimitMessage(s, true) != "" {
				t.Fatalf("reading every shard, the status names %s, near-limit message %q", s.configMapName(), minterPolicyNearLimitMessage(s, true))
			}
		} else if s.configMapName() != minterConfigMapName || minterPolicyNearLimitMessage(s, true) == "" || !strings.Contains(minterPolicyOverLimitMessage(s), minterConfigMapName) {
			t.Fatalf("reading shard 0 alone, the status names %s, near-limit message %q", s.configMapName(), minterPolicyNearLimitMessage(s, true))
		}
		if got, want := minterLimitKeyHashes(plan.shards[0].object), minterLimitKeyHashes(single.object); len(got) != len(want) {
			t.Fatalf("shard 0 holds %d policies, PR 1's plan %d", len(got), len(want))
		}
	}

	stored, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), list)
	view := minterProjectedView(stored[:]...)
	for _, name := range added {
		key := minterShardKey(name)
		if _, ok := stored[0].Data[key]; ok {
			t.Fatalf("shard 0 took a new repository past its limit")
		}
		if _, ok := view[key]; !ok {
			t.Fatalf("a new repository has no policy on any shard")
		}
	}
	for _, cm := range stored {
		if !minterConfigMapFits(cm) {
			t.Fatalf("%s is past a limit", cm.Name)
		}
	}
	assertMinterShardsAgree(t, stored)
}

// Where shard 0 keeps a policy's older bytes (its rewrites held past the
// limit), the hashed copy keeps the same bytes; once shard 0 has room again,
// both narrow together.
func TestAHashedCopyKeepsShardZerosBytesWhileItsRewritesAreHeld(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 1200, 0)
	start, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, repos))
	before := minterLimitKeyHashes(start[0])
	start[0].Data[minterBaseTemplateKey] = policy + "# " + strings.Repeat("x", 197) + "\n"

	heldRun, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), minterLimitList(t, repos))
	for _, name := range repos {
		key := minterShardKey(name)
		hashed := heldRun[minterPolicyShardOf(key)].Data[key]
		if sha256.Sum256([]byte(heldRun[0].Data[key])) != before[key] || sha256.Sum256([]byte(hashed)) != before[key] {
			t.Fatalf("with shard 0's rewrites held, a copy changed")
		}
	}
	assertMinterShardsAgree(t, heldRun)

	fewer := repos[:600]
	roomy, _ := minterShardSync(t, minterShardObjects(heldRun, minterShardDeployment(true)), minterLimitList(t, fewer))
	for _, name := range fewer {
		key := minterShardKey(name)
		if sha256.Sum256([]byte(roomy[0].Data[key])) == before[key] {
			t.Fatalf("with room in shard 0, a policy was not rewritten")
		}
	}
	assertMinterShardsAgree(t, roomy)
}

// A hashed shard holds only what the operator tracks there: a hand-added key
// or a base template goes, as does a copy that differs from shard 0's.
func TestAHashedShardHoldsOnlyTheOperatorsCopies(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 20, 0)
	list := minterLimitList(t, repos)
	start, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), list)

	key := minterShardKey(repos[0])
	home := minterPolicyShardOf(key)
	stranger := "stranger-repo"
	strangerHome := minterPolicyShardOf(minterShardKey(stranger))
	start[home].Data[key] = "a copy that differs from shard 0's"
	start[strangerHome].Data[minterShardKey(stranger)] = "added by hand"
	start[strangerHome].Data[minterBaseTemplateKey] = "a base template on a hashed shard"

	after, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), list)
	if _, ok := after[strangerHome].Data[minterShardKey(stranger)]; ok {
		t.Fatalf("a hand-added key stayed on a hashed shard")
	}
	if _, ok := after[strangerHome].Data[minterBaseTemplateKey]; ok {
		t.Fatalf("a base template stayed on a hashed shard")
	}
	if sha256.Sum256([]byte(after[home].Data[key])) != sha256.Sum256([]byte(after[0].Data[key])) {
		t.Fatalf("a hashed copy that differed from shard 0's was not rewritten")
	}
	assertMinterShardsAgree(t, after)
}

// Rolled back to the single-ConfigMap release, the hashed shards go with the
// chart that rendered them; a repository removed while rolled back is not
// minted again after the re-upgrade, before or after the operator's first
// pass. Had the shards outlived the rollback, it would be.
func TestARepositoryRemovedWhileRolledBackIsNotMintedAfterTheReupgrade(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	repos := minterLimitRepos(0, 50, 0)
	upgraded, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, repos))
	removed, kept := repos[0], repos[1:]
	key := minterShardKey(removed)

	// The rollback: the old operator syncs shard 0 alone, and the old minter
	// reads shard 0 alone.
	single, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), upgraded[0].DeepCopy(), minterLimitList(t, kept), "", "")
	if !ok || single.object == nil {
		t.Fatalf("no single-ConfigMap plan")
	}
	shard0 := single.object
	if _, ok := minterProjectedView(shard0)[key]; ok {
		t.Fatalf("rolled back, the removed repository is still minted")
	}

	// Had the hashed shards outlived the rollback, the re-upgraded minter
	// would mint for the removed repository until the operator's first pass.
	survived := append([]*corev1.ConfigMap{shard0}, upgraded[1:]...)
	if _, ok := minterProjectedView(survived...)[key]; !ok {
		t.Fatalf("fixture: a surviving hashed shard does not hold the removed repository")
	}

	// The re-upgrade: the chart renders the hashed shards empty again.
	reupgraded := []*corev1.ConfigMap{shard0}
	for _, obj := range minterChartShards() {
		reupgraded = append(reupgraded, obj.(*corev1.ConfigMap))
	}
	if _, ok := minterProjectedView(reupgraded...)[key]; ok {
		t.Fatalf("re-upgraded, before the operator's pass, the removed repository is minted")
	}
	objs := []client.Object{minterShardDeployment(true)}
	for _, cm := range reupgraded {
		objs = append(objs, cm.DeepCopy())
	}
	after, _ := minterShardSync(t, objs, minterLimitList(t, kept))
	if _, ok := minterProjectedView(after[:]...)[key]; ok {
		t.Fatalf("re-upgraded, after the operator's pass, the removed repository is minted")
	}
	if len(minterProjectedView(after[:]...)) != len(kept)+1 {
		t.Fatalf("re-upgraded, the minter reads %d keys, want %d policies and the base template", len(minterProjectedView(after[:]...)), len(kept))
	}
	assertMinterShardsAgree(t, after)
}

// The pruning hold is reported where only the hashed shards track policies,
// as after an install's first sync past shard 0's room.
func TestThePruningHoldIsReportedWhenOnlyAHashedShardTracksAPolicy(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	key := minterShardKey("only-hashed")
	home := minterPolicyShardOf(key)
	objs := []client.Object{minterLimitAgent(), minterLimitBase(policy)}
	for _, obj := range minterChartShards() {
		cm := obj.(*corev1.ConfigMap)
		if cm.Name == minterPolicyShardName(home) {
			cm.Data[key] = "a policy"
			cm.Annotations = map[string]string{AnnotationManagedMinterKeys: serializeManagedKeysAnnotation(map[string]struct{}{key: {}})}
		}
		objs = append(objs, cm)
	}
	scheme := setupScheme()
	r := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build(), Scheme: scheme}
	unreadable := `[{"type":"github","url":"not a url"}]`
	if held := r.minterHeldEntries(context.Background(), minterLimitAgent(), unreadable, "", ""); len(held) == 0 {
		t.Fatalf("an unreadable entry holds a prune on a hashed shard, and no hold is reported")
	}
}

// Where shard 0's rewrites are held, the status names shard 0, whatever the
// fullest hashed shard is.
func TestTheStatusNamesShardZeroWhileItsRewritesAreHeld(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	first, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, minterLimitRepos(0, 1200, 0)))
	list := minterLimitList(t, minterLimitRepos(0, 1500, 0))
	start, _ := minterShardSync(t, minterShardObjects(first, minterShardDeployment(true)), list)
	start[0].Data[minterBaseTemplateKey] = policy + "# " + strings.Repeat("x", 197) + "\n"
	plan, ok := planMinterPolicyShards(logr.Discard(), minterLimitAgent(), start, true, list, "", "")
	if !ok || !plan.shards[0].rewritesHeld {
		t.Fatalf("fixture: ok=%v, shard 0 rewritesHeld=%v", ok, plan.shards[0].rewritesHeld)
	}
	s := plan.summary()
	if s.configMapName() != minterConfigMapName || !strings.Contains(minterPolicyOverLimitMessage(s), "ConfigMap "+minterConfigMapName+" ") {
		t.Fatalf("shard 0's rewrites held, the status names %s", s.configMapName())
	}
}

// The minter counts as reading the hashed shards only with a projected
// volume naming all nine and a finished rollout.
func TestTheMinterReadsTheHashedShardsOnlyOnceRolledOut(t *testing.T) {
	if minterReaderProjectsShards(nil) {
		t.Fatalf("no Deployment reads the shards")
	}
	if !minterReaderProjectsShards(minterShardDeployment(true)) {
		t.Fatalf("a rolled-out projected volume naming all nine does not read the shards")
	}
	if minterReaderProjectsShards(minterShardDeployment(false)) {
		t.Fatalf("the single-ConfigMap volume reads the shards")
	}
	short := minterShardDeployment(true)
	sources := short.Spec.Template.Spec.Volumes[0].Projected.Sources
	short.Spec.Template.Spec.Volumes[0].Projected.Sources = sources[:len(sources)-1]
	if minterReaderProjectsShards(short) {
		t.Fatalf("a projected volume missing a shard reads the shards")
	}
	other := minterShardDeployment(true)
	other.Spec.Template.Spec.Volumes[0].Name = "another-volume"
	if minterReaderProjectsShards(other) {
		t.Fatalf("a projected volume under another name reads the shards")
	}
	stale := minterShardDeployment(true)
	stale.Status.ObservedGeneration = 1
	if minterReaderProjectsShards(stale) {
		t.Fatalf("a Deployment whose controller has not seen its spec reads the shards")
	}
	rolling := minterShardDeployment(true)
	rolling.Status.Replicas = 2
	if minterReaderProjectsShards(rolling) {
		t.Fatalf("a Deployment with an old pod still running reads the shards")
	}
	behind := minterShardDeployment(true)
	behind.Status.UpdatedReplicas = 0
	if minterReaderProjectsShards(behind) {
		t.Fatalf("a Deployment with no updated pod reads the shards")
	}
}

// A policy only a hashed shard tracks (shard 0 had no room for it) is pruned
// when the list empties: what the operator tracks on any shard counts.
func TestAPolicyOnlyAHashedShardTracksIsPrunedWhenTheListEmpties(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	key := minterShardKey("only-hashed")
	home := minterPolicyShardOf(key)
	objs := []client.Object{minterLimitBase(policy), minterShardDeployment(true)}
	for _, obj := range minterChartShards() {
		cm := obj.(*corev1.ConfigMap)
		if cm.Name == minterPolicyShardName(home) {
			cm.Data[key] = "a policy"
			cm.Annotations = map[string]string{AnnotationManagedMinterKeys: serializeManagedKeysAnnotation(map[string]struct{}{key: {}})}
		}
		objs = append(objs, cm)
	}
	after, _ := minterShardSync(t, objs, "")
	if _, ok := after[home].Data[key]; ok {
		t.Fatalf("with nothing listed, a policy only a hashed shard tracks was kept")
	}
}

// At fleet scale, with every shard's rewrites held, a hashed copy that
// differs from shard 0's still goes: a hashed shard that cannot rewrite a
// copy drops it, and shard 0 keeps serving the key.
func TestAHashedShardThatCannotRewriteACopyDropsIt(t *testing.T) {
	if testing.Short() {
		t.Skip("fleet scale")
	}
	policy := chartMinterDefaultPolicy(t)
	// Shard 0 fills first, as an install grows; the hashed shards take the rest.
	first, _ := minterShardSync(t, append(minterChartShards(), minterLimitBase(policy), minterShardDeployment(true)), minterLimitList(t, minterLimitRepos(0, 1200, 0)))
	repos := minterLimitRepos(0, 9200, 0)
	list := minterLimitList(t, repos)
	start, _ := minterShardSync(t, minterShardObjects(first, minterShardDeployment(true)), list)
	start[0].Data[minterBaseTemplateKey] = policy + "# " + strings.Repeat("x", 197) + "\n"
	var copied [minterPolicyShardCount + 1]*corev1.ConfigMap
	for n, cm := range start {
		copied[n] = cm.DeepCopy()
	}
	plan, ok := planMinterPolicyShards(logr.Discard(), minterLimitAgent(), copied, true, list, "", "")
	if !ok || !plan.shards[0].rewritesHeld {
		t.Fatalf("fixture: ok=%v, shard 0 rewritesHeld=%v; want held", ok, plan.shards[0].rewritesHeld)
	}
	// A shard 0 policy whose hashed shard holds its copy and cannot rewrite.
	key, home := "", 0
	for k := range start[0].Data {
		n := minterPolicyShardOf(k)
		if _, ok := start[n].Data[k]; ok && k != minterBaseTemplateKey && plan.shards[n].rewritesHeld {
			key, home = k, n
			break
		}
	}
	if key == "" {
		for n, cm := range start {
			t.Logf("shard %d: keys=%d bytes=%d planned bytes=%d withheld=%d rewritesHeld=%v", n, len(cm.Data), minterConfigMapDataBytes(cm), plan.shards[n].dataBytes, plan.shards[n].withheld, plan.shards[n].rewritesHeld)
		}
		t.Fatalf("fixture: no hashed shard holding a shard 0 copy has its rewrites held")
	}
	start[home].Data[key] += "# a copy that differs\n"
	after, _ := minterShardSync(t, minterShardObjects(start, minterShardDeployment(true)), list)
	if _, ok := after[home].Data[key]; ok {
		t.Fatalf("a hashed copy that differs from shard 0's, on a shard that cannot rewrite it, was kept")
	}
	if _, ok := after[0].Data[key]; !ok {
		t.Fatalf("shard 0 stopped serving the key its hashed copy dropped")
	}
	assertMinterShardsAgree(t, after)
}

// The Degraded reason names a size limit only where one is passed; policies
// withheld only for a missing hashed shard name that shard instead.
func TestTheMinterDegradedReasonNamesTheRealCause(t *testing.T) {
	missing := minterPolicyShardName(4)
	cases := []struct {
		plan   minterPolicyPlan
		reason string
		has    []string
	}{
		{minterPolicyPlan{repositories: 100}, "", nil},
		{minterPolicyPlan{repositories: 100, withheld: 5, missing: 5, missingShards: []string{missing}}, conditionReasonMinterPolicyShardMissing,
			[]string{"ConfigMap " + missing + ", a hashed minter policy shard the minter reads, does not exist", "5 of the 100"}},
		// More than one shard gone: each is named, and the count is theirs together.
		{minterPolicyPlan{repositories: 100, withheld: 9, missing: 9, missingShards: []string{minterPolicyShardName(1), missing}}, conditionReasonMinterPolicyShardMissing,
			[]string{"ConfigMaps " + minterPolicyShardName(1) + ", " + missing + ", hashed minter policy shards the minter reads, do not exist", "9 of the 100"}},
		{minterPolicyPlan{repositories: 100, withheld: 7, missing: 5, missingShards: []string{missing}, name: minterPolicyShardName(2)}, conditionReasonMinterPolicyOverLimit,
			[]string{minterPolicyShardName(2) + " would hold", "; 2 of them have no minter policy", "; 5 more have none because ConfigMap " + missing + " does not exist"}},
		{minterPolicyPlan{repositories: 100, withheld: 3, missing: 3, missingShards: []string{missing, minterPolicyShardName(6)}, rewritesHeld: true}, conditionReasonMinterPolicyOverLimit,
			[]string{"; 0 of them", "keep their current content", "3 more have none because ConfigMaps " + missing + ", " + minterPolicyShardName(6) + " do not exist"}},
		{minterPolicyPlan{repositories: 100, withheld: 2}, conditionReasonMinterPolicyOverLimit, []string{"; 2 of them"}},
	}
	for i, c := range cases {
		reason, msg := minterPolicyDegraded(c.plan)
		if reason != c.reason {
			t.Errorf("case %d: reason %q, want %q (%s)", i, reason, c.reason, msg)
		}
		for _, want := range c.has {
			if !strings.Contains(msg, want) {
				t.Errorf("case %d: message %q lacks %q", i, msg, want)
			}
		}
	}
}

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
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apivalidation "k8s.io/apimachinery/pkg/api/validation"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The repository list at its limit of 2,000 entries: what the API server
// accepts, what the token minter's policy ConfigMaps hold, and what the
// operator renders.
// Every repository here is synthetic.

const (
	// repositoryLimit is MaxItems on spec.integration.repositories.
	repositoryLimit = 2000
	// envVarValueLimit is the longest single environment variable Linux
	// starts a process with (MAX_ARG_STRLEN, 32 pages of 4 KiB).
	envVarValueLimit = 131072
	// objectSizeLimit is the largest request the API server stores by
	// default (etcd's 1.5 MiB request limit).
	objectSizeLimit = 3 * 1024 * 1024 / 2
	// steadyPassFactor is how many times longer than the first reconcile
	// of a 2,000-repository install a settled one may take.
	steadyPassFactor = 4
)

// limitRepositories is n declared repositories on forge: one gitops, the
// rest managed, named repo-00000 on.
func limitRepositories(forge string, n int) []agentv1alpha1.RepositorySpec {
	repos := make([]agentv1alpha1.RepositorySpec, 0, n)
	for i, name := range minterLimitRepos(0, n, 0) {
		role := agentv1alpha1.RepositoryRoleManaged
		if i == 0 {
			role = agentv1alpha1.RepositoryRoleGitOps
		}
		repos = append(repos, agentv1alpha1.RepositorySpec{Forge: forge, Repository: name, Role: role})
	}
	return repos
}

// limitGitHubAgent declares n repositories on a GitHub forge, which mints
// through the token minter.
func limitGitHubAgent(n int) *agentv1alpha1.PlatformAgent {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: minterLimitOrg}},
		Repositories: limitRepositories("github", n),
	}}
	return agent
}

// limitGitLabAgent declares n repositories on a GitLab forge, which holds a
// stored token and has no minter.
func limitGitLabAgent(n int) *agentv1alpha1.PlatformAgent {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "gitlab", Provider: "gitlab", Namespace: "limit-group",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}},
		Repositories: limitRepositories("gitlab", n),
	}}
	return agent
}

func limitStateLists(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) (map[string]string, bool) {
	t.Helper()
	cm := &corev1.ConfigMap{}
	err := cl.Get(context.Background(), client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, cm)
	if apierrors.IsNotFound(err) {
		return nil, false
	}
	if err != nil {
		t.Fatalf("get gitops state: %v", err)
	}
	return cm.Data, true
}

func limitMinter(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	t.Helper()
	cm := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, cm); err != nil {
		t.Fatalf("get minter ConfigMap: %v", err)
	}
	return cm
}

// TestTheRepositoryListTakesTwoThousandEntriesEnvtest is the limit against a
// real API server. The server installs the CRD only when every CEL rule's
// estimated cost at maxItems fits its budget, so a started server is that
// proof; it then accepts a PlatformAgent with exactly 2,000 repositories,
// each naming the last of the 16 forges the schema allows (the costliest
// evaluation of the "names a declared forge" rule), and refuses 2,001.
func TestTheRepositoryListTakesTwoThousandEntriesEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()

	const namespace = "repository-limit"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	const forgeCount = 16
	forges := make([]agentv1alpha1.ForgeSpec, 0, forgeCount)
	for i := range forgeCount {
		forges = append(forges, agentv1alpha1.ForgeSpec{
			Name: fmt.Sprintf("gitlab-%02d", i), Provider: "gitlab", Host: fmt.Sprintf("gitlab-%02d.example.com", i), Namespace: "limit-group",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"},
		})
	}
	lastForge := forges[forgeCount-1].Name
	newAgent := func(name string, n int) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges:       forges,
					Repositories: limitRepositories(lastForge, n),
				}},
			},
		}
	}

	atLimit := newAgent("at-limit", repositoryLimit)
	if err := cl.Create(ctx, atLimit); err != nil {
		t.Fatalf("a PlatformAgent with %d repositories is refused: %v", repositoryLimit, err)
	}
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(atLimit), stored); err != nil {
		t.Fatalf("get: %v", err)
	}
	if got := len(stored.Spec.Integration.Repositories); got != repositoryLimit {
		t.Fatalf("stored %d repositories, want %d", got, repositoryLimit)
	}

	err := cl.Create(ctx, newAgent("over-limit", repositoryLimit+1))
	if !apierrors.IsInvalid(err) {
		t.Fatalf("a PlatformAgent with %d repositories: want Invalid, got %v", repositoryLimit+1, err)
	}
	if want := fmt.Sprintf("must have at most %d items", repositoryLimit); !strings.Contains(err.Error(), want) {
		t.Fatalf("the refusal does not say %q: %v", want, err)
	}
}

// A stored-token install at the limit, with a minter policy ConfigMap in the
// namespace and without one, gets no minter policy. The pass renders the
// whole install, and nothing it renders passes a size
// limit: no object the API server would refuse, no ConfigMap past 1 MiB of
// data, no annotations past 256 KiB, no environment variable Linux would
// refuse to start the process with.
func TestATwoThousandRepositoryGitLabInstallRendersInsideEveryLimit(t *testing.T) {
	for name, objs := range map[string][]client.Object{
		"no minter ConfigMap": nil,
		"a minter ConfigMap":  {minterLimitBase(chartMinterDefaultPolicy(t))},
	} {
		t.Run(name, func(t *testing.T) {
			agent := limitGitLabAgent(repositoryLimit)
			r, cl := sizeFixture(t, agent, objs...)
			ctx := context.Background()
			started := time.Now()
			got := reconcileOnce(t, r, cl, agent)
			first := time.Since(started)
			started = time.Now()
			reconcileOnce(t, r, cl, agent)
			steady := time.Since(started)
			t.Logf("reconcile of %d repositories: first pass %s, steady pass %s", repositoryLimit, first.Round(time.Millisecond), steady.Round(time.Millisecond))
			// A steady pass compared every declared repository with every
			// stored one, parsing both: 17 seconds and more at this size, 8
			// times the first pass, which has no stored list to compare
			// with. With exact spellings looked up, the two take about the
			// same time. Compared with each other, not with a clock, so a
			// loaded machine does not decide it.
			if steady > steadyPassFactor*first {
				t.Errorf("a steady pass over %d repositories took %s, more than %d times the first pass's %s", repositoryLimit, steady, steadyPassFactor, first)
			}

			lists, exists := limitStateLists(t, cl, agent)
			if !exists {
				t.Fatalf("no gitops-state ConfigMap")
			}
			entries, err := parseManagedRepoEntries(lists[gitopsStateManagedReposKey])
			if err != nil || len(entries) != repositoryLimit {
				t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(entries), err, repositoryLimit)
			}
			if len(objs) > 0 {
				if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != 0 {
					t.Fatalf("%d minter policies were written for GitLab repositories", len(keys))
				}
			}

			var configMaps corev1.ConfigMapList
			if err := cl.List(ctx, &configMaps); err != nil {
				t.Fatalf("list ConfigMaps: %v", err)
			}
			largest, largestName := 0, ""
			for i := range configMaps.Items {
				cm := &configMaps.Items[i]
				size := minterConfigMapDataBytes(cm)
				if size > largest {
					largest, largestName = size, cm.Name
				}
				if !minterConfigMapFits(cm) {
					t.Errorf("ConfigMap %s holds %d bytes of data and %d of annotations", cm.Name, size, minterConfigMapAnnotationBytes(cm))
				}
			}
			t.Logf("largest ConfigMap: %s, %d bytes of data (limit %d)", largestName, largest, corev1.MaxSecretSize)

			var deployments appsv1.DeploymentList
			if err := cl.List(ctx, &deployments); err != nil {
				t.Fatalf("list Deployments: %v", err)
			}
			var statefulSets appsv1.StatefulSetList
			if err := cl.List(ctx, &statefulSets); err != nil {
				t.Fatalf("list StatefulSets: %v", err)
			}
			if len(deployments.Items) == 0 {
				t.Fatalf("no Deployment was rendered")
			}
			check := func(kind, name string, obj any, spec corev1.PodSpec) {
				body, err := json.Marshal(obj)
				if err != nil {
					t.Fatalf("encoding %s %s: %v", kind, name, err)
				}
				if len(body) > objectSizeLimit {
					t.Errorf("%s %s is %d bytes, past the API server's %d", kind, name, len(body), objectSizeLimit)
				}
				for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
					for _, env := range c.Env {
						if len(env.Value) > envVarValueLimit {
							t.Errorf("%s %s container %s: %s is %d bytes, past the %d Linux starts a process with",
								kind, name, c.Name, env.Name, len(env.Value), envVarValueLimit)
						}
					}
				}
			}
			for i := range deployments.Items {
				check("Deployment", deployments.Items[i].Name, &deployments.Items[i], deployments.Items[i].Spec.Template.Spec)
			}
			for i := range statefulSets.Items {
				check("StatefulSet", statefulSets.Items[i].Name, &statefulSets.Items[i], statefulSets.Items[i].Spec.Template.Spec)
			}
			stored, err := json.Marshal(got)
			if err != nil {
				t.Fatalf("encoding the PlatformAgent: %v", err)
			}
			t.Logf("the PlatformAgent with %d repositories is %d bytes", repositoryLimit, len(stored))
			if len(stored) > objectSizeLimit {
				t.Errorf("the PlatformAgent is %d bytes, past the API server's %d", len(stored), objectSizeLimit)
			}
		})
	}
}

// Two thousand managed GitHub repositories fit the token minter. Through the
// real policy sync, with the minter reading the hashed shards, every
// repository's policy is on its hashed shard, none is withheld, and the
// status the plan gives is neither MinterPolicyOverLimit nor
// MinterPolicyNearLimit. While the minter still reads shard 0 alone, every
// repository shard 0 does not hold is withheld under MinterPolicyOverLimit;
// shard 0 takes a list only whole, so of 2,000 added at once it holds none.
func TestTwoThousandGitHubRepositoriesAreServedAcrossTheMinterPolicyShards(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	list := minterLimitList(t, minterLimitRepos(0, repositoryLimit, 0))
	sync := func(projects bool) ([minterPolicyShardCount + 1]*corev1.ConfigMap, minterPolicyPlan) {
		t.Helper()
		scheme := setupScheme()
		agent := minterLimitAgent()
		objs := append(minterChartShards(), agent, minterLimitBase(policy), minterShardDeployment(projects))
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		ctx := context.Background()
		if err := r.syncGithubTokenMinterConfigMap(ctx, agent, list, "", ""); err != nil {
			t.Fatalf("syncGithubTokenMinterConfigMap: %v", err)
		}
		plan, ok := r.minterPolicyPlanForStatus(ctx, agent, list, "", "")
		if !ok {
			t.Fatalf("no plan for the status")
		}
		return minterShardsStored(t, cl), plan
	}

	stored, plan := sync(true)
	for _, name := range minterLimitRepos(0, repositoryLimit, 0) {
		key := minterShardKey(name)
		if _, ok := stored[minterPolicyShardOf(key)].Data[key]; !ok {
			t.Fatalf("%s has no policy on hashed shard %d", key, minterPolicyShardOf(key))
		}
	}
	if plan.repositories != repositoryLimit || plan.withheld != 0 {
		t.Fatalf("the plan counts %d repositories and withholds %d, want %d and 0", plan.repositories, plan.withheld, repositoryLimit)
	}
	if reason, msg := minterPolicyDegraded(plan); reason != "" {
		t.Fatalf("Degraded reads %s: %s", reason, msg)
	}
	if msg := minterPolicyNearLimitMessage(plan, true); msg != "" {
		t.Fatalf("MinterPolicyNearLimit is set: %s", msg)
	}
	fullest := stored[1]
	for n, cm := range stored {
		if !minterConfigMapFits(cm) {
			t.Fatalf("%s is past a limit", cm.Name)
		}
		if n > 0 && len(cm.Data) > len(fullest.Data) {
			fullest = cm
		}
	}
	data, annotations := minterConfigMapDataBytes(fullest), minterConfigMapAnnotationBytes(fullest)
	t.Logf("fullest hashed shard %s: %d policies, %d bytes of data (%.1f%% of %d), %d bytes of annotations (%.1f%% of %d)",
		fullest.Name, len(fullest.Data), data, 100*float64(data)/float64(corev1.MaxSecretSize), corev1.MaxSecretSize,
		annotations, 100*float64(annotations)/float64(apivalidation.TotalAnnotationSizeLimitB), apivalidation.TotalAnnotationSizeLimitB)
	t.Logf("shard 0 holds %d of the %d policies", len(minterLimitKeyHashes(stored[0])), repositoryLimit)

	stored, plan = sync(false)
	held := len(minterLimitKeyHashes(stored[0]))
	if held >= repositoryLimit || plan.withheld != repositoryLimit-held {
		t.Fatalf("reading shard 0 alone: shard 0 holds %d policies and %d are withheld, want %d withheld", held, plan.withheld, repositoryLimit-held)
	}
	t.Logf("reading shard 0 alone: shard 0 holds %d policies, %d withheld", held, plan.withheld)
	if reason, _ := minterPolicyDegraded(plan); reason != conditionReasonMinterPolicyOverLimit {
		t.Fatalf("reading shard 0 alone: Degraded reads %q, want %s", reason, conditionReasonMinterPolicyOverLimit)
	}
}

// CREDENTIAL_PROXY_PINNED_BASES named every gitops or managed repository
// that sets baseBranch, in one environment variable. At 2,000 repositories
// with a base branch each that was past what Linux starts a process with.
//
// The pinned-bases step of the repository-scale work moved the list to a
// mounted file and keeps the variable only while the list fits it, so this,
// once an expected failure, is a plain assertion: the variable is rendered
// for the 2,000 pinned repositories and it fits.
func TestThePinnedBasesOfTwoThousandRepositoriesFitTheirVariable(t *testing.T) {
	agent := limitGitLabAgent(repositoryLimit)
	for i := range agent.Spec.Integration.Repositories {
		agent.Spec.Integration.Repositories[i].BaseBranch = "release"
	}
	if pins := len(pinnedBases(agent)); pins != repositoryLimit {
		t.Fatalf("the fixture pins %d bases, want %d", pins, repositoryLimit)
	}
	rendered := false
	for _, env := range credentialProxyBaseEnv(pinnedBasesJSON(agent)) {
		if len(env.Value) > envVarValueLimit {
			t.Errorf("%s is %d bytes at %d repositories, past the %d Linux starts a process with", env.Name, len(env.Value), repositoryLimit, envVarValueLimit)
		}
		if env.Name == credentialProxyPinnedBasesEnv {
			rendered = true
		}
	}
	if !rendered {
		t.Fatalf("%s is not rendered for %d pinned repositories", credentialProxyPinnedBasesEnv, repositoryLimit)
	}
}

const (
	limitCRDName = "platformagents.kubeagents.x-k8s.io"
	// limitPatchedMaxItems is a limit raised by hand past this release's.
	limitPatchedMaxItems = 3000
	limitPatchedStored   = 2500
)

// limitCRDWithMaxItems is this release's PlatformAgent CRD with maxItems on
// spec.integration.repositories set to maxItems, and the release's own
// document.
func limitCRDWithMaxItems(t *testing.T, maxItems int) (patched []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	set := 0
	for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
		root := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)
		spec := root["properties"].(map[string]any)["spec"].(map[string]any)
		integration := spec["properties"].(map[string]any)["integration"].(map[string]any)
		repositories := integration["properties"].(map[string]any)["repositories"].(map[string]any)
		if got := repositories["maxItems"]; fmt.Sprint(got) != fmt.Sprint(repositoryLimit) {
			t.Fatalf("the shipped CRD's maxItems is %v, want %d", got, repositoryLimit)
		}
		repositories["maxItems"] = maxItems
		set++
	}
	if set == 0 {
		t.Fatal("the CRD has no repositories list to patch")
	}
	patched, err = yaml.Marshal(doc)
	if err != nil {
		t.Fatalf("serialising the patched CRD: %v", err)
	}
	return patched, full
}

// An install whose CRD was patched by hand to a higher limit, holding more
// than 2,000 repositories, survives the upgrade to this release's CRD: the
// stored PlatformAgent is still read, its status and metadata writes and an
// edit elsewhere in the spec go through (the API server holds a write to the
// limit only when the write changes the list), and the list itself can only
// be saved again at 2,000 or fewer.
func TestAListStoredOverTheLimitSurvivesTheCRDUpgradeEnvtest(t *testing.T) {
	patched, full := limitCRDWithMaxItems(t, limitPatchedMaxItems)
	crdDir := t.TempDir()
	entries, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		body := patched
		if entry.Name() != platformAgentCRDFile {
			if body, err = os.ReadFile(filepath.Join(envtestCRDDir, entry.Name())); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(crdDir, entry.Name()), body, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "repository-limit-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	newAgent := func(name string, n int) *agentv1alpha1.PlatformAgent {
		agent := limitGitLabAgent(n)
		agent.ObjectMeta = metav1.ObjectMeta{Name: name, Namespace: ns}
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster}
		return agent
	}
	if err := c.Create(ctx, newAgent("patched", limitPatchedStored)); err != nil {
		t.Fatalf("storing %d repositories under the patched CRD: %v", limitPatchedStored, err)
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: limitCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("upgrading the CRD: %v", err)
	}
	// This release's limit is in force once a fresh list over it is refused.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := newAgent(fmt.Sprintf("probe-%03d", i), repositoryLimit+1)
		err := c.Create(ctx, probe)
		if err != nil {
			if !strings.Contains(err.Error(), fmt.Sprintf("must have at most %d items", repositoryLimit)) {
				t.Fatalf("the probe was refused for another reason: %v", err)
			}
			break
		}
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatalf("deleting a probe admitted under the patched CRD: %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the upgraded CRD never refused %d repositories", repositoryLimit+1)
		}
		time.Sleep(200 * time.Millisecond)
	}

	get := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		var agent agentv1alpha1.PlatformAgent
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: "patched"}, &agent); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &agent
	}
	agent := get()
	if got := len(agent.Spec.Integration.Repositories); got != limitPatchedStored {
		t.Fatalf("the stored list reads back with %d repositories, want %d", got, limitPatchedStored)
	}
	agent.Status.Phase = degradedPhase
	if err := c.Status().Update(ctx, agent); err != nil {
		t.Errorf("status write after the upgrade: %v", err)
	}
	agent = get()
	agent.Finalizers = append(agent.Finalizers, platformAgentFinalizer)
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("finalizer write after the upgrade: %v", err)
	}
	agent = get()
	agent.Spec.Harness.Location = "another-location"
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an edit elsewhere in the spec after the upgrade: %v", err)
	}

	// The list itself is held to this release's limit once it changes.
	agent = get()
	agent.Spec.Integration.Repositories = limitRepositories("gitlab", repositoryLimit+100)
	if err := c.Update(ctx, agent); !apierrors.IsInvalid(err) {
		t.Errorf("shortening the list to %d: want Invalid, got %v", repositoryLimit+100, err)
	}
	agent = get()
	agent.Spec.Integration.Repositories = limitRepositories("gitlab", repositoryLimit)
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("shortening the list to %d: %v", repositoryLimit, err)
	}
	agent = get()
	agent.Finalizers = nil
	if err := c.Update(ctx, agent); err != nil {
		t.Fatalf("clearing the finalizer: %v", err)
	}
}

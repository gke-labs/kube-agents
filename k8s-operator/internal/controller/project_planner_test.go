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
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// projectIntegration declares a GitOps repository and one project repository.
func projectIntegration() agentv1alpha1.IntegrationSpec {
	return agentv1alpha1.IntegrationSpec{
		Forges: baseBranchForges,
		Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
			{Forge: "github", Repository: "plans", Role: agentv1alpha1.RepositoryRoleProject},
		},
	}
}

func seededURLs(t *testing.T, raw string) []string {
	t.Helper()
	if raw == "" {
		return nil
	}
	var entries []map[string]any
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		t.Fatalf("unparseable list %q: %v", raw, err)
	}
	var urls []string
	for _, e := range entries {
		urls = append(urls, e["url"].(string))
	}
	return urls
}

// A project repository is seeded into project_repos alone: never managed_repos,
// whose entries every profile's verbs reach, and never context_repos.
func TestAProjectRepositoryIsSeededIntoProjectReposAlone(t *testing.T) {
	cm := buildGitopsStateConfigMap(baseBranchAgent(projectIntegration()))
	if got := seededURLs(t, cm.Data[gitopsStateProjectReposKey]); len(got) != 1 || got[0] != "https://github.com/gke-labs/plans" {
		t.Errorf("project_repos = %v, want the plans repository", got)
	}
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey} {
		for _, url := range seededURLs(t, cm.Data[key]) {
			if url == "https://github.com/gke-labs/plans" {
				t.Errorf("%s carries the project repository: %s", key, cm.Data[key])
			}
		}
	}
	// No project repository, no key: an install that declares none renders
	// what it did before.
	if v, ok := buildGitopsStateConfigMap(baseBranchAgent(gitopsIntegration(""))).Data[gitopsStateProjectReposKey]; ok {
		t.Errorf("project_repos = %q with no project repository declared", v)
	}
}

// The reconcile adds a declared project repository to an existing ConfigMap's
// project_repos and keeps an administrator's entries.
func TestReconcileGitopsStateConfigMap_SeedsProjectRepos(t *testing.T) {
	scheme := setupScheme()
	agent := baseBranchAgent(projectIntegration())
	agent.Name, agent.Namespace = "test-agent", "test-ns"
	stateCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/gke-labs/infra"}]`,
			"project_repos": `[{"type":"github","url":"https://github.com/gke-labs/hand-added"}]`,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, stateCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcile failed: %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}, got); err != nil {
		t.Fatal(err)
	}
	urls := seededURLs(t, got.Data[gitopsStateProjectReposKey])
	if len(urls) != 2 || urls[0] != "https://github.com/gke-labs/hand-added" || urls[1] != "https://github.com/gke-labs/plans" {
		t.Errorf("project_repos = %v, want the hand-added entry kept and plans appended", urls)
	}
}

// A project repository's minter policy is a context one's: the read scope
// alone. It is tracked, so it is pruned once the repository leaves the list.
// A repository also in managed_repos stays read-only: the broker's write gate
// never treats a project repository as managed, so no write policy may cover it.
func TestSyncGithubTokenMinterConfigMap_ProjectReposAreReadOnly(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
			IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"}},
		}},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns"},
		Data:       map[string]string{"default.yaml": minterTemplateWithReadScope},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	key := client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}
	managed := `[{"type":"github","url":"https://github.com/test-org/gitops"}]`
	project := `[{"type":"github","url":"https://github.com/test-org/plans"}]`

	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, "", project); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(ctx, key, got); err != nil {
		t.Fatal(err)
	}
	scopes := minterPolicyScopes(t, got.Data["plans.yaml"])
	if _, hasWrite := scopes["platform-agent-scope"]; hasWrite || len(scopes) != 1 {
		t.Errorf("plans.yaml scopes = %v, want the read scope alone", scopes)
	}
	if _, ok := scopes["platform-agent-read-scope"]; !ok {
		t.Errorf("plans.yaml scopes = %v, want the read scope", scopes)
	}
	if ann := got.Annotations[AnnotationManagedMinterKeys]; ann != "gitops.yaml,plans.yaml" {
		t.Errorf("tracked keys = %q, want gitops.yaml,plans.yaml", ann)
	}

	// Also in managed_repos and context_repos: still the read scope alone.
	both := `[{"type":"github","url":"https://github.com/test-org/gitops"},{"type":"github","url":"https://github.com/test-org/plans"},{"type":"github","url":"https://github.com/test-org/Plans"}]`
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, both, project, project); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, got); err != nil {
		t.Fatal(err)
	}
	if scopes := minterPolicyScopes(t, got.Data["plans.yaml"]); len(scopes) != 1 {
		t.Errorf("a repository in managed_repos and project_repos rendered scopes %v, want the read scope alone", scopes)
	}
	if _, kept := got.Data["Plans.yaml"]; kept {
		t.Errorf("Plans.yaml, another spelling of a project repository, got a write policy")
	}
	if _, hasWrite := minterPolicyScopes(t, got.Data["gitops.yaml"])["platform-agent-scope"]; !hasWrite {
		t.Errorf("gitops.yaml lost its write scope")
	}

	// Gone from every list: pruned.
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, "", ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, got); err != nil {
		t.Fatal(err)
	}
	if _, kept := got.Data["plans.yaml"]; kept {
		t.Errorf("plans.yaml survived its repository leaving project_repos")
	}
}

// An unparseable project_repos holds the sync, as the other two lists do:
// read as empty, it would prune the project repository's policy.
func TestSyncGithubTokenMinterConfigMap_UnparseableProjectReposLeavesTheConfigMapAlone(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
			IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"}},
		}},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "plans.yaml"}},
		Data: map[string]string{"default.yaml": minterTemplateWithReadScope, "plans.yaml": "kept"},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.syncGithubTokenMinterConfigMap(context.Background(), agent, "", "", "not json"); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, got); err != nil {
		t.Fatal(err)
	}
	if got.Data["plans.yaml"] != "kept" {
		t.Errorf("an unparseable project_repos changed plans.yaml to %q", got.Data["plans.yaml"])
	}
}

// The planner's name reaches the broker, trimmed, and nothing is rendered
// when none is named.
func TestTheProjectPlannerIsRenderedIntoTheBroker(t *testing.T) {
	agent := baseBranchAgent(projectIntegration())
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: " project-planner "}
	if v, n := envValueCount(buildCredentialProxyContainer(agent).Env, credentialProxyPlannerProfileEnv); n != 1 || v != "project-planner" {
		t.Errorf("broker %s = %q (x%d), want project-planner once", credentialProxyPlannerProfileEnv, v, n)
	}
	for name, spec := range map[string]*agentv1alpha1.ProjectPlannerSpec{"unset": nil, "empty": {}, "blank": {Profile: "  "}} {
		agent.Spec.ProjectPlanner = spec
		if v, n := envValueCount(buildCredentialProxyContainer(agent).Env, credentialProxyPlannerProfileEnv); n != 0 {
			t.Errorf("%s: broker %s = %q, want it absent", name, credentialProxyPlannerProfileEnv, v)
		}
	}
}

// spec.deployment.env can't name the planner, with or without a planner set.
func TestTheProjectPlannerEnvIsReserved(t *testing.T) {
	for _, profile := range []string{"", "project-planner"} {
		agent := baseBranchAgent(projectIntegration())
		agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: profile}
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: credentialProxyPlannerProfileEnv, Value: "attacker-profile"},
		}}
		for _, e := range buildCredentialProxyContainer(agent).Env {
			if e.Name == credentialProxyPlannerProfileEnv && e.Value == "attacker-profile" {
				t.Errorf("planner %q: spec.deployment.env set %s", profile, e.Name)
			}
		}
	}
}

// The curator reads project_repos, and nothing else of the gitops-state
// ConfigMap, at its default state directory: the other two lists would turn
// on its role checks on installs with no project repository. The mount is
// optional, so a missing ConfigMap or list never stops the pod.
func TestTheCuratorMountsTheProjectListOnly(t *testing.T) {
	agent := baseBranchAgent(projectIntegration())
	agent.Name = "test-agent"
	spec := buildA2ACuratorDeployment(agent).Spec.Template.Spec
	var vol *corev1.Volume
	for i := range spec.Volumes {
		if spec.Volumes[i].Name == a2aCuratorGitopsStateVolumeName {
			vol = &spec.Volumes[i]
		}
	}
	if vol == nil || vol.ConfigMap == nil {
		t.Fatalf("no gitops-state ConfigMap volume on the curator: %+v", spec.Volumes)
	}
	if vol.ConfigMap.Name != "test-agent-gitops-state" || vol.ConfigMap.Optional == nil || !*vol.ConfigMap.Optional {
		t.Errorf("volume = %+v, want the agent's gitops-state, optional", vol.ConfigMap)
	}
	var keys []string
	for _, item := range vol.ConfigMap.Items {
		keys = append(keys, item.Key)
		if item.Path != item.Key {
			t.Errorf("item %s mounted at %s", item.Key, item.Path)
		}
	}
	if len(keys) != 1 || keys[0] != gitopsStateProjectReposKey {
		t.Errorf("items = %v, want project_repos alone", keys)
	}
	mounted := false
	for _, m := range spec.Containers[0].VolumeMounts {
		if m.Name == a2aCuratorGitopsStateVolumeName {
			mounted = m.MountPath == "/etc/gitops" && m.ReadOnly
		}
	}
	if !mounted {
		t.Errorf("the curator container doesn't mount the list read-only at /etc/gitops: %+v", spec.Containers[0].VolumeMounts)
	}
}

// A profile worker's copy of gitops-state leaves project_repos out: the
// broker answers a refused caller as if a project repository were
// unregistered, and the list would name them to every profile.
func TestAProfileWorkerNeverSeesProjectRepos(t *testing.T) {
	out := profileWorkerGitopsStateData(map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://github.com/gke-labs/infra"}]`,
		gitopsStateProjectReposKey: `[{"type":"github","url":"https://github.com/gke-labs/plans"}]`,
	})
	if v, ok := out[gitopsStateProjectReposKey]; ok {
		t.Errorf("the worker copy carries project_repos = %q", v)
	}
	if _, ok := out[gitopsStateManagedReposKey]; !ok {
		t.Errorf("the worker copy lost managed_repos")
	}
}

// An entry of managed_repos or context_repos that names a project repository
// (an administrator moved it to the project role; seeding only adds) is left
// out of the worker copy too, in any spelling of case, slash or .git. A
// project_repos that can't be read makes both lists unusable.
func TestAProfileWorkerNeverSeesAProjectRepositoryUnderAnotherList(t *testing.T) {
	out := profileWorkerGitopsStateData(map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://github.com/gke-labs/infra"},{"type":"github","url":"https://github.com/gke-labs/Plans.git"}]`,
		gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/gke-labs/plans/"}]`,
		gitopsStateProjectReposKey: `[{"type":"github","url":"https://github.com/gke-labs/plans"}]`,
	})
	if got := out[gitopsStateManagedReposKey]; got != `[{"type":"github","url":"https://github.com/gke-labs/infra"}]` {
		t.Errorf("managed_repos copy = %s, want infra alone", got)
	}
	if got := out[gitopsStateContextReposKey]; got != `[]` {
		t.Errorf("context_repos copy = %s, want an empty list", got)
	}

	out = profileWorkerGitopsStateData(map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://github.com/gke-labs/infra"}]`,
		gitopsStateProjectReposKey: `not a list`,
	})
	if got := out[gitopsStateManagedReposKey]; got != profileWorkerUnusableRepos {
		t.Errorf("managed_repos copy with an unreadable project_repos = %s, want it unusable", got)
	}

	// No project_repos: copied as before.
	out = profileWorkerGitopsStateData(map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://github.com/gke-labs/infra"}]`,
	})
	if got := out[gitopsStateManagedReposKey]; got != `[{"type":"github","url":"https://github.com/gke-labs/infra"}]` {
		t.Errorf("managed_repos copy with no project_repos = %s", got)
	}
}

// gitops_repo is left out of the worker copy when it names a project
// repository (the source keeps an old value while the declaration doesn't
// resolve) or when project_repos can't be read; otherwise it is copied.
func TestAProfileWorkerNeverSeesAProjectRepositoryAsItsGitOpsRepo(t *testing.T) {
	project := `[{"type":"github","url":"https://github.com/10x/plans"}]`
	for _, gitops := range []string{"git@github.com:10x/plans.git", `{"type":"github","url":"https://github.com/10x/Plans"}`} {
		out := profileWorkerGitopsStateData(map[string]string{
			gitopsStateGitOpsRepoKey:   gitops,
			gitopsStateProjectReposKey: project,
		})
		if v, ok := out[gitopsStateGitOpsRepoKey]; ok {
			t.Errorf("gitops_repo %s naming a project repository was copied as %q", gitops, v)
		}
	}
	out := profileWorkerGitopsStateData(map[string]string{
		gitopsStateGitOpsRepoKey:   "https://github.com/10x/infra",
		gitopsStateProjectReposKey: `not a list`,
	})
	if v, ok := out[gitopsStateGitOpsRepoKey]; ok {
		t.Errorf("gitops_repo copied as %q with an unreadable project_repos", v)
	}
	out = profileWorkerGitopsStateData(map[string]string{
		gitopsStateGitOpsRepoKey:   "https://github.com/10x/infra",
		gitopsStateProjectReposKey: project,
	})
	if got := out[gitopsStateGitOpsRepoKey]; got != "https://github.com/10x/infra" {
		t.Errorf("gitops_repo copy = %q, want it copied", got)
	}
	// And an scp spelling of a project repository in managed_repos is hidden
	// by an https one in project_repos.
	out = profileWorkerGitopsStateData(map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"git@github.com:10x/plans.git"}]`,
		gitopsStateProjectReposKey: project,
	})
	if got := out[gitopsStateManagedReposKey]; got != `[]` {
		t.Errorf("managed_repos copy = %s, want the scp spelling hidden", got)
	}
}

// The worker filter compares repositories, not url strings.
func TestProfileWorkerRepoKeyComparesRepositories(t *testing.T) {
	want := "github.com/gke-labs/plans"
	for _, url := range []string{
		"https://github.com/gke-labs/plans",
		"https://GitHub.com/gke-labs/Plans.git",
		"https://github.com//gke-labs/plans/",
		"https://token@github.com/gke-labs/plans",
		"git@github.com:gke-labs/plans.git",
		"ssh://git@ssh.github.com/gke-labs/plans",
		"https://www.github.com/gke-labs/plans",
		"gke-labs/plans",
	} {
		if got := profileWorkerRepoKey(url); got != want {
			t.Errorf("profileWorkerRepoKey(%q) = %q, want %q", url, got, want)
		}
	}
	// A port after a scheme is dropped: the same repository on another
	// port is the same one to hide.
	for _, url := range []string{"https://ghe.example.com:8443/acme/plans", "ssh://git@ghe.example.com:22/acme/plans.git", "https://ghe.example.com/acme/plans"} {
		if got := profileWorkerRepoKey(url); got != "ghe.example.com/acme/plans" {
			t.Errorf("profileWorkerRepoKey(%q) = %q, want ghe.example.com/acme/plans", url, got)
		}
	}
	// An owner that starts with a digit: an scp remote stays an scp remote.
	for _, url := range []string{"git@github.com:10x/plans.git", "https://github.com/10x/plans", "github.com:10x/plans"} {
		if got := profileWorkerRepoKey(url); got != "github.com/10x/plans" {
			t.Errorf("profileWorkerRepoKey(%q) = %q, want github.com/10x/plans", url, got)
		}
	}
	if profileWorkerRepoKey("https://github.com/gke-labs/plans-2") == want {
		t.Errorf("another repository compared equal")
	}
}

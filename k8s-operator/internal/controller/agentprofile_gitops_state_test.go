package controller

import (
	"context"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	gitopsStateTestManaged = `[{"type":"github","url":"https://github.com/acme/gitops"},{"type":"github","url":"https://github.com/acme/apps"}]`
	gitopsStateTestGitOps  = `{"type":"github","url":"https://github.com/acme/gitops"}`
)

// gitopsStateEnvOf is the worker container's gitops-state variables, by name.
func gitopsStateEnvOf(t *testing.T, spec corev1.PodSpec) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, e := range spec.Containers[0].Env {
		for _, k := range profileWorkerGitopsStateEnvNames {
			if e.Name == k.env {
				out[e.Name] = e.Value
			}
		}
	}
	return out
}

// A profile worker has no state mount and no kubectl read, so it gets the
// gitops-state keys its report store key is resolved from as environment
// (gke-labs/kube-agents#7632): the three keys, verbatim, in both the pool's
// pod and the Job's; context_repos and any other key stay off. With no
// ConfigMap nothing renders; a live ConfigMap that registers no repository
// renders managed_repos empty (no forge) and nothing else.
func TestTheWorkerPodCarriesTheGitopsStateItsStoreKeyNeeds(t *testing.T) {
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	full := map[string]string{
		gitopsStateManagedReposKey: gitopsStateTestManaged,
		gitopsStateGitOpsRepoKey:   gitopsStateTestGitOps,
		gitopsStateGitHubHostKey:   "ghe.example.com",
		gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`,
		"something_else":           "x",
	}
	want := map[string]string{
		"GITOPS_STATE_MANAGED_REPOS": gitopsStateTestManaged,
		"GITOPS_STATE_GITOPS_REPO":   gitopsStateTestGitOps,
		"GITOPS_STATE_GITHUB_HOST":   "ghe.example.com",
	}
	for _, mode := range []profileWorkerMode{profileWorkerPool, profileWorkerOneShot} {
		spec := buildProfileWorkerPodSpec(agent, &profile, "read", "agentprofile-auditor-read", mode, false, full)
		got := gitopsStateEnvOf(t, spec)
		if len(got) != len(want) {
			t.Errorf("mode %v: gitops-state env %v, want %v", mode, got, want)
		}
		for k, v := range want {
			if got[k] != v {
				t.Errorf("mode %v: %s=%q, want %q", mode, k, got[k], v)
			}
		}
		for _, e := range spec.Containers[0].Env {
			if e.Value == full[gitopsStateContextReposKey] || e.Value == "x" {
				t.Errorf("mode %v: %s carries a key the store key doesn't read", mode, e.Name)
			}
		}
	}
	pool := buildProfilePool(agent, &profile, "read", "agentprofile-auditor-read", false, full)
	job := buildProfileJobTemplateAt(agent, &profile, "read", false, "", full)
	for name, spec := range map[string]corev1.PodSpec{"pool": pool.Spec.Template.Spec, "Job template": job.Spec} {
		if got := gitopsStateEnvOf(t, spec)["GITOPS_STATE_MANAGED_REPOS"]; got != gitopsStateTestManaged {
			t.Errorf("the %s: GITOPS_STATE_MANAGED_REPOS=%q, want the ConfigMap's list", name, got)
		}
	}

	// No ConfigMap yet: nothing rendered, the pod as before.
	bare := buildProfileWorkerPodSpec(agent, &profile, "read", "agentprofile-auditor-read", profileWorkerPool, false, nil)
	if got := gitopsStateEnvOf(t, bare); len(got) != 0 {
		t.Errorf("no ConfigMap: gitops-state env %v, want none", got)
	}
	// A live ConfigMap that registers no repository (an install with no
	// forge leaves the key out): managed_repos rendered empty, which the
	// reader takes as no forge, and nothing else.
	for name, state := range map[string]map[string]string{
		"no keys":            {},
		"blank keys":         {gitopsStateManagedReposKey: "", gitopsStateGitOpsRepoKey: "  ", gitopsStateGitHubHostKey: ""},
		"context_repos only": {gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`},
	} {
		spec := buildProfileWorkerPodSpec(agent, &profile, "read", "agentprofile-auditor-read", profileWorkerPool, false, state)
		got := gitopsStateEnvOf(t, spec)
		if v, ok := got["GITOPS_STATE_MANAGED_REPOS"]; len(got) != 1 || !ok || v != "" {
			t.Errorf("%s: gitops-state env %v, want GITOPS_STATE_MANAGED_REPOS empty and nothing else", name, got)
		}
	}
	only := buildProfileWorkerPodSpec(agent, &profile, "read", "agentprofile-auditor-read", profileWorkerPool, false,
		map[string]string{gitopsStateManagedReposKey: gitopsStateTestManaged})
	if got := gitopsStateEnvOf(t, only); len(got) != 1 || got["GITOPS_STATE_MANAGED_REPOS"] != gitopsStateTestManaged {
		t.Errorf("managed_repos alone renders %v, want that one variable", got)
	}
}

// Both renderings of a profile worker, the warm pool and the Job template,
// take the gitops state from the live ConfigMap, repositories the reconcile
// merged in since the seed included, and the next pass after the ConfigMap
// changes renders the change into both. With no ConfigMap neither carries
// any.
func TestBothWorkerRendersTakeTheLiveGitopsState(t *testing.T) {
	agent := a2aTestAgent()
	live := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data: map[string]string{
			gitopsStateManagedReposKey: gitopsStateTestManaged,
			gitopsStateGitOpsRepoKey:   gitopsStateTestGitOps,
		},
	}
	r, c := jobTemplateTestReconciler(t, agent, live)
	ctx := context.Background()
	profiles := []agentv1alpha1.AgentProfile{unattendedProfile(agent, "tse")}
	pns := profileNamespaceName(agent)
	renders := func() map[string]corev1.PodSpec {
		t.Helper()
		if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, profiles, true); err != nil || profileErr != nil {
			t.Fatalf("reconcile: %v / %v", err, profileErr)
		}
		var pool appsv1.Deployment
		if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: profilePoolName("tse", agentv1alpha1.AgentProfileTierRead)}, &pool); err != nil {
			t.Fatalf("the read tier's warm pool: %v", err)
		}
		out := map[string]corev1.PodSpec{"pool": pool.Spec.Template.Spec}
		for _, name := range []string{dispatchJobTemplatePrefix + "tse", dispatchJobTierTemplatePrefix + "tse.read"} {
			var param agentv1alpha1.DispatchJobTemplate
			if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: name}, &param); err != nil {
				t.Fatalf("the param %s: %v", name, err)
			}
			held, ok := dispatchJobParamTemplate(&param)
			if !ok {
				t.Fatalf("%s holds no template", name)
			}
			out[name] = held.Spec
		}
		return out
	}
	check := func(stage string, want map[string]string) {
		t.Helper()
		for name, spec := range renders() {
			got := gitopsStateEnvOf(t, spec)
			if len(got) != len(want) {
				t.Errorf("%s: the %s carries %v, want %v", stage, name, got, want)
				continue
			}
			for k, v := range want {
				if got[k] != v {
					t.Errorf("%s: the %s has %s=%q, want %q", stage, name, k, got[k], v)
				}
			}
		}
	}

	check("first pass", map[string]string{
		"GITOPS_STATE_MANAGED_REPOS": gitopsStateTestManaged,
		"GITOPS_STATE_GITOPS_REPO":   gitopsStateTestGitOps,
	})

	// A repository registered since, and the gitops role gone.
	added := `[{"type":"github","url":"https://github.com/acme/gitops"},{"type":"github","url":"https://github.com/acme/apps"},{"type":"github","url":"https://github.com/acme/infra"}]`
	if err := c.Get(ctx, types.NamespacedName{Namespace: live.Namespace, Name: live.Name}, live); err != nil {
		t.Fatal(err)
	}
	live.Data = map[string]string{gitopsStateManagedReposKey: added}
	if err := c.Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	check("after the ConfigMap changed", map[string]string{"GITOPS_STATE_MANAGED_REPOS": added})

	// A list the operator can't use reaches the worker as the marker, which
	// its reader refuses, never as an empty list (no forge).
	for stage, bad := range map[string]string{
		"an unparseable list":      `not json`,
		"one entry not a repo URL": `[{"type":"github","url":"https://github.com/acme/infra"},{"type":"github","url":"::"}]`,
	} {
		if err := c.Get(ctx, types.NamespacedName{Namespace: live.Namespace, Name: live.Name}, live); err != nil {
			t.Fatal(err)
		}
		live.Data = map[string]string{gitopsStateManagedReposKey: bad}
		if err := c.Update(ctx, live); err != nil {
			t.Fatal(err)
		}
		check(stage, map[string]string{"GITOPS_STATE_MANAGED_REPOS": profileWorkerUnusableRepos})
	}

	if err := c.Delete(ctx, live); err != nil {
		t.Fatal(err)
	}
	check("with no ConfigMap", map[string]string{})
}

// A credential an administrator pasted into the live ConfigMap (userinfo in a
// clone URL) never reaches a profile worker's pod spec: each entry is rebuilt
// from its host and path. A list that doesn't parse, or holds an entry that
// doesn't, renders nothing.
func TestProfileWorkerGitopsStateDropsUserinfo(t *testing.T) {
	got, ok := profileWorkerManagedRepos(`[{"type":"github","url":"https://x:ghp_secret@github.com/acme/infra"},{"type":"gitlab","url":"git@gitlab.example.com:team/app.git"}]`)
	if !ok {
		t.Fatal("a parseable list was refused")
	}
	if strings.Contains(got, "ghp_secret") || strings.Contains(got, "x:") || strings.Contains(got, "git@") {
		t.Errorf("rendered list keeps userinfo: %s", got)
	}
	if want := `[{"type":"github","url":"https://github.com/acme/infra"},{"type":"gitlab","url":"https://gitlab.example.com/team/app"}]`; got != want {
		t.Errorf("rendered list = %s, want %s", got, want)
	}
	if _, ok := profileWorkerManagedRepos(`not json`); ok {
		t.Error("an unparseable list rendered")
	}
	if got, ok := profileWorkerManagedRepos(`[{"type":"github","url":"https://github.com/acme/infra"},{"type":"github","url":"::"}]`); ok {
		t.Errorf("a list with an entry that doesn't parse rendered shorter: %s", got)
	}
	if got, ok := profileWorkerRepoValue("git@gitlab.example.com:team/app.git"); !ok || got != "https://gitlab.example.com/team/app" {
		t.Errorf("an scp remote = %q, %v; want it rebuilt with its host", got, ok)
	}
	for _, unusable := range []string{`[{"url":"https://github.com/acme/fleet"}]`, `[{"type":"github"}]`, `[null]`, `[{"type":" ","url":" "}]`} {
		if got, ok := profileWorkerManagedRepos(unusable); ok {
			t.Errorf("%s, whose entries are all unusable, rendered %q; want refused, so the worker gets the marker", unusable, got)
		}
	}
	if got, ok := profileWorkerManagedRepos(`[{"type":"github"},{"type":"github","url":"https://github.com/acme/fleet"}]`); !ok || got != `[{"type":"github","url":"https://github.com/acme/fleet"}]` {
		t.Errorf("a blank entry beside a usable one = %q, %v; want the usable one, as the mount's reader reads it", got, ok)
	}
	for _, empty := range []string{"", "[]", " [] "} {
		if got, ok := profileWorkerManagedRepos(empty); !ok || got != "" {
			t.Errorf("%q = %q, %v; want empty and accepted (no forge)", empty, got, ok)
		}
	}
	if got, ok := profileWorkerManagedRepos(""); !ok || got != "" {
		t.Errorf("an empty list = %q, %v; want empty and accepted", got, ok)
	}
	if got, ok := profileWorkerGitOpsRepo(`{"type":"github","url":"https://tok@github.com/acme/infra"}`); !ok || got != `{"type":"github","url":"https://github.com/acme/infra"}` {
		t.Errorf("gitops_repo entry with userinfo = %q, %v", got, ok)
	}
	if got, ok := profileWorkerRepoValue("https://tok@github.com/acme/infra"); !ok || got != "https://github.com/acme/infra" {
		t.Errorf("a URL with userinfo = %q, %v", got, ok)
	}
	if got, ok := profileWorkerRepoValue("acme/infra"); !ok || got != "acme/infra" {
		t.Errorf("a bare gitops_repo = %q, %v", got, ok)
	}
}

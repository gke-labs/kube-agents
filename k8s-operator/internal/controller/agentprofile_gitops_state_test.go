package controller

import (
	"context"
	"os"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	gitopsStateTestManaged = `[{"type":"github","url":"https://github.com/acme/gitops"},{"type":"github","url":"https://github.com/acme/apps"}]`
	gitopsStateTestGitOps  = `{"type":"github","url":"https://github.com/acme/gitops"}`
)

// gitopsStateMountOf is the worker container's mount of the gitops state's
// copy, and the volume behind it, or false when the pod has none.
func gitopsStateMountOf(spec corev1.PodSpec) (corev1.VolumeMount, corev1.Volume, bool) {
	for _, m := range spec.Containers[0].VolumeMounts {
		if m.MountPath != gitopsStateDir {
			continue
		}
		for _, v := range spec.Volumes {
			if v.Name == m.Name {
				return m, v, true
			}
		}
	}
	return corev1.VolumeMount{}, corev1.Volume{}, false
}

// Every profile worker pod, the warm pool's and the Job's, mounts the gitops
// state's copy read-only at the path the scripts' reader takes as the
// state's only source (gke-labs/kube-agents#7632). The pod spec names the
// copy and holds none of its data, so its size doesn't follow the
// repository list.
func TestEveryWorkerPodMountsTheGitopsStateCopyReadOnly(t *testing.T) {
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	pool := buildProfilePool(agent, &profile, "read", "agentprofile-auditor-read", false)
	job := buildProfileJobTemplateAt(agent, &profile, "read", false, "")
	for name, spec := range map[string]corev1.PodSpec{"pool": pool.Spec.Template.Spec, "Job template": job.Spec} {
		m, v, ok := gitopsStateMountOf(spec)
		if !ok {
			t.Errorf("the %s mounts nothing at %s", name, gitopsStateDir)
			continue
		}
		if !m.ReadOnly || m.SubPath != "" {
			t.Errorf("the %s: mount %+v, want read-only and whole (a subPath gets no updates)", name, m)
		}
		if v.ConfigMap == nil || v.ConfigMap.Name != profileGitopsStateName(agent) || v.ConfigMap.Optional == nil || !*v.ConfigMap.Optional {
			t.Errorf("the %s: volume %+v, want the copy %s, optional", name, v.VolumeSource, profileGitopsStateName(agent))
		}
		for _, e := range spec.Containers[0].Env {
			if strings.HasPrefix(e.Name, "GITOPS_STATE_") {
				t.Errorf("the %s carries %s; the state comes from the mount alone", name, e.Name)
			}
		}
	}
}

// The copy holds only the keys the report store key is resolved from, each
// rebuilt from the source; nothing else the source holds reaches the profile
// namespace. A key the source doesn't hold is left out.
func TestTheGitopsStateCopyHoldsOnlyTheStoreKeyFields(t *testing.T) {
	src := map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://x:ghp_secret@github.com/acme/gitops"}]`,
		gitopsStateGitOpsRepoKey:   `{"type":"github","url":"https://tok@github.com/acme/gitops"}`,
		gitopsStateGitHubHostKey:   "ghe.example.com",
		gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`,
		"inference_api_key":        "sk-not-for-the-copy",
		"anything_else":            "x",
	}
	got := profileWorkerGitopsStateData(src)
	want := map[string]string{
		gitopsStateManagedReposKey: `[{"type":"github","url":"https://github.com/acme/gitops"}]`,
		gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`,
		gitopsStateGitOpsRepoKey:   `{"type":"github","url":"https://github.com/acme/gitops"}`,
		gitopsStateGitHubHostKey:   "ghe.example.com",
	}
	if len(got) != len(want) {
		t.Errorf("copy holds keys %v, want exactly %v", keysOf(got), keysOf(want))
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	for _, v := range got {
		for _, leak := range []string{"ghp_secret", "tok@", "sk-not-for-the-copy"} {
			if strings.Contains(v, leak) {
				t.Errorf("the copy carries %q: %q", leak, v)
			}
		}
	}
	if got := profileWorkerGitopsStateData(map[string]string{gitopsStateGitHubHostKey: "ghe.example.com"}); len(got) != 1 {
		t.Errorf("a source holding only github_host copies %v", got)
	}
	if got := profileWorkerGitopsStateData(nil); len(got) != 0 {
		t.Errorf("no source copies %v", got)
	}
	for _, bad := range []string{`not json`, `[null]`} {
		if got := profileWorkerGitopsStateData(map[string]string{gitopsStateManagedReposKey: bad}); got[gitopsStateManagedReposKey] != profileWorkerUnusableRepos {
			t.Errorf("managed_repos %s copies %q, want the marker", bad, got[gitopsStateManagedReposKey])
		}
	}
}

// The scripts' test that the reader refuses the marker uses this exact text,
// so a change to one side fails here rather than going unnoticed.
func TestTheUnusableMarkerIsTheTextTheReaderTestRefuses(t *testing.T) {
	raw, err := os.ReadFile("../../../agents/platform/scripts/test_gitops_workspace.py")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"`+profileWorkerUnusableRepos+`"`) {
		t.Errorf("test_gitops_workspace.py no longer refuses %q; keep the two in step", profileWorkerUnusableRepos)
	}
}

func keysOf(m map[string]string) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	return out
}

// The reconcile keeps the copy in step with the live source, repositories
// merged in since the seed included, without changing a pod spec: a change
// of the list reaches running pods through the mount and rolls no pool.
// With no source the copy is empty; deleting the pools removes the copy.
func TestTheGitopsStateCopyFollowsTheLiveSource(t *testing.T) {
	agent := a2aTestAgent()
	live := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data: map[string]string{
			gitopsStateManagedReposKey: gitopsStateTestManaged,
			gitopsStateGitOpsRepoKey:   gitopsStateTestGitOps,
			gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`,
		},
	}
	r, c := jobTemplateTestReconciler(t, agent, live)
	ctx := context.Background()
	profiles := []agentv1alpha1.AgentProfile{unattendedProfile(agent, "tse")}
	pns := profileNamespaceName(agent)
	pass := func() (map[string]string, corev1.PodTemplateSpec) {
		t.Helper()
		if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, profiles, true); err != nil || profileErr != nil {
			t.Fatalf("reconcile: %v / %v", err, profileErr)
		}
		var cp corev1.ConfigMap
		if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: profileGitopsStateName(agent)}, &cp); err != nil {
			t.Fatalf("the copy: %v", err)
		}
		if !renderedByAgent(&cp, agent, profileGitopsStateComponent) {
			t.Errorf("the copy's labels %v don't mark it this agent's", cp.Labels)
		}
		var pool appsv1.Deployment
		if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: profilePoolName("tse", agentv1alpha1.AgentProfileTierRead)}, &pool); err != nil {
			t.Fatalf("the read tier's warm pool: %v", err)
		}
		return cp.Data, pool.Spec.Template
	}
	check := func(stage string, got, want map[string]string) {
		t.Helper()
		if len(got) != len(want) {
			t.Errorf("%s: the copy holds %v, want %v", stage, got, want)
			return
		}
		for k, v := range want {
			if got[k] != v {
				t.Errorf("%s: the copy's %s = %q, want %q", stage, k, got[k], v)
			}
		}
	}

	data, first := pass()
	check("first pass", data, map[string]string{
		gitopsStateManagedReposKey: gitopsStateTestManaged,
		gitopsStateGitOpsRepoKey:   gitopsStateTestGitOps,
		gitopsStateContextReposKey: `[{"type":"github","url":"https://github.com/acme/docs"}]`,
	})

	added := `[{"type":"github","url":"https://github.com/acme/gitops"},{"type":"github","url":"https://github.com/acme/apps"},{"type":"github","url":"https://github.com/acme/infra"}]`
	if err := c.Get(ctx, types.NamespacedName{Namespace: live.Namespace, Name: live.Name}, live); err != nil {
		t.Fatal(err)
	}
	live.Data = map[string]string{gitopsStateManagedReposKey: added}
	if err := c.Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	data, second := pass()
	check("after the source changed", data, map[string]string{gitopsStateManagedReposKey: added})
	if !equality.Semantic.DeepEqual(first, second) {
		t.Error("a change of the repository list changed the pool's pod template, which rolls the pool")
	}

	if err := c.Delete(ctx, live); err != nil {
		t.Fatal(err)
	}
	data, _ = pass()
	check("with no source", data, map[string]string{})

	if err := r.deleteProfilePools(ctx, agent); err != nil {
		t.Fatal(err)
	}
	var gone corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: pns, Name: profileGitopsStateName(agent)}, &gone); !apierrors.IsNotFound(err) {
		t.Errorf("after the pools are deleted the copy reads %v, want gone", err)
	}
}

// A credential an administrator pasted into the source (userinfo in a clone
// URL) never reaches the profile namespace, and everything else about an
// entry is kept as written, so the reader on a worker names and skips the
// same entries it does on a platform pod: ports, queries, fragments and scp
// remotes included.
func TestProfileWorkerRepoListCutsOnlyTheUserinfo(t *testing.T) {
	for name, tc := range map[string]struct{ in, want string }{
		"URL userinfo cut":                   {`[{"type":"github","url":"https://x:ghp_secret@github.com/acme/infra"}]`, `[{"type":"github","url":"https://github.com/acme/infra"}]`},
		"user only cut":                      {`[{"type":"github","url":"https://tok@github.com/acme/infra"}]`, `[{"type":"github","url":"https://github.com/acme/infra"}]`},
		"port kept":                          {`[{"type":"gitlab","url":"https://gitlab.corp:8443/g/p"}]`, `[{"type":"gitlab","url":"https://gitlab.corp:8443/g/p"}]`},
		"port and userinfo":                  {`[{"type":"gitea","url":"http://u:p@gitea.corp:3000/o/r"}]`, `[{"type":"gitea","url":"http://gitea.corp:3000/o/r"}]`},
		"schemeless port kept":               {`[{"type":"gitlab","url":"gitlab.corp:8443/g/p"}]`, `[{"type":"gitlab","url":"gitlab.corp:8443/g/p"}]`},
		"scp git login kept":                 {`[{"type":"gitlab","url":"git@gitlab.example.com:team/app.git"}]`, `[{"type":"gitlab","url":"git@gitlab.example.com:team/app.git"}]`},
		"ref kept, others dropped":           {`[{"type":"github","url":"github.com/acme/docs","ref":"main","note":"x"}]`, `[{"ref":"main","type":"github","url":"github.com/acme/docs"}]`},
		"non-object entry left out":          {`[1,"https://tok@github.com/x/y",{"type":"github","url":"github.com/acme/apps"}]`, `[{"type":"github","url":"github.com/acme/apps"}]`},
		"unusable entry kept for the reader": {`[{"type":"github"},{"type":"github","url":123}]`, `[{"type":"github"},{"type":"github"}]`},
		"trimmed, then userinfo cut":         {`[{"type":"github","url":" https://tok@github.com/acme/infra"}]`, `[{"type":"github","url":"https://github.com/acme/infra"}]`},
		"non-string ref kept, refused":       {`[{"type":"github","url":"github.com/acme/docs","ref":123},{"type":"github","url":"github.com/acme/wiki","ref":{}}]`, `[{"ref":"","type":"github","url":"github.com/acme/docs"},{"ref":"","type":"github","url":"github.com/acme/wiki"}]`},
		"null ref":                           {`[{"type":"github","url":"github.com/acme/docs","ref":null}]`, `[{"ref":"","type":"github","url":"github.com/acme/docs"}]`},
		"empty list":                         {`[]`, `[]`},
		"empty value":                        {``, ``},
	} {
		got, ok := profileWorkerRepoList(tc.in, nil)
		if !ok || got != tc.want {
			t.Errorf("%s: %s copies %q, %v; want %q", name, tc.in, got, ok, tc.want)
		}
	}
	// A value that can't be cleaned with certainty makes the whole list
	// unusable (the copy then holds the marker), never a copy that keeps it.
	for name, bad := range map[string]string{
		"not json":               `not json`,
		"JSON null":              `null`,
		"JSON null, spaced":      ` null `,
		"not a list":             `{"type":"github"}`,
		"only nulls":             `[null]`,
		"only non-objects":       `["https://tok@github.com/acme/infra"]`,
		"scp password":           `[{"type":"github","url":"user:tok@github.com:o/r"},{"type":"github","url":"github.com/acme/apps"}]`,
		"scp token as login":     `[{"type":"github","url":"ghp_secret@github.com:o/r"}]`,
		"token in a query":       `[{"type":"gitlab","url":"https://gitlab.corp/g/p.git?private_token=glpat-secret"}]`,
		"fragment":               `[{"type":"github","url":"github.com/acme/fleet#x"},{"type":"github","url":"github.com/acme/apps"}]`,
		"\"://\" not a scheme":   `[{"type":"github","url":"user:tok@github.com:o/r#://"}]`,
		"opaque scheme":          `[{"type":"github","url":"user:tok@github.com:o/r"}]`,
		"inner space":            `[{"type":"github","url":"https://github.com/acme/infra x@y"}]`,
		"@ in a schemeless path": `[{"type":"github","url":"github.com/acme/tok@infra"}]`,
		"git login, extra @":     `[{"type":"github","url":"git@github.com:o/r@tok"}]`,
	} {
		if got, ok := profileWorkerRepoList(bad, nil); ok {
			t.Errorf("%s: %s copies %q; want refused, so the copy holds the marker", name, bad, got)
		}
	}
	for _, src := range []string{
		`[{"type":"github","url":"https://x:ghp_secret@github.com/acme/infra"}]`,
		`[{"type":"github","url":"ghp_secret@github.com:o/r"}]`,
		`[{"type":"gitlab","url":"https://gitlab.corp/g/p.git?private_token=ghp_secret"}]`,
		`[{"type":"github","url":"user:ghp_secret@github.com:o/r#://"}]`,
		`[{"type":"github","url":" https://ghp_secret@github.com/acme/infra"}]`,
		`[{"type":"github","url":"\thttps://x:ghp_secret@github.com/acme/infra"}]`,
	} {
		if got := profileWorkerGitopsStateData(map[string]string{gitopsStateManagedReposKey: src})[gitopsStateManagedReposKey]; strings.Contains(got, "ghp_secret") {
			t.Errorf("%s: the copy carries the secret: %q", src, got)
		}
	}
	if got, ok := profileWorkerGitOpsRepo(`{"type":"github","url":"https://tok@github.com:8443/acme/infra"}`); !ok || got != `{"type":"github","url":"https://github.com:8443/acme/infra"}` {
		t.Errorf("gitops_repo entry with userinfo = %q, %v", got, ok)
	}
	if got, ok := profileWorkerGitOpsRepo("https://ghp_secret@github.com/acme/infra"); !ok || got != "https://github.com/acme/infra" {
		t.Errorf("a plain gitops_repo URL with userinfo = %q, %v; want the userinfo cut", got, ok)
	}
	if got, ok := profileWorkerStripUserinfo("ghp_secret@github.com/acme/fleet://x"); ok {
		t.Errorf("a value with \"://\" but no scheme prefix copies %q; want refused", got)
	}
	if got, ok := profileWorkerGitOpsRepo("acme/infra"); !ok || got != "acme/infra" {
		t.Errorf("a bare gitops_repo = %q, %v", got, ok)
	}
	if got := profileWorkerGitopsStateData(map[string]string{gitopsStateGitHubHostKey: "GHE.Example.com"}); got[gitopsStateGitHubHostKey] != "GHE.Example.com" {
		t.Errorf("a mixed-case github_host, which the reader lowercases and takes, copies %v", got)
	}
	if got := profileWorkerGitopsStateData(map[string]string{gitopsStateGitHubHostKey: "--flags-file=/x"}); len(got) != 0 {
		t.Errorf("a github_host that isn't a hostname copies %v", got)
	}
}

// A failed read of the source is an error, which withholds the pass's pools
// and Job templates, never an empty copy, which the reader would take as no
// repository registered.
func TestAFailedSourceReadWritesNoCopy(t *testing.T) {
	agent := a2aTestAgent()
	scheme := setupScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, chartProfileNamespace(agent)).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if key.Namespace == agent.Namespace && key.Name == agent.Name+gitopsStateConfigMapSuffix {
				return apierrors.NewServiceUnavailable("source read refused")
			}
			return cl.Get(ctx, key, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	if err := r.copyProfileGitopsState(context.Background(), agent); err == nil {
		t.Fatal("a failed source read returned no error")
	}
	var cp corev1.ConfigMap
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileGitopsStateName(agent)}, &cp); !apierrors.IsNotFound(err) {
		t.Errorf("a failed source read wrote a copy (%v): %v", err, cp.Data)
	}
}

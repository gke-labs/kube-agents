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
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestIntegrationSchemaRulesEnvtest pins the CEL rules on the forge declaration
// against a real API server: the two spellings are exclusive, a repository
// names a declared forge, and at most one repository is the GitOps one. The
// webhook refuses the same CRs, but the chart ships it off, so the schema is
// the refusal every install has; a dropped or mistyped marker would otherwise
// go unnoticed, because no unit test evaluates CEL.
func TestIntegrationSchemaRulesEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()

	const namespace = "git-integration"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	newAgent := func(name string, integration agentv1alpha1.IntegrationSpec) *agentv1alpha1.PlatformAgent {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
			},
		}
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: integration}
		return agent
	}

	gh := []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs"}}
	refused := map[string]struct {
		integration agentv1alpha1.IntegrationSpec
		message     string
	}{
		"both": {agentv1alpha1.IntegrationSpec{
			Forges: gh,
			GitHub: &agentv1alpha1.GitHubSpec{GitRepo: "gke-labs/kube-agents"},
		}, "or integration.github, not both"},
		"dangling": {agentv1alpha1.IntegrationSpec{
			Forges: gh,
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "gitlab", Repository: "group/project", Role: "context"}},
		}, "must name a forge declared in integration.forges"},
		"no-forges": {agentv1alpha1.IntegrationSpec{
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "gke-labs/kube-agents", Role: "gitops"}},
		}, "must name a forge declared in integration.forges"},
		"two-gitops": {agentv1alpha1.IntegrationSpec{
			Forges: gh,
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "infra", Role: "gitops"},
				{Forge: "github", Repository: "infra2", Role: "gitops"}},
		}, "at most one repository may have role gitops"},
		// The API server's own rules on credentialsRef, which hold with the
		// webhook off -- the chart ships it off.
		"gitlab-no-secret": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Namespace: "acme"}},
		}, "a gitlab forge needs credentialsRef.name"},
		"bad-secret-name": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "Bad_Name"}}},
		}, "credentialsRef.name"},
		// caBundleRef is for a self-managed host, and its names are the
		// API server's own, held with the webhook off. github.com, in any
		// spelling, takes no private CA.
		"github-ca-bundle": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs",
				CABundleRef: &agentv1alpha1.ForgeCABundleRef{Name: "gh-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		// A forge at another host names its provider, so a forge written for
		// a GitLab instance is never read as a GitHub Enterprise Server.
		"unnamed-provider-at-a-host": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "f", Host: "git.example.com", Namespace: "acme"}},
		}, "names its provider"},
		"github-com-named-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Host: "SSH.GitHub.com", Namespace: "gke-labs",
				CABundleRef: &agentv1alpha1.ForgeCABundleRef{Name: "gh-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		"gitea-http-external": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gitea", Provider: "gitea", Host: "gitea.example.com",
				Scheme:         "http",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"}}},
		}, "scheme http sends the forge token unencrypted"},
		"gitea-http-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gitea", Provider: "gitea", Host: "gitea.gitea.svc.cluster.local",
				Scheme:         "http",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gitea-ca"}}},
		}, "caBundleRef cannot be set when scheme is http"},
		"gitlab-com-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gl-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		"gitlab-com-named-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Host: "WWW.GitLab.com", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gl-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		"bad-ca-name": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Host: "gitlab.example.com", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "Bad_Name"}}},
		}, "caBundleRef.name"},
		"dotdot-ca-key": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Host: "gitlab.example.com", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gl-ca", Key: ".."}}},
		}, "caBundleRef.key may not be . or start with .."},
		// The Bitbucket rules the API server holds with the webhook off: a
		// credential on both providers, a host on Data Center, no CA at
		// bitbucket.org, identity on the Bitbucket providers only, and a host
		// with no port and no path on every provider.
		"bitbucket-no-secret": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "bb", Provider: "bitbucket", Namespace: "acme"}},
		}, "a bitbucket or bitbucket-datacenter forge needs credentialsRef.name"},
		"bitbucket-dc-no-secret": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "dc", Provider: "bitbucket-datacenter", Host: "bitbucket.example.com",
				Namespace: "ACME"}},
		}, "a bitbucket or bitbucket-datacenter forge needs credentialsRef.name"},
		"bitbucket-dc-no-host": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "dc", Provider: "bitbucket-datacenter", Namespace: "ACME",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "dc-token"}}},
		}, "a bitbucket-datacenter forge needs host"},
		"bitbucket-org-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "bb", Provider: "bitbucket", Host: "WWW.Bitbucket.org", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "bb-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "bb-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		"host-port": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "dc", Provider: "bitbucket-datacenter", Host: "bitbucket.example.com:7990",
				Namespace: "ACME", CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "dc-token"}}},
		}, "host is the hostname alone, with no port and no path"},
		"host-context-path": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "dc", Provider: "bitbucket-datacenter", Host: "bitbucket.example.com/bitbucket",
				Namespace: "ACME", CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "dc-token"}}},
		}, "host is the hostname alone, with no port and no path"},
		"identity-on-gitlab": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Namespace: "acme", Identity: "agent",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"}}},
		}, "identity is for a bitbucket, bitbucket-datacenter, or azure-devops forge"},
		"identity-on-github": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs", Identity: "agent"}},
		}, "identity is for a bitbucket, bitbucket-datacenter, or azure-devops forge"},
		"azure-devops-no-secret": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "ado", Provider: "azure-devops", Namespace: "myorg/myproj"}},
		}, "an azure-devops forge needs credentialsRef.name"},
		"azure-devops-default-host-ca": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "ado", Provider: "azure-devops", Host: "dev.azure.com", Namespace: "myorg/myproj",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "ado-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "ado-ca"}}},
		}, "caBundleRef is for a self-managed host"},
		"identity-with-space": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "bb", Provider: "bitbucket", Namespace: "acme", Identity: "two words",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "bb-token"}}},
		}, "spec.integration.forges[0].identity"},
		"bad-ca-key": {agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Host: "gitlab.example.com", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"},
				CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gl-ca", Key: "no spaces"}}},
		}, "caBundleRef.key"},
	}
	// baseBranch is held to the branch names the broker's
	// providers/validate.validate_branch accepts: the pattern and the length
	// for the characters and the leading one, the CEL rules for HEAD and the
	// sequences git refuses.
	gitops := func(base string) []agentv1alpha1.RepositorySpec {
		return []agentv1alpha1.RepositorySpec{{Forge: "github", Repository: "infra", Role: "gitops", BaseBranch: base}}
	}
	for name, tc := range map[string]struct{ base, message string }{
		"base-leading-dash":   {"-main", "spec.integration.repositories[0].baseBranch"},
		"base-space":          {"my branch", "spec.integration.repositories[0].baseBranch"},
		"base-leading-under":  {"_release", "spec.integration.repositories[0].baseBranch"},
		"base-at":             {"release@2026", "spec.integration.repositories[0].baseBranch"},
		"base-too-long":       {strings.Repeat("a", 201), "spec.integration.repositories[0].baseBranch"},
		"base-head":           {"HEAD", "may not be HEAD"},
		"base-dotdot":         {"a..b", "no '..'"},
		"base-slash-dot":      {"a/.b", "no '..'"},
		"base-double-slash":   {"a//b", "no '..'"},
		"base-lock-component": {"a.lock/b", "no '..'"},
		"base-lock":           {"main.lock", "may not end in"},
		"base-trailing-slash": {"main/", "may not end in"},
		"base-trailing-dot":   {"main.", "may not end in"},
		"base-ref-under":      {"refs/heads/_release", "after refs/heads/"},
		"base-ref-head":       {"refs/heads/HEAD", "after refs/heads/"},
		"base-ref-empty":      {"refs/heads/", "may not end in"},
		// One spelling per branch, as the broker reads it: the name, or
		// refs/heads/ and the name.
		"base-heads":        {"heads/x", "may not start with heads/"},
		"base-ref-ref":      {"refs/heads/refs/heads/x", "one refs/heads/ prefix"},
		"base-ref-ref-head": {"refs/heads/refs/heads/HEAD", "one refs/heads/ prefix"},
		"base-ref-heads":    {"refs/heads/heads/x", "one refs/heads/ prefix"},
	} {
		refused[name] = struct {
			integration agentv1alpha1.IntegrationSpec
			message     string
		}{agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: gitops(tc.base)}, tc.message}
	}
	// A context or project repository is never written: its branch pin is
	// the ref in the gitops-state ConfigMap, so a base on it is refused.
	for _, role := range []string{"context", "project"} {
		refused["base-"+role] = struct {
			integration agentv1alpha1.IntegrationSpec
			message     string
		}{agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "kubernetes/kubernetes", Role: role, BaseBranch: "main"}}},
			"baseBranch may not be set on a context or project repository"}
	}
	for name, tc := range refused {
		err := cl.Create(ctx, newAgent(name, tc.integration))
		if !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), tc.message) {
			t.Errorf("creating a PlatformAgent (%s) = %v, want the schema's Invalid refusal %q", name, err, tc.message)
		}
	}

	for name, integration := range map[string]agentv1alpha1.IntegrationSpec{
		"lists": {Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "infra", Role: "gitops"},
			{Forge: "github", Repository: "apps", Role: "managed"},
			{Forge: "github", Repository: "kubernetes/kubernetes", Role: "context"}}},
		"forge-only": {Forges: gh},
		"gitlab": {Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Namespace: "acme",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}}},
		"gitlab-ca": {Forges: []agentv1alpha1.ForgeSpec{{Name: "gl", Provider: "gitlab", Host: "gitlab.example.com",
			Namespace:      "acme",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"},
			CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gitlab-forge-ca"}}}},
		// A GitHub Enterprise Server forge, with and without its private CA.
		"ghes": {Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Host: "ghe.example.com",
			Namespace: "acme"}}, Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "infra", Role: "gitops"}}},
		"ghes-ca": {Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Host: "ghe.example.com",
			Namespace:   "acme",
			CABundleRef: &agentv1alpha1.ForgeCABundleRef{Name: "ghe-ca"}}}},
		// The API server admits both Bitbucket providers.
		"bitbucket": {Forges: []agentv1alpha1.ForgeSpec{{Name: "bb", Provider: "bitbucket", Namespace: "acme",
			Identity:       "{0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "bb-token"}}}},
		"bitbucket-datacenter": {Forges: []agentv1alpha1.ForgeSpec{{Name: "dc", Provider: "bitbucket-datacenter",
			Host: "bitbucket.example.com", Namespace: "ACME", Identity: "svc-agent@example.com",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "dc-token"},
			CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "dc-ca"}}}},
		"azure-devops": {Forges: []agentv1alpha1.ForgeSpec{{Name: "ado", Provider: "azure-devops",
			Namespace: "myorg/myproj", Identity: "agent@example.com",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "ado-token"}}}},
		"azure-devops-server": {Forges: []agentv1alpha1.ForgeSpec{{Name: "ado-server", Provider: "azure-devops",
			Host: "ado.example.com", Namespace: "DefaultCollection/myproj",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "ado-token"},
			CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "ado-ca"}}}},
		"alias":    {GitHub: &agentv1alpha1.GitHubSpec{GitRepo: "gke-labs/kube-agents"}},
		"base":     {Forges: gh, Repositories: gitops("release/2026")},
		"base-max": {Forges: gh, Repositories: gitops(strings.Repeat("a", 200))},
		"base-ref": {Forges: gh, Repositories: gitops("refs/heads/main")},
		// A name that only contains heads/ or refs/heads/ is a branch name.
		"base-ref-nested":  {Forges: gh, Repositories: gitops("refs/heads/release/heads/x")},
		"base-heads-inner": {Forges: gh, Repositories: gitops("team/heads/x")},
		"base-managed": {Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "apps", Role: "managed", BaseBranch: "main"}}},
		"base-context-empty": {Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "kubernetes/kubernetes", Role: "context", BaseBranch: ""}}},
	} {
		if err := cl.Create(ctx, newAgent(name, integration)); err != nil {
			t.Errorf("creating a PlatformAgent (%s) = %v, want it admitted", name, err)
		}
	}
}

// TestARoleMoveLeavesManagedReposEnvtest moves the gitops role to another
// repository against a real API server, with the former one declared as
// context: the former one leaves managed_repos with no edit of the ConfigMap,
// an entry added by hand stays, and the ManagedRepositoriesNotDeclared
// condition names that one.
func TestARoleMoveLeavesManagedReposEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()

	const namespace = "role-move"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	forges := []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs"}}
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   envtestHarnessProject,
				Location:    envtestHarnessLocation,
				ClusterName: envtestHarnessCluster,
			},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
				Forges: forges,
				Repositories: []agentv1alpha1.RepositorySpec{
					{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps}},
			}},
		},
	}
	if err := cl.Create(ctx, agent); err != nil {
		t.Fatalf("creating PlatformAgent: %v", err)
	}
	if err := cl.Create(ctx, shellSandboxKeysSecret(agent)); err != nil {
		t.Fatalf("creating sandbox keys Secret: %v", err)
	}
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	reconcile := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		// The first pass of a new CR adds the finalizer and returns.
		for range 2 {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile failed: %v", err)
			}
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
			t.Fatalf("reading the PlatformAgent back: %v", err)
		}
		return got
	}
	state := &corev1.ConfigMap{}
	stateKey := client.ObjectKey{Name: "test-agent-gitops-state", Namespace: namespace}

	seeded := reconcile()
	if err := cl.Get(ctx, stateKey, state); err != nil {
		t.Fatalf("reading the gitops-state ConfigMap: %v", err)
	}
	const former = `{"type":"github","url":"https://github.com/gke-labs/infra"}`
	if state.Data["managed_repos"] != "["+former+"]" {
		t.Fatalf("managed_repos = %s after the first reconcile, expected the gitops repository", state.Data["managed_repos"])
	}
	if cond := meta.FindStatusCondition(seeded.Status.Conditions, managedReposNotDeclaredConditionType); cond != nil {
		t.Errorf("%s = %v on a seeded list, expected it absent", managedReposNotDeclaredConditionType, cond)
	}

	// An administrator adds a repository by hand, and the spec moves the role.
	const handAdded = `{"type":"github","url":"https://github.com/gke-labs/by-hand"}`
	state.Data["managed_repos"] = "[" + former + "," + handAdded + "]"
	if err := cl.Update(ctx, state); err != nil {
		t.Fatalf("adding an entry by hand: %v", err)
	}
	seeded.Spec.Integration.Repositories = []agentv1alpha1.RepositorySpec{
		{Forge: "github", Repository: "infra-v2", Role: agentv1alpha1.RepositoryRoleGitOps},
		{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleContext},
	}
	if err := cl.Update(ctx, seeded); err != nil {
		t.Fatalf("moving the gitops role: %v", err)
	}

	moved := reconcile()
	if err := cl.Get(ctx, stateKey, state); err != nil {
		t.Fatalf("reading the gitops-state ConfigMap: %v", err)
	}
	const current = `{"type":"github","url":"https://github.com/gke-labs/infra-v2"}`
	if declaredContextLeavesManagedRepos {
		if want := "[" + current + "," + handAdded + "]"; state.Data["managed_repos"] != want {
			t.Errorf("managed_repos = %s after the role move, expected %s", state.Data["managed_repos"], want)
		}
	}
	if state.Data["context_repos"] != "["+former+"]" {
		t.Errorf("context_repos = %s after the role move, expected the former gitops repository", state.Data["context_repos"])
	}
	if state.Data["gitops_repo"] != current {
		t.Errorf("gitops_repo = %s after the role move, expected %s", state.Data["gitops_repo"], current)
	}
	cond := meta.FindStatusCondition(moved.Status.Conditions, managedReposNotDeclaredConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != managedReposNotDeclaredReason {
		t.Fatalf("%s = %v after the role move, expected True/%s", managedReposNotDeclaredConditionType, cond, managedReposNotDeclaredReason)
	}
	if !strings.Contains(cond.Message, "managed_repos[") || strings.Contains(cond.Message, "by-hand") {
		t.Errorf("message %q: expected the kept entry named by its position alone", cond.Message)
	}
}

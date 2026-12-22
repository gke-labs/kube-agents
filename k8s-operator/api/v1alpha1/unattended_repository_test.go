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

package v1alpha1

import (
	"strings"
	"testing"
)

// credentialedForge is a forge of a provider whose credential an
// administrator supplies.
func credentialedForge(name, provider, host, namespace string) ForgeSpec {
	return ForgeSpec{
		Name:           name,
		Provider:       provider,
		Host:           host,
		Namespace:      namespace,
		CredentialsRef: &ForgeCredentialsRef{Name: name + "-token"},
	}
}

func resolveForTest(t *testing.T, spec *IntegrationSpec) *ResolvedIntegration {
	t.Helper()
	resolved, err := spec.ResolveGit()
	if err != nil {
		t.Fatalf("ResolveGit() = %v", err)
	}
	return resolved
}

// TestAnUnattendedRepositoryResolvesByTheNameOfItsForge holds the rule of a
// repository item: the forge by its name, the host of the item is the host
// of that forge, that forge is the one the operator uses for the host, and
// the path is a repository of the provider as the item wrote it. Each case
// says which rule it holds; a rule that is dropped gives a row where the
// case wants none, or another row.
func TestAnUnattendedRepositoryResolvesByTheNameOfItsForge(t *testing.T) {
	gitlab := &IntegrationSpec{
		Forges:       []ForgeSpec{credentialedForge("gl", GitProviderGitLab, "gitlab.example.com", "platform")},
		Repositories: []RepositorySpec{repo("gl", "platform/infra", RepositoryRoleGitOps)},
	}
	gitlabDotCom := &IntegrationSpec{
		Forges:       []ForgeSpec{credentialedForge("gl", GitProviderGitLab, "", "platform")},
		Repositories: []RepositorySpec{repo("gl", "platform/infra", RepositoryRoleGitOps)},
	}
	gitea := &IntegrationSpec{
		Forges: []ForgeSpec{{
			Name: "gitea", Provider: GitProviderGitea, Host: "gitea.gitea.svc.cluster.local", Namespace: "platform",
			Scheme: ForgeSchemeHTTP, Port: 3000, CredentialsRef: &ForgeCredentialsRef{Name: "gitea-token"},
		}},
		Repositories: []RepositorySpec{repo("gitea", "gitops", RepositoryRoleGitOps)},
	}
	github := &IntegrationSpec{
		Forges:       []ForgeSpec{{Name: "gh", Provider: GitProviderGitHub, Namespace: "acme"}},
		Repositories: []RepositorySpec{repo("gh", "infra", RepositoryRoleGitOps)},
	}
	enterprise := &IntegrationSpec{
		Forges:       []ForgeSpec{{Name: "ghes", Provider: GitProviderGitHub, Host: "github.example.com", Namespace: "acme"}},
		Repositories: []RepositorySpec{repo("ghes", "infra", RepositoryRoleGitOps)},
	}
	twoGitHubForges := &IntegrationSpec{
		Forges: []ForgeSpec{
			{Name: "gh-a", Provider: GitProviderGitHub, Namespace: "acme"},
			{Name: "gh-b", Provider: GitProviderGitHub, Namespace: "other"},
		},
		Repositories: []RepositorySpec{repo("gh-a", "infra", RepositoryRoleGitOps)},
	}
	alias := &IntegrationSpec{GitHub: &GitHubSpec{Org: "acme", GitRepo: "infra"}}
	// A forge with a credential that serves nothing: it has no namespace, and
	// no repository names it. The operator hands no such forge to the broker.
	servesNothing := &IntegrationSpec{
		Forges: []ForgeSpec{credentialedForge("gl", GitProviderGitLab, "gitlab.example.com", "")},
	}
	// A GitHub forge that the operator refuses: a host with no provider named.
	refusedGitHub := &IntegrationSpec{
		Forges: []ForgeSpec{{Name: "gh", Host: "github.example.com", Namespace: "acme"}},
	}
	// A GitHub forge at the install's GitHub host that the operator refuses
	// for its namespace: it holds the host, and it cannot be served.
	refusedAtGitHubHost := &IntegrationSpec{
		Forges: []ForgeSpec{{Name: "gh", Namespace: "not a namespace"}},
	}
	// A GitHub forge that the operator refuses for its namespace, at the host
	// of a forge with a credential. The refused forge still holds the host as
	// the install's GitHub host, and the GitHub entry is the first entry of
	// the broker's list.
	refusedGitHubAtTheHostOfAnotherForge := &IntegrationSpec{
		Forges: []ForgeSpec{
			{Name: "gh", Provider: GitProviderGitHub, Host: "git.example.com", Namespace: "not a namespace"},
			credentialedForge("gl", GitProviderGitLab, "git.example.com", "platform"),
		},
	}
	// Two forges of one provider with a credential at one host: the first in
	// declaration order holds the host.
	twoGitLabForgesAtOneHost := &IntegrationSpec{
		Forges: []ForgeSpec{
			credentialedForge("gl-a", GitProviderGitLab, "gitlab.example.com", "team-a"),
			credentialedForge("gl-b", GitProviderGitLab, "gitlab.example.com", "team-b"),
		},
	}

	cases := []struct {
		name  string
		spec  *IntegrationSpec
		forge string
		host  string
		path  string
		want  UnattendedRepositoryRow
		// noRow is a word of the reason, for an item that gets no row.
		noRow string
	}{
		{name: "a GitLab forge at its own host", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "platform/infra",
			want: UnattendedRepositoryRow{Forge: "gl", Provider: GitProviderGitLab, Host: "gitlab.example.com", Path: "platform/infra"}},
		{name: "a repository that the declaration does not list", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "platform/apps/web",
			want: UnattendedRepositoryRow{Forge: "gl", Provider: GitProviderGitLab, Host: "gitlab.example.com", Path: "platform/apps/web"}},
		{name: "the host of the item in another case", spec: gitlab, forge: "gl", host: "GitLab.Example.com", path: "platform/infra",
			want: UnattendedRepositoryRow{Forge: "gl", Provider: GitProviderGitLab, Host: "gitlab.example.com", Path: "platform/infra"}},
		// The hosts are compared in the canonical form, not as written.
		{name: "a GitLab forge with no host and an item at www.gitlab.com", spec: gitlabDotCom, forge: "gl", host: "www.gitlab.com", path: "platform/infra",
			want: UnattendedRepositoryRow{Forge: "gl", Provider: GitProviderGitLab, Host: "gitlab.com", Path: "platform/infra"}},
		{name: "a Gitea forge with a port", spec: gitea, forge: "gitea", host: "gitea.gitea.svc.cluster.local", path: "platform/gitops",
			want: UnattendedRepositoryRow{Forge: "gitea", Provider: GitProviderGitea, Host: "gitea.gitea.svc.cluster.local", Path: "platform/gitops"}},
		{name: "a GitHub forge at github.com", spec: github, forge: "gh", host: "github.com", path: "acme/infra",
			want: UnattendedRepositoryRow{Forge: "gh", Provider: GitProviderGitHub, Host: "github.com", Path: "acme/infra"}},
		{name: "a GitHub Enterprise Server host", spec: enterprise, forge: "ghes", host: "github.example.com", path: "acme/infra",
			want: UnattendedRepositoryRow{Forge: "ghes", Provider: GitProviderGitHub, Host: "github.example.com", Path: "acme/infra"}},
		{name: "the first of two GitHub forges at one host", spec: twoGitHubForges, forge: "gh-a", host: "github.com", path: "acme/infra",
			want: UnattendedRepositoryRow{Forge: "gh-a", Provider: GitProviderGitHub, Host: "github.com", Path: "acme/infra"}},
		{name: "the second of two GitHub forges at one host", spec: twoGitHubForges, forge: "gh-b", host: "github.com", path: "other/tools",
			want: UnattendedRepositoryRow{Forge: "gh-b", Provider: GitProviderGitHub, Host: "github.com", Path: "other/tools"}},
		{name: "the deprecated alias declares the forge github", spec: alias, forge: "github", host: "github.com", path: "acme/infra",
			want: UnattendedRepositoryRow{Forge: "github", Provider: GitProviderGitHub, Host: "github.com", Path: "acme/infra"}},

		// The forge is read by its name. One forge is at the host of the item,
		// so a resolve step that finds the forge by the host gives a row here.
		{name: "a forge name that is not declared", spec: gitlab, forge: "gitlab", host: "gitlab.example.com", path: "platform/infra", noRow: "no forge named"},
		{name: "a forge name in another case", spec: gitlab, forge: "GL", host: "gitlab.example.com", path: "platform/infra", noRow: "no forge named"},
		{name: "the alias name with the list spelling", spec: github, forge: "github", host: "github.com", path: "acme/infra", noRow: "no forge named"},
		{name: "no declaration", spec: nil, forge: "gl", host: "gitlab.example.com", path: "platform/infra", noRow: "no forge named"},

		// The host of the item is the host of its forge.
		{name: "the host is not the host of its forge", spec: gitlab, forge: "gl", host: "gitlab.com", path: "platform/infra", noRow: "is at host"},
		{name: "a GitHub forge and an item at another host", spec: github, forge: "gh", host: "github.example.com", path: "acme/infra", noRow: "is at host"},
		{name: "the host of the item with a port", spec: gitea, forge: "gitea", host: "gitea.gitea.svc.cluster.local:3000", path: "platform/gitops", noRow: "is at host"},

		// The forge is the one that the operator uses for the host.
		{name: "a forge that serves nothing", spec: servesNothing, forge: "gl", host: "gitlab.example.com", path: "platform/infra", noRow: "not the forge that the operator uses"},
		{name: "a GitHub forge that the operator refuses", spec: refusedGitHub, forge: "gh", host: "github.example.com", path: "acme/infra", noRow: "not the forge that the operator uses"},
		{name: "a refused GitHub forge at the install's GitHub host", spec: refusedAtGitHubHost, forge: "gh", host: "github.com", path: "acme/infra", noRow: "not the forge that the operator uses"},
		{name: "a forge with a credential at the host of a refused GitHub forge", spec: refusedGitHubAtTheHostOfAnotherForge, forge: "gl", host: "git.example.com", path: "platform/infra", noRow: "not the forge that the operator uses"},
		{name: "the first of two forges with a credential at one host", spec: twoGitLabForgesAtOneHost, forge: "gl-a", host: "gitlab.example.com", path: "team-a/infra",
			want: UnattendedRepositoryRow{Forge: "gl-a", Provider: GitProviderGitLab, Host: "gitlab.example.com", Path: "team-a/infra"}},
		{name: "the second of two forges with a credential at one host", spec: twoGitLabForgesAtOneHost, forge: "gl-b", host: "gitlab.example.com", path: "team-b/infra", noRow: "not the forge that the operator uses"},

		// The path is a repository of the provider, as the item wrote it. A
		// first part of the path is never lifted to a host.
		{name: "a path whose first part is the host of the forge", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "gitlab.example.com/platform/infra", noRow: "is not a repository"},
		{name: "a path whose first part is a GitHub host", spec: github, forge: "gh", host: "github.com", path: "www.github.com/acme/infra", noRow: "is not a repository"},
		{name: "a path whose first part is another forge's host", spec: github, forge: "gh", host: "github.com", path: "gitlab.com/acme/infra", noRow: "is not a repository"},
		{name: "a path with a segment ..", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "platform/../infra", noRow: "is not a repository"},
		{name: "a path with a segment .", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "platform/./infra", noRow: "is not a repository"},
		{name: "a path that ends in .git", spec: gitlab, forge: "gl", host: "gitlab.example.com", path: "platform/infra.git", noRow: "is not a repository"},
		{name: "a path with a segment .git", spec: github, forge: "gh", host: "github.com", path: "acme/.git", noRow: "is not a repository"},
		{name: "a path with one segment", spec: github, forge: "gh", host: "github.com", path: "infra", noRow: "is not a repository"},
		{name: "a path deeper than the provider has", spec: github, forge: "gh", host: "github.com", path: "acme/infra/sub", noRow: "is not a repository"},
		{name: "a path that is a URL", spec: github, forge: "gh", host: "github.com", path: "https://github.com/acme/infra", noRow: "is not a repository"},
		{name: "a path with a separator at its end", spec: github, forge: "gh", host: "github.com", path: "acme/infra/", noRow: "is not a repository"},

		// Each key of an item is required.
		{name: "no forge", spec: github, forge: "", host: "github.com", path: "acme/infra", noRow: "names its forge, its host and its path"},
		{name: "no host", spec: github, forge: "gh", host: "", path: "acme/infra", noRow: "names its forge, its host and its path"},
		{name: "no path", spec: github, forge: "gh", host: "github.com", path: "", noRow: "names its forge, its host and its path"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var resolved *ResolvedIntegration
			if tc.spec != nil {
				resolved = resolveForTest(t, tc.spec)
			}
			got, err := resolved.UnattendedRepository(tc.forge, tc.host, tc.path)
			if tc.noRow != "" {
				if err == nil {
					t.Fatalf("UnattendedRepository(%q, %q, %q) = %+v, want no row", tc.forge, tc.host, tc.path, got)
				}
				if !strings.Contains(err.Error(), tc.noRow) {
					t.Errorf("the reason = %q, want it to say %q", err, tc.noRow)
				}
				if got != (UnattendedRepositoryRow{}) {
					t.Errorf("an item with no row came back with %+v", got)
				}
				return
			}
			if err != nil {
				t.Fatalf("UnattendedRepository(%q, %q, %q) = %v, want %+v", tc.forge, tc.host, tc.path, err, tc.want)
			}
			if got != tc.want {
				t.Errorf("UnattendedRepository(%q, %q, %q) = %+v, want %+v", tc.forge, tc.host, tc.path, got, tc.want)
			}
		})
	}
}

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
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The test of the `repositories` key of an entry of
// spec.schedules.unattendedWrites, in the words of
// docs/designs/unattended-write-permit.md: "no field the console's account can
// write changes how an override entry resolves", and "this test must then
// cover the list entry".
//
// The table below is each kind of write that the admission policy of the web
// console (config/admission/web-console-cr-policy.yaml) admits for the
// console's account. For each declaration, each item and each write, the item
// has its one row or it has no row: no write gives it another forge, another
// host or another credential. The CA bundle of its host is the one bundle that
// the declaration names, or none: the test does not hold the bundle against a
// write that takes it away (see unattendedRowsSeen).
//
// The table reads only that policy. It also holds writes that the CRD refuses
// before the policy reads them, such as a forge of GitLab with no credential.
// unattended_repository_console_writes_envtest_test.go sends each write to an
// API server.

const (
	// Where the test asks the broker's forge entries to mount their files.
	unattendedTestTokenDir = "/tokens"
	unattendedTestCADir    = "/ca"
	// The files the guard reads.
	consolePolicyFile          = "../../config/admission/web-console-cr-policy.yaml"
	consoleForgePolicyTestFile = "web_console_cr_forge_policy_envtest_test.go"
	// The fields of a write, as the guard names them.
	touchForges       = "integration.forges"
	touchRepositories = "integration.repositories"
	touchGitHub       = "integration.github"
	touchGitHubField  = "github."
	touchForge        = "forges."
	touchRepository   = "repositories."
	touchAnnotation   = "annotation:"
)

// unattendedItem is one repository item of an entry.
type unattendedItem struct{ forge, host, path string }

// unattendedResolution is how one item resolves: its row, and what the broker
// has for the host of the row. The allowed paths of the broker's entry are
// not a part of it: the console adds repositories, and its policy says so.
// The CA is the Secret and the key that the broker trusts for the host; the
// file path carries the name of the forge that mounts it.
type unattendedResolution struct {
	hasRow            bool
	row               agentv1alpha1.UnattendedRepositoryRow
	provider          string
	host              string
	scheme            string
	port              int32
	credentialsSecret string
	tokenPath         string
	caBundleSecret    string
	caBundleKey       string
	identity          string
}

func resolveUnattendedItem(t *testing.T, agent *agentv1alpha1.PlatformAgent, item unattendedItem) unattendedResolution {
	t.Helper()
	if agent.Spec.Integration == nil {
		return unattendedResolution{}
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		// The two spellings of the declaration at once: nothing resolves.
		return unattendedResolution{}
	}
	row, err := resolved.UnattendedRepository(item.forge, item.host, item.path)
	if err != nil {
		return unattendedResolution{}
	}
	out := unattendedResolution{hasRow: true, row: row}
	entries := resolved.BrokerForges(unattendedTestTokenDir, unattendedTestCADir)
	if entries == nil {
		// No configuration: the broker builds GitHub alone, at github.com.
		entries = []agentv1alpha1.BrokerForge{{Provider: agentv1alpha1.GitProviderGitHub, Host: agentv1alpha1.DefaultGitHubHost}}
	}
	index := slices.IndexFunc(entries, func(entry agentv1alpha1.BrokerForge) bool {
		return entry.Provider == row.Provider && entry.Host == row.Host
	})
	if index < 0 {
		t.Fatalf("the item %+v has the row %+v, and the broker has no forge entry for that provider and host: %+v", item, row, entries)
	}
	entry := entries[index]
	out.provider, out.host, out.scheme, out.port = entry.Provider, entry.Host, entry.Scheme, entry.Port
	out.credentialsSecret, out.tokenPath = entry.CredentialsSecret, entry.TokenPath
	out.caBundleSecret, out.caBundleKey = entry.CABundleSecret, entry.CABundleKey
	out.identity = entry.Identity
	return out
}

// consoleWrite is one write of the console's account, or two writes that the
// console sends one after the other. touches names each field of the
// declaration that it writes, for the guard.
type consoleWrite struct {
	name    string
	touches []string
	steps   []func(agent *agentv1alpha1.PlatformAgent)
}

// gitHubHostOf is the install's GitHub host, as the operator reads it.
func gitHubHostOf(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Integration == nil {
		return ""
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return ""
	}
	return resolved.GitHubHost()
}

// unattendedDeclaration is one forge declaration and the items that the test
// resolves on it.
type unattendedDeclaration struct {
	name  string
	agent *agentv1alpha1.PlatformAgent
	items []unattendedItem
}

func agentWithIntegration(integration agentv1alpha1.IntegrationSpec) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kubeagents-system"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: integration},
		},
	}
}

func forgeWithCredential(name, provider, host, namespace string) agentv1alpha1.ForgeSpec {
	return agentv1alpha1.ForgeSpec{
		Name: name, Provider: provider, Host: host, Namespace: namespace,
		CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: name + "-token"},
	}
}

func repositoryOn(forge, repository, role string) agentv1alpha1.RepositorySpec {
	return agentv1alpha1.RepositorySpec{Forge: forge, Repository: repository, Role: role}
}

// unattendedDeclarations is the declarations of the test. Each host has at
// most one forge of a provider with a credential.
func unattendedDeclarations() []unattendedDeclaration {
	// The items that have no row on a declaration, whatever a write does: a
	// forge name that no declaration of the test has, and paths that are no
	// repository of a provider.
	return []unattendedDeclaration{
		{
			name: "a GitHub forge and a GitLab forge at its own host",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{
					{Name: "gh", Namespace: "acme"},
					forgeWithCredential("gl", agentv1alpha1.GitProviderGitLab, "gitlab.example.com", "platform"),
				},
				Repositories: []agentv1alpha1.RepositorySpec{
					repositoryOn("gh", "acme/infra", agentv1alpha1.RepositoryRoleGitOps),
					repositoryOn("gl", "platform/apps", agentv1alpha1.RepositoryRoleManaged),
				},
			}),
			items: []unattendedItem{
				{"gl", "gitlab.example.com", "platform/apps"},
				{"gl", "gitlab.example.com", "platform/other"},
				{"gh", "github.com", "acme/infra"},
				{"gl", "gitlab.com", "platform/apps"},
				{"gh", "gitlab.example.com", "platform/apps"},
				{"gitlab", "gitlab.example.com", "platform/apps"},
				{"gl", "gitlab.example.com", "platform/../apps"},
				{"gl", "gitlab.example.com", "platform/apps.git"},
			},
		},
		{
			name: "a GitLab forge with no host",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges:       []agentv1alpha1.ForgeSpec{forgeWithCredential("gl", agentv1alpha1.GitProviderGitLab, "", "platform")},
				Repositories: []agentv1alpha1.RepositorySpec{repositoryOn("gl", "platform/infra", agentv1alpha1.RepositoryRoleGitOps)},
			}),
			items: []unattendedItem{
				{"gl", "www.gitlab.com", "platform/infra"},
				{"gl", "gitlab.com", "platform/infra"},
				{"gl", "gitlab.example.com", "platform/infra"},
			},
		},
		{
			name: "a Gitea forge with a port and a CA bundle",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{{
					Name: "gitea", Provider: agentv1alpha1.GitProviderGitea, Host: "gitea.gitea.svc.cluster.local", Namespace: "platform",
					Scheme: agentv1alpha1.ForgeSchemeHTTPS, Port: 3000,
					CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"},
					CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gitea-ca"},
				}},
				Repositories: []agentv1alpha1.RepositorySpec{repositoryOn("gitea", "gitops", agentv1alpha1.RepositoryRoleGitOps)},
			}),
			items: []unattendedItem{
				{"gitea", "gitea.gitea.svc.cluster.local", "platform/gitops"},
				{"gitea", "gitea.gitea.svc.cluster.local:3000", "platform/gitops"},
			},
		},
		{
			name: "a GitHub Enterprise Server host with a CA bundle",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{{
					Name: "ghes", Provider: agentv1alpha1.GitProviderGitHub, Host: "github.example.com", Namespace: "acme",
					CABundleRef: &agentv1alpha1.ForgeCABundleRef{Name: "ghes-ca"},
				}},
				Repositories: []agentv1alpha1.RepositorySpec{repositoryOn("ghes", "infra", agentv1alpha1.RepositoryRoleGitOps)},
			}),
			items: []unattendedItem{
				{"ghes", "github.example.com", "acme/infra"},
				{"ghes", "github.com", "acme/infra"},
			},
		},
		{
			name: "two GitHub forges at a GitHub Enterprise Server host, one with a CA bundle",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{
					{Name: "ghes-a", Provider: agentv1alpha1.GitProviderGitHub, Host: "github.example.com", Namespace: "acme"},
					{Name: "ghes-b", Provider: agentv1alpha1.GitProviderGitHub, Host: "github.example.com", Namespace: "other",
						CABundleRef: &agentv1alpha1.ForgeCABundleRef{Name: "ghes-ca"}},
				},
				Repositories: []agentv1alpha1.RepositorySpec{
					repositoryOn("ghes-a", "infra", agentv1alpha1.RepositoryRoleGitOps),
					repositoryOn("ghes-b", "tools", agentv1alpha1.RepositoryRoleContext),
				},
			}),
			items: []unattendedItem{
				{"ghes-a", "github.example.com", "acme/infra"},
				{"ghes-b", "github.example.com", "other/tools"},
			},
		},
		{
			name: "two GitHub forges at one host",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{
					{Name: "gh-a", Namespace: "acme"},
					{Name: "gh-b", Provider: agentv1alpha1.GitProviderGitHub, Host: "github.com", Namespace: "other"},
				},
				Repositories: []agentv1alpha1.RepositorySpec{
					repositoryOn("gh-a", "infra", agentv1alpha1.RepositoryRoleGitOps),
					repositoryOn("gh-b", "tools", agentv1alpha1.RepositoryRoleContext),
				},
			}),
			items: []unattendedItem{
				{"gh-a", "github.com", "acme/infra"},
				{"gh-b", "github.com", "other/tools"},
				{"gh-b", "www.github.com", "other/tools"},
			},
		},
		{
			name: "a forge with a credential that serves nothing",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{
					{Name: "gh", Namespace: "acme"},
					forgeWithCredential("gl", agentv1alpha1.GitProviderGitLab, "gitlab.example.com", ""),
				},
				Repositories: []agentv1alpha1.RepositorySpec{repositoryOn("gh", "infra", agentv1alpha1.RepositoryRoleGitOps)},
			}),
			items: []unattendedItem{
				{"gl", "gitlab.example.com", "platform/apps"},
				{"gh", "github.com", "acme/infra"},
			},
		},
		{
			name: "a Bitbucket forge with an identity",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{{
					Name: "bb", Provider: agentv1alpha1.GitProviderBitbucket, Namespace: "acme",
					Identity:       "{0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}",
					CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "bb-token"},
				}},
				Repositories: []agentv1alpha1.RepositorySpec{repositoryOn("bb", "infra", agentv1alpha1.RepositoryRoleGitOps)},
			}),
			items: []unattendedItem{
				{"bb", "bitbucket.org", "acme/infra"},
				{"bb", "www.bitbucket.org", "acme/infra"},
			},
		},
		{
			name:  "no forge declared",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{}),
			items: []unattendedItem{
				{"github", "github.com", "acme/infra"},
				{"added-gh", "github.com", "added/repository"},
			},
		},
		{
			name: "the deprecated alias",
			agent: agentWithIntegration(agentv1alpha1.IntegrationSpec{
				GitHub: &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "infra"},
			}),
			items: []unattendedItem{
				{"github", "github.com", "acme/infra"},
				{"gh", "github.com", "acme/infra"},
			},
		},
	}
}

// defaultHosts is the host of a forge that names none, by its provider as the
// declarations of this test write it.
var defaultHosts = map[string]string{
	"":                                 agentv1alpha1.DefaultGitHubHost,
	agentv1alpha1.GitProviderGitHub:    agentv1alpha1.DefaultGitHubHost,
	agentv1alpha1.GitProviderGitLab:    "gitlab.com",
	agentv1alpha1.GitProviderBitbucket: agentv1alpha1.DefaultBitbucketHost,
}

// otherSpelling is another spelling of a provider or a host with the same
// canonical value, or the value itself where the test knows none.
func otherSpelling(value string) string {
	switch value {
	case "":
		return value
	case "github.com":
		return "www.github.com"
	case "gitlab.com":
		return "www.gitlab.com"
	}
	return strings.ToUpper(value)
}

// consoleWritesOf is the writes of the table for one declaration: each kind
// of write that the console's policy admits, at each place of this
// declaration where it fits.
func consoleWritesOf(agent *agentv1alpha1.PlatformAgent) []consoleWrite {
	var writes []consoleWrite
	add := func(name string, touches []string, steps ...func(*agentv1alpha1.PlatformAgent)) {
		writes = append(writes, consoleWrite{name: name, touches: touches, steps: steps})
	}
	integration := func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.IntegrationSpec {
		return &a.Spec.Integration.IntegrationSpec
	}
	declared := integration(agent)

	// The six annotations: added; added and then changed; added and then
	// removed. No annotation is an input of the resolve step.
	for _, key := range consoleAnnotationKeys {
		set := func(a *agentv1alpha1.PlatformAgent) {
			a.Annotations = map[string]string{key: "one"}
		}
		add("the annotation "+key+" added", []string{touchAnnotation + key}, set)
		add("the annotation "+key+" added and then changed", []string{touchAnnotation + key}, set, func(a *agentv1alpha1.PlatformAgent) {
			a.Annotations[key] = "two"
		})
		add("the annotation "+key+" added and then removed", []string{touchAnnotation + key}, set, func(a *agentv1alpha1.PlatformAgent) {
			delete(a.Annotations, key)
		})
	}

	if declared.GitHub != nil {
		// The deprecated alias: each field.
		add("the alias: another organisation", []string{touchGitHub, touchGitHubField + "org"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub.Org = "other"
		})
		add("the alias: no organisation", []string{touchGitHub, touchGitHubField + "org"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub.Org = ""
		})
		add("the alias: another repository", []string{touchGitHub, touchGitHubField + "gitRepo"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub.GitRepo = "other/tools"
		})
		add("the alias: no repository", []string{touchGitHub, touchGitHubField + "gitRepo"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub.GitRepo = ""
		})
		add("the alias removed", []string{touchGitHub}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub = nil
		})
		add("the alias replaced by the list spelling with another forge name", []string{touchGitHub, touchForges, touchRepositories},
			func(a *agentv1alpha1.PlatformAgent) {
				integration(a).GitHub = nil
				integration(a).Forges = []agentv1alpha1.ForgeSpec{{Name: "gh", Namespace: "acme"}}
				integration(a).Repositories = []agentv1alpha1.RepositorySpec{repositoryOn("gh", "infra", agentv1alpha1.RepositoryRoleGitOps)}
			})
		return writes
	}
	if len(declared.Forges) == 0 && len(declared.Repositories) == 0 {
		// A declaration with no forge: the alias added.
		add("the alias added", []string{touchGitHub, touchGitHubField + "org", touchGitHubField + "gitRepo"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).GitHub = &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "infra"}
		})
	}

	// A forge added: a GitHub forge at the install's GitHub host, and a forge
	// of each other provider at a host that no forge of the declaration has.
	// The console's policy admits a new forge only with no credentialsRef and
	// no caBundleRef; each other field of the new forge is the console's.
	githubHost := ""
	for _, f := range declared.Forges {
		if f.Provider == "" || f.Provider == agentv1alpha1.GitProviderGitHub {
			githubHost = f.Host
			break
		}
	}
	newForges := []agentv1alpha1.ForgeSpec{
		{Name: "added-gh", Provider: agentv1alpha1.GitProviderGitHub, Host: githubHost, Namespace: "added"},
		{Name: "added-gh-port", Provider: agentv1alpha1.GitProviderGitHub, Host: githubHost, Namespace: "added",
			Scheme: agentv1alpha1.ForgeSchemeHTTP, Port: 8443, Identity: "added-bot"},
		{Name: "added-gl", Provider: agentv1alpha1.GitProviderGitLab, Host: "gitlab.added.example", Namespace: "added"},
		{Name: "added-gitea", Provider: agentv1alpha1.GitProviderGitea, Host: "gitea.added.example", Namespace: "added",
			Scheme: agentv1alpha1.ForgeSchemeHTTP, Port: 3000, Identity: "added-bot"},
	}
	for _, forge := range newForges {
		touches := []string{touchForges, touchForge + "name", touchForge + "provider", touchForge + "host", touchForge + "namespace"}
		if forge.Port != 0 {
			touches = append(touches, touchForge+"scheme", touchForge+"port", touchForge+"identity")
		}
		add("the forge "+forge.Name+" added at the end", touches, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Forges = append(integration(a).Forges, forge)
		})
		add("the forge "+forge.Name+" added at the start", touches, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Forges = append([]agentv1alpha1.ForgeSpec{forge}, integration(a).Forges...)
		})
		add("the forge "+forge.Name+" added with a repository on it", append(slices.Clone(touches), touchRepositories),
			func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges = append(integration(a).Forges, forge)
				integration(a).Repositories = append(integration(a).Repositories,
					repositoryOn(forge.Name, "added/repository", agentv1alpha1.RepositoryRoleContext))
			})
	}

	// The order of the forges.
	if len(declared.Forges) > 1 {
		add("the forges in the other order", []string{touchForges}, func(a *agentv1alpha1.PlatformAgent) {
			slices.Reverse(integration(a).Forges)
		})
	}

	for i, forge := range declared.Forges {
		// A forge removed with the repositories on it (the CRD stores no
		// repository whose forge is not declared), and then a forge of that
		// name added again by the console, with no credentialsRef and no
		// caBundleRef: two writes, and the test resolves after each one.
		again := agentv1alpha1.ForgeSpec{Name: forge.Name, Provider: forge.Provider, Host: forge.Host, Namespace: "added"}
		remove := func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Forges = slices.Delete(integration(a).Forges, i, i+1)
			integration(a).Repositories = slices.DeleteFunc(integration(a).Repositories, func(repository agentv1alpha1.RepositorySpec) bool {
				return repository.Forge == forge.Name
			})
		}
		add("the forge "+forge.Name+" removed with its repositories, and then a forge of that name added again",
			[]string{touchForges, touchForge + "name", touchRepositories},
			remove,
			func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges = append(integration(a).Forges, again)
			})
		// The same name for a forge of GitHub: the CRD stores no forge of
		// another provider without a credential, so this is the forge that
		// the console can add under the name of a forge with a credential.
		if forge.Provider != "" && forge.Provider != agentv1alpha1.GitProviderGitHub {
			asGitHub := agentv1alpha1.ForgeSpec{Name: forge.Name, Provider: agentv1alpha1.GitProviderGitHub, Host: githubHost, Namespace: "added"}
			add("the forge "+forge.Name+" removed with its repositories, and then a GitHub forge of that name added",
				[]string{touchForges, touchForge + "name", touchForge + "provider", touchRepositories},
				remove,
				func(a *agentv1alpha1.PlatformAgent) {
					integration(a).Forges = append(integration(a).Forges, asGitHub)
				})
		}
		// Another spelling of the provider or of the host, with the same
		// canonical value.
		if spelled := otherSpelling(forge.Provider); spelled != forge.Provider {
			add("the provider of "+forge.Name+" in another spelling", []string{touchForge + "provider"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Provider = spelled
			})
		}
		if forge.Provider == "" && (forge.Host == "" || forge.Host == "github.com") {
			add("the provider of "+forge.Name+" spelled out", []string{touchForge + "provider"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Provider = agentv1alpha1.GitProviderGitHub
			})
		}
		if spelled := otherSpelling(forge.Host); spelled != forge.Host {
			add("the host of "+forge.Name+" in another spelling", []string{touchForge + "host"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Host = spelled
			})
		}
		if spelledOut := defaultHosts[forge.Provider]; forge.Host == "" && spelledOut != "" {
			add("the host of "+forge.Name+" spelled out", []string{touchForge + "host"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Host = spelledOut
			})
		}
		// The namespace of a forge with no credential.
		if forge.CredentialsRef == nil {
			add("the namespace of "+forge.Name+" changed", []string{touchForge + "namespace"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Namespace = "changed"
			})
			add("the namespace of "+forge.Name+" removed", []string{touchForge + "namespace"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Namespace = ""
			})
			// A name that is no organisation of GitHub: the operator
			// refuses the forge for it.
			add("the namespace of "+forge.Name+" set to a name that the operator refuses", []string{touchForge + "namespace"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Forges[i].Namespace = "a.b"
			})
		}
	}

	// The repositories: an entry added, removed, changed in each field, moved
	// to each other forge, and the entries in another order.
	forgeNames := []string{"no-such-forge"}
	for _, forge := range declared.Forges {
		forgeNames = append(forgeNames, forge.Name)
		add("a repository added on "+forge.Name, []string{touchRepositories, touchRepository + "forge", touchRepository + "repository", touchRepository + "role"},
			func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Repositories = append(integration(a).Repositories,
					repositoryOn(forge.Name, "added/repository", agentv1alpha1.RepositoryRoleManaged))
			})
	}
	if len(declared.Repositories) > 1 {
		add("the repositories in the other order", []string{touchRepositories}, func(a *agentv1alpha1.PlatformAgent) {
			slices.Reverse(integration(a).Repositories)
		})
	}
	add("each repository removed", []string{touchRepositories}, func(a *agentv1alpha1.PlatformAgent) {
		integration(a).Repositories = nil
	})
	for i, repository := range declared.Repositories {
		label := fmt.Sprintf("the repository %d (%s on %s)", i, repository.Repository, repository.Forge)
		add(label+" removed", []string{touchRepositories}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Repositories = slices.Delete(integration(a).Repositories, i, i+1)
		})
		for _, name := range forgeNames {
			if name == repository.Forge {
				continue
			}
			add(label+" moved to the forge "+name, []string{touchRepository + "forge"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Repositories[i].Forge = name
			})
		}
		add(label+" with another path", []string{touchRepository + "repository"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Repositories[i].Repository = "changed/repository"
		})
		add(label+" with a path that is no repository", []string{touchRepository + "repository"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Repositories[i].Repository = "../changed"
		})
		add(label+" with a namespace", []string{touchRepository + "namespace"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Repositories[i].Namespace = "changed"
		})
		add(label+" with a base branch", []string{touchRepository + "baseBranch"}, func(a *agentv1alpha1.PlatformAgent) {
			integration(a).Repositories[i].BaseBranch = "release"
		})
		for _, role := range []string{
			agentv1alpha1.RepositoryRoleGitOps, agentv1alpha1.RepositoryRoleManaged,
			agentv1alpha1.RepositoryRoleContext, agentv1alpha1.RepositoryRoleProject, "no-such-role",
		} {
			if role == repository.Role {
				continue
			}
			add(label+" with the role "+role, []string{touchRepository + "role"}, func(a *agentv1alpha1.PlatformAgent) {
				integration(a).Repositories[i].Role = role
			})
		}
	}
	return writes
}

// consoleAnnotationKeys is the annotations that the console's policy admits.
// TestTheConsoleWritesOfTheUnattendedRepositoryTestAreWhole holds it to the
// policy file.
var consoleAnnotationKeys = []string{
	"kubeagents.x-k8s.io/active-model",
	"kubeagents.x-k8s.io/active-model-target",
	"kubeagents.x-k8s.io/reasoning-level",
	"kubeagents.x-k8s.io/applied-prs",
	"kubeagents.x-k8s.io/repository-topology",
	"kubeagents.x-k8s.io/repository-metadata",
}

// TestNoConsoleWriteChangesHowAnUnattendedRepositoryResolves is the test of
// the `repositories` key. For each declaration and each item, it resolves the
// item on the declaration and after each write of the table. The item has a
// row or it has none; over the declaration and each write, it never has two
// rows that differ. So a write can take the row of an item away, and a later
// write can bring that same row back, and no write gives the item another
// forge, another host or another credential.
//
// The CA bundle of the item's host is the one bundle that the declaration
// names for it, or none: no write gives the host another bundle. The comment
// on check 7 of config/admission/web-console-cr-policy.yaml says that a write
// of the console can give the broker a bundle for the GitHub host or take it
// away. The test holds the bundle apart from the rest of a resolution for
// this reason.
//
// A resolve step that finds the forge by the host, or that reads a field
// which the console can write, gives a second value for a write here.
//
// The console's policy holds the install's GitHub host, so a write that
// would move it is not a write of the table, and a pair of writes stops there.
func TestNoConsoleWriteChangesHowAnUnattendedRepositoryResolves(t *testing.T) {
	itemsWithRow, steps := resolveOverConsoleWrites(t, unattendedDeclarations())
	// The test is empty if no item has a row, or if the table has no write.
	if itemsWithRow == 0 || steps == 0 {
		t.Fatalf("the test resolved %d items with a row over %d writes; it needs both", itemsWithRow, steps)
	}
}

// resolveOverConsoleWrites resolves each item of each declaration on the
// declaration and after each write of the table, and fails the test for an
// item that has two rows that differ. It returns the count of the items that
// had a row and the count of the writes that it applied.
func resolveOverConsoleWrites(t *testing.T, declarations []unattendedDeclaration) (itemsWithRow, steps int) {
	t.Helper()
	for _, declaration := range declarations {
		seen := newUnattendedRowsSeen(declaration)
		seen.note(t, declaration.agent, "the declaration")
		for _, write := range consoleWritesOf(declaration.agent) {
			current := declaration.agent.DeepCopy()
			for _, step := range write.steps {
				next := current.DeepCopy()
				step(next)
				if gitHubHostOf(next) != gitHubHostOf(current) {
					break
				}
				current = next
				steps++
				seen.note(t, current, "the write "+write.name)
			}
		}
		withRow := seen.check(t)
		if withRow == 0 {
			t.Errorf("%s: no item has a row on the declaration or after a write; the declaration shows nothing", declaration.name)
		}
		itemsWithRow += withRow
	}
	return itemsWithRow, steps
}

// unattendedRowsSeen is, for each item of one declaration, each resolution
// with a row that a test saw, with the place where it saw it first. The CA
// bundle of a resolution is held apart from its other parts: withRow has the
// resolutions with no bundle in them, and bundles has each bundle that a
// resolution named.
type unattendedRowsSeen struct {
	declaration unattendedDeclaration
	withRow     []map[unattendedResolution]string
	bundles     []map[unattendedBundle]string
}

// unattendedBundle is the CA bundle of a resolution: its Secret and its key.
type unattendedBundle struct{ secret, key string }

func newUnattendedRowsSeen(declaration unattendedDeclaration) *unattendedRowsSeen {
	seen := &unattendedRowsSeen{declaration: declaration}
	for range declaration.items {
		seen.withRow = append(seen.withRow, map[unattendedResolution]string{})
		seen.bundles = append(seen.bundles, map[unattendedBundle]string{})
	}
	return seen
}

// note resolves each item on agent, which is the declaration at the place
// where.
func (s *unattendedRowsSeen) note(t *testing.T, agent *agentv1alpha1.PlatformAgent, where string) {
	t.Helper()
	for i, item := range s.declaration.items {
		resolution := resolveUnattendedItem(t, agent, item)
		if !resolution.hasRow {
			continue
		}
		bundle := unattendedBundle{resolution.caBundleSecret, resolution.caBundleKey}
		resolution.caBundleSecret, resolution.caBundleKey = "", ""
		if _, seen := s.withRow[i][resolution]; !seen {
			s.withRow[i][resolution] = where
		}
		if _, seen := s.bundles[i][bundle]; bundle != (unattendedBundle{}) && !seen {
			s.bundles[i][bundle] = where
		}
	}
}

// check fails the test for an item that has two rows that differ, or whose
// host gets two CA bundles that differ. It returns the count of the items
// that had a row.
func (s *unattendedRowsSeen) check(t *testing.T) (itemsWithRow int) {
	t.Helper()
	for i, item := range s.declaration.items {
		if len(s.withRow[i]) > 0 {
			itemsWithRow++
		}
		if len(s.withRow[i]) > 1 {
			t.Errorf("%s: the item %+v resolves to %d values that differ:", s.declaration.name, item, len(s.withRow[i]))
			for resolution, where := range s.withRow[i] {
				t.Errorf("  after %s: %+v", where, resolution)
			}
		}
		if len(s.bundles[i]) > 1 {
			t.Errorf("%s: the host of the item %+v gets %d CA bundles that differ:", s.declaration.name, item, len(s.bundles[i]))
			for bundle, where := range s.bundles[i] {
				t.Errorf("  after %s: %+v", where, bundle)
			}
		}
	}
	return itemsWithRow
}

// consolePolicyHolds is each field of a forge that the console's policy holds
// on a forge that exists, with a case of
// TestTheWebConsoleCRPolicyHoldsWhereAForgeCredentialGoes that shows the
// refusal on a real API server.
var consolePolicyHolds = map[string]string{
	"host":           "a credentialed forge's host",
	"provider":       "a credentialed forge's provider",
	"namespace":      "a credentialed forge's namespace",
	"scheme":         "a credentialed forge's scheme",
	"port":           "a credentialed forge's port",
	"credentialsRef": "a credentialed forge's credentialsRef",
	"caBundleRef":    "a credentialed forge's caBundleRef",
	"identity":       "a Bitbucket forge's identity changed",
}

// jsonFieldNames is the JSON names of the fields of a struct type.
func jsonFieldNames(t *testing.T, value any) []string {
	t.Helper()
	var names []string
	typ := reflect.TypeOf(value)
	for i := range typ.NumField() {
		name, _, _ := strings.Cut(typ.Field(i).Tag.Get("json"), ",")
		if name == "" || name == "-" {
			t.Fatalf("the field %s of %s has no JSON name", typ.Field(i).Name, typ)
		}
		names = append(names, name)
	}
	return names
}

// policyList reads one list variable of the console's policy file.
func policyList(t *testing.T, policy, variable string) []string {
	t.Helper()
	pattern := regexp.MustCompile(`(?s)- name: ` + regexp.QuoteMeta(variable) + `\n\s+expression:[^\[]*\[([^\]]*)\]`)
	match := pattern.FindStringSubmatch(policy)
	if match == nil {
		t.Fatalf("the console's policy has no list variable %s", variable)
	}
	var values []string
	for _, quoted := range regexp.MustCompile(`'([^']*)'`).FindAllStringSubmatch(match[1], -1) {
		values = append(values, quoted[1])
	}
	if len(values) == 0 {
		t.Fatalf("the list variable %s of the console's policy is empty", variable)
	}
	return values
}

// TestTheConsoleWritesOfTheUnattendedRepositoryTestAreWhole holds the table
// of writes to the fields that exist. Each field of a forge, of a repository
// and of the deprecated alias, each key of spec.integration that the
// console's policy admits,
// and each annotation that it admits has a write in the table, or the policy
// holds the field and a case of its own test shows the refusal. A new field,
// key or annotation fails here until it has a write or a case.
func TestTheConsoleWritesOfTheUnattendedRepositoryTestAreWhole(t *testing.T) {
	touched := map[string]bool{}
	for _, declaration := range unattendedDeclarations() {
		for _, write := range consoleWritesOf(declaration.agent) {
			for _, touch := range write.touches {
				touched[touch] = true
			}
		}
	}
	forgeTest, err := os.ReadFile(consoleForgePolicyTestFile)
	if err != nil {
		t.Fatalf("read the test of the console's forge policy: %v", err)
	}
	for _, field := range jsonFieldNames(t, agentv1alpha1.ForgeSpec{}) {
		held, holds := consolePolicyHolds[field]
		if holds && !strings.Contains(string(forgeTest), `"`+held+`"`) {
			t.Errorf("the forge field %s: %s has no case %q", field, consoleForgePolicyTestFile, held)
		}
		if !touched[touchForge+field] && !holds {
			t.Errorf("the forge field %s has no write in the table, and no case that shows that the console's policy holds it", field)
		}
	}
	for _, field := range jsonFieldNames(t, agentv1alpha1.RepositorySpec{}) {
		if !touched[touchRepository+field] {
			t.Errorf("the repository field %s has no write in the table", field)
		}
	}
	for _, field := range jsonFieldNames(t, agentv1alpha1.GitHubSpec{}) {
		if !touched[touchGitHubField+field] {
			t.Errorf("the field %s of the deprecated alias has no write in the table", field)
		}
	}

	policyBytes, err := os.ReadFile(filepath.FromSlash(consolePolicyFile))
	if err != nil {
		t.Fatalf("read the console's policy: %v", err)
	}
	keys := policyList(t, string(policyBytes), "consoleIntegrationKeys")
	wantKeys := map[string]string{"forges": touchForges, "repositories": touchRepositories, "github": touchGitHub}
	for _, key := range keys {
		touch, known := wantKeys[key]
		if !known || !touched[touch] {
			t.Errorf("the console's policy admits the key spec.integration.%s, and the table has no write for it", key)
		}
	}
	annotations := policyList(t, string(policyBytes), "consoleAnnotations")
	if !slices.Equal(annotations, consoleAnnotationKeys) {
		t.Errorf("the annotations of the console's policy = %v, and the table writes %v", annotations, consoleAnnotationKeys)
	}
	for _, key := range annotations {
		if !touched[touchAnnotation+key] {
			t.Errorf("the console's policy admits the annotation %s, and the table has no write for it", key)
		}
	}
}

// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"encoding/json"
	"os"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The broker's Python and this package's Go copy of it read every spelling in
// the shared table alike: agents/platform/scripts/test_gitops_workspace.py
// holds _repository_keys to the same file.
func TestBrokerRepoKeyMatchesTheSharedCases(t *testing.T) {
	raw, err := os.ReadFile("testdata/managed_repo_broker_keys.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []struct {
			Name              string `json:"name"`
			GitHubHost        string `json:"githubHost"`
			Type              string `json:"type"`
			URL               string `json:"url"`
			Key               string `json:"key"`
			OperatorLeavesOut bool   `json:"operatorLeavesOut"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("no cases in testdata/managed_repo_broker_keys.json")
	}
	for _, c := range table.Cases {
		t.Run(c.Name, func(t *testing.T) {
			want := c.Key
			if c.OperatorLeavesOut {
				if want == "" {
					t.Fatal("operatorLeavesOut marks a key the broker computes, and this row has none")
				}
				want = ""
			}
			got, read := brokerRepoKey(agentv1alpha1.ManagedRepoEntry{Type: c.Type, URL: c.URL}, c.GitHubHost)
			if got != want || read != (want != "") {
				t.Errorf("brokerRepoKey(%q, %q) on GitHub host %q = %q, %v; expected %q", c.Type, c.URL, c.GitHubHost, got, read, want)
			}
		})
	}
}

func TestSameRepoToTheBroker(t *testing.T) {
	const gitHubEnterprise = "ghe.example.com"
	github := func(url string) agentv1alpha1.ManagedRepoEntry {
		return agentv1alpha1.ManagedRepoEntry{Type: "github", URL: url}
	}
	gitlab := func(url string) agentv1alpha1.ManagedRepoEntry {
		return agentv1alpha1.ManagedRepoEntry{Type: "gitlab", URL: url}
	}
	infra := github("https://github.com/test-org/infra")
	enterpriseInfra := github("https://ghe.example.com/test-org/infra")
	project := gitlab("https://gitlab.com/group/sub/project")
	selfManaged := gitlab("https://gitlab.example.com/group/project")
	tests := []struct {
		name       string
		githubHost string
		stored     agentv1alpha1.ManagedRepoEntry
		declared   agentv1alpha1.ManagedRepoEntry
		want       bool
	}{
		// Spellings the broker reads as the declared repository.
		{name: "a query", stored: github("https://github.com/test-org/infra?tab=readme"), declared: infra, want: true},
		{name: "a fragment", stored: github("https://github.com/test-org/infra#readme"), declared: infra, want: true},
		{name: "a colon in an scp remote's userinfo", stored: github("user:x@github.com:test-org/infra.git"), declared: infra, want: true},
		{name: "a scheme the operator's parser does not read", stored: github("git+ssh://github.com/test-org/infra"), declared: infra, want: true},
		{name: "two at signs in a URL", stored: github("https://a@b@github.com/test-org/infra"), declared: infra, want: true},
		{name: "a tab inside the URL", stored: github("https://github.com/test-org/in\tfra"), declared: infra, want: true},
		{name: "another case, with a query", stored: github("https://GitHub.com/Test-Org/Infra.git?a=b#c"), declared: infra, want: true},
		{name: "the bare owner/name", stored: github("Test-Org/Infra"), declared: infra, want: true},
		{name: "GitHub Enterprise Server, a query", githubHost: gitHubEnterprise, stored: github("https://ghe.example.com/test-org/infra?tab=readme"), declared: enterpriseInfra, want: true},
		{name: "GitHub Enterprise Server, another scheme", githubHost: gitHubEnterprise, stored: github("git+ssh://GHE.example.com/Test-Org/Infra"), declared: enterpriseInfra, want: true},
		{name: "GitLab subgroup project, a query", stored: gitlab("https://gitlab.com/Group/Sub/Project?ref=main"), declared: project, want: true},
		{name: "GitLab, a fragment", stored: gitlab("https://gitlab.com/group/sub/project.git#readme"), declared: project, want: true},
		{name: "self-managed GitLab, another scheme and a port", stored: gitlab("git+ssh://git@gitlab.example.com:2222/group/project"), declared: selfManaged, want: true},
		{name: "Gitea, a query", stored: agentv1alpha1.ManagedRepoEntry{Type: "gitea", URL: "https://gitea.example.com/Org/Repo?tab=readme"},
			declared: agentv1alpha1.ManagedRepoEntry{Type: "gitea", URL: "https://gitea.example.com/org/repo"}, want: true},
		{name: "Bitbucket, a query", stored: agentv1alpha1.ManagedRepoEntry{Type: "bitbucket", URL: "https://bitbucket.org/Workspace/Repo?at=main"},
			declared: agentv1alpha1.ManagedRepoEntry{Type: "bitbucket", URL: "https://bitbucket.org/workspace/repo"}, want: true},
		// Not a row of the shared table: Python 3.12 reads this host as nothing,
		// and the table is read on that Python too.
		{name: "a bracketed host in the future address form with a capital V", stored: gitlab("https://[V2.gitlab.example.com]/group/project"),
			declared: gitlab("https://v2.gitlab.example.com/group/project"), want: true},

		// Entries the broker reads as another repository, or as nothing.
		{name: "another repository", stored: github("https://github.com/test-org/infra-v2?tab=readme"), declared: infra},
		{name: "another owner", stored: github("https://github.com/other-org/infra#readme"), declared: infra},
		{name: "another host", stored: github("https://github.example.com/test-org/infra?tab=readme"), declared: infra},
		{name: "a longer path", stored: github("https://github.com/test-org/infra/tree?tab=readme"), declared: infra},
		{name: "the repository named in the query only", stored: github("https://github.com/test-org/other?next=/test-org/infra"), declared: infra},
		{name: "www.github.com, which the broker skips", stored: github("https://www.github.com/test-org/infra?tab=readme"), declared: infra},
		{name: "another type", stored: gitlab("https://github.com/test-org/infra?tab=readme"), declared: infra},
		{name: "a type in another case", stored: agentv1alpha1.ManagedRepoEntry{Type: "GitHub", URL: "https://github.com/test-org/infra?tab=readme"}, declared: infra},
		{name: "github.com on a GitHub Enterprise Server install", githubHost: gitHubEnterprise, stored: github("https://github.com/test-org/infra?tab=readme"), declared: enterpriseInfra},
		{name: "the bare owner/name on a GitHub Enterprise Server install", githubHost: gitHubEnterprise, stored: github("test-org/infra"), declared: enterpriseInfra},
		{name: "a GitHub Enterprise Server host on a github.com install", stored: github("https://ghe.example.com/test-org/infra?tab=readme"), declared: infra},
		{name: "a GitHub Enterprise Server URL with a port", githubHost: gitHubEnterprise, stored: github("https://ghe.example.com:8443/test-org/infra?tab=readme"), declared: enterpriseInfra},
		{name: "the parent of a GitLab subgroup project", stored: gitlab("https://gitlab.com/group/sub?ref=main"), declared: project},
		{name: "a project under a declared GitLab project's path", stored: gitlab("https://gitlab.com/group/sub/project/deeper?ref=main"), declared: project},
		{name: "another GitLab host", stored: gitlab("https://gitlab.com/group/project?ref=main"), declared: selfManaged},
		{name: "a dotted capital I is not an i", stored: gitlab("https://gİtlab.com/group/sub/project"), declared: project},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := sameRepoToTheBroker(tc.stored, tc.declared, tc.githubHost); got != tc.want {
				t.Errorf("sameRepoToTheBroker(%q, %q) = %v, expected %v", tc.stored.URL, tc.declared.URL, got, tc.want)
			}
		})
	}
}

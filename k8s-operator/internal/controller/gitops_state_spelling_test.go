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
	"encoding/json"
	"maps"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The eval install (hack/ci-deploy.sh) declares a pool project's GitOps
// repository through the integration.github alias, and moves to the forges
// and repositories lists only to add its project repository, since the two
// spellings can't be combined. The gitops-state ConfigMap is what the agent,
// the curator and the token minter's policies all read their repositories
// from (renderRepoPolicy and renderReadOnlyPolicy take its lists), so the
// list spelling of the alias's one repository must seed exactly what the
// alias seeds, and adding the project repository must add project_repos and
// nothing else. The repository is spelled as the eval install spells it.
func TestTheGitHubAliasAndItsListSpellingSeedTheSameGitopsState(t *testing.T) {
	const gitops = "gke-agentic/kube-agents-evals-2-infra"
	const project = "gke-agentic/kube-agents-evals-2-project"
	agent := func(integration agentv1alpha1.IntegrationSpec) *agentv1alpha1.PlatformAgent {
		a := newTestPlatformAgent()
		a.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: integration}
		return a
	}
	forges := []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github"}}
	gitopsEntry := agentv1alpha1.RepositorySpec{Forge: "github", Repository: gitops, Role: agentv1alpha1.RepositoryRoleGitOps}

	alias := buildGitopsStateConfigMap(agent(agentv1alpha1.IntegrationSpec{
		GitHub: &agentv1alpha1.GitHubSpec{GitRepo: gitops},
	})).Data
	if alias[gitopsStateManagedReposKey] == "" {
		t.Fatalf("the alias seeded no managed_repos: %v", alias)
	}

	lists := buildGitopsStateConfigMap(agent(agentv1alpha1.IntegrationSpec{
		Forges:       forges,
		Repositories: []agentv1alpha1.RepositorySpec{gitopsEntry},
	})).Data
	if !maps.Equal(lists, alias) {
		t.Errorf("the list spelling of the alias's repository seeds %v, want the alias's %v", lists, alias)
	}

	withProject := buildGitopsStateConfigMap(agent(agentv1alpha1.IntegrationSpec{
		Forges: forges,
		Repositories: []agentv1alpha1.RepositorySpec{
			gitopsEntry,
			{Forge: "github", Repository: project, Role: agentv1alpha1.RepositoryRoleProject},
		},
	})).Data
	added := maps.Clone(withProject)
	delete(added, gitopsStateProjectReposKey)
	if !maps.Equal(added, alias) {
		t.Errorf("adding the project repository changed more than project_repos: %v, want the alias's %v beside it", withProject, alias)
	}
	var entries []agentv1alpha1.ManagedRepoEntry
	if err := json.Unmarshal([]byte(withProject[gitopsStateProjectReposKey]), &entries); err != nil || len(entries) != 1 {
		t.Fatalf("project_repos is %q, want one entry (%v)", withProject[gitopsStateProjectReposKey], err)
	}
	var managed []agentv1alpha1.ManagedRepoEntry
	if err := json.Unmarshal([]byte(alias[gitopsStateManagedReposKey]), &managed); err != nil || len(managed) != 1 {
		t.Fatalf("managed_repos is %q, want one entry (%v)", alias[gitopsStateManagedReposKey], err)
	}
	if entries[0].Type != managed[0].Type {
		t.Errorf("the project entry's type is %q, want the GitOps entry's %q", entries[0].Type, managed[0].Type)
	}
	if entries[0].URL == managed[0].URL || !strings.Contains(entries[0].URL, project) {
		t.Errorf("the project entry's URL is %q, want the project repository's, not the GitOps one's %q", entries[0].URL, managed[0].URL)
	}
}

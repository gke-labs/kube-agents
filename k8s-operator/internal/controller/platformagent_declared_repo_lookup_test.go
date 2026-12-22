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
	"fmt"
	"math/rand"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// pairwiseNamesAnyRepo is the check as it was when the removal and the
// ManagedRepositoriesNotDeclared condition compared each stored entry with
// each declared repository. declaredRepoLookup must give the same answer for
// every input, and this is what the tests below hold it to. It is kept as
// written; do not tidy it.
func pairwiseNamesAnyRepo(stored agentv1alpha1.ManagedRepoEntry, declared []agentv1alpha1.ManagedRepoEntry, githubHost string) bool {
	for _, d := range declared {
		if sameRepoToTheBroker(stored, d, githubHost) {
			return true
		}
	}
	return false
}

// declaredLookupURLs are spellings only the broker's key reads as a
// repository of mergeLookupURLs, beside which they are compared.
var declaredLookupURLs = []string{
	"https://github.com/o/r?tab=readme", "https://github.com/o/r#readme", "https://GitHub.com/O/R.git?a=b#c",
	"git+ssh://github.com/o/r", "user:x@github.com:o/r.git", "https://a@b@github.com/o/r", "https://github.com/o/\tr",
	"\u001fhttps://github.com/o/r", "git+ssh://GHES.example.com/O/R", "https://ghes.example.com:8443/o/r?tab=readme",
	"https://gitlab.com/O/Sub/R?ref=main", "git+ssh://git@gitlab.example.com:2222/o/r", "https://[V2.gitlab.example.com]/o/r",
	"https://v2.gitlab.example.com/o/r", "https://bitbucket.org/O/R?at=main",
}

// The lookup answers as the pairwise comparison did: for every stored and
// declared spelling as a list of one, on a github.com and a GitHub Enterprise
// Server install, and for random lists of declared repositories.
func TestTheDeclaredRepoLookupAnswersAsThePairwiseComparisonDid(t *testing.T) {
	urls := append(append([]string{}, mergeLookupURLs...), declaredLookupURLs...)
	hosts := []string{"", "ghes.example.com"}

	t.Run("one declared repository", func(t *testing.T) {
		named, otherSpelling := 0, 0
		for _, githubHost := range hosts {
			for _, declaredType := range mergeLookupTypes {
				for _, declaredURL := range urls {
					declared := []agentv1alpha1.ManagedRepoEntry{{Type: declaredType, URL: declaredURL}}
					lookup := newDeclaredRepoLookup(declared, githubHost)
					for _, storedType := range mergeLookupTypes {
						for _, storedURL := range urls {
							stored := agentv1alpha1.ManagedRepoEntry{Type: storedType, URL: storedURL}
							want := pairwiseNamesAnyRepo(stored, declared, githubHost)
							if got := lookup.names(stored); got != want {
								t.Errorf("on GitHub host %q the lookup of %+v says %+v names it: %v; the pairwise comparison says %v",
									githubHost, declared[0], stored, got, want)
							}
							if want {
								named++
								if storedURL != declaredURL {
									otherSpelling++
								}
							}
						}
					}
				}
			}
		}
		// The table must reach "same repository, other spelling" often
		// enough to mean something.
		if otherSpelling < 200 {
			t.Fatalf("%d pairs are one repository and %d of them in other spellings; the table does not exercise the rule", named, otherSpelling)
		}
	})

	t.Run("random lists", func(t *testing.T) {
		rng := rand.New(rand.NewSource(10198))
		types := []string{"github", "github", "github", "GitHub", "gitlab", "gitea", "bitbucket", "subversion", ""}
		pick := func() agentv1alpha1.ManagedRepoEntry {
			return agentv1alpha1.ManagedRepoEntry{Type: types[rng.Intn(len(types))], URL: urls[rng.Intn(len(urls))]}
		}
		named, notNamed := 0, 0
		for range 3000 {
			githubHost := hosts[rng.Intn(len(hosts))]
			declared := make([]agentv1alpha1.ManagedRepoEntry, 0, 12)
			for range rng.Intn(12) {
				declared = append(declared, pick())
			}
			lookup := newDeclaredRepoLookup(declared, githubHost)
			for range 12 {
				stored := pick()
				want := pairwiseNamesAnyRepo(stored, declared, githubHost)
				if got := lookup.names(stored); got != want {
					t.Fatalf("on GitHub host %q the lookup of %+v says %+v names one: %v; the pairwise comparison says %v",
						githubHost, declared, stored, got, want)
				}
				if want {
					named++
				} else {
					notNamed++
				}
			}
		}
		if named < 1000 || notNamed < 1000 {
			t.Fatalf("the random lists gave %d named and %d not named; they do not exercise both answers", named, notNamed)
		}
	})
}

// The condition's and the removal's cost grows with the lists, not with their
// product: 2,000 declared repositories over 2,000 stored entries take about
// twice the allocations of 1,000 over 1,000, where comparing each stored
// entry with each declared repository took four times. Allocations are
// counted, not time, so the test does not depend on the machine.
func TestTheDeclaredRepoCheckCostGrowsWithTheListsNotTheirProduct(t *testing.T) {
	const (
		// Half the repository limit, so that twice it is the limit.
		small = repositoryLimit / 2
		// Twice the repositories: 2 if the cost follows the lists, 4 if it
		// follows their product.
		maxGrowth = 3.0
		configMap = "limit-gitops-state"
	)
	stored := func(first, n int, suffix string) string {
		urls := make([]string, 0, n)
		for _, name := range minterLimitRepos(first, n, 0) {
			urls = append(urls, "https://github.com/"+minterLimitOrg+"/"+name+suffix)
		}
		return mergeLookupList(mergeLookupGitHub(urls...)...)
	}
	// contextAgent declares repo-00000 gitops and the n after it context.
	contextAgent := func(n int) *agentv1alpha1.PlatformAgent {
		agent := limitGitHubAgent(n + 1)
		for i := range agent.Spec.Integration.Repositories[1:] {
			agent.Spec.Integration.Repositories[i+1].Role = agentv1alpha1.RepositoryRoleContext
		}
		return agent
	}
	for _, c := range []struct {
		name string
		// prepare checks that one call over n declared repositories and n
		// stored entries gives what the case is for, and returns that call.
		prepare func(t *testing.T, n int) (run func())
	}{
		{name: "the condition, every stored entry as the operator wrote it", prepare: func(t *testing.T, n int) func() {
			agent, list := limitGitHubAgent(n), stored(0, n, "")
			if msg, known := managedReposNotDeclaredMessage(agent, configMap, list); !known || msg != "" {
				t.Fatalf("the condition over %d declared entries = %q, %v; expected none", n, msg, known)
			}
			return func() { managedReposNotDeclaredMessage(agent, configMap, list) }
		}},
		{name: "the condition, every stored entry in another spelling", prepare: func(t *testing.T, n int) func() {
			agent, list := limitGitHubAgent(n), stored(0, n, ".git?tab=readme")
			if msg, known := managedReposNotDeclaredMessage(agent, configMap, list); !known || msg != "" {
				t.Fatalf("the condition over %d declared entries in another spelling = %q, %v; expected none", n, msg, known)
			}
			return func() { managedReposNotDeclaredMessage(agent, configMap, list) }
		}},
		{name: "the condition, no stored entry declared", prepare: func(t *testing.T, n int) func() {
			agent, list := limitGitHubAgent(n), stored(n, n, "")
			want := fmt.Sprintf(managedReposEntriesFmt, n)
			if msg, known := managedReposNotDeclaredMessage(agent, configMap, list); !known || !strings.Contains(msg, want) {
				t.Fatalf("the condition over %d entries the spec does not declare = %q, %v; expected it to hold %q", n, msg, known, want)
			}
			return func() { managedReposNotDeclaredMessage(agent, configMap, list) }
		}},
		{name: "the removal, every stored entry declared context", prepare: func(t *testing.T, n int) func() {
			seed, list := buildGitopsStateConfigMap(contextAgent(n)).Data, stored(1, n, "")
			if _, removed := managedReposWithoutDeclaredContext(list, seed); len(removed) != n {
				t.Fatalf("the removal over %d entries declared context removed %d", n, len(removed))
			}
			return func() { managedReposWithoutDeclaredContext(list, seed) }
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			allocations := func(n int) float64 {
				return testing.AllocsPerRun(1, c.prepare(t, n))
			}
			at, atTwice := allocations(small), allocations(2*small)
			if growth := atTwice / at; growth > maxGrowth {
				t.Fatalf("%d repositories take %.0f allocations and %d take %.0f: %.1f times, want at most %.1f",
					small, at, 2*small, atTwice, growth, maxGrowth)
			}
		})
	}
}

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
	"math/rand"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/go-logr/logr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// pairwiseSameManagedRepo and pairwiseMergeSeededRepoLists are the comparison
// and the merge as they were when the merge compared each declared repository
// with each stored one. The lookups that replaced the scan must give the same
// answer for every input, and these are what the tests below hold them to.
// They are kept as written; do not tidy them.
func pairwiseSameManagedRepo(existing, seeded agentv1alpha1.ManagedRepoEntry) bool {
	if existing.Type != seeded.Type {
		return false
	}
	if existing.URL == seeded.URL {
		return true
	}
	// repo_ref.py reads a host after a remote's first `@` where git and this
	// parser read it after the last, so the agent skips an entry with two.
	if strings.Count(existing.URL, "@") > 1 {
		return false
	}
	// The agent refuses a value over its bound before it reads the syntax;
	// this parser's bound is MaxGitRepoURLLength, so userinfo can push an
	// entry past the agent's and still resolve here.
	if utf8.RuneCountInString(strings.TrimSpace(existing.URL)) > agentRepoRefMaxLength {
		return false
	}
	provider, err := agentv1alpha1.LookupGitProvider(seeded.Type)
	if err != nil {
		return false
	}
	// The provider lifts every spelling of its host out of a schemeless path,
	// dropping a `user@` before it; the agent lifts only the canonical one,
	// and only bare, so `git@github.com/o/r` (an scp remote with its colon
	// mistyped) is one it skips, like any other host.
	if url := strings.TrimLeft(strings.TrimSpace(existing.URL), "/"); !strings.Contains(url, "://") {
		if first, _, _ := strings.Cut(url, "/"); strings.Contains(first, "@") && !strings.Contains(first, ":") {
			return false
		}
	}
	host := provider.DefaultHost
	if provider.SelfManaged {
		seededParsed, err := provider.ParseRepoRef(seeded.URL)
		if err != nil || seededParsed.Host == "" {
			return false
		}
		host = seededParsed.Host
	}
	parsed, err := provider.ParseRepoRef(existing.URL)
	if err != nil {
		return false
	}
	// A bare owner/name names no host. The agent reads it for GitHub only on
	// github.com; on a GitHub Enterprise Server install it skips it.
	if parsed.Host == "" && (provider.Name != agentv1alpha1.GitProviderGitHub || host != provider.DefaultHost) {
		return false
	}
	if parsed.Host != "" && parsed.Host != host {
		return false
	}
	existingRef, err := provider.Resolve(host, existing.URL, "")
	if err != nil {
		return false
	}
	seededRef, err := provider.Resolve(host, seeded.URL, "")
	if err != nil {
		return false
	}
	// The path compares exactly. GitHub folds case, but the agent's readers of
	// managed_repos do not: the `--repo` allowlists and the token scope match
	// the spelling, so an entry in another case is not the declared one to
	// them, and counting it present would refuse `--repo` spelt as declared.
	return existingRef.Host == seededRef.Host && existingRef.Path == seededRef.Path
}

func pairwiseMergeSeededRepoLists(logger logr.Logger, agent *agentv1alpha1.PlatformAgent, seed, stored map[string]string, configMapName string) map[string]string {
	changed := map[string]string{}
	gitops := seededGitOpsEntry(agent)
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
		seeded := seed[key]
		if seeded == "" {
			continue
		}
		existing := strings.TrimSpace(stored[key])
		if existing == "" {
			changed[key] = seeded
			continue
		}
		specEntries, err := parseManagedRepoEntries(seeded)
		if err != nil {
			logger.Error(err, "skipping gitops state reconcile due to unparseable spec repository JSON", "list", key)
			continue
		}
		existingEntries, err := parseManagedRepoEntries(existing)
		if err != nil {
			logger.Error(err, "skipping gitops state reconcile due to unparseable existing list in ConfigMap",
				"configMap", configMapName, "list", key)
			continue
		}
		// A GitOps repository the list lacks goes first rather than last. The
		// entries carry no role, and the agent's token refresh mints for the
		// first managed entry when no repository is named, so appending would
		// leave whichever repository was first before -- the previous GitOps
		// repository, typically -- the one the token is scoped to. An entry
		// already in the list is never moved.
		// An entry spelt exactly as seeded is found by lookup, which is every
		// entry of a list the operator wrote: comparing each declared
		// repository with each stored one through sameManagedRepo parses
		// both, and at 2,000 entries that took a reconcile from milliseconds
		// to tens of seconds. Only a declared repository with no exact match
		// is compared spelling by spelling.
		exact := make(map[agentv1alpha1.ManagedRepoEntry]struct{}, len(existingEntries))
		for _, ee := range existingEntries {
			exact[agentv1alpha1.ManagedRepoEntry{Type: ee.Type, URL: ee.URL}] = struct{}{}
		}
		var front, missing []agentv1alpha1.ManagedRepoEntry
		for _, se := range specEntries {
			_, present := exact[agentv1alpha1.ManagedRepoEntry{Type: se.Type, URL: se.URL}]
			for _, ee := range existingEntries {
				if present {
					break
				}
				present = pairwiseSameManagedRepo(ee, se)
			}
			if !present {
				if key == gitopsStateManagedReposKey && gitops != nil && pairwiseSameManagedRepo(se, *gitops) {
					front = append(front, se)
				} else {
					missing = append(missing, se)
				}
				existingEntries = append(existingEntries, se)
				exact[agentv1alpha1.ManagedRepoEntry{Type: se.Type, URL: se.URL}] = struct{}{}
			}
		}
		if len(front)+len(missing) > 0 {
			merged, err := mergeRepoEntries(existing, front, missing)
			if err != nil {
				logger.Error(err, "skipping gitops state reconcile; could not append to the list", "list", key)
				continue
			}
			changed[key] = merged
		}
	}
	return changed
}

// mergeLookupTypes and mergeLookupURLs are the spellings the two rules are
// compared over: every pair of types with every pair of URLs.
var (
	mergeLookupTypes = []string{"github", "GitHub", " github", "gitlab", "gitea", "bitbucket", "bitbucket-datacenter", "subversion", ""}
	mergeLookupURLs  = []string{
		"https://github.com/o/r", "https://github.com/o/r.git", "https://github.com/o/r/", "https://GitHub.com/o/r",
		"https://github.com/O/R", "https://github.com/o/other", "https://github.com/o", "https://github.com/",
		"o/r", "o/r.git", "O/R", "/o/r", "r", "github.com/o/r", "github.com//o/r", "www.github.com/o/r",
		"https://www.github.com/o/r", "http://github.com/o/r", "git@github.com:o/r.git", "git@github.com/o/r",
		"ssh://git@github.com/o/r", "https://x@github.com/o/r", "https://x@y@github.com/o/r",
		" https://github.com/o/r ", "https://" + strings.Repeat("u", 250) + "@github.com/o/r",
		"https://ghes.example.com/o/r", "https://ghes.example.com/o/r.git", "ghes.example.com/o/r",
		"https://GHES.example.com/o/r", "https://other.example.com/o/r", "git@ghes.example.com:o/r.git",
		"https://gitlab.com/o/r", "https://www.gitlab.com/o/r", "gitlab.com/o/r", "https://gitlab.com/o/sub/r",
		"https://gitlab.example.com/o/r", "https://gitlab.example.com/o/r.git",
		"https://bitbucket.org/o/r", "https://www.bitbucket.org/o/r", "bitbucket.org/o/r",
		"https://bb.example.com/scm/o/r.git", "https://bb.example.com/o/r", "",
	}
)

// The comparison built on the two identities answers as the pairwise rule did,
// for every stored and seeded spelling above, in both orders.
func TestSameManagedRepoAnswersAsThePairwiseRuleDid(t *testing.T) {
	same := 0
	for _, storedType := range mergeLookupTypes {
		for _, seededType := range mergeLookupTypes {
			for _, storedURL := range mergeLookupURLs {
				for _, seededURL := range mergeLookupURLs {
					stored := agentv1alpha1.ManagedRepoEntry{Type: storedType, URL: storedURL}
					seeded := agentv1alpha1.ManagedRepoEntry{Type: seededType, URL: seededURL}
					want := pairwiseSameManagedRepo(stored, seeded)
					if got := sameManagedRepo(stored, seeded); got != want {
						t.Errorf("sameManagedRepo(%+v, %+v) = %v; the pairwise rule says %v", stored, seeded, got, want)
					}
					if want && storedURL != seededURL {
						same++
					}
				}
			}
		}
	}
	// The table must reach the rule's "same repository, other spelling" answer
	// often enough to mean something.
	if same < 50 {
		t.Fatalf("only %d pairs in other spellings are one repository; the table does not exercise the rule", same)
	}
}

func mergeLookupList(entries ...agentv1alpha1.ManagedRepoEntry) string {
	b, err := json.Marshal(entries)
	if err != nil {
		panic(err)
	}
	return string(b)
}

func mergeLookupGitHub(urls ...string) []agentv1alpha1.ManagedRepoEntry {
	out := make([]agentv1alpha1.ManagedRepoEntry, 0, len(urls))
	for _, u := range urls {
		out = append(out, agentv1alpha1.ManagedRepoEntry{Type: "github", URL: u})
	}
	return out
}

// mergeLookupSame fails unless the merge and the pairwise merge agree on which
// lists change and on every changed list, byte for byte.
func mergeLookupSame(t *testing.T, agent *agentv1alpha1.PlatformAgent, seed, stored map[string]string) map[string]string {
	t.Helper()
	want := pairwiseMergeSeededRepoLists(logr.Discard(), agent, seed, stored, "state")
	got := mergeSeededRepoLists(logr.Discard(), agent, seed, stored, "state")
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("the merge differs from the pairwise merge\nseed   %v\nstored %v\ngot    %v\nwant   %v", seed, stored, got, want)
	}
	return got
}

// The merge gives the lists the pairwise merge gave, for each shape of stored
// list the reviews of this change probed, and for random mixes of spellings.
func TestTheMergeLookupGivesTheListsThePairwiseScanGave(t *testing.T) {
	const canonical = "https://github.com/limit-org/"
	gitHubAgent := limitGitHubAgent(1)
	ghesAgent := limitGitHubAgent(1)
	ghesAgent.Spec.Integration.Forges[0].Host = "ghes.example.com"
	managed := gitopsStateManagedReposKey
	gitlab := agentv1alpha1.ManagedRepoEntry{Type: "gitlab", URL: "https://gitlab.com/limit-org/a"}
	for _, c := range []struct {
		name         string
		agent        *agentv1alpha1.PlatformAgent
		seed, stored map[string]string
		// changes is how many lists the merge writes.
		changes int
	}{
		{name: "stored with .git", agent: gitHubAgent, changes: 0,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"a", canonical+"b")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"a.git", canonical+"b.git")...)}},
		{name: "stored on a mixed-case host", agent: gitHubAgent, changes: 0,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical + "a")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub("https://GitHub.com/limit-org/a")...)}},
		{name: "stored as bare owner/name", agent: gitHubAgent, changes: 0,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"a", canonical+"b")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub("limit-org/a", "limit-org/b")...)}},
		{name: "a duplicate in the seed", agent: gitHubAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"new", canonical+"new.git", canonical+"new")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"a", canonical+"a")...)}},
		{name: "GitLab beside GitHub", agent: gitHubAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(append(mergeLookupGitHub(canonical+"a"), gitlab)...)},
			stored: map[string]string{managed: mergeLookupList(agentv1alpha1.ManagedRepoEntry{Type: "gitlab", URL: "https://github.com/limit-org/a"})}},
		{name: "stored whitespace", agent: gitHubAgent, changes: 0,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical + "a")...)},
			stored: map[string]string{managed: " [ {\"type\": \" github \", \"url\": \"  " + canonical + "a.git \"} ]\n"}},
		{name: "a GitHub Enterprise Server entry", agent: ghesAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub("https://ghes.example.com/limit-org/a", "https://ghes.example.com/limit-org/b")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub("https://ghes.example.com/limit-org/a.git", "limit-org/b", canonical+"b")...)}},
		{name: "a blank-URL element", agent: gitHubAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical+"a", canonical+"b")...)},
			stored: map[string]string{managed: `[{"type":"github","url":""},{"type":"github","url":"limit-org/a","ref":"main"},{"url":"` + canonical + `b"}]`}},
		{name: "stored in another letter case", agent: gitHubAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical + "a")...)},
			stored: map[string]string{managed: mergeLookupList(mergeLookupGitHub("https://github.com/Limit-Org/A.git")...)}},
		{name: "type GitHub beside github", agent: gitHubAgent, changes: 1,
			seed:   map[string]string{managed: mergeLookupList(mergeLookupGitHub(canonical + "a")...)},
			stored: map[string]string{managed: mergeLookupList(agentv1alpha1.ManagedRepoEntry{Type: "GitHub", URL: canonical + "a.git"})}},
		{name: "a repository moved to another role", agent: gitHubAgent, changes: 2,
			seed: map[string]string{
				managed:                    mergeLookupList(mergeLookupGitHub(canonical+"repo-00000", canonical+"a")...),
				gitopsStateContextReposKey: mergeLookupList(mergeLookupGitHub(canonical + "b")...),
				gitopsStateProjectReposKey: mergeLookupList(mergeLookupGitHub(canonical + "c")...),
			},
			stored: map[string]string{
				managed:                    mergeLookupList(mergeLookupGitHub(canonical+"a.git", canonical+"b.git")...),
				gitopsStateContextReposKey: mergeLookupList(mergeLookupGitHub(canonical + "c.git")...),
				gitopsStateProjectReposKey: mergeLookupList(mergeLookupGitHub("limit-org/c")...),
			}},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := mergeLookupSame(t, c.agent, c.seed, c.stored); len(got) != c.changes {
				t.Fatalf("the merge writes %d lists, want %d: %v", len(got), c.changes, got)
			}
		})
	}

	t.Run("random mixes", func(t *testing.T) {
		rng := rand.New(rand.NewSource(9930))
		types := []string{"github", "github", "github", "GitHub", "gitlab", "gitea", "bitbucket", "subversion"}
		pick := func(n int) string {
			entries := make([]agentv1alpha1.ManagedRepoEntry, 0, n)
			for range n {
				entries = append(entries, agentv1alpha1.ManagedRepoEntry{
					Type: types[rng.Intn(len(types))],
					URL:  mergeLookupURLs[rng.Intn(len(mergeLookupURLs))],
				})
			}
			return mergeLookupList(entries...)
		}
		changed := 0
		for range 3000 {
			agent := gitHubAgent
			if rng.Intn(4) == 0 {
				agent = ghesAgent
			}
			seed, stored := map[string]string{}, map[string]string{}
			for _, key := range []string{managed, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
				if rng.Intn(3) > 0 {
					seed[key] = pick(1 + rng.Intn(12))
				}
				if rng.Intn(4) > 0 {
					stored[key] = pick(rng.Intn(12))
				}
			}
			changed += len(mergeLookupSame(t, agent, seed, stored))
		}
		if changed < 1000 {
			t.Fatalf("the random mixes changed %d lists in all; they do not exercise the merge", changed)
		}
	})
}

// The merge's cost grows with the lists, not with their product: twice the
// repositories take about twice the allocations, where comparing each
// declared repository with each stored one took four times. Allocations are
// counted, not time, so the test does not depend on the machine.
func TestTheMergeCostGrowsWithTheListsNotTheirProduct(t *testing.T) {
	const (
		small = 200
		// Twice the repositories: 2 if the cost follows the lists, 4 if it
		// follows their product.
		maxGrowth = 3.0
	)
	agent := limitGitHubAgent(1)
	urls := func(first, n int, suffix string) []string {
		out := make([]string, 0, n)
		for _, name := range minterLimitRepos(first, n, 0) {
			out = append(out, "https://github.com/"+minterLimitOrg+"/"+name+suffix)
		}
		return out
	}
	for _, c := range []struct {
		name   string
		lists  func(n int) (seed, stored string)
		writes int
	}{
		{name: "as many repositories added as are stored", writes: 1, lists: func(n int) (string, string) {
			return mergeLookupList(mergeLookupGitHub(urls(0, 2*n, "")...)...), mergeLookupList(mergeLookupGitHub(urls(0, n, "")...)...)
		}},
		{name: "every stored entry in another spelling", writes: 0, lists: func(n int) (string, string) {
			return mergeLookupList(mergeLookupGitHub(urls(0, n, "")...)...), mergeLookupList(mergeLookupGitHub(urls(0, n, ".git")...)...)
		}},
		{name: "every declared repository added to an empty list", writes: 1, lists: func(n int) (string, string) {
			return mergeLookupList(mergeLookupGitHub(urls(0, n, "")...)...), "[]"
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			allocations := func(n int) float64 {
				seeded, existing := c.lists(n)
				seed := map[string]string{gitopsStateManagedReposKey: seeded}
				stored := map[string]string{gitopsStateManagedReposKey: existing}
				if got := mergeSeededRepoLists(logr.Discard(), agent, seed, stored, "state"); len(got) != c.writes {
					t.Fatalf("the merge of %d writes %d lists, want %d", n, len(got), c.writes)
				}
				return testing.AllocsPerRun(1, func() {
					mergeSeededRepoLists(logr.Discard(), agent, seed, stored, "state")
				})
			}
			at, atTwice := allocations(small), allocations(2*small)
			if growth := atTwice / at; growth > maxGrowth {
				t.Fatalf("%d repositories take %.0f allocations and %d take %.0f: %.1f times, want at most %.1f",
					small, at, 2*small, atTwice, growth, maxGrowth)
			}
		})
	}
}

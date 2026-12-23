package memory

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestBrokerGitHubSlugMatchesTheSharedRows reads the gateway column of
// tests/data/github_registration_slugs.json. The broker's own reader is held to
// the broker column of the same rows (agents/platform/scripts/
// test_gitops_workspace.py), and every row the gateway counts must be one the
// broker keys to the same repository.
func TestBrokerGitHubSlugMatchesTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "github_registration_slugs.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			URL     string  `json:"url"`
			Broker  *string `json:"broker"`
			Gateway *string `json:"gateway"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 20 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		want := ""
		if c.Gateway != nil {
			want = *c.Gateway
			if c.Broker == nil || strings.ToLower(*c.Broker) != want {
				t.Errorf("%q: the gateway counts %q, which the broker doesn't key the same", c.URL, want)
			}
		}
		if got := brokerGitHubSlug(c.URL); got != want {
			t.Errorf("brokerGitHubSlug(%q) = %q, want %q", c.URL, got, want)
		}
	}
}

// TestBrokerRepoKeyMatchesTheSharedRows reads the gateway column of
// tests/data/managed_repo_keys.json. The broker's gate is held to the broker
// column of the same rows (agents/platform/scripts/test_gitops_workspace.py),
// and every key the gateway counts must be the key the broker gives.
func TestBrokerRepoKeyMatchesTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "managed_repo_keys.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Type       string  `json:"type"`
			URL        string  `json:"url"`
			GitHubHost string  `json:"github_host"`
			Broker     *string `json:"broker"`
			Gateway    *string `json:"gateway"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 30 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		want := ""
		if c.Gateway != nil {
			want = *c.Gateway
			if c.Broker == nil || *c.Broker != want {
				t.Errorf("%q %q: the gateway counts %q, which the broker doesn't key the same", c.Type, c.URL, want)
			}
		}
		if got := brokerRepoKey(c.Type, c.URL, c.GitHubHost); got != want {
			t.Errorf("brokerRepoKey(%q, %q, %q) = %q, want %q", c.Type, c.URL, c.GitHubHost, got, want)
		}
	}
}

// TestRepoShadowMatchesTheSharedRows holds repoShadow to the broker column of
// tests/data/managed_repo_keys.json: every entry the broker keys has a shadow
// at that key's path, or the shadow of every repository ({"", ""}, an entry
// the gateway can't read), so an entry the gateway leaves out still counts
// toward a ref's ambiguity under the path the broker gives it. A type that
// holds a colon is skipped: its key can't be split back into type, host and
// path, and no ref names a path with a colon in it.
func TestRepoShadowMatchesTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "managed_repo_keys.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Type       string  `json:"type"`
			URL        string  `json:"url"`
			GitHubHost string  `json:"github_host"`
			Broker     *string `json:"broker"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	keyed := 0
	for _, c := range doc.Cases {
		if c.Broker == nil || strings.Contains(c.Type, ":") {
			continue
		}
		keyed++
		got := repoShadow(c.Type, c.URL, c.GitHubHost)
		if got == (RepoShadow{}) {
			continue
		}
		if want := RepoKeyPath(*c.Broker); got.Path != want {
			t.Errorf("repoShadow(%q, %q, %q) = %+v, want path %q (broker key %q)", c.Type, c.URL, c.GitHubHost, got, want, *c.Broker)
		}
	}
	if keyed < 20 {
		t.Fatalf("%d keyed rows, want the whole table", keyed)
	}
}

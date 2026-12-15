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

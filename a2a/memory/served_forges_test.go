package memory

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

// TestServedForgesMatchTheSharedRows reads the gateway column of
// tests/data/served_forge_keys.json: managed_repos, github_host and the
// operator's served_forges written to disk and read through
// ConfiguredManagedRepos. The broker column is the gate's own answer
// (agents/platform/scripts/test_gitops_workspace.py), and the operator's
// value is held to served (k8s-operator/internal/controller). The gateway
// never counts a key the gate doesn't match, and counts every one it does
// while the operator writes the key.
func TestServedForgesMatchTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "served_forge_keys.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name       string            `json:"name"`
			GitHubHost string            `json:"github_host"`
			Served     []string          `json:"served"`
			Entries    []json.RawMessage `json:"entries"`
			Broker     []string          `json:"broker"`
			Gateway    []string          `json:"gateway"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 6 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		t.Run(c.Name, func(t *testing.T) {
			dir := t.TempDir()
			t.Setenv(gitopsStateEnv, dir)
			write := func(name string, v []byte) {
				t.Helper()
				if err := os.WriteFile(filepath.Join(dir, name), v, 0o600); err != nil {
					t.Fatal(err)
				}
			}
			entries, _ := json.Marshal(c.Entries)
			write(defaultManagedReposFile, entries)
			if c.GitHubHost != githubCanonicalHost {
				write(githubHostStateKey, []byte(c.GitHubHost))
			}
			if c.Served != nil {
				served, _ := json.Marshal(c.Served)
				write(servedForgesStateKey, served)
				if !slices.Equal(c.Gateway, c.Broker) {
					t.Errorf("with served_forges written, the gateway column %v isn't the broker's %v", c.Gateway, c.Broker)
				}
			}
			for _, key := range c.Gateway {
				if !slices.Contains(c.Broker, key) {
					t.Errorf("the gateway column counts %q, which the gate doesn't match", key)
				}
			}
			got, err := ConfiguredManagedRepos()
			if err != nil {
				t.Fatal(err)
			}
			slices.Sort(got)
			if want := c.Gateway; !slices.Equal(got, want) && !(len(got) == 0 && len(want) == 0) {
				t.Errorf("ConfiguredManagedRepos() = %v, want %v", got, want)
			}
		})
	}
}

func TestRepoKeyForge(t *testing.T) {
	for key, want := range map[string]string{
		"github:github.com/acme/app":            "github:github.com",
		"gitlab:gitlab.example.com/a/b/c":       "gitlab:gitlab.example.com",
		"bitbucket-datacenter:bb.example.com/x": "bitbucket-datacenter:bb.example.com",
		"git/lab:host.example.com/acme/app":     "git/lab:host.example.com",
		"no-colon/acme/app":                     "",
		"github:no-path":                        "",
	} {
		if got := repoKeyForge(key); got != want {
			t.Errorf("repoKeyForge(%q) = %q, want %q", key, got, want)
		}
	}
}

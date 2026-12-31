package memory

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// TestServedForgesMatchTheSharedRows reads the gateway column of
// tests/data/served_forge_keys.json: managed_repos, github_host and the
// operator's served_forges and served_forge_paths written to disk and read
// through ConfiguredManagedRepos. The broker column is the gate's own answer
// (agents/platform/scripts/test_credential_proxy.py), and the operator's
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
			Paths      json.RawMessage   `json:"served_paths"`
			Entries    []json.RawMessage `json:"entries"`
			Broker     []string          `json:"broker"`
			Gateway    []string          `json:"gateway"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 11 {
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
			}
			if string(c.Paths) != jsonNull && len(c.Paths) > 0 {
				write(servedForgePathsStateKey, c.Paths)
				if c.Served != nil && !slices.Equal(c.Gateway, c.Broker) {
					t.Errorf("with served_forges and served_forge_paths written, the gateway column %v isn't the broker's %v", c.Gateway, c.Broker)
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

// writeGitopsState points the gitops-state reader at a fresh directory and
// returns a writer for its keys.
func writeGitopsState(t *testing.T) func(name, v string) {
	t.Helper()
	dir := t.TempDir()
	t.Setenv(gitopsStateEnv, dir)
	return func(name, v string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(v), 0o600); err != nil {
			t.Fatal(err)
		}
	}
}

// An operator that predates served_forge_paths writes no key: no path is
// restricted, so the lists count what the served forges alone count.
func TestServedForgePathsMissingKeyRestrictsNothing(t *testing.T) {
	write := writeGitopsState(t)
	write(servedForgesStateKey, `["github:github.com","gitlab:gitlab.example.com"]`)
	write(defaultManagedReposFile, `[{"type":"gitlab","url":"https://gitlab.example.com/acme/infra"},`+
		`{"type":"gitlab","url":"https://gitlab.example.com/other/app"},{"type":"github","url":"https://github.com/anyone/app"}]`)
	write(defaultProjectReposFile, `[{"type":"github","url":"https://github.com/acme/plan"},{"type":"github","url":"https://github.com/other/plan"}]`)
	managed, err := ConfiguredManagedRepos()
	if want := []string{"gitlab:gitlab.example.com/acme/infra", "gitlab:gitlab.example.com/other/app", "github:github.com/anyone/app"}; err != nil || !slices.Equal(managed, want) {
		t.Fatalf("with no served_forge_paths: %v %v, want %v", managed, err, want)
	}
	project, err := ConfiguredProjectRepos()
	if want := []string{"acme/plan", "other/plan"}; err != nil || !slices.Equal(project, want) {
		t.Fatalf("with no served_forge_paths, the project list: %v %v, want %v", project, err, want)
	}
	// The same lists with the key written: only what is inside counts.
	write(servedForgePathsStateKey, `{"github:github.com":["acme"],"gitlab:gitlab.example.com":["acme"]}`)
	managed, err = ConfiguredManagedRepos()
	if want := []string{"gitlab:gitlab.example.com/acme/infra"}; err != nil || !slices.Equal(managed, want) {
		t.Fatalf("with served_forge_paths: %v %v, want %v", managed, err, want)
	}
}

// A served_forge_paths value outside the operator's shape makes both lists
// unreadable, listed or not, as a malformed served_forges does.
func TestServedForgePathsOutsideTheShapeIsAnError(t *testing.T) {
	for name, v := range map[string]string{
		"empty":                   "",
		"not JSON":                "{github:github.com}",
		"null":                    "null",
		"an array":                `["github:github.com"]`,
		"a string":                `"github:github.com"`,
		"a number value":          `{"github:github.com":1}`,
		"a string value":          `{"gitlab:gitlab.com":"acme"}`,
		"an object value":         `{"gitlab:gitlab.com":{"acme":true}}`,
		"a non-string path":       `{"gitlab:gitlab.com":["acme",2]}`,
		"a null path":             `{"gitlab:gitlab.com":[null]}`,
		"a key with no host":      `{"gitlab":null}`,
		"an upper-case key":       `{"GitLab:gitlab.com":null}`,
		"trailing text":           `{"github:github.com":null} x`,
		"a nested array of paths": `{"gitlab:gitlab.com":[["acme"]]}`,
	} {
		t.Run(name, func(t *testing.T) {
			write := writeGitopsState(t)
			write(servedForgesStateKey, `["github:github.com","gitlab:gitlab.com"]`)
			write(servedForgePathsStateKey, v)
			write(defaultManagedReposFile, `[{"type":"github","url":"https://github.com/acme/app"}]`)
			write(defaultProjectReposFile, `[{"type":"github","url":"https://github.com/acme/plan"}]`)
			if got, err := ConfiguredManagedRepos(); err == nil {
				t.Errorf("managed list read as %v, want an error", got)
			}
			if got, err := ConfiguredProjectRepos(); err == nil {
				t.Errorf("project list read as %v, want an error", got)
			}
		})
	}
	// Missing lists still fail: the value is read first.
	write := writeGitopsState(t)
	write(servedForgePathsStateKey, `[]`)
	if _, err := ConfiguredManagedRepos(); err == nil {
		t.Error("a malformed value beside no managed list read as no error")
	}
	if _, err := ConfiguredProjectRepos(); err == nil {
		t.Error("a malformed value beside no project list read as no error")
	}
}

// The project list is held to the same paths: its entries are github.com's,
// which the operator writes null for, and a value that restricts them
// leaves out what it doesn't name.
func TestServedForgePathsFilterTheProjectList(t *testing.T) {
	write := writeGitopsState(t)
	write(servedForgesStateKey, `["github:github.com"]`)
	write(defaultProjectReposFile, `[{"type":"github","url":"https://github.com/acme/plan"},`+
		`{"type":"github","url":"https://github.com/acme-corp/plan"},{"type":"github","url":"https://github.com/Other/Plan"}]`)
	for value, want := range map[string][]string{
		`{"github:github.com":null}`:                  {"acme/plan", "acme-corp/plan", "other/plan"},
		`{"github:github.com":[]}`:                    {"acme/plan", "acme-corp/plan", "other/plan"},
		`{"github:github.com":["acme"]}`:              {"acme/plan"},
		`{"github:github.com":["ACME","other/plan"]}`: {"acme/plan", "other/plan"},
		`{"gitlab:gitlab.com":null}`:                  nil,
	} {
		write(servedForgePathsStateKey, value)
		got, err := ConfiguredProjectRepos()
		if err != nil || !slices.Equal(got, want) && !(len(got) == 0 && len(want) == 0) {
			t.Errorf("%s: %v %v, want %v", value, got, err, want)
		}
	}
}

// A forge served_forge_paths doesn't name admits nothing, and a forge whose
// every entry fails to read stays restricted to nothing.
func TestServedForgePathsUnnamedOrUnreadableForge(t *testing.T) {
	write := writeGitopsState(t)
	write(servedForgesStateKey, `["github:github.com","gitlab:gitlab.example.com"]`)
	write(defaultManagedReposFile, `[{"type":"gitlab","url":"https://gitlab.example.com/acme/infra"},{"type":"github","url":"https://github.com/acme/app"}]`)
	for value, want := range map[string][]string{
		`{"github:github.com":null}`:                                        {"github:github.com/acme/app"},
		`{"github:github.com":null,"gitlab:gitlab.example.com":["ac me"]}`:  {"github:github.com/acme/app"},
		`{"github:github.com":null,"gitlab:gitlab.example.com":["/"]}`:      {"github:github.com/acme/app"},
		`{"github:github.com":null,"gitlab:gitlab.example.com":["acme"]}`:   {"gitlab:gitlab.example.com/acme/infra", "github:github.com/acme/app"},
		`{"github:github.com":null,"gitlab:gitlab.example.com":["/acme/"]}`: {"gitlab:gitlab.example.com/acme/infra", "github:github.com/acme/app"},
	} {
		write(servedForgePathsStateKey, value)
		if got, err := ConfiguredManagedRepos(); err != nil || !slices.Equal(got, want) {
			t.Errorf("%s: %v %v, want %v", value, got, err, want)
		}
	}
}

// An entry left out for its path still has a shadow: the lists' shadows read
// every entry, counted or not, so it can only make a match ambiguous.
func TestAnOutOfPathEntryStillShadows(t *testing.T) {
	write := writeGitopsState(t)
	write(servedForgesStateKey, `["gitea:git.example.com","github:github.com","gitlab:gitlab.example.com"]`)
	write(defaultManagedReposFile, `[{"type":"gitlab","url":"https://gitlab.example.com/acme/infra"},{"type":"gitea","url":"https://git.example.com/acme/infra"}]`)
	write(defaultProjectReposFile, `[{"type":"github","url":"https://github.com/acme/plan"}]`)
	write(servedForgePathsStateKey, `{"gitea:git.example.com":["team"],"github:github.com":["other"],"gitlab:gitlab.example.com":["acme"]}`)
	managed, err := ConfiguredManagedRepos()
	if want := []string{"gitlab:gitlab.example.com/acme/infra"}; err != nil || !slices.Equal(managed, want) {
		t.Fatalf("managed: %v %v, want %v", managed, err, want)
	}
	if project, err := ConfiguredProjectRepos(); err != nil || len(project) != 0 {
		t.Fatalf("project: %v %v, want none", project, err)
	}
	shadows, err := ConfiguredRepoShadows()
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []RepoShadow{{"git.example.com", "acme/infra"}, {"github.com", "acme/plan"}} {
		if !slices.Contains(shadows, want) {
			t.Errorf("shadows %v carry no %v", shadows, want)
		}
	}
}

func TestForgeAllowedPrefix(t *testing.T) {
	for _, c := range []struct {
		provider, host, entry string
		want                  string // "" is no prefix
	}{
		{"gitlab", "gitlab.example.com", "Acme/Infra", "acme/infra"},
		{"gitlab", "gitlab.example.com", "/acme/", "acme"},
		{"gitlab", "gitlab.example.com", "acme.git", "acme"},
		{"gitlab", "gitlab.example.com", "gitlab.example.com/acme", "acme"},
		{"gitlab", "gitlab.example.com", "https://gitlab.example.com/acme", "acme"},
		{"gitlab", "gitlab.example.com", "https://gitlab.com/acme", ""},
		{"gitlab", "gitlab.com", "gitlab.com/acme", "acme"},
		{"gitlab", "gitlab.com", "gitlab.com", ""},
		{"gitlab", "gitlab.example.com", "gitlab.example.com", ""},
		{"gitlab", "gitlab.example.com", "github.com/acme", ""},
		{"gitlab", "gitlab.example.com", "a/b/c/d", "a/b/c/d"},
		{"gitlab", "gitlab.example.com", "acme//infra", ""},
		{"gitlab", "gitlab.example.com", "acme/../x", ""},
		{"gitlab", "gitlab.example.com", "-acme", ""},
		{"gitlab", "gitlab.example.com", "ac me", ""},
		{"gitlab", "gitlab.example.com", "acme\t", ""},
		{"gitlab", "gitlab.example.com", "acme\x1c", ""},
		{"gitlab", "gitlab.example.com", "//", ""},
		{"gitea", "git.example.com", "acme/tool", "acme/tool"},
		{"gitea", "git.example.com", "acme/tool/x", ""},
		{"bitbucket", "bitbucket.org", "ACME", "acme"},
		{"bitbucket", "bitbucket.org", "www.bitbucket.org/acme", "acme"},
		{"bitbucket", "bitbucket.org", "bitbucket.org/acme", "acme"},
		{"bitbucket", "bitbucket.org", "acme/repo", ""},
		{"bitbucket-datacenter", "bb.example.com", "OPS_1", "ops_1"},
		{"bitbucket-datacenter", "bb.example.com", "/OPS/", "ops"},
		{"bitbucket-datacenter", "bb.example.com", "1OPS", ""},
		{"bitbucket-datacenter", "bb.example.com", "OPS/repo", ""},
		{"bitbucket-datacenter", "bb.example.com", "bb.example.com/OPS", ""},
		{"azure-devops", "dev.azure.com", "Contoso", "contoso"},
		{"azure-devops", "dev.azure.com", "contoso/web", "contoso/web"},
		{"azure-devops", "dev.azure.com", "dev.azure.com/contoso", "contoso"},
		{"azure-devops", "dev.azure.com", "contoso/web/repo", ""},
		{"azure-devops", "dev.azure.com", "contoso/_git", ""},
		{"azure-devops", "ado.example.com", "ado.example.com", ""},
	} {
		got, ok := forgeAllowedPrefix(c.provider, c.host, c.entry)
		if joined := strings.Join(got, "/"); ok != (c.want != "") || joined != c.want {
			t.Errorf("forgeAllowedPrefix(%q, %q, %q) = %q %v, want %q", c.provider, c.host, c.entry, joined, ok, c.want)
		}
	}
}

package workeradapter

import (
	"encoding/json"
	"os"
	"testing"
)

// sharedFixtureToken is the token of the named case in the shared
// hand-signed fixtures (a2a/taskcred/testdata), for a shape nothing mints
// yet, such as a project target (#6667).
func sharedFixtureToken(t *testing.T, name string) string {
	t.Helper()
	raw, err := os.ReadFile("../taskcred/testdata/credential_proxy_fixtures.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []struct {
			Name  string `json:"name"`
			Token string `json:"token"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	for _, c := range file.Cases {
		if c.Name == name {
			return c.Token
		}
	}
	t.Fatalf("the shared fixtures have no case %q", name)
	return ""
}

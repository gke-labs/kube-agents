package gateway

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The gateway parses each of the shared fixture's valid annotations to exactly its terms and
// refuses each invalid one. The operator renders the same file's terms
// (k8s-operator/internal/controller/platformagent_builtin_triage_terms_test.go), so neither
// side can change the triage-terms format alone.
func TestTriageTermsParseAsTheSharedFixture(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "conformance", "fixtures", "triage-terms-v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Valid []struct {
			Terms      triageTerms `json:"terms"`
			Annotation string      `json:"annotation"`
		} `json:"valid"`
		Invalid []struct {
			Why        string `json:"why"`
			Annotation string `json:"annotation"`
		} `json:"invalid"`
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if len(f.Valid) == 0 || len(f.Invalid) == 0 {
		t.Fatal("the fixture holds no valid or no invalid terms")
	}
	for _, v := range f.Valid {
		got, err := parseTriageTerms(v.Annotation)
		want := v.Terms
		want.V = triageTermsVersion
		if err != nil || got != want {
			t.Errorf("%s: parsed %+v, %v; want %+v", v.Annotation, got, err, want)
		}
	}
	for _, inv := range f.Invalid {
		if got, err := parseTriageTerms(inv.Annotation); err == nil {
			t.Errorf("%s: %s parsed as %+v; want it refused", inv.Why, inv.Annotation, got)
		}
	}
}

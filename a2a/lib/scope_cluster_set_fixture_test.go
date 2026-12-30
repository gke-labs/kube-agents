package lib

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// scopeClusterSetFixture is the set the worker's file carries, shared with the
// fleet-audit cluster_set.py helper's tests (#10284 step 4), so the Go wire
// and the Python reader can't drift apart.
const scopeClusterSetFixture = "testdata/scope-cluster-set.json"

// writeScopeClusterSetFixtureEnv, set to 1, makes
// TestScopeClusterSetSharedFixture write the fixture from fixtureScopeClusterSet
// instead of checking it. Commit the file it writes.
const writeScopeClusterSetFixtureEnv = "KA_WRITE_SCOPE_CLUSTER_SET_FIXTURE"

// fixtureScopeClusterSet is one realistic set: a complete project with a
// cluster exclude.clusters drops, an incomplete one, one the scope admits but no listing carries (no at), a
// complete project of several clusters (two of them named alike), and a
// project left out whole, marked as the gateway marks every set it builds
// (excludedNamed).
var fixtureScopeClusterSet = ScopeClusterSet{
	ExcludedNamed: true,
	Projects: []ScopeClusterSetProject{
		{Project: "billing-prod", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-central1", "payments"}}, Excluded: [][]string{{"us-central1", "payments-old"}}},
		{Project: "data-eng", At: "2026-12-18T09:20:00Z", Complete: false, Clusters: [][]string{{"europe-west1", "etl"}}},
		{Project: "ml-research", Clusters: [][]string{}},
		{Project: "web-frontend", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{
			{"asia-east1", "web"}, {"us-central1", "web"}, {"us-east1-b", "canary"},
		}},
	},
	NotCarried: []string{"legacy-batch"},
}

// TestScopeClusterSetSharedFixture: the shared fixture is a set the lib's
// reader accepts, and re-marshals to the same bytes (plus the file's final
// newline), so a lib change that alters the wire fails here and the fixture
// is regenerated, not left to drift from the Python reader.
func TestScopeClusterSetSharedFixture(t *testing.T) {
	t.Parallel()
	if os.Getenv(writeScopeClusterSetFixtureEnv) == "1" {
		if err := validateScopeClusterSet(fixtureScopeClusterSet); err != nil {
			t.Fatal(err)
		}
		raw, err := json.Marshal(fixtureScopeClusterSet)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(scopeClusterSetFixture, append(raw, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Logf("wrote %s", scopeClusterSetFixture)
	}
	file, err := os.ReadFile(scopeClusterSetFixture)
	if err != nil {
		t.Fatal(err)
	}
	part := Part{Kind: "data", Data: json.RawMessage(`{"scopeClusterSet":` + string(file) + `}`)}
	got, ok, err := ScopeClusterSetOf([]Part{part})
	if err != nil || !ok {
		t.Fatalf("ScopeClusterSetOf(fixture) = ok %v, err %v; want the set", ok, err)
	}
	again, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	if want := string(again) + "\n"; string(file) != want {
		t.Fatalf("%s re-marshals as\n%s\nwant the file's bytes\n%s(regenerate with %s=1)", scopeClusterSetFixture, want, file, writeScopeClusterSetFixtureEnv)
	}
	if !reflect.DeepEqual(got, fixtureScopeClusterSet) {
		t.Fatalf("fixture = %+v, want fixtureScopeClusterSet %+v (regenerate with %s=1)", got, fixtureScopeClusterSet, writeScopeClusterSetFixtureEnv)
	}
}

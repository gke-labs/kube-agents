package lib

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

// csExcluded is csProject(name, n, true) with ex as its excluded pairs.
func csExcluded(name string, n int, ex ...[]string) ScopeClusterSetProject {
	p := csProject(name, n, true)
	p.Excluded = ex
	return p
}

// excludedPairs is n distinct [location, name] pairs no csProject lists.
func excludedPairs(n int) [][]string {
	out := make([][]string, 0, n)
	for i := range n {
		out = append(out, []string{"europe-west1", fmt.Sprintf("x-%04d", i)})
	}
	return out
}

// TestScopeClusterSetExcludedRoundTrip: a project's excluded pairs go out
// after its clusters and come back as they were; a project with none, or an
// empty list, carries no key, and reads back with none.
func TestScopeClusterSetExcludedRoundTrip(t *testing.T) {
	t.Parallel()
	want := ScopeClusterSet{Projects: []ScopeClusterSetProject{
		csExcluded("team-a", 1, []string{"us-east1", "old"}),
		csProject("team-b", 1, true),
	}}
	part, err := ScopeClusterSetPart(want)
	if err != nil {
		t.Fatal(err)
	}
	wantBytes := `{"scopeClusterSet":{"projects":[` +
		`{"project":"team-a","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[["us-central1","c-0000"]],"excluded":[["us-east1","old"]]},` +
		`{"project":"team-b","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[["us-central1","c-0000"]]}]}}`
	if string(part.Data) != wantBytes {
		t.Fatalf("part =\n%s\nwant\n%s", part.Data, wantBytes)
	}
	got, ok, err := ScopeClusterSetOf([]Part{part})
	if err != nil || !ok || !reflect.DeepEqual(got, want) {
		t.Fatalf("ScopeClusterSetOf = %+v %v %v, want %+v", got, ok, err, want)
	}

	empty := ScopeClusterSet{Projects: []ScopeClusterSetProject{csExcluded("team-a", 1)}}
	empty.Projects[0].Excluded = [][]string{}
	part, err = ScopeClusterSetPart(empty)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(part.Data), "excluded") {
		t.Fatalf("an empty excluded list went out as %s, want no key", part.Data)
	}
	got, _, err = ScopeClusterSetOf([]Part{part})
	if err != nil || got.Projects[0].Excluded != nil {
		t.Fatalf("read back %+v, %v; want no excluded pairs", got.Projects, err)
	}
	if empty.Projects[0].Excluded == nil {
		t.Fatal("the caller's empty excluded list was changed")
	}
	packed, err := NewScopeClusterSet(false, empty.Projects)
	if err != nil || packed.Projects[0].Excluded != nil {
		t.Fatalf("NewScopeClusterSet carried excluded %v, %v; want none", packed.Projects[0].Excluded, err)
	}
}

// TestScopeClusterSetExcludedRefusals: excluded pairs are held as listed
// clusters are (DNS-1123 pairs, no duplicate, an `at`), never name a listed
// cluster, and stay under ScopeClusterSetMaxExcluded across the set.
func TestScopeClusterSetExcludedRefusals(t *testing.T) {
	t.Parallel()
	one := func(p ScopeClusterSetProject) ScopeClusterSet {
		return ScopeClusterSet{Projects: []ScopeClusterSetProject{p}}
	}
	noAt := ScopeClusterSetProject{Project: "p", Clusters: [][]string{}, Excluded: [][]string{{"l", "c"}}}
	half := ScopeClusterSetMaxExcluded / 2
	for name, s := range map[string]ScopeClusterSet{
		"excluded name not a label":     one(csExcluded("p", 1, []string{"l", "Old"})),
		"excluded location not a label": one(csExcluded("p", 1, []string{"us.east1", "old"})),
		"excluded empty name":           one(csExcluded("p", 1, []string{"l", ""})),
		"excluded pair of one":          one(csExcluded("p", 1, []string{"l"})),
		"excluded pair of three":        one(csExcluded("p", 1, []string{"l", "c", "x"})),
		"excluded twice":                one(csExcluded("p", 1, []string{"l", "c"}, []string{"l", "c"})),
		"excluded and listed":           one(csExcluded("p", 1, []string{"us-central1", "c-0000"})),
		"excluded with no at":           one(noAt),
		"past the excluded cap": {Projects: []ScopeClusterSetProject{
			csExcluded("p", 1, excludedPairs(half)...),
			csExcluded("q", 1, excludedPairs(ScopeClusterSetMaxExcluded-half+1)...),
		}},
	} {
		if _, err := ScopeClusterSetPart(s); err == nil {
			t.Errorf("%s: ScopeClusterSetPart accepted it", name)
		}
		raw, _ := json.Marshal(map[string]ScopeClusterSet{"scopeClusterSet": s})
		if _, ok, err := ScopeClusterSetOf([]Part{{Kind: "data", Data: raw}}); !ok || err == nil {
			t.Errorf("%s: ScopeClusterSetOf = ok %v err %v, want found and refused", name, ok, err)
		}
	}
	atCap := ScopeClusterSet{Projects: []ScopeClusterSetProject{
		csExcluded("p", 1, excludedPairs(half)...),
		csExcluded("q", 1, excludedPairs(ScopeClusterSetMaxExcluded-half)...),
	}}
	if _, err := ScopeClusterSetPart(atCap); err != nil {
		t.Errorf("exactly %d excluded pairs refused: %v", ScopeClusterSetMaxExcluded, err)
	}
	// The same pair excluded in two projects is two clusters.
	twice := ScopeClusterSet{Projects: []ScopeClusterSetProject{
		csExcluded("p", 1, []string{"l", "c"}),
		csExcluded("q", 1, []string{"l", "c"}),
	}}
	if _, err := ScopeClusterSetPart(twice); err != nil {
		t.Errorf("one pair excluded in two projects refused: %v", err)
	}
}

// TestScopeClusterSetExcludedCap: NewScopeClusterSet counts a project's
// excluded pairs against ScopeClusterSetMaxExcluded, as its clusters against
// ScopeClusterSetMaxClusters: a project that would pass it goes to
// notCarried, and a later one that fits is carried.
func TestScopeClusterSetExcludedCap(t *testing.T) {
	t.Parallel()
	projects := []ScopeClusterSetProject{
		csExcluded("p1", 1, excludedPairs(ScopeClusterSetMaxExcluded-1)...),
		csExcluded("p2", 1, excludedPairs(2)...),
		csExcluded("p3", 1, excludedPairs(1)...),
	}
	s, err := NewScopeClusterSet(false, projects)
	if err != nil {
		t.Fatal(err)
	}
	if len(s.Projects) != 2 || s.Projects[0].Project != "p1" || s.Projects[1].Project != "p3" || !reflect.DeepEqual(s.NotCarried, []string{"p2"}) {
		t.Fatalf("carried %d projects, not carried %v; want p1 and p3, and p2 not carried", len(s.Projects), s.NotCarried)
	}
}

// TestScopeClusterSetExcludedOlderReaderIgnoresIt: a reader built on the set's
// shape before `excluded` existed decodes a set carrying it, the field
// ignored, as encoding/json does with any key a struct doesn't name.
func TestScopeClusterSetExcludedOlderReaderIgnoresIt(t *testing.T) {
	t.Parallel()
	type olderProject struct {
		Project  string     `json:"project"`
		At       string     `json:"at,omitempty"`
		Complete bool       `json:"complete"`
		Clusters [][]string `json:"clusters"`
	}
	type olderSet struct {
		Unknown    bool           `json:"unknown,omitempty"`
		Projects   []olderProject `json:"projects"`
		NotCarried []string       `json:"notCarried,omitempty"`
	}
	part, err := ScopeClusterSetPart(ScopeClusterSet{Projects: []ScopeClusterSetProject{csExcluded("team-a", 1, []string{"us-east1", "old"})}})
	if err != nil {
		t.Fatal(err)
	}
	var wrapped struct {
		Set olderSet `json:"scopeClusterSet"`
	}
	if err := json.Unmarshal(part.Data, &wrapped); err != nil {
		t.Fatalf("an older reader refused the set: %v", err)
	}
	want := olderSet{Projects: []olderProject{{Project: "team-a", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-central1", "c-0000"}}}}}
	if !reflect.DeepEqual(wrapped.Set, want) {
		t.Fatalf("an older reader read %+v, want %+v", wrapped.Set, want)
	}
}

// TestScopeClusterSetExcludedNamedMarker: every set NewScopeClusterSet packs
// (the gateway's one way to build a set) says it names each project's
// excluded clusters, first on the wire after `unknown`, so a reader can tell
// "no exclusions" from a set an older worker re-marshalled without them. A
// set built any other way carries the marker only when it says so; the
// reader takes it back as it went, and refuses a marker that isn't a bool.
func TestScopeClusterSetExcludedNamedMarker(t *testing.T) {
	t.Parallel()
	for _, unknown := range []bool{false, true} {
		s, err := NewScopeClusterSet(unknown, []ScopeClusterSetProject{csProject("team-a", 1, true)})
		if err != nil {
			t.Fatal(err)
		}
		if !s.ExcludedNamed {
			t.Fatalf("NewScopeClusterSet(%v, ...) has no excludedNamed", unknown)
		}
	}
	part, err := PackScopeClusterSetPart(false, []ScopeClusterSetProject{csExcluded("team-a", 1, []string{"us-east1", "old"})})
	if err != nil {
		t.Fatal(err)
	}
	wantBytes := `{"scopeClusterSet":{"excludedNamed":true,"projects":[` +
		`{"project":"team-a","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[["us-central1","c-0000"]],"excluded":[["us-east1","old"]]}]}}`
	if string(part.Data) != wantBytes {
		t.Fatalf("part =\n%s\nwant\n%s", part.Data, wantBytes)
	}
	got, ok, err := ScopeClusterSetOf([]Part{part})
	if err != nil || !ok || !got.ExcludedNamed || got.Projects[0].Excluded == nil {
		t.Fatalf("ScopeClusterSetOf = %+v %v %v, want the marker and the excluded pair back", got, ok, err)
	}
	again, err := json.Marshal(got)
	if err != nil || `{"scopeClusterSet":`+string(again)+`}` != wantBytes {
		t.Fatalf("re-marshalled as %s, %v; want the part's bytes, marker and excluded kept", again, err)
	}
	plain, err := ScopeClusterSetPart(ScopeClusterSet{Projects: []ScopeClusterSetProject{csProject("team-a", 1, true)}})
	if err != nil || strings.Contains(string(plain.Data), "excludedNamed") {
		t.Fatalf("a set not built by NewScopeClusterSet carries the marker: %s, %v", plain.Data, err)
	}
	for _, v := range []string{`"yes"`, `1`, `[]`, `{}`} {
		raw := `{"scopeClusterSet":{"excludedNamed":` + v + `,"projects":[]}}`
		if _, ok, err := ScopeClusterSetOf([]Part{{Kind: "data", Data: json.RawMessage(raw)}}); !ok || err == nil {
			t.Errorf("excludedNamed %s: ok %v err %v, want found and refused", v, ok, err)
		}
	}
}

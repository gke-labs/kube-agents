package lib

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

// csProject is a listed project of n clusters, named c-0000 on.
func csProject(name string, n int, complete bool) ScopeClusterSetProject {
	p := ScopeClusterSetProject{Project: name, At: "2026-12-18T10:00:00Z", Complete: complete, Clusters: make([][]string, 0, n)}
	for i := range n {
		p.Clusters = append(p.Clusters, []string{"us-central1", fmt.Sprintf("c-%04d", i)})
	}
	return p
}

// TestScopeClusterSetRoundTrip: a set goes out and comes back as it was,
// beside a text part; a list of parts without one is no set; an empty set
// says whether the gateway had a listing at all.
func TestScopeClusterSetRoundTrip(t *testing.T) {
	t.Parallel()
	want := ScopeClusterSet{
		Projects: []ScopeClusterSetProject{
			{Project: "team-a", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-central1-a", "prod"}, {"us-east1", "web"}}},
			{Project: "team-b", At: "2026-12-18T09:45:00Z", Complete: false, Clusters: [][]string{{"europe-west1", "edge"}}},
			{Project: "team-c", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{}},
			{Project: "team-d", Clusters: [][]string{}},
		},
		NotCarried: []string{"team-z"},
	}
	part, err := ScopeClusterSetPart(want)
	if err != nil {
		t.Fatal(err)
	}
	const wire = `{"scopeClusterSet":{"projects":[` +
		`{"project":"team-a","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[["us-central1-a","prod"],["us-east1","web"]]},` +
		`{"project":"team-b","at":"2026-12-18T09:45:00Z","complete":false,"clusters":[["europe-west1","edge"]]},` +
		`{"project":"team-c","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[]},` +
		`{"project":"team-d","complete":false,"clusters":[]}],"notCarried":["team-z"]}}`
	if string(part.Data) != wire {
		t.Fatalf("part =\n%s\nwant\n%s", part.Data, wire)
	}
	text := Part{Kind: "text", Text: "sweep the fleet"}
	got, ok, err := ScopeClusterSetOf([]Part{text, part})
	if err != nil || !ok || !reflect.DeepEqual(got, want) {
		t.Fatalf("ScopeClusterSetOf = %+v %v %v, want %+v", got, ok, err, want)
	}
	if _, ok, err := ScopeClusterSetOf([]Part{text}); ok || err != nil {
		t.Fatalf("no part: ok=%v err=%v, want absent", ok, err)
	}
	empty, err := ScopeClusterSetPart(ScopeClusterSet{})
	if err != nil || string(empty.Data) != `{"scopeClusterSet":{"projects":[]}}` {
		t.Fatalf("empty set = %s, %v", empty.Data, err)
	}
	unknown, err := ScopeClusterSetPart(ScopeClusterSet{Unknown: true})
	if err != nil || string(unknown.Data) != `{"scopeClusterSet":{"unknown":true,"projects":[]}}` {
		t.Fatalf("unknown set = %s, %v", unknown.Data, err)
	}
	if got, ok, err := ScopeClusterSetOf([]Part{unknown}); err != nil || !ok || !got.Unknown || len(got.Projects) != 0 {
		t.Fatalf("unknown set read back as %+v %v %v", got, ok, err)
	}
}

// TestScopeClusterSetSecondPartRefused: two sets on one message is an
// error, and the reader takes neither.
func TestScopeClusterSetSecondPartRefused(t *testing.T) {
	t.Parallel()
	part, err := ScopeClusterSetPart(ScopeClusterSet{Projects: []ScopeClusterSetProject{csProject("p", 1, true)}})
	if err != nil {
		t.Fatal(err)
	}
	if got, ok, err := ScopeClusterSetOf([]Part{part, part}); !ok || err == nil || len(got.Projects) != 0 {
		t.Fatalf("two parts: %+v ok %v err %v, want found, refused and empty", got, ok, err)
	}
}

// TestScopeClusterSetRefusals: every shape the validator refuses is refused
// on the way out, and is an error, not a skip, on the way in.
func TestScopeClusterSetRefusals(t *testing.T) {
	t.Parallel()
	const at = "2026-12-18T10:00:00Z"
	long := strings.Repeat("a", 63)
	pairs := func(ps ...string) [][]string {
		out := [][]string{}
		for i := 0; i < len(ps); i += 2 {
			out = append(out, []string{ps[i], ps[i+1]})
		}
		return out
	}
	one := func(p ScopeClusterSetProject) ScopeClusterSet {
		return ScopeClusterSet{Projects: []ScopeClusterSetProject{p}}
	}
	for name, s := range map[string]ScopeClusterSet{
		"empty project":           one(ScopeClusterSetProject{At: at, Clusters: pairs("l", "c")}),
		"project not a label":     one(ScopeClusterSetProject{Project: "Team_A", At: at, Clusters: pairs("l", "c")}),
		"project past 63":         one(ScopeClusterSetProject{Project: long + "a", At: at, Clusters: pairs("l", "c")}),
		"duplicate project":       {Projects: []ScopeClusterSetProject{csProject("p", 1, true), csProject("p", 1, false)}},
		"projects out of order":   {Projects: []ScopeClusterSetProject{csProject("q", 1, true), csProject("p", 1, true)}},
		"cluster not a label":     one(ScopeClusterSetProject{Project: "p", At: at, Clusters: pairs("l", "Prod")}),
		"location not a label":    one(ScopeClusterSetProject{Project: "p", At: at, Clusters: pairs("us.central1", "c")}),
		"empty cluster name":      one(ScopeClusterSetProject{Project: "p", At: at, Clusters: pairs("l", "")}),
		"pair of one":             one(ScopeClusterSetProject{Project: "p", At: at, Clusters: [][]string{{"l"}}}),
		"pair of three":           one(ScopeClusterSetProject{Project: "p", At: at, Clusters: [][]string{{"l", "c", "x"}}}),
		"duplicate cluster":       one(ScopeClusterSetProject{Project: "p", At: at, Clusters: pairs("l", "c", "l", "c")}),
		"complete with no at":     one(ScopeClusterSetProject{Project: "p", Complete: true, Clusters: pairs("l", "c")}),
		"complete, empty, no at":  one(ScopeClusterSetProject{Project: "p", Complete: true, Clusters: [][]string{}}),
		"clusters with no at":     one(ScopeClusterSetProject{Project: "p", Clusters: pairs("l", "c")}),
		"at not a time":           one(ScopeClusterSetProject{Project: "p", At: "yesterday", Clusters: pairs("l", "c")}),
		"at with an offset":       one(ScopeClusterSetProject{Project: "p", At: "2026-12-18T10:00:00+00:00", Clusters: pairs("l", "c")}),
		"at with fractions":       one(ScopeClusterSetProject{Project: "p", At: "2026-12-18T10:00:00.5Z", Clusters: pairs("l", "c")}),
		"not carried and listed":  {Projects: []ScopeClusterSetProject{csProject("p", 1, true)}, NotCarried: []string{"p"}},
		"not carried twice":       {NotCarried: []string{"q", "q"}},
		"not carried not a label": {NotCarried: []string{"Q_1"}},
		"past the cluster cap":    one(csProject("p", ScopeClusterSetMaxClusters+1, false)),
	} {
		if _, err := ScopeClusterSetPart(s); err == nil {
			t.Errorf("%s: ScopeClusterSetPart accepted it", name)
		}
		raw, _ := json.Marshal(map[string]ScopeClusterSet{"scopeClusterSet": s})
		if _, ok, err := ScopeClusterSetOf([]Part{{Kind: "data", Data: raw}}); !ok || err == nil {
			t.Errorf("%s: ScopeClusterSetOf = ok %v err %v, want found and refused", name, ok, err)
		}
	}
	for name, raw := range map[string]string{
		"no projects list":      `{"scopeClusterSet":{"notCarried":[]}}`,
		"a project no list":     `{"scopeClusterSet":{"projects":[{"project":"p","complete":false}]}}`,
		"not an object":         `{"scopeClusterSet":[1,2]}`,
		"complete not bool":     `{"scopeClusterSet":{"projects":[{"project":"p","at":"2026-12-18T10:00:00Z","complete":"yes","clusters":[]}]}}`,
		"pair not strings":      `{"scopeClusterSet":{"projects":[{"project":"p","at":"2026-12-18T10:00:00Z","complete":false,"clusters":[["l",5]]}]}}`,
		"past the byte cap":     `{"scopeClusterSet":{"projects":[],"pad":"` + strings.Repeat("x", ScopeClusterSetMaxBytes) + `"}}`,
		"another key beside it": `{"scopeClusterSet":{"projects":[]} , "scopeClusterSet2":1}`,
	} {
		_, ok, err := ScopeClusterSetOf([]Part{{Kind: "data", Data: json.RawMessage(raw)}})
		if name == "another key beside it" {
			// Another key beside the set is a different part's business: the
			// set is still read (a reader selects by its own key).
			if !ok || err != nil {
				t.Errorf("%s: ok %v err %v, want read", name, ok, err)
			}
			continue
		}
		if !ok || err == nil {
			t.Errorf("%s: ScopeClusterSetOf = ok %v err %v, want found and refused", name, ok, err)
		}
	}
}

// TestScopeClusterSetClusterCap: NewScopeClusterSet carries projects whole,
// in order, up to ScopeClusterSetMaxClusters: exactly the cap fits, and a
// project that would pass it goes to notCarried with none of its clusters
// listed, while a later one that still fits is carried.
func TestScopeClusterSetClusterCap(t *testing.T) {
	t.Parallel()
	q := ScopeClusterSetMaxClusters / 4
	exact := []ScopeClusterSetProject{csProject("p1", q, true), csProject("p2", q, true), csProject("p3", q, true), csProject("p4", ScopeClusterSetMaxClusters-3*q, false)}
	s, err := NewScopeClusterSet(false, exact)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(s.Projects, exact) || len(s.NotCarried) != 0 {
		t.Fatalf("exactly %d clusters: carried %d projects, not carried %v; want all four", ScopeClusterSetMaxClusters, len(s.Projects), s.NotCarried)
	}
	if _, err := ScopeClusterSetPart(s); err != nil {
		t.Fatalf("the set at the cap is refused: %v", err)
	}

	over := []ScopeClusterSetProject{csProject("p1", q, true), csProject("p2", q, true), csProject("p3", q, true), csProject("p4", ScopeClusterSetMaxClusters-3*q+1, true)}
	s, err = NewScopeClusterSet(false, over)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(s.Projects, over[:3]) || !reflect.DeepEqual(s.NotCarried, []string{"p4"}) {
		t.Fatalf("one past the cap: carried %d projects, not carried %v; want p1-p3 and p4 not carried", len(s.Projects), s.NotCarried)
	}

	gap := []ScopeClusterSetProject{csProject("p1", 1000, true), csProject("p2", 25, true), csProject("p3", 24, true)}
	s, err = NewScopeClusterSet(true, gap)
	if err != nil {
		t.Fatal(err)
	}
	if !s.Unknown || len(s.Projects) != 2 || s.Projects[0].Project != "p1" || s.Projects[1].Project != "p3" || !reflect.DeepEqual(s.NotCarried, []string{"p2"}) {
		t.Fatalf("a project past the cap between two that fit: %+v projects, not carried %v", len(s.Projects), s.NotCarried)
	}
	if _, err := ScopeClusterSetPart(s); err != nil {
		t.Fatalf("the packed set is refused: %v", err)
	}
}

// TestScopeClusterSetByteCap: likewise for ScopeClusterSetMaxBytes, the
// encoded set (the part's value, as ScopeClustersMaxBytes measures it): a set
// that encodes to exactly the cap is carried whole, and one byte more puts
// the last project in notCarried.
func TestScopeClusterSetByteCap(t *testing.T) {
	t.Parallel()
	name := func(i, width int) string {
		n := fmt.Sprintf("p%05d-", i)
		return n + strings.Repeat("a", width-len(n))
	}
	// Projects with no listing are the cheapest way to fill bytes: many
	// projects, no clusters, so the cluster cap never decides.
	build := func(k, lastWidth int) []ScopeClusterSetProject {
		out := make([]ScopeClusterSetProject, 0, k+1)
		for i := range k {
			out = append(out, ScopeClusterSetProject{Project: name(i, 63), Clusters: [][]string{}})
		}
		return append(out, ScopeClusterSetProject{Project: name(k, lastWidth), Clusters: [][]string{}})
	}
	// The size is the set as NewScopeClusterSet builds it, marker included.
	size := func(projects []ScopeClusterSetProject) int {
		raw, err := json.Marshal(ScopeClusterSet{ExcludedNamed: true, Projects: projects})
		if err != nil {
			t.Fatal(err)
		}
		return len(raw)
	}
	// Find k full-width projects and a last name width that land on the cap.
	k, width := 0, 0
	for k = ScopeClusterSetMaxBytes / 109; k > 0; k-- {
		width = 7 + ScopeClusterSetMaxBytes - size(build(k, 7))
		if width >= 7 && width <= 63 {
			break
		}
	}
	exact := build(k, width)
	if got := size(exact); got != ScopeClusterSetMaxBytes {
		t.Fatalf("test setup: %d bytes, want %d", got, ScopeClusterSetMaxBytes)
	}
	s, err := NewScopeClusterSet(false, exact)
	if err != nil {
		t.Fatal(err)
	}
	if len(s.Projects) != len(exact) || len(s.NotCarried) != 0 {
		t.Fatalf("exactly %d bytes: carried %d of %d, not carried %v", ScopeClusterSetMaxBytes, len(s.Projects), len(exact), s.NotCarried)
	}
	if _, err := ScopeClusterSetPart(s); err != nil {
		t.Fatalf("the set at the byte cap is refused: %v", err)
	}

	over := build(k, width+1)
	s, err = NewScopeClusterSet(false, over)
	if err != nil {
		t.Fatal(err)
	}
	last := over[len(over)-1].Project
	if len(s.Projects) != len(over)-1 || !reflect.DeepEqual(s.NotCarried, []string{last}) {
		t.Fatalf("one byte over: carried %d of %d, not carried %v; want the last, %s, not carried", len(s.Projects), len(over), s.NotCarried, last)
	}
	if _, err := ScopeClusterSetPart(s); err != nil {
		t.Fatalf("the packed set is refused: %v", err)
	}
	// Written by hand past the cap, the set is refused both ways.
	if _, err := ScopeClusterSetPart(ScopeClusterSet{ExcludedNamed: true, Projects: over}); err == nil {
		t.Fatal("a set past the byte cap was accepted")
	}
}

// TestScopeClusterSetOlderReadersSkipIt: a reader of the parts that came
// before it selects by its own wrapped key, so the set beside a page and a
// targets list costs neither of them anything, and a set alone reads as no
// page and no targets.
func TestScopeClusterSetOlderReadersSkipIt(t *testing.T) {
	t.Parallel()
	set, err := ScopeClusterSetPart(ScopeClusterSet{Projects: []ScopeClusterSetProject{csProject("team-a", 2, true)}, NotCarried: []string{"team-b"}})
	if err != nil {
		t.Fatal(err)
	}
	pageWant := ScopeClusters{Count: 1, Clusters: []ScopeCluster{{Project: "team-a", Location: "us-central1", Cluster: "c-0000"}}}
	page, err := ScopeClustersPart(pageWant)
	if err != nil {
		t.Fatal(err)
	}
	if got, ok, err := ScopeClustersOf([]Part{set, page}); err != nil || !ok || !reflect.DeepEqual(got, pageWant) {
		t.Fatalf("the page beside a set: %+v %v %v", got, ok, err)
	}
	if _, ok, err := ScopeClustersOf([]Part{set}); ok || err != nil {
		t.Fatalf("a set alone read as a page: ok %v err %v", ok, err)
	}
	if _, ok, err := DelegateTargetsOf([]Part{set}); ok || err != nil {
		t.Fatalf("a set alone read as targets: ok %v err %v", ok, err)
	}
	// And the other way: a page is not a set.
	if _, ok, err := ScopeClusterSetOf([]Part{page}); ok || err != nil {
		t.Fatalf("a page read as a set: ok %v err %v", ok, err)
	}
}

// TestPackScopeClusterSetPartValidatesOnce: packing a set into its part
// validates it once, where NewScopeClusterSet and then ScopeClusterSetPart
// validate it twice, and gives the same bytes. ScopeClusterSetPart still
// validates a set built any other way (TestScopeClusterSetRefusals).
//
// It runs on its own, not in parallel, so no other test validates while the
// hook counts (parallel tests wait for the sequential ones).
func TestPackScopeClusterSetPartValidatesOnce(t *testing.T) {
	t.Setenv(swapsPackageStateEnv, "1")
	projects := []ScopeClusterSetProject{csProject("p1", 3, true), csProject("p2", ScopeClusterSetMaxClusters, false), csProject("p3", 1, false)}
	set, err := NewScopeClusterSet(true, projects)
	if err != nil {
		t.Fatal(err)
	}
	want, err := ScopeClusterSetPart(set)
	if err != nil {
		t.Fatal(err)
	}
	validations := 0
	onValidateScopeClusterSet = func() { validations++ }
	got, err := PackScopeClusterSetPart(true, projects)
	onValidateScopeClusterSet = nil
	if err != nil {
		t.Fatal(err)
	}
	if validations != 1 {
		t.Fatalf("packing the part validated the set %d times, want once", validations)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("packed part =\n%s\nwant\n%s", got.Data, want.Data)
	}
	if _, err := PackScopeClusterSetPart(false, []ScopeClusterSetProject{csProject("q", 1, true), csProject("p", 1, true)}); err == nil {
		t.Fatal("a set out of project order was packed")
	}
}

// TestScopeClusterSetPartReadsBackAProjectWithNilClusters: a project built
// with no clusters slice is carried as an empty list, so the reader takes back
// every part the writer accepts, and the caller's slice is left as it was.
func TestScopeClusterSetPartReadsBackAProjectWithNilClusters(t *testing.T) {
	t.Parallel()
	set := ScopeClusterSet{Projects: []ScopeClusterSetProject{{Project: "team-d"}}}
	part, err := ScopeClusterSetPart(set)
	if err != nil {
		t.Fatal(err)
	}
	got, ok, err := ScopeClusterSetOf([]Part{part})
	if err != nil || !ok {
		t.Fatalf("ScopeClusterSetOf = %v, %v; want the set back", ok, err)
	}
	if len(got.Projects) != 1 || got.Projects[0].Project != "team-d" || got.Projects[0].Clusters == nil || len(got.Projects[0].Clusters) != 0 {
		t.Errorf("read back %+v, want team-d with an empty clusters list", got.Projects)
	}
	if set.Projects[0].Clusters != nil {
		t.Errorf("the caller's project now has clusters %v, want it untouched", set.Projects[0].Clusters)
	}
}

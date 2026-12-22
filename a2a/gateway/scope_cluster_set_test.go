package gateway

import (
	"encoding/json"
	"log/slog"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// scBuildView is the page and the cluster set for decl and doc under a
// parent at parentScope (the install's scope when empty), as one build.
func scBuildView(decl *scopeDeclaration, doc *resolvedScope, now time.Time, parentScope capability.Scope) scopeClustersView {
	if parentScope == "" {
		parentScope = capability.NamespaceScope("kubeagents-system")
	}
	g := scGateway(doc)
	return g.buildScopeViewFor(decl, doc, parentScope, g.cfg.DelegationWidthMax, now)
}

// setEntry is a set entry for project at at, complete or not, with clusters
// as location, name, location, name, ...
func setEntry(project, at string, complete bool, clusters ...string) lib.ScopeClusterSetProject {
	e := lib.ScopeClusterSetProject{Project: project, At: at, Complete: complete, Clusters: [][]string{}}
	for i := 0; i+1 < len(clusters); i += 2 {
		e.Clusters = append(e.Clusters, []string{clusters[i], clusters[i+1]})
	}
	return e
}

// withExcluded is e with excluded as location, name, location, name, ...
func withExcluded(e lib.ScopeClusterSetProject, excluded ...string) lib.ScopeClusterSetProject {
	for i := 0; i+1 < len(excluded); i += 2 {
		e.Excluded = append(e.Excluded, []string{excluded[i], excluded[i+1]})
	}
	return e
}

// TestResolvedClustersEntryReadsCompleteness: the publisher's `complete`
// and `missingLocations` (#10388) are read beside `at` and `clusters`.
// Only a literal `complete: true` with no `missingLocations` is complete;
// an absent, malformed or false key, or a true one that also names missing
// locations, reads as not complete, and the entry is still read whole.
func TestResolvedClustersEntryReadsCompleteness(t *testing.T) {
	t.Parallel()
	const base = `"at":"2026-12-18T10:00:00Z","clusters":[["us-central1","a"]]`
	for _, tc := range []struct {
		name     string
		raw      string
		complete bool
		missing  []string
	}{
		{"complete", `{` + base + `,"complete":true}`, true, nil},
		{"no key (a publisher before #10389)", `{` + base + `}`, false, nil},
		{"a string", `{` + base + `,"complete":"true"}`, false, nil},
		{"a number", `{` + base + `,"complete":1}`, false, nil},
		{"null", `{` + base + `,"complete":null}`, false, nil},
		{"false with missing locations", `{` + base + `,"complete":false,"missingLocations":["us-east1","us-west1-b"]}`, false, []string{"us-east1", "us-west1-b"}},
		{"false, locations unknown", `{` + base + `,"complete":false,"missingLocations":[]}`, false, []string{}},
		{"true but naming missing locations", `{` + base + `,"complete":true,"missingLocations":["us-east1"]}`, false, []string{"us-east1"}},
		{"true with a malformed missing list", `{` + base + `,"complete":true,"missingLocations":"us-east1"}`, false, nil},
		// #10389's publisher omits missingLocations on a complete listing, and
		// its _clean_clusters drops a pair that isn't well formed, so a true
		// beside any missingLocations, even an empty or null one, is not
		// complete.
		{"true with an empty missing list", `{` + base + `,"complete":true,"missingLocations":[]}`, false, []string{}},
		{"true with a null missing list", `{` + base + `,"complete":true,"missingLocations":null}`, false, nil},
	} {
		e, ok := resolvedClustersEntry(json.RawMessage(tc.raw))
		if !ok {
			t.Errorf("%s: the entry was not read", tc.name)
			continue
		}
		if e.At != "2026-12-18T10:00:00Z" || !reflect.DeepEqual(e.Clusters, [][]string{{"us-central1", "a"}}) {
			t.Errorf("%s: at %q clusters %v, want the entry's own", tc.name, e.At, e.Clusters)
		}
		if e.Complete != tc.complete || !reflect.DeepEqual(e.MissingLocations, tc.missing) {
			t.Errorf("%s: complete %v missing %#v, want %v %#v", tc.name, e.Complete, e.MissingLocations, tc.complete, tc.missing)
		}
	}
}

// scCompletenessDocument is scTestDocument with a clusters map that carries
// the publisher's completeness keys, one project per case.
func scCompletenessDocument(t *testing.T, decl *scopeDeclaration, now time.Time) (*resolvedScope, map[string]string) {
	t.Helper()
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	stamp := now.UTC().Format(time.RFC3339)
	for _, id := range []string{"member-d", "member-e", "member-f", "member-g", "member-h"} {
		doc.Projects = append(doc.Projects, resolvedRow{ID: id, Via: []string{"folders/123"}, Outcome: "ok", ConfirmedAt: stamp})
	}
	at := map[string]string{
		"fresh":  stamp,
		"inside": now.Add(-20 * time.Minute).UTC().Format(time.RFC3339),
		"stale":  now.Add(-3 * time.Hour).UTC().Format(time.RFC3339),
		"future": now.Add(time.Hour).UTC().Format(time.RFC3339),
	}
	doc.Clusters = json.RawMessage(`{
		"member-a": {"at": "` + at["fresh"] + `", "clusters": [["us-central1", "a2"], ["us-central1", "a1"]], "complete": true},
		"member-b": {"at": "` + at["inside"] + `", "clusters": [["us-east1", "dropped"], ["us-east1", "keep"]], "complete": true},
		"member-c": {"at": "` + at["fresh"] + `", "clusters": [["us-east1", "c1"]]},
		"member-d": {"at": "` + at["fresh"] + `", "clusters": [["us-east1", "d1"]], "complete": "true"},
		"member-e": {"at": "` + at["fresh"] + `", "clusters": [["us-east1", "e1"]], "complete": false, "missingLocations": ["us-west1"]},
		"member-f": {"at": "` + at["stale"] + `", "clusters": [["us-east1", "f1"]], "complete": true},
		"member-g": {"at": "` + at["future"] + `", "clusters": [["us-east1", "g1"]], "complete": true},
		"member-h": {"at": "` + at["fresh"] + `", "clusters": [], "complete": true},
		"member-denied": {"at": "` + at["fresh"] + `", "clusters": [["us-east1", "y"]], "complete": true},
		"legacy-old": {"at": "` + at["fresh"] + `", "clusters": [["us-east1", "x"]], "complete": true}
	}`)
	return doc, at
}

// TestScopeClusterSetIsCompleteOnlyWhenListedCompleteFreshAndAdmitted: a
// project is complete in the set only when its entry says complete, its
// `at` is inside the resolved scope's bound and not ahead of the clock, and
// the scope admits it for the parent. Each failure leaves it not complete
// with its clusters still listed; a project the scope doesn't admit isn't in
// the set at all, as it isn't on the page.
func TestScopeClusterSetIsCompleteOnlyWhenListedCompleteFreshAndAdmitted(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc, at := scCompletenessDocument(t, decl, now)
	got := scBuildView(decl, doc, now, "")
	want := []lib.ScopeClusterSetProject{
		// Declared, but no listing carries it: listed, not complete.
		setEntry("explicit-a", "", false),
		setEntry("member-a", at["fresh"], true, "us-central1", "a1", "us-central1", "a2"),
		// Twenty minutes old is inside the bound; the excluded cluster is
		// dropped, named in excluded, and costs nothing.
		withExcluded(setEntry("member-b", at["inside"], true, "us-east1", "keep"), "us-east1", "dropped"),
		setEntry("member-c", at["fresh"], false, "us-east1", "c1"),
		setEntry("member-d", at["fresh"], false, "us-east1", "d1"),
		setEntry("member-e", at["fresh"], false, "us-east1", "e1"),
		setEntry("member-f", at["stale"], false, "us-east1", "f1"),
		setEntry("member-g", at["future"], false, "us-east1", "g1"),
		// A complete listing of no clusters is complete.
		setEntry("member-h", at["fresh"], true),
		setEntry(scTestManagement, "", false),
	}
	if got.setUnknown || !reflect.DeepEqual(got.set, want) {
		t.Fatalf("the set (unknown %v) =\n%+v\nwant\n%+v", got.setUnknown, got.set, want)
	}
	set, err := lib.NewScopeClusterSet(got.setUnknown, got.set)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := lib.ScopeClusterSetPart(set); err != nil {
		t.Fatalf("the set's part is refused: %v", err)
	}

	// Under a parent whose scope holds only part of a project, the clusters
	// it holds are listed and the project can't be complete.
	located := capability.Scope(scopeKindProject + "/member-a/" + scopeKindLocation + "/us-central1")
	got = scBuildView(decl, doc, now, located)
	if want := []lib.ScopeClusterSetProject{setEntry("member-a", at["fresh"], false, "us-central1", "a1", "us-central1", "a2")}; !reflect.DeepEqual(got.set, want) {
		t.Fatalf("a location-scoped parent's set =\n%+v\nwant\n%+v", got.set, want)
	}
	// A project-scoped parent holds the project whole.
	got = scBuildView(decl, doc, now, capability.Scope(scopeKindProject+"/member-a"))
	if want := []lib.ScopeClusterSetProject{setEntry("member-a", at["fresh"], true, "us-central1", "a1", "us-central1", "a2")}; !reflect.DeepEqual(got.set, want) {
		t.Fatalf("a project-scoped parent's set =\n%+v\nwant\n%+v", got.set, want)
	}
	// A document past the bound admits no member, so nothing is complete.
	late := now.Add(3 * time.Hour)
	for _, e := range scBuildView(decl, doc, late, "").set {
		if e.Complete {
			t.Fatalf("three hours on, %s still reads complete", e.Project)
		}
	}
}

// TestScopeClusterSetFromAPublisherThatDoesNotSayIsNeverComplete: main's
// publisher writes no `complete` (a reader first), so every project reads
// as not complete, with its clusters still listed.
func TestScopeClusterSetFromAPublisherThatDoesNotSayIsNeverComplete(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, true))
	got := scBuildView(decl, doc, now, "")
	if got.setUnknown || len(got.set) == 0 {
		t.Fatalf("a main-era document's set: unknown %v, %d projects", got.setUnknown, len(got.set))
	}
	listed := 0
	for _, e := range got.set {
		if e.Complete {
			t.Fatalf("%s reads complete with no complete key: %+v", e.Project, e)
		}
		listed += len(e.Clusters)
	}
	if listed != got.page.Count {
		t.Fatalf("the set lists %d clusters, the page counts %d", listed, got.page.Count)
	}
}

// TestScopeClusterSetDropsExcludedClustersAsThePageDoes: a cluster
// exclude.clusters names is on neither the page nor the set's clusters, and
// the rest of its project is on both; the set names it in the project's
// excluded instead.
func TestScopeClusterSetDropsExcludedClustersAsThePageDoes(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, true))
	got := scBuildView(decl, doc, now, "")
	i := slices.IndexFunc(got.set, func(e lib.ScopeClusterSetProject) bool { return e.Project == "member-b" })
	if i < 0 || !reflect.DeepEqual(got.set[i].Clusters, [][]string{{"us-east1", "keep"}}) {
		t.Fatalf("member-b in the set = %+v, want only keep", got.set)
	}
	if !reflect.DeepEqual(got.set[i].Excluded, [][]string{{"us-east1", "dropped"}}) {
		t.Fatalf("member-b's excluded = %v, want dropped", got.set[i].Excluded)
	}
	for _, e := range got.set {
		if e.Project != "member-b" && e.Excluded != nil {
			t.Fatalf("%s names excluded clusters %v; exclude.clusters names none of its", e.Project, e.Excluded)
		}
	}
}

// TestScopeClusterSetExcludedClustersKeepTheProjectComplete: a project
// whose listing carries an excluded cluster stays complete, names it once in
// excluded however often the listing does, sorted, and the set's part is
// accepted. A listed pair exclude.clusters names that isn't a subject token
// can't be named in excluded, so the project isn't complete; a parent whose
// scope holds only part of the project gets no excluded pair outside it.
func TestScopeClusterSetExcludedClustersKeepTheProjectComplete(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, `{"present":true,"folders":["123"],"exclude":{"clusters":[`+
		`{"projectId":"member-a","location":"us-east1","clusterName":"old"},`+
		`{"projectId":"member-a","location":"us-central1","clusterName":"older"},`+
		`{"projectId":"member-b","location":"us-east1","clusterName":"Bad_Name"}]}}`)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	stamp := now.UTC().Format(time.RFC3339)
	doc.Clusters = json.RawMessage(`{
		"member-a": {"at": "` + stamp + `", "clusters": [["us-east1", "old"], ["us-central1", "a1"], ["us-east1", "old"], ["us-central1", "older"]], "complete": true},
		"member-b": {"at": "` + stamp + `", "clusters": [["us-east1", "Bad_Name"], ["us-east1", "b1"]], "complete": true}
	}`)
	got := scBuildView(decl, doc, now, "")
	want := []lib.ScopeClusterSetProject{
		withExcluded(setEntry("member-a", stamp, true, "us-central1", "a1"), "us-central1", "older", "us-east1", "old"),
		setEntry("member-b", stamp, false, "us-east1", "b1"),
	}
	var listed []lib.ScopeClusterSetProject
	for _, e := range got.set {
		if e.Project == "member-a" || e.Project == "member-b" {
			listed = append(listed, e)
		}
	}
	if !reflect.DeepEqual(listed, want) {
		t.Fatalf("the set =\n%+v\nwant\n%+v", listed, want)
	}
	set, err := lib.NewScopeClusterSet(got.setUnknown, got.set)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := lib.ScopeClusterSetPart(set); err != nil {
		t.Fatalf("the set's part is refused: %v", err)
	}
	located := capability.Scope(scopeKindProject + "/member-a/" + scopeKindLocation + "/us-central1")
	got = scBuildView(decl, doc, now, located)
	if want := []lib.ScopeClusterSetProject{withExcluded(setEntry("member-a", stamp, false, "us-central1", "a1"), "us-central1", "older")}; !reflect.DeepEqual(got.set, want) {
		t.Fatalf("a location-scoped parent's set =\n%+v\nwant\n%+v", got.set, want)
	}
}

// setClusters is every cluster a set lists, as page entries.
func setClusters(entries []lib.ScopeClusterSetProject) []lib.ScopeCluster {
	var out []lib.ScopeCluster
	for _, e := range entries {
		for _, c := range e.Clusters {
			out = append(out, lib.ScopeCluster{Project: e.Project, Location: c[0], Cluster: c[1]})
		}
	}
	return out
}

// TestScopeClusterSetEqualsThePageOrIsASupersetWhenItIsCut: for a fleet that
// fits one page the set lists exactly the page's clusters, in the same order;
// when the page is cut at the delegation width the set lists every cluster
// the page counts, the page's among them.
func TestScopeClusterSetEqualsThePageOrIsASupersetWhenItIsCut(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, true))
	whole := scBuildView(decl, doc, now, "")
	if whole.page.Truncated {
		t.Fatalf("test setup: the page is cut: %+v", whole.page)
	}
	if got := setClusters(whole.set); !reflect.DeepEqual(got, whole.page.Clusters) {
		t.Fatalf("a small fleet: the set's clusters\n%+v\nwant the page's\n%+v", got, whole.page.Clusters)
	}

	g := scGateway(doc)
	g.cfg.DelegationWidthMax = 2
	cut := g.buildScopeViewFor(decl, doc, capability.NamespaceScope("kubeagents-system"), g.cfg.DelegationWidthMax, now)
	if !cut.page.Truncated || len(cut.page.Clusters) != 2 {
		t.Fatalf("test setup: a page of width 2: %+v", cut.page)
	}
	all := setClusters(cut.set)
	if len(all) != cut.page.Count {
		t.Fatalf("a cut page: the set lists %d clusters, the page counts %d", len(all), cut.page.Count)
	}
	for _, c := range cut.page.Clusters {
		if !slices.Contains(all, c) {
			t.Fatalf("the page's %+v is not in the set %+v", c, all)
		}
	}
}

// TestScopeClusterSetUnknownCases: no listing at all gives an unknown set
// whose projects in scope are listed with no clusters, not complete; an
// unbounded scope is unknown and names no unlisted project, as the page
// does; a parent scoped to one cluster gets an empty unknown set; a parent
// the delegation refuses gets an empty, known set beside its empty page.
func TestScopeClusterSetUnknownCases(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()

	bare := scBuildView(decl, scParseDoc(t, scTestDocument(t, decl, now, false)), now, "")
	if !bare.setUnknown {
		t.Fatal("no listing: the set is not unknown")
	}
	var names []string
	for _, e := range bare.set {
		if e.Complete || len(e.Clusters) != 0 || e.At != "" {
			t.Fatalf("no listing: %+v carries a listing", e)
		}
		names = append(names, e.Project)
	}
	if want := []string{"explicit-a", "member-a", "member-b", "member-c", scTestManagement}; !reflect.DeepEqual(names, want) {
		t.Fatalf("no listing: the set names %v, want %v", names, want)
	}

	unbounded := scopeFrom(t, `{"present":false}`)
	got := scBuildView(unbounded, scParseDoc(t, scTestDocument(t, decl, now, true)), now, "")
	if !got.setUnknown || slices.ContainsFunc(got.set, func(e lib.ScopeClusterSetProject) bool { return len(e.Clusters) == 0 }) {
		t.Fatalf("an unbounded scope: unknown %v set %+v", got.setUnknown, got.set)
	}

	scoped := scBuildView(decl, scParseDoc(t, scTestDocument(t, decl, now, true)), now,
		clusterTarget{Project: "member-a", Location: "us-central1", Cluster: "a1"}.scope())
	if !scoped.setUnknown || len(scoped.set) != 0 {
		t.Fatalf("a cluster-scoped parent: unknown %v set %+v, want an empty unknown set", scoped.setUnknown, scoped.set)
	}

	g := scGateway(nil)
	g.cfg.ScopeFile = t.TempDir() + "/absent.json"
	requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
	refused := g.profileScopeView(TaskRef{Addressee: "chat", Tier: string(capability.TierRead), Scope: installScope, Requester: &requester}, "task-1")
	if refused.setUnknown || len(refused.set) != 0 {
		t.Fatalf("no scope file: unknown %v set %+v, want an empty known set", refused.setUnknown, refused.set)
	}
}

// TestTheScopeClusterSetRidesWithThePage: a delegating profile's scheduled
// run carries the set beside its page, built from the same listing, and the
// set holds the page's clusters and the rest the page counts.
func TestTheScopeClusterSetRidesWithThePage(t *testing.T) {
	t.Parallel()
	tr := startScopeClustersRig(t, true)
	origin, _ := startScheduledParent(t, tr)
	parts := messageParts(t, &origin)
	page := scopeClustersOn(t, &origin)
	set, ok, err := lib.ScopeClusterSetOf(parts)
	if !ok || err != nil {
		t.Fatalf("scopeClusterSet part: found=%v err=%v", ok, err)
	}
	if set.Unknown || len(set.NotCarried) != 0 {
		t.Fatalf("the set: %+v", set)
	}
	if !set.ExcludedNamed {
		t.Fatal("the set doesn't say it names each project's excluded clusters (excludedNamed)")
	}
	all := setClusters(set.Projects)
	if len(all) != page.Count {
		t.Fatalf("the set lists %d clusters, the page counts %d", len(all), page.Count)
	}
	for _, c := range page.Clusters {
		if !slices.Contains(all, c) {
			t.Fatalf("the page's %+v is not in the set %+v", c, all)
		}
	}
	for _, e := range set.Projects {
		if e.Complete {
			t.Fatalf("%s reads complete from a publisher that writes no complete", e.Project)
		}
	}
}

// TestASessionTurnCarriesNoScopeClusterSet: a session turn carries its
// delegateTargets but no page, so no set either: the set goes only where
// the page goes.
func TestASessionTurnCarriesNoScopeClusterSet(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.g.profiles.put("e2e5", &lib.AgentCard{Name: "e2e5", Description: "reads one cluster"})
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/t-cs", Kind: "group", AuthorID: "1001", MessageID: "cs-1", Text: "use e2e5"}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	origin := r.awaitTask(t, spawn.calls()[0].Session)
	parts := messageParts(t, origin)
	if _, ok, _ := lib.DelegateTargetsOf(parts); !ok {
		t.Fatal("precondition: the session turn carries no delegateTargets")
	}
	if _, ok, _ := lib.ScopeClustersOf(parts); ok {
		t.Fatal("precondition: the session turn carries a page")
	}
	if _, ok, _ := lib.ScopeClusterSetOf(parts); ok {
		t.Fatal("a session turn with no page carries a scopeClusterSet")
	}
}

// TestScopeClusterSetEntryWhoseAtDoesNotRoundTripIsUnlisted: the gateway's
// reader takes an `at` with fractional seconds (Go's parse allows them), the
// part's validator doesn't. Such an entry reads in the set as a project no
// listing carries (no `at`, no clusters, not complete), and the rest of the
// set stands, complete where it qualifies.
func TestScopeClusterSetEntryWhoseAtDoesNotRoundTripIsUnlisted(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now().Truncate(time.Second)
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	stamp := now.UTC().Format(time.RFC3339)
	fractional := strings.TrimSuffix(stamp, "Z") + ".5Z"
	doc.Clusters = json.RawMessage(`{
		"member-a": {"at": "` + fractional + `", "clusters": [["us-central1", "a1"]], "complete": true},
		"member-b": {"at": "` + stamp + `", "clusters": [["us-east1", "keep"]], "complete": true}
	}`)
	got := scBuildView(decl, doc, now, "")
	want := []lib.ScopeClusterSetProject{
		setEntry("explicit-a", "", false),
		setEntry("member-a", "", false),
		setEntry("member-b", stamp, true, "us-east1", "keep"),
		setEntry("member-c", "", false),
		setEntry(scTestManagement, "", false),
	}
	if !reflect.DeepEqual(got.set, want) {
		t.Fatalf("the set =\n%+v\nwant\n%+v", got.set, want)
	}
	if _, err := lib.PackScopeClusterSetPart(got.setUnknown, got.set); err != nil {
		t.Fatalf("one bad at cost the whole set: %v", err)
	}
}

// TestScopeClusterSetFreshnessAndSkewEdges: a listing exactly the bound old
// is complete and one second older isn't; one exactly the skew allowance
// ahead of the clock is complete and one second further isn't.
func TestScopeClusterSetFreshnessAndSkewEdges(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now().Truncate(time.Second)
	bound := resolvedScopeBound(scopeMaxProjects(decl))
	for _, tc := range []struct {
		name     string
		at       time.Time
		complete bool
	}{
		{"exactly the bound old", now.Add(-bound), true},
		{"a second past the bound", now.Add(-bound - time.Second), false},
		{"exactly the skew ahead", now.Add(resolvedScopeClockSkew), true},
		{"a second past the skew", now.Add(resolvedScopeClockSkew + time.Second), false},
	} {
		doc := scParseDoc(t, scTestDocument(t, decl, now, false))
		doc.Clusters = json.RawMessage(`{"member-a": {"at": "` + tc.at.UTC().Format(time.RFC3339) + `", "clusters": [["us-central1", "a1"]], "complete": true}}`)
		got := scBuildView(decl, doc, now, "")
		i := slices.IndexFunc(got.set, func(e lib.ScopeClusterSetProject) bool { return e.Project == "member-a" })
		if i < 0 || got.set[i].Complete != tc.complete || len(got.set[i].Clusters) != 1 {
			t.Errorf("%s: member-a in the set = %+v, want complete %v with its cluster", tc.name, got.set, tc.complete)
		}
	}
}

// TestAScopeClusterSetThatCantBeBuiltCostsOnlyTheSet: a set the part refuses
// is left off and logged, and the page still goes.
func TestAScopeClusterSetThatCantBeBuiltCostsOnlyTheSet(t *testing.T) {
	t.Parallel()
	logs := &lockedBuffer{}
	g := scGateway(nil)
	g.log = slog.New(slog.NewTextHandler(logs, nil))
	view := scopeClustersView{
		page: lib.ScopeClusters{Count: 1, Clusters: []lib.ScopeCluster{{Project: "member-a", Location: "us-central1", Cluster: "a1"}}},
		// Listed twice: the part refuses it.
		set: []lib.ScopeClusterSetProject{setEntry("member-a", "", false), setEntry("member-a", "", false)},
	}
	parts := g.scopeViewParts(view, TaskRef{}, "task-1")
	if page, ok, err := lib.ScopeClustersOf(parts); !ok || err != nil || !reflect.DeepEqual(page, view.page) {
		t.Fatalf("the page: %+v ok %v err %v, want it attached", page, ok, err)
	}
	if _, ok, _ := lib.ScopeClusterSetOf(parts); ok {
		t.Fatal("a set the part refuses was attached")
	}
	if !strings.Contains(logs.String(), "scope cluster set not attached") {
		t.Fatalf("no warning logged: %s", logs.String())
	}
}

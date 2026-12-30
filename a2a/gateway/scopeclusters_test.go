package gateway

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The install the scope clusters tests run under: a folder whose members the
// publisher lists, one explicit project, the management project, a glob
// exclusion, and one excluded cluster.
const (
	scTestScope = `{"present":true,"projects":["explicit-a"],"folders":["123"],` +
		`"exclude":{"projects":["legacy-*"],"clusters":[{"projectId":"member-b","location":"us-east1","clusterName":"dropped"}]}}`
	scTestManagement = "mgmt-proj"
	scTestWidth      = 3
	scTestConfigMap  = "kubeagents-resolved-scope"
)

// scTestDocument is the resolved scope the publisher would write for
// scTestScope at now: member-a and member-b listed, member-c a member no
// probe has listed, member-denied a row its probe can't read, legacy-old a
// listed project the exclusion drops. The `clusters` map is inline, as tests
// build it; armResolvedScope moves it to the listing ConfigMap as the
// publisher writes it (#10680). withClusters false is the document with no
// listing, as when the publisher wrote none.
func scTestDocument(t *testing.T, decl *scopeDeclaration, now time.Time, withClusters bool) string {
	t.Helper()
	stamp := now.UTC().Format(time.RFC3339)
	older := now.Add(-20 * time.Minute).UTC().Format(time.RFC3339)
	row := func(id, outcome string) map[string]any {
		return map[string]any{"id": id, "via": []string{"folders/123"}, "outcome": outcome, "confirmedAt": stamp}
	}
	doc := map[string]any{
		"v": 1, "resolvedAt": stamp, "memberHash": memberHash(decl), "state": "ok", "excludedProjects": []string{},
		"projects": []any{row("member-a", "ok"), row("member-b", "ok"), row("member-c", "ok"), row("member-denied", "denied"), row("legacy-old", "ok")},
	}
	if withClusters {
		doc["clusters"] = map[string]any{
			"member-a":      map[string]any{"at": stamp, "clusters": [][]string{{"us-central1", "a2"}, {"us-central1", "a1"}, {"europe-west1", "a3"}}},
			"member-b":      map[string]any{"at": older, "clusters": [][]string{{"us-east1", "dropped"}, {"us-east1", "keep"}}},
			"member-denied": map[string]any{"at": stamp, "clusters": [][]string{{"us-east1", "y"}}},
			"legacy-old":    map[string]any{"at": stamp, "clusters": [][]string{{"us-east1", "x"}}},
		}
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// startScopeClustersRig is the trigger rig under scTestScope, reading the
// resolved scope from a ConfigMap that holds scTestDocument, and its listing
// from the listing ConfigMap, through the gateway's own ConfigMap reader.
func startScopeClustersRig(t *testing.T, withClusters bool) *triggerRig {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(scTestScope), 0o600); err != nil {
		t.Fatal(err)
	}
	tr := startTriggerRig(t, func(c *Config) {
		c.ScopeFile = scope
		c.ManagementProject = scTestManagement
		c.DelegationWidthMax = scTestWidth
	})
	decl := scopeFrom(t, scTestScope)
	armResolvedScope(t, tr.g, "kubeagents-system", scTestConfigMap, scTestDocument(t, decl, time.Now(), withClusters))
	return tr
}

// scopeClustersOn is the scopeClusters part on a submission, failing the
// test when there is none.
func scopeClustersOn(t *testing.T, env *lib.Envelope) lib.ScopeClusters {
	t.Helper()
	got, ok, err := lib.ScopeClustersOf(messageParts(t, env))
	if !ok || err != nil {
		t.Fatalf("scopeClusters part: found=%v err=%v", ok, err)
	}
	return got
}

// TestAScheduledRunsScopeClustersAreWhatAClusterChildIsAcceptedFor: a
// scheduled run of a delegating profile carries one page of the clusters the
// resolved scope lists (#6789), and the page is the delegation's own scope
// check: each cluster on it is accepted as a `cluster` child, the excluded
// cluster and the projects the scope refuses are absent, the explicit and
// management projects and the unlisted member are named as listed
// elsewhere, and the count, order and truncation are right.
func TestAScheduledRunsScopeClustersAreWhatAClusterChildIsAcceptedFor(t *testing.T) {
	t.Parallel()
	page := []lib.ScopeCluster{
		{Project: "member-a", Location: "europe-west1", Cluster: "a3"},
		{Project: "member-a", Location: "us-central1", Cluster: "a1"},
		{Project: "member-a", Location: "us-central1", Cluster: "a2"},
	}
	offPage := lib.ScopeCluster{Project: "member-b", Location: "us-east1", Cluster: "keep"}
	refusedOnScope := []lib.ScopeCluster{
		{Project: "member-b", Location: "us-east1", Cluster: "dropped"},
		{Project: "member-denied", Location: "us-east1", Cluster: "y"},
		{Project: "legacy-old", Location: "us-east1", Cluster: "x"},
	}

	t.Run("page", func(t *testing.T) {
		t.Parallel()
		tr := startScopeClustersRig(t, true)
		origin, _ := startScheduledParent(t, tr)
		got := scopeClustersOn(t, &origin)
		want := lib.ScopeClusters{Count: 4, Clusters: page, Truncated: true,
			UnlistedProjects: []string{"explicit-a", "member-c", scTestManagement}, UnlistedCount: 3,
			OldestListing: got.OldestListing}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("the scheduled run's scope clusters =\n%+v\nwant\n%+v", got, want)
		}
		// member-b's listing is the older one, twenty minutes back.
		if at, err := time.Parse(time.RFC3339, got.OldestListing); err != nil || time.Since(at) < 19*time.Minute {
			t.Fatalf("oldest listing = %q, want member-b's, about twenty minutes old", got.OldestListing)
		}
		// The page rides beside the delegateTargets list, whose width it is.
		if targets := targetsOn(t, &origin); targets.WidthMax != scTestWidth || len(got.Clusters) != scTestWidth {
			t.Fatalf("width %d, page %d, want both %d", targets.WidthMax, len(got.Clusters), scTestWidth)
		}
	})

	type delegation struct {
		c      lib.ScopeCluster
		minted bool
	}
	var cases []delegation
	for _, c := range append(slices.Clone(page), offPage) {
		cases = append(cases, delegation{c, true})
	}
	for _, c := range refusedOnScope {
		cases = append(cases, delegation{c, false})
	}
	for _, tc := range cases {
		t.Run(tc.c.Project+"-"+tc.c.Cluster, func(t *testing.T) {
			t.Parallel()
			tr := startScopeClustersRig(t, true)
			origin, parent := startScheduledParent(t, tr)
			ctx := context.Background()
			if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "cluster", "look",
				targetParams(tc.c.Project, tc.c.Location, tc.c.Cluster))); err != nil {
				t.Fatal(err)
			}
			key := "trigger:schedule/kubeagents-system/compliance-audit"
			var end string
			var children int
			waitFor(t, "the delegation's outcome", func() bool {
				rec, _ := tr.g.reg.Get(ctx, key)
				if rec == nil {
					return false
				}
				ref, ok := rec.TaskRefFor(origin.TaskID)
				end, children = ref.DelegationEnd, len(ref.Children)
				return ok && (children > 0 || end != "")
			})
			if minted := children > 0; minted != tc.minted {
				t.Fatalf("delegating to cluster on %+v: minted %v (end %q), want %v", tc.c, minted, end, tc.minted)
			}
		})
	}
}

// TestScopeClustersWithoutTheResolvedScopesMapAreUnknown: a document with no
// cluster listing (the publisher wrote none: over one object's budget, or the
// write refused) gives no count to trust, so the page says unknown and truncated, and every
// project in scope reads as listed elsewhere.
func TestScopeClustersWithoutTheResolvedScopesMapAreUnknown(t *testing.T) {
	t.Parallel()
	tr := startScopeClustersRig(t, false)
	origin, _ := startScheduledParent(t, tr)
	got := scopeClustersOn(t, &origin)
	want := lib.ScopeClusters{Clusters: []lib.ScopeCluster{}, Truncated: true, Unknown: true,
		UnlistedProjects: []string{"explicit-a", "member-a", "member-b", "member-c", scTestManagement}, UnlistedCount: 5}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("scope clusters without the map =\n%+v\nwant\n%+v", got, want)
	}
}

// scGateway is a gateway that reads doc as its resolved scope, with the
// widest page.
func scGateway(doc *resolvedScope) *Gateway {
	return &Gateway{cfg: &Config{Namespace: "kubeagents-system", ManagementProject: scTestManagement,
		DelegationWidthMax: lib.ScopeClustersPageMax, DelegationDepthMax: 3},
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), resolvedScope: &fakeResolvedSource{doc: doc}}
}

// scBuild is the page for decl and doc under a parent at parentScope (the
// install's scope when empty).
func scBuild(decl *scopeDeclaration, doc *resolvedScope, now time.Time, parentScope capability.Scope) lib.ScopeClusters {
	if parentScope == "" {
		parentScope = capability.NamespaceScope("kubeagents-system")
	}
	g := scGateway(doc)
	return g.buildScopeClustersFor(decl, doc, parentScope, g.cfg.DelegationWidthMax, now)
}

// scParseDoc is raw decoded, with its inline `clusters` map (scTestDocument)
// attached as the listing a source attaches (doc.Clusters), which the
// decode itself never reads (#10680).
func scParseDoc(t *testing.T, raw string) *resolvedScope {
	t.Helper()
	var doc resolvedScope
	if err := json.Unmarshal([]byte(raw), &doc); err != nil {
		t.Fatal(err)
	}
	var wire struct {
		Clusters json.RawMessage `json:"clusters"`
	}
	if err := json.Unmarshal([]byte(raw), &wire); err != nil {
		t.Fatal(err)
	}
	doc.Clusters = wire.Clusters
	return &doc
}

// mustPart fails the test when s isn't a valid part.
func mustPart(t *testing.T, s lib.ScopeClusters) {
	t.Helper()
	if _, err := lib.ScopeClustersPart(s); err != nil {
		t.Fatalf("the part %+v is refused: %v", s, err)
	}
}

// TestScopeClustersUnknownCases: a too-large document, an unreadable one,
// and a `clusters` value that isn't a map all read as unknown, and a value
// of the wrong type never costs the admissions the rows decide.
func TestScopeClustersUnknownCases(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	good := scParseDoc(t, scTestDocument(t, decl, now, true))

	tooLarge := *good
	tooLarge.State = "too-large"
	tooLarge.Projects = nil
	notAMap := *good
	notAMap.Clusters = json.RawMessage(`[["us-central1","a1"]]`)
	for name, doc := range map[string]*resolvedScope{"too large": &tooLarge, "unreadable": nil, "not a map": &notAMap} {
		got := scBuild(decl, doc, now, "")
		if !got.Unknown || !got.Truncated || got.Count != 0 {
			t.Errorf("%s: %+v, want unknown, truncated, nothing counted", name, got)
		}
		mustPart(t, got)
	}
	g := scGateway(&notAMap)
	if err := g.checkScope(decl, clusterTarget{Project: "member-a", Location: "l", Cluster: "c"}); err != nil {
		t.Fatalf("a clusters value that isn't a map refused a resolved member: %v", err)
	}
	odd := strings.Replace(scTestDocument(t, decl, now, false), `"v":1`, `"v":1,"clusters":5`, 1)
	if doc := scParseDoc(t, odd); checkResolvedScope(doc, decl, now, clusterTarget{Project: "member-a", Location: "l", Cluster: "c"}) != nil {
		t.Fatal("a clusters value of the wrong type cost a resolved member its admission")
	}
}

// TestScopeClustersSkipsABadEntryAlone: an entry that isn't whole (an `at`
// that isn't the publisher's time, a non-string name, a pair of three, no
// clusters list) is left out on its own, as the publisher's _clean_clusters
// does: the rest of the map still counts, and the project reads as one no
// probe has listed.
func TestScopeClustersSkipsABadEntryAlone(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	stamp := now.UTC().Format(time.RFC3339)
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	for _, id := range []string{"member-d", "member-e", "member-f", "member-g"} {
		doc.Projects = append(doc.Projects, resolvedRow{ID: id, Outcome: "ok", ConfirmedAt: stamp})
	}
	doc.Clusters = json.RawMessage(`{
		"member-a": {"at": "` + stamp + `", "clusters": [["us-central1", "a1"]]},
		"member-b": {"at": "yesterday", "clusters": [["us-east1", "keep"]]},
		"member-c": {"at": "` + stamp + `", "clusters": [["us-east1", 5]]},
		"member-d": {"at": "` + stamp + `", "clusters": [["us-east1", "c", "extra"]]},
		"member-e": {"at": "` + stamp + `"},
		"member-f": {"at": null, "clusters": []},
		"member-g": "not an entry"
	}`)
	got := scBuild(decl, doc, now, "")
	want := lib.ScopeClusters{Count: 1, Clusters: []lib.ScopeCluster{{Project: "member-a", Location: "us-central1", Cluster: "a1"}},
		UnlistedProjects: []string{"explicit-a", "member-b", "member-c", "member-d", "member-e", "member-f", "member-g", scTestManagement},
		UnlistedCount:    8, OldestListing: stamp}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("a map with bad entries =\n%+v\nwant\n%+v", got, want)
	}
	mustPart(t, got)
}

// TestScopeClustersListsAnExplicitProjectTheMapCarries: once the publisher
// lists the explicit and management projects too (the broker scope role's
// clusters-list widening), each is in the clusters map with no member row.
// Their clusters are listed like a member's, and neither is counted unlisted.
func TestScopeClustersListsAnExplicitProjectTheMapCarries(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	stamp := now.UTC().Format(time.RFC3339)
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	doc.Clusters = json.RawMessage(`{
		"explicit-a": {"at": "` + stamp + `", "clusters": [["us-west1", "e1"]]},
		"` + scTestManagement + `": {"at": "` + stamp + `", "clusters": [["us-east4", "m1"]]},
		"member-a": {"at": "` + stamp + `", "clusters": [["us-central1", "a1"]]}
	}`)
	got := scBuild(decl, doc, now, "")
	want := lib.ScopeClusters{Count: 3, Clusters: []lib.ScopeCluster{
		{Project: "explicit-a", Location: "us-west1", Cluster: "e1"},
		{Project: "member-a", Location: "us-central1", Cluster: "a1"},
		{Project: scTestManagement, Location: "us-east4", Cluster: "m1"},
	}, UnlistedProjects: []string{"member-b", "member-c"}, UnlistedCount: 2, OldestListing: stamp}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("a map carrying the explicit and management projects =\n%+v\nwant\n%+v", got, want)
	}
	mustPart(t, got)
}

// TestScopeClustersAgeUnknownForAFutureListing: a listing stamped ahead of
// this clock gives no age, so the page leaves the oldest listing out rather
// than reporting the others' age as the page's.
func TestScopeClustersAgeUnknownForAFutureListing(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, false))
	future := now.Add(time.Hour).UTC().Format(time.RFC3339)
	past := now.Add(-time.Hour).UTC().Format(time.RFC3339)
	doc.Clusters = json.RawMessage(`{"member-a":{"at":"` + past + `","clusters":[["l","a"]]},"member-b":{"at":"` + future + `","clusters":[["l","b"]]}}`)
	got := scBuild(decl, doc, now, "")
	if got.Count != 2 || got.OldestListing != "" {
		t.Fatalf("a future listing: count %d oldest %q, want 2 and no age", got.Count, got.OldestListing)
	}
	doc.Clusters = json.RawMessage(`{"member-a":{"at":"` + past + `","clusters":[["l","a"]]}}`)
	if got := scBuild(decl, doc, now, ""); got.OldestListing != past {
		t.Fatalf("a past listing: oldest %q, want %q", got.OldestListing, past)
	}
}

// TestScopeClustersUnderAnUnboundedScope: a scope that declares no boundary
// admits any project not excluded, so the page is unknown and unbounded and
// names nothing as listed elsewhere, as though the rest were known.
func TestScopeClustersUnderAnUnboundedScope(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, `{"present":false,"exclude":{"clusters":[{"projectId":"member-b","location":"us-east1","clusterName":"dropped"}]}}`)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, scopeFrom(t, scTestScope), now, true))
	got := scBuild(decl, doc, now, "")
	if !got.Unbounded || !got.Unknown || !got.Truncated || len(got.UnlistedProjects) != 0 || got.UnlistedCount != 0 {
		t.Fatalf("an unbounded scope: %+v", got)
	}
	if slices.Contains(got.Clusters, lib.ScopeCluster{Project: "member-b", Location: "us-east1", Cluster: "dropped"}) {
		t.Fatalf("an excluded cluster is on an unbounded page: %+v", got.Clusters)
	}
	mustPart(t, got)
}

// TestScopeClustersUnderAClusterScopedParent: a parent scoped to one cluster
// is accepted for that cluster only, so its page is that cluster, or nothing
// when the cluster is out of scope, and it says the parent is scoped.
func TestScopeClustersUnderAClusterScopedParent(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, true))
	got := scBuild(decl, doc, now, clusterTarget{Project: "member-a", Location: "us-central1", Cluster: "a1"}.scope())
	want := lib.ScopeClusters{Count: 1, ParentScoped: true, Clusters: []lib.ScopeCluster{{Project: "member-a", Location: "us-central1", Cluster: "a1"}}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("cluster-scoped parent: %+v, want %+v", got, want)
	}
	mustPart(t, got)
	got = scBuild(decl, doc, now, clusterTarget{Project: "member-b", Location: "us-east1", Cluster: "dropped"}.scope())
	if !got.ParentScoped || got.Count != 0 || len(got.Clusters) != 0 || got.Truncated {
		t.Fatalf("a parent on an excluded cluster: %+v, want an empty scoped page", got)
	}
	mustPart(t, got)
}

// TestScopeClustersUnderANarrowerParentScope: a parent whose scope is
// neither a cluster nor the install's holds only what its scope path
// contains, as the delegation's parentScopeHolds does: a project scope gets
// that project's clusters, and a scope that contains no cluster gets none.
func TestScopeClustersUnderANarrowerParentScope(t *testing.T) {
	t.Parallel()
	decl := scopeFrom(t, scTestScope)
	now := time.Now()
	doc := scParseDoc(t, scTestDocument(t, decl, now, true))
	got := scBuild(decl, doc, now, capability.Scope(scopeKindProject+"/member-a"))
	want := lib.ScopeClusters{Count: 3, Clusters: []lib.ScopeCluster{
		{Project: "member-a", Location: "europe-west1", Cluster: "a3"},
		{Project: "member-a", Location: "us-central1", Cluster: "a1"},
		{Project: "member-a", Location: "us-central1", Cluster: "a2"},
	}, OldestListing: got.OldestListing}
	if !reflect.DeepEqual(got, want) || got.OldestListing == "" {
		t.Fatalf("a project-scoped parent: %+v, want %+v", got, want)
	}
	got = scBuild(decl, doc, now, capability.NamespaceScope("another-namespace"))
	if got.Count != 0 || len(got.Clusters) != 0 || got.UnlistedCount != 0 || got.Unknown {
		t.Fatalf("a parent whose scope holds no cluster: %+v, want an empty known page", got)
	}
	mustPart(t, got)
}

// TestScopeClustersWithNoScopeFile: with no declaration every target is
// refused, so the page is empty with a known count of zero, not unknown.
func TestScopeClustersWithNoScopeFile(t *testing.T) {
	t.Parallel()
	g := scGateway(nil)
	g.cfg.ScopeFile = filepath.Join(t.TempDir(), "absent.json")
	requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
	got := g.profileScopeClusters(TaskRef{Addressee: "chat", Tier: string(capability.TierRead), Scope: installScope, Requester: &requester}, "task-1")
	want := lib.ScopeClusters{Clusters: []lib.ScopeCluster{}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("no scope file: %+v, want %+v", got, want)
	}
	mustPart(t, got)
}

// TestTheLineOfAnUnreadableResolvedScopeCarriesTheTaskOfTheSubmission: the
// parent ref of a turn holds no id, so the line takes the task id that its
// caller hands it, with the correlation id of the ref.
func TestTheLineOfAnUnreadableResolvedScopeCarriesTheTaskOfTheSubmission(t *testing.T) {
	t.Parallel()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(scTestScope), 0o600); err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	g := scGateway(nil)
	g.cfg.ScopeFile = scope
	g.log = slog.New(slog.NewJSONHandler(logs, nil))
	g.resolvedScope = &fakeResolvedSource{err: fmt.Errorf("no read")}
	requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
	// The ref as a turn builds it: no ID.
	parent := TaskRef{Addressee: "chat", CorrelationID: "corr-1", Tier: string(capability.TierRead), Scope: installScope, Requester: &requester}
	// The page and, beside it, the cluster set (#10284), both empty and known.
	if parts := g.scopeClustersParts(parent, "task-1"); len(parts) != 2 {
		t.Fatalf("parts = %d, want the page and the cluster set", len(parts))
	}
	line := lineKeys(t, strings.TrimSpace(logs.String()))
	if line["msg"] != "resolved scope unreadable; the scope clusters page lists none" || line[lib.LogKeyTask] != "task-1" || line[lib.LogKeyCorrelationID] != "corr-1" {
		t.Errorf("the line = %v, want the message of the unreadable scope with %s task-1 and %s corr-1", line, lib.LogKeyTask, lib.LogKeyCorrelationID)
	}
}

// scScaleDocument is a resolved scope of rows member projects, each with
// perProject clusters in its listing when withClusters.
func scScaleDocument(t *testing.T, decl *scopeDeclaration, now time.Time, rows, perProject int, withClusters bool) string {
	t.Helper()
	stamp := now.UTC().Format(time.RFC3339)
	projects := make([]any, 0, rows)
	clusters := map[string]any{}
	for p := range rows {
		id := fmt.Sprintf("member-%05d-%s", p, strings.Repeat("x", 12))
		projects = append(projects, map[string]any{"id": id, "via": []string{"folders/123"}, "outcome": "ok", "confirmedAt": stamp})
		pairs := make([][]string, 0, perProject)
		for c := range perProject {
			pairs = append(pairs, []string{"us-central1-" + string(rune('a'+c%3)), fmt.Sprintf("cluster-%02d-%s", c, strings.Repeat("y", 30))})
		}
		clusters[id] = map[string]any{"at": stamp, "clusters": pairs}
	}
	doc := map[string]any{"v": 1, "resolvedAt": stamp, "memberHash": memberHash(decl), "state": "ok",
		"excludedProjects": []string{}, "projects": projects}
	if withClusters {
		doc["clusters"] = clusters
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// TestScopeClustersAtScale: 5000 member rows, with a listing of two
// clusters each and without one. Each page builds in time linear in the
// rows (the document indexed once per build, its listing parsed once per
// read), inside a bound a tenfold regression would pass; the page is capped
// and in (project, location, cluster) order, the count is every cluster,
// and the part stays inside its bounds.
//
// It runs on its own, not in parallel with the suite's rigs, so the time
// bound measures the build rather than the suite's load.
func TestScopeClustersAtScale(t *testing.T) {
	const rows, perProject = 5000, 2
	// The two costs this guards are counted, not timed (a wall-clock bound
	// failed on shared runners): the member hash and the row scan once per
	// project (about 650ms at 5000 rows) is one resolved index per page build,
	// whatever the project count, and re-parsing the listing on each build is
	// the parsed listing kept for the document read.
	explicit := make([]string, 0, 40)
	for i := range 40 {
		explicit = append(explicit, fmt.Sprintf("explicit-%03d", i))
	}
	declRaw, _ := json.Marshal(map[string]any{"present": true, "folders": []string{"123"}, "projects": explicit, "maxProjects": 10000})
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, declRaw, 0o600); err != nil {
		t.Fatal(err)
	}
	decl := scopeFrom(t, string(declRaw))
	byTuple := func(a, b lib.ScopeCluster) int {
		return cmp.Or(strings.Compare(a.Project, b.Project), strings.Compare(a.Location, b.Location), strings.Compare(a.Cluster, b.Cluster))
	}

	for _, withClusters := range []bool{true, false} {
		now := time.Now()
		raw := scScaleDocument(t, decl, now, rows, perProject, withClusters)
		g := scGateway(nil)
		g.cfg.ScopeFile = scope
		armResolvedScope(t, g, "kubeagents-system", scTestConfigMap, raw)
		requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
		parent := TaskRef{Addressee: "chat", Tier: string(capability.TierRead), Scope: installScope, Requester: &requester}
		g.cfg.Namespace = chainTestNamespace

		got := g.profileScopeClusters(parent, "task-1") // the read, the parse, and the first build
		// This test isn't parallel, so no other test builds an index while
		// the hook counts (parallel tests wait for the sequential ones).
		indexes := 0
		onResolvedIndex = func() { indexes++ }
		for range 5 {
			again := g.profileScopeClusters(parent, "task-1")
			if !reflect.DeepEqual(again, got) {
				t.Fatalf("a second build differs: %+v", again)
			}
		}
		onResolvedIndex = nil
		if indexes != 5 {
			t.Fatalf("with the map %v: 5 builds over %d projects built %d resolved indexes, want one each", withClusters, rows, indexes)
		}
		// The listing was parsed once for the document the source holds.
		cache := g.resolvedScope.(*configMapResolvedScope)
		doc, _ := cache.load(context.Background())
		first, _ := cache.clustersOf(doc)
		second, _ := cache.clustersOf(doc)
		if withClusters && (cache.listingDoc != doc || reflect.ValueOf(first).Pointer() != reflect.ValueOf(second).Pointer()) {
			t.Fatal("the parsed listing isn't kept for the document read")
		}
		part, err := lib.ScopeClustersPart(got)
		if err != nil {
			t.Fatalf("the part at scale is refused: %v", err)
		}
		if len(part.Data) > lib.ScopeClustersMaxBytes+len(`{"scopeClusters":}`) {
			t.Fatalf("the part is %d bytes", len(part.Data))
		}
		if withClusters {
			if got.Count != rows*perProject || len(got.Clusters) != lib.ScopeClustersPageMax || !got.Truncated || got.Unknown {
				t.Fatalf("count %d page %d truncated %v unknown %v, want %d, %d, true, false",
					got.Count, len(got.Clusters), got.Truncated, got.Unknown, rows*perProject, lib.ScopeClustersPageMax)
			}
			if !slices.IsSortedFunc(got.Clusters, byTuple) {
				t.Fatalf("the page is out of order: %+v", got.Clusters)
			}
			if got.UnlistedCount != len(explicit)+1 {
				t.Fatalf("unlisted %d, want %d", got.UnlistedCount, len(explicit)+1)
			}
		} else if !got.Unknown || got.Count != 0 || got.UnlistedCount != rows+len(explicit)+1 {
			t.Fatalf("without the map: unknown %v count %d unlisted %d, want unknown, 0, %d", got.Unknown, got.Count, got.UnlistedCount, rows+len(explicit)+1)
		}
		if len(got.UnlistedProjects) != lib.ScopeClustersUnlistedMax {
			t.Fatalf("%d unlisted named, want %d", len(got.UnlistedProjects), lib.ScopeClustersUnlistedMax)
		}
		t.Logf("with the map %v: %d rows, %d-byte document, one resolved index per build", withClusters, rows, len(raw))
	}
}

// TestAResolvedScopeWithNoListingIsWarnedOncePerDocument (#10680): a
// document whose run wrote no cluster listing, marked clustersListingOverflow
// or clustersListingUnwritten, is logged once per resolvedAt for each mark,
// with the count (and the fixed code); a document with no mark, one the
// listing ConfigMap served, one whose state admits nothing and one of another
// version log nothing.
func TestAResolvedScopeWithNoListingIsWarnedOncePerDocument(t *testing.T) {
	t.Parallel()
	const line = "resolved scope has no cluster listing"
	overflow := func(at string, n int) *resolvedScope {
		return &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: at, ClustersListingOverflow: json.RawMessage(fmt.Sprint(n))}
	}
	unwritten := func(at, code string, n int) *resolvedScope {
		return &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: at,
			ClustersListingUnwritten: json.RawMessage(fmt.Sprintf(`{"code":%q,"projects":%d}`, code, n))}
	}
	for name, c := range map[string]struct {
		doc  func(at string) *resolvedScope
		want string
	}{
		"overflow":           {doc: func(at string) *resolvedScope { return overflow(at, 3630) }, want: "projectsOverflow=3630"},
		"unwritten":          {doc: func(at string) *resolvedScope { return unwritten(at, "forbidden", 12) }, want: "projectsUnwritten=12 code=forbidden"},
		"unwritten-notfound": {doc: func(at string) *resolvedScope { return unwritten(at, "not-found", 3) }, want: "projectsUnwritten=3 code=not-found"},
		"unwritten-apierror": {doc: func(at string) *resolvedScope { return unwritten(at, "api-error", 4) }, want: "projectsUnwritten=4 code=api-error"},
		// Only the publisher's fixed codes are logged as given: anything
		// else, API text that could carry names included, logs "unknown".
		"unwritten-other-code": {doc: func(at string) *resolvedScope { return unwritten(at, "projects/secret-name is forbidden", 5) }, want: "projectsUnwritten=5 code=unknown"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			logs := &lockedBuffer{}
			g := &Gateway{log: slog.New(slog.NewTextHandler(logs, nil))}
			g.warnNoListing(c.doc("2026-12-14T10:00:00Z"), false)
			g.warnNoListing(c.doc("2026-12-14T10:00:00Z"), false)
			if n := strings.Count(logs.String(), line); n != 1 {
				t.Fatalf("warned %d times for one document, want once: %s", n, logs.String())
			}
			if !strings.Contains(logs.String(), c.want) {
				t.Fatalf("warning lacks %q: %s", c.want, logs.String())
			}
			if strings.Contains(logs.String(), "secret-name") {
				t.Fatalf("a code that isn't a fixed one was logged: %s", logs.String())
			}
			g.warnNoListing(c.doc("2026-12-14T10:15:00Z"), false)
			if n := strings.Count(logs.String(), line); n != 2 {
				t.Fatalf("a new document warned %d times in all, want 2", n)
			}
			before := logs.String()
			// A page the listings' own ConfigMap served isn't short of them.
			g.warnNoListing(c.doc("2026-12-14T12:00:00Z"), true)
			tooLarge := c.doc("2026-12-14T12:15:00Z")
			tooLarge.State = "too-large"
			g.warnNoListing(tooLarge, false)
			newer := c.doc("2026-12-14T12:30:00Z")
			newer.V = resolvedScopeVersion + 1
			g.warnNoListing(newer, false)
			if logs.String() != before {
				t.Fatalf("a served, non-ok or other-version document warned: %s", strings.TrimPrefix(logs.String(), before))
			}
		})
	}

	// No mark, or a malformed overflow mark, warns nothing. An unwritten mark
	// of any shape is said, as the operator says ListingNotWritten for it; a
	// malformed one costs only its detail.
	logs := &lockedBuffer{}
	g := &Gateway{log: slog.New(slog.NewTextHandler(logs, nil))}
	for _, doc := range []*resolvedScope{
		nil,
		{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T11:30:00Z", ClustersListingOverflow: json.RawMessage(`"many"`)},
		{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T11:31:00Z", ClustersListingOverflow: json.RawMessage(`-1`)},
		{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T11:32:00Z", ClustersListingUnwritten: json.RawMessage(`null`)},
		{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T10:30:00Z", Clusters: json.RawMessage(`{}`)},
		{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T10:45:00Z"},
	} {
		g.warnNoListing(doc, false)
	}
	if logs.String() != "" {
		t.Fatalf("a document with no usable mark warned: %s", logs.String())
	}
	g.warnNoListing(&resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-14T13:00:00Z",
		ClustersListingOverflow: json.RawMessage(`"many"`), ClustersListingUnwritten: json.RawMessage(`{"code":7,"projects":9}`)}, false)
	if got := logs.String(); !strings.Contains(got, "projectsUnwritten=9 code=unknown") || strings.Contains(got, "projectsOverflow") {
		t.Fatalf("a malformed overflow mark beside a good unwritten one: %s", got)
	}
	// A malformed count keeps a valid code (#10686 review).
	for at, mark := range map[string]string{"2026-12-14T13:30:00Z": `{"code":"forbidden","projects":"many"}`, "2026-12-14T13:31:00Z": `{"code":"forbidden","projects":1.5}`, "2026-12-14T13:32:00Z": `{"code":"forbidden","projects":null}`} {
		before := logs.String()
		g.warnNoListing(&resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: at, ClustersListingUnwritten: json.RawMessage(mark)}, false)
		got := strings.TrimPrefix(logs.String(), before)
		if !strings.Contains(got, "code=forbidden") || strings.Contains(got, "projectsUnwritten") {
			t.Fatalf("a malformed count beside a valid code %s: %q, want code=forbidden and no count", mark, got)
		}
	}
	for at, mark := range map[string]string{"2026-12-14T14:00:00Z": `"forbidden"`, "2026-12-14T14:01:00Z": `{"code":"forbidden"}`} {
		before := logs.String()
		g.warnNoListing(&resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: at, ClustersListingUnwritten: json.RawMessage(mark)}, false)
		got := strings.TrimPrefix(logs.String(), before)
		if !strings.Contains(got, "resolved scope has no cluster listing") || strings.Contains(got, "projectsUnwritten") {
			t.Fatalf("a malformed unwritten mark %s: %q, want a warning without a count", mark, got)
		}
	}
}

// TestAMalformedNoListingMarkLeavesTheRowsReadable (#10680): each mark is
// kept raw, so a value of any shape costs only the warning; the document
// still decodes and its rows still decide admissions.
func TestAMalformedNoListingMarkLeavesTheRowsReadable(t *testing.T) {
	t.Parallel()
	for _, mark := range []string{`"many"`, `3630.5`, `-1`, `null`, `{"code":5}`, `[1,2]`} {
		for _, key := range []string{"clustersListingOverflow", "clustersListingUnwritten"} {
			raw := `{"v":1,"resolvedAt":"2026-12-14T10:00:00Z","memberHash":"sha256:x","state":"ok","excludedProjects":[],"projects":[{"id":"p1","via":["folders/1"],"outcome":"ok"}],"` + key + `":` + mark + `}`
			var doc resolvedScope
			if err := json.Unmarshal([]byte(raw), &doc); err != nil {
				t.Fatalf("%s %s: the document no longer decodes: %v", key, mark, err)
			}
			if len(doc.Projects) != 1 || doc.Projects[0].ID != "p1" {
				t.Fatalf("%s %s: rows = %+v, want p1", key, mark, doc.Projects)
			}
			logs := &lockedBuffer{}
			g := &Gateway{log: slog.New(slog.NewTextHandler(logs, nil))}
			g.warnNoListing(&doc, false)
			// A malformed overflow costs its warning; an unwritten mark of any
			// shape but null is still said, without its detail.
			if wantWarn := key == "clustersListingUnwritten" && mark != `null`; (logs.String() != "") != wantWarn {
				t.Fatalf("%s %s: warned=%v, want %v: %s", key, mark, logs.String() != "", wantWarn, logs.String())
			}
		}
	}
}

// A script run's parent gets a page of its own width (widthFor), and a model
// parent a page of the setting (#9950): with 20 clusters in scope and the
// setting at 10, the script parent's page lists 16 and the model parent's 10.
func TestAScriptParentsPageIsOneBatchOfTheScriptWidth(t *testing.T) {
	declRaw, _ := json.Marshal(map[string]any{"present": true, "folders": []string{"123"}, "maxProjects": 100})
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, declRaw, 0o600); err != nil {
		t.Fatal(err)
	}
	decl := scopeFrom(t, string(declRaw))
	raw := scScaleDocument(t, decl, time.Now(), 10, 2, true)
	g := scGateway(nil)
	g.cfg.ScopeFile = scope
	g.cfg.DelegationWidthMax = 10
	armResolvedScope(t, g, "kubeagents-system", scTestConfigMap, raw)
	g.cfg.Namespace = chainTestNamespace
	requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
	model := TaskRef{Addressee: "chat", Tier: string(capability.TierRead), Scope: installScope, Requester: &requester}
	script := model
	script.TriggerScript = "fleet-audit.py"
	if got := g.profileScopeClusters(model, "task-1"); got.Count != 20 || len(got.Clusters) != 10 {
		t.Fatalf("a model parent's page: count %d, %d listed; want 20 and 10", got.Count, len(got.Clusters))
	}
	got := g.profileScopeClusters(script, "task-2")
	if got.Count != 20 || len(got.Clusters) != scriptDelegationWidth {
		t.Fatalf("a script parent's page: count %d, %d listed; want 20 and %d", got.Count, len(got.Clusters), scriptDelegationWidth)
	}
	mustPart(t, got)
}

func TestSessionScopeProjects(t *testing.T) {
	t.Parallel()
	now := time.Now()

	t.Run("declared with resolved scope", func(t *testing.T) {
		t.Parallel()
		tr := startScopeClustersRig(t, false)
		part, ok := tr.g.sessionScopeProjectsPart("task-1", "corr-1")
		if !ok {
			t.Fatal("sessionScopeProjectsPart returned false, want true")
		}
		got, found, err := lib.ScopeProjectsOf([]lib.Part{part})
		if !found || err != nil {
			t.Fatalf("ScopeProjectsOf: found=%v err=%v", found, err)
		}
		// explicit-a, member-a, member-b, member-c, mgmt-proj are in scope;
		// legacy-old is excluded and member-denied has outcome=denied (marking Partial).
		want := lib.ScopeProjects{
			Projects: []string{"explicit-a", "member-a", "member-b", "member-c", "mgmt-proj"},
			Total:    5,
			Partial:  true,
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	})

	t.Run("explicit only without folders is not partial", func(t *testing.T) {
		t.Parallel()
		scope := filepath.Join(t.TempDir(), "scope.json")
		if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["proj-b","proj-a"],"exclude":{"projects":["proj-b"]}}`), 0o600); err != nil {
			t.Fatal(err)
		}
		g := &Gateway{
			cfg: &Config{ScopeFile: scope, ManagementProject: "mgmt-proj"},
			log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		}
		part, ok := g.sessionScopeProjectsPart("task-2", "corr-2")
		if !ok {
			t.Fatal("sessionScopeProjectsPart returned false, want true")
		}
		got, found, err := lib.ScopeProjectsOf([]lib.Part{part})
		if !found || err != nil {
			t.Fatalf("ScopeProjectsOf: found=%v err=%v", found, err)
		}
		want := lib.ScopeProjects{Projects: []string{"mgmt-proj", "proj-a"}, Total: 2}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	})

	t.Run("unbounded when spec.scope unset", func(t *testing.T) {
		t.Parallel()
		scope := filepath.Join(t.TempDir(), "scope.json")
		if err := os.WriteFile(scope, []byte(`{"present":false}`), 0o600); err != nil {
			t.Fatal(err)
		}
		g := &Gateway{
			cfg: &Config{ScopeFile: scope, ManagementProject: "kind"},
			log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		}
		part, ok := g.sessionScopeProjectsPart("task-3", "corr-3")
		if !ok {
			t.Fatal("sessionScopeProjectsPart returned false, want true")
		}
		got, found, err := lib.ScopeProjectsOf([]lib.Part{part})
		if !found || err != nil {
			t.Fatalf("ScopeProjectsOf: found=%v err=%v", found, err)
		}
		want := lib.ScopeProjects{Projects: []string{}, Unbounded: true}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	})

	t.Run("absent scope file attaches no part", func(t *testing.T) {
		t.Parallel()
		g := &Gateway{
			cfg: &Config{ScopeFile: filepath.Join(t.TempDir(), "missing.json")},
			log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		}
		if _, ok := g.sessionScopeProjectsPart("task-4", "corr-4"); ok {
			t.Fatal("sessionScopeProjectsPart returned true for missing scope.json")
		}
	})

	t.Run("capped at ScopeProjectsMax with full Total", func(t *testing.T) {
		t.Parallel()
		projects := make([]string, lib.ScopeProjectsMax+5)
		for i := range projects {
			projects[i] = fmt.Sprintf("proj-%02d", i)
		}
		decl := &scopeDeclaration{Present: true, Projects: projects}
		g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
		idx := newResolvedIndex(nil, decl)
		got := buildScopeProjects(decl, nil, idx, false, "", now, g.scopeVerdict(decl, idx, false, now))
		if len(got.Projects) != lib.ScopeProjectsMax || got.Total != len(projects) || got.Partial || got.Unbounded {
			t.Fatalf("got len=%d total=%d partial=%v unbounded=%v, want len=%d total=%d",
				len(got.Projects), got.Total, got.Partial, got.Unbounded, lib.ScopeProjectsMax, len(projects))
		}
	})

	t.Run("partial when container outcome is not ok", func(t *testing.T) {
		t.Parallel()
		decl := &scopeDeclaration{Present: true, Folders: []string{"123"}}
		stamp := now.UTC().Format(time.RFC3339)
		baseDoc := func(containers string) *resolvedScope {
			return &resolvedScope{
				V:          resolvedScopeVersion,
				ResolvedAt: stamp,
				MemberHash: memberHash(decl),
				State:      resolvedScopeStateOK,
				Projects:   []resolvedRow{{ID: "member-a", Via: []string{"folders/123"}, Outcome: resolvedOutcomeOK, ConfirmedAt: stamp}},
				Containers: json.RawMessage(containers),
			}
		}
		g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}

		// Healthy container: not partial.
		healthy := baseDoc(`[{"id":"folders/123","outcome":"ok","projects":1}]`)
		idx := newResolvedIndex(healthy, decl)
		got := buildScopeProjects(decl, healthy, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		if got.Partial || !reflect.DeepEqual(got.Projects, []string{"member-a"}) {
			t.Fatalf("healthy container: got %+v, want Partial=false Projects=[member-a]", got)
		}

		// Denied container: partial.
		denied := baseDoc(`[{"id":"folders/123","outcome":"denied","projects":0}]`)
		idx = newResolvedIndex(denied, decl)
		got = buildScopeProjects(decl, denied, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		if !got.Partial {
			t.Fatalf("denied container: got %+v, want Partial=true", got)
		}

		// Malformed containers JSON: fails closed as partial.
		malformed := baseDoc(`"not-an-array"`)
		idx = newResolvedIndex(malformed, decl)
		got = buildScopeProjects(decl, malformed, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		if !got.Partial {
			t.Fatalf("malformed containers: got %+v, want Partial=true", got)
		}
	})

	t.Run("partial when non-excluded row confirmedAt is stale", func(t *testing.T) {
		t.Parallel()
		decl := &scopeDeclaration{Present: true, Folders: []string{"123"}}
		stamp := now.UTC().Format(time.RFC3339)
		stale := now.Add(-24 * time.Hour).UTC().Format(time.RFC3339)
		doc := &resolvedScope{
			V:          resolvedScopeVersion,
			ResolvedAt: stamp,
			MemberHash: memberHash(decl),
			State:      resolvedScopeStateOK,
			Projects: []resolvedRow{
				{ID: "member-fresh", Via: []string{"folders/123"}, Outcome: resolvedOutcomeOK, ConfirmedAt: stamp},
				{ID: "member-stale", Via: []string{"folders/123"}, Outcome: resolvedOutcomeOK, ConfirmedAt: stale},
			},
		}
		g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
		idx := newResolvedIndex(doc, decl)
		got := buildScopeProjects(decl, doc, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		want := lib.ScopeProjects{Projects: []string{"member-fresh"}, Total: 1, Partial: true}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	})

	t.Run("partial when carried has unnamed numeric member", func(t *testing.T) {
		t.Parallel()
		decl := &scopeDeclaration{Present: true, Projects: []string{"explicit-a"}, MetricsScopes: []string{"ms-1"}}
		stamp := now.UTC().Format(time.RFC3339)
		g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}

		// Unnamed numeric Metrics Scope member not in inScope marks partial.
		unnamed := &resolvedScope{
			V:          resolvedScopeVersion,
			ResolvedAt: stamp,
			MemberHash: memberHash(decl),
			State:      resolvedScopeStateOK,
			Projects:   []resolvedRow{{ID: "member-a", Via: []string{"metricsScopes/ms-1"}, Outcome: resolvedOutcomeOK, ConfirmedAt: stamp}},
			Carried:    json.RawMessage(`[{"id":"123456789012","via":["metricsScopes/ms-1"],"outcome":"ok"}]`),
		}
		idx := newResolvedIndex(unnamed, decl)
		got := buildScopeProjects(decl, unnamed, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		want := lib.ScopeProjects{Projects: []string{"explicit-a", "member-a"}, Total: 2, Partial: true}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("unnamed carried: got %+v, want %+v", got, want)
		}

		// Carried explicit project already in inScope with ok outcome is not partial.
		accounted := &resolvedScope{
			V:          resolvedScopeVersion,
			ResolvedAt: stamp,
			MemberHash: memberHash(decl),
			State:      resolvedScopeStateOK,
			Projects:   []resolvedRow{{ID: "member-a", Via: []string{"metricsScopes/ms-1"}, Outcome: resolvedOutcomeOK, ConfirmedAt: stamp}},
			Carried:    json.RawMessage(`[{"id":"explicit-a","via":["explicit","metricsScopes/ms-1"],"outcome":"ok"}]`),
		}
		idx = newResolvedIndex(accounted, decl)
		got = buildScopeProjects(decl, accounted, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		wantAccounted := lib.ScopeProjects{Projects: []string{"explicit-a", "member-a"}, Total: 2, Partial: false}
		if !reflect.DeepEqual(got, wantAccounted) {
			t.Fatalf("accounted carried: got %+v, want %+v", got, wantAccounted)
		}

		// Malformed carried JSON fails closed as partial.
		malformed := &resolvedScope{
			V:          resolvedScopeVersion,
			ResolvedAt: stamp,
			MemberHash: memberHash(decl),
			State:      resolvedScopeStateOK,
			Carried:    json.RawMessage(`"bad"`),
		}
		idx = newResolvedIndex(malformed, decl)
		got = buildScopeProjects(decl, malformed, idx, true, "", now, g.scopeVerdict(decl, idx, true, now))
		if !got.Partial {
			t.Fatalf("malformed carried: got %+v, want Partial=true", got)
		}
	})

	t.Run("partial when explicit project refused as unconfirmed by numeric exclude", func(t *testing.T) {
		t.Parallel()
		scope := filepath.Join(t.TempDir(), "scope.json")
		if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["proj-a"],"exclude":{"projects":["123456789012"]}}`), 0o600); err != nil {
			t.Fatal(err)
		}
		g := &Gateway{
			cfg: &Config{ScopeFile: scope, ManagementProject: "mgmt-proj"},
			log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		}
		part, ok := g.sessionScopeProjectsPart("task-num", "corr-num")
		if !ok {
			t.Fatal("sessionScopeProjectsPart returned false, want true")
		}
		got, found, err := lib.ScopeProjectsOf([]lib.Part{part})
		if !found || err != nil {
			t.Fatalf("ScopeProjectsOf: found=%v err=%v", found, err)
		}
		want := lib.ScopeProjects{Projects: []string{"mgmt-proj"}, Total: 1, Partial: true}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	})

	t.Run("skips resolved scope load when unbounded or explicit-only", func(t *testing.T) {
		t.Parallel()
		for _, tc := range []struct {
			name string
			json string
		}{
			{"unbounded", `{"present":false}`},
			{"explicit-only", `{"present":true,"projects":["proj-a"]}`},
		} {
			scope := filepath.Join(t.TempDir(), "scope.json")
			if err := os.WriteFile(scope, []byte(tc.json), 0o600); err != nil {
				t.Fatal(err)
			}
			src := &fakeResolvedSource{}
			g := &Gateway{
				cfg:           &Config{ScopeFile: scope, ManagementProject: "mgmt-proj"},
				log:           slog.New(slog.NewTextHandler(io.Discard, nil)),
				resolvedScope: src,
			}
			if _, ok := g.sessionScopeProjectsPart("task-skip", "corr-skip"); !ok {
				t.Fatalf("%s: sessionScopeProjectsPart returned false, want true", tc.name)
			}
			if src.calls != 0 {
				t.Errorf("%s: resolved scope loaded %d times, want 0", tc.name, src.calls)
			}
		}
	})
}

// TestStartTaskWithScopeProjectsGate asserts that scopeProjects rides only on
// a person's own session turn (not wake, platform, or profile turns).
func TestStartTaskWithScopeProjectsGate(t *testing.T) {
	t.Parallel()
	writeScope := func(t *testing.T) string {
		t.Helper()
		path := filepath.Join(t.TempDir(), "scope.json")
		if err := os.WriteFile(path, []byte(`{"present":true,"projects":["proj-a"]}`), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}

	t.Run("human session turn carries scopeProjects and wakes omit it", func(t *testing.T) {
		t.Parallel()
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		r.g.cfg.ScopeFile = writeScope(t)
		r.g.cfg.ManagementProject = "mgmt-proj"
		conv := "discord:g1/t-scope-gate"
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "sg-1", Text: "which projects are in scope?"}
		waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
		session := spawn.calls()[0].Session
		origin := r.awaitTask(t, session)
		got, found, err := lib.ScopeProjectsOf(messageParts(t, origin))
		if err != nil || !found {
			t.Fatalf("human session turn scopeProjects: found=%v err=%v", found, err)
		}
		want := lib.ScopeProjects{Projects: []string{"mgmt-proj", "proj-a"}, Total: 2}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("human session turn scopeProjects = %+v, want %+v", got, want)
		}

		rec := waitForRecord(t, r, conv, "the record", func(rec *SessionRecord) bool { return rec.BusSession == session })
		for _, wakeDelegate := range []bool{false, true} {
			taskID, ok := r.g.startTaskWith(context.Background(), rec, taskStart{
				Text:         "the child came back",
				Role:         taskRoleWake,
				Requester:    TaskRequester{Backend: "discord", Subject: "1001"},
				WakeDelegate: wakeDelegate,
			})
			if !ok {
				t.Fatalf("wake (delegate=%v) was not submitted", wakeDelegate)
			}
			var wake *lib.Envelope
			waitFor(t, "the wake on the bus", func() bool {
				for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject(session, taskID)) {
					wake = e.env
				}
				return wake != nil
			})
			if _, found, err := lib.ScopeProjectsOf(messageParts(t, wake)); found || err != nil {
				t.Fatalf("wake (delegate=%v) carried scopeProjects: found=%v err=%v", wakeDelegate, found, err)
			}
		}
	})

	t.Run("platform turn omits scopeProjects", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		r.g.cfg.ScopeFile = writeScope(t)
		r.g.cfg.ManagementProject = "mgmt-proj"
		r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/t-scope-pl", Kind: "group", AuthorID: "1001", MessageID: "sg-pl-1", Text: "hello"}
		origin := r.awaitTask(t, "platform")
		if _, found, err := lib.ScopeProjectsOf(messageParts(t, origin)); found || err != nil {
			t.Fatalf("platform turn carried scopeProjects: found=%v err=%v", found, err)
		}
	})

	t.Run("profile turn omits scopeProjects", func(t *testing.T) {
		t.Parallel()
		r := startDelegateTargetsRig(t)
		r.g.cfg.ScopeFile = writeScope(t)
		r.g.cfg.ManagementProject = "mgmt-proj"
		origin := rootOn(t, r, "console:scope-prof", "chat")
		if _, found, err := lib.ScopeProjectsOf(messageParts(t, origin)); found || err != nil {
			t.Fatalf("profile turn carried scopeProjects: found=%v err=%v", found, err)
		}
	})
}

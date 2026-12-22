package gateway

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func csDecl(t *testing.T, js string) *scopeDeclaration {
	t.Helper()
	var d scopeDeclaration
	if err := json.Unmarshal([]byte(js), &d); err != nil {
		t.Fatal(err)
	}
	return &d
}

func csProject(sc lib.ConsoleScope, id string) (lib.ConsoleScopeProject, bool) {
	for _, p := range sc.Projects {
		if p.ID == id {
			return p, true
		}
	}
	return lib.ConsoleScopeProject{}, false
}

// No scope file: present false with the management project alone, so the
// page still shows the install's own project; with no management project
// either, empty lists that encode as [].
func TestTheConsoleScopeWithNoDeclarationIsTheManagementProject(t *testing.T) {
	got, _ := json.Marshal(buildConsoleScope(nil, nil, nil, "mgmt"))
	if string(got) != `{"present":false,"projects":[{"id":"mgmt","via":["management"]}],"clusters":[]}` {
		t.Fatalf("no declaration: %s", got)
	}
	got, _ = json.Marshal(buildConsoleScope(nil, nil, nil, ""))
	if string(got) != `{"present":false,"projects":[],"clusters":[]}` {
		t.Fatalf("no declaration, no management project: %s", got)
	}
}

// The projects are the management project, the explicit projects not
// excluded, and the document's rows, each once; clusters come from the
// listings less the declared cluster exclusions; a project no listing read
// has no count and no outcome of its own.
func TestTheConsoleScopeJoinsTheDeclarationAndTheResolvedDocument(t *testing.T) {
	decl := csDecl(t, `{"present":true,"projects":["e1","e2","gone"],"folders":["123"],"maxProjects":50,
		"exclude":{"projects":["gone","r-out"],"clusters":[{"projectId":"e1","location":"us-central1","clusterName":"skip"}]}}`)
	doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-17T10:00:00Z", MemberHash: memberHash(decl),
		Projects: []resolvedRow{{ID: "r1", Via: []string{"folders/123"}, Outcome: "ok"}, {ID: "r2", Via: []string{"folders/123"}, Outcome: "denied"}, {ID: "e1", Via: []string{"folders/123"}, Outcome: "ok"}, {ID: "r-out", Via: []string{"folders/123"}, Outcome: "ok"}}}
	listing := map[string]resolvedClusters{
		"e1":   {At: "2026-12-17T10:00:00Z", Clusters: [][]string{{"us-central1", "a"}, {"us-central1", "skip"}}},
		"r1":   {At: "2026-12-17T10:00:00Z", Clusters: [][]string{}},
		"mgmt": {At: "2026-12-17T10:00:00Z", Clusters: [][]string{{"us-east1", "home"}}},
	}
	sc := buildConsoleScope(decl, doc, listing, "mgmt")
	if !sc.Present || sc.MaxProjects != 50 || sc.Resolver != "asset-inventory" || sc.ResolvedAt != "2026-12-17T10:00:00Z" {
		t.Fatalf("header: %+v", sc)
	}
	var ids []string
	for _, p := range sc.Projects {
		ids = append(ids, p.ID)
	}
	if fmt.Sprint(ids) != "[mgmt e1 e2 r1 r2]" {
		t.Fatalf("projects %v, want [mgmt e1 e2 r1 r2]: management, explicit less excluded, then rows, each once", ids)
	}
	if p, _ := csProject(sc, "mgmt"); fmt.Sprint(p.Via) != "[management]" || p.Clusters == nil || *p.Clusters != 1 || p.Outcome != "ok" {
		t.Fatalf("management project: %+v", p)
	}
	if p, _ := csProject(sc, "e1"); fmt.Sprint(p.Via) != "[explicit]" || p.Clusters == nil || *p.Clusters != 1 {
		t.Fatalf("explicit e1 (one cluster excluded): %+v", p)
	}
	if p, _ := csProject(sc, "e2"); p.Clusters != nil || p.Outcome != "" {
		t.Fatalf("explicit e2, never listed: %+v, want no count and no outcome", p)
	}
	if p, _ := csProject(sc, "r2"); p.Outcome != "denied" || fmt.Sprint(p.Via) != "[folders/123]" {
		t.Fatalf("row r2: %+v", p)
	}
	if p, _ := csProject(sc, "r1"); p.Clusters == nil || *p.Clusters != 0 {
		t.Fatalf("row r1, listed with no clusters: %+v, want a count of 0", p)
	}
	if fmt.Sprint(sc.Clusters) != "[{mgmt us-east1 home} {e1 us-central1 a}]" {
		t.Fatalf("clusters %v", sc.Clusters)
	}
}

// A document that isn't ok, or of another version, gives no rows and no
// stamp: the page still shows what is declared.
func TestTheConsoleScopeIgnoresADocumentItCannotTrust(t *testing.T) {
	decl := csDecl(t, `{"present":true,"projects":["e1"],"organizations":["9"]}`)
	for name, doc := range map[string]*resolvedScope{
		"error state":   {V: resolvedScopeVersion, State: "error", ResolvedAt: "x", Projects: []resolvedRow{{ID: "r1", Outcome: "ok"}}},
		"other version": {V: resolvedScopeVersion + 1, State: resolvedScopeStateOK, ResolvedAt: "x", MemberHash: memberHash(decl), Projects: []resolvedRow{{ID: "r1", Outcome: "ok"}}},
		// Resolved from another declaration (a folder since removed): its
		// rows are stale, as admission reads them.
		"stale member hash": {V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "x", MemberHash: "sha256:other", Projects: []resolvedRow{{ID: "r1", Outcome: "ok"}}},
		"none":              nil,
	} {
		// Its listings are distrusted too: e1's clusters aren't shown.
		listing := map[string]resolvedClusters{"e1": {At: "2026-12-17T10:00:00Z", Clusters: [][]string{{"l", "old"}}}}
		sc := buildConsoleScope(decl, doc, listing, "")
		if _, ok := csProject(sc, "r1"); ok || sc.ResolvedAt != "" || len(sc.Projects) != 1 || sc.MaxProjects != defaultScopeMaxProjects || sc.Resolver != "asset-inventory" {
			t.Fatalf("%s: %+v, want the explicit project alone and no stamp", name, sc)
		}
		if len(sc.Clusters) != 0 || sc.Projects[0].Clusters != nil {
			t.Fatalf("%s: clusters %v, count %v, want none from a distrusted document", name, sc.Clusters, sc.Projects[0].Clusters)
		}
	}
	// Selectors alone resolve like explicit projects, as the reconcile names it.
	if sc := buildConsoleScope(csDecl(t, `{"present":true,"sharedVpcHosts":["h"]}`), nil, nil, ""); sc.Resolver != "explicit" {
		t.Fatalf("selectors only: resolver %q, want explicit", sc.Resolver)
	}
}

// The cluster list stops at its bound and says so; each project's count is
// still whole.
func TestTheConsoleScopeBoundsItsClusterList(t *testing.T) {
	pairs := make([][]string, lib.ConsoleScopeClustersMax+5)
	for i := range pairs {
		pairs[i] = []string{"l", fmt.Sprintf("c%d", i)}
	}
	decl := csDecl(t, `{"present":true,"projects":["e1"]}`)
	doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, MemberHash: memberHash(decl)}
	sc := buildConsoleScope(decl, doc, map[string]resolvedClusters{"e1": {Clusters: pairs}}, "")
	if len(sc.Clusters) != lib.ConsoleScopeClustersMax || !sc.ClustersTruncated || *sc.Projects[0].Clusters != len(pairs) {
		t.Fatalf("%d clusters, truncated %v, count %d", len(sc.Clusters), sc.ClustersTruncated, *sc.Projects[0].Clusters)
	}
}

// Exclusion is the gateway's own rule: shell globs and IDs, and never the
// management project; an entry that can't compile excludes what it touches.
func TestTheConsoleScopeExcludesAsTheGatewayAdmits(t *testing.T) {
	decl := csDecl(t, `{"present":true,"projects":["sbx-1","prod-1","mgmt"],"exclude":{"projects":["sbx-*","mgmt"]}}`)
	sc := buildConsoleScope(decl, nil, nil, "mgmt")
	var ids []string
	for _, p := range sc.Projects {
		ids = append(ids, p.ID)
	}
	if fmt.Sprint(ids) != "[mgmt prod-1]" {
		t.Fatalf("projects %v, want [mgmt prod-1]: the glob drops sbx-1, and the management project is never excluded", ids)
	}
	for _, id := range []string{"sbx-1", "prod-1"} {
		hit, err := projectExcluded(id, decl.Exclude.Projects)
		if _, shown := csProject(sc, id); err != nil || shown == hit {
			t.Fatalf("%s: shown %v but the gateway's exclusion says %v (%v)", id, shown, hit, err)
		}
	}
}

// The encoded scope stays under its byte bound at the widest a declaration
// allows (thousands of projects with long via lists, a full cluster list),
// trimming clusters and then projects and saying so.
func TestTheConsoleScopeStaysUnderTheBusBound(t *testing.T) {
	long := strings.Repeat("x", 30)
	sc := lib.ConsoleScope{Present: true}
	for i := 0; i < 5100; i++ {
		n := 3
		sc.Projects = append(sc.Projects, lib.ConsoleScopeProject{ID: fmt.Sprintf("project-%s-%d", long, i),
			Via: []string{"folders/" + long, "organizations/" + long, "metricsScopes/" + long}, Outcome: "ok", Clusters: &n})
	}
	for i := 0; i < lib.ConsoleScopeClustersMax; i++ {
		sc.Clusters = append(sc.Clusters, lib.ScopeCluster{Project: "project-" + long, Location: "us-central1-a", Cluster: fmt.Sprintf("cluster-%s-%d", long, i)})
	}
	boundConsoleScope(&sc)
	b, _ := json.Marshal(lib.ConsoleReadAnswer{Scope: &sc})
	if len(b) > lib.ConsoleScopeMaxBytes+1024 || len(b) >= 1<<20 {
		t.Fatalf("encoded answer is %d bytes, over the bound", len(b))
	}
	if !sc.ProjectsTruncated || !sc.ClustersTruncated || len(sc.Projects) == 0 {
		t.Fatalf("truncated projects %v (%d left), clusters %v", sc.ProjectsTruncated, len(sc.Projects), sc.ClustersTruncated)
	}
	small := lib.ConsoleScope{Projects: []lib.ConsoleScopeProject{{ID: "p"}}, Clusters: []lib.ScopeCluster{{Project: "p"}}}
	boundConsoleScope(&small)
	if small.ProjectsTruncated || small.ClustersTruncated || len(small.Projects) != 1 || len(small.Clusters) != 1 {
		t.Fatalf("a small scope was trimmed: %+v", small)
	}
}

// A document the publisher wrote without some listings, for size, makes the
// cluster list read as short.
func TestTheConsoleScopeSaysWhenThePublisherLeftListingsOut(t *testing.T) {
	decl := csDecl(t, `{"present":true,"projects":["e1"]}`)
	// A run that wrote no cluster listing: too big for its ConfigMap, or its
	// write refused. A malformed mark counts too.
	for name, mark := range map[string]func(*resolvedScope){
		"overflow": func(d *resolvedScope) { d.ClustersListingOverflow = json.RawMessage(`3`) },
		"unwritten": func(d *resolvedScope) {
			d.ClustersListingUnwritten = json.RawMessage(`{"code":"forbidden","projects":3}`)
		},
		"malformed": func(d *resolvedScope) { d.ClustersListingOverflow = json.RawMessage(`"x"`) },
	} {
		doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, MemberHash: memberHash(decl)}
		mark(doc)
		if sc := buildConsoleScope(decl, doc, nil, ""); !sc.ClustersTruncated {
			t.Fatalf("%s: %+v, want ClustersTruncated", name, sc)
		}
	}
	doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, MemberHash: memberHash(decl)}
	if sc := buildConsoleScope(decl, doc, nil, ""); sc.ClustersTruncated {
		t.Fatalf("no mark: %+v", sc)
	}
}

// The display-only lists (#10228) are trimmed too, so an answer stays under
// the bound whatever the publisher adds; dropped retiring projects are
// counted.
func TestTheConsoleScopeBoundTrimsTheDisplayLists(t *testing.T) {
	long := strings.Repeat("y", 60)
	sc := lib.ConsoleScope{Present: true, Projects: []lib.ConsoleScopeProject{{ID: "p"}}}
	for i := 0; i < 6000; i++ {
		sc.Retiring = append(sc.Retiring, lib.ConsoleScopeRetiring{ID: fmt.Sprintf("r-%s-%d", long, i), Via: []string{"folders/" + long}, AbsentSince: "2026-12-17T10:00:00Z"})
		sc.Unmanaged = append(sc.Unmanaged, lib.ConsoleScopeUnmanaged{Project: long, Cluster: lib.ScopeCluster{Project: long, Location: "l", Cluster: fmt.Sprintf("c%d", i)}, Reason: "not-in-scope"})
		sc.Containers = append(sc.Containers, lib.ConsoleScopeContainer{ID: fmt.Sprintf("folders/%s%d", long, i), Outcome: "ok", Projects: 1})
	}
	before := len(sc.Retiring)
	boundConsoleScope(&sc)
	b, _ := json.Marshal(sc)
	if len(b) > lib.ConsoleScopeMaxBytes {
		t.Fatalf("encoded scope is %d bytes, over the bound", len(b))
	}
	if sc.RetiringOmitted != before-len(sc.Retiring) || sc.RetiringOmitted == 0 {
		t.Fatalf("retiring omitted %d, kept %d of %d", sc.RetiringOmitted, len(sc.Retiring), before)
	}
	if len(sc.Projects) != 1 {
		t.Fatalf("projects trimmed before the display lists: %d left", len(sc.Projects))
	}
}

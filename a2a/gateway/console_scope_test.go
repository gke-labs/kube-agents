package gateway

import (
	"encoding/json"
	"fmt"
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

// No scope file: present false, empty lists that encode as [], as the door
// answered with no snapshot.
func TestTheConsoleScopeWithNoDeclarationIsEmpty(t *testing.T) {
	sc := buildConsoleScope(nil, nil, nil, "mgmt")
	got, _ := json.Marshal(sc)
	if string(got) != `{"present":false,"projects":[],"clusters":[]}` {
		t.Fatalf("no declaration: %s", got)
	}
}

// The projects are the management project, the explicit projects not
// excluded, and the document's rows, each once; clusters come from the
// listings less the declared cluster exclusions; a project no listing read
// has no count and no outcome of its own.
func TestTheConsoleScopeJoinsTheDeclarationAndTheResolvedDocument(t *testing.T) {
	decl := csDecl(t, `{"present":true,"projects":["e1","e2","gone"],"folders":["123"],"maxProjects":50,
		"exclude":{"projects":["gone","r-out"],"clusters":[{"projectId":"e1","location":"us-central1","clusterName":"skip"}]}}`)
	doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, ResolvedAt: "2026-12-17T10:00:00Z",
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
		"other version": {V: resolvedScopeVersion + 1, State: resolvedScopeStateOK, ResolvedAt: "x", Projects: []resolvedRow{{ID: "r1", Outcome: "ok"}}},
		"none":          nil,
	} {
		sc := buildConsoleScope(decl, doc, nil, "")
		if _, ok := csProject(sc, "r1"); ok || sc.ResolvedAt != "" || len(sc.Projects) != 1 || sc.MaxProjects != defaultScopeMaxProjects || sc.Resolver != "asset-inventory" {
			t.Fatalf("%s: %+v, want the explicit project alone and no stamp", name, sc)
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
	sc := buildConsoleScope(csDecl(t, `{"present":true,"projects":["e1"]}`), nil, map[string]resolvedClusters{"e1": {Clusters: pairs}}, "")
	if len(sc.Clusters) != lib.ConsoleScopeClustersMax || !sc.ClustersTruncated || *sc.Projects[0].Clusters != len(pairs) {
		t.Fatalf("%d clusters, truncated %v, count %d", len(sc.Clusters), sc.ClustersTruncated, *sc.Projects[0].Clusters)
	}
}

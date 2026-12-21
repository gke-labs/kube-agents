package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

var resolvedNow = time.Date(2026, 11, 2, 14, 30, 0, 0, time.UTC)

func folderScope(t *testing.T) *scopeDeclaration {
	t.Helper()
	return scopeFrom(t, `{"present":true,"projects":["p0"],"folders":["123"],"exclude":{"projects":["legacy"]}}`)
}

func freshDoc(decl *scopeDeclaration, rows ...resolvedRow) *resolvedScope {
	return &resolvedScope{V: 1, ResolvedAt: resolvedNow.Add(-5 * time.Minute).Format(time.RFC3339),
		MemberHash: memberHash(decl), State: "ok", ExcludedProjects: []string{"team-x"}, Projects: rows}
}

func okRow(id string) resolvedRow {
	return resolvedRow{ID: id, Via: []string{"folders/123"}, Outcome: "ok",
		ConfirmedAt: resolvedNow.Add(-5 * time.Minute).Format(time.RFC3339)}
}

func TestMemberHash_MatchesTheSharedVectors(t *testing.T) {
	raw, err := os.ReadFile("testdata/resolved-scope-member-hash.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Vectors []struct {
			Scope json.RawMessage `json:"scope"`
			Hash  string          `json:"hash"`
		} `json:"vectors"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Vectors) == 0 {
		t.Fatal("no vectors")
	}
	for i, v := range file.Vectors {
		if got := memberHash(scopeFrom(t, string(v.Scope))); got != v.Hash {
			t.Errorf("vector %d: memberHash = %s, want %s", i, got, v.Hash)
		}
	}
}

func TestMemberHash_IgnoresExcludedClustersAndOrder(t *testing.T) {
	a := scopeFrom(t, `{"present":true,"folders":["2","1"],"exclude":{"projects":["b","a"]}}`)
	b := scopeFrom(t, `{"present":true,"folders":["1","2","2"],"exclude":{"projects":["a","b"],"clusters":[{"projectId":"p","location":"l","clusterName":"c"}]}}`)
	if memberHash(a) != memberHash(b) {
		t.Fatal("order, duplicates or exclude.clusters moved the hash")
	}
	c := scopeFrom(t, `{"present":true,"folders":["1","2"],"maxProjects":200,"exclude":{"projects":["a","b"]}}`)
	if memberHash(a) == memberHash(c) {
		t.Fatal("maxProjects did not move the hash")
	}
}

func TestResolvedScopeBound(t *testing.T) {
	for _, tc := range []struct {
		max  int
		want time.Duration
	}{{100, 40 * time.Minute}, {101, 50 * time.Minute}, {1000, 130 * time.Minute}} {
		if got := resolvedScopeBound(tc.max); got != tc.want {
			t.Errorf("bound(%d) = %v, want %v", tc.max, got, tc.want)
		}
	}
}

func TestCheckResolvedScope(t *testing.T) {
	decl := folderScope(t)
	target := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	stale := resolvedNow.Add(-time.Hour).Format(time.RFC3339)
	cases := []struct {
		name        string
		doc         func() *resolvedScope
		wantRefusal string
	}{
		{name: "a fresh ok row", doc: func() *resolvedScope { return freshDoc(decl, okRow("p1")) }},
		{name: "no document", doc: func() *resolvedScope { return nil }, wantRefusal: "the resolved scope is stale"},
		{name: "an unknown version", doc: func() *resolvedScope { d := freshDoc(decl, okRow("p1")); d.V = 2; return d },
			wantRefusal: "the resolved scope is stale"},
		{name: "a too-large document", doc: func() *resolvedScope { d := freshDoc(decl); d.State = "too-large"; return d },
			wantRefusal: "the resolved scope reads too-large"},
		{name: "an error document", doc: func() *resolvedScope { d := freshDoc(decl, okRow("p1")); d.State = "error"; return d },
			wantRefusal: "the resolved scope reads error"},
		{name: "a resolvedAt from the future", doc: func() *resolvedScope {
			d := freshDoc(decl, okRow("p1"))
			d.ResolvedAt = resolvedNow.Add(time.Hour).Format(time.RFC3339)
			return d
		}, wantRefusal: "the resolved scope is stale"},
		{name: "a resolvedAt within the clock skew", doc: func() *resolvedScope {
			d := freshDoc(decl, okRow("p1"))
			d.ResolvedAt = resolvedNow.Add(30 * time.Second).Format(time.RFC3339)
			return d
		}},
		{name: "a confirmedAt from the future", doc: func() *resolvedScope {
			r := okRow("p1")
			r.ConfirmedAt = resolvedNow.Add(time.Hour).Format(time.RFC3339)
			return freshDoc(decl, r)
		}, wantRefusal: "can't confirm p1/us-east1/prod is in this install's scope yet"},
		{name: "another declaration's document", doc: func() *resolvedScope { d := freshDoc(decl, okRow("p1")); d.MemberHash = "sha256:00"; return d },
			wantRefusal: "the resolved scope is stale"},
		{name: "a stale document", doc: func() *resolvedScope { d := freshDoc(decl, okRow("p1")); d.ResolvedAt = stale; return d },
			wantRefusal: "the resolved scope is stale"},
		{name: "an unparsable resolvedAt", doc: func() *resolvedScope { d := freshDoc(decl, okRow("p1")); d.ResolvedAt = "yesterday"; return d },
			wantRefusal: "the resolved scope is stale"},
		{name: "a project the publisher excluded", doc: func() *resolvedScope {
			d := freshDoc(decl, okRow("p1"))
			d.ExcludedProjects = []string{"p1"}
			return d
		}, wantRefusal: "excluded"},
		{name: "no row", doc: func() *resolvedScope { return freshDoc(decl, okRow("p9")) },
			wantRefusal: "can't confirm p1/us-east1/prod is in this install's scope yet"},
		{name: "a denied row", doc: func() *resolvedScope {
			r := okRow("p1")
			r.Outcome = "denied"
			return freshDoc(decl, r)
		}, wantRefusal: "its project can't be read: denied"},
		{name: "a row past the bound", doc: func() *resolvedScope {
			r := okRow("p1")
			r.ConfirmedAt = stale
			return freshDoc(decl, r)
		}, wantRefusal: "can't confirm p1/us-east1/prod is in this install's scope yet"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := checkResolvedScope(tc.doc(), decl, resolvedNow, target)
			if tc.wantRefusal == "" {
				if err != nil {
					t.Fatalf("err = %v, want admitted", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.wantRefusal) {
				t.Fatalf("err = %v, want a refusal containing %q", err, tc.wantRefusal)
			}
		})
	}
}

func TestCheckTargetScope_SelectorsNeedTheResolvedScope(t *testing.T) {
	target := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	for _, scope := range []string{
		`{"present":true,"folders":["123"]}`,
		`{"present":true,"organizations":["456"]}`,
		`{"present":true,"sharedVpcHosts":["host-a"]}`,
		`{"present":true,"metricsScopes":["scope-p"]}`,
	} {
		err := checkTargetScope(scopeFrom(t, scope), "", target)
		var unresolved errUnresolved
		if !errors.As(err, &unresolved) {
			t.Errorf("%s: err = %v, want errUnresolved", scope, err)
		}
		var r errRefused
		if !errors.As(err, &r) || !strings.Contains(r.notice, "can't confirm") {
			t.Errorf("%s: the refusal notice is %v, want can't confirm", scope, err)
		}
	}
	// A listed project, the management project and an exclusion keep their direct answers.
	if err := checkTargetScope(scopeFrom(t, `{"present":true,"sharedVpcHosts":["h"],"projects":["p1"]}`), "", target); err != nil {
		t.Errorf("a listed project: %v", err)
	}
	if err := checkTargetScope(scopeFrom(t, `{"present":true,"metricsScopes":["s"]}`), "p1", target); err != nil {
		t.Errorf("the management project: %v", err)
	}
	err := checkTargetScope(scopeFrom(t, `{"present":true,"folders":["1"],"exclude":{"projects":["p*"]}}`), "", target)
	var unresolved errUnresolved
	if err == nil || errors.As(err, &unresolved) || !strings.Contains(err.Error(), "excluded") {
		t.Errorf("an excluded project: %v, want a plain excluded refusal", err)
	}
}

func TestProfileRouteForConfirmsAFolderMemberAgainstTheResolvedScope(t *testing.T) {
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(`{"present":true,"folders":["123"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	decl := scopeFrom(t, `{"present":true,"folders":["123"]}`)
	now := time.Now().UTC().Format(time.RFC3339)
	src := &fakeResolvedSource{doc: &resolvedScope{V: 1, ResolvedAt: now, MemberHash: memberHash(decl), State: "ok",
		Projects: []resolvedRow{{ID: "p1", Outcome: "ok", ConfirmedAt: now}}}}
	g := &Gateway{cfg: &Config{ScopeFile: scopeFile, Namespace: "ns"}, log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		profiles: testDirectory(), resolvedScope: src}

	route, err := g.profileRouteFor("cluster", targetParams("p1", "us-east1", "dev"), "", "", routeAuthors{})
	if err != nil || route.Params["project"] != "p1" {
		t.Fatalf("a resolved folder member: route=%+v err=%v", route, err)
	}
	if _, err := g.profileRouteFor("cluster", targetParams("p2", "us-east1", "dev"), "", "", routeAuthors{}); err == nil ||
		!strings.Contains(err.Error(), "can't confirm p2/us-east1/dev is in this install's scope yet") {
		t.Fatalf("a project the resolved scope does not list: %v", err)
	}
}

// A project number in exclude.projects names a project the declaration can't
// tie to an ID. With a selector, the resolved scope decides: the publisher
// lists a member the number matched in excludedProjects, and a member it
// didn't as a row. Without a selector, or for an explicit project, there is no
// document to decide, so the target stays unconfirmed. Cluster exclusions
// still apply first.
func TestGatewayCheckScope_ANumberExclusionDefersToTheResolvedScope(t *testing.T) {
	const scope = `{"present":true,"metricsScopes":["scope-p"],"projects":["p-explicit"],"exclude":{"projects":["123456789012"],"clusters":[{"projectId":"p-member","location":"l","clusterName":"dropped"}]}}`
	decl := scopeFrom(t, scope)
	member := clusterTarget{Project: "p-member", Location: "l", Cluster: "c"}
	numbered := clusterTarget{Project: "p-numbered", Location: "l", Cluster: "c"}
	now := time.Now().UTC().Format(time.RFC3339)
	src := &fakeResolvedSource{doc: &resolvedScope{V: 1, ResolvedAt: now, MemberHash: memberHash(decl), State: "ok",
		ExcludedProjects: []string{"p-numbered"},
		Projects:         []resolvedRow{{ID: "p-member", Outcome: "ok", ConfirmedAt: now}}}}
	g := &Gateway{cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil)), resolvedScope: src}

	if err := g.checkScope(decl, member); err != nil {
		t.Fatalf("a member the number did not match: %v", err)
	}
	if err := g.checkScope(decl, numbered); err == nil || !strings.Contains(err.Error(), "excluded") {
		t.Fatalf("the member the number matched: %v, want an excluded refusal", err)
	}
	if err := g.checkScope(decl, clusterTarget{Project: "p-member", Location: "l", Cluster: "dropped"}); err == nil ||
		!strings.Contains(err.Error(), "excluded") {
		t.Fatalf("an excluded cluster: %v, want an excluded refusal", err)
	}
	calls := src.calls
	explicit := clusterTarget{Project: "p-explicit", Location: "l", Cluster: "c"}
	if err := g.checkScope(decl, explicit); err == nil || !strings.Contains(err.Error(), "can't confirm") || src.calls != calls {
		t.Fatalf("an explicit project: err=%v reads=%d, want can't confirm without a read", err, src.calls-calls)
	}
	noSelector := scopeFrom(t, `{"present":true,"projects":["p-explicit"],"exclude":{"projects":["123456789012"]}}`)
	if err := g.checkScope(noSelector, member); err == nil || !strings.Contains(err.Error(), "can't confirm") {
		t.Fatalf("no selector: %v, want can't confirm", err)
	}
}

type fakeResolvedSource struct {
	doc   *resolvedScope
	err   error
	calls int
}

func (f *fakeResolvedSource) load(context.Context) (*resolvedScope, error) {
	f.calls++
	return f.doc, f.err
}

func TestGatewayCheckScope(t *testing.T) {
	decl := folderScope(t)
	target := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	now := time.Now().UTC()
	doc := &resolvedScope{V: 1, ResolvedAt: now.Format(time.RFC3339), MemberHash: memberHash(decl), State: "ok",
		Projects: []resolvedRow{{ID: "p1", Outcome: "ok", ConfirmedAt: now.Format(time.RFC3339)}}}

	src := &fakeResolvedSource{doc: doc}
	g := &Gateway{cfg: &Config{}, log: logger, resolvedScope: src}
	if err := g.checkScope(decl, target); err != nil {
		t.Fatalf("a resolved member: %v", err)
	}
	if err := g.checkScope(decl, clusterTarget{Project: "p0", Location: "l", Cluster: "c"}); err != nil || src.calls != 1 {
		t.Fatalf("a listed project should not read the resolved scope: err=%v calls=%d", err, src.calls)
	}

	g.resolvedScope = &fakeResolvedSource{err: errors.New("forbidden")}
	if err := g.checkScope(decl, target); err == nil || !strings.Contains(err.Error(), "stale") {
		t.Fatalf("an unreadable ConfigMap: %v, want a stale refusal", err)
	}

	g.resolvedScope = nil
	if err := g.checkScope(decl, target); err == nil || !strings.Contains(err.Error(), "can't confirm p1/us-east1/prod is in this install's scope yet") {
		t.Fatalf("no resolved scope configured: %v", err)
	}
}

func TestConfigMapResolvedScope_ReadsAndCaches(t *testing.T) {
	decl := folderScope(t)
	body, _ := json.Marshal(freshDoc(decl, okRow("p1")))
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "pa-resolved-scope", Namespace: "ns"},
		Data:       map[string]string{resolvedScopeDataKey: string(body)},
	})
	src := newConfigMapResolvedScope(client, "ns", "pa-resolved-scope")
	clock := resolvedNow
	src.now = func() time.Time { return clock }
	doc, err := src.load(context.Background())
	if err != nil || doc == nil || len(doc.Projects) != 1 || doc.Projects[0].ID != "p1" {
		t.Fatalf("load = %+v, %v", doc, err)
	}

	// Within the cache window the ConfigMap is not read again.
	if err := client.CoreV1().ConfigMaps("ns").Delete(context.Background(), "pa-resolved-scope", metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	if doc, err := src.load(context.Background()); err != nil || doc == nil {
		t.Fatalf("cached load = %+v, %v", doc, err)
	}
	clock = clock.Add(resolvedScopeCacheTTL)
	if _, err := src.load(context.Background()); err == nil {
		t.Fatal("a read past the cache window should see the ConfigMap gone")
	}
}

func TestConfigMapResolvedScope_IgnoresThePublishersOwnFields(t *testing.T) {
	// numbers and carried are the publisher's carry-forward state; the gateway reads past them.
	decl := folderScope(t)
	body, _ := json.Marshal(freshDoc(decl, okRow("p1")))
	withState := strings.TrimSuffix(string(body), "}") +
		`,"numbers":{"111222333444":"p1"},"carried":[{"id":"222333444555","via":["metricsScopes/hub"],"outcome":"unreachable"}]}`
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "pa-resolved-scope", Namespace: "ns"},
		Data:       map[string]string{resolvedScopeDataKey: withState},
	})
	doc, err := newConfigMapResolvedScope(client, "ns", "pa-resolved-scope").load(context.Background())
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if err := checkResolvedScope(doc, decl, resolvedNow, clusterTarget{Project: "p1", Location: "l", Cluster: "c"}); err != nil {
		t.Fatalf("a fresh ok row next to the publisher's own fields: %v", err)
	}
}

func TestConfigMapResolvedScope_EmptyObjectIsNoDocument(t *testing.T) {
	client := fake.NewSimpleClientset(&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "pa-resolved-scope", Namespace: "ns"}})
	_, err := newConfigMapResolvedScope(client, "ns", "pa-resolved-scope").load(context.Background())
	if !errors.Is(err, errNoResolvedScope) {
		t.Fatalf("err = %v, want errNoResolvedScope", err)
	}
}

// #7106: the scope publisher now runs for a scope of explicit projects alone,
// or no scope block, so those installs gain a resolved-scope document. The
// gateway's verdict there must not depend on it: whatever the document says
// (absent, unreadable, stale, for another membership, or current), each
// target gets the verdict it gets with no document at all.
func TestAnExplicitOnlyScopesVerdictsDoNotDependOnTheResolvedScope(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	now := time.Now().UTC()
	stamp := now.Format(time.RFC3339)
	old := now.Add(-24 * time.Hour).Format(time.RFC3339)
	for _, scope := range []struct{ name, decl string }{
		{"explicit projects only", `{"present":true,"projects":["p0","p1"],"exclude":{"projects":["legacy"],"clusters":[{"projectId":"p1","location":"l","clusterName":"gone"}]}}`},
		{"explicit projects with a number exclusion", `{"present":true,"projects":["p0"],"exclude":{"projects":["123456"]}}`},
		{"no scope block", `{"present":false}`},
	} {
		decl := scopeFrom(t, scope.decl)
		targets := []clusterTarget{
			{Project: "p0", Location: "l", Cluster: "c"},
			{Project: "p1", Location: "l", Cluster: "c"},
			{Project: "p1", Location: "l", Cluster: "gone"},
			{Project: "mgmt", Location: "l", Cluster: "c"},
			{Project: "legacy", Location: "l", Cluster: "c"},
			{Project: "elsewhere", Location: "l", Cluster: "c"},
		}
		noDoc := &Gateway{cfg: &Config{ManagementProject: "mgmt"}, log: logger}
		want := make([]string, len(targets))
		for i, target := range targets {
			want[i] = fmt.Sprint(noDoc.checkScope(decl, target))
		}
		sources := map[string]*fakeResolvedSource{
			"absent":     {},
			"unreadable": {err: errors.New("forbidden")},
			"stale": {doc: &resolvedScope{V: 1, ResolvedAt: old, MemberHash: memberHash(decl), State: "ok",
				Projects: []resolvedRow{{ID: "elsewhere", Outcome: "ok", ConfirmedAt: old}}}},
			"another membership": {doc: &resolvedScope{V: 1, ResolvedAt: stamp, MemberHash: "sha256:other", State: "ok"}},
			"current, listing an out-of-scope project": {doc: &resolvedScope{V: 1, ResolvedAt: stamp, MemberHash: memberHash(decl),
				State: "ok", Projects: []resolvedRow{{ID: "elsewhere", Outcome: "ok", ConfirmedAt: stamp}}}},
		}
		for name, src := range sources {
			t.Run(scope.name+", document "+name, func(t *testing.T) {
				g := &Gateway{cfg: &Config{ManagementProject: "mgmt"}, log: logger, resolvedScope: src}
				// The indexed path too, which the delegate tool's page and
				// the delegation checks use.
				verdict := g.scopeVerdict(decl, newResolvedIndex(src.doc, decl), true, now)
				for i, target := range targets {
					if got := fmt.Sprint(g.checkScope(decl, target)); got != want[i] {
						t.Errorf("%s: %s with the document, %s without", target, got, want[i])
					}
					if got := fmt.Sprint(verdict(target)); got != want[i] {
						t.Errorf("%s: indexed verdict %s with the document, %s without", target, got, want[i])
					}
				}
			})
		}
		// The admitted ones are admitted: the explicit projects and the
		// management project, as before.
		if scope.name == "explicit projects only" {
			for _, i := range []int{0, 1, 3} {
				if want[i] != "<nil>" {
					t.Errorf("%s refused with no document: %s", targets[i], want[i])
				}
			}
		}
	}
}

// TestTheConsoleScopeKeysChangeNoAdmission (#10228): a document carrying the
// console scope page's optional keys (containers, boundary, retiring,
// retiringOmitted), read through the gateway's own reader, admits exactly the
// targets the same document without them does. A project listed only as
// retiring is refused like any project with no row, so a gateway that
// predates the keys can never admit one.
func TestTheConsoleScopeKeysChangeNoAdmission(t *testing.T) {
	t.Parallel()
	decl := folderScope(t)
	base := freshDoc(decl, okRow("p1"), okRow("p2"))
	raw, err := json.Marshal(base)
	if err != nil {
		t.Fatal(err)
	}
	var withKeys map[string]any
	if err := json.Unmarshal(raw, &withKeys); err != nil {
		t.Fatal(err)
	}
	withKeys["containers"] = []any{map[string]any{"id": "folders/111111111111", "outcome": "ok", "projects": 2}}
	withKeys["boundary"] = true
	withKeys["retiring"] = []any{map[string]any{"id": "p-gone", "via": []any{"folders/111111111111"}, "absentSince": base.ResolvedAt}}
	withKeys["retiringOmitted"] = 3
	extended, err := json.Marshal(withKeys)
	if err != nil {
		t.Fatal(err)
	}
	read := func(body []byte) *resolvedScope {
		t.Helper()
		client := fake.NewSimpleClientset(&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "ns", Name: "rs"},
			Data:       map[string]string{resolvedScopeDataKey: string(body)},
		})
		doc, err := newConfigMapResolvedScope(client, "ns", "rs").read(context.Background())
		if err != nil {
			t.Fatalf("read: %v", err)
		}
		return doc
	}
	plain, keyed := read(raw), read(extended)
	for _, project := range []string{"p1", "p2", "p-gone", "p-never"} {
		target := clusterTarget{Project: project, Location: "us-east1", Cluster: "prod"}
		want := checkResolvedScope(plain, decl, resolvedNow, target)
		got := checkResolvedScope(keyed, decl, resolvedNow, target)
		if (want == nil) != (got == nil) || (want != nil && want.Error() != got.Error()) {
			t.Fatalf("%s: with the console keys %v, without %v; want the same verdict", project, got, want)
		}
	}
	if err := checkResolvedScope(keyed, decl, resolvedNow, clusterTarget{Project: "p-gone", Location: "us-east1", Cluster: "prod"}); err == nil ||
		!strings.Contains(err.Error(), "can't confirm") {
		t.Fatalf("a retiring-only project: %v, want refused as unconfirmed", err)
	}
}

// TestResolvedClustersOfReadsAnEntryWithTheCompletenessKeysUnchanged: the
// publisher writes `complete`, and `missingLocations` beside `complete: false`,
// on each clusters entry (#10388). A gateway from before that release decodes
// the entry with plain json.Unmarshal, which skips the unknown keys, so it reads
// the same `at` and clusters it read without them: the readers-first proof for
// an older gateway under a newer publisher.
func TestResolvedClustersOfReadsAnEntryWithTheCompletenessKeysUnchanged(t *testing.T) {
	t.Parallel()
	const at = "2026-12-18T10:00:00Z"
	read := func(clusters string) map[string]resolvedClusters {
		t.Helper()
		doc := &resolvedScope{V: resolvedScopeVersion, State: resolvedScopeStateOK, Clusters: json.RawMessage(clusters)}
		got, ok := resolvedClustersOf(doc)
		if !ok {
			t.Fatalf("resolvedClustersOf(%s) read no map", clusters)
		}
		return got
	}
	without := read(`{
		"team-a": {"at": "` + at + `", "clusters": [["us-central1-a", "prod"]]},
		"team-b": {"at": "` + at + `", "clusters": []}
	}`)
	with := read(`{
		"team-a": {"at": "` + at + `", "clusters": [["us-central1-a", "prod"]], "complete": false, "missingLocations": ["us-central1-b", "us-east1"]},
		"team-b": {"at": "` + at + `", "clusters": [], "complete": true}
	}`)
	if len(with) != 2 || len(without) != 2 {
		t.Fatalf("entries read: %d with the keys, %d without; want 2 and 2", len(with), len(without))
	}
	for project, want := range without {
		got, ok := with[project]
		if !ok || got.At != want.At || fmt.Sprint(got.Clusters) != fmt.Sprint(want.Clusters) || len(got.Clusters) != len(want.Clusters) {
			t.Errorf("%s with the completeness keys = %+v (present %v), want %+v", project, got, ok, want)
		}
	}
	if fmt.Sprint(with["team-a"].Clusters) != "[[us-central1-a prod]]" || with["team-a"].At != at {
		t.Errorf("team-a = %+v, want at %s and one cluster us-central1-a/prod", with["team-a"], at)
	}
}

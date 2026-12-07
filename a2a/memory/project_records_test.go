package memory

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const testProjectRepo = "acme/project"

func projectRecord(id string, sources ...RecordSource) Record {
	return Record{
		Meta: RecordMeta{
			ID: id, Type: RecordTypeLesson, Status: StatusProposed, Title: "Checkout crash loop fixed by raising memory",
			Date: "2026-12-01", Repo: testProjectRepo, Role: RoleProject,
			Scope:   RecordScope{Paths: []string{"apps/checkout/**"}},
			Sources: sources,
		},
		Body: "## Summary\nCheckout crash loop.\n",
	}
}

var goodPR = RecordSource{Type: SourceTypePR, Ref: "acme/gitops#297"}

func TestASourceParsesOnlyInItsTypesGrammar(t *testing.T) {
	cases := []struct {
		src  RecordSource
		want string
	}{
		{RecordSource{Type: "pr", Ref: "acme/gitops#297"}, ""},
		{RecordSource{Type: "issue", Ref: "acme/gitops#1"}, ""},
		{RecordSource{Type: "incident", Ref: "acme-prod/us-central1/web/checkout@INC-42"}, ""},
		{RecordSource{Type: "incident", Ref: "acme-prod/us-central1-a/web/checkout@2026-12-01T10:00:00Z"}, ""},
		{RecordSource{Type: "record", Ref: "LES-2026-001"}, SourceRefusalUnknownType},
		{RecordSource{Type: "", Ref: "acme/gitops#297"}, SourceRefusalUnknownType},
		{RecordSource{Type: "PR", Ref: "acme/gitops#297"}, SourceRefusalUnknownType},
		{RecordSource{Type: "pr", Ref: "acme/gitops#0"}, SourceRefusalBadRef},
		{RecordSource{Type: "pr", Ref: "acme/gitops"}, SourceRefusalBadRef},
		{RecordSource{Type: "pr", Ref: "https://github.com/acme/gitops/pull/297"}, SourceRefusalBadRef},
		{RecordSource{Type: "issue", Ref: "acme/gitops#12 and more"}, SourceRefusalBadRef},
		{RecordSource{Type: "incident", Ref: "web/checkout@INC-42"}, SourceRefusalBadRef},
		{RecordSource{Type: "incident", Ref: "acme-prod/us-central1/web/checkout"}, SourceRefusalBadRef},
		{RecordSource{Type: "incident", Ref: "acme-prod/us-central1/web/checkout@has space"}, SourceRefusalBadRef},
		{RecordSource{Type: "incident", Ref: "acme-prod/us-central1/web/checkout@INC-42/../x"}, SourceRefusalBadRef},
	}
	for _, c := range cases {
		if got := SourceRefusal(c.src); got != c.want {
			t.Errorf("SourceRefusal(%+v) = %q, want %q", c.src, got, c.want)
		}
	}
}

// The cases decision_memory.py's checker is held to as well, so the two can't drift.
func TestSourcesAgreeWithTheSharedFixture(t *testing.T) {
	raw, err := os.ReadFile("testdata/record_sources.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Type, Ref, Want string } `json:"cases"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) < 10 {
		t.Fatalf("fixture has %d cases", len(fixture.Cases))
	}
	for _, c := range fixture.Cases {
		if got := SourceRefusal(RecordSource{Type: c.Type, Ref: c.Ref}); got != c.Want {
			t.Errorf("SourceRefusal(%q, %q) = %q, want %q", c.Type, c.Ref, got, c.Want)
		}
	}
}

// The record cases decision_memory.py is held to as well: each sources list
// is read from frontmatter as written, validated, tagged, and written back
// unchanged, free-form entries included.
func TestRecordSourcesAgreeWithTheSharedFixture(t *testing.T) {
	raw, err := os.ReadFile("testdata/record_sources.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Records []struct {
			Name, Role, Want string
			Sources          json.RawMessage
			Tags             []string
		} `json:"records"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Records) < 15 {
		t.Fatalf("fixture has %d record cases", len(fixture.Records))
	}
	for _, c := range fixture.Records {
		t.Run(c.Name, func(t *testing.T) {
			role := RoleProject
			if c.Role != "project" {
				role = RoleManaged
			}
			fm := "id: LES-2026-150\ntype: lesson\nstatus: proposed\ntitle: Checkout crash loop\ndate: \"2026-12-01\"\nrepo: " + testProjectRepo + "\nrole: " + role + "\nscope:\n  paths: [apps/checkout/**]\n"
			if c.Sources != nil {
				fm += "sources: " + string(c.Sources) + "\n"
			}
			rec, err := ParseRecord("---\n"+fm+"---\n\n## Summary\nx\n", "knowledge/lessons/LES-2026-150.md")
			if err != nil {
				t.Fatalf("parse: %v", err)
			}
			got := ""
			for _, e := range ValidateRecord(rec) {
				if after, ok := strings.CutPrefix(e, "sources: "); ok {
					got = after
				}
			}
			if got != c.Want {
				t.Errorf("sources refusal %q, want %q", got, c.Want)
			}
			var tags []string
			for _, tag := range rec.Tags() {
				if after, ok := strings.CutPrefix(tag, sourceTagPrefix); ok {
					tags = append(tags, after)
				}
			}
			slices.Sort(tags)
			if !slices.Equal(tags, c.Tags) && len(tags)+len(c.Tags) > 0 {
				t.Errorf("source tags %v, want %v", tags, c.Tags)
			}
			text, err := RenderRecord(rec.Meta, rec.Body)
			if err != nil {
				t.Fatal(err)
			}
			again, err := ParseRecord(text, rec.Path)
			if err != nil {
				t.Fatalf("re-parse: %v", err)
			}
			if !slices.Equal(again.Meta.Sources, rec.Meta.Sources) {
				t.Errorf("written back as %+v, read as %+v", again.Meta.Sources, rec.Meta.Sources)
			}
			// An empty list is dropped on write (omitempty), as before.
			if c.Sources != nil && string(c.Sources) != "[]" {
				var want, back any
				_ = json.Unmarshal(c.Sources, &want)
				b, _ := json.Marshal(again.Meta.Sources)
				_ = json.Unmarshal(b, &back)
				if !reflect.DeepEqual(want, back) {
					t.Errorf("written back as %s, want %s", b, c.Sources)
				}
			}
		})
	}
}

func TestAProjectRecordIsTaggedProjectAndNeverShared(t *testing.T) {
	tags := projectRecord("LES-2026-105", goodPR, RecordSource{Type: "incident", Ref: "acme-prod/us-central1/web/checkout@INC-1"}).Tags()
	if slices.Contains(tags, SharedTag) {
		t.Errorf("project record tags %v carry %s", tags, SharedTag)
	}
	for _, want := range []string{"project:" + testProjectRepo, "source:pr", "source:incident", "role:project"} {
		if !slices.Contains(tags, want) {
			t.Errorf("project record tags %v lack %q", tags, want)
		}
	}
	for _, tag := range tags {
		if strings.Contains(tag, "acme/gitops#297") || strings.Contains(tag, "INC-1") {
			t.Errorf("a source ref reached the tags: %q", tag)
		}
	}
	shared := projectRecord("LES-2026-106", goodPR)
	shared.Meta.Role = RoleManaged
	if tags := shared.Tags(); !slices.Contains(tags, SharedTag) || slices.ContainsFunc(tags, func(t string) bool { return strings.HasPrefix(t, ProjectTagPrefix) }) {
		t.Errorf("shared record tags %v, want scope:shared and no project tag", tags)
	}
}

func TestTheConfiguredProjectRoleWinsOverTheFile(t *testing.T) {
	file := projectRecord("LES-2026-107", goodPR)
	file.Meta.Role = RoleManaged // what the file declares
	out := NormalizeRepoRecords(testProjectRepo, RoleProject, []Record{file})
	if len(out) != 1 || !out[0].IsProject() {
		t.Fatalf("normalized %+v, want a project record", out)
	}
	if out[0].Meta.Untrusted {
		t.Error("a project record was marked untrusted like a context one")
	}
	out[0].Meta.Sources[0].Ref = "changed"
	if file.Meta.Sources[0].Ref == "changed" {
		t.Error("normalization shares the sources slice with its input")
	}
}

func TestBlueprintDigestLeavesProjectRecordsOut(t *testing.T) {
	shared := projectRecord("LES-2026-108", goodPR)
	shared.Meta.Role = RoleManaged
	digest := BuildBlueprintDigest("acme/gitops", []Record{projectRecord("LES-2026-109", goodPR), shared}, "test", nil)
	if slices.Contains(digest.ProposedIDs, "LES-2026-109") || digest.Counts.Proposed != 1 {
		t.Errorf("digest proposed %v (count %d), want the shared record alone", digest.ProposedIDs, digest.Counts.Proposed)
	}
	for _, r := range digest.Records {
		if r.ID == "LES-2026-109" {
			t.Errorf("project record in digest records: %+v", r)
		}
	}
}

func TestPendingLeavesProjectRecordsOut(t *testing.T) {
	ctx := context.Background()
	repoDir := t.TempDir()
	for _, rec := range []Record{projectRecord("LES-2026-110", goodPR), func() Record {
		r := projectRecord("LES-2026-111")
		r.Meta.Role = ""
		r.Meta.Repo = ""
		return r
	}()} {
		r := rec
		if err := SaveRecord(repoDir, &r); err != nil {
			t.Fatal(err)
		}
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	resp := cur.HandleQuery(ctx, MemoryQueryRequest{Action: "pending"})
	if resp.Error != "" {
		t.Fatal(resp.Error)
	}
	var ids []string
	for _, r := range resp.Records {
		ids = append(ids, r.ID)
	}
	if !slices.Equal(ids, []string{"LES-2026-111"}) {
		t.Errorf("pending = %v, want the shared proposed record alone", ids)
	}
}

func TestTheSharedQuerySubjectRefusesProjectTags(t *testing.T) {
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	for _, tag := range []string{"project:" + testProjectRepo, "PROJECT:x", " project:", "role:project", "Role:Project"} {
		resp := cur.HandleQuery(context.Background(), MemoryQueryRequest{Query: "checkout", Tags: []string{SharedTag, tag}})
		if !strings.Contains(resp.Error, "is not allowed on shared decision memory queries") || len(resp.Results) != 0 {
			t.Errorf("tag %q: %+v, want a refusal", tag, resp)
		}
	}
}

func TestASharedQueryNeverReturnsAProjectRecord(t *testing.T) {
	var recalls atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/default/banks/kube-agents-decisions/memories/recall", func(w http.ResponseWriter, _ *http.Request) {
		recalls.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{"results": []HindsightRecallResult{
			{ID: "LES-2026-120", DocumentID: "okf:" + testProjectRepo + ":LES-2026-120", Text: "project text by doc", Tags: []string{"kind:lesson"}},
			{ID: "LES-2026-121", DocumentID: "okf:other/repo:LES-2026-121", Text: "project text by tag", Tags: []string{"project:other/repo"}},
			{ID: "LES-2026-122", DocumentID: "okf:other/repo:LES-2026-122", Text: "project text by role", Tags: []string{"Role:Project"}},
			{ID: "LES-2026-123", DocumentID: "okf:acme/gitops:LES-2026-123", Text: "shared checkout lesson", Tags: []string{SharedTag, "kind:lesson"}},
		}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops", Hindsight: NewHindsightClient(srv.URL, DefaultBankID)})
	if err != nil {
		t.Fatal(err)
	}
	cur.mu.Lock()
	cur.indexedRepoRecords = map[string][]Record{testProjectRepo: {projectRecord("LES-2026-120", goodPR)}}
	cur.mu.Unlock()
	for _, req := range []MemoryQueryRequest{
		{Query: "checkout"},
		{Query: "checkout", Tags: []string{"kind:lesson"}},
		{Query: "checkout", Tags: []string{"kind:lesson", "status:proposed"}, TagsMatch: "any"},
		{Query: "", Path: "apps/checkout/x.yaml", Tags: []string{"kind:lesson"}},
	} {
		resp := cur.HandleQuery(context.Background(), req)
		for _, r := range resp.Results {
			if strings.Contains(r.Text, "project text") || strings.HasPrefix(r.ID, "LES-2026-12") && r.ID != "LES-2026-123" {
				t.Errorf("query %+v returned project result %+v", req, r)
			}
		}
		for _, d := range resp.Records {
			if d.ID == "LES-2026-120" {
				t.Errorf("query %+v returned project digest %+v", req, d)
			}
		}
	}
	if recalls.Load() == 0 {
		t.Fatal("the bank was never asked, so its filter went untested")
	}
}

func TestAProjectRecordIsNeverRetainedInTheSharedBank(t *testing.T) {
	var retains atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			retains.Add(1)
		}
		_, _ = w.Write([]byte(`{}`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	if err := NewHindsightClient(srv.URL, DefaultBankID).RetainRecord(context.Background(), testProjectRepo, projectRecord("LES-2026-130", goodPR)); err != nil {
		t.Fatal(err)
	}
	if n := retains.Load(); n != 0 {
		t.Errorf("a project record reached the shared bank (%d writes)", n)
	}
}

func TestAnOutcomeCarriesItsSourcesOntoTheProposedRecord(t *testing.T) {
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	srcs := []RecordSource{goodPR, {Type: SourceTypeIssue, Ref: "acme/gitops#12"}}
	if _, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
		Schema: OutcomeSchema, Kind: OutcomeProposed, RecordID: "LES-2026-140", RecordType: RecordTypeLesson,
		Repo: "acme/infra", PRNumber: 297, Title: "Raise checkout memory limit", Rule: "Keep checkout memory >= 512Mi.",
		Sources: srcs,
	}, ""); err != nil {
		t.Fatal(err)
	}
	recs, err := LoadRecords(cur.cfg.RepoDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, r := range recs {
		if r.Meta.ID == "LES-2026-140" {
			if !slices.Equal(r.Meta.Sources, srcs) {
				t.Fatalf("sources on the saved record %+v, want %+v", r.Meta.Sources, srcs)
			}
			return
		}
	}
	t.Fatal("LES-2026-140 was not saved")
}

// An outcome naming a project record would rebuild it without its role and
// put it in the shared bank; the curator refuses and leaves the file alone.
func TestAnOutcomeCannotRewriteAProjectRecord(t *testing.T) {
	repoDir := t.TempDir()
	proj := projectRecord("LES-2026-150", goodPR)
	if err := SaveRecord(repoDir, &proj); err != nil {
		t.Fatal(err)
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = cur.ProcessOutcome(context.Background(), OutcomeEvent{
		Schema: OutcomeSchema, Kind: OutcomeProposed, RecordID: "LES-2026-150", RecordType: RecordTypeLesson,
		Repo: "acme/infra", PRNumber: 298, Title: "Raise checkout memory limit", Rule: "Keep checkout memory >= 512Mi.",
	}, "")
	if err == nil || !strings.Contains(err.Error(), "project record") {
		t.Fatalf("err = %v, want the project-record refusal", err)
	}
	recs, err := LoadRecords(repoDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, r := range recs {
		if r.Meta.ID == "LES-2026-150" && !r.IsProject() {
			t.Fatalf("project record lost its role: %+v", r.Meta)
		}
	}
}

func TestProjectRecordsNeverSeedARecurrence(t *testing.T) {
	lessons := func(role string) []Record {
		var recs []Record
		for i, cluster := range []string{"c1", "c2", "c3"} {
			r := projectRecord("LES-2026-16"+string(rune('0'+i)), goodPR)
			r.Meta.Role = role
			r.Meta.Status = StatusActive
			r.Meta.Scope.Clusters = []string{cluster}
			r.Meta.Scope.Checks = []string{"memory-limit"}
			recs = append(recs, r)
		}
		return recs
	}
	graduate := func(recs []Record) []string {
		cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: testProjectRepo, RecurrenceThreshold: 2})
		if err != nil {
			t.Fatal(err)
		}
		got, err := cur.graduateRecurrencesWithChecker(context.Background(), testProjectRepo, recs, 2026, "2026-12-05",
			func(*RecordGuard, []string) bool { return true }, false)
		if err != nil {
			t.Fatal(err)
		}
		return got
	}
	if got := graduate(lessons("")); len(got) == 0 {
		t.Fatal("control: the same lessons as shared records should graduate")
	}
	if got := graduate(lessons(RoleProject)); len(got) != 0 {
		t.Fatalf("graduated %v from project records", got)
	}
}

func TestAGitVerifiedProjectRecordNeverBacksAnOutcome(t *testing.T) {
	rec := projectRecord("LES-2026-170", goodPR)
	rec.Meta.Status = StatusActive
	rec.Meta.Evidence.PullRequest = "acme/gitops#297"
	if errs := ValidateRecord(rec); len(errs) != 0 {
		t.Fatalf("fixture invalid: %v", errs)
	}
	shared := rec
	shared.Meta.Role = ""
	if _, ok := verifiedGitActiveRecord(map[string]Record{rec.Meta.ID: shared}, rec.Meta.ID); !ok {
		t.Fatal("control: the shared twin should verify")
	}
	if _, ok := verifiedGitActiveRecord(map[string]Record{rec.Meta.ID: rec}, rec.Meta.ID); ok {
		t.Fatal("a project record verified as an outcome's git record")
	}
}

// A repo indexed as managed or context never turns a file's project record
// into a shared one.
func TestAFileProjectRoleIsNeverDowngradedByTheConfiguredRole(t *testing.T) {
	for _, role := range []string{RoleManaged, RoleContext} {
		out := NormalizeRepoRecords("acme/gitops", role, []Record{projectRecord("LES-2026-180", goodPR)})
		if len(out) != 1 || !out[0].IsProject() {
			t.Errorf("configured %s: %+v, want the project role kept", role, out)
		}
	}
	shared := projectRecord("LES-2026-181", goodPR)
	shared.Meta.Role = RoleContext
	if out := NormalizeRepoRecords("acme/gitops", RoleManaged, []Record{shared}); len(out) != 1 || out[0].Meta.Role != RoleManaged {
		t.Errorf("control: the configured role should still win over a non-project file role: %+v", out)
	}
}

// A project record is never upserted by a sync, and a shared copy left in the
// bank from before is deleted whatever its status.
func TestASyncDeletesAnEarlierSharedCopyOfAProjectRecord(t *testing.T) {
	var writes atomic.Int32
	var deleted []string
	projDoc := "okf:" + testProjectRepo + ":LES-2026-190"
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
				{ID: projDoc, Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}},
				{ID: "okf:" + testProjectRepo + ":LES-2026-191", Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}},
			}})
		case r.Method == http.MethodDelete:
			deleted = append(deleted, r.URL.Path)
			_, _ = w.Write([]byte(`{}`))
		default:
			if strings.Contains(r.URL.Path, "/memories") {
				writes.Add(1) // bank setup (PUT bank, PATCH config) is not a record write
			}
			_, _ = w.Write([]byte(`{}`))
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	up, del, err := SyncRecordListToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), testProjectRepo,
		[]Record{projectRecord("LES-2026-190", goodPR)})
	if err != nil {
		t.Fatal(err)
	}
	if len(up) != 0 || writes.Load() != 0 {
		t.Errorf("upserted %v (%d writes), want none", up, writes.Load())
	}
	if !slices.Equal(del, []string{projDoc}) {
		t.Errorf("deleted %v, want only the project record's stale copy %s (the other proposed doc is kept)", del, projDoc)
	}
}

// An event with no record id must not dedupe onto a project record's id.
func TestAnOutcomeWithoutAnIDNeverMatchesAProjectRecord(t *testing.T) {
	repoDir := t.TempDir()
	proj := projectRecord("LES-2026-195", goodPR)
	proj.Meta.Repo = "acme/infra"
	proj.Meta.Evidence.PullRequest = "https://github.com/acme/infra/pull/297 (#297)"
	if err := SaveRecord(repoDir, &proj); err != nil {
		t.Fatal(err)
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
		Schema: OutcomeSchema, Kind: OutcomeProposed, RecordType: RecordTypeLesson,
		Repo: "acme/infra", PRNumber: 297, Title: proj.Meta.Title, Rule: "Keep checkout memory >= 512Mi.",
	}, ""); err != nil {
		t.Fatal(err)
	}
	recs, err := LoadRecords(repoDir)
	if err != nil {
		t.Fatal(err)
	}
	var sawNew bool
	for _, r := range recs {
		if r.Meta.ID == "LES-2026-195" && !r.IsProject() {
			t.Fatalf("project record rewritten as shared: %+v", r.Meta)
		}
		if r.Meta.ID != "LES-2026-195" {
			sawNew = true
		}
	}
	if !sawNew {
		t.Fatal("the event built no record of its own")
	}
}

// Every outcome kind carries the event's sources onto the record it writes, or
// keeps the record's own; none drops them.
func TestEveryOutcomeKindKeepsOrCarriesSources(t *testing.T) {
	srcs := []RecordSource{goodPR, {Type: SourceTypeIssue, Ref: "acme/gitops#12"}}
	for _, kind := range []OutcomeKind{OutcomePRMergedPersists, OutcomeRefused, OutcomeRetired} {
		t.Run(string(kind), func(t *testing.T) {
			repoDir := t.TempDir()
			cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
			if err != nil {
				t.Fatal(err)
			}
			res, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
				Schema: OutcomeSchema, Kind: kind, RecordType: RecordTypeLesson,
				Repo: "acme/infra", PRNumber: 310, Title: "Checkout memory floor", Rule: "Keep checkout memory >= 512Mi.",
				Sources: srcs,
			}, "")
			if err != nil {
				t.Fatal(err)
			}
			recs, err := LoadRecords(repoDir)
			if err != nil {
				t.Fatal(err)
			}
			for _, r := range recs {
				if r.Meta.ID == res.RecordID {
					if !slices.Equal(r.Meta.Sources, srcs) {
						t.Fatalf("%s wrote sources %+v, want %+v", kind, r.Meta.Sources, srcs)
					}
					return
				}
			}
			t.Fatalf("%s saved no record %q (have %d)", kind, res.RecordID, len(recs))
		})
	}
}

func TestAPersistsOutcomeKeepsTheRecordsOwnSources(t *testing.T) {
	repoDir := t.TempDir()
	rec := projectRecord("LES-2026-210", goodPR)
	rec.Meta.Role, rec.Meta.Repo = "", "acme/infra"
	rec.Meta.Evidence.PullRequest = "https://github.com/acme/infra/pull/311 (#311)"
	if err := SaveRecord(repoDir, &rec); err != nil {
		t.Fatal(err)
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
		Schema: OutcomeSchema, Kind: OutcomePRMergedPersists, RecordID: "LES-2026-210", RecordType: RecordTypeLesson,
		Repo: "acme/infra", PRNumber: 311,
	}, ""); err != nil {
		t.Fatal(err)
	}
	recs, _ := LoadRecords(repoDir)
	for _, r := range recs {
		if r.Meta.ID == "LES-2026-210" {
			if !slices.Equal(r.Meta.Sources, []RecordSource{goodPR}) {
				t.Fatalf("persists rewrote sources to %+v", r.Meta.Sources)
			}
			return
		}
	}
	t.Fatal("LES-2026-210 missing")
}

// An event's OKF sources are kept as written, and only a passing typed entry
// is tagged.
func TestAnOutcomesFreeFormSourcesAreKeptAndNeverTagged(t *testing.T) {
	repoDir := t.TempDir()
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	var sources []RecordSource
	if err := json.Unmarshal([]byte(`["https://example.com/postmortem", {"type": "url", "ref": "https://example.com/x"}, {"title": "Runbook", "pages": [1, 2], "url": "https://example.com/rb"}, {"type": "pr", "ref": "acme/gitops#9"}]`), &sources); err != nil {
		t.Fatal(err)
	}
	if _, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
		Schema: OutcomeSchema, Kind: OutcomeProposed, RecordType: RecordTypeLesson,
		Repo: "acme/infra", PRNumber: 312, Title: "x", Rule: "y", Sources: sources,
	}, ""); err != nil {
		t.Fatal(err)
	}
	recs, _ := LoadRecords(repoDir)
	if len(recs) != 1 {
		t.Fatalf("wrote %d records, want 1", len(recs))
	}
	var want, got any
	wb, _ := json.Marshal(sources)
	gb, _ := json.Marshal(recs[0].Meta.Sources)
	_ = json.Unmarshal(wb, &want)
	_ = json.Unmarshal(gb, &got)
	if !reflect.DeepEqual(want, got) {
		t.Errorf("sources came back %s, want %s", gb, wb)
	}
	if errs := ValidateRecord(recs[0]); slices.ContainsFunc(errs, func(e string) bool { return strings.HasPrefix(e, "sources:") }) {
		t.Errorf("a shared record's sources were refused: %v", errs)
	}
	tags := recs[0].Tags()
	if !slices.Contains(tags, "source:pr") || slices.Contains(tags, "source:url") {
		t.Errorf("tags %v: want source:pr from the passing entry and no source:url", tags)
	}
}

// An event entry OKF doesn't allow, or a failing typed entry, refuses the
// event before anything is written, so a record's good sources are never
// replaced by one.
func TestAnOutcomeWithABadSourceWritesNothing(t *testing.T) {
	repoDir := t.TempDir()
	rec := projectRecord("LES-2026-230", goodPR)
	rec.Meta.Role, rec.Meta.Repo = "", "acme/infra"
	if err := SaveRecord(repoDir, &rec); err != nil {
		t.Fatal(err)
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{`[""]`, `["  "]`, `[null]`, `[{}]`, `[5]`, `[{"n": 1}]`, `[{"title": ""}]`, `[{"title": "x", "url": null}]`, `[{"type": "pr", "ref": "acme/gitops"}]`, `[{"type": "ticket", "ref": ""}]`} {
		var sources []RecordSource
		if err := json.Unmarshal([]byte(bad), &sources); err != nil {
			t.Fatal(err)
		}
		for _, kind := range []OutcomeKind{OutcomeProposed, OutcomeRefused} {
			_, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
				Schema: OutcomeSchema, Kind: kind, RecordID: "LES-2026-230", RecordType: RecordTypeLesson,
				Repo: "acme/infra", PRNumber: 312, Title: "x", Rule: "y", ReviewerReason: "closed", Sources: sources,
			}, "")
			if err == nil || !strings.Contains(err.Error(), "outcome sources") {
				t.Errorf("%s with sources %s: err = %v, want the sources refusal", kind, bad, err)
			}
		}
	}
	recs, _ := LoadRecords(repoDir)
	if len(recs) != 1 || recs[0].Meta.Status != StatusProposed || !slices.Equal(recs[0].Meta.Sources, []RecordSource{goodPR}) {
		t.Fatalf("a refused event changed the records: %+v", recs)
	}
}

// Refusing or retiring a record in place takes the event's sources when it
// carries any.
func TestAnInPlaceRefusalOrRetirementTakesTheEventsSources(t *testing.T) {
	newer := []RecordSource{{Type: SourceTypeIssue, Ref: "acme/infra#40"}}
	for _, kind := range []OutcomeKind{OutcomeRefused, OutcomeRetired} {
		t.Run(string(kind), func(t *testing.T) {
			repoDir := t.TempDir()
			rec := projectRecord("LES-2026-220", goodPR)
			rec.Meta.Role, rec.Meta.Repo = "", "acme/infra"
			if err := SaveRecord(repoDir, &rec); err != nil {
				t.Fatal(err)
			}
			cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
				Schema: OutcomeSchema, Kind: kind, RecordID: "LES-2026-220", RecordType: RecordTypeLesson,
				Repo: "acme/infra", PRNumber: 313, ReviewerReason: "closed", Sources: newer,
			}, ""); err != nil {
				t.Fatal(err)
			}
			recs, _ := LoadRecords(repoDir)
			for _, r := range recs {
				if r.Meta.ID == "LES-2026-220" {
					if r.Meta.Status == StatusProposed {
						t.Fatalf("%s left the record proposed; the in-place path wasn't taken", kind)
					}
					if !slices.Equal(r.Meta.Sources, newer) {
						t.Fatalf("%s kept sources %+v, want the event's %+v", kind, r.Meta.Sources, newer)
					}
					return
				}
			}
			t.Fatal("LES-2026-220 missing")
		})
	}
}

// An external doc that names itself project memory stays project memory when
// it fails the record check and takes the frontmatter fallback, so a sync
// never retains it as a shared record.
func TestAnExternalDocNamingItselfProjectStaysProject(t *testing.T) {
	for name, tc := range map[string]struct{ path, text string }{
		"no source": {"docs/decisions/0001-cutover.md",
			"---\nid: DEC-2026-010\ntype: decision\nrole: project\ntitle: Cut over checkout\n---\nBody.\n"},
		"not a DEC or LES id": {"docs/adr/ADR-0001.md",
			"---\nid: ADR-0001\ntype: adr\nrole: Project\ntitle: Pick a queue\nsources:\n  - type: pr\n    ref: acme/gitops#297\n---\nBody.\n"},
	} {
		t.Run(name, func(t *testing.T) {
			rec, _ := parseExternalDocRecord(tc.text, tc.path)
			if !rec.IsProject() {
				t.Fatalf("role %q, want the file's project role kept", rec.Meta.Role)
			}
		})
	}
	shared, _ := parseExternalDocRecord("---\nid: ADR-0002\ntype: adr\ntitle: Pick a cache\n---\nBody.\n", "docs/adr/ADR-0002.md")
	if shared.IsProject() {
		t.Fatal("a doc naming no role came out as project memory")
	}
}

// A project record whose repo names another repository goes the secondary
// way; it is never retained there either, its earlier shared copy under that
// repository is deleted, and it isn't reported as upserted.
func TestASyncDeletesASharedCopyOfAProjectRecordNamingAnotherRepository(t *testing.T) {
	repoDir := t.TempDir()
	proj := projectRecord("LES-2026-196", goodPR) // repo: testProjectRepo, not the primary
	if err := SaveRecord(repoDir, &proj); err != nil {
		t.Fatal(err)
	}
	var writes atomic.Int32
	var deleted []string
	stale := "okf:" + testProjectRepo + ":LES-2026-196"
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
				{ID: stale, Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}},
				{ID: "okf:" + testProjectRepo + ":LES-2026-197", Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}},
			}})
		case r.Method == http.MethodDelete:
			deleted = append(deleted, r.URL.Path)
			_, _ = w.Write([]byte(`{}`))
		default:
			if strings.Contains(r.URL.Path, "/memories") {
				writes.Add(1)
			}
			_, _ = w.Write([]byte(`{}`))
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	up, del, err := SyncRecordsToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), "acme/gitops", repoDir)
	if err != nil {
		t.Fatal(err)
	}
	if slices.Contains(up, "LES-2026-196") || writes.Load() != 0 {
		t.Errorf("upserted %v (%d writes), want the project record neither retained nor reported", up, writes.Load())
	}
	if !slices.Contains(del, stale) || slices.Contains(del, "okf:"+testProjectRepo+":LES-2026-197") {
		t.Errorf("deleted %v, want %s alone of the two", del, stale)
	}
}

// An outcome that only attaches a pull request to a proposed record, or names
// it with no new text, still carries the event's sources onto it.
func TestAnOutcomeAttachingToAProposedRecordCarriesItsSources(t *testing.T) {
	srcs := []RecordSource{{Type: SourceTypeIssue, Ref: "acme/gitops#12"}}
	// The first attaches a pull request to a PR-less proposed record in place;
	// the second names a closed record with no new text, which the proposed
	// builder reopens from the existing record. (Naming a proposed record with
	// no new pull request is a duplicate and writes nothing.)
	for name, tc := range map[string]struct {
		status RecordStatus
		ev     OutcomeEvent
	}{
		"attaching a pull request": {StatusProposed, OutcomeEvent{Repo: "acme/infra", PRNumber: 298}},
		"no new text":              {StatusRejected, OutcomeEvent{}},
	} {
		t.Run(name, func(t *testing.T) {
			ev := tc.ev
			repoDir := t.TempDir()
			rec := Record{Meta: RecordMeta{
				ID: "LES-2026-198", Type: RecordTypeLesson, Status: tc.status, Title: "Raise checkout memory limit",
				Date: "2026-12-01", Scope: RecordScope{Paths: []string{"apps/checkout/**"}},
			}, Body: "## Summary\nCheckout crash loop.\n"}
			if err := SaveRecord(repoDir, &rec); err != nil {
				t.Fatal(err)
			}
			cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
			if err != nil {
				t.Fatal(err)
			}
			ev.Schema, ev.Kind, ev.RecordID, ev.RecordType, ev.Sources = OutcomeSchema, OutcomeProposed, "LES-2026-198", RecordTypeLesson, srcs
			if _, err := cur.ProcessOutcome(context.Background(), ev, ""); err != nil {
				t.Fatal(err)
			}
			recs, err := LoadRecords(repoDir)
			if err != nil {
				t.Fatal(err)
			}
			for _, r := range recs {
				if r.Meta.ID == "LES-2026-198" {
					if !slices.Equal(r.Meta.Sources, srcs) {
						t.Fatalf("sources %+v, want the event's %+v", r.Meta.Sources, srcs)
					}
					return
				}
			}
			t.Fatal("LES-2026-198 is gone")
		})
	}
}

// The OKF check is Python, whose str.strip() also trims U+001C to U+001F; an
// entry made only of those is empty to it, so the curator refuses it too.
func TestAnOutcomeSourceBlankToPythonIsRefused(t *testing.T) {
	for _, raw := range []string{`"\u001c\u001d"`, `{"\u001f": "x"}`, `{"note": "\u001e"}`, `{"type": "pr", "ref": "\u001c"}`} {
		var src RecordSource
		if err := json.Unmarshal([]byte(raw), &src); err != nil {
			t.Fatalf("%s: %v", raw, err)
		}
		if OutcomeSourcesRefusal([]RecordSource{src}) == "" {
			t.Errorf("%s was accepted, want it refused as the OKF check refuses it", raw)
		}
	}
}

// An outcome naming a project record that only the Git-verified snapshot
// holds (a repository other than the primary one keeps its records there,
// not in RepoDir) is refused like one in RepoDir, and writes nothing.
func TestAnOutcomeNamingAGitVerifiedProjectRecordIsRefused(t *testing.T) {
	for _, kind := range []OutcomeKind{OutcomeApproved, OutcomeModifiedMerged, OutcomeRefused, OutcomeRetired} {
		t.Run(string(kind), func(t *testing.T) {
			verified, repoDir := t.TempDir(), t.TempDir()
			proj := projectRecord("LES-2026-199", goodPR)
			proj.Meta.Status = StatusActive
			if err := SaveRecord(verified, &proj); err != nil {
				t.Fatal(err)
			}
			cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, VerifiedRepoDir: verified, RepoID: "acme/gitops"})
			if err != nil {
				t.Fatal(err)
			}
			_, err = cur.ProcessOutcome(context.Background(), OutcomeEvent{
				Schema: OutcomeSchema, Kind: kind, RecordID: "LES-2026-199", RecordType: RecordTypeLesson,
				Repo: "acme/gitops", PRNumber: 299, Title: "Shared text under a project id", Rule: "Keep checkout memory >= 512Mi.",
			}, "")
			if err == nil || !strings.Contains(err.Error(), "project record") {
				t.Fatalf("err = %v, want the project record refused", err)
			}
			recs, err := LoadRecords(repoDir)
			if err != nil {
				t.Fatal(err)
			}
			if len(recs) != 0 {
				t.Fatalf("RepoDir holds %d records after a refused outcome", len(recs))
			}
		})
	}
}

// Without Hindsight, a dream or index report lists what a sync would have
// upserted: never a project record.
func TestANoHindsightReportNeverListsAProjectRecord(t *testing.T) {
	shared := projectRecord("LES-2026-200", goodPR)
	shared.Meta.Role, shared.Meta.Repo = "", ""
	proj := projectRecord("LES-2026-201", goodPR)
	proj.Meta.Repo = ""
	if got := sharedUpsertIDs([]Record{shared, proj, {}}); !slices.Equal(got, []string{"LES-2026-200"}) {
		t.Fatalf("sharedUpsertIDs = %v, want the shared record alone", got)
	}
	verified := t.TempDir()
	for _, r := range []Record{shared, proj} {
		if err := SaveRecord(verified, &r); err != nil {
			t.Fatal(err)
		}
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), VerifiedRepoDir: verified, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	report, err := cur.RunDreamForRepo(context.Background(), "acme/gitops")
	if err != nil {
		t.Fatal(err)
	}
	if slices.Contains(report.Upserted, "LES-2026-201") || !slices.Contains(report.Upserted, "LES-2026-200") {
		t.Fatalf("dream report upserted %v, want LES-2026-200 and not the project record", report.Upserted)
	}
}

// A doc whose frontmatter no parser can read still keeps a project role it
// names: a byte-order mark ahead of the fence, no closing fence, YAML that
// doesn't parse. Each would otherwise come out shared, body and all.
func TestAnUnreadableExternalDocNamingItselfProjectStaysProject(t *testing.T) {
	for name, text := range map[string]string{
		"byte-order mark":                     "\ufeff---\nid: ADR-0003\ntype: adr\nrole: project\ntitle: Pick a queue\n---\nBody.\n",
		"valid record with a byte-order mark": "\ufeff---\nid: DEC-2026-011\ntype: decision\nrole: project\ntitle: Cut over\n---\nBody.\n",
		"no closing fence":                    "---\nid: ADR-0004\nrole: project\ntitle: Pick a queue\nBody.\n",
		"invalid YAML":                        "---\nid: ADR-0005\nrole: \"project\"\ntitle: [unclosed\n---\nBody.\n",
		"CRLF, invalid YAML":                  "---\r\nrole: project\r\ntitle: [unclosed\r\n---\r\nBody.\r\n",
	} {
		t.Run(name, func(t *testing.T) {
			if rec, _ := parseExternalDocRecord(text, "docs/adr/ADR-0003.md"); !rec.IsProject() {
				t.Fatalf("role %q, want the file's project role kept", rec.Meta.Role)
			}
		})
	}
	for name, text := range map[string]string{
		"byte-order mark, no role": "\ufeff---\nid: ADR-0006\ntitle: Pick a cache\n---\nBody.\n",
		"role in the body only":    "# Pick a cache\n\nrole: project\n",
	} {
		t.Run(name, func(t *testing.T) {
			if rec, _ := parseExternalDocRecord(text, "docs/adr/ADR-0006.md"); rec.IsProject() {
				t.Fatal("a doc naming no project role came out as project memory")
			}
		})
	}
}

// A new record's id never repeats one a Git-verified project record holds,
// in the primary snapshot or a secondary repository's: those are in neither
// the shared bank nor the digest.
func TestANewRecordIDAvoidsAVerifiedProjectRecord(t *testing.T) {
	year := time.Now().UTC().Year()
	for name, sub := range map[string]string{
		"primary snapshot":   "",
		"secondary snapshot": filepath.Join(verifiedReposSubdir, verifiedRepoDirName(testProjectRepo)),
	} {
		t.Run(name, func(t *testing.T) {
			verified := t.TempDir()
			proj := projectRecord(fmt.Sprintf("LES-%d-001", year), goodPR)
			proj.Meta.Status = StatusActive
			if err := SaveRecord(filepath.Join(verified, sub), &proj); err != nil {
				t.Fatal(err)
			}
			cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), VerifiedRepoDir: verified, RepoID: "acme/gitops"})
			if err != nil {
				t.Fatal(err)
			}
			cur.mu.Lock()
			id := cur.nextRecordIDLocked(context.Background(), RecordTypeLesson, year)
			cur.mu.Unlock()
			if id == proj.Meta.ID {
				t.Fatalf("new record took %s, a verified project record's id", id)
			}
		})
	}
}

// staleHindsight serves the given shared documents as already in the bank
// and records every delete and memory write.
func staleHindsight(t *testing.T, docIDs ...string) (hs *HindsightClient, deleted *[]string, writes *atomic.Int32) {
	t.Helper()
	deleted, writes = &[]string{}, &atomic.Int32{}
	var mu sync.Mutex
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			var items []HindsightDocument
			for _, id := range docIDs {
				items = append(items, HindsightDocument{ID: id, Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}})
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"items": items})
		case r.Method == http.MethodDelete:
			mu.Lock()
			*deleted = append(*deleted, r.URL.Path)
			mu.Unlock()
			_, _ = w.Write([]byte(`{}`))
		default:
			if strings.Contains(r.URL.Path, "/memories") {
				writes.Add(1)
			}
			_, _ = w.Write([]byte(`{}`))
		}
	}))
	t.Cleanup(srv.Close)
	return NewHindsightClient(srv.URL, DefaultBankID), deleted, writes
}

func deletedNames(deleted []string, docID string) bool {
	for _, p := range deleted {
		if strings.Contains(p, url.PathEscape(docID)) || strings.Contains(p, docID) {
			return true
		}
	}
	return false
}

// A project record that fails the record check (here: no source) is still
// project memory: a sync never retains it and still deletes its earlier
// shared copy, under the primary repository or the one it names, and an
// index of the directory keeps it for the sync to see.
func TestAnInvalidProjectRecordStillDeletesItsSharedCopy(t *testing.T) {
	for name, repo := range map[string]string{"primary": "", "another repository": testProjectRepo} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			proj := projectRecord("LES-2026-220") // no sources: ValidateRecord refuses it
			proj.Meta.Repo = repo
			if len(ValidateRecord(proj)) == 0 {
				t.Fatal("fixture: the project record must fail the record check")
			}
			if err := SaveRecord(dir, &proj); err != nil {
				t.Fatal(err)
			}
			docRepo := "acme/gitops"
			if repo != "" {
				docRepo = repo
			}
			stale := "okf:" + docRepo + ":LES-2026-220"
			hs, deleted, writes := staleHindsight(t, stale)
			up, _, err := SyncRecordsToHindsight(context.Background(), hs, "acme/gitops", dir)
			if err != nil {
				t.Fatal(err)
			}
			if slices.Contains(up, "LES-2026-220") || writes.Load() != 0 {
				t.Errorf("upserted %v (%d writes), want the project record neither retained nor reported", up, writes.Load())
			}
			if !deletedNames(*deleted, stale) {
				t.Errorf("deleted %v, want the earlier shared copy %s deleted", *deleted, stale)
			}
			recs, err := loadSingleDirRecordsForIndex(dir)
			if err != nil {
				t.Fatal(err)
			}
			if !slices.ContainsFunc(recs, func(r Record) bool { return r.Meta.ID == "LES-2026-220" && r.IsProject() }) {
				t.Error("the index loader dropped the invalid project record before the sync could see it")
			}
		})
	}
}

// The doc fallback's raw role read covers frontmatter alone: a `role:
// project` line in the body of a doc whose frontmatter reads is not a role.
func TestARoleLineInADocBodyIsNotARole(t *testing.T) {
	for name, text := range map[string]string{
		"no role in the frontmatter":       "---\nid: ADR-0007\ntitle: Pick a queue\n---\nAn example:\n\nrole: project\n",
		"a shared role in the frontmatter": "---\nid: ADR-0008\nrole: context\ntitle: Pick a queue\n---\nrole: project\n",
	} {
		t.Run(name, func(t *testing.T) {
			if rec, _ := parseExternalDocRecord(text, "docs/adr/ADR-0007.md"); rec.IsProject() {
				t.Fatal("a role line in the body made the doc project memory")
			}
		})
	}
	if !DeclaresProjectRole("---\nid: ADR-0009\nrole: project\ntitle: [unclosed\n---\nBody.\n") {
		t.Error("a role line in unreadable frontmatter was missed")
	}
	if DeclaresProjectRole("---\nid: ADR-0009\ntitle: [unclosed\n---\nrole: project\n") {
		t.Error("a role line after the closing fence counted")
	}
}

// An external doc naming itself project memory under an explicit DEC- or
// LES- id, in RepoDir or the verified snapshot, holds its id: a new record
// never takes it, and an outcome naming it is refused.
func TestAnExternalProjectDocHoldsItsID(t *testing.T) {
	year := time.Now().UTC().Year()
	id := fmt.Sprintf("DEC-%d-001", year)
	doc := fmt.Sprintf("---\nid: %s\ntype: decision\nrole: project\ntitle: Cut over checkout\n---\nBody.\n", id)
	for _, where := range []string{"RepoDir", "verified snapshot"} {
		t.Run(where, func(t *testing.T) {
			withDoc := t.TempDir()
			p := filepath.Join(withDoc, "docs", "decisions", "0001-cutover.md")
			if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(p, []byte(doc), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg := CuratorConfig{RepoDir: withDoc, RepoID: "acme/gitops"}
			if where != "RepoDir" {
				cfg.RepoDir, cfg.VerifiedRepoDir = t.TempDir(), withDoc
			}
			cur, err := NewCurator(cfg)
			if err != nil {
				t.Fatal(err)
			}
			cur.mu.Lock()
			got := cur.nextRecordIDLocked(context.Background(), RecordTypeDecision, year)
			cur.mu.Unlock()
			if got == id {
				t.Errorf("new record took %s, an external project doc's id", got)
			}
			for _, kind := range []OutcomeKind{OutcomeApproved, OutcomeResolvedMerged, OutcomeRefused} {
				_, err = cur.ProcessOutcome(context.Background(), OutcomeEvent{
					Schema: OutcomeSchema, Kind: kind, RecordID: id, RecordType: RecordTypeDecision,
					Repo: "acme/gitops", PRNumber: 301, Title: "Shared text", Rule: "Cut over checkout.",
				}, "")
				if err == nil || !strings.Contains(err.Error(), "project record") {
					t.Errorf("%s: err = %v, want the project record refused", kind, err)
				}
			}
		})
	}
}

// A startup proposal never matches a project record, as ProcessOutcome's
// matching never does, so the catch-up doesn't skip it on that account.
func TestAStartupProposalNeverMatchesAProjectRecord(t *testing.T) {
	proj := projectRecord("LES-2026-221", goodPR)
	ev := OutcomeEvent{Schema: OutcomeSchema, Kind: OutcomeProposed, RecordType: RecordTypeLesson,
		Repo: testProjectRepo, Title: proj.Meta.Title, Rule: "Keep checkout memory >= 512Mi."}
	raw, err := json.Marshal(ev)
	if err != nil {
		t.Fatal(err)
	}
	art, err := json.Marshal(lib.Artifact{Parts: []lib.Part{{Kind: "data", Data: raw}}})
	if err != nil {
		t.Fatal(err)
	}
	env := &lib.Envelope{Payload: art}
	if _, ok := ExtractOutcomeEvent(env); !ok {
		t.Fatal("fixture: envelope not read as an outcome event")
	}
	shared := proj
	shared.Meta.Role = ""
	if !shouldSkipStartupEnvelope(env, []Record{shared}) {
		t.Fatal("control: the proposal didn't match the same record when shared")
	}
	if shouldSkipStartupEnvelope(env, []Record{proj}) {
		t.Fatal("a startup proposal matched a project record and was skipped")
	}
}

// The role is trimmed as Python's str.strip() trims it, so the curator and
// decision_memory.py agree a role ending in U+001F is project memory.
func TestARoleTrimmedAsPythonTrimsItIsProject(t *testing.T) {
	rec := projectRecord("LES-2026-222", goodPR)
	rec.Meta.Role = "project\x1f"
	if !rec.IsProject() {
		t.Fatal("a role ending in U+001F isn't project memory, while Python reads it as project")
	}
}

// A doc with a byte-order mark has its frontmatter read, not just its role.
func TestADocWithAByteOrderMarkReadsItsFrontmatter(t *testing.T) {
	rec, _ := parseExternalDocRecord("\ufeff---\nid: ADR-0011\ntitle: Pick a queue\n---\nBody.\n", "docs/adr/x.md")
	if rec.Meta.ID != "ADR-0011" || rec.Meta.Title != "Pick a queue" {
		t.Fatalf("id %q title %q, want the frontmatter's", rec.Meta.ID, rec.Meta.Title)
	}
}

// A knowledge file whose frontmatter doesn't parse (here a field of the
// wrong type) while it names itself project memory is still project memory
// to every guard: a sync deletes its earlier shared copy, an outcome naming
// it is refused, a new record never takes its id, and the index filters
// keep it for the sync.
func TestAnUnreadableProjectKnowledgeFileStaysProject(t *testing.T) {
	year := time.Now().UTC().Year()
	id := fmt.Sprintf("LES-%d-001", year)
	text := fmt.Sprintf("---\nid: %s\ntype: lesson\nrole: project  # planner memory\ntitle: Checkout\nscope: \"**\"\n---\nBody.\n", id)
	dir := t.TempDir()
	p := filepath.Join(dir, "knowledge", "lessons", id+"-checkout.md")
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	if recs, _ := LoadRecords(dir); len(recs) != 0 {
		t.Fatalf("fixture: LoadRecords read the file (%d records); it must fail to parse", len(recs))
	}
	stubs := LoadUnreadableProjectRecords(dir)
	if len(stubs) != 1 || stubs[0].Meta.ID != id || !stubs[0].IsProject() {
		t.Fatalf("stubs = %+v, want one project stub for %s", stubs, id)
	}
	if len(filterValidManagedRecords(stubs)) != 1 || len(filterNonEmptyRecords(stubs)) != 1 {
		t.Error("an index filter dropped the project stub")
	}
	stale := "okf:acme/gitops:" + id
	hs, deleted, writes := staleHindsight(t, stale)
	if _, _, err := SyncRecordsToHindsight(context.Background(), hs, "acme/gitops", dir); err != nil {
		t.Fatal(err)
	}
	if !deletedNames(*deleted, stale) || writes.Load() != 0 {
		t.Errorf("deleted %v (%d writes), want the earlier shared copy deleted and nothing written", *deleted, writes.Load())
	}
	for _, where := range []string{"RepoDir", "verified snapshot"} {
		cfg := CuratorConfig{RepoDir: dir, RepoID: "acme/gitops"}
		if where != "RepoDir" {
			cfg.RepoDir, cfg.VerifiedRepoDir = t.TempDir(), dir
		}
		cur, err := NewCurator(cfg)
		if err != nil {
			t.Fatal(err)
		}
		cur.mu.Lock()
		got := cur.nextRecordIDLocked(context.Background(), RecordTypeLesson, year)
		cur.mu.Unlock()
		if got == id {
			t.Errorf("%s: new record took %s, an unreadable project file's id", where, got)
		}
		_, err = cur.ProcessOutcome(context.Background(), OutcomeEvent{
			Schema: OutcomeSchema, Kind: OutcomeResolvedMerged, RecordID: id, RecordType: RecordTypeLesson,
			Repo: "acme/gitops", PRNumber: 302, Title: "Shared text", Rule: "Keep checkout memory >= 512Mi.",
		}, "")
		if err == nil || !strings.Contains(err.Error(), "project record") {
			t.Errorf("%s: err = %v, want the project record refused", where, err)
		}
	}
}

// An opening fence with trailing whitespace opens frontmatter, as Python's
// FRONTMATTER reads it, so the doc's project role is kept.
func TestAnOpeningFenceWithTrailingSpaceStillOpensFrontmatter(t *testing.T) {
	rec, _ := parseExternalDocRecord("--- \nid: DEC-2026-008\ntitle: Y\nrole: project\n---\n# Y\nBody.\n", "docs/decisions/0001-y.md")
	if !rec.IsProject() {
		t.Fatalf("role %q, want project", rec.Meta.Role)
	}
}

// A `role: project` line wins over a repeated role key in Go as in Python,
// for a knowledge record and an explicit-id external doc.
func TestARoleProjectLineWinsOverARepeatedRoleKey(t *testing.T) {
	text := "---\nid: LES-2026-240\ntype: lesson\nstatus: proposed\nrole: project\nrole: shared\ntitle: Checkout\ndate: \"2026-12-01\"\nscope:\n  paths: [\"apps/**\"]\nsources:\n  - {type: pr, ref: acme/gitops#297}\n---\nBody.\n"
	rec, err := ParseRecord(text, "knowledge/lessons/LES-2026-240.md")
	if err != nil {
		t.Fatal(err)
	}
	if !rec.IsProject() {
		t.Errorf("ParseRecord role %q, want project", rec.Meta.Role)
	}
	if doc, _ := parseExternalDocRecord(text, "docs/decisions/0240.md"); !doc.IsProject() {
		t.Errorf("external doc role %q, want project", doc.Meta.Role)
	}
}

// An unreadable project file's id is held against external docs too: a
// shared doc naming the same id is not loaded under it, and recall sees the
// stub so it drops the earlier shared copy before the next sync.
func TestAnUnreadableProjectFilesIDIsHeldAgainstDocsAndRecall(t *testing.T) {
	dir := t.TempDir()
	for rel, body := range map[string]string{
		"knowledge/decisions/DEC-2026-005-x.md": "---\nid: DEC-2026-005\ntype: decision\nrole: project\ntitle: X\nscope: \"**\"\n---\nBody.\n",
		"docs/decisions/DEC-2026-005-public.md": "---\nid: DEC-2026-005\ntitle: Public\n---\nShared body.\n",
	} {
		p := filepath.Join(dir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	docs, err := LoadSingleRepoExternalDocRecords(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, d := range docs {
		if d.Meta.ID == "DEC-2026-005" && !d.IsProject() {
			t.Errorf("a shared doc took the unreadable project file's id (%s)", d.Path)
		}
	}
	cur, err := NewCurator(CuratorConfig{RepoDir: dir, RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	cur.mu.Lock()
	recs := cur.collectQueryRecordsLocked()
	cur.mu.Unlock()
	if !slices.ContainsFunc(recs, func(r repoScopedRecord) bool { return r.rec.Meta.ID == "DEC-2026-005" && r.rec.IsProject() }) {
		t.Error("recall's records don't hold the unreadable project file, so its shared copy would come back")
	}
}

// A `role: project` line past the closing fence the parser used (here a
// `----` line) is body, not a role: a shared record stays shared.
func TestARoleLinePastAnOddClosingFenceIsBody(t *testing.T) {
	text := "---\nid: LES-2026-241\ntype: lesson\nstatus: proposed\ntitle: Checkout\ndate: \"2026-12-01\"\nscope:\n  paths: [\"apps/**\"]\n----\nAn example:\nrole: project\n"
	rec, err := ParseRecord(text, "knowledge/lessons/LES-2026-241.md")
	if err != nil {
		t.Fatal(err)
	}
	if rec.IsProject() {
		t.Error("a role line in the body made a shared record project memory")
	}
}

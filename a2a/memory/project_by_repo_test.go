package memory

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A stale shared copy whose document id spells the repository another way
// (or carries no document id at all) misses an exact document-id lookup, but
// the recall lookup the filter and framing passes use still resolves it to the
// project record. Shared recall must drop it.
func TestAStaleSharedCopyTheRecallLookupResolvesIsDropped(t *testing.T) {
	var recalls atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/default/banks/kube-agents-decisions/memories/recall", func(w http.ResponseWriter, _ *http.Request) {
		recalls.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{"results": []HindsightRecallResult{
			{ID: "LES-2026-220", DocumentID: "okf:Acme/Project:LES-2026-220", Text: "stale project text by slug", Tags: []string{SharedTag, "kind:lesson"}},
			{ID: "LES-2026-221", Text: "stale project text by id tag", Tags: []string{SharedTag, "kind:lesson", "id:LES-2026-221", "repo:" + testProjectRepo}},
			{ID: "LES-2026-222", DocumentID: "okf:acme/gitops:LES-2026-222", Text: "shared checkout lesson", Tags: []string{SharedTag, "kind:lesson"}},
		}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops", Hindsight: NewHindsightClient(srv.URL, DefaultBankID)})
	if err != nil {
		t.Fatal(err)
	}
	shared := projectRecord("LES-2026-222", goodPR)
	shared.Meta.Role, shared.Meta.Repo = "", "acme/gitops"
	cur.mu.Lock()
	cur.indexedRepoRecords = map[string][]Record{
		testProjectRepo: {projectRecord("LES-2026-220", goodPR), projectRecord("LES-2026-221", goodPR)},
		"acme/gitops":   {shared},
	}
	cur.mu.Unlock()
	resp := cur.HandleQuery(context.Background(), MemoryQueryRequest{Query: "checkout"})
	if recalls.Load() == 0 {
		t.Fatal("the bank was never asked, so its filter went untested")
	}
	var ids []string
	for _, r := range resp.Results {
		ids = append(ids, r.ID)
		if r.ID == "LES-2026-220" || r.ID == "LES-2026-221" || strings.Contains(r.Text, "stale project text") {
			t.Errorf("shared recall returned a stale copy of a project record: %+v", r)
		}
	}
	if !slices.Contains(ids, "LES-2026-222") {
		t.Errorf("control: the shared hit should come back, got %v", ids)
	}
}

// An outcome reads records from two places: the working repository and the
// named repository's Git-verified snapshot (the primary's when it names none).
// A project record in either is refused for every outcome kind, and the
// refused outcome writes nothing.
func TestAnOutcomeOnAProjectRecordInTheSnapshotItReadsIsRefused(t *testing.T) {
	const id = "LES-2026-230"
	for _, kind := range []OutcomeKind{OutcomeProposed, OutcomeApproved, OutcomeModifiedMerged, OutcomeResolvedMerged, OutcomePRMergedPersists, OutcomeRefused, OutcomeRetired} {
		for _, evRepo := range []string{"", "acme/gitops", "acme/infra"} {
			t.Run(string(kind)+"/repo="+evRepo, func(t *testing.T) {
				repoDir, verified := t.TempDir(), t.TempDir()
				cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops", VerifiedRepoDir: verified})
				if err != nil {
					t.Fatal(err)
				}
				proj := projectRecord(id, goodPR)
				proj.Meta.Status = StatusActive
				proj.Meta.Evidence.PullRequest = "acme/gitops#297"
				if err := SaveRecord(cur.verifiedRepoDirFor(evRepo), &proj); err != nil {
					t.Fatal(err)
				}
				_, err = cur.ProcessOutcome(context.Background(), OutcomeEvent{
					Schema: OutcomeSchema, Kind: kind, RecordID: id, RecordType: RecordTypeLesson, Repo: evRepo,
					PRNumber: 301, Title: "Raise checkout memory limit", Rule: "Keep checkout memory >= 512Mi.",
					Sources: []RecordSource{goodPR},
				}, "")
				if err == nil || !strings.Contains(err.Error(), "project record") {
					t.Fatalf("err = %v, want the project-record refusal", err)
				}
				if recs, _ := LoadRecords(repoDir); len(recs) != 0 {
					t.Errorf("the refused outcome wrote %d record(s)", len(recs))
				}
			})
		}
	}
}

// Record ids are numbered per repository, so a project file in another
// repository's snapshot doesn't block an outcome on this repository's shared
// record with the same id; no new record takes its id, though.
func TestAProjectRecordInAnotherRepositoryDoesNotBlockTheSameIDHere(t *testing.T) {
	const id = "LES-2026-230"
	for _, kind := range []OutcomeKind{OutcomeApproved, OutcomeRefused, OutcomeRetired} {
		for _, evRepo := range []string{"", "acme/gitops"} {
			t.Run(string(kind)+"/repo="+evRepo, func(t *testing.T) {
				repoDir, verified := t.TempDir(), t.TempDir()
				cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops", VerifiedRepoDir: verified})
				if err != nil {
					t.Fatal(err)
				}
				shared := projectRecord(id, goodPR)
				shared.Meta.Role, shared.Meta.Repo = "", "acme/gitops"
				if kind == OutcomeRetired {
					shared.Meta.Status = StatusActive
					shared.Meta.Evidence.PullRequest = "acme/gitops#297"
				}
				for _, dir := range []string{repoDir, cur.verifiedRepoDirFor("acme/gitops")} {
					if err := SaveRecord(dir, &shared); err != nil {
						t.Fatal(err)
					}
				}
				proj := projectRecord(id, goodPR)
				proj.Meta.Status = StatusActive
				if err := SaveRecord(cur.verifiedRepoDirFor("acme/infra"), &proj); err != nil {
					t.Fatal(err)
				}
				res, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
					Schema: OutcomeSchema, Kind: kind, RecordID: id, RecordType: RecordTypeLesson, Repo: evRepo,
					PRNumber: 297, Title: "Raise checkout memory limit", Rule: "Keep checkout memory >= 512Mi.",
				}, "")
				if err != nil {
					t.Fatalf("err = %v, want the outcome applied", err)
				}
				if res.RecordID != id {
					t.Errorf("record %q, want %s", res.RecordID, id)
				}
			})
		}
	}
	t.Run("new id", func(t *testing.T) {
		repoDir, verified := t.TempDir(), t.TempDir()
		proj := projectRecord("LES-2026-001", goodPR)
		if err := SaveRecord(filepath.Join(verified, verifiedReposSubdir, "other-repo-0123"), &proj); err != nil {
			t.Fatal(err)
		}
		cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops", VerifiedRepoDir: verified})
		if err != nil {
			t.Fatal(err)
		}
		res, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
			Schema: OutcomeSchema, Kind: OutcomeProposed, RecordType: RecordTypeLesson, Date: "2026-12-08",
			PRNumber: 302, Title: "Pin the checkout image digest", Rule: "Checkout images are pinned by digest.",
		}, "")
		if err != nil {
			t.Fatal(err)
		}
		if res.RecordID == "LES-2026-001" {
			t.Errorf("the new record took the project record's id %s", res.RecordID)
		}
	})
}

// A record moved out of a shared repository (into the project repository)
// leaves no shared copy behind: the next sync of the shared repository
// deletes it.
func TestARecordMovedOutOfASharedRepositoryLeavesNoSharedCopy(t *testing.T) {
	const repo = "acme/gitops"
	movedDoc := "okf:" + repo + ":LES-2026-240"
	keptDoc := "okf:" + repo + ":LES-2026-241"
	var deleted []string
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
				{ID: movedDoc, Tags: []string{SharedTag, "status:active"}, DocumentMetadata: map[string]string{"status": "active"}},
				{ID: keptDoc, Tags: []string{SharedTag, "status:active"}, DocumentMetadata: map[string]string{"status": "active"}},
			}})
		case r.Method == http.MethodDelete:
			deleted = append(deleted, r.URL.Path)
			_, _ = w.Write([]byte(`{}`))
		default:
			_, _ = w.Write([]byte(`{}`))
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	kept := projectRecord("LES-2026-241", goodPR)
	kept.Meta.Role, kept.Meta.Repo, kept.Meta.Status = "", repo, StatusActive
	kept.Meta.Evidence.PullRequest = "acme/gitops#297"
	_, del, err := SyncRecordListToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), repo, []Record{kept})
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(del, []string{movedDoc}) {
		t.Errorf("deleted %v, want only the moved record's shared copy %s", del, movedDoc)
	}
}

// A startup proposal with no record id is never deduped onto a project
// record, as in ProcessOutcome.
func TestAStartupProposalNeverMatchesAProjectRecord(t *testing.T) {
	proj := projectRecord("LES-2026-260", goodPR)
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

const externalProjectDoc = `---
id: LES-2026-001
title: Checkout project note
type: lesson
status: active
role: project
sources:
  - type: pr
    ref: acme/gitops#297
---

# Checkout project note

Raise checkout memory.
`

// A role: project external doc (docs/adr/) holds its id like a knowledge/
// file: an outcome naming it is refused, and a new record never takes it.
func TestAnExternalProjectDocHoldsItsID(t *testing.T) {
	newCurator := func(t *testing.T) (*Curator, string) {
		repoDir := t.TempDir()
		if err := os.MkdirAll(filepath.Join(repoDir, "docs", "adr"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(repoDir, "docs", "adr", "0001-project.md"), []byte(externalProjectDoc), 0o600); err != nil {
			t.Fatal(err)
		}
		docs, err := LoadSingleRepoExternalDocRecords(repoDir)
		if err != nil || len(docs) != 1 || !docs[0].IsProject() || docs[0].Meta.ID != "LES-2026-001" {
			t.Fatalf("fixture: external docs %+v (err %v), want one project doc LES-2026-001", docs, err)
		}
		cur, err := NewCurator(CuratorConfig{RepoDir: repoDir, RepoID: "acme/gitops"})
		if err != nil {
			t.Fatal(err)
		}
		return cur, repoDir
	}
	for _, kind := range []OutcomeKind{OutcomeProposed, OutcomeRefused, OutcomeRetired} {
		t.Run(string(kind), func(t *testing.T) {
			cur, repoDir := newCurator(t)
			_, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
				Schema: OutcomeSchema, Kind: kind, RecordID: "LES-2026-001", RecordType: RecordTypeLesson,
				PRNumber: 303, Title: "Raise checkout memory limit", Rule: "Keep checkout memory >= 512Mi.",
			}, "")
			if err == nil || !strings.Contains(err.Error(), "project record") {
				t.Fatalf("err = %v, want the project-record refusal", err)
			}
			if recs, _ := LoadRecords(repoDir); len(recs) != 0 {
				t.Errorf("the refused outcome wrote %d record(s)", len(recs))
			}
		})
	}
	t.Run("new id", func(t *testing.T) {
		cur, _ := newCurator(t)
		res, err := cur.ProcessOutcome(context.Background(), OutcomeEvent{
			Schema: OutcomeSchema, Kind: OutcomeProposed, RecordType: RecordTypeLesson, Date: "2026-12-08",
			PRNumber: 304, Title: "Pin the checkout image digest", Rule: "Checkout images are pinned by digest.",
		}, "")
		if err != nil {
			t.Fatal(err)
		}
		if res.RecordID == "LES-2026-001" {
			t.Errorf("the new record took the external project doc's id %s", res.RecordID)
		}
	})
}

// Go trims a role as Python's str.strip() does, so a role padded with
// U+001C to U+001F is project memory in both.
func TestARoleTrimmedAsPythonTrimsItIsProject(t *testing.T) {
	for _, role := range []string{"\x1cproject", "project\x1f", " Project\t"} {
		r := projectRecord("LES-2026-270", goodPR)
		r.Meta.Role = role
		if !r.IsProject() {
			t.Errorf("role %q is not project; Python's strip() reads it as project", role)
		}
		if slices.Contains(r.Tags(), SharedTag) {
			t.Errorf("role %q is tagged %s", role, SharedTag)
		}
	}
}

// The role key matches in any case, and of several spellings the one that
// sorts last wins (the lowercase role whenever it is there). decision_memory.py
// reads it the same way (test_the_role_key_is_read_in_any_case).
func TestTheRoleKeyIsReadInAnyCase(t *testing.T) {
	for fm, want := range map[string]string{
		"Role: project\n":                RoleProject,
		"ROLE: project\n":                RoleProject,
		"rOlE: project\n":                RoleProject,
		"role: managed\nRole: project\n": RoleManaged,
		"Role: project\nrole: managed\n": RoleManaged,
		"ROLE: project\nRole: managed\n": RoleManaged,
		"Role: managed\nROLE: project\n": RoleManaged,
		"ROLE: managed\nrOlE: project\n": RoleProject,
	} {
		r, err := ParseRecord("---\nid: LES-2026-271\ntype: lesson\nstatus: proposed\ntitle: x\n"+fm+"---\n\nx\n", "knowledge/lessons/LES-2026-271.md")
		if err != nil {
			t.Fatalf("%q: %v", fm, err)
		}
		if strings.TrimSpace(r.Meta.Role) != want {
			t.Errorf("%q: role %q, want %q", fm, r.Meta.Role, want)
		}
	}
}

// An invalid project record (here, no sources) is never retained, and its id
// still deletes an earlier shared copy on sync.
func TestAnInvalidProjectRecordStillDeletesItsSharedCopy(t *testing.T) {
	const repo = "acme/gitops"
	staleDoc := "okf:" + repo + ":LES-2026-280"
	var deleted []string
	var writes atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
				{ID: staleDoc, Tags: []string{SharedTag, "status:proposed"}, DocumentMetadata: map[string]string{"status": "proposed"}},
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
	repoDir := t.TempDir()
	proj := projectRecord("LES-2026-280") // no sources: invalid as a project record
	proj.Meta.Repo = repo
	if len(ValidateRecord(proj)) == 0 {
		t.Fatal("fixture: the project record should be invalid")
	}
	if err := SaveRecord(repoDir, &proj); err != nil {
		t.Fatal(err)
	}
	up, del, err := SyncRecordsToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), repo, repoDir)
	if err != nil {
		t.Fatal(err)
	}
	if len(up) != 0 || writes.Load() != 0 {
		t.Errorf("upserted %v (%d writes), want none", up, writes.Load())
	}
	if !slices.Equal(del, []string{staleDoc}) {
		t.Errorf("deleted %v, want the stale shared copy %s", del, staleDoc)
	}
}

// Only an invalid project record with a well-formed record id is passed on to
// delete a shared copy: a malformed id never names a document to delete.
func TestAnInvalidProjectRecordWithAMalformedIDDeletesNothing(t *testing.T) {
	const repo = "acme/gitops"
	var deleted []string
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
				{ID: "okf:other/repo:ADR-0001", Tags: []string{SharedTag}, DocumentMetadata: map[string]string{"status": "proposed"}},
			}})
		case r.Method == http.MethodDelete:
			deleted = append(deleted, r.URL.Path)
			_, _ = w.Write([]byte(`{}`))
		default:
			_, _ = w.Write([]byte(`{}`))
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	repoDir := t.TempDir()
	proj := projectRecord("ADR-0001")
	proj.Meta.Repo = "other/repo"
	text, err := RenderRecord(proj.Meta, proj.Body)
	if err != nil {
		t.Fatal(err)
	}
	// SaveRecord refuses the id, so the file is written as a person would.
	if err := os.MkdirAll(filepath.Join(repoDir, "knowledge", "lessons"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repoDir, "knowledge", "lessons", "ADR-0001-x.md"), []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	if recs, _ := LoadRecords(repoDir); len(recs) != 1 || recs[0].Meta.ID != "ADR-0001" || !recs[0].IsProject() {
		t.Fatalf("fixture: loaded %+v, want the malformed-id project record", recs)
	}
	if _, _, err := SyncRecordsToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), repo, repoDir); err != nil {
		t.Fatal(err)
	}
	if len(deleted) != 0 {
		t.Errorf("deleted %v, want nothing", deleted)
	}
}

// IndexRepo's loaders keep a held project record (invalid, well-formed id)
// so its sync deletes the shared copy; other invalid records stay dropped.
func TestTheIndexLoadersKeepAHeldProjectRecord(t *testing.T) {
	held := projectRecord("LES-2026-295") // no sources: invalid
	held.Meta.Repo = "acme/gitops"
	shared := held
	shared.Meta.ID, shared.Meta.Role = "LES-2026-296", "" // invalid shared: no scope paths
	shared.Meta.Scope.Paths = nil
	if !HeldProjectRecord(held) || HeldProjectRecord(shared) {
		t.Fatalf("fixture: held=%v shared=%v", HeldProjectRecord(held), HeldProjectRecord(shared))
	}
	if len(ValidateRecord(shared)) == 0 {
		t.Fatal("fixture: the shared record should be invalid")
	}
	ids := func(recs []Record) []string {
		var out []string
		for _, r := range recs {
			out = append(out, r.Meta.ID)
		}
		return out
	}
	if got := ids(filterValidManagedRecords([]Record{held, shared})); !slices.Equal(got, []string{"LES-2026-295"}) {
		t.Errorf("filterValidManagedRecords kept %v, want only the held project record", got)
	}
	dir := t.TempDir()
	for _, r := range []Record{held} {
		if err := SaveRecord(dir, &r); err != nil {
			t.Fatal(err)
		}
	}
	got, err := loadSingleDirRecordsForIndex(dir)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(ids(got), []string{"LES-2026-295"}) {
		t.Errorf("loadSingleDirRecordsForIndex kept %v, want the held project record", ids(got))
	}
}

// A shared record whose `sources` is one string or one mapping, not a list,
// still loads, still blocks, and is still upserted by a sync, as it was
// before records had a sources field. A list loads as before.
func TestASharedRecordWithANonListSourcesStillLoadsAndGuards(t *testing.T) {
	badYAML := "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\n  namespace: payments\nspec:\n  template:\n    spec:\n      containers:\n        - name: app\n          resources:\n            requests:\n              memory: 128Mi\n"
	for name, sources := range map[string]string{
		"string":  "sources: https://example.com/postmortem/42\n",
		"mapping": "sources: {url: https://example.com/postmortem/42}\n",
		"list":    "sources: [https://example.com/postmortem/42]\n",
	} {
		t.Run(name, func(t *testing.T) {
			repoDir := t.TempDir()
			dir := filepath.Join(repoDir, "knowledge", "lessons")
			if err := os.MkdirAll(dir, 0o755); err != nil {
				t.Fatal(err)
			}
			text := "---\ntype: lesson\nid: LES-2026-901\ntitle: checkout OOM below 256Mi\nstatus: active\n" + sources +
				"declares:\n  - check: oom-kill\n    namespace: payments\n    object: Deployment/checkout\n    cluster: prod-eu\n    file: apps/payments/checkout.yaml\n    path: spec.template.spec.containers[name=app].resources.requests.memory\n    op: \">=\"\n    value: 256Mi\n    severity: block\n    rule: Keep checkout memory request at or above 256Mi.\nevidence:\n  pull_request: \"#31\"\n---\n\nKeep memory >= 256Mi.\n"
			if err := os.WriteFile(filepath.Join(dir, "LES-2026-901-checkout-oom.md"), []byte(text), 0o600); err != nil {
				t.Fatal(err)
			}
			recs, err := LoadRecords(repoDir)
			if err != nil || len(recs) != 1 || recs[0].Meta.ID != "LES-2026-901" {
				t.Fatalf("LoadRecords = %+v, %v; want the record", recs, err)
			}
			if errs := ValidateRecord(recs[0]); len(errs) != 0 {
				t.Errorf("a shared record's sources are never refused: %v", errs)
			}
			if rep := CheckChangedFiles(recs, map[string]*string{"apps/payments/checkout.yaml": &badYAML}); rep.Verdict != "block" {
				t.Errorf("verdict %q, want block", rep.Verdict)
			}
			var deleted []string
			var upserted atomic.Int32
			mux := http.NewServeMux()
			mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
					_ = json.NewEncoder(w).Encode(map[string]any{"items": []HindsightDocument{
						{ID: "okf:acme/gitops:LES-2026-901", Tags: []string{SharedTag, "status:active"}, DocumentMetadata: map[string]string{"status": "active"}},
					}})
				case r.Method == http.MethodDelete:
					deleted = append(deleted, r.URL.Path)
					_, _ = w.Write([]byte(`{}`))
				default:
					if strings.Contains(r.URL.Path, "/memories") {
						upserted.Add(1)
					}
					_, _ = w.Write([]byte(`{}`))
				}
			})
			srv := httptest.NewServer(mux)
			defer srv.Close()
			up, _, err := SyncRecordsToHindsight(context.Background(), NewHindsightClient(srv.URL, DefaultBankID), "acme/gitops", repoDir)
			if err != nil {
				t.Fatal(err)
			}
			if !slices.Equal(up, []string{"LES-2026-901"}) || upserted.Load() == 0 || len(deleted) != 0 {
				t.Errorf("upserted %v (%d writes), deleted %v; want the record upserted and nothing deleted", up, upserted.Load(), deleted)
			}
		})
	}
}

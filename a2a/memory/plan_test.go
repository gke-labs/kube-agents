package memory

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

type planRow struct {
	Name    string `json:"name"`
	Valid   bool   `json:"valid"`
	Project bool   `json:"project"`
	Text    string `json:"text"`
}

func loadPlanRows(t *testing.T) []planRow {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "plan_records.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []planRow `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 40 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	return doc.Cases
}

// planRowIndexable is what indexProjectRepo keeps of a file in a plan
// directory, without the bank: it parses, it is a plan, and it validates
// once it has the role its repository gives it.
func planRowIndexable(t *testing.T, row planRow) (bool, []string) {
	t.Helper()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "knowledge", "plan"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "knowledge", "plan", "PLN-2026-014.md"), []byte(row.Text), 0o644); err != nil {
		t.Fatal(err)
	}
	recs, unparsed, err := LoadPlanRecords(dir)
	if err != nil {
		t.Fatal(err)
	}
	if unparsed > 0 {
		return false, []string{"does not parse"}
	}
	if len(recs) != 1 {
		t.Fatalf("%s: %d records loaded", row.Name, len(recs))
	}
	if row.Project {
		recs = NormalizeRepoRecords("acme/plans", RoleProject, recs)
	}
	r := recs[0]
	if r.Meta.Type != RecordTypePlan {
		return false, []string{"not a plan"}
	}
	errs := ValidateRecord(r)
	return len(errs) == 0, errs
}

// TestPlanRecordsMatchTheSharedRows runs tests/data/plan_records.json, which
// decision_memory.py validate runs too (test_decision_memory.py), so the
// curator and the validator a person runs before merging agree on every row.
func TestPlanRecordsMatchTheSharedRows(t *testing.T) {
	for _, row := range loadPlanRows(t) {
		ok, errs := planRowIndexable(t, row)
		if ok != row.Valid {
			t.Errorf("%s: valid = %v, want %v (%v)", row.Name, ok, row.Valid, errs)
		}
	}
}

// A project plan keeps the status it was written with through normalization,
// so validation sees a status a plan doesn't take rather than proposed; a plan
// from any other repository is clamped as every record is.
func TestNormalizationKeepsOnlyAProjectPlansStatus(t *testing.T) {
	plan := Record{Meta: RecordMeta{Type: RecordTypePlan, ID: "PLN-2026-001", Status: "done"}}
	if got := NormalizeRepoRecords("acme/plans", RoleProject, []Record{plan})[0].Meta.Status; got != StatusDone {
		t.Errorf("project plan status = %q, want done", got)
	}
	plan.Meta.Status = "Shipped"
	if got := NormalizeRepoRecords("acme/plans", RoleProject, []Record{plan})[0].Meta.Status; got != "Shipped" {
		t.Errorf("project plan status = %q, want it kept for validation to refuse", got)
	}
	if got := NormalizeRepoRecords("acme/infra", RoleContext, []Record{plan})[0].Meta.Status; got != StatusProposed {
		t.Errorf("context plan status = %q, want proposed", got)
	}
}

// Only the project path loads plans: the shared loaders never read a plan
// directory, so a plan in a managed or context repository is never indexed.
func TestOnlyThePlanLoaderReadsAPlanDirectory(t *testing.T) {
	rows := loadPlanRows(t)
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "knowledge", "plan"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "knowledge", "plan", "PLN-2026-014.md"), []byte(rows[0].Text), 0o644); err != nil {
		t.Fatal(err)
	}
	if recs, err := LoadRecords(dir); err != nil || len(recs) != 0 {
		t.Errorf("LoadRecords read %d records (%v), want none", len(recs), err)
	}
	if recs, err := LoadSingleRepoExternalDocRecords(dir); err != nil || len(recs) != 0 {
		t.Errorf("the external doc loader read %d records (%v), want none", len(recs), err)
	}
	if recs, unparsed, err := LoadPlanRecords(dir); err != nil || unparsed != 0 || len(recs) != 1 || recs[0].Meta.ID != "PLN-2026-014" {
		t.Errorf("LoadPlanRecords = %d records, %d unparsed, %v", len(recs), unparsed, err)
	}
}

// A plan written where decisions live is read by the shared loader and
// refused there: it isn't a project record when it is checked.
func TestAPlanInADecisionDirectoryIsRefused(t *testing.T) {
	rows := loadPlanRows(t)
	rec, err := ParseRecord(rows[0].Text, "knowledge/decision/PLN-2026-014.md")
	if err != nil {
		t.Fatal(err)
	}
	errs := ValidateRecord(rec)
	if !strings.Contains(strings.Join(errs, "; "), "a plan belongs in a project repository") {
		t.Errorf("errors = %v, want the project-repository refusal", errs)
	}
}

// A plan's fields are empty on every other record, so a decision or lesson
// renders as it did before plans.
func TestARecordWithoutPlanFieldsRendersWithoutThem(t *testing.T) {
	out, err := RenderRecord(RecordMeta{Type: RecordTypeDecision, ID: "DEC-2026-001", Title: "t", Status: StatusActive}, "body")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(out, "intent") || strings.Contains(out, "phases") {
		t.Errorf("rendered %q", out)
	}
}

// A project repository's plans are indexed into the project bank beside its
// records: a valid plan is kept, and an invalid plan, a non-plan file in the
// plan directory, one that doesn't parse, a second file with a kept plan's id
// and a valid plan written where decisions live are each refused by id alone
// and counted as dropped. Nothing reaches the shared bank.
func TestAProjectRepositorysPlansAreIndexedIntoTheProjectBank(t *testing.T) {
	const repo = "acme/plans"
	listProject(t, repo)
	rows := loadPlanRows(t)
	rowText := func(name string) string {
		for _, r := range rows {
			if r.Name == name {
				return r.Text
			}
		}
		t.Fatalf("no row %q", name)
		return ""
	}
	lesson := projectRecord("LES-2026-401", goodPR)
	lesson.Meta.Repo = repo
	dir := t.TempDir()
	if err := SaveRecord(dir, &lesson); err != nil {
		t.Fatal(err)
	}
	lessonText, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(lesson.Path)))
	if err != nil {
		t.Fatal(err)
	}
	invalid := strings.Replace(rowText("a gate kind outside the closed set"), "PLN-2026-014", "PLN-2026-015", 1)
	// A second valid plan with the first one's id, later by path.
	repeat := strings.Replace(rowText("the design's example"), "title: ", "title: Again ", 1)
	files := map[string]string{
		"knowledge/plans/PLN-2026-014.md":    repeat,
		lesson.Path:                          string(lessonText),
		"knowledge/plan/PLN-2026-014.md":     rowText("the design's example"),
		"knowledge/plan/PLN-2026-015.md":     invalid,
		"knowledge/plan/DEC-2026-016.md":     rowText("a decision in the plan directory"),
		"knowledge/plans/PLN-2026-017.md":    rowText("frontmatter that doesn't parse"),
		"knowledge/decision/PLN-2026-018.md": strings.Replace(rowText("the design's example"), "PLN-2026-014", "PLN-2026-018", 1),
	}
	broker := projectBroker(t, makeSnapshotTarBase64(t, files), "project")
	hs := &projectHindsight{}
	hsSrv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer hsSrv.Close()
	cur, err := NewCurator(CuratorConfig{
		RepoDir: t.TempDir(), VerifiedRepoDir: t.TempDir(), BrokerURL: broker.URL, RepoID: "acme/gitops",
		Hindsight: NewHindsightClient(hsSrv.URL, DefaultBankID),
	})
	if err != nil {
		t.Fatal(err)
	}
	var logs bytes.Buffer
	cur.log = slog.New(slog.NewTextHandler(&logs, nil))

	resp := cur.IndexRepo(context.Background(), MemoryQueryRequest{Action: "index", Repo: repo})
	if !resp.OK || resp.Bank != ProjectBankID {
		t.Fatalf("IndexRepo: %+v", resp)
	}
	slices.Sort(resp.Upserted)
	if !slices.Equal(resp.Upserted, []string{lesson.Meta.ID, "PLN-2026-014"}) {
		t.Errorf("upserted %v, want the lesson and the valid plan", resp.Upserted)
	}
	if hs.touchedBank(DefaultBankID) {
		t.Errorf("the shared bank was touched: %v", hs.paths)
	}
	for _, want := range []string{
		`id=PLN-2026-015 refusal="the record is not valid"`,
		`id=DEC-2026-014 refusal="the record is not valid"`,
		`id=PLN-2026-018 refusal="the record is not valid"`,
		`id="" refusal="the record is not valid"`,
		`id=PLN-2026-014 refusal="the plan id repeats an earlier file"`,
		"dropped=5",
	} {
		if !strings.Contains(logs.String(), want) {
			t.Errorf("log lacks %s:\n%s", want, logs.String())
		}
	}
}

// LoadPlanRecords follows intent.yaml's knowledge roots, as LoadRecords does.
func TestPlanDirectoriesFollowTheIntentRoots(t *testing.T) {
	rows := loadPlanRows(t)
	dir := t.TempDir()
	for _, p := range []string{".kube-agents", "docs/memory/plan"} {
		if err := os.MkdirAll(filepath.Join(dir, filepath.FromSlash(p)), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, ".kube-agents", "intent.yaml"), []byte("paths: [docs/memory/decisions]\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "docs", "memory", "plan", "PLN-2026-014.md"), []byte(rows[0].Text), 0o644); err != nil {
		t.Fatal(err)
	}
	if recs, _, err := LoadPlanRecords(dir); err != nil || len(recs) != 1 || recs[0].Path != "docs/memory/plan/PLN-2026-014.md" {
		t.Errorf("LoadPlanRecords = %+v, %v", recs, err)
	}
}

// TestPlanRecordDirsMatchTheSharedRows runs tests/data/plan_record_dirs.json,
// which test_decision_memory.py runs against validate's _plan_record_dirs, so
// both read plans from the same directories for every intent.yaml spelling.
func TestPlanRecordDirsMatchTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "plan_record_dirs.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name   string   `json:"name"`
			Intent *string  `json:"intent"`
			Dirs   []string `json:"dirs"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 10 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		dir := t.TempDir()
		if c.Intent != nil {
			if err := os.MkdirAll(filepath.Join(dir, ".kube-agents"), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dir, ".kube-agents", "intent.yaml"), []byte(*c.Intent), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if got := planRecordDirs(intentRoots(dir)); !slices.Equal(got, c.Dirs) {
			t.Errorf("%s: %v, want %v", c.Name, got, c.Dirs)
		}
	}
}

// A plan beside an intent root outside knowledge/ reaches the index: the
// snapshot unpack keeps the plan directories its own intent.yaml names, and
// no other file there.
func TestASnapshotKeepsThePlansOfItsIntentRoots(t *testing.T) {
	const repo = "acme/plans"
	listProject(t, repo)
	rows := loadPlanRows(t)
	files := map[string]string{
		".kube-agents/intent.yaml":         "paths: [docs/decisions]\n",
		"docs/plan/PLN-2026-014.md":        rows[0].Text,
		"docs/plan/deeper/PLN-2026-015.md": strings.Replace(rows[0].Text, "PLN-2026-014", "PLN-2026-015", 1),
		"knowledge/plan/PLN-2026-016.md":   strings.Replace(rows[0].Text, "PLN-2026-014", "PLN-2026-016", 1),
	}
	broker := projectBroker(t, makeSnapshotTarBase64(t, files), "project")
	hs := &projectHindsight{}
	hsSrv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer hsSrv.Close()
	cur, err := NewCurator(CuratorConfig{
		RepoDir: t.TempDir(), VerifiedRepoDir: t.TempDir(), BrokerURL: broker.URL, RepoID: "acme/gitops",
		Hindsight: NewHindsightClient(hsSrv.URL, DefaultBankID),
	})
	if err != nil {
		t.Fatal(err)
	}
	resp := cur.IndexRepo(context.Background(), MemoryQueryRequest{Action: "index", Repo: repo})
	if !resp.OK {
		t.Fatalf("IndexRepo: %+v", resp)
	}
	if !slices.Equal(resp.Upserted, []string{"PLN-2026-014"}) {
		t.Errorf("upserted %v, want only the plan in docs/plan", resp.Upserted)
	}
	dirs := map[string]bool{"docs/plan": true, "docs/plans": true, ".repos/x/plan": true}
	for name, want := range map[string]bool{
		"docs/plan/PLN-2026-014.md":        true,
		"/docs/plans/x.md":                 true,
		"docs/plan/deeper/PLN-2026-015.md": false,
		"docs/plan/notes.txt":              false,
		"docs/other/PLN-2026-014.md":       false,
		"docs/plan/../secret/x.md":         false,
		".git/docs/plan/x.md":              false,
		".repos/x/plan/x.md":               false,
		"docs/plan":                        false,
	} {
		if _, ok := isAllowedVerifiedPlanPath(name, dirs); ok != want {
			t.Errorf("%s: admitted %v, want %v", name, ok, want)
		}
	}
}

// planIndexText is how the index renders the shared table's first row:
// test_decision_memory.py pins the same text for render_for_index.
const planIndexText = "PLN-2026-014 (plan, active, 2026-12-12): Roll the checkout-api liveness fix to prod\n" +
	"Intent: Stop checkout-api's warm-up crash loop in prod without a second outage.\n" +
	"Phase 1, staging (approved): pr-merged acme/gitops#310; quiet-for 7 days, cites acme/gitops#301\n" +
	"Phase 2, prod (not approved): pr-merged acme/gitops#311\n" +
	"\n" +
	"Why the phases are ordered this way, the rollback, and what done means."

// A recalled plan carries its intent, what is approved and each gate.
func TestAPlanRendersItsIntentAndPhasesForTheIndex(t *testing.T) {
	rows := loadPlanRows(t)
	rec, err := ParseRecord(rows[0].Text, "knowledge/plan/PLN-2026-014.md")
	if err != nil {
		t.Fatal(err)
	}
	if got := rec.RenderForIndex(); got != planIndexText {
		t.Fatalf("rendered:\n%s\nwant:\n%s", got, planIndexText)
	}
}

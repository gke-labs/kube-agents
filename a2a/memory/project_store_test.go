package memory

import (
	"context"
	"encoding/json"
	"io"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
)

// projectHindsight is a stand-in Hindsight that records every request by bank
// and answers a document list with docs.
type projectHindsight struct {
	mu       sync.Mutex
	paths    []string
	retained map[string][]string // bank -> document ids retained
	deleted  []string
	docs     []HindsightDocument
}

func (f *projectHindsight) serve(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.paths = append(f.paths, r.Method+" "+r.URL.Path)
	bank := ""
	if rest, ok := strings.CutPrefix(r.URL.Path, "/v1/default/banks/"); ok {
		bank, _, _ = strings.Cut(rest, "/")
	}
	switch {
	case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/documents"):
		_ = json.NewEncoder(w).Encode(map[string]any{"items": f.docs})
		return
	case r.Method == http.MethodDelete:
		f.deleted = append(f.deleted, r.URL.Path)
	case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/memories"):
		var body struct {
			Items []struct {
				DocumentID string `json:"document_id"`
			} `json:"items"`
		}
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &body)
		if f.retained == nil {
			f.retained = map[string][]string{}
		}
		for _, it := range body.Items {
			f.retained[bank] = append(f.retained[bank], it.DocumentID)
		}
	}
	_, _ = w.Write([]byte(`{}`))
}

func (f *projectHindsight) touchedBank(bank string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.ContainsFunc(f.paths, func(p string) bool {
		return strings.Contains(p, "/banks/"+bank+"/") || strings.HasSuffix(p, "/banks/"+bank)
	})
}

// projectSnapshot builds a broker snapshot archive holding recs as the files
// SaveRecord writes.
func projectSnapshot(t *testing.T, recs ...Record) string {
	t.Helper()
	dir := t.TempDir()
	for i := range recs {
		if err := SaveRecord(dir, &recs[i]); err != nil {
			t.Fatal(err)
		}
	}
	files := map[string]string{}
	err := filepath.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		raw, rErr := os.ReadFile(path)
		if rErr != nil {
			return rErr
		}
		rel, _ := filepath.Rel(dir, path)
		files[filepath.ToSlash(rel)] = string(raw)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return makeSnapshotTarBase64(t, files)
}

func projectBroker(t *testing.T, archive, role string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"archiveBase64": archive, "revision": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", "role": role,
		})
	}))
	t.Cleanup(srv.Close)
	return srv
}

func listProject(t *testing.T, repos ...string) {
	t.Helper()
	dir := t.TempDir()
	entries := make([]string, 0, len(repos))
	for _, r := range repos {
		entries = append(entries, `{"type":"github","url":"https://github.com/`+r+`"}`)
	}
	if err := os.WriteFile(filepath.Join(dir, "project_repos"), []byte("["+strings.Join(entries, ",")+"]"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GITOPS_STATE_PATH", dir)
}

// A listed project repository is indexed from the broker's project snapshot
// into the project bank alone: records that fail the source check are
// dropped, a record removed from the repository is deleted, and nothing lands
// in the shared bank, the verified tree or the curator's local stores.
func TestAProjectRepositoryIsIndexedIntoTheProjectBankOnly(t *testing.T) {
	const repo = "acme/plans"
	listProject(t, repo)
	good := projectRecord("LES-2026-220", goodPR)
	noSource := projectRecord("LES-2026-221")
	unknown := projectRecord("LES-2026-222", RecordSource{Type: "wiki", Ref: "Home"})
	for _, r := range []*Record{&good, &noSource, &unknown} {
		r.Meta.Repo = repo
	}
	broker := projectBroker(t, projectSnapshot(t, good, noSource, unknown), "project")
	stale := DocPrefix + repo + ":LES-2026-199"
	hs := &projectHindsight{docs: []HindsightDocument{
		{ID: stale, Tags: []string{ProjectTagPrefix + repo}},
		{ID: good.DocumentID(repo), Tags: []string{ProjectTagPrefix + repo}},
		{ID: DocPrefix + "acme/other:LES-2026-198", Tags: []string{ProjectTagPrefix + repo}},
	}}
	hsSrv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer hsSrv.Close()
	verified := t.TempDir()
	cur, err := NewCurator(CuratorConfig{
		RepoDir: t.TempDir(), VerifiedRepoDir: verified, BrokerURL: broker.URL, RepoID: "acme/gitops",
		Hindsight: NewHindsightClient(hsSrv.URL, DefaultBankID),
	})
	if err != nil {
		t.Fatal(err)
	}

	resp := cur.IndexRepo(context.Background(), MemoryQueryRequest{Action: "index", Repo: repo})
	if !resp.OK || resp.Bank != ProjectBankID || resp.Backend != "hindsight" {
		t.Fatalf("IndexRepo: %+v, want the project bank indexed", resp)
	}
	if !slices.Equal(resp.Upserted, []string{good.Meta.ID}) {
		t.Errorf("upserted %v, want only the record that passes the source check", resp.Upserted)
	}
	if got := hs.retained[ProjectBankID]; !slices.Equal(got, []string{good.DocumentID(repo)}) {
		t.Errorf("retained in the project bank: %v", got)
	}
	if hs.touchedBank(DefaultBankID) {
		t.Errorf("the shared bank was touched: %v", hs.paths)
	}
	if !slices.Equal(resp.Deleted, []string{stale}) {
		t.Errorf("deleted %v, want only this repository's removed record %s", resp.Deleted, stale)
	}
	if recs, _ := LoadRecords(cur.verifiedRepoDirFor(repo)); len(recs) != 0 {
		t.Errorf("the project snapshot was unpacked into the verified tree: %d records", len(recs))
	}
	cur.mu.Lock()
	_, inIndexed := cur.indexedRepoRecords[repo]
	_, inContext := cur.contextRepoRecords[repo]
	cur.mu.Unlock()
	if inIndexed || inContext {
		t.Errorf("project records entered a local store (indexed=%v context=%v)", inIndexed, inContext)
	}
}

// The curator's list and the broker's must agree: a snapshot of a listed
// repository the broker doesn't label project indexes nothing.
func TestAProjectIndexRefusesASnapshotTheBrokerDoesNotLabelProject(t *testing.T) {
	const repo = "acme/plans"
	listProject(t, repo)
	rec := projectRecord("LES-2026-223", goodPR)
	rec.Meta.Repo = repo
	broker := projectBroker(t, projectSnapshot(t, rec), "managed")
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
	if resp.OK || !strings.Contains(resp.Error, errNotProjectSnapshot.Error()) {
		t.Fatalf("IndexRepo: %+v, want errNotProjectSnapshot", resp)
	}
	if len(hs.paths) != 0 {
		t.Errorf("Hindsight was called: %v", hs.paths)
	}
}

// With no project repository listed, nothing touches the project bank: a
// managed index runs the shared path as before.
func TestNoProjectRepositoryLeavesTheProjectBankAlone(t *testing.T) {
	t.Setenv("GITOPS_STATE_PATH", t.TempDir())
	hs := &projectHindsight{}
	hsSrv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer hsSrv.Close()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops", Hindsight: NewHindsightClient(hsSrv.URL, DefaultBankID)})
	if err != nil {
		t.Fatal(err)
	}
	shared := projectRecord("LES-2026-224", goodPR)
	shared.Meta.Role, shared.Meta.Repo = RoleManaged, "acme/gitops"
	resp := cur.IndexRepo(context.Background(), MemoryQueryRequest{Action: "index", Repo: "acme/gitops", Role: RoleManaged, Records: []Record{shared}})
	if !resp.OK || resp.Bank == ProjectBankID {
		t.Fatalf("IndexRepo: %+v, want the shared path", resp)
	}
	if hs.touchedBank(ProjectBankID) {
		t.Errorf("the project bank was touched with no project repository: %v", hs.paths)
	}
	if !hs.touchedBank(DefaultBankID) {
		t.Errorf("control: the shared bank was never written: %v", hs.paths)
	}
}

// SyncProjectRecordsToHindsight refuses a record that isn't project memory,
// so no other path can write the project bank through it.
func TestTheProjectSyncRefusesASharedRecord(t *testing.T) {
	hs := &projectHindsight{}
	hsSrv := httptest.NewServer(http.HandlerFunc(hs.serve))
	defer hsSrv.Close()
	shared := projectRecord("LES-2026-225", goodPR)
	shared.Meta.Role = RoleManaged
	_, _, err := SyncProjectRecordsToHindsight(context.Background(), NewHindsightClient(hsSrv.URL, DefaultBankID), testProjectRepo, []Record{shared})
	if err == nil || !strings.Contains(err.Error(), "is not a project record") {
		t.Fatalf("err = %v, want the shared record refused", err)
	}
	if got := hs.retained[ProjectBankID]; len(got) != 0 {
		t.Errorf("retained %v", got)
	}
}

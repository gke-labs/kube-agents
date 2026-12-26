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
	"strings"
	"sync"
	"testing"
)

// The project record every path below is fed, and the shared one beside it
// that each path must still handle (the control that the path ran at all).
const (
	sweepProjectID = "LES-2026-210"
	sweepSharedID  = "LES-2026-211"
	sweepPrimary   = "acme/gitops"
)

// sweepRecords is the shared control and a project record, both naming repo
// (empty means no repo: frontmatter).
func sweepRecords(repo string) []Record {
	proj := projectRecord(sweepProjectID, goodPR)
	proj.Meta.Status, proj.Meta.Repo = StatusActive, repo
	proj.Meta.Evidence.PullRequest = "acme/gitops#297"
	shared := proj
	shared.Meta.ID, shared.Meta.Role, shared.Meta.Title = sweepSharedID, "", "Shared checkout note"
	return []Record{shared, proj}
}

// sweepDir saves records into a fresh directory, plus any extra files, and
// returns it with each file's content keyed by its slash path.
func sweepDir(t *testing.T, records []Record, extra map[string]string) (string, map[string]string) {
	t.Helper()
	dir := t.TempDir()
	for i := range records {
		if err := SaveRecord(dir, &records[i]); err != nil {
			t.Fatal(err)
		}
	}
	for rel, body := range extra {
		p := filepath.Join(dir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	files := map[string]string{}
	_ = filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		raw, rErr := os.ReadFile(p)
		if rErr != nil {
			return rErr
		}
		rel, _ := filepath.Rel(dir, p)
		files[filepath.ToSlash(rel)] = string(raw)
		return nil
	})
	return dir, files
}

// sweepHindsight is a stand-in bank that records every write's body and
// serves an empty document list and recall.
type sweepHindsight struct {
	mu     sync.Mutex
	writes []string
}

func (s *sweepHindsight) server(t *testing.T) *HindsightClient {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/documents"):
			_, _ = w.Write([]byte(`{"items":[]}`))
		case strings.Contains(r.URL.Path, "/recall"):
			_, _ = w.Write([]byte(`{"results":[]}`))
		default:
			if strings.Contains(r.URL.Path, "/memories") {
				s.mu.Lock()
				s.writes = append(s.writes, string(body))
				s.mu.Unlock()
			}
			_, _ = w.Write([]byte(`{}`))
		}
	}))
	t.Cleanup(srv.Close)
	return NewHindsightClient(srv.URL, DefaultBankID)
}

// sharedWrites reports whether any write named id, and whether any write at
// all happened (so a path that wrote nothing can't pass as one that kept the
// project record out).
func (s *sweepHindsight) named(id string) (named, any bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, w := range s.writes {
		if strings.Contains(w, id) {
			named = true
		}
	}
	return named, len(s.writes) > 0
}

// sweepBroker serves files as the managed snapshot of every repository.
func sweepBroker(t *testing.T, files map[string]string) string {
	t.Helper()
	archive := makeSnapshotTarBase64(t, files)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/vcs/snapshot" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"revision": "1111111111111111111111111111111111111111", "archiveBase64": archive,
		})
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

// Every path that writes, upserts, reports, indexes or serves records as
// shared is fed a project record beside a shared one. The shared record must
// come out (the path ran); the project record must not: no write to the
// shared bank names it, no upserted list or report carries it, and no shared
// answer or digest holds it. Outcomes naming it are refused.
func TestNoPathTurnsAProjectRecordShared(t *testing.T) {
	ctx := context.Background()
	type outcome struct {
		upserted []string // reported as written to shared memory
		answers  []string // ids served as shared answers or digest entries
		hs       *sweepHindsight
	}
	adrProject := "---\nid: ADR-0210\ntype: adr\nrole: project\ntitle: Project-only queue choice\n---\nBody.\n"

	cases := map[string]func(t *testing.T) outcome{
		"sync, primary repository": func(t *testing.T) outcome {
			hs := &sweepHindsight{}
			up, _, err := SyncRecordListToHindsight(ctx, hs.server(t), sweepPrimary, sweepRecords(""))
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: up, hs: hs}
		},
		"sync, record naming another repository": func(t *testing.T) outcome {
			hs := &sweepHindsight{}
			dir, _ := sweepDir(t, sweepRecords("acme/other"), nil)
			up, _, err := SyncRecordsToHindsight(ctx, hs.server(t), sweepPrimary, dir)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: up, hs: hs}
		},
		"sync, external doc taking the frontmatter fallback": func(t *testing.T) outcome {
			hs := &sweepHindsight{}
			dir, _ := sweepDir(t, sweepRecords("")[:1], map[string]string{"docs/adr/ADR-0210.md": adrProject})
			up, _, err := SyncRecordsToHindsight(ctx, hs.server(t), sweepPrimary, dir)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: up, hs: hs}
		},
		"dream, with Hindsight": func(t *testing.T) outcome {
			hs := &sweepHindsight{}
			dir, _ := sweepDir(t, sweepRecords(""), nil)
			cur, err := NewCurator(CuratorConfig{RepoDir: dir, RepoID: sweepPrimary, Hindsight: hs.server(t)})
			if err != nil {
				t.Fatal(err)
			}
			rep, err := cur.RunDream(ctx)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: rep.Upserted, hs: hs}
		},
		"dream, without Hindsight": func(t *testing.T) outcome {
			dir, _ := sweepDir(t, sweepRecords(""), nil)
			cur, err := NewCurator(CuratorConfig{RepoDir: dir, RepoID: sweepPrimary})
			if err != nil {
				t.Fatal(err)
			}
			rep, err := cur.RunDream(ctx)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: rep.Upserted}
		},
		"dream for a repository, verified snapshot, with Hindsight": func(t *testing.T) outcome {
			hs := &sweepHindsight{}
			verified, _ := sweepDir(t, sweepRecords(""), nil)
			cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), VerifiedRepoDir: verified, RepoID: sweepPrimary, Hindsight: hs.server(t)})
			if err != nil {
				t.Fatal(err)
			}
			rep, err := cur.RunDreamForRepo(ctx, sweepPrimary)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: rep.Upserted, hs: hs}
		},
		"dream for a repository, verified snapshot, without Hindsight": func(t *testing.T) outcome {
			verified, _ := sweepDir(t, sweepRecords(""), nil)
			cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), VerifiedRepoDir: verified, RepoID: sweepPrimary})
			if err != nil {
				t.Fatal(err)
			}
			rep, err := cur.RunDreamForRepo(ctx, sweepPrimary)
			if err != nil {
				t.Fatal(err)
			}
			return outcome{upserted: rep.Upserted}
		},
	}
	for _, withHS := range []bool{true, false} {
		suffix := map[bool]string{true: ", with Hindsight", false: ", without Hindsight"}[withHS]
		cases["index as context"+suffix] = func(t *testing.T) outcome {
			_, files := sweepDir(t, sweepRecords(""), nil)
			cfg := CuratorConfig{RepoDir: t.TempDir(), RepoID: sweepPrimary, BrokerURL: sweepBroker(t, files)}
			var hs *sweepHindsight
			if withHS {
				hs = &sweepHindsight{}
				cfg.Hindsight = hs.server(t)
			}
			cur, err := NewCurator(cfg)
			if err != nil {
				t.Fatal(err)
			}
			resp := cur.IndexRepo(ctx, MemoryQueryRequest{Repo: "acme/handbook", Role: RoleContext, Records: sweepRecords("acme/handbook")})
			if resp.Error != "" {
				t.Fatal(resp.Error)
			}
			return outcome{upserted: resp.Upserted, hs: hs}
		}
		cases["index as managed, from the broker's snapshot"+suffix] = func(t *testing.T) outcome {
			_, files := sweepDir(t, sweepRecords(""), nil)
			cfg := CuratorConfig{RepoDir: t.TempDir(), RepoID: sweepPrimary, BrokerURL: sweepBroker(t, files)}
			var hs *sweepHindsight
			if withHS {
				hs = &sweepHindsight{}
				cfg.Hindsight = hs.server(t)
			}
			cur, err := NewCurator(cfg)
			if err != nil {
				t.Fatal(err)
			}
			resp := cur.IndexRepo(ctx, MemoryQueryRequest{Repo: "acme/infra", Role: RoleManaged})
			if resp.Error != "" {
				t.Fatal(resp.Error)
			}
			return outcome{upserted: resp.Upserted, hs: hs}
		}
	}
	cases["shared recall and pending, served locally"] = func(t *testing.T) outcome {
		dir, _ := sweepDir(t, sweepRecords(""), nil)
		cur, err := NewCurator(CuratorConfig{RepoDir: dir, RepoID: sweepPrimary})
		if err != nil {
			t.Fatal(err)
		}
		var ids []string
		for _, action := range []string{"recall", "pending"} {
			resp := cur.HandleQuery(ctx, MemoryQueryRequest{Action: action, Query: "checkout"})
			for _, r := range resp.Results {
				ids = append(ids, r.DocumentID)
			}
			for _, r := range resp.Records {
				ids = append(ids, r.ID)
			}
		}
		return outcome{answers: ids}
	}

	for name, run := range cases {
		t.Run(name, func(t *testing.T) {
			got := run(t)
			all := append(append([]string{}, got.upserted...), got.answers...)
			sawShared, sawProject := false, false
			for _, id := range all {
				sawShared = sawShared || strings.Contains(id, sweepSharedID)
				sawProject = sawProject || strings.Contains(id, sweepProjectID) || strings.Contains(id, "ADR-0210")
			}
			if sawProject {
				t.Errorf("the project record came out shared: %v", all)
			}
			if !sawShared {
				t.Errorf("control: the shared record didn't come out either (%v), so the path didn't run", all)
			}
			if got.hs != nil {
				named, anyWrite := got.hs.named(sweepProjectID)
				namedADR, _ := got.hs.named("ADR-0210")
				if named || namedADR {
					t.Error("a write to the shared bank named the project record")
				}
				if !anyWrite {
					t.Error("control: nothing was written to the shared bank")
				}
			}
		})
	}

	// Outcomes: naming the project record, whether RepoDir or the verified
	// snapshot holds it, is refused and writes nothing.
	for _, where := range []string{"RepoDir", "verified snapshot"} {
		for _, kind := range []OutcomeKind{OutcomeProposed, OutcomeApproved, OutcomeModifiedMerged, OutcomeResolvedMerged, OutcomePRMergedPersists, OutcomeRefused, OutcomeRetired} {
			t.Run("outcome "+string(kind)+", record in "+where, func(t *testing.T) {
				dir, _ := sweepDir(t, sweepRecords("")[1:], nil)
				cfg := CuratorConfig{RepoDir: dir, RepoID: sweepPrimary}
				if where != "RepoDir" {
					cfg.RepoDir, cfg.VerifiedRepoDir = t.TempDir(), dir
				}
				hs := &sweepHindsight{}
				cfg.Hindsight = hs.server(t)
				cur, err := NewCurator(cfg)
				if err != nil {
					t.Fatal(err)
				}
				_, err = cur.ProcessOutcome(ctx, OutcomeEvent{
					Schema: OutcomeSchema, Kind: kind, RecordID: sweepProjectID, RecordType: RecordTypeLesson,
					Repo: sweepPrimary, PRNumber: 300, Title: "Shared text", Rule: "Keep checkout memory >= 512Mi.",
				}, "")
				if err == nil || !strings.Contains(err.Error(), "project record") {
					t.Fatalf("err = %v, want the project record refused", err)
				}
				if named, _ := hs.named(sweepProjectID); named {
					t.Fatal("a refused outcome wrote the project record's id")
				}
			})
		}
	}
}

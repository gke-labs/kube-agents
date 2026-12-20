package main

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

func scrapeGate(t *testing.T, gate *capability.SignedSinceGate) string {
	t.Helper()
	rec := httptest.NewRecorder()
	readyMux(nil, nil, &driftGuard{}, gate).ServeHTTP(rec, httptest.NewRequest("GET", metricsPath, nil))
	body, _ := io.ReadAll(rec.Body)
	if rec.Code != 200 {
		t.Fatalf("GET %s: %d", metricsPath, rec.Code)
	}
	return string(body)
}

// The status listener serves the gate's three gauges: the sequence in force
// (0 when none), when it changed, and whether the file once read is missing.
// The operator reads the sequence to confirm a drop reached every verifier.
func TestTheStatusListenerServesTheGateGauges(t *testing.T) {
	none := scrapeGate(t, nil)
	for _, line := range []string{gateSequenceName + " 0", gateChangedName + " 0", gateFileMissingName + " 0"} {
		if !strings.Contains(none, line+"\n") {
			t.Fatalf("no gate: missing %q in\n%s", line, none)
		}
	}

	created := time.Date(2026, 12, 20, 6, 0, 0, 0, time.UTC)
	path := filepath.Join(t.TempDir(), "gate.json")
	if err := os.WriteFile(path, []byte(`{"bucketCreated":"2026-12-20T06:00:00Z","sequence":77}`), 0o600); err != nil {
		t.Fatal(err)
	}
	gate := &capability.SignedSinceGate{BucketCreated: func() time.Time { return created }}
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	at := time.Unix(1_800_000_000, 0)
	gate.Read(path, at, log)
	got := scrapeGate(t, gate)
	for _, line := range []string{gateSequenceName + " 77", gateChangedName + " 1.8e+09", gateFileMissingName + " 0"} {
		if !strings.Contains(got, line+"\n") {
			t.Fatalf("a gate: missing %q in\n%s", line, got)
		}
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	gate.Read(path, at.Add(time.Minute), log)
	got = scrapeGate(t, gate)
	for _, line := range []string{gateSequenceName + " 77", gateFileMissingName + " 1"} {
		if !strings.Contains(got, line+"\n") {
			t.Fatalf("a missing file: missing %q in\n%s", line, got)
		}
	}
}

// anyRevisionStore answers every read with one unsigned entry.
type anyRevisionStore struct{ val []byte }

func (s anyRevisionStore) GetRevision(context.Context, string, uint64) ([]byte, error) {
	return s.val, nil
}

// The verifier's own wiring: gatedResolver reads the gate file named by the
// env, holds it for the bucket the drift guard last saw, and refuses an
// unsigned entry above it. With no env, no gate.
func TestTheVerifierAnswersWithTheGateItRead(t *testing.T) {
	created := time.Date(2026, 12, 20, 6, 0, 0, 123456789, time.UTC)
	guard := &driftGuard{}
	guard.observe(false, 10, created)
	path := filepath.Join(t.TempDir(), "gate.json")
	// Recorded to the second, as a Kubernetes time would be.
	if err := os.WriteFile(path, []byte(`{"bucketCreated":"2026-12-20T06:00:00Z","sequence":5}`), 0o600); err != nil {
		t.Fatal(err)
	}
	val, err := json.Marshal(capability.Entry{Tier: capability.TierPlatform, Scope: "project/P", Delegate: "chat-aaaa11"})
	if err != nil {
		t.Fatal(err)
	}
	key, err := capability.RootKey("task-0000000000000000000000000000aa")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	env := func(k string) string {
		if k == capability.EnvCapGateFile {
			return path
		}
		return ""
	}
	r := gatedResolver(ctx, log, env, anyRevisionStore{val: val}, guard, nil, &capability.SignedSinceGate{})
	if _, err := r.Resolve(ctx, "chat-aaaa11", capability.Ref{Key: key, Revision: 5}); err != nil {
		t.Fatalf("an unsigned entry at the gate: %v", err)
	}
	if _, err := r.Resolve(ctx, "chat-aaaa11", capability.Ref{Key: key, Revision: 6}); capability.Reason(err) != capability.RuleUnsignedAboveGate {
		t.Fatalf("an unsigned entry above the gate: %v", err)
	}
	none := gatedResolver(ctx, log, func(string) string { return "" }, anyRevisionStore{val: val}, guard, nil, &capability.SignedSinceGate{})
	if _, err := none.Resolve(ctx, "chat-aaaa11", capability.Ref{Key: key, Revision: 6}); err != nil {
		t.Fatalf("no gate file: %v", err)
	}
}

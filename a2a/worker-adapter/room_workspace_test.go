package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

type fakeRoomWorkspaceClient struct {
	mu            sync.Mutex
	data          []byte
	rev           uint64
	hydrateErr    error
	flushErr      error
	conflicts     int // force this many CAS conflicts before accepting
	hydrateCalls  int
	flushCalls    int
	forcedFlushes int
	onConflict    func(call int, c *fakeRoomWorkspaceClient)
	onFlush       func(call int, expectedRev uint64, force bool, c *fakeRoomWorkspaceClient) error
}

func (f *fakeRoomWorkspaceClient) Hydrate(_ context.Context, _ string) ([]byte, uint64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.hydrateCalls++
	if f.hydrateErr != nil {
		return nil, 0, f.hydrateErr
	}
	return append([]byte(nil), f.data...), f.rev, nil
}

func (f *fakeRoomWorkspaceClient) Flush(_ context.Context, _ string, data []byte, expectedRev uint64, force bool) (uint64, bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.flushCalls++
	if f.onFlush != nil {
		if err := f.onFlush(f.flushCalls, expectedRev, force, f); err != nil {
			return 0, false, err
		}
	}
	if f.flushErr != nil {
		return 0, false, f.flushErr
	}
	if force {
		f.forcedFlushes++
		f.rev++
		f.data = append([]byte(nil), data...)
		return f.rev, false, nil
	}
	if f.conflicts > 0 {
		f.conflicts--
		if f.onConflict != nil {
			f.onConflict(f.flushCalls, f)
		}
		return 0, true, nil
	}
	if expectedRev != f.rev {
		return 0, true, nil
	}
	f.rev++
	f.data = append([]byte(nil), data...)
	return f.rev, false, nil
}

func packTestFiles(t *testing.T, files map[string]string) []byte {
	t.Helper()
	dir := t.TempDir()
	for rel, content := range files {
		p := filepath.Join(dir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	data, err := lib.PackRoomDir(dir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatalf("PackRoomDir: %v", err)
	}
	return data
}

func unpackTestSnapshot(t *testing.T, data []byte) lib.RoomSnapshot {
	t.Helper()
	dir := t.TempDir()
	if err := lib.UnpackRoomDir(data, dir, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles); err != nil {
		t.Fatalf("UnpackRoomDir: %v", err)
	}
	snap, err := lib.SnapshotRoomDir(dir)
	if err != nil {
		t.Fatalf("SnapshotRoomDir: %v", err)
	}
	return snap
}

func unpackTestFiles(t *testing.T, data []byte) map[string]string {
	t.Helper()
	snap := unpackTestSnapshot(t, data)
	out := make(map[string]string, len(snap.Files))
	for k, v := range snap.Files {
		out[k] = string(v)
	}
	return out
}

func roomOrigin(t *testing.T, taskID string, withRoom bool) *lib.Envelope {
	t.Helper()
	parts := []lib.Part{{Kind: "text", Text: "hello"}}
	if withRoom {
		parts = append(parts, lib.RoomWorkspacePart())
	}
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: parts})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{TaskID: taskID, ContextID: "ctx-room", Payload: payload}
}

func TestRoomWorkspaceHydrateFlushAndSkipUnchanged(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")
	// Pre-populate stale file that must be wiped on hydrate.
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "stale.txt"), []byte("old"), 0o644); err != nil {
		t.Fatal(err)
	}

	fake := &fakeRoomWorkspaceClient{
		data: packTestFiles(t, map[string]string{"notes.md": "v1"}),
		rev:  5,
	}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-1",
		roomClient: fake,
	}

	gotDir := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-1", true))
	if gotDir != dir {
		t.Fatalf("prepareRoomWorkspace = %q, want %q", gotDir, dir)
	}
	if _, err := os.Stat(filepath.Join(dir, "stale.txt")); !os.IsNotExist(err) {
		t.Fatalf("stale file survived hydrate: err=%v", err)
	}
	b, err := os.ReadFile(filepath.Join(dir, "notes.md"))
	if err != nil || string(b) != "v1" {
		t.Fatalf("hydrated notes.md = (%q, %v), want v1", b, err)
	}

	// Unchanged workspace skips flush completely.
	a.flushRoomWorkspace(context.Background())
	if fake.flushCalls != 0 {
		t.Fatalf("unchanged workspace triggered %d flush calls, want 0", fake.flushCalls)
	}

	// Next turn hydrates, modifies and adds a file, then flushes once (idempotent on repeat call).
	if gotDir := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-2", true)); gotDir != dir {
		t.Fatalf("prepareRoomWorkspace(2) = %q, want %q", gotDir, dir)
	}
	if err := os.WriteFile(filepath.Join(dir, "notes.md"), []byte("v2"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "extra.txt"), []byte("new"), 0o644); err != nil {
		t.Fatal(err)
	}
	a.flushRoomWorkspace(context.Background())
	a.flushRoomWorkspace(context.Background()) // idempotent once flushed
	if fake.flushCalls != 1 || fake.rev != 6 {
		t.Fatalf("after edit: flushCalls=%d rev=%d, want 1 and 6", fake.flushCalls, fake.rev)
	}
	stored := unpackTestFiles(t, fake.data)
	if stored["notes.md"] != "v2" || stored["extra.txt"] != "new" {
		t.Fatalf("stored files = %+v", stored)
	}
}

func TestRoomWorkspaceHydrateFailureSkipsFlushAndCleansStaleFiles(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")
	// Plant stale file from an earlier failed/canceled turn on a reused pod.
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "stale-from-failed-turn.txt"), []byte("dirty"), 0o644); err != nil {
		t.Fatal(err)
	}
	initial := packTestFiles(t, map[string]string{"important.txt": "keep me"})
	fake := &fakeRoomWorkspaceClient{
		data:       initial,
		rev:        3,
		hydrateErr: errors.New("transient timeout"),
	}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-fail-hyd",
		roomClient: fake,
	}

	if gotDir := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-fail-hyd", true)); gotDir != "" {
		t.Fatalf("failed hydrate returned dir %q, want empty", gotDir)
	}
	if _, err := os.Stat(filepath.Join(dir, "stale-from-failed-turn.txt")); !os.IsNotExist(err) {
		t.Fatalf("stale file survived failed hydrate: err=%v", err)
	}
	if a.roomWS != nil {
		t.Fatalf("roomWS = %+v after failed hydrate, want nil", a.roomWS)
	}
	// Even if something creates files in dir, flush MUST be skipped.
	if err := os.WriteFile(filepath.Join(dir, "oops.txt"), []byte("empty room"), 0o644); err != nil {
		t.Fatal(err)
	}
	a.flushRoomWorkspace(context.Background())
	if fake.flushCalls != 0 {
		t.Fatalf("flush called %d times after failed hydrate, want 0", fake.flushCalls)
	}
	if fake.rev != 3 {
		t.Fatalf("existing room rev changed to %d", fake.rev)
	}

	// A turn without the marker also wipes any stale files left in dir.
	if gotDir := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-no-marker", false)); gotDir != "" {
		t.Fatalf("no-marker turn returned dir %q, want empty", gotDir)
	}
	if _, err := os.Stat(filepath.Join(dir, "oops.txt")); !os.IsNotExist(err) {
		t.Fatalf("stale file survived no-marker turn: err=%v", err)
	}
}

func TestRoomWorkspaceEmptyDirectoryChangesAndRebase(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")
	// Seed room with one file and two empty directories (remove-me, peer-writes-here).
	seedDir := t.TempDir()
	for _, sub := range []string{"remove-me", "peer-writes-here"} {
		if err := os.MkdirAll(filepath.Join(seedDir, sub), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(seedDir, "base.txt"), []byte("v1"), 0o644); err != nil {
		t.Fatal(err)
	}
	baseArchive, err := lib.PackRoomDir(seedDir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatal(err)
	}

	fake := &fakeRoomWorkspaceClient{data: baseArchive, rev: 1}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-dirs",
		roomClient: fake,
	}
	if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-dirs", true)); got != dir {
		t.Fatalf("prepareRoomWorkspace = %q", got)
	}

	// This turn creates a new empty directory and removes both seeded empty directories.
	if err := os.MkdirAll(filepath.Join(dir, "created-empty", "nested"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(dir, "remove-me")); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(dir, "peer-writes-here")); err != nil {
		t.Fatal(err)
	}

	// Meanwhile another thread concurrently writes a file inside peer-writes-here -> rev 2.
	peerDir := t.TempDir()
	if err := lib.UnpackRoomDir(baseArchive, peerDir, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(peerDir, "peer-writes-here", "note.txt"), []byte("peer"), 0o644); err != nil {
		t.Fatal(err)
	}
	peerArchive, err := lib.PackRoomDir(peerDir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatal(err)
	}
	fake.mu.Lock()
	fake.data = peerArchive
	fake.rev = 2
	fake.mu.Unlock()

	a.flushRoomWorkspace(context.Background())
	if fake.flushCalls != 2 || fake.forcedFlushes != 0 || fake.rev != 3 {
		t.Fatalf("flushCalls=%d forced=%d rev=%d, want 2, 0, 3", fake.flushCalls, fake.forcedFlushes, fake.rev)
	}
	snap := unpackTestSnapshot(t, fake.data)
	if !slices.Contains(snap.Dirs, "created-empty/nested") {
		t.Errorf("created empty dir missing after rebase: dirs=%v", snap.Dirs)
	}
	if slices.Contains(snap.Dirs, "remove-me") {
		t.Errorf("deleted empty dir survived rebase: dirs=%v", snap.Dirs)
	}
	if string(snap.Files["peer-writes-here/note.txt"]) != "peer" {
		t.Errorf("peer's file inside deleted dir was lost: files=%+v", snap.Files)
	}
}

func TestRoomWorkspaceConflictThreeWayDeltaRebase(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")
	// Initial room state at rev 1: shared.txt, mine.txt, to-delete.txt.
	fake := &fakeRoomWorkspaceClient{
		data: packTestFiles(t, map[string]string{
			"shared.txt":    "base-shared",
			"mine.txt":      "base-mine",
			"to-delete.txt": "bye",
		}),
		rev: 1,
	}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-rebase",
		roomClient: fake,
	}
	if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-rebase", true)); got != dir {
		t.Fatalf("prepareRoomWorkspace = %q", got)
	}

	// This turn edits mine.txt, adds added.txt, deletes to-delete.txt, leaves shared.txt untouched.
	if err := os.WriteFile(filepath.Join(dir, "mine.txt"), []byte("thread1-mine"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "added.txt"), []byte("thread1-added"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(dir, "to-delete.txt")); err != nil {
		t.Fatal(err)
	}

	// Meanwhile another thread concurrently updates shared.txt and adds peer.txt -> rev 2.
	fake.mu.Lock()
	fake.data = packTestFiles(t, map[string]string{
		"shared.txt":    "thread2-shared",
		"mine.txt":      "base-mine",
		"to-delete.txt": "bye",
		"peer.txt":      "thread2-peer",
	})
	fake.rev = 2
	fake.mu.Unlock()

	a.flushRoomWorkspace(context.Background())

	if fake.flushCalls != 2 || fake.forcedFlushes != 0 || fake.rev != 3 {
		t.Fatalf("flushCalls=%d forced=%d rev=%d, want 2, 0, 3", fake.flushCalls, fake.forcedFlushes, fake.rev)
	}
	stored := unpackTestFiles(t, fake.data)
	want := map[string]string{
		"shared.txt": "thread2-shared",
		"mine.txt":   "thread1-mine",
		"added.txt":  "thread1-added",
		"peer.txt":   "thread2-peer",
	}
	if len(stored) != len(want) {
		t.Fatalf("stored=%+v, want=%+v", stored, want)
	}
	for k, w := range want {
		if stored[k] != w {
			t.Errorf("stored[%q] = %q, want %q", k, stored[k], w)
		}
	}
}

func TestRoomWorkspaceConflictFallsBackToForceAfterThreeRetries(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")
	fake := &fakeRoomWorkspaceClient{
		data:      packTestFiles(t, map[string]string{"a.txt": "v1"}),
		rev:       1,
		conflicts: roomWorkspaceRebaseRetries + 1, // initial flush + 3 rebase retries all conflict
	}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-force",
		roomClient: fake,
	}
	if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-force", true)); got != dir {
		t.Fatalf("prepareRoomWorkspace = %q", got)
	}
	if err := os.WriteFile(filepath.Join(dir, "a.txt"), []byte("v2"), 0o644); err != nil {
		t.Fatal(err)
	}
	a.flushRoomWorkspace(context.Background())

	// 1 initial + 3 retries + 1 forced = 5 flushes total, 1 forced.
	if fake.flushCalls != roomWorkspaceRebaseRetries+2 || fake.forcedFlushes != 1 {
		t.Fatalf("flushCalls=%d forcedFlushes=%d, want %d and 1", fake.flushCalls, fake.forcedFlushes, roomWorkspaceRebaseRetries+2)
	}
	stored := unpackTestFiles(t, fake.data)
	if stored["a.txt"] != "v2" {
		t.Fatalf("forced flush stored %+v, want a.txt=v2", stored)
	}
}

func startRoomTestServer(t *testing.T) string {
	t.Helper()
	opts := &server.Options{
		Host:      "127.0.0.1",
		Port:      -1,
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	}
	s, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	url := s.ClientURL()
	provisionBus(t, url, true)
	return url
}

func TestNATSRoomWorkspaceClientRoundTripAndRetries(t *testing.T) {
	t.Parallel()
	url := startRoomTestServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()

	const pod = "chat-room-client-1"
	var hydAttempts atomic.Int32
	var flushAttempts atomic.Int32
	if _, err := nc.Subscribe(lib.RoomWorkspaceAskSubject(pod), func(m *nats.Msg) {
		op := m.Header.Get(lib.RoomWorkspaceHeaderOp)
		resp := nats.NewMsg(m.Reply)
		switch op {
		case lib.RoomWorkspaceOpHydrate:
			if hydAttempts.Add(1) == 1 {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusRetry)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, "pod name not stored yet")
			} else {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusOK)
				resp.Header.Set(lib.RoomWorkspaceHeaderRev, "11")
				resp.Data = []byte("payload-11")
			}
		case lib.RoomWorkspaceOpFlush:
			flushAttempts.Add(1)
			if m.Header.Get(lib.RoomWorkspaceHeaderForce) == lib.RoomWorkspaceForceTrue {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusOK)
				resp.Header.Set(lib.RoomWorkspaceHeaderRev, "13")
			} else if m.Header.Get(lib.RoomWorkspaceHeaderRev) == "11" {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusConflict)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, "concurrent update")
			} else {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusError)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, "bad rev")
			}
		}
		_ = m.RespondMsg(resp)
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}

	client := natsRoomWorkspaceClient{
		nc:      nc,
		pod:     pod,
		window:  3 * time.Second,
		attempt: 300 * time.Millisecond,
	}
	data, rev, err := client.Hydrate(context.Background(), "task-1")
	if err != nil || rev != 11 || string(data) != "payload-11" {
		t.Fatalf("Hydrate = (%q, %d, %v), want (payload-11, 11, nil)", data, rev, err)
	}

	_, conflict, err := client.Flush(context.Background(), "task-1", []byte("next"), 11, false)
	if err != nil || !conflict {
		t.Fatalf("Flush(conflict) = (%v, %v), want (true, nil)", conflict, err)
	}

	forcedRev, conflict, err := client.Flush(context.Background(), "task-1", []byte("next"), 0, true)
	if err != nil || conflict || forcedRev != 13 {
		t.Fatalf("Flush(force) = (%d, %v, %v), want (13, false, nil)", forcedRev, conflict, err)
	}

	// Non-retryable error returns after a single attempt without retrying.
	beforeErr := flushAttempts.Load()
	_, _, err = client.Flush(context.Background(), "task-1", []byte("next"), 99, false)
	if err == nil || !errors.Is(err, errRoomWorkspaceRefused) {
		t.Fatalf("Flush(error) = %v, want errRoomWorkspaceRefused", err)
	}
	if got := flushAttempts.Load() - beforeErr; got != 1 {
		t.Fatalf("non-retryable error made %d flush attempts, want 1", got)
	}
}

func submitRoomTask(t *testing.T, c *lib.Client, addressee, taskID string, withRoom bool, authority json.RawMessage) {
	t.Helper()
	parts := []lib.Part{{Kind: "text", Text: "run"}}
	if withRoom {
		parts = append(parts, lib.RoomWorkspacePart())
	}
	payload, err := json.Marshal(lib.Message{
		Role:      "user",
		Parts:     parts,
		MessageID: "msg-" + taskID,
		TaskID:    taskID,
		ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatal(err)
	}
	opts := []lib.EnvelopeOption{lib.WithTo(lib.Party{Session: addressee})}
	if len(authority) > 0 {
		opts = append(opts, lib.WithAuthority(authority))
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-"+taskID, "corr-"+taskID, payload, opts...)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(addressee, taskID), env); err != nil {
		t.Fatal(err)
	}
}

func serveRoomWorkspaceOnNATS(t *testing.T, url, pod string, fake *fakeRoomWorkspaceClient) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	sub, err := nc.Subscribe(lib.RoomWorkspaceAskSubject(pod), func(m *nats.Msg) {
		resp := nats.NewMsg(m.Reply)
		op := m.Header.Get(lib.RoomWorkspaceHeaderOp)
		task := m.Header.Get(lib.RoomWorkspaceHeaderTask)
		switch op {
		case lib.RoomWorkspaceOpHydrate:
			data, rev, err := fake.Hydrate(context.Background(), task)
			if err != nil {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusError)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, err.Error())
			} else if len(data) == 0 && rev == 0 {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusEmpty)
			} else {
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusOK)
				resp.Header.Set(lib.RoomWorkspaceHeaderRev, strconv.FormatUint(rev, 10))
				resp.Data = data
			}
		case lib.RoomWorkspaceOpFlush:
			rev, _ := strconv.ParseUint(m.Header.Get(lib.RoomWorkspaceHeaderRev), 10, 64)
			force := m.Header.Get(lib.RoomWorkspaceHeaderForce) == lib.RoomWorkspaceForceTrue
			newRev, conflict, err := fake.Flush(context.Background(), task, m.Data, rev, force)
			switch {
			case err != nil:
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusError)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, err.Error())
			case conflict:
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusConflict)
				resp.Header.Set(lib.RoomWorkspaceHeaderError, "conflict")
			default:
				resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusOK)
				resp.Header.Set(lib.RoomWorkspaceHeaderRev, strconv.FormatUint(newRev, 10))
			}
		}
		_ = m.RespondMsg(resp)
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
}

func TestExecuteRoomWorkspaceEndToEndLifecycle(t *testing.T) {
	t.Parallel()

	t.Run("hydrates sets A2A_ROOM_DIR and flushes before completion", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-ok", "task-room-ok"
		roomDir := filepath.Join(t.TempDir(), "room")

		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:  1,
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, fmt.Sprintf(`
set -e
read -r _
echo '{"type":"init","session":"s-ok","model":"m"}'
test -n "$%s"
test "$(cat "$%s/seed.txt")" = "from-kv"
printf 'written-by-turn' > "$%s/out.txt"
echo '{"type":"result","text":"done"}'
`, lib.EnvRoomDir, lib.EnvRoomDir, lib.EnvRoomDir))

		submitRoomTask(t, c, pod, taskID, true, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir
		cfg.HarnessEnv = append(slices.Clone(os.Environ()), lib.EnvRoomDir+"=/stale/inherited")

		out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
		if out.res.State != lib.StateCompleted {
			t.Fatalf("state = %q, err = %v; want completed", out.res.State, out.err)
		}
		if fake.hydrateCalls != 1 || fake.flushCalls != 1 {
			t.Fatalf("hydrate=%d flush=%d, want 1 and 1", fake.hydrateCalls, fake.flushCalls)
		}
		stored := unpackTestFiles(t, fake.data)
		if stored["seed.txt"] != "from-kv" || stored["out.txt"] != "written-by-turn" {
			t.Fatalf("flushed workspace = %+v", stored)
		}
	})

	t.Run("skips flush on failed turn", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-fail", "task-room-fail"
		roomDir := filepath.Join(t.TempDir(), "room")

		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:  1,
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, fmt.Sprintf(`
read -r _
echo '{"type":"init","session":"s-fail","model":"m"}'
printf 'dirty' > "$%s/dirty.txt"
exit 3
`, lib.EnvRoomDir))

		submitRoomTask(t, c, pod, taskID, true, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir

		out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
		if out.res.State != lib.StateFailed {
			t.Fatalf("state = %q, want failed", out.res.State)
		}
		if fake.hydrateCalls != 1 || fake.flushCalls != 0 {
			t.Fatalf("hydrate=%d flush=%d, want 1 and 0", fake.hydrateCalls, fake.flushCalls)
		}
	})

	t.Run("skips flush on canceled turn", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-cancel", "task-room-cancel"
		roomDir := filepath.Join(t.TempDir(), "room")
		readyMark := filepath.Join(t.TempDir(), "ready")

		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:  1,
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, fmt.Sprintf(`
read -r _
echo '{"type":"init","session":"s-cancel","model":"m"}'
printf 'partial' > "$%s/partial.txt"
touch %q
exec sleep 60
`, lib.EnvRoomDir, readyMark))

		submitRoomTask(t, c, pod, taskID, true, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir

		done := runAdapter(context.Background(), cfg)
		waitPath(t, readyMark, "harness never started")
		publishIn(t, c, pod, taskID, "")
		out := waitOutcome(t, done, 30*time.Second)
		if out.res.State != lib.StateCanceled {
			t.Fatalf("state = %q, want canceled", out.res.State)
		}
		if fake.hydrateCalls != 1 || fake.flushCalls != 0 {
			t.Fatalf("hydrate=%d flush=%d, want 1 and 0", fake.hydrateCalls, fake.flushCalls)
		}
	})

	t.Run("capability refusal skips hydrate", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-refused", "task-room-refused"
		roomDir := filepath.Join(t.TempDir(), "room")

		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:  1,
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, `
read -r _
echo '{"type":"result","text":"should not run"}'
`)
		// Submit WITHOUT capability authority so verification refuses before hydrate.
		submitRoomTask(t, c, pod, taskID, true, nil)
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir

		out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
		if out.res.State != lib.StateRejected {
			t.Fatalf("state = %q, want rejected", out.res.State)
		}
		if fake.hydrateCalls != 0 || fake.flushCalls != 0 {
			t.Fatalf("capability refusal must skip hydrate/flush; got hydrate=%d flush=%d", fake.hydrateCalls, fake.flushCalls)
		}
	})

	t.Run("strips inherited A2A_ROOM_DIR when submission has no marker", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-nomarker", "task-room-nomarker"
		roomDir := filepath.Join(t.TempDir(), "room")

		fake := &fakeRoomWorkspaceClient{}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, fmt.Sprintf(`
read -r _
echo '{"type":"init","session":"s-clean","model":"m"}'
if [ -n "$%s" ]; then
  exit 9
fi
echo '{"type":"result","text":"clean"}'
`, lib.EnvRoomDir))

		submitRoomTask(t, c, pod, taskID, false, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir
		cfg.HarnessEnv = append(slices.Clone(os.Environ()), lib.EnvRoomDir+"=/stale/inherited")

		out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
		if out.res.State != lib.StateCompleted {
			t.Fatalf("state = %q, err = %v; want completed", out.res.State, out.err)
		}
		if fake.hydrateCalls != 0 || fake.flushCalls != 0 {
			t.Fatalf("hydrate=%d flush=%d, want 0 and 0", fake.hydrateCalls, fake.flushCalls)
		}
	})

	t.Run("delegating turn flushes before delegate handover without double flush", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-del", "task-room-del"
		roomDir := filepath.Join(t.TempDir(), "room")
		sock := delegateSock(t)
		readyMark := filepath.Join(filepath.Dir(sock), "written")

		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:  1,
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		harness := stub(t, fmt.Sprintf(`
read -r _
echo '{"type":"init","session":"s-del","model":"m"}'
printf 'before-delegate' > "$%s/handover.txt"
touch %q
exec sleep 60
`, lib.EnvRoomDir, readyMark))

		submitRoomTask(t, c, pod, taskID, true, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir
		cfg.DelegateSocket = sock
		cfg.KillGrace = 500 * time.Millisecond

		done := runAdapter(context.Background(), cfg)
		waitPath(t, readyMark, "harness never wrote room file before delegation")

		reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "check cluster"})
		if !reply.OK {
			t.Fatalf("delegate reply = %+v, want OK", reply)
		}
		// Workspace MUST already be flushed into KV by the time delegate replies.
		fake.mu.Lock()
		flushesAtDelegate := fake.flushCalls
		storedAtDelegate := unpackTestFiles(t, fake.data)
		fake.mu.Unlock()
		if flushesAtDelegate != 1 {
			t.Fatalf("flushCalls at delegate reply = %d, want 1", flushesAtDelegate)
		}
		if storedAtDelegate["handover.txt"] != "before-delegate" {
			t.Fatalf("workspace at delegate reply = %+v, want handover.txt=before-delegate", storedAtDelegate)
		}

		out := waitOutcome(t, done, 30*time.Second)
		if out.res.State != lib.StateCompleted {
			t.Fatalf("state = %q, err = %v; want completed", out.res.State, out.err)
		}
		fake.mu.Lock()
		finalFlushes := fake.flushCalls
		fake.mu.Unlock()
		if finalFlushes != 1 {
			t.Fatalf("final flushCalls = %d, want 1 (no double flush on completion)", finalFlushes)
		}
	})

	t.Run("delegating turn evicted by SIGTERM flushes fallback if pre-delegate flush failed", func(t *testing.T) {
		t.Parallel()
		url := startRoomTestServer(t)
		c := testClient(t, url)
		const pod, taskID = "chat-room-e2e-delevict", "task-room-delevict"
		roomDir := filepath.Join(t.TempDir(), "room")
		sock := delegateSock(t)
		readyMark := filepath.Join(filepath.Dir(sock), "written")

		fake := &fakeRoomWorkspaceClient{
			data:     packTestFiles(t, map[string]string{"seed.txt": "from-kv"}),
			rev:      1,
			flushErr: errors.New("transient flush error"),
		}
		serveRoomWorkspaceOnNATS(t, url, pod, fake)

		// Ignore SIGTERM so the pod stays in KillGrace until ctx is canceled (eviction).
		harness := stub(t, fmt.Sprintf(`
trap '' TERM
read -r _
echo '{"type":"init","session":"s-delevict","model":"m"}'
printf 'evicted-delegate' > "$%s/evict.txt"
touch %q
sleep 60
`, lib.EnvRoomDir, readyMark))

		submitRoomTask(t, c, pod, taskID, true, authorityFor(t, mintFor(t, c, taskID, pod)))
		cfg := adapterConfig(url, taskID, pod, harness)
		cfg.RoomWorkspaceDir = roomDir
		cfg.DelegateSocket = sock
		cfg.KillGrace = 10 * time.Second

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := runAdapter(ctx, cfg)
		waitPath(t, readyMark, "harness never wrote room file")

		reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "check cluster"})
		if !reply.OK {
			t.Fatalf("delegate reply = %+v, want OK", reply)
		}
		// Clear the transient flush error before SIGTERM eviction triggers fallback flush.
		fake.mu.Lock()
		fake.flushErr = nil
		fake.mu.Unlock()
		cancel()

		out := waitOutcome(t, done, 30*time.Second)
		if out.res.State != lib.StateCompleted {
			t.Fatalf("state = %q, err = %v; want completed", out.res.State, out.err)
		}
		fake.mu.Lock()
		stored := unpackTestFiles(t, fake.data)
		fake.mu.Unlock()
		if stored["evict.txt"] != "evicted-delegate" {
			t.Fatalf("workspace after delegated SIGTERM eviction = %+v, want evict.txt=evicted-delegate", stored)
		}
	})
}

func TestRoomWorkspaceRebasePreservesBaseRevAndPeerFilesAcrossRetriesAndReset(t *testing.T) {
	t.Parallel()

	t.Run("transient error on rebased flush does not advance baseRev or clobber peer on retry", func(t *testing.T) {
		t.Parallel()
		dir := filepath.Join(t.TempDir(), "room")
		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"base.txt": "v1"}),
			rev:  1,
		}
		a := &adapter{
			cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
			log:        slog.Default(),
			taskID:     "task-rebase-err",
			roomClient: fake,
		}
		if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-rebase-err", true)); got != dir {
			t.Fatalf("prepareRoomWorkspace = %q", got)
		}

		// Peer advances remote to rev 2 with peer.txt while this turn writes mine.txt.
		fake.data = packTestFiles(t, map[string]string{"base.txt": "v1", "peer.txt": "from-peer"})
		fake.rev = 2
		if err := os.WriteFile(filepath.Join(dir, "mine.txt"), []byte("from-me"), 0o600); err != nil {
			t.Fatal(err)
		}

		// First flush call (expectedRev=1) conflicts; second flush call (the rebased
		// flush at expectedRev=2) fails transiently.
		fake.onFlush = func(call int, _ uint64, _ bool, _ *fakeRoomWorkspaceClient) error {
			if call == 2 {
				return errors.New("transient gateway timeout")
			}
			return nil
		}
		a.flushRoomWorkspace(context.Background())
		if a.roomWS.flushed {
			t.Fatal("flushed = true after transient error on rebased flush")
		}
		if a.roomWS.baseRev != 1 {
			t.Fatalf("baseRev = %d after failed rebased flush, want 1 (unchanged)", a.roomWS.baseRev)
		}

		// Retry flush: must still conflict at expectedRev=1, rebase against rev 2,
		// and preserve peer.txt alongside mine.txt.
		fake.onFlush = nil
		a.flushRoomWorkspace(context.Background())
		if !a.roomWS.flushed {
			t.Fatal("flushed = false after retry flush")
		}
		stored := unpackTestFiles(t, fake.data)
		if stored["base.txt"] != "v1" || stored["peer.txt"] != "from-peer" || stored["mine.txt"] != "from-me" {
			t.Fatalf("stored after retry = %+v, want base.txt + peer.txt + mine.txt", stored)
		}
	})

	t.Run("resetRoomWorkspaceFlushed after rebased flush preserves peer files on second flush", func(t *testing.T) {
		t.Parallel()
		dir := filepath.Join(t.TempDir(), "room")
		fake := &fakeRoomWorkspaceClient{
			data: packTestFiles(t, map[string]string{"base.txt": "v1"}),
			rev:  1,
		}
		a := &adapter{
			cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
			log:        slog.Default(),
			taskID:     "task-rebase-reset",
			roomClient: fake,
		}
		if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-rebase-reset", true)); got != dir {
			t.Fatalf("prepareRoomWorkspace = %q", got)
		}

		// Peer advances remote to rev 2; this turn writes mine.txt and flushes via rebase -> rev 3.
		fake.data = packTestFiles(t, map[string]string{"base.txt": "v1", "peer.txt": "from-peer"})
		fake.rev = 2
		if err := os.WriteFile(filepath.Join(dir, "mine.txt"), []byte("from-me"), 0o600); err != nil {
			t.Fatal(err)
		}
		a.flushRoomWorkspace(context.Background())
		if !a.roomWS.flushed || fake.rev != 3 {
			t.Fatalf("after rebased flush: flushed=%v rev=%d, want true and 3", a.roomWS.flushed, fake.rev)
		}
		if a.roomWS.baseRev != 1 {
			t.Fatalf("baseRev = %d after rebased flush, want 1 (disk still pre-rebase)", a.roomWS.baseRev)
		}

		// Simulate publishDelegate error calling resetRoomWorkspaceFlushed, followed
		// by another edit and turn-end flush: peer.txt must NOT be clobbered!
		a.resetRoomWorkspaceFlushed()
		if err := os.WriteFile(filepath.Join(dir, "extra.txt"), []byte("after-reset"), 0o600); err != nil {
			t.Fatal(err)
		}
		a.flushRoomWorkspace(context.Background())
		stored := unpackTestFiles(t, fake.data)
		if stored["base.txt"] != "v1" || stored["peer.txt"] != "from-peer" || stored["mine.txt"] != "from-me" || stored["extra.txt"] != "after-reset" {
			t.Fatalf("stored after reset+reflush = %+v, want base.txt + peer.txt + mine.txt + extra.txt", stored)
		}
	})
}

func TestRoomWorkspaceRebaseHandlesPeerReplacingDeletedDirWithFile(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "room")

	// Seed baseline (rev 1) with foo/bar.txt, foo/sub (empty dir), and keep.txt.
	seedDir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(seedDir, "foo", "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(seedDir, "foo", "bar.txt"), []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(seedDir, "keep.txt"), []byte("v1"), 0o600); err != nil {
		t.Fatal(err)
	}
	baseArchive, err := lib.PackRoomDir(seedDir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatal(err)
	}

	fake := &fakeRoomWorkspaceClient{data: baseArchive, rev: 1}
	a := &adapter{
		cfg:        Config{RoomWorkspaceDir: dir, Logger: slog.Default()},
		log:        slog.Default(),
		taskID:     "task-enotdir",
		roomClient: fake,
	}
	if got := a.prepareRoomWorkspace(context.Background(), roomOrigin(t, "task-enotdir", true)); got != dir {
		t.Fatalf("prepareRoomWorkspace = %q", got)
	}

	// Peer (rev 2) replaces directory foo with a regular file foo.
	fake.data = packTestFiles(t, map[string]string{"foo": "peer-file", "keep.txt": "v1"})
	fake.rev = 2

	// This turn removes foo/bar.txt and foo/sub (plus foo itself) and updates keep.txt.
	if err := os.RemoveAll(filepath.Join(dir, "foo")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "keep.txt"), []byte("v2"), 0o600); err != nil {
		t.Fatal(err)
	}

	a.flushRoomWorkspace(context.Background())
	if !a.roomWS.flushed {
		t.Fatal("flush failed on ENOTDIR rebase")
	}
	if fake.forcedFlushes != 0 {
		t.Fatalf("forcedFlushes = %d, want 0 (clean rebase)", fake.forcedFlushes)
	}
	stored := unpackTestFiles(t, fake.data)
	if stored["foo"] != "peer-file" || stored["keep.txt"] != "v2" {
		t.Fatalf("stored after ENOTDIR rebase = %+v, want foo=peer-file and keep.txt=v2", stored)
	}
}

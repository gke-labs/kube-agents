package gateway

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestRoomKeyForConversation(t *testing.T) {
	t.Parallel()
	cases := []struct {
		conv   string
		want   string
		wantOK bool
	}{
		{"slack:C01OPS001/1700000000.000100", "slack:C01OPS001", true},
		{"slack:C01OPS001/1700000000.000200", "slack:C01OPS001", true},
		{"slack:C01OPS001", "slack:C01OPS001", true},
		{"slack:dm/D01JUSTIN/1700000000.000100", "slack:dm/D01JUSTIN", true},
		{"slack:dm/D01JUSTIN", "slack:dm/D01JUSTIN", true},
		{"gchat:spaces/AAA/threads/BBB", "gchat:spaces/AAA", true},
		{"gchat:dm/spaces/AAA/threads/BBB", "gchat:spaces/AAA", true},
		{"gchat:dm/spaces/AAA", "gchat:spaces/AAA", true},
		{"gchat:space/spaces/AAA", "gchat:spaces/AAA", true},
		{"gchat:spaces/AAA", "gchat:spaces/AAA", true},
		{"teams:19:abc@thread.tacv2;messageid=123", "teams:19:abc@thread.tacv2", true},
		{"teams:19:abc@thread.tacv2", "teams:19:abc@thread.tacv2", true},
		// Non-room surfaces rejected.
		{"discord:g1/c1", "", false},
		{"a2a:caller:ctx", "", false},
		{"console:tok", "", false},
		{"trigger:id", "", false},
		{"inject:k", "", false},
		// Empty and malformed keys rejected.
		{"", "", false},
		{"slack:", "", false},
		{"slack:/123", "", false},
		{"slack:C1/", "", false},
		{"slack:C1/a/b", "", false},
		{"slack:dm", "", false},
		{"slack:dm/", "", false},
		{"slack:dm//123", "", false},
		{"slack:dm/D1/", "", false},
		{"gchat:", "", false},
		{"gchat:spaces/", "", false},
		{"gchat:spaces/AAA/threads/", "", false},
		{"gchat:bogus", "", false},
		{"teams:", "", false},
		{"teams:;messageid=123", "", false},
	}
	for _, tc := range cases {
		got, ok := roomKeyForConversation(tc.conv)
		if got != tc.want || ok != tc.wantOK {
			t.Errorf("roomKeyForConversation(%q) = (%q, %v), want (%q, %v)", tc.conv, got, ok, tc.want, tc.wantOK)
		}
	}
}

func TestFromEnvRoomWorkspaceValidation(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatalf("FromEnv(default): %v", err)
	}
	if cfg.RoomWorkspace {
		t.Fatal("RoomWorkspace = true by default, want false")
	}

	t.Setenv(envRoomWorkspace, "false")
	cfg, err = FromEnv()
	if err != nil || cfg.RoomWorkspace {
		t.Fatalf("FromEnv(false) = (%v, %v), want (false, nil)", cfg, err)
	}

	t.Setenv(envRoomWorkspace, "true")
	cfg, err = FromEnv()
	if err != nil || !cfg.RoomWorkspace {
		t.Fatalf("FromEnv(true) = (%v, %v), want (true, nil)", cfg, err)
	}

	for _, bad := range []string{"1", "yes", "TRUE", "tru"} {
		t.Setenv(envRoomWorkspace, bad)
		if _, err := FromEnv(); err == nil {
			t.Errorf("FromEnv(%q) succeeded, want validation error", bad)
		}
	}
}

type memRoomEntry struct {
	data    []byte
	rev     uint64
	created time.Time
}

type memRoomStore struct {
	mu      sync.Mutex
	entries map[string]memRoomEntry
	now     func() time.Time
	seq     uint64
	writes  int
	updateE error
}

func newMemRoomStore(now func() time.Time) *memRoomStore {
	return &memRoomStore{entries: map[string]memRoomEntry{}, now: now}
}

func (s *memRoomStore) Get(_ context.Context, key string) ([]byte, uint64, time.Time, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	e, ok := s.entries[key]
	if !ok {
		return nil, 0, time.Time{}, false, nil
	}
	return append([]byte(nil), e.data...), e.rev, e.created, true, nil
}

func (s *memRoomStore) Create(_ context.Context, key string, data []byte) (uint64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writes++
	if _, exists := s.entries[key]; exists {
		return 0, jetstream.ErrKeyExists
	}
	s.seq++
	s.entries[key] = memRoomEntry{data: append([]byte(nil), data...), rev: s.seq, created: s.now()}
	return s.seq, nil
}

func (s *memRoomStore) Update(_ context.Context, key string, data []byte, expectedRev uint64) (uint64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writes++
	if s.updateE != nil {
		return 0, s.updateE
	}
	e, ok := s.entries[key]
	if !ok || e.rev != expectedRev {
		return 0, jetstream.ErrKeyRevisionMismatch
	}
	s.seq++
	s.entries[key] = memRoomEntry{data: append([]byte(nil), data...), rev: s.seq, created: s.now()}
	return s.seq, nil
}

func (s *memRoomStore) Put(_ context.Context, key string, data []byte) (uint64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writes++
	s.seq++
	s.entries[key] = memRoomEntry{data: append([]byte(nil), data...), rev: s.seq, created: s.now()}
	return s.seq, nil
}

func packGatewayRoomArchive(t *testing.T, files map[string]string) []byte {
	t.Helper()
	dir := t.TempDir()
	for rel, body := range files {
		p := filepath.Join(dir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	data, err := lib.PackRoomDir(dir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatalf("PackRoomDir: %v", err)
	}
	return data
}

func makeMalformedGatewayTarGz(t *testing.T, write func(tw *tar.Writer)) []byte {
	t.Helper()
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gw)
	write(tw)
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func roomAskMsg(op, task, rev, force string, data []byte) *nats.Msg {
	m := nats.NewMsg("")
	m.Header.Set(lib.RoomWorkspaceHeaderOp, op)
	m.Header.Set(lib.RoomWorkspaceHeaderTask, task)
	if rev != "" {
		m.Header.Set(lib.RoomWorkspaceHeaderRev, rev)
	}
	if force != "" {
		m.Header.Set(lib.RoomWorkspaceHeaderForce, force)
	}
	m.Data = data
	return m
}

func TestSubmitTurnAttachesRoomWorkspacePartOnlyForQualifyingRooms(t *testing.T) {
	t.Parallel()

	t.Run("flag on attaches for slack room and skips discord", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })

		_, slackParts := c.coldTurn(t, "slack:C01ROOM/1700.01", "chat-room-0101")
		if ok, err := lib.HasRoomWorkspacePart(slackParts); err != nil || !ok {
			t.Fatalf("slack turn HasRoomWorkspacePart = (%v, %v), want (true, nil)", ok, err)
		}

		_, discordParts := c.coldTurn(t, "discord:g1/t-room-skip", "chat-room-0102")
		if ok, err := lib.HasRoomWorkspacePart(discordParts); err != nil || ok {
			t.Fatalf("discord turn HasRoomWorkspacePart = (%v, %v), want (false, nil)", ok, err)
		}
	})

	t.Run("flag off attaches nothing", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = false })

		_, slackParts := c.coldTurn(t, "slack:C01ROOM/1700.02", "chat-room-0103")
		if ok, err := lib.HasRoomWorkspacePart(slackParts); err != nil || ok {
			t.Fatalf("flag-off slack turn HasRoomWorkspacePart = (%v, %v), want (false, nil)", ok, err)
		}
	})
}

func TestRoomWorkspaceHydrateFlushCASAndTouch(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	store := newMemRoomStore(clock)

	c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })
	c.g.roomStore = store
	c.g.roomNow = clock

	// Two threads in the same Slack room share one KV key; another room is isolated.
	task1, _ := c.coldTurn(t, "slack:C01OPS/1700.1", "chat-room-0201")
	task2, _ := c.coldTurn(t, "slack:C01OPS/1700.2", "chat-room-0202")
	taskOther, _ := c.coldTurn(t, "slack:C02OTHER/1700.1", "chat-room-0203")

	// Empty hydrate returns Status: empty, Rev: 0.
	resp := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0201", roomAskMsg(lib.RoomWorkspaceOpHydrate, task1, "", "", nil))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusEmpty ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "0" || len(resp.Data) != 0 {
		t.Fatalf("empty hydrate = status=%q rev=%q len=%d", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev), len(resp.Data))
	}

	// First flush with rev=0 creates rev 1.
	tarV1 := packGatewayRoomArchive(t, map[string]string{"notes.md": "v1"})
	tarV2 := packGatewayRoomArchive(t, map[string]string{"notes.md": "v2"})
	tarConflict := packGatewayRoomArchive(t, map[string]string{"notes.md": "conflict"})
	tarStale := packGatewayRoomArchive(t, map[string]string{"notes.md": "stale"})
	tarForce := packGatewayRoomArchive(t, map[string]string{"notes.md": "force"})

	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0201", roomAskMsg(lib.RoomWorkspaceOpFlush, task1, "0", "", tarV1))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "1" {
		t.Fatalf("create flush = status=%q rev=%q err=%q", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev), resp.Header.Get(lib.RoomWorkspaceHeaderError))
	}

	// Second thread in the same room sees tarV1 at rev 1.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0202", roomAskMsg(lib.RoomWorkspaceOpHydrate, task2, "", "", nil))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "1" || !bytes.Equal(resp.Data, tarV1) {
		t.Fatalf("thread2 hydrate = status=%q rev=%q len=%d", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev), len(resp.Data))
	}

	// Different room sees empty.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0203", roomAskMsg(lib.RoomWorkspaceOpHydrate, taskOther, "", "", nil))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusEmpty {
		t.Fatalf("other room hydrate = %q, want empty", resp.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}

	// Duplicate rev=0 create conflicts.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0202", roomAskMsg(lib.RoomWorkspaceOpFlush, task2, "0", "", tarConflict))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusConflict {
		t.Fatalf("duplicate create status = %q, want conflict", resp.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}

	// CAS update rev=1 -> rev=2 succeeds.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0201", roomAskMsg(lib.RoomWorkspaceOpFlush, task1, "1", "", tarV2))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "2" {
		t.Fatalf("update flush = status=%q rev=%q", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev))
	}

	// Stale CAS update rev=1 conflicts.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0202", roomAskMsg(lib.RoomWorkspaceOpFlush, task2, "1", "", tarStale))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusConflict {
		t.Fatalf("stale update status = %q, want conflict", resp.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}

	// Force put overwrites regardless of rev.
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0202", roomAskMsg(lib.RoomWorkspaceOpFlush, task2, "1", lib.RoomWorkspaceForceTrue, tarForce))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "3" {
		t.Fatalf("force flush = status=%q rev=%q", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev))
	}

	// Advance clock past TTL/2 (16 days): hydrate performs best-effort CAS touch bumping rev 3 -> 4.
	now = now.Add(16 * 24 * time.Hour)
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0201", roomAskMsg(lib.RoomWorkspaceOpHydrate, task1, "", "", nil))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "4" || !bytes.Equal(resp.Data, tarForce) {
		t.Fatalf("ttl-touch hydrate = status=%q rev=%q len=%d", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev), len(resp.Data))
	}

	// If best-effort CAS touch fails, hydrate still succeeds with the read rev.
	now = now.Add(16 * 24 * time.Hour)
	store.updateE = errors.New("touch error")
	resp = c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0201", roomAskMsg(lib.RoomWorkspaceOpHydrate, task1, "", "", nil))
	store.updateE = nil
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "4" || !bytes.Equal(resp.Data, tarForce) {
		t.Fatalf("hydrate after touch error = status=%q rev=%q", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev))
	}
}

func TestRoomWorkspaceAskAuthAndValidationRefusals(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })
	c.g.roomStore = newMemRoomStore(time.Now)

	taskID, _ := c.coldTurn(t, "slack:C01SEC/1700.1", "chat-room-0301")
	discordTask, _ := c.coldTurn(t, "discord:g1/t-sec", "chat-room-0302")

	// Wrong pod refused with identical message as unknown task.
	wrongPod := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-9999", roomAskMsg(lib.RoomWorkspaceOpHydrate, taskID, "", "", nil))
	unknownTask := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg(lib.RoomWorkspaceOpHydrate, "task-unknown", "", "", nil))
	if wrongPod.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		wrongPod.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceNotThisPods ||
		unknownTask.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceNotThisPods {
		t.Fatalf("wrongPod=%q unknownTask=%q, want both %q", wrongPod.Header.Get(lib.RoomWorkspaceHeaderError), unknownTask.Header.Get(lib.RoomWorkspaceHeaderError), roomWorkspaceNotThisPods)
	}

	// Non-room surface refused.
	nonRoom := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0302", roomAskMsg(lib.RoomWorkspaceOpHydrate, discordTask, "", "", nil))
	if nonRoom.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		nonRoom.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceNotSurface {
		t.Fatalf("non-room status=%q err=%q", nonRoom.Header.Get(lib.RoomWorkspaceHeaderStatus), nonRoom.Header.Get(lib.RoomWorkspaceHeaderError))
	}

	// Oversize flush rejected before touching store.
	oversize := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg(lib.RoomWorkspaceOpFlush, taskID, "0", "", bytes.Repeat([]byte("a"), lib.RoomWorkspaceMaxCompressedBytes+1)))
	if oversize.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		oversize.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceTooLarge {
		t.Fatalf("oversize status=%q err=%q", oversize.Header.Get(lib.RoomWorkspaceHeaderStatus), oversize.Header.Get(lib.RoomWorkspaceHeaderError))
	}

	// Malformed op / rev rejected.
	badOp := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg("delete", taskID, "", "", nil))
	badRev := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg(lib.RoomWorkspaceOpFlush, taskID, "not-a-num", "", nil))
	if badOp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		badRev.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError {
		t.Fatalf("malformed asks not rejected: op=%q rev=%q", badOp.Header.Get(lib.RoomWorkspaceHeaderStatus), badRev.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}

	// Cold pod before PodName stored returns retry.
	rec, _ := c.g.reg.Get(context.Background(), "slack:C01SEC/1700.1")
	rec.PodName = ""
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	early := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg(lib.RoomWorkspaceOpHydrate, taskID, "", "", nil))
	if early.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusRetry {
		t.Fatalf("early ask status = %q, want retry", early.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}
	rec.PodName = "chat-room-0301"
	rec.ActiveTask.Detached = true
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	ended := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-0301", roomAskMsg(lib.RoomWorkspaceOpHydrate, taskID, "", "", nil))
	if ended.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		ended.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceTurnEnded {
		t.Fatalf("detached turn status=%q err=%q", ended.Header.Get(lib.RoomWorkspaceHeaderStatus), ended.Header.Get(lib.RoomWorkspaceHeaderError))
	}
}

func TestRoomWorkspaceAskOverRealBusRespectsReplyNamespace(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })
	// Provision ROOM_WORKSPACES bucket on the rig's embedded JetStream server.
	_, err := c.g.client.JetStream().CreateKeyValue(context.Background(), jetstream.KeyValueConfig{
		Bucket:       lib.RoomWorkspacesBucket,
		History:      1,
		MaxValueSize: lib.RoomWorkspaceMaxCompressedBytes,
	})
	if err != nil {
		t.Fatalf("create ROOM_WORKSPACES bucket: %v", err)
	}

	const pod = "chat-room-0401"
	taskID, _ := c.coldTurn(t, "slack:C01BUS/1700.1", pod)

	nc, err := nats.Connect(c.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()

	// Foreign reply namespace: dropped unanswered.
	otherReply := lib.RoomWorkspaceReplySubject("chat-room-9999", "r1")
	otherSub, err := nc.SubscribeSync(otherReply)
	if err != nil {
		t.Fatal(err)
	}
	badReq := roomAskMsg(lib.RoomWorkspaceOpHydrate, taskID, "", "", nil)
	badReq.Subject = lib.RoomWorkspaceAskSubject(pod)
	badReq.Reply = otherReply
	if err := nc.PublishMsg(badReq); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	if m, err := otherSub.NextMsg(500 * time.Millisecond); err == nil {
		t.Fatalf("gateway answered on foreign reply subject: %+v", m)
	}

	// Own reply namespace: round-trip flush + hydrate against real JetStream KV.
	reply := lib.RoomWorkspaceReplySubject(pod, "r2")
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	realArchive := packGatewayRoomArchive(t, map[string]string{"shared.txt": "real-kv-archive"})
	var flushResp *nats.Msg
	waitFor(t, "room workspace flush answer", func() bool {
		req := roomAskMsg(lib.RoomWorkspaceOpFlush, taskID, "0", "", realArchive)
		req.Subject = lib.RoomWorkspaceAskSubject(pod)
		req.Reply = reply
		if err := nc.PublishMsg(req); err != nil {
			return false
		}
		m, err := sub.NextMsg(time.Second)
		if err != nil {
			return false
		}
		flushResp = m
		return true
	})
	if flushResp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		flushResp.Header.Get(lib.RoomWorkspaceHeaderRev) == "" {
		t.Fatalf("real-KV flush resp: status=%q rev=%q err=%q", flushResp.Header.Get(lib.RoomWorkspaceHeaderStatus), flushResp.Header.Get(lib.RoomWorkspaceHeaderRev), flushResp.Header.Get(lib.RoomWorkspaceHeaderError))
	}

	hydReq := roomAskMsg(lib.RoomWorkspaceOpHydrate, taskID, "", "", nil)
	hydReq.Subject = lib.RoomWorkspaceAskSubject(pod)
	hydReq.Reply = reply
	if err := nc.PublishMsg(hydReq); err != nil {
		t.Fatal(err)
	}
	hydResp, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("hydrate answer: %v", err)
	}
	if hydResp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		!bytes.Equal(hydResp.Data, realArchive) {
		t.Fatalf("real-KV hydrate resp: status=%q len=%d", hydResp.Header.Get(lib.RoomWorkspaceHeaderStatus), len(hydResp.Data))
	}
}

func TestRoomWorkspaceFlushRejectsInvalidArchivesBeforeStoreWrite(t *testing.T) {
	t.Parallel()
	store := newMemRoomStore(time.Now)
	c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })
	c.g.roomStore = store

	const pod = "chat-room-0501"
	taskID, _ := c.coldTurn(t, "slack:C01VAL/1700.1", pod)

	malicious := map[string][]byte{
		"corrupt gzip": []byte("not-a-gzip-archive"),
		"traversal": makeMalformedGatewayTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "../escape.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"symlink": makeMalformedGatewayTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "link", Typeflag: tar.TypeSymlink, Linkname: "/etc/passwd"})
		}),
		"oversized unpacked": makeMalformedGatewayTarGz(t, func(tw *tar.Writer) {
			big := bytes.Repeat([]byte("A"), lib.RoomWorkspaceMaxUnpackedBytes+1)
			_ = tw.WriteHeader(&tar.Header{Name: "bomb.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: int64(len(big))})
			_, _ = tw.Write(big)
		}),
	}
	for name, payload := range malicious {
		t.Run(name, func(t *testing.T) {
			resp := c.g.handleRoomWorkspaceAsk(context.Background(), pod, roomAskMsg(lib.RoomWorkspaceOpFlush, taskID, "0", "", payload))
			if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
				resp.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceInvalidArchive {
				t.Fatalf("%s: status=%q err=%q, want error/%q", name, resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderError), roomWorkspaceInvalidArchive)
			}
		})
	}
	store.mu.Lock()
	writes := store.writes
	store.mu.Unlock()
	if writes != 0 {
		t.Fatalf("invalid archives triggered %d store writes, want 0", writes)
	}
}

func TestRoomWorkspaceDelegatingParentFlushAdmittedAfterChildTakesActiveTask(t *testing.T) {
	t.Parallel()
	store := newMemRoomStore(time.Now)
	c := startCredRig(t, func(cfg *Config) { cfg.RoomWorkspace = true })
	c.g.roomStore = store

	const parentPod = "chat-room-0601"
	const convKey = "slack:C01DEL/1700.1"
	parentTask, _ := c.coldTurn(t, convKey, parentPod)

	// Simulate delegation handover: parent minted a child task, ActiveTask moved
	// to the child, and even a fast wake rotated PodName to a fresh pod while
	// parentTask has not yet observed a terminal.
	rec, err := c.g.reg.Get(context.Background(), convKey)
	if err != nil || rec == nil {
		t.Fatalf("reg.Get: %v", err)
	}
	idx := findTaskIndex(rec, parentTask)
	if idx < 0 {
		t.Fatalf("parent task %q not in record", parentTask)
	}
	rec.Tasks[idx].Addressee = parentPod
	rec.Tasks[idx].Children = []string{"task-child-1"}
	rec.ActiveTask = &ActiveTask{TaskID: "task-child-1"}
	rec.PodName = "chat-room-wake-0602"
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatalf("reg.Put: %v", err)
	}

	// Seed rev 1 in KV from a concurrent thread so the delegating parent hits a
	// CAS conflict and must rebase-hydrate before retrying its flush.
	roomKey, ok := roomKeyForConversation(convKey)
	if !ok {
		t.Fatalf("roomKeyForConversation(%q) = false", convKey)
	}
	peerArchive := packGatewayRoomArchive(t, map[string]string{"peer.txt": "from another thread"})
	if _, err := store.Create(context.Background(), roomWorkspaceKVKey(roomKey), peerArchive); err != nil {
		t.Fatalf("seed peer revision: %v", err)
	}

	// Another pod cannot spoof the parent's hydrate or flush.
	spoofHyd := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-9999", roomAskMsg(lib.RoomWorkspaceOpHydrate, parentTask, "", "", nil))
	if spoofHyd.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError {
		t.Fatalf("spoofed delegating hydrate = %q, want error", spoofHyd.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}
	spoof := c.g.handleRoomWorkspaceAsk(context.Background(), "chat-room-9999", roomAskMsg(lib.RoomWorkspaceOpFlush, parentTask, "0", "", packGatewayRoomArchive(t, map[string]string{"evil.txt": "no"})))
	if spoof.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError {
		t.Fatalf("spoofed delegating flush = %q, want error", spoof.Header.Get(lib.RoomWorkspaceHeaderStatus))
	}

	// Stale rev 0 flush returns conflict; the owning parent pod can rebase-hydrate
	// and then flush at rev 1 after delegation handover.
	archive := packGatewayRoomArchive(t, map[string]string{"peer.txt": "from another thread", "handover.md": "saved before delegate"})
	conf := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpFlush, parentTask, "0", "", archive))
	if conf.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusConflict {
		t.Fatalf("stale delegating flush = status=%q err=%q, want conflict", conf.Header.Get(lib.RoomWorkspaceHeaderStatus), conf.Header.Get(lib.RoomWorkspaceHeaderError))
	}
	hyd := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpHydrate, parentTask, "", "", nil))
	if hyd.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		hyd.Header.Get(lib.RoomWorkspaceHeaderRev) != "1" ||
		!bytes.Equal(hyd.Data, peerArchive) {
		t.Fatalf("delegating parent rebase hydrate = status=%q rev=%q len=%d err=%q",
			hyd.Header.Get(lib.RoomWorkspaceHeaderStatus), hyd.Header.Get(lib.RoomWorkspaceHeaderRev), len(hyd.Data), hyd.Header.Get(lib.RoomWorkspaceHeaderError))
	}
	resp := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpFlush, parentTask, "1", "", archive))
	if resp.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusOK ||
		resp.Header.Get(lib.RoomWorkspaceHeaderRev) != "2" {
		t.Fatalf("delegating parent rebased flush = status=%q rev=%q err=%q", resp.Header.Get(lib.RoomWorkspaceHeaderStatus), resp.Header.Get(lib.RoomWorkspaceHeaderRev), resp.Header.Get(lib.RoomWorkspaceHeaderError))
	}

	// Once TerminalObserved is set on the parent, both hydrate and flush are
	// refused whether or not PodName rotated, and no third revision is written.
	rec.Tasks[idx].TerminalObserved = true
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatalf("reg.Put(terminal): %v", err)
	}
	afterEndHydRotated := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpHydrate, parentTask, "", "", nil))
	if afterEndHydRotated.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError {
		t.Fatalf("post-terminal delegating hydrate (rotated pod) = status=%q err=%q, want error", afterEndHydRotated.Header.Get(lib.RoomWorkspaceHeaderStatus), afterEndHydRotated.Header.Get(lib.RoomWorkspaceHeaderError))
	}
	afterEndRotated := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpFlush, parentTask, "2", "", archive))
	if afterEndRotated.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError {
		t.Fatalf("post-terminal delegating flush (rotated pod) = status=%q err=%q, want error", afterEndRotated.Header.Get(lib.RoomWorkspaceHeaderStatus), afterEndRotated.Header.Get(lib.RoomWorkspaceHeaderError))
	}
	rec.PodName = parentPod
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatalf("reg.Put(terminal same pod): %v", err)
	}
	afterEndHyd := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpHydrate, parentTask, "", "", nil))
	if afterEndHyd.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		afterEndHyd.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceTurnEnded {
		t.Fatalf("post-terminal delegating hydrate = status=%q err=%q, want error/%q", afterEndHyd.Header.Get(lib.RoomWorkspaceHeaderStatus), afterEndHyd.Header.Get(lib.RoomWorkspaceHeaderError), roomWorkspaceTurnEnded)
	}
	afterEnd := c.g.handleRoomWorkspaceAsk(context.Background(), parentPod, roomAskMsg(lib.RoomWorkspaceOpFlush, parentTask, "2", "", archive))
	if afterEnd.Header.Get(lib.RoomWorkspaceHeaderStatus) != lib.RoomWorkspaceStatusError ||
		afterEnd.Header.Get(lib.RoomWorkspaceHeaderError) != roomWorkspaceTurnEnded {
		t.Fatalf("post-terminal delegating flush = status=%q err=%q, want error/%q", afterEnd.Header.Get(lib.RoomWorkspaceHeaderStatus), afterEnd.Header.Get(lib.RoomWorkspaceHeaderError), roomWorkspaceTurnEnded)
	}
}

package auditexport

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	testTimeout = 30 * time.Second
	pollStep    = 15 * time.Millisecond
)

type lineCapture struct {
	mu      sync.Mutex
	lines   [][]byte
	flushes int
	notify  chan struct{}
}

func newLineCapture() *lineCapture {
	return &lineCapture{notify: make(chan struct{}, 1)}
}

func (c *lineCapture) Write(p []byte) (int, error) {
	c.mu.Lock()
	cp := append([]byte(nil), p...)
	c.lines = append(c.lines, cp)
	c.mu.Unlock()
	select {
	case c.notify <- struct{}{}:
	default:
	}
	return len(p), nil
}

func (c *lineCapture) Flush() error {
	c.mu.Lock()
	c.flushes++
	c.mu.Unlock()
	return nil
}

func (c *lineCapture) count() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.lines)
}

func (c *lineCapture) flushCount() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.flushes
}

func (c *lineCapture) records(t *testing.T) []Record {
	t.Helper()
	c.mu.Lock()
	raw := make([][]byte, len(c.lines))
	copy(raw, c.lines)
	c.mu.Unlock()

	out := make([]Record, 0, len(raw))
	for i, line := range raw {
		if len(line) == 0 || line[len(line)-1] != '\n' {
			t.Fatalf("line %d missing trailing newline: %q", i, line)
		}
		var rec Record
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("unmarshal audit line %d (%q): %v", i, line, err)
		}
		out = append(out, rec)
	}
	return out
}

func (c *lineCapture) rawBytes() []byte {
	c.mu.Lock()
	defer c.mu.Unlock()
	return bytes.Join(c.lines, nil)
}

func (c *lineCapture) waitCount(t *testing.T, want int) {
	t.Helper()
	deadline := time.NewTimer(testTimeout)
	defer deadline.Stop()
	for {
		if c.count() >= want {
			return
		}
		select {
		case <-c.notify:
		case <-deadline.C:
			t.Fatalf("timed out waiting for %d audit lines (got %d)", want, c.count())
		}
	}
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type swappableJSSource struct {
	mu sync.RWMutex
	js jetstream.JetStream
}

func (s *swappableJSSource) JetStream() jetstream.JetStream {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.js
}

func (s *swappableJSSource) Set(js jetstream.JetStream) {
	s.mu.Lock()
	s.js = js
	s.mu.Unlock()
}

func provisionTasks(t *testing.T, url string, opts ...nats.Option) {
	t.Helper()
	nc, err := nats.Connect(url, opts...)
	if err != nil {
		t.Fatalf("nats.Connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream.New: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), testTimeout)
	defer cancel()
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{
		Name:      DefaultStream,
		Subjects:  []string{DefaultFilterSubject},
		Retention: jetstream.LimitsPolicy,
		MaxAge:    72 * time.Hour,
	}); err != nil {
		t.Fatalf("CreateStream TASKS: %v", err)
	}
}

func publishEnvelope(t *testing.T, client *lib.Client, subject string, env *lib.Envelope) uint64 {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), testTimeout)
	defer cancel()
	seq, err := client.PublishSeq(ctx, subject, env)
	if err != nil {
		t.Fatalf("PublishSeq %s: %v", subject, err)
	}
	return seq
}

func makeMessageEnv(t *testing.T, addressee, taskID, convID, prompt string) *lib.Envelope {
	t.Helper()
	payload := mustMarshal(t, lib.Message{
		Role:      "user",
		MessageID: "msg-" + taskID,
		TaskID:    taskID,
		ContextID: convID,
		Parts:     []lib.Part{{Kind: "text", Text: prompt}},
	})
	auth := json.RawMessage(`{"requester":{"principal":"hmac:11112222333344445555666677778888","backend":"slack","subject":"hmac:9999aaaabbbbccccddddeeeeffff0000","verifiedBy":"allowlist"}}`)
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "chatops"},
		taskID,
		convID,
		"corr-"+taskID,
		payload,
		lib.WithTo(lib.Party{Session: addressee}),
		lib.WithAuthority(auth),
	)
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	return env
}

func makeStatusEnv(t *testing.T, from lib.Party, taskID, convID string, state lib.TaskState, final bool) *lib.Envelope {
	t.Helper()
	payload := mustMarshal(t, lib.StatusUpdate{
		TaskID:    taskID,
		ContextID: convID,
		Final:     final,
		Status:    lib.TaskStatus{State: state},
	})
	env, err := lib.NewStatusUpdateEnvelope(from, taskID, convID, "corr-"+taskID, payload)
	if err != nil {
		t.Fatalf("NewStatusUpdateEnvelope: %v", err)
	}
	return env
}

func makeArtifactEnv(t *testing.T, from lib.Party, taskID, convID, artName, body string) *lib.Envelope {
	t.Helper()
	payload := mustMarshal(t, lib.ArtifactUpdate{
		TaskID:    taskID,
		ContextID: convID,
		Artifact: lib.Artifact{
			ArtifactID: "art-1",
			Name:       artName,
			Parts:      []lib.Part{{Kind: "text", Text: body}},
		},
	})
	env, err := lib.NewArtifactUpdateEnvelope(from, taskID, convID, "corr-"+taskID, payload)
	if err != nil {
		t.Fatalf("NewArtifactUpdateEnvelope: %v", err)
	}
	return env
}

func discardLogger() *slog.Logger {
	return slog.New(slog.NewJSONHandler(io.Discard, nil))
}

func waitDone(t *testing.T, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for Exporter.Run to exit")
		return nil
	}
}

func waitConsumerAckFloor(t *testing.T, js jetstream.JetStream, stream, durable string, want uint64) {
	t.Helper()
	deadline := time.Now().Add(testTimeout)
	for time.Now().Before(deadline) {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		cons, err := js.Consumer(ctx, stream, durable)
		if err == nil {
			info, err := cons.Info(ctx)
			cancel()
			if err == nil && info.AckFloor.Stream >= want {
				return
			}
		} else {
			cancel()
		}
		time.Sleep(pollStep)
	}
	t.Fatalf("timed out waiting for %s/%s ack floor >= %d", stream, durable, want)
}

func waitCondition(t *testing.T, desc string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(testTimeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(pollStep)
	}
	t.Fatalf("timed out waiting for %s", desc)
}

func TestNewValidation(t *testing.T) {
	t.Parallel()

	if _, err := New(nil, Config{}); err == nil {
		t.Fatal("expected error for nil JetStreamSource")
	}
	dummy := &lib.Client{}
	cases := []struct {
		name string
		cfg  Config
	}{
		{name: "dotted durable", cfg: Config{Durable: "audit.bad"}},
		{name: "uppercase durable", cfg: Config{Durable: "Audit"}},
		{name: "negative batch", cfg: Config{BatchSize: -1}},
		{name: "negative pull expiry", cfg: Config{PullExpiry: -time.Second}},
		{name: "sub-second pull expiry", cfg: Config{PullExpiry: 500 * time.Millisecond}},
		{name: "heartbeat below 500ms", cfg: Config{PullExpiry: 2 * time.Second, PullHeartbeat: 400 * time.Millisecond}},
		{name: "heartbeat above 30s", cfg: Config{PullExpiry: 2 * time.Minute, PullHeartbeat: 31 * time.Second}},
		{name: "heartbeat > half expiry", cfg: Config{PullExpiry: 2 * time.Second, PullHeartbeat: 1100 * time.Millisecond}},
		{name: "negative ack wait", cfg: Config{AckWait: -time.Second}},
		{name: "negative max ack pending", cfg: Config{MaxAckPending: -1}},
		{name: "retry max < initial", cfg: Config{RetryBackoffInitial: time.Second, RetryBackoffMax: 100 * time.Millisecond}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			if _, err := New(dummy, tc.cfg); err == nil {
				t.Fatalf("New(%+v) succeeded, want error", tc.cfg)
			}
		})
	}
}

func TestExporterDurableResumeAcrossRestarts(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-resume", StoreDir: t.TempDir()})
	provisionTasks(t, srv.ClientURL())

	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	secretText := "ghp_0123456789abcdefghijklmnopqrstuvwxyz"
	seq1 := publishEnvelope(t, client, lib.TaskInSubject("platform", "task-a"), makeMessageEnv(t, "platform", "task-a", "ctx-1", "prompt with "+secretText))
	seq2 := publishEnvelope(t, client, lib.TaskEventsSubject("platform", "task-a"), makeStatusEnv(t, lib.Party{Session: "platform-bridge", Profile: "platform"}, "task-a", "ctx-1", lib.StateWorking, false))
	seq3 := publishEnvelope(t, client, lib.TaskEventsSubject("platform", "task-a"), makeArtifactEnv(t, lib.Party{Session: "platform-bridge", Profile: "platform"}, "task-a", "ctx-1", lib.ArtifactResult, "tool result "+secretText))

	// First exporter run consumes sequences 1..3 and logs non-zero counts at stop.
	cap1 := newLineCapture()
	logBuf := &syncBuffer{}
	exp1, err := New(client, Config{
		Writer:              cap1,
		Logger:              slog.New(slog.NewJSONHandler(logBuf, nil)),
		BatchSize:           4,
		PullExpiry:          2 * time.Second,
		RetryBackoffInitial: 20 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New exp1: %v", err)
	}
	ctx1, cancel1 := context.WithCancel(context.Background())
	done1 := make(chan error, 1)
	go func() { done1 <- exp1.Run(ctx1) }()

	cap1.waitCount(t, 3)
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, seq3)
	cancel1()
	if err := waitDone(t, done1); err != nil {
		t.Fatalf("exp1.Run returned %v, want nil", err)
	}

	// Verify deferred shutdown log captured final exported & lastSequence (not 0, 0).
	var foundStopLog bool
	for _, line := range strings.Split(strings.TrimSpace(logBuf.String()), "\n") {
		var entry struct {
			Msg          string `json:"msg"`
			Exported     uint64 `json:"exported"`
			LastSequence uint64 `json:"lastSequence"`
		}
		if err := json.Unmarshal([]byte(line), &entry); err == nil && entry.Msg == "tasks audit exporter stopped" {
			foundStopLog = true
			if entry.Exported != 3 || entry.LastSequence != seq3 {
				t.Fatalf("shutdown log = (exported=%d lastSequence=%d), want (3, %d)", entry.Exported, entry.LastSequence, seq3)
			}
		}
	}
	if !foundStopLog {
		t.Fatalf("missing shutdown log line in %q", logBuf.String())
	}

	recs1 := cap1.records(t)
	if len(recs1) != 3 {
		t.Fatalf("run 1 exported %d records, want 3", len(recs1))
	}
	if recs1[0].Sequence != seq1 || recs1[1].Sequence != seq2 || recs1[2].Sequence != seq3 {
		t.Fatalf("run 1 sequences = [%d %d %d], want [%d %d %d]", recs1[0].Sequence, recs1[1].Sequence, recs1[2].Sequence, seq1, seq2, seq3)
	}
	if cap1.flushCount() < 3 {
		t.Fatalf("flush count = %d, want >= 3", cap1.flushCount())
	}
	if strings.Contains(string(cap1.rawBytes()), secretText) {
		t.Fatalf("run 1 leaked raw secret text: %s", cap1.rawBytes())
	}

	// Publish two more messages while no exporter is running.
	seq4 := publishEnvelope(t, client, lib.TaskEventsSubject("platform", "task-a"), makeStatusEnv(t, lib.Party{Session: "platform-bridge", Profile: "platform"}, "task-a", "ctx-1", lib.StateCompleted, true))
	seq5 := publishEnvelope(t, client, lib.ProfileSupervisorSubject("cluster", "task-b"), makeStatusEnv(t, lib.Party{Session: lib.DispatcherSession}, "task-b", "ctx-2", lib.StateFailed, true))

	// Second exporter run resumes on the same durable and exports only 4..5.
	cap2 := newLineCapture()
	exp2, err := New(client, Config{
		Writer:              cap2,
		Logger:              discardLogger(),
		BatchSize:           4,
		PullExpiry:          2 * time.Second,
		RetryBackoffInitial: 20 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New exp2: %v", err)
	}
	ctx2, cancel2 := context.WithCancel(context.Background())
	done2 := make(chan error, 1)
	go func() { done2 <- exp2.Run(ctx2) }()

	cap2.waitCount(t, 2)
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, seq5)
	cancel2()
	if err := waitDone(t, done2); err != nil {
		t.Fatalf("exp2.Run returned %v, want nil", err)
	}

	recs2 := cap2.records(t)
	if len(recs2) != 2 || recs2[0].Sequence != seq4 || recs2[1].Sequence != seq5 {
		t.Fatalf("run 2 records = %+v, want sequences [%d, %d]", recs2, seq4, seq5)
	}
	if recs2[1].Profile != "cluster" || recs2[1].SubjectClass != lib.TaskClassSupervisor {
		t.Fatalf("record 5 profile/class = (%q, %q), want (cluster, supervisor)", recs2[1].Profile, recs2[1].SubjectClass)
	}

	// Limits retention invariant: acknowledging the audit durable never deletes
	// messages from TASKS.
	infoCtx, infoCancel := context.WithTimeout(context.Background(), testTimeout)
	defer infoCancel()
	s, err := client.JetStream().Stream(infoCtx, DefaultStream)
	if err != nil {
		t.Fatalf("Stream TASKS: %v", err)
	}
	si, err := s.Info(infoCtx)
	if err != nil {
		t.Fatalf("Stream.Info: %v", err)
	}
	if si.State.Msgs != 5 {
		t.Fatalf("TASKS stream holds %d messages after audit acks, want 5 (limits retention must not delete on ack)", si.State.Msgs)
	}
}

type flakyFlushWriter struct {
	mu             sync.Mutex
	failWritesLeft int
	failFlushLeft  int
	lines          [][]byte
	flushedBefore  int
	notify         chan struct{}
}

func (w *flakyFlushWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.failWritesLeft > 0 {
		w.failWritesLeft--
		return 0, errors.New("simulated stdout write error")
	}
	if w.failFlushLeft > 0 {
		// Simulate buffered write that will fail on Flush; do not record as committed.
		return len(p), nil
	}
	w.lines = append(w.lines, append([]byte(nil), p...))
	return len(p), nil
}

func (w *flakyFlushWriter) Flush() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.failFlushLeft > 0 {
		w.failFlushLeft--
		return errors.New("simulated stdout flush error")
	}
	w.flushedBefore++
	select {
	case w.notify <- struct{}{}:
	default:
	}
	return nil
}

func (w *flakyFlushWriter) committed() [][]byte {
	w.mu.Lock()
	defer w.mu.Unlock()
	out := make([][]byte, len(w.lines))
	copy(out, w.lines)
	return out
}

func TestExporterAcksOnlyAfterFlush(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-flush", StoreDir: t.TempDir()})
	provisionTasks(t, srv.ClientURL())

	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-f1"), makeMessageEnv(t, "platform", "task-f1", "ctx-f", "first"))

	writer := &flakyFlushWriter{
		failWritesLeft: 1,
		failFlushLeft:  1,
		notify:         make(chan struct{}, 8),
	}
	exp, err := New(client, Config{
		Writer:              writer,
		Logger:              discardLogger(),
		BatchSize:           4,
		PullExpiry:          2 * time.Second,
		RetryBackoffInitial: 10 * time.Millisecond,
		RetryBackoffMax:     40 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	deadline := time.NewTimer(testTimeout)
	defer deadline.Stop()
	for len(writer.committed()) < 1 {
		select {
		case <-writer.notify:
		case err := <-done:
			t.Fatalf("Run exited early: %v", err)
		case <-deadline.C:
			t.Fatalf("timed out waiting for seq 1 to commit (got %d)", len(writer.committed()))
		}
	}
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, 1)

	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-f2"), makeMessageEnv(t, "platform", "task-f2", "ctx-f", "second"))
	for len(writer.committed()) < 2 {
		select {
		case <-writer.notify:
		case err := <-done:
			t.Fatalf("Run exited early: %v", err)
		case <-deadline.C:
			t.Fatalf("timed out waiting for seq 2 to commit (got %d)", len(writer.committed()))
		}
	}
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, 2)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run returned %v", err)
	}

	committed := writer.committed()
	if len(committed) != 2 {
		t.Fatalf("committed = %d, want 2", len(committed))
	}
	var rec1, rec2 Record
	if err := json.Unmarshal(committed[0], &rec1); err != nil {
		t.Fatalf("unmarshal rec1: %v", err)
	}
	if err := json.Unmarshal(committed[1], &rec2); err != nil {
		t.Fatalf("unmarshal rec2: %v", err)
	}
	if rec1.Sequence != 1 || rec2.Sequence != 2 {
		t.Fatalf("sequences = [%d %d], want [1 2]", rec1.Sequence, rec2.Sequence)
	}
	// Seq 1 failed once on Write and once on Flush, so JetStream redelivered it
	// (never acked on either failed attempt); seq 2 succeeded on its first try.
	if rec1.Delivered < 3 {
		t.Fatalf("seq 1 delivered = %d, want >= 3 after 1 write failure + 1 flush failure", rec1.Delivered)
	}
	if rec2.Delivered != 1 {
		t.Fatalf("seq 2 delivered = %d, want 1", rec2.Delivered)
	}
	if stats := exp.Stats(); stats.WriteErrors < 2 || stats.Exported != 2 {
		t.Fatalf("stats = %+v, want WriteErrors>=2 and Exported==2", stats)
	}
}

func TestExporterAuditsMalformedMessageWithoutPoisonLoop(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-poison", StoreDir: t.TempDir()})
	provisionTasks(t, srv.ClientURL())

	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	badRaw := []byte("not-json AKIAIOSFODNN7EXAMPLE99 raw-secret-payload")
	pubCtx, pubCancel := context.WithTimeout(context.Background(), testTimeout)
	defer pubCancel()
	if _, err := client.JetStream().Publish(pubCtx, lib.TaskEventsSubject("platform", "task-poison"), badRaw); err != nil {
		t.Fatalf("publish raw poison: %v", err)
	}
	// Also publish an envelope with one malformed authority sub-block so
	// Stats().ParseErrors counts authority decode errors too.
	badAuthPayload := mustMarshal(t, lib.Message{
		Role:      "user",
		MessageID: "m-badauth",
		TaskID:    "task-badauth",
		ContextID: "ctx-ok",
		Parts:     []lib.Part{{Kind: "text", Text: "check"}},
	})
	badAuthEnv, err := lib.NewMessageEnvelope(
		lib.Party{Session: "chatops"},
		"task-badauth",
		"ctx-ok",
		"corr-ok",
		badAuthPayload,
		lib.WithAuthority(json.RawMessage(`{"requester":{"backend":"gchat"},"via":"bad"}`)),
	)
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-badauth"), badAuthEnv)
	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-ok"), makeMessageEnv(t, "platform", "task-ok", "ctx-ok", "healthy"))

	cap := newLineCapture()
	exp, err := New(client, Config{
		Writer:     cap,
		Logger:     discardLogger(),
		PullExpiry: 2 * time.Second,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	cap.waitCount(t, 3)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}

	recs := cap.records(t)
	if recs[0].Kind != kindInvalid || recs[0].ParseError != parseErrInvalidJSON || recs[0].TaskID != "task-poison" {
		t.Fatalf("poison record = %+v, want invalid with %q and task-poison", recs[0], parseErrInvalidJSON)
	}
	if recs[0].WireBytes != len(badRaw) || recs[0].WireSHA256 != sha256String(badRaw) {
		t.Fatalf("poison record digest = (%d, %q)", recs[0].WireBytes, recs[0].WireSHA256)
	}
	if strings.Contains(string(cap.rawBytes()), "AKIAIOSFODNN7EXAMPLE99") || strings.Contains(string(cap.rawBytes()), "raw-secret-payload") {
		t.Fatalf("poison record leaked raw bytes: %s", cap.rawBytes())
	}
	if recs[1].AuthorityError != authorityErrInvalidVia || recs[1].Requester == nil || recs[1].Requester.Backend != "gchat" {
		t.Fatalf("partial-authority record = %+v", recs[1])
	}
	if recs[2].TaskID != "task-ok" || recs[2].Kind != string(lib.KindMessage) {
		t.Fatalf("follow-up record = %+v, want task-ok message", recs[2])
	}
	if exp.Stats().ParseErrors != 2 {
		t.Fatalf("ParseErrors = %d, want 2 (1 wire parse + 1 authority sub-block)", exp.Stats().ParseErrors)
	}
}

func TestExporterGracefulCancelAndWaitForStream(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-wait", StoreDir: t.TempDir()})
	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	// Start BEFORE TASKS exists; exporter retries until stream is provisioned.
	cap := newLineCapture()
	exp, err := New(client, Config{
		Writer:              cap,
		Logger:              discardLogger(),
		PullExpiry:          10 * time.Second,
		RetryBackoffInitial: 20 * time.Millisecond,
		RetryBackoffMax:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	provisionTasks(t, srv.ClientURL())
	select {
	case <-exp.Ready():
	case err := <-done:
		t.Fatalf("exporter exited before ready: %v", err)
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for exporter to bind after stream creation")
	}

	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-late"), makeMessageEnv(t, "platform", "task-late", "ctx-late", "hello"))
	cap.waitCount(t, 1)

	// Cancel while idle inside Next (PullExpiry is 10s); must exit promptly.
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run returned %v on cancel, want nil", err)
	}
}

func TestExporterSurvivesServerRestart(t *testing.T) {
	t.Parallel()

	port := bustest.FreePorts(t, 1)[0]
	storeDir := t.TempDir()
	srvOpts := bustest.Options{Name: "audit-restart", Port: port, StoreDir: storeDir}
	srv := bustest.Start(t, srvOpts)
	provisionTasks(t, srv.ClientURL())

	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	cap := newLineCapture()
	exp, err := New(client, Config{
		Writer:              cap,
		Logger:              discardLogger(),
		PullExpiry:          1500 * time.Millisecond,
		PullHeartbeat:       500 * time.Millisecond,
		RetryBackoffInitial: 20 * time.Millisecond,
		RetryBackoffMax:     100 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	select {
	case <-exp.Ready():
	case err := <-done:
		t.Fatalf("exporter exited before ready: %v", err)
	case <-time.After(testTimeout):
		t.Fatal("exporter not ready")
	}

	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-before"), makeMessageEnv(t, "platform", "task-before", "ctx-r", "before restart"))
	cap.waitCount(t, 1)
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, 1)

	// Restart server on the same port and JetStream store directory.
	srv = bustest.Restart(t, srvOpts, srv)

	waitCondition(t, "client reconnect after server restart", client.Connected)

	publishEnvelope(t, client, lib.TaskInSubject("platform", "task-after"), makeMessageEnv(t, "platform", "task-after", "ctx-r", "after restart"))
	cap.waitCount(t, 2)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}

	recs := cap.records(t)
	if len(recs) != 2 || recs[0].TaskID != "task-before" || recs[1].TaskID != "task-after" {
		t.Fatalf("records across restart = %+v", recs)
	}
}

// TestExporterRebindsAfterTerminalConnectionClose verifies NR-2 behavior: when
// the underlying connection closes terminally (nats.ErrConnectionClosed) and
// JetStreamSource returns a rebuilt JetStream handle, Exporter rebinds the
// durable on the new handle and resumes exporting without process restart.
func TestExporterRebindsAfterTerminalConnectionClose(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-nr2", StoreDir: t.TempDir()})
	provisionTasks(t, srv.ClientURL())

	pubClient, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect pub: %v", err)
	}
	defer pubClient.Close()

	nc1, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatalf("connect nc1: %v", err)
	}
	js1, err := jetstream.New(nc1)
	if err != nil {
		t.Fatalf("jetstream nc1: %v", err)
	}
	src := &swappableJSSource{js: js1}

	cap := newLineCapture()
	exp, err := New(src, Config{
		Writer:              cap,
		Logger:              discardLogger(),
		PullExpiry:          1500 * time.Millisecond,
		PullHeartbeat:       500 * time.Millisecond,
		RetryBackoffInitial: 15 * time.Millisecond,
		RetryBackoffMax:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	select {
	case <-exp.Ready():
	case err := <-done:
		t.Fatalf("exporter exited before ready: %v", err)
	case <-time.After(testTimeout):
		t.Fatal("exporter not ready")
	}

	publishEnvelope(t, pubClient, lib.TaskInSubject("platform", "task-c1"), makeMessageEnv(t, "platform", "task-c1", "ctx-nr2", "conn1"))
	cap.waitCount(t, 1)
	waitConsumerAckFloor(t, pubClient.JetStream(), DefaultStream, DefaultDurable, 1)

	// Swap in a fresh JetStream handle and force terminal close on nc1.
	nc2, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatalf("connect nc2: %v", err)
	}
	defer nc2.Close()
	js2, err := jetstream.New(nc2)
	if err != nil {
		t.Fatalf("jetstream nc2: %v", err)
	}
	src.Set(js2)
	nc1.Close()

	waitCondition(t, "exporter rebind on new JetStream handle", func() bool {
		return exp.Stats().Rebinds >= 2
	})

	publishEnvelope(t, pubClient, lib.TaskInSubject("platform", "task-c2"), makeMessageEnv(t, "platform", "task-c2", "ctx-nr2", "conn2"))
	cap.waitCount(t, 2)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}

	recs := cap.records(t)
	if len(recs) != 2 || recs[0].TaskID != "task-c1" || recs[1].TaskID != "task-c2" {
		t.Fatalf("records across terminal close = %+v", recs)
	}
}

type cancelAfterOneWriter struct {
	mu      sync.Mutex
	count   int
	cancel  context.CancelFunc
	firstCh chan struct{}
}

func (w *cancelAfterOneWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	w.count++
	c := w.count
	w.mu.Unlock()
	if c == 1 {
		// Cancel the exporter immediately after committing the first message
		// while the rest of the pulled batch sits buffered in MessagesContext.
		w.cancel()
		close(w.firstCh)
		return len(p), nil
	}
	return 0, errors.New("unexpected write after cancellation")
}

// TestExporterDrainAndNakReleasesBufferedMessagesImmediately proves that when
// an exporter stops with messages buffered locally inside its pull iterator,
// drainAndNak immediately Naks them so the next exporter receives them right
// away rather than waiting for the durable's long AckWait.
func TestExporterDrainAndNakReleasesBufferedMessagesImmediately(t *testing.T) {
	t.Parallel()

	srv := bustest.Start(t, bustest.Options{Name: "audit-drain-nak", StoreDir: t.TempDir()})
	provisionTasks(t, srv.ClientURL())

	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(discardLogger()))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	const totalMsgs = 5
	for i := 1; i <= totalMsgs; i++ {
		id := "task-d" + string(rune('0'+i))
		publishEnvelope(t, client, lib.TaskInSubject("platform", id), makeMessageEnv(t, "platform", id, "ctx-d", "buffered"))
	}

	// Use a 60s AckWait so if buffered messages were NOT Nak'd on stop, a
	// second exporter would stall far past testTimeout (30s).
	const longAckWait = 60 * time.Second
	ctx1, cancel1 := context.WithCancel(context.Background())
	w1 := &cancelAfterOneWriter{cancel: cancel1, firstCh: make(chan struct{})}
	exp1, err := New(client, Config{
		Writer:     w1,
		Logger:     discardLogger(),
		BatchSize:  totalMsgs,
		AckWait:    longAckWait,
		PullExpiry: 2 * time.Second,
	})
	if err != nil {
		t.Fatalf("New exp1: %v", err)
	}
	done1 := make(chan error, 1)
	go func() { done1 <- exp1.Run(ctx1) }()

	select {
	case <-w1.firstCh:
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for first message")
	}
	if err := waitDone(t, done1); err != nil {
		t.Fatalf("exp1.Run: %v", err)
	}
	if exp1.Stats().Exported != 1 {
		t.Fatalf("exp1 exported = %d, want exactly 1 (buffered remainder must be Nak'd, not exported)", exp1.Stats().Exported)
	}
	if got := exp1.Stats().WriteErrors; got != 0 {
		t.Fatalf("WriteErrors = %d, want 0 (ctx.Err() guard should prevent writes after cancel)", got)
	}

	// Second exporter must receive the remaining 4 buffered messages promptly
	// (proving drainAndNak Nak'd them rather than leaving them pending for 60s).
	cap2 := newLineCapture()
	exp2, err := New(client, Config{
		Writer:     cap2,
		Logger:     discardLogger(),
		BatchSize:  totalMsgs,
		AckWait:    longAckWait,
		PullExpiry: 2 * time.Second,
	})
	if err != nil {
		t.Fatalf("New exp2: %v", err)
	}
	ctx2, cancel2 := context.WithCancel(context.Background())
	done2 := make(chan error, 1)
	go func() { done2 <- exp2.Run(ctx2) }()

	cap2.waitCount(t, totalMsgs-1)
	waitConsumerAckFloor(t, client.JetStream(), DefaultStream, DefaultDurable, totalMsgs)
	cancel2()
	if err := waitDone(t, done2); err != nil {
		t.Fatalf("exp2.Run: %v", err)
	}

	seen := map[uint64]bool{}
	for _, rec := range cap2.records(t) {
		seen[rec.Sequence] = true
	}
	for seq := uint64(2); seq <= totalMsgs; seq++ {
		if !seen[seq] {
			t.Errorf("sequence %d missing from second exporter after drainAndNak", seq)
		}
	}
}

// TestExporterCountsAckErrorsWhenDoubleAckFails proves that when DoubleAck is
// rejected/times out (e.g., missing $JS.ACK grant), Exporter increments
// Stats().AckErrors and does not count the message as exported.
func TestExporterCountsAckErrorsWhenDoubleAckFails(t *testing.T) {
	t.Parallel()

	conf := `
jetstream {}
accounts {
  TRUSTED {
    jetstream: enabled
    users [
      {
        user: admin
        password: "pw-admin"
      }
      {
        user: audit
        password: "pw-audit"
        permissions {
          publish {
            allow = [
              "$JS.API.STREAM.INFO.TASKS",
              "$JS.API.CONSUMER.CREATE.TASKS.audit",
              "$JS.API.CONSUMER.CREATE.TASKS.audit.>",
              "$JS.API.CONSUMER.MSG.NEXT.TASKS.audit",
              "_INBOX.audit.>"
            ]
          }
          subscribe {
            allow = [
              "_INBOX.audit.>"
            ]
          }
        }
      }
    ]
  }
}
`
	srv := startServerFromConf(t, conf)
	provisionTasks(t, srv.ClientURL(), nats.UserInfo("admin", "pw-admin"))

	adminClient, err := lib.Connect(context.Background(), srv.ClientURL(),
		lib.WithLogger(discardLogger()),
		lib.WithNATSOptions(nats.UserInfo("admin", "pw-admin")),
	)
	if err != nil {
		t.Fatalf("connect admin: %v", err)
	}
	defer adminClient.Close()
	publishEnvelope(t, adminClient, lib.TaskInSubject("platform", "task-noack"), makeMessageEnv(t, "platform", "task-noack", "ctx-na", "hello"))

	auditClient, err := lib.Connect(context.Background(), srv.ClientURL(),
		lib.WithLogger(discardLogger()),
		lib.WithUserPassword("audit", "pw-audit"),
	)
	if err != nil {
		t.Fatalf("connect audit: %v", err)
	}
	defer auditClient.Close()

	cap := newLineCapture()
	exp, err := New(auditClient, Config{
		Writer:              cap,
		Logger:              discardLogger(),
		PullExpiry:          1500 * time.Millisecond,
		PullHeartbeat:       500 * time.Millisecond,
		AckTimeout:          150 * time.Millisecond,
		RetryBackoffInitial: 15 * time.Millisecond,
		RetryBackoffMax:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	waitCondition(t, "AckErrors >= 1", func() bool {
		return exp.Stats().AckErrors >= 1
	})
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}
	if stats := exp.Stats(); stats.AckErrors < 1 || stats.Exported != 0 {
		t.Fatalf("stats = %+v, want AckErrors>=1 and Exported==0", stats)
	}
}

var (
	renderedTLSBlockRe     = regexp.MustCompile(`(?s)tls \{[^}]*\}\n?`)
	renderedCalloutBlockRe = regexp.MustCompile(`(?s)authorization \{.*\}\s*$`)
)

func startServerFromConf(t *testing.T, conf string) *natsserver.Server {
	t.Helper()
	confPath := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(confPath, []byte(conf), 0o600); err != nil {
		t.Fatalf("write nats.conf: %v", err)
	}
	opts, err := natsserver.ProcessConfigFile(confPath)
	if err != nil {
		t.Fatalf("ProcessConfigFile: %v", err)
	}
	opts.NoLog = true
	opts.NoSigs = true
	opts.PidFile = filepath.Join(t.TempDir(), "nats.pid")
	opts.Host = "127.0.0.1"
	opts.Port = -1
	opts.HTTPPort = -1
	opts.StoreDir = t.TempDir()

	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go srv.Start()
	t.Cleanup(func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	})
	if !srv.ReadyForConnections(testTimeout) {
		t.Fatal("nats-server not ready")
	}
	return srv
}

// TestExporterWorksWithRenderedGatewayPermissions proves empirically against
// the operator's committed rendered-nats.conf that the existing gateway user
// already holds every JetStream permission needed to bind the "audit" durable
// on TASKS, pull batches, and DoubleAck without any NATS permission changes.
func TestExporterWorksWithRenderedGatewayPermissions(t *testing.T) {
	t.Parallel()

	rendered, err := os.ReadFile(filepath.Join("..", "authcallout", "testdata", "rendered-nats.conf"))
	if err != nil {
		t.Fatalf("read rendered-nats.conf: %v", err)
	}
	// Strip TLS and auth_callout so the embedded server boots standalone with
	// the exact rendered TRUSTED/APP/CONSOLE accounts and static user grants.
	conf := renderedTLSBlockRe.ReplaceAllString(string(rendered), "")
	conf = renderedCalloutBlockRe.ReplaceAllString(conf, "")
	srv := startServerFromConf(t, conf)

	// Provision TASKS using the rendered static `seed` identity (which holds
	// STREAM.CREATE.TASKS).
	provisionTasks(t, srv.ClientURL(),
		nats.UserInfo("seed", "pw-seed"),
		nats.CustomInboxPrefix("_INBOX.seed"),
	)

	// Connect as the rendered `gateway` identity.
	gwClient, err := lib.Connect(context.Background(), srv.ClientURL(),
		lib.WithName("test-gateway-audit"),
		lib.WithLogger(discardLogger()),
		lib.WithUserPassword("gateway", "pw-gateway"),
	)
	if err != nil {
		t.Fatalf("lib.Connect as gateway: %v", err)
	}
	defer gwClient.Close()

	var asyncMu sync.Mutex
	var asyncErrs []error
	removeHook := gwClient.OnAsyncError(func(err error) {
		asyncMu.Lock()
		asyncErrs = append(asyncErrs, err)
		asyncMu.Unlock()
	})
	defer removeHook()

	publishEnvelope(t, gwClient, lib.TaskInSubject("platform", "task-gw"), makeMessageEnv(t, "platform", "task-gw", "ctx-gw", "check cluster"))

	cap := newLineCapture()
	exp, err := New(gwClient, Config{
		Writer:     cap,
		Logger:     discardLogger(),
		PullExpiry: 2 * time.Second,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	cap.waitCount(t, 1)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}

	asyncMu.Lock()
	errsCopy := append([]error(nil), asyncErrs...)
	asyncMu.Unlock()
	if len(errsCopy) > 0 {
		t.Fatalf("gateway user hit NATS async permission errors: %v", errsCopy)
	}
	recs := cap.records(t)
	if len(recs) != 1 || recs[0].TaskID != "task-gw" {
		t.Fatalf("records = %+v", recs)
	}
}

// TestExporterWorksWithMinimalReadOnlyAuditPrincipal proves the exact
// least-privilege NATS permission footprint for a future standalone audit
// exporter principal: it can consume and DoubleAck TASKS on durable "audit",
// and is refused every write or destructive stream operation.
func TestExporterWorksWithMinimalReadOnlyAuditPrincipal(t *testing.T) {
	t.Parallel()

	conf := `
jetstream {}
accounts {
  TRUSTED {
    jetstream: enabled
    users [
      {
        user: admin
        password: "pw-admin"
      }
      {
        user: audit
        password: "pw-audit"
        permissions {
          publish {
            allow = [
              "$JS.API.STREAM.INFO.TASKS",
              "$JS.API.CONSUMER.CREATE.TASKS.audit",
              "$JS.API.CONSUMER.CREATE.TASKS.audit.>",
              "$JS.API.CONSUMER.MSG.NEXT.TASKS.audit",
              "$JS.ACK.TASKS.audit.>",
              "_INBOX.audit.>"
            ]
          }
          subscribe {
            allow = [
              "_INBOX.audit.>"
            ]
          }
        }
      }
    ]
  }
}
`
	srv := startServerFromConf(t, conf)
	provisionTasks(t, srv.ClientURL(), nats.UserInfo("admin", "pw-admin"))

	adminClient, err := lib.Connect(context.Background(), srv.ClientURL(),
		lib.WithLogger(discardLogger()),
		lib.WithNATSOptions(nats.UserInfo("admin", "pw-admin")),
	)
	if err != nil {
		t.Fatalf("connect admin: %v", err)
	}
	defer adminClient.Close()

	publishEnvelope(t, adminClient, lib.TaskInSubject("platform", "task-ro"), makeMessageEnv(t, "platform", "task-ro", "ctx-ro", "readonly check"))

	auditClient, err := lib.Connect(context.Background(), srv.ClientURL(),
		lib.WithName("test-readonly-audit"),
		lib.WithLogger(discardLogger()),
		lib.WithUserPassword("audit", "pw-audit"),
	)
	if err != nil {
		t.Fatalf("connect audit: %v", err)
	}
	defer auditClient.Close()

	var asyncMu sync.Mutex
	var asyncErrs []error
	removeHook := auditClient.OnAsyncError(func(err error) {
		asyncMu.Lock()
		asyncErrs = append(asyncErrs, err)
		asyncMu.Unlock()
	})
	defer removeHook()

	// Use a bufio.Writer to also exercise standard library buffered Flusher path.
	var buf bytes.Buffer
	bw := bufio.NewWriter(&buf)
	doneNotify := make(chan struct{}, 1)
	wrapped := &notifyingFlushWriter{bw: bw, notify: doneNotify}

	exp, err := New(auditClient, Config{
		Writer:     wrapped,
		Logger:     discardLogger(),
		PullExpiry: 2 * time.Second,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- exp.Run(ctx) }()

	select {
	case <-doneNotify:
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for minimal read-only audit principal to export")
	}
	waitConsumerAckFloor(t, adminClient.JetStream(), DefaultStream, DefaultDurable, 1)
	cancel()
	if err := waitDone(t, done); err != nil {
		t.Fatalf("Run: %v", err)
	}

	asyncMu.Lock()
	errsCopy := append([]error(nil), asyncErrs...)
	asyncMu.Unlock()
	if len(errsCopy) > 0 {
		t.Fatalf("minimal read-only audit user hit NATS async errors during normal export: %v", errsCopy)
	}

	var rec Record
	if err := json.Unmarshal(bytes.TrimSpace(buf.Bytes()), &rec); err != nil {
		t.Fatalf("unmarshal exported line %q: %v", buf.String(), err)
	}
	if rec.TaskID != "task-ro" || rec.Sequence != 1 {
		t.Fatalf("exported record = %+v", rec)
	}

	// Helper to assert that NATS actually raised a Permissions Violation on the
	// denied publish subject (not a vacuous context expiry).
	waitPermissionViolation := func(t *testing.T, subject string) {
		t.Helper()
		waitCondition(t, "permission violation for "+subject, func() bool {
			asyncMu.Lock()
			defer asyncMu.Unlock()
			for _, e := range asyncErrs {
				s := e.Error()
				if strings.Contains(s, "Permissions Violation") && strings.Contains(s, subject) {
					return true
				}
			}
			return false
		})
	}

	// Negative security assertions — each gets its own fresh context.
	const denyWait = 500 * time.Millisecond

	// 1. Cannot publish onto a2a.tasks.>
	forgedSubj := lib.TaskInSubject("platform", "task-forged")
	pubCtx, pubCancel := context.WithTimeout(context.Background(), denyWait)
	pubErr := auditClient.Publish(pubCtx, forgedSubj, makeMessageEnv(t, "platform", "task-forged", "ctx-f", "forged"))
	pubCancel()
	if pubErr == nil {
		t.Fatal("read-only audit user was able to publish onto a2a.tasks.>")
	}
	waitPermissionViolation(t, forgedSubj)

	// 2. Cannot delete TASKS stream
	delCtx, delCancel := context.WithTimeout(context.Background(), denyWait)
	delErr := auditClient.JetStream().DeleteStream(delCtx, DefaultStream)
	delCancel()
	if delErr == nil {
		t.Fatal("read-only audit user was able to delete TASKS stream")
	}
	waitPermissionViolation(t, "$JS.API.STREAM.DELETE."+DefaultStream)

	// 3. Can read STREAM.INFO (bind stream handle), then CANNOT purge TASKS
	streamCtx, streamCancel := context.WithTimeout(context.Background(), 5*time.Second)
	s, err := auditClient.JetStream().Stream(streamCtx, DefaultStream)
	streamCancel()
	if err != nil {
		t.Fatalf("audit user should be able to bind TASKS via STREAM.INFO, got: %v", err)
	}
	purgeCtx, purgeCancel := context.WithTimeout(context.Background(), denyWait)
	purgeErr := s.Purge(purgeCtx)
	purgeCancel()
	if purgeErr == nil {
		t.Fatal("read-only audit user was able to purge TASKS stream")
	}
	waitPermissionViolation(t, "$JS.API.STREAM.PURGE."+DefaultStream)

	// 4. Cannot delete its durable consumer
	delConsCtx, delConsCancel := context.WithTimeout(context.Background(), denyWait)
	delConsErr := auditClient.JetStream().DeleteConsumer(delConsCtx, DefaultStream, DefaultDurable)
	delConsCancel()
	if delConsErr == nil {
		t.Fatal("read-only audit user was able to delete durable consumer")
	}
	waitPermissionViolation(t, "$JS.API.CONSUMER.DELETE."+DefaultStream+"."+DefaultDurable)

	// Confirm via admin that TASKS still holds its original 1 message and durable.
	verifyCtx, verifyCancel := context.WithTimeout(context.Background(), testTimeout)
	defer verifyCancel()
	adminStream, err := adminClient.JetStream().Stream(verifyCtx, DefaultStream)
	if err != nil {
		t.Fatalf("admin Stream TASKS: %v", err)
	}
	si, err := adminStream.Info(verifyCtx)
	if err != nil {
		t.Fatalf("admin Stream.Info: %v", err)
	}
	if si.State.Msgs != 1 {
		t.Fatalf("TASKS message count after denied ops = %d, want 1", si.State.Msgs)
	}
	if _, err := adminClient.JetStream().Consumer(verifyCtx, DefaultStream, DefaultDurable); err != nil {
		t.Fatalf("audit durable missing after denied delete: %v", err)
	}
}

type notifyingFlushWriter struct {
	mu     sync.Mutex
	bw     *bufio.Writer
	notify chan struct{}
}

func (w *notifyingFlushWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.bw.Write(p)
}

func (w *notifyingFlushWriter) Flush() error {
	w.mu.Lock()
	err := w.bw.Flush()
	w.mu.Unlock()
	if err == nil {
		select {
		case w.notify <- struct{}{}:
		default:
		}
	}
	return err
}

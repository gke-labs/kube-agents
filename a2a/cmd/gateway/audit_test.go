package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/auditexport"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

type syncAuditSink struct {
	mu     sync.Mutex
	buf    bytes.Buffer
	notify chan struct{}
}

func (s *syncAuditSink) Write(p []byte) (int, error) {
	s.mu.Lock()
	n, err := s.buf.Write(p)
	s.mu.Unlock()
	select {
	case s.notify <- struct{}{}:
	default:
	}
	return n, err
}

func (s *syncAuditSink) bytes() []byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]byte(nil), s.buf.Bytes()...)
}

func TestStartAuditExporterExportsJSONLAndStopsCleanly(t *testing.T) {
	t.Parallel()

	srv := startJetStreamTestServer(t)
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	client, err := lib.Connect(context.Background(), srv.ClientURL(), lib.WithLogger(log))
	if err != nil {
		t.Fatalf("lib.Connect: %v", err)
	}
	defer client.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if _, err := client.JetStream().CreateOrUpdateStream(ctx, jetstream.StreamConfig{
		Name:      auditexport.DefaultStream,
		Subjects:  []string{auditexport.DefaultFilterSubject},
		Retention: jetstream.LimitsPolicy,
		MaxAge:    72 * time.Hour,
	}); err != nil {
		t.Fatalf("CreateOrUpdateStream: %v", err)
	}

	payload, err := json.Marshal(lib.Message{
		Role:      "user",
		MessageID: "m-1",
		TaskID:    "task-gw-wire",
		ContextID: "ctx-gw-wire",
		Parts:     []lib.Part{{Kind: "text", Text: "sensitive user ask"}},
	})
	if err != nil {
		t.Fatalf("marshal payload: %v", err)
	}
	env, err := lib.NewMessageEnvelope(lib.Party{Session: "chatops"}, "task-gw-wire", "ctx-gw-wire", "corr-gw-wire", payload)
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	if err := client.Publish(ctx, lib.TaskInSubject("platform", "task-gw-wire"), env); err != nil {
		t.Fatalf("Publish: %v", err)
	}

	sink := &syncAuditSink{notify: make(chan struct{}, 4)}
	stop, err := startAuditExporter(ctx, client, &gateway.Config{
		AuditExport:  true,
		AuditDurable: auditexport.DefaultDurable,
	}, sink, log)
	if err != nil {
		t.Fatalf("startAuditExporter: %v", err)
	}

	select {
	case <-sink.notify:
	case <-ctx.Done():
		t.Fatal("timed out waiting for gateway audit exporter line")
	}
	stop()

	var rec auditexport.Record
	raw := sink.bytes()
	if err := json.Unmarshal(bytes.TrimSpace(raw), &rec); err != nil {
		t.Fatalf("unmarshal line %q: %v", raw, err)
	}
	if rec.TaskID != "task-gw-wire" || rec.ConversationID != "ctx-gw-wire" || rec.Sequence != 1 {
		t.Fatalf("record = %+v", rec)
	}
	if bytes.Contains(raw, []byte("sensitive user ask")) {
		t.Fatalf("gateway audit exporter leaked raw prompt: %s", raw)
	}
}

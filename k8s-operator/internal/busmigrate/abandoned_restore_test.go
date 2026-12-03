package busmigrate

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// On nats-server 2.11 a restore the client abandoned is cleaned up by name
// when its stall timer fires, deleting a stream restored under that name in
// the meantime. A run that abandoned a restore checks, once that window has
// passed, that every stream it restored is still there, and fails loudly on
// one that vanished instead of releasing the bus without it.
func TestARestoredStreamThatVanishedFailsTheRun(t *testing.T) {
	srv := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(srv)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	for _, name := range []string{"A", "B"} {
		if _, err := js.AddStream(&nats.StreamConfig{Name: name, Subjects: []string{name + ".>"}}); err != nil {
			t.Fatal(err)
		}
	}
	ctx := context.Background()
	start := time.Now()
	if err := verifyRestoredStreams(ctx, nc, []string{"A", "B"}, start.Add(300*time.Millisecond)); err != nil {
		t.Fatalf("both streams there: %v", err)
	}
	if took := time.Since(start); took < 300*time.Millisecond {
		t.Errorf("checked after %s, before the abandoned restore's window ended", took)
	}
	if err := js.DeleteStream("B"); err != nil {
		t.Fatal(err)
	}
	err = verifyRestoredStreams(ctx, nc, []string{"A", "B"}, time.Time{})
	if err == nil || !strings.Contains(err.Error(), "stream B") || !strings.Contains(err.Error(), "vanished") {
		t.Fatalf("err = %v, want stream B named as vanished", err)
	}
}

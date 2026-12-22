package busmigrate

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A restore the client abandoned is cleaned up by name on the server
// when its stall timer fires, deleting a stream restored under that name in
// the meantime. A run that abandoned a restore checks, once that window has
// passed, that every stream it restored is still there, and fails loudly on
// one that vanished instead of releasing the bus without it.
func TestARestoredStreamThatVanishedFailsTheRun(t *testing.T) {
	t.Parallel()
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

// restoredCheck is one call of the post-restore check.
type restoredCheck struct {
	streams []string
	until   time.Time
}

// recordRestoredChecks shortens the abandoned-restore window for the test and
// records every post-restore check restoreAll makes, still running the real
// one.
func recordRestoredChecks(t *testing.T) *[]restoredCheck {
	t.Helper()
	var checks []restoredCheck
	wait, verify := abandonedRestoreWait, verifyRestored
	abandonedRestoreWait = 300 * time.Millisecond
	verifyRestored = func(ctx context.Context, nc *nats.Conn, streams []string, until time.Time) error {
		checks = append(checks, restoredCheck{streams: append([]string(nil), streams...), until: until})
		return verify(ctx, nc, streams, until)
	}
	t.Cleanup(func() { abandonedRestoreWait, verifyRestored = wait, verify })
	return &checks
}

// A run whose restores all succeeded the first time checks its streams at
// once: nothing it abandoned can still be cleaned up.
func TestACleanRestoreChecksItsStreamsWithoutWaiting(t *testing.T) {
	// Serial: recordRestoredChecks swaps package-level abandonedRestoreWait and verifyRestored.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	checks := recordRestoredChecks(t)
	if _, _, err := restoreAll(context.Background(), nc, []string{"TASKS"}, dir, run, 1); err != nil {
		t.Fatal(err)
	}
	if len(*checks) != 1 || !(*checks)[0].until.IsZero() {
		t.Errorf("post-restore checks %+v, want one with nothing to wait out", *checks)
	}
}

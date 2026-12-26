package busmigrate

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A forward restore pod run again over a stream the server trimmed after the
// first run restored it. The fit check measures the oldest message's age at
// the snapshot's TakenAt, so it admits a snapshot whose messages pass
// max_age before the restore; the restored stream's own max_age then trims
// them, and its message count no longer matches the snapshot's.
// alreadyRestored answers false, the restore is refused 10130 on the held
// name, and the loop frees the name and restores again. The second run must
// succeed and end where the first did: the same config, last sequence and
// message count. Runs against the real binaries in the bus version workflow.
func TestARestoreRunAgainOverAStreamTheServerTrimmedEndsWhereTheFirstRunDid(t *testing.T) {
	// Serial: swaps package-level restoreLog and starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	const maxAge = 3 * time.Second
	const seeded = 20
	src := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	snc, err := nats.Connect(src.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	sjs, err := snc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := sjs.AddStream(&nats.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}, MaxAge: maxAge, Storage: nats.FileStorage}); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < seeded; i++ {
		if _, err := sjs.Publish(fmt.Sprintf("a2a.tasks.%d", i), []byte("x")); err != nil {
			t.Fatal(err)
		}
	}
	var buf bytes.Buffer
	meta, err := Snapshot(context.Background(), snc, "TASKS", &buf)
	snc.Close()
	shutdown(src)
	if err != nil {
		t.Fatal(err)
	}
	if meta.State.Msgs != seeded {
		t.Fatalf("the snapshot holds %d messages, want %d", meta.State.Msgs, seeded)
	}
	policy := policyOf(meta.Config)
	if err := fitsRenderedLimits("TASKS", meta.State, policy, meta.TakenAt); err != nil {
		t.Fatalf("the snapshot does not fit at TakenAt; the case can't stand: %v", err)
	}
	dir, run := stageTasks(t, meta, buf.Bytes(), policy)

	base := t.TempDir()
	s0 := startServer(t, "a2a-nats-0", filepath.Join(base, "0"), 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	defer shutdown(s2, s1, s0)
	nc, err := nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ctx := context.Background()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}

	// Past max_age, so the restored stream is trimmed as soon as it exists.
	time.Sleep(time.Until(meta.State.FirstTime.Add(maxAge + time.Second)))

	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); err != nil {
		t.Fatalf("first run: %v", err)
	}
	first := trimmedTasks(ctx, t, nc, "first")
	// policy is what the restore holds the stream to here: the snapshot's own
	// limits, so widening them changes nothing.
	if alreadyRestored(ctx, nc, policy, meta.State, 3) {
		t.Fatal("the trimmed stream is taken as already restored; the case can't stand")
	}

	var logged bytes.Buffer
	restoreLog = &logged
	defer func() { restoreLog = os.Stderr }()
	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); err != nil {
		t.Fatalf("second run: %v\nattempt log:\n%s", err, logged.String())
	}
	// The second run took the held name's path: its first attempt refused
	// 10130, the name freed, and a later attempt restored.
	if !strings.Contains(logged.String(), "attempt 1") || !strings.Contains(logged.String(), "10130") {
		t.Errorf("the second run did not restore over the held name: %q", logged.String())
	}
	second := trimmedTasks(ctx, t, nc, "second")

	raised := policy
	raised.Replicas = 3
	if problems := raised.Check(second.Config); len(problems) != 0 {
		t.Errorf("after the second run the stream is outside its policy: %v", problems)
	}
	if second.Config.MaxAge != first.Config.MaxAge || second.Config.Replicas != first.Config.Replicas {
		t.Errorf("after the second run max_age %s replicas %d, after the first %s %d",
			second.Config.MaxAge, second.Config.Replicas, first.Config.MaxAge, first.Config.Replicas)
	}
	// Both runs end trimmed to no messages (trimmedTasks waits for that), so
	// the last sequence is what tells them apart.
	if second.State.LastSeq != first.State.LastSeq {
		t.Errorf("after the second run last sequence %d, after the first %d", second.State.LastSeq, first.State.LastSeq)
	}
	if second.State.LastSeq != meta.State.LastSeq {
		t.Errorf("last sequence %d, the snapshot's %d", second.State.LastSeq, meta.State.LastSeq)
	}
}

// trimmedTasks waits for the server to trim TASKS to no messages and returns
// its info then.
func trimmedTasks(ctx context.Context, t *testing.T, nc *nats.Conn, run string) *nats.StreamInfo {
	t.Helper()
	for deadline := time.Now().Add(15 * time.Second); ; time.Sleep(100 * time.Millisecond) {
		info, err := streamInfo(ctx, nc, "TASKS")
		if err == nil && info.State.Msgs == 0 {
			return info
		}
		if time.Now().After(deadline) {
			t.Fatalf("after the %s run the server never trimmed TASKS: %+v, %v", run, info, err)
		}
	}
}

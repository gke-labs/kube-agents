package busmigrate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// snapshotTasks seeds a one-server bus and snapshots TASKS from it.
func snapshotTasks(t *testing.T) (*Metadata, []byte) {
	t.Helper()
	src := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(src)
	seedBus(t, src.ClientURL(), 1)
	nc, err := nats.Connect(src.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	var buf bytes.Buffer
	meta, err := Snapshot(context.Background(), nc, "TASKS", &buf)
	if err != nil {
		t.Fatal(err)
	}
	return meta, buf.Bytes()
}

// restoreTasksUnder restores TASKS into a fresh server under policy, counting the
// RESTORE requests sent, and returns the error and the server's connection.
func restoreTasksUnder(t *testing.T, meta *Metadata, data []byte, policy StreamPolicy) (error, int, *nats.Conn) {
	t.Helper()
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	t.Cleanup(func() { shutdown(dst) })
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	sub, err := nc.SubscribeSync("$JS.API.STREAM.RESTORE.>")
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	err = RestoreVerified(context.Background(), nc, meta.Config, meta.State, meta.TakenAt, opener(data), Digest(data), policy)
	// Exact only while RestoreVerified publishes on nc; a separate connection would race Flush.
	if ferr := nc.Flush(); ferr != nil {
		t.Fatal(ferr)
	}
	sent, _, perr := sub.Pending()
	if perr != nil {
		t.Fatal(perr)
	}
	return err, sent, nc
}

// The restore sends the rendered max_bytes and max_age, not the snapshot's,
// and the read-back holds the stream to them.
func TestARestoreSendsTheRenderedLimits(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	policy := policyOf(meta.Config)
	policy.MaxBytes = meta.Config.MaxBytes * 2
	policy.MaxAge = 72 * time.Hour
	if meta.Config.MaxBytes == policy.MaxBytes || meta.Config.MaxAge == policy.MaxAge {
		t.Fatal("the render must differ from the snapshot for this test to mean anything")
	}
	err, _, nc := restoreTasksUnder(t, meta, data, policy)
	if err != nil {
		t.Fatalf("a snapshot that fits the rendered limits: %v", err)
	}
	js, _ := nc.JetStream()
	info, err := js.StreamInfo("TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if info.Config.MaxBytes != policy.MaxBytes || info.Config.MaxAge != policy.MaxAge {
		t.Errorf("restored max_bytes %d max_age %s, want the render's %d and %s", info.Config.MaxBytes, info.Config.MaxAge, policy.MaxBytes, policy.MaxAge)
	}
	if info.State.Msgs != meta.State.Msgs {
		t.Errorf("restored %d messages, want the snapshot's %d", info.State.Msgs, meta.State.Msgs)
	}
}

// A snapshot holding more bytes than the rendered max_bytes is refused before
// anything is sent, naming the cause, and leaves no stream behind.
func TestASnapshotOverTheRenderedBytesIsRefused(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	if meta.State.Bytes < 2 {
		t.Fatalf("the seed holds %d bytes", meta.State.Bytes)
	}
	policy := policyOf(meta.Config)
	policy.MaxBytes = int64(meta.State.Bytes) - 1
	err, sent, nc := restoreTasksUnder(t, meta, data, policy)
	if !errors.Is(err, ErrOverRenderedLimits) {
		t.Fatalf("err = %v, want ErrOverRenderedLimits", err)
	}
	if sent != 0 {
		t.Errorf("%d RESTORE requests sent for a snapshot over the rendered cap", sent)
	}
	js, _ := nc.JetStream()
	if _, err := js.StreamInfo("TASKS"); !errors.Is(err, nats.ErrStreamNotFound) {
		t.Errorf("TASKS after the refusal: %v, want no stream", err)
	}
}

// A snapshot whose oldest message was already older than the rendered
// max_age when it was taken (a stream an earlier install kept longer) is
// refused the same way.
func TestASnapshotOlderThanTheRenderedAgeIsRefused(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	if meta.State.Msgs == 0 || meta.State.FirstTime.IsZero() {
		t.Fatal("the seed has no oldest message")
	}
	policy := policyOf(meta.Config)
	policy.MaxAge = time.Second
	// Taken once the oldest message was past max_age by more than the
	// server's lateness allows (MaxAgeSlack).
	meta.TakenAt = meta.State.FirstTime.Add(policy.MaxAge + MaxAgeSlack + time.Second)
	err, sent, _ := restoreTasksUnder(t, meta, data, policy)
	if !errors.Is(err, ErrOverRenderedLimits) {
		t.Fatalf("err = %v, want ErrOverRenderedLimits", err)
	}
	if sent != 0 {
		t.Errorf("%d RESTORE requests sent for a snapshot older than the rendered max_age", sent)
	}
}

// A stream inside the rendered max_age when its snapshot was taken is
// restored though its oldest message ages past it during the freeze: the
// live bus trims to the same age, so the restored stream's own max_age
// trims only what the bus would have dropped anyway.
func TestAStreamThatAgedDuringTheFreezeIsRestored(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	if meta.TakenAt.IsZero() || meta.State.FirstTime.IsZero() {
		t.Fatal("the snapshot records no time, or the seed no oldest message")
	}
	policy := policyOf(meta.Config)
	policy.MaxAge = 3 * time.Minute // at least the stream's 2m duplicate window
	// Taken a minute after the oldest message: inside max_age then, so it
	// is restored whatever the time is now.
	inside := meta
	inside.TakenAt = meta.State.FirstTime.Add(time.Minute)
	if err, _, _ := restoreTasksUnder(t, inside, data, policy); err != nil {
		t.Fatalf("taken inside max_age: err = %v, want the stream restored", err)
	}
	// Taken four minutes after it: past max_age then, so it is refused,
	// though only seconds have passed since the seed.
	past := meta
	past.TakenAt = meta.State.FirstTime.Add(4 * time.Minute)
	if err, _, _ := restoreTasksUnder(t, past, data, policy); !errors.Is(err, ErrOverRenderedLimits) {
		t.Fatalf("taken past max_age: err = %v, want ErrOverRenderedLimits", err)
	}
}

// The fit check's edges: at the cap and inside the age it passes, as does an
// oldest message up to MaxAgeSlack past the age (the server trims late), an
// empty stream has no oldest message, and a limit of zero is none.
func TestFitsRenderedLimitsEdges(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 11, 3, 12, 0, 0, 0, time.UTC)
	p := StreamPolicy{MaxBytes: 100, MaxAge: time.Hour}
	for _, tc := range []struct {
		name  string
		state nats.StreamState
		p     StreamPolicy
		ok    bool
	}{
		{"at the cap", nats.StreamState{Bytes: 100, Msgs: 1, FirstTime: now.Add(-time.Minute)}, p, true},
		{"one over the cap", nats.StreamState{Bytes: 101, Msgs: 1, FirstTime: now.Add(-time.Minute)}, p, false},
		{"exactly max_age old", nats.StreamState{Bytes: 1, Msgs: 1, FirstTime: now.Add(-time.Hour)}, p, true},
		{"as late as the server trims, 350ms past max_age", nats.StreamState{Bytes: 1, Msgs: 1, FirstTime: now.Add(-time.Hour - 350*time.Millisecond)}, p, true},
		{"exactly the slack past max_age", nats.StreamState{Bytes: 1, Msgs: 1, FirstTime: now.Add(-time.Hour - MaxAgeSlack)}, p, true},
		{"past max_age by more than the slack", nats.StreamState{Bytes: 1, Msgs: 1, FirstTime: now.Add(-time.Hour - MaxAgeSlack - time.Nanosecond)}, p, false},
		{"a day past max_age, as an earlier install kept it", nats.StreamState{Bytes: 1, Msgs: 1, FirstTime: now.Add(-25 * time.Hour)}, p, false},
		{"empty stream, old first time", nats.StreamState{Msgs: 0, FirstTime: now.Add(-48 * time.Hour)}, p, true},
		{"no limits", nats.StreamState{Bytes: 1 << 40, Msgs: 1, FirstTime: now.Add(-1000 * time.Hour)}, StreamPolicy{}, true},
	} {
		err := fitsRenderedLimits("TASKS", tc.state, tc.p, now)
		if (err == nil) != tc.ok {
			t.Errorf("%s: err = %v, want ok=%v", tc.name, err, tc.ok)
		}
		if err != nil && !errors.Is(err, ErrOverRenderedLimits) {
			t.Errorf("%s: err = %v, want ErrOverRenderedLimits", tc.name, err)
		}
	}
}

// The way back restores the stream as it was, its own limits included, so a
// snapshot the forward restore refuses for not fitting the render still goes
// back into one server, read back against its own limits.
func TestTheWayBackRestoresAStreamThatDoesNotFitTheRender(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	policy := policyOf(meta.Config)
	policy.MaxBytes = int64(meta.State.Bytes) - 1
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ctx := context.Background()
	if err := RestoreVerified(ctx, nc, meta.Config, meta.State, meta.TakenAt, opener(data), Digest(data), policy); !errors.Is(err, ErrOverRenderedLimits) {
		t.Fatalf("forward: %v, want ErrOverRenderedLimits", err)
	}
	if err := RestoreAsItWas(ctx, nc, meta.Config, meta.State, opener(data), Digest(data), policy); err != nil {
		t.Fatalf("the way back: %v", err)
	}
	js, _ := nc.JetStream()
	info, err := js.StreamInfo("TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if info.Config.MaxBytes != meta.Config.MaxBytes || info.State.Msgs != meta.State.Msgs {
		t.Errorf("way back: max_bytes %d msgs %d, want the snapshot's %d and %d", info.Config.MaxBytes, info.State.Msgs, meta.Config.MaxBytes, meta.State.Msgs)
	}
	// Every field but the limits is still the policy's: a widened subject is
	// refused on the way back too.
	widened := meta.Config
	widened.Subjects = []string{"a2a.>"}
	if err := RestoreAsItWas(ctx, nc, widened, meta.State, opener(data), Digest(data), policy); !errors.Is(err, ErrOutsidePolicy) {
		t.Errorf("way back with a widened subject: %v, want ErrOutsidePolicy", err)
	}
}

// stageTasks writes TASKS's snapshot the way the snapshot pod stages it, and
// the run file the operator writes for it under policy.
func stageTasks(t *testing.T, meta *Metadata, data []byte, policy StreamPolicy) (string, RunFile) {
	t.Helper()
	dir := t.TempDir()
	metaBytes, err := json.Marshal(meta)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "TASKS"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "TASKS", SnapshotMetaFile), metaBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "TASKS", SnapshotDataFile), data, 0o600); err != nil {
		t.Fatal(err)
	}
	return dir, RunFile{
		Digests:  map[string]StagedDigest{"TASKS": {Data: Digest(data), Meta: Digest(metaBytes)}},
		Policies: []StreamPolicy{policy},
	}
}

// The restore pod picks its restore by where it restores to: into three
// servers a snapshot over the rendered cap is refused at once, not retried;
// into one (the way back) it goes back as it was, and a pod run again finds
// it already built rather than restoring onto an existing name.
func TestTheRestorePodPicksItsRestoreByLeg(t *testing.T) {
	// Serial: asserts a 5s upper bound on elapsed wall clock time.
	meta, data := snapshotTasks(t)
	policy := policyOf(meta.Config)
	policy.MaxBytes = int64(meta.State.Bytes) - 1
	dir, run := stageTasks(t, meta, data, policy)
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ctx := context.Background()

	start := time.Now()
	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); !errors.Is(err, ErrOverRenderedLimits) {
		t.Fatalf("into three servers: %v, want ErrOverRenderedLimits", err)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Errorf("the refusal took %v; it was retried", took)
	}
	for i := 1; i <= 2; i++ {
		if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 1); err != nil {
			t.Fatalf("into one server, run %d: %v", i, err)
		}
	}
	js, _ := nc.JetStream()
	info, err := js.StreamInfo("TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if info.Config.MaxBytes != meta.Config.MaxBytes || info.State.Msgs != meta.State.Msgs {
		t.Errorf("way back: max_bytes %d msgs %d, want the snapshot's %d and %d", info.Config.MaxBytes, info.State.Msgs, meta.Config.MaxBytes, meta.State.Msgs)
	}
}

// A name held by something that is not the snapshot's stream (on the live
// run, an earlier attempt's clustered restore whose answer came after the
// client stopped waiting) is freed and the stream restored, not retried into
// the same refusal until the attempts run out; each failed attempt is logged.
func TestARestoreFreesANameHeldByAnUnfinishedRestore(t *testing.T) {
	// Serial: swaps package-level restoreLog, abandonedRestoreWait, and verifyRestored, and asserts a 15s wall-clock bound.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	held := meta.Config
	if _, err := js.AddStream(&held); err != nil { // the name, without the snapshot's messages
		t.Fatal(err)
	}
	var logged bytes.Buffer
	restoreLog = &logged
	defer func() { restoreLog = os.Stderr }()
	checks := recordRestoredChecks(t)

	start := time.Now()
	if _, _, err := restoreAll(context.Background(), nc, []string{"TASKS"}, dir, run, 1); err != nil {
		t.Fatalf("restore onto a held name: %v", err)
	}
	// The failed attempt's restore may still be open on a clustered server:
	// the run checks its streams once that window has passed.
	if len(*checks) != 1 || len((*checks)[0].streams) != 1 || (*checks)[0].streams[0] != "TASKS" || (*checks)[0].until.IsZero() {
		t.Errorf("post-restore checks %+v, want one of TASKS with a window to wait out", *checks)
	}
	if took := time.Since(start); took > 15*time.Second {
		t.Errorf("the restore took %v; the held name was retried rather than freed", took)
	}
	info, err := js.StreamInfo("TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if info.State.Msgs != meta.State.Msgs || info.State.LastSeq != meta.State.LastSeq {
		t.Errorf("restored msgs %d last %d, want the snapshot's %d and %d", info.State.Msgs, info.State.LastSeq, meta.State.Msgs, meta.State.LastSeq)
	}
	if !strings.Contains(logged.String(), "attempt 1") || !strings.Contains(logged.String(), "10130") {
		t.Errorf("the failed attempt was not logged: %q", logged.String())
	}
}

// The forward restore pod run again (deleted mid-Restoring and recreated)
// takes a stream it already restored and raised to three replicas as done,
// rather than deleting and restoring it again.
func TestARestoreRunAgainKeepsAStreamItAlreadyRaised(t *testing.T) {
	// Serial: swaps package-level restoreLog and starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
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
	js, _ := nc.JetStream()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}
	var logged bytes.Buffer
	oldLog := restoreLog
	restoreLog = &logged
	_, settled, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3)
	restoreLog = oldLog
	if err != nil {
		t.Fatalf("first run: %v", err)
	}
	// The forward restore waits for the raised stream to settle, and says how
	// long it took.
	if settled <= 0 || !strings.Contains(logged.String(), "restore-window: TASKS R3 current and 1 durables up") {
		t.Errorf("first run settled %s, logged %q; want the settle wait run and logged", settled, logged.String())
	}
	first, err := streamInfo(ctx, nc, "TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if first.Config.Replicas != 3 {
		t.Fatalf("first run left %d replicas, want 3", first.Config.Replicas)
	}
	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); err != nil {
		t.Fatalf("second run: %v", err)
	}
	second, err := streamInfo(ctx, nc, "TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if !second.Created.Equal(first.Created) {
		t.Errorf("the second run re-created the stream (created %v, then %v)", first.Created, second.Created)
	}
	if second.Config.Replicas != 3 || second.State.Msgs != meta.State.Msgs {
		t.Errorf("after the second run: %d replicas, %d msgs; want 3 and %d", second.Config.Replicas, second.State.Msgs, meta.State.Msgs)
	}
}

// A forward restore whose raised streams don't settle within its budget fails,
// naming the wait: that error is what turns the run back.
func TestARestoreThatDoesNotSettleFails(t *testing.T) {
	// Serial: swaps package-level restoreSettleTimeout and starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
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
	js, _ := nc.JetStream()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}
	old := restoreSettleTimeout
	restoreSettleTimeout = time.Nanosecond
	t.Cleanup(func() { restoreSettleTimeout = old })
	if _, _, err := restoreAll(context.Background(), nc, []string{"TASKS"}, dir, run, 3); err == nil || !strings.Contains(err.Error(), "not at R3 with its consumers") {
		t.Fatalf("restore with no time to settle = %v, want the settle wait's error", err)
	}
}

// The restore's own consumer count holds the raise until the server lists
// every consumer it brought back: with the list lagging the restore (the
// server assigns restored consumers only after the restore answers), the
// raise waits, and the worker is raised and waited for at three replicas.
func TestARestoreWaitsForItsConsumersAssignmentsBeforeTheRaise(t *testing.T) {
	// Serial: swaps package-level listAssigned and restoreLog, and starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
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
	js, _ := nc.JetStream()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}
	const lagging = 8
	reads := 0
	defer func(l func(context.Context, *nats.Conn, string) ([]string, error)) { listAssigned = l }(listAssigned)
	real := listAssigned
	raisedEarly, checked := false, 0
	listAssigned = func(ctx context.Context, nc *nats.Conn, stream string) ([]string, error) {
		reads++
		if reads <= lagging {
			// The order the product depends on (#6643): while the restored
			// consumer isn't assigned yet, the stream is still at one
			// replica. A raise sent before the assignment can bring the
			// consumer up on the new replicas without its restored state.
			if si, err := streamInfo(ctx, nc, stream); err == nil {
				checked++
				if si.Config.Replicas != 1 {
					raisedEarly = true
				}
			}
			return nil, nil // not assigned yet
		}
		return real(ctx, nc, stream)
	}
	var logged bytes.Buffer
	oldLog := restoreLog
	restoreLog = &logged
	_, _, err = restoreAll(context.Background(), nc, []string{"TASKS"}, dir, run, 3)
	restoreLog = oldLog
	if err != nil {
		t.Fatalf("restore: %v", err)
	}
	if reads <= lagging {
		t.Errorf("the consumer list was read %d times, want the raise held past the %d lagging reads", reads, lagging)
	}
	if raisedEarly {
		t.Error("the stream was raised before its restored consumer was assigned")
	}
	if checked == 0 {
		t.Error("no stream read succeeded during the lagging reads, so the raise's order went unchecked")
	}
	if !strings.Contains(logged.String(), "restore-window: TASKS R3 current and 1 durables up") {
		t.Errorf("logged %q, want the worker waited for", logged.String())
	}
	if ci, err := js.ConsumerInfo("TASKS", "worker"); err != nil || ci.Cluster == nil || len(ci.Cluster.Replicas) != 2 {
		t.Errorf("worker after the restore: %+v, %v; want it at three replicas", ci, err)
	}
}

// Consumers the server never assigns fail the restore at the assignment
// bound, before the raise, and the run turns back like any failed restore.
func TestARestoreWhoseConsumersAreNeverAssignedFails(t *testing.T) {
	// Serial: swaps package-level restoreAssignTimeout and listAssigned, asserts a 30s wall-clock bound, and starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	meta, data := snapshotTasks(t)
	dir, run := stageTasks(t, meta, data, policyOf(meta.Config))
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
	js, _ := nc.JetStream()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}
	defer func(d time.Duration) { restoreAssignTimeout = d }(restoreAssignTimeout)
	restoreAssignTimeout = 2 * time.Second
	defer func(l func(context.Context, *nats.Conn, string) ([]string, error)) { listAssigned = l }(listAssigned)
	listAssigned = func(context.Context, *nats.Conn, string) ([]string, error) { return nil, nil }
	start := time.Now()
	_, settled, err := restoreAll(context.Background(), nc, []string{"TASKS"}, dir, run, 3)
	if took := time.Since(start); took > 30*time.Second {
		t.Errorf("the restore took %s to give up, want it at the assignment bound (2s here)", took.Round(time.Second))
	}
	if err == nil || !strings.Contains(err.Error(), "restored consumers not assigned: 0 of 1") || settled != 0 {
		t.Fatalf("restore with its consumer never assigned = %v (settled %s), want the assignment bound's error", err, settled)
	}
	if info, err := streamInfo(context.Background(), nc, "TASKS"); err != nil || info.Config.Replicas != 1 {
		t.Errorf("TASKS after the failed restore: %+v, %v; want it left at one replica, never raised", info, err)
	}
}

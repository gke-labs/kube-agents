package dispatch

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A dispatcher stopped and replaced while a task runs: the new one re-adopts
// it from the lease record, though the record went stale while nobody read
// the renewals, because a renewal arrives inside the restart grace. The task
// finishes normally and was offered once.
func TestARestartReadoptsALiveTask(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, 12*time.Second)
	ti := oneProfile("tse", 2, "tse-0")
	_, stop1 := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the offer", func() bool { return w.offerCount() == 1 })
	time.Sleep(1500 * time.Millisecond)
	stop1()
	time.Sleep(4 * time.Second) // longer than a lease: the record is stale
	for _, rec := range b.leases() {
		if !rec.Expired(time.Now(), 0) {
			t.Fatalf("the record is still live after the outage (%v); the test proves nothing", rec.ExpiresAt)
		}
	}
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	ts := b.waitTerminal("task-1", 20*time.Second)
	if ts.state != lib.StateCompleted || ts.from != "tse-0" {
		t.Errorf("terminal %+v, want the worker's completed", ts)
	}
	time.Sleep(time.Second)
	if n := len(b.terminalsOf("task-1")); n != 1 {
		t.Errorf("%d terminals: %+v", n, b.terminalsOf("task-1"))
	}
	if n := w.offerCount(); n != 1 {
		t.Errorf("offered %d times across the restart, want 1", n)
	}
}

// A dispatcher that dies without giving its holds back: the submission
// returns only after the durable's AckWait, later than the restart grace.
// Meanwhile the new dispatcher keeps the record fresh from the renewals it
// hears (under that pod's own key), so the late re-adoption finds the lease
// live.
func TestACrashReadoptsALiveTaskAfterAckWait(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 6*time.Second, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, 16*time.Second)
	ti := oneProfile("tse", 2, "tse-0")
	c1 := b.connect("dispatcher-1")
	_, stop1 := b.runDispatcherOn(c1, testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the offer", func() bool { return w.offerCount() == 1 })
	time.Sleep(1500 * time.Millisecond)
	c1.Close() // no Nak reaches the server
	stop1()
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	ts := b.waitTerminal("task-1", 30*time.Second)
	if ts.state != lib.StateCompleted || ts.from != "tse-0" {
		t.Errorf("terminal %+v, want the worker's completed", ts)
	}
	if n := w.offerCount(); n != 1 {
		t.Errorf("offered %d times across the crash, want 1", n)
	}
}

// A started task whose worker died while the dispatcher was down: the new
// dispatcher fails it lease-expired, but only after the restart grace has
// passed with no renewal, and never offers it again.
func TestARestartFailsADeadTaskAfterTheGrace(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	ti := oneProfile("tse", 2, "tse-0")
	_, stop1 := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the offer", func() bool { return w.offerCount() == 1 })
	time.Sleep(1500 * time.Millisecond)
	stop1()
	w.kill()
	time.Sleep(4 * time.Second)
	ti.update(func(c *lib.DispatchConfig) { c.RestartGraceSeconds = 3 })
	grace := 3 * time.Second
	started := time.Now()
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	ts := b.waitTerminal("task-1", 15*time.Second)
	if ts.state != lib.StateFailed || !hasReason(ts, ReasonLeaseExpired) {
		t.Errorf("terminal %+v, want failed lease-expired", ts)
	}
	if waited := time.Since(started); waited < grace {
		t.Errorf("failed %v after the restart, inside the %v grace", waited, grace)
	}
	time.Sleep(2 * time.Second)
	if n := w.offerCount(); n != 1 {
		t.Errorf("offered %d times, want 1", n)
	}
	if l := b.leases(); len(l) != 0 {
		t.Errorf("leases left: %v", l)
	}
}

// A task that never started (no worker was free) is dispatched normally by
// the next dispatcher.
func TestARestartDispatchesAnUnstartedTask(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	ti := oneProfile("tse", 2)
	_, stop1 := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	time.Sleep(1500 * time.Millisecond)
	stop1()
	if l := b.leases(); len(l) != 0 {
		t.Fatalf("an unstarted task has a lease: %v", l)
	}
	w := b.worker("tse", "read", "tse-0", answerAccept, 500*time.Millisecond)
	ti.pool.Set("tse", "read", "tse-0")
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	if ts := b.waitTerminal("task-1", 15*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v, want completed", ts)
	}
	if w.offerCount() != 1 {
		t.Errorf("offered %d times", w.offerCount())
	}
}

// A task that finishes while its submission is between holders (the old
// dispatcher crashed, the redelivery hasn't come): the new dispatcher hears
// the final renewal under that pod's key and settles the task when the
// submission arrives, with no failure terminal after the worker's.
func TestAFinishBetweenHoldersIsSettledNotFailed(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 6*time.Second, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, 3*time.Second)
	ti := oneProfile("tse", 2, "tse-0")
	c1 := b.connect("dispatcher-1")
	_, stop1 := b.runDispatcherOn(c1, testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	// Closed after the lease record lands but before the confirm goes out,
	// the worker never starts and the task fails lease-expired: a lost
	// confirm, not a finish between holders.
	waitFor(t, 10*time.Second, "the task to start", func() bool { return w.startedCount() == 1 })
	c1.Close()
	stop1()
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	waitFor(t, 20*time.Second, "the submission settled", func() bool {
		ack, num := b.pending(lib.ProfileDurableName("tse", "read", lib.SubmitKindTop))
		return w.completed.Load() == 1 && ack == 0 && num == 0 && len(b.leases()) == 0
	})
	time.Sleep(time.Second)
	if ts := b.terminalsOf("task-1"); len(ts) != 1 || ts[0].state != lib.StateCompleted {
		t.Errorf("terminals %+v, want only the worker's completed", ts)
	}
}

// A lease record nobody can read still says the task started, so it is
// re-adopted, not offered. It names no deadline, so the limit counts from
// the entry's write (decodeLease), and the restart grace covers it
// like any other: a worker still renewing keeps it, and its final renewal
// settles it with no failure terminal.
func TestAnUnreadableRecordIsReadoptedWithTheRestartGrace(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	kv, err := b.js.KeyValue(b.ctx, lib.ProfileLeaseBucket)
	if err != nil {
		t.Fatal(err)
	}
	key := lib.ProfileLeaseKey("tse", "read", "tse-0", "task-1")
	if _, err := kv.Put(b.ctx, key, []byte("{not a lease record")); err != nil {
		t.Fatal(err)
	}
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	renewing := make(chan struct{})
	renewed := make(chan struct{})
	go func() {
		defer close(renewed)
		tick := time.NewTicker(500 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-renewing:
				return
			case <-tick.C:
				w.publish(lib.DispatchLeaseSubject("tse", "read", "tse-0"), lib.LeaseRenewal{TaskID: "task-1"})
			}
		}
	}()
	b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})
	time.Sleep(4 * time.Second) // past the 2s grace and the 3s lease
	close(renewing)
	<-renewed
	if ts := b.terminalsOf("task-1"); len(ts) != 0 {
		t.Fatalf("a re-adopted task its worker still renews was ended: %+v", ts)
	}
	w.publish(lib.DispatchLeaseSubject("tse", "read", "tse-0"), lib.LeaseRenewal{TaskID: "task-1", Final: true})
	waitFor(t, 5*time.Second, "the task settled", func() bool { return b.tombstones()[key].Finished() })
	if ts := b.terminalsOf("task-1"); len(ts) != 0 {
		t.Errorf("a settled task got a terminal from the dispatcher: %+v", ts)
	}
	if n := w.offerCount(); n != 0 {
		t.Errorf("a task its record says started was offered %d times", n)
	}
}

// A final renewal for a task not held here is looked up off onRenewal's
// lock, and the task's submission can come back and be re-adopted in
// between. The final then belongs to that hold: delivered to it, not left
// in released for an adoption that has already happened (the hold would
// wait out the grace and the lease and fail a task that completed).
func TestAFinalRacingAReadoptionReachesTheHold(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	d, err := New(testConfig(), b.connect("dispatcher"), ti.src, ti.pool, &fakeVerifier{}, quietLog())
	if err != nil {
		t.Fatal(err)
	}
	key := lib.ProfileLeaseKey("tse", "read", "tse-0", "task-1")
	now := time.Now()
	rec, _ := json.Marshal(lib.LeaseRecord{TaskID: "task-1", Pod: "tse-0", Kind: lib.SubmitKindTop,
		ConfirmedAt: now, RenewedAt: now, ExpiresAt: now.Add(time.Hour)})
	if _, err := b.js.Publish(b.ctx, "$KV."+lib.ProfileLeaseBucket+"."+key, rec); err != nil {
		t.Fatal(err)
	}
	// onRenewal found no hold; adopt registers one before the lookup ends.
	h := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-1", pod: "tse-0", confirmed: true,
		renewals: make(chan renewal, renewalBuffer), done: make(chan struct{})}
	d.mu.Lock()
	d.active[h.key()] = h
	d.mu.Unlock()
	d.renewOrphan("tse", "read", "tse-0", key, lib.LeaseRenewal{TaskID: "task-1", Final: true, State: lib.StateFailed}, true)
	select {
	case r := <-h.renewals:
		if !r.final || r.pod != "tse-0" {
			t.Errorf("the hold got %+v, want tse-0's final", r)
		}
		if r.state != lib.StateFailed {
			t.Errorf("the hold got state %q, want the worker's failed", r.state)
		}
	case <-time.After(2 * time.Second):
		t.Errorf("the final never reached the hold that re-adopted the task (released: %v)", d.released)
	}
}

// A final renewal heard while no hold had its task keeps the state it named,
// and the re-adoption that settles the task counts that state, not
// unstated: a dispatcher restart does not cost the worker's word.
func TestAFinalHeardBeforeReadoptionKeepsItsState(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	d, err := New(testConfig(), b.connect("dispatcher"), ti.src, ti.pool, &fakeVerifier{}, quietLog())
	if err != nil {
		t.Fatal(err)
	}
	key := lib.ProfileLeaseKey("tse", "read", "tse-0", "task-1")
	now := time.Now()
	rec := lib.LeaseRecord{TaskID: "task-1", Pod: "tse-0", Kind: lib.SubmitKindTop,
		ConfirmedAt: now.Add(-time.Minute), RenewedAt: now, ExpiresAt: now.Add(time.Hour)}
	raw, _ := json.Marshal(rec)
	if _, err := b.js.Publish(b.ctx, "$KV."+lib.ProfileLeaseBucket+"."+key, raw); err != nil {
		t.Fatal(err)
	}
	// No hold: the final is remembered with its state.
	d.renewOrphan("tse", "read", "tse-0", key, lib.LeaseRenewal{TaskID: "task-1", Final: true, State: lib.StateFailed}, true)
	d.mu.Lock()
	got := d.released[key]
	d.mu.Unlock()
	if got.at.IsZero() || got.state != lib.StateFailed {
		t.Fatalf("released[%s] = %+v, want the final with state failed", key, got)
	}
	snap := ti.src.Config()
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	d.adopt(context.Background(), quietLog(), &stubDelivery{}, snap, snap.Profiles[0], hk, rec, key)
	if n := workerStatesOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, "failed"); n != 1 {
		t.Errorf("worker_state failed = %v, want 1", n)
	}
	if n := workerStatesOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, workerStateUnstated); n != 0 {
		t.Errorf("worker_state unstated = %v, want 0: the state was heard", n)
	}
}

package dispatch

import (
	"fmt"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A breaker opens at its threshold of expiries in a row and holds until its
// cooldown ends, then is half open: the next expiry opens it at once, and a
// finished task closes it. Each (profile, tier) has its own.
// never and is are wait's gates as constants.
func never() bool { return false }

func is(v bool) func() bool { return func() bool { return v } }

func TestABreakerOpensHoldsAndCloses(t *testing.T) {
	t.Parallel()
	b := newBreakers()
	cfg := lib.DispatchConfig{BreakerThreshold: 2, BreakerCooldownSeconds: 60}
	t0 := time.Unix(1_000_000, 0)
	held := func(at time.Time) bool { w, _ := b.wait("tse", "read", at, never, never); return w }

	b.expired(cfg, "tse", "read", t0)
	if held(t0) {
		t.Fatal("held after one expiry of two")
	}
	b.expired(cfg, "tse", "read", t0)
	if w, open := b.wait("tse", "read", t0.Add(time.Second), never, never); !w || !open {
		t.Fatalf("after two expiries: wait %v, open %v; want both", w, open)
	}
	if w, _ := b.wait("tse", "unattended", t0.Add(time.Second), never, never); w {
		t.Error("another tier's breaker opened too")
	}
	// Open, the half-open gates aren't evaluated: each takes the dispatcher's
	// lock and walks its holdings, on every held submission's retry.
	called := func() bool { t.Error("a half-open gate was evaluated while the breaker is open"); return false }
	b.wait("tse", "read", t0.Add(time.Second), called, called)
	if open, halfOpen := b.open(t0.Add(time.Second)); len(open) != 1 || open[0] != "tse/read" || len(halfOpen) != 0 {
		t.Errorf("open = %v, half open = %v", open, halfOpen)
	}

	half := t0.Add(61 * time.Second)
	if open, halfOpen := b.open(half); len(open) != 0 || len(halfOpen) != 1 || halfOpen[0] != "tse/read" {
		t.Errorf("past the cooldown: open = %v, half open = %v; want it half open", open, halfOpen)
	}
	if held(half) {
		t.Fatal("still holding after the cooldown with nothing in flight")
	}
	b.expired(cfg, "tse", "read", half)
	if !held(half.Add(time.Second)) {
		t.Fatal("a half-open breaker didn't open again on an expiry")
	}

	// A task admitted before this opening ends: the breaker stays open.
	b.finished("tse", "read", 0)
	if !held(half.Add(time.Second)) {
		t.Fatal("a task from before the opening closed the breaker")
	}
	// This opening's probe ends: closed.
	b.finished("tse", "read", b.epoch("tse", "read"))
	later := half.Add(2 * time.Second)
	if held(later) {
		t.Fatal("held after a finished task")
	}
	b.expired(cfg, "tse", "read", later)
	if held(later) {
		t.Error("one expiry after closing opened it")
	}
}

// Half open, the breaker tries one task at a time, the oldest held: with a
// task in flight, or an older submission waiting, a submission waits; with
// neither, it is admitted. None of these is "open".
func TestAHalfOpenBreakerTriesTheOldestOneAtATime(t *testing.T) {
	t.Parallel()
	b := newBreakers()
	cfg := lib.DispatchConfig{BreakerThreshold: 1, BreakerCooldownSeconds: 60}
	t0 := time.Unix(1_000_000, 0)
	b.expired(cfg, "tse", "read", t0)
	half := t0.Add(61 * time.Second)
	for _, c := range []struct {
		busy, older, want bool
	}{{true, false, true}, {false, true, true}, {false, false, false}} {
		if w, open := b.wait("tse", "read", half, is(c.busy), is(c.older)); w != c.want || open {
			t.Errorf("busy %v older %v: wait %v open %v; want wait %v, not open", c.busy, c.older, w, open, c.want)
		}
	}
}

// A task already running when the breaker opened is not its probe: once
// half open, a new submission is tried though that task still runs (a
// parent waiting on its child, or a healthy long task).
func TestAHalfOpenBreakerIsNotHeldByATaskRunningBeforeItOpened(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1", "tse-2")
	b.ensure("tse", 3, 0, "read")
	long := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	dead := b.worker("tse", "read", "tse-1", answerAccept, time.Hour)
	dead.noRenew = true
	b.worker("tse", "read", "tse-2", answerAccept, 300*time.Millisecond)
	ti := oneProfile("tse", 3, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.BreakerThreshold, c.BreakerCooldownSeconds = 1, 2 })
	b.runDispatcher(testConfig(), ti, &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-long")
	waitFor(t, 10*time.Second, "task-long running", func() bool { return long.startedTask("task-long") })
	ti.pool.Set("tse", "read", "tse-1")
	b.submit("tse", "read", lib.SubmitKindTop, "task-dead")
	if ts := b.waitTerminal("task-dead", 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
		t.Fatalf("task-dead terminal %+v, want lease-expired", ts)
	}
	ti.pool.Set("tse", "read", "tse-2")
	b.submit("tse", "read", lib.SubmitKindTop, "task-2")
	if ts := b.waitTerminal("task-2", 15*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("task-2 terminal %+v, want completed while task-long runs", ts)
	}
	if ts := b.terminalsOf("task-long"); len(ts) != 0 {
		t.Errorf("task-long ended %+v; the test needs it running throughout", ts)
	}
}

// Half open, only a submission the breaker itself holds is "older": one
// waiting over a cap (here a top task the profile's concurrency holds)
// doesn't hold a child that would fit.
func TestAnOlderSubmissionWaitingOverACapDoesNotHoldAHalfOpenBreaker(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	d.breakers = newBreakers()
	t0 := time.Now()
	d.breakers.expired(lib.DispatchConfig{BreakerThreshold: 1, BreakerCooldownSeconds: 1}, "tse", "read", t0.Add(-2*time.Second))
	top := holdKey{"tse", "read", lib.SubmitKindTop, "task-top"}
	child := holdKey{"tse", "read", lib.SubmitKindChild, "task-child"}
	d.waiting[top] = waiting{queued: t0, lastSeen: t0, why: "profile concurrency"}
	if d.olderWaiting(child, t0.Add(time.Second)) {
		t.Error("a child is held behind a top task waiting over a cap")
	}
	d.waiting[top] = waiting{queued: t0, lastSeen: t0, why: waitBreaker}
	if !d.olderWaiting(child, t0.Add(time.Second)) {
		t.Error("a child is not held behind an older submission the breaker holds")
	}
	// A submission's own entry never holds it, even one noted earlier than
	// this retry's queued time (a delivery with no received time is queued
	// at each retry's now).
	delete(d.waiting, top)
	d.waiting[child] = waiting{queued: t0, lastSeen: t0, why: waitBreaker}
	if d.olderWaiting(child, t0.Add(time.Second)) {
		t.Error("a submission is held behind its own waiting entry")
	}
}

// A probe belongs to the opening it was reserved under: once its breaker
// closes and opens again, the old probe still running holds nothing.
func TestAProbeOfAnEarlierOpeningDoesNotHoldTheBreaker(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	d.breakers = newBreakers()
	cfg := lib.DispatchConfig{BreakerThreshold: 1, BreakerCooldownSeconds: 60}
	t0 := time.Now()
	d.breakers.expired(cfg, "tse", "read", t0)
	half := t0.Add(61 * time.Second)
	probe := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-probe", probe: d.breakers.probeEpoch("tse", "read", half)}
	d.active[probe.key()] = probe
	if !d.probing("tse", "read") {
		t.Fatal("precondition: the probe isn't counted while its breaker is half open")
	}
	d.breakers.finished("tse", "read", probe.probe)
	d.breakers.expired(cfg, "tse", "read", half)
	if d.probing("tse", "read") {
		t.Error("a probe of the earlier opening holds the breaker opened again")
	}
}

// Health tells a breaker's hold from a cap stall, and lists a half-open
// breaker, which holds submissions too.
func TestHealthReportsABreakerHold(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	d.breakers = newBreakers()
	t0 := d.now()
	d.breakers.expired(lib.DispatchConfig{BreakerThreshold: 1, BreakerCooldownSeconds: 1}, "tse", "read", t0.Add(-2*time.Second))
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)
	d.waiting[holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}] = waiting{durable: durable, queued: t0, lastSeen: t0, why: waitBreaker}
	h := d.Health()
	if h.Breaker[durable] != 1 || h.Waiting[durable] != 1 {
		t.Errorf("breaker %v waiting %v, want the one wait counted as the breaker's", h.Breaker, h.Waiting)
	}
	if len(h.HalfOpenBreakers) != 1 || h.HalfOpenBreakers[0] != "tse/read" || len(h.OpenBreakers) != 0 {
		t.Errorf("open %v, half open %v; want tse/read half open", h.OpenBreakers, h.HalfOpenBreakers)
	}
}

// A stop is neutral to the breaker: a half-open breaker's probe stopped by
// its requester neither closes the breaker nor opens it again, so whoever
// keeps killing workers can't reset the breaker by stopping a task. The
// next submission is then tried as the next probe, so the tier isn't stuck.
func TestAStoppedProbeLeavesTheBreakerAsItWas(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1", "tse-2")
	withStopStream(t, b)
	b.ensure("tse", 2, 0, "read")
	dead := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	dead.noRenew = true
	probe := b.worker("tse", "read", "tse-1", answerAccept, time.Hour)
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) {
		c.BreakerThreshold, c.BreakerCooldownSeconds, c.StopGraceSeconds = 1, 1, 1
	})
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-dead")
	if ts := b.waitTerminal("task-dead", 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
		t.Fatalf("task-dead terminal %+v, want lease-expired", ts)
	}
	ti.pool.Set("tse", "read", "tse-1")
	b.submit("tse", "read", lib.SubmitKindTop, "task-probe")
	waitFor(t, 15*time.Second, "the probe running", func() bool { return probe.startedTask("task-probe") })
	b.stop("tse", "task-probe")
	if ts := b.waitTerminal("task-probe", 10*time.Second); ts.state != lib.StateCanceled {
		t.Fatalf("task-probe terminal %+v, want canceled", ts)
	}
	if d.breakers.epoch("tse", "read") == 0 {
		t.Error("stopping the probe closed the breaker")
	}
	b.worker("tse", "read", "tse-2", answerAccept, 300*time.Millisecond)
	ti.pool.Set("tse", "read", "tse-2")
	b.submit("tse", "read", lib.SubmitKindTop, "task-next")
	if ts := b.waitTerminal("task-next", 15*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("task-next terminal %+v, want it tried as the next probe and completed", ts)
	}
}

// With no breaker on a (profile, tier), nothing is held there, so no
// waiting entry is "older" (and the scan isn't paid on every admission).
func TestNoBreakerMeansNothingIsOlder(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	d.breakers = newBreakers()
	t0 := time.Now()
	d.waiting[holdKey{"tse", "read", lib.SubmitKindTop, "task-old"}] = waiting{queued: t0, lastSeen: t0, why: waitBreaker}
	if d.olderWaiting(holdKey{"tse", "read", lib.SubmitKindTop, "task-new"}, t0.Add(time.Second)) {
		t.Error("an older submission counted with no breaker on the tier")
	}
}

// Half open, a child of the probe is part of the probe's attempt and is
// admitted; a child of any other task (here one serving another user
// interaction) is held as a top task is.
func TestAHalfOpenProbesChildRunsAndAStrangersChildWaits(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1", "tse-2")
	b.ensure("tse", 3, 0, "read")
	dead := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	dead.noRenew = true
	parent := b.worker("tse", "read", "tse-1", answerAccept, time.Hour)
	b.worker("tse", "read", "tse-2", answerAccept, 300*time.Millisecond)
	ti := oneProfile("tse", 3, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.BreakerThreshold, c.BreakerCooldownSeconds = 1, 1 })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-dead")
	if ts := b.waitTerminal("task-dead", 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
		t.Fatalf("task-dead terminal %+v, want lease-expired", ts)
	}
	ti.pool.Set("tse", "read", "tse-1")
	b.submitCorr("tse", "read", lib.SubmitKindTop, "task-parent", "corr-P")
	waitFor(t, 15*time.Second, "the probe running", func() bool { return parent.startedTask("task-parent") })
	ti.pool.Set("tse", "read", "tse-1", "tse-2")
	// First a child serving another interaction: held while the probe runs.
	b.submitCorr("tse", "read", lib.SubmitKindChild, "task-stranger", "corr-X")
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindChild)
	waitFor(t, 10*time.Second, "the stranger's child held", func() bool { return d.Health().Breaker[durable] == 1 })
	time.Sleep(time.Second)
	if ts := b.terminalsOf("task-stranger"); len(ts) != 0 {
		t.Fatalf("another task's child ended %+v while the probe runs; want it held", ts)
	}
	// Held behind the breaker, it is told once that its workers aren't
	// starting (#4362).
	if ns := b.holdNoticesOf("task-stranger"); len(ns) != 1 || ns[0].text != fmt.Sprintf(holdNoticeNotStarting, "tse") {
		t.Errorf("the child held by the breaker got hold notices %+v, want one saying its workers aren't starting", ns)
	}
	// Then the probe's own child: admitted at once, though the stranger is
	// older and still held.
	b.submitCorr("tse", "read", lib.SubmitKindChild, "task-child", "corr-P")
	if ts := b.waitTerminal("task-child", 15*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("the probe's child: terminal %+v, want completed while the probe runs", ts)
	}
	// The child isn't the probe: its end leaves the breaker half open, and
	// the stranger's child still held.
	waitFor(t, 5*time.Second, "task-child settled", func() bool {
		_, ok := b.tombstones()[lib.ProfileLeaseKey("tse", "read", "tse-2", "task-child")]
		return ok
	})
	time.Sleep(time.Second)
	if d.breakers.epoch("tse", "read") == 0 {
		t.Error("the probe's child closed the breaker while the probe still runs")
	}
	if ts := b.terminalsOf("task-stranger"); len(ts) != 0 {
		t.Errorf("the stranger's child ended %+v after the probe's child; want it still held", ts)
	}
}

// The stop grace is never shorter than a renewal and two ticks, so a worker
// silent since before the stop is past the silence threshold (a renewal and
// a tick) when the grace ends, whatever renewSeconds is.
func TestTheStopGraceCoversARenewal(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		renew, grace int
		want         time.Duration
	}{
		{20, 0, 30 * time.Second},  // the defaults: 30s already covers 20+5+5
		{60, 0, 90 * time.Second},  // a long renewal lifts the default
		{20, 10, 30 * time.Second}, // and a short configured grace
		{1, 0, 30 * time.Second},
	} {
		if got := stopGrace(lib.DispatchConfig{RenewSeconds: c.renew, StopGraceSeconds: c.grace}); got != c.want {
			t.Errorf("renew %ds, grace %ds: stopGrace %s, want %s", c.renew, c.grace, got, c.want)
		}
	}
}

// A stopped task never closes the breaker: the executor ending it within
// the grace (a final renewal) leaves a half-open breaker as it was. Its
// worker dying after the stop still counts as an expiry and re-opens it, so
// stopping each poisoned task can't hide the workers it kills.
func TestAStoppedTaskEndingOnItsOwnLeavesTheBreakerAsItWas(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		end          func(w *fakeWorker)
		grace, lease int
		counted      bool
	}{
		"ends itself": {func(w *fakeWorker) { w.finish("task-probe", lib.StateCanceled) }, 3600, 0, false},
		// The lease runs out before the grace does.
		"worker dies": {func(w *fakeWorker) { w.kill() }, 3600, 0, true},
		// The defaults' order: the grace (30s) ends before the lease (90s)
		// would, so the silence is counted when the grace ends.
		"worker dies, grace before the lease": {func(w *fakeWorker) { w.kill() }, 3, 9, true},
	} {
		end := c.end
		t.Run(name, func(t *testing.T) {
			b := newBus(t, "tse-0", "tse-1")
			withStopStream(t, b)
			b.ensure("tse", 2, 0, "read")
			dead := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
			dead.noRenew = true
			probe := b.worker("tse", "read", "tse-1", answerAccept, time.Hour)
			ti := oneProfile("tse", 2, "tse-0")
			ti.update(func(cfg *lib.DispatchConfig) {
				cfg.BreakerThreshold, cfg.BreakerCooldownSeconds, cfg.StopGraceSeconds = 1, 1, c.grace
				if c.lease > 0 {
					cfg.LeaseSeconds = c.lease
				}
			})
			d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})

			b.submit("tse", "read", lib.SubmitKindTop, "task-dead")
			if ts := b.waitTerminal("task-dead", 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
				t.Fatalf("task-dead terminal %+v, want lease-expired", ts)
			}
			ti.pool.Set("tse", "read", "tse-1")
			b.submit("tse", "read", lib.SubmitKindTop, "task-probe")
			var h *holding
			var epoch int
			waitFor(t, 15*time.Second, "the probe running", func() bool {
				if !probe.startedTask("task-probe") {
					return false
				}
				epoch = d.breakers.epoch("tse", "read")
				d.mu.Lock()
				defer d.mu.Unlock()
				h = d.active[holdKey{"tse", "read", lib.SubmitKindTop, "task-probe"}]
				return h != nil && epoch > 0 && h.probe == epoch && h.stopc != nil
			})
			b.stop("tse", "task-probe")
			waitFor(t, 5*time.Second, "the stop heard", func() bool {
				d.mu.Lock()
				defer d.mu.Unlock()
				return h.stopRequested && len(h.stopc) == 0
			})
			end(probe)
			waitFor(t, 20*time.Second, "task-probe settled", func() bool {
				_, ok := b.tombstones()[lib.ProfileLeaseKey("tse", "read", "tse-1", "task-probe")]
				return ok
			})
			got := d.breakers.epoch("tse", "read")
			switch {
			case !c.counted && got != epoch:
				t.Errorf("breaker epoch %d after the stopped probe ended itself, want %d (not closed)", got, epoch)
			case c.counted && (got == epoch || got == 0):
				t.Errorf("breaker epoch %d after the stopped probe's worker died, want a new opening past %d", got, epoch)
			}
		})
	}
}

// A config that leaves the knobs at 0 takes the defaults.
func TestBreakerDefaults(t *testing.T) {
	t.Parallel()
	if breakerThreshold(lib.DispatchConfig{}) != defaultBreakerThreshold || breakerCooldown(lib.DispatchConfig{}) != defaultBreakerCooldown {
		t.Error("zero knobs did not take the defaults")
	}
}

// End to end: two tasks whose workers stop renewing open the breaker at a
// threshold of 2. A third submission is held queued, not refused: no
// terminal, shown waiting, and the breaker in health.
func TestLeaseExpiriesOpenTheBreaker(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1")
	b.ensure("tse", 2, 0, "read")
	for _, pod := range []string{"tse-0", "tse-1"} {
		w := b.worker("tse", "read", pod, answerAccept, time.Hour)
		w.noRenew = true
	}
	ti := oneProfile("tse", 2, "tse-0", "tse-1")
	ti.update(func(c *lib.DispatchConfig) { c.BreakerThreshold, c.BreakerCooldownSeconds = 2, 600 })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	b.submit("tse", "read", lib.SubmitKindTop, "task-2")
	for _, id := range []string{"task-1", "task-2"} {
		if ts := b.waitTerminal(id, 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
			t.Fatalf("%s terminal %+v, want lease-expired", id, ts)
		}
	}
	b.submit("tse", "read", lib.SubmitKindTop, "task-3")
	waitFor(t, 10*time.Second, "task-3 shown waiting", func() bool {
		return d.Health().Waiting[lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)] == 1
	})
	time.Sleep(2 * time.Second) // several retries
	if ts := b.terminalsOf("task-3"); len(ts) != 0 {
		t.Errorf("task-3 terminals %+v while the breaker is open; want it held", ts)
	}
	if got := d.Health().OpenBreakers; len(got) != 1 || got[0] != "tse/read" {
		t.Errorf("health open breakers = %v", got)
	}
}

// A task that runs to its end clears its (profile, tier)'s run of expiries.
func TestAFinishedTaskClearsTheBreaker(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 1, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, 300*time.Millisecond)
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 1, "tse-0"), &fakeVerifier{})
	d.breakers.expired(lib.DispatchConfig{}, "tse", "read", time.Now())

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 15*time.Second, "the expiry count cleared by the finished task", func() bool {
		d.breakers.mu.Lock()
		defer d.breakers.mu.Unlock()
		return len(d.breakers.m) == 0
	})
}

// End to end: tasks submitted while the breaker is open wait; after the
// cooldown the oldest held one is tried alone, the next waits queued (never
// refused) and runs once the first has finished. The task whose expiry
// opened the breaker, submitted again under its id, is never run again.
func TestAHalfOpenBreakerTriesTheOldestHeldTask(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1", "tse-2")
	b.ensure("tse", 2, 0, "read")
	dead := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	dead.noRenew = true
	w1 := b.worker("tse", "read", "tse-1", answerAccept, 3*time.Second)
	w2 := b.worker("tse", "read", "tse-2", answerAccept, 3*time.Second)
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.BreakerThreshold, c.BreakerCooldownSeconds = 1, 4 })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	if ts := b.waitTerminal("task-1", 20*time.Second); !hasReason(ts, ReasonLeaseExpired) {
		t.Fatalf("task-1 terminal %+v, want lease-expired", ts)
	}
	ti.pool.Set("tse", "read", "tse-1", "tse-2")
	b.submit("tse", "read", lib.SubmitKindTop, "task-2")
	time.Sleep(500 * time.Millisecond)
	b.submit("tse", "read", lib.SubmitKindTop, "task-3")
	b.submit("tse", "read", lib.SubmitKindTop, "task-1") // the poison input, again

	waitFor(t, 15*time.Second, "the probe task started", func() bool { return w1.startedCount()+w2.startedCount() == 1 })
	started := func(w *fakeWorker, id string) bool { return w.startedTask(id) }
	if !started(w1, "task-2") && !started(w2, "task-2") {
		t.Errorf("the probe was not the oldest held task, task-2")
	}
	time.Sleep(time.Second)
	if n := w1.startedCount() + w2.startedCount(); n != 1 {
		t.Fatalf("%d tasks started while half open; want one at a time", n)
	}
	if n := d.Health().Waiting[lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)]; n != 1 {
		t.Errorf("%d submissions shown waiting while the probe runs; want task-3", n)
	}
	waitFor(t, 20*time.Second, "both tasks finished", func() bool {
		return len(b.terminalsOf("task-2")) > 0 && len(b.terminalsOf("task-3")) > 0
	})
	for _, id := range []string{"task-2", "task-3"} {
		if ts := b.terminalsOf(id)[0]; ts.state == lib.StateRejected || ts.state == lib.StateFailed {
			t.Errorf("%s ended %+v; want it run", id, ts)
		}
	}
	if started(w1, "task-1") || started(w2, "task-1") {
		t.Error("the task whose expiry opened the breaker ran again")
	}
}

// startedTask reports whether the worker started taskID.
func (w *fakeWorker) startedTask(taskID string) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	for _, id := range w.started {
		if id == taskID {
			return true
		}
	}
	return false
}

// A submission an open breaker holds still ends at its profile's queue
// timeout, rejected queue-timeout, rather than waiting for ever.
func TestAHeldSubmissionEndsAtItsQueueTimeout(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 1, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	ti := oneProfile("tse", 1, "tse-0")
	ti.update(func(c *lib.DispatchConfig) {
		c.BreakerThreshold, c.BreakerCooldownSeconds = 1, 600
		c.Profiles[0].QueueTimeoutSeconds = 2
	})
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	d.breakers.expired(ti.src.Config(), "tse", "read", time.Now())

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	ts := b.waitTerminal("task-1", 15*time.Second)
	if ts.state != lib.StateRejected || !hasReason(ts, ReasonQueueTimeout) {
		t.Errorf("terminal %+v, want rejected queue-timeout", ts)
	}
}

// A half-open breaker's probe that ends at its deadline (its worker renewed
// to the end) was no worker loss: the breaker closes, as on a finish, rather
// than serialising the tier until one. (A stopped probe is neutral:
// TestAStoppedProbeLeavesTheBreakerAsItWas.)
func TestAHalfOpenProbeEndingWithoutAWorkerLossClosesTheBreaker(t *testing.T) {
	t.Parallel()
	for name, end := range map[string]func(b *bus, ti *testInstall){
		"deadline": func(_ *bus, ti *testInstall) {
			ti.update(func(c *lib.DispatchConfig) { c.Profiles[0].ActiveDeadlineSeconds = 2 })
		},
	} {
		t.Run(name, func(t *testing.T) {
			b := newBus(t, "tse-0")
			b.ensure("tse", 1, 0, "read")
			w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
			ti := oneProfile("tse", 1, "tse-0")
			end(b, ti)
			d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
			d.breakers.expired(lib.DispatchConfig{BreakerThreshold: 1, BreakerCooldownSeconds: 1}, "tse", "read", time.Now())
			time.Sleep(1200 * time.Millisecond) // past the cooldown: half open
			b.submit("tse", "read", lib.SubmitKindTop, "task-1")
			waitFor(t, 10*time.Second, "the probe running", func() bool { return w.startedTask("task-1") })
			if ts := b.waitTerminal("task-1", 15*time.Second); ts.state == lib.StateCompleted {
				t.Fatalf("terminal %+v: the probe should have been ended by the dispatcher", ts)
			}
			waitFor(t, 5*time.Second, "the breaker closed", func() bool {
				d.breakers.mu.Lock()
				defer d.breakers.mu.Unlock()
				return len(d.breakers.m) == 0
			})
		})
	}
}

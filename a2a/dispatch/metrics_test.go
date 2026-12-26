package dispatch

import (
	"encoding/json"
	"io"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	dto "github.com/prometheus/client_model/go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
)

// series finds the series of family name with exactly these label values
// among its labels, nil when none: a missing series, not a zero.
func series(t *testing.T, m *Metrics, name string, want map[string]string) *dto.Metric {
	t.Helper()
	families, err := m.registry.Gather()
	if err != nil {
		t.Fatalf("gather: %v", err)
	}
	for _, f := range families {
		if f.GetName() != metricsNamespace+"_"+metricsSubsystem+"_"+name {
			continue
		}
	metric:
		for _, s := range f.GetMetric() {
			for _, l := range s.GetLabel() {
				if want[l.GetName()] != l.GetValue() {
					continue metric
				}
			}
			return s
		}
	}
	return nil
}

// sample finds one series of a task-end family by its four labels.
func sample(t *testing.T, m *Metrics, name, profile, tier, kind, end string) *dto.Metric {
	t.Helper()
	return series(t, m, name, map[string]string{"profile": profile, "tier": tier, "kind": kind, "end": end})
}

// endsOf reads one series of the task counter.
func endsOf(t *testing.T, m *Metrics, profile, tier, kind, end string) float64 {
	t.Helper()
	return sample(t, m, taskEndsName, profile, tier, kind, end).GetCounter().GetValue()
}

// durationsOf counts the duration samples of one series.
func durationsOf(t *testing.T, m *Metrics, profile, tier, kind, end string) uint64 {
	t.Helper()
	return sample(t, m, taskDurationName, profile, tier, kind, end).GetHistogram().GetSampleCount()
}

// totalEnds sums every series of the task counter.
func totalEnds(t *testing.T, m *Metrics) float64 {
	t.Helper()
	families, err := m.registry.Gather()
	if err != nil {
		t.Fatalf("gather: %v", err)
	}
	var n float64
	for _, f := range families {
		if f.GetName() != metricsNamespace+"_"+metricsSubsystem+"_"+taskEndsName {
			continue
		}
		for _, s := range f.GetMetric() {
			n += s.GetCounter().GetValue()
		}
	}
	return n
}

// Every terminal the dispatcher writes names one end; the failed_ ends are
// the health rule's, so a failure never reads as a cancel or a refusal.
func TestEndOfNamesEachDispatcherEnd(t *testing.T) {
	t.Parallel()
	cases := []struct {
		state  lib.TaskState
		reason string
		want   string
	}{
		{lib.StateFailed, ReasonDeadlineExceeded, EndFailedDeadline},
		{lib.StateFailed, ReasonLeaseExpired, EndFailedLease},
		{lib.StateFailed, ReasonNoWorker, EndFailedNoWorker},
		{lib.StateFailed, ReasonTerminalUnpublished, EndFailedOther},
		{lib.StateCanceled, ReasonStopped, EndCanceled},
		{lib.StateCanceled, ReasonTierEnded, EndCanceled},
		{lib.StateRejected, ReasonVerifierRefused, EndRejected},
		{lib.StateRejected, ReasonQueueTimeout, EndFailedQueue},
	}
	for _, c := range cases {
		if got := endOf(c.state, c.reason); got != c.want {
			t.Errorf("endOf(%s, %s) = %s, want %s", c.state, c.reason, got, c.want)
		}
	}
}

// A kind outside the closed list counts as other; a duration is observed
// only when it is known; a nil Metrics counts nothing and does not panic.
func TestTaskEndedLabelsAndDurations(t *testing.T) {
	t.Parallel()
	m := NewMetrics()
	m.taskEnded("p", "read", lib.SubmitKindTop, EndFinished, 3*time.Second, true)
	m.taskEnded("p", "read", "made-up", EndRejected, 0, false)
	if n := endsOf(t, m, "p", "read", lib.SubmitKindTop, EndFinished); n != 1 {
		t.Errorf("finished = %v, want 1", n)
	}
	if n := endsOf(t, m, "p", "read", metricsLabelOther, EndRejected); n != 1 {
		t.Errorf("rejected under other = %v, want 1", n)
	}
	if n := durationsOf(t, m, "p", "read", lib.SubmitKindTop, EndFinished); n != 1 {
		t.Errorf("finished durations = %d, want 1", n)
	}
	if n := durationsOf(t, m, "p", "read", metricsLabelOther, EndRejected); n != 0 {
		t.Errorf("rejected durations = %d, want none: the task never ran", n)
	}
	var none *Metrics
	none.taskEnded("p", "read", lib.SubmitKindTop, EndFinished, time.Second, true)
}

// The handler serves both series by name.
func TestMetricsHandlerServesTheSeries(t *testing.T) {
	t.Parallel()
	m := NewMetrics()
	m.taskEnded("p", "read", lib.SubmitKindTop, EndFailedLease, time.Second, true)
	rec := httptest.NewRecorder()
	m.Handler().ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
	body, _ := io.ReadAll(rec.Body)
	for _, name := range []string{
		`kubeagents_a2a_dispatcher_task_ends_total{end="failed_lease",kind="top",profile="p",tier="read"} 1`,
		`kubeagents_a2a_dispatcher_task_duration_seconds_count{end="failed_lease",kind="top",profile="p",tier="read"} 1`,
	} {
		if !strings.Contains(string(body), name) {
			t.Errorf("body lacks %s:\n%s", name, body)
		}
	}
}

// A task its worker finishes is counted once as finished, with a duration,
// and the state its final renewal names is counted apart as the worker's word.
func TestAFinishedTaskIsCountedOnce(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, 1500*time.Millisecond)
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 15*time.Second, "the finish counted", func() bool {
		return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFinished) == 1
	})
	time.Sleep(time.Second)
	if n := totalEnds(t, d.Metrics()); n != 1 {
		t.Errorf("%v ends counted, want 1", n)
	}
	if n := durationsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFinished); n != 1 {
		t.Errorf("%d durations, want 1", n)
	}
	// The worker's final renewal named its terminal: counted as its word.
	if n := workerStatesOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, "completed"); n != 1 {
		t.Errorf("worker_state completed = %v, want 1", n)
	}
}

// A lost worker and a passed deadline are the dispatcher's failures, each
// counted once under its own end.
func TestTheDispatchersFailuresAreCountedByReason(t *testing.T) {
	t.Parallel()
	t.Run("lease", func(t *testing.T) {
		b := newBus(t, "tse-0")
		b.ensure("tse", 2, 0, "read")
		w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
		d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})
		b.submit("tse", "read", lib.SubmitKindTop, "task-1")
		waitFor(t, 10*time.Second, "the offer", func() bool { return w.offerCount() == 1 })
		time.Sleep(1500 * time.Millisecond)
		w.kill()
		waitFor(t, 15*time.Second, "the lease failure counted", func() bool {
			return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFailedLease) == 1
		})
		time.Sleep(time.Second)
		if n := totalEnds(t, d.Metrics()); n != 1 {
			t.Errorf("%v ends counted, want 1", n)
		}
	})
	t.Run("deadline", func(t *testing.T) {
		b := newBus(t, "tse-0")
		b.ensure("tse", 2, 0, "read")
		b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
		ti := oneProfile("tse", 2, "tse-0")
		ti.update(func(c *lib.DispatchConfig) { c.Profiles[0].ActiveDeadlineSeconds = 2 })
		d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
		b.submit("tse", "read", lib.SubmitKindTop, "task-1")
		waitFor(t, 15*time.Second, "the deadline failure counted", func() bool {
			return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFailedDeadline) == 1
		})
		time.Sleep(time.Second)
		if n := totalEnds(t, d.Metrics()); n != 1 {
			t.Errorf("%v ends counted, want 1", n)
		}
		if n := durationsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFailedDeadline); n != 1 {
			t.Errorf("%d durations, want 1", n)
		}
	})
}

// A refusal at admission and a stop before a worker held the task end
// tasks that never ran: each counted once, with no duration.
func TestUnstartedEndsAreCountedWithoutADuration(t *testing.T) {
	t.Parallel()
	t.Run("rejected", func(t *testing.T) {
		b := newBus(t, "tse-0")
		b.ensure("tse", 2, 0, "read")
		b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
		d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{refuse: map[string]bool{"cap-bad": true}})
		b.submitWith("tse", "read", lib.SubmitKindTop, "task-refused", "cap-bad", nil)
		waitFor(t, 15*time.Second, "the refusal counted", func() bool {
			return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected) == 1
		})
		time.Sleep(time.Second)
		if n := totalEnds(t, d.Metrics()); n != 1 {
			t.Errorf("%v ends counted, want 1", n)
		}
		if n := durationsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected); n != 0 {
			t.Errorf("%d durations, want none", n)
		}
	})
	t.Run("canceled", func(t *testing.T) {
		b := newBus(t, "tse-0")
		withStopStream(t, b)
		b.ensure("tse", 2, 0, "read")
		w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
		d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 1, "tse-0"), &fakeVerifier{})
		b.submit("tse", "read", lib.SubmitKindTop, "task-1")
		waitFor(t, 10*time.Second, "task-1 running", func() bool { return w.startedTask("task-1") })
		b.submit("tse", "read", lib.SubmitKindTop, "task-2") // over the cap of 1
		time.Sleep(500 * time.Millisecond)
		b.stop("tse", "task-2")
		waitFor(t, 15*time.Second, "the cancel counted", func() bool {
			return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndCanceled) == 1
		})
		time.Sleep(time.Second)
		if n := totalEnds(t, d.Metrics()); n != 1 {
			t.Errorf("%v ends counted, want 1: task-1 still runs", n)
		}
		if n := durationsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndCanceled); n != 0 {
			t.Errorf("%d durations, want none", n)
		}
	})
}

// Every configured profile, tier and kind has its counter series at zero
// before any task ends, so increase() sees the first end.
func TestTheCounterSeriesStartAtZero(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})
	waitFor(t, 10*time.Second, "the seeded series", func() bool {
		for _, kind := range metricsKinds {
			for _, end := range metricsEnds {
				if sample(t, d.Metrics(), taskEndsName, "tse", "read", kind, end) == nil {
					return false
				}
			}
		}
		return true
	})
	if n := totalEnds(t, d.Metrics()); n != 0 {
		t.Errorf("%v ends counted before any task, want 0", n)
	}
	// The worker-state counter is seeded the same way, for each kind and
	// every value of its label.
	for _, kind := range metricsKinds {
		for _, state := range metricsWorkerStateLabels {
			if workerStateSample(t, d.Metrics(), "tse", "read", kind, state) == nil {
				t.Errorf("worker_state %s/%s is not seeded", kind, state)
			}
		}
	}
	m := NewMetrics()
	m.seed("p", "read", "made-up")
	if s := sample(t, m, taskEndsName, "p", "read", "made-up", EndFinished); s != nil {
		t.Errorf("seeded a kind outside the closed list")
	}
	if s := workerStateSample(t, m, "p", "read", "made-up", workerStateUnstated); s != nil {
		t.Errorf("seeded a worker state for a kind outside the closed list")
	}
}

// workerStatesOf reads one series of the worker-state counter, 0 when none.
func workerStatesOf(t *testing.T, m *Metrics, profile, tier, kind, state string) float64 {
	t.Helper()
	return workerStateSample(t, m, profile, tier, kind, state).GetCounter().GetValue()
}

// The worker-state label takes the terminal states a worker publishes; any
// other counts as other, and a final renewal that named none as unstated.
func TestWorkerStatedLabels(t *testing.T) {
	t.Parallel()
	m := NewMetrics()
	m.workerStated("p", "read", lib.SubmitKindTop, lib.StateFailed)
	m.workerStated("p", "read", lib.SubmitKindTop, "")
	m.workerStated("p", "read", lib.SubmitKindTop, lib.StateWorking)
	for state, want := range map[string]float64{"failed": 1, workerStateUnstated: 1, metricsLabelOther: 1, "working": 0} {
		if n := workerStatesOf(t, m, "p", "read", lib.SubmitKindTop, state); n != want {
			t.Errorf("worker_state %s = %v, want %v", state, n, want)
		}
	}
	var none *Metrics
	none.workerStated("p", "read", lib.SubmitKindTop, lib.StateFailed)
}

// Only a finished task carries a worker state, and a worker that predates
// the field (no state on its final renewal) counts as unstated. An end the
// dispatcher decided counts no worker state.
func TestOnlyAFinishedTaskCountsAWorkerState(t *testing.T) {
	t.Parallel()
	d := &Dispatcher{metrics: NewMetrics(), now: time.Now}
	rec := lib.LeaseRecord{ConfirmedAt: time.Now().Add(-time.Minute)}
	d.countSettled(&holding{profile: "p", tier: "read", kind: lib.SubmitKindTop}, rec)
	d.countSettled(&holding{profile: "p", tier: "read", kind: lib.SubmitKindTop, end: EndFailedLease, workerState: lib.StateCompleted}, rec)
	if n := workerStatesOf(t, d.Metrics(), "p", "read", lib.SubmitKindTop, workerStateUnstated); n != 1 {
		t.Errorf("unstated = %v, want 1 (the finished task with no state)", n)
	}
	if n := workerStatesOf(t, d.Metrics(), "p", "read", lib.SubmitKindTop, "completed"); n != 0 {
		t.Errorf("completed = %v, want 0: a lease failure is the dispatcher's end, whatever the holding says", n)
	}
}

// workerStateSample finds one series of the worker-state counter, nil when
// none: unlike workerStatesOf it tells a missing series from a zero.
func workerStateSample(t *testing.T, m *Metrics, profile, tier, kind, state string) *dto.Metric {
	t.Helper()
	return series(t, m, workerStatesName, map[string]string{"profile": profile, "tier": tier, "kind": kind, "worker_state": state})
}

// A worker's state text is bounded where the dispatcher reads it: a
// terminal state stays, none stays none, and any other text, however long,
// becomes the word other before a log, the holding or the released map sees it.
func TestAWorkersStateTextIsBoundedToItsLabel(t *testing.T) {
	t.Parallel()
	long := lib.TaskState(strings.Repeat("x", 100*1024))
	for in, want := range map[lib.TaskState]lib.TaskState{
		lib.StateCompleted: lib.StateCompleted,
		lib.StateFailed:    lib.StateFailed,
		"":                 "",
		lib.StateWorking:   lib.TaskState(metricsLabelOther),
		long:               lib.TaskState(metricsLabelOther),
	} {
		if got := workerStateOf(in); got != want {
			t.Errorf("workerStateOf(%.20q) = %q, want %q", in, got, want)
		}
	}
	// Through onRenewal: an orphan final with long text is remembered as other.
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
	data, _ := json.Marshal(lib.LeaseRenewal{TaskID: "task-1", Final: true, State: long})
	d.onRenewal(&nats.Msg{Subject: lib.DispatchLeaseSubject("tse", "read", "tse-0"), Data: data})
	waitFor(t, 10*time.Second, "the final remembered", func() bool {
		d.mu.Lock()
		defer d.mu.Unlock()
		_, ok := d.released[key]
		return ok
	})
	d.mu.Lock()
	got := d.released[key].state
	d.mu.Unlock()
	if got != lib.TaskState(metricsLabelOther) {
		t.Errorf("released state %.20q (%d bytes), want other", got, len(got))
	}
}

// A refusal is counted once its tombstone is written, before the terminal's
// retries: a dispatcher stopped while it still retries a refused terminal
// has counted the end, as settle counts a held task's.
func TestAnUnstartedEndIsCountedBeforeTheTerminalLands(t *testing.T) {
	b := newBusWith(t, noSixTokenUser(), "tse-0")
	b.ensure("tse", 2, 0, "read")
	var g grantSwitch
	g.set("disp-nosix")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	cfg := testConfig()
	cfg.DroppedTerminalGiveUp = time.Hour // never gives up inside the test
	d, stop := b.runPrepared(b.connectAs(&g), cfg, ti, &fakeVerifier{}, nil)
	// No capability key: refused at admission, its six-token terminal refused.
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-refused", "", map[string]string{})
	key := lib.ProfileLeaseKey("tse", "read", lib.ProfileLeaseRefusedPod, "task-refused")
	waitFor(t, 30*time.Second, "the refusal tombstoned", func() bool {
		_, ok := b.tombstones()[key]
		return ok
	})
	stop()
	if n := endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected); n != 1 {
		t.Errorf("rejected ends = %v after a stop mid-retry, want 1", n)
	}
	if n := len(b.terminalsOf("task-refused")); n != 0 {
		t.Errorf("%d terminals, want none: the refused publish never landed, so the count came first", n)
	}
}

// noTombstoneUser is a dispatcher user refused the write of one tombstone,
// the refusal of taskID on (profile, tier), and allowed the rest. Its KV put
// is never acknowledged, so entomb retries it until the dispatcher stops.
func noTombstoneUser(profile, tier, taskID string) []*natsserver.User {
	key := lib.ProfileLeaseKey(profile, tier, lib.ProfileLeaseRefusedPod, taskID)
	return []*natsserver.User{{Username: "disp-notomb", Password: dispPass, Permissions: &natsserver.Permissions{
		Publish: &natsserver.SubjectPermission{Allow: []string{">"}, Deny: []string{lib.ProfileLeaseSubject(key)}}}}}
}

// The tombstone decides an unstarted end, so the end is counted only once it
// is written (#9611). A refusal whose tombstone write fails until the
// dispatcher stops has no tombstone, so it has no counted end, and no
// terminal either: the end is decided at the next delivery's attempt.
func TestAnUnstartedEndIsNotCountedBeforeItsTombstoneIsWritten(t *testing.T) {
	recorder := recordSpans(t)
	b := newBusWith(t, noTombstoneUser("tse", "read", "task-refused"), "tse-0")
	b.ensure("tse", 2, 0, "read")
	var g grantSwitch
	g.set("disp-notomb")
	ti := oneProfile("tse", 2, "tse-0")
	d, stop := b.runPrepared(b.connectAs(&g), testConfig(), ti, &fakeVerifier{}, nil)
	// No capability key: refused at admission, so endUnstarted entombs it.
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-refused", "", map[string]string{})
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)
	waitFor(t, 30*time.Second, "the refused submission delivered and held", func() bool {
		ack, _ := b.pending(durable)
		return ack == 1
	})
	// Held is delivered, not yet admitted: the lease read before admission
	// is bounded by kvOpTimeout, and admission refuses it in-process before
	// any write. One kvOpTimeout plus two retry steps covers both, so a count
	// placed before entomb would already have landed. The real order passes
	// however long this takes.
	time.Sleep(kvOpTimeout + 2*settleRetry)
	stop()
	key := lib.ProfileLeaseKey("tse", "read", lib.ProfileLeaseRefusedPod, "task-refused")
	if _, ok := b.tombstones()[key]; ok {
		t.Fatalf("the refusal's tombstone was written; the test's write refusal didn't hold")
	}
	if n := endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected); n != 0 {
		t.Errorf("rejected ends = %v with no tombstone written, want 0: the end is counted before its tombstone", n)
	}
	if n := len(b.terminalsOf("task-refused")); n != 0 {
		t.Errorf("%d terminals with no tombstone written, want none", n)
	}
	// Nor is it on its delivery span: endOnSpan follows the tombstone as the
	// count does.
	var delivery []string
	for _, s := range endedNamed(recorder, deliverySpanName) {
		attrs := attrsOf(s)
		if attrs[spans.AttrTask] != "task-refused" {
			continue
		}
		delivery = append(delivery, s.Name())
		if end, ok := attrs[spans.AttrEnd]; ok {
			t.Errorf("the delivery span carries end %q with no tombstone written, want none", end)
		}
	}
	if len(delivery) == 0 {
		t.Error("no delivery span recorded for the refused submission")
	}
}

// metricsWorkerStateLabels names every terminal state among the states lib
// names today, and no other: a state made terminal without a label here would
// be counted as "other", and a label here for a state that isn't terminal
// would be seeded but never counted. A state added to lib must be added to
// the list below too.
func TestWorkerStateLabelsAreTheTerminalStates(t *testing.T) {
	labels := map[string]bool{}
	for _, label := range metricsWorkerStateLabels {
		labels[label] = true
	}
	all := []lib.TaskState{
		lib.StateSubmitted, lib.StateWorking, lib.StateInputRequired, lib.StateCompleted,
		lib.StateFailed, lib.StateCanceled, lib.StateRejected, lib.StateAuthRequired,
	}
	for _, state := range all {
		if state.Terminal() != labels[string(state)] {
			t.Errorf("state %q: Terminal() is %v, but a worker_state label: %v", state, state.Terminal(), labels[string(state)])
		}
	}
	for label := range labels {
		if label != metricsLabelOther && label != workerStateUnstated && !lib.TaskState(label).Terminal() {
			t.Errorf("worker_state label %q is not a terminal state", label)
		}
	}
}

package dispatch

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A submission held over a cap tells its requester it is queued, once,
// however many passes the hold takes: the hold notice on its supervisor
// subject, with its own envelope id, never a terminal's. A task dispatched at
// once gets none, and the held one still runs when a slot frees (#4362).
func TestAHeldSubmissionGetsOneHoldNotice(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1")
	b.ensure("tse", 4, 0, "read")
	w0 := b.worker("tse", "read", "tse-0", answerAccept, 3*time.Second)
	w1 := b.worker("tse", "read", "tse-1", answerAccept, 3*time.Second)
	b.runDispatcher(testConfig(), oneProfile("tse", 1, "tse-0", "tse-1"), &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the first offer", func() bool { return w0.offerCount()+w1.offerCount() == 1 })
	b.submit("tse", "read", lib.SubmitKindTop, "task-2")
	waitFor(t, 10*time.Second, "task-2's hold notice", func() bool { return len(b.holdNoticesOf("task-2")) > 0 })

	// Several passes of the hold (RetryDelay apart) say it no more than once.
	time.Sleep(3 * testConfig().RetryDelay)
	notices := b.holdNoticesOf("task-2")
	if len(notices) != 1 {
		t.Fatalf("task-2 got %d hold notices over its hold, want 1: %+v", len(notices), notices)
	}
	n := notices[0]
	if n.text != fmt.Sprintf(holdNoticeBusy, "tse") {
		t.Errorf("the notice says %q, want the busy wording", n.text)
	}
	if !strings.HasPrefix(n.id, holdNoticeEnvelopePrefix) || strings.HasPrefix(n.id, terminalEnvelopePrefix) {
		t.Errorf("the notice's envelope id %q isn't a hold notice's", n.id)
	}
	if want := lib.TaskSupervisorSubject("tse", "task-2"); n.subject != want {
		t.Errorf("the notice is on %s, want %s", n.subject, want)
	}
	if ts := b.terminalsOf("task-2"); len(ts) != 0 {
		t.Fatalf("the held task got a terminal: %+v", ts)
	}

	for _, id := range []string{"task-1", "task-2"} {
		if ts := b.waitTerminal(id, 15*time.Second); ts.state != lib.StateCompleted {
			t.Errorf("%s: %+v, want completed", id, ts)
		}
	}
	if got := b.holdNoticesOf("task-1"); len(got) != 0 {
		t.Errorf("the task dispatched at once got a hold notice: %+v", got)
	}
	if got := b.holdNoticesOf("task-2"); len(got) != 1 {
		t.Errorf("task-2 has %d hold notices after it ran, want 1", len(got))
	}
}

// The notice's words follow why the submission waits, and carry no task id
// or reason code (chat UX: no plumbing in user text).
func TestTheHoldNoticeWordsFollowTheWait(t *testing.T) {
	t.Parallel()
	for why, want := range map[string]string{
		"profile concurrency": holdNoticeBusy,
		"install ceiling":     holdNoticeBusy,
		ReasonNoWorker:        holdNoticeBusy,
		waitBreaker:           holdNoticeNotStarting,
		waitHandOffFailed:     holdNoticeNotStarting,
	} {
		if got := holdNoticeText(why); got != want {
			t.Errorf("%s: %q, want %q", why, got, want)
		}
	}
	for _, text := range []string{holdNoticeBusy, holdNoticeNotStarting} {
		if strings.Count(text, "%s") != 1 || strings.Contains(text, "start on it") {
			t.Errorf("the notice must name the agent once and promise no start: %q", text)
		}
		if strings.Contains(text, "task-") || strings.Contains(text, "reason:") {
			t.Errorf("the notice carries plumbing: %q", text)
		}
	}
}

// The notice is the one lib's readers recognise as the hold notice, and
// nothing else: non-final, submitted, from the dispatcher's session.
func TestTheHoldNoticeIsTheOneTheReadersSkip(t *testing.T) {
	t.Parallel()
	sub := &lib.Envelope{TaskID: "task-9", ContextID: "ctx-9", CorrelationID: "corr-9"}
	env, err := holdNoticeEnvelope(sub, fmt.Sprintf(holdNoticeBusy, "tse"))
	if err != nil {
		t.Fatal(err)
	}
	if !lib.IsDispatcherHoldNoticeEnvelope(lib.TaskSupervisorSubject("tse", "task-9"), env) {
		t.Fatalf("lib doesn't read the dispatcher's notice as the hold notice: %+v", env)
	}
}

// A hold notice the server plainly never took (no responders) is tried
// again on the next pass; one whose publish failed in a way that may have
// stored it (a timeout, a lost ack) is not, so a slow bus can't add a notice
// every pass. It goes on the subject the terminals take, the six-token one on
// a latched install, and the gateway's agreement admits it there (#4362).
func TestAHoldNoticeIsSaidAtMostOnce(t *testing.T) {
	t.Parallel()
	for _, form := range []string{"", lib.ProfileSupervisorFormProfile} {
		for _, tc := range []struct {
			name    string
			failure error
			want    int
		}{
			{"no responders, retried", nats.ErrNoResponders, 2},
			{"a timeout, maybe stored, not retried", context.DeadlineExceeded, 1},
		} {
			t.Run("form="+form+"/"+tc.name, func(t *testing.T) {
				cfg := testDispatchConfig(6, testProfile("tse", 2))
				cfg.ProfileSupervisorForm = form
				d := &Dispatcher{cfg: testConfig(), src: NewStaticSource(cfg), log: quietLog(), now: time.Now, waiting: map[holdKey]waiting{}}
				var subjects []string
				var envs []*lib.Envelope
				d.publishAck = func(ctx context.Context, c *lib.Client, subject string, env *lib.Envelope) (uint64, bool, error) {
					subjects, envs = append(subjects, subject), append(envs, env)
					if len(subjects) == 1 {
						return 0, false, tc.failure
					}
					return uint64(len(subjects)), false, nil
				}
				hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
				del := &envDelivery{env: &lib.Envelope{TaskID: "task-1", ContextID: "ctx-1", CorrelationID: "corr-1"}}
				for range 3 {
					d.noteWaiting(hk, time.Now(), "profile concurrency")
					d.sayHeld(context.Background(), quietLog(), del, hk, "profile concurrency")
				}
				if len(subjects) != tc.want {
					t.Fatalf("%d publishes over three passes, want %d", len(subjects), tc.want)
				}
				want := cfg.SupervisorSubjectFor("tse", "task-1")
				policy := lib.AgreementPolicy{Supervisor: "gateway", OtherSupervisors: []string{lib.DispatcherSession}}
				for i, s := range subjects {
					if s != want {
						t.Errorf("publish %d on %s, want %s", i, s, want)
					}
					if err := lib.CheckSubjectAgreement(s, envs[i], policy); err != nil {
						t.Errorf("publish %d: the gateway's agreement refuses the notice: %v", i, err)
					}
				}
				if len(envs) == 2 && envs[0].EnvelopeID == envs[1].EnvelopeID {
					t.Error("the retry reused the refused send's envelope id")
				}
			})
		}
	}
}

// A task no longer noted waiting (dispatched, refused, stopped: its wait
// cleared) is told nothing, and neither is one whose dispatcher is stopping.
func TestNoHoldNoticeOutsideAHold(t *testing.T) {
	t.Parallel()
	cfg := testDispatchConfig(6, testProfile("tse", 2))
	d := &Dispatcher{cfg: testConfig(), src: NewStaticSource(cfg), log: quietLog(), now: time.Now, waiting: map[holdKey]waiting{}}
	n := 0
	d.publishAck = func(context.Context, *lib.Client, string, *lib.Envelope) (uint64, bool, error) {
		n++
		return 1, false, nil
	}
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	del := &envDelivery{env: &lib.Envelope{TaskID: "task-1", ContextID: "ctx-1", CorrelationID: "corr-1"}}
	d.sayHeld(context.Background(), quietLog(), del, hk, "profile concurrency")
	d.noteWaiting(hk, time.Now(), "profile concurrency")
	stopping, cancel := context.WithCancel(context.Background())
	cancel()
	d.sayHeld(stopping, quietLog(), del, hk, "profile concurrency")
	if n != 0 {
		t.Errorf("%d notices outside a hold, want none", n)
	}
	// The same task, waiting and not stopping, is told: the two above were
	// refused by their guards, not by a notice that couldn't be built.
	d.sayHeld(context.Background(), quietLog(), del, hk, "profile concurrency")
	if n != 1 {
		t.Errorf("%d notices for the waiting task, want 1", n)
	}
}

// A hand-off that failed reads as workers not starting, one no worker took
// as busy; and no worker while the pool has no pod at all is not starting.
func TestTheHoldNoticeForAHandOffAndAnEmptyPool(t *testing.T) {
	t.Parallel()
	if got := holdNoticeText(handOffWait(errors.New("lease write failed"))); got != holdNoticeNotStarting {
		t.Errorf("a failed hand-off: %q", got)
	}
	if got := holdNoticeText(handOffWait(nil)); got != holdNoticeBusy {
		t.Errorf("no worker took it: %q", got)
	}
	pool := NewStaticPool()
	d := &Dispatcher{pool: pool}
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	if got := d.holdNoticeFor(hk, ReasonNoWorker); got != fmt.Sprintf(holdNoticeNotStarting, "tse") {
		t.Errorf("no worker, no pod: %q", got)
	}
	pool.Set("tse", "read", "tse-0")
	if got := d.holdNoticeFor(hk, ReasonNoWorker); got != fmt.Sprintf(holdNoticeBusy, "tse") {
		t.Errorf("no worker, a pod: %q", got)
	}
}

// A hold notice's mark lasts as long as its hold: kept while the task waits
// or is held here, dropped by Health once it is neither, and by
// clearWaiting when it is dispatched or refused.
func TestTheHoldNoticeMarkGoesWithItsHold(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	waitingTask := holdKey{"tse", "read", lib.SubmitKindTop, "task-waiting"}
	heldTask := holdKey{"tse", "read", lib.SubmitKindTop, "task-held"}
	goneTask := holdKey{"tse", "read", lib.SubmitKindTop, "task-gone"}
	clearedTask := holdKey{"tse", "read", lib.SubmitKindTop, "task-cleared"}
	d.heldNoticed = map[holdKey]bool{waitingTask: true, heldTask: true, goneTask: true, clearedTask: true}
	d.noteWaiting(waitingTask, time.Now(), "profile concurrency")
	d.noteWaiting(clearedTask, time.Now(), "profile concurrency")
	d.active[heldTask] = &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-held"}
	d.clearWaiting(clearedTask)
	if d.heldNoticed[clearedTask] {
		t.Error("clearWaiting left the dispatched task's mark")
	}
	d.Health()
	want := map[holdKey]bool{waitingTask: true, heldTask: true}
	if len(d.heldNoticed) != len(want) || !d.heldNoticed[waitingTask] || !d.heldNoticed[heldTask] {
		t.Errorf("marks after Health: %v, want only the waiting and the held task's", d.heldNoticed)
	}
}

// A submission no worker takes (every pool pod declines) stays queued and is
// told once that every worker is busy, as one held over a cap is (#4362).
func TestASubmissionNoWorkerTakesGetsOneHoldNotice(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 4, 0, "read")
	b.worker("tse", "read", "tse-0", answerDecline, time.Second)
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)
	waitFor(t, 10*time.Second, "the task waiting for a worker", func() bool { return d.Health().NoWorker[durable] == 1 })
	waitFor(t, 10*time.Second, "its hold notice", func() bool { return len(b.holdNoticesOf("task-1")) > 0 })
	time.Sleep(3 * testConfig().RetryDelay)
	if ns := b.holdNoticesOf("task-1"); len(ns) != 1 || ns[0].text != fmt.Sprintf(holdNoticeBusy, "tse") {
		t.Errorf("hold notices %+v, want one saying every worker is busy", ns)
	}
	if ts := b.terminalsOf("task-1"); len(ts) != 0 {
		t.Errorf("the task no worker took got a terminal: %+v", ts)
	}
}

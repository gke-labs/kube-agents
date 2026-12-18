package gateway

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A click on an incident option while the thread's task runs is refused,
// not steered: nothing joins the running task, the conversation is told in
// one line, the adapter is told the click does not go on (so the clicked
// message keeps its buttons), and the thread's kept report stays. Once the
// task has ended the same click opens a turn and the adapter is told it
// goes on.
func TestAnOptionClickWhileATaskRunsIsRefusedNotSteered(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	seen := map[string]bool{}
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-typed", Text: "what does the newer report say?"}
	origin := nextOpeningTurn(t, r, seen, "the typed turn")
	r.g.reports.put(thread, "", "1700.2", clickTestSecondReport)

	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning))
	if steersInto(t, r, "platform", origin) {
		t.Fatal("the option click was steered into the running task")
	}
	awaitVerdict(t, r, "m-click:false")
	if got, want := r.adapter.verifiedCalls(), []string{"m-typed:true", "m-click:false"}; !slices.Equal(got, want) {
		t.Fatalf("the adapter was told %q, want %q: the refused click does not go on", got, want)
	}
	if got, _, ok := r.g.reports.latest(thread); !ok || got.text != clickTestSecondReport {
		t.Fatalf("the thread's kept report after the refusal = %q %v, want it kept", got, ok)
	}

	endTurn(t, r, thread, origin)
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-again", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	again := nextOpeningTurn(t, r, seen, "the turn of the click after the task ended")
	if again.TaskID == origin.TaskID {
		t.Fatal("the click after the task ended did not open a turn of its own")
	}
	if got, found, err := lib.PushedReportOf(messageParts(t, again)); err != nil || found {
		t.Fatalf("the click on the alert's message carried %+v found=%v err=%v, want no relayed report", got, found, err)
	}
	if got := r.adapter.verifiedCalls(); !slices.Contains(got, "m-again:true") {
		t.Fatalf("the adapter was told %q, want the click after the task ended to go on", got)
	}
}

// The refusal is for a click whose text is a fixed option reply alone (an
// incident option's click sends one). Any other click, a
// typed option reply, and a click whose reply only starts like one are
// steered into the running task as before, and the adapter is told each
// goes on.
func TestOnlyAnOptionClickIsRefusedWhileATaskRuns(t *testing.T) {
	t.Parallel()
	for name, msg := range map[string]InboundMessage{
		"another button's click":         {Text: "Look at the first one: prod-eu", Click: true, Clicked: "1700.2"},
		"a typed option reply":           {Text: clickTestReply},
		"a click with words after it":    {Text: clickTestReply + ": Restore the secret", Click: true, Clicked: "1699.1"},
		"a click in another letter case": {Text: "apply option b", Click: true, Clicked: "1699.1"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			const thread = "slack:C1/1699.1"
			r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-typed", Text: "why is checkout down?"}
			origin := r.awaitTask(t, "platform")
			msg.Conversation, msg.Kind, msg.AuthorID, msg.MessageID = thread, "group", "1001", "m-next"
			r.adapter.inbox <- msg
			waitFor(t, "the steer", func() bool { return steersInto(t, r, "platform", origin) })
			if postedContaining(r, noticeOptionClickWhileRunning)() {
				t.Fatal("a message that is no option click was refused as one")
			}
			if got, want := r.adapter.verifiedCalls(), []string{"m-typed:true", "m-next:true"}; !slices.Equal(got, want) {
				t.Fatalf("the adapter was told %q, want %q", got, want)
			}
		})
	}
}

// The single fix's click, "apply" alone, is an option click too.
func TestASingleFixClickWhileATaskRunsIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-typed", Text: "what is wrong?"}
	origin := r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: "apply", Click: true, Clicked: "1699.1"}
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning))
	if steersInto(t, r, "platform", origin) {
		t.Fatal("the single fix's click was steered into the running task")
	}
	awaitVerdict(t, r, "m-click:false")
	if got, want := r.adapter.verifiedCalls(), []string{"m-typed:true", "m-click:false"}; !slices.Equal(got, want) {
		t.Fatalf("the adapter was told %q, want %q", got, want)
	}
}

// A task a stop detached is not running: an option click there opens its own
// turn, is not refused, and the adapter is told it goes on.
func TestAnOptionClickOnADetachedTaskOpensATurn(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	seen := map[string]bool{}
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-typed", Text: "what is wrong?"}
	origin := nextOpeningTurn(t, r, seen, "the typed turn")
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-stop", Text: "stop"}
	waitFor(t, "the stop detached the task", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), thread)
		return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.Detached
	})
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	click := nextOpeningTurn(t, r, seen, "the turn of the click")
	if click.TaskID == origin.TaskID || steersInto(t, r, "platform", origin) {
		t.Fatal("the click on a detached task joined it")
	}
	if postedContaining(r, noticeOptionClickWhileRunning)() {
		t.Fatal("the click on a detached task was refused")
	}
	if got := r.adapter.verifiedCalls(); !slices.Contains(got, "m-click:true") {
		t.Fatalf("the adapter was told %q, want the click to go on", got)
	}
}

// The record still holds a task that never started. The next message heals
// it, so an option click then opens its own turn: the adapter's word comes
// after the heal, and says the click goes on. A word taken from the record
// before the heal would have left the buttons on a click that ran.
func TestAnOptionClickOnANeverStartedTaskOpensATurn(t *testing.T) {
	t.Parallel()
	const grace = 100 * time.Millisecond
	r := startRigWith(t, func(c *Config) { c.FirstEventGrace = grace })
	const thread = "slack:C1/1699.1"
	seen := map[string]bool{}
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-typed", Text: "what is wrong?"}
	nextOpeningTurn(t, r, seen, "the typed turn, which no executor takes")
	// Past the grace, however slow the machine: more time only helps.
	time.Sleep(3 * grace)
	r.adapter.inbox <- InboundMessage{Conversation: thread, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	nextOpeningTurn(t, r, seen, "the turn of the click")
	if postedContaining(r, noticeOptionClickWhileRunning)() {
		t.Fatal("the click on a task that never started was refused")
	}
	if got, want := r.adapter.verifiedCalls(), []string{"m-typed:true", "m-click:true"}; !slices.Equal(got, want) {
		t.Fatalf("the adapter was told %q, want %q", got, want)
	}
}

// While a fan-out batch runs in the conversation, an option click gets the
// option line and not the batch's notice: the refusal is the first case of
// the route switch. No turn runs, and the adapter is told the click does not
// go on.
func TestAnOptionClickDuringAFanOutGetsTheOptionLine(t *testing.T) {
	t.Parallel()
	r, spawn := startBatchRig(t, 2)
	const conv = "slack:C1/1699.1"
	fanOut(t, r, spawn, conv, platformTask("one"), platformTask("two"))
	keepClickedReport(r, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning))
	awaitVerdict(t, r, "m-click:false")
	if got := r.adapter.verifiedCalls(); !slices.Contains(got, "m-click:false") || slices.Contains(got, "m-click:true") {
		t.Fatalf("the adapter was told %q, want the click not to go on", got)
	}
}

// A turn of the conversation waits at the session cap. An option click then
// would wait behind it and be replayed into the task it starts, as a steer:
// it is refused at once instead, it is not queued, and the adapter is told
// it does not go on. The parked turn starts as it would have.
func TestAnOptionClickBehindAParkedTurnIsRefused(t *testing.T) {
	r, spawn, free := queueRig(t, 1)
	const conv = "slack:C1/1699.1"
	say(r, conv, "m1", "check the fleet")
	waitFor(t, "the queue notice", noticeReads(r, conv, sessionQueuedNext))
	keepClickedReport(r, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning))
	if n := followUpsOf(r, conv); n != 0 {
		t.Fatalf("%d messages wait behind the parked turn, want none: the option click is not queued", n)
	}
	awaitVerdict(t, r, "m-click:false")
	if got := r.adapter.verifiedCalls(); !slices.Contains(got, "m-click:false") || slices.Contains(got, "m-click:true") {
		t.Fatalf("the adapter was told %q, want the click not to go on", got)
	}
	free()
	waitFor(t, "the spawn", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	origin := r.awaitTask(t, session)
	if steersInto(t, r, session, origin) {
		t.Fatal("the option click reached the task the parked turn started")
	}
}

// An option click waits at the session cap. A stop and then a typed message
// are on the inbox when the line puts the click's retry there. The stop takes
// the click out of the line and the typed message starts a task, so the retry
// meets a running task: it is dropped as a retry whose waiter has left the
// line, and the conversation is not told that the click was not started.
func TestAStaleRetryOfAParkedOptionClickIsDroppedWithNoRefusal(t *testing.T) {
	t.Parallel()
	r, spawn, free := queueRig(t, 1)
	r.g.capPollOverride.Store(int64(time.Hour))
	r.g.kickCapQueue()
	const conv = "slack:C1/1699.1"
	keepClickedReport(r, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the queue notice", noticeReads(r, conv, sessionQueuedNext))
	awaitKeptTry(t, r, conv)

	pending := func(n int) func() bool {
		return func() bool {
			r.g.inbox.mu.Lock()
			defer r.g.inbox.mu.Unlock()
			return len(r.g.inbox.m[conv]) == n
		}
	}
	release := holdInbox(t, r, conv, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-stop", Text: "stop"})
	say(r, conv, "m-typed", "check the fleet")
	waitFor(t, "the typed message on the inbox", pending(1))
	free()
	waitRetrying(t, r, conv)
	waitFor(t, "the retry on the inbox behind the typed message", pending(2))
	release()

	waitFor(t, "the notice closed on stopped", noticeReads(r, conv, sessionQueuedStopped))
	waitFor(t, "the spawn of the typed turn", func() bool { return len(spawn.calls()) == 1 })
	waitFor(t, "the inbox worker ran the retry", func() bool {
		r.g.inbox.mu.Lock()
		defer r.g.inbox.mu.Unlock()
		_, running := r.g.inbox.m[conv]
		return !running
	})
	if postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning)() {
		t.Fatal("the conversation was told that the click was not started; the stop had taken it out of the line")
	}
	if !strings.Contains(r.logs.String(), "dropped a queued turn's retry") {
		t.Fatal("the retry was not dropped as one whose waiter has left the line")
	}
	if n := len(spawn.calls()); n != 1 {
		t.Fatalf("%d spawns, want the typed turn alone", n)
	}
}

// The session cap refuses an option click's turn and gives it no place in
// the line: nothing starts, the conversation gets the cap's notice, and the
// adapter is told that the click does not go on, so the clicked message
// keeps its buttons. One case for each refusal of refuseAtSessionCap.
func TestAnOptionClickTheSessionCapRefusesIsToldItDoesNotGoOn(t *testing.T) {
	cases := map[string]struct {
		arrange func(t *testing.T, r *rig, spawn *fakeSpawner)
		notice  string
	}{
		"the wait for the cap check ran out": {
			arrange: func(t *testing.T, r *rig, _ *fakeSpawner) {
				if !r.g.acquireCapCheck(context.Background()) {
					t.Fatal("could not hold the cap check")
				}
				t.Cleanup(r.g.releaseCapCheck)
				// Long enough for the steps of the turn before the cap
				// check on a busy machine; the wait for the check then
				// takes the rest of it.
				r.g.turnBudget = 2 * time.Second
			},
			notice: "this one waited too long",
		},
		"the count of the session workers failed": {
			arrange: func(_ *testing.T, _ *rig, spawn *fakeSpawner) {
				spawn.mu.Lock()
				spawn.liveErr = errors.New("the list of session pods failed")
				spawn.mu.Unlock()
			},
			notice: "can't count the running session workers",
		},
		"the line is full": {
			arrange: func(t *testing.T, r *rig, _ *fakeSpawner) {
				for i := range sessionCapQueueMax {
					waiting := fmt.Sprintf("discord:g1/t-line-%d", i)
					say(r, waiting, fmt.Sprintf("m-line-%d", i), "check the fleet")
					waitFor(t, "the queue notice of "+waiting, func() bool { return queuedNoticeOf(r, waiting) != "" })
				}
			},
			notice: "already running (cap 1)",
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			r, spawn, _ := queueRig(t, 1)
			tc.arrange(t, r, spawn)
			const conv = "slack:C1/1699.1"
			keepClickedReport(r, conv)
			r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
			waitFor(t, "the cap's refusal", func() bool {
				for _, text := range r.adapter.postTextsFor(conv) {
					if strings.Contains(text, tc.notice) {
						return true
					}
				}
				return false
			})
			awaitVerdict(t, r, "m-click:false")
			if got := r.adapter.verifiedCalls(); slices.Contains(got, "m-click:true") {
				t.Fatalf("the adapter was told %q, want the click not to go on", got)
			}
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("%d spawns, want none: the cap refused the click's turn", n)
			}
			if queuedNoticeOf(r, conv) != "" {
				t.Fatal("the refused click got a place in the line")
			}
		})
	}
}

// An option click that finds each session worker busy takes a place in the
// line: the adapter is told then that the click goes on, and the click's
// own retry starts its turn when a slot frees. The retry is not refused as
// a click behind a turn that waits: it is that turn.
func TestAnOptionClickThatWaitsInTheCapLineIsToldItGoesOn(t *testing.T) {
	r, spawn, free := queueRig(t, 1)
	const conv = "slack:C1/1699.1"
	keepClickedReport(r, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the queue notice", noticeReads(r, conv, sessionQueuedNext))
	awaitVerdict(t, r, "m-click:true")
	if n := len(spawn.calls()); n != 0 {
		t.Fatalf("%d spawns before a slot was free, want none", n)
	}
	free()
	waitFor(t, "the spawn of the click's turn", func() bool { return len(spawn.calls()) == 1 })
	r.awaitTask(t, spawn.calls()[0].Session)
	if postedContaining(r, noticeTurnNotStarted+noticeOptionClickWhileRunning)() {
		t.Fatal("the click's own retry was refused as a click behind a waiting turn")
	}
	if got := r.adapter.verifiedCalls(); slices.Contains(got, "m-click:false") {
		t.Fatalf("the adapter was told %q, want no word that the click does not go on", got)
	}
}

// A click waits in the session cap's line, and a task then runs in its
// conversation by another way. The click's retry, whose place in the line
// still stands, meets that task: it is refused, it starts no turn, and it
// does not join the task. The click lost its buttons when it was queued, so
// the refusal names the reply to type and does not say "click the option
// again": on the queued notice, or as a post when the edit of the notice
// fails. The notice does not say that a task follows.
func TestARetryOfAParkedOptionClickThatMeetsARunningTaskIsRefused(t *testing.T) {
	cases := map[string]struct {
		failEdits int
		refused   func(r *rig, conv string) func() bool
	}{
		"the queued notice carries the refusal": {
			refused: func(r *rig, conv string) func() bool {
				return noticeReads(r, conv, fmt.Sprintf(sessionQueuedRefused, clickTestReply))
			},
		},
		"the edit of the notice fails and a post carries it": {
			failEdits: 1,
			refused: func(r *rig, _ string) func() bool {
				return postedContaining(r, fmt.Sprintf(sessionQueueRefusedNotice, clickTestReply))
			},
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn, free := queueRig(t, 1)
			r.g.capPollOverride.Store(int64(time.Hour))
			r.g.kickCapQueue()
			const conv = "slack:C1/1699.1"
			keepClickedReport(r, conv)
			r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
			waitFor(t, "the queue notice", noticeReads(r, conv, sessionQueuedNext))
			awaitKeptTry(t, r, conv)

			ctx := context.Background()
			rec, err := r.g.reg.Get(ctx, conv)
			if err != nil || rec == nil {
				t.Fatalf("the record of the waiting conversation: %v, %v", rec, err)
			}
			rec.ActiveTask = &ActiveTask{TaskID: "task-other-way", CorrelationID: "corr-other-way", SubmittedAt: time.Now()}
			if err := r.g.reg.Put(ctx, rec); err != nil {
				t.Fatal(err)
			}
			r.adapter.mu.Lock()
			r.adapter.failEdits = tc.failEdits
			r.adapter.mu.Unlock()
			free()
			waitFor(t, "the refusal of the retry", tc.refused(r, conv))
			waitFor(t, "the inbox worker ran the retry", func() bool {
				r.g.inbox.mu.Lock()
				defer r.g.inbox.mu.Unlock()
				_, running := r.g.inbox.m[conv]
				return !running
			})
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("%d spawns, want none: the retry met a running task", n)
			}
			if strings.Contains(r.logs.String(), "routing as steer") {
				t.Fatal("the retry of the click joined the running task as a steer")
			}
			if postedContaining(r, noticeOptionClickWhileRunning)() {
				t.Fatal("the conversation was told to click the option again; a click from the line has no buttons left")
			}
			if noticeNow(r, conv) == sessionQueuedStarting {
				t.Fatal("the queued notice says that a task follows; the running task is not the click's")
			}
		})
	}
}

// awaitKeptTry waits until the first try of conv's waiter is over. The park's
// own nudge sends the head of the line to try once; with no room that try is
// kept, and the conversation's inbox is idle again.
func awaitKeptTry(t *testing.T, r *rig, conv string) {
	t.Helper()
	waitFor(t, "the conversation's inbox idle, its first try kept", func() bool {
		r.g.inbox.mu.Lock()
		_, running := r.g.inbox.m[conv]
		r.g.inbox.mu.Unlock()
		r.g.capMu.Lock()
		defer r.g.capMu.Unlock()
		w, _ := r.g.capWaiterLocked(conv)
		return !running && w != nil && w.retry == 0
	})
}

// The word on a verified option click is held for routeTurn on the click's
// first pass only. Its retry from the session cap's line is told at once, as
// each other message is: a retry that goes back to its place in the line
// must not end with the word that the click does not go on.
func TestOnlyAnOptionClicksFirstPassHoldsItsWord(t *testing.T) {
	g := &Gateway{}
	click := InboundMessage{Conversation: "discord:g1/t-option-click-word", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	if g.heldOptionClickVerdict(click, true) == nil {
		t.Fatal("the first pass of a verified option click holds no word")
	}
	if g.heldOptionClickVerdict(click, false) != nil {
		t.Fatal("a click of a sender that is not verified holds a word")
	}
	retry := click
	retry.capRetry = 7
	if g.heldOptionClickVerdict(retry, true) != nil {
		t.Fatal("the retry of an option click from the line holds a word")
	}
	typed := click
	typed.Click = false
	if g.heldOptionClickVerdict(typed, true) != nil {
		t.Fatal("a typed option reply holds a word")
	}
}

// With room under the session cap an option click opens its turn: the task
// starts, and the adapter is told that the click goes on.
func TestAnOptionClickUnderTheSessionCapIsToldItGoesOn(t *testing.T) {
	r, spawn := startRigWithSpawnerCap(t, RouteSession, 1, nil)
	const conv = "slack:C1/1699.1"
	keepClickedReport(r, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-click", Text: clickTestReply, Click: true, Clicked: "1699.1"}
	waitFor(t, "the spawn of the click's turn", func() bool { return len(spawn.calls()) == 1 })
	r.awaitTask(t, spawn.calls()[0].Session)
	awaitVerdict(t, r, "m-click:true")
	if got := r.adapter.verifiedCalls(); slices.Contains(got, "m-click:false") {
		t.Fatalf("the adapter was told %q, want no word that the click does not go on", got)
	}
}

// awaitVerdict waits until the adapter was told call ("<message id>:<bool>").
// The gateway posts its refusal line first and gives the adapter its word
// right after, so a read of the adapter's calls waits for that word.
func awaitVerdict(t *testing.T, r *rig, call string) {
	t.Helper()
	waitFor(t, "the adapter's word "+call, func() bool { return slices.Contains(r.adapter.verifiedCalls(), call) })
}

package gateway

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// noReportThread is a thread-keyed conversation: the one kind of key that
// can hold a report kept as a message (relayedReport).
const noReportThread = "slack:C1/1699.1"

// optionClick is a click on an incident option of the message clicked, with
// the fixed option reply as its text.
func optionClick(conv, id, clicked string) InboundMessage {
	return InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: id, Text: clickTestReply, Click: true, Clicked: clicked}
}

// keepClickedReport keeps a report as the message that the tests' option
// click is made on ("1699.1"). On the session-pod route a click goes on only
// with it: with none kept the click is refused (unreportedOptionClick).
func keepClickedReport(r *rig, conv string) {
	r.g.reports.put(conv, "", "1699.1", clickTestFirstReport)
}

// inCapLine reports whether conv has a place in the session cap's line.
func inCapLine(r *rig, conv string) bool {
	r.g.capMu.Lock()
	defer r.g.capMu.Unlock()
	w, _ := r.g.capWaiterLocked(conv)
	return w != nil
}

// holdsCapSlot reports whether conv holds a slot of the session cap.
func holdsCapSlot(r *rig, conv string) bool {
	r.g.capMu.Lock()
	defer r.g.capMu.Unlock()
	_, held := r.g.capHolds[conv]
	return held
}

// An option click on the session-pod route, with no report kept as the
// clicked message, starts nothing: the conversation gets the one fixed
// line, the adapter is told that the click does not go on (so the clicked
// message keeps its buttons), no pod is spawned, the click takes no slot of
// the session cap and no place in its line, and the record holds no task.
// A report kept as ANOTHER message of the thread does not let the click
// through, and it stays kept. Catches: the click opening a turn that
// carries the fixed option reply alone; a lookup that reads the thread's
// newest report in place of the clicked message's.
func TestAnOptionClickOnTheSessionRouteWithNoKeptReportStartsNothing(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct {
		conv string
		text string
	}{
		"an option of several":         {conv: noReportThread, text: clickTestReply},
		"the single fix":               {conv: noReportThread, text: "apply"},
		"a key that names no thread":   {conv: "discord:g1/t-option-click-no-report", text: clickTestReply},
		"a second thread of the space": {conv: "slack:C1/1700.9", text: clickTestReply},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawnerRoute(t, RouteSession)
			r.g.reports.put(tc.conv, "", "1700.2", clickTestSecondReport)
			msg := optionClick(tc.conv, "m-click", "1699.1")
			msg.Text = tc.text
			r.adapter.inbox <- msg
			waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
			awaitVerdict(t, r, "m-click:false")
			if got, want := r.adapter.verifiedCalls(), []string{"m-click:false"}; !slices.Equal(got, want) {
				t.Fatalf("the adapter was told %q, want %q: the refused click does not go on", got, want)
			}
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("%d spawns, want none: the refused click opens no pod", n)
			}
			if started(r, tc.conv) {
				t.Fatal("the record holds a task; the refused click starts none")
			}
			if inCapLine(r, tc.conv) || queuedNoticeOf(r, tc.conv) != "" {
				t.Fatal("the refused click got a place in the session cap's line")
			}
			if holdsCapSlot(r, tc.conv) {
				t.Fatal("the refused click holds a slot of the session cap")
			}
			if postedContaining(r, noticeOptionClickWhileRunning)() {
				t.Fatal("the conversation was told that a task is running; none is")
			}
			if got := r.adapter.postTextsFor(tc.conv); len(got) != 1 {
				t.Fatalf("the conversation got %q, want the one refusal line alone", got)
			}
			if lib.ThreadKeyedConversation(tc.conv) {
				if got, _, ok := r.g.reports.latest(tc.conv); !ok || got.text != clickTestSecondReport {
					t.Fatalf("the thread's kept report after the refusal = %q %v, want it kept", got, ok)
				}
			}
		})
	}
}

// With the report kept as the clicked message, the same click on the
// session-pod route opens its turn: a pod is spawned, the turn carries that
// report, the adapter is told that the click goes on, and no refusal is
// posted. Catches: a refusal that does not read the report store, and so
// refuses each option click on the session route.
func TestAnOptionClickOnTheSessionRouteWithItsReportKeptOpensATurn(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.g.reports.put(noReportThread, "", "1699.1", clickTestFirstReport)
	r.g.reports.put(noReportThread, "", "1700.2", clickTestSecondReport)
	r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
	waitFor(t, "the spawn of the click's turn", func() bool { return len(spawn.calls()) == 1 })
	click := r.awaitTask(t, spawn.calls()[0].Session)
	if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || !found || got != (lib.PushedReport{Text: clickTestFirstReport}) {
		t.Fatalf("the click's turn carried %+v found=%v err=%v, want the report of the clicked message", got, found, err)
	}
	awaitVerdict(t, r, "m-click:true")
	if got := r.adapter.verifiedCalls(); slices.Contains(got, "m-click:false") {
		t.Fatalf("the adapter was told %q, want no word that the click does not go on", got)
	}
	if postedContaining(r, noticeOptionClickNoReport)() {
		t.Fatal("a click whose report is kept was refused as one with none")
	}
}

// A task runs on the session-routed thread, and an option click with no
// kept report comes: the conversation gets the no-report line, not the
// running-task line, whose "click the option again" would be refused the
// same way once the task has ended. Nothing joins the running task. Catches:
// the running-task refusal decided ahead of the no-report refusal.
func TestAnOptionClickWithNoKeptReportWhileATaskRunsGetsTheNoReportLine(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	say(r, noReportThread, "m-typed", "why is checkout down?")
	waitFor(t, "the spawn of the typed turn", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	origin := r.awaitTask(t, session)

	r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
	awaitVerdict(t, r, "m-click:false")
	if postedContaining(r, noticeOptionClickWhileRunning)() {
		t.Fatal("the conversation was told to click the option again; that click would be refused too")
	}
	if steersInto(t, r, session, origin) {
		t.Fatal("the option click was steered into the running task")
	}
	if got, want := r.adapter.verifiedCalls(), []string{"m-typed:true", "m-click:false"}; !slices.Equal(got, want) {
		t.Fatalf("the adapter was told %q, want %q", got, want)
	}
	if n := len(spawn.calls()); n != 1 {
		t.Fatalf("%d spawns, want the typed turn alone", n)
	}
}

// The session cap is full. An option click with no kept report is refused
// with the no-report line ahead of the cap: it gets no queued notice and no
// place in the line, on a conversation with no turn and on one whose turn
// waits in the line. The waiting turn starts as it would have. Catches: the
// no-report refusal decided behind the session cap, which would queue a
// click that can never carry its report.
func TestAnOptionClickWithNoKeptReportIsRefusedAheadOfTheSessionCap(t *testing.T) {
	t.Run("a conversation with no turn", func(t *testing.T) {
		r, spawn, _ := queueRig(t, 1)
		r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
		waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
		awaitVerdict(t, r, "m-click:false")
		if inCapLine(r, noReportThread) || queuedNoticeOf(r, noReportThread) != "" {
			t.Fatal("the refused click got a place in the session cap's line")
		}
		if n := len(spawn.calls()); n != 0 {
			t.Fatalf("%d spawns, want none", n)
		}
	})
	t.Run("a conversation whose turn waits in the line", func(t *testing.T) {
		r, spawn, free := queueRig(t, 1)
		say(r, noReportThread, "m1", "check the fleet")
		waitFor(t, "the queue notice", noticeReads(r, noReportThread, sessionQueuedNext))
		r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
		waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
		awaitVerdict(t, r, "m-click:false")
		if postedContaining(r, noticeOptionClickWhileRunning)() {
			t.Fatal("the conversation was told to click the option again; that click would be refused too")
		}
		if n := followUpsOf(r, noReportThread); n != 0 {
			t.Fatalf("%d messages wait behind the parked turn, want none: the option click is not queued", n)
		}
		free()
		waitFor(t, "the spawn of the waiting turn", func() bool { return len(spawn.calls()) == 1 })
		session := spawn.calls()[0].Session
		origin := r.awaitTask(t, session)
		if steersInto(t, r, session, origin) {
			t.Fatal("the option click reached the task the waiting turn started")
		}
	})
}

// On the platform route an option click with no kept report goes on, also
// on a gateway that can spawn session pods: its turn opens on the platform
// subject with no relayed report (the executor there has its own lookup),
// the adapter is told that the click goes on, and no refusal is posted.
// Catches: a refusal on each gateway with a spawner, whatever the route of
// the conversation and of the install.
func TestAnOptionClickOnThePlatformRouteWithNoKeptReportGoesOn(t *testing.T) {
	t.Parallel()
	for name, start := range map[string]func(t *testing.T) (*rig, *fakeSpawner){
		"no spawner":                         func(t *testing.T) (*rig, *fakeSpawner) { return startRig(t), nil },
		"a spawner, the default is platform": startRigWithSpawner,
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn := start(t)
			seen := map[string]bool{}
			r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
			click := nextOpeningTurn(t, r, seen, "the turn of the click")
			if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || found {
				t.Fatalf("the click carried %+v found=%v err=%v, want no relayed report", got, found, err)
			}
			awaitVerdict(t, r, "m-click:true")
			if got, want := r.adapter.verifiedCalls(), []string{"m-click:true"}; !slices.Equal(got, want) {
				t.Fatalf("the adapter was told %q, want %q", got, want)
			}
			if postedContaining(r, noticeOptionClickNoReport)() {
				t.Fatal("a click on the platform route was refused for its report")
			}
			if spawn != nil && len(spawn.calls()) != 0 {
				t.Fatalf("%d spawns, want none: the turn is the platform's", len(spawn.calls()))
			}
		})
	}
}

// The refusal is for a click whose text is a fixed option reply alone. A
// typed option reply, another button's click, and a click whose reply only
// looks like one open a turn on the session-pod route as each message
// does, with no kept report, and the adapter is told each goes on.
// Catches: a refusal keyed on the text alone, or on the click alone.
func TestOnlyAnOptionClickIsRefusedForItsReportOnTheSessionRoute(t *testing.T) {
	t.Parallel()
	for name, msg := range map[string]InboundMessage{
		"a typed option reply":           {Text: clickTestReply},
		"a typed single fix":             {Text: "apply"},
		"another button's click":         {Text: "Look at the first one: prod-eu", Click: true, Clicked: "1700.2"},
		"a click with words after it":    {Text: clickTestReply + ": Restore the secret", Click: true, Clicked: "1699.1"},
		"a click in another letter case": {Text: "apply option b", Click: true, Clicked: "1699.1"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawnerRoute(t, RouteSession)
			msg.Conversation, msg.Kind, msg.AuthorID, msg.MessageID = noReportThread, "group", "1001", "m-next"
			r.adapter.inbox <- msg
			waitFor(t, "the spawn of the message's turn", func() bool { return len(spawn.calls()) == 1 })
			r.awaitTask(t, spawn.calls()[0].Session)
			if postedContaining(r, noticeOptionClickNoReport)() {
				t.Fatal("a message that is no option click was refused as one")
			}
			if got, want := r.adapter.verifiedCalls(), []string{"m-next:true"}; !slices.Equal(got, want) {
				t.Fatalf("the adapter was told %q, want %q", got, want)
			}
		})
	}
}

// A record minted before the install's default route became the session
// route is still a fixed-route record, and the turn that an option click
// opens on it would move it to a session pod. With no kept report the click
// is refused before that move: no pod, the record stays as it was. With the
// report kept as the clicked message the click goes on, the record moves to
// the session route, and the turn carries the report. Catches: a refusal
// that reads the record's route alone, and lets the click of a pre-flip
// record through to a session pod with no report.
func TestAnOptionClickOnAPreFlipRecordIsRefusedForItsReport(t *testing.T) {
	t.Parallel()
	preFlip := func(t *testing.T, r *rig) {
		t.Helper()
		rec := &SessionRecord{Key: noReportThread, ContextID: "ctx-pre-flip", Kind: "group", Addressee: "platform"}
		if err := r.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
	}
	t.Run("no kept report", func(t *testing.T) {
		t.Parallel()
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		preFlip(t, r)
		r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
		waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
		awaitVerdict(t, r, "m-click:false")
		if n := len(spawn.calls()); n != 0 {
			t.Fatalf("%d spawns, want none: the refused click opens no pod", n)
		}
		rec, err := r.g.reg.Get(context.Background(), noReportThread)
		if err != nil || rec == nil {
			t.Fatalf("the record after the refusal: %v, %v", rec, err)
		}
		if rec.SessionRouted || rec.ActiveTask != nil {
			t.Fatalf("the record after the refusal is session-routed=%v with task %v, want it as before", rec.SessionRouted, rec.ActiveTask)
		}
	})
	t.Run("the report kept as the clicked message", func(t *testing.T) {
		t.Parallel()
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		preFlip(t, r)
		r.g.reports.put(noReportThread, "", "1699.1", clickTestFirstReport)
		r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
		waitFor(t, "the spawn of the click's turn", func() bool { return len(spawn.calls()) == 1 })
		click := r.awaitTask(t, spawn.calls()[0].Session)
		if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || !found || got != (lib.PushedReport{Text: clickTestFirstReport}) {
			t.Fatalf("the click's turn carried %+v found=%v err=%v, want the report of the clicked message", got, found, err)
		}
		awaitVerdict(t, r, "m-click:true")
		waitForRecord(t, r, noReportThread, "the record on the session route", func(rec *SessionRecord) bool { return rec.SessionRouted })
		if postedContaining(r, noticeOptionClickNoReport)() {
			t.Fatal("a click whose report is kept was refused as one with none")
		}
	})
}

// A thread that the `/session` command moved to the session-pod route, on
// an install whose default route is the platform's: an option click with no
// kept report is refused there. After `/session off` the same click goes on
// to the platform. Catches: a refusal that reads the install's default
// route alone, and misses a thread that a person moved.
func TestAnOptionClickOnAThreadMovedBySessionCommandIsRefusedForItsReport(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	sessionRigTurn(r, noReportThread, "m-on", "/session")
	waitFor(t, "the ack of the route", postedContaining(r, "session route on"))
	r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport))
	awaitVerdict(t, r, "m-click:false")
	if n := len(spawn.calls()); n != 0 {
		t.Fatalf("%d spawns, want none: the refused click opens no pod", n)
	}

	sessionRigTurn(r, noReportThread, "m-off", "/session off")
	waitFor(t, "the ack of the way back", postedContaining(r, "session route off"))
	seen := map[string]bool{}
	r.adapter.inbox <- optionClick(noReportThread, "m-again", "1699.1")
	again := nextOpeningTurn(t, r, seen, "the turn of the click on the platform route")
	if got, found, err := lib.PushedReportOf(messageParts(t, again)); err != nil || found {
		t.Fatalf("the click carried %+v found=%v err=%v, want no relayed report", got, found, err)
	}
	awaitVerdict(t, r, "m-again:true")
	if n := len(spawn.calls()); n != 0 {
		t.Fatalf("%d spawns, want none: the turn is the platform's", n)
	}
}

// A retry from the session cap's line whose waiter has left the line is
// dropped, not answered: the turn it carries was taken out of the line (a
// stop), so the conversation is not told that a click was not started. The
// guard holds for a click with no kept report too. The same click with no
// retry number is the control: it gets the refusal line. Catches: the
// no-report refusal decided for a stale retry, which would post a line for
// a click that a stop had already ended.
func TestAStaleRetryOfAnOptionClickWithNoKeptReportIsDroppedWithNoRefusal(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	route := func(msg InboundMessage) {
		l := r.g.lockSession(msg.Conversation)
		l.Lock()
		defer l.Unlock()
		r.g.routeTurn(context.Background(), msg, "slack", "test:bnaylor")
	}
	stale := optionClick(noReportThread, "m-retry", "1699.1")
	stale.capRetry = 7
	route(stale)
	if !strings.Contains(r.logs.String(), "dropped a queued turn's retry") {
		t.Fatal("the stale retry was not dropped as one whose waiter has left the line")
	}
	if postedContaining(r, noticeOptionClickNoReport)() {
		t.Fatal("the conversation was told that the click was not started; its waiter had left the line")
	}

	route(optionClick(noReportThread, "m-click", "1699.1"))
	if !postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport)() {
		t.Fatal("the control click, with no retry number, got no refusal line")
	}
	if n := len(spawn.calls()); n != 0 {
		t.Fatalf("%d spawns, want none", n)
	}
}

// An option click with its report kept waits in the session cap's line, and
// the report is forgotten before a slot frees. The click's own retry, whose
// place in the line still stands, is then refused as a first click is: no
// pod, and the conversation leaves the line, so the line does not stall
// behind it. The click has its queued notice, so the refusal is said there,
// with the words of the first click's line, and the thread gets no second
// line; a post carries it only when the edit of the notice fails. With a
// task running in the conversation by then, the notice still carries the
// refusal: it does not say that a task follows, and it does not name the
// reply to type once the task has finished. Catches: a retry read as exempt
// from the refusal, which would start a session turn that carries no
// report; a refusal posted beside the notice, two lines for one click; a
// notice left to the default path ("something went wrong", "the task
// follows").
func TestARetryOfAnOptionClickWhoseReportIsNoLongerKeptIsRefused(t *testing.T) {
	cases := map[string]struct {
		failEdits   int
		taskRunning bool
		refused     func(r *rig) func() bool
	}{
		"the queued notice carries the refusal": {
			refused: func(r *rig) func() bool { return noticeReads(r, noReportThread, sessionQueuedNoReport) },
		},
		"a task runs in the conversation by then": {
			taskRunning: true,
			refused:     func(r *rig) func() bool { return noticeReads(r, noReportThread, sessionQueuedNoReport) },
		},
		"the edit of the notice fails and a post carries it": {
			failEdits: 1,
			refused:   func(r *rig) func() bool { return postedContaining(r, sessionQueueNoReportNotice) },
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn, free := queueRig(t, 1)
			r.g.capPollOverride.Store(int64(time.Hour))
			r.g.kickCapQueue()
			keepClickedReport(r, noReportThread)
			r.adapter.inbox <- optionClick(noReportThread, "m-click", "1699.1")
			waitFor(t, "the queue notice", noticeReads(r, noReportThread, sessionQueuedNext))
			awaitVerdict(t, r, "m-click:true")
			awaitKeptTry(t, r, noReportThread)

			if tc.taskRunning {
				ctx := context.Background()
				rec, err := r.g.reg.Get(ctx, noReportThread)
				if err != nil || rec == nil {
					t.Fatalf("the record of the waiting conversation: %v, %v", rec, err)
				}
				rec.ActiveTask = &ActiveTask{TaskID: "task-other-way", CorrelationID: "corr-other-way", SubmittedAt: time.Now()}
				if err := r.g.reg.Put(ctx, rec); err != nil {
					t.Fatal(err)
				}
			}
			r.g.reports.forget(noReportThread)
			r.adapter.mu.Lock()
			r.adapter.failEdits = tc.failEdits
			r.adapter.mu.Unlock()
			postsBefore := len(r.adapter.postTexts())
			free()
			waitFor(t, "the refusal of the retry", tc.refused(r))
			waitFor(t, "the conversation out of the line", func() bool { return !inCapLine(r, noReportThread) })
			waitFor(t, "the inbox worker ran the retry", func() bool {
				r.g.inbox.mu.Lock()
				defer r.g.inbox.mu.Unlock()
				_, running := r.g.inbox.m[noReportThread]
				return !running
			})
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("%d spawns, want none: the retry carries no report", n)
			}
			if !tc.taskRunning && started(r, noReportThread) {
				t.Fatal("the record holds a task; the refused retry starts none")
			}
			if strings.Contains(r.logs.String(), "routing as steer") {
				t.Fatal("the retry of the click joined the running task as a steer")
			}
			if postedContaining(r, noticeTurnNotStarted+noticeOptionClickNoReport)() {
				t.Fatal("the thread got the line of a first click beside the queued notice: two lines for one click")
			}
			if postedContaining(r, noticeOptionClickWhileRunning)() {
				t.Fatal("the conversation was told to click the option again; a click from the line has no buttons left")
			}
			wantPosts := postsBefore
			if tc.failEdits > 0 {
				wantPosts++
			}
			if got := len(r.adapter.postTexts()); got != wantPosts {
				t.Fatalf("%d posts after the retry, want %d: %q", got, wantPosts, r.adapter.postTexts())
			}
			if got := noticeNow(r, noReportThread); tc.failEdits == 0 && got != sessionQueuedNoReport {
				t.Fatalf("the queued notice ends as %q, want %q", got, sessionQueuedNoReport)
			}
		})
	}
}

// The two route reads of the refusal, with no bus: a session-routed record
// opens on a session pod on each gateway; a fixed-route record opens there
// only on a gateway that can spawn and whose default route is the session
// route. Catches: a route read that forgets one of the two conditions of
// the pre-flip move (routeTurn).
func TestOpensOnSessionRoute(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct {
		routed   bool
		spawner  bool
		fallback string
		want     bool
	}{
		"session-routed, no spawner, default platform": {routed: true, fallback: "platform", want: true},
		"session-routed, a spawner, default session":   {routed: true, spawner: true, fallback: RouteSession, want: true},
		"fixed route, a spawner, default session":      {spawner: true, fallback: RouteSession, want: true},
		"fixed route, a spawner, default platform":     {spawner: true, fallback: "platform"},
		"fixed route, no spawner, default session":     {fallback: RouteSession},
		"fixed route, no spawner, default platform":    {fallback: "platform"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			g := &Gateway{cfg: &Config{DefaultAddressee: tc.fallback}}
			if tc.spawner {
				g.spawner = &fakeSpawner{}
			}
			if got := g.opensOnSessionRoute(&SessionRecord{SessionRouted: tc.routed}); got != tc.want {
				t.Fatalf("opensOnSessionRoute = %v, want %v", got, tc.want)
			}
		})
	}
}

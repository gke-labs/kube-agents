package gateway

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The thread and the two posts of the tests of a click held to its thread's
// newest report: the first report was posted as heldFirstPost, the second,
// the newest, as heldSecondPost.
const (
	heldThread     = "slack:C1/1699.1"
	heldFirstPost  = "1700.1"
	heldSecondPost = "1700.2"
)

// heldOptionClick is an option click on the message clicked that carries the
// mark of a card held to its thread's newest report, as an adapter reads it
// from the clicked button (InboundMessage.NewestOnly).
func heldOptionClick(conv, id, clicked string) InboundMessage {
	msg := optionClick(conv, id, clicked)
	msg.NewestOnly = true
	return msg
}

// keepTwoReports posts two reports into heldThread, each as its own message.
func keepTwoReports(r *rig) {
	r.g.reports.put(heldThread, "", heldFirstPost, clickTestFirstReport)
	r.g.reports.put(heldThread, "", heldSecondPost, clickTestSecondReport)
}

// platformTurns is the number of turns that opened on the platform subject.
func platformTurns(t *testing.T, r *rig) int {
	t.Helper()
	n := 0
	for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
		if e.Kind == lib.KindMessage {
			n++
		}
	}
	return n
}

// heldLines reports whether the conversation got one of the two lines of a
// refused held click.
func heldLines(r *rig) bool {
	return postedContaining(r, noticeOptionClickNewerReport)() || postedContaining(r, noticeOptionClickCardUntied)()
}

// refusals is the number of posts in conv that say that a turn was not
// started.
func refusals(r *rig, conv string) int {
	n := 0
	for _, text := range r.adapter.postTextsFor(conv) {
		if strings.Contains(text, noticeTurnNotStarted) {
			n++
		}
	}
	return n
}

// The two fixed lines are the words that the design fixed, behind the start
// of each refused turn, and behind the two leads of a retry from the session
// cap's line. The two leads have one source each, and the two texts of the
// no-report refusal that are built from them are, byte for byte, the texts
// from before the leads had a name. Catches: a change of a word of a line
// that a person reads in chat; a lead that changes a text of today.
func TestTheTwoLinesOfAHeldClick(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct{ got, want string }{
		"the line of a newer report": {noticeTurnNotStarted + noticeOptionClickNewerReport,
			"⚠️ not started: the card you clicked is from an earlier report and a newer report is in this thread; use the buttons of the newest report, or say what to apply in your own words"},
		"the line of a card tied to no report": {noticeTurnNotStarted + noticeOptionClickCardUntied,
			"⚠️ not started: the card you clicked can no longer be acted on; say what to apply in your own words"},
		"the first line on the queued notice of a retry": {sessionQueuedLead + noticeOptionClickNewerReport,
			"🚦 **not started** — the card you clicked is from an earlier report and a newer report is in this thread; use the buttons of the newest report, or say what to apply in your own words"},
		"the second line on the queued notice of a retry": {sessionQueuedLead + noticeOptionClickCardUntied,
			"🚦 **not started** — the card you clicked can no longer be acted on; say what to apply in your own words"},
		"the first line in the post of a retry": {sessionQueueLead + noticeOptionClickNewerReport,
			"🚦 not started: the card you clicked is from an earlier report and a newer report is in this thread; use the buttons of the newest report, or say what to apply in your own words"},
		"the second line in the post of a retry": {sessionQueueLead + noticeOptionClickCardUntied,
			"🚦 not started: the card you clicked can no longer be acted on; say what to apply in your own words"},
		"the no-report refusal on the queued notice, a text of today": {sessionQueuedNoReport,
			"🚦 **not started** — this button does not work in this thread; say what to apply in your own words"},
		"the no-report refusal in the post of a retry, a text of today": {sessionQueueNoReportNotice,
			"🚦 not started: this button does not work in this thread; say what to apply in your own words"},
	} {
		if tc.got != tc.want {
			t.Errorf("%s = %q, want %q", name, tc.got, tc.want)
		}
	}
}

// Two reports post into one thread. A marked click on the FIRST post starts
// nothing: the thread gets the one line of a newer report, the adapter is
// told that the click does not go on (so the card keeps its buttons), no
// turn opens, and both reports stay kept. A marked click on the SECOND post
// opens its turn, which carries the second report. Catches: a rule that lets
// the click on an older card start a turn; a rule that refuses the click on
// the newest card; a refusal that forgets a kept report.
func TestAHeldClickOnAnOlderCardStartsNothingAndOnTheNewestCardOpensItsTurn(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	keepTwoReports(r)

	r.adapter.inbox <- heldOptionClick(heldThread, "m-old", heldFirstPost)
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNewerReport))
	awaitVerdict(t, r, "m-old:false")
	if got, want := r.adapter.verifiedCalls(), []string{"m-old:false"}; !slices.Equal(got, want) {
		t.Fatalf("the adapter was told %q, want %q: the refused click does not go on", got, want)
	}
	if n := platformTurns(t, r); n != 0 || started(r, heldThread) {
		t.Fatalf("%d turns opened and started=%v, want none: the click on the older card starts nothing", n, started(r, heldThread))
	}
	if got, want := r.adapter.postTextsFor(heldThread), []string{noticeTurnNotStarted + noticeOptionClickNewerReport}; !slices.Equal(got, want) {
		t.Fatalf("the thread got %q, want the one line %q", got, want)
	}
	for post, report := range map[string]string{heldFirstPost: clickTestFirstReport, heldSecondPost: clickTestSecondReport} {
		if got, _, ok := r.g.reports.byMessage(heldThread, post); !ok || got.text != report {
			t.Fatalf("the report kept as %s after the refusal = %q %v, want it kept", post, got, ok)
		}
	}

	seen := map[string]bool{}
	r.adapter.inbox <- heldOptionClick(heldThread, "m-new", heldSecondPost)
	click := nextOpeningTurn(t, r, seen, "the turn of the click on the newest card")
	if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || !found || got != (lib.PushedReport{Text: clickTestSecondReport}) {
		t.Fatalf("the click's turn carried %+v found=%v err=%v, want the newest report", got, found, err)
	}
	awaitVerdict(t, r, "m-new:true")
	if postedContaining(r, noticeOptionClickCardUntied)() || refusals(r, heldThread) != 1 {
		t.Fatalf("the thread got %q, want no second refusal line", r.adapter.postTextsFor(heldThread))
	}
}

// The same two posts, and then the gateway restarts: its memory holds no
// report, and the thread's stored row, which names the post of the newest
// report, decides. The marked click on the FIRST post gets the line of a
// newer report and starts nothing. The marked click on the SECOND post opens
// its turn, with no report from the gateway (the executor of the platform
// route has its own lookup, and the row says that the thread's newest report
// is the one of the clicked card). Catches: a rule that reads memory alone,
// which after a restart lets a click on an older card through to the
// thread's newest report; a row that does not name its post.
func TestAfterARestartTheStoredRowDecidesAHeldClick(t *testing.T) {
	t.Parallel()
	first, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	keepTwoReports(first)
	r, _ := restartRig(t, first)
	if _, _, ok := r.g.reports.latest(heldThread); ok {
		t.Fatal("the restarted gateway holds a report in memory; the test wants the row alone")
	}

	r.adapter.inbox <- heldOptionClick(heldThread, "m-old", heldFirstPost)
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNewerReport))
	awaitVerdict(t, r, "m-old:false")
	if n := platformTurns(t, r); n != 0 || started(r, heldThread) {
		t.Fatalf("%d turns opened and started=%v, want none", n, started(r, heldThread))
	}
	if postedContaining(r, noticeOptionClickCardUntied)() {
		t.Fatal("the click on the older card got the line of a card tied to no report; the row names a newer post")
	}

	seen := map[string]bool{}
	r.adapter.inbox <- heldOptionClick(heldThread, "m-new", heldSecondPost)
	click := nextOpeningTurn(t, r, seen, "the turn of the click on the newest card")
	if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || found {
		t.Fatalf("the click's turn carried %+v found=%v err=%v, want no report from the gateway", got, found, err)
	}
	awaitVerdict(t, r, "m-new:true")
	if got := r.adapter.postTextsFor(heldThread); refusals(r, heldThread) != 1 {
		t.Fatalf("the thread got %q, want the one refusal of the first click alone", got)
	}
}

// The gateway keeps one report, writes its row to the real bucket, and then
// forgets the report (as after a typed turn carried it), with no restart.
// The note of the newest kept report has the post time of that same report,
// and the row has that time after its trip through the bucket. The marked
// click on the card opens its turn: the row's own report is not a later
// one. Catches: a note that reads as later than the row of the same report
// (a post time that loses precision in the stored row), which refuses each
// click on the newest card once the memory has forgotten it.
func TestAHeldClickOnTheNewestCardAfterTheMemoryForgotItOpensItsTurn(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	r.g.reports.put(heldThread, "", heldFirstPost, clickTestFirstReport)
	r.g.reports.forget(heldThread)
	seen := map[string]bool{}
	r.adapter.inbox <- heldOptionClick(heldThread, "m-click", heldFirstPost)
	nextOpeningTurn(t, r, seen, "the turn of the click on the newest card")
	awaitVerdict(t, r, "m-click:true")
	if heldLines(r) {
		t.Fatalf("the click on the newest card was refused: %q", r.adapter.postTextsFor(heldThread))
	}
}

// A marked click with no report kept as its message and NO stored row for
// its thread starts nothing and gets the line of a card tied to no report:
// each card that is older than the life of a row, and sooner after a failed
// write. Catches: a rule that lets a click that it can tie to no report go
// on, to the newest report that the executor's own lookup finds.
func TestAHeldClickWithNoKeptReportAndNoRowStartsNothing(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	r.adapter.inbox <- heldOptionClick(heldThread, "m-click", heldFirstPost)
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickCardUntied))
	awaitVerdict(t, r, "m-click:false")
	if n := platformTurns(t, r); n != 0 || started(r, heldThread) {
		t.Fatalf("%d turns opened and started=%v, want none", n, started(r, heldThread))
	}
	if got, want := r.adapter.postTextsFor(heldThread), []string{noticeTurnNotStarted + noticeOptionClickCardUntied}; !slices.Equal(got, want) {
		t.Fatalf("the thread got %q, want the one line %q", got, want)
	}
}

// A marked click with no report kept as its message and a stored row that
// names NO post (a row that a gateway wrote before the row had the field)
// starts nothing and gets the line of a card tied to no report. Catches: a
// rule that reads a row with no id as the row of the clicked card, or as the
// row of another card.
func TestAHeldClickWithARowThatNamesNoPostStartsNothing(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	addr, ok := lib.ReportThreadAddress(heldThread)
	if !ok {
		t.Fatalf("%s has no thread address", heldThread)
	}
	seedReportRow(t, reportKV(t, r), lib.ReportRecord{Text: clickTestFirstReport, Source: lib.ReportSourceRelay,
		PostedAt: time.Now(), Conversation: heldThread, ChatID: addr.ChatID, ThreadID: addr.ThreadID})

	r.adapter.inbox <- heldOptionClick(heldThread, "m-click", heldFirstPost)
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickCardUntied))
	awaitVerdict(t, r, "m-click:false")
	if n := platformTurns(t, r); n != 0 || started(r, heldThread) {
		t.Fatalf("%d turns opened and started=%v, want none", n, started(r, heldThread))
	}
	if postedContaining(r, noticeOptionClickNewerReport)() {
		t.Fatal("the click got the line of a newer report; the row names no post, so the gateway cannot tell")
	}
}

// The pass-through: a click with NO mark is not touched. On the first post
// of a thread with a newer report, with the reports in memory, with the row
// alone after a restart, and with no row at all, it opens its turn as
// before the rule existed, and the thread gets neither line. With the
// reports in memory the turn carries the report of the clicked message, the
// rule of each click. Catches: a rule that reads a click with no mark, which
// would change each card that the gateway draws today.
func TestAClickWithNoMarkIsNotHeldToTheNewestReport(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct {
		keep    bool
		restart bool
		carried string
	}{
		"the reports in memory":           {keep: true, carried: clickTestFirstReport},
		"the row alone, after a restart":  {keep: true, restart: true},
		"no report kept and no row":       {},
		"no row, after a restart as well": {restart: true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
			if tc.keep {
				keepTwoReports(r)
			}
			if tc.restart {
				r, _ = restartRig(t, r)
			}
			seen := map[string]bool{}
			r.adapter.inbox <- optionClick(heldThread, "m-click", heldFirstPost)
			click := nextOpeningTurn(t, r, seen, "the turn of the click with no mark")
			got, found, err := lib.PushedReportOf(messageParts(t, click))
			if err != nil || found != (tc.carried != "") || got.Text != tc.carried {
				t.Fatalf("the click's turn carried %+v found=%v err=%v, want %q", got, found, err, tc.carried)
			}
			awaitVerdict(t, r, "m-click:true")
			if got, want := r.adapter.verifiedCalls(), []string{"m-click:true"}; !slices.Equal(got, want) {
				t.Fatalf("the adapter was told %q, want %q", got, want)
			}
			if heldLines(r) {
				t.Fatalf("a click with no mark got a line of a held click: %q", r.adapter.postTextsFor(heldThread))
			}
		})
	}
}

// The mark holds an OPTION click alone. A typed option reply and a click of
// another button that carry the mark (a forged payload; no adapter sets it
// on a typed message) open their turns as before. Catches: a rule keyed on
// the mark alone, which would refuse a message that the word to the adapter
// is not held for.
func TestOnlyAnOptionClickIsHeldToTheNewestReport(t *testing.T) {
	t.Parallel()
	for name, msg := range map[string]InboundMessage{
		"a typed option reply":   {Text: clickTestReply, NewestOnly: true},
		"another button's click": {Text: "Look at the first one: prod-eu", Click: true, Clicked: heldFirstPost, NewestOnly: true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
			keepTwoReports(r)
			msg.Conversation, msg.Kind, msg.AuthorID, msg.MessageID = heldThread, "group", "1001", "m-next"
			seen := map[string]bool{}
			r.adapter.inbox <- msg
			nextOpeningTurn(t, r, seen, "the turn of the message")
			if heldLines(r) {
				t.Fatalf("a message that is no option click got a line of a held click: %q", r.adapter.postTextsFor(heldThread))
			}
		})
	}
}

// A task runs in the thread, and a marked click on the older card comes: the
// thread gets the line of a newer report, not the running-task line, whose
// "click the option again" would be refused the same way once the task has
// ended. Nothing joins the running task. Catches: the running-task refusal
// decided ahead of the refusal of a held click.
func TestAHeldClickOnAnOlderCardWhileATaskRunsGetsTheLineOfANewerReport(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	seen := map[string]bool{}
	say(r, heldThread, "m-typed", "why is checkout down?")
	origin := nextOpeningTurn(t, r, seen, "the typed turn")
	keepTwoReports(r)

	r.adapter.inbox <- heldOptionClick(heldThread, "m-old", heldFirstPost)
	waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNewerReport))
	awaitVerdict(t, r, "m-old:false")
	if postedContaining(r, noticeOptionClickWhileRunning)() {
		t.Fatal("the thread was told to click the option again; that click would be refused too")
	}
	if steersInto(t, r, "platform", origin) {
		t.Fatal("the held click was steered into the running task")
	}
}

// On the session-pod route the refusal of a held click is decided ahead of
// the refusal for a click with no kept report, and a click that passes it
// takes the rule of each click there. With no report kept and no row, the
// marked click gets the line of a card tied to no report, not the line of
// the no-report refusal, and no pod is spawned. With two reports kept,
// the marked click on the older card gets the line of a newer report and
// spawns no pod, and the marked click on the newest card opens its turn on
// a pod with the newest report. Catches: the no-report refusal decided ahead
// of the refusal of a held click; a rule that holds on the platform route
// alone.
func TestAHeldClickOnTheSessionRoute(t *testing.T) {
	t.Parallel()
	t.Run("no report kept and no row", func(t *testing.T) {
		t.Parallel()
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		r.adapter.inbox <- heldOptionClick(heldThread, "m-click", heldFirstPost)
		waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickCardUntied))
		awaitVerdict(t, r, "m-click:false")
		if postedContaining(r, noticeOptionClickNoReport)() {
			t.Fatal("the thread got the no-report line; the click is held to the newest report first")
		}
		if n := len(spawn.calls()); n != 0 {
			t.Fatalf("%d spawns, want none", n)
		}
	})
	t.Run("two reports kept", func(t *testing.T) {
		t.Parallel()
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		keepTwoReports(r)
		r.adapter.inbox <- heldOptionClick(heldThread, "m-old", heldFirstPost)
		waitFor(t, "the refusal", postedContaining(r, noticeTurnNotStarted+noticeOptionClickNewerReport))
		awaitVerdict(t, r, "m-old:false")
		if n := len(spawn.calls()); n != 0 || inCapLine(r, heldThread) || holdsCapSlot(r, heldThread) {
			t.Fatalf("%d spawns, in the line=%v, a slot=%v; the refused click takes none", n, inCapLine(r, heldThread), holdsCapSlot(r, heldThread))
		}

		r.adapter.inbox <- heldOptionClick(heldThread, "m-new", heldSecondPost)
		waitFor(t, "the spawn of the click's turn", func() bool { return len(spawn.calls()) == 1 })
		click := r.awaitTask(t, spawn.calls()[0].Session)
		if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || !found || got != (lib.PushedReport{Text: clickTestSecondReport}) {
			t.Fatalf("the click's turn carried %+v found=%v err=%v, want the newest report", got, found, err)
		}
		awaitVerdict(t, r, "m-new:true")
	})
}

// A retry from the session cap's line whose waiter has left the line is
// dropped, not answered, also when it carries the mark: the conversation is
// not told that a click was not started. The same click with no retry number
// is the control. Catches: the refusal of a held click decided for a stale
// retry, which would post a line for a click that a stop had already ended.
func TestAStaleRetryOfAHeldClickIsDroppedWithNoRefusal(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerRoute(t, RouteSession)
	route := func(msg InboundMessage) {
		l := r.g.lockSession(msg.Conversation)
		l.Lock()
		defer l.Unlock()
		r.g.routeTurn(context.Background(), msg, "slack", "test:member")
	}
	stale := heldOptionClick(heldThread, "m-retry", heldFirstPost)
	stale.capRetry = 7
	route(stale)
	if !strings.Contains(r.logs.String(), "dropped a queued turn's retry") {
		t.Fatal("the stale retry was not dropped as one whose waiter has left the line")
	}
	if heldLines(r) {
		t.Fatal("the conversation was told that the click was not started; its waiter had left the line")
	}
	route(heldOptionClick(heldThread, "m-click", heldFirstPost))
	if !postedContaining(r, noticeTurnNotStarted+noticeOptionClickCardUntied)() {
		t.Fatal("the control click, with no retry number, got no refusal line")
	}
}

// A marked click on the newest card waits in the session cap's line, and its
// card stops being the post of the thread's newest report before a slot
// frees: a newer report posts into the thread (the first line), or the
// gateway loses each record of the card's report, the memory entry and the
// row (the second line). The click's own retry is then refused as a first
// click is: no pod, and the conversation leaves the line. The click has its
// queued notice, so the refusal is said there, with the words of the first
// click's line behind the lead of the notice, and the thread gets no second
// line; a post carries the words, behind the lead of a post, only when the
// edit of the notice fails. Catches: a retry read as exempt from the rule,
// which would start the turn of an older card; a refusal posted beside the
// notice, two lines for one click; a notice left to the default path
// ("something went wrong"); one of the two lines lost on one of the two
// forms.
func TestARetryOfAHeldClickWhoseCardIsNoLongerTheNewestIsRefused(t *testing.T) {
	// newer posts a newer report into the thread; lost drops the report of
	// the clicked card from the memory and from the bucket.
	newer := func(_ *testing.T, r *rig) {
		r.g.reports.put(heldThread, "", heldSecondPost, clickTestSecondReport)
	}
	lost := func(t *testing.T, r *rig) {
		t.Helper()
		r.g.reports.forget(heldThread)
		addr, ok := lib.ReportThreadAddress(heldThread)
		if !ok {
			t.Fatalf("%s has no thread address", heldThread)
		}
		if err := reportKV(t, r).Delete(context.Background(), addr.Key()); err != nil {
			t.Fatal(err)
		}
	}
	cases := map[string]struct {
		failEdits int
		while     func(t *testing.T, r *rig)
		words     string
	}{
		"a newer report: the queued notice carries the first line": {
			while: newer, words: noticeOptionClickNewerReport,
		},
		"a newer report: the edit of the notice fails and a post carries the first line": {
			failEdits: 1, while: newer, words: noticeOptionClickNewerReport,
		},
		"no record of the report: the queued notice carries the second line": {
			while: lost, words: noticeOptionClickCardUntied,
		},
		"no record of the report: the edit of the notice fails and a post carries the second line": {
			failEdits: 1, while: lost, words: noticeOptionClickCardUntied,
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, spawn, free := queueRig(t, 1)
			r.g.capPollOverride.Store(int64(time.Hour))
			r.g.kickCapQueue()
			r.g.reports.put(heldThread, "", heldFirstPost, clickTestFirstReport)
			r.adapter.inbox <- heldOptionClick(heldThread, "m-click", heldFirstPost)
			waitFor(t, "the queue notice", noticeReads(r, heldThread, sessionQueuedNext))
			awaitVerdict(t, r, "m-click:true")
			awaitKeptTry(t, r, heldThread)

			tc.while(t, r)
			refused := noticeReads(r, heldThread, sessionQueuedLead+tc.words)
			if tc.failEdits > 0 {
				refused = postedContaining(r, sessionQueueLead+tc.words)
			}
			r.adapter.mu.Lock()
			r.adapter.failEdits = tc.failEdits
			r.adapter.mu.Unlock()
			postsBefore := len(r.adapter.postTexts())
			free()
			waitFor(t, "the refusal of the retry", refused)
			waitFor(t, "the conversation out of the line", func() bool { return !inCapLine(r, heldThread) })
			waitFor(t, "the inbox worker ran the retry", func() bool {
				r.g.inbox.mu.Lock()
				defer r.g.inbox.mu.Unlock()
				_, running := r.g.inbox.m[heldThread]
				return !running
			})
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("%d spawns, want none: the retry is the click of an older card", n)
			}
			if started(r, heldThread) {
				t.Fatal("the record holds a task; the refused retry starts none")
			}
			if postedContaining(r, noticeTurnNotStarted)() {
				t.Fatal("the thread got the line of a first click beside the queued notice: two lines for one click")
			}
			if postedContaining(r, noticeOptionClickNoReport)() {
				t.Fatal("the retry got the no-report line; the refusal of a held click comes first")
			}
			wantPosts := postsBefore
			if tc.failEdits > 0 {
				wantPosts++
			}
			if got := len(r.adapter.postTexts()); got != wantPosts {
				t.Fatalf("%d posts after the retry, want %d: %q", got, wantPosts, r.adapter.postTexts())
			}
		})
	}
}

package gateway

import (
	"context"
	"encoding/json"
	"log/slog"
	"slices"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/nats-io/nats.go"
)

// consoleCancel is the InboundMessage the console adapter makes of a cancel
// frame naming turn.
func consoleCancel(conv, id, turn string) InboundMessage {
	return InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor,
		MessageID: id, Text: "stop", Intent: IntentCancel, ConsoleCancelTurn: turn}
}

// cancelsOn is the task ids of the kind:cancel envelopes on addressee's in
// subjects.
func cancelsOn(t *testing.T, r *rig, addressee string) []string {
	t.Helper()
	var out []string
	for _, e := range inSubjectEnvelopes(t, r.url, addressee) {
		if e.Kind == lib.KindCancel {
			out = append(out, e.TaskID)
		}
	}
	return out
}

func turnEnded(r *rig, id string) func() bool {
	return func() bool { n, _ := endsFor(r, id); return n > 0 }
}

// A cancel frame naming the running chain's ask cancels that task, as a typed
// stop does (the same notice), and, with the card stop armed, sends no card
// stop: it names a task.
func TestAConsoleCancelFrameCancelsTheTurnItNamesAndNoCards(t *testing.T) {
	r := cardStopRig(t, 0)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m-ask", "check the pods on x")
	origin := awaitSubmission(t, r, "platform", 0)
	r.adapter.inbox <- consoleCancel(conv, "m-cancel", "m-ask")
	waitFor(t, "the cancel is published", func() bool { return slices.Contains(cancelsOn(t, r, "platform"), origin.TaskID) })
	waitFor(t, "the cancel frame's turn ends", turnEnded(r, "m-cancel"))
	if got := messagesOn(t, r, "platform"); got != 1 {
		t.Fatalf("submissions on platform = %d, want the ask alone (no card-stop control)", got)
	}
	if !slices.Contains(r.adapter.postTextsFor(conv), cancelSentNotice) {
		t.Fatalf("posts = %q, want the typed stop's %q", r.adapter.postTextsFor(conv), cancelSentNotice)
	}
	rec := waitForRecord(t, r, conv, "the task detached", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && rec.ActiveTask.Detached
	})
	if rec.CardStop != nil {
		t.Fatalf("a card stop is in flight: %+v", rec.CardStop)
	}
}

// A cancel frame naming a turn that isn't running stops nothing: not a turn
// that has ended (with the card stop armed, not the cards either), and not a
// newer turn that is running.
func TestAConsoleCancelFrameForATurnNotRunningStopsNothing(t *testing.T) {
	r := cardStopRig(t, 0)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m-first", "check the pods on x")
	first := awaitSubmission(t, r, "platform", 0)
	completeTask(t, r.execFor(t, first, "platform"), "checked")
	waitForRecord(t, r, conv, "the first turn ends", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })

	// Nothing running: the cancel of the ended turn is a no-op, not a card stop.
	r.adapter.inbox <- consoleCancel(conv, "m-cancel-1", "m-first")
	waitFor(t, "the first cancel's turn ends", turnEnded(r, "m-cancel-1"))
	if got := messagesOn(t, r, "platform"); got != 1 {
		t.Fatalf("submissions = %d, want no card-stop control", got)
	}

	// A newer turn runs: a late cancel of the first must not stop it.
	consoleSay(r, conv, "m-second", "and the nodes?")
	second := awaitSubmission(t, r, "platform", 1)
	r.adapter.inbox <- consoleCancel(conv, "m-cancel-2", "m-first")
	waitFor(t, "the second cancel's turn ends", turnEnded(r, "m-cancel-2"))
	if c := cancelsOn(t, r, "platform"); len(c) != 0 {
		t.Fatalf("cancels = %v, want none (the running turn is not the one named)", c)
	}
	rec := waitForRecord(t, r, conv, "the second turn still running", func(rec *SessionRecord) bool { return rec.ActiveTask != nil })
	if rec.ActiveTask.TaskID != second.TaskID || rec.ActiveTask.Detached {
		t.Fatalf("active = %+v, want the second turn, not detached", rec.ActiveTask)
	}
	n := 0
	for _, p := range r.adapter.postTextsFor(conv) {
		if p == consoleTurnCancelMissNotice {
			n++
		}
	}
	if n != 2 {
		t.Fatalf("miss notices = %d, want one per cancel: %q", n, r.adapter.postTextsFor(conv))
	}
}

// Only the conversation's owner may cancel its turn: another person's cancel
// frame is refused at the owner check and cancels nothing.
func TestAConsoleCancelFrameIsHeldToTheOwner(t *testing.T) {
	r := startRig(t)
	r.adapter.roster = []string{consolePersonPrefix + "alice", consolePersonPrefix + "bob"}
	conv := "console:" + crTokenA
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm",
		AuthorID: consolePersonPrefix + "alice", ConsolePerson: "alice", MessageID: "m-alice", Text: "check the pods"}
	r.awaitTask(t, "platform")
	bob := consoleCancel(conv, "m-bob-cancel", "m-alice")
	bob.AuthorID, bob.ConsolePerson = consolePersonPrefix+"bob", "bob"
	r.adapter.inbox <- bob
	waitFor(t, "bob is refused", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		return slices.Contains(r.adapter.refusalReplyTos, "m-bob-cancel")
	})
	// The refusal is the frame's last step (routeTurn returns at the owner
	// check), so no cancel of its can follow it.
	if c := cancelsOn(t, r, "platform"); len(c) != 0 {
		t.Fatalf("cancels = %v, want none from a non-owner", c)
	}
}

// A cancel naming a turn the session cap's line holds takes it out of the
// line: the waiter (its follow-ups with it, as at a stop) or one follow-up
// alone; each dropped frame's turn is ended. One naming nothing in the line
// leaves it alone.
func TestAConsoleCancelTakesItsTurnOutOfTheCapLine(t *testing.T) {
	adapter := newFakeAdapter()
	g := &Gateway{ps: crPS, log: slog.Default(), adapter: adapter}
	g.spawner = &fakeSpawner{}
	key := "console:" + crTokenA
	g.capMu.Lock()
	w := g.parkLocked(key, InboundMessage{Conversation: key, MessageID: "m-waiting"})
	w.followUps = append(w.followUps,
		InboundMessage{Conversation: key, MessageID: "m-follow-1"},
		InboundMessage{Conversation: key, MessageID: "m-follow-2"})
	g.capMu.Unlock()

	if g.cancelParkedConsoleTurn(key, "m-elsewhere") {
		t.Fatal("a cancel naming nothing in the line reported a cancel")
	}
	if !g.cancelParkedConsoleTurn(key, "m-follow-1") {
		t.Fatal("the follow-up wasn't found")
	}
	g.capMu.Lock()
	w2, _ := g.capWaiterLocked(key)
	var left []string
	for _, f := range w2.followUps {
		left = append(left, f.MessageID)
	}
	g.capMu.Unlock()
	if w2 != w || !slices.Equal(left, []string{"m-follow-2"}) {
		t.Fatalf("line after the follow-up's cancel: waiter %p (want %p), follow-ups %v", w2, w, left)
	}
	if !g.cancelParkedConsoleTurn(key, "m-waiting") {
		t.Fatal("the waiter wasn't found")
	}
	g.capMu.Lock()
	gone, _ := g.capWaiterLocked(key)
	g.capMu.Unlock()
	if gone != nil {
		t.Fatal("the waiter is still in line")
	}
	got := map[string]int{}
	for _, e := range adapter.ends() {
		got[e.InReplyTo]++
	}
	if got["m-follow-1"] != 1 || got["m-waiting"] != 1 || got["m-follow-2"] != 1 {
		t.Fatalf("turn ends = %v, want one each for the cancelled follow-up, the waiter and its remaining follow-up", got)
	}
}

// The deadline backstop, timer path: a console turn whose client deadline
// passes with its chain still running is cancelled by the gateway itself, with
// no cancel frame.
func TestAConsoleTurnPastItsClientDeadlineIsCancelled(t *testing.T) {
	saved := consoleDeadlineGrace
	consoleDeadlineGrace = 0
	t.Cleanup(func() { consoleDeadlineGrace = saved })
	r := cardStopRig(t, 0)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor,
		// The result does not hang on when this passes: the timer is armed
		// under the conversation's lock once the task is on the bus, so one
		// that fires at once still reads the record the turn wrote.
		MessageID: "m-ask", Text: "check the pods on x", ConsoleDeadline: time.Now().Add(300 * time.Millisecond)}
	origin := awaitSubmission(t, r, "platform", 0)
	rec := waitForRecord(t, r, conv, "the deadline on the chain's root", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && ref.ClientDeadline != nil
	})
	_ = rec
	waitFor(t, "the gateway cancels the chain", func() bool { return slices.Contains(cancelsOn(t, r, "platform"), origin.TaskID) })
	if got := messagesOn(t, r, "platform"); got != 1 {
		t.Fatalf("submissions = %d, want no card-stop control", got)
	}
	waitForRecord(t, r, conv, "the task detached", func(rec *SessionRecord) bool { return rec.ActiveTask != nil && rec.ActiveTask.Detached })
}

// The deadline backstop, next-turn path (a timer a restart lost): the next
// message on a conversation whose running chain is past its client deadline
// cancels that chain and starts a turn of its own, rather than steering in.
func TestAMessageAfterAPassedDeadlineStartsATurnNotASteer(t *testing.T) {
	saved := consoleDeadlineGrace
	consoleDeadlineGrace = 0
	t.Cleanup(func() { consoleDeadlineGrace = saved })
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m-ask", "check the pods on x")
	origin := awaitSubmission(t, r, "platform", 0)
	// The record as a gateway that lost the timer finds it: a deadline on
	// the root, already passed, and no timer.
	ctx := context.Background()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	past := time.Now().Add(-time.Minute)
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == origin.TaskID {
			rec.Tasks[i].ClientDeadline = &past
		}
	}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	consoleSay(r, conv, "m-next", "and the nodes?")
	waitFor(t, "the stale chain is cancelled", func() bool { return slices.Contains(cancelsOn(t, r, "platform"), origin.TaskID) })
	next := awaitSubmission(t, r, "platform", 1)
	if next.TaskID == origin.TaskID {
		t.Fatal("the next message was steered into the stale task")
	}
}

// The adapter: a cancel frame on .in becomes a cancel naming its turn, with
// no text needed; one on .confirm, or naming no turn, is dropped. A turn
// frame's deadline is kept when it's ahead and within the bound, and ignored
// otherwise.
func TestConsoleAdapterReadsCancelAndDeadlineFrames(t *testing.T) {
	now := time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)
	a := &ConsoleAdapter{log: slog.Default(), now: func() time.Time { return now }}
	frame := func(suffix string, f ConsoleInFrame) (InboundMessage, bool) {
		data, _ := json.Marshal(f)
		m, _, ok := a.inbound(&nats.Msg{Subject: "chat.console." + crTokenA + "." + suffix, Data: data})
		return m, ok
	}
	m, ok := frame("in", ConsoleInFrame{MessageID: "m-c", Kind: "cancel", Cancel: "m-ask"})
	if !ok || m.Intent != IntentCancel || m.ConsoleCancelTurn != "m-ask" || m.Text != "stop" {
		t.Fatalf("cancel frame = %+v ok=%v", m, ok)
	}
	if _, ok := frame("confirm", ConsoleInFrame{MessageID: "m-c", Kind: "cancel", Cancel: "m-ask"}); ok {
		t.Fatal("a cancel frame on .confirm was taken")
	}
	if _, ok := frame("in", ConsoleInFrame{MessageID: "m-c", Kind: "cancel"}); ok {
		t.Fatal("a cancel frame naming no turn was taken")
	}
	ahead := now.Add(5 * time.Minute)
	m, ok = frame("in", ConsoleInFrame{MessageID: "m-t", Text: "hi", Deadline: ahead.UnixMilli()})
	if !ok || !m.ConsoleDeadline.Equal(ahead) || m.ConsoleCancelTurn != "" || m.Intent != "" {
		t.Fatalf("turn with a deadline = %+v ok=%v", m, ok)
	}
	for name, d := range map[string]time.Time{"past": now.Add(-time.Second), "beyond the bound": now.Add(consoleDeadlineMax + time.Minute)} {
		m, ok = frame("in", ConsoleInFrame{MessageID: "m-t", Text: "hi", Deadline: d.UnixMilli()})
		if !ok || !m.ConsoleDeadline.IsZero() {
			t.Fatalf("%s deadline: %+v ok=%v, want the turn with no deadline", name, m, ok)
		}
	}
}

// Through routeTurn, with a console turn parked at the session cap: a cancel
// naming another turn leaves the line alone (it is not a stop of the waiter),
// and a cancel naming the parked turn takes it out and ends its turn.
func TestAConsoleCancelThroughRouteTurnTouchesOnlyTheTurnItNames(t *testing.T) {
	r, _, _ := queueRig(t, 1)
	r.adapter.roster = []string{consoleAuthor}
	r.g.capWaitOverride.Store(int64(time.Hour))
	r.g.capPollOverride.Store(int64(50 * time.Millisecond))
	r.g.kickCapQueue()
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m-parked", "check the fleet")
	waitFor(t, "the turn is parked", noticeReads(r, conv, sessionQueuedNext))

	r.adapter.inbox <- consoleCancel(conv, "m-cancel-other", "m-other")
	waitFor(t, "the miss's turn ends", turnEnded(r, "m-cancel-other"))
	if !r.g.parkedAtCap(conv) {
		t.Fatal("a cancel naming another turn took the parked turn out of the line")
	}
	if n, _ := endsFor(r, "m-parked"); n != 0 {
		t.Fatalf("the parked turn was ended by a cancel that didn't name it: %+v", r.adapter.ends())
	}

	r.adapter.inbox <- consoleCancel(conv, "m-cancel", "m-parked")
	waitFor(t, "the parked turn ends", turnEnded(r, "m-parked"))
	if r.g.parkedAtCap(conv) {
		t.Fatal("the named parked turn is still in line")
	}
}

// The next turn's cancel fires only once the recorded deadline and its grace
// have passed: a quick second message while the turn is still within its
// deadline, or inside the grace after it, steers into the running task as
// before and cancels nothing.
func TestAMessageBeforeTheDeadlineAndGraceStillSteers(t *testing.T) {
	// A grace far longer than the test, so "inside the grace" can't run out
	// on a slow runner.
	saved := consoleDeadlineGrace
	consoleDeadlineGrace = time.Hour
	t.Cleanup(func() { consoleDeadlineGrace = saved })
	for name, deadline := range map[string]time.Duration{
		"deadline ahead":   time.Hour,
		"inside the grace": -time.Minute,
	} {
		t.Run(name, func(t *testing.T) {
			r := startRig(t)
			r.adapter.roster = []string{consoleAuthor}
			conv := "console:" + crTokenA
			consoleSay(r, conv, "m-ask", "check the pods on x")
			origin := awaitSubmission(t, r, "platform", 0)
			ctx := context.Background()
			rec, err := r.g.reg.Get(ctx, conv)
			if err != nil || rec == nil {
				t.Fatalf("record: %v", err)
			}
			d := time.Now().Add(deadline)
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == origin.TaskID {
					rec.Tasks[i].ClientDeadline = &d
				}
			}
			if err := r.g.reg.Put(ctx, rec); err != nil {
				t.Fatal(err)
			}
			consoleSay(r, conv, "m-next", "and the nodes?")
			// The next turn's cancel (expireConsoleDeadline) runs before it
			// is routed, so once the steer is on the bus it has run.
			waitFor(t, "the steer is delivered", func() bool { return messagesOn(t, r, "platform") == 2 })
			if c := cancelsOn(t, r, "platform"); len(c) != 0 {
				t.Fatalf("cancels = %v, want none before the deadline and its grace", c)
			}
			got := waitForRecord(t, r, conv, "still one task", func(rec *SessionRecord) bool { return rec.ActiveTask != nil })
			if got.ActiveTask.TaskID != origin.TaskID || got.ActiveTask.Detached {
				t.Fatalf("active = %+v, want the first task still running", got.ActiveTask)
			}
		})
	}
}

// A cancel frame for a chain whose cancel is already sent answers as a
// second typed stop does: the cancel is already on its way.
func TestAConsoleCancelForAnAlreadyCancelledTurnSaysSo(t *testing.T) {
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m-ask", "check the pods on x")
	origin := awaitSubmission(t, r, "platform", 0)
	r.adapter.inbox <- consoleCancel(conv, "m-cancel-1", "m-ask")
	waitFor(t, "the first cancel", func() bool { return slices.Contains(cancelsOn(t, r, "platform"), origin.TaskID) })
	r.adapter.inbox <- consoleCancel(conv, "m-cancel-2", "m-ask")
	waitFor(t, "the second cancel's turn ends", turnEnded(r, "m-cancel-2"))
	if !slices.Contains(r.adapter.postTextsFor(conv), cancelAlreadySentNotice) {
		t.Fatalf("posts = %q, want %q", r.adapter.postTextsFor(conv), cancelAlreadySentNotice)
	}
	if n := len(cancelsOn(t, r, "platform")); n != 1 {
		t.Fatalf("cancels published = %d, want one", n)
	}
}

// A console client's cancel withdraws none of the person's proposals; a typed
// stop still does.
func TestAConsoleCancelWithdrawsNoProposals(t *testing.T) {
	if stopWithdrawsProposals(consoleCancel("console:x", "m-c", "m-ask"), true) {
		t.Fatal("a console cancel withdraws proposals")
	}
	if !stopWithdrawsProposals(InboundMessage{Text: "stop"}, true) {
		t.Fatal("a typed stop no longer withdraws proposals")
	}
	if stopWithdrawsProposals(InboundMessage{Text: "hi"}, false) {
		t.Fatal("a message that isn't a stop withdraws proposals")
	}
}

// The deadline timers are keyed by conversation as well as frame id: the
// client chooses the id, so a turn in conversation B that reuses A's id
// must not stop A's backstop timer.
func TestAConsoleDeadlineInAnotherConversationLeavesThisOnesTimer(t *testing.T) {
	g := &Gateway{log: slog.Default(), consoleDeadlineTimers: map[string]*time.Timer{}}
	t.Cleanup(func() {
		g.mu.Lock()
		defer g.mu.Unlock()
		for _, tm := range g.consoleDeadlineTimers {
			tm.Stop()
		}
	})
	deadline := time.Now().Add(time.Hour)
	g.armConsoleDeadline("console:"+crTokenA, "m-same", deadline, Authority{})
	g.mu.Lock()
	var timerA *time.Timer
	for _, tm := range g.consoleDeadlineTimers {
		timerA = tm
	}
	g.mu.Unlock()
	if timerA == nil {
		t.Fatal("A's timer wasn't armed")
	}
	g.armConsoleDeadline("console:"+crTokenB, "m-same", deadline, Authority{})
	g.mu.Lock()
	n := len(g.consoleDeadlineTimers)
	g.mu.Unlock()
	if n != 2 {
		t.Fatalf("timers = %d, want one per conversation", n)
	}
	if !timerA.Stop() {
		t.Fatal("B's turn stopped A's deadline timer")
	}
}

// A console cancel that takes a waiter out of the line while its retry is in
// flight ends the waiter's turn, and the retry, returning early, ends it no
// second time: the cancel records that the line owns the end
// (noteCapEndedRetryLocked), as a stop in line does.
func TestAConsoleCancelOfAWaiterWithARetryInFlightEndsItOnce(t *testing.T) {
	adapter := newFakeAdapter()
	g := &Gateway{ps: crPS, log: slog.Default(), adapter: adapter, runCtx: context.Background()}
	g.spawner = &fakeSpawner{}
	key := "console:" + crTokenA
	g.capMu.Lock()
	w := g.parkLocked(key, InboundMessage{Conversation: key, Backend: consoleBackend, MessageID: "m1"})
	g.capTicket++
	w.retry = g.capTicket
	retry := w.msg
	retry.capRetry = w.retry
	g.capMu.Unlock()
	if !g.cancelParkedConsoleTurn(key, "m1") {
		t.Fatal("the waiter wasn't found")
	}
	g.endConsoleTurn(retry, &consoleTurnEnd{})
	g.forgetCapEndedRetry(retry.capRetry)
	n := 0
	for _, e := range adapter.ends() {
		if e.InReplyTo == "m1" {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("m1 ended %d times, want once: %+v", n, adapter.ends())
	}
	if len(g.capEndedRetries) != 0 {
		t.Fatalf("a finished try's record was kept: %v", g.capEndedRetries)
	}
}

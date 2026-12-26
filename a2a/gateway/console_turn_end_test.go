package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A console frame handled without a chain (here a stop with nothing
// running) has its turn ended by one frame naming it, after the notice the
// branch posted (#9982).
func TestAConsoleStopEndsItsTurnAfterItsNotice(t *testing.T) {
	r := startRig(t)
	conv := "console:" + crTokenA
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-stop", Text: "stop"}
	waitFor(t, "the stop's turn ends", func() bool { return len(r.adapter.ends()) == 1 })
	end := r.adapter.ends()[0]
	if end.Conversation != conv || end.InReplyTo != "m-stop" {
		t.Fatalf("turn end = %+v, want the stop's frame", end)
	}
	posts := postsIn(r, conv)
	if end.PostsBefore < 1 || len(posts) < 1 {
		t.Fatalf("the turn ended before any notice: %+v, posts %+v", end, posts)
	}
	r.adapter.mu.Lock()
	before := append([]fakePost(nil), r.adapter.posts[:end.PostsBefore]...)
	r.adapter.mu.Unlock()
	answered := false
	for _, p := range before {
		if p.Conversation == conv && (p.Text == nothingRunningNotice || p.Text == nothingRunningCardNotice || p.Text == topLevelNothingRunningNotice) {
			answered = true
		}
	}
	if !answered {
		t.Fatalf("the stop's notice did not come before its turn end: %+v", before)
	}
}

// A console frame that starts a chain ends on the chain's terminal frame,
// not on a turn end, so a real turn isn't ended early.
func TestAConsoleTurnThatStartsATaskIsNotEndedEarly(t *testing.T) {
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-ask", Text: "how are the pods"}
	r.awaitTask(t, "platform")
	// The turn's handling has returned once the next frame on the same
	// conversation is handled: a stop, whose own end is the only one.
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-status", Text: "any update?"}
	waitFor(t, "the status ask's turn ends", func() bool { return len(r.adapter.ends()) >= 1 })
	time.Sleep(100 * time.Millisecond)
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == "m-ask" {
			t.Fatalf("the turn that started a task was ended: %+v", r.adapter.ends())
		}
	}
}

// A frame refused at the owner check ends on its refusal, which names it,
// and gets no second end.
func TestARefusedConsoleFrameEndsOnItsRefusalAlone(t *testing.T) {
	r := startRig(t)
	r.adapter.roster = []string{consolePersonPrefix + "alice", consolePersonPrefix + "bob"}
	conv := "console:" + crTokenA
	turn := func(sub, id string) InboundMessage {
		return InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm",
			AuthorID: consolePersonPrefix + sub, ConsolePerson: sub, MessageID: id, Text: "hello from " + sub}
	}
	// alice's turn claims the conversation and starts her task.
	r.adapter.inbox <- turn("alice", "m-alice")
	r.awaitTask(t, "platform")
	r.adapter.inbox <- turn("bob", "m-bob")
	waitFor(t, "bob is refused", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		return len(r.adapter.refusalReplyTos) == 1
	})
	r.adapter.mu.Lock()
	replyTos := append([]string(nil), r.adapter.refusalReplyTos...)
	r.adapter.mu.Unlock()
	if replyTos[0] != "m-bob" {
		t.Fatalf("refusal named %q, want bob's frame", replyTos[0])
	}
	time.Sleep(100 * time.Millisecond)
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == "m-bob" {
			t.Fatalf("the refused frame also got a turn end: %+v", r.adapter.ends())
		}
	}
}

// A frame the session cap's line holds ends no turn as routeTurn returns,
// nor does one that started a chain, was never admitted, or waits on a card
// stop's answer. Any other admitted frame does.
func TestOnlyAnAdmittedUnheldConsoleFrameEndsAsItsTurnReturns(t *testing.T) {
	adapter := newFakeAdapter()
	g := &Gateway{ps: crPS, log: slog.Default(), adapter: adapter}
	key := "console:" + crTokenA
	for id, turn := range map[string]*consoleTurnEnd{
		"m-parked":    {admitted: true, parked: true},
		"m-started":   {admitted: true, started: true},
		"m-deferred":  {admitted: true, deferred: true},
		"m-unchecked": {},
	} {
		g.endConsoleTurn(InboundMessage{Conversation: key, MessageID: id}, turn)
	}
	if e := adapter.ends(); len(e) != 0 {
		t.Fatalf("held, started, deferred or unadmitted frames were ended: %+v", e)
	}
	g.endConsoleTurn(InboundMessage{Conversation: key, MessageID: "m-other", ConsoleReplySubject: "a2a.console.reply.0123456789abcdef0123456789abcdef"}, &consoleTurnEnd{admitted: true})
	if e := adapter.ends(); len(e) != 1 || e[0].InReplyTo != "m-other" || e[0].ReplySubject != "a2a.console.reply.0123456789abcdef0123456789abcdef" {
		t.Fatalf("ends = %+v, want m-other's alone, on its own subject", e)
	}
}

// Frames the line lets go of without handling (a waiter that waits out the
// bound behind the head, and its follow-ups) have their turns ended after
// the give-up, and so does a waiter stopped in line, with its follow-ups.
func TestConsoleFramesTheCapLineLetsGoAreEnded(t *testing.T) {
	adapter := newFakeAdapter()
	g := &Gateway{ps: crPS, log: slog.Default(), adapter: adapter}
	g.capWaitOverride.Store(int64(time.Millisecond))
	g.spawner = &fakeSpawner{}
	head, key := "console:"+crTokenB, "console:"+crTokenA
	g.capMu.Lock()
	g.parkLocked(head, InboundMessage{Conversation: head, MessageID: "m-head"})
	w := g.parkLocked(key, InboundMessage{Conversation: key, MessageID: "m-waiting"})
	w.followUps = append(w.followUps, InboundMessage{Conversation: key, MessageID: "m-follow"})
	w.parkedAt = time.Now().Add(-time.Hour)
	g.capMu.Unlock()
	g.expireCapWaiters(context.Background())
	got := map[string]bool{}
	for _, e := range adapter.ends() {
		got[e.InReplyTo] = true
	}
	if !got["m-waiting"] || !got["m-follow"] || got["m-head"] {
		t.Fatalf("ends after the bound = %+v, want the expired waiter and its follow-up", adapter.ends())
	}

	// A stop takes the head out of the line; it and its follow-up end, and
	// the stop's own frame ends as its turn returns.
	g.capMu.Lock()
	hw, _ := g.capWaiterLocked(head)
	hw.followUps = append(hw.followUps, InboundMessage{Conversation: head, MessageID: "m-head-follow"})
	g.capMu.Unlock()
	turn := &consoleTurnEnd{admitted: true}
	g.routeParked(&SessionRecord{Key: head}, InboundMessage{Conversation: head, Backend: consoleBackend, MessageID: "m-stop", Text: "stop"}, consoleBackend, true, turn)
	got = map[string]bool{}
	for _, e := range adapter.ends() {
		got[e.InReplyTo] = true
	}
	if !got["m-head"] || !got["m-head-follow"] || turn.parked {
		t.Fatalf("ends after the stop = %+v, parked=%v; want the stopped waiter and its follow-up, and the stop not held", adapter.ends(), turn.parked)
	}
	// A message behind a waiter is held as its follow-up.
	g.capMu.Lock()
	g.parkLocked(head, InboundMessage{Conversation: head, MessageID: "m-again"})
	g.capMu.Unlock()
	turn = &consoleTurnEnd{admitted: true}
	g.routeParked(&SessionRecord{Key: head}, InboundMessage{Conversation: head, Backend: consoleBackend, MessageID: "m-later", Text: "and the pods?"}, consoleBackend, false, turn)
	if !turn.parked {
		t.Fatal("a follow-up held by the line was not marked parked")
	}
}

// oldNoticeText is how a console client that predates #9982 (the MCP
// server's noticeText before it) reads a frame: a fresh frame with no kind is
// a notice about the turn, and anything else is not.
func oldNoticeText(data []byte) string {
	var f ConsoleOutFrame
	if json.Unmarshal(data, &f) != nil || f.Kind != "" || f.Edit {
		return ""
	}
	return strings.TrimSpace(f.Text)
}

// On the wire: on the turn's reply subject a refusal is kind refused and a
// turn end kind notice, each naming its frame, and the turn end follows the
// notice before it. On .out the refusal is the plain notice a client that
// predates the kinds reads, naming no frame, and an end kept off .out isn't
// there.
func TestConsoleTurnEndAndRefusalFramesOnTheWire(t *testing.T) {
	r := startConsoleRig(t)
	subject := lib.ConsoleTurnReplySubject(crReplyToken)
	reply, err := r.browser.SubscribeSync(subject)
	if err != nil {
		t.Fatal(err)
	}
	out, err := r.browser.SubscribeSync(consoleOutSubject("tab-a"))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-a", subject)
	if _, err := r.adapter.Post("console:tab-a", "🤷 nothing is running"); err != nil {
		t.Fatal(err)
	}
	if err := r.adapter.PostTurnEnd("console:tab-a", "m-stop", subject, true); err != nil {
		t.Fatal(err)
	}
	if _, err := r.adapter.PostRefusal("console:tab-a", "refused", subject, "m-bob"); err != nil {
		t.Fatal(err)
	}
	if err := r.adapter.PostTurnEnd("console:tab-a", "m-confirm", subject, false); err != nil {
		t.Fatal(err)
	}
	var frames []ConsoleOutFrame
	for range 4 {
		m, err := reply.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatalf("after %d frames: %v", len(frames), err)
		}
		var f ConsoleOutFrame
		if err := json.Unmarshal(m.Data, &f); err != nil {
			t.Fatal(err)
		}
		frames = append(frames, f)
	}
	if frames[0].Kind != "" || frames[0].Text != "🤷 nothing is running" {
		t.Fatalf("first frame = %+v, want the notice", frames[0])
	}
	if frames[1].Kind != consoleFrameKindNotice || frames[1].InReplyTo != "m-stop" || frames[1].Text != "" {
		t.Fatalf("second frame = %+v, want the turn end naming m-stop", frames[1])
	}
	if frames[2].Kind != consoleFrameKindRefused || frames[2].InReplyTo != "m-bob" || frames[2].Text != "refused" {
		t.Fatalf("third frame = %+v, want the refusal naming m-bob", frames[2])
	}
	if frames[3].Kind != consoleFrameKindNotice || frames[3].InReplyTo != "m-confirm" {
		t.Fatalf("fourth frame = %+v, want the turn end naming m-confirm", frames[3])
	}
	// .out carries the notice, m-stop's end and the refusal, and nothing
	// after: m-confirm's end was kept off it.
	var outs [][]byte
	for range 3 {
		m, err := out.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatal(err)
		}
		outs = append(outs, m.Data)
	}
	if m, err := out.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf(".out carried a frame past the refusal: %s", m.Data)
	}
	// On .out, which anyone with the conversation's token can make the
	// gateway refuse a frame on, the refusal names no frame, and a client
	// that predates the refused kind reads it as the turn's notice.
	var refusal ConsoleOutFrame
	if err := json.Unmarshal(outs[2], &refusal); err != nil {
		t.Fatal(err)
	}
	if refusal.Kind != "" || refusal.InReplyTo != "" {
		t.Fatalf(".out's refusal = %+v, want a plain notice naming no frame", refusal)
	}
	if got := oldNoticeText(outs[2]); got != "refused" {
		t.Fatalf("an older client reads .out's refusal as %q, want its text", got)
	}
	// The turn end has no text, so an older client reads it as nothing.
	if got := oldNoticeText(outs[1]); got != "" {
		t.Fatalf("an older client reads the turn end as %q, want nothing", got)
	}
}

// The gateway's two refusals of a console frame (the conversation's queue
// full, and the owner check) reach .out as notices a client that predates
// the refused kind reads.
func TestConsoleRefusalsReadAsNoticesToAnOlderClient(t *testing.T) {
	r := startConsoleRig(t)
	out, err := r.browser.SubscribeSync(consoleOutSubject("tab-a"))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	g := &Gateway{ps: crPS, log: slog.Default(), adapter: r.adapter}
	subject := lib.ConsoleTurnReplySubject(crReplyToken)
	for _, notice := range []string{fmt.Sprintf(consoleQueueFullNotice, consoleQueueCap), consoleOwnerNotice} {
		g.postConsoleRefusal(InboundMessage{Conversation: "console:tab-a", Backend: consoleBackend, MessageID: "m-1", ConsoleReplySubject: subject}, notice)
		m, err := out.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if got := oldNoticeText(m.Data); got != notice {
			t.Fatalf("an older client reads the refusal %q as %q", notice, got)
		}
	}
}

// A proposal's Confirm or Cancel typed in the console is answered ahead of
// the owner check, and its turn is ended once, on its own reply subject
// alone: unchecked, its id may be anyone's.
func TestAConsoleProposalAnswerEndsItsTurnOnItsOwnSubject(t *testing.T) {
	r := startRig(t)
	conv := "console:" + crTokenA
	subject := lib.ConsoleTurnReplySubject(crReplyToken)
	for _, text := range []string{"Confirm proposal abc123", "Cancel proposal abc123"} {
		id := "m-" + strings.Fields(text)[0]
		r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: id, Text: text, ConsoleReplySubject: subject}
		waitFor(t, "the answer's turn ends", func() bool { n, _ := endsFor(r, id); return n > 0 })
	}
	time.Sleep(100 * time.Millisecond)
	for _, text := range []string{"Confirm proposal abc123", "Cancel proposal abc123"} {
		id := "m-" + strings.Fields(text)[0]
		var got []fakeTurnEnd
		for _, e := range r.adapter.ends() {
			if e.InReplyTo == id {
				got = append(got, e)
			}
		}
		if len(got) != 1 || got[0].OnOut || got[0].ReplySubject != subject {
			t.Fatalf("%s: ends %+v, want one, on its own subject alone", text, got)
		}
	}
}

// A console turn's retry from the session cap's line that returns before
// the cap check (here the session lookup fails) leaves the line with its
// queued notice closed first, and only then is its turn ended, once.
func TestAConsoleCapRetryThatReturnsEarlyIsEndedAfterItsNotice(t *testing.T) {
	r, _, free := queueRig(t, 1)
	r.adapter.roster = []string{consoleAuthor}
	r.g.capPollOverride.Store(int64(time.Hour))
	r.g.kickCapQueue()
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m1", "check the fleet")
	waitFor(t, "the notice", noticeReads(r, conv, sessionQueuedNext))
	if err := r.client.JetStream().DeleteKeyValue(context.Background(), lib.SessionStateBucket); err != nil {
		t.Fatal(err)
	}
	free()
	waitFor(t, "the notice closed", noticeReads(r, conv, sessionQueuedLeft))
	waitFor(t, "the turn ends", func() bool { n, _ := endsFor(r, "m1"); return n > 0 })
	time.Sleep(200 * time.Millisecond)
	id := queuedNoticeOf(r, conv)
	r.adapter.mu.Lock()
	closedAt := -1
	for i, e := range r.adapter.edits {
		if e.MessageID == id && e.Text == sessionQueuedLeft {
			closedAt = i
		}
	}
	r.adapter.mu.Unlock()
	var ends []fakeTurnEnd
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == "m1" {
			ends = append(ends, e)
		}
	}
	if len(ends) != 1 || closedAt < 0 || ends[0].EditsBefore <= closedAt {
		t.Fatalf("ends %+v, notice closed at edit %d: want one end, after the notice's close", ends, closedAt)
	}
}

// A console turn's retry from the session cap's line that the gateway's
// stop cuts short gets exactly one end, whichever comes first: the stop's
// refusal of the line, or the retry's return. The retry may return before
// the owner check (a session lookup or mint failing), or after it with the
// cap check not reached (its slot not taken, or the pod list failing):
// either way it ends no turn of its own while the line owns its end.
func TestAConsoleCapRetryCutShortByTheStopIsEndedOnce(t *testing.T) {
	for name, turn := range map[string]consoleTurnEnd{
		"before the owner check": {},
		"before the cap check":   {admitted: true},
	} {
		for _, stopFirst := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/stop first %v", name, stopFirst), func(t *testing.T) {
				adapter := newFakeAdapter()
				ctx, cancel := context.WithCancel(context.Background())
				g := &Gateway{ps: crPS, log: slog.Default(), adapter: adapter, runCtx: ctx}
				g.spawner = &fakeSpawner{}
				key := "console:" + crTokenA
				g.capMu.Lock()
				w := g.parkLocked(key, InboundMessage{Conversation: key, Backend: consoleBackend, MessageID: "m1"})
				g.capTicket++
				w.retry = g.capTicket
				retry := w.msg
				retry.capRetry = w.retry
				g.capMu.Unlock()
				cancel()
				if stopFirst {
					g.refuseParkedAtStop()
				}
				g.capRetryLeave(retry)
				tt := turn
				g.endConsoleTurn(retry, &tt)
				if !stopFirst {
					g.refuseParkedAtStop()
				}
				g.forgetCapEndedRetry(retry.capRetry)
				if e := adapter.ends(); len(e) != 1 || e[0].InReplyTo != "m1" {
					t.Fatalf("ends = %+v, want m1's once", e)
				}
			})
		}
	}
}

// A retry whose waiter a stop in line took out, and ended, gets no second
// end as it returns early.
func TestAConsoleCapRetryStoppedInLineIsEndedOnce(t *testing.T) {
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
	g.routeParked(&SessionRecord{Key: key}, InboundMessage{Conversation: key, Backend: consoleBackend, MessageID: "m-stop", Text: "stop"}, consoleBackend, true, &consoleTurnEnd{admitted: true})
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

// A frame that steers the running task starts no chain of its own, and the
// running task's terminal names the frame that started it, so the steer's
// turn ends now.
func TestAConsoleSteerEndsItsTurn(t *testing.T) {
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	seedFixedRouteTask(t, r, conv, time.Second)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-steer", Text: "also check the ingress"}
	waitFor(t, "the steer's turn ends", func() bool {
		for _, e := range r.adapter.ends() {
			if e.InReplyTo == "m-steer" {
				return true
			}
		}
		return false
	})
}

// A console stop that sends a card-stop control is answered when the
// control ends, an edit of its placeholder, so its turn ends then, after
// the answer, not as the stop's routeTurn returns.
func TestAConsoleCardStopEndsItsTurnAfterTheAnswer(t *testing.T) {
	r := cardStopRig(t, 0)
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:" + crTokenA
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-ask", Text: "check the pods on x"}
	origin := awaitSubmission(t, r, "platform", 0)
	completeTask(t, r.execFor(t, origin, "platform"), "checking the pods on x")
	waitForRecord(t, r, conv, "the turn's terminal to release the conversation", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })

	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: "m-stop", Text: "stop"}
	control := awaitSubmission(t, r, "platform", 1)
	waitFor(t, "the placeholder", shown(r, cardStopPlaceholder))
	time.Sleep(100 * time.Millisecond)
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == "m-stop" {
			t.Fatalf("the card stop's turn ended before its answer: %+v", r.adapter.ends())
		}
	}
	answerControl(t, r, control, &lib.CardStopResult{Stopped: []lib.CardStopCard{{ID: "t_1", Title: "audit prod", PriorStatus: "running"}}})
	waitFor(t, "the card stop's turn ends", func() bool {
		for _, e := range r.adapter.ends() {
			if e.InReplyTo == "m-stop" {
				return true
			}
		}
		return false
	})
	// The answer was up before the end: an edit of the placeholder, or a
	// post when the edit fails.
	var end fakeTurnEnd
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == "m-stop" {
			end = e
		}
	}
	r.adapter.mu.Lock()
	shownBefore := false
	for _, p := range append(append([]fakePost(nil), r.adapter.posts[:end.PostsBefore]...), r.adapter.edits[:end.EditsBefore]...) {
		if strings.Contains(p.Text, "audit prod") {
			shownBefore = true
		}
	}
	r.adapter.mu.Unlock()
	if !shownBefore {
		t.Fatal("the card stop's turn ended before its answer was shown")
	}
}

// endsFor is how many turn ends named id, and how many posts there were
// before the first.
func endsFor(r *rig, id string) (n, postsBefore int) {
	for _, e := range r.adapter.ends() {
		if e.InReplyTo == id {
			if n == 0 {
				postsBefore = e.PostsBefore
			}
			n++
		}
	}
	return n, postsBefore
}

func consoleSay(r *rig, conv, id, text string) {
	r.adapter.inbox <- InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm", AuthorID: consoleAuthor, MessageID: id, Text: text}
}

// A console turn parked at the cap, and a follow-up behind it, get no end
// while they wait, through retries the line keeps; when the head gives up,
// each gets exactly one, after the give-up.
func TestAParkedConsoleTurnIsEndedOnceWhenItGivesUp(t *testing.T) {
	r, _, _ := queueRig(t, 1)
	r.adapter.roster = []string{consoleAuthor}
	r.g.capWaitOverride.Store(int64(time.Hour))
	r.g.capPollOverride.Store(int64(50 * time.Millisecond))
	r.g.kickCapQueue()
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m1", "check the fleet")
	waitFor(t, "the notice", noticeReads(r, conv, sessionQueuedNext))
	consoleSay(r, conv, "m2", "and the nodes too")
	waitFor(t, "the follow-up behind the turn", func() bool { return followUpsOf(r, conv) == 1 })
	time.Sleep(400 * time.Millisecond) // several retries, each kept
	for _, id := range []string{"m1", "m2"} {
		if n, _ := endsFor(r, id); n != 0 {
			t.Fatalf("%s was ended while it waited: %+v", id, r.adapter.ends())
		}
	}

	r.g.capWaitOverride.Store(1)
	r.g.kickCapQueue()
	refusal := sessionQueueGaveUp(1)
	waitFor(t, "the give-up", func() bool { return slices.Contains(r.adapter.postTextsFor(conv), refusal) })
	waitFor(t, "both turns end", func() bool {
		a, _ := endsFor(r, "m1")
		b, _ := endsFor(r, "m2")
		return a > 0 && b > 0
	})
	time.Sleep(200 * time.Millisecond)
	r.adapter.mu.Lock()
	giveUpAt := -1
	for i, p := range r.adapter.posts {
		if p.Conversation == conv && p.Text == refusal {
			giveUpAt = i
		}
	}
	r.adapter.mu.Unlock()
	for _, id := range []string{"m1", "m2"} {
		n, before := endsFor(r, id)
		if n != 1 || before <= giveUpAt {
			t.Fatalf("%s: %d ends, first after %d posts; want one, after the give-up (post %d)", id, n, before, giveUpAt)
		}
	}
}

// A stopping gateway refuses the turns in line, and each, follow-ups
// included, gets one end.
func TestAStoppingGatewayEndsTheConsoleTurnsInLine(t *testing.T) {
	r, _, _ := queueRig(t, 1)
	r.adapter.roster = []string{consoleAuthor}
	r.g.capPollOverride.Store(int64(time.Hour))
	r.g.kickCapQueue()
	conv := "console:" + crTokenA
	consoleSay(r, conv, "m1", "check the fleet")
	waitFor(t, "the notice", noticeReads(r, conv, sessionQueuedNext))
	consoleSay(r, conv, "m2", "and the nodes too")
	waitFor(t, "the follow-up behind the turn", func() bool { return followUpsOf(r, conv) == 1 })
	r.stop()
	select {
	case <-r.ran:
	case <-time.After(10 * time.Second):
		t.Fatal("the gateway did not stop")
	}
	waitFor(t, "the restart refusal", postedContaining(r, sessionQueueRestartNotice))
	waitFor(t, "both turns end", func() bool {
		a, _ := endsFor(r, "m1")
		b, _ := endsFor(r, "m2")
		return a > 0 && b > 0
	})
	time.Sleep(200 * time.Millisecond)
	for _, id := range []string{"m1", "m2"} {
		if n, _ := endsFor(r, id); n != 1 {
			t.Fatalf("%s: %d ends, want one: %+v", id, n, r.adapter.ends())
		}
	}
}

package gateway

import (
	"context"
	"encoding/json"
	"log/slog"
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

// On the wire: a refusal is kind refused and a turn end kind notice, each
// naming its frame, and the turn end follows the notice before it on the
// turn's reply subject.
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
	if err := r.adapter.PostTurnEnd("console:tab-a", "m-stop", subject); err != nil {
		t.Fatal(err)
	}
	if _, err := r.adapter.PostRefusal("console:tab-a", "refused", subject, "m-bob"); err != nil {
		t.Fatal(err)
	}
	var frames []ConsoleOutFrame
	for range 3 {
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
	// On .out, which anyone with the conversation's token can make the
	// gateway refuse a frame on, the refusal names no frame.
	var last ConsoleOutFrame
	for range 3 {
		m, err := out.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatal(err)
		}
		last = ConsoleOutFrame{}
		if err := json.Unmarshal(m.Data, &last); err != nil {
			t.Fatal(err)
		}
	}
	if last.Kind != consoleFrameKindRefused || last.InReplyTo != "" {
		t.Fatalf(".out's refusal = %+v, want kind refused naming no frame", last)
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
	if !shownContaining(r, "audit prod") {
		t.Fatal("the turn ended without the control's answer shown")
	}
}

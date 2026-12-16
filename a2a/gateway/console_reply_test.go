package gateway

import (
	"context"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

const crReplyToken = "0123456789abcdef0123456789abcdef"

// Only a2a.console.reply.<32 lowercase hex> is a console turn's reply
// subject (#9346).
func TestOnlyAConsoleTurnReplySubjectIsTaken(t *testing.T) {
	if !lib.ValidConsoleTurnReplySubject(lib.ConsoleTurnReplySubject(crReplyToken)) {
		t.Fatal("a good reply subject was refused")
	}
	for _, bad := range []string{
		"a2a.console.reply.>",
		"a2a.console.reply.*",
		"a2a.console.reply." + crReplyToken + ".x",
		"a2a.console.reply." + crReplyToken + "0",
		"a2a.console.reply." + crReplyToken[:31],
		"a2a.console.reply." + strings.ToUpper(crReplyToken),
		"a2a.console.reply." + crReplyToken[:31] + "g",
		"a2a.console.reply.",
		"a2a.console.read.conversations",
		"chat.console." + crReplyToken + ".out",
		"_INBOX.web-console." + crReplyToken,
		"",
	} {
		if lib.ValidConsoleTurnReplySubject(bad) {
			t.Errorf("%q was taken as a reply subject", bad)
		}
	}
}

// A turn's reply subject receives every frame the gateway publishes on the
// conversation's .out, posts and edits alike, while .out still receives
// them. The next turn's subject replaces it.
func TestATurnsReplySubjectGetsTheConversationsOutput(t *testing.T) {
	r := startConsoleRig(t)
	out, err := r.browser.SubscribeSync("chat.console.tab-r.out")
	if err != nil {
		t.Fatal(err)
	}
	reply, err := r.browser.SubscribeSync(lib.ConsoleTurnReplySubject(crReplyToken))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.send(t, "tab-r", ConsoleInFrame{MessageID: "m1", Text: "hello", ReplySubject: lib.ConsoleTurnReplySubject(crReplyToken)})
	waitFor(t, "inbound", func() bool { return len(r.inbound()) == 1 })
	if got := r.inbound()[0].ConsoleReplySubject; got != lib.ConsoleTurnReplySubject(crReplyToken) {
		t.Fatalf("inbound carries reply subject %q", got)
	}
	// Nothing is mirrored until the gateway admits the turn.
	if _, err := r.adapter.Post("console:tab-r", "before admission"); err != nil {
		t.Fatal(err)
	}
	if _, err := out.NextMsg(5 * time.Second); err != nil {
		t.Fatal(err)
	}
	if m, err := reply.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("a turn not yet admitted got %s on its reply subject", m.Data)
	}
	r.adapter.AcceptReply("console:tab-r", lib.ConsoleTurnReplySubject(crReplyToken))
	id, err := r.adapter.Post("console:tab-r", "working")
	if err != nil {
		t.Fatal(err)
	}
	if err := r.adapter.Edit("console:tab-r", id, "done"); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ {
		if _, err := out.NextMsg(5 * time.Second); err != nil {
			t.Fatalf(".out frame %d: %v", i, err)
		}
		if _, err := reply.NextMsg(5 * time.Second); err != nil {
			t.Fatalf("reply frame %d: %v", i, err)
		}
	}
	// The next turn names another subject: the first one gets nothing more.
	const next = "fedcba9876543210fedcba9876543210"
	second, err := r.browser.SubscribeSync(lib.ConsoleTurnReplySubject(next))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-r", lib.ConsoleTurnReplySubject(next))
	if _, err := r.adapter.Post("console:tab-r", "second answer"); err != nil {
		t.Fatal(err)
	}
	if _, err := second.NextMsg(5 * time.Second); err != nil {
		t.Fatalf("the second turn's subject got nothing: %v", err)
	}
	if m, err := reply.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("the first turn's subject still got %s", m.Data)
	}
	// An admitted turn that names none stops the mirror.
	r.adapter.AcceptReply("console:tab-r", "")
	if _, err := r.adapter.Post("console:tab-r", "third answer"); err != nil {
		t.Fatal(err)
	}
	if m, err := second.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("a cleared reply subject still got %s", m.Data)
	}
}

// A reply subject the gateway doesn't take is ignored, logged bounded, and
// the output goes to .out alone.
func TestARefusedReplySubjectLeavesOutputOnOutAlone(t *testing.T) {
	for _, bad := range []string{"a2a.console.reply.>", "a2a.console.reply." + crReplyToken + ".x", "_INBOX.web-console.x"} {
		r := startConsoleRig(t)
		all, err := r.browser.SubscribeSync(">")
		if err != nil {
			t.Fatal(err)
		}
		_ = r.browser.Flush()
		r.send(t, "tab-x", ConsoleInFrame{MessageID: "m1", Text: "hello", ReplySubject: bad})
		waitFor(t, "inbound", func() bool { return len(r.inbound()) == 1 })
		if got := r.inbound()[0].ConsoleReplySubject; got != "" {
			t.Fatalf("%q: inbound carries %q", bad, got)
		}
		r.adapter.AcceptReply("console:tab-x", bad)
		if _, err := r.adapter.Post("console:tab-x", "answer"); err != nil {
			t.Fatal(err)
		}
		deadline := time.Now().Add(time.Second)
		for time.Now().Before(deadline) {
			m, err := all.NextMsg(200 * time.Millisecond)
			if err != nil {
				continue
			}
			if m.Subject != "chat.console.tab-x.in" && m.Subject != "chat.console.tab-x.out" {
				t.Fatalf("%q: output also went to %s", bad, m.Subject)
			}
		}
		if !strings.Contains(r.logs.String(), "console reply subject ignored") {
			t.Errorf("%q: no warning logged", bad)
		}
	}
}

// A reply subject stops receiving once consoleReplyTTL has passed.
func TestAReplySubjectLapses(t *testing.T) {
	r := startConsoleRig(t)
	now := time.Now()
	r.adapter.mu.Lock()
	r.adapter.now = func() time.Time { return now }
	r.adapter.mu.Unlock()
	reply, err := r.browser.SubscribeSync(lib.ConsoleTurnReplySubject(crReplyToken))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-t", lib.ConsoleTurnReplySubject(crReplyToken))
	r.adapter.mu.Lock()
	r.adapter.now = func() time.Time { return now.Add(consoleReplyTTL) }
	r.adapter.mu.Unlock()
	if _, err := r.adapter.Post("console:tab-t", "late"); err != nil {
		t.Fatal(err)
	}
	if m, err := reply.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("a lapsed reply subject got %s", m.Data)
	}
}

type recordingReplySink struct {
	mu    sync.Mutex
	calls []string
}

func (s *recordingReplySink) AcceptReply(conversation, subject string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.calls = append(s.calls, conversation+" "+subject)
}

func (s *recordingReplySink) got() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.calls...)
}

// The gateway hands a console turn's reply subject on only once it admits
// the turn: on an owned conversation, another person's turn is refused
// before its subject is taken, so it can't redirect the owner's output.
func TestOnlyAnAdmittedConsoleTurnSetsTheReplySubject(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	sink := &recordingReplySink{}
	r.g.SetConsoleReplySink(sink)
	conv := "console:" + crTokenA
	const aliceReply, bobReply = "a2a.console.reply.0123456789abcdef0123456789abcdef", "a2a.console.reply.fedcba9876543210fedcba9876543210"
	turn := func(sub, id, reply string) InboundMessage {
		return InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm",
			AuthorID: consolePersonPrefix + consolePersonID(crIssuer, sub), ConsolePerson: consolePersonID(crIssuer, sub), MessageID: id, Text: "hello from " + sub, ConsoleReplySubject: reply}
	}
	r.adapter.inbox <- turn("alice", "m1", aliceReply)
	waitFor(t, "alice's subject taken", func() bool { g := sink.got(); return len(g) == 1 && g[0] == conv+" "+aliceReply })
	r.adapter.inbox <- turn("bob", "m2", bobReply)
	waitFor(t, "bob is refused", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		for _, p := range r.adapter.posts {
			if p.Conversation == conv && p.Text == consoleOwnerNotice {
				return true
			}
		}
		return false
	})
	if g := sink.got(); len(g) != 1 {
		t.Fatalf("after bob's refused turn the sink got %v; want alice's alone", g)
	}
	// The refusal went to bob's own subject, not alice's mirror.
	r.adapter.mu.Lock()
	subjects := append([]string(nil), r.adapter.refusalSubjects...)
	r.adapter.mu.Unlock()
	if len(subjects) != 1 || subjects[0] != bobReply {
		t.Fatalf("refusal subjects = %v, want bob's alone", subjects)
	}
}

// The answer itself, a task's terminal frame and a card's notify frame,
// which go out bounded, reaches the reply subject too.
func TestATurnsAnswerReachesItsReplySubject(t *testing.T) {
	r := startConsoleRig(t)
	reply, err := r.browser.SubscribeSync(lib.ConsoleTurnReplySubject(crReplyToken))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-a", lib.ConsoleTurnReplySubject(crReplyToken))
	if err := r.adapter.PostTerminal("console:tab-a", ConsoleTerminal{TaskID: "task-1", State: lib.StateCompleted, Text: "the answer"}); err != nil {
		t.Fatal(err)
	}
	if _, err := r.adapter.PostNotifyFrame("console:tab-a", "", "a card's report", "task-1", true, false); err != nil {
		t.Fatal(err)
	}
	for i, want := range []string{"the answer", "a card's report"} {
		m, err := reply.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatalf("frame %d: %v", i, err)
		}
		if !strings.Contains(string(m.Data), want) {
			t.Fatalf("frame %d = %s, want %q", i, m.Data, want)
		}
	}
}

// An admitted turn on an owned conversation that names no reply subject
// clears the last one. A turn with no login token, the shared read-tier
// principal on an unowned conversation (a port-forward, #9208), gets its
// reply subject taken, so its answer reaches it.
func TestTheGatewayClearsOrTakesTheReplySubject(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	sink := &recordingReplySink{}
	r.g.SetConsoleReplySink(sink)
	owned := "console:" + crTokenA
	const sub = "a2a.console.reply.0123456789abcdef0123456789abcdef"
	verified := func(conv, id, reply string) InboundMessage {
		return InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm",
			AuthorID: consolePersonPrefix + consolePersonID(crIssuer, "alice"), ConsolePerson: consolePersonID(crIssuer, "alice"), MessageID: id, Text: "hi " + id, ConsoleReplySubject: reply}
	}
	r.adapter.inbox <- verified(owned, "m1", sub)
	waitFor(t, "the subject taken", func() bool { g := sink.got(); return len(g) == 1 && g[0] == owned+" "+sub })
	r.adapter.inbox <- verified(owned, "m2", "")
	waitFor(t, "the subject cleared", func() bool { g := sink.got(); return len(g) == 2 && g[1] == owned+" " })

	unowned := "console:" + crTokenB
	r.adapter.inbox <- InboundMessage{Conversation: unowned, Backend: consoleBackend, Kind: "dm",
		AuthorID: consoleAuthor, MessageID: "u1", Text: "hi", ConsoleReplySubject: sub}
	waitFor(t, "the unowned turn handled", func() bool { g := sink.got(); return len(g) == 3 })
	if g := sink.got(); g[2] != unowned+" "+sub {
		t.Fatalf("a no-token turn on an unowned conversation set %q; want its reply subject", g[2])
	}
	// It ran as the shared principal, at read.
	rec, err := r.g.reg.Get(context.Background(), unowned)
	if err != nil || rec == nil || rec.Owner != nil {
		t.Fatalf("the unowned conversation = %+v, %v; want no owner", rec, err)
	}
	if tier := r.g.tierOf(TaskRequester{Backend: consoleBackend, Subject: requesterSubject(r.g.ps, consoleBackend, consoleAuthor)}); tier != capability.TierRead {
		t.Fatalf("the shared console principal runs at %s, want read", tier)
	}
}

// A terminal frame names the inbound frame its chain answers, on the wire
// as inReplyTo, as a profile task's status line does.
func TestATerminalFrameNamesTheFrameItAnswers(t *testing.T) {
	r := startConsoleRig(t)
	sub, err := r.browser.SubscribeSync("chat.console.tab-i.out")
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	if err := r.adapter.PostTerminal("console:tab-i", ConsoleTerminal{TaskID: "task-1", Addressee: "platform", State: lib.StateCompleted, Text: "all green", InReplyTo: "m1"}); err != nil {
		t.Fatal(err)
	}
	m, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatal(err)
	}
	const want = `{"messageId":"r-task-1-completed","text":"all green","kind":"result","state":"completed","addressee":"platform","taskId":"task-1","inReplyTo":"m1"}`
	if string(m.Data) != want {
		t.Fatalf("frame = %s, want %s", m.Data, want)
	}
}

// A message on a conversation whose opening turn waits in the session cap's
// line is taken (the conversation has no owner yet), and its reply subject
// with it. When the opener's retry then claims the conversation, the
// opener's subject replaces it, so a subject named before the claim never
// carries over into the owned conversation. An ordinary retry leaves the
// mapping be.
func TestARetryThatClaimsTheConversationRetakesItsReplySubject(t *testing.T) {
	key := "console:" + crTokenA
	g := &Gateway{ps: crPS, log: slog.Default()}
	sink := &recordingReplySink{}
	g.SetConsoleReplySink(sink)
	g.capQueue = []*capWaiter{{key: key}}
	const aliceReply, bobReply = "a2a.console.reply.0123456789abcdef0123456789abcdef", "a2a.console.reply.fedcba9876543210fedcba9876543210"
	turn := func(sub string, retry uint64, reply string) InboundMessage {
		return InboundMessage{Backend: consoleBackend, ConsolePerson: consolePersonID(crIssuer, sub), AuthorID: consolePersonPrefix + consolePersonID(crIssuer, sub), capRetry: retry, ConsoleReplySubject: reply}
	}
	rec := &SessionRecord{Key: key}
	admit := func(m InboundMessage) {
		had := rec.Owner != nil
		if _, ok := g.consoleOwnerCheck(rec, m); !ok {
			t.Fatalf("%s refused", m.ConsolePerson)
		}
		g.takeConsoleReply(rec, m, !had && rec.Owner != nil)
	}
	// bob's message while alice's opener waits, the conversation unowned:
	// taken, but it doesn't replace the opener's subject, since the
	// opener's queued and stopped notices go out with no retry to re-take
	// it.
	admit(turn("bob", 0, bobReply))
	if g := sink.got(); len(g) != 0 {
		t.Fatalf("a message behind the parked opener took the subject: %v", g)
	}
	admit(turn("alice", 1, aliceReply))
	if rec.Owner == nil || *rec.Owner != *crPerson("alice") {
		t.Fatalf("owner = %v, want alice", rec.Owner)
	}
	got := sink.got()
	if len(got) != 1 || got[0] != key+" "+aliceReply {
		t.Fatalf("sink = %v; want alice's subject alone", got)
	}
	// A retry that claims nothing leaves the mapping alone.
	admit(turn("alice", 2, ""))
	if g := sink.got(); len(g) != 1 {
		t.Fatalf("an ordinary retry changed the mapping: %v", g)
	}
}

// A frame the adapter refuses (here, one too large) has its notice published
// on .out and on that frame's own reply subject, never on the
// conversation's current one, which is another turn's.
func TestARefusedFramesNoticeReachesItsSenderNotTheMirror(t *testing.T) {
	r := startConsoleRig(t)
	const mine, others = "a2a.console.reply.0123456789abcdef0123456789abcdef", "a2a.console.reply.fedcba9876543210fedcba9876543210"
	out, _ := r.browser.SubscribeSync("chat.console.tab-n.out")
	own, _ := r.browser.SubscribeSync(mine)
	current, _ := r.browser.SubscribeSync(others)
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-n", others)
	r.send(t, "tab-n", ConsoleInFrame{MessageID: "m1", Text: strings.Repeat("x", consoleTextCap+1), ReplySubject: mine})
	if _, err := out.NextMsg(5 * time.Second); err != nil {
		t.Fatalf(".out got no notice: %v", err)
	}
	if m, err := own.NextMsg(5 * time.Second); err != nil || !strings.Contains(string(m.Data), "not sent") {
		t.Fatalf("the sender's subject got %v, %v", m, err)
	}
	if m, err := current.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("the current mirror got the refusal: %s", m.Data)
	}
}

package gateway

import (
	"strings"
	"testing"
	"time"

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
	r.send(t, "tab-r", ConsoleInFrame{MessageID: "m2", Text: "again", ReplySubject: lib.ConsoleTurnReplySubject(next)})
	waitFor(t, "second inbound", func() bool { return len(r.inbound()) == 2 })
	if _, err := r.adapter.Post("console:tab-r", "second answer"); err != nil {
		t.Fatal(err)
	}
	if _, err := second.NextMsg(5 * time.Second); err != nil {
		t.Fatalf("the second turn's subject got nothing: %v", err)
	}
	if m, err := reply.NextMsg(300 * time.Millisecond); err == nil {
		t.Fatalf("the first turn's subject still got %s", m.Data)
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
	r.send(t, "tab-t", ConsoleInFrame{MessageID: "m1", Text: "hello", ReplySubject: lib.ConsoleTurnReplySubject(crReplyToken)})
	waitFor(t, "inbound", func() bool { return len(r.inbound()) == 1 })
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

package gateway

import (
	"fmt"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// A button drawn before an incident option's reply named the option alone
// still carries "<label> — apply Option B". Its click is the fixed reply on
// every backend: the label does not reach the turn.
// A click whose text is not exactly its button's label and a fixed reply
// keeps its words.

func TestSlackClickOnALedOptionReplyIsTheFixedReply(t *testing.T) {
	cases := []struct{ label, value, want string }{
		{"Raise the memory limit", "Raise the memory limit — apply Option B", "apply Option B"},
		{"Lower the node pool max", "Lower the node pool max — apply", "apply"},
		// Slack sends the clicked button's text with its entities escaped.
		{"Scale &amp; wait", "Scale & wait — apply Option A", "apply Option A"},
		// A reply that names the option alone already.
		{"Raise the memory limit", "apply Option B", "apply Option B"},
		// Other choices' replies, one that only ends like an option reply included.
		{"Option A", "Option A: restart", "Option A: restart"},
		{"Fix first issue", "Fix first issue: istiod — apply Option B", "Fix first issue: istiod — apply Option B"},
		{"Roll back — apply", "Roll back — apply", "Roll back — apply"},
		// Led by other words than the button's label: not that form.
		{"Restore the secret", "Roll back to 14:02 — apply Option B", "Roll back to 14:02 — apply Option B"},
	}
	for i, c := range cases {
		a, _ := newUXSlackAdapter(&fakeSlackAPI{})
		msg, ok := a.interactive(clickPayload(t, "U1", "T1", "C1", "40.0", "kage.choice.1", c.label, c.value, fmt.Sprintf("6%d.0", i)))
		if !ok || !msg.Click || msg.Text != c.want {
			t.Errorf("label %q value %q: turn = %+v ok=%v, want the text %q", c.label, c.value, msg, ok, c.want)
		}
	}
}

func TestGchatClickOnALedOptionReplyIsTheFixedReply(t *testing.T) {
	// The fixture's clicked button reads "Look at the first one" in the event's copy of the message.
	const led = "Look at the first one — apply Option A"
	click := func(t *testing.T, a *GoogleChatAdapter, edit func(*gchatEvent)) string {
		t.Helper()
		ev := gchatClickEvent(t)
		ev.click.Parameters[gchatChatParamReply] = led
		if edit != nil {
			edit(ev)
		}
		msg, reason := a.classify(ev)
		if reason != "" || !msg.Click {
			t.Fatalf("click: %+v %s", msg, reason)
		}
		return msg.Text
	}
	t.Run("a remembered question", func(t *testing.T) {
		// The record's label, not the one in the event's copy of the message: the two differ
		// here, and only the record's leads the reply.
		const remembered = "Restore the secret"
		f := newFakeChatRelay(t)
		f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/_c2fixtureAA/messages/BOT1.BOT1"}
		a := newTestGchatAdapterWithRelay(t, f)
		question := &chatmsg.Message{Schema: chatmsg.Schema, Headline: "Which cluster?",
			Choices: []chatmsg.Choice{{Text: remembered, Reply: remembered + " — apply Option A"}, {Text: "Skip"}}}
		if _, err := a.PostMessage("gchat:dm/spaces/_c2fixtureAA", OutMessage{Text: "fallback", Chat: question}); err != nil {
			t.Fatal(err)
		}
		got := click(t, a, func(ev *gchatEvent) {
			ev.click.Parameters[gchatChatParamReply] = remembered + " — apply Option A"
		})
		if got != "apply Option A" {
			t.Errorf("turn text = %q, want the fixed reply", got)
		}
	})
	t.Run("a question posted before a restart", func(t *testing.T) {
		// The label is the clicked button's, in the event's copy of the message.
		a := newTestGchatAdapterWithRelay(t, newFakeChatRelay(t))
		if got := click(t, a, nil); got != "apply Option A" {
			t.Errorf("turn text = %q, want the fixed reply", got)
		}
	})
	t.Run("no label to check the reply against", func(t *testing.T) {
		a := newTestGchatAdapterWithRelay(t, newFakeChatRelay(t))
		got := click(t, a, func(ev *gchatEvent) { delete(ev.click.Parameters, gchatChatParamChoice) })
		if got != led {
			t.Errorf("turn text = %q, want the reply as it came", got)
		}
	})
}

func TestTeamsPressOnALedOptionReplyIsTheFixedReply(t *testing.T) {
	cases := []struct{ reply, label, want string }{
		{"Yes — apply Option B", "Yes", "apply Option B"},
		{"Yes — apply", "Yes", "apply"},
		{"yes, restart it", "Yes", "yes, restart it"},
		{"Yes — apply Option B", "", "Yes — apply Option B"},
		{"No — apply Option B", "Yes", "No — apply Option B"},
	}
	for i, c := range cases {
		// A question the adapter remembers, and one posted before a restart.
		remembered, _ := askedTeamsAdapter(t)
		relay := newFakeTeamsRelay(t, nil)
		restarted := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
		for name, a := range map[string]*TeamsAdapter{"remembered": remembered, "restarted": restarted} {
			press := testTeamsPress(fmt.Sprintf("f:4%d", i), testTeamsPosted, teamsChoice(c.reply, 0, c.label))
			msg, reason := a.classify(decodeTeamsActivity(t, press))
			if reason != "" || !msg.Click || msg.Text != c.want {
				t.Errorf("%s, reply %q label %q: press = %+v %s, want the text %q", name, c.reply, c.label, msg, reason, c.want)
			}
		}
	}
}

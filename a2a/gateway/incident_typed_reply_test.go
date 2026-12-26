package gateway

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/slack-go/slack"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// A typed reply in the thread of an incident alert, on Slack and on
// Microsoft Teams. The alert is a home post that starts as text; its triage
// edits it in place into a chat message with one option button for each
// proposed fix (a fixed option reply, "apply Option B") and a link button
// for each console link.
const (
	// incidentAlertCase is the shared case of an alert with lettered options
	// (tests/conformance/chat), the message that the triage of an incident
	// sends.
	incidentAlertCase = "incident-lettered-options"
	// incidentAlertText is the alert before its triage.
	incidentAlertText = "payments-api in seeded-debug keeps crashing. Looking now."
	// slackLinkActionPrefix begins the action_id of each link button.
	slackLinkActionPrefix = slackChatActionPrefix + "." + slackChatLinkAction + "."
)

// incidentTypedReplies are the replies that a person types in the thread of
// the alert, and whether each one answers the alert. A reply that is no
// gateway command answers it, a typed option reply included; a command the
// gateway reads itself does not.
var incidentTypedReplies = []struct {
	name    string
	text    string
	answers bool
}{
	{"a reply that names no option", "why did the secret go missing?", true},
	{"a typed option reply", "apply Option B", true},
	{"a gateway command", "stop", false},
}

// incidentAlertMessage is the chat message of the shared incident case.
func incidentAlertMessage(t *testing.T) *chatmsg.Message {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(chatCasesDir, incidentAlertCase+".json"))
	if err != nil {
		t.Fatal(err)
	}
	var c goldenCase
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	if len(c.Expected) != 1 || c.Expected[0] == nil {
		t.Fatalf("the case %s has %d expected messages, want one", incidentAlertCase, len(c.Expected))
	}
	m, err := chatmsg.Parse(c.Expected[0].Chat)
	if err != nil {
		t.Fatal(err)
	}
	if len(m.Choices) == 0 || len(m.Links) == 0 {
		t.Fatalf("the case %s has %d choices and %d links, want both", incidentAlertCase, len(m.Choices), len(m.Links))
	}
	return &m
}

// On Slack, a reply typed in the alert's thread that is no gateway command
// answers the alert as it answers each open question: the option buttons
// go, the link buttons stay, and the alert gains "✓ <name>: <the reply's
// first words>". A command leaves the alert as it is.
func TestSlackTypedReplyInAnIncidentAlertsThreadReplacesItsOptionButtons(t *testing.T) {
	for _, tc := range incidentTypedReplies {
		t.Run(tc.name, func(t *testing.T) {
			api := &fakeSlackAPI{users: map[string]*slack.User{"U1": {Name: "jay"}}}
			a, _ := newUXSlackAdapter(api)
			alert := incidentAlertMessage(t)
			ts, thread, err := a.PostNotifyMessage("C0HOME", "", OutMessage{Text: incidentAlertText})
			if err != nil {
				t.Fatal(err)
			}
			if err := a.EditNotifyMessage("C0HOME", thread, ts, OutMessage{Text: alert.Headline, Chat: alert}); err != nil {
				t.Fatal(err)
			}
			if len(api.updated) != 1 {
				t.Fatalf("updates = %+v, want the triage's one edit of the alert", api.updated)
			}
			if b := api.updatedBlocks[0]; strings.Count(b, slackChoiceActionPrefix) != len(alert.Choices) || strings.Count(b, slackLinkActionPrefix) != len(alert.Links) {
				t.Fatalf("the triaged alert does not have %d option buttons and %d link buttons: %s", len(alert.Choices), len(alert.Links), b)
			}
			conv := slackConversationID(slackChannelTypeChannel, "C0HOME", thread)
			reply := InboundMessage{Conversation: conv, AuthorID: "U1", MessageID: "1000.0", Text: tc.text}
			a.notePending(reply)
			a.InboundVerified(conv, reply.MessageID, true)
			if !tc.answers {
				if len(api.updated) != 1 {
					t.Fatalf("updates = %+v, want no rewrite of the alert after a command", api.updated)
				}
				return
			}
			if len(api.updated) != 2 || api.updated[1].ts != ts {
				t.Fatalf("updates = %+v, want the alert rewritten one time after the reply", api.updated)
			}
			blocks := api.updatedBlocks[1]
			if strings.Contains(blocks, slackChoiceActionPrefix) {
				t.Errorf("the alert kept an option button after a typed reply: %s", blocks)
			}
			if got := strings.Count(blocks, slackLinkActionPrefix); got != len(alert.Links) {
				t.Errorf("the alert has %d link buttons after a typed reply, want %d: %s", got, len(alert.Links), blocks)
			}
			if !strings.Contains(blocks, "✓ jay: "+tc.text) {
				t.Errorf("the alert has no answered line with the typed words: %s", blocks)
			}
		})
	}
}

// On Microsoft Teams, a reply typed in the alert's thread that mentions the
// agent and is no gateway command does the same: the card is drawn again
// with the link buttons alone and the answered line at its end. A command
// leaves the card as it is.
func TestTeamsTypedReplyInAnIncidentAlertsThreadReplacesItsOptionButtons(t *testing.T) {
	for _, tc := range incidentTypedReplies {
		t.Run(tc.name, func(t *testing.T) {
			relay := newFakeTeamsRelay(t, nil)
			a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
			alert := incidentAlertMessage(t)
			home, _, _ := strings.Cut(testTeamsChannel, teamsThreadToken)
			id, landed, err := a.PostNotifyMessage(home, "", OutMessage{Text: incidentAlertText})
			if err != nil {
				t.Fatal(err)
			}
			if err := a.EditNotifyMessage(home, landed, id, OutMessage{Text: alert.Headline, Chat: alert}); err != nil {
				t.Fatal(err)
			}
			var options, links []string
			for _, choice := range alert.Choices {
				options = append(options, choice.Text)
			}
			for _, link := range alert.Links {
				links = append(links, link.Text)
			}
			if got, want := teamsActionTitles(teamsCallActions(t, relay, 1)), strings.Join(append(options, links...), ","); got != want {
				t.Fatalf("the triaged alert has the buttons %q, want the options and the links %q", got, want)
			}
			typed := testTeamsActivity("f:81", "<at>Kage</at> "+tc.text)
			typed["conversation"] = map[string]any{"id": landed, "conversationType": "channel", "tenantId": testTeamsTenant}
			msg, reason := a.classify(decodeTeamsActivity(t, typed))
			if reason != "" || msg.Click {
				t.Fatalf("the typed reply is %+v (%q), want a typed turn", msg, reason)
			}
			a.InboundVerified(msg.Conversation, msg.MessageID, true)
			a.rewrites.Wait()
			if !tc.answers {
				if n := teamsCallCount(relay); n != 2 {
					t.Fatalf("%d calls, want no redraw of the alert after a command", n)
				}
				return
			}
			if n := teamsCallCount(relay); n != 3 {
				t.Fatalf("%d calls, want the post, the triage's edit and one redraw of %s", n, id)
			}
			if got, want := teamsActionTitles(teamsCallActions(t, relay, 2)), strings.Join(links, ","); got != want {
				t.Errorf("the redrawn alert has the buttons %q, want the link buttons alone %q", got, want)
			}
			if text := teamsCallText(t, relay, 2); !strings.HasSuffix(text, "✓ hangdng: "+tc.text) {
				t.Errorf("the redrawn alert reads %q, want the answered line with the typed words at its end", text)
			}
		})
	}
}

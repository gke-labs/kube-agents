package gateway

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/bwmarrin/discordgo"
)

// fakeConfirm is one Confirm control the fake drew (PostConfirm).
type fakeConfirm struct {
	Conversation string
	MessageID    string
	ConfirmControl
}

// PostConfirm draws c when the fake is set to draw Confirm controls
// (drawsConfirm), as a message of its own with an id of its own; otherwise,
// on a discord: conversation, it posts the summary as Discord's adapter does
// (confirmTypedText), and anywhere else it draws none. With failConfirm set
// the post fails.
func (a *fakeAdapter) PostConfirm(conversation string, c ConfirmControl) (string, error) {
	a.mu.Lock()
	if a.failConfirm {
		a.mu.Unlock()
		return "", errors.New("fake confirm post failure")
	}
	if !a.drawsConfirm {
		a.mu.Unlock()
		if backendPrefix(conversation) == discordBackend {
			return a.Post(conversation, confirmTypedText(c.Summary))
		}
		return "", errNoConfirmControl
	}
	defer a.mu.Unlock()
	a.nextID++
	id := fmt.Sprintf("confirm-%d", a.nextID)
	a.confirms = append(a.confirms, fakeConfirm{conversation, id, c})
	return id, nil
}

func (a *fakeAdapter) confirmsCopy() []fakeConfirm {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]fakeConfirm(nil), a.confirms...)
}

// editedTo reports an edit of message whose text holds needle.
func (a *fakeAdapter) editedTo(message, needle string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	for _, e := range a.edits {
		if e.MessageID == message && strings.Contains(e.Text, needle) {
			return true
		}
	}
	return false
}

// hostileSummary is a summary that passes offerSummaryWellFormed and that
// would ping, break a line or format if rendered raw.
const hostileSummary = "ping <!channel> <@U123> @everyone @here then more *bold* _italic_ ~strike~ `code` https://evil.example/x <https://evil.example|click>"

// assertConfirmEscaped fails when s carries any of hostileSummary's
// mentions, separators, emphasis or code marks, link syntax or bare URL
// scheme, or runs past max runes.
func assertConfirmEscaped(t *testing.T, what, s string, max int) {
	t.Helper()
	for _, bad := range []string{"<!channel>", "<@U", "@everyone", "@here", " ", " ", "\n", "<https:", "<", ">", "*", "_", "~", "`", "://"} {
		if strings.Contains(s, bad) {
			t.Errorf("%s %q holds %q", what, s, bad)
		}
	}
	if max > 0 && utf8.RuneCountInString(s) > max {
		t.Errorf("%s %q is %d runes, over %d", what, s, utf8.RuneCountInString(s), max)
	}
}

// The summary is one line that mentions nobody, formats nothing and links
// nowhere, and the label is cut to the backends' limit.
func TestConfirmControl_TheSummaryIsEscaped(t *testing.T) {
	if !offerSummaryWellFormed(hostileSummary) {
		t.Fatal("the hostile summary would make no offer; the test is moot")
	}
	text := confirmSummaryText(hostileSummary)
	assertConfirmEscaped(t, "text", text, 0)
	if !strings.Contains(text, "then more") {
		t.Errorf("text %q: the separators should read as spaces", text)
	}
	label := confirmLabel(hostileSummary)
	assertConfirmEscaped(t, "label", label, confirmLabelMax)
	if !strings.HasPrefix(label, confirmLabelPrefix) || !strings.HasSuffix(label, "…") {
		t.Errorf("label %q, want the prefix and a cut", label)
	}
	if got := confirmLabel("raise replicas"); got != "Confirm: raise replicas" {
		t.Errorf("a short label = %q", got)
	}
}

// confirmBackend is a backend that draws the control, as its rig needs it.
type confirmBackend struct {
	name, backend, conv, kind string
	// convB is another conversation on the backend, where conv's offer is
	// foreign.
	convB            string
	requester, other string
	// msgID names a typed message on the backend.
	msgID func(n int) string
	// viewer is a click's user name, on Google Chat alone.
	viewer map[string]string
	cfg    func(t *testing.T) func(*Config)
}

func confirmBackends() []confirmBackend {
	return []confirmBackend{
		{
			name: "slack", backend: slackBackend, conv: "slack:C1/40.0", convB: "slack:C1/41.0", kind: sessionKindGroup, requester: "U1", other: "U2",
			msgID: func(n int) string { return fmt.Sprintf("%d.0", 100+n) },
			cfg: func(t *testing.T) func(*Config) {
				mapFile := filepath.Join(t.TempDir(), "principal-map")
				if err := os.WriteFile(mapFile, []byte("U1 test:one\nU2 test:two\n"), 0o600); err != nil {
					t.Fatal(err)
				}
				return func(c *Config) { c.PrincipalMapPath, c.SlackAllowedUsers = mapFile, []string{"U1", "U2"} }
			},
		},
		{
			name: "gchat", backend: gchatBackend, conv: "gchat:spaces/S1/threads/T-confirm", convB: "gchat:spaces/S1/threads/T-confirm-b", kind: sessionKindGroup,
			requester: gateRequester, other: gateOther, viewer: gateViewers,
			msgID: func(n int) string { return fmt.Sprintf("spaces/S1/messages/M%d", n) },
			cfg: func(*testing.T) func(*Config) {
				return func(c *Config) { c.GchatAllowedUsers = []string{gateRequester, gateOther} }
			},
		},
		{
			name: "teams", backend: teamsBackend, conv: teamsGateChannel, convB: "teams:19:gate@thread.tacv2;messageid=1794603936999", kind: sessionKindGroup,
			requester: teamsGateRequester, other: teamsGateOther,
			msgID: func(n int) string { return fmt.Sprintf("17946039361%02d", n) },
			cfg: func(*testing.T) func(*Config) {
				return func(c *Config) { c.TeamsAllowedUsers = []string{teamsGateRequester, teamsGateOther} }
			},
		},
	}
}

// controlRig is a rig on b's backend whose fake draws Confirm controls.
func controlRig(t *testing.T, b confirmBackend) *rig {
	t.Helper()
	r := startRigOnBackend(t, b.backend, nil, b.cfg(t))
	r.adapter.mu.Lock()
	r.adapter.drawsConfirm = true
	r.adapter.mu.Unlock()
	return r
}

// askAndComplete runs a typed ask from b's requester, the n-th task, whose
// task completes with reply, and waits for the task's end.
func askAndComplete(t *testing.T, r *rig, b confirmBackend, n int, reply string) *SessionRecord {
	t.Helper()
	r.adapter.inbox <- InboundMessage{Conversation: b.conv, Kind: b.kind, AuthorID: b.requester, MessageID: b.msgID(n), Text: "what would you change?"}
	origin := nextTask(t, r, "platform", n)
	completeTask(t, r.execFor(t, origin, "platform"), reply)
	return waitForRecord(t, r, b.conv, "the task's end", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && ref.ID != "" && rec.ActiveTask == nil
	})
}

// pressConfirm presses the Confirm control of offer as who, as the backend's
// adapter hands the press over.
func pressConfirm(r *rig, b confirmBackend, who, id, offer string) {
	r.adapter.inbox <- InboundMessage{Conversation: b.conv, Kind: b.kind, AuthorID: who, MessageID: id,
		Intent: IntentConfirm, OfferID: offer, Click: true, Viewer: b.viewer[who]}
}

// confirmRefusals counts the refusals the presser has been told: privately
// on Google Chat, in the thread elsewhere.
func confirmRefusals(r *rig, b confirmBackend) int {
	if b.backend != gchatBackend {
		return postsContaining(r, noticeConfirmRefused)
	}
	n := 0
	for _, p := range r.adapter.privatePosts() {
		if strings.Contains(p.Text, noticeConfirmRefused) {
			n++
		}
	}
	return n
}

// refusedPress presses and waits for the n-th refusal, and checks no task
// past the want-th was submitted.
func refusedPress(t *testing.T, r *rig, b confirmBackend, who, id, offer string, n, want int) {
	t.Helper()
	pressConfirm(r, b, who, id, offer)
	waitFor(t, "the press's refusal", func() bool { return confirmRefusals(r, b) >= n })
	if got := taskEnvelopes(t, r, "platform"); len(got) != want {
		t.Fatalf("a refused press submitted a task: %d tasks, want %d", len(got), want)
	}
}

// On each backend that draws one, the reply that offers draws the Confirm
// control naming its offer, and a newer offer closes the older's control.
// A press on the replaced offer is refused; so is another member's press
// on the live one, with the backend's refusal (privately on Google Chat, in
// the thread elsewhere). The requester's press confirms once, with
// ChangeRequested on its task, and closes the control; their second press
// is refused.
func TestConfirmControl_APressConfirmsOnceOnEachBackend(t *testing.T) {
	t.Parallel()
	for _, b := range confirmBackends() {
		t.Run(b.name, func(t *testing.T) {
			t.Parallel()
			r := controlRig(t, b)
			first := askAndComplete(t, r, b, 1, "Option one.\n\n[confirm: first change]").Offer
			if first == nil {
				t.Fatal("no offer")
			}
			waitFor(t, "the first control", func() bool { return len(r.adapter.confirmsCopy()) == 1 })
			c := r.adapter.confirmsCopy()[0]
			if c.Conversation != b.conv || c.Offer != first.ID || c.Summary != "first change" {
				t.Fatalf("control %+v, want offer %s", c, first.ID)
			}
			waitForRecord(t, r, b.conv, "the control kept on the offer", func(rec *SessionRecord) bool {
				return rec.Offer != nil && rec.Offer.ControlMessageID == c.MessageID
			})

			second := askAndComplete(t, r, b, 2, "Option two.\n[confirm: second change]").Offer
			waitFor(t, "the second control", func() bool { return len(r.adapter.confirmsCopy()) == 2 })
			c2 := r.adapter.confirmsCopy()[1]
			if second == nil || c2.Offer != second.ID || second.ID == first.ID {
				t.Fatalf("second control %+v for offer %+v", c2, second)
			}
			if !r.adapter.editedTo(c.MessageID, confirmClosedReplaced) {
				t.Errorf("the replaced offer's control was not closed")
			}

			refusedPress(t, r, b, b.requester, b.msgID(10), first.ID, 1, 2)
			refusedPress(t, r, b, b.other, b.msgID(11), second.ID, 2, 2)
			if b.backend == gchatBackend {
				if got := r.adapter.privatePosts(); got[len(got)-1].Viewer != b.viewer[b.other] {
					t.Errorf("the refusal went to %q, want the presser", got[len(got)-1].Viewer)
				}
			}

			// The live offer's id pressed from another conversation is
			// refused: an offer is its own conversation's alone.
			elsewhere := b
			elsewhere.conv = b.convB
			refusedPress(t, r, elsewhere, b.requester, b.msgID(14), second.ID, 3, 2)

			pressConfirm(r, b, b.requester, b.msgID(12), second.ID)
			confirmed := nextTask(t, r, "platform", 3)
			waitForRecord(t, r, b.conv, "the confirmed task", func(rec *SessionRecord) bool {
				ref, ok := rec.TaskRefFor(confirmed.TaskID)
				return ok && ref.ChangeRequested
			})
			waitFor(t, "the control closed on the confirm", func() bool { return r.adapter.editedTo(c2.MessageID, confirmClosedConfirmed) })
			completeTask(t, r.execFor(t, confirmed, "platform"), "opened it")
			waitForRecord(t, r, b.conv, "the confirmed task's end", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })

			refusedPress(t, r, b, b.requester, b.msgID(13), second.ID, 4, 3)
			if got := len(r.adapter.confirmsCopy()); got != 2 {
				t.Errorf("controls drawn = %d, want 2: a reply with no offer draws none", got)
			}
		})
	}
}

// A reply with no offer draws no control, and the reply is posted.
func TestConfirmControl_AReplyWithoutAnOfferDrawsNone(t *testing.T) {
	t.Parallel()
	b := confirmBackends()[1]
	r := controlRig(t, b)
	rec := askAndComplete(t, r, b, 1, "Nothing to change.")
	waitFor(t, "the reply", func() bool { return postsContaining(r, "Nothing to change.") > 0 })
	if rec.Offer != nil || len(r.adapter.confirmsCopy()) != 0 {
		t.Fatalf("offer %+v, controls %+v: want none", rec.Offer, r.adapter.confirmsCopy())
	}
}

// Discord types its confirm: "confirm" alone, any case, trimmed, while an
// offer is live, confirms it.
func TestConfirmControl_DiscordTypedConfirmConfirms(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:typed-confirm/1"
	rec := offerFrom(t, r, conv, "m-1", "Bump the replicas.\n\n[confirm: raise prod-east replicas to 3]", 1)
	if rec.Offer == nil {
		t.Fatal("no offer")
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Text: "  Confirm \n"}
	confirmed := nextTask(t, r, "platform", 2)
	rec = waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(confirmed.TaskID)
		return ok && ref.ChangeRequested
	})
	if !rec.Offer.Used || !strings.Contains(string(confirmed.Payload), "raise prod-east replicas to 3") {
		t.Fatalf("offer %+v, ask %s: want it spent on the summary", rec.Offer, confirmed.Payload)
	}
}

// "confirm please" with a live offer, and "confirm" with none, are the asks
// they say, and confirm nothing.
func TestConfirmControl_DiscordOtherTextIsANormalAsk(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:typed-confirm/2"
	offerFrom(t, r, conv, "m-1", "Bump the replicas.\n\n[confirm: raise prod-east replicas to 3]", 1)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Text: "confirm please"}
	asked := nextTask(t, r, "platform", 2)
	rec := waitForRecord(t, r, conv, "the ask's entry", func(rec *SessionRecord) bool {
		_, ok := rec.TaskRefFor(asked.TaskID)
		return ok
	})
	if ref, _ := rec.TaskRefFor(asked.TaskID); ref.ChangeRequested || rec.Offer == nil || rec.Offer.Used ||
		!strings.Contains(string(asked.Payload), "confirm please") {
		t.Fatalf("ref %+v offer %+v ask %s: want a normal ask, the offer live", ref, rec.Offer, asked.Payload)
	}

	none := "discord:typed-confirm/3"
	r.adapter.inbox <- InboundMessage{Conversation: none, Kind: "dm", AuthorID: "1001", MessageID: "m-3", Text: "confirm"}
	plain := nextTask(t, r, "platform", 3)
	rec = waitForRecord(t, r, none, "the ask's entry", func(rec *SessionRecord) bool {
		_, ok := rec.TaskRefFor(plain.TaskID)
		return ok
	})
	if ref, _ := rec.TaskRefFor(plain.TaskID); ref.ChangeRequested || !strings.Contains(string(plain.Payload), "confirm") {
		t.Fatalf("ref %+v ask %s: want a normal ask", ref, plain.Payload)
	}
	if postsContaining(r, noticeConfirmRefused) != 0 {
		t.Fatal("a normal ask was refused as a confirm")
	}
}

// Another member's typed "confirm" is refused, and starts nothing.
func TestConfirmControl_DiscordNonRequestersTypedConfirmIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/typed-confirm"
	armOfferOn(t, r.g, conv, "group", discordBackend, "1001")
	refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1002", MessageID: "m-1", Text: "confirm"}, 1, 0)
}

// typedConfirm is Discord's alone: the same text on another backend, or
// with an intent of its own, is left as it is.
func TestConfirmControl_TypedConfirmIsDiscordsAlone(t *testing.T) {
	now := time.Now().UTC()
	rec := &SessionRecord{Offer: &ConfirmOffer{ID: "o1", Expires: now.Add(confirmOfferTTL)}}
	for name, tc := range map[string]struct {
		msg     InboundMessage
		backend string
		want    bool
	}{
		"discord":       {InboundMessage{Text: "CONFIRM"}, discordBackend, true},
		"slack":         {InboundMessage{Text: "confirm"}, slackBackend, false},
		"with words":    {InboundMessage{Text: "confirm it"}, discordBackend, false},
		"a cancel":      {InboundMessage{Text: "confirm", Intent: IntentCancel}, discordBackend, false},
		"confirmation":  {InboundMessage{Text: "confirmed"}, discordBackend, false},
		"empty message": {InboundMessage{Text: ""}, discordBackend, false},
	} {
		msg := tc.msg
		if got := typedConfirm(rec, &msg, tc.backend, now); got != tc.want || (got && (msg.OfferID != "o1" || msg.Text != "" || msg.Intent != IntentConfirm)) {
			t.Errorf("%s: typedConfirm = %v, msg %+v", name, got, msg)
		}
	}
	spent := &SessionRecord{Offer: &ConfirmOffer{ID: "o1", Expires: now.Add(confirmOfferTTL), Used: true}}
	if msg := (InboundMessage{Text: "confirm"}); typedConfirm(spent, &msg, discordBackend, now) {
		t.Error("a spent offer was typed-confirmed")
	}
}

// Slack draws the control as a section of plain text and one button whose
// action_id carries the offer, the summary escaped in both and in the
// notification text.
func TestConfirmControl_SlackDrawsAButtonNamingTheOffer(t *testing.T) {
	api := &fakeSlackAPI{}
	a := newTestSlackAdapter(api)
	ts, err := a.PostConfirm("slack:C1/40.0", ConfirmControl{Offer: "abc123", Summary: hostileSummary})
	if err != nil || ts == "" {
		t.Fatalf("post: %q %v", ts, err)
	}
	api.mu.Lock()
	posted := api.posted[0]
	api.mu.Unlock()
	if posted.channel != "C1" || posted.thread != "40.0" {
		t.Errorf("posted in %s/%s, want the conversation's thread", posted.channel, posted.thread)
	}
	assertConfirmEscaped(t, "notification text", posted.text, 0)
	// The closing edit's line goes through Edit's mrkdwn as any line does.
	if err := a.Edit("slack:C1/40.0", ts, confirmClosedConfirmed+confirmSummaryText(hostileSummary)); err != nil {
		t.Fatal(err)
	}
	api.mu.Lock()
	closed := api.updated[0].text
	api.mu.Unlock()
	assertConfirmEscaped(t, "closed line", closed, 0)
	blocks := slackConfirmBlocks(ConfirmControl{Offer: "abc123", Summary: hostileSummary})
	raw, _ := json.Marshal(blocks)
	var decoded []struct {
		Type string `json:"type"`
		Text struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"text"`
		Elements []struct {
			ActionID string `json:"action_id"`
			Text     struct {
				Type string `json:"type"`
				Text string `json:"text"`
			} `json:"text"`
		} `json:"elements"`
	}
	if err := json.Unmarshal(raw, &decoded); err != nil || len(decoded) != 2 || len(decoded[1].Elements) != 1 {
		t.Fatalf("blocks %s (%v)", raw, err)
	}
	if decoded[0].Text.Type != slackPlainText {
		t.Errorf("the summary renders as %s, want plain text", decoded[0].Text.Type)
	}
	assertConfirmEscaped(t, "section", decoded[0].Text.Text, 0)
	button := decoded[1].Elements[0]
	if button.ActionID != slackConfirmActionPrefix+"abc123" || button.Text.Type != slackPlainText {
		t.Errorf("button %+v", button)
	}
	assertConfirmEscaped(t, "label", button.Text.Text, confirmLabelMax)
}

// slackConfirmPayload is a press of the Confirm button with action_id, at
// actionTS.
func slackConfirmPayload(t *testing.T, actionID, actionTS string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(map[string]any{
		"type":      "block_actions",
		"user":      map[string]any{"id": "U1", "team_id": "T1"},
		"team":      map[string]any{"id": "T1"},
		"channel":   map[string]any{"id": "C1"},
		"container": map[string]any{"type": "message", "message_ts": "50.0", "channel_id": "C1", "thread_ts": "40.0"},
		"message":   map[string]any{"ts": "50.0", "thread_ts": "40.0", "text": "Confirm to go ahead: x"},
		"actions": []any{map[string]any{"type": "button", "action_id": actionID, "block_id": "b",
			"text": map[string]any{"type": "plain_text", "text": "Confirm: x"}, "action_ts": actionTS}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// A press of Slack's Confirm button is IntentConfirm naming the offer, with
// no text, from the presser, its id the press's own action_ts: a second
// press is a message of its own, a redelivery is dropped, and a button
// naming no offer is no turn.
func TestConfirmControl_SlackPressIsAConfirm(t *testing.T) {
	a, _ := newUXSlackAdapter(&fakeSlackAPI{team: "T1", members: []string{"U1"}})
	msg, ok := a.interactive(slackConfirmPayload(t, slackConfirmActionPrefix+"abc123", "62.0"))
	if !ok || msg.Intent != IntentConfirm || msg.OfferID != "abc123" || msg.Text != "" || msg.AuthorID != "U1" ||
		msg.MessageID != "62.0" || !msg.Click || msg.Conversation != "slack:C1/40.0" {
		t.Fatalf("press = %+v (%v)", msg, ok)
	}
	if _, ok := a.interactive(slackConfirmPayload(t, slackConfirmActionPrefix+"abc123", "62.0")); ok {
		t.Error("a redelivered press was a turn")
	}
	if again, ok := a.interactive(slackConfirmPayload(t, slackConfirmActionPrefix+"abc123", "63.0")); !ok || again.MessageID == msg.MessageID {
		t.Errorf("a second press = %+v (%v), want a turn with an id of its own", again, ok)
	}
	if got, ok := a.interactive(slackConfirmPayload(t, slackConfirmActionPrefix, "64.0")); ok {
		t.Errorf("a press naming no offer was a turn: %+v", got)
	}
}

// confirmButton reads the Confirm button of a create call's body: its
// label, function, and the conversation and offer it carries.
func confirmButton(t *testing.T, c relayCall) (text, label, function, conversation, offer string) {
	t.Helper()
	body := c.arguments["body"].(map[string]any)
	text, _ = body["text"].(string)
	widgets, _ := body["accessoryWidgets"].([]any)
	if len(widgets) != 1 {
		t.Fatalf("widgets %v, want the one button list", widgets)
	}
	buttons := widgets[0].(map[string]any)["buttonList"].(map[string]any)["buttons"].([]any)
	if len(buttons) != 1 {
		t.Fatalf("buttons %v, want one", buttons)
	}
	button := buttons[0].(map[string]any)
	label, _ = button["text"].(string)
	action := button["onClick"].(map[string]any)["action"].(map[string]any)
	function, _ = action["function"].(string)
	for _, p := range action["parameters"].([]any) {
		switch param := p.(map[string]any); param["key"] {
		case "conversation":
			conversation, _ = param["value"].(string)
		case "offer":
			offer, _ = param["value"].(string)
		}
	}
	return text, label, function, conversation, offer
}

// Google Chat draws the control as a card button sending kage.confirm with
// the conversation and the offer, the summary escaped in its label and in
// the message's text.
func TestConfirmControl_GchatDrawsAButtonNamingTheOffer(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/S1/messages/C1"}
	a := newTestGchatAdapterWithRelay(t, f)
	conv := "gchat:spaces/S1/threads/T1"
	id, err := a.PostConfirm(conv, ConfirmControl{Offer: "abc123", Summary: hostileSummary})
	if err != nil || id != "spaces/S1/messages/C1" {
		t.Fatalf("post: %q %v", id, err)
	}
	text, label, fn, bound, offer := confirmButton(t, f.call(0))
	if fn != gchatConfirmFunction || bound != conv || offer != "abc123" {
		t.Errorf("button %s %s %s", fn, bound, offer)
	}
	assertConfirmEscaped(t, "label", label, confirmLabelMax)
	assertConfirmEscaped(t, "text", text, 0)
}

// A click on Google Chat's Confirm button is IntentConfirm naming the
// offer, with no text, from the clicker, Click and Viewer set; a
// redelivery, a click naming no offer and one naming a conversation in
// another space are no turns.
func TestConfirmControl_GchatClickIsAConfirm(t *testing.T) {
	a := newTestGchatAdapterWithRelay(t, newFakeChatRelay(t))
	click := func(params map[string]string) *gchatEvent {
		ev := gchatClickEvent(t)
		ev.click.Function = gchatConfirmFunction
		ev.click.Parameters = params
		return ev
	}
	conv := "gchat:spaces/_c2fixtureAA/threads/T1"
	// The wire names, as a button drawn by an earlier process sends them.
	ev := click(map[string]string{"conversation": conv, "offer": "abc123"})
	msg, reason := a.classify(ev)
	if reason != "" {
		t.Fatalf("confirm click dropped: %s", reason)
	}
	if msg.Intent != IntentConfirm || msg.OfferID != "abc123" || msg.Text != "" || msg.Conversation != conv || msg.Kind != sessionKindGroup ||
		msg.AuthorID != "sender@example.com" || !msg.Click || msg.Viewer != "users/100000000000000000042" || msg.TaskID != "" {
		t.Errorf("confirm turn = %+v", msg)
	}
	if _, reason := a.classify(ev); !strings.HasPrefix(reason, gchatConfirmDuplicate) {
		t.Errorf("a redelivered click: %q", reason)
	}
	if _, reason := a.classify(click(map[string]string{gchatConfirmParamConversation: conv})); reason != gchatConfirmNoOffer {
		t.Errorf("a click naming no offer: %q", reason)
	}
	other := click(map[string]string{gchatConfirmParamConversation: "gchat:spaces/OTHER/threads/T1", gchatConfirmParamOffer: "abc123"})
	if _, reason := a.classify(other); !strings.HasPrefix(reason, gchatStopOtherSpace) {
		t.Errorf("a click naming another space: %q", reason)
	}
}

// Teams draws the control as a card with one Action.Submit whose data names
// the offer, the summary escaped in its title and on the card.
func TestConfirmControl_TeamsDrawsAButtonNamingTheOffer(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	if _, err := a.PostConfirm("teams:"+testTeamsChannel, ConfirmControl{Offer: "abc123", Summary: hostileSummary}); err != nil {
		t.Fatal(err)
	}
	actions := teamsLineActions(t, relay, 0)
	if len(actions) != 1 {
		t.Fatalf("actions %v, want the one Confirm button", actions)
	}
	button := actions[0].(map[string]any)
	data, _ := button["data"].(map[string]any)
	if button["type"] != teamsActionSubmit || data[teamsPressActionKey] != teamsPressActionConfirm || data[teamsPressOfferKey] != "abc123" {
		t.Errorf("button %v", button)
	}
	title, _ := button["title"].(string)
	assertConfirmEscaped(t, "title", title, confirmLabelMax)
	relay.mu.Lock()
	texts := jsonStrings(relay.apiCall[0]["payload"])
	relay.mu.Unlock()
	shown := false
	for _, text := range texts {
		if strings.Contains(text, "then more") {
			shown = true
			assertConfirmEscaped(t, "card text", text, 0)
		}
	}
	if !shown {
		t.Errorf("the card shows no summary: %q", texts)
	}
}

// jsonStrings is every string value in v, decoded.
func jsonStrings(v any) []string {
	switch node := v.(type) {
	case string:
		return []string{node}
	case []any:
		var out []string
		for _, item := range node {
			out = append(out, jsonStrings(item)...)
		}
		return out
	case []map[string]any:
		var out []string
		for _, item := range node {
			out = append(out, jsonStrings(item)...)
		}
		return out
	case map[string]any:
		var out []string
		for _, item := range node {
			out = append(out, jsonStrings(item)...)
		}
		return out
	}
	return nil
}

// A press of Teams's Confirm button is IntentConfirm naming the offer, with
// no text, from the presser, marked a click; a press naming no offer and a
// redelivery are no turns.
func TestConfirmControl_TeamsPressIsAConfirm(t *testing.T) {
	a := newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	data := map[string]any{teamsPressActionKey: teamsPressActionConfirm, teamsPressOfferKey: "abc123"}
	msg, reason := a.classify(decodeTeamsActivity(t, testTeamsPress("f:40", "1794603936403", data)))
	if reason != "" {
		t.Fatalf("a confirm press was not a turn: %s", reason)
	}
	if msg.Intent != IntentConfirm || msg.OfferID != "abc123" || !msg.Click || msg.Text != "" || msg.TaskID != "" ||
		msg.AuthorID != testTeamsUser || msg.Conversation != "teams:"+testTeamsChannel ||
		gchatClickMessage(msg.MessageID) != "1794603936403" {
		t.Fatalf("press: %+v", msg)
	}
	for name, act := range map[string]map[string]any{
		"a redelivery": testTeamsPress("f:40", "1794603936403", data),
		"no offer":     testTeamsPress("f:41", "1794603936403", map[string]any{teamsPressActionKey: teamsPressActionConfirm}),
		"no message":   testTeamsPress("f:42", "", data),
	} {
		if msg, reason := a.classify(decodeTeamsActivity(t, act)); reason == "" {
			t.Errorf("%s was a turn: %+v", name, msg)
		}
	}
}

// A thread-less Slack DM draws no control: a press there would bind to the
// thread the control roots, which holds no offer. A threaded DM draws one.
func TestConfirmControl_SlackThreadlessDMDrawsNone(t *testing.T) {
	api := &fakeSlackAPI{}
	a := newTestSlackAdapter(api)
	if _, err := a.PostConfirm("slack:dm/D1", ConfirmControl{Offer: "abc123", Summary: "x"}); !errors.Is(err, errNoConfirmControl) {
		t.Fatalf("err = %v, want errNoConfirmControl", err)
	}
	api.mu.Lock()
	posted := len(api.posted)
	api.mu.Unlock()
	if posted != 0 {
		t.Fatalf("posted %d, want nothing", posted)
	}
	if _, err := a.PostConfirm("slack:dm/D1/40.0", ConfirmControl{Offer: "abc123", Summary: "x"}); err != nil {
		t.Fatalf("a threaded DM: %v", err)
	}
}

// Teams with cards off draws no control: the post would carry no button.
func TestConfirmControl_TeamsWithCardsOffDrawsNone(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.adaptiveCards = false
	if _, err := a.PostConfirm("teams:"+testTeamsChannel, ConfirmControl{Offer: "abc123", Summary: "x"}); !errors.Is(err, errNoConfirmControl) {
		t.Fatalf("err = %v, want errNoConfirmControl", err)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 0 {
		t.Fatalf("api calls %v, want none", relay.apiCall)
	}
}

// The closing edit (closeOfferControl's, a text edit through EditMessage)
// takes Google Chat's Confirm button off, and its line is escaped.
func TestConfirmControl_GchatClosingEditRemovesTheButton(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/S1/messages/C1"}
	f.responses["spaces.messages/patch"] = map[string]any{"name": "spaces/S1/messages/C1"}
	a := newTestGchatAdapterWithRelay(t, f)
	conv := "gchat:spaces/S1/threads/T1"
	id, err := a.PostConfirm(conv, ConfirmControl{Offer: "abc123", Summary: hostileSummary})
	if err != nil {
		t.Fatal(err)
	}
	if err := a.EditMessage(conv, id, OutMessage{Text: confirmClosedConfirmed + confirmSummaryText(hostileSummary)}); err != nil {
		t.Fatal(err)
	}
	c := f.call(1)
	if labels, _, _, _ := stopButtons(t, c); c.method != "patch" || len(labels) != 0 {
		t.Fatalf("closing edit %s kept buttons %v", c.method, labels)
	}
	text, _ := c.arguments["body"].(map[string]any)["text"].(string)
	assertConfirmEscaped(t, "closed line", text, 0)
}

// The closing edit takes Teams's Confirm button off, and its line is
// escaped.
func TestConfirmControl_TeamsClosingEditRemovesTheButton(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	conv := "teams:" + testTeamsChannel
	id, err := a.PostConfirm(conv, ConfirmControl{Offer: "abc123", Summary: hostileSummary})
	if err != nil || id == "" {
		t.Fatalf("post: %q %v", id, err)
	}
	if len(teamsLineActions(t, relay, 0)) != 1 {
		t.Fatal("the control has no button")
	}
	if err := a.EditMessage(conv, id, OutMessage{Text: confirmClosedConfirmed + confirmSummaryText(hostileSummary)}); err != nil {
		t.Fatal(err)
	}
	if actions := teamsLineActions(t, relay, 1); len(actions) != 0 {
		t.Fatalf("closing edit kept actions %v", actions)
	}
	relay.mu.Lock()
	texts := jsonStrings(relay.apiCall[1]["payload"])
	relay.mu.Unlock()
	shown := false
	for _, text := range texts {
		if strings.Contains(text, "then more") {
			shown = true
			assertConfirmEscaped(t, "closed line", text, 0)
		}
	}
	if !shown {
		t.Errorf("the closed line shows no summary: %q", texts)
	}
}

// wholeSummary is hostileSummary, far past confirmLabelMax, with a markdown
// link, a Discord spoiler and a heading mark added: what an injected
// summary might use to hide part of itself or point elsewhere. A summary
// the marker gives never holds a bracket (offerSummaryWellFormed), but a
// backend's summary message escapes one all the same.
const wholeSummary = hostileSummary + " [see](https://evil.example/y) ||hidden part|| # then the real change"

// assertSummaryShownWhole fails unless shown carries lead and the whole of
// wholeSummary as confirmSummaryText escapes it, its last words included,
// and nothing hostileSummary would ping, format or link with, nor a
// bracket or a spoiler bar.
func assertSummaryShownWhole(t *testing.T, what, shown, lead string) {
	t.Helper()
	if utf8.RuneCountInString(wholeSummary) <= confirmLabelMax {
		t.Fatal("the summary fits a label; the test is moot")
	}
	if want := lead + confirmSummaryText(wholeSummary); !strings.Contains(shown, want) {
		t.Errorf("%s %q does not show %q whole", what, shown, want)
	}
	if !strings.Contains(shown, "then the real change") {
		t.Errorf("%s %q lost the summary's end", what, shown)
	}
	assertConfirmEscaped(t, what, shown, 0)
	for _, bad := range []string{"[", "]", "|"} {
		if strings.Contains(shown, bad) {
			t.Errorf("%s %q holds %q", what, shown, bad)
		}
	}
}

// discordRoundTrip answers every Discord API call as a posted message with
// id 777, and records each request's path and JSON body.
type discordRoundTrip struct {
	mu     sync.Mutex
	paths  []string
	bodies []map[string]any
}

func (d *discordRoundTrip) RoundTrip(req *http.Request) (*http.Response, error) {
	var body map[string]any
	if req.Body != nil {
		_ = json.NewDecoder(req.Body).Decode(&body)
	}
	d.mu.Lock()
	d.paths = append(d.paths, req.URL.Path)
	d.bodies = append(d.bodies, body)
	d.mu.Unlock()
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": []string{"application/json"}},
		Body: io.NopCloser(strings.NewReader(`{"id":"777","channel_id":"C9"}`)), Request: req}, nil
}

// On every backend the summary message shows the summary whole, past the
// label's cut, and inert, with the line that says how to confirm it
// there: press Confirm on Slack, Google Chat and Teams, type "confirm" on
// Discord, name the offer's id on the inject door; and where no summary
// message is posted, that the offer can't be confirmed here.
func TestConfirmControl_TheWholeSummaryIsShownInertOnEachBackend(t *testing.T) {
	c := ConfirmControl{Offer: "abc123", Summary: wholeSummary}

	t.Run("slack", func(t *testing.T) {
		api := &fakeSlackAPI{}
		if _, err := newTestSlackAdapter(api).PostConfirm("slack:C1/40.0", c); err != nil {
			t.Fatal(err)
		}
		api.mu.Lock()
		posted := api.posted[0]
		api.mu.Unlock()
		assertSummaryShownWhole(t, "notification text", posted.text, confirmControlLead)
		raw, _ := json.Marshal(slackConfirmBlocks(c))
		var blocks []struct {
			Text struct {
				Text string `json:"text"`
			} `json:"text"`
		}
		if err := json.Unmarshal(raw, &blocks); err != nil || len(blocks) == 0 {
			t.Fatalf("blocks %s (%v)", raw, err)
		}
		assertSummaryShownWhole(t, "section", blocks[0].Text.Text, confirmControlLead)
	})

	t.Run("gchat", func(t *testing.T) {
		f := newFakeChatRelay(t)
		f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/S1/messages/C1"}
		if _, err := newTestGchatAdapterWithRelay(t, f).PostConfirm("gchat:spaces/S1/threads/T1", c); err != nil {
			t.Fatal(err)
		}
		text, label, _, _, _ := confirmButton(t, f.call(0))
		assertSummaryShownWhole(t, "text", text, confirmControlLead)
		assertConfirmEscaped(t, "label", label, confirmLabelMax)
	})

	t.Run("teams", func(t *testing.T) {
		relay := newFakeTeamsRelay(t, nil)
		a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
		if _, err := a.PostConfirm("teams:"+testTeamsChannel, c); err != nil {
			t.Fatal(err)
		}
		relay.mu.Lock()
		texts := jsonStrings(relay.apiCall[0]["payload"])
		relay.mu.Unlock()
		// The card's body shows the summary whole; the activity's preview
		// line, which notifications show, may be cut, and is escaped too.
		shown := ""
		for _, text := range texts {
			if strings.Contains(text, "then more") {
				assertConfirmEscaped(t, "card text", text, 0)
				if len(text) > len(shown) {
					shown = text
				}
			}
		}
		assertSummaryShownWhole(t, "card body", shown, confirmControlLead)
	})

	t.Run("discord", func(t *testing.T) {
		s, err := discordgo.New("Bot test")
		if err != nil {
			t.Fatal(err)
		}
		rt := &discordRoundTrip{}
		s.Client = &http.Client{Transport: rt}
		id, err := (&DiscordAdapter{s: s}).PostConfirm("discord:g1/C9", c)
		if err != nil || id != "777" {
			t.Fatalf("post: %q %v", id, err)
		}
		rt.mu.Lock()
		defer rt.mu.Unlock()
		if len(rt.paths) != 1 || !strings.Contains(rt.paths[0], "/channels/C9/messages") {
			t.Fatalf("calls %v, want one post in the channel", rt.paths)
		}
		content, _ := rt.bodies[0]["content"].(string)
		assertSummaryShownWhole(t, "message", content, confirmTypedLead)
	})

	t.Run("inject", func(t *testing.T) {
		a, err := NewInjectAdapter("127.0.0.1:0", injectTestToken, injectTestGrace, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := a.PostConfirm("inject:c1", c); err != nil {
			t.Fatal(err)
		}
		a.mu.Lock()
		entries := append([]InjectEntry(nil), a.conversations["inject:c1"].entries...)
		a.mu.Unlock()
		if len(entries) != 1 || entries[0].Kind != InjectEntryOffer || entries[0].OfferID != "abc123" {
			t.Fatalf("entries %+v, want the one offer entry naming the offer", entries)
		}
		assertSummaryShownWhole(t, "offer entry", entries[0].Text, confirmInjectLead)
	})

	t.Run("not confirmable here", func(t *testing.T) {
		assertSummaryShownWhole(t, "line", confirmNotHereText(wholeSummary), confirmNotHereLead)
	})
}

// offerReply is a reply that offers wholeSummary's well-formed part, past
// the label's cut.
const offerReply = "Here is the change.\n\n[confirm: " + hostileSummary + "]"

// A failed summary post leaves the offer unconfirmable, on every backend
// that draws a control: a press of it is refused and starts nothing. So
// does Discord's typed confirm of an offer whose summary did not post.
func TestConfirmControl_AFailedSummaryPostLeavesTheOfferUnconfirmable(t *testing.T) {
	t.Parallel()
	for _, b := range confirmBackends() {
		t.Run(b.name, func(t *testing.T) {
			t.Parallel()
			r := controlRig(t, b)
			r.adapter.mu.Lock()
			r.adapter.failConfirm = true
			r.adapter.mu.Unlock()
			offer := askAndComplete(t, r, b, 1, offerReply).Offer
			if offer == nil {
				t.Fatal("no offer")
			}
			rec := waitForRecord(t, r, b.conv, "the offer", func(rec *SessionRecord) bool { return rec.Offer != nil })
			if rec.Offer.SummaryPosted || rec.Offer.ControlMessageID != "" {
				t.Fatalf("offer %+v marked posted after a failed post", rec.Offer)
			}
			refusedPress(t, r, b, b.requester, b.msgID(10), offer.ID, 1, 1)
		})
	}
	t.Run("discord", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		r.adapter.mu.Lock()
		r.adapter.failConfirm = true
		r.adapter.mu.Unlock()
		conv := "discord:typed-confirm/failed"
		if rec := offerFrom(t, r, conv, "m-1", offerReply, 1); rec.Offer == nil || rec.Offer.SummaryPosted {
			t.Fatalf("offer %+v, want one not marked posted", rec.Offer)
		}
		refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Text: "confirm"}, 1, 1)
	})
}

// A backend that posts no summary message and has no typed confirm (a
// thread-less Slack DM, Teams with cards off) is shown the summary whole as
// a line saying it can't be confirmed here, and a confirm naming the offer
// is refused.
func TestConfirmControl_ABackendWithNoControlShowsTheSummaryAndRefusesTheConfirm(t *testing.T) {
	t.Parallel()
	for _, b := range []confirmBackend{confirmBackends()[0], confirmBackends()[2]} {
		t.Run(b.name, func(t *testing.T) {
			t.Parallel()
			r := startRigOnBackend(t, b.backend, nil, b.cfg(t))
			offer := askAndComplete(t, r, b, 1, offerReply).Offer
			if offer == nil {
				t.Fatal("no offer")
			}
			waitFor(t, "the summary shown", postedContaining(r, confirmNotHereText(hostileSummary)))
			rec := waitForRecord(t, r, b.conv, "the offer", func(rec *SessionRecord) bool { return rec.Offer != nil })
			if rec.Offer.SummaryPosted {
				t.Fatalf("offer %+v marked confirmable where it can't be", rec.Offer)
			}
			refusedPress(t, r, b, b.requester, b.msgID(10), offer.ID, 1, 1)
		})
	}
}

// On Discord the reply that offers posts the summary message, its how-to
// line saying to type "confirm", before the typed confirm is admitted.
func TestConfirmControl_DiscordPostsTheSummaryBeforeATypedConfirm(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:typed-confirm/shown"
	rec := offerFrom(t, r, conv, "m-1", offerReply, 1)
	if rec.Offer == nil || !rec.Offer.SummaryPosted || rec.Offer.ControlMessageID == "" {
		t.Fatalf("offer %+v, want it marked posted with its message", rec.Offer)
	}
	waitFor(t, "the summary message", postedContaining(r, confirmTypedText(hostileSummary)))
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Text: "confirm"}
	confirmed := nextTask(t, r, "platform", 2)
	waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(confirmed.TaskID)
		return ok && ref.ChangeRequested
	})
	waitFor(t, "the summary message closed", func() bool { return r.adapter.editedTo(rec.Offer.ControlMessageID, confirmClosedConfirmed) })
}

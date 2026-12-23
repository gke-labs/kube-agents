package gateway

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"sync"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
)

// Clicks on Google Chat. A click on a choice button the renderer drew
// (gchat_chat.go) arrives as a CARD_CLICKED interaction on the same Pub/Sub
// subscription as a message, in either wire layout: the add-on one, where
// chat.buttonClickedPayload names the message the button is on and its
// space, chat.user the clicker, and commonEventObject the function and
// parameters the button carried; or the legacy one, with message, user,
// space, action and common at the top level, which is how the one install
// measured so far delivers clicks while its messages arrive in the add-on
// layout (decodeGchatLegacyClick). Both are read the same. The adapter turns
// the click into a text turn from
// the clicker, as the Slack adapter does (slack_interactive.go): its text is
// the choice's reply, handed to the gateway like a typed message, so it
// passes the allowlist like one and carries no intent of its own. An
// incident option that an earlier release drew still sends its label ahead of
// its fixed option reply; where the adapter has that label, the turn is the
// reply alone (chattext.CutLedOptionReply). Once the
// gateway says the clicker is verified (VerifiedObserver), the clicked
// message is rewritten: its choice buttons go, its link buttons stay, and
// "✓ <name>: <label>" is added under its text, the clicker named by their
// Chat display name, never by a mention or an address. A click from a
// sender the gateway drops changes nothing.
//
// A typed reply in a conversation whose question is still open answers it
// the same way, as on Slack: the question loses its choice buttons and gains
// "✓ <name>: <the reply's first words>"; a command (stop, a status question,
// /session) is not a reply, and a finished answer's next step (choices
// marked next) takes no typed answer. A question is answered once,
// whichever way comes first; a second click on it is dropped, until the
// message is laid out again with choices (a card asking again on its update
// key), which opens it anew. A message laid out again without choices, or
// replaced by text, closes it. What the adapter remembers lives in this
// process: each message's one layout record (gchat_layout.go), which the
// rewrite reads as its base so the message keeps its text, links and row
// buttons, which questions it posted with choices, and which are answered.
// The click event carries the clicked message itself, text and buttons, so
// a question posted before a restart is rewritten from that copy, and the
// clicked button's own label names the choice.
const (
	// gchatEventTypeClick is the normalized type of a button click
	// (decodeGchatEvent), Chat's own name for the interaction.
	gchatEventTypeClick = "CARD_CLICKED"
	// gchatAddonClickKey is the chat.* payload key that marks a button
	// click in the add-on event object.
	gchatAddonClickKey = "buttonClickedPayload"
	// gchatClickIDSep joins a clicked message's name and the event time
	// into a click id (gchatClickID).
	gchatClickIDSep = "#"
	// gchatChoiceUnknown is the choice index of a click whose parameter
	// is missing or malformed: no button is named by it.
	gchatChoiceUnknown = -1
)

// gchatCommonEvent is commonEventObject of the add-on event object (and
// `common` of the legacy one): the function a clicked button named, its
// parameters, and the values of the card's inputs.
type gchatCommonEvent struct {
	InvokedFunction string            `json:"invokedFunction"`
	Parameters      map[string]string `json:"parameters"`
	// FormInputs is nil when the event carries no formInputs object, and
	// empty when it carries one with no values.
	FormInputs map[string]gchatFormInput `json:"formInputs"`
}

// gchatFormInput is one card input's value in formInputs.
type gchatFormInput struct {
	StringInputs struct {
		Value []string `json:"value"`
	} `json:"stringInputs"`
}

// gchatLegacyAction is `action` of the legacy CARD_CLICKED event: the
// button's function under its legacy name, and its parameters as a list.
type gchatLegacyAction struct {
	ActionMethodName string `json:"actionMethodName"`
	Parameters       []struct {
		Key   string `json:"key"`
		Value string `json:"value"`
	} `json:"parameters"`
}

// gchatAccessoryWidget and gchatButton are the accessory widgets as a
// clicked message carries them on the wire: the button list the renderer
// drew (gchatChatWidgets), read back to tell a link button from a choice
// and to name the clicked one when the question is not remembered.
type gchatAccessoryWidget struct {
	ButtonList struct {
		Buttons []gchatButton `json:"buttons"`
	} `json:"buttonList"`
}

type gchatButton struct {
	Text string `json:"text"`
	// Type is FILLED on an emphasised button and empty otherwise; AltText
	// is a rating button's accessible label.
	Type    string `json:"type"`
	AltText string `json:"altText"`
	OnClick struct {
		OpenLink struct {
			URL string `json:"url"`
		} `json:"openLink"`
		Action struct {
			Function   string `json:"function"`
			Parameters []struct {
				Key   string `json:"key"`
				Value string `json:"value"`
			} `json:"parameters"`
		} `json:"action"`
	} `json:"onClick"`
}

// gchatClick is what a CARD_CLICKED event carries beside the message and
// space: the clicker, the button's function and parameters, and the event's
// time, which tells one click on a message from the next.
type gchatClick struct {
	User       gchatSender
	Function   string
	Parameters map[string]string
	EventTime  string
	FormInputs map[string]gchatFormInput
}

// formValue is the value of the card input name, and whether the click
// carried the card's inputs at all.
func (c *gchatClick) formValue(name string) (value string, present bool) {
	if c.FormInputs == nil {
		return "", false
	}
	if v := c.FormInputs[name].StringInputs.Value; len(v) > 0 {
		value = v[0]
	}
	return value, true
}

// gchatQuestion is a posted message with choice buttons, remembered so a
// click or a typed reply can answer it: the conversation it binds to,
// whether it asks (takes a typed answer), and its choices' labels, which a
// click names by index. Its layout is the message's one record
// (gchat_layout.go).
type gchatQuestion struct {
	conversation string
	asks         bool
	choices      []string
	// gateway is a message whose choices are the gateway's to answer
	// (chatmsg.Choice.Gateway): a click on it is the gateway's even when
	// its parameters lost their mark.
	gateway bool
}

// gchatPendingClick is a click handed to the gateway and not yet verified:
// the message it is on, who answered and with what, and what the rewrite
// needs when the adapter has no record of the message.
type gchatPendingClick struct {
	message string
	clicker string
	label   string
	// click is set for a click, which claims the question while it waits
	// (waiting); a typed reply claims nothing and releases nothing.
	click bool
	// layout is the message as the click's event carried it, text and
	// buttons: the rewrite's base when the adapter has no record of the
	// message (posted before a restart). A typed reply carries none.
	layout gchatChatLayout
	// rating is the rating buttons the message carries as the click saw
	// it: the adapter's record, or the event's copy after a restart.
	rating gchatRating
}

// gchatUX is the click state, held under the adapter's lock. Each ring holds
// at most uxCap keys, evicted oldest first; a question evicted keeps
// its buttons, and its answer is still a turn.
type gchatUX struct {
	questions      map[string]gchatQuestion
	questionsOrder []string
	// open is the conversation's newest question that takes a typed
	// answer, by conversation key.
	open map[string]string
	// pending is by click id (gchatClickID) or typed message name, and
	// waiting by the message a pending click is on (a typed reply claims
	// nothing); every one the gateway is handed is verified or dropped
	// (InboundVerified), so neither needs a ring.
	pending map[string]gchatPendingClick
	waiting map[string]bool
	// answered marks a question whose answer has been taken, and lines
	// holds the line an answered message shows, which a later edit keeps.
	answered     map[string]bool
	lines        map[string]string
	answeredRing []string
	// layouts is each message's one layout record: the layout it shows
	// now, as this process last created or patched it, rating buttons
	// included (gchat_layout.go). layoutsOrder is its ring.
	layouts      map[string]gchatChatLayout
	layoutsOrder []string
	// rated is the rating buttons each rated answer carries, by message
	// name (gchat_feedback.go), and ratedOrder its ring.
	rated      map[string]gchatRating
	ratedOrder []string
	// tapped is the newest event time of a rating tap taken from each rater
	// on each message (gchatTapKey), set when the tap is taken, before it
	// is recorded, and tappedOrder its ring (gchat_feedback.go).
	tapped      map[string]string
	tappedOrder []string
	// rewriting is the lock each message's rewrite holds from computing
	// its layout to patching it (lockRewrite), by message name, held only
	// while a rewrite holds or waits on it, so it needs no ring.
	rewriting map[string]*gchatRewriteLock
	// boardTaps is the board rows being tapped or settled, by message and
	// row, each holding the tap that claimed it; and boardMoved the
	// messages laid out again without rows that act while their record
	// drew a row's Retry or Drop, which a tap in flight must not draw on
	// (gchat_board.go). boardTapsOrder and boardMovedOrder are their rings.
	boardTaps       map[string]string
	boardTapsOrder  []string
	boardMoved      map[string]bool
	boardMovedOrder []string
}

// gchatRewriteLock orders the patches of one message: a rating tap, an
// answered rewrite and an edit each compute their layout and patch it under
// it, so each reads the state the previous patch left and none lands over a
// later one. holders counts the rewrites holding or waiting on it, under the
// adapter's lock.
type gchatRewriteLock struct {
	mu      sync.Mutex
	holders int
}

func (a *GoogleChatAdapter) uxLocked() *gchatUX {
	if a.ux == nil {
		a.ux = &gchatUX{questions: map[string]gchatQuestion{}, open: map[string]string{}, pending: map[string]gchatPendingClick{},
			waiting: map[string]bool{}, answered: map[string]bool{}, lines: map[string]string{},
			layouts: map[string]gchatChatLayout{}, rated: map[string]gchatRating{},
			tapped: map[string]string{}, rewriting: map[string]*gchatRewriteLock{},
			boardTaps: map[string]string{}, boardMoved: map[string]bool{}}
	}
	return a.ux
}

// trackQuestion remembers a laid-out message with choices, keyed by its
// name and bound to conversation, so a click or a typed reply can rewrite
// it. A home post has no conversation here (its space's kind is not known
// without a read), so its click binds to the event's surface (classifyClick),
// and a typed reply in its thread does not answer it. Laying
// choices out on a message opens it, even one answered before: a card
// asking again on its update key is a fresh question, so the earlier answer
// and its line are forgotten. Laying a message out again without choices
// closes it, so a late click on buttons a client still shows does not write
// the old question back.
func (a *GoogleChatAdapter) trackQuestion(name, conversation string, m *chatmsg.Message) {
	a.mu.Lock()
	defer a.mu.Unlock()
	ux := a.uxLocked()
	if m == nil || len(m.Choices) == 0 {
		// A click waiting on the message, remembered or not (one from
		// before a restart is not), would answer a question the message
		// no longer asks once verified.
		ux.forgetClicksLocked(name)
		if _, ok := ux.questions[name]; ok {
			ux.dropQuestionLocked(name)
			forget(&ux.questionsOrder, name)
		}
		return
	}
	labels := make([]string, len(m.Choices))
	for i, c := range m.Choices {
		labels[i] = c.Text
	}
	q := gchatQuestion{conversation: conversation, asks: asksQuestion(m.Choices), choices: labels,
		gateway: chatmsg.MessageGatewayOwned(m)}
	ux.questions[name] = q
	remember(&ux.questionsOrder, name, func(k string) { ux.dropQuestionLocked(k) })
	switch {
	case q.asks && conversation != "":
		ux.open[conversation] = name
	case ux.open[conversation] == name:
		// Re-laid with a next step alone: it asks nothing now.
		delete(ux.open, conversation)
	}
	ux.forgetClicksLocked(name)
	ux.forgetAnswerLocked(name)
}

// forgetAnswer forgets a message's answer and its line: it asks anew.
func (a *GoogleChatAdapter) forgetAnswer(name string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.uxLocked().forgetAnswerLocked(name)
}

// forgetAnswerLocked is forgetAnswer under the adapter's lock.
func (ux *gchatUX) forgetAnswerLocked(name string) {
	delete(ux.answered, name)
	delete(ux.lines, name)
	forget(&ux.answeredRing, name)
}

// dropQuestionLocked forgets a question, and the open slot that names it.
func (ux *gchatUX) dropQuestionLocked(name string) {
	if q, ok := ux.questions[name]; ok && ux.open[q.conversation] == name {
		delete(ux.open, q.conversation)
	}
	delete(ux.questions, name)
}

// forgetClicksLocked drops the clicks and typed answers waiting on a message
// that was just laid out again: their snapshot of its text is stale, and
// the gateway's verdict on them would otherwise patch the old question over
// the new layout. The turn they started is the gateway's as before.
func (ux *gchatUX) forgetClicksLocked(name string) {
	for id, p := range ux.pending {
		if p.message == name {
			delete(ux.pending, id)
		}
	}
	delete(ux.waiting, name)
}

// noteTypedAnswer reads a typed message against the conversation's open
// question: when one is open, unanswered, and the text is not a command, the
// message is a pending answer to it, keyed by the message's own id, settled
// when the gateway says whether the sender is verified (InboundVerified).
// Returns true when the message answers an open question so the caller can
// mark InboundMessage.Answer.
func (a *GoogleChatAdapter) noteTypedAnswer(msg InboundMessage, sender gchatSender) bool {
	if chattext.IsCommand(msg.Text) {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	ux := a.uxLocked()
	name := ux.open[msg.Conversation]
	if _, ok := ux.questions[name]; name == "" || !ok || ux.answered[name] {
		return false
	}
	clicker := sender.DisplayName
	if clicker == "" {
		clicker = namelessClicker
	}
	// A typed reply claims nothing: a click on the question while the
	// typer awaits verification is still a turn, and whichever the gateway
	// verifies first answers (InboundVerified).
	ux.pending[msg.MessageID] = gchatPendingClick{message: name, clicker: clicker, label: slackTypedWords(msg.Text)}
	return true
}

// classifyClick normalizes one button click to an InboundMessage, or names
// why it is not a turn: a button this renderer did not draw, a clicker Chat
// did not name, a question already answered or already waiting on a click.
func (a *GoogleChatAdapter) classifyClick(ev *gchatEvent) (InboundMessage, string) {
	click := ev.click
	if click == nil {
		return InboundMessage{}, "a click event with no click"
	}
	switch click.Function {
	case gchatStopFunction:
		return a.classifyStop(ev)
	case gchatFeedbackFunction:
		// A rating tap is never a turn (gchat_feedback.go).
		return InboundMessage{}, a.feedbackClick(ev)
	case gchatFeedbackNoteFunction:
		// Nor is a click on the note card a 👎 asks for.
		return InboundMessage{}, a.feedbackNoteClick(ev)
	case gchatBoardFunction:
		// Nor is a board-health row's Retry or Drop (gchat_board.go).
		return InboundMessage{}, a.boardClick(ev)
	case gchatChatFunction:
	default:
		return InboundMessage{}, "a click on a button this adapter did not draw (" + strconv.Quote(click.Function) + ")"
	}
	reply := strings.TrimSpace(click.Parameters[gchatChatParamReply])
	if reply == "" {
		return InboundMessage{}, "a click with no reply"
	}
	if click.User.Email == "" {
		return InboundMessage{}, "clicker has no email"
	}
	if ev.Space.Name == "" || ev.Message.Name == "" {
		return InboundMessage{}, "click names no space or no message"
	}
	kind, _ := gchatSurface(ev)
	index, err := strconv.Atoi(click.Parameters[gchatChatParamChoice])
	if err != nil {
		index = gchatChoiceUnknown
	}
	id := gchatClickID(ev.Message.Name, click.EventTime)
	a.mu.Lock()
	ux := a.uxLocked()
	// A click with no event time has no id of its own, so it is not run
	// through the dedupe ring: the message name alone would make every
	// later click on the message a duplicate.
	if click.EventTime != "" && a.seenLocked(id) {
		a.mu.Unlock()
		return InboundMessage{}, "duplicate delivery of click " + id
	}
	if q, ok := ux.questions[ev.Message.Name]; click.Parameters[gchatChatParamGateway] == gchatChatParamGatewayValue || (ok && q.gateway) {
		// The gateway's to answer (#8959), by the button's mark or by the
		// adapter's record of the message (so a click whose mark was
		// stripped is the gateway's too): the clicker's message alone. No
		// claim, so the next click is a turn too; nothing waits on the
		// verdict, so the message is never drawn answered here. The
		// parameters are the event's, so this is never authority: the
		// gateway decides who may answer, and edits the message itself.
		if click.EventTime == "" {
			// No claim stands in for the dedupe ring here, so a click with
			// no id of its own could be delivered as a turn twice.
			a.mu.Unlock()
			return InboundMessage{}, "a click on a gateway-owned choice with no event time"
		}
		bound := a.clickConversationLocked(ev)
		a.rememberUserLocked(click.User)
		a.mu.Unlock()
		// The clicker's user name travels beside the email, for the line a
		// refused answer tells them alone (InboundMessage.Viewer), as a
		// Stop press's does (gchat_stop.go).
		return InboundMessage{
			Conversation:   bound,
			Kind:           kind,
			AuthorID:       click.User.Email,
			MessageID:      id,
			Text:           reply,
			Click:          true,
			GatewayPressOn: ev.Message.Name,
			Viewer:         gatewayPressViewer(click.User.Name),
		}, ""
	}
	if ux.answered[ev.Message.Name] {
		a.mu.Unlock()
		return InboundMessage{}, "the question is already answered (" + ev.Message.Name + ")"
	}
	if ux.waiting[ev.Message.Name] {
		a.mu.Unlock()
		return InboundMessage{}, "a click on the question is already waiting (" + ev.Message.Name + ")"
	}
	// The event's copy of the message, text and buttons, is the rewrite's
	// base only when the adapter has no record of it (posted before a
	// restart); the record is read under the rewrite lock, not here.
	p := gchatPendingClick{message: ev.Message.Name, clicker: click.User.DisplayName, label: reply, click: true,
		layout: gchatEventLayout(ev.Message)}
	if p.clicker == "" {
		p.clicker = namelessClicker
	}
	bound := a.clickConversationLocked(ev)
	if q, ok := ux.questions[ev.Message.Name]; ok {
		p.rating = ux.rated[ev.Message.Name]
		if index >= 0 && index < len(q.choices) {
			p.label = q.choices[index]
		}
	} else {
		// Posted before a restart: the clicked button's own label names
		// the choice, and the message's buttons its rating.
		p.label, p.rating = gchatMessageButtons(ev.Message, index, p.label)
	}
	ux.pending[id] = p
	ux.waiting[ev.Message.Name] = true
	// The clicker spoke, in the roster's sense: their id maps to their
	// email from here, as after a typed message.
	a.rememberUserLocked(click.User)
	a.mu.Unlock()
	// A button drawn before an incident option's reply named the option
	// alone still sends its label ahead of the reply; the turn is the reply.
	// With no label found for the button, the reply stays as it came.
	reply = chattext.CutLedOptionReply(reply, p.label)
	return InboundMessage{
		Conversation: bound,
		Kind:         kind,
		AuthorID:     click.User.Email,
		MessageID:    id,
		Text:         reply,
		Click:        true,
		Clicked:      ev.Message.Name,
		// The mark of a card held to its thread's newest report is one of
		// the clicked button's parameters (gchatChatParamNewestOnly), in
		// either wire layout. The parameters are the event's, so this is
		// never authority: the gateway holds the click to the stricter rule,
		// or to the rule of each click when the mark is absent (routeTurn).
		NewestOnly: click.Parameters[gchatChatParamNewestOnly] == gchatChatParamNewestOnlyValue,
	}, ""
}

// gatewayPressViewer is a gateway-owned press's clicker as Chat addresses a
// private message (InboundMessage.Viewer), as the Stop press reads it: a
// name that is not a user's is no viewer.
func gatewayPressViewer(name string) string {
	if !strings.HasPrefix(name, gchatUsersToken) {
		return ""
	}
	return name
}

// clickConversationLocked is the conversation a click on ev's message binds
// to: a remembered question binds it to the conversation it was posted in,
// and the event's surface binds any other click (a home post, which has no
// conversation, or one from before a restart). Called under a.mu.
func (a *GoogleChatAdapter) clickConversationLocked(ev *gchatEvent) string {
	if q, ok := a.uxLocked().questions[ev.Message.Name]; ok && q.conversation != "" {
		return q.conversation
	}
	kind, thread := gchatSurface(ev)
	return gchatConversationID(ev.Space.Name, thread, kind)
}

// gchatClickID names one click for the audit chain and the pending map: the
// clicked message and the event's time, so two clicks on one message (a
// question asked again on its update key) are two ids, as Slack's clicks
// are by their own ts. An event with no time names the message alone, and
// is not deduplicated by it (classifyClick).
func gchatClickID(message, eventTime string) string {
	if eventTime == "" {
		return message
	}
	return message + gchatClickIDSep + eventTime
}

// gchatClickMessage is the message a click id names (gchatClickID): the
// message a stale Stop press is answered on (chatStopStale).
func gchatClickMessage(id string) string {
	message, _, _ := strings.Cut(id, gchatClickIDSep)
	return message
}

// gchatMessageButtons reads a clicked message's own buttons, told apart by
// their function (classifyGchatButton): the label of the choice at index,
// or fallback when no button carries that index (or the index is unknown),
// and its rating buttons, the task they rate and the one drawn filled. The
// buttons themselves are the rewrite's base as a layout (gchatEventLayout).
func gchatMessageButtons(m gchatMessage, index int, fallback string) (label string, rating gchatRating) {
	label = fallback
	for _, w := range m.AccessoryWidgets {
		for _, b := range w.ButtonList.Buttons {
			switch classifyGchatButton(b) {
			case gchatButtonRating:
				params := buttonParameters(b)
				if task := params[gchatFeedbackParamTask]; task != "" {
					rating.task = task
				}
				if b.Type == gchatChatButtonFilled {
					rating.chosen = params[gchatFeedbackParamRating]
				}
			case gchatButtonChoice:
				if index == gchatChoiceUnknown {
					continue
				}
				if params := buttonParameters(b); params[gchatChatParamChoice] == strconv.Itoa(index) && b.Text != "" {
					label = b.Text
				}
			}
		}
	}
	return label, rating
}

// buttonParameters is a decoded button's action parameters by key.
func buttonParameters(b gchatButton) map[string]string {
	out := make(map[string]string, len(b.OnClick.Action.Parameters))
	for _, p := range b.OnClick.Action.Parameters {
		out[p.Key] = p.Value
	}
	return out
}

// InboundVerified learns whether a click, or a typed reply to an open
// question, passed sender verification (VerifiedObserver). A verified one
// answers its question: the message is rewritten once, and later clicks on
// it are dropped. A dropped one changes nothing, and the question stays
// open. The relay call runs off the
// inbox worker, so a slow relay does not hold the clicked turn.
func (a *GoogleChatAdapter) InboundVerified(conversation, messageID string, verified bool) {
	// A verified ask typed at the top of a space: the one turn that can set
	// the home space (gchat_home_channel.go).
	a.homeVerified(conversation, messageID, verified)
	a.mu.Lock()
	ux := a.uxLocked()
	p, ok := ux.pending[messageID]
	delete(ux.pending, messageID)
	if !ok {
		a.mu.Unlock()
		return
	}
	if p.click {
		delete(ux.waiting, p.message)
	}
	if !verified || ux.answered[p.message] {
		// Dropped, or answered since by the other way (a typed reply and
		// a click both pending): the first verified answer stands.
		a.mu.Unlock()
		return
	}
	ux.answered[p.message] = true
	line := defangGchatControls(fmt.Sprintf(answeredLine, p.clicker, p.label))
	remember(&ux.answeredRing, p.message, func(k string) { delete(ux.answered, k); delete(ux.lines, k) })
	ux.dropQuestionLocked(p.message)
	forget(&ux.questionsOrder, p.message)
	a.mu.Unlock()
	a.goRewrite(func() {
		defer a.lockRewrite(p.message)()
		// The adapter's records win: the layout the message shows now
		// (gchat_layout.go), and its rating buttons, which a tap since the
		// click may have filled. A message it has no record of (posted
		// before a restart) is rewritten from the click's copy, and keeps
		// the rating buttons that copy showed, on record from here, so a
		// later edit keeps them as drawn (answeredLayout). A question
		// closes with its record (closeUnrecordedLocked), so a typed reply
		// meets one only when the record went while the reply was pending;
		// it has no copy to rewrite from, so its line goes in the
		// conversation instead.
		base, remembered, _ := a.layoutOf(p.message)
		if !remembered {
			base = p.layout
		}
		rating := a.rememberRatingIfAbsent(p.message, p.rating)
		if !remembered && !p.click {
			a.log.Warn("gchat: an answered question has no layout on record; posting the answer in its conversation", "message", p.message)
			a.postAnsweredLine(conversation, line)
			return
		}
		a.rewriteAnswered(conversation, p.message, gchatAnsweredLayout(base, rating, line), line)
	})
}

// rewriteAnswered patches an answered question to layout, and, when the
// message cannot be patched, posts the line in its conversation instead so
// the answer is on record where the question is.
func (a *GoogleChatAdapter) rewriteAnswered(conversation, messageID string, layout gchatChatLayout, line string) {
	arguments := map[string]any{
		"name":       messageID,
		"updateMask": gchatLayoutUpdateMask,
		"body":       gchatLayoutBody(layout),
	}
	err := a.apiCall([]string{"spaces", "messages"}, "patch", arguments, nil)
	if err == nil {
		// Only once it is on the message: a later edit keeps the line it
		// shows (answeredLayout), and one posted in the conversation
		// instead, below, must not show twice. The layout is what the
		// message shows now, whichever rewrite comes next.
		a.mu.Lock()
		ux := a.uxLocked()
		if ux.answered[messageID] {
			ux.lines[messageID] = line
		}
		ux.rememberLayoutLocked(messageID, layout)
		a.mu.Unlock()
		return
	}
	a.log.Warn("gchat: rewriting an answered question failed; posting the answer in its conversation", "message", messageID, "err", err)
	a.postAnsweredLine(conversation, line)
}

// postAnsweredLine posts an answered line in its conversation, for a
// question whose message cannot be rewritten.
func (a *GoogleChatAdapter) postAnsweredLine(conversation, line string) {
	if _, err := a.Post(conversation, line); err != nil {
		a.log.Warn("gchat: posting an answered line failed", "conversation", conversation, "err", err)
	}
}

// lockRewrite takes message's rewrite lock and returns its release. The
// adapter's lock is held only to find or drop the entry, never while waiting
// or patching; the entry goes once no rewrite holds or waits on it.
func (a *GoogleChatAdapter) lockRewrite(message string) (unlock func()) {
	a.mu.Lock()
	ux := a.uxLocked()
	l := ux.rewriting[message]
	if l == nil {
		l = &gchatRewriteLock{}
		ux.rewriting[message] = l
	}
	l.holders++
	a.mu.Unlock()
	l.mu.Lock()
	return func() {
		l.mu.Unlock()
		a.mu.Lock()
		if l.holders--; l.holders == 0 {
			delete(ux.rewriting, message)
		}
		a.mu.Unlock()
	}
}

// goRewrite runs a rewrite off the inbox worker, or inline under test.
func (a *GoogleChatAdapter) goRewrite(f func()) {
	if a.syncRewrites {
		f()
		return
	}
	a.rewrites.Add(1)
	go func() {
		defer a.rewrites.Done()
		f()
	}()
}

// gchatAnsweredLayout is layout with its choice buttons gone, every other
// button (links, a row's Retry and Drop, Stop) kept in place, rating's
// buttons at the end in place of any it carried, and line under its text.
func gchatAnsweredLayout(layout gchatChatLayout, rating gchatRating, line string) gchatChatLayout {
	text := strings.TrimRight(layout.Text, "\n")
	if text != "" {
		text += gchatChatSectionGap
	}
	widgets := gchatWithoutButtons(layout.Widgets, func(b map[string]any) bool {
		function := gchatButtonFunction(b)
		return function == gchatChatFunction || function == gchatFeedbackFunction
	})
	return gchatChatLayout{Text: text + line, Widgets: gchatWithRating(widgets, rating)}
}

// answeredLayout keeps an answered question's line through a later edit of
// the message that lays out no choices (the card settling it on the notify
// route, laid out or as text): the line stays under the new text, the new
// layout's links and row buttons stay, and a rated message keeps its rating
// buttons, as last rated. An edit that lays choices out asks anew and is
// left as laid out (trackQuestion then forgets the answer).
func (a *GoogleChatAdapter) answeredLayout(messageID string, m OutMessage, layout gchatChatLayout) gchatChatLayout {
	a.mu.Lock()
	line := a.uxLocked().lines[messageID]
	a.mu.Unlock()
	if line == "" || (m.Chat != nil && len(m.Chat.Choices) > 0) {
		return layout
	}
	return gchatAnsweredLayout(layout, a.ratingOf(messageID), line)
}

// gchatSurface binds an event to its conversation's kind and thread: a DM
// only on a positive signal, since a space misread as a DM would bind every
// thread in it to one session; no thread in a space whose threading state
// does not support replies or in a group chat, where every message has its
// own thread resource and binding those would fragment the chat into one
// session per ask; and a DM message keys on the thread Chat attached to it,
// top-level or reply, as a Slack DM keys on its thread timestamp, so each
// top-level ask is its own conversation and a reply typed in its thread
// joins it (spec-chatops-gateway.md, "The Google Chat adapter").
func gchatSurface(ev *gchatEvent) (kind, thread string) {
	kind = sessionKindGroup
	if ev.Space.SpaceType == gchatSpaceTypeDM || ev.Space.Type == gchatLegacySpaceTypeDM {
		kind = sessionKindDM
	}
	thread = ev.Message.Thread.Name
	if ev.Space.SpaceThreadingState == gchatThreadingUnthreaded || ev.Space.SpaceType == gchatSpaceTypeGroupChat {
		thread = ""
	}
	return kind, thread
}

// decodeGchatClick reads a buttonClickedPayload add-on event into a click
// event: the clicked message and its space from the payload, the clicker
// from chat.user, the event time from chat.eventTime, the button's function
// and parameters from commonEventObject.
func decodeGchatClick(payload, user, eventTime json.RawMessage, common gchatCommonEvent) (*gchatEvent, error) {
	var mp gchatAddonMessagePayload
	if err := json.Unmarshal(payload, &mp); err != nil {
		return nil, fmt.Errorf("chat.%s: %w", gchatAddonClickKey, err)
	}
	click := &gchatClick{Function: common.InvokedFunction, Parameters: common.Parameters, FormInputs: common.FormInputs}
	if len(user) > 0 {
		_ = json.Unmarshal(user, &click.User)
	}
	if len(eventTime) > 0 {
		_ = json.Unmarshal(eventTime, &click.EventTime)
	}
	return &gchatEvent{Type: gchatEventTypeClick, Space: mp.Space, Message: mp.Message, shape: gchatShapeAddon, click: click}, nil
}

// decodeGchatLegacyClick reads a CARD_CLICKED event in the legacy layout
// ({"type":"CARD_CLICKED","message":…,"user":…,"space":…,"action":…,
// "common":…}): the clicked message and its space at the top level, the
// clicker under user, the button's function and parameters under action,
// or under common when the event carries it. A Chat app whose events
// arrive in this layout (measured live 2026-10-30 on gkedemos, where
// messages arrive in the add-on layout and clicks in this one) is read the
// same as one on the add-on layout.
func decodeGchatLegacyClick(wire *gchatWireEvent) *gchatEvent {
	click := &gchatClick{User: wire.User, EventTime: wire.EventTime,
		Function: wire.LegacyCommon.InvokedFunction, Parameters: wire.LegacyCommon.Parameters,
		FormInputs: wire.LegacyCommon.FormInputs}
	if click.Function == "" {
		click.Function = wire.Action.ActionMethodName
	}
	if len(click.Parameters) == 0 && len(wire.Action.Parameters) > 0 {
		click.Parameters = make(map[string]string, len(wire.Action.Parameters))
		for _, p := range wire.Action.Parameters {
			click.Parameters[p.Key] = p.Value
		}
	}
	return &gchatEvent{Type: gchatEventTypeClick, Space: wire.Space, Message: wire.Message, shape: gchatShapeLegacy, click: click}
}

var _ VerifiedObserver = (*GoogleChatAdapter)(nil)

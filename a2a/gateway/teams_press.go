package gateway

import (
	"encoding/json"
	"strings"
)

// The buttons the Teams adapter draws on its cards, and their presses.
//
// A button is an Adaptive Card Action.Submit. Teams delivers its press as a
// message activity whose value is the button's data and whose replyToId is
// the message the card is on, with no text; it asks the bot's endpoint for
// nothing in return, which is what lets a press travel the broker's queue
// like any other activity. Action.Execute would not: Teams sends it as an
// invoke and shows the presser an error unless the endpoint answers it at
// once, and the receiver in front of the queue answers each activity it
// queues "accepted" before the gateway has read it.
//
// The Stop button (spec-chatops-gateway.md, "Who may press Stop") is drawn
// on a running task's line, names its task, and reaches the gateway as the
// press Google Chat's does: IntentCancel, Click, the task, and the pressed
// message in the id (gchatClickID), so the same gate and the same answer on
// the line apply (stopgate.go, chat_stop_press.go). It rides the card, so a
// line posted as plain text (adaptiveCards off, or a line too large for a
// card) has none, and a typed stop is the way there.
const (
	teamsCardActionsKey  = "actions"
	teamsActionSubmit    = "Action.Submit"
	teamsPressActionKey  = "kageAction"
	teamsPressTaskKey    = "task"
	teamsPressActionStop = "stop"
	teamsStopTitle       = "Stop"
	// teamsPressActionConfirm is the Confirm control's button
	// (confirm_control.go), and teamsPressOfferKey the offer's id in its
	// data.
	teamsPressActionConfirm = "confirm"
	teamsPressOfferKey      = "offer"
)

// teamsPress is a pressed button's data: which button, and the task it
// names; a rating press carries the rating too, and the note typed into
// the form a 👎 unfolds (teams_feedback.go).
type teamsPress struct {
	Action string `json:"kageAction"`
	Task   string `json:"task"`
	Rating string `json:"rating"`
	Note   string `json:"note"`
	// Offer is a Confirm press's offer id (teamsConfirmActions).
	Offer string `json:"offer"`
	// Reply, Choice, Label and Next are a choice press's: the turn's text,
	// the choice's index among its message's choices, its label, and
	// whether it is a next step (teams_chat.go).
	Reply  string `json:"reply"`
	Choice *int   `json:"choice"`
	Label  string `json:"label"`
	Next   bool   `json:"next"`
	// Gateway is a gateway-owned choice's press (chatmsg.Choice.Gateway):
	// the presser's message alone, and never authority, since the press
	// carries it.
	Gateway bool `json:"gateway"`
	// Verb, Row and Tasks are a board row press's: the action, the row's
	// index among its message's rows, and the row's card ids
	// (teams_board.go).
	Verb  string `json:"verb"`
	Row   *int   `json:"row"`
	Tasks string `json:"tasks"`
}

// teamsCardPress reads a message activity's value as a press of one of the
// adapter's buttons; the zero press for a value that is absent, not an
// object, or another sender's shape.
func teamsCardPress(raw json.RawMessage) teamsPress {
	var press teamsPress
	if len(raw) == 0 || json.Unmarshal(raw, &press) != nil {
		return teamsPress{}
	}
	press.Action, press.Task = strings.TrimSpace(press.Action), strings.TrimSpace(press.Task)
	return press
}

// teamsStopActions is the Stop button for a line whose running task is
// task.
func teamsStopActions(task string) []map[string]any {
	return []map[string]any{{
		"type":  teamsActionSubmit,
		"title": teamsStopTitle,
		"data":  map[string]any{teamsPressActionKey: teamsPressActionStop, teamsPressTaskKey: task},
	}}
}

// classifyPress turns a press into the turn the gateway reads, or names why
// it is not one. The caller (classify) has checked the conversation, the
// service URL, the tenant and that the sender has an id.
func (a *TeamsAdapter) classifyPress(act *teamsActivity, press teamsPress, conversation, kind string) (InboundMessage, string) {
	if press.Action == teamsPressActionRate {
		// A rating is never a turn: it is recorded off the pull loop, and
		// what it answers is the reason the press is acked away.
		return InboundMessage{}, a.feedbackPress(act, press, conversation)
	}
	if press.Action == teamsPressActionChoice {
		return a.choicePress(act, press, conversation, kind)
	}
	if press.Action == teamsPressActionBoard {
		// A board row's Retry or Drop is never a turn either: it acts
		// over the board route, off the pull loop.
		return InboundMessage{}, a.boardPress(act, press, conversation)
	}
	if press.Action == teamsPressActionConfirm {
		return a.confirmPress(act, press, conversation, kind)
	}
	if press.Action != teamsPressActionStop {
		return InboundMessage{}, "press of a button this adapter does not draw (" + press.Action + ")"
	}
	if press.Task == "" {
		return InboundMessage{}, "stop press names no task"
	}
	pressed := strings.TrimSpace(act.ReplyToID)
	if pressed == "" {
		return InboundMessage{}, "stop press names no message"
	}
	author, dup := a.admit(act, conversation)
	if dup {
		return InboundMessage{}, "duplicate delivery of " + act.ID
	}
	return InboundMessage{
		Conversation: teamsConversationID(conversation),
		Kind:         kind,
		AuthorID:     author,
		MessageID:    gchatClickID(pressed, act.ID),
		Intent:       IntentCancel,
		TaskID:       press.Task,
		Click:        true,
	}, ""
}

// teamsConfirmActions is the Confirm button for offer, labelled with its
// summary (confirmLabel).
func teamsConfirmActions(c ConfirmControl) []map[string]any {
	return []map[string]any{{
		"type":  teamsActionSubmit,
		"title": confirmLabel(c.Summary),
		"style": "positive",
		"data":  map[string]any{teamsPressActionKey: teamsPressActionConfirm, teamsPressOfferKey: c.Offer},
	}}
}

// PostConfirm posts the Confirm control for c (ConfirmPoster): the offer's
// whole summary (confirmControlText) on a card of its own, with the
// button. With cards off it posts nothing (errNoConfirmControl): the post
// would be plain text with no button, and Teams has no typed confirm, so
// the gateway shows the summary as a line saying it can't be confirmed
// here, and the offer stays unconfirmable (postOfferControl).
func (a *TeamsAdapter) PostConfirm(conversation string, c ConfirmControl) (string, error) {
	if !a.adaptiveCards {
		return "", errNoConfirmControl
	}
	return a.post(conversation, confirmControlText(c.Summary), teamsConfirmActions(c))
}

// confirmPress turns a press of the Confirm button into the confirm of the
// offer it names: IntentConfirm with no text, from the presser, marked a
// click, the pressed message in its id as a Stop press's is.
func (a *TeamsAdapter) confirmPress(act *teamsActivity, press teamsPress, conversation, kind string) (InboundMessage, string) {
	offer := strings.TrimSpace(press.Offer)
	if offer == "" {
		return InboundMessage{}, "confirm press names no offer"
	}
	pressed := strings.TrimSpace(act.ReplyToID)
	if pressed == "" {
		return InboundMessage{}, "confirm press names no message"
	}
	author, dup := a.admit(act, conversation)
	if dup {
		return InboundMessage{}, "duplicate delivery of " + act.ID
	}
	return InboundMessage{
		Conversation: teamsConversationID(conversation),
		Kind:         kind,
		AuthorID:     author,
		MessageID:    gchatClickID(pressed, act.ID),
		Intent:       IntentConfirm,
		OfferID:      offer,
		Click:        true,
	}, ""
}

var _ ConfirmPoster = (*TeamsAdapter)(nil)

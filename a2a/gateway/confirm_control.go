package gateway

// The Confirm control (#4429 PR 2): what lets a person press the offer a
// reply made (confirm_offer.go). When a top-level task's reply leaves an
// offer, the relay posts the reply, then hands the backend the offer's id
// and summary (ConfirmControl) to post the offer's summary message right
// under it (ConfirmPoster): a Block Kit button on Slack
// (slack_interactive.go), a card button on Google Chat (gchat_stop.go), an
// Adaptive Card Action.Submit on Teams (teams_press.go), each with the
// whole summary as the message's text; on Discord, which draws no button,
// the whole summary with the line that says to type "confirm" (discord.go),
// and on the inject door an offer entry in the transcript (inject.go). The
// summary message is a message of its own, so it never shares a message
// with the reply's text, its chunks, its layout or its rating controls, and
// the gateway can close it whole. A press arrives as IntentConfirm with the
// offer's id and no text, from the presser, and admitConfirm holds it to
// every rule of the offer. On Discord a message whose whole text is
// "confirm", while the conversation has a live offer, is the confirm of
// that offer (typedConfirm).
//
// The summary is model text, and nothing checks it against the change the
// reply shows, so the summary a person reads is the only control on what a
// confirm grants. The marker line is taken out of the reply, and a button's
// label holds only confirmLabelMax runes, so the summary message is the one
// place the whole summary is shown: an offer can be confirmed only once that
// message has been posted in its conversation (ConfirmOffer.SummaryPosted,
// checked by admitConfirm). A backend that posts no summary message (a
// thread-less Slack DM, Teams with cards off, the A2A door) is shown the
// summary as plain text with a line that says it can't be confirmed there,
// and its offer stays unconfirmable; so does an offer whose summary message
// did not post.
//
// Once the offer is spent by a confirm whose task started, replaced by a
// newer offer, or cleared by a newer reply, the control's message is
// edited to a line that says so, which takes the button off
// (closeOfferControl). An offer that lapses keeps its control: nothing
// runs at its expiry, and admitConfirm refuses a press on it with a notice.

import (
	"errors"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	// confirmLabelMax bounds a Confirm button's label, in runes: Slack's
	// limit on a button's text, the strictest of the three backends, used
	// on all of them so a label reads the same everywhere.
	confirmLabelMax = 75
	// confirmLabelPrefix opens the button's label, before the summary.
	confirmLabelPrefix = "Confirm: "
	// The leads of an offer's summary message, before the whole summary
	// (confirmSummaryText), each saying how the offer is confirmed on the
	// backend that shows it: by its button (confirmControlText), by typing
	// "confirm" on Discord (confirmTypedText), by its id on the inject door
	// (confirmInjectText), or not at all where no summary message is posted
	// (confirmNotHereText).
	confirmControlLead = "Press Confirm to go ahead with: "
	confirmTypedLead   = "Type \"confirm\" here to go ahead with: "
	confirmInjectLead  = "Confirm this offer by its id to go ahead with: "
	confirmNotHereLead = "This offer can't be confirmed here: "
	// typedConfirmWord is the whole message that confirms on a backend that
	// draws no control (Discord), compared without case or surrounding
	// blanks.
	typedConfirmWord = "confirm"

	// The lines a closed control is edited to: its offer spent, replaced by
	// a newer one, or cleared by a newer reply that offered nothing.
	confirmClosedConfirmed = "✅ Confirmed: "
	confirmClosedReplaced  = "Replaced by a newer offer: "
	confirmClosedCleared   = "No longer offered: "
)

// ConfirmControl is what a backend draws a Confirm control from
// (ConfirmPoster): the offer's id, which the press names and nothing else
// does, and its summary as the offer holds it. The adapter renders the
// summary through confirmSummaryText and confirmLabel, never raw.
type ConfirmControl struct {
	Offer   string
	Summary string
}

// confirmSummaryText is an offer's summary as a control shows it: one line
// that mentions nobody, formats nothing and links nowhere, the same on
// every backend that draws a control. Every line or paragraph separator
// (U+2028, U+2029, and any other space but the plain one) is a space; an
// angle bracket, which opens a Slack mention (<!channel>, <@U…>), a Slack
// link or a Google Chat mention (<users/…>), becomes its single-quote
// lookalike; an at sign, which opens @everyone and @here, becomes the
// full-width one; and each emphasis or code mark (* _ ~ `) becomes a
// lookalike that no markdown reads (∗ ˍ ∼ ˋ), and a vertical bar, which
// opens a Discord spoiler (||…||) that hides text until clicked and splits
// a Slack link's label, becomes a broken bar (¦). A markdown link needs a
// square bracket, which an offer's summary never holds
// (offerSummaryWellFormed), and each is swapped for a parenthesis anyway; a
// bare URL's "://" has its slashes swapped
// for division slashes, so no backend auto-links it. A bare domain with no
// scheme (example.com) is left as written.
func confirmSummaryText(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch {
		case r == '<':
			b.WriteRune('‹')
		case r == '>':
			b.WriteRune('›')
		case r == '@':
			b.WriteRune('＠')
		case r == '*':
			b.WriteRune('∗')
		case r == '_':
			b.WriteRune('ˍ')
		case r == '~':
			b.WriteRune('∼')
		case r == '`':
			b.WriteRune('ˋ')
		case r == '|':
			b.WriteRune('¦')
		case r == '[':
			b.WriteRune('(')
		case r == ']':
			b.WriteRune(')')
		case r != ' ' && (unicode.IsSpace(r) || unicode.In(r, unicode.Zl, unicode.Zp) || unicode.IsControl(r) || unicode.Is(unicode.Cf, r)):
			b.WriteRune(' ')
		default:
			b.WriteRune(r)
		}
	}
	return strings.TrimSpace(strings.ReplaceAll(b.String(), "://", confirmSchemeBreak))
}

// confirmSchemeBreak stands in for a URL's "://" in a summary
// (confirmSummaryText): division slashes, which no auto-linker reads as a
// scheme's.
const confirmSchemeBreak = ":∕∕"

// confirmLabel is a Confirm button's label: confirmLabelPrefix and the
// summary (confirmSummaryText), cut to confirmLabelMax runes with an
// ellipsis.
func confirmLabel(summary string) string {
	return truncateLabel(confirmLabelPrefix+confirmSummaryText(summary), confirmLabelMax)
}

// confirmControlText is a Confirm control's text, where a button is drawn:
// confirmControlLead and the summary, whole and escaped
// (confirmSummaryText), never the label's cut (an offer's summary is
// bounded already).
func confirmControlText(summary string) string {
	return confirmControlLead + confirmSummaryText(summary)
}

// confirmTypedText is the summary message on Discord, which draws no
// button: confirmTypedLead and the summary, whole and escaped.
func confirmTypedText(summary string) string {
	return confirmTypedLead + confirmSummaryText(summary)
}

// confirmInjectText is the summary entry on the inject door's transcript,
// whose caller confirms by the offer's id: confirmInjectLead and the
// summary, whole and escaped.
func confirmInjectText(summary string) string {
	return confirmInjectLead + confirmSummaryText(summary)
}

// confirmNotHereText is what a backend that posts no summary message is
// shown: confirmNotHereLead and the summary, whole and escaped.
func confirmNotHereText(summary string) string {
	return confirmNotHereLead + confirmSummaryText(summary)
}

// truncateLabel cuts s to max runes, its last an ellipsis when cut.
func truncateLabel(s string, max int) string {
	if utf8.RuneCountInString(s) <= max {
		return s
	}
	r := []rune(s)
	return strings.TrimRight(string(r[:max-1]), " ") + "…"
}

// ConfirmPoster is the optional extension an Adapter implements when its
// backend posts an offer's summary message (confirm_control.go):
// PostConfirm posts c in conversation as a message of its own, with the
// whole summary (confirmSummaryText) and the line that says how to confirm
// it there, and the Confirm control where the backend draws one, and
// returns the message's id for the edit that later closes it ("" where
// nothing is edited, as on the inject door). Asked per conversation, so a
// wrapper (the mux, the side door) forwards it to the backend that owns it,
// and answers errNoConfirmControl for one that posts none.
type ConfirmPoster interface {
	PostConfirm(conversation string, c ConfirmControl) (string, error)
}

// errNoConfirmControl is PostConfirm's answer from a backend that posts no
// summary message, so its offers can't be confirmed (a thread-less Slack DM,
// Teams with cards off), or from a wrapper whose owning backend posts none.
var errNoConfirmControl = errors.New("the conversation's backend draws no confirm control")

// postOfferControl posts the summary message for rec's offer, just made by
// the reply the relay has posted, and marks the offer confirmable
// (ConfirmOffer.SummaryPosted), keeping the message's id on it for the edit
// that closes it. Nothing else marks it: admitConfirm refuses every confirm
// of an offer whose summary was not posted. A backend that posts no summary
// message is shown the summary as text with a line saying it can't be
// confirmed here, and the offer is left unconfirmable; a post that fails
// leaves it unconfirmable too, and is logged (fail closed).
func (g *Gateway) postOfferControl(rec *SessionRecord) {
	offer := rec.Offer
	if offer == nil {
		return
	}
	err := errNoConfirmControl
	id := ""
	if poster, ok := g.adapter.(ConfirmPoster); ok {
		id, err = poster.PostConfirm(rec.Key, ConfirmControl{Offer: offer.ID, Summary: offer.Summary})
	}
	switch {
	case err == nil:
		offer.ControlMessageID, offer.SummaryPosted = id, true
	case errors.Is(err, errNoConfirmControl):
		g.log.Info("confirm offer shown but not confirmable: the backend posts no summary message", "conversation", rec.Key, "offer", offer.ID)
		if _, perr := g.adapter.Post(rec.Key, confirmNotHereText(offer.Summary)); perr != nil {
			g.log.Warn("confirm offer's summary not shown", "conversation", rec.Key, "offer", offer.ID, "err", perr)
		}
	default:
		g.log.Warn("confirm summary not posted: the offer cannot be confirmed", "conversation", rec.Key, "offer", offer.ID, "err", err)
	}
}

// closeOfferControl edits offer's control, when it has one, to lead and the
// offer's summary: the line takes the button off, where the backend's edit
// drops the controls a message had (each of the three that draw one
// does). An edit that fails leaves the control, whose press is refused.
func (g *Gateway) closeOfferControl(conversation string, offer *ConfirmOffer, lead string) {
	if offer == nil || offer.ControlMessageID == "" {
		return
	}
	g.editLine(conversation, offer.ControlMessageID, lead+confirmSummaryText(offer.Summary), "")
	offer.ControlMessageID = ""
}

// typedConfirm reads a message on Discord, which draws no button, as the
// confirm of rec's offer: its whole text is typedConfirmWord, without
// case or surrounding blanks, it carries no intent of its own, and the
// conversation has a live offer. It reports whether it did, and then msg
// is IntentConfirm naming that offer, with no text; admitConfirm still
// holds it to every rule, the presser's among them. Any other text, or
// "confirm" with no live offer, is left as the ask it is.
func typedConfirm(rec *SessionRecord, msg *InboundMessage, backend string, now time.Time) bool {
	if backend != discordBackend || msg.Intent != "" || !strings.EqualFold(strings.TrimSpace(msg.Text), typedConfirmWord) ||
		!rec.Offer.live(now) {
		return false
	}
	msg.Intent, msg.OfferID, msg.Text = IntentConfirm, rec.Offer.ID, ""
	return true
}

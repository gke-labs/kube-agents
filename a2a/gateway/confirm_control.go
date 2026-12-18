package gateway

// The Confirm control (#4429 PR 2): what lets a person press the offer a
// reply made (confirm_offer.go). When a top-level task's reply leaves an
// offer, the relay posts the reply, then hands the backend the offer's id
// and summary (ConfirmControl) to draw a Confirm control right under it
// (ConfirmPoster): a Block Kit button on Slack (slack_interactive.go), a
// card button on Google Chat (gchat_stop.go), an Adaptive Card
// Action.Submit on Teams (teams_press.go). The control is a message of its
// own, so it never shares a message with the reply's text, its chunks, its
// layout or its rating controls, and the gateway can close it whole. A
// press arrives as IntentConfirm with the offer's id and no text, from the
// presser, and admitConfirm holds it to every rule of the offer. Discord
// draws nothing: a message there whose whole text is "confirm", while the
// conversation has a live offer, is the confirm of that offer
// (typedConfirm).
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
	// confirmControlLead opens the control's text, before the summary.
	confirmControlLead = "Confirm to go ahead: "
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
// lookalike that no markdown reads (∗ ˍ ∼ ˋ). A markdown link needs a
// square bracket, which an offer's summary never holds
// (offerSummaryWellFormed), and a bare URL's "://" has its slashes swapped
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

// confirmControlText is a Confirm control's text: confirmControlLead and
// the summary, whole (an offer's summary is bounded already).
func confirmControlText(summary string) string {
	return confirmControlLead + confirmSummaryText(summary)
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
// backend draws a Confirm control (confirm_control.go): PostConfirm posts c
// in conversation as a message of its own, with the control on it, and
// returns the message's id for the edit that later closes it. Asked per
// conversation, so a wrapper (the mux, the side door) forwards it to the
// backend that owns it, and answers errNoConfirmControl for one that draws
// none.
type ConfirmPoster interface {
	PostConfirm(conversation string, c ConfirmControl) (string, error)
}

// errNoConfirmControl is PostConfirm's answer from a wrapper whose owning
// backend draws no Confirm control.
var errNoConfirmControl = errors.New("the conversation's backend draws no confirm control")

// postOfferControl posts the Confirm control for rec's offer, just made by
// the reply the relay has posted, where the backend draws one, and keeps
// the control's message id on the offer for the edit that closes it. A
// backend that draws none, or a post that fails, leaves the offer as it
// is: on Discord it is typed, and anywhere else the offer can lapse unseen
// but is never wrongly confirmed.
func (g *Gateway) postOfferControl(rec *SessionRecord) {
	offer := rec.Offer
	poster, ok := g.adapter.(ConfirmPoster)
	if offer == nil || !ok {
		return
	}
	id, err := poster.PostConfirm(rec.Key, ConfirmControl{Offer: offer.ID, Summary: offer.Summary})
	if err != nil {
		if !errors.Is(err, errNoConfirmControl) {
			g.log.Warn("confirm control not posted", "conversation", rec.Key, "offer", offer.ID, "err", err)
		}
		return
	}
	offer.ControlMessageID = id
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

// typedConfirm reads a message on Discord, which draws no control, as the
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

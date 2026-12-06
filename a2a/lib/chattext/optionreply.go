package chattext

import (
	"html"
	"regexp"
	"strings"
)

// ledOptionReplyJoin sits between a button's label and the fixed option
// reply in the reply an incident option carried before its reply named the
// option alone: "<label> — apply Option B".
const ledOptionReplyJoin = " — "

// optionReplyRE is the fixed set of option replies: an incident report's
// call to action, "apply" for its single fix and "apply Option <letter>"
// for a lettered option. A reply in the set names the option and holds no
// other text.
var optionReplyRE = regexp.MustCompile(`^apply(?: Option [A-Z])?$`)

// IsOptionReply reports whether text is exactly one of the fixed option
// replies. A chat message's choice may carry one as its reply without the
// reply holding the button's text (spec-a2a-payloads.md, "Chat messages").
func IsOptionReply(text string) bool {
	return optionReplyRE.MatchString(text)
}

// CutLedOptionReply is the fixed option reply a click's text ends in, when
// the text is exactly the clicked button's label, " — " and that reply: the
// reply of an incident option drawn before its reply named the option
// alone. Such a button keeps working after an upgrade: it still sends the
// old text, with its label first, and the gateway cuts that label
// off before the click becomes a turn. Any other text, and any text with no
// label to check it against, comes back unchanged: a reply that only ends
// like an option reply is some other choice's and keeps its words. The
// label is also tried with its HTML entities undone, since Slack may send a
// clicked button's text with them escaped. A label that comes back in any
// other form than it was drawn in (an emoji as a shortcode, say) does not
// match, and that click keeps its text: a looser match would let another
// choice's reply pass for an option reply.
func CutLedOptionReply(text, label string) string {
	if label == "" {
		return text
	}
	for _, shown := range []string{label, html.UnescapeString(label)} {
		if reply, ok := strings.CutPrefix(text, shown+ledOptionReplyJoin); ok && IsOptionReply(reply) {
			return reply
		}
	}
	return text
}

package chattext

import "regexp"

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

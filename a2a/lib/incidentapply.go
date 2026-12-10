package lib

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/cases"
)

// IsIncidentApply reports whether text, a human's reply in an incident's
// thread, applies the proposed fix in report: incident_context._is_apply
// (agents/platform/plugins/incident_context), which records such a reply for
// the recurrence hold on the Hermes gateway, ported for the A2A gateway's
// path, which never runs that hook (#4381).
//
// The typed forms are the hook's: struck-through text and inline markup
// dropped, then a lead of mentions, a blockquote, emoji codes, punctuation or
// a yes/ok/please, then `apply`, `apply Option B` or `apply B`, ending the
// reply or ending in a courtesy, or followed by `:` and text that has to be
// one of report's options. A question, a retraction or a bare colon after
// `apply` is not an apply. incidentapply_test.go holds these patterns to the
// hook's text.
//
// One form is this gateway's own: an option led by its label,
// "<label> — apply Option B" (chat_message.TRIAGE_OFFER, and the reply of an
// option button drawn before its reply named the option alone), counts when its
// label is one of report's options, as the colon form's text does. Text of
// that shape whose label is not ("yes — apply") is read as typed.
func IsIncidentApply(text, report string) bool {
	if label, ok := triageButtonLabel(text); ok && label != "" && strings.Contains(incidentOptionText(report), label) {
		return true
	}
	cleaned := stripIncidentMarkup(stripStruck(text))
	lead := incidentApplyLead.FindStringIndex(cleaned)
	rest := cleaned
	if lead != nil {
		rest = cleaned[lead[1]:]
	}
	m := incidentApplyRe.FindStringSubmatchIndex(rest)
	if m == nil {
		return false
	}
	if m[2] < 0 {
		return true
	}
	option := strings.TrimRight(incidentOptionText(rest[m[2]:m[3]]), incidentApplyTextEnd)
	option = strings.TrimRight(strings.TrimSuffix(option, incidentApplyRecommendedSuffix), incidentApplyTextEnd)
	if option == "" || strings.HasSuffix(option, incidentApplyQuestionEnd) {
		return false
	}
	return strings.Contains(incidentOptionText(report), option)
}

const (
	// incidentApplyMarkup is the hook's _APPLY_MARKUP: characters dropped
	// before matching.
	incidentApplyMarkup = "*_~`'\"‘’“”"
	// incidentApplyTextEnd, incidentApplyRecommendedSuffix and
	// incidentApplyQuestionEnd are _APPLY_TEXT_END,
	// _APPLY_RECOMMENDED_SUFFIX and _APPLY_QUESTION_END.
	incidentApplyTextEnd           = ".! "
	incidentApplyRecommendedSuffix = " (recommended)"
	incidentApplyQuestionEnd       = "?"
	// triageButtonSep and the two actions are chat_message.TRIAGE_OFFER
	// and FIXED_OPTION_REPLY.
	triageButtonSep          = " — "
	triageButtonSingleAction = "apply"
	// buttonClipMark is what the presenter's _clip ends a shortened label with.
	buttonClipMark = "…"
)

var (
	// incidentApplyLead is the hook's _APPLY_LEAD. RE2 has no Unicode \w
	// and no lookahead, so word and space are spelled as classes (\w is
	// letters, numbers and `_`, as Python's is), and `\b` after a courtesy
	// word is spelled as what may follow it: the end, or the next lead token,
	// which is consumed with it. That token is never `apply`, so nothing the
	// apply pattern needs is eaten.
	incidentApplyLead = regexp.MustCompile(
		`(?i)^(?:` + incidentLeadPart + `|(?:yes|ok|okay|sure|please)(?:$|` + incidentLeadPart + `))*`)
	// incidentApplyRe is the hook's _APPLY_RE, anchored for fullmatch.
	incidentApplyRe = regexp.MustCompile(
		`(?is)^apply(?:[\s\p{Z}]+(?:option[\s\p{Z}]+)?[A-Z]\b)?(?::(.*)|[,.!]*(?:[\s\p{Z}]*(?:please|thanks|thank[\s\p{Z}]+you|ty)[.!]*)?[\s\p{Z}]*)$`)
	// triageButtonAction is the action half of an option button's reply.
	triageButtonAction = regexp.MustCompile(`^apply(?: Option [A-Z])?$`)
	// incidentApplyEscapes are the hook's _APPLY_ESCAPES.
	incidentApplyEscapes = strings.NewReplacer("&lt;", "<", "&gt;", ">", "&amp;", "&")
)

// incidentLeadPart is one piece of the hook's lead other than a courtesy
// word: space, a mention, a blockquote, an emoji code, or one character that
// is neither a word character nor space.
const incidentLeadPart = `[\s\p{Z}]+|<@[UWB][A-Z0-9]+>|@[^\s\p{Z}]+|&gt;|:[\p{L}\p{N}_+-]+:|[^\p{L}\p{N}_\s\p{Z}]`

// triageButtonLabel is the label of an option button's reply, compared as
// option text with a clipped label's mark removed, and whether text is one.
func triageButtonLabel(text string) (string, bool) {
	i := strings.LastIndex(text, triageButtonSep)
	if i < 0 || !triageButtonAction.MatchString(strings.TrimSpace(text[i+len(triageButtonSep):])) {
		return "", false
	}
	label := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(text[:i]), buttonClipMark))
	return strings.TrimRight(incidentOptionText(label), incidentApplyTextEnd), true
}

// incidentOptionText is the hook's _option_text: Slack's escapes undone,
// markup dropped, whitespace collapsed, case folded.
func incidentOptionText(text string) string {
	text = stripIncidentMarkup(incidentApplyEscapes.Replace(text))
	// A Caser is not to be shared between goroutines, so one per call.
	return cases.Fold().String(strings.Join(strings.Fields(text), " "))
}

func stripIncidentMarkup(text string) string {
	return strings.Map(func(r rune) rune {
		if strings.ContainsRune(incidentApplyMarkup, r) {
			return -1
		}
		return r
	}, text)
}

// stripStruck removes struck-through spans, the hook's _APPLY_STRUCK:
// `~text~` opening where the character before is neither a word character
// nor `~`, with non-space just inside each tilde, no tilde or newline
// within, and closing where the character after is neither. RE2 has no
// lookaround, so this scans; the shortest close wins, as the lazy match does.
func stripStruck(text string) string {
	var b strings.Builder
	i := 0
	for i < len(text) {
		if text[i] == '~' && struckOpens(text, i) {
			if end, ok := struckClose(text, i); ok {
				i = end
				continue
			}
		}
		b.WriteByte(text[i])
		i++
	}
	return b.String()
}

func struckOpens(text string, i int) bool {
	if i > 0 {
		prev, _ := utf8.DecodeLastRuneInString(text[:i])
		if prev == '~' || isWordRune(prev) {
			return false
		}
	}
	if i+1 >= len(text) {
		return false
	}
	// The first character inside is content: not space, and, as the
	// pattern's [^~\n] says, not a tilde or a newline.
	next, _ := utf8.DecodeRuneInString(text[i+1:])
	return next != '~' && next != '\n' && !unicode.IsSpace(next)
}

// struckClose is the index just past the span opened at i, if one closes.
func struckClose(text string, i int) (int, bool) {
	for j := i + 2; j < len(text); j++ {
		switch text[j] {
		case '\n':
			return 0, false
		case '~':
			prev, _ := utf8.DecodeLastRuneInString(text[:j])
			if unicode.IsSpace(prev) {
				// The hook's lazy match would need a later tilde, but a
				// tilde is not allowed inside the span, so none closes.
				return 0, false
			}
			if j+1 < len(text) {
				after, _ := utf8.DecodeRuneInString(text[j+1:])
				if after == '~' || isWordRune(after) {
					return 0, false
				}
			}
			return j + 1, true
		}
	}
	return 0, false
}

// isWordRune is Python's \w for str: letters, numbers and `_`.
func isWordRune(r rune) bool {
	return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r)
}

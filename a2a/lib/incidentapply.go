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
// reply or ending in a courtesy, or followed by `:` and text that has to come
// from report, as the hook's does. A question, a retraction or a bare colon
// after `apply` is not an apply. RE2 has none of Python's Unicode `\s`, its
// IGNORECASE equivalences or its Unicode `\b`, so the patterns spell those
// out; incidentapply_test.go holds them to the hook's text, and the cases
// both copies answer are one table, testdata/apply_cases.json beside the hook.
// The two can still differ on a character one side's Unicode tables have and
// the other's lack: Go's are newer than CPython 3.13's, so a letter added
// since is a word character here and unassigned there. Such a character
// before `apply` ends the lead here, so the reply is refused where the hook
// would record it: no fix is held, and the recurrence is announced as before.
//
// One form is this gateway's own: an option button's reply,
// "<label> — apply Option B" (chat_message.TRIAGE_REPLY), counts when its
// label is the title of the option it names in report, read as
// slack_ux_incident.parse_triage reads the option bullets the buttons are made
// from, and "<label> — apply" when its label is the report's proposed fix.
// Text of that shape whose label is neither ("yes — apply") is read as typed.
func IsIncidentApply(text, report string) bool {
	if label, letter, clipped, ok := triageButton(text); ok && label != "" && triageButtonNamesOption(report, letter, label, clipped) {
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
	// Group 1 is the colon text after a letter, group 2 the colon text after
	// a bare apply: the hook's one group, split by where RE2 spells its \b.
	start, end := m[2], m[3]
	if start < 0 {
		start, end = m[4], m[5]
	}
	if start < 0 {
		return true
	}
	option := strings.TrimRight(incidentOptionText(rest[start:end]), incidentApplyTextEnd)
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
	// triageButtonSep and the two actions are chat_message.TRIAGE_REPLY,
	// TRIAGE_OPTION_ACTION and TRIAGE_SINGLE_ACTION.
	triageButtonSep = " — "
	// buttonClipMark is what the presenter's _clip ends a shortened label with.
	buttonClipMark = "…"

	// pySpace is the body of a character class holding what Python's `\s`
	// matches in a str pattern, and what str.split() splits on: Unicode's
	// White_Space and the four information separators U+001C to U+001F.
	// RE2's `\s` is ASCII only and `\p{Z}` leaves out the controls, so it is
	// spelled out.
	pySpace = `\t-\r\x1c- \x85\xa0\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`
	// pyWord is the body of a class holding Python's `\w` in a str pattern:
	// letters, numbers and `_` (str.isalnum() or `_`).
	pyWord = `\p{L}\p{N}_`
	// pyFoldI is what Python's IGNORECASE also matches for `i` and so for
	// `[A-Z]`: dotted capital I and dotless small i, which RE2's simple case
	// folding leaves in orbits of their own. The Kelvin sign and long s,
	// Python's other two, RE2 folds to k and s itself.
	pyFoldI = `\x{130}\x{131}`
	// incidentCourtesy is the courtesy the hook's _APPLY_RE allows after an
	// apply.
	incidentCourtesy = `(?:please|thanks|thank[` + pySpace + `]+you|ty)[.!]*`
)

var (
	// incidentApplyLead is the hook's _APPLY_LEAD. RE2 has no lookahead,
	// so `\b` after a courtesy word is spelled as what may follow it: the
	// end, or the next lead token, which is consumed with it. That token
	// never starts with a word character, so it is a boundary wherever the
	// hook's is, and it is never `apply`, so nothing the apply pattern needs
	// is eaten.
	incidentApplyLead = regexp.MustCompile(
		`(?i)^(?:` + incidentLeadPart + `|(?:yes|ok|okay|sure|please)(?:$|` + incidentLeadPart + `))*`)
	// incidentApplyRe is the hook's _APPLY_RE, anchored for fullmatch. The
	// hook's `[A-Z]\b` is a letter not followed by a word character; RE2's
	// `\b` is ASCII only, so the letter's branch spells out what may follow
	// it instead: a colon, punctuation, space or the end, never a courtesy
	// with nothing between (`apply Bthanks` is no apply). The bare branch is
	// the hook's tail as written.
	incidentApplyRe = regexp.MustCompile(
		`(?is)^apply(?:[` + pySpace + `]+(?:opt[i` + pyFoldI + `]on[` + pySpace + `]+)?[A-Z` + pyFoldI + `]` +
			`(?::(.*)|(?:[,.!]+(?:[` + pySpace + `]*` + incidentCourtesy + `)?|[` + pySpace + `]+` + incidentCourtesy + `)?[` + pySpace + `]*)` +
			`|(?::(.*)|[,.!]*(?:[` + pySpace + `]*` + incidentCourtesy + `)?[` + pySpace + `]*))$`)
	// triageButtonAction is the action half of an option button's reply;
	// group 1 is the option's letter, when it names one.
	triageButtonAction = regexp.MustCompile(`^apply(?: Option ([A-Z]))?$`)
	// triageOptionLine and triageProposedFixLine are slack_ux_incident's
	// OPTION_LINE and PROPOSED_FIX_LINE, its TITLE included: the bullets
	// parse_triage makes buttons from, `- **Option A (<title>):** ...` and
	// `- **Proposed fix (<title>):** ...`.
	triageOptionLine      = regexp.MustCompile(`^[` + pySpace + `]*[-*][` + pySpace + `]+[*_]*Option ([A-Z])[` + pySpace + `]*` + triageTitle)
	triageProposedFixLine = regexp.MustCompile(`^[` + pySpace + `]*[-*][` + pySpace + `]+[*_]*Proposed fix[` + pySpace + `]*` + triageTitle)
	// incidentApplyEscapes are the hook's _APPLY_ESCAPES.
	incidentApplyEscapes = strings.NewReplacer("&lt;", "<", "&gt;", ">", "&amp;", "&")
)

// incidentLeadPart is one piece of the hook's lead other than a courtesy
// word: space, a mention, a blockquote, an emoji code, or one character that
// is neither a word character nor space. The two word classes are outside
// the case folding: Python does not fold `\w`, while RE2 would close
// `\p{L}` over U+0345, which folds to a Greek iota and is no word character.
const incidentLeadPart = `[` + pySpace + `]+|<@[UWB][A-Z0-9` + pyFoldI + `]+>|@[^` + pySpace + `]+|&gt;|(?-i::[` + pyWord + `+-]+:|[^` + pyWord + pySpace + `])`

// triageTitle is slack_ux_incident.TITLE: a parenthesised title, one level
// of nested parentheses allowed.
const triageTitle = `\(((?:[^()\n]|\([^()\n]*\))+)\)`

// triageButton parses an option button's reply: its label as option text,
// the clip mark and the recommended suffix removed, the letter its action
// names ("" for the single fix's bare apply), whether the label was clipped,
// and whether text is one.
func triageButton(text string) (label, letter string, clipped, ok bool) {
	i := strings.LastIndex(text, triageButtonSep)
	if i < 0 {
		return "", "", false, false
	}
	action := triageButtonAction.FindStringSubmatch(strings.TrimSpace(text[i+len(triageButtonSep):]))
	if action == nil {
		return "", "", false, false
	}
	raw := strings.TrimSpace(text[:i])
	clipped = strings.HasSuffix(raw, buttonClipMark)
	return triageTitleText(strings.TrimSuffix(raw, buttonClipMark)), action[1], clipped, true
}

// triageButtonNamesOption reports whether label is the title of report's
// option letter, or of its proposed fix when letter is "": equal as option
// text, or its start when the presenter clipped the label. The first bullet
// for a letter counts, as parse_triage keeps it. A title's markdown is
// compared after the hook's markup is dropped, so a title the presenter's
// _plain rewrites further (a link, say) fails to match and records nothing.
func triageButtonNamesOption(report, letter, label string, clipped bool) bool {
	for _, line := range strings.Split(report, "\n") {
		var title string
		if letter == "" {
			m := triageProposedFixLine.FindStringSubmatch(line)
			if m == nil {
				continue
			}
			title = m[1]
		} else {
			m := triageOptionLine.FindStringSubmatch(line)
			if m == nil || m[1] != letter {
				continue
			}
			title = m[2]
		}
		title = triageTitleText(title)
		if clipped {
			return strings.HasPrefix(title, label)
		}
		return title == label
	}
	return false
}

// triageTitleText is a button label or an option's title as the two are
// compared: option text, the recommended suffix (which the presenter strips
// from a title and a label) and a closing `.`/`!` dropped.
func triageTitleText(text string) string {
	text = strings.TrimRight(incidentOptionText(text), incidentApplyTextEnd)
	for strings.HasSuffix(text, incidentApplyRecommendedSuffix) {
		text = strings.TrimRight(strings.TrimSuffix(text, incidentApplyRecommendedSuffix), incidentApplyTextEnd)
	}
	return text
}

// incidentOptionText is the hook's _option_text: Slack's escapes undone,
// markup dropped, whitespace collapsed as str.split() collapses it, case
// folded.
func incidentOptionText(text string) string {
	text = stripIncidentMarkup(incidentApplyEscapes.Replace(text))
	// A Caser is not to be shared between goroutines, so one per call.
	return strings.Map(cherokeeCapital, cases.Fold().String(strings.Join(strings.FieldsFunc(text, isPySpace), " ")))
}

// cherokeeCapital folds a Cherokee small letter to its capital, as Unicode's
// case folding and Python's casefold do. x/text's Fold swaps the two cases
// instead (capital to small, small to capital), so the same word typed in
// either case would compare unequal.
func cherokeeCapital(r rune) rune {
	switch {
	case r >= 0xab70 && r <= 0xabbf:
		return r - 0xab70 + 0x13a0
	case r >= 0x13f8 && r <= 0x13fd:
		return r - 0x13f8 + 0x13f0
	}
	return r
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
	return next != '~' && next != '\n' && !isPySpace(next)
}

// struckClose is the index just past the span opened at i, if one closes.
func struckClose(text string, i int) (int, bool) {
	for j := i + 2; j < len(text); j++ {
		switch text[j] {
		case '\n':
			return 0, false
		case '~':
			prev, _ := utf8.DecodeLastRuneInString(text[:j])
			if isPySpace(prev) {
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

// isPySpace is Python's \s for str, pySpace as a function: Unicode's
// White_Space, which unicode.IsSpace is, and U+001C to U+001F.
func isPySpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
}

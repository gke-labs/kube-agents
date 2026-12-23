package lib

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/cases"
)

// MayBeIncidentApply reports whether text has the shape of an apply under
// some report: IsIncidentApply is true of it for at least one report. A
// button or colon form is an apply only under the report that has the
// option it names, so a caller holding several reports can ask this before
// choosing which one to judge the reply against.
func MayBeIncidentApply(text string) bool {
	if label, _, _, ok := triageButton(text); ok && label != "" {
		return true
	}
	cleaned := stripIncidentMarkup(stripStruck(text))
	rest := cleaned
	if lead := incidentApplyLead.FindStringIndex(cleaned); lead != nil {
		rest = cleaned[lead[1]:]
	}
	return incidentApplyRe.MatchString(rest)
}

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
// the other's lack, since Go's are newer than CPython 3.13's. A letter added
// since is a word character here and unassigned there, so before `apply` it
// ends the lead here and the reply is refused where the hook records it
// (fails closed). A case pair added since folds here and not there, so colon
// text in one case matches a report in the other here and not in the hook
// (records an apply the hook would not).
//
// One form is this gateway's own: an option led by its label,
// "<label> — apply Option B" (chat_message.TRIAGE_OFFER, and the reply of an
// option button drawn before its reply named the option alone), counts when its
// label is the title of the option it names in report, and "<label> — apply"
// when its label is the report's single proposed fix, both read from report
// as slack_ux_incident.parse_triage reads the bullets the buttons are made
// from (triageTitles). Text of that shape whose label is neither ("yes —
// apply") is read as typed.
func IsIncidentApply(text, report string) bool {
	_, _, ok := incidentApply(text, report)
	return ok
}

// IncidentApplyOption is the option that text, a reply IsIncidentApply
// takes, names by its letter: the letter as a capital A to Z, or "" for a
// bare apply, which is the report's one proposed fix or the option it
// recommends. It is false for a reply that is no apply, and for a bare apply
// that names its option by text (`apply: <option text>`), which names no
// letter and need not be the recommended option.
func IncidentApplyOption(text, report string) (letter string, ok bool) {
	letter, byText, ok := incidentApply(text, report)
	if !ok || (letter == "" && byText) {
		return "", false
	}
	return letter, true
}

// incidentApply is IsIncidentApply with what the reply names: the letter of
// its option as a capital A to Z ("" for a bare apply), and whether text
// from the report follows a colon.
func incidentApply(text, report string) (letter string, byText, ok bool) {
	if label, letter, clipped, ok := triageButton(text); ok && label != "" && triageButtonNamesOption(report, letter, label, clipped) {
		return letter, false, true
	}
	cleaned := stripIncidentMarkup(stripStruck(text))
	lead := incidentApplyLead.FindStringIndex(cleaned)
	rest := cleaned
	if lead != nil {
		rest = cleaned[lead[1]:]
	}
	m := incidentApplyRe.FindStringSubmatchIndex(rest)
	if m == nil {
		return "", false, false
	}
	if m[2] >= 0 {
		letter = applyLetter(rest[m[2]:m[3]])
	}
	// Group 2 is the colon text after a letter, group 3 the colon text after
	// a bare apply: the hook's one group, split by where RE2 spells its \b.
	start, end := m[4], m[5]
	if start < 0 {
		start, end = m[6], m[7]
	}
	if start < 0 {
		return letter, false, true
	}
	option := strings.TrimRight(incidentOptionText(rest[start:end]), incidentApplyTextEnd)
	option = strings.TrimRight(strings.TrimSuffix(option, incidentApplyRecommendedSuffix), incidentApplyTextEnd)
	if option == "" || strings.HasSuffix(option, incidentApplyQuestionEnd) {
		return "", false, false
	}
	return letter, true, strings.Contains(incidentOptionText(report), option)
}

// applyLetter is the letter incidentApplyRe matched, as the capital A to Z
// it stands for: the pattern ignores case, so the letter can be small, one
// of pyFoldI's two forms of i, or a character RE2 folds to a letter (the
// Kelvin sign, long s).
func applyLetter(matched string) string {
	r, _ := utf8.DecodeRuneInString(matched)
	if r == dottedCapitalI || r == dotlessSmallI {
		return string(applyLetterI)
	}
	for f := unicode.SimpleFold(r); f != r; f = unicode.SimpleFold(f) {
		if f >= applyLetterFirst && f <= applyLetterLast {
			return string(f)
		}
	}
	return string(r)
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
	triageButtonSep = " — "
	// buttonClipMark is what the presenter's _clip ends a shortened label with.
	buttonClipMark = "…"
	// buttonClipMin is the fewest characters a clipped label keeps before
	// buttonClipMark. _clip cuts a label to the limit less the mark and then
	// back to a space, but never below 1/CLIP_MIN_SHARE of that, and the
	// tightest limit is the recommended label's, BUTTON_TEXT_MAX less
	// RECOMMENDED_SUFFIX (slack_ux_incident._option_choice):
	// (75 - 14 - 1) / 2. A shorter "R… — apply Option B" is typed, not a
	// button's, and is read as typed.
	buttonClipMin = (75 - len(incidentApplyRecommendedSuffix) - 1) / 2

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
	// dottedCapitalI and dotlessSmallI are pyFoldI's two characters, which
	// stand for applyLetterI; an option's letter is one of applyLetterFirst
	// to applyLetterLast.
	dottedCapitalI   = 'İ'
	dotlessSmallI    = 'ı'
	applyLetterI     = 'I'
	applyLetterFirst = 'A'
	applyLetterLast  = 'Z'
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
	// the hook's tail as written. Group 1 is the letter (applyLetter).
	incidentApplyRe = regexp.MustCompile(
		`(?is)^apply(?:[` + pySpace + `]+(?:opt[i` + pyFoldI + `]on[` + pySpace + `]+)?([A-Z` + pyFoldI + `])` +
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
	// triageHeading and triageWhatToDo are slack_ux_incident's HEADING and
	// WHAT_TO_DO; triageFence is slack_presenter.FENCE.
	triageHeading  = regexp.MustCompile(`^ {0,3}#{1,6} +(.+?)[ #]*$`)
	triageWhatToDo = regexp.MustCompile(`(?i)what to do`)
	triageFence    = regexp.MustCompile("^ {0,3}(`{3,}|~{3,})")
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
	if strings.HasSuffix(raw, buttonClipMark) {
		raw = strings.TrimSuffix(raw, buttonClipMark)
		if utf8.RuneCountInString(raw) < buttonClipMin {
			return "", "", false, false
		}
		clipped = true
	}
	return triageTitleText(raw), action[1], clipped, true
}

// triageButtonNamesOption reports whether label is the title of report's
// option letter, or of its single proposed fix when letter is "": equal as
// option text, or its start when the presenter clipped the label. A title's
// markdown is compared after the hook's markup is dropped, so a title the
// presenter's _plain or _button_text rewrites further (a link, a soft
// hyphen) fails to match and records nothing.
func triageButtonNamesOption(report, letter, label string, clipped bool) bool {
	options, fixes := triageTitles(report)
	var title string
	switch {
	case letter != "":
		t, ok := options[letter]
		if !ok {
			return false
		}
		title = t
	case len(options) == 0 && len(fixes) == 1:
		title = fixes[0]
	default:
		return false
	}
	title = triageTitleText(title)
	if clipped {
		return strings.HasPrefix(title, label)
	}
	return title == label
}

// triageTitles reads report's option and proposed-fix bullets where
// parse_triage does: from the "What to do" heading to the end, outside code
// fences, the first bullet for each letter. A report with no such heading,
// or with two, has no buttons, so it has none here. parse_triage refuses a
// few more reports than this (one that names an option it has no bullet
// for, or a fix beside lettered options); a reply matching a title in one of
// those is no button's, but it names the report's own option exactly.
func triageTitles(report string) (options map[string]string, fixes []string) {
	options = map[string]string{}
	var fence string
	inSection, sections := false, 0
	for _, line := range strings.Split(report, "\n") {
		was := fence
		fence = nextFence(line, fence)
		if was != "" || fence != "" {
			continue
		}
		if m := triageHeading.FindStringSubmatch(line); m != nil {
			if triageWhatToDo.MatchString(m[1]) {
				sections++
				inSection = true
			}
			continue
		}
		if !inSection {
			continue
		}
		if m := triageOptionLine.FindStringSubmatch(line); m != nil {
			if _, seen := options[m[1]]; !seen {
				options[m[1]] = m[2]
			}
		} else if m := triageProposedFixLine.FindStringSubmatch(line); m != nil {
			fixes = append(fixes, m[1])
		}
	}
	if sections != 1 {
		return map[string]string{}, nil
	}
	return options, fixes
}

// nextFence is slack_presenter.next_fence: the code fence open after line,
// given the one open before it ("" for none). As in CommonMark, only a line
// of the opener's character, at least as long, closes it, an unclosed fence
// runs to the end, and a backtick run followed by another backtick on its
// line is a code span.
func nextFence(line, fence string) string {
	m := triageFence.FindStringSubmatchIndex(line)
	if m == nil {
		return fence
	}
	mark := line[m[2]:m[3]]
	if fence == "" {
		if mark[0] == '`' && strings.Contains(line[m[1]:], "`") {
			return ""
		}
		return mark
	}
	rest := strings.Trim(strings.TrimFunc(line, isPySpace), mark[:1])
	if mark[0] == fence[0] && len(mark) >= len(fence) && rest == "" {
		return ""
	}
	return fence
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

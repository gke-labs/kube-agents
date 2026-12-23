package chatanswer

// The card of an alert run's triage report
// (docs/designs/alert-route-chat-cards.md, "The structured result of the
// triage"): a port of the Python side that lays out a built-in alert's triage
// over chat (chat_triage and parse_triage in
// deploy/docker/patches/slack_ux_incident.py, triage_message and triage_text
// in agents/platform/scripts/chat_message.py), tested on the same shared
// cases (tests/conformance/chat/). It differs from that side in six ways.
// The first, the second and the fourth are the design's:
//
//   - an option is a bullet of the "What to do" part, up to the next heading.
//     An option bullet behind that heading, outside a fenced block, gives no
//     card, and so does a report whose one proposed-fix bullet is there;
//   - a report with more than triageOptionsMax options gives no card;
//   - the recommendation line and the "To authorize" clause are those of the
//     part too. A recommendation line behind the next heading, or a clause
//     there that says that the pull request is opened automatically, gives
//     no card, outside a fenced block: text behind the heading chooses no
//     primary choice and takes no choice away;
//   - the card has no link button, and no link is a part of it. A thematic
//     break that cuts only links off the fold so keeps its card, where the
//     Python side gives none;
//   - the builder asks the validator (chatmsg.Validate), so a card that the
//     gateway would drop is no card here: a title that reads as the answer of
//     a confirm card, for one;
//   - parseTriage reads the links of a links line only for the compare of
//     its two readings, and it compares them as written, where the Python
//     side compares them as parse_triage keeps them: the label as the
//     presenter's plain text, and the address behind the presenter's escapes
//     and checks. A report whose two readings differ only in a link that
//     those checks drop gives a card there and none here.
//
// The first three hold for each of the two readings of parseTriage: a line
// that is outside a fenced block by one of its two fence rules counts.
//
// Where both sides give a card, the headline, the fold and the choices are
// equal. Three of the Python patterns use a look-around or a back reference,
// which Go's regexp has none of; they are matched by hand here
// (recommendedLetter, opensPullRequest, isDivider), and so are the word
// boundaries of two more (namedOptions, namedFixes), because Python's is a
// Unicode boundary and Go's an ASCII one.

import (
	"regexp"
	"slices"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
)

const (
	// triageOptionsMax is the most options a report can have and still give
	// a card. The design's security answer set the number.
	triageOptionsMax = 5
	// triageOptionReply and triageSingleReply are what a click sends: the
	// report's call to action, naming the option by its letter and nothing
	// else (OPTION_REPLY, SINGLE_REPLY).
	triageOptionReply = "apply Option "
	triageSingleReply = "apply"
	// triageRecommendedSuffix is what parse_triage adds to the recommended
	// option's label and triage_message takes off again; a title of its own
	// that ends in it loses it (RECOMMENDED_SUFFIX).
	triageRecommendedSuffix = " (recommended)"
	// The fold's title, by whether the report offers options or one fix
	// (FOLD_TITLE_OPTIONS, FOLD_TITLE_SINGLE), and its cap (FOLD_TITLE_MAX).
	triageFoldTitleOptions = "why · what each option does"
	triageFoldTitleSingle  = "why · what the fix does"
	triageFoldTitleMax     = 40
	// triageOfferJoin sits between a label and its reply in the text
	// fallback (TRIAGE_OFFER).
	triageOfferJoin = " — "
	// The words the hand matchers read.
	triageOptionWord      = "Option "
	triageRecommendedWord = "Recommended"
	// triageLabelEnd can end the recommendation's label; an option's letter
	// is one of triageLetterFirst to triageLetterLast.
	triageLabelEnd    = ':'
	triageLetterFirst = 'A'
	triageLetterLast  = 'Z'
	// A thematic break is at least dividerMarksMin of one of dividerMarks,
	// behind at most dividerLeadMax blanks (DIVIDER).
	dividerMarks    = "-*_"
	dividerMarksMin = 3
	dividerLeadMax  = 3
	// The characters that end a "To authorize" clause at the start of the
	// next line (OPENING_PULL_REQUEST).
	clauseListMarks  = "-*+"
	clauseBlanks     = " \t"
	clauseBreakTail  = " \t\r"
	clauseHeadingRun = '#'
	// pyI is the letter i as Python's IGNORECASE reads it: U+0130 and U+0131
	// match it there, and Go's case folding does not fold them.
	pyI = "[iİı]"
	// triageLinkMark starts a report's links line (LINKS_LINE), and
	// triageLinkJoin sits between a link's label and its address in
	// triage.links: a character that neither can hold.
	triageLinkMark = '🔗'
	triageLinkJoin = "\n"
)

var (
	// triageHeading is a markdown heading and its title (HEADING).
	triageHeading = regexp.MustCompile(`^ {0,3}#{1,6} +(.+?)[ #]*$`)
	whatsWrong    = regexp.MustCompile(`(?i)what(?:['’]s| ` + pyI + `s) wrong`)
	whatToDo      = regexp.MustCompile(`(?i)what to do`)
	// triageTitle is a parenthesised title, one level of nested parentheses
	// allowed (TITLE).
	triageTitle = `\(((?:[^()\n]|\([^()\n]*\))+)\)`
	// optionLine is an option bullet, "- **Option A (<title>):** ..."
	// (OPTION_LINE); proposedFixLine is the single-fix bullet
	// (PROPOSED_FIX_LINE).
	optionLine      = regexp.MustCompile(`^` + pySpace + `*[-*]` + pySpace + `+[*_]*Option ([A-Z])` + pySpace + `*` + triageTitle)
	proposedFixLine = regexp.MustCompile(`^` + pySpace + `*[-*]` + pySpace + `+[*_]*Proposed fix` + pySpace + `*` + triageTitle)
	// proposedFixWords is a proposed fix named in any case; namedFixes adds
	// the word boundaries (PROPOSED_FIX_NAMED).
	proposedFixWords = regexp.MustCompile(`(?i)proposed f` + pyI + `x`)
	// toAuthorize is the label of the clause that can say a pull request is
	// opened automatically, behind the marks that opensPullRequest skips;
	// openedMarker is that clause's marker words (OPENING_PULL_REQUEST).
	toAuthorize  = regexp.MustCompile(`(?i)^[*_]*To author` + pyI + `ze[*_]*:?`)
	openedMarker = regexp.MustCompile(`(?i)` + pyI + `s` + pySpace + `+be` + pyI + `ng` + pySpace + `+opened` + pySpace + `+automat` + pyI + `cally`)
	// blockKitFence is a line that opens a fence for the fold's cut: any
	// indent (BLOCK_KIT_FENCE).
	blockKitFence = regexp.MustCompile(`^` + pySpace + "*(`{3,}|~{3,})")
	// triageLink is a markdown link, its label and its address; the address
	// can hold balanced parentheses (MD_LINK).
	triageLink = regexp.MustCompile(`\[([^\]\n]+)\]\((https?://` + pyURLRun + `+(?:\(` + pyURLRun + `*\)` + pyURLRun + `*)*)\)`)
)

// FromTriage is an alert run's triage report as its chat card, with the
// card's text fallback, or false when the report gives no card and posts as
// text (chat_triage, for an alert that is no drift alert). report is the text
// as it posts: the fold holds it up to its first thematic break, and the
// fallback holds all of it.
func FromTriage(report string) (chatmsg.Message, string, bool) {
	parsed, ok := parseTriage(report)
	if !ok {
		return chatmsg.Message{}, "", false
	}
	shown := beforeDivider(report)
	if shown != report {
		// The buttons would offer what the fold no longer shows.
		if cut, ok := parseTriage(shown); !ok || !cut.equal(parsed) {
			return chatmsg.Message{}, "", false
		}
	}
	msg, ok := triageMessage(parsed, shown)
	if !ok {
		return chatmsg.Message{}, "", false
	}
	return msg, triageText(parsed, report), true
}

// triageChoice is one option of a report: its label as parse_triage gives
// it, its whole title, the reply a click sends, and whether the report
// recommends it.
type triageChoice struct {
	label, title, reply string
	recommended         bool
}

// triage is the result of one reading of a report: what the card needs
// (parse_triage's result, less its links, which the card does not show),
// and links, the label and the address of each markdown link on a links
// line, as written. parseTriage compares links between its two readings,
// and equal does not.
type triage struct {
	headline  string
	choices   []triageChoice
	foldTitle string
	links     []string
}

func (t triage) equal(o triage) bool {
	if t.headline != o.headline || t.foldTitle != o.foldTitle || len(t.choices) != len(o.choices) {
		return false
	}
	for i, c := range t.choices {
		if c != o.choices[i] {
			return false
		}
	}
	return true
}

// triageSection is one markdown heading of a report and the text under it.
// prose is the lines of the body outside a fenced block, as the pass over the
// whole report read each line; indented is whether one of them was an
// indentedFence line in the report, before the body lost the lead of its
// first line. rows is each line of the body in order, fenced lines included,
// with whether it is prose.
type triageSection struct {
	heading, body string
	prose         []string
	indented      bool
	rows          []triageRow
}

// triageRow is one line under a heading, and whether the pass over the report
// read it outside a fenced block.
type triageRow struct {
	line    string
	outside bool
}

// indentedFence is whether blockKitFence matches line and fenceLine does not:
// the blanks in front of the marker are four or more spaces, or hold a tab or
// another blank that is no space (_indented_fence).
func indentedFence(line string) bool {
	return blockKitFence.MatchString(line) && !fenceLine.MatchString(line)
}

// triagePart is one section, from the lines under its heading (_part). The
// body is those lines without the blank lines at its two ends, the lead of
// its first line and the tail of its last. Its prose is the lines that the
// pass over the whole report marked as outside a fenced block. A section with
// no line has one empty line of prose.
func triagePart(heading string, rows []triageRow) triageSection {
	first, last := -1, -1
	for i, r := range rows {
		if pyStrip(r.line) == "" {
			continue
		}
		if first < 0 {
			first = i
		}
		last = i
	}
	if first < 0 {
		return triageSection{heading: heading, prose: []string{""}}
	}
	rows = rows[first : last+1]
	raw := make([]string, len(rows))
	for i, r := range rows {
		raw[i] = r.line
	}
	// The first and the last row are not blank, so the strip takes no line
	// end away: lines has one entry for each row.
	lines := strings.Split(pyStrip(strings.Join(raw, "\n")), "\n")
	s := triageSection{heading: heading, body: strings.Join(lines, "\n")}
	for i, r := range rows {
		s.rows = append(s.rows, triageRow{lines[i], r.outside})
		if !r.outside {
			continue
		}
		s.prose = append(s.prose, lines[i])
		s.indented = s.indented || indentedFence(r.line)
	}
	return s
}

// triageSections is each heading of report outside a fenced block, in order,
// with its body and its prose (_parts).
func triageSections(report string) []triageSection { return triageSectionsBy(report, false) }

// triageSectionsBy is triageSections. With plugin, a line is outside a fenced
// block by nextBlockKitFence, read from the start of the report; the headings
// are the same.
func triageSectionsBy(report string, plugin bool) []triageSection {
	var out []triageSection
	var rows []triageRow
	heading, open, fence, drawn := "", false, "", ""
	for _, line := range strings.Split(report, "\n") {
		was, wasDrawn := fence, drawn
		fence = nextFence(line, fence)
		drawn = nextBlockKitFence(line, drawn)
		outside := was == "" && fence == ""
		var m []string
		if outside {
			m = triageHeading.FindStringSubmatch(line)
		}
		switch {
		case m != nil:
			if open {
				out = append(out, triagePart(heading, rows))
			}
			heading, rows, open = pyStrip(m[1]), nil, true
		case open:
			if plugin {
				outside = wasDrawn == "" && drawn == ""
			}
			rows = append(rows, triageRow{line, outside})
		}
	}
	if open {
		out = append(out, triagePart(heading, rows))
	}
	return out
}

// parseTriage is the headline and the choices of a triage report, or false
// when the report gives no card (parse_triage, with the bounds on what a
// part behind the next heading can do, and the cap). False too when the
// lines outside a fenced block by the presenter's rule and the lines outside
// one by the Slack plugin's rule give two results: such a report posts as
// text.
func parseTriage(report string) (triage, bool) {
	parsed, ok := triageOf(triageSections(report))
	if !ok {
		return triage{}, false
	}
	drawn, ok := triageOf(triageSectionsBy(report, true))
	if !ok || !drawn.equal(parsed) || !slices.Equal(drawn.links, parsed.links) {
		return triage{}, false
	}
	return parsed, true
}

// triageOf is parseTriage for one reading of the report's lines
// (triageSections).
func triageOf(sections []triageSection) (triage, bool) {
	start := -1
	for i, s := range sections {
		if !whatToDo.MatchString(s.heading) {
			continue
		}
		if start >= 0 {
			// Buttons from one part under a fold that shows both would
			// misstate the report.
			return triage{}, false
		}
		start = i
	}
	if start < 0 {
		return triage{}, false
	}
	// The lines from the "What to do" heading to the end of the report that
	// are outside a fenced block, which may quote the option form. Each line
	// is prose or not as the pass over the whole report read it. The option
	// bullets are those of the "What to do" part alone: the first partEnd of
	// these lines.
	var lines []string
	partEnd := 0
	for i, s := range sections[start:] {
		if s.indented {
			// A report with such a line gets no card and posts as text.
			return triage{}, false
		}
		lines = append(lines, s.prose...)
		if i == 0 {
			partEnd = len(lines)
		}
	}
	part, after := lines[:partEnd], lines[partEnd:]
	for _, line := range after {
		if optionLine.MatchString(line) {
			// An option bullet behind the next heading is no button, and a
			// card without it would misstate the report. A proposed-fix
			// bullet there is no button either: the fix is read from the
			// part alone, and the guards below count a fix named anywhere.
			return triage{}, false
		}
	}
	// The recommendation and the "To authorize" clause are those of the part
	// too: text behind the next heading chooses no primary choice and takes
	// no choice away. parse_triage reads both to the end of the report. A
	// report that has one of them behind the heading, or one that wraps
	// over it, gives no card, so the two sides give the same card where both
	// give one.
	partText, afterText, restText := strings.Join(part, "\n"), strings.Join(after, "\n"), strings.Join(lines, "\n")
	recommended, hasRecommended := recommendedLetter(partText)
	if letter, ok := recommendedLetter(restText); ok != hasRecommended || letter != recommended {
		return triage{}, false
	}
	if _, ok := recommendedLetter(afterText); ok {
		return triage{}, false
	}
	opened := opensPullRequest(partText)
	if opensPullRequest(afterText) || opensPullRequest(restText) != opened {
		return triage{}, false
	}

	type option struct {
		letter byte
		title  string
	}
	var options []option
	seen := map[byte]bool{}
	for _, line := range part {
		m := optionLine.FindStringSubmatch(line)
		if m == nil || seen[m[1][0]] {
			continue
		}
		seen[m[1][0]] = true
		options = append(options, option{m[1][0], plainLine(m[2])})
	}
	if len(options) > triageOptionsMax {
		return triage{}, false
	}
	var choices []triageChoice
	for _, o := range options {
		choices = append(choices, optionChoice(o.letter, o.title, hasRecommended && recommended == o.letter))
	}
	// The headings and the fenced lines count for the two guards: neither
	// hides an option from them.
	var namedParts []string
	for _, s := range sections[start:] {
		namedParts = append(namedParts, s.heading+"\n"+s.body)
	}
	named := strings.Join(namedParts, "\n")
	for _, letter := range namedOptions(named) {
		if !seen[letter] {
			// A row of buttons without an option that the report names
			// would misstate it.
			return triage{}, false
		}
	}
	fixesNamed := namedFixes(named)
	if len(choices) > 0 && fixesNamed > 0 {
		// So would lettered buttons beside a proposed fix that has none.
		return triage{}, false
	}
	if len(choices) == 0 {
		// One button stands for one fix; a second fix named anywhere would
		// be left out.
		var fixes []string
		for _, line := range part {
			if m := proposedFixLine.FindStringSubmatch(line); m != nil {
				fixes = append(fixes, m[1])
			}
		}
		if len(fixes) == 1 && fixesNamed == 1 {
			title := plainLine(fixes[0])
			choices = append(choices, triageChoice{label: title, title: title, reply: triageSingleReply, recommended: true})
		}
	}
	if len(choices) == 0 {
		return triage{}, false
	}
	wrong := ""
	for _, s := range sections {
		if whatsWrong.MatchString(s.heading) {
			wrong = s.body
			break
		}
	}
	headline, _ := splitAnswer(wrong)
	if headline == "" {
		return triage{}, false
	}
	foldTitle := triageFoldTitleSingle
	if len(choices) > 1 {
		foldTitle = triageFoldTitleOptions
	}
	if opened {
		// The report says that its recommended fix is opened without a
		// reply, so no button offers it.
		kept := choices[:0:0]
		for _, c := range choices {
			if !c.recommended {
				kept = append(kept, c)
			}
		}
		choices = kept
	}
	var links []string
	for _, line := range lines {
		if !linksLine(line) {
			continue
		}
		for _, m := range triageLink.FindAllStringSubmatch(line, -1) {
			links = append(links, m[1]+triageLinkJoin+m[2])
		}
	}
	return triage{headline: headline, choices: choices, foldTitle: foldTitle, links: links}, true
}

// linksLine is whether line is a links line of a report: the link mark
// behind characters that are no word characters (LINKS_LINE).
func linksLine(line string) bool {
	for _, r := range line {
		if r == triageLinkMark {
			return true
		}
		if pyWord(r) {
			return false
		}
	}
	return false
}

// ownTitle is title without a recommended suffix of its own (_own_title).
func ownTitle(title string) string {
	for strings.HasSuffix(title, triageRecommendedSuffix) {
		title = strings.TrimSuffix(title, triageRecommendedSuffix)
	}
	return title
}

// optionChoice is a lettered option's choice: the title as the label,
// clipped in front of the recommended suffix so that the suffix shows, and
// the reply that names the option by its letter (_option_choice).
func optionChoice(letter byte, title string, recommended bool) triageChoice {
	own := ownTitle(title)
	label := own
	if recommended {
		label = clipRunes(label, buttonTextMax-runeLen(triageRecommendedSuffix)) + triageRecommendedSuffix
	}
	return triageChoice{label: label, title: own, reply: triageOptionReply + string(rune(letter)), recommended: recommended}
}

// pyAlnum is Python's str.isalnum for one character: a letter or a number.
// With the underscore it is the word character of a Python pattern.
func pyAlnum(r rune) bool { return unicode.IsLetter(r) || unicode.IsNumber(r) }

func pyWord(r rune) bool { return r == '_' || pyAlnum(r) }

func isEmphasisMark(r rune) bool { return r == '*' || r == '_' }

// isOptionLetter reports whether r can be the letter of an option.
func isOptionLetter(r rune) bool { return r >= triageLetterFirst && r <= triageLetterLast }

// letterByte is an option's letter as a byte. isOptionLetter holds the
// letter in ASCII, so it is the one byte of its string; no rune is cut to a
// byte here.
func letterByte(r rune) byte { return string(r)[0] }

// skipRunes is the first index at or after i whose rune keep refuses.
func skipRunes(rs []rune, i int, keep func(rune) bool) int {
	for i < len(rs) && keep(rs[i]) {
		i++
	}
	return i
}

// lineLead is the index behind the marks that can open a line in front of a
// label: the characters that are no word character and no line break, then
// emphasis marks (the patterns' "^[^\w\n]*[*_]*").
func lineLead(rs []rune, i int) int {
	i = skipRunes(rs, i, func(r rune) bool { return r != '\n' && !pyWord(r) })
	return skipRunes(rs, i, isEmphasisMark)
}

// lineStarts is the index of the first rune of each line of rs.
func lineStarts(rs []rune) []int {
	starts := []int{0}
	for i, r := range rs {
		if r == '\n' {
			starts = append(starts, i+1)
		}
	}
	return starts
}

// recommendedLetter is the letter of the first recommendation line of text,
// "- ✅ **Recommended: Option B**" (RECOMMENDED). Only marks can come in
// front of the word, so "Not Recommended: Option A" is none, and the letter
// ends the word it is in.
func recommendedLetter(text string) (byte, bool) {
	rs := []rune(text)
	for _, start := range lineStarts(rs) {
		i := lineLead(rs, start)
		if !hasAt(rs, i, triageRecommendedWord) {
			continue
		}
		i = skipRunes(rs, i+runeLen(triageRecommendedWord), isEmphasisMark)
		if i < len(rs) && rs[i] == triageLabelEnd {
			i++
		}
		i = skipRunes(rs, i, func(r rune) bool { return isEmphasisMark(r) || isPySpace(r) })
		if !hasAt(rs, i, triageOptionWord) {
			continue
		}
		i += runeLen(triageOptionWord)
		if i >= len(rs) || !isOptionLetter(rs[i]) {
			continue
		}
		if i+1 < len(rs) && pyAlnum(rs[i+1]) {
			continue
		}
		return letterByte(rs[i]), true
	}
	return 0, false
}

// namedOptions is the letter of each option that text names as a word of
// its own, an option that is no bullet included (OPTION_NAMED).
func namedOptions(text string) []byte {
	rs := []rune(text)
	word := []rune(triageOptionWord)
	var out []byte
	for i := 0; i+len(word) < len(rs); i++ {
		if !hasAt(rs, i, triageOptionWord) || (i > 0 && pyWord(rs[i-1])) {
			continue
		}
		letter := i + len(word)
		if !isOptionLetter(rs[letter]) || (letter+1 < len(rs) && pyWord(rs[letter+1])) {
			continue
		}
		out = append(out, letterByte(rs[letter]))
	}
	return out
}

// runeBefore and runeAt are the rune that ends in front of the byte offset
// i of s, and the one that starts at it; false at an end of s.
func runeBefore(s string, i int) (rune, bool) {
	if i <= 0 {
		return 0, false
	}
	r, _ := utf8.DecodeLastRuneInString(s[:i])
	return r, true
}

func runeAt(s string, i int) (rune, bool) {
	if i >= len(s) {
		return 0, false
	}
	r, _ := utf8.DecodeRuneInString(s[i:])
	return r, true
}

// namedFixes is how many times text names a proposed fix as words of their
// own, in any case and any form (PROPOSED_FIX_NAMED).
func namedFixes(text string) int {
	n := 0
	for _, loc := range proposedFixWords.FindAllStringIndex(text, -1) {
		if r, ok := runeBefore(text, loc[0]); ok && pyWord(r) {
			continue
		}
		if r, ok := runeAt(text, loc[1]); ok && pyWord(r) {
			continue
		}
		n++
	}
	return n
}

// opensPullRequest reports whether a "To authorize" clause of text says that
// the pull request "is being opened automatically" (OPENING_PULL_REQUEST).
// The clause starts on a line that opens with the label, behind marks alone,
// and runs over the lines that continue it: it ends in front of a line that
// opens with a list mark, a "#", a thematic break or nothing but blanks
// (authorizeClauseEnds). The marker words start inside the clause, are words of their
// own, and can wrap over lines.
func opensPullRequest(text string) bool {
	// Each line break that ends a clause, and each start of the marker
	// words, as byte offsets in rising order; one pass for each, so the
	// search below reads no part of the text a second time.
	var ends []int
	for i := 0; i < len(text); i++ {
		if text[i] == '\n' && authorizeClauseEnds(text[i+1:]) {
			ends = append(ends, i)
		}
	}
	var markers []int
	for _, loc := range openedMarker.FindAllStringIndex(text, -1) {
		if r, ok := runeBefore(text, loc[0]); ok && pyAlnum(r) {
			continue
		}
		if r, ok := runeAt(text, loc[1]); ok && pyAlnum(r) {
			continue
		}
		markers = append(markers, loc[0])
	}
	if len(markers) == 0 {
		return false
	}
	for start := 0; start <= len(text); {
		lead := start + lineLeadBytes(text[start:])
		if loc := toAuthorize.FindStringIndex(text[lead:]); loc != nil {
			from := lead + loc[1]
			end := len(text)
			if k := sort.SearchInts(ends, from); k < len(ends) {
				end = ends[k]
			}
			if k := sort.SearchInts(markers, from); k < len(markers) && markers[k] < end {
				return true
			}
		}
		next := strings.IndexByte(text[start:], '\n')
		if next < 0 {
			break
		}
		start += next + 1
	}
	return false
}

// lineLeadBytes is how many bytes of line the label's leading marks take:
// the characters that are no word character and no line break. The emphasis
// marks behind them belong to toAuthorize.
func lineLeadBytes(line string) int {
	for i, r := range line {
		if r == '\n' || pyWord(r) {
			return i
		}
	}
	return len(line)
}

// authorizeClauseEnds reports whether rest, the text behind a line break, opens with
// a line that ends a "To authorize" clause: a list mark at its very start; a
// list mark and a blank, a "#" or a thematic break behind blanks and tabs;
// or nothing but white space.
func authorizeClauseEnds(rest string) bool {
	line := rest
	if i := strings.IndexByte(rest, '\n'); i >= 0 {
		line = rest[:i]
	}
	if line != "" && strings.IndexByte(clauseListMarks, line[0]) >= 0 {
		return true
	}
	if strings.TrimFunc(line, isPySpace) == "" {
		return true
	}
	body := strings.TrimLeft(line, clauseBlanks)
	if body == "" {
		return false
	}
	if body[0] == clauseHeadingRun {
		return true
	}
	if strings.IndexByte(clauseListMarks, body[0]) >= 0 && len(body) > 1 && strings.IndexByte(clauseBlanks, body[1]) >= 0 {
		return true
	}
	if strings.IndexByte(dividerMarks, body[0]) < 0 {
		return false
	}
	// A thematic break: the same mark dividerMarksMin times or more, blanks
	// and tabs between the marks, and nothing behind the last one but
	// blanks, tabs and a carriage return.
	mark := body[0]
	marks := strings.TrimRight(body, clauseBreakTail)
	count := 0
	for i := 0; i < len(marks); i++ {
		switch {
		case marks[i] == mark:
			count++
		case strings.IndexByte(clauseBlanks, marks[i]) < 0:
			return false
		}
	}
	return count >= dividerMarksMin
}

// isDivider reports whether line is a thematic break as the Slack plugin
// draws one: at most dividerLeadMax white-space characters, then one mark
// dividerMarksMin times or more with nothing but white space between and
// behind (DIVIDER).
func isDivider(line string) bool {
	rs := []rune(line)
	lead := skipRunes(rs, 0, isPySpace)
	if lead > dividerLeadMax || lead == len(rs) || !strings.ContainsRune(dividerMarks, rs[lead]) {
		return false
	}
	mark, count := rs[lead], 0
	for _, r := range rs[lead:] {
		switch {
		case r == mark:
			count++
		case !isPySpace(r):
			return false
		}
	}
	return count >= dividerMarksMin
}

// nextBlockKitFence is the fence open behind line by the Slack plugin's
// rule, given the one open in front of it: a line that starts with the
// opener, behind any indent, closes it (_block_kit_fence).
func nextBlockKitFence(line, fence string) string {
	if fence == "" {
		if m := blockKitFence.FindStringSubmatch(line); m != nil {
			return m[1]
		}
		return ""
	}
	if strings.HasPrefix(strings.TrimLeftFunc(line, isPySpace), fence) {
		return ""
	}
	return fence
}

// beforeDivider is report up to its first thematic break outside a fence,
// which is where the fold ends (_before_divider).
func beforeDivider(report string) string {
	lines := strings.Split(report, "\n")
	fence := ""
	for i, line := range lines {
		was := fence
		fence = nextBlockKitFence(line, fence)
		if was == "" && fence == "" && isDivider(line) {
			return strings.TrimRightFunc(strings.Join(lines[:i], "\n"), isPySpace)
		}
	}
	return report
}

// pyLine is text on one line: its white-space runs, line breaks included, as
// single spaces (_line).
func pyLine(text string) string { return strings.Join(strings.FieldsFunc(text, isPySpace), " ") }

// triageLabel is a choice's label: the option's title on one line, without
// the recommended suffix, clipped (_triage_label).
func triageLabel(label string) string {
	return clipRunes(pyLine(strings.TrimSuffix(label, triageRecommendedSuffix)), buttonTextMax)
}

// triageButtonText is a choice's label as its button shows it: triageLabel
// without the Unicode format characters, on one line, clipped. The text
// fallback names the option by the same text.
func triageButtonText(label string) string {
	return clipRunes(pyLine(chatmsg.ButtonText(triageLabel(label))), buttonTextMax)
}

// triageHeadline is a headline as the card and the fallback show it: plain
// text on one line, clipped (_headline).
func triageHeadline(headline string) string {
	return clipRunes(pyLine(plainLine(headline)), chatHeadlineMax)
}

// triageMessage is the card of a parsed report, with shown under its fold,
// or false when it can be no card: an empty label, or a message that the
// validator refuses, as it does a fold past its cap and a label that the
// gateway would act on as a command (triage_message, less its links and
// with the validator, which that function does not ask). Each label is the
// option's title and is display only: a click sends the choice's reply, one
// of the fixed option replies.
func triageMessage(t triage, shown string) (chatmsg.Message, bool) {
	choices := make([]chatmsg.Choice, 0, len(t.choices))
	for _, c := range t.choices {
		if !chattext.IsOptionReply(c.reply) {
			return chatmsg.Message{}, false
		}
		text := triageButtonText(c.label)
		if text == "" {
			return chatmsg.Message{}, false
		}
		choice := chatmsg.Choice{Text: text, Primary: c.recommended}
		if c.reply != text {
			choice.Reply = c.reply
		}
		choices = append(choices, choice)
	}
	title := []rune(t.foldTitle)
	msg := chatmsg.Message{
		Schema:   chatmsg.Schema,
		Headline: triageHeadline(t.headline),
		Fold:     &chatmsg.Fold{Title: string(title[:min(len(title), triageFoldTitleMax)]), Text: shown},
		Choices:  choices,
	}
	if layout, _ := chatmsg.Validate(msg, chatmsg.Result); layout != nil {
		return chatmsg.Message{}, false
	}
	return msg, true
}

// triageText is the card's text fallback: the headline, each option by its
// button's text with the reply that asks for it, then the report
// (triage_text; a parsed report has no detail). The headline is read without
// its Unicode format characters; a headline that is empty then is left out.
func triageText(t triage, report string) string {
	var head []string
	if line := triageHeadline(chatmsg.ButtonText(t.headline)); line != "" {
		head = append(head, line)
	}
	for _, c := range t.choices {
		head = append(head, triageButtonText(c.label)+triageOfferJoin+c.reply)
	}
	return strings.Join(head, "\n") + "\n\n" + report
}

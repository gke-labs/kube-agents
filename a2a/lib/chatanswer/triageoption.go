package chatanswer

// The text of one option of a triage report, for the turn of a reply that
// picks the option (docs/designs/alert-route-chat-cards.md, "What a click
// starts"). A reply names an option by its letter alone, so the turn shows
// the person the text that the letter stands for. The reader takes that text
// by the bounds of the card's parser (parseTriage), not by a model's read of
// the report: an option is a bullet of the "What to do" part, and a report
// that the parser refuses has no option here.

import "strings"

// TriageOption is one option of a triage report as a reply picks it.
type TriageOption struct {
	// Letter is the option's letter, or "" for the report's one proposed fix.
	Letter string
	// Text is the option as the report has it: the lines of its list item in
	// the "What to do" part (optionText).
	Text string
}

// TriageOptionOf is the option of report that a reply picks. letter is the
// letter that the reply names, or "" for a bare apply, which picks the
// report's one proposed fix or the option that the report recommends. It is
// false when the report gives no choice for that reply: a report that
// parseTriage refuses, a letter with no option, a bare apply under several
// options with none recommended, or the recommended choice of a report that
// says that its pull request is opened with no reply.
func TriageOptionOf(report, letter string) (TriageOption, bool) {
	parsed, ok := parseTriage(report)
	if !ok {
		return TriageOption{}, false
	}
	reply, ok := pickedReply(parsed.choices, letter)
	if !ok {
		return TriageOption{}, false
	}
	picked := strings.TrimPrefix(strings.TrimPrefix(reply, triageOptionReply), triageSingleReply)
	// parseTriage took the report, so it has one "What to do" part.
	for _, s := range triageSections(report) {
		if !whatToDo.MatchString(s.heading) {
			continue
		}
		text, ok := optionText(s.rows, picked)
		return TriageOption{Letter: picked, Text: text}, ok
	}
	return TriageOption{}, false
}

// pickedReply is the reply of the choice that letter picks: the choice with
// that letter, or for "" the one proposed fix, else the recommended option.
func pickedReply(choices []triageChoice, letter string) (string, bool) {
	want := triageSingleReply
	if letter != "" {
		want = triageOptionReply + letter
	}
	recommended := ""
	for _, c := range choices {
		if c.reply == want {
			return c.reply, true
		}
		if c.recommended {
			recommended = c.reply
		}
	}
	return recommended, letter == "" && recommended != ""
}

// optionText is the lines of the "What to do" part that hold one option:
// from its bullet, the first for letter ("" for the proposed fix), up to the
// line that ends its list item, or the end of the part, without the blank
// lines at its end. The item ends in front of an item of the part
// (opensPartItem), a thematic break, another list item at the bullet's indent
// or less, and a line at that indent behind a blank line: text of the part
// that is not the option's. A line with more indent, and a line directly
// under the item with no blank line between, continue it. A fenced line is
// never a bullet and never an end; it stays in the text of the option that
// it is in.
func optionText(rows []triageRow, letter string) (string, bool) {
	start, end := -1, len(rows)
	indent, blank := 0, false
	for i, r := range rows {
		if !r.outside {
			blank = false
			continue
		}
		if start < 0 {
			if opensOption(r.line, letter) {
				start, indent = i, indentOf(r.line)
			}
			continue
		}
		if pyStrip(r.line) == "" {
			blank = true
			continue
		}
		outdented := indentOf(r.line) <= indent && (blank || listMarker.MatchString(r.line))
		if opensPartItem(r.line) || isDivider(r.line) || outdented {
			end = i
			break
		}
		blank = false
	}
	if start < 0 {
		return "", false
	}
	lines := make([]string, 0, end-start)
	for _, r := range rows[start:end] {
		lines = append(lines, r.line)
	}
	return strings.TrimRightFunc(strings.Join(lines, "\n"), isPySpace), true
}

// opensOption reports whether line is the bullet of the option with letter,
// or the proposed-fix bullet for "".
func opensOption(line, letter string) bool {
	if letter == "" {
		return proposedFixLine.MatchString(line)
	}
	m := optionLine.FindStringSubmatch(line)
	return m != nil && m[1] == letter
}

// opensPartItem reports whether line opens an item of the "What to do" part
// that ends the option in front of it: an option bullet, a proposed-fix
// bullet, the recommendation line, or the "To authorize" line.
func opensPartItem(line string) bool {
	if optionLine.MatchString(line) || proposedFixLine.MatchString(line) {
		return true
	}
	if _, ok := recommendedLetter(line); ok {
		return true
	}
	return toAuthorize.MatchString(line[lineLeadBytes(line):])
}

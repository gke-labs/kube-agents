package answerscrub

import (
	"regexp"
	"strings"
	"unicode"
)

const (
	// textListingDividerMarks are the characters a divider line is drawn
	// with: the dashes or equals signs under a header, the corners and bars
	// of a frame, the colons of a delimiter row, and the blanks between
	// them.
	textListingDividerMarks = "-=+|: \t"
	// A divider line holds one of these runs, so a lone mark is not one.
	textListingDashRun   = "--"
	textListingEqualsRun = "=="
	// textListingBar and textListingComma split the cells of a framed and
	// of a comma-separated listing; textListingEscape before a bar makes it
	// content.
	textListingBar    = '|'
	textListingComma  = ','
	textListingEscape = '\\'
	// textListingLineEnd ends a line, textListingBlanks stand around a
	// cell, and textListingLineTail may follow the last cell of a line.
	textListingLineEnd  = '\n'
	textListingBlanks   = " \t"
	textListingLineTail = "\r \t"
	// textListingMinCells is the fewest cells a line of a listing has.
	textListingMinCells = 2
	// textListingHeaderMaxWords is the most words a header cell written as
	// words has: a column name, not a sentence.
	textListingHeaderMaxWords = 3
	// textListingRounds is how many times scrubInlineTo lets the listing
	// rule read the text, each time after the other rules have read it.
	textListingRounds = 2
)

// textListingSplit is how the cells of a listing's lines are split.
type textListingSplit int

const (
	textListingNoSplit textListingSplit = iota
	textListingBars                     // at each bar, as a database client's frame or a pipe table has them
	textListingGaps                     // at a tab or at two or more spaces, as a command aligns its columns
	textListingCommas                   // at each comma
)

// textListingGapPattern is a gap inside a line: a tab, or two or more
// spaces. A line that has one splits as markerTableCells splits it.
var textListingGapPattern = regexp.MustCompile(`\t| {2,}`)

// textListingHeaderWordsPattern is a header cell written as words: letters,
// with blanks and the marks a column name has between them.
var textListingHeaderWordsPattern = regexp.MustCompile(`^[A-Za-z][A-Za-z _-]*$`)

// scrubTextListings redacts the value cells of a plain-text listing under a
// header line, as a command prints one: its cells split at a tab or at two
// or more spaces, at the bars of a frame, or at commas. (A listing here is
// that text form; tableHeaderIsListing is about a table that lists
// resources.) It runs on the text the rules of inlineScrubRules have
// finished (scrubInlineTo), so each of their results stands. The cells are
// read by the table rule (tableBlockSpans), as the cells of a markdown
// table are. A redaction marker stays as written. A row is read by its
// first cell only where the second column's header names a value, and no
// value is tracked. Everything else in the text stays as written: the
// blanks between the cells, a divider line, the lines of a frame.
func scrubTextListings(s string) string {
	if strings.IndexByte(s, textListingLineEnd) < 0 {
		return s
	}
	return redactSpans(s, mergeSpans(textListingSpans(s)))
}

// textListingSpans is the value-cell spans scrubTextListings redacts. A
// listing is a header line (textListingHeader) and the rows below it, each
// split as the header is. A divider line between them is passed over. The
// first line that is neither ends the listing: a line with fewer than
// textListingMinCells cells, or, in a comma-separated listing, a line whose
// cell count is not the header's. In a listing that is split at its gaps, a
// second header line (textListingHeaderLine) stays as written. If it names
// a credential past its first cell, or a column of values in its second
// cell, the rows below it are read under it too, up to the next such line,
// and under the first header as the rows above it are. Each header is read
// one time, each line is a header candidate at most once and a row under
// two headers at most, so the rule is linear in the length of s.
func textListingSpans(s string) [][2]int {
	var lines [][2]int
	for lo := 0; lo < len(s); {
		hi := strings.IndexByte(s[lo:], textListingLineEnd)
		if hi < 0 {
			hi = len(s)
		} else {
			hi += lo
		}
		lines = append(lines, [2]int{lo, hi})
		lo = hi + 1
	}
	lineText := func(i int) string { return s[lines[i][0]:lines[i][1]] }
	var spans [][2]int
	for i := 0; i < len(lines); {
		split := textListingSplitOf(lineText(i))
		var header [][2]int
		if !textListingDividerLine(lineText(i)) {
			header = textListingCells(s, lines[i], split)
		}
		if len(header) < textListingMinCells || !textListingHeader(s, header, split, textListingRuled(s, lines, i, split, len(header))) {
			i++
			continue
		}
		// A row whose first cell is a credential key is read by that cell
		// only under a key and value header: the first column of a
		// command's listing names resources.
		keyRows := tableHeaderIsValue(s, header[1])
		first := tableColumnsOf(s, header, keyRows)
		var rows [][][2]int
		// below is the last second header line that names a column to
		// read, and rows[from:] are the rows under it.
		var below [][2]int
		from := 0
		readBelow := func() {
			if below != nil && from < len(rows) {
				spans = append(spans, tableBlockSpans(s, below, rows[from:], tableHeaderIsValue(s, below[1]), nil)...)
			}
		}
		j := i + 1
		for ; j < len(lines); j++ {
			if textListingDividerLine(lineText(j)) {
				continue
			}
			cells := textListingCells(s, lines[j], split)
			if len(cells) < textListingMinCells || split == textListingCommas && len(cells) != len(header) {
				break
			}
			if split == textListingGaps && len(cells) == len(header) && markerTableHeader(s, cells) && textListingHeaderLine(s, first, cells, keyRows) {
				if tableHeaderIsValue(s, cells[1]) || textListingNamesCredential(s, cells[1:]) {
					readBelow()
					below, from = cells, len(rows)
				}
				continue
			}
			if !textListingHoldsMarker(lineText(j)) {
				rows = append(rows, cells)
			}
		}
		readBelow()
		if len(rows) > 0 {
			spans = append(spans, tableBlockSpans(s, header, rows, keyRows, nil)...)
		}
		i = j
	}
	return spans
}

// textListingHeaderLine says whether cells, a line of upper-case labels
// (markerTableHeader) with the header's cell count below the first header
// of a listing (first, its columns), is a second header line: each cell that
// the table rule would redact as a row's cell names a column (a credential
// key, or a column of a resource's name or state). A line with any other
// word in such a cell is a row, and so is a line that the table rule reads
// by its first cell (keyRows, and a credential key in that cell).
func textListingHeaderLine(s string, first tableColumns, cells [][2]int, keyRows bool) bool {
	if _, key := tableSecretKeyClass(s[cells[0][0]:cells[0][1]]); keyRows && key {
		return false
	}
	c := 0
	for _, sp := range mergeSpans(first.rowSpans(s, cells, nil)) {
		for c < len(cells) && cells[c][1] < sp[1] {
			c++
		}
		if c == len(cells) || sp[0] < cells[c][0] {
			return false
		}
		if _, key := tableSecretKeyClass(s[cells[c][0]:cells[c][1]]); !key && !markerTableNeutralHeader(s, cells[c]) {
			return false
		}
	}
	return true
}

// textListingNamesCredential says whether one of cells, cells of a header
// line, names a credential key (tableSecretKeyClass).
func textListingNamesCredential(s string, cells [][2]int) bool {
	for _, c := range cells {
		if _, key := tableSecretKeyClass(s[c[0]:c[1]]); key {
			return true
		}
	}
	return false
}

// textListingRuled says whether the line below line i marks it as a header
// of count cells: a divider line, under a framed header of any form, and
// under a header split at its gaps when the divider splits into as many
// cells. A comma-separated listing has no divider line.
func textListingRuled(s string, lines [][2]int, i int, split textListingSplit, count int) bool {
	if i+1 >= len(lines) || !textListingDividerLine(s[lines[i+1][0]:lines[i+1][1]]) {
		return false
	}
	switch split {
	case textListingBars:
		return true
	case textListingGaps:
		return len(markerTableCells(s, lines[i+1][0], lines[i+1][1])) == count
	}
	return false
}

// textListingHoldsMarker says whether line holds a redaction marker in any
// letter case (markerPrefix).
func textListingHoldsMarker(line string) bool {
	for i := 0; i < len(line); i++ {
		j := strings.IndexByte(line[i:], Redacted[0])
		if j < 0 {
			return false
		}
		i += j
		if markerPrefix(line[i:]) {
			return true
		}
	}
	return false
}

// textListingSplitOf is how a listing that opens with line splits its
// cells: at bars when the line has one, else at its gaps, else at commas.
func textListingSplitOf(line string) textListingSplit {
	line = strings.TrimSpace(line)
	switch {
	case strings.ContainsRune(line, textListingBar):
		return textListingBars
	case textListingGapPattern.MatchString(line):
		return textListingGaps
	case strings.ContainsRune(line, textListingComma):
		return textListingCommas
	}
	return textListingNoSplit
}

// textListingCells is the content span of each cell of the line at
// s[line[0]:line[1]], trimmed of blanks. At its gaps a line splits as
// markerTableCells splits it: a run of blanks that holds a tab or two
// spaces is one gap. A line with no gap or no comma is one cell; a line
// with no bar, or a split of textListingNoSplit, gives nil. A bar that
// opens or closes the line bounds no cell, and one escaped with a backslash
// is content, as in a pipe table.
func textListingCells(s string, line [2]int, split textListingSplit) [][2]int {
	if split == textListingGaps {
		return markerTableCells(s, line[0], line[1])
	}
	lo, hi := line[0], line[1]
	for hi > lo && strings.IndexByte(textListingLineTail, s[hi-1]) >= 0 {
		hi--
	}
	for lo < hi && strings.IndexByte(textListingBlanks, s[lo]) >= 0 {
		lo++
	}
	var cuts []int // the separators inside s[lo:hi], in order
	switch split {
	case textListingBars:
		for i := lo; i < hi; i++ {
			if s[i] == textListingEscape {
				i++
				continue
			}
			if s[i] == textListingBar {
				cuts = append(cuts, i)
			}
		}
		if len(cuts) == 0 {
			return nil
		}
	case textListingCommas:
		for i := lo; i < hi; i++ {
			if s[i] == textListingComma {
				cuts = append(cuts, i)
			}
		}
	default:
		return nil
	}
	var cells [][2]int
	at := lo
	for _, cut := range cuts {
		cells = append(cells, [2]int{at, cut})
		at = cut + 1
	}
	cells = append(cells, [2]int{at, hi})
	if split == textListingBars {
		if first := cells[0]; first[0] == first[1] {
			cells = cells[1:]
		}
		if n := len(cells); n > 0 && cells[n-1][0] == cells[n-1][1] {
			cells = cells[:n-1]
		}
	}
	for k, c := range cells {
		for c[0] < c[1] && strings.IndexByte(textListingBlanks, s[c[0]]) >= 0 {
			c[0]++
		}
		for c[1] > c[0] && strings.IndexByte(textListingBlanks, s[c[1]-1]) >= 0 {
			c[1]--
		}
		cells[k] = c
	}
	return cells
}

// textListingDividerLine says whether line only draws a divider: the
// dashes or equals signs under a header, the border of a frame, a delimiter
// row with two or more dashes in a cell.
func textListingDividerLine(line string) bool {
	line = strings.TrimSpace(line)
	if !strings.Contains(line, textListingDashRun) && !strings.Contains(line, textListingEqualsRun) {
		return false
	}
	return strings.Trim(line, textListingDividerMarks) == ""
}

// textListingHeader says whether cells, the cells of a line split as split
// says, read as the header of a listing. ruled (textListingRuled) makes
// them one. A framed line is a header only so. Else every cell is in
// capitals, as a command prints its column names, or every cell is words
// (textListingHeaderWordsPattern, at most textListingHeaderMaxWords of
// them) and one past the first names a credential or a column of values.
func textListingHeader(s string, cells [][2]int, split textListingSplit, ruled bool) bool {
	if ruled || split == textListingBars {
		return ruled
	}
	capitals, words, named := true, true, false
	for c, cell := range cells {
		text := s[cell[0]:cell[1]]
		if !strings.ContainsFunc(text, unicode.IsLetter) || strings.ToUpper(text) != text {
			capitals = false
		}
		if !textListingHeaderWordsPattern.MatchString(text) || len(strings.Fields(text)) > textListingHeaderMaxWords {
			words = false
		}
		if c >= 1 {
			if _, ok := tableSecretKeyClass(text); ok || tableHeaderIsValue(s, cell) {
				named = true
			}
		}
	}
	return capitals || words && named
}

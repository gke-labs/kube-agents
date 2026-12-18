package gateway

import (
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
)

// Slack's mrkdwn has no headings, rules, list markers or tables, and an
// executor's markdown answer uses all four, so in a Slack thread they showed
// raw: "### Pods", "---", "* item", and a table's pipes and ":---" row. This
// pass rewrites those line-level forms before toMrkdwn escapes the text and
// translates bold and links: a heading becomes a bold line, a rule goes, a
// bullet becomes "•", and a compact plain table becomes a monospace block
// whose columns line up; a Slack table wider than slackTableWidthMax or
// holding a live link becomes a bullet list so its header rule does not wrap
// in Slack's thread pane and its links stay clickable. Google Chat's text
// format has the same gaps bar one, so the Google Chat adapter runs the same
// pass (rewriteLineForms, from toGchatText) with its own list marker and
// monospace tables: Chat draws a bulleted list from "- " and "* " itself, so
// there every marker becomes "- ". A line any part of which sits in a fenced
// block (mdCodeSpanRE, so a fence opened mid-line counts) is left as written.
// It runs on the raw text, before escaping, so a table's column widths are
// measured on what Slack will display (Slack decodes the escaped &, < and >
// back). Widths are counted in runes, so a cell holding East Asian wide
// characters or emoji pads short. The relay chunks a long answer before this
// runs and each chunk is rewritten alone; a table the chunker cuts gets its
// header and delimiter rows again at the head of the next chunk (chatChunks),
// so each part renders cleanly.
var (
	// slackHeadingRE is an ATX heading: up to three spaces, one to six #,
	// whitespace, the text, and an optional closing run of # set off by
	// whitespace (so "## Using C#" keeps its #).
	slackHeadingRE = regexp.MustCompile(`^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$`)
	// slackNotParagraphRE is a line that falls through the rewrites but is
	// not a paragraph a setext underline could make a heading: indented (a
	// list item's continuation), an ordered-list item, or a blockquote line.
	slackNotParagraphRE = regexp.MustCompile(`^(?:[ \t]|\d+[.)][ \t]|>)`)
	// slackTildeFenceRE opens or closes a tilde-fenced code block, which
	// mdCodeSpanRE (backticks only) does not see.
	slackTildeFenceRE = regexp.MustCompile(`^ {0,3}~~~`)
	// slackSetextRE is a setext heading's underline: a run of = or of -
	// with no spaces inside it, under a paragraph line.
	slackSetextRE = regexp.MustCompile(`^ {0,3}(?:=+|-+)[ \t]*$`)
	// slackRuleRE is a thematic break: three or more of one of - * _, with
	// optional spaces between them, so "--" or a stray "**" line stays.
	slackRuleRE = regexp.MustCompile(`^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$`)
	// slackBulletRE is an unordered list item: indentation, one of - * +,
	// whitespace, the item.
	slackBulletRE = regexp.MustCompile(`^([ \t]*)[-*+][ \t]+(.*)$`)
	// slackTableSepRE is a table's delimiter row: cells of dashes with
	// optional alignment colons, separated by pipes, outer pipes optional.
	// The row must also carry a pipe (slackTablePipe), as GFM requires, so a
	// bare "---" under a line that happens to hold a pipe stays a rule.
	slackTableSepRE = regexp.MustCompile(`^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$`)
	// mdLinkSpanRE is the span of a markdown link, label and destination,
	// as either surface's link rule reads one: masked while glued headings
	// are sought (splitGluedHeadings), so a `.#` in a label is not a split.
	mdLinkSpanRE = regexp.MustCompile(`\[[^\]\n]+\]\([^\s)]+\)`)
	// slackGluedHeadingRE is a heading run onto the end of a sentence with
	// no line break ("…its health status.# Cluster Report"), as a model's
	// answer can arrive: a sentence's closing . or !, one to six #, a space,
	// and a letter or digit. ":" and "?" are left out because a shell prompt
	// ("root@node:# cmd") and a URL fragment ("faq?# x") carry them.
	slackGluedHeadingRE = regexp.MustCompile(`([.!])(#{1,6} )([\p{L}\p{N}])`)
)

const (
	// slackBullet replaces a list item's marker on Slack, which draws no
	// list from a marker; gchatBullet is the one marker Google Chat draws a
	// bulleted list from (its other, "* ", is also its bold mark).
	slackBullet = "• "
	gchatBullet = "- "
	// mdBoldMark wraps a heading's text as markdown bold, which toMrkdwn's
	// bold pass then turns into Slack's, and is the bold mark a table cell
	// sheds outside its code spans.
	mdBoldMark = "**"
	// mdEmphasisStar is the single star a heading must not start or end on
	// to be wrapped as bold.
	mdEmphasisStar = "*"
	// mdCodeTick is the backtick that delimits a code span, which a table
	// cell sheds (its content stays) since the whole table is a code block.
	mdCodeTick = "`"
	// slackGluedHeadingSplit puts a glued heading on its own paragraph.
	slackGluedHeadingSplit = "$1\n\n$2$3"
	// slackLineCR is the carriage return a CRLF answer ends each line with,
	// dropped so the line patterns' $ anchors see the end of the line.
	slackLineCR = "\r"
	// slackTableColSep separates a rendered table's columns, slackTablePad
	// pads a cell to its column's width, and slackTableRuleChar draws the
	// line under its header, with slackTableRuleSep where columns meet.
	slackTableColSep   = " | "
	slackTablePad      = " "
	slackTableRuleChar = "-"
	slackTableRuleSep  = "-+-"
	// slackTablePipe is the cell separator in the markdown being read, and
	// slackEscapedPipe the escaped one a cell may carry, held in
	// slackPipePlaceholder while the row is split.
	slackTablePipe       = "|"
	slackEscapedPipe     = `\|`
	slackPipePlaceholder = "\x00"
	// slackCellLinkForm sets a link's URL after its label in a monospace table
	// cell (slackLinkRE's groups): inside a code block neither Slack nor Google
	// Chat renders a link, so the destination is shown rather than lost (on
	// Slack, tables with live body links switch to a bullet list instead, so
	// this applies to header links, refused links, and Google Chat).
	// chatNativeCellLinkForm does the same for a link written in the surfaces'
	// own <url|text> form (chatNativeLinkRE's groups, URL first).
	slackCellLinkForm      = "$1 ($2)"
	chatNativeCellLinkForm = "$2 ($1)"
	// slackTableWidthMax is the widest monospace table Slack draws as a code
	// block before switching to a bullet list: past this width the header
	// rule wraps in Slack's thread pane and breaks column alignment.
	slackTableWidthMax = 60
	// slackTableItemSep separates a bullet-rendered table row's fields, and
	// slackTableLabelSep separates a column header from its cell on tables of
	// slackTableLabeledMinCols or more columns.
	slackTableItemSep        = " · "
	slackTableLabelSep       = ": "
	slackTableLabeledMinCols = 3
	// tableModeOff leaves pipe tables as written; tableModeMonospace renders
	// every pipe table as an aligned monospace block (Google Chat);
	// tableModeSlack uses monospace for compact plain tables and a bullet
	// list for tables past slackTableWidthMax or holding a live link.
	tableModeOff = iota
	tableModeMonospace
	tableModeSlack
)

// rewriteSlackBlocks applies the line-level rewrites above to text, leaving
// fenced code blocks as written.
func rewriteSlackBlocks(text string) string {
	return rewriteLineFormsMode(text, slackBullet, tableModeSlack)
}

// rewriteLineForms is the pass itself for Google Chat: bullet is what a list
// item's marker becomes, and tables is whether a pipe table becomes a fenced
// monospace block (the Google Chat adapter turns it off for a chunk whose
// padded table would run past Chat's message cap, toGchatText).
func rewriteLineForms(text, bullet string, tables bool) string {
	mode := tableModeOff
	if tables {
		mode = tableModeMonospace
	}
	return rewriteLineFormsMode(text, bullet, mode)
}

func rewriteLineFormsMode(text, bullet string, mode int) string {
	lines := strings.Split(text, "\n")
	for i, line := range lines {
		lines[i] = strings.TrimSuffix(line, slackLineCR)
	}
	lines = strings.Split(rewriteOutsideCode(strings.Join(lines, "\n"), splitGluedHeadings), "\n")
	code := fencedLines(lines)
	out := make([]string, 0, len(lines))
	// paragraph is whether the last line out is a prose line as written,
	// which a setext underline turns into a heading.
	paragraph := false
	for i := 0; i < len(lines); i++ {
		line := lines[i]
		wasParagraph := paragraph
		paragraph = false
		if code[i] {
			out = append(out, line)
			continue
		}
		if wasParagraph && slackSetextRE.MatchString(line) {
			out[len(out)-1] = slackBoldLine(out[len(out)-1])
			continue
		}
		if end := tableEnd(lines, code, i); mode != tableModeOff && end > i {
			if mode == tableModeSlack {
				t := parseSlackTable(lines[i], lines[i+2:end])
				if t.needsList {
					for _, item := range t.listItems() {
						out = append(out, bullet+formatSlackTableItemMrkdwn(item))
					}
				} else {
					out = append(out, renderTableCells(t.plainRows)...)
				}
			} else {
				out = append(out, renderSlackTable(lines[i], lines[i+2:end])...)
			}
			i = end - 1
			continue
		}
		if slackRuleRE.MatchString(line) {
			continue
		}
		if m := slackHeadingRE.FindStringSubmatch(line); m != nil {
			if heading := strings.TrimSpace(m[1]); heading != "" {
				out = append(out, slackBoldLine(heading))
			}
			continue
		}
		if m := slackBulletRE.FindStringSubmatch(line); m != nil {
			out = append(out, m[1]+bullet+m[2])
			continue
		}
		out = append(out, line)
		paragraph = strings.TrimSpace(line) != "" && !slackNotParagraphRE.MatchString(line)
	}
	return strings.Join(out, "\n")
}

// splitGluedHeadings puts a heading run onto the end of a sentence
// (slackGluedHeadingRE) on a paragraph of its own, in prose: a `.#` inside a
// link's label, markdown or <url|text>, is the label's, so the links are
// masked (maskRanges) while the glued headings are sought and the split is
// applied to the text as written.
func splitGluedHeadings(s string) string {
	var protected [][]int
	for _, m := range chatNativeLinkRE.FindAllStringIndex(s, -1) {
		protected = append(protected, m)
	}
	for _, m := range mdLinkSpanRE.FindAllStringIndex(s, -1) {
		protected = append(protected, m)
	}
	var b strings.Builder
	end := 0
	for _, m := range slackGluedHeadingRE.FindAllStringSubmatchIndex(maskRanges(s, protected), -1) {
		b.WriteString(s[end:m[0]])
		b.WriteString(slackGluedHeadingRE.ReplaceAllString(s[m[0]:m[1]], slackGluedHeadingSplit))
		end = m[1]
	}
	b.WriteString(s[end:])
	return b.String()
}

// slackBoldLine renders a heading's text as one bold line: the bold pairs
// inside it are shed first, and a text that still holds a `**` of its own
// (`**/*.yaml`, `**kwargs`) or starts or ends on a star (`kube-*`, `*.yaml`,
// edge emphasis) is left plain, since wrapping it would run the added marks
// into its own.
func slackBoldLine(text string) string {
	text = strings.TrimSpace(shedBoldPairs(text))
	if strings.Contains(mdCodeSpanRE.ReplaceAllString(text, ""), mdBoldMark) ||
		strings.HasPrefix(text, mdEmphasisStar) || strings.HasSuffix(text, mdEmphasisStar) {
		return text
	}
	return mdBoldMark + text + mdBoldMark
}

// fencedLines reports, per line, whether any part of it sits in a fenced
// block: an mdCodeSpanRE match that spans a line break, or a ~~~ fence. A
// single-line code span does not count, so "- run `ls`" is still a bullet.
// An indented code block is not detected: telling it from an indented list
// item needs the list context this pass does not track.
func fencedLines(lines []string) []bool {
	text := strings.Join(lines, "\n")
	var fences [][]int
	for _, r := range mdCodeSpanRE.FindAllStringIndex(text, -1) {
		if strings.Contains(text[r[0]:r[1]], "\n") {
			fences = append(fences, r)
		}
	}
	code := make([]bool, len(lines))
	tilde := false
	start := 0
	for i, line := range lines {
		end := start + len(line)
		if slackTildeFenceRE.MatchString(line) {
			tilde = !tilde
			code[i] = true
		} else if tilde {
			code[i] = true
		}
		for _, r := range fences {
			if r[0] <= end && r[1] > start {
				code[i] = true
				break
			}
		}
		start = end + 1
	}
	return code
}

// tableEnd returns the index one past the last row of a table whose header
// is lines[i], or i when lines[i] does not start one: the header carries a
// pipe, the next line is a delimiter row with a pipe and as many cells as
// the header, and the body runs to the first line without a pipe, blank or
// fenced.
func tableEnd(lines []string, code []bool, i int) int {
	if i+1 >= len(lines) || code[i+1] || !strings.Contains(lines[i], slackTablePipe) || slackHeadingRE.MatchString(lines[i]) ||
		!strings.Contains(lines[i+1], slackTablePipe) || !slackTableSepRE.MatchString(lines[i+1]) ||
		len(tableCells(lines[i])) != len(tableCells(lines[i+1])) {
		return i
	}
	end := i + 2
	for end < len(lines) && !code[end] && strings.Contains(lines[end], slackTablePipe) &&
		strings.TrimSpace(lines[end]) != "" {
		end++
	}
	return end
}

// slackTableField is one cell after the lead (or the sole cell on a
// single-column or header-only row) in a bullet-rendered Slack table.
type slackTableField struct {
	// label is the plain header name (for literal rich_text elements), and
	// mdLabel is the header with bold pairs shed and inline code spans kept
	// (for mrkdwn bullets, so header code spans are not re-parsed as markdown).
	label   string
	mdLabel string
	value   string
}

// slackTableItem is one row of a bullet-rendered Slack table, structured so
// slackRichDocument builds rich_text elements directly without round-tripping
// through markdown bold markers and rewriteLineFormsMode formats a mrkdwn
// bullet line from the same parsed rows.
type slackTableItem struct {
	lead   string
	fields []slackTableField
}

// parsedSlackTable holds one pipe table parsed once so Slack callers can pick
// monospace vs. bullet-list rendering and emit either without re-parsing rows.
type parsedSlackTable struct {
	rawHeader []string
	rawBody   [][]string
	plainRows [][]string
	needsList bool
}

// parseSlackTable splits a markdown table's header and body once and decides
// whether Slack should render it as a bullet list: when any body cell (or any
// header cell on a header-only table) holds a live link outside code spans, or
// when its padded monospace width exceeds slackTableWidthMax.
func parseSlackTable(header string, body []string) parsedSlackTable {
	rawHeader := tableCells(header)
	rawBody := make([][]string, len(body))
	plainRows := make([][]string, 0, 1+len(body))
	plainRows = append(plainRows, cellTextsFromRaw(rawHeader))
	hasLink := false
	for i, line := range body {
		cells := tableCells(line)
		rawBody[i] = cells
		plainRows = append(plainRows, cellTextsFromRaw(cells))
		if !hasLink {
			for _, cell := range cells {
				if cellHasLink(cell) {
					hasLink = true
					break
				}
			}
		}
	}
	if len(rawBody) == 0 {
		for _, cell := range rawHeader {
			if cellHasLink(cell) {
				hasLink = true
				break
			}
		}
	}
	return parsedSlackTable{
		rawHeader: rawHeader,
		rawBody:   rawBody,
		plainRows: plainRows,
		needsList: hasLink || tableWidth(plainRows) > slackTableWidthMax,
	}
}

// cellHasLink reports whether a raw table cell holds a live markdown or
// <url|text> link outside code spans, under the code-span, URL-safety, and
// label-host rules keepChatLinks, rewriteLinks, and slackRichSpan enforce.
func cellHasLink(cell string) bool {
	code := mdCodeSpanRE.FindAllStringIndex(cell, -1)
	for _, m := range chatLinksOutsideCode(cell, code) {
		dest, label := cell[m[2]:m[3]], cell[m[4]:m[5]]
		if chatmsg.SafeURL(dest) == nil && !chattext.LinkLabelMisnamesHost(label, dest) {
			return true
		}
	}
	for _, m := range slackLinkRE.FindAllStringSubmatchIndex(cell, -1) {
		dest := cell[m[4]:m[5]]
		if chatmsg.SafeURL(dest) == nil && !linkRefused(cell, m, code, nil) {
			return true
		}
	}
	return false
}

// listItems builds one structured item per non-empty body row. A 1-column
// table keeps each cell as written; a 2-column table sets column 0 as lead and
// joins column 1 with slackTableItemSep; tables whose header has at least
// slackTableLabeledMinCols columns also attach each column's header name to
// cells after the lead. Header-only tables (or tables whose body rows are all
// empty) emit the non-empty header cells joined with slackTableItemSep.
func (t parsedSlackTable) listItems() []slackTableItem {
	plainHeader := t.plainRows[0]
	labelCols := len(plainHeader) >= slackTableLabeledMinCols
	mdHeader := make([]string, len(t.rawHeader))
	for i, h := range t.rawHeader {
		mdHeader[i] = strings.TrimSpace(shedBoldPairs(h))
	}
	var items []slackTableItem
	for _, cells := range t.rawBody {
		cols := max(len(plainHeader), len(cells))
		if cols == 1 {
			if len(cells) > 0 && cells[0] != "" {
				items = append(items, slackTableItem{fields: []slackTableField{{value: cells[0]}}})
			}
			continue
		}
		var item slackTableItem
		if len(cells) > 0 && cells[0] != "" {
			item.lead = cells[0]
		}
		for c := 1; c < len(cells); c++ {
			if cells[c] == "" {
				continue
			}
			field := slackTableField{value: cells[c]}
			if labelCols && c < len(plainHeader) && strings.TrimSpace(plainHeader[c]) != "" {
				field.label = strings.TrimSpace(plainHeader[c])
				field.mdLabel = mdHeader[c]
			}
			item.fields = append(item.fields, field)
		}
		if item.lead != "" || len(item.fields) > 0 {
			items = append(items, item)
		}
	}
	if len(items) == 0 {
		var fields []slackTableField
		for _, h := range t.rawHeader {
			if h != "" {
				fields = append(fields, slackTableField{value: h})
			}
		}
		if len(fields) > 0 {
			items = append(items, slackTableItem{fields: fields})
		}
	}
	return items
}

// formatSlackTableItemMrkdwn renders one slackTableItem as a markdown line
// (without a leading bullet marker) for the toMrkdwn path.
func formatSlackTableItemMrkdwn(item slackTableItem) string {
	var parts []string
	if item.lead != "" {
		parts = append(parts, slackTableLead(item.lead))
	}
	for _, f := range item.fields {
		if f.mdLabel != "" {
			parts = append(parts, f.mdLabel+slackTableLabelSep+f.value)
		} else {
			parts = append(parts, f.value)
		}
	}
	return strings.Join(parts, slackTableItemSep)
}

// slackTableLead bolds a bullet-rendered table row's lead cell while keeping
// a cell that sheds to nothing or that rewriteBoldPairs would leave unwrapped
// (such as a single * one character before the end, like "cluster-a (*)") as
// plain text so raw ** marks never leak on toMrkdwn.
func slackTableLead(cell string) string {
	plain := strings.TrimSpace(shedBoldPairs(cell))
	if plain == "" {
		return cell
	}
	wrapped := slackBoldLine(cell)
	if !strings.HasPrefix(wrapped, mdBoldMark) || !strings.HasSuffix(wrapped, mdBoldMark) {
		return wrapped
	}
	code := mdCodeSpanRE.FindAllStringIndex(wrapped, -1)
	if rewriteBoldPairs(wrapped, code, chatLinksOutsideCode(wrapped, code), slackLinkRE) == wrapped {
		return plain
	}
	return wrapped
}

// tableColumnWidths returns the widest rune count per column across rows.
func tableColumnWidths(rows [][]string) []int {
	cols := 0
	for _, r := range rows {
		cols = max(cols, len(r))
	}
	widths := make([]int, cols)
	for _, r := range rows {
		for c, cell := range r {
			widths[c] = max(widths[c], utf8.RuneCountInString(cell))
		}
	}
	return widths
}

// tableWidth returns the rendered monospace width in runes of rows (matching
// renderTableCells's header rule).
func tableWidth(rows [][]string) int {
	widths := tableColumnWidths(rows)
	if len(widths) == 0 {
		return 0
	}
	total := (len(widths) - 1) * utf8.RuneCountInString(slackTableColSep)
	for _, w := range widths {
		total += max(w, 1)
	}
	return total
}

// renderSlackTable renders a markdown table (its header line and body rows;
// the delimiter row is dropped) as a fenced monospace block with its columns
// padded to line up.
func renderSlackTable(header string, body []string) []string {
	rows := [][]string{cellTexts(header)}
	for _, line := range body {
		rows = append(rows, cellTexts(line))
	}
	return renderTableCells(rows)
}

// renderTableCells renders rows of cells, the first row the header, as a
// fenced monospace block with its columns padded to line up: the padder
// renderSlackTable runs after it has read a markdown table's cells, and the
// Google Chat renderer runs on a chat message's table as it is, whose cells
// are plain and read by nothing.
func renderTableCells(rows [][]string) []string {
	widths := tableColumnWidths(rows)
	cols := len(widths)
	render := func(r []string) string {
		cells := make([]string, cols)
		for c := range cells {
			cell := ""
			if c < len(r) {
				cell = r[c]
			}
			cells[c] = cell + strings.Repeat(slackTablePad, widths[c]-utf8.RuneCountInString(cell))
		}
		return strings.TrimRight(strings.Join(cells, slackTableColSep), slackTablePad)
	}
	rules := make([]string, cols)
	for c, w := range widths {
		rules[c] = strings.Repeat(slackTableRuleChar, max(w, 1))
	}
	out := []string{mdFence, render(rows[0]), strings.Join(rules, slackTableRuleSep)}
	for _, r := range rows[1:] {
		out = append(out, render(r))
	}
	return append(out, mdFence)
}

// tableCells splits one table row into its trimmed cells as written,
// dropping the outer pipes. An escaped pipe (\|) stays in its cell, and so
// does the pipe inside a <url|text> link (chatNativeLinkRE), which is the
// link's own separator and not the row's.
func tableCells(line string) []string {
	line = strings.TrimSpace(line)
	line = strings.TrimPrefix(line, slackTablePipe)
	line = strings.TrimSuffix(line, slackTablePipe)
	line = chatNativeLinkRE.ReplaceAllStringFunc(line, func(link string) string {
		return strings.ReplaceAll(link, slackTablePipe, slackPipePlaceholder)
	})
	line = strings.ReplaceAll(line, slackEscapedPipe, slackPipePlaceholder)
	parts := strings.Split(line, slackTablePipe)
	cells := make([]string, len(parts))
	for i, p := range parts {
		cells[i] = strings.TrimSpace(strings.ReplaceAll(p, slackPipePlaceholder, slackTablePipe))
	}
	return cells
}

// cellTexts is tableCells with each cell read as it displays in a code
// block: a code span keeps its content and loses its backticks, a link
// becomes its label and URL, and bold marks outside code spans go.
func cellTexts(line string) []string {
	return cellTextsFromRaw(tableCells(line))
}

func cellTextsFromRaw(raw []string) []string {
	cells := make([]string, len(raw))
	for i, cell := range raw {
		var b strings.Builder
		end := 0
		for _, r := range mdCodeSpanRE.FindAllStringIndex(cell, -1) {
			b.WriteString(cellProse(cell[end:r[0]]))
			b.WriteString(strings.Trim(cell[r[0]:r[1]], mdCodeTick))
			end = r[1]
		}
		b.WriteString(cellProse(cell[end:]))
		cells[i] = b.String()
	}
	return cells
}

// cellProse renders the prose between a cell's code spans: links, markdown
// or <url|text>, as "label (url)", bold marks dropped.
func cellProse(s string) string {
	s = chatNativeLinkRE.ReplaceAllString(s, chatNativeCellLinkForm)
	return shedBoldPairs(slackLinkRE.ReplaceAllString(s, slackCellLinkForm))
}

// shedBoldPairs removes the marks of every closed bold pair (mdBoldRE) outside
// code spans and link destinations, keeping the text between them: a heading
// or table lead is about to be bolded whole, and a monospace table cell is
// about to sit in a code block. A `**` that is not half of a pair, as in
// `**kwargs` or `**/*.yaml`, or inside a link's URL, stays untouched.
func shedBoldPairs(s string) string {
	code := mdCodeSpanRE.FindAllStringIndex(s, -1)
	protected := append([][]int(nil), code...)
	for _, m := range chatLinksOutsideCode(s, code) {
		protected = append(protected, []int{m[2], m[3]})
	}
	for _, m := range slackLinkRE.FindAllStringSubmatchIndex(s, -1) {
		if !insideAny(m[0], code) && !insideAny(m[1]-1, code) {
			protected = append(protected, []int{m[4], m[5]})
		}
	}
	var b strings.Builder
	end := 0
	for _, m := range mdBoldRE.FindAllStringSubmatchIndex(maskRanges(s, protected), -1) {
		b.WriteString(s[end:m[0]])
		b.WriteString(s[m[4]:m[5]])
		end = m[1]
	}
	b.WriteString(s[end:])
	return b.String()
}

package answerscrub

import "strings"

// A record is a JSON line, so a line break inside one of its string fields
// is the two bytes of a backslash escape, and the rules that read a value
// to the end of its line would read on across it. Each public step of the
// chain (ScrubInline, Scrub, ScrubKeySeparatorForms, ScrubMarkerBracketRuns)
// therefore splits its text at each line or control escape that stands
// inside a JSON string literal (lineEscapeLen), runs its own
// core on each piece, and joins the pieces again with the escapes as they
// were. An escaped quote or backslash is no split point: nested JSON
// written inside a string keeps its escaped keys next to their escaped
// values. A text with no such escape takes the core on the whole text.

// jsonStringLit is one string literal stringLiterals found: the index of
// its opening quote, the index of its closing quote (or where it was cut
// off: a raw line break or the end of the text), and the line and control
// escapes inside it, each as [start, end).
type jsonStringLit struct {
	open, close int
	escapes     [][2]int
}

// stringLiterals scans s from left to right for string literals: outside
// one an unescaped quote opens one; inside one a backslash and the byte
// after it (six bytes for a \uXXXX escape) are an escape, and an unescaped
// quote closes it. A raw line break also ends one, as a JSON string holds
// none. It returns the literals in order, and whether any holds a line or
// control escape. Text that is not JSON can read as holding literals; the
// split at their escapes only keeps a rule from reading across them.
func stringLiterals(s string) (lits []jsonStringLit, split bool) {
	if strings.IndexByte(s, '\\') < 0 {
		return nil, false
	}
	in := false
	var cur jsonStringLit
	for i := 0; i < len(s); {
		c := s[i]
		if !in {
			if c == '"' {
				in, cur = true, jsonStringLit{open: i}
			}
			i++
			continue
		}
		switch c {
		case '"', '\n':
			cur.close = i
			lits = append(lits, cur)
			in = false
			i++
		case '\\':
			if n := lineEscapeLen(s, i); n > 0 {
				cur.escapes = append(cur.escapes, [2]int{i, i + n})
				split = true
				i += n
			} else {
				i = min(i+2, len(s))
			}
		default:
			i++
		}
	}
	if in {
		cur.close = len(s)
		lits = append(lits, cur)
	}
	return lits, split
}

// lineEscapeLen is the length of the line or control escape at s[i], a
// backslash: two bytes for \n \r \t \f, six for a \u escape of a control
// character (U+0000 to U+001F) or of a line or paragraph separator (U+2028,
// U+2029), and 0 for any other escape. An escaped quote or backslash, an
// escaped slash and a \u escape of a printable character stand inside a
// value as part of it (JSON encoders write "&" as \u0026), and \b is also
// how code writes a regular expression's word boundary.
func lineEscapeLen(s string, i int) int {
	if i+1 >= len(s) {
		return 0
	}
	switch s[i+1] {
	case 'r':
		if strings.HasPrefix(s[i+2:], `\n`) {
			return 4 // one line break
		}
		return 2
	case 'n', 't', 'f':
		return 2
	case 'u':
		if i+6 <= len(s) {
			if h := strings.ToLower(s[i+2 : i+6]); h[:2] == "00" && (h[2] == '0' || h[2] == '1') && isHexByte(h[3]) || h == "2028" || h == "2029" {
				return 6
			}
		}
	}
	return 0
}

func isHexByte(c byte) bool {
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'f'
}

// stringLinePieces cuts s at the escapes of lits: the pieces between them,
// and the escapes, so that pieces[0] + escapes[0] + pieces[1] + ... is s.
func stringLinePieces(s string, lits []jsonStringLit) (pieces, escapes []string) {
	last := 0
	for _, l := range lits {
		for _, e := range l.escapes {
			pieces = append(pieces, s[last:e[0]])
			escapes = append(escapes, s[e[0]:e[1]])
			last = e[1]
		}
	}
	return append(pieces, s[last:]), escapes
}

// scrubStringLines runs core on each piece of s between the line and
// control escapes of its string literals, and joins the results with the
// escapes as they were; then masks each word of that result that core over
// the whole of s does not show (floorWords), so a split never shows a value
// the whole text's scrub hides. A text with no such escape is core(s).
//
// Within one literal's lines (the text between its escapes; the first line
// starts after the opening quote, the last ends before the closing one):
//
//   - a literal under a JSON key that names a credential outright
//     (keyClearlyNamesSecret) is masked whole, from its opening quote to its
//     closing quote;
//   - a line that starts with "-----BEGIN " is masked with every line after
//     it through one that starts with "-----END ";
//   - a line of base64 bytes only, at least stringLineBase64Min of them,
//     straight after a masked line (by the rules above, or by core) is
//     masked too.
//
// Only a line's text inside the literal is masked: the quotes, and what
// stands outside the literal, stay as they were.
//
// whole, when not nil, gives the floor's result over the whole text in
// place of core: the first step of the chain floors its pieces with the
// whole chain over the text (wholeChain), as a value one step hides can be
// one a later step would have hidden.
//
// It runs again over its own result, as that result can read other than s
// did (a value whose end a mask moved), until nothing changes, at most
// stringLineRounds times: a second scrub then changes nothing.
func scrubStringLines(s string, core, whole func(string) string) string {
	if !hasStringLineEscape(s) {
		return readWhole(core(s), func(out string) string { return scrubStringLines(out, core, whole) })
	}
	out := scrubStringLinesOnce(s, core, whole)
	for range stringLineRounds {
		if out == s {
			break
		}
		s, out = out, scrubStringLinesOnce(out, core, whole)
	}
	return out
}

// stringLineRounds bounds scrubStringLines' rounds.
const stringLineRounds = 4

// scrubStringLinesOnce is one round of scrubStringLines.
func scrubStringLinesOnce(s string, core, whole func(string) string) string {
	lits, split := stringLiterals(s)
	if !split {
		return core(s)
	}
	if whole == nil {
		whole = core
	}
	floor := whole(s)
	if m := maskStringLineBlocks(s, lits); m != s {
		s = m
		if lits, split = stringLiterals(s); !split {
			return floorWords(core(s), floor)
		}
	}
	return floorWords(scrubStringLinePieces(s, lits, core), floor)
}

// scrubStringLinePieces runs core on each piece of s between the escapes of
// lits, and joins the pieces again with the escapes as they were. A base64
// line straight after a line that came out masked is masked before core
// reads it (scrubStringLines).
func scrubStringLinePieces(s string, lits []jsonStringLit, core func(string) string) string {
	// Each escape, in order, with the literal it stands in and the line of
	// that literal it ends.
	type escRef struct{ lit, line int }
	var refs []escRef
	for li, l := range lits {
		for j := range l.escapes {
			refs = append(refs, escRef{li, j})
		}
	}
	pieces, escapes := stringLinePieces(s, lits)
	starts := make([]int, len(pieces))
	for i, at := 1, 0; i < len(pieces); i++ {
		at += len(pieces[i-1]) + len(escapes[i-1])
		starts[i] = at
	}
	var b strings.Builder
	prevOut := ""
	for i, p := range pieces {
		if i > 0 {
			// The line this piece opens follows the line the escape in front
			// of it ends: a base64 line after a masked one is masked.
			r := refs[i-1]
			l := lits[r.lit]
			lo, hi := l.escapes[r.line][1], l.close
			if r.line+1 < len(l.escapes) {
				hi = l.escapes[r.line+1][0]
			}
			prevLine := prevOut
			if r.line == 0 {
				prevLine = literalTail(prevOut)
			}
			if strings.Contains(prevLine, Redacted) && base64Line(s[lo:hi]) {
				p = p[:lo-starts[i]] + Redacted + p[hi-starts[i]:]
			}
		}
		prevOut = coreFramed(core, p, i > 0, i < len(escapes))
		b.WriteString(prevOut)
		if i < len(escapes) {
			b.WriteString(escapes[i])
		}
	}
	return b.String()
}

// stringLineBase64Min is the fewest bytes a base64 line after a masked line
// holds for scrubStringLines to mask it.
const stringLineBase64Min = 16

// base64Line says whether line, blanks at its edges aside, is at least
// stringLineBase64Min bytes of the base64 alphabet and nothing else.
func base64Line(line string) bool {
	line = strings.Trim(line, " \t")
	if len(line) < stringLineBase64Min {
		return false
	}
	for i := 0; i < len(line); i++ {
		c := line[i]
		if !(c|0x20 >= 'a' && c|0x20 <= 'z' || c >= '0' && c <= '9' || c == '+' || c == '/' || c == '=') {
			return false
		}
	}
	return true
}

// literalTail is the text of out after its last unescaped quote: of a
// piece whose last line opens a literal, the part that line became.
func literalTail(out string) string {
	for i := len(out) - 1; i >= 0; i-- {
		if out[i] != '"' {
			continue
		}
		// A quote is escaped only behind an odd run of backslashes.
		k := i
		for k > 0 && out[k-1] == '\\' {
			k--
		}
		if (i-k)%2 == 0 {
			return out[i+1:]
		}
	}
	return out
}

// maskStringLineBlocks masks, in each literal of lits with a line or
// control escape, the whole literal when the key in front of it names a
// credential outright, and each block of lines from a "-----BEGIN " line
// through the next "-----END " line (scrubStringLines).
func maskStringLineBlocks(s string, lits []jsonStringLit) string {
	var spans [][2]int
	for li, l := range lits {
		if len(l.escapes) == 0 {
			continue
		}
		if li > 0 && stringLineKeyNamesSecret(s, lits[li-1], l) {
			spans = append(spans, [2]int{l.open + 1, l.close})
			continue
		}
		lines := make([][2]int, 0, len(l.escapes)+1)
		lo := l.open + 1
		for _, e := range l.escapes {
			lines = append(lines, [2]int{lo, e[0]})
			lo = e[1]
		}
		lines = append(lines, [2]int{lo, l.close})
		for j := 0; j < len(lines); j++ {
			if !strings.HasPrefix(strings.TrimLeft(s[lines[j][0]:lines[j][1]], " \t"), "-----BEGIN ") {
				continue
			}
			k := j
			for k < len(lines)-1 && !strings.HasPrefix(strings.TrimLeft(s[lines[k][0]:lines[k][1]], " \t"), "-----END ") {
				k++
			}
			spans = append(spans, [2]int{lines[j][0], lines[k][1]})
			j = k
		}
	}
	if len(spans) == 0 {
		return s
	}
	return redactSpans(s, spans)
}

// hasStringLineEscape says whether s holds a line or control escape inside
// a string literal (stringLiterals).
func hasStringLineEscape(s string) bool {
	_, split := stringLiterals(s)
	return split
}

// lastStepTextsOfPieces is the union of what s, each of its pieces between
// string line escapes, and s with those escapes read as line breaks yield
// for a scrub's last step, read by read:
// a split never leaves the last step with less to redact than the whole
// text gives it.
func lastStepTextsOfPieces(s string, read func(string) lastStepTexts) lastStepTexts {
	t := read(s)
	lits, split := stringLiterals(s)
	if !split {
		return t
	}
	pieces, _ := stringLinePieces(s, lits)
	for _, p := range append(pieces, strings.Join(pieces, "\n")) {
		pt := read(p)
		t.parts = append(t.parts, pt.parts...)
		t.creds = append(t.creds, pt.creds...)
		t.gluedAuth = t.gluedAuth || pt.gluedAuth
	}
	return t
}

// stringLineKeyNamesSecret says whether key is the JSON key of the literal
// l: a closed literal followed by blanks, a colon and blanks up to l's
// opening quote, whose text names a credential outright
// (keyClearlyNamesSecret).
func stringLineKeyNamesSecret(s string, key, l jsonStringLit) bool {
	if key.close >= len(s) || s[key.close] != '"' || len(key.escapes) > 0 {
		return false
	}
	if strings.Trim(s[key.close+1:l.open], " \t") != ":" {
		return false
	}
	return keyClearlyNamesSecret(s[key.open+1 : key.close])
}

// coreFramed runs core on p, a piece that starts (lead) or ends (trail)
// inside a string literal, with a quote at each such edge, so core reads the
// piece's text there as a literal of its own line, closed where the line
// ends; a quote core leaves at an edge it was added to is taken off again.
// Where core leaves other bare quotes than p held, it took an escaped
// quote's backslash, which is put back after the marker
// (restoreEscapedQuotes), or a quote; failing the repair, the text core
// changed is masked with p's quotes and escaped quotes kept
// (maskKeepingQuotes).
func coreFramed(core func(string) string, p string, lead, trail bool) string {
	if lead {
		p = `"` + p
	}
	if trail {
		p += `"`
	}
	out := keepQuotes(p, core(p))
	if lead && strings.HasPrefix(out, `"`) {
		out = out[1:]
	}
	if trail && strings.HasSuffix(out, `"`) {
		out = out[:len(out)-1]
	}
	return out
}

// readWhole is out, a scrub's result over a text read whole (no escape of it
// stands inside a literal). Where a mask left a quote bare and out's quotes
// pair differently, so that an escape of out stands inside a literal, out is
// scrubbed again by again, which reads it split as the next read would: the
// text a mask brought inside a literal is read as the lines of a string now,
// not on the next pass.
func readWhole(out string, again func(string) string) string {
	if hasStringLineEscape(out) {
		return again(out)
	}
	return out
}

// keepQuotes is out, core's result over p, with p's bare quotes kept. A mask
// that took the backslash of an escaped quote and left the quote bare, or took
// a quote that closes a literal, would pair the text's quotes differently. A
// backslash taken goes back after the marker (restoreEscapedQuotes); where the
// quotes are still not as they were, the text core changed is masked with its
// quotes kept (maskKeepingQuotes).
func keepQuotes(p, out string) string {
	want := bareQuotes(p)
	if bareQuotes(out) == want {
		return out
	}
	if r := restoreEscapedQuotes(p, out, want); bareQuotes(r) == want {
		return r
	}
	return maskKeepingQuotes(p, out)
}

// maskKeepingQuotes masks the text of p that out, core's result over p,
// changed: from where the two first differ to where they last do. Each run
// of that text inside a literal, between quotes and escaped quotes or
// backslashes, becomes a marker; those quotes and escapes, and the text
// outside literals, stay as p had them, so out's masks inside literals stay
// and p's JSON structure is as it was.
func maskKeepingQuotes(p, out string) string {
	lo := 0
	for lo < len(p) && lo < len(out) && p[lo] == out[lo] {
		lo++
	}
	hi := 0
	for hi < len(p)-lo && hi < len(out)-lo && p[len(p)-1-hi] == out[len(out)-1-hi] {
		hi++
	}
	hi = len(p) - hi
	// Neither edge cuts an escape apart.
	for lo > 0 && oddBackslashesBefore(p, lo) {
		lo--
	}
	if hi > lo && hi < len(p) && oddBackslashesBefore(p, hi) {
		hi++
	}
	// Whether p[lo] stands inside a literal.
	in := false
	for i := 0; i < lo; i++ {
		switch p[i] {
		case '\\':
			i++
		case '"':
			in = !in
		}
	}
	var b strings.Builder
	b.WriteString(p[:lo])
	run := false
	for i := lo; i < hi; {
		keep, n := !in, 1
		switch {
		case p[i] == '"':
			keep, in = true, !in
		case p[i] == '\\' && i+1 < len(p):
			keep, n = p[i+1] == '"' || p[i+1] == '\\', 2
		}
		if keep {
			b.WriteString(p[i : i+n])
			run = false
		} else if !run {
			b.WriteString(Redacted)
			run = true
		}
		i += n
	}
	b.WriteString(p[hi:])
	return b.String()
}

// oddBackslashesBefore says whether an odd run of backslashes ends at
// s[at-1], so s[at] is the escaped byte of an escape.
func oddBackslashesBefore(s string, at int) bool {
	n := 0
	for at-1-n >= 0 && s[at-1-n] == '\\' {
		n++
	}
	return n%2 == 1
}

// restoreEscapedQuotes puts a backslash in front of each bare quote that
// stands straight after a marker in out where in, the text out was scrubbed
// from, has the text after it only behind an escaped quote: first to last,
// while out holds more than want bare quotes. It tries at most
// restoreQuoteBudget markers, each a scan of in, so a piece costs a bounded
// number of passes over it; a piece that needs more is left unrepaired, and
// coreFramed masks it with its quotes kept, which masks no less.
func restoreEscapedQuotes(in, out string, want int) string {
	excess := bareQuotes(out) - want
	if excess <= 0 {
		return out
	}
	var b strings.Builder
	b.Grow(len(out) + excess)
	copied, from := 0, 0
	for tries := 0; excess > 0; tries++ {
		if tries == restoreQuoteBudget {
			return out
		}
		i := strings.Index(out[from:], Redacted+`"`)
		if i < 0 {
			break
		}
		at := from + i + len(Redacted)
		from = at + 1
		rest := out[from:]
		if j := strings.Index(rest, Redacted); j >= 0 {
			rest = rest[:j]
		}
		if escaped, bare := quoteBefore(in, rest); escaped && !bare {
			b.WriteString(out[copied:at])
			b.WriteByte('\\')
			copied = at
			excess--
		}
	}
	b.WriteString(out[copied:])
	return b.String()
}

// restoreQuoteBudget is how many markers restoreEscapedQuotes looks at in a
// piece before it leaves the piece to maskKeepingQuotes.
const restoreQuoteBudget = 16

// quoteBefore says whether rest stands in s behind an escaped quote, and
// whether it stands behind a bare one.
func quoteBefore(s, rest string) (escaped, bare bool) {
	q := `"` + rest
	for from := 0; ; {
		i := strings.Index(s[from:], q)
		if i < 0 {
			return escaped, bare
		}
		at := from + i
		if oddBackslashesBefore(s, at) {
			escaped = true
		} else {
			bare = true
		}
		from = at + 1
	}
}

// bareQuotes counts the quotes in s that no backslash escapes.
func bareQuotes(s string) int {
	n := 0
	for i := 0; i < len(s); i++ {
		switch s[i] {
		case '\\':
			i++
		case '"':
			n++
		}
	}
	return n
}

// floorWords masks each word of out that whole does not show: whole is the
// same step's result over the text read whole, so out masks no less than
// it. A word is a run of bytes up to a blank, a quote, a bracket or brace,
// one of ,;: or a backslash escape that is no character of a word
// (floorWordEscape); escapes are taken whole, so a mask never splits one.
// A word whole holds anywhere, and a marker's own word in any letter
// case, is left as it is. A word glued onto a marker's "]" is masked with
// that marker.
func floorWords(out, whole string) string {
	if out == whole {
		return out
	}
	shown := map[string]bool{}
	eachFloorWord(whole, func(lo, hi int) { shown[whole[lo:hi]] = true })
	var spans [][2]int
	eachFloorWord(out, func(lo, hi int) {
		if w := out[lo:hi]; !shown[w] && !strings.EqualFold(w, markerWord) {
			// A word glued onto a marker's "]" goes into that marker.
			k := lo
			for k > 0 && out[k-1] == ']' {
				k--
			}
			// The first "]" of the run closes the marker itself.
			if m := k + 1 - len(Redacted); k+1 < lo && m >= 0 && markerPrefix(out[m:]) {
				lo = m
			}
			spans = append(spans, [2]int{lo, hi})
		}
	})
	return redactSpans(out, spans)
}

// markerWord is the word of the marker, which floorWords never masks.
var markerWord = strings.Trim(Redacted, "[]")

// floorWordStops are the bytes that end a word floorWords reads, a
// backslash aside.
const floorWordStops = " \t\r\n\f\v\"'`,;:{}[]()<>|"

// eachFloorWord calls fn with the start and end of each word of s that
// floorWords reads.
func eachFloorWord(s string, fn func(lo, hi int)) {
	lo := -1
	for i := 0; i < len(s); {
		c := s[i]
		stop, n := strings.IndexByte(floorWordStops, c) >= 0, 1
		if c == '\\' {
			stop, n = floorWordEscape(s, i)
		}
		if !stop {
			if lo < 0 {
				lo = i
			}
			i = min(i+n, len(s))
			continue
		}
		if lo >= 0 {
			fn(lo, i)
			lo = -1
		}
		i = min(i+n, len(s))
	}
	if lo >= 0 {
		fn(lo, len(s))
	}
}

// floorWordEscape reads the backslash escape at s[i] for eachFloorWord: an
// escaped slash and a \u escape of a printable character stand in a word
// as the character they write; any other escape (a line or control escape,
// an escaped quote or backslash) ends one. n is the escape's length.
func floorWordEscape(s string, i int) (stop bool, n int) {
	if i+1 >= len(s) {
		return true, 1
	}
	switch s[i+1] {
	case '/':
		return false, 2
	case 'u':
		if i+6 <= len(s) && isHex4(s[i+2:i+6]) {
			return lineEscapeLen(s, i) > 0 || strings.EqualFold(s[i+2:i+4], "00") && (s[i+4]|0x20 == '7' && s[i+5]|0x20 == 'f'), 6
		}
	}
	return true, 2
}

func isHex4(h string) bool {
	for i := 0; i < len(h); i++ {
		if !isHexByte(h[i] | 0x20) {
			return false
		}
	}
	return true
}

// wholeChain is the chain after a first step over a text read whole: the
// separator step and the bracket step, each on the whole text.
func wholeChain(first string) string {
	return scrubMarkerBracketRunsCore(scrubKeySeparatorFormsCore(first))
}

// sharedLastStep is what a split text's last step redacts in every piece,
// made ready once (lastStepSet): the JWT parts the joined-parts step reads
// and the credentials the glued Authorization step reads, and whether a
// glued key was found.
type sharedLastStep struct {
	parts, creds *lastStepSet
	gluedAuth    bool
}

func newSharedLastStep(t lastStepTexts) sharedLastStep {
	return sharedLastStep{parts: newLastStepSet(t.parts, nil), creds: newLastStepSet(nil, t.creds), gluedAuth: t.gluedAuth}
}

package answerscrub

import (
	"regexp"
	"strings"
	"unicode/utf8"
)

// The key/value rule reads a pair through the markdown around its key
// (normalizeMarkdown): an arrow after a blank is the pair's separator, and
// so is the colon after a key in a code span. Text also writes the same
// pair in two more forms, straight after the key: an arrow with no blank in
// front of it ("token-> value"), and a run of backticks in front of the
// colon that no run pairs with ("token`: value"). A step after the last
// scrub of a text reads these two forms (ScrubKeySeparatorForms).

var (
	// markdownKeyArrowPattern is an arrow straight after a word's last byte:
	// a letter, a digit or an underscore. A blank or a tab follows it, so an
	// arrow inside an expression ("ptr->field") is not one.
	markdownKeyArrowPattern = regexp.MustCompile("[0-9A-Za-z_](→|⇒|->|=>)[ \\t]")
	// markdownKeyTickPattern is a run of backticks between a word's last
	// byte, as above, and a colon.
	markdownKeyTickPattern = regexp.MustCompile("[0-9A-Za-z_](\x60+):")
)

// markerOpening is a redaction marker without its closing bracket, in lower
// case: a value the key/value rule reads ends in front of that bracket, and
// a marker is read in any letter case (markerPrefix).
var markerOpening = strings.TrimSuffix(Redacted, "]")

// ScrubKeySeparatorForms reads out, the output of Scrub or ScrubInline, in
// front of ScrubMarkerBracketRuns, which can take a key that is glued onto
// a marker. Where out has one of the two separator forms straight after a
// key the key/value rule reads, the step reads out with those forms read as
// the arrow after a blank and the plain colon are, with that rule's own
// reads (kvPairSecretSpans), and redacts the values they find. It only adds
// markers: it takes no span that holds a marker, in any letter case, and it
// changes nothing else. It hands no value to a seen-values set.
//
// It is a step for a text that is not scrubbed again, as
// ScrubMarkerBracketRuns is: a caller that scrubs a text, changes it and
// scrubs it again calls the step after its last scrub only. The rules of a
// scrub then never read a marker of this step.
//
// A text with a line or control escape inside a JSON string is read a piece
// between such escapes at a time (scrubStringLines).
func ScrubKeySeparatorForms(out string) string {
	return scrubStringLines(out, scrubKeySeparatorFormsCore, nil)
}

// scrubKeySeparatorFormsCore is ScrubKeySeparatorForms on a text read whole.
func scrubKeySeparatorFormsCore(out string) string {
	if !hasKeySeparatorForm(out) {
		return out
	}
	n, idx, code, read := normalizeKeySeparatorForms(out)
	if !read {
		return out
	}
	var spans [][2]int
	kvPairSecretSpans(n, code, func(_, lo, hi int, _ bool) {
		if hi <= lo {
			return
		}
		lo, hi = keyFormSpan(out, n, idx, lo, hi)
		if strings.Contains(strings.ToLower(out[lo:hi]), markerOpening) {
			return
		}
		spans = append(spans, [2]int{lo, hi})
	})
	return redactSpans(out, mergeSpans(spans))
}

// hasKeySeparatorForm says whether s can have one of the two separator
// forms: a match of one of the patterns straight after a key. A text with
// no backtick before a colon and no arrow is told apart without a pattern.
func hasKeySeparatorForm(s string) bool {
	if strings.Contains(s, "`:") && matchesAfterKey(markdownKeyTickPattern, s) {
		return true
	}
	hasArrow := strings.Contains(s, "->") || strings.Contains(s, "=>") || strings.ContainsAny(s, "→⇒")
	return hasArrow && matchesAfterKey(markdownKeyArrowPattern, s)
}

// matchesAfterKey says whether one of the two form patterns matches s
// somewhere with a key the key/value rule reads straight in front of the
// form (pairKeyEndsAt).
func matchesAfterKey(form *regexp.Regexp, s string) bool {
	for from := 0; ; {
		m := form.FindStringSubmatchIndex(s[from:])
		if m == nil {
			return false
		}
		if pairKeyEndsAt(s, from+m[2]) {
			return true
		}
		from += m[1]
	}
}

// pairKeyEndsAt says whether a key that the key/value rule reads
// (inlineSecretKey) ends at s[at]: the run of key bytes in front of at, as
// kvSecretSpans takes a key. That rule's read with the escapes written out
// takes a key straight behind the backslash escape of a line break, a
// carriage return or a tab without the escape's letter (escapesWrittenOut),
// and so does this test.
func pairKeyEndsAt(s string, at int) bool {
	k := at
	for k > 0 && isKVKeyByte(s[k-1]) {
		k--
	}
	if inlineSecretKey(strings.TrimRight(s[k:at], "_")) {
		return true
	}
	if _, escaped := escapeAt(s, k); escaped && k > 0 && k < at && s[k-1] == '\\' {
		return inlineSecretKey(strings.TrimRight(s[k+1:at], "_"))
	}
	return false
}

// normalizeKeySeparatorForms is s as normalizeMarkdownSpans gives it, with
// the two separator forms that stand straight after a key read too: a run
// of backticks before the colon that normalizeMarkdownSpans left in the
// text (no run pairs with it) is taken out, and an arrow reads as a colon.
// idx maps each byte of the result to its byte in s, and code says where
// each code span's content stands in the result. read says whether s has
// such a form; without one the other results are not for use.
func normalizeKeySeparatorForms(s string) (n string, idx []int, code [][2]int, read bool) {
	base, baseIdx, baseCode := normalizeMarkdownSpans(s)
	// at is each byte of s's place in base, or -1 for a byte base left out.
	at := make([]int, len(s))
	if baseIdx == nil {
		for i := range at {
			at[i] = i
		}
	} else {
		for i := range at {
			at[i] = -1
		}
		for j, i := range baseIdx {
			at[i] = j
		}
	}
	drop := make([]bool, len(base))
	colon := make([]bool, len(base))
	for _, m := range markdownKeyTickPattern.FindAllStringSubmatchIndex(s, -1) {
		if at[m[2]] < 0 || !pairKeyEndsAt(s, m[2]) {
			continue // a run that pairs is read already
		}
		read = true
		for i := m[2]; i < m[3]; i++ {
			if at[i] >= 0 {
				drop[at[i]] = true
			}
		}
	}
	for _, m := range markdownKeyArrowPattern.FindAllStringSubmatchIndex(s, -1) {
		if at[m[2]] < 0 || !pairKeyEndsAt(s, m[2]) {
			continue
		}
		read = true
		colon[at[m[2]]] = true
		for i := m[2] + 1; i < m[3]; i++ {
			if at[i] >= 0 {
				drop[at[i]] = true
			}
		}
	}
	if !read {
		return "", nil, nil, false
	}
	var sb strings.Builder
	idx = make([]int, 0, len(base))
	moved := make([]int, len(base)+1) // each byte of base's place in the result
	for j := 0; j < len(base); j++ {
		moved[j] = sb.Len()
		switch {
		case drop[j]:
			continue
		case colon[j]:
			sb.WriteByte(':')
		default:
			sb.WriteByte(base[j])
		}
		if baseIdx == nil {
			idx = append(idx, j)
		} else {
			idx = append(idx, baseIdx[j])
		}
	}
	moved[len(base)] = sb.Len()
	code = make([][2]int, len(baseCode))
	for k, span := range baseCode {
		code[k] = [2]int{moved[span[0]], moved[span[1]]}
	}
	return sb.String(), idx, code, true
}

// keyFormSpan is where the span lo:hi of n stands in s, n being s as
// normalizeKeySeparatorForms reads it. The colon that n holds for an arrow
// stands at the arrow's first byte. A span that ends on that colon takes
// the other bytes of an arrow that is one character, so that the text
// around the span holds no part of a character.
func keyFormSpan(s, n string, idx []int, lo, hi int) (int, int) {
	last := idx[hi-1]
	end := last + 1
	if n[hi-1] == ':' && s[last] != ':' {
		for end < len(s) && !utf8.RuneStart(s[end]) {
			end++
		}
	}
	return idx[lo], end
}

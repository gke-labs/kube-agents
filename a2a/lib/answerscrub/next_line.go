package answerscrub

import "strings"

const (
	// lineBreakBytes are the bytes of a line break, and crlf is the line
	// break of two bytes.
	lineBreakBytes = "\r\n"
	crlf           = "\r\n"
	// lineBlanks are the blanks of an indent and of the end of a line.
	lineBlanks = " \t"
	// keyLineEndMarks are the markdown marks that can stand behind a key's
	// separator at the end of its line: closing emphasis, a closing code span.
	keyLineEndMarks = "*_`"
	// keySeparatorLead holds the bytes that inlineKVSecretPattern takes
	// between a key and its separator, and keyQuotes the quotes that it
	// takes around a key.
	keySeparatorLead = " \t*_"
	keyQuotes        = "\"'"
	// keyEmphasisMark is the mark that markdown emphasis leaves at the end
	// of a key.
	keyEmphasisMark = "_"
	// nextLineQuotes are the bytes that can wrap a value on the line behind
	// its key: the two quotes and the backtick of a code span.
	nextLineQuotes = "\"'`"
	// nextLineWordEnds are the bytes that end the first word of the line
	// behind a key: a blank, a tab and the two quotes.
	nextLineWordEnds = " \t\"'"
	// nextLineItemSeparators stand between the items of a list written as
	// one word. At the end of a word they end a statement or a list item,
	// and are not part of the value.
	nextLineItemSeparators = ";,"
	// nextLineEmphasisMarks are the markdown marks that can stand at the two
	// ends of a word. They are markup around the word, and the token test
	// reads the word without them.
	nextLineEmphasisMarks = "*"
	// openingBrackets and closingBrackets hold each pair at the same index.
	openingBrackets = "([{<"
	closingBrackets = ")]}>"
	// commandSubstitutionOpen opens a shell command substitution, which
	// stands for a value.
	commandSubstitutionOpen = "$("
	// backslash escapes the byte behind it.
	backslash = '\\'
	// sentenceEndMarks end a sentence.
	sentenceEndMarks = ".!?"
)

// keyLineArrows are the arrows that normalizeMarkdown reads as a key's
// separator (markdownArrowPattern).
var keyLineArrows = []string{"->", "=>", "→", "⇒"}

// scrubNextLineValuesLast is the last step for a text that is not scrubbed
// again (ScrubMarkerBracketRuns), on out, the whole output of the steps
// before it. Where a strong key (secretKeyClassOf) and its separator end a
// line, and the first word of the line directly behind it is a value of the
// token form (valueTokenShaped), the step puts the marker in the place of
// that value.
//
// The step is not part of Scrub or ScrubInline: a caller that scrubs a text,
// changes its line breaks and scrubs it again gets the same text from each
// scrub as without the step, and the step reads the text that leaves.
//
// The step reads out only. Each byte of the result is a byte of out, in its
// order, or a byte of a marker that stands in the place of one value. A line
// whose first word the step has redacted is read for its own key with the
// marker in the place of that word, and a word that holds a marker gives no
// value, so the step on its own result changes nothing. The values it reads
// are redacted where they stand and are handed to no sink.
//
// The text is read one time, line by line. A text with no line break comes
// back at once, and only a line that ends in a separator is read for its
// key.
func scrubNextLineValuesLast(out string) string {
	breakAt := strings.IndexAny(out, lineBreakBytes)
	if breakAt < 0 {
		return out
	}
	var b strings.Builder
	// The last value stands at out[valueAt:last].
	valueAt, last, lineStart := 0, 0, 0
	for breakAt >= 0 {
		next := breakAt + 1
		if strings.HasPrefix(out[breakAt:], crlf) {
			next = breakAt + len(crlf)
		}
		line := out[lineStart:breakAt]
		if last > lineStart {
			line = out[lineStart:valueAt] + Redacted + out[last:breakAt]
		}
		if separatorEndsLine(line) && strongKeyEndsLine(line) {
			if lo, hi, ok := nextLineValueSpan(out[next:]); ok {
				b.WriteString(out[last : next+lo])
				b.WriteString(Redacted)
				valueAt, last = next+lo, next+hi
			}
		}
		lineStart = next
		if breakAt = strings.IndexAny(out[next:], lineBreakBytes); breakAt >= 0 {
			breakAt += next
		}
	}
	if last == 0 {
		return out
	}
	b.WriteString(out[last:])
	return b.String()
}

// separatorEndsLine says, from the last bytes of line alone, whether a key's
// separator can end it: a "=" or ":" with only blanks and closing markdown
// marks behind it, or an arrow that the markdown step reads as a separator.
// It runs no pattern.
func separatorEndsLine(line string) bool {
	text := strings.TrimRight(line, lineBlanks)
	if len(text) < len(line) {
		for _, arrow := range keyLineArrows {
			if strings.HasSuffix(text, arrow) {
				return true
			}
		}
	}
	text = strings.TrimRight(text, keyLineEndMarks+lineBlanks)
	return text != "" && strings.IndexByte(kvSeparators, text[len(text)-1]) >= 0
}

// strongKeyEndsLine says whether line ends in a strong key and its
// separator, as the key-value rule reads a pair: with the markdown around
// the key normalised away (normalizeMarkdown), so a bold, code-spanned or
// quoted key, a short parenthetical before the colon and an arrow that the
// markdown step reads as a separator read as the plain pair. The key is
// found from the end of the line, and inlineKVSecretPattern says whether the
// text from the key to the end of the line is one key and its separator.
func strongKeyEndsLine(line string) bool {
	n, _, _ := normalizeMarkdownSpans(line)
	at := len(strings.TrimRight(n, lineBlanks))
	if at == 0 || strings.IndexByte(kvSeparators, n[at-1]) < 0 {
		return false
	}
	at--
	for at > 0 && strings.IndexByte(keySeparatorLead, n[at-1]) >= 0 {
		at--
	}
	at = keyQuoteStart(n, at)
	keyEnd := at
	for at > 0 && isKVKeyByte(n[at-1]) {
		at--
	}
	if at == keyEnd {
		return false
	}
	at = keyQuoteStart(n, at)
	loc := inlineKVSecretAtStartPattern.FindStringSubmatchIndex(n[at:])
	if loc == nil || at+loc[1] != len(n) {
		return false
	}
	key := strings.TrimRight(n[at+loc[4]:at+loc[5]], keyEmphasisMark)
	return inlineSecretKey(key) && secretKeyClassOf(key) == strongSecretKeyClass
}

// keyQuoteStart returns where a quote that ends at s[at] starts, a backslash
// in front of it included, or at when no quote ends there.
func keyQuoteStart(s string, at int) int {
	if at == 0 || strings.IndexByte(keyQuotes, s[at-1]) < 0 {
		return at
	}
	at--
	if at > 0 && s[at-1] == backslash {
		at--
	}
	return at
}

// nextLineValueSpan reads the first word of rest, the text directly behind
// the line break that ends a key's line. The word stands behind the blanks
// of an indent. It is the text between two quotes or two backticks that open
// the line and close on it, when that text holds no blank, or the text up to
// a blank or a quote; a quote or backtick that opens the line is not part of
// it. ok says that the word is a value of the token form, and lo and hi are
// its span in rest. The token test reads the word without the emphasis marks
// at its two ends (nextLineEmphasisMarks); the span keeps them.
//
// A word that holds a marker gives no span (nextLineWordHoldsMarker), and
// neither does a word that holds a key of its own (nextLineWordHoldsKey).
func nextLineValueSpan(rest string) (lo, hi int, ok bool) {
	indent := len(rest) - len(strings.TrimLeft(rest, lineBlanks))
	line := rest[indent:]
	if end := strings.IndexAny(line, lineBreakBytes); end >= 0 {
		line = line[:end]
	}
	if line == "" {
		return 0, 0, false
	}
	lo, hi = 0, len(line)
	quoted := false
	if strings.IndexByte(nextLineQuotes, line[0]) >= 0 {
		lo = 1
		if end := findUnescapedQuote(line[lo:], line[0]); end >= 0 && !strings.ContainsAny(line[lo:lo+end], lineBlanks) {
			hi, quoted = lo+end, true
		}
	}
	if !quoted {
		if end := nextLineWordEnd(line[lo:]); end >= 0 {
			hi = lo + end
			// An escaped quote ends the word in front of its backslashes.
			for quote := strings.IndexByte(keyQuotes, line[hi]) >= 0; quote && hi > lo && line[hi-1] == backslash; {
				hi--
			}
		}
	}
	wordEnd := hi
	if nextLineWordHoldsMarker(line[lo:hi]) {
		return 0, 0, false
	}
	if !quoted {
		from, to, isValue := nextLineUnwrappedValue(line[lo:hi])
		if !isValue {
			return 0, 0, false
		}
		lo, hi = lo+from, lo+to
	}
	if !nextLineWordIsValue(strings.Trim(line[lo:hi], nextLineEmphasisMarks)) || nextLineWordHoldsKey(line, wordEnd) {
		return 0, 0, false
	}
	return indent + lo, indent + hi, true
}

// nextLineWordEnd returns where the first word of s ends: at its first blank
// or quote. An apostrophe between two letters or digits (apostropheAt) is
// part of the word. It returns -1 for a word that runs to the end of s.
func nextLineWordEnd(s string) int {
	for from := 0; ; {
		end := strings.IndexAny(s[from:], nextLineWordEnds)
		if end < 0 {
			return -1
		}
		if !apostropheAt(s, from+end) {
			return from + end
		}
		from += end + 1
	}
}

// nextLineWordHoldsMarker says whether word holds a redaction marker in any
// letter case (markerPrefix), as the whole word or as a part of it.
func nextLineWordHoldsMarker(word string) bool {
	for at := 0; at < len(word); at++ {
		open := strings.IndexByte(word[at:], Redacted[0])
		if open < 0 {
			return false
		}
		at += open
		if markerPrefix(word[at:]) {
			return true
		}
	}
	return false
}

// nextLineUnwrappedValue returns the span of the value inside an unquoted
// word: the word without the brackets that open it, and without what
// nextLineValueEnd cuts from its end. ok is false for a word that stands for
// a value (a placeholder, or a command substitution behind the brackets and
// the emphasis marks that open the word), and for a word in which a bracket
// that opens it closes in front of more text.
func nextLineUnwrappedValue(word string) (lo, hi int, ok bool) {
	hi = nextLineValueEnd(word)
	if whole := strings.TrimRight(word[:hi], sentenceEndMarks); secretPlaceholderPattern.MatchString(whole) {
		return 0, 0, false
	}
	var opened [len(openingBrackets)]bool
	for lo < hi {
		k := strings.IndexByte(openingBrackets, word[lo])
		if k < 0 {
			break
		}
		opened[k] = true
		lo++
	}
	hi = lo + nextLineValueEnd(word[lo:hi])
	if strings.HasPrefix(strings.TrimLeft(word[lo:hi], nextLineEmphasisMarks), commandSubstitutionOpen) {
		return 0, 0, false
	}
	for k, was := range opened {
		if was && strings.IndexByte(word[lo:hi], closingBrackets[k]) >= 0 {
			return 0, 0, false
		}
	}
	return lo, hi, true
}

// nextLineValueEnd returns where the value ends in word. It cuts the end of
// the word from the first ";", "," or closing bracket with no opening
// bracket in the word that only such bytes and sentence marks follow:
// "value);" and "value)." end at the bracket, and "value." stays whole. The
// word is read one time for each kind of bracket and one time from its end.
func nextLineValueEnd(word string) int {
	var opens [len(openingBrackets)]bool
	for k := range opens {
		opens[k] = strings.IndexByte(word, openingBrackets[k]) >= 0
	}
	end := len(word)
	for i := len(word) - 1; i >= 0; i-- {
		c := word[i]
		closer := strings.IndexByte(closingBrackets, c)
		switch {
		case strings.IndexByte(nextLineItemSeparators, c) >= 0, closer >= 0 && !opens[closer]:
			end = i
		case strings.IndexByte(sentenceEndMarks, c) < 0:
			return end
		}
	}
	return end
}

// nextLineWordIsValue says whether word is a value of the token form. A word
// with "," or ";" between items is a list, and it is judged by its items:
// it is a value when one item alone is of the token form.
func nextLineWordIsValue(word string) bool {
	for word != "" {
		item, rest := word, ""
		if at := strings.IndexAny(word, nextLineItemSeparators); at >= 0 {
			item, rest = word[:at], word[at+1:]
		}
		if nextLineItemIsValue(item) {
			return true
		}
		word = rest
	}
	return false
}

// nextLineItemIsValue is the token test of the package on one item
// (classValueRedacted for a key of the other class: not
// valueNotASecret, and valueTokenShaped). An item that opens with a key and
// its separator is judged by the text behind the separator. A base64 text of
// the token form with padding opens with no key.
func nextLineItemIsValue(item string) bool {
	if loc := inlineKVSecretAtStartPattern.FindStringSubmatchIndex(item); loc != nil {
		if !base64PaddingTokenPattern.MatchString(item) || !valueTokenShaped(item[loc[4]:loc[5]]) {
			item = item[loc[1]:]
		}
	}
	return classValueRedacted(otherSecretKey, item, false)
}

// nextLineWordHoldsKey says whether the first word of line, which ends at
// wordEnd, holds a key of its own: a credential key (inlineSecretKey) and
// its separator at any place of the word, which the key-value rule reads
// under that key, or any key whose separator stands behind the word, so that
// the word is a key and not a value. The line is read with its markdown
// normalised away, as the key-value rule reads it.
func nextLineWordHoldsKey(line string, wordEnd int) bool {
	n, idx, _ := normalizeMarkdownSpans(line)
	place := func(at int) int {
		if idx == nil {
			return at
		}
		return idx[at]
	}
	for pos := 0; pos < len(n); {
		loc := inlineKVSecretPattern.FindStringSubmatchIndex(n[pos:])
		if loc == nil || place(pos+loc[4]) >= wordEnd {
			return false
		}
		if place(pos+loc[10]) >= wordEnd || inlineSecretKey(strings.TrimRight(n[pos+loc[4]:pos+loc[5]], keyEmphasisMark)) {
			return true
		}
		pos += loc[1]
	}
	return false
}

package chattext

import (
	"net/url"
	"regexp"
	"strings"
	"unicode"
)

// urlLabelRE finds the URLs a link's label carries, anywhere in the label
// and in any case: a scheme, then the authority that follows it, up to the
// first character that ends one -- whitespace, a path, query or fragment
// delimiter, a pipe, an escaped or raw angle bracket, an entity's ampersand,
// a quote, a closing parenthesis. The scheme alone is a match, so a label
// with nothing readable after it is a claim with no host rather than no
// claim. A label that carries one is a claim about where the link goes,
// which LinkLabelMisnamesHost checks; a bare hostname is prose and makes no
// claim the adapter can check, and so is a scheme Slack and Chat would not
// auto-link (`hxxps://`, `https:/`).
var urlLabelRE = regexp.MustCompile(`(?i)https?://[^\s/?#&<>|'")]*`)

// asRendered is a label as it renders: emphasis and code marks dropped, and
// every character the check treats as drawing nothing (LabelIgnorable). They
// come out before the label is read for a URL, so `**https**://good.example`
// and `https:/<U+200B>/good.example` are read as they render.
func asRendered(label string) string {
	return strings.Map(func(r rune) rune {
		if r == '*' || r == '_' || r == '`' || LabelIgnorable(r) {
			return -1
		}
		return r
	}, label)
}

// LabelIgnorable reports whether the label check drops r before reading a
// label for a URL: a Unicode format character (Cf: a zero-width space, a
// joiner, a soft hyphen, a tag character), or another
// Default_Ignorable_Code_Point (UAX #44): the combining grapheme joiner
// (U+034F), the variation selectors (U+FE00..FE0F, U+E0100..E01EF, the
// Mongolian ones), U+17B4..17B5 (#9316). Except the four Hangul fillers
// (hangulFillers): Unicode counts them ignorable, but browsers draw them as
// a blank of normal width, so dropping one would join two words the reader
// sees apart into one host (`docs.google.com<filler>.evil.example`); a label
// that holds one beside "http" misnames its destination (unsafeClaim). A few Cf
// characters do draw something (the prepended concatenation marks such as
// U+0600); \p{Cf} dropped them before #9316 too, and still does. The web
// console page uses the same set (linkLabelMisnamesHost):
// testdata/label-host-cases.json holds both readers to the same answers, and
// a2a/cmd/web-console's TestPageIgnorableSetMatchesTheGoRule compares the two
// sets over every code point.
func LabelIgnorable(r rune) bool {
	if unicode.Is(unicode.White_Space, r) || hangulFillers[r] {
		return false
	}
	return unicode.Is(unicode.Cf, r) || unicode.Is(unicode.Other_Default_Ignorable_Code_Point, r) ||
		unicode.Is(unicode.Variation_Selector, r)
}

// hangulFillers are the Default_Ignorable_Code_Points browsers draw as a
// blank (HarfBuzz shapes them with regular spacing glyphs), which the label
// check keeps (LabelIgnorable).
var hangulFillers = map[rune]bool{'\u115F': true, '\u1160': true, '\u3164': true, '\uFFA0': true}

// bidiReorders are the bidirectional controls that reorder runs of text
// (UAX #9): the embeddings and overrides, U+202A..202E, and the isolates,
// U+2066..2069. A label holding one misnames its destination (unsafeClaim).
var bidiReorders = map[rune]bool{
	'\u202A': true, '\u202B': true, '\u202C': true, '\u202D': true, '\u202E': true,
	'\u2066': true, '\u2067': true, '\u2068': true, '\u2069': true,
}

// bidiMarks are the implicit direction marks, the Arabic letter mark and the
// left-to-right and right-to-left marks. They turn up in honest right-to-left
// prose and move only the neutral characters beside them, so a label needs a
// URL's marks too before one misnames its destination (unsafeClaim).
var bidiMarks = map[rune]bool{'\u061C': true, '\u200E': true, '\u200F': true}

// hostTrailingPunct is the sentence punctuation a label's URL may end on
// (`Read https://x.example.`); Go's URL parser admits it into the host, so
// it is trimmed before the host is compared.
const hostTrailingPunct = ".,;!"

// LinkLabelMisnamesHost reports whether label, read as it renders
// (asRendered), carries a URL (urlLabelRE) whose host is not dest's,
// compared case-insensitively and without the port: a label naming the host
// of a destination on another port is honest. Every URL in the label is
// checked, so an honest first one does not cover a second. A carried URL
// that does not parse, that has no host, or that carries userinfo
// (`https://good.example@evil.example` reads as good.example and parses as
// evil.example) is a misnaming too: it makes a claim the adapter cannot
// vouch for. A label with no scheme in it makes no claim this check can
// read, and is prose.
func LinkLabelMisnamesHost(label, dest string) bool {
	if !labelClaims(label) {
		return false
	}
	du, err := url.Parse(dest)
	if err != nil {
		return true
	}
	return LabelMisnamesHost(label, du.Hostname())
}

// LabelMisnamesHost is LinkLabelMisnamesHost for a caller that has already
// read the destination's host, without its port or brackets, by its own
// rules: the chat message validator reads a url as the today presenter
// does, and must not refuse one for a second reader's parse.
func LabelMisnamesHost(label, destHost string) bool {
	if unsafeClaim(label) {
		return true
	}
	for _, claim := range urlLabelRE.FindAllString(asRendered(label), -1) {
		lu, err := url.Parse(strings.TrimRight(claim, hostTrailingPunct))
		if err != nil || lu.User != nil || lu.Hostname() == "" || !strings.EqualFold(lu.Hostname(), destHost) {
			return true
		}
	}
	return false
}

// labelClaims reports whether label, read as it renders, carries a URL.
func labelClaims(label string) bool {
	return urlLabelRE.MatchString(asRendered(label)) || unsafeClaim(label)
}

// unsafeClaim reports whether label holds a character the check can't read
// safely either way, which makes the label a claim it can't vouch for, so it
// misnames its destination:
//   - a direction override, embedding or isolate (bidiReorders), whatever else
//     the label holds: it draws nothing but reorders the text around it, so
//     `<U+202E>moc.elgoog//:sptth` renders as a Google URL while, the control
//     dropped, the check reads no URL; and an override can be split across a
//     URL's marks, so no substring test finds every reordered one;
//   - a Hangul filler (hangulFillers) or a bidi mark (bidiMarks) beside a URL's
//     marks -- "http", its reversal "ptth", or "//", read as it renders: a URL
//     with a filler in it renders with a blank, and dropping the filler joins
//     two hosts while keeping it hides the URL; a mark moves the punctuation
//     beside it. Both turn up in honest prose, so they need the URL marks too.
func unsafeClaim(label string) bool {
	if strings.ContainsFunc(label, func(r rune) bool { return bidiReorders[r] }) {
		return true
	}
	if !strings.ContainsFunc(label, func(r rune) bool { return hangulFillers[r] || bidiMarks[r] }) {
		return false
	}
	shown := strings.ToLower(asRendered(label))
	return strings.Contains(shown, "http") || strings.Contains(shown, "ptth") || strings.Contains(shown, "//")
}

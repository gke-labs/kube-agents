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
// every character that draws nothing (labelIgnorable). They come out before
// the label is read for a URL, so `**https**://good.example` and
// `https:/​/good.example` are read as they render.
func asRendered(label string) string {
	return strings.Map(func(r rune) rune {
		if r == '*' || r == '_' || r == '`' || labelIgnorable(r) {
			return -1
		}
		return r
	}, label)
}

// labelIgnorable reports whether r draws nothing in a label: a Unicode
// format character (a zero-width space, a joiner, a soft hyphen, a tag
// character), or a Default_Ignorable_Code_Point, which Unicode derives from
// Other_Default_Ignorable_Code_Point, the format characters and the
// variation selectors, less whitespace (UAX #44). That covers what \p{Cf}
// alone missed: the combining grapheme joiner (U+034F), the variation
// selectors (U+FE00..FE0F, U+E0100..E01EF, the Mongolian ones), and the
// Hangul fillers (#9316). The web console page reads labels the same way
// (linkLabelMisnamesHost), and both are held to
// testdata/label-host-cases.json.
func labelIgnorable(r rune) bool {
	if unicode.Is(unicode.White_Space, r) {
		return false
	}
	return unicode.Is(unicode.Cf, r) || unicode.Is(unicode.Other_Default_Ignorable_Code_Point, r) ||
		unicode.Is(unicode.Variation_Selector, r)
}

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
	return urlLabelRE.MatchString(asRendered(label))
}

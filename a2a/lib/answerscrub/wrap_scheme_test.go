package answerscrub

import (
	"strings"
	"testing"
	"time"
)

// A credential after an auth scheme word, wrapped past its line, is
// redacted whole (#8409), under the wrapped-value rule: each line but the
// last ends in a joiner and is one run alone on its line.
func TestScrubRedactsACredentialWrappedAfterASchemeWord(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "three lines",
			in:   "Authorization: Bearer SYNTHETIC-SCHEME-WRAP-\n00-NOT-\nA-TOKEN\nnext line",
			want: "Authorization: Bearer [redacted]\nnext line",
		},
		{
			name: "two lines",
			in:   "Authorization: Bearer SYNTHETIC-SCHEME-WRAP-\n00-NOT-A-TOKEN\nnext line",
			want: "Authorization: Bearer [redacted]\nnext line",
		},
		{
			name: "indented, CRLF",
			in:   "curl -H 'x' \\\n  Basic U1lOVEhFVElDLVdSQVA-\r\n    MDAtTk9U.\r\n    QS1UT0tFTg\r\ndone",
			want: "curl -H 'x' \\\n  Basic [redacted]\r\ndone",
		},
		// After an authorization key, the key's rule redacts the first line
		// whatever its shape, so the lines after it go whatever the scheme.
		{
			name: "Token after an authorization key",
			in:   "Authorization: Token SYNTHETIC-SCHEME-WRAP-\n00-NOT-A-TOKEN\nnext line",
			want: "Authorization: Token [redacted]\nnext line",
		},
		{
			name: "Negotiate after an authorization key",
			in:   "Authorization: Negotiate hello-\nworld\nnext line",
			want: "Authorization: Negotiate [redacted]\nnext line",
		},
		{
			name: "a short Bearer value after an authorization key",
			in:   "Authorization: Bearer abc-\nd\nnext line",
			want: "Authorization: Bearer [redacted]\nnext line",
		},
		// Markdown around the key, as the key's own rule reads through it.
		{
			name: "a bold key",
			in:   "**Authorization:** Token synthetic-wrap-\n00-not-a-token\nnext line",
			want: "**Authorization:** Token [redacted]\nnext line",
		},
		{
			name: "a bold key in a list item, a short value",
			in:   "- **Authorization**: Bearer abc-\nd\nnext line",
			want: "- **Authorization**: Bearer [redacted]\nnext line",
		},
		{
			name: "a code-spanned key",
			in:   "`Authorization`: Token synthetic-wrap-\n00-not-a-token\nnext line",
			want: "`Authorization`: Token [redacted]\nnext line",
		},
		{
			name: "a parenthetical before the key's colon",
			in:   "Authorization (prod): Token synthetic-wrap-\n00-not-a-token\nnext line",
			want: "Authorization (prod): Token [redacted]\nnext line",
		},
		{
			name: "an arrow for a separator, a short value",
			in:   "Authorization -> Bearer abc-\nd\nnext line",
			want: "Authorization -> Bearer [redacted]\nnext line",
		},
		{
			name: "a bold key with a parenthetical",
			in:   "**Authorization (staging):** Token synthetic-wrap-\n00-not-a-token\nnext line",
			want: "**Authorization (staging):** Token [redacted]\nnext line",
		},
		{
			name: "a mark opening after the key's separator",
			in:   "Authorization: *Bearer abc-\nd\nnext line",
			want: "Authorization: [redacted]\nnext line",
		},
		{
			name: "an unpaired backtick before the key's separator",
			in:   "Authorization`: Bearer abc-\nd\nnext line",
			want: "Authorization`: Bearer [redacted]\nnext line",
		},
		{
			name: "a plain first piece and a token after it, after Bearer",
			in:   "Use Bearer prefix-\nSyNTh3t1cT0k3nV4lue0\nnext line",
			want: "Use Bearer [redacted]\nnext line",
		},
		{
			name: "the last line closed by a bracket",
			in:   "(Bearer SYNTHETIC-SCHEME-WRAP-\n00-NOT-A-TOKEN)\nok",
			want: "(Bearer [redacted])\nok",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := Scrub(tc.in, nil)
			if got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// The next line is the answer's own when it isn't one run alone on its line,
// or the credential doesn't end in a joiner: the scheme word's rule takes
// the credential's line only, as before.
func TestSchemeWordCredentialKeepsALineThatIsNotItsRest(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"a sentence", "Authorization: Bearer SYNTHETIC-SCHEME-WRAP-\nthen restart the pod\n", "Authorization: Bearer [redacted]\nthen restart the pod\n"},
		{"a key and its separator", "Authorization: Bearer SYNTHETIC-SCHEME-WRAP-\nchannel = alerts\n", "Authorization: Bearer [redacted]\nchannel = alerts\n"},
		{"a credential ending in a letter", "Authorization: Bearer SYNTHETIC-SCHEME-WHOLE0\nNEXTLINE\n", "Authorization: Bearer [redacted]\nNEXTLINE\n"},
		{"more text after the credential", "Bearer SYNTHETIC-SCHEME-WRAP- is set\nNEXTLINE\n", "Bearer [redacted] is set\nNEXTLINE\n"},
		// Joined, it is judged as the scheme word's rule judges a credential:
		// a hyphenated word after "Token" is prose.
		{"a word wrapped after a scheme word", "Ask for a Token re-\nnewal\nnext\n", "Ask for a Token re-\nnewal\nnext\n"},
		// After Bearer or Basic, pieces that are each a plain word are prose.
		{"Basic, then a word broken at its hyphen", "Use Basic auth-\nentication\n", "Use Basic auth-\nentication\n"},
		// Only when every piece is a plain word is it prose: a plain first
		// piece and a token after it is a credential, and its later line goes.
		{"Bearer, then two words", "Use Bearer tokens-\nonly\n", "Use Bearer tokens-\nonly\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := Scrub(tc.in, nil); got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// Many scheme-word credentials, each wrapped across many lines, are read in
// linear time: each line is taken once.
func TestSchemeWordCredentialsWrappedAcrossManyLinesAreReadInLinearTime(t *testing.T) {
	largeInput(t)
	one := "Authorization: Bearer SYNTHETIC-SCHEME-WRAP-\n" + strings.Repeat("AAAA-\n", 1000) + "END0\n"
	in := strings.Repeat(one, 64)
	start := time.Now()
	got := scrubWrappedAuthSchemeCredentials(in, nil)
	if d := time.Since(start); d > 5*time.Second {
		t.Errorf("a %d-byte answer took %v", len(in), d)
	}
	if strings.Contains(got, "AAAA") || strings.Count(got, Redacted) != 64 {
		t.Errorf("got %d markers and AAAA left: %v", strings.Count(got, Redacted), strings.Contains(got, "AAAA"))
	}
}

// A wrapped credential after a scheme word that is token-shaped joined is
// tracked joined, as the token-wrapped rule tracks the values it joins.
func TestSeenSecrets_AWrappedCredentialAfterASchemeWordIsTrackedJoined(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "Authorization: Bearer SynthToken0001abcd-\nXyZ0002efgh\nnext\n"))
	if !s.Has("SynthToken0001abcd-XyZ0002efgh") {
		t.Fatalf("the joined value was not tracked; tracked: %q", s.Values())
	}
}

// A prefixed token that starts a wrapped credential after a scheme word is
// tracked on its own, as the token-prefix rule would track it.
func TestSeenSecrets_APrefixedTokenStartingAWrappedSchemeCredentialIsTracked(t *testing.T) {
	var s Seen
	tok := "ghp_" + strings.Repeat("a", 36)
	s.CollectToolResult(terminalResult(t, "Authorization: Bearer "+tok+"-\nBBBB\nnext\n"))
	if !s.Has(tok) {
		t.Fatalf("the prefixed token was not tracked; tracked: %q", s.Values())
	}
}

// A prefixed token on a continuation line of a wrapped credential after a
// scheme word is tracked on its own, as the token-prefix rule would track it.
func TestSeenSecrets_APrefixedTokenOnAContinuationLineIsTracked(t *testing.T) {
	var s Seen
	tok := "ghp_" + strings.Repeat("b", 36)
	s.CollectToolResult(terminalResult(t, "Authorization: Bearer prefix-\n"+tok+"\nnext\n"))
	if !s.Has(tok) {
		t.Fatalf("the prefixed token on a continuation line was not tracked; tracked: %q", s.Values())
	}
}

// A joined value that is not token-shaped is not tracked: the seen set
// redacts what it tracks wherever a later answer repeats it.
func TestSeenSecrets_AJoinedValueThatIsNotTokenShapedIsNotTracked(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "Authorization: Bearer abcdefgh-\nijklmnop\nnext\n"))
	if s.Has("abcdefgh-ijklmnop") {
		t.Fatalf("a joined value that is not token-shaped was tracked; tracked: %q", s.Values())
	}
}

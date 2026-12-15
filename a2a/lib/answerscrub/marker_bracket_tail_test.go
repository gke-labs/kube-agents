package answerscrub

import (
	"strings"
	"testing"
)

// The bracket-tail step alone: this package's marker takes the "]" after it
// and the token-shaped run of letters and digits glued onto that "]".
func TestScrubMarkerBracketTails(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"the text ends after the run", "token=[redacted]]quietpasture77", "token=[redacted]"},
		{"a space and text follow", "token=[redacted]]quietpasture77 and more", "token=[redacted] and more"},
		{"a quote follows", `{"token":"[redacted]]quietpasture77"}`, `{"token":"[redacted]"}`},
		{"two markers", "a=[redacted]]quietpasture77, b=[redacted]]zz99aa88bb.", "a=[redacted], b=[redacted]."},
		{"a run after the second marker only", "a=[redacted]] and token=[redacted]]quietpasture77", "a=[redacted]] and token=[redacted]"},
		{"nothing glued", "token=[redacted]]", "token=[redacted]]"},
		{"a name that is no token", "host=[redacted]]us-central1", "host=[redacted]]us-central1"},
		{"no bracket after the marker", "token=[redacted] quietpasture77", "token=[redacted] quietpasture77"},
		{"no marker", "token=abc]quietpasture77", "token=abc]quietpasture77"},
		{"a colon follows the run", "host: [redacted]]abc12345xCookie: next", "host: [redacted]]abc12345xCookie: next"},
		{"key characters and a colon follow", "p=[redacted]]hunter2hunter2expired1Authorization__: next", "p=[redacted]]hunter2hunter2expired1Authorization__: next"},
		{"a space and an equals sign follow", "host: [redacted]]abc12345xAuthorization = next", "host: [redacted]]abc12345xAuthorization = next"},
		{"a quote and a colon follow", `{"a":"[redacted]]abc12345xAuthorization":"next"}`, `{"a":"[redacted]]abc12345xAuthorization":"next"}`},
		{"a comma in front of the next pair", `{"a":"[redacted]]quietpasture77","b":"x"}`, `{"a":"[redacted]","b":"x"}`},
		{"a bar in front of the next pair", "token=[redacted]]quietpasture77|a=b", "token=[redacted]|a=b"},
		{"a semicolon in front of the next pair", "token=[redacted]]quietpasture77;a=b", "token=[redacted];a=b"},
		{"an ampersand in front of the next pair", "token=[redacted]]quietpasture77&a=b", "token=[redacted]&a=b"},
		{"a space in front of a word and a colon", "token=[redacted]]quietpasture77 next: x", "token=[redacted] next: x"},
		{"no whitespace in the window", "token=[redacted]]quietpasture77" + strings.Repeat(".", 64) + " end", "token=[redacted]]quietpasture77" + strings.Repeat(".", 64) + " end"},
		{"the window ends after whitespace", "token=[redacted]]quietpasture77" + strings.Repeat(".", 63) + " end", "token=[redacted]]quietpasture77" + strings.Repeat(".", 63) + " end"},
		{"a word after whitespace at the end of the window", "token=[redacted]]quietpasture77" + strings.Repeat(".", 62) + " end", "token=[redacted]" + strings.Repeat(".", 62) + " end"},
		{"a line break in front of a colon", "token=[redacted]]quietpasture77.\n: x", "token=[redacted]]quietpasture77.\n: x"},
		{"two spaces in front of an equals sign", "token=[redacted]]quietpasture77.  = x", "token=[redacted]]quietpasture77.  = x"},
		{"one space at the end of the text", "token=[redacted]]quietpasture77 ", "token=[redacted]]quietpasture77 "},
		{"the text ends in whitespace", "token=[redacted]]quietpasture77. \n", "token=[redacted]. \n"},
		{"the text ends at the end of the window", "token=[redacted]]quietpasture77" + strings.Repeat(".", 64), "token=[redacted]" + strings.Repeat(".", 64)},
		{"empty", "", ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := scrubMarkerBracketTails(c.in); got != c.want {
				t.Errorf("scrubMarkerBracketTails(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
}

// The step in a whole scrub, through Scrub and ScrubInline.
func TestScrubTakesARunGluedOntoABracketAfterAMarker(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"a marker inside a value", "token=v1.[redacted]quietpasture77", "token=[redacted]"},
		{"the broker's marker in a later pair", "token=abc&session=[REDACTED]zz99aa88bb", "token=[redacted]"},
		{"a quoted text", `"token=v1.[redacted]quietpasture77"`, `"token=[redacted]"`},
		{"text after the run", "token=v1.[redacted]quietpasture77 and more", "token=[redacted] and more"},
	} {
		t.Run(c.name, func(t *testing.T) {
			for name, scrub := range map[string]func(string) string{
				"Scrub":       func(s string) string { return Scrub(s, nil) },
				"ScrubInline": ScrubInline,
			} {
				if got := scrub(c.in); got != c.want {
					t.Errorf("%s(%q) = %q, want %q", name, c.in, got, c.want)
				}
			}
		})
	}
}

// A value a tool result showed, written in an answer with a run glued after
// it: the tracked-value pass writes the marker, and the step takes the run.
func TestScrubTakesARunGluedAfterATrackedValue(t *testing.T) {
	var seen Seen
	seen.CollectToolResult(terminalResult(t, "DB_PASSWORD=hunter2hunter2\n"))
	const in, want = "token=v1.hunter2hunter2quietpasture77", "token=[redacted]"
	if got := Scrub(in, &seen); got != want {
		t.Errorf("Scrub(%q, seen) = %q, want %q", in, got, want)
	}
}

// A caller that scrubs a text, folds its whitespace and scrubs it again
// (the step titles) redacts what the second scrub reads across the fold:
// the value after a scheme word, and a tracked value that holds whitespace.
func TestScrubTwiceAcrossFoldedWhitespaceWithABracketAfterAMarker(t *testing.T) {
	var seen Seen
	seen.CollectToolResult(terminalResult(t, secretJSON(t, "Opaque", map[string]string{
		"p": "hunter2hunter2", "phrase": "abc12345x pasture",
	})))
	for _, c := range []struct{ name, in, want string }{
		{"a scheme word, then a line break", "host: [redacted]]abc12345x|Bearer\nZx9Kq2Lm8Pw4Rt6Vy1Bn3Cd5 was used", "host: [redacted]|Bearer [redacted] was used"},
		{"a tracked value across a line break", "token=v1.hunter2hunter2abc12345x\npasture here", "token=[redacted]][redacted] here"},
		{"a tracked value across a tab", "token=v1.hunter2hunter2abc12345x\tpasture here", "token=[redacted]][redacted] here"},
		{"a tracked value across two spaces", "token=v1.hunter2hunter2abc12345x  pasture here", "token=[redacted]][redacted] here"},
		{"a space at the end of the text", "token=v1.hunter2hunter2quietpasture77 ", "token=[redacted]"},
		{"a tracked value across a no-break space", "token=v1.hunter2hunter2abc12345x\u00a0pasture here", "token=[redacted]][redacted] here"},
		{"a key at the end of the run, then a line break", "host: [redacted]]abc12345xAuthorization: \nmysecretpassphrase was used", "host: [redacted]]abc12345xAuthorization: [redacted] was used"},
		{"a key and an equals sign, then a line break", "host: [redacted]]abc12345xAuthorization=\nmysecretpassphrase was used", "host: [redacted]]abc12345xAuthorization= [redacted] was used"},
		{"a key, a space and a colon, then a line break", "host: [redacted]]abc12345xAuthorization : \nmysecretpassphrase was used", "host: [redacted]]abc12345xAuthorization : [redacted] was used"},
		{"a cookie key, then a line break", "host: [redacted]]abc12345xCookie: \nmysecretpassphrase was used", "host: [redacted]]abc12345xCookie: [redacted] was used"},
		{"a key with key characters after it, then a line break", "passphrase*=x]hunter2hunter2expired1Authorization__: \nmysecretpassphrase was used", "passphrase*=[redacted]][redacted]expired1Authorization__: [redacted] was used"},
		{"a key and a scheme word, then a line break", "host: [redacted]]abc12345xAuthorization: Basic\nbXlzZWNyZXRwYXNzcGhyYXNl was used", "host: [redacted]]abc12345xAuthorization: [redacted] [redacted] was used"},
	} {
		t.Run(c.name, func(t *testing.T) {
			folded := strings.Join(strings.Fields(Scrub(c.in, &seen)), " ")
			if got := Scrub(folded, &seen); got != c.want {
				t.Errorf("Scrub of the folded Scrub(%q, seen) = %q, want %q", c.in, got, c.want)
			}
		})
	}
}

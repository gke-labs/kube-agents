package answerscrub

import "testing"

// markerIsWholeValue reads the text after a marker on the marker's own line:
// the closing marks and blanks after it, then, when a later pair counts, one
// key and its separator. Each case is one class of that text. laterPair is
// what the caller passes: unset for a line-leading "key: value".
func TestMarkerIsWholeValueAnswersForEachClassOfTextAfterAMarker(t *testing.T) {
	cases := []struct {
		name        string
		rest        string
		withPair    bool
		withoutPair bool
	}{
		{"the marker ends the text", "[REDACTED]", true, true},
		{"this package's own spelling", "[redacted]", true, true},
		{"a third letter case", "[Redacted]", true, true},
		{"the marker ends its line (LF)", "[REDACTED]\nuser: admin", true, true},
		{"the marker ends its line (CRLF)", "[REDACTED]\r\nuser: admin", true, true},
		{"a blank, then the line end", "[REDACTED] \t\nuser: admin", true, true},
		{"a closing quote", `[REDACTED]"`, true, true},
		{"a closing quote, a bracket and a full stop", `[REDACTED]").`, true, true},
		{"a comma, then the line end", "[REDACTED],\n", true, true},
		{"a backtick and a semicolon", "[REDACTED]`;", true, true},
		{"sentence punctuation", "[REDACTED]!?", true, true},
		{"a later pair after a blank", "[REDACTED] user: admin", true, false},
		{"a later pair after a tab", "[REDACTED]\tuser=admin", true, false},
		{"a later pair after a comma and a blank", "[REDACTED], user=admin", true, false},
		{"a later pair after a closing quote and a blank", `[REDACTED]" user = admin`, true, false},
		{"a later pair with a quoted key", `[REDACTED] "user": "admin"`, true, false},
		{"a later pair with an escaped quote around its key", `[REDACTED] \"user\": 1`, true, false},
		{"a later pair whose separator ends the line", "[REDACTED] user:\nadmin", true, false},
		{"a later pair with no blank in front of it", "[REDACTED]user: admin", false, false},
		{"a later pair straight after a comma", "[REDACTED],user=admin", false, false},
		{"words, with no pair", "[REDACTED] and more text", false, false},
		{"a word, then a pair", "[REDACTED] note user: admin", false, false},
		{"words on this line, a pair on the next one", "[REDACTED] and more\nuser: admin", false, false},
		{"text glued onto the marker", "[REDACTED]abc123", false, false},
		{"a mark that is not a closing one", "[REDACTED] | user: admin", false, false},
		{"no marker", "value", false, false},
		{"a marker with no closing bracket", "[REDACTED", false, false},
		{"an empty text", "", false, false},
	}
	for _, c := range cases {
		if got := markerIsWholeValue(c.rest, true); got != c.withPair {
			t.Errorf("%s: markerIsWholeValue(%q, true) = %v, want %v", c.name, c.rest, got, c.withPair)
		}
		if got := markerIsWholeValue(c.rest, false); got != c.withoutPair {
			t.Errorf("%s: markerIsWholeValue(%q, false) = %v, want %v", c.name, c.rest, got, c.withoutPair)
		}
	}
}

// The answer for a marker does not depend on the lines after its own: the
// same line gives the same answer with nothing after it and with more lines,
// whatever those lines hold.
func TestMarkerIsWholeValueDoesNotReadTheNextLines(t *testing.T) {
	lines := []string{
		"[REDACTED]",
		`[REDACTED]",`,
		"[REDACTED] user: admin",
		"[REDACTED] and more text",
		"[REDACTED] user",
		"[REDACTED]user: admin",
	}
	tails := []string{
		"\nuser: admin",
		"\r\nuser: admin",
		"\n: admin",
		"\n=1\nlast line",
		"\n\n[REDACTED] user: admin",
	}
	for _, line := range lines {
		for _, laterPair := range []bool{true, false} {
			want := markerIsWholeValue(line, laterPair)
			for _, tail := range tails {
				if got := markerIsWholeValue(line+tail, laterPair); got != want {
					t.Errorf("markerIsWholeValue(%q, %v) = %v, want %v as for the line alone", line+tail, laterPair, got, want)
				}
			}
		}
	}
}

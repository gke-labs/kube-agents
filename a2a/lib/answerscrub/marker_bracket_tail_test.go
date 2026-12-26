package answerscrub

import (
	"testing"
)

// One round of the step alone (scrubMarkerBracketRunsOnce): this package's
// marker takes the "]" after it and the token-shaped run of letters and
// digits glued onto that "]", and nothing else changes. The exported step
// also scrubs again until the text settles (TestTheBracketStepSettles).
func TestScrubMarkerBracketRuns(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"the text ends after the run", "token=[redacted]]quietpasture77", "token=[redacted]"},
		{"a space and text follow", "token=[redacted]]quietpasture77 and more", "token=[redacted] and more"},
		{"a quote follows", `{"token":"[redacted]]quietpasture77"}`, `{"token":"[redacted]"}`},
		{"a line break follows", "token=[redacted]]quietpasture77\nnext", "token=[redacted]\nnext"},
		{"a tab follows", "token=[redacted]]quietpasture77\tnext", "token=[redacted]\tnext"},
		{"a no-break space follows", "token=[redacted]]quietpasture77\u00a0next", "token=[redacted]\u00a0next"},
		{"a colon follows", "host: [redacted]]abc12345xCookie: next", "host: [redacted]: next"},
		{"one space at the end of the text", "token=[redacted]]quietpasture77 ", "token=[redacted] "},
		{"two markers", "a=[redacted]]quietpasture77, b=[redacted]]zz99aa88bb.", "a=[redacted], b=[redacted]."},
		{"a run after the second marker only", "a=[redacted]] and token=[redacted]]quietpasture77", "a=[redacted]] and token=[redacted]"},
		{"a marker after the bracket", "a=[redacted]][redacted]]quietpasture77", "a=[redacted]][redacted]"},
		{"a chain of glued runs, in one round", "token=[redacted]]a1b2c3d4e5]f6g7h8i9j0", "token=[redacted]"},
		{"nothing glued", "token=[redacted]]", "token=[redacted]]"},
		{"a name that is no token", "host=[redacted]]us-central1", "host=[redacted]]us-central1"},
		{"no bracket after the marker", "token=[redacted] quietpasture77", "token=[redacted] quietpasture77"},
		{"no marker", "token=abc]quietpasture77", "token=abc]quietpasture77"},
		{"empty", "", ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := scrubMarkerBracketRunsOnce(c.in); got != c.want {
				t.Errorf("scrubMarkerBracketRunsOnce(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
}

// The step after a whole scrub, as a caller adds it after Scrub and after
// ScrubInline.
func TestScrubMarkerBracketRunsAfterAScrub(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"a marker inside a value", "token=v1.[redacted]quietpasture77", "token=[redacted]"},
		{"the broker's marker in a later pair", "token=abc&session=[REDACTED]zz99aa88bb", "token=[redacted]"},
		{"a quoted text", `"token=v1.[redacted]quietpasture77"`, `"token=[redacted]"`},
		{"text after the run", "token=v1.[redacted]quietpasture77 and more", "token=[redacted] and more"},
		{"a line break after the run", "token=v1.[redacted]quietpasture77\nand more", "token=[redacted]\nand more"},
	} {
		t.Run(c.name, func(t *testing.T) {
			for name, scrub := range map[string]func(string) string{
				"Scrub":       func(s string) string { return Scrub(s, nil) },
				"ScrubInline": ScrubInline,
			} {
				if got := ScrubMarkerBracketRuns(scrub(c.in)); got != c.want {
					t.Errorf("ScrubMarkerBracketRuns(%s(%q)) = %q, want %q", name, c.in, got, c.want)
				}
			}
		})
	}
}

// A value a tool result showed, written in an answer with a run glued after
// it: the tracked-value pass writes the marker, and the step takes the run.
func TestScrubMarkerBracketRunsAfterATrackedValue(t *testing.T) {
	var seen Seen
	seen.CollectToolResult(terminalResult(t, "DB_PASSWORD=hunter2hunter2\n"))
	const in, want = "token=v1.hunter2hunter2quietpasture77", "token=[redacted]"
	if got := ScrubMarkerBracketRuns(Scrub(in, &seen)); got != want {
		t.Errorf("ScrubMarkerBracketRuns(Scrub(%q, seen)) = %q, want %q", in, got, want)
	}
}

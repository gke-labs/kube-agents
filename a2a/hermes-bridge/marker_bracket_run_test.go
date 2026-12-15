package hermesbridge

import (
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A step title and a command text are scrubbed, made printable and scrubbed
// again (titleText, commandText). A run glued onto a "]" after the scrub's
// marker goes with the marker, and the second scrub reads a key at the end
// of such a run and a tracked value across the changed whitespace. A row
// with no command text is a title's row only.
func TestTitleTextAndCommandTextWithARunGluedOntoABracketAfterAMarker(t *testing.T) {
	var seen answerscrub.Seen
	seen.CollectToolResult(terminalResult(t, secretJSON(t, "Opaque", map[string]string{
		"p": "hunter2hunter2", "phrase": "abc12345x pasture",
	})))
	for _, c := range []struct{ name, in, title, command string }{
		{"a run after a tracked value", "token=v1.hunter2hunter2quietpasture77 and more", "token=[redacted] and more", "token=[redacted] and more"},
		{"a space at the end of the text", "token=v1.hunter2hunter2quietpasture77 ", "token=[redacted]", "token=[redacted]"},
		{"a tracked value across a tab", "token=v1.hunter2hunter2abc12345x\tpasture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a tracked value across a no-break space", "token=v1.hunter2hunter2abc12345x\u00a0pasture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a zero-width space after a scheme word", "host: [redacted]]abc12345x|Bearer\u200b mysecretpassphrase was used", "host: [redacted]|Bearer [redacted] was used", "host: [redacted]|Bearer [redacted] was used"},
		{"a tracked value across a line break", "token=v1.hunter2hunter2abc12345x\npasture here", "token=[redacted]][redacted] here", ""},
		{"a scheme word, then a line break", "host: [redacted]]abc12345x|Bearer\nZx9Kq2Lm8Pw4Rt6Vy1Bn3Cd5 was used", "host: [redacted]|Bearer [redacted] was used", ""},
		{"a key at the end of the run, then a line break", "host: [redacted]]abc12345xAuthorization: \nmysecretpassphrase was used", "host: [redacted]]abc12345xAuthorization: [redacted] was used", ""},
		{"a cookie key at the end of the run, then a line break", "host: [redacted]]abc12345xCookie: \nmysecretpassphrase was used", "host: [redacted]]abc12345xCookie: [redacted] was used", ""},
		{"a key and a scheme word, then a line break", "host: [redacted]]abc12345xAuthorization: Basic\nbXlzZWNyZXRwYXNzcGhyYXNl was used", "host: [redacted]]abc12345xAuthorization: [redacted] [redacted] was used", ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := titleText(c.in, &seen); got != c.title {
				t.Errorf("titleText(%q) = %q, want %q", c.in, got, c.title)
			}
			if c.command == "" {
				return
			}
			if got := commandText(c.in, &seen); got != c.command {
				t.Errorf("commandText(%q) = %q, want %q", c.in, got, c.command)
			}
		})
	}
}

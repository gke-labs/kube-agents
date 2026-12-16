package hermesbridge

import (
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A step title, a command text and an answer get two steps after their last
// scrub: a key's value is read behind two more forms of its separator
// (answerscrub.ScrubKeySeparatorForms), and then the marker takes a run
// glued onto a "]" after it (answerscrub.ScrubMarkerBracketRuns). The
// order holds a key that stands at the end of such a run: its value is read
// before the run goes. A row with no command text is a title's row only.
func TestTitleTextCommandTextAndAnswerReadTwoMoreSeparatorForms(t *testing.T) {
	var seen answerscrub.Seen
	run := &taskRun{}
	for _, c := range []struct{ name, in, title, command, answer string }{
		{
			"an arrow straight after a key",
			"see token-> mysecretpassphrase here",
			"see token-> [redacted] here", "see token-> [redacted] here", "see token-> [redacted] here",
		},
		{
			"backticks before the colon",
			"see token`: mysecretpassphrase here",
			"see token`: [redacted] here", "see token`: [redacted] here", "see token`: [redacted] here",
		},
		{
			"a key at the end of a run after a marker, an arrow, then a line break",
			"host: [redacted]]abc12345xAuthorization->\nmysecretpassphrase was used",
			"host: [redacted]-> [redacted] was used", "", "",
		},
		{
			"a key at the end of a run after a marker, a backtick and a colon, then a line break",
			"host: [redacted]]abc12345xAuthorization`:\nmysecretpassphrase was used",
			"host: [redacted]`: [redacted] was used", "", "",
		},
		{
			"a key at the end of a run after a marker, an arrow, then the value on the same line",
			"host: [redacted]]abc12345xAuthorization-> mysecretpassphrase was used",
			"host: [redacted]-> [redacted] was used", "host: [redacted]-> [redacted] was used", "host: [redacted]-> [redacted] was used",
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := titleText(c.in, &seen); got != c.title {
				t.Errorf("titleText(%q) = %q, want %q", c.in, got, c.title)
			}
			if c.command != "" {
				if got := commandText(c.in, &seen); got != c.command {
					t.Errorf("commandText(%q) = %q, want %q", c.in, got, c.command)
				}
			}
			if c.answer != "" {
				if got := scrubAnswer(run, c.in); got != c.answer {
					t.Errorf("scrubAnswer(%q) = %q, want %q", c.in, got, c.answer)
				}
			}
		})
	}
}

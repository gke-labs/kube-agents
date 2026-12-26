package workeradapter

import (
	"encoding/json"
	"testing"
)

// The scrub of a task's text gets two steps after its last scrub: a key's
// value is read behind two more forms of its separator
// (answerscrub.ScrubKeySeparatorForms), and then the marker takes a run
// glued onto a "]" after it (answerscrub.ScrubMarkerBracketRuns). The
// order holds a key that stands at the end of such a run: its value is read
// before the run goes.
func TestScrubReadsTwoMoreSeparatorForms(t *testing.T) {
	a := &adapter{}
	for _, c := range []struct{ name, in, want string }{
		{"an arrow straight after a key", "see token-> mysecretpassphrase here", "see token-> [redacted] here"},
		{"backticks before the colon", "see token`: mysecretpassphrase here", "see token`: [redacted] here"},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := a.scrub(c.in); got != c.want {
				t.Errorf("scrub(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
	for _, c := range []struct{ name, file, want string }{
		{"a key at the end of a run after a marker, an arrow, then a line break", "x=[redacted]]abc12345xAuthorization->\nmysecretpassphrase", "Read x=[redacted]-> [redacted]"},
		{"a key at the end of a run after a marker, a backtick and a colon, then a line break", "x=[redacted]]abc12345xAuthorization`:\nmysecretpassphrase", "Read x=[redacted]`: [redacted]"},
	} {
		t.Run(c.name, func(t *testing.T) {
			input, err := json.Marshal(map[string]string{"file_path": "/scratch/" + c.file})
			if err != nil {
				t.Fatal(err)
			}
			if got := a.publishedActivityTitle("Read", input); got != c.want {
				t.Errorf("publishedActivityTitle(Read, %q) = %q, want %q", c.file, got, c.want)
			}
		})
	}
}

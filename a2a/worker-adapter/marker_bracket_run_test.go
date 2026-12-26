package workeradapter

import (
	"encoding/json"
	"testing"
)

// A published activity title is scrubbed more than one time: the file name
// two times around its whitespace change, then the whole title two times.
// The step for a run glued onto a "]" after the scrub's marker comes after
// the last of them.
func TestAPublishedTitleTakesARunGluedOntoABracketAfterAMarker(t *testing.T) {
	a := &adapter{}
	for _, c := range []struct{ name, file, want string }{
		{"the name ends after the run", "x=[redacted]]quietpasture77", "Read x=[redacted]"},
		{"a key at the end of the run, then a line break", "x=[redacted]]abc12345xAuthorization:\nmysecretpassphrase", "Read x=[redacted]: [redacted]"},
		{"a key, a mark and a colon, then a line break", "x=[redacted]]abc12345xAuthorization *:\nmysecretpassphrase", "Read x=[redacted] *: [redacted]"},
		{"a key and an arrow, then a line break", "x=[redacted]]abc12345xAuthorization ->\nmysecretpassphrase", "Read x=[redacted] -> [redacted]"},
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

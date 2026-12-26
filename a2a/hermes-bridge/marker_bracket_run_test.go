package hermesbridge

import (
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A step title and a command text are scrubbed, made printable and scrubbed
// again (titleText, commandText). The step for a run glued onto a "]" after
// the scrub's marker comes after the last scrub. A row with no command text
// is a title's row only.
func TestTitleTextAndCommandTextWithARunGluedOntoABracketAfterAMarker(t *testing.T) {
	var seen answerscrub.Seen
	seen.CollectToolResult(terminalResult(t, secretJSON(t, "Opaque", map[string]string{
		"p": "hunter2hunter2", "phrase": "abc12345x pasture", "words": "kk77mm66nn quiet pasture",
	})))
	for _, c := range []struct{ name, in, title, command string }{
		{"a run after a tracked value", "token=v1.hunter2hunter2quietpasture77 and more", "token=[redacted] and more", "token=[redacted] and more"},
		{"a space at the end of the text", "token=v1.hunter2hunter2quietpasture77 ", "token=[redacted]", "token=[redacted]"},
		{"a tracked value across a tab", "token=v1.hunter2hunter2abc12345x\tpasture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a tracked value across a no-break space", "token=v1.hunter2hunter2abc12345x\u00a0pasture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a zero-width space inside a tracked value", "token=v1.hunter2hunter2abc12345x p\u200basture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a tab later in a tracked value", "token=v1.hunter2hunter2kk77mm66nn quiet\tpasture here", "token=[redacted]][redacted] here", "token=[redacted]][redacted] here"},
		{"a zero-width space after a scheme word", "host: [redacted]]abc12345x|Bearer\u200b mysecretpassphrase was used", "host: [redacted]|Bearer [redacted] was used", "host: [redacted]|Bearer [redacted] was used"},
		{"a tracked value across a line break", "token=v1.hunter2hunter2abc12345x\npasture here", "token=[redacted]][redacted] here", ""},
		{"a line break later in a tracked value", "token=v1.hunter2hunter2kk77mm66nn quiet\npasture here", "token=[redacted]][redacted] here", ""},
		{"a scheme word, then a line break", "host: [redacted]]abc12345x|Bearer\nZx9Kq2Lm8Pw4Rt6Vy1Bn3Cd5 was used", "host: [redacted]|Bearer [redacted] was used", ""},
		{"a key at the end of the run, then a line break", "host: [redacted]]abc12345xAuthorization: \nmysecretpassphrase was used", "host: [redacted]: [redacted] was used", ""},
		{"a cookie key at the end of the run, then a line break", "host: [redacted]]abc12345xCookie: \nmysecretpassphrase was used", "host: [redacted]: [redacted] was used", ""},
		{"a key and a scheme word, then a line break", "host: [redacted]]abc12345xAuthorization: Basic\nbXlzZWNyZXRwYXNzcGhyYXNl was used", "host: [redacted]: [redacted] [redacted] was used", ""},
		{"a key and an arrow, then a line break", "host: [redacted]]abc12345xAuthorization ->\nmysecretpassphrase was used", "host: [redacted] -> [redacted] was used", ""},
		{"a key and a parenthetical, then a line break", "host: [redacted]]abc12345xAuthorization (decoded):\nmysecretpassphrase was used", "host: [redacted] (decoded): [redacted] was used", ""},
		{"a key, a mark and a colon, then a line break", "host: [redacted]]abc12345xAuthorization *:\nmysecretpassphrase was used", "host: [redacted] *: [redacted] was used", ""},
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

// A card's title in the turn answer: the title is scrubbed as a title, and
// the answer that holds it is scrubbed again (cardAnswerText, scrubAnswer).
// The step comes after the answer's scrub.
func TestScrubAnswerTakesARunGluedOntoABracketAfterAMarker(t *testing.T) {
	run := &taskRun{}
	for _, c := range []struct{ name, in, want string }{
		{"a marker inside a value", "token=v1.[redacted]quietpasture77 and more", "token=[redacted] and more"},
		{"a line break after the run", "token=v1.[redacted]quietpasture77\nand more", "token=[redacted]\nand more"},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := scrubAnswer(run, c.in); got != c.want {
				t.Errorf("scrubAnswer(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
	card := kanbanCardRow{ID: "t_run", Title: "Check token=v1.[redacted]quietpasture77", Status: "failed"}
	const want = "Kanban card `t_run` (Check token=[redacted]) finished with status `failed`."
	if got := scrubAnswer(run, cardAnswerText(card, nil)); got != want {
		t.Errorf("card answer = %q, want %q", got, want)
	}
}

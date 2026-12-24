package gateway

import (
	"encoding/json"
	"strings"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A step of a run as the console shows it (lib.ConsoleStep), built from one
// artifact part an executor published. Shared by everything that hands steps
// to the console, so each scrubs and bounds them alike: the run op
// (console_run.go), and any later reader or writer of steps.

// consoleRunTruncatedNote ends a step cut for the page.
const consoleRunTruncatedNote = " [cut for the console]"

// consoleStepOf is one artifact part as a step: progress text, and an
// activity entry's tool and title. Every other artifact is not a step: the
// model's thinking is never shown or kept (#10231 keeps it out of the stored
// steps, and a run reads the same while TASKS still holds it), and the
// result, usage and a turn marker are not steps (the result is the report the
// page already shows).
func consoleStepOf(artifact string, p lib.Part) (lib.ConsoleStep, bool) {
	switch artifact {
	case lib.ArtifactProgress:
		text := strings.TrimSpace(p.Text)
		if text == "" {
			return lib.ConsoleStep{}, false
		}
		step := lib.ConsoleStep{Kind: lib.ConsoleStepProgress}
		step.Text, step.Truncated = consoleStepText(text)
		return step, true
	case lib.ArtifactActivity:
		if len(p.Data) == 0 {
			return lib.ConsoleStep{}, false
		}
		var entry struct {
			Tool  string `json:"tool"`
			Title string `json:"title"`
		}
		if json.Unmarshal(p.Data, &entry) != nil || (entry.Tool == "" && entry.Title == "") {
			return lib.ConsoleStep{}, false
		}
		step := lib.ConsoleStep{Kind: lib.ConsoleStepTool}
		step.Tool, _ = consoleStepText(strings.TrimSpace(entry.Tool))
		step.Text, step.Truncated = consoleStepText(strings.TrimSpace(entry.Title))
		return step, true
	}
	return lib.ConsoleStep{}, false
}

// consoleStepText scrubs a step's text by the answer scrub's shape rules and
// cuts it to the page's bound.
func consoleStepText(text string) (string, bool) {
	text = answerscrub.ScrubInline(text)
	if len(text) <= lib.ConsoleReadRunStepTextMax {
		return text, false
	}
	end := lib.ConsoleReadRunStepTextMax - len(consoleRunTruncatedNote)
	for end > 0 && !utf8.RuneStart(text[end]) {
		end--
	}
	return text[:end] + consoleRunTruncatedNote, true
}

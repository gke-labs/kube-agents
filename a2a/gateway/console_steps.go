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

// consoleStepOf is one artifact part as a step: thinking and progress text,
// and an activity entry's tool and title. Every other artifact (the result,
// usage, a turn marker) is not a step: the result is the report the page
// already shows.
func consoleStepOf(artifact string, p lib.Part) (lib.ConsoleStep, bool) {
	switch artifact {
	case lib.ArtifactThinking, lib.ArtifactProgress:
		text := strings.TrimSpace(p.Text)
		if text == "" {
			return lib.ConsoleStep{}, false
		}
		kind := lib.ConsoleStepThinking
		if artifact == lib.ArtifactProgress {
			kind = lib.ConsoleStepProgress
		}
		step := lib.ConsoleStep{Kind: kind}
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

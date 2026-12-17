package main

import (
	"errors"
	"net/http"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// runStepsResponse is a report post's run steps (#10222), for the steps
// section under the report in the post's pane. Available is false when the
// gateway doesn't answer the run op (it is older than this console, or not
// answering now): the page says the gateway didn't answer, offers a retry,
// and shows the report alone. Expired says the run's steps are no longer
// kept.
type runStepsResponse struct {
	Available bool              `json:"available"`
	State     string            `json:"state,omitempty"`
	Expired   bool              `json:"expired,omitempty"`
	Steps     []lib.ConsoleStep `json:"steps"`
	More      bool              `json:"more,omitempty"`
	Next      string            `json:"next,omitempty"`
}

// handleRunSteps answers GET /api/channels/{name}/posts/{id}/steps with the
// door on: the route's run op for the post's run, named as its page entry
// named it (the channel, the report's jobKey, and the post id, which is the
// run's taskId). before continues a page from the last answer's next. The
// gateway decides who may read the run, by the report's own rule.
func (s *server) handleRunSteps(w http.ResponseWriter, r *http.Request) {
	name := r.PathValue("name")
	if _, ok := channelKinds[name]; !ok {
		writeError(w, http.StatusNotFound, "unknown_channel", "The console has two channels: alerts and scheduled.")
		return
	}
	if s.door == nil {
		// On the agent API door a post's transcript is its session's.
		writeError(w, http.StatusNotFound, "steps_need_gateway", "A post's steps are read through the A2A gateway, which this console isn't using.")
		return
	}
	token := s.loginToken(r)
	if token == "" {
		writeError(w, http.StatusForbidden, "history_needs_login", doorNeedsLoginDetail)
		return
	}
	q := r.URL.Query()
	ask := lib.ConsoleReadAsk{Token: token, Channel: name, JobKey: q.Get("jobKey"), TaskID: r.PathValue("id"), Before: q.Get("before")}
	answer, err := s.door.read(r.Context(), lib.ConsoleReadRun, ask, 0)
	writeRunSteps(w, answer, err)
}

// writeRunSteps writes the run op's answer, or what its error means to the
// page.
func writeRunSteps(w http.ResponseWriter, answer lib.ConsoleReadAnswer, err error) {
	if errors.Is(err, errConsoleReadSilent) {
		// The gateway left the run op unanswered: older than this console,
		// or not answering now.
		writeJSON(w, http.StatusOK, runStepsResponse{Available: false, Steps: []lib.ConsoleStep{}})
		return
	}
	var refused *consoleReadRefusal
	if errors.As(err, &refused) && refused.Code == lib.ConsoleReadNotFound {
		writeError(w, http.StatusNotFound, "run_not_found", "This run isn't one you can read, or its report has gone.")
		return
	}
	if err != nil {
		writeDoorReadError(w, err)
		return
	}
	out := runStepsResponse{Available: true, Steps: []lib.ConsoleStep{}, More: answer.More, Next: answer.Next}
	if answer.Run != nil {
		out.State, out.Expired = answer.Run.State, answer.Run.Expired
		if answer.Run.Steps != nil {
			out.Steps = answer.Run.Steps
		}
	}
	writeJSON(w, http.StatusOK, out)
}

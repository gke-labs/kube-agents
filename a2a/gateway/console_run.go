package gateway

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// The console's run op (#10222): one unattended run's steps, for the post a
// report page listed. The ask names the run as the page did, by channel, job
// key and task id; the gateway reads the run's report record, applies the
// rule the page applied to it (consoleReports), and reads the run's events
// from TASKS at the addressee the record names. The asker never names a
// subject. What comes back is what the run's executor published: thinking,
// the model's progress prose, and each tool call's tool and title, in the
// order published; nothing else of an activity entry (an input shape, a
// result or error preview) is passed on. TASKS keeps a task's events for a
// bounded time; a run it no longer holds answers expired, and its report, on
// the page, remains. A page cursor is an index into the run's steps as TASKS
// holds them when each page is read: if TASKS drops the run's oldest events
// between two pages, near the end of its retention, the next page starts
// that many steps later, or, past the run's end, is empty and the run ends.
//
// Every step's text also passes the answer scrub's shape rules here. The
// executor already scrubbed it, with the values its tool results held, before
// publishing, as it scrubbed the report text; this is a second pass the report
// path doesn't take, on purpose: the steps carry the model's thinking and
// prose, more than the report does.

// consoleRunSource is what the run op reads a run's events through, so a test
// can stand in for TASKS.
type consoleRunSource interface {
	// RunEvents is the run's fold and its events in stream order
	// (lib.Client.TasksGetEvents); TaskNotFound when TASKS holds none.
	RunEvents(ctx context.Context, addressee, taskID string) (*lib.Task, []*lib.Envelope, error)
}

func (r gatewayConsoleReader) RunEvents(ctx context.Context, addressee, taskID string) (*lib.Task, []*lib.Envelope, error) {
	return r.g.client.TasksGetEvents(ctx, addressee, taskID)
}

// consoleRunTruncatedNote ends a step cut for the page.
const consoleRunTruncatedNote = " [cut for the console]"

// consoleRun answers the run op for person.
func consoleRun(ctx context.Context, src consoleReportSource, runs consoleRunSource, person TaskRequester, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
	unavailable := lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read this run; try again"}
	// One answer for a run that isn't there and one the asker may not read,
	// so the op tells no one which runs exist.
	notFound := lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound, Message: "no such run you may read"}
	var bucket string
	var visible func(*ScheduledReport, TaskRequester, string) bool
	switch ask.Channel {
	case lib.ConsoleReadScheduled:
		bucket, visible = lib.ScheduledReportsBucket, scheduledReportVisible
	case lib.ConsoleReadAlerts:
		bucket, visible = lib.EventReportsBucket, eventReportVisible
	default:
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask names no report channel"}
	}
	if !consoleKeyToken(ask.JobKey) || !consoleKeyToken(ask.TaskID) {
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask names no run"}
	}
	start, ok := parseConsoleRunCursor(ask.Before)
	if !ok {
		// A cursor the gateway didn't write is refused, never read as the
		// first page: the console would show the run's start again as if it
		// were the rest.
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask's page cursor is not one this gateway wrote"}
	}
	rec, err := src.Report(ctx, bucket, scheduledReportKey(ask.JobKey, ask.TaskID))
	if err != nil {
		return unavailable
	}
	if rec == nil || rec.TaskID != ask.TaskID || !visible(rec, person, src.ExplicitTier(person)) {
		return notFound
	}
	run := &lib.ConsoleRun{TaskID: rec.TaskID, State: string(rec.State)}
	if rec.Profile == "" {
		// A record that names no addressee can't be read back from TASKS.
		run.Expired = true
		return lib.ConsoleReadAnswer{Run: run}
	}
	task, events, err := runs.RunEvents(ctx, rec.Profile, rec.TaskID)
	if isTaskNotFound(err) {
		run.Expired = true
		return lib.ConsoleReadAnswer{Run: run}
	}
	if err != nil {
		return unavailable
	}
	if task != nil && consoleRunState(task.State) {
		// Only a state the protocol names: the fold copies an executor's
		// status as it came, and the page bound doesn't cover this field.
		run.State = string(task.State)
	}
	steps := consoleRunSteps(events)
	if start > len(steps) {
		// TASKS dropped the run's oldest events since the last page was read
		// (only a cursor this gateway wrote gets here): there is nothing past
		// where that page ended, and the run reads as ended.
		start = len(steps)
	}
	page, next := consoleRunPage(steps, start)
	run.Steps = page
	ans := lib.ConsoleReadAnswer{Run: run}
	if next > 0 {
		ans.More, ans.Next = true, consoleRunCursor(next)
	}
	return ans
}

// consoleRunSteps is a run's steps in the order its executor published them,
// up to its final event (the fold's cutoff), each scrubbed and bounded.
func consoleRunSteps(events []*lib.Envelope) []lib.ConsoleStep {
	var out []lib.ConsoleStep
	for _, env := range events {
		if env == nil {
			continue
		}
		switch env.Kind {
		case lib.KindStatusUpdate:
			var s lib.StatusUpdate
			if json.Unmarshal(env.Payload, &s) == nil && s.Final {
				return out
			}
		case lib.KindArtifactUpdate:
			var a lib.ArtifactUpdate
			if json.Unmarshal(env.Payload, &a) != nil {
				continue
			}
			for _, p := range a.Artifact.Parts {
				if step, ok := consoleStepOf(a.Artifact.Name, p); ok {
					step.At = env.TS
					out = append(out, step)
				}
			}
		}
	}
	return out
}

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

// consoleRunPage is the steps from start that fit one page, and the index of
// the first step left out (0 when none is).
func consoleRunPage(steps []lib.ConsoleStep, start int) ([]lib.ConsoleStep, int) {
	bytes := 0
	for i := start; i < len(steps); i++ {
		size := len(steps[i].Text) + len(steps[i].Tool)
		if i-start == lib.ConsoleReadRunStepMax || (i > start && bytes+size > lib.ConsoleReadRunPageBytes) {
			return steps[start:i], i
		}
		bytes += size
	}
	return steps[start:], 0
}

// consoleRunState reports whether s is a state the A2A protocol names.
func consoleRunState(s lib.TaskState) bool {
	switch s {
	case lib.StateSubmitted, lib.StateWorking, lib.StateInputRequired, lib.StateCompleted,
		lib.StateFailed, lib.StateCanceled, lib.StateRejected, lib.StateAuthRequired:
		return true
	}
	return false
}

// consoleRunCursor is the page cursor for step index n.
func consoleRunCursor(n int) string { return lib.ConsoleRunCursorPrefix + strconv.Itoa(n) }

// parseConsoleRunCursor reads a cursor consoleRunCursor wrote; "" is the
// first page. A leading zero, a sign, zero, or anything that isn't a
// decimal index is not one it wrote.
func parseConsoleRunCursor(before string) (int, bool) {
	if before == "" {
		return 0, true
	}
	digits, ok := strings.CutPrefix(before, lib.ConsoleRunCursorPrefix)
	if !ok || digits == "" || digits[0] == '0' || len(digits) > 9 {
		return 0, false
	}
	for _, c := range digits {
		if c < '0' || c > '9' {
			return 0, false
		}
	}
	n, err := strconv.Atoi(digits)
	return n, err == nil && n > 0
}

// consoleKeyToken reports whether s can be one token of a report record's
// key: the characters a JetStream KV key takes, without its '.' separator,
// so a name the bucket would refuse is malformed here, not a failed read.
func consoleKeyToken(s string) bool {
	if s == "" || len(s) > 256 {
		return false
	}
	for _, c := range s {
		switch {
		case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9', c == '-', c == '_', c == '=', c == '/':
		default:
			return false
		}
	}
	return true
}

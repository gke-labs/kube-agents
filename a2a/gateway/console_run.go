package gateway

import (
	"context"
	"encoding/json"
	"regexp"
	"strconv"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The console's run op (#10222): one unattended run's steps, for the post a
// report page listed. The ask names the run as the page did, by channel, job
// key and task id; the gateway reads the run's report record, applies the
// rule the page applied to it (consoleReports), and reads the run's events
// from TASKS at the addressee the record names. The asker never names a
// subject. What comes back is what the run's executor published of the
// model's progress prose and each tool call's tool and title, in the order
// published; never its thinking, and nothing else of an activity entry (an input shape, a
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
// path doesn't take, on purpose: the steps carry the model's prose and its
// commands, more than the report does.
//
// A run TASKS no longer holds is read from the record the gateway kept of it
// at its end (run_steps.go, #10231), under the report's key, in the run steps
// bucket of the report's channel. The record's steps are scrubbed again on
// the way out as TASKS' are, its cursors index its kept steps, which don't
// change, and its result comes on the first page. A record that isn't there
// (a run from before the release, a write that failed, a bucket an older
// operator never made), that can't be read, or that isn't a valid record for
// the asked task answers expired as before: the record never fails the op.
// The report's visibility rule is applied first, the same for every answer.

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

// consoleRun answers the run op for person.
func consoleRun(ctx context.Context, src consoleReportSource, runs consoleRunSource, person TaskRequester, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
	unavailable := lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read this run; try again"}
	// One answer for a run that isn't there and one the asker may not read,
	// so the op tells no one which runs exist.
	notFound := lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound, Message: "no such run you may read"}
	var bucket, kept string
	var visible func(*ScheduledReport, TaskRequester, string) bool
	switch ask.Channel {
	// kept is the bucket runStepsBucket writes the channel's runs to:
	// #scheduled lists only a schedule's own runs (scheduledReportVisible),
	// whose conversation is a schedule's, and #alerts lists EVENT_REPORTS,
	// written only for an event trigger's conversation (recordsEventRun,
	// alertChatRun). A channel never reads the other's bucket.
	case lib.ConsoleReadScheduled:
		bucket, visible = lib.ScheduledReportsBucket, scheduledReportVisible
		kept = lib.ScheduledRunStepsBucket
	case lib.ConsoleReadAlerts:
		bucket, visible = lib.EventReportsBucket, eventReportVisible
		kept = lib.EventRunStepsBucket
	default:
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask names no report channel"}
	}
	if !consoleKeyToken(ask.JobKey) || !consoleKeyToken(ask.TaskID) {
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask names no run"}
	}
	start, keptCursor, ok := parseConsoleRunCursor(ask.Before)
	if !ok {
		// A cursor the gateway didn't write is refused, never read as the
		// first page: the console would show the run's start again as if it
		// were the rest.
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask's page cursor is not one this gateway wrote"}
	}
	key := scheduledReportKey(ask.JobKey, ask.TaskID)
	rec, err := src.Report(ctx, bucket, key)
	if err != nil {
		return unavailable
	}
	if rec == nil || rec.TaskID != ask.TaskID || !visible(rec, person, src.ExplicitTier(person)) {
		return notFound
	}
	run := &lib.ConsoleRun{TaskID: rec.TaskID, State: string(rec.State)}
	// fromKept answers from the run's kept record, when there is a valid
	// one.
	fromKept := func() (lib.ConsoleReadAnswer, bool) {
		stored, ok := keptRunRecord(ctx, src, kept, key, rec.TaskID)
		if !ok {
			return lib.ConsoleReadAnswer{}, false
		}
		// A TASKS cursor (the run was let go between two pages) counts
		// other steps: the kept run starts over, from its first page, so
		// its result and its gap are sent.
		from := start
		if !keptCursor && ask.Before != "" {
			from = 0
			// The console appends pages: it must redraw this run from here.
			run.Restarted = true
		}
		return keptRunAnswer(run, stored, from, from == 0), true
	}
	// gone answers a run TASKS has nothing for: from its kept record, else
	// expired.
	gone := func() lib.ConsoleReadAnswer {
		if ans, ok := fromKept(); ok {
			return ans
		}
		run.Expired = true
		return lib.ConsoleReadAnswer{Run: run}
	}
	if rec.Profile == "" {
		// A record that names no addressee can't be read back from TASKS.
		return gone()
	}
	task, events, err := runs.RunEvents(ctx, rec.Profile, rec.TaskID)
	if isTaskNotFound(err) {
		return gone()
	}
	if err != nil {
		return unavailable
	}
	if task != nil && task.SubmittedMissing {
		// TASKS has lost the run's first events (its per-subject limit
		// drops the oldest): the kept record, whose cut says where steps
		// are missing, is the better answer when there is one. With none
		// (the run still going, or its write failed) TASKS' partial run
		// is the answer, as before, with no gap marked.
		if ans, ok := fromKept(); ok {
			return ans
		}
	}
	if keptCursor {
		// A kept run's cursor counts its kept steps, not TASKS' (a record
		// written, and TASKS still holding the run on another replica's
		// read, say): the run starts over from its first page, and the
		// console, which appends pages, is told to redraw it.
		start = 0
		run.Restarted = true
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

// keptRunRecord is the run's kept record from bucket, when there is one and
// it is valid for taskID; ok is false for every other case, a failed read
// included (the source logs it), so the caller answers expired.
func keptRunRecord(ctx context.Context, src consoleReportSource, bucket, key, taskID string) (lib.ConsoleRunRecord, bool) {
	stored, err := src.RunSteps(ctx, bucket, key)
	if err != nil || stored == nil || !validRunRecord(stored, taskID) {
		return lib.ConsoleRunRecord{}, false
	}
	return *stored, true
}

// validRunRecord reports whether r is a record this build reads, of taskID:
// its version, its task, a result no longer than the writer keeps, steps of
// the kinds the run op sends, and a gap inside the kept steps. Cut > 0 is
// what says there is a gap; CutAt is 0 when omitted, and is not read
// without Cut.
func validRunRecord(r *lib.ConsoleRunRecord, taskID string) bool {
	if r.V != lib.ConsoleRunRecordVersion || r.TaskID != taskID || len(r.Result) > runStepsResultMax {
		return false
	}
	if r.Cut < 0 || r.CutAt < 0 || r.CutAt > len(r.Steps) {
		return false
	}
	for _, s := range r.Steps {
		if s.Kind != lib.ConsoleStepProgress && s.Kind != lib.ConsoleStepTool {
			return false
		}
	}
	return true
}

// keptRunAnswer is the page from start of a run read from its kept record r.
// Each step is scrubbed again, as consoleStepOf scrubs one from TASKS, and
// the result too. The first page carries the result and leaves its bytes
// out of the page's bound, so it still fits one bus message; NotKept rides
// on the one page that covers the gap (keptRunGapOn).
func keptRunAnswer(run *lib.ConsoleRun, r lib.ConsoleRunRecord, start int, first bool) lib.ConsoleReadAnswer {
	if consoleRunState(lib.TaskState(r.State)) {
		run.State = r.State
	}
	steps := make([]lib.ConsoleStep, len(r.Steps))
	for i, s := range r.Steps {
		step := lib.ConsoleStep{Kind: s.Kind, At: s.At}
		step.Tool, _ = consoleStepText(s.Tool)
		step.Text, step.Truncated = consoleStepText(s.Text)
		step.Truncated = step.Truncated || s.Truncated
		steps[i] = step
	}
	budget := lib.ConsoleReadRunPageBytes
	if first && r.Result != "" {
		run.Result = keptRunResult(scrubRunResult(r.Result).text)
		budget -= len(run.Result)
	}
	// The kept steps don't change, so a cursor past their end is one this
	// gateway didn't write for this run; it reads as the end, as for TASKS.
	start = min(start, len(steps))
	page, next := consoleRunPageWithin(steps, start, budget)
	run.Steps = page
	if r.Cut > 0 && keptRunGapOn(r.CutAt, start, len(page), len(steps), first) {
		run.NotKept = &lib.ConsoleRunGap{At: r.CutAt, Count: r.Cut}
	}
	ans := lib.ConsoleReadAnswer{Run: run}
	if next > 0 {
		ans.More, ans.Next = true, keptRunCursor(next)
	}
	return ans
}

// keptRunCutNote matches the note cutRunResult ends a cut result with.
var keptRunCutNote = regexp.MustCompile(`\n\n\[result cut: \d+ bytes not kept\]$`)

// keptRunResult is a kept result as scrubbed again, at most
// runStepsResultMax: a scrub that grew it past the bound cuts it there with
// no second note, keeping the writer's note when the stored result has one.
func keptRunResult(result string) string {
	if len(result) <= runStepsResultMax {
		return result
	}
	note := keptRunCutNote.FindString(result)
	body := result[:len(result)-len(note)]
	return body[:runeStart(body, runStepsResultMax-len(note))] + note
}

// keptRunGapOn reports whether the page of n steps from start, of a run
// with total kept steps, is the one the gap at at belongs to: half-open, so
// a gap on a page boundary belongs to the page starting there, and a gap
// after the last kept step to the last page (the only one when there are
// no kept steps). first says the page was asked for as the first, not
// reached by a cursor: an empty page reached by a cursor past the end is
// none's, even when start was clamped to 0 because there are no kept steps,
// since the gap was sent on the first page or the last one that had steps
// (#11189).
func keptRunGapOn(at, start, n, total int, first bool) bool {
	if at == total {
		return start+n == total && (n > 0 || first)
	}
	return start <= at && at < start+n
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

// consoleRunPage is the steps from start that fit one page, and the index of
// the first step left out (0 when none is).
func consoleRunPage(steps []lib.ConsoleStep, start int) ([]lib.ConsoleStep, int) {
	return consoleRunPageWithin(steps, start, lib.ConsoleReadRunPageBytes)
}

// consoleRunPageWithin is consoleRunPage with budget bytes of step text in
// place of the page's whole bound, for a page that carries other text. A
// page always holds its first step.
func consoleRunPageWithin(steps []lib.ConsoleStep, start, budget int) ([]lib.ConsoleStep, int) {
	bytes := 0
	for i := start; i < len(steps); i++ {
		size := len(steps[i].Text) + len(steps[i].Tool)
		if i-start == lib.ConsoleReadRunStepMax || (i > start && bytes+size > budget) {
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

// consoleRunCursor is the page cursor for step index n of a run read from
// TASKS, and keptRunCursor of one read from its kept record.
func consoleRunCursor(n int) string { return lib.ConsoleRunCursorPrefix + strconv.Itoa(n) }
func keptRunCursor(n int) string    { return lib.ConsoleRunKeptCursorPrefix + strconv.Itoa(n) }

// parseConsoleRunCursor reads a cursor consoleRunCursor or keptRunCursor
// wrote, and says which (kept); "" is the first page. A leading zero, a
// sign, zero, or anything that isn't a decimal index is not one it wrote.
func parseConsoleRunCursor(before string) (n int, kept bool, ok bool) {
	if before == "" {
		return 0, false, true
	}
	digits, ok := strings.CutPrefix(before, lib.ConsoleRunCursorPrefix)
	if !ok {
		if digits, ok = strings.CutPrefix(before, lib.ConsoleRunKeptCursorPrefix); !ok {
			return 0, false, false
		}
		kept = true
	}
	if digits == "" || digits[0] == '0' || len(digits) > 9 {
		return 0, false, false
	}
	for _, c := range digits {
		if c < '0' || c > '9' {
			return 0, false, false
		}
	}
	n, err := strconv.Atoi(digits)
	return n, kept, err == nil && n > 0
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

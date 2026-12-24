package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A run's steps, kept as long as its report (#10231). TASKS keeps a task's
// events for 72 hours, and a schedule's report for 90 days, so the console's
// run op would answer expired for most of a report's life. At the terminal
// that settles a run's report, the gateway reads the run's events once,
// builds the steps the run op would show (consoleRunSteps, the same scrub and
// cut), adds the task's result, and writes that record under the report's
// own key to SCHEDULED_RUN_STEPS, or EVENT_RUN_STEPS for an event trigger's
// run (the bucket its report's channel reads: #alerts for EVENT_REPORTS).
// The gateway is the only writer.
//
// The model's thinking is never kept: consoleStepOf has no case for it, and
// a thinking step is dropped here as well in case one ever has. Nothing of
// an activity entry but its tool and title is kept.
//
// The write is off the terminal's path: a goroutine on its own budget, so it
// never delays the report, its post or the ack. Nothing waits on the record,
// so it is best effort: a missing bucket (an older operator), a refused
// grant (a bus server not rolled onto it yet), a full bucket (discard=new),
// a timeout or a run TASKS no longer holds is logged once and counted on
// run_steps_write_failures_total, and the report is untouched. The write is
// a create: a terminal that settles twice meets its own record and stops.

const (
	// runStepsBudget bounds a record's whole write: the read of TASKS, the
	// build and the put.
	runStepsBudget = 5 * time.Second
	// runStepsBytesMax bounds a record's steps, measured as each step's
	// encoded JSON: the run op's page bound, so a stored run is never more
	// than a page or two of a live one.
	runStepsBytesMax = lib.ConsoleReadRunPageBytes
	// runStepsResultMax bounds the result text kept beside the steps; the
	// report's own copy is cut at scheduledTextMax.
	runStepsResultMax = 96 << 10
	// runStepsValueMax is the buckets' max value size, as the operator's
	// provision script makes them (kv add --max-value-size=262144); a
	// record's encoded size stays below it.
	runStepsValueMax = 262144
	// runStepsEncodedMax is the most a record's encoded JSON may be. The
	// server refuses a message whose payload is over the max value less
	// its headers, and the create carries a Nats-Expected-Last-Subject-
	// Sequence header (about 50 bytes; a 262084-byte value lands, 262104
	// is refused), so a record keeps 1 KiB of room for them.
	runStepsEncodedMax = runStepsValueMax - 1<<10
	// runStepsScrubMax bounds the result text the scrub reads, so a huge
	// result can't spend the write's budget in the scrub, which takes no
	// context; runStepsScrubTail is what is dropped off the end of a result
	// cut there, where the cut may have split a credential the scrub then
	// did not know by its shape.
	runStepsScrubMax  = 256 << 10
	runStepsScrubTail = 4 << 10
	// runStepsResultCutNote ends a result cut for the record.
	runStepsResultCutNote = "\n\n[result cut: %d bytes not kept]"
)

// run_steps_write_failures_total reasons.
const (
	runStepsFailTasks    = "tasks_read"
	runStepsFailBucket   = "missing_bucket"
	runStepsFailRefused  = "refused"
	runStepsFailFull     = "full"
	runStepsFailTimeout  = "timeout"
	runStepsFailTooLarge = "too_large"
	runStepsFailOther    = "other"
)

var metricsRunStepsReasons = []string{runStepsFailTasks, runStepsFailBucket, runStepsFailRefused, runStepsFailFull, runStepsFailTimeout, runStepsFailTooLarge, runStepsFailOther}

// keepsRunSteps reports whether a run's end writes its steps: exactly the
// runs whose end writes a report record, by deliverScheduledReport or by
// recordEventReport, and so never a child or a run the gateway canceled.
func keepsRunSteps(rec *SessionRecord, ref TaskRef, muted bool) bool {
	return (deliversRunReport(rec, ref) || recordsEventRun(rec, ref, muted)) && ref.Role != taskRoleChild && !muted
}

// runStepsBucket is the bucket a run's steps go to: the event one for an
// event trigger's run, whose report #alerts lists, else the schedules' one.
func runStepsBucket(rec *SessionRecord) string {
	if isEventConversation(rec.Key) {
		return lib.EventRunStepsBucket
	}
	return lib.ScheduledRunStepsBucket
}

// runStepsJob is one record to write, everything it needs read off the
// session record at the terminal, which the goroutine never touches.
type runStepsJob struct {
	bucket, key, addressee, taskID string
	state                          lib.TaskState
	result                         string
	correlation                    string
}

// recordRunSteps starts the write of a run's steps record, off the
// terminal's path. result is the task's result as the terminal read it; ""
// is filled from the fold.
func (g *Gateway) recordRunSteps(rec *SessionRecord, ref TaskRef, taskID string, s lib.StatusUpdate, result string) {
	job := runStepsJob{
		bucket:      runStepsBucket(rec),
		key:         scheduledReportKey(scheduledRunJobKey(rec, taskID), taskID),
		addressee:   rec.AddresseeFor(taskID),
		taskID:      taskID,
		state:       s.Status.State,
		result:      result,
		correlation: ref.CorrelationID,
	}
	done := g.runSteps.start()
	go func() {
		defer done()
		ctx, cancel := context.WithTimeout(context.Background(), runStepsBudget)
		defer cancel()
		g.writeRunSteps(ctx, job)
	}()
}

// runStepsWrites counts the run steps writes in flight for a stop to wait
// for. A write that starts once the stop has begun (a terminal rendered
// past the relay's drain, or the heal's) runs uncounted, on its budget
// alone: a WaitGroup can't take an Add from zero while it is waited on.
type runStepsWrites struct {
	mu       sync.Mutex
	stopping bool
	wg       sync.WaitGroup
}

// start counts one write, and returns what ends it.
func (w *runStepsWrites) start() (done func()) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.stopping {
		return func() {}
	}
	w.wg.Add(1)
	return w.wg.Done
}

// stop waits up to timeout for the writes counted; none is counted after.
func (w *runStepsWrites) stop(timeout time.Duration) {
	w.mu.Lock()
	w.stopping = true
	w.mu.Unlock()
	idle := make(chan struct{})
	go func() {
		w.wg.Wait()
		close(idle)
	}()
	select {
	case <-idle:
	case <-time.After(timeout):
	}
}

// abandon counts no write after it and waits for none.
func (w *runStepsWrites) abandon() {
	w.mu.Lock()
	w.stopping = true
	w.mu.Unlock()
}

// stopRunSteps is a stop's wait on the run steps writes, for a run that
// ended with cause: up to drain, or none on a lost lease (a gave-up bus
// included), whose step-down has one drain's time and whose writes the
// next holder doesn't need. Each is a create on its own budget, so one
// still running past the stop lands or fails alone.
func (g *Gateway) stopRunSteps(cause error, drain time.Duration) {
	if errors.Is(cause, ErrLeadershipLost) {
		g.runSteps.abandon()
		return
	}
	g.runSteps.stop(drain)
}

// wait waits for the writes counted, for a test.
func (w *runStepsWrites) wait() { w.wg.Wait() }

// writeRunSteps reads the run's events, builds its record and creates it.
func (g *Gateway) writeRunSteps(ctx context.Context, job runStepsJob) {
	fail := func(reason string, err error) {
		g.metrics.runStepsWriteFailed(reason)
		g.log.Warn("run steps not recorded", "bucket", job.bucket, "key", job.key, lib.LogKeyTask, job.taskID, correlationAttr(job.correlation), "reason", reason, "err", err)
	}
	read := g.runStepsEvents
	if read == nil {
		read = g.client.TasksGetEvents
	}
	task, events, err := read(ctx, job.addressee, job.taskID)
	if err != nil {
		reason := runStepsFailTasks
		if ctx.Err() != nil {
			reason = runStepsFailTimeout
		}
		fail(reason, err)
		return
	}
	// The task's result only: a failed run's reason stays on its report.
	result := job.result
	if result == "" && task != nil {
		if art := task.Artifact(lib.ArtifactResult); art != nil {
			result = joinTextParts(art.Parts)
		}
	}
	rec, full := buildRunSteps(job.taskID, job.state, events, result)
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		fail(runStepsFailTooLarge, err)
		return
	}
	// A grant the bus's nats.conf lacks (a gateway rolled ahead of its
	// operator) is refused asynchronously: the request gets no answer and
	// would wait out the budget. The connection's async error says which
	// subject was denied, so a denial of this write's ends it at once.
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	remove := g.client.OnAsyncError(func(err error) {
		if runStepsDenied(err, job.bucket, job.key) {
			cancel(errRunStepsRefused)
		}
	})
	defer remove()
	kv, err := g.client.KV(ctx, job.bucket)
	if err == nil {
		_, err = kv.Create(ctx, job.key, data)
	}
	if err != nil && errors.Is(context.Cause(ctx), errRunStepsRefused) {
		err = fmt.Errorf("%w: %w", errRunStepsRefused, err)
	}
	switch {
	case err == nil:
	case errors.Is(err, jetstream.ErrKeyExists):
		// The run's end settled twice: its record is already written.
		g.log.Debug("run steps already recorded", "bucket", job.bucket, "key", job.key, lib.LogKeyTask, job.taskID, correlationAttr(job.correlation))
	default:
		fail(runStepsFailReason(ctx, err), err)
	}
}

// errRunStepsRefused is a write the server refused the gateway's grant for.
var errRunStepsRefused = errors.New("the bus refused the gateway's grant on the run steps bucket")

// runStepsDenied reports whether err, an async connection error, is the
// server denying a publish this write makes: the bucket's stream info, or
// the create on its key. nats.go hands it with the server's text alone,
// Permissions Violation for Publish to "<subject>".
func runStepsDenied(err error, bucket, key string) bool {
	if err == nil {
		return false
	}
	text := strings.ToLower(err.Error())
	if !errors.Is(err, nats.ErrPermissionViolation) && !strings.Contains(text, "permissions violation") {
		return false
	}
	for _, subject := range []string{"$JS.API.STREAM.INFO.KV_" + bucket, "$KV." + bucket + "." + key} {
		if strings.Contains(text, strings.ToLower("publish to \""+subject+"\"")) {
			return true
		}
	}
	return false
}

// runStepsFailReason is a failed bucket bind or create's metric reason.
func runStepsFailReason(ctx context.Context, err error) string {
	msg := err.Error()
	switch {
	case errors.Is(err, errRunStepsRefused):
		return runStepsFailRefused
	case errors.Is(err, jetstream.ErrBucketNotFound) || errors.Is(err, jetstream.ErrStreamNotFound):
		return runStepsFailBucket
	// A refusal that comes back on the request itself, by its text.
	case errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(msg, "permissions violation") || strings.Contains(msg, "authorization violation"):
		return runStepsFailRefused
	case strings.Contains(msg, "maximum bytes") || strings.Contains(msg, "maximum messages") || strings.Contains(msg, "resource limits exceeded"):
		return runStepsFailFull
	case strings.Contains(msg, "maximum payload") || strings.Contains(msg, "message size exceeds"):
		return runStepsFailTooLarge
	case ctx.Err() != nil || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, nats.ErrTimeout):
		return runStepsFailTimeout
	}
	return runStepsFailOther
}

// buildRunSteps is the record of a run: its steps as the run op builds them,
// thinking left out, bounded to runStepsBytesMax by keeping the first and
// the last ones; and its result, scrubbed by the same shape rules and cut at
// runStepsResultMax. full is the scrubbed result before its cut.
func buildRunSteps(taskID string, state lib.TaskState, events []*lib.Envelope, result string) (rec lib.ConsoleRunRecord, full runResult) {
	rec = lib.ConsoleRunRecord{V: lib.ConsoleRunRecordVersion, TaskID: taskID, State: string(state)}
	rec.Steps, rec.Cut, rec.CutAt = boundRunSteps(withoutThinking(consoleRunSteps(events)), runStepsBytesMax)
	full = scrubRunResult(result)
	rec.Result = cutRunResult(full, runStepsResultMax)
	return rec, full
}

// withoutThinking is steps without a thinking step: consoleStepOf makes
// none, and a record never keeps one if it ever does.
func withoutThinking(steps []lib.ConsoleStep) []lib.ConsoleStep {
	var out []lib.ConsoleStep
	for _, step := range steps {
		if step.Kind != lib.ConsoleStepThinking {
			out = append(out, step)
		}
	}
	return out
}

// runStepSize is one step's share of the encoded record: its JSON and a
// separator.
func runStepSize(s lib.ConsoleStep) int {
	b, err := json.Marshal(s)
	if err != nil {
		return 0
	}
	return len(b) + 1
}

// boundRunSteps keeps the steps that fit limit bytes: all of them when they
// fit, else the first ones up to half of it and the last ones in the rest,
// with the count dropped between them and the index in the kept steps where
// they were (0 when none was dropped).
func boundRunSteps(steps []lib.ConsoleStep, limit int) (kept []lib.ConsoleStep, cut, cutAt int) {
	sizes := make([]int, len(steps))
	total := 0
	for i, s := range steps {
		sizes[i] = runStepSize(s)
		total += sizes[i]
	}
	if total <= limit {
		return steps, 0, 0
	}
	head, used := 0, 0
	for head < len(steps) && used+sizes[head] <= limit/2 {
		used += sizes[head]
		head++
	}
	tail := len(steps)
	for tail > head && used+sizes[tail-1] <= limit {
		tail--
		used += sizes[tail]
	}
	kept = append(append(make([]lib.ConsoleStep, 0, head+len(steps)-tail), steps[:head]...), steps[tail:]...)
	return kept, tail - head, head
}

// scrubRunResult is result by the answer scrub's shape rules, as a step's
// text is (consoleStepText). A result longer than runStepsScrubMax is cut
// there first, and runStepsScrubTail more is dropped from the scrubbed end.
// Either way far more is left than the record keeps.
func scrubRunResult(result string) runResult {
	if len(result) <= runStepsScrubMax {
		return runResult{text: answerscrub.ScrubInline(result)}
	}
	read := runeStart(result, runStepsScrubMax)
	scrubbed := answerscrub.ScrubInline(result[:read])
	end := runeStart(scrubbed, max(len(scrubbed)-runStepsScrubTail, 0))
	return runResult{text: scrubbed[:end], dropped: len(result) - read + len(scrubbed) - end}
}

// runResult is a result as scrubbed, and the bytes dropped from its end
// before and after the scrub (scrubRunResult), which a cut note counts.
type runResult struct {
	text    string
	dropped int
}

// runeStart is the largest index at most n that starts a rune in s.
func runeStart(s string, n int) int {
	if n >= len(s) {
		return len(s)
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return n
}

// cutRunResult cuts r's text to limit bytes at a rune boundary, the note
// included, and says how much of the result was cut, what the scrub's read
// dropped included.
func cutRunResult(r runResult, limit int) string {
	text := r.text
	if len(text) <= limit && r.dropped == 0 {
		return text
	}
	total := len(text) + r.dropped
	end := runeStart(text, max(min(limit-len(fmt.Sprintf(runStepsResultCutNote, total)), len(text)), 0))
	return text[:end] + fmt.Sprintf(runStepsResultCutNote, total-end)
}

// encodeRunSteps is rec's stored JSON, at most runStepsEncodedMax: when the
// escaping took it over, the result (full, before any cut) is cut further
// first, then steps are dropped at the gap, counted in Cut from CutAt.
func encodeRunSteps(rec lib.ConsoleRunRecord, full runResult) ([]byte, error) {
	for {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		// '<', '>' and '&' would grow six-fold, as for a report.
		enc.SetEscapeHTML(false)
		if err := enc.Encode(rec); err != nil {
			return nil, err
		}
		data := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
		over := len(data) - runStepsEncodedMax
		if over <= 0 {
			return data, nil
		}
		switch {
		case rec.Result != "":
			// Keep the share of the result's text that its encoding,
			// less the excess and the note's room, leaves: escaping
			// grows some text more than other, so a pass may leave it
			// still over, and the next cuts again, shorter each time.
			enc, _ := json.Marshal(rec.Result)
			budget := len(enc) - over - len(runStepsResultCutNote) - 16
			if budget <= 0 {
				rec.Result = ""
				continue
			}
			keep := min(len(rec.Result)*budget/len(enc), len(rec.Result)-1)
			rec.Result = cutRunResult(full, keep)
		case len(rec.Steps) > 0:
			// At the gap boundRunSteps left (the middle when it left none),
			// from the longer side, so the cut stays one run at CutAt and
			// the first and the last steps stay. One step encodes far
			// below the max, so the first part never empties here.
			if rec.Cut == 0 {
				rec.CutAt = len(rec.Steps) / 2
			}
			drop := rec.CutAt
			if drop == len(rec.Steps) || (rec.CutAt > len(rec.Steps)-rec.CutAt && rec.CutAt > 1) {
				drop = rec.CutAt - 1
				rec.CutAt--
			}
			rec.Steps = append(rec.Steps[:drop:drop], rec.Steps[drop+1:]...)
			rec.Cut++
		default:
			return nil, fmt.Errorf("run steps record is %d bytes with no steps or result", len(data))
		}
	}
}

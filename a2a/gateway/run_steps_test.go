package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// readRunSteps is the run's steps record in bucket, nil when there is none.
func readRunSteps(t *testing.T, r *rig, bucket, jobKey, taskID string) *lib.ConsoleRunRecord {
	t.Helper()
	kv, err := r.client.KV(context.Background(), bucket)
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.Get(context.Background(), scheduledReportKey(jobKey, taskID))
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	var rec lib.ConsoleRunRecord
	if err := json.Unmarshal(e.Value(), &rec); err != nil {
		t.Fatal(err)
	}
	return &rec
}

// runStepsActivity is a hermes-bridge activity entry with everything it may
// carry; only the tool and the title may be kept.
func runStepsActivity(tool, title string) map[string]string {
	return map[string]string{
		"tool": tool, "title": title,
		"input": "INPUT-SHAPE-xyz", "result": "RESULT-PREVIEW-xyz", "error": "ERROR-PREVIEW-xyz", "callId": "CALL-ID-xyz",
	}
}

// runWithSteps submits s from source, publishes the run's steps, and ends it
// with result. It returns the run's task id.
func runWithSteps(t *testing.T, tr *triggerRig, source string, s lib.TriggerSubmit, result string, steps ...runItem) string {
	t.Helper()
	reply := tr.submit(t, source, s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	exec := tr.execFor(t, &origin, s.Profile)
	for i, it := range steps {
		part := lib.Part{Kind: "text", Text: it.text}
		if it.data != nil {
			b, _ := json.Marshal(it.data)
			part = lib.Part{Kind: "data", Data: b}
		}
		if err := exec.PublishArtifact(context.Background(), lib.Artifact{ArtifactID: fmt.Sprintf("s-%d", i), Name: it.artifact, Parts: []lib.Part{part}}); err != nil {
			t.Fatal(err)
		}
	}
	completeTask(t, exec, result)
	return reply.TaskID
}

// A schedule's finished run keeps its steps in SCHEDULED_RUN_STEPS under its
// report's key: progress and each tool call's tool and title in order, the
// task's result, and never the model's thinking or anything else of an
// activity entry. Nothing goes to EVENT_RUN_STEPS.
func TestAScheduledRunKeepsItsStepsBesideItsReport(t *testing.T) {
	tr := startTriggerRig(t, nil)
	taskID := runWithSteps(t, tr, "schedule", goodScheduleSubmit(), "Two findings.",
		runItem{artifact: lib.ArtifactThinking, text: "THINKING-xyz about the pods"},
		runItem{artifact: lib.ArtifactActivity, data: runStepsActivity("kubectl", "kubectl get pods -A")},
		runItem{artifact: lib.ArtifactProgress, text: "3 pods are pending"},
	)
	waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the report", func(*ScheduledReport) bool { return true })
	var rec *lib.ConsoleRunRecord
	waitFor(t, "the steps record", func() bool {
		rec = readRunSteps(t, tr.rig, lib.ScheduledRunStepsBucket, "compliance-audit", taskID)
		return rec != nil
	})
	if rec.V != 1 || rec.TaskID != taskID || rec.State != string(lib.StateCompleted) || rec.Cut != 0 || rec.Result != "Two findings." {
		t.Fatalf("record = %+v", rec)
	}
	got := stepKinds(&lib.ConsoleRun{Steps: rec.Steps})
	if want := "tool:kubectl:kubectl get pods -A | progress::3 pods are pending"; got != want {
		t.Fatalf("steps = %q, want %q", got, want)
	}
	if readRunSteps(t, tr.rig, lib.EventRunStepsBucket, "compliance-audit", taskID) != nil {
		t.Fatal("a schedule's steps reached EVENT_RUN_STEPS")
	}
	tr.g.runSteps.wait()
	if v := counterValue(t, tr.g.metrics.runStepsFailures.WithLabelValues(runStepsFailOther)); v != 0 {
		t.Fatalf("failures counted: %v", v)
	}
}

// An event trigger's run keeps its steps in EVENT_RUN_STEPS, the bucket
// beside EVENT_REPORTS that #alerts reads.
func TestAnEventRunKeepsItsStepsInTheEventBucket(t *testing.T) {
	tr := startEventRig(t)
	taskID := runWithSteps(t, tr, "event-watcher", goodEventSubmit("k8s-event", "evt-1"), "The pod restarted twice.",
		runItem{artifact: lib.ArtifactProgress, text: "triaged"})
	var rec *lib.ConsoleRunRecord
	waitFor(t, "the steps record", func() bool {
		rec = readRunSteps(t, tr.rig, lib.EventRunStepsBucket, "k8s-event", taskID)
		return rec != nil
	})
	if len(rec.Steps) != 1 || rec.Steps[0].Text != "triaged" || rec.Result != "The pod restarted twice." {
		t.Fatalf("record = %+v", rec)
	}
	tr.g.runSteps.wait()
	if readRunSteps(t, tr.rig, lib.ScheduledRunStepsBucket, "k8s-event", taskID) != nil {
		t.Fatal("an event run's steps reached SCHEDULED_RUN_STEPS")
	}
}

// With no steps bucket (an older operator's bus, or a server not yet on the
// grant), the run's report is still written and delivered; the miss is
// counted.
func TestARunWithNoStepsBucketStillGetsItsReport(t *testing.T) {
	tr := startTriggerRig(t, nil)
	if err := tr.client.JetStream().DeleteKeyValue(context.Background(), lib.ScheduledRunStepsBucket); err != nil {
		t.Fatal(err)
	}
	taskID := runWithSteps(t, tr, "schedule", goodScheduleSubmit(), "Two findings.",
		runItem{artifact: lib.ArtifactProgress, text: "looking"})
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the report", func(*ScheduledReport) bool { return true })
	if rep.Text != "Two findings." {
		t.Fatalf("report = %+v", rep)
	}
	waitForRunEnded(t, tr)
	tr.g.runSteps.wait()
	if v := counterValue(t, tr.g.metrics.runStepsFailures.WithLabelValues(runStepsFailBucket)); v != 1 {
		t.Fatalf("missing_bucket failures = %v, want 1", v)
	}
}

// A slow read of TASKS never holds up the terminal: the report is written
// and the run's end finished while the steps write is still reading. Once it
// gives up on its budget, the miss is counted and the report is as it was.
func TestASlowStepsReadNeverDelaysTheTerminal(t *testing.T) {
	tr := startTriggerRig(t, nil)
	release := make(chan struct{})
	reading := make(chan struct{}, 1)
	tr.g.runStepsEvents = func(ctx context.Context, _, _ string) (*lib.Task, []*lib.Envelope, error) {
		reading <- struct{}{}
		select {
		case <-release:
			return nil, nil, errors.New("released")
		case <-ctx.Done():
			return nil, nil, ctx.Err()
		}
	}
	taskID := runWithSteps(t, tr, "schedule", goodScheduleSubmit(), "Two findings.")
	select {
	case <-reading:
	case <-time.After(runStepsHangGuard):
		t.Fatal("the steps write never started")
	}
	waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the report while the steps read hangs", func(*ScheduledReport) bool { return true })
	waitForRunEnded(t, tr)
	close(release)
	tr.g.runSteps.wait()
	if v := counterValue(t, tr.g.metrics.runStepsFailures.WithLabelValues(runStepsFailTasks)); v != 1 {
		t.Fatalf("tasks_read failures = %v, want 1", v)
	}
	if readRunSteps(t, tr.rig, lib.ScheduledRunStepsBucket, "compliance-audit", taskID) != nil {
		t.Fatal("a record was written from a failed read")
	}
}

// A run's end that settles twice writes its steps once: the write is a
// create, and the second meets the first and stops, uncounted.
func TestRunStepsAreWrittenOnce(t *testing.T) {
	r := startRig(t)
	events := map[string][]*lib.Envelope{
		"first":  runEvents(t, "task-0123456789abcdef", runItem{artifact: lib.ArtifactProgress, text: "first"}),
		"second": runEvents(t, "task-0123456789abcdef", runItem{artifact: lib.ArtifactProgress, text: "second"}),
	}
	which := "first"
	r.g.runStepsEvents = func(_ context.Context, _, taskID string) (*lib.Task, []*lib.Envelope, error) {
		task, err := lib.FoldTask(taskID, events[which])
		return task, events[which], err
	}
	job := runStepsJob{bucket: lib.ScheduledRunStepsBucket, key: scheduledReportKey("compliance-audit", "task-0123456789abcdef"),
		addressee: "fleet-audit", taskID: "task-0123456789abcdef", state: lib.StateCompleted, result: "First."}
	r.g.writeRunSteps(context.Background(), job)
	which, job.result = "second", "Second."
	r.g.writeRunSteps(context.Background(), job)
	rec := readRunSteps(t, r, lib.ScheduledRunStepsBucket, "compliance-audit", "task-0123456789abcdef")
	if rec == nil || rec.Result != "First." || len(rec.Steps) != 1 || rec.Steps[0].Text != "first" {
		t.Fatalf("record = %+v, want the first", rec)
	}
	for _, reason := range metricsRunStepsReasons {
		if v := counterValue(t, r.g.metrics.runStepsFailures.WithLabelValues(reason)); v != 0 {
			t.Fatalf("%s failures = %v", reason, v)
		}
	}
}

// A full bucket (discard=new) refuses the record: counted, never retried.
func TestAFullStepsBucketIsCounted(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	js := r.client.JetStream()
	if err := js.DeleteKeyValue(ctx, lib.EventRunStepsBucket); err != nil {
		t.Fatal(err)
	}
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: lib.EventRunStepsBucket, History: 1, MaxBytes: 4 << 10}); err != nil {
		t.Fatal(err)
	}
	r.g.runStepsEvents = func(_ context.Context, _, taskID string) (*lib.Task, []*lib.Envelope, error) {
		return nil, runEvents(t, taskID, runItem{artifact: lib.ArtifactProgress, text: strings.Repeat("p", 3<<10)}), nil
	}
	for i := range 3 {
		id := fmt.Sprintf("task-%016x", i)
		r.g.writeRunSteps(ctx, runStepsJob{bucket: lib.EventRunStepsBucket, key: scheduledReportKey("k8s-event", id), addressee: "platform", taskID: id, state: lib.StateCompleted})
	}
	if v := counterValue(t, r.g.metrics.runStepsFailures.WithLabelValues(runStepsFailFull)); v != 2 {
		t.Fatalf("full failures = %v, want 2", v)
	}
}

// Only a run whose end writes a report record keeps its steps: a schedule's
// run, an event trigger's run (a thread or an alert chat delivery
// included); never a child, a run the gateway canceled, or a chat turn. An
// event trigger's run goes to the event bucket.
func TestWhichRunsKeepTheirSteps(t *testing.T) {
	t.Parallel()
	schedule := &SessionRecord{Key: scheduleConversation}
	event := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-1"}
	alert := &SessionRecord{Key: "trigger:alert-webhook/alertmanager/fp-1",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "alerts"}}
	alertRef := TaskRef{Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: alertTriggerPrefix + "alertmanager"}}
	thread := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-2",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryThread, JobKey: "k8s-event"}}
	chat := &SessionRecord{Key: "gchat:spaces/AAA"}
	for _, c := range []struct {
		name   string
		rec    *SessionRecord
		ref    TaskRef
		muted  bool
		keeps  bool
		bucket string
	}{
		{"schedule", schedule, TaskRef{}, false, true, lib.ScheduledRunStepsBucket},
		{"event", event, TaskRef{}, false, true, lib.EventRunStepsBucket},
		{"alert chat delivery", alert, alertRef, false, true, lib.EventRunStepsBucket},
		{"event thread delivery", thread, TaskRef{}, false, true, lib.EventRunStepsBucket},
		{"schedule child", schedule, TaskRef{Role: taskRoleChild}, false, false, ""},
		{"event child", event, TaskRef{Role: taskRoleChild}, false, false, ""},
		{"canceled schedule", schedule, TaskRef{}, true, false, ""},
		{"canceled event", event, TaskRef{}, true, false, ""},
		{"chat turn", chat, TaskRef{}, false, false, ""},
	} {
		if got := keepsRunSteps(c.rec, c.ref, c.muted); got != c.keeps {
			t.Errorf("%s: keeps = %v, want %v", c.name, got, c.keeps)
		}
		if c.keeps {
			if got := runStepsBucket(c.rec); got != c.bucket {
				t.Errorf("%s: bucket = %s, want %s", c.name, got, c.bucket)
			}
		}
	}
	if !alertChatRun(alert, alertRef) {
		t.Fatal("the alert case is not an alert chat delivery")
	}
}

// The record holds v, taskId, state, steps, result (and cut when steps were
// dropped), and nothing of a thinking step or of an activity entry but its
// tool and title, even when a thinking step reaches the builder.
func TestTheRunStepsRecordsShape(t *testing.T) {
	t.Parallel()
	events := runEvents(t, "t-1",
		runItem{artifact: lib.ArtifactThinking, text: "THINKING-xyz"},
		runItem{artifact: lib.ArtifactActivity, data: runStepsActivity("terminal", "ls /")},
		runItem{artifact: lib.ArtifactProgress, text: "done"},
		runItem{final: true},
	)
	rec, full := buildRunSteps("t-1", lib.StateCompleted, events, "All quiet.")
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		t.Fatal(err)
	}
	var keys []string
	for k := range fields {
		keys = append(keys, k)
	}
	if len(keys) != 5 || fields["v"] == nil || fields["taskId"] == nil || fields["state"] == nil || fields["steps"] == nil || fields["result"] == nil {
		t.Fatalf("record fields = %v, want v taskId state steps result", keys)
	}
	for _, leak := range []string{"THINKING-xyz", "INPUT-SHAPE-xyz", "RESULT-PREVIEW-xyz", "ERROR-PREVIEW-xyz", "CALL-ID-xyz", "callId", lib.ConsoleStepThinking} {
		if strings.Contains(string(data), leak) {
			t.Errorf("record holds %q: %s", leak, data)
		}
	}
	if got := stepKinds(&lib.ConsoleRun{Steps: rec.Steps}); got != "tool:terminal:ls / | progress::done" {
		t.Fatalf("steps = %q", got)
	}
}

// A thinking artifact never becomes a kept step, and a thinking step that
// reaches the record's filter (from a later consoleStepOf) is dropped there.
func TestRunStepsDropAThinkingStep(t *testing.T) {
	t.Parallel()
	events := runEvents(t, "t-1", runItem{artifact: lib.ArtifactThinking, text: "THINKING-xyz"})
	if rec, _ := buildRunSteps("t-1", lib.StateCompleted, events, ""); len(rec.Steps) != 0 {
		t.Fatalf("steps = %+v", rec.Steps)
	}
	got := withoutThinking([]lib.ConsoleStep{
		{Kind: lib.ConsoleStepThinking, Text: "THINKING-xyz"},
		{Kind: lib.ConsoleStepProgress, Text: "kept"},
		{Kind: lib.ConsoleStepThinking, Text: "THINKING-abc"},
	})
	if len(got) != 1 || got[0].Text != "kept" {
		t.Fatalf("steps = %+v", got)
	}
}

// A credential shape in a step's title or tool name, or in the result, is
// scrubbed before it is kept.
func TestRunStepsAreScrubbed(t *testing.T) {
	t.Parallel()
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	const bearer = "abcdefghijklmnopqrstuvwxyz0123456789"
	const key = "sk-live-abcdefghijklmnopqrstuvwx"
	events := runEvents(t, "t-1",
		runItem{artifact: lib.ArtifactActivity, data: map[string]string{"tool": "run " + token, "title": "curl -H 'Authorization: Bearer " + bearer + "' https://x"}},
		runItem{artifact: lib.ArtifactProgress, text: "ran app --api-key=" + key},
	)
	rec, full := buildRunSteps("t-1", lib.StateCompleted, events, "the token is "+token)
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{token, bearer, key} {
		if strings.Contains(string(data), secret) {
			t.Errorf("record holds %q: %s", secret, data)
		}
	}
	if !strings.Contains(rec.Result, "[redacted]") || !strings.Contains(rec.Steps[0].Tool, "[redacted]") || !strings.Contains(rec.Steps[0].Text, "[redacted]") {
		t.Errorf("record not marked redacted: %+v", rec)
	}
}

// A long run keeps its first and last steps within the page bound and counts
// the ones dropped between them.
func TestALongRunKeepsItsFirstAndLastSteps(t *testing.T) {
	t.Parallel()
	var items []runItem
	for i := range 200 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %03d %s", i, strings.Repeat("x", 2<<10))})
	}
	rec, _ := buildRunSteps("t-1", lib.StateCompleted, runEvents(t, "t-1", items...), "")
	if rec.Cut == 0 || len(rec.Steps)+rec.Cut != 200 {
		t.Fatalf("kept %d cut %d of 200", len(rec.Steps), rec.Cut)
	}
	if !strings.HasPrefix(rec.Steps[0].Text, "step 000 ") || !strings.HasPrefix(rec.Steps[len(rec.Steps)-1].Text, "step 199 ") {
		t.Fatalf("first %.8q last %.8q", rec.Steps[0].Text, rec.Steps[len(rec.Steps)-1].Text)
	}
	size := 0
	for _, s := range rec.Steps {
		size += runStepSize(s)
	}
	if size > runStepsBytesMax {
		t.Fatalf("steps are %d bytes, over %d", size, runStepsBytesMax)
	}
	// The kept steps are a run from each end: the cut is one gap.
	for i := 1; i < len(rec.Steps); i++ {
		var a, b int
		fmt.Sscanf(rec.Steps[i-1].Text, "step %d", &a)
		fmt.Sscanf(rec.Steps[i].Text, "step %d", &b)
		if b != a+1 && b != a+1+rec.Cut {
			t.Fatalf("steps %d then %d with cut %d", a, b, rec.Cut)
		}
	}
}

// The result is cut at runStepsResultMax with a note.
func TestARunsResultIsCut(t *testing.T) {
	t.Parallel()
	rec, _ := buildRunSteps("t-1", lib.StateCompleted, nil, strings.Repeat("r", 200<<10))
	if len(rec.Result) > runStepsResultMax || !strings.Contains(rec.Result, "[result cut: ") {
		t.Fatalf("result is %d bytes, ends %q", len(rec.Result), rec.Result[len(rec.Result)-40:])
	}
	if short, _ := buildRunSteps("t-1", lib.StateCompleted, nil, "short"); short.Result != "short" {
		t.Fatalf("short result = %q", short.Result)
	}
}

// The encoded record stays under the bucket's max value when escaping grows
// it: the result is cut first, then steps.
func TestTheEncodedRunStepsRecordFitsTheBucket(t *testing.T) {
	t.Parallel()
	var items []runItem
	for i := range 200 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %03d %s", i, strings.Repeat("\"", 2<<10))})
	}
	// Control bytes encode six-fold: 96 KiB of them is far over the max.
	rec, full := buildRunSteps("t-1", lib.StateCompleted, runEvents(t, "t-1", items...), strings.Repeat("\x01", 200<<10))
	steps := len(rec.Steps)
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		t.Fatal(err)
	}
	if len(data) > runStepsEncodedMax {
		t.Fatalf("record is %d bytes", len(data))
	}
	var got lib.ConsoleRunRecord
	if err := json.Unmarshal(data, &got); err != nil {
		t.Fatal(err)
	}
	if len(got.Steps) != steps || !strings.Contains(got.Result, "[result cut: ") {
		t.Fatalf("kept %d of %d steps, result %d bytes: the result is cut before a step", len(got.Steps), steps, len(got.Result))
	}

	// With no result left to cut, steps go from the middle, counted.
	over := lib.ConsoleRunRecord{V: 1, TaskID: "t-1"}
	for i := range 100 {
		over.Steps = append(over.Steps, lib.ConsoleStep{Kind: lib.ConsoleStepProgress, Text: fmt.Sprintf("%03d%s", i, strings.Repeat("\x02", 1<<10))})
	}
	data, err = encodeRunSteps(over, runResult{})
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &got); err != nil {
		t.Fatal(err)
	}
	if len(data) > runStepsEncodedMax || got.Cut == 0 || len(got.Steps)+got.Cut != 100 ||
		!strings.HasPrefix(got.Steps[0].Text, "000") || !strings.HasPrefix(got.Steps[len(got.Steps)-1].Text, "099") {
		t.Fatalf("record %d bytes, kept %d cut %d", len(data), len(got.Steps), got.Cut)
	}
}

// A result past what the scrub reads is cut before the scrub, with the end
// where the cut may have split a credential dropped, and still kept to
// runStepsResultMax with its note.
func TestAHugeResultIsCutBeforeTheScrub(t *testing.T) {
	t.Parallel()
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	// A credential split by the scrub's cut: its first half is inside it.
	result := strings.Repeat("r", runStepsScrubMax-len(token)/2) + token + strings.Repeat("s", 1<<20)
	full := scrubRunResult(result)
	if len(full.text) > runStepsScrubMax-runStepsScrubTail || strings.Contains(full.text, token[:len(token)/2]) {
		t.Fatalf("scrubbed %d bytes; holds the split credential: %v", len(full.text), strings.Contains(full.text, token[:len(token)/2]))
	}
	if full.dropped < len(result)-runStepsScrubMax+runStepsScrubTail {
		t.Fatalf("scrubbed %d and dropped %d of %d bytes", len(full.text), full.dropped, len(result))
	}
	rec, _ := buildRunSteps("t-1", lib.StateCompleted, nil, result)
	if len(rec.Result) > runStepsResultMax || !strings.Contains(rec.Result, "[result cut: ") {
		t.Fatalf("result is %d bytes", len(rec.Result))
	}
	// The note counts what was cut of the whole (scrubbed) result, the
	// bytes past the scrub's read included.
	kept := strings.Index(rec.Result, "\n\n[result cut: ")
	if want := fmt.Sprintf(runStepsResultCutNote, len(full.text)+full.dropped-kept); rec.Result[kept:] != want || len(full.text)+full.dropped-kept < len(result)-runStepsResultMax {
		t.Fatalf("note %q, want %q", rec.Result[kept:], want)
	}

	// A credential inside what the record keeps of a result past the
	// scrub's read is scrubbed.
	inside := strings.Repeat("r", 10<<10) + " the token is " + token + " " + strings.Repeat("s", 1<<20)
	if rec, _ := buildRunSteps("t-1", lib.StateCompleted, nil, inside); strings.Contains(rec.Result, token) || !strings.Contains(rec.Result, "[redacted]") {
		t.Fatalf("a kept credential was not scrubbed: %t", strings.Contains(rec.Result, token))
	}
}

// runStepsHangGuard ends a run-steps test that hangs. No verdict here rests
// on it: each test decides by which of two things happened first.
const runStepsHangGuard = 30 * time.Second

// runStop runs stop and says, when it returns, whether the write it may
// wait on had been ended by then.
func runStop(ended *atomic.Bool, stop func()) <-chan bool {
	stopped := make(chan bool, 1)
	go func() {
		stop()
		stopped <- ended.Load()
	}()
	return stopped
}

// waitsForTheWrite checks that a stop holds until its write ends: it has
// not returned when the write is ended, and returns once it is. The short
// look first lets a stop that doesn't wait show it; a stop that waits never
// returns there, so the look can't fail a right one.
func waitsForTheWrite(t *testing.T, done func(), stop func()) {
	t.Helper()
	var ended atomic.Bool
	stopped := runStop(&ended, stop)
	select {
	case <-stopped:
		t.Fatal("the stop did not wait for the write")
	case <-time.After(50 * time.Millisecond):
	}
	ended.Store(true)
	done()
	select {
	case afterEnd := <-stopped:
		if !afterEnd {
			t.Fatal("the stop returned before the write ended")
		}
	case <-time.After(runStepsHangGuard):
		t.Fatal("the stop did not end with the write")
	}
}

// returnsWithTheWriteOpen checks that a stop returns while its write is
// still open; the write is ended only after. Its drain is long enough that
// a stop that waited would be caught by the hang guard instead.
func returnsWithTheWriteOpen(t *testing.T, done func(), stop func()) {
	t.Helper()
	var ended atomic.Bool
	defer done()
	select {
	case afterEnd := <-runStop(&ended, stop):
		if afterEnd {
			t.Fatal("the write was ended before the stop returned")
		}
	case <-time.After(runStepsHangGuard):
		t.Fatal("the stop waited for the write")
	}
}

// A stop waits for the writes started and no longer than its bound; a write
// that starts once the stop has begun is not counted.
func TestAStopWaitsForTheRunStepsWritesItCounted(t *testing.T) {
	t.Parallel()
	var w runStepsWrites
	done := w.start()
	// A write counted holds the stop until it ends.
	waitsForTheWrite(t, done, func() { w.stop(time.Hour) })
	w.start()() // uncounted

	// A write that never ends holds the stop only for its bound: the stop
	// returns with the write still open.
	var hung runStepsWrites
	returnsWithTheWriteOpen(t, hung.start(), func() { hung.stop(time.Millisecond) })
}

// A normal stop waits for a write in flight, up to its bound; a lost lease's
// stop, a bus given up on included, waits for none, so its step-down stays
// one drain.
func TestALostLeaseStopDoesNotWaitForRunStepsWrites(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		name  string
		cause error
		waits bool
	}{
		{"sigterm", context.Canceled, true},
		{"lost lease", ErrLeadershipLost, false},
		{"bus lost", ErrTermBusLost, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			g := &Gateway{}
			done := g.runSteps.start()
			// The drain is an hour: a stop that waits holds until the
			// write ends, one that doesn't returns with it still open.
			stop := func() { g.stopRunSteps(c.cause, time.Hour) }
			if c.waits {
				waitsForTheWrite(t, done, stop)
			} else {
				returnsWithTheWriteOpen(t, done, stop)
			}
			// Nothing is counted after the stop, whichever it was.
			g.runSteps.start()()
		})
	}
}

// A run cut by the steps bound says where the dropped steps were: CutAt is
// the first part's length, and the steps on each side of it are a run from
// each end. A run that fits has neither.
func TestARunsCutSaysWhereItIs(t *testing.T) {
	t.Parallel()
	var items []runItem
	for i := range 200 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %03d %s", i, strings.Repeat("x", 2<<10))})
	}
	rec, full := buildRunSteps("t-1", lib.StateCompleted, runEvents(t, "t-1", items...), "")
	if rec.Cut == 0 || rec.CutAt <= 0 || rec.CutAt >= len(rec.Steps) {
		t.Fatalf("cut %d at %d of %d kept", rec.Cut, rec.CutAt, len(rec.Steps))
	}
	stepNo := func(s lib.ConsoleStep) int {
		var n int
		fmt.Sscanf(s.Text, "step %d", &n)
		return n
	}
	if stepNo(rec.Steps[rec.CutAt-1]) != rec.CutAt-1 || stepNo(rec.Steps[rec.CutAt]) != rec.CutAt+rec.Cut {
		t.Fatalf("steps around the cut: %d, %d (cut %d at %d)", stepNo(rec.Steps[rec.CutAt-1]), stepNo(rec.Steps[rec.CutAt]), rec.Cut, rec.CutAt)
	}
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]json.RawMessage
	if err := json.Unmarshal(data, &got); err != nil {
		t.Fatal(err)
	}
	if string(got["cutAt"]) != fmt.Sprint(rec.CutAt) {
		t.Fatalf("cutAt = %s, want %d", got["cutAt"], rec.CutAt)
	}

	short, full := buildRunSteps("t-1", lib.StateCompleted, runEvents(t, "t-1", runItem{artifact: lib.ArtifactProgress, text: "one"}), "")
	if data, err = encodeRunSteps(short, full); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(data), "cutAt") || strings.Contains(string(data), `"cut"`) {
		t.Fatalf("a run that fits says it was cut: %s", data)
	}

	// The size guard's drops keep the cut one run at CutAt.
	over := lib.ConsoleRunRecord{V: 1, TaskID: "t-1"}
	for i := range 100 {
		over.Steps = append(over.Steps, lib.ConsoleStep{Kind: lib.ConsoleStepProgress, Text: fmt.Sprintf("step %03d %s", i, strings.Repeat("\x02", 1<<10))})
	}
	if data, err = encodeRunSteps(over, runResult{}); err != nil {
		t.Fatal(err)
	}
	var guarded lib.ConsoleRunRecord
	if err := json.Unmarshal(data, &guarded); err != nil {
		t.Fatal(err)
	}
	for i, s := range guarded.Steps {
		want := i
		if i >= guarded.CutAt {
			want = i + guarded.Cut
		}
		if stepNo(s) != want {
			t.Fatalf("step %d is %d, want %d (cut %d at %d)", i, stepNo(s), want, guarded.Cut, guarded.CutAt)
		}
	}
	if guarded.Cut == 0 || guarded.CutAt == 0 {
		t.Fatalf("guarded cut %d at %d", guarded.Cut, guarded.CutAt)
	}
}

// A record the size guard took under the limit is one the bucket accepts:
// the create's header takes room the value can't have.
func TestAGuardedRunStepsRecordIsAcceptedByTheBucket(t *testing.T) {
	r := startRig(t)
	var items []runItem
	for i := range 64 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %03d %s", i, strings.Repeat("y", 2<<10))})
	}
	// '"' escapes two-fold: the result alone is over the limit encoded.
	rec, full := buildRunSteps("t-1", lib.StateCompleted, runEvents(t, "t-1", items...), strings.Repeat(`"`, 200<<10))
	data, err := encodeRunSteps(rec, full)
	if err != nil {
		t.Fatal(err)
	}
	if len(data) > runStepsEncodedMax || len(data) < runStepsEncodedMax-4<<10 {
		t.Fatalf("record is %d bytes; want it cut to just under %d", len(data), runStepsEncodedMax)
	}
	kv, err := r.client.KV(context.Background(), lib.ScheduledRunStepsBucket)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Create(context.Background(), scheduledReportKey("compliance-audit", "t-1"), data); err != nil {
		t.Fatalf("the bucket refused a %d-byte record: %v", len(data), err)
	}
}

// With no result on the terminal, the record takes the task's result from
// the fold.
func TestRunStepsTakeTheResultFromTheFoldWhenTheTerminalHadNone(t *testing.T) {
	r := startRig(t)
	r.g.runStepsEvents = func(_ context.Context, _, taskID string) (*lib.Task, []*lib.Envelope, error) {
		events := runEvents(t, taskID, runItem{artifact: lib.ArtifactProgress, text: "looking"}, runItem{artifact: lib.ArtifactResult, text: "From the fold."})
		task, err := lib.FoldTask(taskID, events)
		return task, events, err
	}
	r.g.writeRunSteps(context.Background(), runStepsJob{bucket: lib.ScheduledRunStepsBucket, key: scheduledReportKey("compliance-audit", "t-fold"),
		addressee: "fleet-audit", taskID: "t-fold", state: lib.StateCompleted})
	rec := readRunSteps(t, r, lib.ScheduledRunStepsBucket, "compliance-audit", "t-fold")
	if rec == nil || rec.Result != "From the fold." || len(rec.Steps) != 1 {
		t.Fatalf("record = %+v", rec)
	}
}

// A write started once the stop has begun is not counted: the tracker's
// wait never waits on it.
func TestARunStepsWriteStartedAfterTheStopIsNotCounted(t *testing.T) {
	t.Parallel()
	var w runStepsWrites
	w.abandon()
	_ = w.start() // never ended
	var after runStepsWrites
	after.stop(time.Millisecond)
	_ = after.start()
	for _, tr := range []*runStepsWrites{&w, &after} {
		waited := make(chan struct{})
		go func() {
			tr.wait()
			close(waited)
		}()
		select {
		case <-waited:
		case <-time.After(runStepsHangGuard):
			t.Fatal("a write started after the stop was counted")
		}
	}
}

// A bus whose nats.conf lacks the gateway's grant on the bucket refuses the
// write asynchronously: it is counted refused, at once, not as a timeout
// after the whole budget. The count decides it, not a clock: a write that
// waited out its budget is counted a timeout.
func TestARefusedRunStepsGrantIsCountedRefusedAtOnce(t *testing.T) {
	for _, denied := range []string{
		"$KV." + lib.ScheduledRunStepsBucket + ".>",
		"$JS.API.STREAM.INFO.KV_" + lib.ScheduledRunStepsBucket,
	} {
		t.Run(denied, func(t *testing.T) {
			s, err := natsserver.NewServer(&natsserver.Options{
				Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
				Users: []*natsserver.User{{Username: "gateway", Password: "pw", Permissions: &natsserver.Permissions{
					Publish:   &natsserver.SubjectPermission{Allow: []string{">"}, Deny: []string{denied}},
					Subscribe: &natsserver.SubjectPermission{Allow: []string{">"}},
				}}},
			})
			if err != nil {
				t.Fatal(err)
			}
			go s.Start()
			if !s.ReadyForConnections(serverReadyTimeout) {
				t.Fatal("nats-server not ready")
			}
			t.Cleanup(s.Shutdown)
			ctx := context.Background()
			client, err := connectClientTest(ctx, s.ClientURL(), lib.WithNATSOptions(nats.UserInfo("gateway", "pw")))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(client.Close)
			// The provision identity makes the bucket; the gateway's user
			// here can make it too, only not write it.
			if _, err := client.JetStream().CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: lib.ScheduledRunStepsBucket, History: 1}); err != nil {
				t.Fatal(err)
			}
			g := &Gateway{client: client, log: slog.Default(), metrics: NewMetrics()}
			g.runStepsEvents = func(_ context.Context, _, taskID string) (*lib.Task, []*lib.Envelope, error) {
				return nil, runEvents(t, taskID, runItem{artifact: lib.ArtifactProgress, text: "looking"}), nil
			}
			g.writeRunSteps(ctx, runStepsJob{bucket: lib.ScheduledRunStepsBucket, key: scheduledReportKey("compliance-audit", "t-1"),
				addressee: "fleet-audit", taskID: "t-1", state: lib.StateCompleted})
			if v := counterValue(t, g.metrics.runStepsFailures.WithLabelValues(runStepsFailRefused)); v != 1 {
				t.Fatalf("refused = %v, timeout = %v", v, counterValue(t, g.metrics.runStepsFailures.WithLabelValues(runStepsFailTimeout)))
			}
		})
	}
}

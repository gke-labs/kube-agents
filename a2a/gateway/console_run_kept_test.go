package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func (f fakeConsoleReader) RunSteps(_ context.Context, bucket, key string) (*lib.ConsoleRunRecord, error) {
	if f.keptReads != nil {
		f.keptReads[bucket]++
	}
	if f.keptErr != nil {
		return nil, f.keptErr
	}
	raw, ok := f.kept[bucket][key]
	if !ok {
		return nil, nil
	}
	var r lib.ConsoleRunRecord
	if json.Unmarshal([]byte(raw), &r) != nil {
		// As gatewayReportSource: a record that doesn't decode is none.
		return nil, nil
	}
	return &r, nil
}

// keptJSON is r as the writer stores it.
func keptJSON(t *testing.T, r lib.ConsoleRunRecord) string {
	t.Helper()
	b, err := json.Marshal(r)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// keptSteps is n progress steps "kept i".
func keptSteps(n int) []lib.ConsoleStep {
	out := make([]lib.ConsoleStep, n)
	at := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)
	for i := range out {
		out[i] = lib.ConsoleStep{Kind: lib.ConsoleStepProgress, At: at.Add(time.Duration(i) * time.Second), Text: fmt.Sprintf("kept %d", i)}
	}
	return out
}

// keptRig is a reader with one event run, whose report names the platform
// addressee and which TASKS no longer holds.
// The reader is a pointer, so a field set after this is the one read.
func keptRig(t *testing.T, task string) (*fakeConsoleReader, func(before string) lib.ConsoleReadAnswer) {
	t.Helper()
	keys := newCRKeys(t)
	rec := crReport("k8s-event", task, "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile, rec.State = "platform", lib.StateWorking
	reader := &fakeConsoleReader{
		reports:   map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event." + task: rec}},
		runs:      map[string][]*lib.Envelope{},
		kept:      map[string]map[string]string{lib.EventRunStepsBucket: {}, lib.ScheduledRunStepsBucket: {}},
		keptReads: map[string]int{},
	}
	tok := keys.token(t, "dave", nil)
	return reader, func(before string) lib.ConsoleReadAnswer {
		return consoleRead(context.Background(), keys.v, crPS, *reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", task, before))
	}
}

// A run TASKS has let go is read from its kept record: not expired, the
// record's state, its steps and, on the first page, its result. A report
// that names no addressee is read from its record too.
func TestAKeptRunIsReadOnceTasksHasLetItGo(t *testing.T) {
	reader, read := keptRig(t, "t-kept")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-kept"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-kept", State: string(lib.StateCompleted), Result: "all pods healthy",
		Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepTool, Tool: "kubectl", Text: "kubectl get pods -A"}, {Kind: lib.ConsoleStepProgress, Text: "3 pods are pending"}},
	})
	ans := read("")
	if ans.Code != "" || ans.Run == nil || ans.Run.Expired {
		t.Fatalf("answer = %+v, want the kept run", ans)
	}
	if got := stepKinds(ans.Run); got != "tool:kubectl:kubectl get pods -A | progress::3 pods are pending" {
		t.Errorf("steps = %q", got)
	}
	if ans.Run.State != string(lib.StateCompleted) || ans.Run.Result != "all pods healthy" || ans.Run.NotKept != nil || ans.More {
		t.Errorf("run = %+v (more %v), want the record's state and result, no gap, one page", ans.Run, ans.More)
	}

	reader.reports[lib.EventReportsBucket]["k8s-event.t-kept"].Profile = ""
	if ans := read(""); ans.Run == nil || ans.Run.Expired || len(ans.Run.Steps) != 2 {
		t.Errorf("a report with no addressee reads %+v, want the kept run", ans)
	}
}

// While TASKS holds the run, it is the answer: the record is not read, and
// the answer has no result and no gap.
func TestARunTasksHoldsIsNotReadFromItsRecord(t *testing.T) {
	reader, read := keptRig(t, "t-live")
	reader.runs["platform/t-live"] = runEvents(t, "t-live", runItem{artifact: lib.ArtifactProgress, text: "from TASKS"}, runItem{final: true})
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-live"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-live", State: string(lib.StateFailed), Result: "kept result", Cut: 3, CutAt: 0,
		Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepProgress, Text: "from the record"}},
	})
	ans := read("")
	if ans.Run == nil || stepKinds(ans.Run) != "progress::from TASKS" || ans.Run.State != string(lib.StateCompleted) {
		t.Fatalf("answer = %+v, want TASKS' run", ans)
	}
	if ans.Run.Result != "" || ans.Run.NotKept != nil || ans.Run.Expired {
		t.Errorf("a TASKS answer = %+v, want no result, no gap", ans.Run)
	}
	if n := reader.keptReads[lib.EventRunStepsBucket] + reader.keptReads[lib.ScheduledRunStepsBucket]; n != 0 {
		t.Errorf("the record was read %d times while TASKS holds the run", n)
	}
}

// No record, no bucket, a failed read, or a record that isn't a valid one
// for the asked task: the run answers expired as before, never an error.
func TestAMissingOrInvalidKeptRecordAnswersExpired(t *testing.T) {
	steps := []lib.ConsoleStep{{Kind: lib.ConsoleStepProgress, Text: "kept"}}
	for _, c := range []struct {
		name string
		raw  string
		err  error
	}{
		{"no record", "", nil},
		{"no bucket", "", jetstream.ErrBucketNotFound},
		{"a failed read", "", errors.New("nats: timeout")},
		{"a record that does not decode", `{"v":1,"taskId":`, nil},
		{"another task's record", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-other", Steps: steps}), nil},
		{"a later version", keptJSON(t, lib.ConsoleRunRecord{V: 2, TaskID: "t-x", Steps: steps}), nil},
		{"no version", keptJSON(t, lib.ConsoleRunRecord{TaskID: "t-x", Steps: steps}), nil},
		{"a gap past the kept steps", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: steps, Cut: 2, CutAt: 2}), nil},
		{"a negative gap", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: steps, Cut: -1}), nil},
		{"a negative gap index", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: steps, Cut: 1, CutAt: -1}), nil},
		{"a thinking step", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepThinking, Text: "private"}}}), nil},
		{"a result longer than the writer keeps", keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: steps, Result: strings.Repeat("r", runStepsResultMax+1)}), nil},
	} {
		reader, read := keptRig(t, "t-x")
		reader.reports[lib.EventReportsBucket]["k8s-event.t-x"].State = lib.StateFailed
		if c.raw != "" {
			reader.kept[lib.EventRunStepsBucket]["k8s-event.t-x"] = c.raw
		}
		reader.keptErr = c.err
		ans := read("")
		if ans.Code != "" || ans.Run == nil || !ans.Run.Expired || len(ans.Run.Steps) != 0 || ans.Run.Result != "" || ans.Run.NotKept != nil {
			t.Errorf("%s: %+v, want expired with nothing from the record", c.name, ans)
			continue
		}
		if ans.Run.State != string(lib.StateFailed) {
			t.Errorf("%s: state %q, want the report's", c.name, ans.Run.State)
		}
		if reader.keptReads[lib.EventRunStepsBucket] != 1 {
			t.Errorf("%s: the record was read %d times, want once", c.name, reader.keptReads[lib.EventRunStepsBucket])
		}
	}
	// A failed read of TASKS itself is still unavailable, not the record.
	reader, read := keptRig(t, "t-x")
	reader.runErr = errors.New("nats down")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-x"] = keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-x", Steps: steps})
	if ans := read(""); ans.Code != lib.ConsoleReadUnavailable {
		t.Errorf("a failed TASKS read = %+v, want unavailable", ans)
	}
}

// The report's rule runs first: an asker who may not read the run gets the
// same not-found whether it has a kept record or no run exists, and no
// record is read for them.
func TestAKeptRecordTellsNoOneWhichRunsExist(t *testing.T) {
	keys := newCRKeys(t)
	alice := *crPerson("alice")
	user := crReport("morning-check", "t-user", "schedule/morning-check", lib.TriggerOriginUser, time.Now())
	user.Creator, user.Tier, user.Profile = &alice, "ops", "platform"
	kept := keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-user", Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepProgress, Text: "kept"}}})
	reader := fakeConsoleReader{
		reports:   map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {"morning-check.t-user": user}},
		kept:      map[string]map[string]string{lib.ScheduledRunStepsBucket: {"morning-check.t-user": kept, "morning-check.t-none": kept}},
		keptReads: map[string]int{},
	}
	read := func(who, task string) lib.ConsoleReadAnswer {
		return consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, who, nil), lib.ConsoleReadScheduled, "morning-check", task, ""))
	}
	hidden, missing := read("bob", "t-user"), read("bob", "t-none")
	if hidden.Code != lib.ConsoleReadNotFound || hidden.Run != nil || hidden.Code != missing.Code || hidden.Message != missing.Message || missing.Run != nil {
		t.Errorf("a run with a record = %+v, none = %+v, want the same not-found", hidden, missing)
	}
	if n := reader.keptReads[lib.ScheduledRunStepsBucket]; n != 0 {
		t.Errorf("records read for an asker who may not see the run: %d", n)
	}
	if ans := read("alice", "t-user"); ans.Run == nil || ans.Run.Expired || len(ans.Run.Steps) != 1 {
		t.Errorf("the creator reads %+v, want the kept run", ans)
	}
}

// The reader picks the bucket the writer wrote: a schedule's run from
// SCHEDULED_RUN_STEPS on #scheduled, an event's from EVENT_RUN_STEPS on
// #alerts, and never the other channel's.
func TestAKeptRunIsReadFromTheBucketItsWriterChose(t *testing.T) {
	keys := newCRKeys(t)
	sched := crReport("compliance-audit", "t-s", "schedule/compliance-audit", lib.TriggerOriginBuiltin, time.Now())
	sched.Profile = "fleet-audit"
	event := crReport("k8s-event", "t-e", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	event.Profile = "platform"
	reports := map[string]map[string]*ScheduledReport{
		lib.ScheduledReportsBucket: {"compliance-audit.t-s": sched},
		lib.EventReportsBucket:     {"k8s-event.t-e": event},
	}
	for _, c := range []struct {
		channel, job, task string
		writer             *SessionRecord
	}{
		{lib.ConsoleReadScheduled, "compliance-audit", "t-s", &SessionRecord{Key: scheduleConversation}},
		{lib.ConsoleReadAlerts, "k8s-event", "t-e", &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-1"}},
	} {
		written := runStepsBucket(c.writer)
		other := lib.ScheduledRunStepsBucket
		if written == other {
			other = lib.EventRunStepsBucket
		}
		raw := keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: c.task, Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepProgress, Text: "kept"}}})
		for _, b := range []struct {
			bucket string
			found  bool
		}{{written, true}, {other, false}} {
			reader := fakeConsoleReader{reports: reports, kept: map[string]map[string]string{b.bucket: {c.job + "." + c.task: raw}}, keptReads: map[string]int{}}
			ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, "dave", nil), c.channel, c.job, c.task, ""))
			if ans.Run == nil || ans.Run.Expired == b.found {
				t.Errorf("%s with the record in %s: %+v, want found %v", c.channel, b.bucket, ans, b.found)
			}
			if reader.keptReads[other] != 0 {
				t.Errorf("%s read %s, the other channel's bucket", c.channel, other)
			}
		}
	}
}

// The result rides on the first page only.
func TestAKeptRunsResultIsOnTheFirstPageOnly(t *testing.T) {
	reader, read := keptRig(t, "t-res")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-res"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-res", State: string(lib.StateCompleted), Result: "the result", Steps: keptSteps(lib.ConsoleReadRunStepMax + 5),
	})
	first := read("")
	if first.Run == nil || first.Run.Result != "the result" || !first.More {
		t.Fatalf("first page = %+v, want the result and more", first)
	}
	second := read(first.Next)
	if second.Run == nil || second.Run.Result != "" || len(second.Run.Steps) != 5 || second.Run.Steps[0].Text != fmt.Sprintf("kept %d", lib.ConsoleReadRunStepMax) {
		t.Errorf("second page = %+v, want the last 5 steps and no result", second.Run)
	}
}

// Paging a cut run through gets NotKept exactly once, at its absolute index,
// on the page that covers it: half-open, so a gap on a page boundary is the
// next page's, a gap after the last kept step is the last page's, and a run
// with no kept steps has it on its one empty page.
func TestAKeptRunsGapIsSentOnceOnThePageThatCoversIt(t *testing.T) {
	const kept = 2*lib.ConsoleReadRunStepMax + 50
	for _, c := range []struct {
		name     string
		steps    int
		at       int
		wantPage int
	}{
		{"before the first step", kept, 0, 0},
		{"inside the first page", kept, 17, 0},
		{"on a page boundary", kept, lib.ConsoleReadRunStepMax, 1},
		{"inside the last page", kept, 2*lib.ConsoleReadRunStepMax + 3, 2},
		{"after the last step", kept, kept, 2},
		{"after the last step of a one-page run", 5, 5, 0},
		{"no kept steps", 0, 0, 0},
	} {
		reader, read := keptRig(t, "t-cut")
		reader.kept[lib.EventRunStepsBucket]["k8s-event.t-cut"] = keptJSON(t, lib.ConsoleRunRecord{
			V: 1, TaskID: "t-cut", State: string(lib.StateCompleted), Steps: keptSteps(c.steps), Cut: 42, CutAt: c.at, Result: "r",
		})
		before, start, seen, pages := "", 0, 0, 0
		for page := 0; ; page++ {
			ans := read(before)
			if ans.Code != "" || ans.Run == nil || ans.Run.Expired {
				t.Fatalf("%s: page %d = %+v", c.name, page, ans)
			}
			for i, s := range ans.Run.Steps {
				if s.Text != fmt.Sprintf("kept %d", start+i) {
					t.Fatalf("%s: page %d step %d = %q, want kept %d", c.name, page, i, s.Text, start+i)
				}
			}
			if g := ans.Run.NotKept; g != nil {
				seen++
				if *g != (lib.ConsoleRunGap{At: c.at, Count: 42}) || page != c.wantPage {
					t.Errorf("%s: gap %+v on page %d, want {%d 42} on page %d", c.name, *g, page, c.at, c.wantPage)
				}
			}
			start += len(ans.Run.Steps)
			pages++
			if !ans.More {
				break
			}
			before = ans.Next
		}
		if seen != 1 || start != c.steps {
			t.Errorf("%s: gap sent %d times over %d pages, %d steps read; want once and all %d", c.name, seen, pages, start, c.steps)
		}
	}

	// cutAt omitted (0) with cut > 0 is a gap at the start; cut 0 is none,
	// whatever cutAt says.
	reader, read := keptRig(t, "t-cut")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-cut"] = `{"v":1,"taskId":"t-cut","steps":[{"kind":"progress","text":"a"}],"cut":4}`
	if g := read("").Run.NotKept; g == nil || *g != (lib.ConsoleRunGap{At: 0, Count: 4}) {
		t.Errorf("a gap with cutAt omitted = %+v, want {0 4}", g)
	}
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-cut"] = `{"v":1,"taskId":"t-cut","steps":[{"kind":"progress","text":"a"}],"cutAt":1}`
	if ans := read(""); ans.Run == nil || ans.Run.Expired || ans.Run.NotKept != nil {
		t.Errorf("a record with no cut = %+v, want the run and no gap", ans.Run)
	}
}

// A kept step and the kept result are scrubbed again on the way out, as a
// step from TASKS is: a credential planted in the stored record comes out
// redacted.
func TestAKeptRunsStepsAreScrubbedAgain(t *testing.T) {
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	reader, read := keptRig(t, "t-cred")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-cred"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-cred", State: string(lib.StateCompleted), Result: "the token is " + token,
		Steps: []lib.ConsoleStep{
			{Kind: lib.ConsoleStepProgress, Text: "the token is " + token},
			{Kind: lib.ConsoleStepTool, Tool: "GITHUB_TOKEN=" + token, Text: "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789' https://x"},
			{Kind: lib.ConsoleStepProgress, Text: strings.Repeat("y", 2*lib.ConsoleReadRunStepTextMax)},
		},
	})
	ans := read("")
	if ans.Run == nil || len(ans.Run.Steps) != 3 {
		t.Fatalf("answer = %+v", ans)
	}
	for _, s := range ans.Run.Steps[:2] {
		for _, text := range []string{s.Text, s.Tool} {
			if text != "" && (strings.Contains(text, token) || strings.Contains(text, "abcdefghijklmnopqrstuvwxyz0123456789") || !strings.Contains(text, "[redacted]")) {
				t.Errorf("step text %q is not scrubbed", text)
			}
		}
	}
	if long := ans.Run.Steps[2]; !long.Truncated || len(long.Text) > lib.ConsoleReadRunStepTextMax {
		t.Errorf("an over-long kept step is %d bytes, truncated %v", len(long.Text), long.Truncated)
	}
	if strings.Contains(ans.Run.Result, token) || !strings.Contains(ans.Run.Result, "[redacted]") {
		t.Errorf("result %q is not scrubbed", ans.Run.Result)
	}
}

// The first page of a kept run at its bounds, a full result and full steps
// of text JSON escapes six bytes to one, still fits the bus's 1MiB message:
// the result's bytes come out of the page's step bound.
func TestTheWorstFirstPageOfAKeptRunFitsOneBusMessage(t *testing.T) {
	reader, read := keptRig(t, "t-big")
	var steps []lib.ConsoleStep
	for range lib.ConsoleReadRunStepMax {
		steps = append(steps, lib.ConsoleStep{Kind: lib.ConsoleStepTool, Tool: strings.Repeat("<", lib.ConsoleReadRunStepTextMax), Text: strings.Repeat("<", lib.ConsoleReadRunStepTextMax)})
	}
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-big"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-big", Steps: steps, Result: strings.Repeat("<", runStepsResultMax),
	})
	ans := read("")
	b, err := json.Marshal(ans)
	if err != nil {
		t.Fatal(err)
	}
	if len(b) >= 1<<20 || !ans.More || len(ans.Run.Result) != runStepsResultMax {
		t.Errorf("the worst first page is %d bytes (more %v, result %d bytes), want under 1MiB with the whole result", len(b), ans.More, len(ans.Run.Result))
	}
}

// On the real bus: the writer's record is what the run op reads once TASKS
// has nothing for the run, by a Get on the event bucket; with that bucket
// gone the run answers expired.
func TestTheGatewayReadsAKeptRunOnTheBus(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	r.g.runStepsEvents = func(_ context.Context, _, taskID string) (*lib.Task, []*lib.Envelope, error) {
		events := runEvents(t, taskID, runItem{artifact: lib.ArtifactProgress, text: "reading the event"}, runItem{final: true})
		task, err := lib.FoldTask(taskID, events)
		return task, events, err
	}
	r.g.writeRunSteps(ctx, runStepsJob{bucket: lib.EventRunStepsBucket, key: scheduledReportKey("k8s-event", "t-bus-kept"),
		addressee: "platform", taskID: "t-bus-kept", state: lib.StateCompleted, result: "Done."})
	kv, err := r.client.KV(ctx, lib.EventReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	rec := crReport("k8s-event", "t-bus-kept", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	if _, err := putScheduledReport(ctx, kv, "k8s-event.t-bus-kept", *rec, 0); err != nil {
		t.Fatal(err)
	}
	src := gatewayReportSource{r.g}
	runs := gatewayConsoleReader{r.g, src, kvDirectChatsFreezer{r.g.reg, r.g.log}}
	ask := lib.ConsoleReadAsk{Channel: lib.ConsoleReadAlerts, JobKey: "k8s-event", TaskID: "t-bus-kept"}
	ans := consoleRun(ctx, src, runs, *crPerson("dave"), ask)
	if ans.Code != "" || ans.Run == nil || ans.Run.Expired || stepKinds(ans.Run) != "progress::reading the event" || ans.Run.Result != "Done." {
		t.Fatalf("a kept run on the bus = %+v, want its record", ans.Run)
	}
	if err := r.client.JetStream().DeleteKeyValue(ctx, lib.EventRunStepsBucket); err != nil {
		t.Fatal(err)
	}
	if gone := consoleRun(ctx, src, runs, *crPerson("dave"), ask); gone.Code != "" || gone.Run == nil || !gone.Run.Expired {
		t.Errorf("with no bucket = %+v, want expired", gone)
	}
}

// A cursor past a kept run's end (only a forged one gets here) reads as the
// end: no steps, no next, and no gap, which the last page with steps sent.
func TestAKeptCursorPastTheEndReadsAsTheEnd(t *testing.T) {
	reader, read := keptRig(t, "t-end")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-end"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-end", State: string(lib.StateCompleted), Steps: keptSteps(3), Cut: 5, CutAt: 3, Result: "r",
	})
	ans := read("k1.999")
	if ans.Code != "" || ans.Run == nil || ans.Run.Expired || len(ans.Run.Steps) != 0 || ans.More || ans.Next != "" {
		t.Fatalf("a kept cursor past the end = %+v, want the run with no steps and no next", ans)
	}
	if ans.Run.NotKept != nil || ans.Run.Result != "" {
		t.Errorf("a page past the end = %+v, want no gap and no result", ans.Run)
	}
	if first := read(""); first.Run == nil || first.Run.NotKept == nil {
		t.Errorf("the first page = %+v, want the gap after the last kept step", first.Run)
	}

	// With no kept steps the cursor clamps to 0, the first page's start, but
	// the page it reaches is still past the end: the gap went on the first
	// page and isn't sent again (#11189).
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-end"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-end", State: string(lib.StateCompleted), Cut: 5, Result: "r",
	})
	ans = read("k1.999")
	if ans.Code != "" || ans.Run == nil || ans.Run.Expired || len(ans.Run.Steps) != 0 || ans.More || ans.Next != "" {
		t.Fatalf("a kept cursor past the end of a run with no kept steps = %+v, want the run with no steps and no next", ans)
	}
	if ans.Run.NotKept != nil || ans.Run.Result != "" {
		t.Errorf("a page past the end of a run with no kept steps = %+v, want no gap and no result", ans.Run)
	}
	if first := read(""); first.Run == nil || first.Run.NotKept == nil || *first.Run.NotKept != (lib.ConsoleRunGap{At: 0, Count: 5}) {
		t.Errorf("the first page of a run with no kept steps = %+v, want the gap {0 5}", first.Run)
	}
}

// A cursor of the other kind than the answer's source restarts the run at
// its first page: a TASKS cursor on a kept run (TASKS let the run go
// between two pages) gets the result and the gap, and a kept cursor on a
// run TASKS holds starts at TASKS' first step.
func TestACursorOfTheOtherKindRestartsTheRun(t *testing.T) {
	reader, read := keptRig(t, "t-turn")
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-turn"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-turn", State: string(lib.StateCompleted), Steps: keptSteps(lib.ConsoleReadRunStepMax + 5), Cut: 7, CutAt: 2, Result: "the result",
	})
	ans := read("s1.3")
	if ans.Run == nil || len(ans.Run.Steps) == 0 || ans.Run.Steps[0].Text != "kept 0" || ans.Run.Result != "the result" || ans.Run.NotKept == nil {
		t.Fatalf("a TASKS cursor on a kept run = %+v, want its first page with the result and the gap", ans.Run)
	}
	if !ans.Run.Restarted {
		t.Errorf("a TASKS cursor on a kept run says nothing of the restart: the console would append the first page again")
	}
	if !strings.HasPrefix(ans.Next, lib.ConsoleRunKeptCursorPrefix) {
		t.Errorf("a kept run's next = %q, want the kept prefix", ans.Next)
	}
	if second := read(ans.Next); second.Run == nil || second.Run.Steps[0].Text != fmt.Sprintf("kept %d", lib.ConsoleReadRunStepMax) || second.Run.Result != "" || second.Run.Restarted {
		t.Errorf("the kept next = %+v, want the second page, not a restart", second.Run)
	}
	if first := read(""); first.Run == nil || first.Run.Restarted {
		t.Errorf("a kept run's first page asked for as such = %+v, want no restart flag", first.Run)
	}
	// A report cursor doesn't page a kept run either: the run op reads only
	// its own two kinds.
	if ans := read(lib.FormatConsoleReportCursor(5)); ans.Code != lib.ConsoleReadMalformed || ans.Run != nil {
		t.Errorf("a report cursor on a kept run = %+v, want malformed", ans)
	}

	reader.runs["platform/t-turn"] = runEvents(t, "t-turn",
		runItem{artifact: lib.ArtifactProgress, text: "live 0"}, runItem{artifact: lib.ArtifactProgress, text: "live 1"}, runItem{final: true})
	live := read("k1.1")
	if live.Run == nil || stepKinds(live.Run) != "progress::live 0 | progress::live 1" || live.Run.Result != "" || live.Run.NotKept != nil {
		t.Errorf("a kept cursor on a run TASKS holds = %+v, want TASKS' first page", live.Run)
	}
	if !live.Run.Restarted {
		t.Errorf("a kept cursor on a run TASKS holds says nothing of the restart")
	}
	if first := read(""); first.Run == nil || first.Run.Restarted {
		t.Errorf("TASKS' first page asked for as such = %+v, want no restart flag", first.Run)
	}
	for _, bad := range []string{"k1.0", "k1.01", "k1.", "k1.-1", "k2.1"} {
		if ans := read(bad); ans.Code != lib.ConsoleReadMalformed || ans.Run != nil {
			t.Errorf("cursor %q = %+v, want malformed", bad, ans)
		}
	}
}

// TASKS has lost the run's first events (it keeps its newest ones): the
// kept record is the answer when there is one; with none, TASKS' partial
// run is, as before, with no gap marked.
func TestARunTasksHasLostTheHeadOfIsReadFromItsRecord(t *testing.T) {
	reader, read := keptRig(t, "t-head")
	events := runEvents(t, "t-head",
		runItem{artifact: lib.ArtifactProgress, text: "lost"}, runItem{artifact: lib.ArtifactProgress, text: "live tail"}, runItem{final: true})
	reader.runs["platform/t-head"] = events[2:]
	if task, _ := lib.FoldTask("t-head", events[2:]); task == nil || !task.SubmittedMissing {
		t.Fatal("the fixture's fold does not say its head is missing")
	}
	ans := read("")
	if ans.Run == nil || stepKinds(ans.Run) != "progress::live tail" || ans.Run.NotKept != nil || ans.Run.Expired {
		t.Fatalf("no record = %+v, want TASKS' partial run with no gap", ans.Run)
	}
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-head"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-head", State: string(lib.StateCompleted), Steps: keptSteps(2), Cut: 9, CutAt: 1, Result: "kept result",
	})
	ans = read("")
	if ans.Run == nil || stepKinds(ans.Run) != "progress::kept 0 | progress::kept 1" || ans.Run.Result != "kept result" ||
		ans.Run.NotKept == nil || *ans.Run.NotKept != (lib.ConsoleRunGap{At: 1, Count: 9}) {
		t.Errorf("with a record = %+v, want the kept run and its gap", ans.Run)
	}
	// A whole TASKS history is still TASKS' answer, record or not.
	reader.runs["platform/t-head"] = events
	if ans := read(""); ans.Run == nil || stepKinds(ans.Run) != "progress::lost | progress::live tail" || ans.Run.Result != "" {
		t.Errorf("a whole history = %+v, want TASKS' run", ans.Run)
	}
}

// A kept result the scrub grows past the bound is cut there with no second
// note, and the writer's note stays.
func TestAKeptResultTheScrubGrowsIsCutWithNoSecondNote(t *testing.T) {
	note := fmt.Sprintf(runStepsResultCutNote, 12345)
	pair := "password=ab\n"
	if grown := scrubRunResult(pair).text; len(grown) <= len(pair) {
		t.Fatalf("the scrub does not grow %q (%q)", pair, grown)
	}
	body := strings.Repeat(pair, (runStepsResultMax-len(note))/len(pair))
	for _, c := range []struct{ name, stored, note string }{
		{"with the writer's note", body + note, note},
		{"with none", body, ""},
	} {
		reader, read := keptRig(t, "t-grow")
		reader.kept[lib.EventRunStepsBucket]["k8s-event.t-grow"] = keptJSON(t, lib.ConsoleRunRecord{V: 1, TaskID: "t-grow", Result: c.stored})
		got := read("").Run.Result
		if len(got) > runStepsResultMax || !strings.HasSuffix(got, c.note) || strings.Count(got, "[result cut:") != strings.Count(c.note, "[result cut:") {
			t.Errorf("%s: result is %d bytes, ends %q, want at most %d and the stored note alone", c.name, len(got), got[max(len(got)-60, 0):], runStepsResultMax)
		}
		if strings.Contains(got, "=ab") {
			t.Errorf("%s: the result is not scrubbed", c.name)
		}
	}
}

// A record's state the protocol doesn't name is not passed on (the report's
// is), and a stored step's truncated mark stays.
func TestAKeptRunsUnknownStateAndTruncatedStepAreHandled(t *testing.T) {
	reader, read := keptRig(t, "t-odd")
	reader.reports[lib.EventReportsBucket]["k8s-event.t-odd"].State = lib.StateFailed
	reader.kept[lib.EventRunStepsBucket]["k8s-event.t-odd"] = keptJSON(t, lib.ConsoleRunRecord{
		V: 1, TaskID: "t-odd", State: strings.Repeat("<", 100),
		Steps: []lib.ConsoleStep{{Kind: lib.ConsoleStepProgress, Text: "cut short" + consoleRunTruncatedNote, Truncated: true}},
	})
	ans := read("")
	if ans.Run == nil || ans.Run.State != string(lib.StateFailed) {
		t.Fatalf("run = %+v, want the report's state", ans.Run)
	}
	if !ans.Run.Steps[0].Truncated {
		t.Errorf("a stored truncated step = %+v, want truncated kept", ans.Run.Steps[0])
	}
}

// A failed read of a bucket is logged at Warn once per bucket, then at
// Debug.
func TestAFailedRunStepsReadWarnsOncePerBucket(t *testing.T) {
	g := &Gateway{}
	for i, c := range []struct {
		bucket string
		want   slog.Level
	}{
		{lib.EventRunStepsBucket, slog.LevelWarn},
		{lib.EventRunStepsBucket, slog.LevelDebug},
		{lib.ScheduledRunStepsBucket, slog.LevelWarn},
		{lib.EventRunStepsBucket, slog.LevelDebug},
	} {
		if got := g.runStepsReadLevel(c.bucket); got != c.want {
			t.Errorf("read %d of %s logs at %v, want %v", i, c.bucket, got, c.want)
		}
	}
}

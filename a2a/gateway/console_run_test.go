package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func (f fakeConsoleReader) RunEvents(_ context.Context, addressee, taskID string) (*lib.Task, []*lib.Envelope, error) {
	if f.runErr != nil {
		return nil, nil, f.runErr
	}
	events, ok := f.runs[addressee+"/"+taskID]
	if !ok {
		return nil, nil, &lib.A2AError{Code: lib.CodeTaskNotFound, Message: "no events"}
	}
	task, err := lib.FoldTask(taskID, events)
	return task, events, err
}

// runEvents builds a run's events in stream order: a submitted status, then
// one artifact update or status per item.
type runItem struct {
	artifact string
	text     string
	data     map[string]string
	final    bool
}

func runEvents(t *testing.T, taskID string, items ...runItem) []*lib.Envelope {
	t.Helper()
	at := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)
	env := func(kind lib.Kind, payload any) *lib.Envelope {
		b, err := json.Marshal(payload)
		if err != nil {
			t.Fatal(err)
		}
		at = at.Add(time.Second)
		return &lib.Envelope{TaskID: taskID, Kind: kind, Payload: b, TS: at}
	}
	out := []*lib.Envelope{env(lib.KindStatusUpdate, lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateSubmitted}})}
	for i, it := range items {
		if it.final {
			out = append(out, env(lib.KindStatusUpdate, lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}))
			continue
		}
		part := lib.Part{Kind: "text", Text: it.text}
		if it.data != nil {
			b, _ := json.Marshal(it.data)
			part = lib.Part{Kind: "data", Data: b}
		}
		out = append(out, env(lib.KindArtifactUpdate, lib.ArtifactUpdate{TaskID: taskID,
			Artifact: lib.Artifact{ArtifactID: fmt.Sprintf("%s-%d", it.artifact, i), Name: it.artifact, Parts: []lib.Part{part}}}))
	}
	return out
}

func runAsk(t *testing.T, token, channel, job, task, before string) []byte {
	return crAsk(t, lib.ConsoleReadAsk{Token: token, Channel: channel, JobKey: job, TaskID: task, Before: before})
}

func stepKinds(run *lib.ConsoleRun) string {
	var out []string
	for _, s := range run.Steps {
		out = append(out, s.Kind+":"+s.Tool+":"+s.Text)
	}
	return strings.Join(out, " | ")
}

// A run's steps come back in the order its executor published them: a tool
// call by name and title, progress prose. The model's thinking, the result and
// anything after the final event are not steps.
func TestARunsStepsComeInTheOrderTheyWerePublished(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("compliance-audit", "t-run", "schedule/compliance-audit", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "fleet-audit"
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {"compliance-audit.t-run": rec}},
		runs: map[string][]*lib.Envelope{"fleet-audit/t-run": runEvents(t, "t-run",
			runItem{artifact: lib.ArtifactThinking, text: "checking the pods first"},
			runItem{artifact: lib.ArtifactActivity, data: map[string]string{"tool": "kubectl", "title": "kubectl get pods -A"}},
			runItem{artifact: lib.ArtifactProgress, text: "3 pods are pending"},
			runItem{artifact: lib.ArtifactResult, text: "the report"},
			runItem{final: true},
			runItem{artifact: lib.ArtifactProgress, text: "after the end"},
		)},
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, "dave", nil), lib.ConsoleReadScheduled, "compliance-audit", "t-run", ""))
	if ans.Code != "" || ans.Run == nil {
		t.Fatalf("answer = %+v, want the run", ans)
	}
	want := "tool:kubectl:kubectl get pods -A | progress::3 pods are pending"
	if got := stepKinds(ans.Run); got != want {
		t.Errorf("steps = %q, want %q", got, want)
	}
	if ans.Run.State != string(lib.StateCompleted) || ans.Run.Expired || ans.More || ans.Next != "" {
		t.Errorf("run = %+v (more %v, next %q), want completed, not expired, one page", ans.Run, ans.More, ans.Next)
	}
	if ans.Run.Steps[0].At.IsZero() {
		t.Error("a step carries no time")
	}
}

// The run op shows a run only to whoever its page shows the report to, and
// answers a run that isn't there and one the asker may not read alike.
func TestARunIsReadUnderTheRuleItsReportIsShownBy(t *testing.T) {
	keys := newCRKeys(t)
	alice, bob := *crPerson("alice"), *crPerson("bob")
	user := crReport("morning-check", "t-user", "schedule/morning-check", lib.TriggerOriginUser, time.Now())
	user.Creator, user.Tier, user.Profile = &alice, "ops", "platform"
	event := crReport("k8s-event", "t-evt", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	event.Profile = "platform"
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{
			lib.ScheduledReportsBucket: {"morning-check.t-user": user},
			lib.EventReportsBucket:     {"k8s-event.t-evt": event},
		},
		runs: map[string][]*lib.Envelope{
			"platform/t-user": runEvents(t, "t-user", runItem{artifact: lib.ArtifactProgress, text: "done"}),
			"platform/t-evt":  runEvents(t, "t-evt", runItem{artifact: lib.ArtifactProgress, text: "triaged"}),
		},
		tiers: map[TaskRequester]string{bob: "admin"},
	}
	read := func(who, channel, job, task string) lib.ConsoleReadAnswer {
		return consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, who, nil), channel, job, task, ""))
	}
	if ans := read("alice", lib.ConsoleReadScheduled, "morning-check", "t-user"); ans.Code != "" || ans.Run == nil || len(ans.Run.Steps) != 1 {
		t.Errorf("the creator reads %+v, want the run", ans)
	}
	hidden := read("bob", lib.ConsoleReadScheduled, "morning-check", "t-user")
	missing := read("bob", lib.ConsoleReadScheduled, "morning-check", "t-nothere")
	if hidden.Code != lib.ConsoleReadNotFound || hidden.Run != nil || hidden.Code != missing.Code || hidden.Message != missing.Message {
		t.Errorf("another tier reads %+v and a missing run %+v, want the same not-found for both", hidden, missing)
	}
	if ans := read("bob", lib.ConsoleReadAlerts, "k8s-event", "t-evt"); ans.Code != "" || ans.Run == nil {
		t.Errorf("an event run reads %+v, want it for everyone admitted", ans)
	}
	// The channel is the record's bucket: an event run asked for as a
	// schedule's is not there.
	if ans := read("bob", lib.ConsoleReadScheduled, "k8s-event", "t-evt"); ans.Code != lib.ConsoleReadNotFound {
		t.Errorf("an event run on the scheduled channel reads %+v, want not found", ans)
	}
}

// A run TASKS no longer holds, or whose record names no addressee, answers
// expired with the record's state; a failed read is unavailable.
func TestARunTasksNoLongerHoldsIsExpired(t *testing.T) {
	keys := newCRKeys(t)
	gone := crReport("k8s-event", "t-gone", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	gone.Profile, gone.State = "platform", lib.StateFailed
	noProfile := crReport("k8s-event", "t-noprof", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {
		"k8s-event.t-gone": gone, "k8s-event.t-noprof": noProfile,
	}}}
	tok := keys.token(t, "dave", nil)
	for _, task := range []string{"t-gone", "t-noprof"} {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", task, ""))
		if ans.Code != "" || ans.Run == nil || !ans.Run.Expired || len(ans.Run.Steps) != 0 {
			t.Errorf("%s reads %+v, want expired with no steps", task, ans)
		}
	}
	if ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-gone", "")); ans.Run.State != string(lib.StateFailed) {
		t.Errorf("an expired run's state = %q, want the record's", ans.Run.State)
	}
	reader.runErr = errors.New("nats down")
	if ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-gone", "")); ans.Code != lib.ConsoleReadUnavailable {
		t.Errorf("a failed read answers %+v, want unavailable", ans)
	}
}

// Every step passes the answer scrub's shape rules on the way out, a second
// pass after the executor's: a credential in prose or a tool title
// comes back redacted.
func TestAStepsCredentialComesBackScrubbed(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-cred", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	const bearer = "abcdefghijklmnopqrstuvwxyz0123456789"
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-cred": rec}},
		runs: map[string][]*lib.Envelope{"platform/t-cred": runEvents(t, "t-cred",
			runItem{artifact: lib.ArtifactProgress, text: "the token is " + token},
			runItem{artifact: lib.ArtifactActivity, data: map[string]string{"tool": "terminal", "title": "curl -H 'Authorization: Bearer " + bearer + "' https://x"}},
			runItem{artifact: lib.ArtifactProgress, text: "ran app --api-key=sk-live-abcdefghijklmnopqrstuvwx"},
		)},
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, "dave", nil), lib.ConsoleReadAlerts, "k8s-event", "t-cred", ""))
	if ans.Run == nil || len(ans.Run.Steps) != 3 {
		t.Fatalf("answer = %+v, want three steps", ans)
	}
	for _, s := range ans.Run.Steps {
		for _, secret := range []string{token, bearer, "sk-live-abcdefghijklmnopqrstuvwx"} {
			if strings.Contains(s.Text, secret) {
				t.Errorf("step %q still holds a credential", s.Text)
			}
		}
		if !strings.Contains(s.Text, "[redacted]") {
			t.Errorf("step %q is not marked redacted", s.Text)
		}
	}
}

// A long run is paged: a page holds at most ConsoleReadRunStepMax steps and
// ConsoleReadRunPageBytes of text, More and Next are set exactly together, and
// Next echoed back as Before continues where the page stopped.
func TestALongRunIsPagedAndEachPageContinuesTheLast(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-long", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	var items []runItem
	for i := range 450 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %d", i)})
	}
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-long": rec}},
		runs:    map[string][]*lib.Envelope{"platform/t-long": runEvents(t, "t-long", items...)},
	}
	tok := keys.token(t, "dave", nil)
	var seen []string
	before := ""
	for page := 0; ; page++ {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-long", before))
		if ans.Code != "" || ans.Run == nil {
			t.Fatalf("page %d = %+v", page, ans)
		}
		if len(ans.Run.Steps) > lib.ConsoleReadRunStepMax {
			t.Fatalf("page %d holds %d steps", page, len(ans.Run.Steps))
		}
		for _, s := range ans.Run.Steps {
			seen = append(seen, s.Text)
		}
		if ans.More != (ans.Next != "") {
			t.Fatalf("page %d: more %v but next %q", page, ans.More, ans.Next)
		}
		if !ans.More {
			break
		}
		before = ans.Next
	}
	if len(seen) != 450 || seen[0] != "step 0" || seen[449] != "step 449" {
		t.Errorf("paged through %d steps (%q ... %q), want all 450 once, in order", len(seen), seen[0], seen[len(seen)-1])
	}

	// The byte bound: steps cut to the step bound fill a page before the
	// count bound does.
	big := strings.Repeat("x", lib.ConsoleReadRunStepTextMax*2)
	items = nil
	for range 100 {
		items = append(items, runItem{artifact: lib.ArtifactProgress, text: big})
	}
	reader.runs["platform/t-long"] = runEvents(t, "t-long", items...)
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-long", ""))
	total := 0
	for _, s := range ans.Run.Steps {
		total += len(s.Text)
		if !s.Truncated || len(s.Text) > lib.ConsoleReadRunStepTextMax {
			t.Fatalf("a long step is %d bytes, truncated %v", len(s.Text), s.Truncated)
		}
	}
	if total > lib.ConsoleReadRunPageBytes || !ans.More || len(ans.Run.Steps) >= 100 {
		t.Errorf("a page of long steps holds %d steps, %d bytes, more %v: want it stopped by the byte bound", len(ans.Run.Steps), total, ans.More)
	}
}

// What doesn't name a run, a channel, or a cursor the gateway wrote is
// malformed, never a first page; the ask can't name where the events are.
func TestARunAskThatNamesNoRunOrABadCursorIsMalformed(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-1", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-1": rec}},
		runs:    map[string][]*lib.Envelope{"platform/t-1": runEvents(t, "t-1", runItem{artifact: lib.ArtifactProgress, text: "one"})},
	}
	tok := keys.token(t, "dave", nil)
	for _, c := range []struct{ name, channel, job, task, before string }{
		{"no channel", "", "k8s-event", "t-1", ""},
		{"a conversation op as the channel", lib.ConsoleReadTranscript, "k8s-event", "t-1", ""},
		{"a job key with a separator", lib.ConsoleReadAlerts, "k8s.event", "t-1", ""},
		{"a wildcard task", lib.ConsoleReadAlerts, "k8s-event", "*", ""},
		{"no task", lib.ConsoleReadAlerts, "k8s-event", "", ""},
		{"a report cursor", lib.ConsoleReadAlerts, "k8s-event", "t-1", lib.FormatConsoleReportCursor(5)},
		{"zero", lib.ConsoleReadAlerts, "k8s-event", "t-1", "s1.0"},
		{"a leading zero", lib.ConsoleReadAlerts, "k8s-event", "t-1", "s1.01"},
		{"a sign", lib.ConsoleReadAlerts, "k8s-event", "t-1", "s1.-1"},
		{"not a number", lib.ConsoleReadAlerts, "k8s-event", "t-1", "s1.x"},
		{"a job key the bucket refuses", lib.ConsoleReadAlerts, "k8s%event", "t-1", ""},
		{"a task the bucket refuses", lib.ConsoleReadAlerts, "k8s-event", "t:1", ""},
		{"a non-ASCII job key", lib.ConsoleReadAlerts, "k8s-évent", "t-1", ""},
	} {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, c.channel, c.job, c.task, c.before))
		if ans.Code != lib.ConsoleReadMalformed || ans.Run != nil {
			t.Errorf("%s: %+v, want malformed", c.name, ans)
		}
	}
	// The ask has no field for an addressee or a subject: naming one is an
	// unknown field, refused before anything is read.
	raw := []byte(`{"token":"` + tok + `","channel":"alerts","jobKey":"k8s-event","taskId":"t-1","addressee":"other"}`)
	if ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, raw); ans.Code != lib.ConsoleReadMalformed {
		t.Errorf("an ask naming an addressee: %+v, want malformed", ans)
	}
}

// On the real bus: the run op reads the record from EVENT_REPORTS and the
// run's events from TASKS at the addressee the record names, through
// lib.Client.TasksGetEvents; a run TASKS doesn't hold answers expired.
func TestTheGatewayReadsARunsStepsOnTheBus(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	origin := &lib.Envelope{TaskID: "t-bus-run", ContextID: "ctx-bus-run", CorrelationID: "corr-bus-run"}
	publishStatusMessage(t, r, origin, lib.StateSubmitted, false, nil)
	publishArtifactUpdate(t, r, origin, lib.ArtifactThinking, []lib.Part{{Kind: "text", Text: "private reasoning"}}, false, true)
	publishArtifactUpdate(t, r, origin, lib.ArtifactProgress, []lib.Part{{Kind: "text", Text: "reading the event"}}, false, true)
	publishArtifactUpdate(t, r, origin, lib.ArtifactActivity, []lib.Part{activityDataPart(t, "kubectl", "kubectl describe pod web-0")}, false, true)
	publishStatusMessage(t, r, origin, lib.StateCompleted, true, nil)
	kv, err := r.client.KV(ctx, lib.EventReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	for _, task := range []string{"t-bus-run", "t-bus-gone"} {
		rec := crReport("k8s-event", task, "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
		rec.Profile = "platform"
		if _, err := putScheduledReport(ctx, kv, "k8s-event."+task, *rec, 0); err != nil {
			t.Fatal(err)
		}
	}
	src := gatewayReportSource{r.g}
	runs := gatewayConsoleReader{r.g, src, kvDirectChatsFreezer{r.g.reg, r.g.log}}
	person := *crPerson("dave")
	var ans lib.ConsoleReadAnswer
	waitFor(t, "the run's steps on TASKS", func() bool {
		ans = consoleRun(ctx, src, runs, person, lib.ConsoleReadAsk{Channel: lib.ConsoleReadAlerts, JobKey: "k8s-event", TaskID: "t-bus-run"})
		return ans.Run != nil && len(ans.Run.Steps) == 2
	})
	if got := stepKinds(ans.Run); got != "progress::reading the event | tool:kubectl:kubectl describe pod web-0" || ans.Run.State != string(lib.StateCompleted) {
		t.Errorf("run = %+v (%q)", ans.Run, got)
	}
	gone := consoleRun(ctx, src, runs, person, lib.ConsoleReadAsk{Channel: lib.ConsoleReadAlerts, JobKey: "k8s-event", TaskID: "t-bus-gone"})
	if gone.Code != "" || gone.Run == nil || !gone.Run.Expired {
		t.Errorf("a run TASKS doesn't hold = %+v, want expired", gone)
	}
}

// A record whose task id isn't the one asked for is not that run; the fold's
// state is the run's, over the record's; and the tool name is scrubbed too.
func TestARunsRecordTaskStateAndToolNameAreTheRunsOwn(t *testing.T) {
	keys := newCRKeys(t)
	wrong := crReport("k8s-event", "t-other", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	wrong.Profile = "platform"
	stale := crReport("k8s-event", "t-state", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	stale.Profile, stale.State = "platform", lib.StateWorking
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-1": wrong, "k8s-event.t-state": stale}},
		runs: map[string][]*lib.Envelope{
			"platform/t-1":     runEvents(t, "t-1", runItem{artifact: lib.ArtifactProgress, text: "x"}),
			"platform/t-other": runEvents(t, "t-other", runItem{artifact: lib.ArtifactProgress, text: "x"}),
			"platform/t-state": runEvents(t, "t-state",
				runItem{artifact: lib.ArtifactActivity, data: map[string]string{"tool": "GITHUB_TOKEN=" + token, "title": "t"}}, runItem{final: true}),
		},
	}
	tok := keys.token(t, "dave", nil)
	if ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-1", "")); ans.Code != lib.ConsoleReadNotFound {
		t.Errorf("a record for another task = %+v, want not found", ans)
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-state", ""))
	if ans.Run == nil || ans.Run.State != string(lib.StateCompleted) {
		t.Fatalf("run = %+v, want the fold's completed state over the record's working", ans)
	}
	if tool := ans.Run.Steps[0].Tool; strings.Contains(tool, token) || !strings.Contains(tool, "[redacted]") {
		t.Errorf("tool = %q, want the credential redacted", tool)
	}
}

// A page at its bounds, of text JSON escapes six bytes to one, still fits the
// bus's 1MiB message.
func TestTheWorstPageOfARunFitsOneBusMessage(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-big", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	var items []runItem
	for range lib.ConsoleReadRunStepMax {
		items = append(items, runItem{artifact: lib.ArtifactActivity, data: map[string]string{
			"tool": strings.Repeat("<", lib.ConsoleReadRunStepTextMax), "title": strings.Repeat("\x01", lib.ConsoleReadRunStepTextMax)}})
	}
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-big": rec}},
		runs:    map[string][]*lib.Envelope{"platform/t-big": runEvents(t, "t-big", items...)},
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, "dave", nil), lib.ConsoleReadAlerts, "k8s-event", "t-big", ""))
	b, err := json.Marshal(ans)
	if err != nil {
		t.Fatal(err)
	}
	if len(b) >= 1<<20 || !ans.More {
		t.Errorf("the worst page is %d bytes (more %v), want under 1MiB and stopped by the bound", len(b), ans.More)
	}
}

func activityDataPart(t *testing.T, tool, title string) lib.Part {
	t.Helper()
	b, err := json.Marshal(map[string]string{"tool": tool, "title": title})
	if err != nil {
		t.Fatal(err)
	}
	return lib.Part{Kind: "data", Data: b}
}

// A cursor past the run's end, which a page written before TASKS dropped the
// run's oldest events can carry, reads as the run's end; a state the protocol
// doesn't name is not passed on.
func TestACursorPastTheEndReadsAsTheEndAndAnUnknownStateIsDropped(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-1", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile, rec.State = "platform", lib.StateCompleted
	events := runEvents(t, "t-1", runItem{artifact: lib.ArtifactProgress, text: "one"})
	odd, _ := json.Marshal(lib.StatusUpdate{TaskID: "t-1", Status: lib.TaskStatus{State: lib.TaskState(strings.Repeat("<", 1000))}})
	events = append(events, &lib.Envelope{TaskID: "t-1", Kind: lib.KindStatusUpdate, Payload: odd})
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-1": rec}},
		runs:    map[string][]*lib.Envelope{"platform/t-1": events},
	}
	tok := keys.token(t, "dave", nil)
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, tok, lib.ConsoleReadAlerts, "k8s-event", "t-1", "s1.999"))
	if ans.Code != "" || ans.Run == nil || len(ans.Run.Steps) != 0 || ans.More || ans.Next != "" {
		t.Errorf("a cursor past the end = %+v, want the run with no steps and no next", ans)
	}
	if ans.Run != nil && ans.Run.State != string(lib.StateCompleted) {
		t.Errorf("state = %q, want the record's, not the executor's unknown one", ans.Run.State)
	}
}

// The model's thinking never reaches the run op's answer (#10231): not as a
// step, not as another kind, and not its text inside any step, on any page.
func TestARunsThinkingNeverReachesTheAnswer(t *testing.T) {
	keys := newCRKeys(t)
	rec := crReport("k8s-event", "t-think", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now())
	rec.Profile = "platform"
	const secret = "private reasoning the console must not show"
	items := []runItem{{artifact: lib.ArtifactThinking, text: secret}}
	for i := 0; i < lib.ConsoleReadRunStepMax+3; i++ {
		items = append(items,
			runItem{artifact: lib.ArtifactThinking, text: secret},
			runItem{artifact: lib.ArtifactProgress, text: fmt.Sprintf("step %d", i)},
		)
	}
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {"k8s-event.t-think": rec}},
		runs:    map[string][]*lib.Envelope{"platform/t-think": runEvents(t, "t-think", items...)},
	}
	before, pages, steps := "", 0, 0
	for {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadRun, runAsk(t, keys.token(t, "dave", nil), lib.ConsoleReadAlerts, "k8s-event", "t-think", before))
		if ans.Code != "" || ans.Run == nil {
			t.Fatalf("answer = %+v, want the run", ans)
		}
		for _, s := range ans.Run.Steps {
			if s.Kind == lib.ConsoleStepThinking || s.Kind != lib.ConsoleStepProgress || strings.Contains(s.Text, secret) {
				t.Fatalf("step %+v carries the thinking", s)
			}
			steps++
		}
		pages++
		if !ans.More {
			break
		}
		before = ans.Next
	}
	if steps != lib.ConsoleReadRunStepMax+3 || pages < 2 {
		t.Errorf("read %d steps over %d pages, want %d progress steps over at least 2", steps, pages, lib.ConsoleReadRunStepMax+3)
	}
}

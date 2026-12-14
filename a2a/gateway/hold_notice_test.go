package gateway

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// holdNoticeText is the hold notice's wording as these tests send it; the
// dispatcher's own wording is the dispatcher's (#4362).
const holdNoticeText = "queued: every worker for this profile is busy; it starts when one frees up"

// holdNotice is the profile dispatcher's hold notice for taskID: a non-final
// submitted status from DispatcherSession (lib.IsDispatcherHoldNotice).
func holdNotice(t *testing.T, taskID string) *lib.Envelope {
	t.Helper()
	payload, err := json.Marshal(lib.StatusUpdate{TaskID: taskID, ContextID: "ctx-" + taskID,
		Status: lib.TaskStatus{State: lib.StateSubmitted, Message: &lib.Message{Role: "agent", MessageID: "m-hold-" + taskID,
			Parts: []lib.Part{{Kind: "text", Text: holdNoticeText}}}}})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: lib.DispatcherSession, AgentType: "a2a-dispatcher"},
		taskID, "ctx-"+taskID, "corr-"+taskID, payload)
	if err != nil {
		t.Fatal(err)
	}
	return env
}

// publishRaw stores env on subject in the TASKS stream, as the dispatcher's
// own publish would.
func publishRaw(t *testing.T, url, subject string, env *lib.Envelope) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := js.Publish(ctx, subject, data); err != nil {
		t.Fatal(err)
	}
}

// shownTexts is everything the rig's adapter showed: its posts and its edits.
func shownTexts(r *rig) []string {
	return append(r.adapter.postTexts(), r.adapter.editTexts()...)
}

// relayOne hands env, read on subject at seq, to the relay for conv.
func relayOne(r *cutoffRig, conv, subject string, env *lib.Envelope, seq uint64) {
	r.g.relayBatch(conv, []relayItem{{env: env, subject: subject,
		d: &stampedDelivery{fakeDelivery: fakeDelivery{env: env, subj: subject, seq: seq}, at: time.Now()}}})
}

// executorStatus is the executor's own non-final status for taskID, with no
// message.
func executorStatus(t *testing.T, taskID string, state lib.TaskState) *lib.Envelope {
	t.Helper()
	payload, err := json.Marshal(lib.StatusUpdate{TaskID: taskID, ContextID: "ctx-" + taskID, Status: lib.TaskStatus{State: state}})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: cutoffProfileAddressee}, taskID, "ctx-"+taskID, "corr-"+taskID, payload)
	if err != nil {
		t.Fatal(err)
	}
	return env
}

// The hold notice goes on the turn's status line, as the busy notice does
// (chat UX: one live line, updated in place), not in a message of its own.
// The executor's own submitted render doesn't replace it; the task's start
// does (#4362).
func TestTheHoldNoticeGoesOnTheStatusLine(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	conv := "discord:hold/line"
	rec := cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true)
	rec.ActiveTask.StatusMsgID = "line-held"
	r.putRecord(t, rec)
	supervisor := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
	events := lib.TaskEventsSubject(cutoffProfileAddressee, cutoffProfileTask)
	last := func() string {
		edits := r.adapter.editsOf("line-held")
		if len(edits) == 0 {
			return ""
		}
		return edits[len(edits)-1]
	}

	relayOne(r, conv, supervisor, holdNotice(t, cutoffProfileTask), 841)
	waitFor(t, "the notice on the line", func() bool { return last() == "⏳ "+holdNoticeText })
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, holdNoticeText) {
			t.Fatalf("the hold notice was posted beside the line: %q", p)
		}
	}

	relayOne(r, conv, events, executorStatus(t, cutoffProfileTask, lib.StateSubmitted), 842)
	time.Sleep(300 * time.Millisecond)
	if got := last(); got != "⏳ "+holdNoticeText {
		t.Fatalf("the executor's submitted render replaced the notice: %q", got)
	}

	relayOne(r, conv, events, executorStatus(t, cutoffProfileTask, lib.StateWorking), 843)
	waitFor(t, "the start replacing the notice", func() bool {
		got := last()
		return got != "" && !strings.Contains(got, holdNoticeText)
	})
}

// The dispatcher's hold notice is shown to the room once: a second copy of
// it (a dispatcher that restarted mid-hold, or held the task again) isn't
// posted again (#4362).
func TestTheDispatchersHoldNoticeIsPostedOnce(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	conv := "discord:hold/once"
	r.putRecord(t, cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true))
	subject := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
	for i, seq := range []uint64{801, 802} {
		env := holdNotice(t, cutoffProfileTask)
		d := &stampedDelivery{fakeDelivery: fakeDelivery{env: env, subj: subject, seq: seq}, at: time.Now()}
		r.g.relayBatch(conv, []relayItem{{env: env, subject: subject, d: d}})
		if i == 0 {
			waitFor(t, "the hold notice", postedContaining(r.rig, holdNoticeText))
		}
	}
	time.Sleep(300 * time.Millisecond)
	n := 0
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, holdNoticeText) {
			n++
			if p != "⏳ "+holdNoticeText {
				t.Errorf("the hold notice posted as %q, want it as its own words", p)
			}
		}
	}
	if n != 1 {
		t.Fatalf("the hold notice was posted %d times, want once", n)
	}
	if got := r.terminalsFor(cutoffProfileTask); len(got) != 0 {
		t.Fatalf("a hold notice counted as a terminal: %+v", got)
	}
}

// A held profile task whose stream has only the dispatcher's hold notice is
// still one that never started: past FirstEventGrace the heal releases it
// with the never-started notice and writes its stop record, as it did
// before the notice existed (#4362).
func TestAHeldTaskWithOnlyTheHoldNoticeStillHealsAsNeverStarted(t *testing.T) {
	r := startProfileRig(t)
	conv := "discord:hold/heal"
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-held", Kind: "dm", LastActivity: time.Now().UTC(), Addressee: "chat",
		ActiveTask: &ActiveTask{TaskID: "task-held", CorrelationID: "corr-held", Ask: "look at prod",
			SubmittedAt: time.Now().Add(-(defaultFirstEventGrace + time.Minute))},
		Tasks: []TaskRef{{ID: "task-held", Addressee: "chat", Tier: "read", CorrelationID: "corr-held"}},
	}
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	publishRaw(t, r.url, lib.ProfileSupervisorSubject("chat", "task-held"), holdNotice(t, "task-held"))

	// The stream isn't empty, but what's on it is only the notice.
	stream, err := r.g.client.JetStream().Stream(context.Background(), lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	probe, err := r.g.probeTask(context.Background(), stream, "chat", "task-held")
	if err != nil || !probe.empty {
		t.Fatalf("probe = %+v (%v), want empty: a hold notice isn't a first event", probe, err)
	}
	if empty, err := r.g.taskStreamEmpty(context.Background(), "chat", "task-held"); err != nil || !empty {
		t.Fatalf("taskStreamEmpty = %v (%v), want true", empty, err)
	}

	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-hold", Text: "how is the fleet?"}
	waitFor(t, "the never-started notice", postedContaining(r, "has produced nothing on its event stream"))
	waitFor(t, "the stop record", func() bool {
		stop, ok := dispatchStopFor(t, r.url, "chat", "task-held")
		return ok && stop.TaskID == "task-held"
	})
}

// A stale task whose stream has only the dispatcher's hold notice never
// started, so the busy count leaves it out, as it leaves out a task with no
// event at all (#4362).
func TestBusyCountLeavesOutATaskWithOnlyTheHoldNotice(t *testing.T) {
	r := startRigWith(t, func(c *Config) { c.FirstEventGrace = time.Minute })
	held := seedFixedRouteTask(t, r, "discord:g1/held", 2*time.Minute)
	started := seedFixedRouteTask(t, r, "discord:g1/started", 2*time.Minute)
	publishFirstEvent(t, r, started)
	// The dispatcher writes only profile tasks, but the busy count reads
	// every head a task has, so a notice on the supervisor subject a fixed
	// route has would be read past the same way.
	publishRaw(t, r.url, lib.TaskSupervisorSubject("platform", held.ActiveTask.TaskID), holdNotice(t, held.ActiveTask.TaskID))

	n, err := r.g.fixedRouteBacklog(context.Background(), "")
	if err != nil {
		t.Fatal(err)
	}
	if n != 1 {
		t.Fatalf("backlog = %d, want 1 (the started task; the held one never started)", n)
	}
}

// A hold notice that trails the task's start is stale: the room isn't told
// the task is queued once it is running (#4362).
func TestAHoldNoticeAfterTheTaskStartedIsNotPosted(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	conv := "discord:hold/late"
	r.putRecord(t, cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true))
	payload, err := json.Marshal(lib.StatusUpdate{TaskID: cutoffProfileTask, ContextID: "ctx-" + cutoffProfileTask,
		Status: lib.TaskStatus{State: lib.StateWorking, Message: &lib.Message{Role: "agent", MessageID: "m-working",
			Parts: []lib.Part{{Kind: "text", Text: "looking at the fleet"}}}}})
	if err != nil {
		t.Fatal(err)
	}
	working, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: cutoffProfileAddressee}, cutoffProfileTask,
		"ctx-"+cutoffProfileTask, "corr-"+cutoffProfileTask, payload)
	if err != nil {
		t.Fatal(err)
	}
	events := lib.TaskEventsSubject(cutoffProfileAddressee, cutoffProfileTask)
	r.g.relayBatch(conv, []relayItem{{env: working, subject: events,
		d: &stampedDelivery{fakeDelivery: fakeDelivery{env: working, subj: events, seq: 811}, at: time.Now()}}})
	waitFor(t, "the executor's status", postedContaining(r.rig, "looking at the fleet"))

	notice := holdNotice(t, cutoffProfileTask)
	supervisor := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
	r.g.relayBatch(conv, []relayItem{{env: notice, subject: supervisor,
		d: &stampedDelivery{fakeDelivery: fakeDelivery{env: notice, subj: supervisor, seq: 812}, at: time.Now()}}})
	time.Sleep(300 * time.Millisecond)
	for _, p := range shownTexts(r.rig) {
		if strings.Contains(p, holdNoticeText) {
			t.Fatalf("a hold notice after the task started was shown: %q", p)
		}
	}
}

// A door conversation doesn't get the hold notice: the inject door and the
// A2A door read every post of a task as its output (busyNoticeBackend), so
// the notice would be graded or returned as part of the answer (#4362).
func TestADoorConversationGetsNoHoldNotice(t *testing.T) {
	t.Parallel()
	for _, conv := range []string{injectKeyPrefix + "hold/door", a2aKeyPrefix + "caller:ctx-hold"} {
		t.Run(conv, func(t *testing.T) {
			r := startCutoffRig(t, time.Now().Add(-time.Minute))
			r.putRecord(t, cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true))
			notice := holdNotice(t, cutoffProfileTask)
			supervisor := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
			r.g.relayBatch(conv, []relayItem{{env: notice, subject: supervisor,
				d: &stampedDelivery{fakeDelivery: fakeDelivery{env: notice, subj: supervisor, seq: 821}, at: time.Now()}}})
			time.Sleep(300 * time.Millisecond)
			for _, p := range shownTexts(r.rig) {
				if strings.Contains(p, holdNoticeText) {
					t.Fatalf("the door conversation got the hold notice: %q", p)
				}
			}
		})
	}
}

// A hold-notice look-alike on the events subject, which a profile worker can
// write for the task that it runs, is not the dispatcher's notice: the task
// it is on has started as far as the probe is concerned (#4362).
func TestAHoldNoticeLookAlikeOnTheEventsSubjectIsAFirstEvent(t *testing.T) {
	r := startProfileRig(t)
	publishRaw(t, r.url, lib.TaskEventsSubject("chat", "task-lookalike"), holdNotice(t, "task-lookalike"))
	stream, err := r.g.client.JetStream().Stream(context.Background(), lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	probe, err := r.g.probeTask(context.Background(), stream, "chat", "task-lookalike")
	if err != nil || probe.empty {
		t.Fatalf("probe = %+v (%v), want not empty: only the supervisor subject carries the notice", probe, err)
	}
	if empty, err := r.g.taskStreamEmpty(context.Background(), "chat", "task-lookalike"); err != nil || empty {
		t.Fatalf("taskStreamEmpty = %v (%v), want false", empty, err)
	}
}

// A held child of a fan-out batch posts no hold notice: a batch into a full
// pool would put one line per child in the parent's room (#4362).
func TestAFanOutChildPostsNoHoldNotice(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	conv := "discord:hold/batch"
	rec := cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true)
	rec.Tasks[0].Role, rec.Tasks[0].BatchIndex, rec.Tasks[0].ParentTaskID = taskRoleChild, 1, "task-batch-parent"
	if !rec.fanOutChild(rec.Tasks[0]) {
		t.Fatal("the fixture isn't a fan-out child")
	}
	r.putRecord(t, rec)
	notice := holdNotice(t, cutoffProfileTask)
	supervisor := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
	r.g.relayBatch(conv, []relayItem{{env: notice, subject: supervisor,
		d: &stampedDelivery{fakeDelivery: fakeDelivery{env: notice, subj: supervisor, seq: 831}, at: time.Now()}}})
	time.Sleep(300 * time.Millisecond)
	for _, p := range shownTexts(r.rig) {
		if strings.Contains(p, holdNoticeText) {
			t.Fatalf("a fan-out child showed the hold notice: %q", p)
		}
	}
}

// A hold notice for a task that isn't the turn's own active task shows
// nowhere: the line the room is watching belongs to another task, and the
// notice must not overwrite it (#4362).
func TestAHoldNoticeForATaskThatIsNotTheActiveOneShowsNowhere(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	conv := "discord:hold/other"
	rec := cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true)
	rec.ActiveTask = &ActiveTask{TaskID: "task-current", CorrelationID: "corr-task-current", SubmittedAt: time.Now(), StatusMsgID: "line-current"}
	rec.Tasks = append(rec.Tasks, TaskRef{ID: "task-current", Addressee: cutoffProfileAddressee, CorrelationID: "corr-task-current", StartedAt: time.Now()})
	r.putRecord(t, rec)
	relayOne(r, conv, lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask), holdNotice(t, cutoffProfileTask), 851)
	time.Sleep(300 * time.Millisecond)
	for _, p := range shownTexts(r.rig) {
		if strings.Contains(p, holdNoticeText) {
			t.Fatalf("a hold notice for a task that isn't the active one was shown: %q", p)
		}
	}
}

// A direct profile turn whose line shows the hold notice is closed in place at
// FirstEventGrace, as a delegated child's is: no ⏳ left, and no separate
// never-started post with the task's id. The close is an edit of the same
// message, the one whose first frame carried the task id, so a client keeps
// the id (#4362).
func TestTheGraceClosesADirectTurnsHoldNoticeLineInPlace(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	ctx := context.Background()
	conv := "discord:hold/direct-grace"
	rec := cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, true)
	rec.ActiveTask.StatusMsgID = "line-direct"
	r.putRecord(t, rec)
	relayOne(r, conv, lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask), holdNotice(t, cutoffProfileTask), 861)
	waitFor(t, "the notice on the line", func() bool {
		edits := r.adapter.editsOf("line-direct")
		return len(edits) > 0 && strings.Contains(edits[len(edits)-1], holdNoticeText)
	})
	got, err := r.g.reg.Get(ctx, conv)
	if err != nil || got.ActiveTask.WaitingNoticeAt.IsZero() {
		t.Fatalf("the hold notice's line wasn't recorded as a waiting line (%v), so the grace can't close it in place", err)
	}
	got.ActiveTask.SubmittedAt = time.Now().Add(-(r.g.cfg.FirstEventGrace + time.Minute))
	if err := r.g.reg.Put(ctx, got); err != nil {
		t.Fatal(err)
	}
	r.g.reapOnce(ctx)
	edits := r.adapter.editsOf("line-direct")
	last := edits[len(edits)-1]
	if strings.Contains(last, "⏳") || !strings.Contains(last, "**didn't start**") {
		t.Fatalf("the line at the grace = %q, want it closed in place", last)
	}
	if posts := noticePosts(r.adapter, cutoffProfileTask); len(posts) != 0 {
		t.Fatalf("the grace posted the never-started notice beside the closed line: %q", posts)
	}
	// The separate post named the task id and the closed line doesn't, so
	// support finds the task from the gateway's log at the grace instead.
	found := false
	for _, rec := range logRecords(t, r.logs, "no first event inside the grace; told the conversation") {
		if rec["taskId"] == cutoffProfileTask && rec["conversation"] == conv {
			found = true
		}
	}
	if !found {
		t.Fatal("the grace closed the line without logging the task id, so nothing left names the task that never started")
	}
}

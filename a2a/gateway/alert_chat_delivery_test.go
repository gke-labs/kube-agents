package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// The delivery of an alert route's run that names a chat delivery
// (docs/designs/scheduling-on-profiles.md, section 4, item 6).

const (
	alertTrigger      = "alert-webhook/datadog-prod"
	alertRunKey       = alertTrigger + "/3f9a1c"
	alertConversation = triggerConversationPrefix + alertRunKey
	alertJobKey       = "datadog-prod-3f9a1c"
	alertReportText   = "Checkout pods are out of memory.\n\nOption A: raise the memory limit.\nOption B: roll back the release."
)

// alertPost is one post an alertReporter took.
type alertPost struct {
	thread, text string
	chat         json.RawMessage
	// incidentSource is the incident source the route posted the report
	// with, which the post is kept with for the relay.
	incidentSource string
}

// alertReporter is a Slack home channel that opens a thread for each new
// message (t1, t2, ...) and replies on the thread it is given, but for the
// thread refuse names, whose replies it turns down.
type alertReporter struct {
	mu     sync.Mutex
	posts  []alertPost
	opened int
	refuse string
}

func (f *alertReporter) homeChannel() string { return "C0HOME" }

func (f *alertReporter) Backend() string { return lib.NotifyPlatformSlack }

func (f *alertReporter) postHomeReport(_ context.Context, home, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.posts = append(f.posts, alertPost{thread, text, chat, incidentSource})
	if thread != "" && thread == f.refuse {
		return homePost{}, errors.New("slack answered thread_not_found")
	}
	if thread == "" {
		f.opened++
		thread = fmt.Sprintf("t%d", f.opened)
	}
	return homePost{Platform: lib.NotifyPlatformSlack, ChatID: home, ThreadID: thread, MessageID: "m" + thread}, nil
}

func (f *alertReporter) all() []alertPost {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]alertPost(nil), f.posts...)
}

// alertRun is a finished run of an alert route whose delivery mode is mode.
func alertRun(taskID, mode string) (*SessionRecord, TaskRef, lib.StatusUpdate) {
	d := &lib.ScheduleDelivery{Mode: mode, JobKey: alertJobKey}
	rec := &SessionRecord{Key: alertConversation, Delivery: d}
	ref := TaskRef{ID: taskID, Addressee: "cluster", Delivery: d, TriggerOrigin: lib.TriggerOriginBuiltin,
		Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: alertTrigger}}
	return rec, ref, lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
}

// alertRig is a rig whose gateway posts to an alertReporter on a test clock,
// keeping incidents in a recorder.
func alertRig(t *testing.T) (*rig, *alertReporter, *testClock, *incidentRecorder) {
	t.Helper()
	r := startRig(t)
	home := &alertReporter{}
	clock := &testClock{at: time.Date(2026, 11, 16, 9, 0, 0, 0, time.UTC)}
	incidents := &incidentRecorder{}
	r.g.setHomeReporters(home)
	r.g.scheduleClock = clock.now
	r.g.reportIncidents = incidents
	return r, home, clock, incidents
}

// deliverAlert delivers one alert chat run that ended in state with result
// on r, failing the test if it is handed back, and returns its record. The
// record of an alert chat run is in EVENT_REPORTS, and SCHEDULED_REPORTS
// holds none of it.
func deliverAlert(t *testing.T, r *rig, taskID, result string, state lib.TaskState) *ScheduledReport {
	t.Helper()
	rec, ref, s := alertRun(taskID, lib.ScheduleDeliveryChat)
	s.Status.State = state
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, result, terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatalf("%s was handed back", taskID)
	}
	if got := readScheduledReport(t, r, alertJobKey, taskID); got != nil {
		t.Fatalf("an alert chat run reached SCHEDULED_REPORTS: %+v", got)
	}
	return readEventReport(t, r, alertJobKey, taskID)
}

// scheduleThreadAt is the thread recorded under key, nil for none.
func scheduleThreadAt(t *testing.T, g *Gateway, key string) *ScheduleThread {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	thread, _, _, err := getScheduleThread(g.threadStore(ctx), key)
	if err != nil {
		t.Fatal(err)
	}
	return thread
}

// An alert route's run with a chat delivery posts the text of its result to
// the home channel, records its thread under the job key alone, with no
// date, and keeps the report of the post. A later post of the same job key,
// on another UTC day, replies in that thread.
func TestAnAlertChatRunPostsItsResultInTheOneThreadOfItsJobKey(t *testing.T) {
	t.Parallel()
	r, home, clock, incidents := alertRig(t)
	rep := deliverAlert(t, r, "task-00000000000000a1", alertReportText, lib.StateCompleted)
	if rep == nil || rep.Status != scheduledPosted || rep.ChatID != "C0HOME" || rep.ThreadID != "t1" || rep.TriggerName != alertTrigger {
		t.Fatalf("record = %+v, want posted in t1 for %s", rep, alertTrigger)
	}
	posts := home.all()
	if len(posts) != 1 || posts[0].thread != "" || posts[0].text != alertReportText || len(posts[0].chat) != 0 {
		t.Fatalf("posts = %+v, want the text of the result once, as a new message", posts)
	}
	if got := scheduleThreadAt(t, r.g, alertJobKey); got == nil || got.ThreadID != "t1" || got.ChatID != "C0HOME" || got.IncidentSource != lib.IncidentSourceAlert {
		t.Fatalf("thread under the job key alone = %+v, want t1 with the alert runs' incident source", got)
	}
	if got := scheduleThreadAt(t, r.g, scheduleThreadKey(alertJobKey, clock.now())); got != nil {
		t.Fatalf("a thread is recorded under the job key and the UTC day: %+v", got)
	}
	want := lib.NotifyPlatformSlack + "|C0HOME|t1|" + alertReportText
	if kept := incidents.all(); len(kept) != 1 || kept[0] != want {
		t.Fatalf("incidents = %q, want the report kept for its thread", kept)
	}
	if sources := incidents.keptSources(); len(sources) != 1 || sources[0] != lib.IncidentSourceAlert {
		t.Fatalf("incident sources = %q, want the report kept under %q", sources, lib.IncidentSourceAlert)
	}

	clock.set(clock.now().Add(26 * time.Hour))
	deliverAlert(t, r, "task-00000000000000a2", "The memory limit is raised.", lib.StateCompleted)
	posts = home.all()
	if len(posts) != 2 || posts[1].thread != "t1" || posts[1].text != "The memory limit is raised." {
		t.Fatalf("posts = %+v, want the next day's post as a reply in t1", posts)
	}
	if sources := incidents.keptSources(); len(sources) != 2 || sources[1] != lib.IncidentSourceAlert {
		t.Fatalf("incident sources = %q, want the reply kept under %q, the source of its thread's record", sources, lib.IncidentSourceAlert)
	}
}

// A thread recorded before the record named an incident source holds a row
// a scheduled report's source wrote. An alert run's post that replies in it
// is kept as that row was, with no source named, so the store replaces the
// row and a reply under it reads the newest report; the record is not
// rewritten. A post that lands as a new message has no earlier row, and is
// kept under the alert runs' source; where it becomes the key's thread, the
// record names that source.
func TestAnAlertPostInAThreadRecordedWithNoSourceIsKeptAsItsRowWas(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		recordedChat string // the chat of the record, whose thread is t0
		refuse       string // the thread that refuses a reply
		wantPosts    string // the thread of each post, in order
		wantSource   string // the source the report is kept under
		wantRecord   string // the record's thread and incident source, after
	}{
		"a reply in the recorded thread":                              {"C0HOME", "", `["t0"]`, "", "t0|"},
		"a new message, the recorded thread being in another channel": {"C0OLD", "", `[""]`, lib.IncidentSourceAlert, "t0|"},
		"a new message, the recorded thread refusing the reply":       {"C0HOME", "t0", `["t0" ""]`, lib.IncidentSourceAlert, "t1|" + lib.IncidentSourceAlert},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, home, clock, incidents := alertRig(t)
			home.refuse = c.refuse
			recorded := ScheduleThread{Platform: lib.NotifyPlatformSlack, ChatID: c.recordedChat, ThreadID: "t0", CreatedAt: clock.now()}
			if _, err := putScheduleThread(r.g.threadStore(context.Background()), alertJobKey, recorded, 0); err != nil {
				t.Fatal(err)
			}
			if rep := deliverAlert(t, r, "task-00000000000000b1", alertReportText, lib.StateCompleted); rep == nil || rep.Status != scheduledPosted {
				t.Fatalf("record = %+v, want posted", rep)
			}
			var threads []string
			for _, post := range home.all() {
				threads = append(threads, post.thread)
			}
			if got := fmt.Sprintf("%q", threads); got != c.wantPosts {
				t.Fatalf("posts went to the threads %s, want %s", got, c.wantPosts)
			}
			if sources := incidents.keptSources(); len(sources) != 1 || sources[0] != c.wantSource {
				t.Fatalf("incident sources = %q, want the report kept under %q", sources, c.wantSource)
			}
			if got := scheduleThreadAt(t, r.g, alertJobKey); got == nil || got.ThreadID+"|"+got.IncidentSource != c.wantRecord {
				t.Fatalf("thread record = %+v, want thread and incident source %q", got, c.wantRecord)
			}
		})
	}
}

// An alert run that did not complete posts the gateway's failure line, as a
// schedule's run does.
func TestAnAlertChatRunThatFailedPostsTheFailureLine(t *testing.T) {
	t.Parallel()
	r, home, _, _ := alertRig(t)
	rep := deliverAlert(t, r, "task-00000000000000b1", "", lib.StateFailed)
	if rep == nil || rep.Status != scheduledPosted || rep.State != lib.StateFailed {
		t.Fatalf("record = %+v, want a failed run that posted", rep)
	}
	want := terminalNotice(lib.StateFailed, "")
	if posts := home.all(); len(posts) != 1 || posts[0].text != want || len(posts[0].chat) != 0 {
		t.Fatalf("posts = %+v, want %q once", posts, want)
	}
}

// A redelivered terminal of an alert run that posted reads the run's record
// in EVENT_REPORTS and posts nothing again.
func TestARedeliveredTerminalOfAPostedAlertRunPostsNothing(t *testing.T) {
	t.Parallel()
	r, home, _, _ := alertRig(t)
	const taskID = "task-00000000000000b2"
	if rep := deliverAlert(t, r, taskID, alertReportText, lib.StateCompleted); rep == nil || rep.Status != scheduledPosted || rep.Attempts != 1 {
		t.Fatalf("record = %+v, want posted after one attempt", rep)
	}
	if rep := deliverAlert(t, r, taskID, alertReportText, lib.StateCompleted); rep == nil || rep.Status != scheduledPosted || rep.Attempts != 1 {
		t.Fatalf("record after the redelivery = %+v, want it as it was", rep)
	}
	if posts := home.all(); len(posts) != 1 {
		t.Fatalf("posts = %+v, want the one post of the first delivery", posts)
	}
}

// With no home channel the alert run posts nothing, and its report is kept
// in the store as stored_no_home.
func TestAnAlertChatRunWithNoHomeChannelIsStored(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	home := &fakeHomeReporter{home: ""}
	r.g.setHomeReporters(home)
	rep := deliverAlert(t, r, "task-00000000000000d1", alertReportText, lib.StateCompleted)
	if rep == nil || rep.Status != scheduledStoredNoHome || rep.Text != alertReportText {
		t.Fatalf("record = %+v, want stored_no_home with the report", rep)
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("posted %q", posts)
	}
}

// Which runs go through the delivery: each run of a schedule, an event run
// with a thread delivery, and an alert route's run with a chat delivery. The
// run of another event kind with a chat delivery does not, as before.
func TestOnlyAnAlertRouteDeliversAnEventRunWithAChatDelivery(t *testing.T) {
	t.Parallel()
	entry := func(trigger, mode string) TaskRef {
		return TaskRef{ID: "task-00000000000000e1", Delivery: &lib.ScheduleDelivery{Mode: mode, JobKey: "job"},
			Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: trigger}}
	}
	for _, c := range []struct {
		name, conversation, trigger, mode string
		delivers, alert                   bool
		// eventRecord is whether recordEventReport writes the run: each run on
		// an event conversation but the alert chat run, whose delivery record
		// is its event record.
		eventRecord bool
	}{
		{"a schedule's run", scheduleConversation, "schedule/compliance-audit", lib.ScheduleDeliveryChat, true, false, false},
		{"an alert run, chat", alertConversation, alertTrigger, lib.ScheduleDeliveryChat, true, true, false},
		{"an alert run, local", alertConversation, alertTrigger, lib.ScheduleDeliveryLocal, false, false, true},
		{"an alert run, thread", alertConversation, alertTrigger, lib.ScheduleDeliveryThread, true, false, true},
		{"another event kind, chat", "trigger:event-watcher/k8s-event/evt-1", "event-watcher/k8s-event", lib.ScheduleDeliveryChat, false, false, true},
		{"another event kind, thread", "trigger:event-watcher/k8s-event/evt-1", "event-watcher/k8s-event", lib.ScheduleDeliveryThread, true, false, true},
		{"a source whose name only starts like the alert source", "trigger:alert-webhooks/k8s/evt-1", "alert-webhooks/k8s", lib.ScheduleDeliveryChat, false, false, true},
		{"a schedule named like the alert source", "trigger:schedule/kubeagents-system/alert-webhook", "schedule/alert-webhook", lib.ScheduleDeliveryChat, true, false, false},
		{"a chat conversation", "slack:C0HOME:1763100000.000100", alertTrigger, lib.ScheduleDeliveryChat, false, false, false},
	} {
		rec, ref := &SessionRecord{Key: c.conversation}, entry(c.trigger, c.mode)
		if got := deliversRunReport(rec, ref); got != c.delivers {
			t.Errorf("%s: deliversRunReport = %v, want %v", c.name, got, c.delivers)
		}
		if got := alertChatRun(rec, ref); got != c.alert {
			t.Errorf("%s: alertChatRun = %v, want %v", c.name, got, c.alert)
		}
		if got := recordsEventRun(rec, ref, false); got != c.eventRecord {
			t.Errorf("%s: recordsEventRun = %v, want %v", c.name, got, c.eventRecord)
		}
		bucket := lib.ScheduledReportsBucket
		if c.alert {
			bucket = lib.EventReportsBucket
		}
		if got := (&Gateway{}).deliveryStore(context.Background(), rec, ref).bucket; got != bucket {
			t.Errorf("%s: the delivery record goes to %s, want %s", c.name, got, bucket)
		}
	}
	// A run with no delivery on its entry reads the conversation's.
	rec := &SessionRecord{Key: alertConversation, Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: alertJobKey}}
	ref := TaskRef{Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: alertTrigger}}
	if !alertChatRun(rec, ref) || !deliversRunReport(rec, ref) {
		t.Error("an alert run whose delivery is on the conversation alone is not delivered")
	}
	// A run whose entry names no trigger is no alert run.
	if alertChatRun(rec, TaskRef{}) {
		t.Error("a run with no recorded trigger reads as an alert run")
	}
}

// A schedule's run keeps the thread key of its job key and the UTC day.
func TestAScheduledRunKeepsTheThreadKeyOfItsDay(t *testing.T) {
	t.Parallel()
	r, home, clock, _ := alertRig(t)
	const taskID = "task-00000000000000f1"
	rec, ref, s := scheduledChatRun(taskID)
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	if posts := home.all(); len(posts) != 1 || posts[0].text != "Two findings." {
		t.Fatalf("posts = %+v, want the report once", posts)
	}
	if got := scheduleThreadAt(t, r.g, scheduleThreadKey("compliance-audit", clock.now())); got == nil || got.ThreadID != "t1" {
		t.Fatalf("day thread = %+v, want t1", got)
	}
	if got := scheduleThreadAt(t, r.g, "compliance-audit"); got != nil {
		t.Fatalf("a thread is recorded under the job key alone: %+v", got)
	}
}

// An event run with a thread delivery posts into the thread it names, as
// before, and records no thread under its job key.
func TestAThreadDeliveryOfAnEventRunRecordsNoThreadUnderItsJobKey(t *testing.T) {
	t.Parallel()
	r, home, _, _ := threadRig(t)
	const taskID = "task-00000000000000f2"
	rec, ref, s := threadRun(taskID, threadDelivery())
	rec.Key = "trigger:event-watcher/k8s-event/evt-1"
	ref.Requester.Subject = "event-watcher/k8s-event"
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage: the pod is out of memory.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	got := readScheduledReport(t, r, threadDelivJob, taskID)
	if got == nil || got.Status != scheduledPosted || got.ThreadID != alertThreadTS {
		t.Fatalf("record = %+v, want posted in %s", got, alertThreadTS)
	}
	if posts := home.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
		t.Fatalf("posts = %+v, want one reply in the named thread", posts)
	}
	if thread := scheduleThreadAt(t, r.g, threadDelivJob); thread != nil {
		t.Fatalf("a thread is recorded under the job key alone: %+v", thread)
	}
}

// Through the ingress and the relay: the run of an admitted alert route
// posts the text of its result to the home channel. Its one record, with the
// outcome of the post, is in EVENT_REPORTS, and SCHEDULED_REPORTS holds none
// of it. The chat message that a worker's result carries does not post: the
// post has the text and no card. The run of another event kind with a chat
// delivery posts nothing.
func TestAnAlertRunsResultReachesTheHomeChannelThroughTheRelay(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) {
		c.TriggerEventKinds = []string{alertTrigger, "event-watcher/k8s-event"}
	})
	home := &alertReporter{}
	tr.g.setHomeReporters(home)
	ctx := context.Background()

	s := goodEventSubmit("k8s-event", "evt-1")
	s.Trigger.Name, s.IdempotencyKey, s.Delivery.JobKey = alertTrigger, alertRunKey, alertJobKey
	reply := tr.submit(t, "alert-webhook", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	exec := tr.execFor(t, &origin, s.Profile)
	// The result as a worker publishes it: its text, and a chat message with
	// choices on the last chunk.
	card, err := chatmsg.Part(chatmsg.Result, chatmsg.Message{
		Schema:   chatmsg.Schema,
		Headline: "Checkout pods are out of memory.",
		Choices:  []chatmsg.Choice{{Text: "Raise the memory limit"}, {Text: "Roll back the release"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	payload, err := json.Marshal(lib.ArtifactUpdate{TaskID: origin.TaskID, ContextID: origin.ContextID,
		Artifact:  lib.Artifact{ArtifactID: "artifact-" + origin.TaskID, Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: alertReportText}, card}},
		LastChunk: true})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewArtifactUpdateEnvelope(lib.Party{Session: s.Profile, AgentType: "test-executor"},
		origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := tr.bus.Publish(ctx, lib.TaskEventsSubject(s.Profile, origin.TaskID), env); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}

	var rep *ScheduledReport
	waitFor(t, "the posted record in EVENT_REPORTS", func() bool {
		rep = readEventReport(t, tr.rig, alertJobKey, reply.TaskID)
		return rep != nil && rep.Status == scheduledPosted
	})
	if rep.TriggerName != alertTrigger || rep.Text != alertReportText || rep.ThreadID != "t1" || len(rep.Chat) != 0 {
		t.Fatalf("record = %+v, want the text of the result posted in t1 with no card", rep)
	}
	posts := home.all()
	if len(posts) != 1 || posts[0].text != alertReportText || posts[0].thread != "" || len(posts[0].chat) != 0 {
		t.Fatalf("posts = %+v, want the text once as a new message, with no card", posts)
	}
	if got := scheduleThreadAt(t, tr.g, alertJobKey); got == nil || got.ThreadID != "t1" {
		t.Fatalf("thread under the job key alone = %+v, want t1", got)
	}
	// The terminal has ended: the record is still the delivery's, with no
	// second write over it, and the schedules' bucket has no record of the run.
	waitForRecord(t, tr.rig, alertConversation, "the run's terminal", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })
	if after := readEventReport(t, tr.rig, alertJobKey, reply.TaskID); after == nil || after.Status != scheduledPosted || after.Attempts != 1 {
		t.Fatalf("event record after the terminal = %+v, want the posted delivery record", after)
	}
	if got := readScheduledReport(t, tr.rig, alertJobKey, reply.TaskID); got != nil {
		t.Fatalf("an alert chat run reached SCHEDULED_REPORTS: %+v", got)
	}

	// Another event kind with a chat delivery: recorded, and nothing posts.
	other := goodEventSubmit("k8s-event", "evt-2")
	otherReply := tr.submit(t, "event-watcher", other)
	if otherReply.Refused != nil {
		t.Fatalf("refused: %+v", otherReply.Refused)
	}
	waitFor(t, "the second submission", func() bool { return len(tr.submissions()) == 2 })
	var otherOrigin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[1].Data, &otherOrigin); err != nil {
		t.Fatal(err)
	}
	completeTask(t, tr.execFor(t, &otherOrigin, other.Profile), "The pod restarted twice.")
	waitFor(t, "the other kind's event record", func() bool {
		return readEventReport(t, tr.rig, "k8s-event", otherReply.TaskID) != nil
	})
	if got := readScheduledReport(t, tr.rig, "k8s-event", otherReply.TaskID); got != nil {
		t.Fatalf("another event kind's chat run reached SCHEDULED_REPORTS: %+v", got)
	}
	if posts := home.all(); len(posts) != 1 {
		t.Fatalf("posts = %+v, want only the alert run's", posts)
	}
}

// An alert run's post that replies in a thread whose entry names the alert
// runs' source, where the store holds a row another source wrote: the
// writer answers that the row was kept, and the gateway keeps the report
// once more with no source, a scheduled report's write, for the same thread.
// One more keep and never a third; another error, and the kept row as an
// older bridge says it (in its text alone), get no second keep.
func TestAnAlertPostKeptOutByAnotherSourcesRowIsKeptOnceMoreWithNoSource(t *testing.T) {
	t.Parallel()
	const olderBridgeText = "incident: the bridge did not keep it: thread t0 in C0HOME holds another writer's report, which was kept"
	for name, c := range map[string]struct {
		answers []error // the writer's answer to each keep, in order
		want    string  // the source of each keep, in order
	}{
		"the row was kept, and the second keep is stored":   {[]error{fmt.Errorf("incident: %w: thread t0", errIncidentRowKept), nil}, `["a2a-alert" ""]`},
		"the row was kept, and the second keep is kept out": {[]error{errIncidentRowKept, errIncidentRowKept}, `["a2a-alert" ""]`},
		"another error":                   {[]error{errors.New("session-kv answered HTTP 503: busy")}, `["a2a-alert"]`},
		"the kept row as an older bridge": {[]error{errors.New(olderBridgeText)}, `["a2a-alert"]`},
		"the keep is stored":              {nil, `["a2a-alert"]`},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, home, clock, incidents := alertRig(t)
			incidents.answer = func(n int) error {
				if n <= len(c.answers) {
					return c.answers[n-1]
				}
				return nil
			}
			recorded := ScheduleThread{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "t0", CreatedAt: clock.now(), IncidentSource: lib.IncidentSourceAlert}
			if _, err := putScheduleThread(r.g.threadStore(context.Background()), alertJobKey, recorded, 0); err != nil {
				t.Fatal(err)
			}
			if rep := deliverAlert(t, r, "task-00000000000000d1", alertReportText, lib.StateCompleted); rep == nil || rep.Status != scheduledPosted {
				t.Fatalf("record = %+v, want posted whatever the keep answers", rep)
			}
			if posts := home.all(); len(posts) != 1 || posts[0].thread != "t0" {
				t.Fatalf("posts = %+v, want one reply in t0", posts)
			}
			if got := fmt.Sprintf("%q", incidents.keptSources()); got != c.want {
				t.Fatalf("keeps named the sources %s, want %s", got, c.want)
			}
			wantKeep := lib.NotifyPlatformSlack + "|C0HOME|t0|" + alertReportText
			for i, kept := range incidents.all() {
				if kept != wantKeep {
					t.Fatalf("keep %d = %q, want the report for its thread", i+1, kept)
				}
			}
		})
	}
}

// Only the keep of an alert run's posted report is repeated. A schedule's
// report that the store keeps out for another source's row, delivered as a
// schedule's run is, gets the one keep it had; and so does the keep a thread
// delivery calls (keepIncidentAs), called here as the delivery calls it.
func TestAScheduledReportAndAThreadDeliveryKeptOutAreNotKeptAgain(t *testing.T) {
	t.Parallel()
	r, _, _, incidents := threadRig(t)
	incidents.answer = func(int) error { return errIncidentRowKept }
	if rep := deliverRun(t, r, r.g, "task-00000000000000d2", "One finding."); rep == nil || rep.Status != scheduledPosted {
		t.Fatalf("record = %+v, want posted", rep)
	}
	if got := fmt.Sprintf("%q", incidents.keptSources()); got != `[""]` {
		t.Fatalf("a schedule's report was kept under %s, want one keep with no source", got)
	}
	post := homePost{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100"}
	r.g.keepIncidentAs(context.Background(), post, ScheduledReport{Text: "A result."}, lib.ScheduleDeliveryThreadSource, nil)
	if got := fmt.Sprintf("%q", incidents.keptSources()); got != `["" "a2a-trigger"]` {
		t.Fatalf("keeps named the sources %s, want one keep for the thread delivery", got)
	}
}

// The outcome of a posted report's keep is the answer to its last keep:
// none when the second keep is stored, the kept row again when the second
// keep is kept out too, and the first error where no second keep is made.
// postScheduledReport warns for an outcome that is an error.
func TestTheOutcomeOfAPostedKeepIsTheAnswerToItsLastKeep(t *testing.T) {
	t.Parallel()
	busy := errors.New("session-kv answered HTTP 503: busy")
	post := homePost{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100"}
	for name, c := range map[string]struct {
		source  string
		answers []error
		want    error
		keeps   int
	}{
		"the second keep is stored":             {lib.IncidentSourceAlert, []error{errIncidentRowKept, nil}, nil, 2},
		"the second keep is kept out":           {lib.IncidentSourceAlert, []error{errIncidentRowKept, errIncidentRowKept}, errIncidentRowKept, 2},
		"the second keep fails":                 {lib.IncidentSourceAlert, []error{errIncidentRowKept, busy}, busy, 2},
		"another error of the first keep":       {lib.IncidentSourceAlert, []error{busy}, busy, 1},
		"the first keep is stored":              {lib.IncidentSourceAlert, nil, nil, 1},
		"a scheduled report's kept row":         {"", []error{errIncidentRowKept}, errIncidentRowKept, 1},
		"another source of the gateway, a kept": {lib.ScheduleDeliveryThreadSource, []error{errIncidentRowKept}, errIncidentRowKept, 1},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, _, _, incidents := threadRig(t)
			incidents.answer = func(n int) error {
				if n <= len(c.answers) {
					return c.answers[n-1]
				}
				return nil
			}
			err := r.g.keepPostedIncident(context.Background(), post, ScheduledReport{Text: "A report."}, c.source, nil)
			if !errors.Is(err, c.want) || (c.want == nil && err != nil) {
				t.Fatalf("outcome = %v, want %v", err, c.want)
			}
			if got := len(incidents.all()); got != c.keeps {
				t.Fatalf("%d keeps, want %d", got, c.keeps)
			}
		})
	}
}

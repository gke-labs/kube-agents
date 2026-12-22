package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The made-up alert thread every test here names: a Slack ts in the
// threadedReporter's home channel.
const (
	alertThreadTS   = "1763100000.000100"
	threadDelivJob  = "cluster-triage"
	threadDelivSrc  = "a2a-triage"
	threadedHomeID  = "C0HOME"
	otherChannelID  = "C0OTHER"
	unrecordedTS    = "1763100999.000999"
	threadedPlatfrm = lib.NotifyPlatformSlack
)

func threadDelivery() lib.ScheduleDelivery {
	return lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryThread, JobKey: threadDelivJob,
		Platform: threadedPlatfrm, ChatID: threadedHomeID, ThreadID: alertThreadTS, IncidentSource: threadDelivSrc}
}

func threadSubmit(edit func(*lib.ScheduleDelivery)) lib.TriggerSubmit {
	s := goodScheduleSubmit()
	s.Delivery = threadDelivery()
	if edit != nil {
		edit(&s.Delivery)
	}
	return s
}

// recordAlertThread puts the alert thread on g's record, as a keyed home
// post would.
func recordAlertThread(t *testing.T, g *Gateway, chatID, ts string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := g.notifyThreadStore(ctx).putNotifyThread(NotifyThread{Platform: threadedPlatfrm, ChatID: chatID, ThreadID: ts, PostedAt: time.Now().UTC()}); err != nil {
		t.Fatal(err)
	}
}

func threadKnown(t *testing.T, g *Gateway, chatID, ts string) bool {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	known, err := g.notifyThreadStore(ctx).notifyThreadKnown(threadedPlatfrm, chatID, ts)
	if err != nil {
		t.Fatal(err)
	}
	return known
}

// TestAThreadDeliveryIsRefusedUnlessEveryCheckHolds: each of the ingress
// checks refuses a thread delivery on its own, with nothing submitted.
func TestAThreadDeliveryIsRefusedUnlessEveryCheckHolds(t *testing.T) {
	trusted := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	trusted.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, trusted.g, threadedHomeID, alertThreadTS)
	recordAlertThread(t, trusted.g, otherChannelID, alertThreadTS)

	untrusted := startTriggerRig(t, nil)
	untrusted.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, untrusted.g, threadedHomeID, alertThreadTS)

	noHome := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	recordAlertThread(t, noHome.g, threadedHomeID, alertThreadTS)

	for _, tc := range []struct {
		name string
		tr   *triggerRig
		body lib.TriggerSubmit
		want string // the refusal's reason; invalid when empty
	}{
		{"a source the install does not trust for it", untrusted, threadSubmit(nil), ""},
		{"an install with no home channel", noHome, threadSubmit(nil), ""},
		{"another platform", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.Platform = lib.NotifyPlatformGchat }), ""},
		{"Teams, on an install with no Teams home channel", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.Platform = lib.NotifyPlatformTeams }), ""},
		{"a platform with no thread form (the console)", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.Platform = lib.NotifyPlatformConsole }), ""},
		{"a chat that is not the home channel, though on the record", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.ChatID = otherChannelID }), ""},
		{"a thread qualified by another channel", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = otherChannelID + "/" + alertThreadTS }), ""},
		// Worth a retry: a thread the gateway just opened may not be on
		// the record yet.
		{"a thread not on the gateway's record", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = unrecordedTS }), lib.TriggerRefusedUnavailable},
		{"a thread named without the thread mode", trusted, func() lib.TriggerSubmit {
			s := threadSubmit(nil)
			s.Delivery.Mode = lib.ScheduleDeliveryChat
			return s
		}(), ""},
		{"an incident source outside the gateway's", trusted, threadSubmit(func(d *lib.ScheduleDelivery) { d.IncidentSource = "kanban" }), ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := len(tc.tr.submissions())
			reply := tc.tr.submit(t, "schedule", tc.body)
			want := tc.want
			if want == "" {
				want = lib.TriggerRefusedInvalid
			}
			if reply.Refused == nil || reply.Refused.Reason != want || reply.TaskID != "" {
				t.Fatalf("reply = %+v, want %s", reply, want)
			}
			time.Sleep(100 * time.Millisecond)
			if n := len(tc.tr.submissions()); n != before {
				t.Fatalf("%d submissions published by the refusal", n-before)
			}
		})
	}
}

// TestAThreadDeliveryOnTheRecordIsTaken: from a trusted source, into the
// home channel, naming a thread on the record (bare or channel-qualified),
// the submission starts its task with the delivery recorded.
func TestAThreadDeliveryOnTheRecordIsTaken(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	tr.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	for i, thread := range []string{alertThreadTS, threadedHomeID + "/" + alertThreadTS} {
		s := threadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = thread })
		s.IdempotencyKey = "schedule/kubeagents-system/compliance-audit/176310000" + string(rune('0'+i))
		reply := tr.submit(t, "schedule", s)
		if reply.Refused != nil || reply.TaskID == "" {
			t.Fatalf("thread %q: reply = %+v, want a task", thread, reply)
		}
	}
}

// TestARetryOfAStartedThreadDeliveryGetsItsTask: a retry of a key whose run
// already started is answered with that run's task, even when the thread
// check would now refuse it (the record gone, or the source no longer
// trusted), so a caller that timed out never delivers the result twice.
func TestARetryOfAStartedThreadDeliveryGetsItsTask(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	tr.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	s := threadSubmit(nil)
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("first reply = %+v, want a task", first)
	}
	js, err := jetstream.New(tr.nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := js.DeleteKeyValue(ctx, lib.NotifyThreadsBucket); err != nil {
		t.Fatal(err)
	}
	if retry := tr.submit(t, "schedule", s); retry.Refused != nil || retry.TaskID != first.TaskID {
		t.Fatalf("retry with the record gone = %+v, want task %s", retry, first.TaskID)
	}
	tr.g.cfg.TriggerThreadSources = nil
	if retry := tr.submit(t, "schedule", s); retry.Refused != nil || retry.TaskID != first.TaskID {
		t.Fatalf("retry from a source no longer trusted = %+v, want task %s", retry, first.TaskID)
	}
}

// TestAPendingThreadDeliveryRetryIsPublishedAgain: a run recorded but not
// marked published (its publish may have landed) is published again on a
// retry of its key without the thread check, as its task may already run.
func TestAPendingThreadDeliveryRetryIsPublishedAgain(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	tr.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	s := threadSubmit(nil)
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("first reply = %+v, want a task", first)
	}
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, scheduleConversation)
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("trigger record = %+v, %v", rec, err)
	}
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	tr.g.cfg.TriggerThreadSources = nil
	if retry := tr.submit(t, "schedule", s); retry.Refused != nil || retry.TaskID != first.TaskID {
		t.Fatalf("pending run's retry = %+v, want task %s", retry, first.TaskID)
	}
}

// TestAThreadRecordThatCannotBeReadRefusesAsUnavailable: with the record's
// bucket gone, a thread delivery is refused as worth a retry, never taken
// on trust.
func TestAThreadRecordThatCannotBeReadRefusesAsUnavailable(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	tr.g.setHomeReporters(&threadedReporter{})
	js, err := jetstream.New(tr.nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := js.DeleteKeyValue(ctx, lib.NotifyThreadsBucket); err != nil {
		t.Fatal(err)
	}
	reply := tr.submit(t, "schedule", threadSubmit(nil))
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedUnavailable {
		t.Fatalf("reply = %+v, want unavailable", reply)
	}
}

// TestAKeyedHomePostRecordsItsThread: a keyed home post (an alert's) that
// opens a thread tells the recorder; an unkeyed one, or a keyed reply into
// a thread the request named, does not.
func TestAKeyedHomePostRecordsItsThread(t *testing.T) {
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1"}
	n := newTestNotifier(t, p)
	var got []string
	n.setThreadRecorder(func(platform, chatID, thread string) { got = append(got, platform+"|"+chatID+"|"+thread) })
	if r := serveJSON(t, n, lib.NotifyRequest{Text: "Plain notice."}); r.Error != "" {
		t.Fatalf("unkeyed post: %+v", r)
	}
	if len(got) != 0 {
		t.Fatalf("an unkeyed post was recorded: %v", got)
	}
	if r := serveJSON(t, n, lib.NotifyRequest{Text: "Alert.", Update: "alert-s1"}); r.Error != "" {
		t.Fatalf("keyed post: %+v", r)
	}
	if want := lib.NotifyPlatformGchat + "|" + testHome + "|" + testHome + "/threads/T1"; len(got) != 1 || got[0] != want {
		t.Fatalf("recorded = %v, want [%s]", got, want)
	}
	// A keyed reply into a thread the request names opened nothing.
	if r := serveJSON(t, n, lib.NotifyRequest{Text: "Reply.", Thread: testHome + "/threads/T9", Update: "alert-s2"}); r.Error != "" {
		t.Fatalf("keyed reply: %+v", r)
	}
	if len(got) != 1 {
		t.Fatalf("a keyed reply into a named thread was recorded: %v", got)
	}
	// A keyed post too long for one message opens its thread in chunks,
	// and is recorded the same.
	p.landsIn = testHome + "/threads/T2"
	if r := serveJSON(t, n, lib.NotifyRequest{Text: strings.Repeat("x", discordChunk+10), Update: "alert-s3"}); r.Error != "" {
		t.Fatalf("long keyed post: %+v", r)
	}
	if want := lib.NotifyPlatformGchat + "|" + testHome + "|" + testHome + "/threads/T2"; len(got) != 2 || got[1] != want {
		t.Fatalf("recorded = %v, want the long post's %s second", got, want)
	}
	// One whose later chunk fails: the first chunk opened the thread and the
	// caller was told of it, so it is on the record all the same.
	p.mu.Lock()
	p.landsIn, p.failAt = testHome+"/threads/T3", len(p.posts)+2
	p.mu.Unlock()
	if r := serveJSON(t, n, lib.NotifyRequest{Text: strings.Repeat("x", discordChunk+10), Update: "alert-s4"}); r.Error != "" || r.ThreadID == "" {
		t.Fatalf("long keyed post whose second chunk fails: %+v, want the first chunk's success", r)
	}
	if want := lib.NotifyPlatformGchat + "|" + testHome + "|" + testHome + "/threads/T3"; len(got) != 3 || got[2] != want {
		t.Fatalf("recorded = %v, want %s third", got, want)
	} // A keyed reply into a named thread that is too long for one message
	// goes down the chunked path, and opens nothing there either.
	p.mu.Lock()
	p.landsIn, p.failAt = testHome+"/threads/T9", 0
	p.mu.Unlock()
	if r := serveJSON(t, n, lib.NotifyRequest{Text: strings.Repeat("x", discordChunk+10), Thread: testHome + "/threads/T9", Update: "alert-s5"}); r.Error != "" {
		t.Fatalf("long keyed reply: %+v", r)
	}
	if len(got) != 3 {
		t.Fatalf("a long keyed reply into a named thread was recorded: %v", got)
	}
}

// TestTheThreadRecordIsKeptOnlyWhereTheModeIsOn: an install that takes a
// thread delivery from no source records nothing, so it needs no bucket; one
// that takes it from some source records its keyed posts' threads.
func TestTheThreadRecordIsKeptOnlyWhereTheModeIsOn(t *testing.T) {
	t.Parallel()
	off := startRig(t)
	nOff := newTestNotifier(t, &fakeNotifyPoster{})
	off.g.SetHomeReporters(nOff)
	if nOff.threadRecorder != nil {
		t.Fatal("a recorder was set with the mode off")
	}
	on := startRigWith(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	nOn := newTestNotifier(t, &fakeNotifyPoster{})
	on.g.SetHomeReporters(nOn)
	if nOn.threadRecorder == nil {
		t.Fatal("no recorder was set with the mode on")
	}
}

// TestARecordedThreadIsKeptInItsOneForm: the record keeps a Slack thread as
// its bare ts, so either spelling finds it; a thread of another channel is
// not recorded.
func TestARecordedThreadIsKeptInItsOneForm(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.recordNotifyThread(threadedPlatfrm, threadedHomeID, threadedHomeID+"/"+alertThreadTS)
	waitFor(t, "the thread on the record", func() bool { return threadKnown(t, r.g, threadedHomeID, alertThreadTS) })
	r.g.recordNotifyThread(threadedPlatfrm, threadedHomeID, otherChannelID+"/"+unrecordedTS)
	time.Sleep(200 * time.Millisecond)
	if threadKnown(t, r.g, threadedHomeID, unrecordedTS) || threadKnown(t, r.g, otherChannelID, unrecordedTS) {
		t.Fatal("a thread of another channel was recorded")
	}
}

// threadRun is a finished run whose delivery is d.
func threadRun(taskID string, d lib.ScheduleDelivery) (*SessionRecord, TaskRef, lib.StatusUpdate) {
	rec := &SessionRecord{Key: scheduleConversation, Delivery: &d}
	ref := TaskRef{ID: taskID, Addressee: "cluster", Delivery: &d,
		Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: "schedule/compliance-audit"}}
	return rec, ref, lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
}

// TestAThreadDeliveryPostsIntoItsThreadAndKeepsTheIncident: the report
// replies in the named thread, opens no day thread, and is kept there under
// the delivery's incident source.
func TestAThreadDeliveryPostsIntoItsThreadAndKeepsTheIncident(t *testing.T) {
	t.Parallel()
	r, home, clock, incidents := threadRig(t)
	const taskID = "task-00000000000000f1"
	rec, ref, s := threadRun(taskID, threadDelivery())
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage: the pod is out of memory.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	got := readScheduledReport(t, r, threadDelivJob, taskID)
	if got.Status != scheduledPosted || got.ChatID != threadedHomeID || got.ThreadID != alertThreadTS {
		t.Fatalf("record = %+v, want posted in %s", got, alertThreadTS)
	}
	if posts := home.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
		t.Fatalf("posts = %+v, want one reply in the alert's thread", posts)
	}
	if kept := incidents.all(); len(kept) != 1 || kept[0] != threadedPlatfrm+"|"+threadedHomeID+"|"+alertThreadTS+"|Triage: the pod is out of memory." {
		t.Fatalf("incidents = %v", kept)
	}
	if incidents.sources[0] != threadDelivSrc {
		t.Fatalf("incident source = %q, want %q", incidents.sources[0], threadDelivSrc)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	day, _, _, err := getScheduleThread(r.g.threadStore(ctx), scheduleThreadKey(threadDelivJob, clock.now()))
	if err != nil || day != nil {
		t.Fatalf("day thread = %+v, %v; want none", day, err)
	}
}

// TestAThreadDeliveryWithoutASourceKeepsTheDefault: a delivery naming no
// incident source keeps the row under the thread default, never the
// scheduled reports'.
func TestAThreadDeliveryWithoutASourceKeepsTheDefault(t *testing.T) {
	t.Parallel()
	r, _, _, incidents := threadRig(t)
	d := threadDelivery()
	d.IncidentSource = ""
	const taskID = "task-00000000000000f2"
	rec, ref, s := threadRun(taskID, d)
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage report.", terminalTry{redeliverable: true, delivery: 1})
	if len(incidents.sources) != 1 || incidents.sources[0] != lib.ScheduleDeliveryThreadSource {
		t.Fatalf("sources = %v, want [%s]", incidents.sources, lib.ScheduleDeliveryThreadSource)
	}
}

// TestAThreadDeliveryOutsideTodaysHomeChannelIsNotPosted: a home channel
// changed since the submission refuses the post, which is given up on once
// the terminal can't go back.
func TestAThreadDeliveryOutsideTodaysHomeChannelIsNotPosted(t *testing.T) {
	t.Parallel()
	r, home, _, incidents := threadRig(t)
	d := threadDelivery()
	d.ChatID = otherChannelID
	const taskID = "task-00000000000000f3"
	rec, ref, s := threadRun(taskID, d)
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage report.", terminalTry{redeliverable: false, delivery: 1})
	got := readScheduledReport(t, r, threadDelivJob, taskID)
	if got.Status != scheduledPostFailed {
		t.Fatalf("record = %+v, want post_failed", got)
	}
	if posts := home.all(); len(posts) != 0 {
		t.Fatalf("posts = %+v, want none", posts)
	}
	if len(incidents.all()) != 0 {
		t.Fatal("an incident was kept for an unposted report")
	}
}

// TestAThreadDeliveryWhosePostFailsKeepsNoIncident: the reply refused, the
// incident row is not written.
func TestAThreadDeliveryWhosePostFailsKeepsNoIncident(t *testing.T) {
	t.Parallel()
	r, home, _, incidents := threadRig(t)
	home.fail = func(int) bool { return true }
	const taskID = "task-00000000000000f4"
	rec, ref, s := threadRun(taskID, threadDelivery())
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage report.", terminalTry{redeliverable: false, delivery: 1})
	if got := readScheduledReport(t, r, threadDelivJob, taskID); got.Status != scheduledPostFailed {
		t.Fatalf("record = %+v, want post_failed", got)
	}
	if posts := home.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
		t.Fatalf("posts = %+v, want one try in the alert's thread and no new message", posts)
	}
	if len(incidents.all()) != 0 {
		t.Fatal("an incident was kept for a failed post")
	}
}

// gchatHomeReporter is a threadedReporter on Google Chat, with its own home.
type gchatHomeReporter struct{ threadedReporter }

func (g *gchatHomeReporter) Backend() string     { return lib.NotifyPlatformGchat }
func (g *gchatHomeReporter) homeChannel() string { return "spaces/LEARNED" }

// TestAThreadDeliveryTakesItsOwnPlatformsRoute: with a Google Chat route
// ahead of Slack in the gateway's order (a learned space, say), a Slack
// thread delivery is taken at ingress and posted through the Slack route,
// not refused or failed for the first route's platform.
func TestAThreadDeliveryTakesItsOwnPlatformsRoute(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	gchat, slack := &gchatHomeReporter{}, &threadedReporter{}
	tr.g.setHomeReporters(gchat, slack)
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	if reply := tr.submit(t, "schedule", threadSubmit(nil)); reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v, want a task", reply)
	}
	const taskID = "task-00000000000000f9"
	rec, ref, s := threadRun(taskID, threadDelivery())
	if tr.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	if got := readScheduledReport(t, tr.rig, threadDelivJob, taskID); got == nil || got.Status != scheduledPosted || got.Platform != lib.NotifyPlatformSlack {
		t.Fatalf("record = %+v, want posted on slack", got)
	}
	if posts := slack.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
		t.Fatalf("slack posts = %+v, want one in the alert's thread", posts)
	}
	if posts := gchat.all(); len(posts) != 0 {
		t.Fatalf("google chat posts = %+v, want none", posts)
	}
}

// TestAnEventThreadDeliveryPostsIntoItsThread: an event trigger's run (its
// own conversation, trigger:<source>/<kind>/<token>) that named a thread
// delivery posts its result into the alert's thread when it ends, like a
// schedule's, rather than being dropped as unpostable.
func TestAnEventThreadDeliveryPostsIntoItsThread(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) {
		c.TriggerEventKinds = []string{"event-watcher/k8s-event"}
		c.TriggerThreadSources = []string{"event-watcher"}
	})
	home := &threadedReporter{}
	tr.g.setHomeReporters(home)
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	s := goodEventSubmit("k8s-event", "k8s-evt-thread")
	s.Delivery = threadDelivery()
	reply := tr.submit(t, "event-watcher", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v, want a task", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	completeTask(t, tr.execFor(t, &origin, s.Profile), "Triage: the pod is out of memory.")
	got := waitForScheduledReport(t, tr.rig, threadDelivJob, reply.TaskID, "the run's record", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
	if got.ThreadID != alertThreadTS {
		t.Fatalf("record = %+v, want posted in %s", got, alertThreadTS)
	}
	if posts := home.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
		t.Fatalf("posts = %+v, want one reply in the alert's thread", posts)
	}
}

// TestAnEventRunWithoutAThreadDeliveryPostsNothing: an event trigger's run
// whose delivery is chat or local (the event watcher's default) ends with no
// home post and no scheduled report: only a thread delivery is delivered
// from an event's own conversation. The gate that lets a thread delivery
// through must not let these through with it.
func TestAnEventRunWithoutAThreadDeliveryPostsNothing(t *testing.T) {
	for _, mode := range []string{lib.ScheduleDeliveryChat, lib.ScheduleDeliveryLocal} {
		t.Run(mode, func(t *testing.T) {
			tr := startTriggerRig(t, func(c *Config) { c.TriggerEventKinds = []string{"event-watcher/k8s-event"} })
			home := &threadedReporter{}
			tr.g.setHomeReporters(home)
			s := goodEventSubmit("k8s-event", "k8s-evt-"+mode)
			s.Delivery.Mode = mode
			reply := tr.submit(t, "event-watcher", s)
			if reply.Refused != nil || reply.TaskID == "" {
				t.Fatalf("reply = %+v, want a task", reply)
			}
			waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
			var origin lib.Envelope
			if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
				t.Fatal(err)
			}
			completeTask(t, tr.execFor(t, &origin, s.Profile), "Triage: the pod is out of memory.")
			waitForRecord(t, tr.rig, triggerConversationPrefix+s.IdempotencyKey, "the run's terminal", func(rec *SessionRecord) bool {
				return rec.ActiveTask == nil
			})
			// The report, had it been delivered, is written before the
			// terminal settles; give a stray background write time anyway.
			time.Sleep(200 * time.Millisecond)
			if rep := readScheduledReport(t, tr.rig, s.Delivery.JobKey, reply.TaskID); rep != nil {
				t.Errorf("an event run with mode %s recorded a scheduled report: %+v", mode, rep)
			}
			if posts := home.all(); len(posts) != 0 {
				t.Errorf("an event run with mode %s posted to the home channel: %+v", mode, posts)
			}
		})
	}
}

// TestOnlyAScheduleOrAnEventThreadRunDeliversItsReport: the gate itself. A
// schedule's conversation always delivers; an event trigger's delivers a
// thread delivery, and the chat delivery of an alert route alone
// (TestOnlyAnAlertRouteDeliversAnEventRunWithAChatDelivery); any other
// conversation never does, whatever delivery its task entry names.
func TestOnlyAScheduleOrAnEventThreadRunDeliversItsReport(t *testing.T) {
	thread, chat := threadDelivery(), lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "k8s-event"}
	for _, tc := range []struct {
		name string
		key  string
		d    *lib.ScheduleDelivery
		want bool
	}{
		{"a schedule's run", scheduleConversation, &chat, true},
		{"an event run with a thread delivery", triggerConversationPrefix + "event-watcher/k8s-event/a", &thread, true},
		{"an event run with a chat delivery", triggerConversationPrefix + "event-watcher/k8s-event/b", &chat, false},
		{"an event run with no delivery", triggerConversationPrefix + "event-watcher/k8s-event/c", nil, false},
		{"a chat conversation's task naming a thread delivery", "slack:C0HOME:1763100000.000100", &thread, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := deliversRunReport(&SessionRecord{Key: tc.key}, TaskRef{Delivery: tc.d}); got != tc.want {
				t.Fatalf("deliversRunReport = %v, want %v", got, tc.want)
			}
		})
	}
}

// pendingAgain marks the trigger's only run, of submission sub, unpublished
// with the request its mint pinned, as a publish that failed leaves it, and
// applies edit to it.
func pendingAgain(t *testing.T, tr *triggerRig, sub lib.TriggerSubmit, edit func(*TriggerRun)) {
	t.Helper()
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/compliance-audit")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	// As a failed publish restores it: the run's task entry and active task
	// gone, so the republish writes them again.
	task := rec.TriggerRuns[0].Task
	asStillPending(t, tr.g, &rec.TriggerRuns[0], sub)
	rec.Tasks = slices.DeleteFunc(rec.Tasks, func(r TaskRef) bool { return r.ID == task })
	rec.ActiveTask = nil
	if edit != nil {
		edit(&rec.TriggerRuns[0])
	}
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
}

// TestAPendingRunKeepsItsFirstSubmissionsDelivery: a pending run is
// published again with the delivery it was minted with, as it is with its
// trigger, whatever delivery the retry carries.
func TestAPendingRunKeepsItsFirstSubmissionsDelivery(t *testing.T) {
	tr := startTriggerRig(t, nil)
	tr.g.setHomeReporters(&threadedReporter{})
	s := goodScheduleSubmit()
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("first reply = %+v, want a task", first)
	}
	waitFor(t, "the first publish", func() bool { return len(tr.submissions()) == 1 })
	pendingAgain(t, tr, s, nil)

	retry := threadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = unrecordedTS })
	retry.IdempotencyKey = s.IdempotencyKey
	again := tr.submit(t, "schedule", retry)
	if again.Refused != nil || again.TaskID != first.TaskID {
		t.Fatalf("the pending run's retry = %+v, want task %s", again, first.TaskID)
	}
	waitFor(t, "the run published again", func() bool { return len(tr.submissions()) == 2 })

	rec, err := tr.g.reg.Get(context.Background(), "trigger:schedule/kubeagents-system/compliance-audit")
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	if rec.Delivery == nil || *rec.Delivery != s.Delivery {
		t.Errorf("the conversation's delivery = %+v, want the first submission's %+v", rec.Delivery, s.Delivery)
	}
	var entry *TaskRef
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == first.TaskID {
			entry = &rec.Tasks[i]
		}
	}
	if entry == nil || entry.Delivery == nil || *entry.Delivery != s.Delivery {
		t.Errorf("the run's task entry = %+v, want the first submission's delivery %+v", entry, s.Delivery)
	}
	if run := rec.triggerRun(s.IdempotencyKey); run == nil || run.Delivery == nil || *run.Delivery != s.Delivery {
		t.Errorf("the recorded run = %+v, want its delivery pinned to the first submission's", run)
	}
}

// TestAPendingRunWithNoPinnedDeliveryTakesTheThreadChecks: a pending run
// recorded before the delivery was pinned publishes its retry's delivery,
// so a retry naming a thread takes the ingress thread checks.
func TestAPendingRunWithNoPinnedDeliveryTakesTheThreadChecks(t *testing.T) {
	tr := startTriggerRig(t, nil)
	tr.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	s := goodScheduleSubmit()
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("first reply = %+v, want a task", first)
	}
	waitFor(t, "the first publish", func() bool { return len(tr.submissions()) == 1 })
	pendingAgain(t, tr, s, func(r *TriggerRun) { r.Delivery = nil })

	retry := threadSubmit(nil)
	retry.IdempotencyKey = s.IdempotencyKey
	again := tr.submit(t, "schedule", retry)
	if again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid || again.TaskID != "" {
		t.Fatalf("the retry from a source not trusted for threads = %+v, want refused %s", again, lib.TriggerRefusedInvalid)
	}
	time.Sleep(100 * time.Millisecond)
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}

// TestAHomePostsAnswerNamesTheChatItsThreadIsRecordedIn: a keyed home post
// that opens a thread answers with the chat the thread record names, on the
// one-message path and on the chunked one, so a caller that keeps the thread
// for a later thread delivery keeps the chat that delivery is checked
// against (lib.NotifyReply.ChatID).
func TestAHomePostsAnswerNamesTheChatItsThreadIsRecordedIn(t *testing.T) {
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1"}
	n := newTestNotifier(t, p)
	var got []string
	n.setThreadRecorder(func(platform, chatID, thread string) { got = append(got, chatID+"|"+thread) })
	for i, req := range []lib.NotifyRequest{
		{Text: "Alert.", Update: "alert-s1"},
		{Text: strings.Repeat("x", discordChunk+10), Update: "alert-s2"},
	} {
		p.landsIn = fmt.Sprintf("%s/threads/T%d", testHome, i+1)
		r := serveJSON(t, n, req)
		if r.Error != "" || r.ChatID == "" || r.ThreadID == "" {
			t.Fatalf("post %d: answer = %+v, want a chat and a thread", i, r)
		}
		if len(got) != i+1 || got[i] != r.ChatID+"|"+r.ThreadID {
			t.Fatalf("post %d: recorded = %v, answer names %s|%s", i, got, r.ChatID, r.ThreadID)
		}
	}
}

// TestEveryHomePostNamesItsChatAndAConversationsNone: the chat id is on every
// answer to a home post (unkeyed laid out, keyed posted, keyed edited, plain
// text in chunks) and on no conversation's answer, whose thread is the
// conversation, nor on a refusal.
func TestEveryHomePostNamesItsChatAndAConversationsNone(t *testing.T) {
	n, _ := newHomeKeyedNotifier(t)
	for _, tc := range []struct {
		name string
		req  lib.NotifyRequest
	}{
		{"unkeyed laid out", lib.NotifyRequest{Text: "card", Chat: json.RawMessage(testHomeChat)}},
		{"keyed", homeKeyed("plan", "plan-c1-1", testHomeThread)},
		{"keyed edit", homeKeyed("plan, later", "plan-c1-1", testHomeThread)},
		{"plain", lib.NotifyRequest{Text: "Plain notice."}},
		{"plain chunked", lib.NotifyRequest{Text: strings.Repeat("x", discordChunk+10)}},
	} {
		if r := serveJSON(t, n, tc.req); r.Error != "" || r.ChatID != testHome {
			t.Errorf("%s: answer = %+v, want chat %s", tc.name, r, testHome)
		}
	}
	if r := serveJSON(t, n, lib.NotifyRequest{}); r.Error == "" || r.ChatID != "" {
		t.Errorf("refusal = %+v, want an error and no chat", r)
	}
	conv := &fakeConversations{contexts: map[string]string{testConversation: testContext}}
	c := newTestNotifier(t, &fakeNotifyPoster{})
	c.SetConversations(conv)
	for _, text := range []string{"3 nodes", strings.Repeat("x", discordChunk+10)} {
		r := serveJSON(t, c, lib.NotifyRequest{Text: text, Conversation: testConversation, ContextID: testContext})
		if r.Error != "" || r.ThreadID != testConversation || r.ChatID != "" {
			t.Errorf("conversation answer = %+v, want its thread and no chat", r)
		}
	}
}

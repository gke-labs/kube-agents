package gateway

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A thread delivery into a Teams channel thread (notify_threads.go): the
// thread is the channel id with the root post's ";messageid=", as the home
// post answers it (teamsNotifyLanded).
const (
	teamsHomeID      = "19:home@thread.tacv2"
	teamsAlertThread = teamsHomeID + teamsThreadToken + "1763100000000"
	teamsOtherThread = teamsHomeID + teamsThreadToken + "1763100000999"
	teamsChatHomeID  = "19:group@thread.v2"
)

func teamsThreadSubmit(edit func(*lib.ScheduleDelivery)) lib.TriggerSubmit {
	return threadSubmit(func(d *lib.ScheduleDelivery) {
		d.Platform, d.ChatID, d.ThreadID = lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread
		if edit != nil {
			edit(d)
		}
	})
}

// putThreadRecord puts a thread on g's record as given, on any platform,
// with no check of its form: the record a check must still refuse past.
func putThreadRecord(t *testing.T, g *Gateway, platform, chatID, thread string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := g.notifyThreadStore(ctx).putNotifyThread(NotifyThread{Platform: platform, ChatID: chatID, ThreadID: thread, PostedAt: time.Now().UTC()}); err != nil {
		t.Fatal(err)
	}
}

func threadKnownOn(t *testing.T, g *Gateway, platform, chatID, thread string) bool {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	known, err := g.notifyThreadStore(ctx).notifyThreadKnown(platform, chatID, thread)
	if err != nil {
		t.Fatal(err)
	}
	return known
}

// teamsHomeRoute is a Teams chat.notify route homed on home, its worker
// running, set as g's home reporter the way the gateway's start does it.
func teamsHomeRoute(t *testing.T, g *Gateway, home string, p *fakeNotifyPoster) *Notifier {
	t.Helper()
	n, err := NewTeamsNotifier(p, home, nil)
	if err != nil {
		t.Fatal(err)
	}
	armedNotifier(t, n)
	g.SetHomeReporters(n)
	return n
}

// TestATeamsThreadIsAChannelThreadOfTheHome: notifyThreadID takes a Teams
// thread in the one form teamsThreadInHome reads, the channel id with one
// non-empty ";messageid=", never the home itself, a bare message id, another
// conversation's thread or a chat's.
func TestATeamsThreadIsAChannelThreadOfTheHome(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, chat, thread string
		ok                 bool
	}{
		{"a thread of the home channel", teamsHomeID, teamsAlertThread, true},
		{"a thread of a legacy channel", "19:old@thread.skype", "19:old@thread.skype;messageid=1", true},
		{"the home channel itself", teamsHomeID, teamsHomeID, false},
		{"a bare message id", teamsHomeID, "1763100000000", false},
		{"another channel's thread", teamsHomeID, "19:other@thread.tacv2;messageid=1", false},
		{"an empty message id", teamsHomeID, teamsHomeID + teamsThreadToken, false},
		{"a second thread token", teamsHomeID, teamsAlertThread + teamsThreadToken + "2", false},
		{"the token spelled messageId", teamsHomeID, teamsHomeID + ";messageId=1", false},
		{"a padded thread", teamsHomeID, " " + teamsAlertThread, false},
		{"a group chat home, itself", teamsChatHomeID, teamsChatHomeID, false},
		{"a group chat home, with a thread token", teamsChatHomeID, teamsChatHomeID + teamsThreadToken + "1", false},
		{"a personal chat home, itself", "a:person", "a:person", false},
	} {
		got, ok := notifyThreadID(lib.NotifyPlatformTeams, tc.chat, tc.thread)
		if ok != tc.ok || (ok && got != tc.thread) || (!ok && got != "") {
			t.Errorf("%s: notifyThreadID = %q, %v; want ok %v", tc.name, got, ok, tc.ok)
		}
	}
	if !notifyThreadPlatform(lib.NotifyPlatformTeams) {
		t.Error("Teams is not a thread delivery platform")
	}
}

// TestTheThreadRecordIsKeptApartByPlatform: a record key starts with its
// platform, so a Teams record can't share a key with a Slack or Google Chat
// one, whatever the chat and thread; and a record on one platform answers
// no check on another.
func TestTheThreadRecordIsKeptApartByPlatform(t *testing.T) {
	t.Parallel()
	keys := map[string]string{}
	for _, platform := range []string{lib.NotifyPlatformSlack, lib.NotifyPlatformGchat, lib.NotifyPlatformTeams} {
		k := notifyThreadKey(platform, teamsHomeID, teamsAlertThread)
		if !strings.HasPrefix(k, platform+scheduledKeySeparator) {
			t.Errorf("%s key %q does not start with its platform", platform, k)
		}
		if other, dup := keys[k]; dup {
			t.Errorf("%s and %s share key %q", platform, other, k)
		}
		keys[k] = platform
	}
	r := startRig(t)
	putThreadRecord(t, r.g, lib.NotifyPlatformSlack, teamsHomeID, teamsAlertThread)
	putThreadRecord(t, r.g, lib.NotifyPlatformGchat, teamsHomeID, teamsAlertThread)
	if threadKnownOn(t, r.g, lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread) {
		t.Fatal("a Slack or Google Chat record answered a Teams check")
	}
	putThreadRecord(t, r.g, lib.NotifyPlatformTeams, teamsHomeID, teamsOtherThread)
	if threadKnownOn(t, r.g, lib.NotifyPlatformSlack, teamsHomeID, teamsOtherThread) || threadKnownOn(t, r.g, lib.NotifyPlatformGchat, teamsHomeID, teamsOtherThread) {
		t.Fatal("a Teams record answered a Slack or Google Chat check")
	}
}

// TestATeamsAlertThreadTakesItsThreadDelivery: the whole path on Teams. A
// keyed home post into the home channel puts the thread it opened on the
// record; a thread delivery naming that thread is taken at ingress; and the
// run's report is posted into it, recorded as posted there, with no day
// thread opened.
func TestATeamsAlertThreadTakesItsThreadDelivery(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	p := &fakeNotifyPoster{landsIn: teamsAlertThread}
	n := teamsHomeRoute(t, tr.g, teamsHomeID, p)
	if r := serveJSON(t, n, lib.NotifyRequest{Text: "Alert: pod OOMKilled.", Update: "alert-t1"}); r.Error != "" || r.ThreadID != teamsAlertThread {
		t.Fatalf("keyed home post: %+v, want it landed in %s", r, teamsAlertThread)
	}
	waitFor(t, "the Teams thread on the record", func() bool {
		return threadKnownOn(t, tr.g, lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread)
	})
	if reply := tr.submit(t, "schedule", teamsThreadSubmit(nil)); reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v, want a task", reply)
	}
	const taskID = "task-00000000000000fa"
	d := teamsThreadSubmit(nil).Delivery
	rec, ref, s := threadRun(taskID, d)
	before := len(p.all())
	if tr.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage: the pod is out of memory.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	got := readScheduledReport(t, tr.rig, threadDelivJob, taskID)
	if got == nil || got.Status != scheduledPosted || got.Platform != lib.NotifyPlatformTeams || got.ChatID != teamsHomeID || got.ThreadID != teamsAlertThread {
		t.Fatalf("record = %+v, want posted on teams in %s", got, teamsAlertThread)
	}
	posts := p.all()[before:]
	if len(posts) != 1 || posts[0].space != teamsHomeID || posts[0].thread != teamsAlertThread {
		t.Fatalf("posts = %+v, want one reply in the alert's thread", posts)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	day, _, _, err := getScheduleThread(tr.g.threadStore(ctx), scheduleThreadKey(threadDelivJob, tr.g.scheduleClock()))
	if err != nil || day != nil {
		t.Fatalf("day thread = %+v, %v; want none", day, err)
	}
}

// TestATeamsThreadDeliveryIsRefusedUnlessEveryCheckHolds: the ingress
// checks on Teams. Each refusal has its thread on the record where it can
// be, so the refusal is the form's, not the record's; a thread the gateway
// never opened is refused as worth a retry, as on the other platforms.
func TestATeamsThreadDeliveryIsRefusedUnlessEveryCheckHolds(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	teamsHomeRoute(t, tr.g, teamsHomeID, &fakeNotifyPoster{})
	putThreadRecord(t, tr.g, lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread)
	putThreadRecord(t, tr.g, lib.NotifyPlatformTeams, teamsHomeID, teamsHomeID)
	putThreadRecord(t, tr.g, lib.NotifyPlatformSlack, teamsHomeID, teamsOtherThread)

	chat := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	teamsHomeRoute(t, chat.g, teamsChatHomeID, &fakeNotifyPoster{})
	putThreadRecord(t, chat.g, lib.NotifyPlatformTeams, teamsChatHomeID, teamsChatHomeID)
	putThreadRecord(t, chat.g, lib.NotifyPlatformTeams, teamsChatHomeID, teamsChatHomeID+teamsThreadToken+"1")

	for _, tc := range []struct {
		name string
		tr   *triggerRig
		body lib.TriggerSubmit
		want string // the refusal's reason; invalid when empty
	}{
		{"the home channel itself", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = teamsHomeID }), ""},
		{"a bare message id", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = "1763100000000" }), ""},
		{"another channel's thread", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = "19:other@thread.tacv2;messageid=1763100000000" }), ""},
		{"the token spelled messageId", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = teamsHomeID + ";messageId=1763100000000" }), ""},
		{"a chat that is not the home channel", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ChatID = "19:other@thread.tacv2" }), ""},
		{"a group chat home, itself", chat, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ChatID, d.ThreadID = teamsChatHomeID, teamsChatHomeID }), ""},
		{"a group chat home, with a thread token", chat, teamsThreadSubmit(func(d *lib.ScheduleDelivery) {
			d.ChatID, d.ThreadID = teamsChatHomeID, teamsChatHomeID+teamsThreadToken+"1"
		}), ""},
		// On the record only as a Slack thread: no Teams record.
		{"a thread on the record only on another platform", tr, teamsThreadSubmit(func(d *lib.ScheduleDelivery) { d.ThreadID = teamsOtherThread }), lib.TriggerRefusedUnavailable},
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

// TestATeamsChatHomePostRecordsNothing: a keyed post into a group or
// personal chat home, which Teams does not thread, answers the chat itself;
// it opened no thread, so nothing is recorded and nothing is warned of
// (a debug line says so).
func TestATeamsChatHomePostRecordsNothing(t *testing.T) {
	var logs bytes.Buffer
	r := startRigWithLogger(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} }, slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	n := teamsHomeRoute(t, r.g, teamsChatHomeID, &fakeNotifyPoster{landsIn: teamsChatHomeID})
	var told []string
	recorder := n.threadRecorder
	n.setThreadRecorder(func(platform, chatID, thread string) {
		told = append(told, thread)
		recorder(platform, chatID, thread)
	})
	if rep := serveJSON(t, n, lib.NotifyRequest{Text: "Alert.", Update: "alert-c1"}); rep.Error != "" {
		t.Fatalf("keyed post: %+v", rep)
	}
	if len(told) != 1 || told[0] != teamsChatHomeID {
		t.Fatalf("recorder told %v, want the chat itself once", told)
	}
	time.Sleep(200 * time.Millisecond)
	if threadKnownOn(t, r.g, lib.NotifyPlatformTeams, teamsChatHomeID, teamsChatHomeID) {
		t.Fatal("the chat home was recorded as a thread")
	}
	if out := logs.String(); strings.Contains(out, "not a thread of the home channel") || !strings.Contains(out, "the post opened no thread") {
		t.Fatalf("want the post logged at debug as opening no thread, and no warning:\n%s", out)
	}
}

// TestATeamsThreadReplyIsUnchangedWithTheRecordOn: the Teams posts that are
// not a keyed home post (a reply into a thread the request names, keyed or
// not, and the refusals of a thread outside the home) answer and post
// exactly as on a route with no recorder, which is every Teams route before
// the record took Teams threads, and put nothing on the record.
func TestATeamsThreadReplyIsUnchangedWithTheRecordOn(t *testing.T) {
	r := startRigWith(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	pOn, pOff := &fakeNotifyPoster{}, &fakeNotifyPoster{}
	on := teamsHomeRoute(t, r.g, teamsHomeID, pOn)
	if on.threadRecorder == nil {
		t.Fatal("no recorder was set on the Teams route with the mode on")
	}
	off, err := NewTeamsNotifier(pOff, teamsHomeID, nil)
	if err != nil {
		t.Fatal(err)
	}
	armedNotifier(t, off)
	reqs := []lib.NotifyRequest{
		{Text: "Reply.", Thread: teamsOtherThread},
		{Text: "Keyed reply.", Thread: teamsOtherThread, Update: "alert-r1"},
		{Text: "Keyed reply, edited.", Thread: teamsOtherThread, Update: "alert-r1"},
		{Text: "Long reply. " + strings.Repeat("x", discordChunk+10), Thread: teamsOtherThread, Update: "alert-r2"},
		{Text: "Another channel's thread.", Thread: "19:other@thread.tacv2;messageid=1"},
		{Text: "Spelled messageId.", Thread: teamsHomeID + ";messageId=1"},
	}
	for _, req := range reqs {
		gotOn, gotOff := serveJSON(t, on, req), serveJSON(t, off, req)
		if gotOn != gotOff {
			t.Errorf("%q: reply with the record on = %+v, off = %+v", req.Text, gotOn, gotOff)
		}
	}
	postsOn, postsOff := pOn.all(), pOff.all()
	if len(postsOn) != len(postsOff) {
		t.Fatalf("posts with the record on = %+v, off = %+v", postsOn, postsOff)
	}
	for i := range postsOn {
		if postsOn[i] != postsOff[i] {
			t.Errorf("post %d with the record on = %+v, off = %+v", i, postsOn[i], postsOff[i])
		}
	}
	time.Sleep(200 * time.Millisecond)
	if threadKnownOn(t, r.g, lib.NotifyPlatformTeams, teamsHomeID, teamsOtherThread) {
		t.Fatal("a reply into a named thread was recorded")
	}
}

// TestTheTeamsThreadTheRouteAnswersIsTheFormIngressCompares: the thread a
// Teams channel post answers (teamsNotifyLanded, what the adapter returns)
// is recorded in the form a thread delivery names it in, so a change to
// either side that parts them fails here, not as every delivery refused.
func TestTheTeamsThreadTheRouteAnswersIsTheFormIngressCompares(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerThreadSources = []string{"schedule"} })
	teamsHomeRoute(t, tr.g, teamsHomeID, &fakeNotifyPoster{})
	landed := teamsNotifyLanded(teamsHomeID, "", "1763100000000")
	tr.g.recordNotifyThread(lib.NotifyPlatformTeams, teamsHomeID, landed)
	waitFor(t, "the landed thread on the record", func() bool {
		return threadKnownOn(t, tr.g, lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread)
	})
	if reply := tr.submit(t, "schedule", teamsThreadSubmit(nil)); reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("landed %q, delivery naming %q: reply = %+v, want a task", landed, teamsAlertThread, reply)
	}
}

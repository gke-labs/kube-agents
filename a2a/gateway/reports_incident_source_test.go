package gateway

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// sourceRecorder is a home channel and a schedule destination that records
// the incident source of each post it is given.
type sourceRecorder struct {
	home, destination []string
}

func (s *sourceRecorder) homeChannel() string { return "C0HOME" }

func (s *sourceRecorder) Backend() string { return lib.NotifyPlatformSlack }

func (s *sourceRecorder) postHomeReport(_ context.Context, home, thread, _ string, _ json.RawMessage, incidentSource string) (homePost, error) {
	s.home = append(s.home, incidentSource)
	return homePost{Platform: lib.NotifyPlatformSlack, ChatID: home, ThreadID: thread, MessageID: "m1"}, nil
}

func (s *sourceRecorder) postDestinationReport(_ context.Context, channel, thread, _ string, _ json.RawMessage, incidentSource string) (homePost, error) {
	s.destination = append(s.destination, incidentSource)
	return homePost{Platform: lib.NotifyPlatformSlack, ChatID: channel, ThreadID: thread, MessageID: "m1"}, nil
}

// The post of an alert route's run is kept with the alert runs' incident
// source, and every read that hands a report to a turn hands the source
// with it: the next typed turn in the thread, a click on the post, a turn
// on the session-pod route, and each of them again from the stored row in a
// new process. The part that goes on the turn carries it. Catches: a read
// that drops the source; a row written or read back without it; a source
// put in the row's writer field.
func TestTheRelayCarriesTheIncidentSourceOfAnAlertRunsPost(t *testing.T) {
	t.Parallel()
	store := &fakeReports{}
	clock := time.Date(2026, 12, 17, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	const thread = "slack:C8/2200.1"
	const report = "Checkout pods are out of memory."
	want := lib.PushedReport{Text: report, IncidentSource: lib.IncidentSourceAlert}
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	g.reports.putAs(thread, "", "m-alert", report, lib.IncidentSourceAlert)

	platform, session := &SessionRecord{Key: thread}, &SessionRecord{Key: thread, SessionRouted: true}
	if got, _, ok := g.relayedReport(platform, "", true, "m-alert"); !ok || got != want {
		t.Fatalf("a click on the post: %+v %v, want %+v", got, ok, want)
	}
	if got, _, ok := g.relayedReport(session, "", false, ""); !ok || got != want {
		t.Fatalf("a typed turn on the session-pod route: %+v %v, want %+v", got, ok, want)
	}
	got, seq, ok := g.relayedReport(platform, "", false, "")
	if !ok || got != want || seq == 0 {
		t.Fatalf("the typed turn in the thread: %+v %d %v, want %+v", got, seq, ok, want)
	}
	part, err := lib.PushedReportPart(got)
	if err != nil {
		t.Fatalf("the part of the turn: %v", err)
	}
	if read, found, err := lib.PushedReportOf([]lib.Part{part}); err != nil || !found || read != want {
		t.Fatalf("the part read back = %+v %v %v, want %+v", read, found, err, want)
	}

	addr, _ := lib.ReportThreadAddress(thread)
	row, stored := store.rows[addr.Key()]
	if !stored || row.IncidentSource != lib.IncidentSourceAlert || row.Source != lib.ReportSourceRelay {
		t.Fatalf("the stored row = %+v %v, want incident source %q beside the writer %q", row, stored, lib.IncidentSourceAlert, lib.ReportSourceRelay)
	}

	restarted := &Gateway{reports: pushedReports{durable: store, now: tick}}
	if got, _, ok := restarted.relayedReport(session, "", false, ""); !ok || got != want {
		t.Fatalf("a session-routed turn in a new process: %+v %v, want %+v from the row", got, ok, want)
	}
	for i := 1; i <= 2; i++ {
		// The first read takes the row from the bucket and keeps it in memory;
		// the second reads that copy.
		if got, _, ok := restarted.relayedReport(platform, "", false, ""); !ok || got != want {
			t.Fatalf("typed turn %d in a new process: %+v %v, want %+v", i, got, ok, want)
		}
	}
}

// A report that is not the post of an alert route's run is kept and relayed
// with no incident source: a card's report, a scheduled report, and a row
// from before the field. A thread's typed turn carries its newest report, so
// a scheduled report posted after an alert run's is relayed with none, while
// a click on the alert run's post still carries its own. Catches: a source
// that sticks to the thread; a keep with no source that writes one.
func TestAReportThatIsNoAlertRunsPostIsRelayedWithNoIncidentSource(t *testing.T) {
	t.Parallel()
	store := &fakeReports{}
	clock := time.Date(2026, 12, 17, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	const thread = "slack:C8/2200.2"
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	rec := &SessionRecord{Key: thread}
	conv := gatewayConversations{g: g}

	g.reports.put(thread, "", "m-card", "a card's report")
	if got, _, ok := g.relayedReport(rec, "", false, ""); !ok || got != (lib.PushedReport{Text: "a card's report"}) {
		t.Fatalf("a card's report: %+v %v, want no incident source", got, ok)
	}
	conv.KeepReport(thread, "", "m-alert", "an alert run's report", lib.IncidentSourceAlert)
	conv.KeepReport(thread, "", "m-scheduled", "a scheduled report", "")
	if got, _, ok := g.relayedReport(rec, "", false, ""); !ok || got != (lib.PushedReport{Text: "a scheduled report"}) {
		t.Fatalf("the typed turn after a scheduled report: %+v %v, want the newest report and no incident source", got, ok)
	}
	wantAlert := lib.PushedReport{Text: "an alert run's report", IncidentSource: lib.IncidentSourceAlert}
	if got, _, ok := g.relayedReport(rec, "", true, "m-alert"); !ok || got != wantAlert {
		t.Fatalf("a click on the alert run's post: %+v %v, want %+v", got, ok, wantAlert)
	}
	addr, _ := lib.ReportThreadAddress(thread)
	if row := store.rows[addr.Key()]; row.Text != "a scheduled report" || row.IncidentSource != "" {
		t.Fatalf("the stored row = %+v, want the scheduled report with no incident source", row)
	}

	// A row from before the field: the record decodes with no source.
	const older = "slack:C8/2200.3"
	olderAddr, _ := lib.ReportThreadAddress(older)
	store.rows[olderAddr.Key()] = lib.ReportRecord{Text: "kept by an older gateway", Source: lib.ReportSourceRelay, PostedAt: tick(),
		Conversation: older, ChatID: olderAddr.ChatID, ThreadID: olderAddr.ThreadID}
	if got, _, ok := g.relayedReport(&SessionRecord{Key: older}, "", false, ""); !ok || got != (lib.PushedReport{Text: "kept by an older gateway"}) {
		t.Fatalf("a row from before the field: %+v %v, want no incident source", got, ok)
	}
}

// A route posts a run's report with the incident source of that run: the
// alert runs' own for an alert route's run, none for a schedule's, to the
// home channel and to a schedule's destination alike.
func TestARoutePostsAReportWithTheIncidentSourceOfItsRun(t *testing.T) {
	t.Parallel()
	alert := ScheduledReport{Text: "an alert run's report", TriggerName: alertTriggerPrefix + "datadog-prod"}
	scheduled := ScheduledReport{Text: "a scheduled report", TriggerName: "schedule/compliance-audit"}
	rec := &sourceRecorder{}
	home := reportRoute{reporter: rec, channel: "C0HOME"}
	dest := reportRoute{reporter: rec, destination: rec, channel: "C0DEST"}
	for _, route := range []reportRoute{home, dest} {
		for _, report := range []ScheduledReport{alert, scheduled} {
			if _, err := route.post(context.Background(), "", report); err != nil {
				t.Fatal(err)
			}
		}
	}
	want := []string{lib.IncidentSourceAlert, ""}
	for name, got := range map[string][]string{"the home channel": rec.home, "the destination": rec.destination} {
		if len(got) != 2 || got[0] != want[0] || got[1] != want[1] {
			t.Errorf("%s was posted to with the sources %q, want %q", name, got, want)
		}
	}
}

// The post of an alert route's run goes to the route with the alert runs'
// incident source, also when it replies in a thread that was recorded
// before the record named a source. The stored incident row of that reply
// keeps the scheduled reports' source, because the store replaces a row by
// its source; the relay has no such rule, so its copy has the mark.
func TestAnAlertRunsPostIsKeptForTheRelayWithTheAlertIncidentSource(t *testing.T) {
	t.Parallel()
	for name, recorded := range map[string]bool{"a new thread": false, "a reply in a thread recorded with no source": true} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r, home, clock, incidents := alertRig(t)
			wantStored := lib.IncidentSourceAlert
			if recorded {
				thread := ScheduleThread{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "t0", CreatedAt: clock.now()}
				if _, err := putScheduleThread(r.g.threadStore(context.Background()), alertJobKey, thread, 0); err != nil {
					t.Fatal(err)
				}
				wantStored = ""
			}
			if rep := deliverAlert(t, r, "task-00000000000000c1", alertReportText, lib.StateCompleted); rep == nil || rep.Status != scheduledPosted {
				t.Fatalf("record = %+v, want posted", rep)
			}
			posts := home.all()
			if len(posts) != 1 || posts[0].incidentSource != lib.IncidentSourceAlert {
				t.Fatalf("posts = %+v, want one post with the incident source %q", posts, lib.IncidentSourceAlert)
			}
			if sources := incidents.keptSources(); len(sources) != 1 || sources[0] != wantStored {
				t.Fatalf("the stored incident sources = %q, want %q", sources, wantStored)
			}
		})
	}
}

// The notify route keeps a report that it posted with the incident source
// that the post was made with, and the first human turn in the thread
// carries the report with that source on its pushedReport part.
func TestAThreadReplyUnderAnAlertRunsPostCarriesTheIncidentSource(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const home, landed = "C9HOME", "1796167726.843040"
	n, err := NewSlackNotifier(&fakeNotifyPoster{landsIn: landed}, home, nil)
	if err != nil {
		t.Fatal(err)
	}
	n.SetConversations(r.g.Conversations(r.adapter))
	n.jobs, n.done = make(chan notifyJob, notifyQueueDepth), make(chan struct{})
	go n.work()
	t.Cleanup(func() { close(n.jobs) })
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	const report = "Checkout pods are out of memory.\n\nOption A: raise the memory limit."
	post, err := n.postHomeReport(ctx, home, "", report, nil, lib.IncidentSourceAlert)
	if err != nil || post.ThreadID != landed {
		t.Fatalf("post = %+v, err %v", post, err)
	}
	thread := slackConversationID("", home, landed)
	want := keptReport{text: report, incidentSource: lib.IncidentSourceAlert}
	if kept, _, ok := r.g.reports.byMessage(thread, post.MessageID); !ok || kept != want {
		t.Fatalf("the report kept as message %q = %+v %v, want %+v", post.MessageID, kept, ok, want)
	}
	busyTurn(r, thread, "slack", "what does option A change?")
	origin := r.awaitTask(t, "platform")
	got, found, err := lib.PushedReportOf(messageParts(t, origin))
	if err != nil || !found || got != (lib.PushedReport{Text: report, IncidentSource: lib.IncidentSourceAlert}) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want the report with the incident source %q", got, found, err, lib.IncidentSourceAlert)
	}
}

// A thread delivery's post is kept for the relay with the incident source of
// its run too: the alert runs' own for an alert route's run, none for the
// run of another trigger. Its stored incident row has the delivery's own
// source, which is never the alert runs'.
func TestAThreadDeliveryIsPostedWithTheIncidentSourceOfItsRun(t *testing.T) {
	t.Parallel()
	r, home, _, incidents := alertRig(t)
	d := lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryThread, Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100"}
	for _, trigger := range []string{alertTrigger, "event-watcher/k8s-event"} {
		report := ScheduledReport{Text: "a result for the thread", TriggerName: trigger, JobKey: "job", TaskID: "task-00000000000000d1"}
		if _, err := r.g.postThreadDelivery(context.Background(), home, "C0HOME", d, report, "corr-1"); err != nil {
			t.Fatalf("%s: %v", trigger, err)
		}
	}
	posts := home.all()
	if len(posts) != 2 || posts[0].incidentSource != lib.IncidentSourceAlert || posts[1].incidentSource != "" {
		t.Fatalf("posts = %+v, want the alert run's with %q and the other trigger's with none", posts, lib.IncidentSourceAlert)
	}
	stored := d.IncidentSourceOf()
	if sources := incidents.keptSources(); len(sources) != 2 || sources[0] != stored || sources[1] != stored || stored == lib.IncidentSourceAlert {
		t.Fatalf("the stored incident sources = %q, want the delivery's own %q for both", sources, stored)
	}
}

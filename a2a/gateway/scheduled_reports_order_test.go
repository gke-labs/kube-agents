package gateway

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// hookedHomeReporter is a fakeHomeReporter that runs atPost before each post
// answers, so a test can read or change the run's record while its post is
// in flight. The hook runs on the caller's goroutine, before the post.
type hookedHomeReporter struct {
	fakeHomeReporter
	atPost func()
}

func (h *hookedHomeReporter) postHomeReport(ctx context.Context, home, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error) {
	if h.atPost != nil {
		h.atPost()
	}
	return h.fakeHomeReporter.postHomeReport(ctx, home, thread, text, chat, incidentSource)
}

// TestAScheduledRunIsRecordedPostingBeforeItsPost: the record saying a post
// started is written before the post, so a gateway that stops mid-post
// leaves a record its redelivery reads as post_unknown instead of posting
// the report a second time (#7816).
func TestAScheduledRunIsRecordedPostingBeforeItsPost(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	rec, ref, s := scheduledChatRun("task-00000000000000d1")
	var atPost *ScheduledReport
	home := &hookedHomeReporter{fakeHomeReporter: fakeHomeReporter{home: "C0HOME"}}
	home.atPost = func() { atPost = readScheduledReport(t, r, "compliance-audit", ref.ID) }
	r.g.setHomeReporters(home)

	if r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("a posted run was handed back")
	}
	if atPost == nil || atPost.Status != scheduledPosting || atPost.PostStartedAt.IsZero() || atPost.Attempts != 0 {
		t.Fatalf("record at post time = %+v, want posting with the post's start time", atPost)
	}
	if rep := readScheduledReport(t, r, "compliance-audit", ref.ID); rep == nil || rep.Status != scheduledPosted {
		t.Fatalf("record after = %+v, want posted", rep)
	}
}

// scheduledReportKeys lists every record in SCHEDULED_REPORTS.
func scheduledReportKeys(t *testing.T, r *rig) []string {
	t.Helper()
	kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	lister, err := kv.ListKeys(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var keys []string
	for k := range lister.Keys() {
		keys = append(keys, k)
	}
	return keys
}

// TestAChatConversationsTerminalWritesNoScheduledReport: only a schedule
// trigger's conversation records a report. A chat turn's terminal writes no
// record, not even no_delivery, and doesn't try to: a chat conversation's
// job key isn't a valid record key, so a try shows only as its log line
// (#7816).
func TestAChatConversationsTerminalWritesNoScheduledReport(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	conv := "discord:g1/thread-not-a-schedule"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "sr-1", Text: "how is prod?"}
	origin := r.awaitTask(t, "platform")
	completeTask(t, r.execFor(t, origin, "platform"), "prod is healthy")
	waitForRecord(t, r, conv, "the turn's terminal", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })

	if keys := scheduledReportKeys(t, r); len(keys) != 0 {
		t.Fatalf("a chat turn wrote scheduled report records %q", keys)
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("a chat turn posted %q to the home channel", posts)
	}
	if strings.Contains(logs.String(), "scheduled report") {
		t.Fatalf("a chat turn's terminal went through the scheduled delivery:\n%s", logs.String())
	}
}

// TestAChildTerminalInAScheduleConversationWritesNoScheduledReport: a
// schedule run's report is its top-level task's. A child's terminal in the
// same conversation writes no record and posts nothing (#7816). The run's
// own entry is marked a child here, which is what the guard reads.
func TestAChildTerminalInAScheduleConversationWritesNoScheduledReport(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	home := &fakeHomeReporter{home: "C0HOME"}
	tr.g.setHomeReporters(home)
	s := goodScheduleSubmit()
	s.Delivery.SilentWhenClean = false
	runScheduled(t, tr, s, "Two findings.", func(rec *SessionRecord) {
		for i := range rec.Tasks {
			rec.Tasks[i].Role = taskRoleChild
		}
	})
	waitForRunEnded(t, tr)

	if keys := scheduledReportKeys(t, tr.rig); len(keys) != 0 {
		t.Fatalf("a child's terminal wrote scheduled report records %q", keys)
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("a child's terminal posted %q", posts)
	}
}

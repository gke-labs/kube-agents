package gateway

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/nats-io/nats.go/jetstream"
)

// TestAPostWhoseOutcomeIsNotRecordedGoesBackAndEndsPostUnknown: the post
// lands but its outcome's write fails (here a concurrent write moved the
// record's revision). The terminal goes back, the redelivery waits out
// scheduledPostStale, then records post_unknown without posting again: one
// post, and a settled record (#7816).
func TestAPostWhoseOutcomeIsNotRecordedGoesBackAndEndsPostUnknown(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	clock := &testClock{at: time.Date(2026, 12, 4, 9, 0, 0, 0, time.UTC)}
	r.g.scheduleClock = clock.now
	rec, ref, s := scheduledChatRun("task-00000000000000e1")
	kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	key := scheduledReportKey("compliance-audit", ref.ID)
	home := &hookedHomeReporter{fakeHomeReporter: fakeHomeReporter{home: "C0HOME"}}
	home.atPost = func() {
		have, rev, err := getScheduledReport(context.Background(), kv, key)
		if err != nil || have == nil {
			t.Errorf("record at post time: %+v, %v", have, err)
			return
		}
		if _, err := putScheduledReport(context.Background(), kv, key, *have, rev); err != nil {
			t.Errorf("moving the revision: %v", err)
		}
	}
	r.g.setHomeReporters(home)
	try := terminalTry{redeliverable: true, delivery: 1}

	if !r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Two findings.", try) {
		t.Fatal("a post whose outcome was not recorded was not handed back")
	}
	if rep := readScheduledReport(t, r, "compliance-audit", ref.ID); rep == nil || rep.Status != scheduledPosting || rep.PostStartedAt.IsZero() {
		t.Fatalf("record after the post = %+v, want posting with the post's start time", rep)
	}
	home.atPost = nil

	// Inside the stale bound the post may still be in flight: back again,
	// nothing posted.
	try.delivery = 2
	clock.set(clock.now().Add(scheduledPostStale - time.Second))
	if !r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Two findings.", try) {
		t.Fatal("a redelivery inside the stale bound was not handed back")
	}
	try.delivery = 3
	clock.set(clock.now().Add(2 * time.Second))
	if r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Two findings.", try) {
		t.Fatal("a redelivery past the stale bound was handed back")
	}
	if posts := home.calls(); len(posts) != 1 {
		t.Fatalf("posts = %q, want exactly the one", posts)
	}
	rep := readScheduledReport(t, r, "compliance-audit", ref.ID)
	if rep == nil || rep.Status != scheduledPostUnknown || rep.DeliveryReason != lib.ScheduleReportOutcomeLost || !rep.PostStartedAt.IsZero() {
		t.Fatalf("record = %+v, want post_unknown, outcome_lost", rep)
	}
}

// TestARunWithNoTimeLeftOnATryThatCannotGoBackIsPostFailed: with less than
// scheduledKVReserve left in the batch and a try that can't be handed back
// (the heal's), nothing is posted, and the record says post_failed with
// why, logged at WARN, instead of staying posting (#7816).
func TestARunWithNoTimeLeftOnATryThatCannotGoBackIsPostFailed(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	rec, ref, s := scheduledChatRun("task-00000000000000e2")
	ctx, cancel := context.WithTimeout(context.Background(), scheduledKVReserve-time.Second)
	defer cancel()

	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Two findings.", terminalTry{}) {
		t.Fatal("a try that can't go back was handed back")
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("posted %q with no time left", posts)
	}
	rep := readScheduledReport(t, r, "compliance-audit", ref.ID)
	if rep == nil || rep.Status != scheduledPostFailed || rep.LastError != scheduledNoTimeToPost || rep.DeliveryReason != lib.ScheduleReportNoTime || !rep.PostStartedAt.IsZero() || rep.Attempts != 0 {
		t.Fatalf("record = %+v, want post_failed with %q, reason %q and no attempt", rep, scheduledNoTimeToPost, lib.ScheduleReportNoTime)
	}
	warned := false
	for _, line := range strings.Split(logs.String(), "\n") {
		if strings.Contains(line, `"level":"WARN"`) && strings.Contains(line, scheduledNoTimeToPost) && strings.Contains(line, ref.ID) {
			warned = true
		}
	}
	if !warned {
		t.Fatalf("no WARN line saying %q:\n%s", scheduledNoTimeToPost, logs.String())
	}
}

// TestARunWithNoTimeLeftOnATryThatCanGoBackGoesBackUntried: the same short
// batch on a try that can be handed back keeps going back untried, its
// record posting with no post started.
func TestARunWithNoTimeLeftOnATryThatCanGoBackGoesBackUntried(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	rec, ref, s := scheduledChatRun("task-00000000000000e3")
	ctx, cancel := context.WithTimeout(context.Background(), scheduledKVReserve-time.Second)
	defer cancel()

	if !r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("a try that can go back was not handed back")
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("posted %q with no time left", posts)
	}
	if rep := readScheduledReport(t, r, "compliance-audit", ref.ID); rep == nil || rep.Status != scheduledPosting || !rep.PostStartedAt.IsZero() || rep.Attempts != 0 {
		t.Fatalf("record = %+v, want posting, untried", rep)
	}
}

// TestAPostingRecordPastTheStaleBoundReadsPostUnknown: the status a trigger
// status reply carries is post_unknown for a record whose post started
// longer than scheduledStatusStale ago with no outcome, even with no writer
// coming back to settle it. Inside that bound, past scheduledPostStale, a
// writer may still be recording the outcome, so it still reads posting.
// The stored record is left as it is.
func TestAPostingRecordPastTheStaleBoundReadsPostUnknown(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	clock := &testClock{at: time.Date(2026, 12, 4, 9, 0, 0, 0, time.UTC)}
	r.g.scheduleClock = clock.now
	kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	put := func(taskID string, r ScheduledReport) {
		t.Helper()
		r.JobKey, r.TaskID = "compliance-audit", taskID
		if _, err := putScheduledReport(context.Background(), kv, scheduledReportKey(r.JobKey, taskID), r, 0); err != nil {
			t.Fatal(err)
		}
	}
	put("task-00000000000000e4", ScheduledReport{Status: scheduledPosting, PostStartedAt: clock.now().Add(-scheduledStatusStale)})
	put("task-00000000000000e5", ScheduledReport{Status: scheduledPosting, PostStartedAt: clock.now().Add(-scheduledStatusStale + time.Second)})
	put("task-00000000000000e6", ScheduledReport{Status: scheduledPosting})

	for taskID, want := range map[string][2]string{
		"task-00000000000000e4": {scheduledPostUnknown, lib.ScheduleReportOutcomeLost}, // past the bound
		"task-00000000000000e5": {scheduledPosting, ""},                                // its outcome may still be on the way
		"task-00000000000000e6": {scheduledPosting, ""},                                // no post started
	} {
		got, reason, err := r.g.scheduledReportStatus(context.Background(), "compliance-audit", taskID)
		if err != nil || got != want[0] || reason != want[1] {
			t.Errorf("%s: status = %q, reason %q, %v; want %q, %q", taskID, got, reason, err, want[0], want[1])
		}
	}
	if rep := readScheduledReport(t, r, "compliance-audit", "task-00000000000000e4"); rep == nil || rep.Status != scheduledPosting {
		t.Fatalf("stored record = %+v, want it left posting", rep)
	}
}

// TestARecordWriteThatLandedButLostItsAnswerIsTakenAsLanded: a write whose
// answer was lost lands, and its retry then meets the key it created or the
// revision it moved. The store reads the record back, and when it holds the
// exact bytes sent, takes the write as landed at the stored revision.
func TestARecordWriteThatLandedButLostItsAnswerIsTakenAsLanded(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	store := r.g.scheduledStore(context.Background())
	key := scheduledReportKey("compliance-audit", "task-00000000000000e7")
	first := ScheduledReport{JobKey: "compliance-audit", TaskID: "task-00000000000000e7", Status: scheduledPosting,
		FinishedAt: time.Date(2026, 12, 4, 9, 0, 0, 0, time.UTC), Text: "Two <findings> & more."}

	// A create that landed.
	created, err := putScheduledReport(context.Background(), kv, key, first, 0)
	if err != nil {
		t.Fatal(err)
	}
	if rev, err := store.put(key, first, 0); err != nil || rev != created {
		t.Fatalf("create retried over its own write: rev %d, %v; want %d, nil", rev, err, created)
	}

	// An update that landed.
	second := first
	second.Status = scheduledPosted
	updated, err := putScheduledReport(context.Background(), kv, key, second, created)
	if err != nil {
		t.Fatal(err)
	}
	if rev, err := store.put(key, second, created); err != nil || rev != updated {
		t.Fatalf("update retried over its own write: rev %d, %v; want %d, nil", rev, err, updated)
	}
}

// TestARecordWriteMeetingAnotherWritersRecordFails: a record that differs
// from the one sent, even only in a timestamp, is another writer's, and the
// write fails as it did before the read-back.
func TestARecordWriteMeetingAnotherWritersRecordFails(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	store := r.g.scheduledStore(context.Background())
	key := scheduledReportKey("compliance-audit", "task-00000000000000e8")
	theirs := ScheduledReport{JobKey: "compliance-audit", TaskID: "task-00000000000000e8", Status: scheduledPosting,
		FinishedAt: time.Date(2026, 12, 4, 9, 0, 0, 0, time.UTC)}
	ours := theirs
	ours.FinishedAt = theirs.FinishedAt.Add(time.Millisecond)

	rev, err := putScheduledReport(context.Background(), kv, key, theirs, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.put(key, ours, 0); !errors.Is(err, jetstream.ErrKeyExists) {
		t.Fatalf("create over another writer's record: %v, want key exists", err)
	}
	if _, err := putScheduledReport(context.Background(), kv, key, theirs, rev); err != nil {
		t.Fatal(err)
	}
	if _, err := store.put(key, ours, rev); !isMintedAlready(err) {
		t.Fatalf("update over another writer's revision: %v, want wrong last sequence", err)
	}
}

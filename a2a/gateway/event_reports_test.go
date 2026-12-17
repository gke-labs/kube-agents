package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// readEventReport is the event run's record in EVENT_REPORTS, nil when there
// is none.
func readEventReport(t *testing.T, r *rig, jobKey, taskID string) *ScheduledReport {
	t.Helper()
	kv, err := r.client.KV(context.Background(), lib.EventReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	rep, _, err := getScheduledReport(context.Background(), kv, scheduledReportKey(jobKey, taskID))
	if err != nil {
		t.Fatal(err)
	}
	return rep
}

// runEvent submits an admitted event and ends its run with result, returning
// the run's task id.
func runEvent(t *testing.T, tr *triggerRig, s lib.TriggerSubmit, result string) string {
	t.Helper()
	reply := tr.submit(t, "event-watcher", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	completeTask(t, tr.execFor(t, &origin, s.Profile), result)
	return reply.TaskID
}

func startEventRig(t *testing.T) *triggerRig {
	t.Helper()
	return startTriggerRig(t, func(c *Config) {
		c.TriggerEventKinds = []string{"event-watcher/k8s-event"}
	})
}

// An event trigger's finished run is kept in EVENT_REPORTS: its report, its
// trigger and origin, the status local (kept, never posted from there), and
// no creator. Nothing of it goes to SCHEDULED_REPORTS: its delivery is chat,
// not a thread, so the scheduled delivery never sees it.
func TestAnEventRunIsRecordedInTheEventBucketAlone(t *testing.T) {
	tr := startEventRig(t)
	home := &fakeHomeReporter{home: "C0HOME"}
	tr.g.setHomeReporters(home)
	taskID := runEvent(t, tr, goodEventSubmit("k8s-event", "evt-1"), "The pod restarted twice.")

	var rep *ScheduledReport
	waitFor(t, "the event record", func() bool {
		rep = readEventReport(t, tr.rig, "k8s-event", taskID)
		return rep != nil
	})
	if rep.Text != "The pod restarted twice." || rep.State != lib.StateCompleted || rep.Status != scheduledLocal ||
		rep.TriggerName != "event-watcher/k8s-event" || rep.Origin != lib.TriggerOriginBuiltin ||
		rep.Creator != nil || rep.Tier != "" || rep.JobKey != "k8s-event" || rep.TaskID != taskID {
		t.Fatalf("event record = %+v", rep)
	}
	if got := readScheduledReport(t, tr.rig, "k8s-event", taskID); got != nil {
		t.Fatalf("an event run reached SCHEDULED_REPORTS: %+v", got)
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("the record posted %q", posts)
	}
}

// A schedule's run is not an event run: it goes to SCHEDULED_REPORTS as
// before and leaves EVENT_REPORTS empty.
func TestAScheduledRunIsNotRecordedAsAnEvent(t *testing.T) {
	tr := startTriggerRig(t, nil)
	taskID := runScheduled(t, tr, goodScheduleSubmit(), "Two findings.", nil)
	waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the scheduled record", func(*ScheduledReport) bool { return true })
	waitForRunEnded(t, tr)
	if got := readEventReport(t, tr.rig, "compliance-audit", taskID); got != nil {
		t.Fatalf("a scheduled run reached EVENT_REPORTS: %+v", got)
	}
}

// A built-in schedule's record says builtin and names no creator.
func TestABuiltinScheduledRecordNamesNoCreator(t *testing.T) {
	tr := startTriggerRig(t, nil)
	taskID := runScheduled(t, tr, goodScheduleSubmit(), "Two findings.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the scheduled record", func(*ScheduledReport) bool { return true })
	if rep.Origin != lib.TriggerOriginBuiltin || rep.Creator != nil || rep.Tier != "" {
		t.Fatalf("built-in record origin %q creator %+v tier %q", rep.Origin, rep.Creator, rep.Tier)
	}
}

// A user schedule's record carries its creator, as the pseudonymous
// requester the run ran as, and the creator's tier, both as pinned on the
// run's entry at mint: what a reader decides visibility on (#9345).
func TestAUserScheduledRecordCarriesItsCreatorAndTier(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	completeTask(t, tr.execFor(t, &origin, s.Profile), "All quiet.")
	rep := waitForScheduledReport(t, tr.rig, "morning-check", reply.TaskID, "the user schedule's record", func(*ScheduledReport) bool { return true })
	want := TaskRequester{Backend: gchatBackend, Subject: s.Creator.Subject}
	if rep.Origin != lib.TriggerOriginUser || rep.Creator == nil || *rep.Creator != want || rep.Tier != "read" {
		t.Fatalf("user record origin %q creator %+v tier %q", rep.Origin, rep.Creator, rep.Tier)
	}
	if raw, err := json.Marshal(rep); err != nil || strings.Contains(string(raw), userScheduleCreator) {
		t.Fatal("the record carries the creator's own id, not its pseudonym")
	}
}

// A redelivered event terminal meets its own record and leaves it as it
// was: the write is a create.
func TestARedeliveredEventTerminalKeepsTheFirstRecord(t *testing.T) {
	r := startRig(t)
	rec := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-1",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "k8s-event"}}
	ref := TaskRef{ID: "task-0123456789abcdef", Addressee: "cluster", TriggerOrigin: lib.TriggerOriginBuiltin}
	s := lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
	ctx := context.Background()
	r.g.recordEventReport(ctx, rec, ref, ref.ID, s, "First.")
	r.g.recordEventReport(ctx, rec, ref, ref.ID, s, "Second.")
	if rep := readEventReport(t, r, "k8s-event", ref.ID); rep == nil || rep.Text != "First." {
		t.Fatalf("record = %+v, want the first", rep)
	}
}

// A burst of event runs that fills EVENT_REPORTS refuses only its own later
// records: a schedule's run still records in SCHEDULED_REPORTS and posts,
// and the event write that failed costs the terminal at most one short try
// and is never handed back.
func TestABurstThatFillsTheEventBucketLeavesScheduleRecordsAlone(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	js := r.client.JetStream()
	if err := js.DeleteKeyValue(ctx, lib.EventReportsBucket); err != nil {
		t.Fatal(err)
	}
	// discard=new, as the deployment provisions it, and small enough that
	// a few records fill it.
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: lib.EventReportsBucket, History: 1, MaxBytes: 16 << 10}); err != nil {
		t.Fatal(err)
	}
	report := strings.Repeat("x", 4<<10)
	recorded := 0
	for i := range 12 {
		rec := &SessionRecord{Key: fmt.Sprintf("trigger:event-watcher/k8s-event/evt-%d", i),
			Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "k8s-event"}}
		ref := TaskRef{ID: fmt.Sprintf("task-%016x", i), Addressee: "cluster", TriggerOrigin: lib.TriggerOriginBuiltin}
		s := lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
		start := time.Now()
		r.g.recordEventReport(ctx, rec, ref, ref.ID, s, report)
		if took := time.Since(start); took > eventKVTimeout+time.Second {
			t.Fatalf("event write %d took %v", i, took)
		}
		if readEventReport(t, r, "k8s-event", ref.ID) != nil {
			recorded++
		}
	}
	if recorded == 0 || recorded == 12 {
		t.Fatalf("%d of 12 event records landed; want the bucket to fill partway", recorded)
	}

	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	rec, ref, s := scheduledChatRun("task-00000000000000aa")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("the schedule's terminal was handed back with the event bucket full")
	}
	if rep := readScheduledReport(t, r, "compliance-audit", ref.ID); rep == nil || rep.Status != scheduledPosted {
		t.Fatalf("schedule record = %+v, want posted", rep)
	}
}

// With no EVENT_REPORTS bucket (an older operator's bus), an event run's
// end still finishes: the write is one short try, logged and dropped.
func TestAnEventRunEndsWithNoEventBucket(t *testing.T) {
	tr := startEventRig(t)
	if err := tr.client.JetStream().DeleteKeyValue(context.Background(), lib.EventReportsBucket); err != nil {
		t.Fatal(err)
	}
	rec := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-0",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "k8s-event"}}
	ref := TaskRef{ID: "task-00000000000000ee", Addressee: "cluster", TriggerOrigin: lib.TriggerOriginBuiltin}
	start := time.Now()
	tr.g.recordEventReport(context.Background(), rec, ref, ref.ID, lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}, "Done.")
	if took := time.Since(start); took > eventKVTimeout+time.Second {
		t.Fatalf("a write with no bucket took %v", took)
	}
	s := goodEventSubmit("k8s-event", "evt-1")
	runEvent(t, tr, s, "Done.")
	waitForRecord(t, tr.rig, "trigger:"+s.IdempotencyKey, "the run's terminal", func(rec *SessionRecord) bool {
		return rec.ActiveTask == nil
	})
}

func TestIsEventConversation(t *testing.T) {
	for key, want := range map[string]bool{
		"trigger:event-watcher/k8s-event/evt-1":               true,
		"trigger:alertmanager/firing/abc":                     true,
		"trigger:schedule/kubeagents-system/compliance-audit": false,
		"trigger:":       false,
		"gchat:spaces/x": false,
		"console:abc":    false,
	} {
		if got := isEventConversation(key); got != want {
			t.Errorf("isEventConversation(%q) = %v, want %v", key, got, want)
		}
	}
}

// Only a top-level run the gateway didn't cancel, on an event trigger's
// conversation, is kept: a canceled run's stop is its record, and a child's
// end is part of its parent's run.
func TestOnlyATopLevelUncanceledEventRunIsRecorded(t *testing.T) {
	event := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-1"}
	schedule := &SessionRecord{Key: scheduleConversation}
	for _, c := range []struct {
		name  string
		rec   *SessionRecord
		ref   TaskRef
		muted bool
		want  bool
	}{
		{"top-level event run", event, TaskRef{ID: "t1"}, false, true},
		{"canceled event run", event, TaskRef{ID: "t1", Canceled: true}, true, false},
		{"event run's child", event, TaskRef{ID: "t2", Role: taskRoleChild}, false, false},
		{"schedule run", schedule, TaskRef{ID: "t3"}, false, false},
	} {
		if got := recordsEventRun(c.rec, c.ref, c.muted); got != c.want {
			t.Errorf("%s: recordsEventRun = %v, want %v", c.name, got, c.want)
		}
	}
}

// An event run whose delivery is a thread, which the scheduled delivery
// posts and records in SCHEDULED_REPORTS, is kept in EVENT_REPORTS saying
// so, not as local.
func TestAThreadDeliveryEventRecordPointsAtItsScheduledRecord(t *testing.T) {
	r := startRig(t)
	rec := &SessionRecord{Key: "trigger:event-watcher/k8s-event/evt-1",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryThread, JobKey: "k8s-event"}}
	ref := TaskRef{ID: "task-0123456789abcdef", Addressee: "cluster", TriggerOrigin: lib.TriggerOriginBuiltin}
	s := lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
	r.g.recordEventReport(context.Background(), rec, ref, ref.ID, s, "Replied in the thread.")
	if rep := readEventReport(t, r, "k8s-event", ref.ID); rep == nil || rep.Status != eventRecordedElsewhere {
		t.Fatalf("record = %+v, want status %s", rep, eventRecordedElsewhere)
	}
}

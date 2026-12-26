package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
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

func metricsEventReportCount(t *testing.T, m *Metrics, trigger, status string) float64 {
	t.Helper()
	return counterValue(t, m.eventReports.WithLabelValues(trigger, status))
}

func metricsEventReportTotal(t *testing.T, m *Metrics) float64 {
	t.Helper()
	var total float64
	for _, trigger := range append(append([]string(nil), metricsEventReportTriggers...), metricsLabelOther) {
		for _, status := range append(append([]string(nil), metricsEventReportStatuses...), metricsLabelOther) {
			total += metricsEventReportCount(t, m, trigger, status)
		}
	}
	return total
}

func eventThreadRun(trigger, jobKey, taskID string) (*SessionRecord, TaskRef, lib.StatusUpdate) {
	d := &lib.ScheduleDelivery{
		Mode:     lib.ScheduleDeliveryThread,
		JobKey:   jobKey,
		Platform: lib.NotifyPlatformSlack,
		ChatID:   "C0HOME",
		ThreadID: "1763100000.000100",
	}
	rec := &SessionRecord{Key: "trigger:" + trigger + "/" + taskID, Delivery: d}
	ref := TaskRef{
		ID:            taskID,
		Addressee:     "cluster",
		Delivery:      d,
		TriggerOrigin: lib.TriggerOriginBuiltin,
		Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: trigger},
	}
	return rec, ref, lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
}

// recordEventReport counts only status == "local" after store.put succeeds:
// thread deliveries (scheduled_delivery), redelivered terminals (ErrKeyExists,
// including identical bytes under a frozen clock), and failed writes count 0.
func TestEventReportsCounterInRecordEventReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	m := r.g.Metrics()
	ctx := context.Background()
	frozen := time.Date(2026, 12, 23, 8, 0, 0, 0, time.UTC)
	r.g.scheduleClock = func() time.Time { return frozen }

	// All three allowlisted triggers count once when status == "local" and put succeeds.
	for i, trigger := range []string{eventTriggerCCCStockout, eventTriggerK8sEvent, eventTriggerGitopsDrift} {
		taskID := fmt.Sprintf("task-local-%04d", i)
		rec := &SessionRecord{
			Key:      "trigger:" + trigger + "/evt-" + taskID,
			Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryLocal, JobKey: "job"},
		}
		ref := TaskRef{
			ID:            taskID,
			Addressee:     "cluster",
			Delivery:      rec.Delivery,
			TriggerOrigin: lib.TriggerOriginBuiltin,
			Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: trigger},
		}
		s := lib.StatusUpdate{TaskID: taskID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
		r.g.recordEventReport(ctx, rec, ref, taskID, s, "Diagnosis report.")
		if got := metricsEventReportCount(t, m, trigger, scheduledLocal); got != 1 {
			t.Fatalf("%s local count = %v, want 1", trigger, got)
		}
		// Redelivery with identical text and frozen clock must NOT double-count,
		// and eventStore's single-try putChecked must return ErrKeyExists directly
		// without reading back identical bytes as success.
		r.g.recordEventReport(ctx, rec, ref, taskID, s, "Diagnosis report.")
		saved := readEventReport(t, r, "job", taskID)
		estore, ecancel := r.g.eventStore(ctx)
		if _, created, perr := estore.putChecked(scheduledReportKey("job", taskID), *saved, 0); !errors.Is(perr, jetstream.ErrKeyExists) || created {
			ecancel()
			t.Fatalf("%s eventStore identical-bytes retry = (created=%v, err=%v), want (false, ErrKeyExists)", trigger, created, perr)
		}
		ecancel()
		// Redelivery with different text (ErrKeyExists) must NOT double-count.
		r.g.recordEventReport(ctx, rec, ref, taskID, s, "Different text.")
		if got := metricsEventReportCount(t, m, trigger, scheduledLocal); got != 1 {
			t.Fatalf("%s local count after redeliveries = %v, want 1", trigger, got)
		}
	}

	// Thread delivery writes status == "scheduled_delivery" to EVENT_REPORTS:
	// recordEventReport must not count it (deliverScheduledReport owns it).
	threadRec, threadRef, threadStatus := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-thread-skip")
	r.g.recordEventReport(ctx, threadRec, threadRef, threadRef.ID, threadStatus, "Replied in thread.")
	if got := metricsEventReportTotal(t, m); got != 3 {
		t.Fatalf("scheduled_delivery incremented event_reports_total to %v, want 3", got)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, metricsLabelOther); got != 0 {
		t.Fatalf("scheduled_delivery landed in other: %v", got)
	}

	// Failed store.put (missing EVENT_REPORTS bucket) must NOT increment.
	if err := r.client.JetStream().DeleteKeyValue(ctx, lib.EventReportsBucket); err != nil {
		t.Fatal(err)
	}
	failRec := &SessionRecord{
		Key:      "trigger:event-watcher/ccc-stockout/evt-fail",
		Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryLocal, JobKey: "ccc-stockout"},
	}
	failRef := TaskRef{
		ID:            "task-put-fail",
		Addressee:     "cluster",
		Delivery:      failRec.Delivery,
		TriggerOrigin: lib.TriggerOriginBuiltin,
		Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: eventTriggerCCCStockout},
	}
	r.g.recordEventReport(ctx, failRec, failRef, failRef.ID, lib.StatusUpdate{TaskID: failRef.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}, "Lost.")
	if got := metricsEventReportTotal(t, m); got != 3 {
		t.Fatalf("failed store.put incremented event_reports_total to %v, want 3", got)
	}
}

// deliverScheduledReport increments event_reports_total once per settled
// outcome after store.put succeeds for event conversations only: schedules
// never count, already-settled redeliveries (have.settled()) never count,
// retryable failures (redeliver == true) never count until settled, and
// store.put failures never count.
func TestEventReportsCounterInDeliverScheduledReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	m := r.g.Metrics()
	ctx := context.Background()

	// 1. Posted + already-settled redelivery skipped.
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-posted")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Diagnosis posted.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("posted returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPosted); got != 1 {
		t.Fatalf("posted = %v, want 1", got)
	}
	// Redelivered terminal meets have.settled() and must NOT increment again.
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Diagnosis posted.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("settled redelivery returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPosted); got != 1 {
		t.Fatalf("posted after settled redelivery = %v, want 1", got)
	}

	// 2. Retryable post failure (redeliver=true) counts 0 (not even under
	// status="other" for the unsettled "posting" status), then final success counts 1.
	flaky := &fakeHomeReporter{home: "C0HOME", fail: func(call int) bool { return call == 1 }}
	r.g.setHomeReporters(flaky)
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-retry")
	totalBeforeRetry := metricsEventReportTotal(t, m)
	if !r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Try again.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("first transient failure did not return redeliver=true")
	}
	if got := metricsEventReportTotal(t, m); got != totalBeforeRetry {
		t.Fatalf("total after retryable failure = %v, want %v (unsettled posting status must not count)", got, totalBeforeRetry)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPosted); got != 1 {
		t.Fatalf("posted after retryable failure = %v, want 1", got)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 0 {
		t.Fatalf("post_failed after retryable failure = %v, want 0", got)
	}
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Try again.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("second try succeeded yet returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPosted); got != 2 {
		t.Fatalf("posted after retry succeeded = %v, want 2", got)
	}

	// 3. stored_no_home (no home channel for platform) + settled redelivery skipped.
	r.g.setHomeReporters(&fakeHomeReporter{home: ""})
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-nohome")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "No home.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("stored_no_home returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledStoredNoHome); got != 1 {
		t.Fatalf("stored_no_home = %v, want 1", got)
	}
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "No home.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("stored_no_home redelivery returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledStoredNoHome); got != 1 {
		t.Fatalf("stored_no_home after settled redelivery = %v, want 1", got)
	}

	// 4. silent (SilentWhenClean + [SILENT]).
	r.g.setHomeReporters(home)
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-silent")
	ref.Delivery.SilentWhenClean = true
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, scheduledSilentMarker, terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("silent returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledSilent); got != 1 {
		t.Fatalf("silent = %v, want 1", got)
	}

	// 5. post_failed (non-redeliverable failure) + settled redelivery skipped.
	r.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME", fail: func(int) bool { return true }})
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-failed")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Permanent fail.", terminalTry{redeliverable: false, delivery: 1}) {
		t.Fatal("non-redeliverable failure returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 1 {
		t.Fatalf("post_failed = %v, want 1", got)
	}
	r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Permanent fail.", terminalTry{redeliverable: false, delivery: 2})
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 1 {
		t.Fatalf("post_failed after settled redelivery = %v, want 1", got)
	}

	// 6. post_unknown via errPostOutcomeUnknown.
	r.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME", fail: func(int) bool { return true }, err: errPostOutcomeUnknown})
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-unknown")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Outcome unknown.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("post_unknown returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostUnknown); got != 1 {
		t.Fatalf("post_unknown = %v, want 1", got)
	}

	// 7. post_unknown via stale PostStartedAt.
	r.g.setHomeReporters(home)
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-stale")
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := putScheduledReport(ctx, kv, scheduledReportKey("ccc-stockout", ref.ID), ScheduledReport{
		JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: ref.ID,
		Status: scheduledPosting, Text: "In flight.", PostStartedAt: time.Now().Add(-2 * scheduledPostStale),
	}, 0); err != nil {
		t.Fatal(err)
	}
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "In flight.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("stale PostStartedAt returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostUnknown); got != 2 {
		t.Fatalf("post_unknown after stale PostStartedAt = %v, want 2", got)
	}

	// 8. postTimeout <= 0: redeliverable counts 0 (including status="other");
	// non-redeliverable settles post_failed and counts 1.
	shortCtx, cancel := context.WithDeadline(ctx, time.Now().Add(scheduledKVReserve/2))
	defer cancel()
	totalBeforeNoTime := metricsEventReportTotal(t, m)
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-notime-retry")
	if !r.g.deliverScheduledReport(shortCtx, rec, ref, ref.ID, s, "No time yet.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("redeliverable postTimeout<=0 returned redeliver=false")
	}
	if got := metricsEventReportTotal(t, m); got != totalBeforeNoTime {
		t.Fatalf("total after redeliverable postTimeout<=0 = %v, want %v (unsettled posting status must not count)", got, totalBeforeNoTime)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 1 {
		t.Fatalf("post_failed after redeliverable postTimeout<=0 = %v, want 1", got)
	}
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-notime-final")
	if r.g.deliverScheduledReport(shortCtx, rec, ref, ref.ID, s, "No time left.", terminalTry{redeliverable: false, delivery: 1}) {
		t.Fatal("non-redeliverable postTimeout<=0 returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 2 {
		t.Fatalf("post_failed after non-redeliverable postTimeout<=0 = %v, want 2", got)
	}

	// 9. Schedule runs through deliverScheduledReport must NEVER touch
	// event_reports_total across any settled path (posted, stored_no_home,
	// stale PostStartedAt, or non-redeliverable postTimeout <= 0).
	totalBeforeSchedule := metricsEventReportTotal(t, m)
	r.g.setHomeReporters(home)
	schedRec, schedRef, schedStatus := scheduledChatRun("task-sched-excluded")
	if r.g.deliverScheduledReport(ctx, schedRec, schedRef, schedRef.ID, schedStatus, "Audit.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("schedule post returned redeliver=true")
	}
	r.g.setHomeReporters(&fakeHomeReporter{home: ""})
	schedNoHomeRec, schedNoHomeRef, schedNoHomeStatus := scheduledChatRun("task-sched-nohome")
	if r.g.deliverScheduledReport(ctx, schedNoHomeRec, schedNoHomeRef, schedNoHomeRef.ID, schedNoHomeStatus, "Audit.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("schedule stored_no_home returned redeliver=true")
	}
	r.g.setHomeReporters(home)
	schedStaleRec, schedStaleRef, schedStaleStatus := scheduledChatRun("task-sched-stale")
	if _, err := putScheduledReport(ctx, kv, scheduledReportKey(schedStaleRef.Delivery.JobKey, schedStaleRef.ID), ScheduledReport{
		JobKey: schedStaleRef.Delivery.JobKey, TriggerName: "schedule/compliance-audit", TaskID: schedStaleRef.ID,
		Status: scheduledPosting, Text: "In flight.", PostStartedAt: time.Now().Add(-2 * scheduledPostStale),
	}, 0); err != nil {
		t.Fatal(err)
	}
	if r.g.deliverScheduledReport(ctx, schedStaleRec, schedStaleRef, schedStaleRef.ID, schedStaleStatus, "In flight.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("schedule stale PostStartedAt returned redeliver=true")
	}
	schedNoTimeRec, schedNoTimeRef, schedNoTimeStatus := scheduledChatRun("task-sched-notime")
	if r.g.deliverScheduledReport(shortCtx, schedNoTimeRec, schedNoTimeRef, schedNoTimeRef.ID, schedNoTimeStatus, "No time.", terminalTry{redeliverable: false, delivery: 1}) {
		t.Fatal("schedule non-redeliverable postTimeout<=0 returned redeliver=true")
	}
	if got := metricsEventReportTotal(t, m); got != totalBeforeSchedule {
		t.Fatalf("schedule runs moved event_reports_total from %v to %v", totalBeforeSchedule, got)
	}

	// 10. Alert-webhook chat run (alert-webhook/<sender>) collapses trigger to "other"
	// so no user-defined sender name becomes a label value.
	alertDelivery := &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "pagerduty-prod"}
	alertRec := &SessionRecord{Key: "trigger:alert-webhook/pagerduty-prod/inc-1", Delivery: alertDelivery}
	alertRef := TaskRef{
		ID:            "task-alert-other",
		Addressee:     "triage",
		Delivery:      alertDelivery,
		TriggerOrigin: lib.TriggerOriginBuiltin,
		Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: alertTriggerPrefix + "pagerduty-prod"},
	}
	if r.g.deliverScheduledReport(ctx, alertRec, alertRef, alertRef.ID, lib.StatusUpdate{TaskID: alertRef.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}, "Alert handled.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("alert chat run returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, metricsLabelOther, scheduledPosted); got != 1 {
		t.Fatalf("alert-webhook trigger did not collapse to other/posted: %v", got)
	}

	// 11. store.put failure after a successful post in deliverScheduledReport must NOT increment.
	totalBeforePutFail := metricsEventReportTotal(t, m)
	dropBucketOnPost := &fakeHomeReporter{
		home: "C0HOME",
		fail: func(int) bool {
			_ = r.client.JetStream().DeleteKeyValue(ctx, lib.ScheduledReportsBucket)
			return false
		},
	}
	r.g.setHomeReporters(dropBucketOnPost)
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-putfail-after-post")
	r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Posted then bucket gone.", terminalTry{redeliverable: false, delivery: 1})
	if got := metricsEventReportTotal(t, m); got != totalBeforePutFail {
		t.Fatalf("deliverScheduledReport post-outcome store.put failure moved event_reports_total from %v to %v", totalBeforePutFail, got)
	}
	// Pre-write store.get/store.put failure (bucket already absent) must also NOT increment.
	rec, ref, s = eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-evt-putfail")
	r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Bucket gone.", terminalTry{redeliverable: false, delivery: 1})
	if got := metricsEventReportTotal(t, m); got != totalBeforePutFail {
		t.Fatalf("deliverScheduledReport store.put failure moved event_reports_total from %v to %v", totalBeforePutFail, got)
	}
}

// scheduledRecordFailed transitions a posting record to post_failed (zero
// PostStartedAt) or post_unknown (non-zero PostStartedAt) when record writes
// fail past retries: for an event conversation, a successful best-effort put
// counts once under the matching status; retries before exhaustion, schedule
// records, and failed best-effort puts count 0.
func TestEventReportsCounterInScheduledRecordFailed(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	m := r.g.Metrics()
	ctx := context.Background()
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	store := r.g.scheduledStore(ctx)

	// 1. Retryable call below scheduledRecordAttempts returns redeliver=true and counts 0.
	retryKey := scheduledReportKey("ccc-stockout", "task-rec-fail-retry")
	if _, err := putScheduledReport(ctx, kv, retryKey, ScheduledReport{
		JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: "task-rec-fail-retry",
		Status: scheduledPosting, Text: "In flight.",
	}, 0); err != nil {
		t.Fatal(err)
	}
	if !r.g.scheduledRecordFailed(store, retryKey, terminalTry{redeliverable: true, delivery: scheduledRecordAttempts - 1}, errors.New("kv down"), nil, scheduledPosting, true) {
		t.Fatal("retry below scheduledRecordAttempts returned redeliver=false")
	}
	if got := metricsEventReportTotal(t, m); got != 0 {
		t.Fatalf("retry below scheduledRecordAttempts incremented event_reports_total to %v, want 0", got)
	}

	// 2. Exhausted retry (delivery == scheduledRecordAttempts) with zero PostStartedAt -> post_failed (+1).
	if r.g.scheduledRecordFailed(store, retryKey, terminalTry{redeliverable: true, delivery: scheduledRecordAttempts}, errors.New("kv down"), nil, scheduledPosting, true) {
		t.Fatal("exhausted try returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 1 {
		t.Fatalf("scheduledRecordFailed post_failed = %v, want 1", got)
	}

	// 3. Exhausted try with non-zero PostStartedAt -> post_unknown (+1), post_failed unchanged.
	unknownKey := scheduledReportKey("ccc-stockout", "task-rec-fail-unknown")
	if _, err := putScheduledReport(ctx, kv, unknownKey, ScheduledReport{
		JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: "task-rec-fail-unknown",
		Status: scheduledPosting, Text: "In flight.", PostStartedAt: time.Now().Add(-time.Second),
	}, 0); err != nil {
		t.Fatal(err)
	}
	if r.g.scheduledRecordFailed(store, unknownKey, terminalTry{redeliverable: false, delivery: 1}, errors.New("kv down"), nil, scheduledPosting, true) {
		t.Fatal("exhausted post_unknown try returned redeliver=true")
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostUnknown); got != 1 {
		t.Fatalf("scheduledRecordFailed post_unknown = %v, want 1", got)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPostFailed); got != 1 {
		t.Fatalf("scheduledRecordFailed post_unknown moved post_failed to %v, want 1", got)
	}

	// 4. Schedule record (isEvent=false) must NOT count.
	schedKey := scheduledReportKey("compliance-audit", "task-rec-fail-sched")
	if _, err := putScheduledReport(ctx, kv, schedKey, ScheduledReport{
		JobKey: "compliance-audit", TriggerName: "schedule/compliance-audit", TaskID: "task-rec-fail-sched",
		Status: scheduledPosting, Text: "In flight.",
	}, 0); err != nil {
		t.Fatal(err)
	}
	r.g.scheduledRecordFailed(store, schedKey, terminalTry{redeliverable: false, delivery: 1}, errors.New("kv down"), nil, scheduledPosting, false)
	if got := metricsEventReportTotal(t, m); got != 2 {
		t.Fatalf("schedule scheduledRecordFailed moved event_reports_total to %v, want 2", got)
	}

	// 5. Failed best-effort store.put inside scheduledRecordFailed must count 0.
	failKey := scheduledReportKey("ccc-stockout", "task-rec-fail-puterr")
	if _, err := putScheduledReport(ctx, kv, failKey, ScheduledReport{
		JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: "task-rec-fail-puterr",
		Status: scheduledPosting, Text: "In flight.",
	}, 0); err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int32
	r.g.scheduledKVHook = func(hctx context.Context, bucket string) {
		if bucket == lib.ScheduledReportsBucket && calls.Add(1) == 2 {
			_ = r.client.JetStream().DeleteKeyValue(ctx, lib.ScheduledReportsBucket)
		}
	}
	r.g.scheduledRecordFailed(store, failKey, terminalTry{redeliverable: false, delivery: 1}, errors.New("kv down"), nil, scheduledPosting, true)
	r.g.scheduledKVHook = nil
	if got := metricsEventReportTotal(t, m); got != 2 {
		t.Fatalf("failed best-effort put in scheduledRecordFailed moved event_reports_total to %v, want 2", got)
	}
}

// Every settled write site in deliverScheduledReport and scheduledRecordFailed
// must increment event_reports_total only after store.putChecked succeeds:
// deleting the bucket between store.get and store.putChecked keeps every
// counter at 0.
func TestEventReportsCounterSkipsFailedPutAtEverySettledSite(t *testing.T) {
	t.Parallel()
	dropOnSecondKVCall := func(ctx context.Context, r *rig) {
		var calls atomic.Int32
		r.g.scheduledKVHook = func(_ context.Context, bucket string) {
			if bucket == lib.ScheduledReportsBucket && calls.Add(1) == 2 {
				_ = r.client.JetStream().DeleteKeyValue(ctx, lib.ScheduledReportsBucket)
			}
		}
	}

	t.Run("stale_post_unknown", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		ctx := context.Background()
		kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
		if err != nil {
			t.Fatal(err)
		}
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-fail-stale")
		if _, err := putScheduledReport(ctx, kv, scheduledReportKey("ccc-stockout", ref.ID), ScheduledReport{
			JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: ref.ID,
			Status: scheduledPosting, Text: "In flight.", PostStartedAt: time.Now().Add(-2 * scheduledPostStale),
		}, 0); err != nil {
			t.Fatal(err)
		}
		dropOnSecondKVCall(ctx, r)
		r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "In flight.", terminalTry{redeliverable: true, delivery: 2})
		if got := metricsEventReportTotal(t, r.g.Metrics()); got != 0 {
			t.Fatalf("failed stale-post put incremented event_reports_total to %v, want 0", got)
		}
	})

	t.Run("stored_no_home", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		ctx := context.Background()
		r.g.setHomeReporters(&fakeHomeReporter{home: ""})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-fail-nohome")
		dropOnSecondKVCall(ctx, r)
		if !r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "No home.", terminalTry{redeliverable: true, delivery: 1}) {
			t.Fatal("failed stored_no_home put did not return redeliver=true")
		}
		if got := metricsEventReportTotal(t, r.g.Metrics()); got != 0 {
			t.Fatalf("failed stored_no_home put incremented event_reports_total to %v, want 0", got)
		}
	})

	t.Run("no_time_post_failed", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		ctx := context.Background()
		r.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-fail-notime")
		shortCtx, cancel := context.WithDeadline(ctx, time.Now().Add(scheduledKVReserve/2))
		defer cancel()
		dropOnSecondKVCall(ctx, r)
		r.g.deliverScheduledReport(shortCtx, rec, ref, ref.ID, s, "No time.", terminalTry{redeliverable: false, delivery: 1})
		if got := metricsEventReportTotal(t, r.g.Metrics()); got != 0 {
			t.Fatalf("failed postTimeout<=0 put incremented event_reports_total to %v, want 0", got)
		}
	})

	t.Run("post_outcome_posted", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		ctx := context.Background()
		r.g.setHomeReporters(&fakeHomeReporter{
			home: "C0HOME",
			fail: func(int) bool {
				_ = r.client.JetStream().DeleteKeyValue(ctx, lib.ScheduledReportsBucket)
				return false
			},
		})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-fail-post-outcome")
		r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Posted.", terminalTry{redeliverable: false, delivery: 1})
		if got := metricsEventReportTotal(t, r.g.Metrics()); got != 0 {
			t.Fatalf("failed post-outcome put incremented event_reports_total to %v, want 0", got)
		}
	})

	t.Run("scheduled_record_failed", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		ctx := context.Background()
		kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
		if err != nil {
			t.Fatal(err)
		}
		key := scheduledReportKey("ccc-stockout", "task-fail-recfailed")
		if _, err := putScheduledReport(ctx, kv, key, ScheduledReport{
			JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: "task-fail-recfailed",
			Status: scheduledPosting, Text: "In flight.", PostStartedAt: time.Now().Add(-time.Second),
		}, 0); err != nil {
			t.Fatal(err)
		}
		dropOnSecondKVCall(ctx, r)
		r.g.scheduledRecordFailed(r.g.scheduledStore(ctx), key, terminalTry{redeliverable: false, delivery: 1}, errors.New("kv down"), nil, scheduledPosting, true)
		if got := metricsEventReportTotal(t, r.g.Metrics()); got != 0 {
			t.Fatalf("failed scheduledRecordFailed put incremented event_reports_total to %v, want 0", got)
		}
	})
}

// Two gateway replicas settling the same event task concurrently on the same
// NATS JetStream cluster (synchronized via a channel barrier right before the
// settled write, with identical frozen clocks so serialized bytes match) must
// count at most once across both replicas for every counted settled status,
// while leaving delivery behavior (redeliver == false) unchanged for the loser.
func TestEventReportsCounterCountsAtMostOnceAcrossConcurrentReplicas(t *testing.T) {
	t.Parallel()
	srv := startServer(t)
	url := srv.ClientURL()
	frozen := time.Date(2026, 12, 23, 10, 0, 0, 0, time.UTC)

	newBarrier := func() func() {
		var ready sync.WaitGroup
		ready.Add(2)
		release := make(chan struct{})
		var once sync.Once
		return func() {
			ready.Done()
			ready.Wait()
			once.Do(func() { close(release) })
			<-release
		}
	}

	// hookBeforeCall blocks both replicas at their Nth KV call against bucket
	// so both enter store.putChecked together after reading the same revision.
	hookBeforeCall := func(r1, r2 *rig, bucket string, targetCall int32) {
		wait := newBarrier()
		for _, r := range []*rig{r1, r2} {
			var calls atomic.Int32
			r.g.scheduledKVHook = func(_ context.Context, b string) {
				if b == bucket && calls.Add(1) == targetCall {
					wait()
				}
			}
		}
	}

	runPair := func(t *testing.T, fn func(r *rig) bool) (r1, r2 *rig, redel1, redel2 bool) {
		t.Helper()
		r1 = startRigOn(t, url, nil, nil)
		r2 = startRigOn(t, url, nil, nil)
		r1.g.scheduleClock = func() time.Time { return frozen }
		r2.g.scheduleClock = func() time.Time { return frozen }
		return r1, r2, false, false
	}

	execBoth := func(r1, r2 *rig, fn func(r *rig) bool) (redel1, redel2 bool) {
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			redel1 = fn(r1)
		}()
		go func() {
			defer wg.Done()
			redel2 = fn(r2)
		}()
		wg.Wait()
		return redel1, redel2
	}

	assertSumOne := func(t *testing.T, r1, r2 *rig, status string) {
		t.Helper()
		c1 := metricsEventReportCount(t, r1.g.Metrics(), eventTriggerCCCStockout, status)
		c2 := metricsEventReportCount(t, r2.g.Metrics(), eventTriggerCCCStockout, status)
		if c1+c2 != 1 {
			t.Fatalf("%s sum across 2 replicas = %v + %v = %v, want 1", status, c1, c2, c1+c2)
		}
		tot1 := metricsEventReportTotal(t, r1.g.Metrics())
		tot2 := metricsEventReportTotal(t, r2.g.Metrics())
		if tot1+tot2 != 1 {
			t.Fatalf("total across 2 replicas = %v + %v = %v, want 1", tot1, tot2, tot1+tot2)
		}
	}

	seedPosting := func(t *testing.T, r *rig, taskID string, started time.Time) {
		t.Helper()
		kv, err := r.client.KV(context.Background(), lib.ScheduledReportsBucket)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := putScheduledReport(context.Background(), kv, scheduledReportKey("ccc-stockout", taskID), ScheduledReport{
			JobKey: "ccc-stockout", TriggerName: eventTriggerCCCStockout, TaskID: taskID,
			FinishedAt: frozen, State: lib.StateCompleted, Status: scheduledPosting,
			Text: "Diagnosis report.", PostStartedAt: started,
		}, 0); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("local", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		hookBeforeCall(r1, r2, lib.EventReportsBucket, 1)
		rec := &SessionRecord{
			Key:      "trigger:" + eventTriggerCCCStockout + "/evt-race-local",
			Delivery: &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryLocal, JobKey: "ccc-stockout"},
		}
		ref := TaskRef{
			ID: "task-race-local", Addressee: "cluster", Delivery: rec.Delivery,
			TriggerOrigin: lib.TriggerOriginBuiltin,
			Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: eventTriggerCCCStockout},
		}
		s := lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
		execBoth(r1, r2, func(r *rig) bool {
			r.g.recordEventReport(context.Background(), rec, ref, ref.ID, s, "Diagnosis report.")
			return false
		})
		assertSumOne(t, r1, r2, scheduledLocal)
	})

	t.Run("posted", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		postBarrier := newBarrier()
		var reached atomic.Int32
		for _, r := range []*rig{r1, r2} {
			r.g.setHomeReporters(&fakeHomeReporter{
				home: "C0HOME",
				fail: func(int) bool {
					reached.Add(1)
					postBarrier()
					return false
				},
			})
		}
		// Synchronize before the pre-post put so both win/read-back rev 1 under
		// the frozen clock and then race on the post-outcome putChecked.
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-posted")
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Diagnosis posted.", terminalTry{redeliverable: true, delivery: 1})
		})
		if reached.Load() != 2 {
			t.Fatalf("both replicas should have raced into post outcome put; reached = %d", reached.Load())
		}
		if redel1 || redel2 {
			t.Fatalf("loser or winner returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledPosted)
	})

	t.Run("stored_no_home", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		r1.g.setHomeReporters(&fakeHomeReporter{home: ""})
		r2.g.setHomeReporters(&fakeHomeReporter{home: ""})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-nohome")
		seedPosting(t, r1, ref.ID, time.Time{})
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Diagnosis report.", terminalTry{redeliverable: true, delivery: 2})
		})
		if redel1 || redel2 {
			t.Fatalf("stored_no_home returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledStoredNoHome)
	})

	t.Run("silent", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		r1.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
		r2.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-silent")
		ref.Delivery.SilentWhenClean = true
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, scheduledSilentMarker, terminalTry{redeliverable: true, delivery: 1})
		})
		if redel1 || redel2 {
			t.Fatalf("silent returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledSilent)
	})

	t.Run("no_delivery", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		rec := &SessionRecord{Key: "trigger:" + eventTriggerCCCStockout + "/evt-race-nodelivery"}
		ref := TaskRef{
			ID: "task-race-nodelivery", Addressee: "cluster",
			TriggerOrigin: lib.TriggerOriginBuiltin,
			Requester:     &TaskRequester{Backend: triggerRequesterBackend, Subject: eventTriggerCCCStockout},
		}
		s := lib.StatusUpdate{TaskID: ref.ID, Status: lib.TaskStatus{State: lib.StateCompleted}, Final: true}
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "No delivery.", terminalTry{redeliverable: true, delivery: 1})
		})
		if redel1 || redel2 {
			t.Fatalf("no_delivery returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledNoDelivery)
	})

	t.Run("post_failed_no_time", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		r1.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
		r2.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-notime")
		seedPosting(t, r1, ref.ID, time.Time{})
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		shortCtx, cancel := context.WithDeadline(context.Background(), time.Now().Add(scheduledKVReserve/2))
		defer cancel()
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(shortCtx, rec, ref, ref.ID, s, "No time.", terminalTry{redeliverable: false, delivery: 1})
		})
		if redel1 || redel2 {
			t.Fatalf("non-redeliverable no_time returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledPostFailed)
	})

	t.Run("post_failed_terminal_post", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		postBarrier := newBarrier()
		for _, r := range []*rig{r1, r2} {
			r.g.setHomeReporters(&fakeHomeReporter{
				home: "C0HOME",
				fail: func(int) bool {
					postBarrier()
					return true
				},
			})
		}
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-postfail")
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Failed.", terminalTry{redeliverable: false, delivery: 1})
		})
		if redel1 || redel2 {
			t.Fatalf("terminal post_failed returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledPostFailed)
	})

	t.Run("post_unknown_stale", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-stale")
		seedPosting(t, r1, ref.ID, frozen.Add(-2*scheduledPostStale))
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "In flight.", terminalTry{redeliverable: true, delivery: 2})
		})
		if redel1 || redel2 {
			t.Fatalf("stale post_unknown returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledPostUnknown)
	})

	t.Run("post_unknown_err", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		postBarrier := newBarrier()
		for _, r := range []*rig{r1, r2} {
			r.g.setHomeReporters(&fakeHomeReporter{
				home: "C0HOME",
				err:  errPostOutcomeUnknown,
				fail: func(int) bool {
					postBarrier()
					return true
				},
			})
		}
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		rec, ref, s := eventThreadRun(eventTriggerCCCStockout, "ccc-stockout", "task-race-postunk")
		redel1, redel2 := execBoth(r1, r2, func(r *rig) bool {
			return r.g.deliverScheduledReport(context.Background(), rec, ref, ref.ID, s, "Unknown.", terminalTry{redeliverable: true, delivery: 1})
		})
		if redel1 || redel2 {
			t.Fatalf("post_unknown returned redeliver=true: (%v, %v)", redel1, redel2)
		}
		assertSumOne(t, r1, r2, scheduledPostUnknown)
	})

	t.Run("scheduled_record_failed_post_failed", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		taskID := "task-race-recfail-pf"
		seedPosting(t, r1, taskID, time.Time{})
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		key := scheduledReportKey("ccc-stockout", taskID)
		errDown := errors.New("kv down")
		execBoth(r1, r2, func(r *rig) bool {
			return r.g.scheduledRecordFailed(r.g.scheduledStore(context.Background()), key, terminalTry{redeliverable: false, delivery: 1}, errDown, nil, scheduledPosting, true)
		})
		assertSumOne(t, r1, r2, scheduledPostFailed)
	})

	t.Run("scheduled_record_failed_post_unknown", func(t *testing.T) {
		t.Parallel()
		r1, r2, _, _ := runPair(t, nil)
		taskID := "task-race-recfail-pu"
		seedPosting(t, r1, taskID, frozen.Add(-time.Second))
		hookBeforeCall(r1, r2, lib.ScheduledReportsBucket, 2)
		key := scheduledReportKey("ccc-stockout", taskID)
		errDown := errors.New("kv down")
		execBoth(r1, r2, func(r *rig) bool {
			return r.g.scheduledRecordFailed(r.g.scheduledStore(context.Background()), key, terminalTry{redeliverable: false, delivery: 1}, errDown, nil, scheduledPosting, true)
		})
		assertSumOne(t, r1, r2, scheduledPostUnknown)
	})
}

// Both labels of kubeagents_a2a_gateway_event_reports_total are closed
// allowlists: unknown triggers and unknown statuses collapse to "other",
// keeping cardinality fixed at 4 * 8 = 32 series with no cluster, class,
// sender or session values in /metrics.
func TestEventReportsCounterAllowlistsAndMetricsExposition(t *testing.T) {
	t.Parallel()
	m := NewMetrics()
	const wantSeries = 4 * 8
	if got := seriesCount(t, m, "kubeagents_a2a_gateway_event_reports_total"); got != wantSeries {
		t.Fatalf("initial event_reports_total series = %d, want %d", got, wantSeries)
	}
	m.eventReportSettled("event-watcher/ccc-stockout", scheduledPosted)
	m.eventReportSettled("custom/cluster-prod-gpu-a100", scheduledLocal)
	m.eventReportSettled("event-watcher/ccc-stockout", "unexpected_status")
	m.eventReportSettled("event-watcher/ccc-stockout", eventRecordedElsewhere)
	m.eventReportSettled("alert-webhook/secret-sender-id", scheduledPosting)
	if got := seriesCount(t, m, "kubeagents_a2a_gateway_event_reports_total"); got != wantSeries {
		t.Fatalf("series count grew to %d after unknown labels, want %d", got, wantSeries)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, scheduledPosted); got != 1 {
		t.Fatalf("ccc-stockout/posted = %v, want 1", got)
	}
	if got := metricsEventReportCount(t, m, metricsLabelOther, scheduledLocal); got != 1 {
		t.Fatalf("other/local = %v, want 1", got)
	}
	if got := metricsEventReportCount(t, m, eventTriggerCCCStockout, metricsLabelOther); got != 2 {
		t.Fatalf("ccc-stockout/other = %v, want 2", got)
	}
	if got := metricsEventReportCount(t, m, metricsLabelOther, metricsLabelOther); got != 1 {
		t.Fatalf("other/other = %v, want 1", got)
	}

	status, body := scrape(t, http.MethodGet, startMetricsServer(t, m)+MetricsPath)
	if status != http.StatusOK {
		t.Fatalf("GET %s = %d", MetricsPath, status)
	}
	for _, want := range []string{
		`kubeagents_a2a_gateway_event_reports_total{status="posted",trigger="event-watcher/ccc-stockout"} 1`,
		`kubeagents_a2a_gateway_event_reports_total{status="local",trigger="other"} 1`,
		`kubeagents_a2a_gateway_event_reports_total{status="other",trigger="event-watcher/ccc-stockout"} 2`,
		`kubeagents_a2a_gateway_event_reports_total{status="other",trigger="other"} 1`,
		`kubeagents_a2a_gateway_event_reports_total{status="stored_no_home",trigger="event-watcher/ccc-stockout"} 0`,
	} {
		if !strings.Contains(body, want) {
			t.Errorf("/metrics missing %q:\n%s", want, body)
		}
	}
	for _, forbidden := range []string{"cluster-prod-gpu-a100", "secret-sender-id", "unexpected_status", "scheduled_delivery"} {
		if strings.Contains(body, forbidden) {
			t.Errorf("/metrics leaked unlisted label value %q", forbidden)
		}
	}
}

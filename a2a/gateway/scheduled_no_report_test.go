package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
)

// storedReportSchedule is the trigger rig's compliance-audit built-in as the
// watch reads it with the operator's stored-report annotation.
func storedReportSchedule() scheduleView {
	v := complianceSchedule()
	v.StoredReportRequired = true
	return v
}

// offsetClock is a schedule clock a test moves forward while the gateway
// reads it.
type offsetClock struct{ by atomic.Int64 }

func (c *offsetClock) now() time.Time          { return time.Now().Add(time.Duration(c.by.Load())) }
func (c *offsetClock) advance(d time.Duration) { c.by.Add(int64(d)) }

// TestACompletedRunWithNoStoredReportIsFailed: a built-in run whose
// schedule stores its report, that completed, and whose report the store
// definitely does not hold (none at all, or an envelope that is not this
// run's) is recorded with the no-stored-report cause, logged, and answered
// failed with that reason, while its record still delivers the result text.
func TestACompletedRunWithNoStoredReportIsFailed(t *testing.T) {
	t.Parallel()
	now := time.Now().UTC()
	cases := map[string]func(id string) (*reportEnvelope, error){
		"none stored": func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing },
		"an earlier run's": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, reportStoreWriterSchedule+id+":task-0123456789abcdef", id, now.Add(-24*time.Hour), storedReportJSON), nil
		},
		"another audit's": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, reportStoreWriterSchedule+id+":"+goodRunTask, "cost-audit", now, storedReportJSON), nil
		},
		"the shell's": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, "shell", id, now, storedReportJSON), nil
		},
	}
	for name, answer := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			logs := &lockedBuffer{}
			tr := startTriggerRigWithLogger(t, nil, slog.New(slog.NewTextHandler(logs, nil)))
			// The run had a cluster to audit, so its cause is no listing's.
			listAClusterFor(t, tr)
			tr.g.schedules = settledSource(storedReportSchedule())
			tr.g.reportStore = &fakeReportStore{answer: answer}
			s := goodScheduleSubmit()
			taskID := runScheduled(t, tr, s, "I looked at a lot of files.", nil)
			rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
			if rep.Cause != scheduledCauseNoStoredReport || rep.State != lib.StateCompleted || rep.Text != "I looked at a lot of files." || rep.Source != "" {
				t.Fatalf("record = %+v, want the result text with cause %s", rep, scheduledCauseNoStoredReport)
			}
			var got lib.TriggerStatusReply
			waitFor(t, "the delivery in the status", func() bool {
				got = tr.status(t, s, taskID)
				return got.Delivery != ""
			})
			if !got.Terminal || got.State != lib.StateFailed || got.Reason != scheduledCauseNoStoredReport || got.Delivery != scheduledStoredNoHome {
				t.Fatalf("status = %+v, want terminal, failed, reason %s, delivery %s", got, scheduledCauseNoStoredReport, scheduledStoredNoHome)
			}
			line := logs.String()
			if !strings.Contains(line, "scheduled run ended without its report") || !strings.Contains(line, "cause="+scheduledCauseNoStoredReport) || !strings.Contains(line, " task="+taskID) {
				t.Fatalf("log = %s, want the no-report line naming the task and cause", line)
			}
		})
	}
}

// TestARunIsFailedForNoStoredReportOnlyWhenItIsKnown: nothing fails a run
// short of knowing both halves. A store that could not be read is not an
// absence; a schedule with no annotation, one the watch does not hold, a
// watch not synced or absent, a run that found its report, and a run that
// failed on its own all record no cause, and their status is the task's.
func TestARunIsFailedForNoStoredReportOnlyWhenItIsKnown(t *testing.T) {
	t.Parallel()
	missing := func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }
	unsynced := settledSource(storedReportSchedule())
	unsynced.isSynced = false
	cases := map[string]struct {
		schedules scheduleSource
		answer    func(string) (*reportEnvelope, error)
		text      string
	}{
		"the store unreadable": {
			schedules: settledSource(storedReportSchedule()),
			answer:    func(string) (*reportEnvelope, error) { return nil, errors.New("dial tcp: connection refused") },
			text:      "Two findings.",
		},
		"no annotation":     {schedules: settledSource(complianceSchedule()), answer: missing, text: "Two findings."},
		"no such schedule":  {schedules: settledSource(), answer: missing, text: "Two findings."},
		"a watch unsynced":  {schedules: unsynced, answer: missing, text: "Two findings."},
		"no schedule watch": {schedules: nil, answer: missing, text: "Two findings."},
		// The run's own envelope with no usable chat report: the run stored
		// what it exists to store, and the result text is posted as before.
		"the run's envelope, no report object": {
			schedules: settledSource(storedReportSchedule()),
			answer:    func(id string) (*reportEnvelope, error) { return storedEnvelope(t, id, time.Now().UTC(), `"x":1`), nil },
			text:      "Two findings.",
		},
		"the run's envelope, another report schema": {
			schedules: settledSource(storedReportSchedule()),
			answer: func(id string) (*reportEnvelope, error) {
				return storedEnvelope(t, id, time.Now().UTC(), `"report":{"schema":"kube-agents.report/v2","text":"v2"}`), nil
			},
			text: "Two findings.",
		},
		"the run's envelope, an empty report": {
			schedules: settledSource(storedReportSchedule()),
			answer: func(id string) (*reportEnvelope, error) {
				return storedEnvelope(t, id, time.Now().UTC(), `"report":{"schema":"kube-agents.report/v1","text":"  "}`), nil
			},
			text: "Two findings.",
		},
		"the report stored": {
			schedules: settledSource(storedReportSchedule()),
			answer: func(id string) (*reportEnvelope, error) {
				return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
			},
			text: "Compliance audit: 2 critical findings — https://github.com/acme/gitops/issues/7",
		},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			if c.schedules != nil {
				tr.g.schedules = c.schedules
			}
			tr.g.reportStore = &fakeReportStore{answer: c.answer}
			s := goodScheduleSubmit()
			taskID := runScheduled(t, tr, s, "Two findings.", nil)
			rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
			if rep.Cause != "" || rep.Text != c.text {
				t.Fatalf("record = %+v, want no cause and text %q", rep, c.text)
			}
			var got lib.TriggerStatusReply
			waitFor(t, "the delivery in the status", func() bool {
				got = tr.status(t, s, taskID)
				return got.Delivery != ""
			})
			if !got.Terminal || got.State != lib.StateCompleted || got.Reason != "" {
				t.Fatalf("status = %+v, want terminal and completed with no reason", got)
			}
		})
	}
}

// TestAFailedRunNeverReadsTheStoreOrTakesTheCause: a run that failed on its
// own keeps its own reason; the cause is for completed runs only.
func TestAFailedRunNeverReadsTheStoreOrTakesTheCause(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	store := &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
	tr.g.reportStore = store
	rec, ref, s := builtinAuditRun(lib.StateFailed, false)
	tr.g.deliverScheduledReport(context.Background(), rec, ref, goodRunTask, s, "", terminalTry{redeliverable: true, delivery: 1})
	rep := readScheduledReport(t, tr.rig, "compliance-audit", goodRunTask)
	if rep == nil || rep.Cause != "" {
		t.Fatalf("record = %+v, want one with no cause", rep)
	}
	if asked := store.calls(); len(asked) != 0 {
		t.Fatalf("a failed run asked the store for %q", asked)
	}
}

// TestALaterTryThatFindsTheReportDropsTheCause: a first try that went back
// untried with no report in the store records the cause; the next try reads
// the store again, finds this run's report, and the cause is gone.
func TestALaterTryThatFindsTheReportDropsTheCause(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME"})
	var stored atomic.Bool
	tr.g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		if !stored.Load() {
			return nil, errReportStoreMissing
		}
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	rec, ref, s := builtinAuditRun(lib.StateCompleted, false)
	short, cancel := context.WithTimeout(context.Background(), scheduledKVReserve-time.Second)
	defer cancel()
	if !tr.g.deliverScheduledReport(short, rec, ref, goodRunTask, s, "Done.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("a first try with no time left was not handed back")
	}
	if rep := readScheduledReport(t, tr.rig, "compliance-audit", goodRunTask); rep == nil || rep.Cause != scheduledCauseNoStoredReport {
		t.Fatalf("first try's record = %+v, want the cause", rep)
	}
	stored.Store(true)
	tr.g.deliverScheduledReport(context.Background(), rec, ref, goodRunTask, s, "Done.", terminalTry{redeliverable: true, delivery: 2})
	rep := readScheduledReport(t, tr.rig, "compliance-audit", goodRunTask)
	if rep == nil || rep.Cause != "" || rep.Source != scheduledSourceStore {
		t.Fatalf("second try's record = %+v, want the stored report and no cause", rep)
	}
}

// TestTheStatusHoldsTheTerminalUntilTheRecordAndNeverPastItsBound: a run
// whose schedule stores its report answers not yet terminal while it has no
// record, so the operator never settles it before the record can fail it;
// once the bound from the terminal has passed it answers terminal, completed,
// with no record at all, so a record that is never written still settles the
// run inside the operator's grace and never turns it lost. A run whose
// schedule stores no report is never held.
func TestTheStatusHoldsTheTerminalUntilTheRecordAndNeverPastItsBound(t *testing.T) {
	t.Parallel()
	// Inside the operator's five-minute lost grace with a minute to spare at
	// least, and past the relay's record retries.
	if triggerStatusHoldMax > 4*time.Minute {
		t.Fatalf("the hold %v is not well inside the operator's five-minute lost grace", triggerStatusHoldMax)
	}
	if triggerStatusHoldMax < time.Duration(scheduledRecordAttempts-1)*scheduledPostRetryDelay+scheduledStatusStale {
		t.Fatalf("the hold %v ends before the relay's record retries", triggerStatusHoldMax)
	}
	for name, annotated := range map[string]bool{"stores its report": true, "stores none": false} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			clock := &offsetClock{}
			tr.g.scheduleClock = clock.now
			view := complianceSchedule()
			view.StoredReportRequired = annotated
			tr.g.schedules = settledSource(view)
			tr.g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
			s := goodScheduleSubmit()
			taskID := runScheduled(t, tr, s, "Two findings.", nil)
			waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
			// The record not written yet: what the operator can see when it
			// asks before the relay has handled the terminal.
			kv, err := tr.client.KV(context.Background(), lib.ScheduledReportsBucket)
			if err != nil {
				t.Fatal(err)
			}
			if err := kv.Delete(context.Background(), scheduledReportKey("compliance-audit", taskID)); err != nil {
				t.Fatal(err)
			}
			got := tr.status(t, s, taskID)
			if annotated {
				if got.Terminal || got.State != lib.StateWorking {
					t.Fatalf("status inside the hold = %+v, want not yet terminal", got)
				}
			} else if !got.Terminal || got.State != lib.StateCompleted {
				t.Fatalf("status of a run storing no report = %+v, want terminal and completed", got)
			}
			clock.advance(triggerStatusHoldMax + time.Second)
			got = tr.status(t, s, taskID)
			if !got.Terminal || got.State != lib.StateCompleted || got.Reason != "" || got.Delivery != "" {
				t.Fatalf("status past the hold = %+v, want terminal, completed, no record", got)
			}
		})
	}
}

// TestTheStoredReportAnnotationIsABuiltinsOnly: the watch reads the
// annotation on a built-in, and never on a user schedule, nor at any other
// value.
func TestTheStoredReportAnnotationIsABuiltinsOnly(t *testing.T) {
	t.Parallel()
	yes := true
	owner := metav1.OwnerReference{APIVersion: "kubeagents.x-k8s.io/v1alpha1", Kind: agentScheduleOwnerKind, Name: "platform-agent", UID: "uid", Controller: &yes}
	cases := map[string]struct {
		origin string
		owned  bool
		value  string
		want   bool
	}{
		"a built-in, required":       {origin: lib.TriggerOriginBuiltin, owned: true, value: agentScheduleStoredReportRequired, want: true},
		"a built-in, another value":  {origin: lib.TriggerOriginBuiltin, owned: true, value: "yes"},
		"a built-in, none":           {origin: lib.TriggerOriginBuiltin, owned: true},
		"a user schedule, required":  {origin: lib.TriggerOriginUser, value: agentScheduleStoredReportRequired},
		"a builtin label, not owned": {origin: lib.TriggerOriginBuiltin, value: agentScheduleStoredReportRequired},
	}
	for name, c := range cases {
		u := &unstructured.Unstructured{Object: map[string]any{
			"apiVersion": "kubeagents.x-k8s.io/v1alpha1", "kind": "AgentSchedule",
			"spec": map[string]any{"profileRef": map[string]any{"name": "fleet-audit"}, "prompt": "Run."},
		}}
		u.SetName("compliance-audit-canary")
		u.SetLabels(map[string]string{agentScheduleOriginLabel: c.origin})
		if c.value != "" {
			u.SetAnnotations(map[string]string{agentScheduleStoredReportAnnotation: c.value})
		}
		if c.owned {
			u.SetOwnerReferences([]metav1.OwnerReference{owner})
		}
		v, ok := scheduleViewOf(u)
		if !ok {
			t.Fatalf("%s: not read", name)
		}
		if v.StoredReportRequired != c.want {
			t.Errorf("%s: StoredReportRequired = %t, want %t", name, v.StoredReportRequired, c.want)
		}
	}
}

// TestExpectsStoredReportNeedsABuiltinRunOfItsOwnSchedule: the run must be
// a built-in's (origin and stream recorded at submit) on its own schedule's
// conversation in the install's namespace.
func TestExpectsStoredReportNeedsABuiltinRunOfItsOwnSchedule(t *testing.T) {
	t.Parallel()
	g := &Gateway{cfg: &Config{Namespace: "kubeagents-system"}, schedules: settledSource(storedReportSchedule())}
	rec, ref, _ := builtinAuditRun(lib.StateCompleted, false)
	if !g.expectsStoredReport(rec, ref) {
		t.Fatal("the annotated built-in's run is not expected to store its report")
	}
	userRef := ref
	userRef.TriggerOrigin = lib.TriggerOriginUser
	noStream := ref
	noStream.TriggerStream = ""
	for name, c := range map[string]struct {
		rec *SessionRecord
		ref TaskRef
	}{
		"a user-origin run":         {rec, userRef},
		"no stream":                 {rec, noStream},
		"another namespace":         {&SessionRecord{Key: "trigger:schedule/other/compliance-audit"}, ref},
		"not a schedule's":          {&SessionRecord{Key: "slack:C0:1"}, ref},
		"a nested name":             {&SessionRecord{Key: "trigger:schedule/kubeagents-system/a/b"}, ref},
		"another schedule's record": {&SessionRecord{Key: "trigger:schedule/kubeagents-system/cost-audit"}, ref},
		"no record":                 {nil, ref},
	} {
		if g.expectsStoredReport(c.rec, c.ref) {
			t.Errorf("%s: expected to store its report", name)
		}
	}
	notBuiltin := storedReportSchedule()
	notBuiltin.Builtin = false
	g.schedules = settledSource(notBuiltin)
	if g.expectsStoredReport(rec, ref) {
		t.Error("a schedule the watch does not read as built-in is expected to store its report")
	}
}

// TestTheNoStoredReportCauseFitsTheOperatorsReasonPattern: the cause rides
// the status reply as the run's reason, which the operator holds to the
// AgentSchedule CRD's pattern; and the operator's annotation is the one the
// gateway reads.
func TestTheNoStoredReportCauseFitsTheOperatorsReasonPattern(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "api", "v1alpha1", "agentschedule_types.go"))
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile("(?m)\\+kubebuilder:validation:Pattern=`([^`]+)`\\s*\\n\\s*// \\+optional\\s*\\n\\s*Reason string").FindSubmatch(src)
	if m == nil {
		t.Fatal("AgentScheduleRun.Reason's kubebuilder pattern was not found in agentschedule_types.go")
	}
	for _, cause := range []string{scheduledCauseNoStoredReport, scheduledCauseNoClusterInScope, scheduledCauseScopeListingUnavailable} {
		if !regexp.MustCompile(string(m[1])).MatchString(cause) {
			t.Fatalf("%q does not match the operator's reason pattern %s", cause, m[1])
		}
	}
	op, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "platformagent_builtin_schedules.go"))
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"` + agentScheduleStoredReportAnnotation + `"`, `"` + agentScheduleStoredReportRequired + `"`} {
		if !strings.Contains(string(op), want) {
			t.Errorf("the operator's built-in renderer does not name %s", want)
		}
	}
}

// TestTheStatusHoldsAnUndecidedRecord: a record a try that went back for
// want of time left (posting, no attempt, no post started) has not decided
// the run: that try read the store, but the next try reads it again and may
// change the cause. So the status holds as for no record; once a later try
// decides, the status answers from it.
func TestTheStatusHoldsAnUndecidedRecord(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
	s := goodScheduleSubmit()
	taskID := runScheduled(t, tr, s, "Two findings.", nil)
	waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
	ctx := context.Background()
	kv, err := tr.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	key := scheduledReportKey("compliance-audit", taskID)
	put := func(mutate func(*ScheduledReport)) {
		t.Helper()
		r, rev, err := getScheduledReport(ctx, kv, key)
		if err != nil || r == nil {
			t.Fatalf("record: %+v, %v", r, err)
		}
		mutate(r)
		if _, err := putScheduledReport(ctx, kv, key, *r, rev); err != nil {
			t.Fatal(err)
		}
	}
	put(func(r *ScheduledReport) {
		r.Status, r.Attempts, r.PostStartedAt, r.Cause = scheduledPosting, 0, time.Time{}, ""
	})
	if got := tr.status(t, s, taskID); got.Terminal || got.State != lib.StateWorking {
		t.Fatalf("status of an undecided record = %+v, want not yet terminal", got)
	}
	put(func(r *ScheduledReport) { r.Status, r.Cause = scheduledStoredNoHome, scheduledCauseNoStoredReport })
	if got := tr.status(t, s, taskID); !got.Terminal || got.State != lib.StateFailed || got.Reason != scheduledCauseNoStoredReport {
		t.Fatalf("status of a decided record = %+v, want terminal, failed, %s", got, scheduledCauseNoStoredReport)
	}
}

// TestATerminalStatusCarriesWhenTheRunEnded: the reply names when the
// stream stored the terminal, so the run's completion time is its end, not
// when the operator asked (a held run is asked later).
func TestATerminalStatusCarriesWhenTheRunEnded(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	s := goodScheduleSubmit()
	before := time.Now().Add(-time.Second)
	taskID := runScheduled(t, tr, s, "Two findings.", nil)
	var got lib.TriggerStatusReply
	waitFor(t, "the terminal in the status", func() bool {
		got = tr.status(t, s, taskID)
		return got.Terminal
	})
	at, err := time.Parse(time.RFC3339Nano, got.EndedAt)
	if err != nil || at.Before(before) || at.After(time.Now().Add(time.Second)) {
		t.Fatalf("endedAt = %q (%v), want the terminal's time", got.EndedAt, err)
	}
}

// TestACanaryEnvelopeNoWatchCanCheckIsNoMiss: a shadow envelope the gateway
// can't check for want of a synced schedule watch is not this run's report,
// and not a known absence either.
func TestACanaryEnvelopeNoWatchCanCheckIsNoMiss(t *testing.T) {
	t.Parallel()
	unsynced := canaryWatch(canaryScheduleView())
	unsynced.isSynced = false
	env := shadowEnvelope(t, reportStoreWriterSchedule+canaryStream+":"+goodRunTask, "compliance-audit", true, canaryStream, "Canary: clean.")
	for name, src := range map[string]scheduleSource{"no watch": nil, "unsynced": unsynced} {
		g := &Gateway{reportStore: &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return env, nil }}, schedules: src,
			scheduleClock: time.Now, log: slog.New(slog.DiscardHandler)}
		ref := TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: canaryStream, ID: goodRunTask}
		if got, miss := g.storedReportFor(context.Background(), ref, nil); got != nil || miss != "" {
			t.Errorf("%s: report %+v, miss %q; want neither", name, got, miss)
		}
	}
}

// storeOnlyCanaryEnvelope is testdata/store-only-canary-envelope.json, the
// envelope audit_report.py's `finish --store-only` writes for the compliance
// canary: shadow, its stream the canary's, and no chat `report` object, which
// a shadow run never carries (test_audit_report.py,
// test_a_shadow_runs_envelope_carries_no_chat_report_to_post). It was written
// by running that finish through the script's own test harness with
// PROFILE_TRIGGER_STREAM=compliance-audit-canary; the broker's writer stamp,
// which the store keeps beside the body, is set here for taskID.
func storeOnlyCanaryEnvelope(t *testing.T, taskID string) *reportEnvelope {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "store-only-canary-envelope.json"))
	if err != nil {
		t.Fatal(err)
	}
	env := reportEnvelopeOf(t, string(raw))
	if env.Report != nil || !env.Shadow || env.ShadowStream != canaryStream || env.AuditID != "compliance-audit" {
		t.Fatalf("the fixture is not a store-only canary envelope: report=%v shadow=%t stream=%q audit=%q", env.Report, env.Shadow, env.ShadowStream, env.AuditID)
	}
	env.Writer = reportStoreWriterSchedule + canaryStream + ":" + taskID
	return env
}

// TestAStoreOnlyCanaryRunThatStoredItsEnvelopeIsNotFailed: the 12-11 main-c
// regression. A compliance canary run that finished --store-only stored its
// envelope, which carries no chat report by design. That is this run's
// stored report, so no cause is recorded, the status is completed, and the
// result text is what the record keeps. A canary envelope another run wrote
// is still a miss.
func TestAStoreOnlyCanaryRunThatStoredItsEnvelopeIsNotFailed(t *testing.T) {
	t.Parallel()
	canary := canaryScheduleView()
	canary.StoredReportRequired = true
	ref := TaskRef{ID: goodRunTask, TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: canaryStream}

	g := &Gateway{schedules: settledSource(canary), scheduleClock: time.Now, log: slog.New(slog.DiscardHandler),
		reportStore: &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return storeOnlyCanaryEnvelope(t, goodRunTask), nil }}}
	if got, miss := g.storedReportFor(context.Background(), ref, nil); got != nil || miss != "" {
		t.Fatalf("this run's store-only envelope: report %+v, miss %q; want no report to post and no miss", got, miss)
	}

	g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) {
		return storeOnlyCanaryEnvelope(t, "task-0123456789abcdef"), nil
	}}
	if _, miss := g.storedReportFor(context.Background(), ref, nil); miss != "another run's envelope" {
		t.Fatalf("an earlier canary run's envelope: miss %q, want another run's envelope", miss)
	}

	// End to end on the trigger rig: the record has no cause and the status
	// answers completed.
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		env := storeOnlyCanaryEnvelope(t, goodRunTask)
		// The rig's built-in is compliance-audit itself, not a canary, so
		// the envelope is re-pointed at that stream: a live-shaped envelope
		// with the fixture's body and still no report object. The canary
		// check itself is covered by the unit half above.
		env.Shadow, env.ShadowStream, env.AuditID = false, "", id
		env.Writer = reportStoreWriterSchedule + id + ":" + goodRunTask
		return env, nil
	}}
	s := goodScheduleSubmit()
	taskID := runScheduled(t, tr, s, "Audit stored.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
	if rep.Cause != "" || rep.Text != "Audit stored." {
		t.Fatalf("record = %+v, want no cause and the result text", rep)
	}
	var got lib.TriggerStatusReply
	waitFor(t, "the delivery in the status", func() bool {
		got = tr.status(t, s, taskID)
		return got.Delivery != ""
	})
	if !got.Terminal || got.State != lib.StateCompleted || got.Reason != "" {
		t.Fatalf("status = %+v, want terminal and completed", got)
	}
}

// TestAStoppedRunThatCompletesIsNotHeldNorFailed (#9145): a run of a built-in
// that stores its report, which the operator stopped and whose executor
// completed anyway, writes no record (its stop is its record). Its status
// answers terminal at once, not after the hold, and reads completed: a
// user's stop never turns into Failed/no-stored-report. A run that wasn't
// stopped, with no record, is still held.
func TestAStoppedRunThatCompletesIsNotHeldNorFailed(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
	s := goodScheduleSubmit()
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	if got := tr.stop(t, s, reply.TaskID); got.Result != lib.TriggerStopStopped {
		t.Fatalf("stop = %+v, want stopped", got)
	}
	completeTask(t, tr.execFor(t, &origin, s.Profile), "Done anyway.")
	waitForRunEnded(t, tr)

	got := tr.status(t, s, reply.TaskID)
	if !got.Terminal || got.State != lib.StateCompleted || got.Reason != "" {
		t.Fatalf("status of a stopped run that completed = %+v, want terminal and completed at once", got)
	}
	if rep := readScheduledReport(t, tr.rig, "compliance-audit", reply.TaskID); rep != nil {
		t.Fatalf("a stopped run wrote a record: %+v", rep)
	}
}

// TestAnUnstoppedRunWithNoRecordIsStillHeld pins the other side of #9145's
// skip: only a stopped run answers at once.
func TestAnUnstoppedRunWithNoRecordIsStillHeld(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
	s := goodScheduleSubmit()
	taskID := runScheduled(t, tr, s, "Two findings.", nil)
	waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
	kv, err := tr.client.KV(context.Background(), lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	if err := kv.Delete(context.Background(), scheduledReportKey("compliance-audit", taskID)); err != nil {
		t.Fatal(err)
	}
	if got := tr.status(t, s, taskID); got.Terminal || got.State != lib.StateWorking {
		t.Fatalf("status of an unstopped run with no record = %+v, want held", got)
	}
}

// TestTheRunCausesAreTheSharedList: the causes a no-report run is failed
// with are the ones in a2a/lib/testdata/schedule-run-causes.json, which the
// operator's TestTheRunCausesAreTheGatewaysCauses holds its event constants
// to, since the modules can't import each other (#9934).
func TestTheRunCausesAreTheSharedList(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "lib", "testdata", "schedule-run-causes.json"))
	if err != nil {
		t.Fatal(err)
	}
	var want []string
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	if got := []string{scheduledCauseNoStoredReport, scheduledCauseNoClusterInScope, scheduledCauseScopeListingUnavailable}; strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("the gateway's no-report causes = %v, want the shared list %v", got, want)
	}
}

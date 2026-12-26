package controller

import (
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"

	"k8s.io/client-go/tools/record"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// runCausesFixturePath is the gateway's list of the causes it fails a
// no-report run with, which a2a/gateway's TestTheRunCausesAreTheSharedList
// holds its own constants to: the modules can't import each other.
const runCausesFixturePath = "../../../a2a/lib/testdata/schedule-run-causes.json"

// TestTheRunCausesAreTheGatewaysCauses: the causes the Warnings key on are
// the gateway's, in its order.
func TestTheRunCausesAreTheGatewaysCauses(t *testing.T) {
	raw, err := os.ReadFile(runCausesFixturePath)
	if err != nil {
		t.Fatal(err)
	}
	var want []string
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	if got := []string{agentScheduleCauseNoStoredReport, agentScheduleCauseNoClusterInScope, agentScheduleCauseScopeListingUnavailable}; strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("the operator's no-report causes = %v, want the gateway's %v", got, want)
	}
	for _, cause := range want {
		if !runReasonShape.MatchString(cause) {
			t.Errorf("cause %q does not have the run reason shape %s", cause, runReasonShape)
		}
	}
}

// A built-in run the gateway fails for storing no report gets a Warning
// naming the run, one reason per cause so they filter apart (#9934). A
// run failed for anything else, or one that succeeded, gets none.
func TestABuiltInRunFailedForNoReportIsWarnedAbout(t *testing.T) {
	for name, tc := range map[string]struct {
		outcome, reason, wantEvent string
	}{
		"no stored report":          {agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoStoredReport, agentScheduleEventRunStoredNoReport},
		"no cluster in scope":       {agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoClusterInScope, agentScheduleEventRunHadNoClusterInScope},
		"scope listing unavailable": {agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseScopeListingUnavailable, agentScheduleEventRunScopeListingUnavailable},
		"failed for another one":    {agentv1alpha1.AgentScheduleOutcomeFailed, "idle-cut", ""},
		"succeeded":                 {agentv1alpha1.AgentScheduleOutcomeSucceeded, "", ""},
		"succeeded with the cause":  {agentv1alpha1.AgentScheduleOutcomeSucceeded, agentScheduleCauseNoStoredReport, ""},
	} {
		t.Run(name, func(t *testing.T) {
			f := newScheduleFixture(t, nil)
			rec := record.NewFakeRecorder(8)
			f.r.Recorder = rec
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			task := f.get(t).Status.ActiveTaskID
			if task == "" {
				t.Fatal("no run in flight to settle")
			}
			f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: tc.outcome, Reason: tc.reason, CompletedAt: hourAt(1, 10)}
			f.at(t, hourAt(1, 11))
			if s := f.get(t); s.Status.ActiveTaskID != "" || s.Status.LastOutcome != tc.outcome {
				t.Fatalf("status = %+v; want the run settled %s", s.Status, tc.outcome)
			}
			var events []string
			for len(rec.Events) > 0 {
				events = append(events, <-rec.Events)
			}
			var got []string
			for _, e := range events {
				if strings.Contains(e, agentScheduleEventRunStoredNoReport) || strings.Contains(e, agentScheduleEventRunHadNoClusterInScope) || strings.Contains(e, agentScheduleEventRunScopeListingUnavailable) {
					got = append(got, e)
				}
			}
			if tc.wantEvent == "" {
				if len(got) != 0 {
					t.Fatalf("events = %q, want no no-report Warning", got)
				}
				return
			}
			if len(got) != 1 || !strings.HasPrefix(got[0], "Warning "+tc.wantEvent+" ") || !strings.Contains(got[0], task) {
				t.Fatalf("events = %q, want one %s Warning naming %s", got, tc.wantEvent, task)
			}
		})
	}
}

// A user schedule's run is never warned about this way: the gateway fails
// only built-in runs for a missing report, and a user schedule that carried
// the reason anyway is not the operator's to explain.
func TestAUserSchedulesRunGetsNoNoReportWarning(t *testing.T) {
	sched := &agentv1alpha1.AgentSchedule{}
	sched.Labels = map[string]string{}
	userScheduleMut(true)(sched)
	sched.Status.ActiveTaskID = "task-1"
	rec := record.NewFakeRecorder(2)
	r := &AgentScheduleReconciler{Recorder: rec}
	pass := &schedulePass{origin: agentv1alpha1.AgentScheduleOriginUser}
	r.warnNoReport(pass, sched, agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoStoredReport)
	if len(pass.events) != 0 || len(rec.Events) != 0 {
		t.Fatalf("a user schedule's run queued %d Warnings", len(pass.events))
	}
}

// The Warning waits for the settled status to be stored, as the run counter
// does: a status write that fails leaves the run to be settled again on the
// next pass, and that pass's Warning is the only one sent.
func TestTheNoReportWarningIsSentOnlyOnceTheStatusIsStored(t *testing.T) {
	f := newScheduleFixture(t, nil)
	rec := record.NewFakeRecorder(8)
	f.r.Recorder = rec
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	sched := f.get(t)
	pass := &schedulePass{origin: agentv1alpha1.AgentScheduleOriginBuiltin}
	f.r.settle(pass, sched, agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoStoredReport, hourAt(1, 10))
	if len(rec.Events) != 0 || len(pass.events) != 1 {
		t.Fatalf("settle sent %d Warnings and queued %d; want none sent and one queued", len(rec.Events), len(pass.events))
	}
	stale := sched.DeepCopy()
	stale.ResourceVersion = "1"
	if err := f.r.writeStatus(context.Background(), stale, pass); err == nil {
		t.Fatal("a write on a stale object went through")
	}
	if len(rec.Events) != 0 {
		t.Fatalf("a failed status write sent %q", <-rec.Events)
	}
	if err := f.r.writeStatus(context.Background(), sched, pass); err != nil {
		t.Fatal(err)
	}
	if len(rec.Events) != 1 || len(pass.events) != 0 {
		t.Fatalf("after the stored write: %d Warnings sent, %d still queued; want one sent", len(rec.Events), len(pass.events))
	}
}

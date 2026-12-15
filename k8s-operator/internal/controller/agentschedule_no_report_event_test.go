package controller

import (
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
	if got := []string{agentScheduleCauseNoStoredReport, agentScheduleCauseNoClusterInScope}; strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("the operator's no-report causes = %v, want the gateway's %v", got, want)
	}
	for _, cause := range want {
		if !runReasonShape.MatchString(cause) {
			t.Errorf("cause %q does not have the run reason shape %s", cause, runReasonShape)
		}
	}
}

// A built-in run the gateway fails for storing no report gets a Warning
// naming the run, one reason per cause so the two filter apart (#9934). A
// run failed for anything else, or one that succeeded, gets none.
func TestABuiltInRunFailedForNoReportIsWarnedAbout(t *testing.T) {
	for name, tc := range map[string]struct {
		outcome, reason, wantEvent string
	}{
		"no stored report":       {agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoStoredReport, agentScheduleEventRunStoredNoReport},
		"no cluster in scope":    {agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoClusterInScope, agentScheduleEventRunHadNoClusterInScope},
		"failed for another one": {agentv1alpha1.AgentScheduleOutcomeFailed, "idle-cut", ""},
		"succeeded":              {agentv1alpha1.AgentScheduleOutcomeSucceeded, "", ""},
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
				if strings.Contains(e, agentScheduleEventRunStoredNoReport) || strings.Contains(e, agentScheduleEventRunHadNoClusterInScope) {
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
	r.warnNoReport(&schedulePass{origin: agentv1alpha1.AgentScheduleOriginUser}, sched, agentv1alpha1.AgentScheduleOutcomeFailed, agentScheduleCauseNoStoredReport)
	if len(rec.Events) != 0 {
		t.Fatalf("a user schedule's run got %q", <-rec.Events)
	}
}

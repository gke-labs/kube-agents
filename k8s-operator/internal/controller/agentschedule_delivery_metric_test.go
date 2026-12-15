package controller

import (
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// kubeagents_schedule_deliveries_total counts each run's delivery once, when
// the gateway's answer is final: posting counts nothing, and passes after
// the answer don't count it again. A post_failed carries its reason token.
func TestAgentScheduleCountsEachFinalDeliveryOnce(t *testing.T) {
	const schedule = "compliance-audit"
	failedCount := func() float64 {
		return testutil.ToFloat64(agentScheduleDeliveriesTotal.WithLabelValues(schedule, agentv1alpha1.AgentScheduleReportPostFailed, "platform_unavailable"))
	}
	postingCount := func() float64 {
		return testutil.ToFloat64(agentScheduleDeliveriesTotal.WithLabelValues(schedule, agentv1alpha1.AgentScheduleReportPosting, ""))
	}
	before, beforePosting := failedCount(), postingCount()

	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	ended := func(delivery string) ScheduleTaskState {
		return ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded,
			CompletedAt: hourAt(1, 20), Delivery: delivery, DeliveryReason: "platform_unavailable"}
	}
	f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPosting)
	f.at(t, hourAt(1, 21))
	if got := failedCount() - before; got != 0 {
		t.Fatalf("a delivery still posting was counted as failed: %v", got)
	}
	f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPostFailed)
	f.at(t, hourAt(1, 23))
	f.at(t, hourAt(1, 24))
	f.at(t, hourAt(1, 25))
	if got := failedCount() - before; got != 1 {
		t.Fatalf("post_failed counted %v times, want once", got)
	}
	if got := postingCount() - beforePosting; got != 0 {
		t.Fatalf("posting was counted: %v", got)
	}
}

// A run whose answer is final on the pass that settles it is counted there.
func TestAgentScheduleCountsADeliveryFinalOnItsTerminal(t *testing.T) {
	const schedule = "compliance-audit"
	count := func() float64 {
		return testutil.ToFloat64(agentScheduleDeliveriesTotal.WithLabelValues(schedule, agentv1alpha1.AgentScheduleReportPosted, ""))
	}
	before := count()
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded,
		CompletedAt: hourAt(1, 20), Delivery: agentv1alpha1.AgentScheduleReportPosted}
	f.at(t, hourAt(1, 21))
	f.at(t, hourAt(1, 22))
	if got := count() - before; got != 1 {
		t.Fatalf("posted counted %v times, want once", got)
	}
}

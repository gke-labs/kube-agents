package controller

import (
	"fmt"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// statusWithRuns is a status whose recent runs, newest first, ended with
// deliveries, and a newest run "pending" whose delivery isn't final yet.
func statusWithRuns(deliveries ...string) *agentv1alpha1.AgentScheduleStatus {
	st := &agentv1alpha1.AgentScheduleStatus{RecentRuns: []agentv1alpha1.AgentScheduleRun{{TaskID: "pending"}}}
	for i, d := range deliveries {
		st.RecentRuns = append(st.RecentRuns, agentv1alpha1.AgentScheduleRun{TaskID: fmt.Sprintf("run-%d", i), Delivery: d})
	}
	return st
}

// DeliveryFailing turns on at the second failed post in a row, counting over
// runs that are no evidence, and off at the next post.
func TestRecordDeliveryKeepsDeliveryFailing(t *testing.T) {
	const (
		posted  = agentv1alpha1.AgentScheduleReportPosted
		failed  = agentv1alpha1.AgentScheduleReportPostFailed
		unknown = agentv1alpha1.AgentScheduleReportPostUnknown
		silent  = agentv1alpha1.AgentScheduleReportSilent
	)
	for _, tc := range []struct {
		name    string
		before  []string
		was     bool
		now     string
		want    bool
		wantWhy string
	}{
		{name: "second failure in a row", before: []string{failed, posted}, now: failed, want: true, wantWhy: "platform_unavailable"},
		{name: "silent and unknown between failures", before: []string{silent, unknown, failed}, now: failed, want: true, wantWhy: "platform_unavailable"},
		{name: "first failure", before: []string{posted, failed}, now: failed, want: false},
		{name: "a post clears it", before: []string{failed, failed}, was: true, now: posted, want: false},
		{name: "a new failure refreshes its reason", before: []string{failed, failed}, was: true, now: failed, want: true, wantWhy: "platform_unavailable"},
		{name: "a silent run keeps it", before: []string{failed, failed}, was: true, now: silent, want: true},
		{name: "an unknown post keeps it", before: []string{failed}, was: true, now: unknown, want: true},
		{name: "kept after the failures age out", before: []string{silent, silent, silent, silent, silent, silent, silent, silent, silent}, was: true, now: silent, want: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			st := statusWithRuns(tc.before...)
			st.DeliveryFailing = tc.was
			if tc.was {
				st.DeliveryFailingReason = "channel_refused"
			}
			if run := recordDelivery(st, "pending", tc.now, "platform_unavailable"); run == nil {
				t.Fatal("the delivery wasn't recorded")
			}
			if st.DeliveryFailing != tc.want {
				t.Fatalf("DeliveryFailing = %v, want %v", st.DeliveryFailing, tc.want)
			}
			if tc.wantWhy != "" && st.DeliveryFailingReason != tc.wantWhy {
				t.Fatalf("DeliveryFailingReason = %q, want %q", st.DeliveryFailingReason, tc.wantWhy)
			}
			if !st.DeliveryFailing && st.DeliveryFailingReason != "" {
				t.Fatalf("a reason kept with DeliveryFailing off: %q", st.DeliveryFailingReason)
			}
		})
	}
}

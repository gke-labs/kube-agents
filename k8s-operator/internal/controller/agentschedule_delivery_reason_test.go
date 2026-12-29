package controller

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// deliveryReasonsFixturePath is the gateway's list of delivery reason tokens,
// which a2a/lib's TestTheScheduleReportReasonsAreTheSharedList holds its own
// constants to: the modules can't import each other.
const deliveryReasonsFixturePath = "../../../a2a/lib/testdata/schedule-report-reasons.json"

// TestTheDeliveryReasonsAreTheGatewaysTokens: the AgentScheduleReportReason*
// constants are the gateway's tokens, each has the shape the reconciler
// stores, and that shape is the generated CRD's pattern for the field.
func TestTheDeliveryReasonsAreTheGatewaysTokens(t *testing.T) {
	raw, err := os.ReadFile(deliveryReasonsFixturePath)
	if err != nil {
		t.Fatal(err)
	}
	var want []string
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	src, err := os.ReadFile(filepath.Join("..", "..", "api", "v1alpha1", "agentschedule_types.go"))
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, m := range regexp.MustCompile(`(?m)^\s*AgentScheduleReportReason\w+\s*=\s*"([^"]*)"`).FindAllSubmatch(src, -1) {
		got = append(got, string(m[1]))
	}
	if !slices.Equal(got, want) {
		t.Fatalf("the operator's delivery reasons = %v, want the gateway's %v", got, want)
	}
	if !slices.Contains(got, agentv1alpha1.AgentScheduleReportReasonOther) {
		t.Fatalf("the constants read from the source (%v) are not the package's", got)
	}
	for _, token := range got {
		if !deliveryReasonShape.MatchString(token) {
			t.Errorf("delivery reason %q does not have the shape %s", token, deliveryReasonShape)
		}
	}
	crd, err := os.ReadFile(filepath.Join("..", "..", "config", "crd", "bases", "kubeagents.x-k8s.io_agentschedules.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	// One for a run's deliveryReason, one for the schedule's
	// deliveryFailingReason, which copies it.
	if line := "pattern: " + deliveryReasonShape.String(); strings.Count(string(crd), line) != 2 {
		t.Fatalf("the CRD has %d %q lines, want two, for deliveryReason and deliveryFailingReason", strings.Count(string(crd), line), line)
	}
}

// TestTheTrackerReadsADeliveryReason: the reason beside the delivery word is
// read from the gateway's answer; an answer from a gateway without the field
// reads as none, and a field this operator does not know does not fail the
// decode.
func TestTheTrackerReadsADeliveryReason(t *testing.T) {
	sched := submitterSchedule()
	for _, tc := range []struct {
		name   string
		answer map[string]any
		want   string
	}{
		{"with the reason", map[string]any{"found": true, "state": "completed", "terminal": true, "delivery": "post_failed", "deliveryReason": "channel_refused"}, "channel_refused"},
		{"an older gateway", map[string]any{"found": true, "state": "completed", "terminal": true, "delivery": "post_failed"}, ""},
		{"a newer gateway's extra field", map[string]any{"found": true, "state": "completed", "terminal": true, "delivery": "post_failed", "deliveryReason": "rate_limited", "deliveryDetailNotYetInvented": 3}, "rate_limited"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sub, _ := submitterRig(t, func(string, []byte) any { return tc.answer })
			got, err := sub.State(context.Background(), sched, "task-1")
			if err != nil {
				t.Fatal(err)
			}
			if got.Delivery != agentv1alpha1.AgentScheduleReportPostFailed || got.DeliveryReason != tc.want {
				t.Errorf("state = %+v, want post_failed with delivery reason %q", got, tc.want)
			}
		})
	}
}

// TestAgentScheduleRecordsWhyAReportWasNotPosted: status.recentRuns[] carries
// the gateway's token beside post_failed and post_unknown; a token of the
// shape that this operator does not list is stored as it is; text that is
// not a token is dropped and the delivery is still recorded; and a delivered
// report carries no reason whatever the gateway sent.
func TestAgentScheduleRecordsWhyAReportWasNotPosted(t *testing.T) {
	for _, tc := range []struct {
		name, delivery, reason, want string
	}{
		{"post_failed with a known token", agentv1alpha1.AgentScheduleReportPostFailed, agentv1alpha1.AgentScheduleReportReasonChannelRefused, agentv1alpha1.AgentScheduleReportReasonChannelRefused},
		{"post_unknown with a known token", agentv1alpha1.AgentScheduleReportPostUnknown, agentv1alpha1.AgentScheduleReportReasonNoAnswer, agentv1alpha1.AgentScheduleReportReasonNoAnswer},
		{"post_failed from an older gateway", agentv1alpha1.AgentScheduleReportPostFailed, "", ""},
		{"a newer gateway's token", agentv1alpha1.AgentScheduleReportPostFailed, "quota_exhausted", "quota_exhausted"},
		{"the platform's text", agentv1alpha1.AgentScheduleReportPostFailed, "Slack said: not_in_channel (C0HOME)", ""},
		{"a token of another alphabet", agentv1alpha1.AgentScheduleReportPostFailed, "Channel-Refused", ""},
		{"a token too long", agentv1alpha1.AgentScheduleReportPostFailed, strings.Repeat("a", 65), ""},
		{"posted", agentv1alpha1.AgentScheduleReportPosted, agentv1alpha1.AgentScheduleReportReasonOther, ""},
		{"stored with no home", agentv1alpha1.AgentScheduleReportStoredNoHome, agentv1alpha1.AgentScheduleReportReasonOther, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, nil)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded,
				CompletedAt: hourAt(1, 20), Delivery: tc.delivery, DeliveryReason: tc.reason}
			f.at(t, hourAt(1, 21))
			run := f.get(t).Status.RecentRuns[0]
			if run.Delivery != tc.delivery || run.DeliveryReason != tc.want {
				t.Fatalf("run = %+v, want delivery %q with reason %q", run, tc.delivery, tc.want)
			}
			if run.Reason != "" {
				t.Errorf("the delivery reason reached the run's task reason: %+v", run)
			}
		})
	}
	t.Run("posting, then post_failed", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		state := ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded,
			CompletedAt: hourAt(1, 20), Delivery: agentv1alpha1.AgentScheduleReportPosting, DeliveryReason: agentv1alpha1.AgentScheduleReportReasonRateLimited}
		f.tracker.state = state
		f.at(t, hourAt(1, 21))
		if run := f.get(t).Status.RecentRuns[0]; run.Delivery != "" || run.DeliveryReason != "" {
			t.Fatalf("posting: run = %+v, want neither yet", run)
		}
		state.Delivery, state.DeliveryReason = agentv1alpha1.AgentScheduleReportPostFailed, agentv1alpha1.AgentScheduleReportReasonPlatformUnavailable
		f.tracker.state = state
		f.at(t, hourAt(1, 23))
		if run := f.get(t).Status.RecentRuns[0]; run.DeliveryReason != agentv1alpha1.AgentScheduleReportReasonPlatformUnavailable {
			t.Fatalf("post_failed: run = %+v, want the final reason", run)
		}
	})
}

package controller

import (
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// shippedScheduleSettingsSince is the release whose operator first carries
// spec.settings (#11049); the test below is written against it.
const shippedScheduleSettingsSince = "0.66.0"

// The shipped settings release, unchanged: a live replacing row that carries
// settings is refused going live in that release and accepted from the next.
func TestTheShippedScheduleSettingsSinceHoldsALiveRowToTheReleaseAfter(t *testing.T) {
	if hermesCronScheduleSettingsSince != shippedScheduleSettingsSince {
		t.Fatalf("hermesCronScheduleSettingsSince is %q; the release whose operator first carries spec.settings is %s", hermesCronScheduleSettingsSince, shippedScheduleSettingsSince)
	}
	const row = "compliance-audit"
	live := builtinSchedule{Name: row, ReplacesHermes: true, Spec: agentv1alpha1.AgentScheduleSpec{
		Settings: &agentv1alpha1.AgentScheduleSettings{StallWatch: &agentv1alpha1.StallWatchSpec{}},
	}}
	withMarkRelease(t, "0.68.0", hermesCronMarkerSince, row, shippedScheduleSettingsSince)
	if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{live}), "; "); !strings.Contains(got, "isn't strictly before the one it went live in") {
		t.Errorf("a row with settings live in %s, the settings release itself, isn't refused: %q", shippedScheduleSettingsSince, got)
	}
	withMarkRelease(t, "0.68.0", hermesCronMarkerSince, row, "0.67.0")
	if got := hermesCronLiveRowProblems([]builtinSchedule{live}); len(got) != 0 {
		t.Errorf("a row with settings live in 0.67.0 is refused: %v", got)
	}
}

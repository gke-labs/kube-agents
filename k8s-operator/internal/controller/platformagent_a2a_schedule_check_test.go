package controller

import (
	"os"
	"slices"
	"testing"

	rbacv1 "k8s.io/api/rbac/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The gateway reads AgentSchedules, and is told to check schedule
// submissions against them, exactly while the operator runs schedules: the
// Role rule ships with the check that calls it, read only, in its own
// namespace (a Role), on no other resource.
func TestTheGatewayReadsAgentSchedulesExactlyWithTheReconciler(t *testing.T) {
	scheduleRules := func(rules []rbacv1.PolicyRule) []rbacv1.PolicyRule {
		var out []rbacv1.PolicyRule
		for _, r := range rules {
			if slices.Contains(r.Resources, "agentschedules") || slices.Contains(r.Resources, "*") {
				out = append(out, r)
			}
		}
		return out
	}
	// Unset is the default, on (#8262): the render that turns schedules on
	// arms the check with them, whichever way they were turned on.
	for value, on := range map[string]bool{"true": true, "false": false, "<unset>": true} {
		t.Setenv(AgentSchedulesEnvVar, value)
		if value == "<unset>" {
			if err := os.Unsetenv(AgentSchedulesEnvVar); err != nil {
				t.Fatal(err)
			}
		}
		agent := a2aTestAgent()
		got := scheduleRules(buildA2AGatewayRole(agent).Rules)
		want := []rbacv1.PolicyRule{{APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"agentschedules"}, Verbs: []string{"get", "list", "watch"}}}
		if !on {
			want = nil
		}
		if !slices.EqualFunc(got, want, func(a, b rbacv1.PolicyRule) bool {
			return slices.Equal(a.APIGroups, b.APIGroups) && slices.Equal(a.Resources, b.Resources) && slices.Equal(a.Verbs, b.Verbs) && len(a.ResourceNames) == 0
		}) {
			t.Errorf("%s=%s: the gateway Role's AgentSchedule rules = %+v; want %+v", AgentSchedulesEnvVar, value, got, want)
		}
		c := buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0]
		if v, ok := envMapOf(c.Env)[a2aScheduleCheckEnvVar]; ok != on || (on && v.Value != "true") {
			t.Errorf("%s=%s: %s = %q (set %v); want set to true exactly when on", AgentSchedulesEnvVar, value, a2aScheduleCheckEnvVar, v.Value, ok)
		}
	}
}

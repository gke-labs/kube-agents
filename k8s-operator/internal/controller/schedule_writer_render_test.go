package controller

import (
	"slices"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// gatewayScheduleWriteVerbs are the AgentSchedule verbs the gateway's Role
// grants beyond its reads.
func gatewayScheduleWriteVerbs(agent *agentv1alpha1.PlatformAgent) []string {
	var verbs []string
	for _, r := range buildA2AGatewayRole(agent).Rules {
		if slices.Contains(r.Resources, "agentschedules") {
			for _, v := range r.Verbs {
				if v != "get" && v != "list" && v != "watch" {
					verbs = append(verbs, v)
				}
			}
		}
	}
	slices.Sort(verbs)
	return verbs
}

// The schedule tool's writer: the gateway's Role gains update and delete on
// AgentSchedules, never create, patch or the status, and only while it mints
// run claims; the broker gets the tool's switch under the same verdict; and
// the gateway gets the task-signing public key under it too.
func TestTheScheduleWriterRendersOnlyWithRunClaims(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	t.Setenv(AgentSchedulesEnvVar, "true")
	for name, c := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		on    bool
	}{
		"off":   {runClaimsTestAgent(nil), false},
		"false": {runClaimsTestAgent(ptr.To(false)), false},
		"on":    {runClaimsTestAgent(ptr.To(true)), true},
	} {
		t.Run(name, func(t *testing.T) {
			verbs := gatewayScheduleWriteVerbs(c.agent)
			want := []string(nil)
			if c.on {
				want = []string{"delete", "update"}
			}
			if !slices.Equal(verbs, want) {
				t.Errorf("gateway AgentSchedule write verbs %v, want %v", verbs, want)
			}
			v, n := envValueCount(credentialProxySessionRevocationsEnv(c.agent), a2aMintRunClaimsEnvVar)
			if c.on != (n == 1 && v == "true") || n > 1 {
				t.Errorf("broker %s %q x%d, want on=%v", a2aMintRunClaimsEnvVar, v, n, c.on)
			}
			dep := buildA2AGatewayDeployment(c.agent)
			withA2AGatewayTaskSigningKeys(c.agent, dep, "PUBKEY")
			v, n = envValueCount(gatewayContainer(t, dep).Env, a2aCalloutTaskSigningKeysEnvVar)
			if c.on != (n == 1 && v == "PUBKEY") || n > 1 {
				t.Errorf("gateway %s %q x%d, want on=%v", a2aCalloutTaskSigningKeysEnvVar, v, n, c.on)
			}
			dep = buildA2AGatewayDeployment(c.agent)
			withA2AGatewayTaskSigningKeys(c.agent, dep, "")
			if _, n := envValueCount(gatewayContainer(t, dep).Env, a2aCalloutTaskSigningKeysEnvVar); n != 0 {
				t.Errorf("no key rendered %s anyway", a2aCalloutTaskSigningKeysEnvVar)
			}
		})
	}
	// Schedules off: no grant at all, run claims or not.
	t.Setenv(AgentSchedulesEnvVar, "false")
	if verbs := gatewayScheduleWriteVerbs(runClaimsTestAgent(ptr.To(true))); len(verbs) != 0 {
		t.Errorf("with AgentSchedules off the gateway still writes them: %v", verbs)
	}
}

func gatewayContainer(t *testing.T, dep *appsv1.Deployment) *corev1.Container {
	t.Helper()
	for i := range dep.Spec.Template.Spec.Containers {
		if dep.Spec.Template.Spec.Containers[i].Name == a2aGatewayContainerName {
			return &dep.Spec.Template.Spec.Containers[i]
		}
	}
	t.Fatal("no gateway container")
	return nil
}

package controller

import (
	"reflect"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The gateway gets the Hindsight endpoint exactly when the install's memory
// provider is Hindsight-backed (the same test the chart uses to deploy
// Hindsight), at the platform pod's URL for the agent's namespace. Any other
// provider, none, or an unset spec leaves the gateway's env as it was, so
// the gateway can read the variable's presence as "this install runs
// Hindsight".
func TestTheGatewayGetsTheHindsightURLOnlyOnHindsightInstalls(t *testing.T) {
	for _, tc := range []struct {
		name     string
		provider *string
		want     bool
	}{
		{"unset spec (file provider by default)", nil, false},
		{"file provider", strPtr("multiuser_memory"), false},
		{"no provider", strPtr("none"), false},
		{"empty provider (the default)", strPtr(""), false},
		{"the Hindsight provider", strPtr(kubeAgentsMemoryProvider), true},
		{"the Hindsight provider, other case and padding", strPtr("  Kube_Agents_Memory "), true},
		{"the bare hindsight provider", strPtr("hindsight"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			if tc.provider != nil {
				agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Memory: &agentv1alpha1.MemorySpec{Provider: *tc.provider}}
			}
			env := buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env
			got, n := envValueCount(env, hindsightAPIURLEnv)
			switch {
			case !tc.want && n != 0:
				t.Fatalf("gateway carries %s=%q on a non-Hindsight install", hindsightAPIURLEnv, got)
			case tc.want && n != 1:
				t.Fatalf("gateway carries %s %d times, want once", hindsightAPIURLEnv, n)
			case tc.want && got != hindsightAPIURL(agent):
				t.Fatalf("%s = %q, want %q", hindsightAPIURLEnv, got, hindsightAPIURL(agent))
			}
		})
	}
}

// The gateway and the platform pod name one endpoint: the gateway must
// reach the same hindsight-api the platform pod's memory plugin writes to.
func TestTheGatewayAndThePlatformPodShareTheHindsightURL(t *testing.T) {
	agent := a2aTestAgent()
	agent.Namespace = "agents-elsewhere"
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Memory: &agentv1alpha1.MemorySpec{Provider: kubeAgentsMemoryProvider}}
	want := "http://hindsight-api.agents-elsewhere.svc.cluster.local:8888"
	if got := hindsightAPIURL(agent); got != want {
		t.Fatalf("hindsightAPIURL = %q, want %q", got, want)
	}
	if got, _ := envValueCount(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env, hindsightAPIURLEnv); got != want {
		t.Fatalf("gateway %s = %q, want %q", hindsightAPIURLEnv, got, want)
	}
}

func strPtr(s string) *string { return &s }

// The gateway's default-deny egress admits hindsight-api exactly where the
// gateway is given its URL: on a Hindsight install the gateway's recall and
// retain would otherwise be dropped by its own policy, and elsewhere the
// policy stays as it was. The rule is the curator's, one copy.
func TestTheGatewayEgressAdmitsHindsightOnlyOnHindsightInstalls(t *testing.T) {
	hasHindsight := func(agent *agentv1alpha1.PlatformAgent) int {
		n := 0
		for _, r := range buildA2AGatewayEgressPolicy(agent, nil, nil).Spec.Egress {
			if reflect.DeepEqual(r, hindsightEgressRule(agent)) {
				n++
			}
		}
		return n
	}
	for _, tc := range []struct {
		name     string
		provider *string
		want     int
	}{
		{"unset spec", nil, 0},
		{"file provider", strPtr("multiuser_memory"), 0},
		{"no provider", strPtr("none"), 0},
		{"the Hindsight provider", strPtr(kubeAgentsMemoryProvider), 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			if tc.provider != nil {
				agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Memory: &agentv1alpha1.MemorySpec{Provider: *tc.provider}}
			}
			if got := hasHindsight(agent); got != tc.want {
				t.Fatalf("gateway egress carries the Hindsight rule %d times, want %d", got, tc.want)
			}
		})
	}
	agent := a2aTestAgent()
	rule := hindsightEgressRule(agent)
	if len(rule.Ports) != 1 || rule.Ports[0].Port.IntVal != 8888 {
		t.Fatalf("Hindsight rule ports = %v, want TCP 8888", rule.Ports)
	}
	sel := rule.To[0].PodSelector.MatchLabels
	if sel["app.kubernetes.io/name"] != "hindsight" || sel["app.kubernetes.io/component"] != "api" {
		t.Fatalf("Hindsight rule selects %v, want hindsight-api's pods", sel)
	}
}

// The recall switch reaches the gateway only from the controller's own
// environment, only as exactly "true", and only on a Hindsight install: an
// install that hasn't opted in keeps the gateway's env, and its pod, as
// they were.
func TestTheGatewayGetsTheRecallSwitchOnlyWhenTheControllerTurnsItOn(t *testing.T) {
	for _, tc := range []struct {
		name     string
		env      string
		provider string
		want     bool
	}{
		{"unset on a Hindsight install", "", kubeAgentsMemoryProvider, false},
		{"a typo on a Hindsight install", "True", kubeAgentsMemoryProvider, false},
		{"on, on a Hindsight install", "true", kubeAgentsMemoryProvider, true},
		{"on, on a file install", "true", "multiuser_memory", false},
		{"on, with no provider", "true", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aUserMemoryRecallEnvVar, tc.env)
			agent := a2aTestAgent()
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Memory: &agentv1alpha1.MemorySpec{Provider: tc.provider}}
			got, n := envValueCount(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env, a2aUserMemoryRecallEnvVar)
			switch {
			case tc.want && (n != 1 || got != "true"):
				t.Fatalf("%s = %q (%d times), want \"true\" once", a2aUserMemoryRecallEnvVar, got, n)
			case !tc.want && n != 0:
				t.Fatalf("%s = %q rendered, want absent", a2aUserMemoryRecallEnvVar, got)
			}
		})
	}
}

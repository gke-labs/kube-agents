package controller

import (
	"encoding/json"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// scriptProfile is a test profile declaring one helper script.
func scriptProfile(name string) agentv1alpha1.AgentProfile {
	return testAgentProfile("kubeagents-system", name, func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
			{Name: "helper", Path: agentv1alpha1.AgentProfileScriptRoot + "helper.py", TimeoutSeconds: 300},
		}
	})
}

func withScriptReserve(agent *agentv1alpha1.PlatformAgent, n int) *agentv1alpha1.PlatformAgent {
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{ScriptReserve: ptr.To(n)}}}
	return agent
}

// The script share (#9351) resolves to 2 when a bound profile declares
// scripts and 0 otherwise, so an install with no helper scripts renders the
// config it did; the CR's own value wins either way, 0 included.
func TestTheScriptShareDefaultsToTwoOnlyWithAScriptProfile(t *testing.T) {
	plain := testAgentProfile("kubeagents-system", "cluster")
	emptyScripts := testAgentProfile("kubeagents-system", "helpers")
	emptyScripts.Spec.Scripts = []agentv1alpha1.AgentProfileScript{}
	for _, tc := range []struct {
		name     string
		agent    *agentv1alpha1.PlatformAgent
		profiles []agentv1alpha1.AgentProfile
		want     int
	}{
		{"no profiles", a2aTestAgent(), nil, 0},
		{"no scripts", a2aTestAgent(), []agentv1alpha1.AgentProfile{plain}, 0},
		{"a script profile", a2aTestAgent(), []agentv1alpha1.AgentProfile{plain, scriptProfile("helpers")}, agentv1alpha1.DefaultProfileScriptReserve},
		{"two script profiles", a2aTestAgent(), []agentv1alpha1.AgentProfile{scriptProfile("helpers"), scriptProfile("helpers-cluster")}, agentv1alpha1.DefaultProfileScriptReserve},
		{"an empty scripts list", a2aTestAgent(), []agentv1alpha1.AgentProfile{emptyScripts}, 0},
		{"CR 5, no scripts", withScriptReserve(a2aTestAgent(), 5), []agentv1alpha1.AgentProfile{plain}, 5},
		{"CR 0, a script profile", withScriptReserve(a2aTestAgent(), 0), []agentv1alpha1.AgentProfile{scriptProfile("helpers")}, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := resolveProfileScriptReserve(tc.agent, tc.profiles); got != tc.want {
				t.Fatalf("resolved %d, want %d", got, tc.want)
			}
			cfg, err := desiredDispatchConfig(tc.agent, tc.profiles)
			if err != nil {
				t.Fatal(err)
			}
			raw, err := json.Marshal(cfg)
			if err != nil {
				t.Fatal(err)
			}
			if cfg.ScriptReserve != tc.want {
				t.Fatalf("the dispatch config's share is %d, want %d", cfg.ScriptReserve, tc.want)
			}
			// 0 renders no key, as an older operator's config has none.
			if has := strings.Contains(string(raw), `"scriptReserve"`); has != (tc.want > 0) {
				t.Fatalf("scriptReserve key rendered %v for share %d: %s", has, tc.want, raw)
			}
		})
	}
}

// Under Job mode, where script runs run, the profile namespace's pod quota
// covers the share beside the ceiling: Job pods are 2 x (ceiling + share),
// against the ceiling alone without Job mode, so turning Job mode on adds
// the ceiling plus twice the share. With no share it adds the ceiling, as
// before.
func TestTheProfileQuotaCoversTheScriptShareUnderJobMode(t *testing.T) {
	plain := testAgentProfile("kubeagents-system", "cluster")
	jobModeAdds := func(agent *agentv1alpha1.PlatformAgent, profiles ...agentv1alpha1.AgentProfile) int64 {
		t.Setenv(a2aDispatcherJobPolicyEnvVar, "")
		off := profileQuotaHard(agent, profiles)[corev1.ResourcePods]
		t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
		return profileQuotaHard(agent, profiles)[corev1.ResourcePods] - off
	}
	ceiling := int64(resolveProfileCeiling(a2aTestAgent()))
	share := int64(agentv1alpha1.DefaultProfileScriptReserve)
	for _, tc := range []struct {
		name     string
		agent    *agentv1alpha1.PlatformAgent
		profiles []agentv1alpha1.AgentProfile
		want     int64
	}{
		{"no scripts", a2aTestAgent(), []agentv1alpha1.AgentProfile{plain}, ceiling},
		{"a script profile", a2aTestAgent(), []agentv1alpha1.AgentProfile{plain, scriptProfile("helpers")}, ceiling + 2*share},
		{"CR share 0", withScriptReserve(a2aTestAgent(), 0), []agentv1alpha1.AgentProfile{plain, scriptProfile("helpers")}, ceiling},
		{"CR share 5", withScriptReserve(a2aTestAgent(), 5), []agentv1alpha1.AgentProfile{plain}, ceiling + 10},
	} {
		if got := jobModeAdds(tc.agent, tc.profiles...); got != tc.want {
			t.Errorf("%s: Job mode adds %d pods, want %d", tc.name, got, tc.want)
		}
	}
}

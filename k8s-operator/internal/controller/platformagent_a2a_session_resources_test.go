package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The gateway's env carries the session pod's resolved requests and limits,
// always all four (#2371): the defaults with nothing set, and an override
// merged per key over them, so the rendered Deployment states what the
// gateway will request.
func TestTheGatewayGetsTheSessionPodsResources(t *testing.T) {
	sessionEnv := func(agent *agentv1alpha1.PlatformAgent) map[string]string {
		t.Helper()
		dep := buildA2AGatewayDeployment(agent)
		got := map[string]string{}
		for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
			switch e.Name {
			case "A2A_SESSION_CPU_REQUEST", "A2A_SESSION_MEMORY_REQUEST", "A2A_SESSION_CPU_LIMIT", "A2A_SESSION_MEMORY_LIMIT":
				got[e.Name] = e.Value
			}
		}
		return got
	}
	defaults := sessionEnv(a2aTestAgent())
	want := map[string]string{
		"A2A_SESSION_CPU_REQUEST": agentv1alpha1.DefaultSessionCPURequest, "A2A_SESSION_MEMORY_REQUEST": agentv1alpha1.DefaultSessionMemoryRequest,
		"A2A_SESSION_CPU_LIMIT": agentv1alpha1.DefaultSessionCPULimit, "A2A_SESSION_MEMORY_LIMIT": agentv1alpha1.DefaultSessionMemoryLimit,
	}
	for k, v := range want {
		if defaults[k] != v {
			t.Errorf("with nothing set, %s = %q, want %q", k, defaults[k], v)
		}
	}

	agent := a2aTestAgent()
	if agent.Spec.Harness == nil {
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	}
	agent.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{SessionResources: &corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("384Mi")},
		Limits:   corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1")},
	}}
	got := sessionEnv(agent)
	for k, v := range map[string]string{
		"A2A_SESSION_CPU_REQUEST": agentv1alpha1.DefaultSessionCPURequest, "A2A_SESSION_MEMORY_REQUEST": "384Mi",
		"A2A_SESSION_CPU_LIMIT": "1", "A2A_SESSION_MEMORY_LIMIT": agentv1alpha1.DefaultSessionMemoryLimit,
	} {
		if got[k] != v {
			t.Errorf("with an override, %s = %q, want %q", k, got[k], v)
		}
	}
}

// A fleet-tier install (KUBEAGENTS_KUBECTL_COST_TIER=fleet in
// spec.deployment.env) gets the higher memory limit default, so its session
// pods admit the cluster-wide lists that tier charges (#6988); its request
// and the other tiers keep theirs, and an override still wins.
func TestAFleetTierInstallsSessionPodsGetTheFleetMemoryLimit(t *testing.T) {
	limitFor := func(tier string, override *corev1.ResourceRequirements) (request, limit string) {
		t.Helper()
		agent := a2aTestAgent()
		if agent.Spec.Deployment == nil {
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
		}
		if tier != "" {
			agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: envKubectlCostTier, Value: tier})
		}
		if override != nil {
			if agent.Spec.Harness == nil {
				agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
			}
			agent.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{SessionResources: override}
		}
		for _, e := range buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env {
			switch e.Name {
			case "A2A_SESSION_MEMORY_REQUEST":
				request = e.Value
			case "A2A_SESSION_MEMORY_LIMIT":
				limit = e.Value
			}
		}
		return request, limit
	}
	for _, c := range []struct {
		name, tier     string
		override       *corev1.ResourceRequirements
		request, limit string
	}{
		{"fleet", "fleet", nil, agentv1alpha1.DefaultSessionMemoryRequest, agentv1alpha1.DefaultSessionMemoryLimitFleet},
		{"fleet as written by hand", " Fleet ", nil, agentv1alpha1.DefaultSessionMemoryRequest, agentv1alpha1.DefaultSessionMemoryLimitFleet},
		{"default tier named", "default", nil, agentv1alpha1.DefaultSessionMemoryRequest, agentv1alpha1.DefaultSessionMemoryLimit},
		{"no tier", "", nil, agentv1alpha1.DefaultSessionMemoryRequest, agentv1alpha1.DefaultSessionMemoryLimit},
		{"fleet with a limit override", "fleet", &corev1.ResourceRequirements{
			Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
		}, agentv1alpha1.DefaultSessionMemoryRequest, "3Gi"},
	} {
		request, limit := limitFor(c.tier, c.override)
		if request != c.request || limit != c.limit {
			t.Errorf("%s: session memory %s/%s, want %s/%s", c.name, request, limit, c.request, c.limit)
		}
	}
}

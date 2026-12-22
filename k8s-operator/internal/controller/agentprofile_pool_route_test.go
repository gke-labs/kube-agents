package controller

import (
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A profile worker's pod states the provider and the model behind the
// install's default route when the PlatformAgent's status names both, in a
// warm pool pod and a one-shot pod alike. Every pod carries both variables,
// empty when the status states no route, so a worker image's ENV can't state
// one.
func TestTheWorkerPodStatesTheDefaultRoute(t *testing.T) {
	for _, c := range []struct {
		name            string
		inference       *agentv1alpha1.InferenceStatus
		provider, model string
	}{
		{"no status", nil, "", ""},
		{"an empty status", &agentv1alpha1.InferenceStatus{}, "", ""},
		{"only the provider", &agentv1alpha1.InferenceStatus{Provider: "vertex_ai"}, "", ""},
		{"only the model", &agentv1alpha1.InferenceStatus{Model: "gemini-3.1-pro-preview"}, "", ""},
		{"the provider and the model", &agentv1alpha1.InferenceStatus{Provider: "vertex_ai", Model: "gemini-3.1-pro-preview", ReasoningEffort: "low"}, "vertex_ai", "gemini-3.1-pro-preview"},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.Status.Inference = c.inference
			profile := testAgentProfile(agent.Namespace, "auditor")
			for _, mode := range []profileWorkerMode{profileWorkerPool, profileWorkerOneShot} {
				env := envOf(buildProfileWorkerPodSpec(agent, &profile, "read", "agentprofile-auditor-read", mode, false).Containers[0])
				provider, hasProvider := env[profileWorkerRouteProviderEnv]
				model, hasModel := env[profileWorkerRouteModelEnv]
				if !hasProvider || !hasModel {
					t.Errorf("mode %v: the pod carries the provider variable: %v, the model variable: %v; want both on every pod", mode, hasProvider, hasModel)
				}
				if provider != c.provider || model != c.model {
					t.Errorf("mode %v: route %q, %q; want %q, %q", mode, provider, model, c.provider, c.model)
				}
			}
		})
	}
}

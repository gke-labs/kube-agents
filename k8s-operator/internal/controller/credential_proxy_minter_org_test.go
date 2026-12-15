package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The broker names a repository's owner to the token minter as the minter is
// bound to it, so it carries the organization the policy sync reads.
func TestTheBrokerCarriesTheMinterOrganization(t *testing.T) {
	agent := reportStoreAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "Acme"}},
	}
	org, skip := minterPrimaryOrg(agent)
	if skip != "" || org == "" {
		t.Fatalf("fixture: minterPrimaryOrg = %q, %q", org, skip)
	}
	got, ok := brokerEnvValue(buildCredentialProxyContainer(agent).Env, "GITHUB_ORG")
	if !ok || got != org {
		t.Errorf("broker GITHUB_ORG = %q (set %v), want %q", got, ok, org)
	}
}

func TestTheBrokerCarriesNoMinterOrganizationWithoutAGitHubIntegration(t *testing.T) {
	agent := reportStoreAgent("")
	agent.Spec.Integration = nil
	if got, ok := brokerEnvValue(buildCredentialProxyContainer(agent).Env, "GITHUB_ORG"); ok {
		t.Errorf("broker GITHUB_ORG = %q with no integration", got)
	}
}

// A CR cannot set it through spec.deployment.env, with or without an integration.
func TestTheBrokersMinterOrganizationIsReserved(t *testing.T) {
	for _, integration := range []*agentv1alpha1.PlatformAgentIntegrationSpec{
		nil,
		{IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "acme"}}},
	} {
		agent := reportStoreAgent("")
		agent.Spec.Integration = integration
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: "GITHUB_ORG", Value: "elsewhere"}}}
		for _, e := range buildCredentialProxyContainer(agent).Env {
			if e.Name == "GITHUB_ORG" && e.Value == "elsewhere" {
				t.Errorf("spec.deployment.env set GITHUB_ORG (integration %v)", integration != nil)
			}
		}
	}
}

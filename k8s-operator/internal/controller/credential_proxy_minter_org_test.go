package controller

import (
	"context"
	"reflect"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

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

// While the git declaration can't name the organization, the minter's policies
// stay as they were and the broker keeps the GITHUB_ORG it has, as the
// gateway does, so its pod neither rolls nor drops the binding.
func TestARefusedGitHubScopeKeepsTheBrokersLiveGitHubOrg(t *testing.T) {
	scheme := setupScheme()
	agentWith := func(gitRepo string) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
					IntegrationSpec: agentv1alpha1.IntegrationSpec{
						GitHub: &agentv1alpha1.GitHubSpec{GitRepo: gitRepo},
					},
				},
			},
		}
	}
	refusedAgent := agentWith("https://github.com:gke-labs/infra")
	live := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyName(refusedAgent), Namespace: "test-ns"},
		Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{
				Name: credentialProxyContainerName,
				Env:  []corev1.EnvVar{{Name: "GITHUB_ORG", Value: "gke-labs"}},
			}},
		}}},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(live).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	for _, refused := range []string{
		"https://github.com:gke-labs/infra",
		"ssh://git@github.com:gke-labs/infra",
	} {
		agent := agentWith(refused)
		if _, skip := minterPrimaryOrg(agent); skip == "" {
			t.Fatalf("%s: fixture: the minter sync does not skip", refused)
		}
		held, err := r.heldBrokerGitHubOrg(ctx, agent)
		if err != nil || held != "gke-labs" {
			t.Errorf("%s: heldBrokerGitHubOrg() = %q, %v, expected the live gke-labs", refused, held, err)
		}
		env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HeldGitHubOrg: held})
		if got, _ := brokerEnvValue(env, "GITHUB_ORG"); got != "gke-labs" {
			t.Errorf("%s: rendered GITHUB_ORG = %q, expected the held gke-labs", refused, got)
		}
	}

	// Holding changes nothing in the template: the refused declaration's env
	// names and the held value sit where the accepted declaration that
	// rendered the live broker put them.
	before := buildCredentialProxyEnvForPlugins(agentWith("https://github.com/gke-labs/infra"), nil, allBrokerCallersOwned, credentialProxyProfileConfig{})
	after := buildCredentialProxyEnvForPlugins(refusedAgent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HeldGitHubOrg: "gke-labs"})
	orgAt := func(env []corev1.EnvVar) int {
		for i, e := range env {
			if e.Name == "GITHUB_ORG" {
				return i
			}
		}
		return -1
	}
	if i, j := orgAt(before), orgAt(after); i < 0 || i != j || before[i] != after[j] {
		t.Errorf("GITHUB_ORG at %d in the accepted render and %d while held, expected the same entry at the same place", i, j)
	}
	names := func(env []corev1.EnvVar) []string {
		out := make([]string, 0, len(env))
		for _, e := range env {
			out = append(out, e.Name)
		}
		return out
	}
	if b, a := names(before), names(after); !reflect.DeepEqual(b, a) {
		t.Errorf("the env names changed while held:\n accepted %v\n held     %v", b, a)
	}

	// A declaration that names the organization renders its own, whatever
	// the live broker carries, and a held value doesn't override it.
	accepted := agentWith("https://github.com/other-org/infra")
	if held, _ := r.heldBrokerGitHubOrg(ctx, accepted); held != "" {
		t.Errorf("heldBrokerGitHubOrg() = %q for an accepted declaration, expected nothing held", held)
	}
	env := buildCredentialProxyEnvForPlugins(accepted, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HeldGitHubOrg: "gke-labs"})
	if got, _ := brokerEnvValue(env, "GITHUB_ORG"); got != "other-org" {
		t.Errorf("rendered GITHUB_ORG = %q, expected other-org", got)
	}

	// No live broker holds nothing, and a refused declaration then renders none.
	empty := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(scheme).Build(), Scheme: scheme}
	held, err := empty.heldBrokerGitHubOrg(ctx, refusedAgent)
	if held != "" || err != nil {
		t.Errorf("heldBrokerGitHubOrg() = %q, %v with no live broker, expected nothing", held, err)
	}
	if got, ok := brokerEnvValue(buildCredentialProxyEnvForPlugins(refusedAgent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}), "GITHUB_ORG"); ok {
		t.Errorf("rendered GITHUB_ORG = %q with nothing held, expected none", got)
	}
}

// The exec tier carries no GITHUB_ORG: only the minter routes read it, and they
// are the stateful broker's.
func TestTheExecTierDropsTheMinterOrganization(t *testing.T) {
	agent := reportStoreAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "acme"}},
	}
	broker := buildCredentialProxyDeployment(agent, "hash")
	if _, ok := brokerEnvValue(broker.Spec.Template.Spec.Containers[0].Env, "GITHUB_ORG"); !ok {
		t.Fatal("fixture: the broker carries no GITHUB_ORG")
	}
	for _, c := range buildCredentialProxyExecTierDeployment(agent, broker).Spec.Template.Spec.Containers {
		if got, ok := brokerEnvValue(c.Env, "GITHUB_ORG"); ok {
			t.Errorf("exec tier container %s carries GITHUB_ORG=%q", c.Name, got)
		}
	}
}

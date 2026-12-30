/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart turns the broker's sa-role-watch routes on (#5622) with this
// variable in the PlatformAgent's spec.deployment.env, where it also renders
// the helpers profile's admission policy (charts/kube-agents/templates/
// platform-agent-cr.yaml, kube-agents.helpersScriptPinShips). The operator
// passes it to the broker container once, with an outbound proxy set or not,
// while the admission policy that pins the helpers profile is in force
// (platformagent_profile_pins.go).
const saRoleWatchRoutesEnv = "CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES"

func TestTheSaRoleWatchSwitchReachesTheBrokerFromDeploymentEnv(t *testing.T) {
	plain := reportStoreAgent("")
	plain.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: saRoleWatchRoutesEnv, Value: "1"}}}
	pinned := credentialProxyProfileConfig{HelpersPin: profilePinRead{checked: true}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no proxy": plain, "a proxy": withProxy(plain)} {
		if value, count := envValueCount(buildCredentialProxyContainerForPlugins(agent, nil, allBrokerCallersOwned, pinned, false).Env, saRoleWatchRoutesEnv); count != 1 || value != "1" {
			t.Errorf("%s: the broker container has %s %d times (value %q), want once with 1", name, saRoleWatchRoutesEnv, count, value)
		}
	}
	off := reportStoreAgent("")
	if _, count := envValueCount(buildCredentialProxyContainerForPlugins(off, nil, allBrokerCallersOwned, pinned, false).Env, saRoleWatchRoutesEnv); count != 0 {
		t.Errorf("the broker container has %s with no spec.deployment.env entry", saRoleWatchRoutesEnv)
	}
}

// TestOnlyTheAgentsOwnHelpersProfileReachesTheBroker pins what lets the
// broker's sa-role-watch gate (credential_proxy.report_sa_role_watch_permits)
// read the profile by name: the broker's identity map, which a task
// credential's profile claim must match (task_credential.bind), comes from the
// profiles in the agent's own namespace only. A profile named helpers in
// another namespace, which the helpers admission policy does not hold, gets no
// identity, so no credential naming helpers binds to its workers.
func TestOnlyTheAgentsOwnHelpersProfileReachesTheBroker(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	own := testAgentProfile(agent.Namespace, "helpers")
	elsewhere := testAgentProfile("second-release", "helpers")
	h := newProfileHarness(t, agent, &own, &elsewhere)
	bound, err := boundAgentProfiles(context.Background(), h.c, agent, false)
	if err != nil {
		t.Fatal(err)
	}
	if len(bound) != 1 || bound[0].Namespace != agent.Namespace || bound[0].Name != "helpers" {
		t.Fatalf("bound profiles %v, want only %s/helpers", bound, agent.Namespace)
	}
	identities := brokerProfileIdentities(agent, bound)
	if len(identities) == 0 {
		t.Fatal("the agent's own helpers profile has no broker identity")
	}
	for _, id := range identities {
		if !strings.HasPrefix(id.ServiceAccount, "system:serviceaccount:"+profileNamespaceName(agent)+":") {
			t.Errorf("identity %q is not a ServiceAccount in the agent's profile namespace %s", id.ServiceAccount, profileNamespaceName(agent))
		}
	}
}

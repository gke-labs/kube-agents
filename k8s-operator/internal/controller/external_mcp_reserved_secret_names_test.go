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
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The rule of an external MCP server's credentialsRef is in the API package,
// and the names of these Secrets are built here. This test walks the name
// function of each one and holds that the rule refuses the name, for an agent
// of any name, also a name so long that the run Secret's name ends in a hash.
// A change of a name form here without the rule fails it. The list is in this
// test: a Secret that the operator starts to write is not in it until a
// person adds its name function.
func TestTheCredentialsRefRuleRefusesTheSecretNamesTheOperatorBuilds(t *testing.T) {
	for _, agentName := range []string{"test-agent", "a", strings.Repeat("a", 60)} {
		agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: agentName, Namespace: "default"}}
		names := map[string]string{
			"the access token of the A2A MCP server":     a2aMCPAccessName(agent),
			"the token of the inject door":               a2aInjectName(agent),
			"the token of the A2A door":                  a2aDoorName(agent),
			"the serving key of the kube-proxy":          kubeProxyTLSSecretName(agent),
			"the control token of the credential broker": credentialProxyControlSecretName(agent),
			"an inference gateway caller key":            inferenceKeySecretName(agent, "agent"),
			"the caller key map":                         callerKeysSecretName,
			"the Secret of a bus migration run":          busMigrationRunSecret(agent, "20261207t0101"),
			"the Secret with the profile identity map":   profileIdentitiesSecretName(agent),
		}
		for i, name := range agentv1alpha1.A2ACredentialSecretNames(agentName) {
			names["bus credential Secret "+string(rune('a'+i))] = name
		}
		for what, name := range names {
			if !agentv1alpha1.IsExternalMCPReservedSecretName(name) {
				t.Errorf("agent %q: %s, %q, is not refused as a credentialsRef", agentName, what, name)
			}
		}
	}
}

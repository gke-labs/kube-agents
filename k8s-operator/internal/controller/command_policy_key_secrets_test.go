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
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// commandPolicySource is the broker's command policy, whose
// OPERATOR_KEY_SECRET_SUFFIXES names the Secrets A2ACredentialSecretNames
// lists, by suffix.
const commandPolicySource = "../../../agents/platform/scripts/command_policy.py"

// TestCommandPolicyNamesEveryOperatorKeySecret keeps the command policy's
// suffix list equal to A2ACredentialSecretNames, so a Secret added there is
// named in the policy too.
func TestCommandPolicyNamesEveryOperatorKeySecret(t *testing.T) {
	raw, err := os.ReadFile(commandPolicySource)
	if err != nil {
		t.Fatalf("reading %s: %v", commandPolicySource, err)
	}
	block := regexp.MustCompile(`(?s)OPERATOR_KEY_SECRET_SUFFIXES: tuple\[str, \.\.\.\] = \((.*?)\n\)`).FindSubmatch(raw)
	if block == nil {
		t.Fatalf("%s: OPERATOR_KEY_SECRET_SUFFIXES not found", commandPolicySource)
	}
	var policy []string
	for _, m := range regexp.MustCompile(`"([^"]+)"`).FindAllSubmatch(block[1], -1) {
		policy = append(policy, string(m[1]))
	}

	const agent = "agent"
	var operator []string
	for _, name := range agentv1alpha1.A2ACredentialSecretNames(agent) {
		suffix, ok := strings.CutPrefix(name, agent)
		if !ok {
			t.Fatalf("Secret %q does not start with the agent name", name)
		}
		operator = append(operator, suffix)
	}

	slices.Sort(policy)
	slices.Sort(operator)
	if !slices.Equal(policy, operator) {
		t.Errorf("command policy suffixes %v, want A2ACredentialSecretNames' %v", policy, operator)
	}
}

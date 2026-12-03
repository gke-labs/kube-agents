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
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// commandPolicyTests is the broker command policy's tests, whose
// OPERATOR_KEY_SECRET_NAMES are the Secrets A2ACredentialSecretNames renders
// for a PlatformAgent named "agent", each of whose reads they check is refused.
const commandPolicyTests = "../../../agents/platform/scripts/test_command_policy.py"

// TestCommandPolicyNamesEveryOperatorKeySecret keeps the command policy
// tests' key Secret list equal to A2ACredentialSecretNames, so a Secret added
// there has its reads checked as refused too.
func TestCommandPolicyNamesEveryOperatorKeySecret(t *testing.T) {
	raw, err := os.ReadFile(commandPolicyTests)
	if err != nil {
		t.Fatalf("reading %s: %v", commandPolicyTests, err)
	}
	block := regexp.MustCompile(`(?s)\nOPERATOR_KEY_SECRET_NAMES = \((.*?)\n\)`).FindSubmatch(raw)
	if block == nil {
		t.Fatalf("%s: OPERATOR_KEY_SECRET_NAMES not found", commandPolicyTests)
	}
	var tested []string
	for _, m := range regexp.MustCompile(`"([^"]+)"`).FindAllSubmatch(block[1], -1) {
		tested = append(tested, string(m[1]))
	}
	operator := slices.Clone(agentv1alpha1.A2ACredentialSecretNames("agent"))

	slices.Sort(tested)
	slices.Sort(operator)
	if !slices.Equal(tested, operator) {
		t.Errorf("command policy tests name %v, want A2ACredentialSecretNames' %v", tested, operator)
	}
}

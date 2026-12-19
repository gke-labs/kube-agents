/*
Copyright 2026 The Kubernetes Authors.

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
	"strconv"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestMemoryDreamCanaryRow (#9951): the memory_dream sweep's port ships as a
// canary on the helpers profile, running its script with no prompt.
func TestMemoryDreamCanaryRow(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{}
	r := memoryDreamRow(agent)
	if r.Name != "memory-dream-canary" || !r.Canary {
		t.Fatalf("row = %q (canary %v), want the canary memory-dream-canary", r.Name, r.Canary)
	}
	if r.Spec.ProfileRef.Name != helpersProfileName || r.Spec.Script != "memory-dream" || r.Spec.Prompt != "" {
		t.Fatalf("spec = profile %q script %q prompt %q, want helpers running memory-dream with no prompt",
			r.Spec.ProfileRef.Name, r.Spec.Script, r.Spec.Prompt)
	}
	found := false
	for _, b := range builtinSchedules(agent) {
		if b.Name == memoryDreamCanaryName {
			found = true
		}
	}
	if !found {
		t.Fatal("builtinSchedules does not render the memory-dream canary")
	}
}

// TestMemoryDreamParametersCarryTheSweepsInterval: the canary decides on the
// interval the Hermes sweep uses, read from the agent's own env; an unset,
// malformed or secret-referenced value leaves the script's default.
func TestMemoryDreamParametersCarryTheSweepsInterval(t *testing.T) {
	withEnv := func(env ...corev1.EnvVar) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{Env: env}}}
	}
	cases := map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		"no deployment": {agent: &agentv1alpha1.PlatformAgent{}},
		"unset":         {agent: withEnv()},
		"set":           {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: " 12 "}), want: "12"},
		"malformed":     {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "daily"})},
		"negative, clamped to the sweep's minimum":         {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "-5"}), want: "1"},
		"zero, clamped to the minimum":                     {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "0"}), want: "1"},
		"a plus sign, read as the number":                  {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "+3"}), want: "3"},
		"over the maximum, clamped":                        {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "999"}), want: "168"},
		"past the int range, clamped to the maximum":       {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "99999999999999999999"}), want: "168"},
		"past the int range below, clamped to the minimum": {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "-99999999999999999999"}), want: "1"},
		"from a secret":                                    {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, ValueFrom: &corev1.EnvVarSource{}})},
		"the last entry wins, as in the container": {agent: withEnv(
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "6"},
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "48"}), want: "48"},
		"a later valueFrom hides an earlier literal": {agent: withEnv(
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "6"},
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, ValueFrom: &corev1.EnvVarSource{}})},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			got := memoryDreamParameters(c.agent)[memoryDreamIntervalHoursParameter]
			if got != c.want {
				t.Fatalf("interval_hours = %q, want %q", got, c.want)
			}
			// Every value rendered is one the gateway's task-parameter check takes.
			for k, v := range memoryDreamParameters(c.agent) {
				if !taskParameterValue.MatchString(v) {
					t.Errorf("%s = %q is not a task parameter value", k, v)
				}
			}
		})
	}
}

// TestMemoryDreamIsOffWhereTheSweepIsOff: DECISION_MEMORY_DREAM's off values
// (github_scan_gate.py _FALSY_ENV_VALUES) turn the canary off too; any other
// value, or none, leaves it on.
func TestMemoryDreamIsOffWhereTheSweepIsOff(t *testing.T) {
	for value, want := range map[string]string{"false": "false", " OFF ": "false", "disabled": "false", "0": "false", "no": "false", "true": "", "yes": "", "": ""} {
		agent := &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
			Env: []corev1.EnvVar{{Name: memoryDreamEnabledEnv, Value: value}}}}}
		if got := memoryDreamParameters(agent)[memoryDreamEnabledParameter]; got != want {
			t.Errorf("DECISION_MEMORY_DREAM=%q: enabled = %q, want %q", value, got, want)
		}
	}
}

// TestTheProfileGitopsStateKeysAreExactlyTodays (#9951): helper scripts read
// the repo list from this copy, mounted on every profile worker. A key added
// here reaches every worker, so it must be a deliberate change, made with a
// look at what the helpers can then read.
func TestTheProfileGitopsStateKeysAreExactlyTodays(t *testing.T) {
	want := []string{gitopsStateContextReposKey, gitopsStateGitHubHostKey, gitopsStateGitOpsRepoKey, gitopsStateManagedReposKey}
	got := slices.Clone(profileGitopsStateKeys)
	slices.Sort(got)
	slices.Sort(want)
	if !slices.Equal(got, want) {
		t.Fatalf("profileGitopsStateKeys = %v, want exactly %v", got, want)
	}
}

// TestMemoryDreamIntervalBoundsAreTheSweeps holds the canary's clamp to the
// Hermes sweep's own bounds, read from github_scan_gate.py.
func TestMemoryDreamIntervalBoundsAreTheSweeps(t *testing.T) {
	raw, err := os.ReadFile("../../../agents/platform/scripts/github_scan_gate.py")
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]int{"MIN_DREAM_INTERVAL_HOURS": memoryDreamMinIntervalHours, "MAX_DREAM_INTERVAL_HOURS": memoryDreamMaxIntervalHours} {
		m := regexp.MustCompile(`(?m)^` + name + ` = (\d+)$`).FindSubmatch(raw)
		if m == nil {
			t.Fatalf("github_scan_gate.py has no %s", name)
		}
		if got, _ := strconv.Atoi(string(m[1])); got != want {
			t.Errorf("%s is %d in the sweep, %d in the canary", name, got, want)
		}
	}
}

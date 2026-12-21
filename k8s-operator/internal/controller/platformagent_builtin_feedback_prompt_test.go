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
	"maps"
	"regexp"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The feedback-prompt canary runs the helpers profile's script with the
// install's creation time and the Hermes job's two settings, in shadow.
func TestFeedbackPromptCanaryRow(t *testing.T) {
	agent := builtinTestAgent()
	agent.CreationTimestamp = metav1.NewTime(time.Date(2026, 11, 2, 9, 30, 0, 0, time.FixedZone("EST", -5*3600)))
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: feedbackPromptDelayEnv, Value: "3d"},
		{Name: feedbackPromptEnabledEnv, Value: "true"},
		{Name: feedbackPromptEnabledEnv, Value: "false"}, // the last literal entry, as the container takes it
		{Name: feedbackPromptDelayEnv, ValueFrom: &corev1.EnvVarSource{ConfigMapKeyRef: &corev1.ConfigMapKeySelector{Key: "k"}}},
	}}
	row := feedbackPromptRow(agent)
	if row.Name != "feedback-prompt-canary" || !row.Canary || row.StoredReport {
		t.Fatalf("row %s canary=%v storedReport=%v, want feedback-prompt-canary, a canary with no stored report", row.Name, row.Canary, row.StoredReport)
	}
	if row.Spec.ProfileRef.Name != "helpers" || row.Spec.Script != "feedback-prompt" || row.Spec.Prompt != "" || row.Spec.Schedule != "0 13 * * *" {
		t.Fatalf("row spec %+v, want the helpers profile's feedback-prompt script at 13:00 with no prompt", row.Spec)
	}
	if row.Spec.ActiveDeadlineSeconds != nil {
		t.Fatalf("row deadline %d: a run takes the profile's, so the row sets none", *row.Spec.ActiveDeadlineSeconds)
	}
	want := map[string]string{"installed_at": "2026-11-02T14:30:00Z", "enabled": "false", "delay": "3d"}
	if !maps.Equal(row.Spec.Parameters, want) {
		t.Fatalf("parameters %v, want %v", row.Spec.Parameters, want)
	}
	spec, _ := desiredBuiltinSpec(agent, row, nil)
	if spec.Parameters[builtinDryRunParameter] != "true" || spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("rendered parameters %v, delivery %s: a canary runs dry and delivers locally", spec.Parameters, spec.Delivery.Mode)
	}
	if row.Spec.Parameters[builtinDryRunParameter] != "" {
		t.Fatal("rendering the canary wrote dry_run into the row itself")
	}
}

// With no settings, or empty ones, the row passes only installed_at, and the
// script takes the Hermes job's defaults.
func TestFeedbackPromptParametersDefaults(t *testing.T) {
	agent := builtinTestAgent()
	agent.CreationTimestamp = metav1.NewTime(time.Date(2026, 11, 2, 9, 30, 0, 0, time.UTC))
	want := map[string]string{"installed_at": "2026-11-02T09:30:00Z"}
	for _, d := range []*agentv1alpha1.DeploymentSpec{nil, {}, {Env: []corev1.EnvVar{
		{Name: feedbackPromptDelayEnv, Value: "2d"}, {Name: feedbackPromptDelayEnv, Value: ""}, {Name: feedbackPromptEnabledEnv, Value: ""},
	}}} {
		agent.Spec.Deployment = d
		if got := feedbackPromptParameters(agent); !maps.Equal(got, want) {
			t.Errorf("deployment %+v: parameters %v, want %v", d, got, want)
		}
	}
}

// Values Hermes's feedback_prompt.py accepts pass the gateway's parameter
// check: trimmed, lowercased, and enabled as true or false.
func TestFeedbackPromptParametersAreNormalised(t *testing.T) {
	agent := builtinTestAgent()
	agent.CreationTimestamp = metav1.NewTime(time.Date(2026, 11, 2, 9, 30, 0, 0, time.UTC))
	for _, c := range []struct {
		enabled, delay string
		want           map[string]string
	}{
		{"  OFF ", " 14D ", map[string]string{"enabled": "false", "delay": "14d"}},
		{"No", "   ", map[string]string{"enabled": "false"}},
		{"yes please", "2h", map[string]string{"enabled": "true", "delay": "2h"}},
		{" ", "\t7d\n", map[string]string{"delay": "7d"}},
	} {
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: feedbackPromptEnabledEnv, Value: c.enabled}, {Name: feedbackPromptDelayEnv, Value: c.delay},
		}}
		c.want["installed_at"] = "2026-11-02T09:30:00Z"
		got := feedbackPromptParameters(agent)
		if !maps.Equal(got, c.want) {
			t.Errorf("enabled %q delay %q: parameters %v, want %v", c.enabled, c.delay, got, c.want)
		}
		for name, v := range got {
			if !taskParameterValue.MatchString(v) {
				t.Errorf("enabled %q delay %q: %s=%q isn't a value the gateway takes", c.enabled, c.delay, name, v)
			}
		}
	}
}

// taskParameterValue is lib's ValidateTaskParameters value pattern (a2a/lib/payload.go).
var taskParameterValue = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]*$`)

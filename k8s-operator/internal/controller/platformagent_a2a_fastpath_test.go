package controller

import "testing"

// The operator's A2A_FAST_PATH=false reaches the gateway Deployment under the
// same name, and nothing else does: unset, "true", or a typo leaves the
// Deployment unchanged so existing installs see zero diff.
func TestA2AGatewayFastPathEnvForwarding(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	for _, tc := range []struct {
		name, flag string
		want       bool
	}{
		{"off", "false", true},
		{"unset", "", false},
		{"on", "true", false},
		{"typo", "no", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aFastPathEnvVar, tc.flag)
			dep := buildA2AGatewayDeployment(a2aTestAgent())
			if dep == nil {
				t.Fatal("expected gateway Deployment")
			}
			env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aFastPathEnvVar]
			if ok != tc.want {
				t.Fatalf("rendered = %v, want %v", ok, tc.want)
			}
			if ok && got.Value != "false" {
				t.Errorf("value = %q, want false", got.Value)
			}
		})
	}
}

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
	"path/filepath"
	"regexp"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The tier's mode in a profile's Job template (#9887): the worker counts its own tier as in
// unattended mode for a script run's credential only when the template says so.

// jobEnv is the value of name in the template's worker container, and whether it is there.
func jobEnv(t *testing.T, tmpl *corev1.PodTemplateSpec, name string) (string, bool) {
	t.Helper()
	found, value := 0, ""
	for _, e := range tmpl.Spec.Containers[0].Env {
		if e.Name == name {
			found++
			value = e.Value
		}
	}
	if found > 1 {
		t.Fatalf("%s appears %d times in the worker's env", name, found)
	}
	return value, found == 1
}

// Each tier's template carries that tier's mode: the built-in unattended and a Tier resource of
// the unattended mode carry unattended, read and a Tier resource of the interactive mode carry
// interactive, and a tier the catalog has no mode for carries none, which the worker reads as
// not unattended.
func TestEachJobTemplateCarriesItsTiersMode(t *testing.T) {
	agent := a2aTestAgent()
	builtin := unattendedProfile(agent, "tse")
	custom := testAgentProfile(agent.Namespace, "audit", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{"opsauto", "opsdesk"}
		p.Annotations = map[string]string{renderedTierModesAnnotation: "opsauto=" + agentv1alpha1.TierModeUnattended + ",opsdesk=" + agentv1alpha1.TierModeInteractive}
	})
	for _, c := range []struct {
		name    string
		profile *agentv1alpha1.AgentProfile
		tier    string
		want    string
	}{
		{"the built-in unattended tier", &builtin, agentv1alpha1.AgentProfileTierUnattended, agentv1alpha1.TierModeUnattended},
		{"read", &builtin, agentv1alpha1.AgentProfileTierRead, agentv1alpha1.TierModeInteractive},
		{"a Tier of the unattended mode", &custom, "opsauto", agentv1alpha1.TierModeUnattended},
		{"a Tier of the interactive mode", &custom, "opsdesk", agentv1alpha1.TierModeInteractive},
		{"a tier with no mode", &custom, "gone", ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			tmpl := buildProfileJobTemplateAt(agent, c.profile, c.tier, false, a2aTaskSigningKeyPlaceholder)
			got, ok := jobEnv(t, tmpl, profileWorkerTierModeEnvVar)
			if c.want == "" {
				if ok {
					t.Fatalf("%s = %q, want it absent", profileWorkerTierModeEnvVar, got)
				}
				return
			}
			if !ok || got != c.want {
				t.Fatalf("%s = %q (present %t), want %q", profileWorkerTierModeEnvVar, got, ok, c.want)
			}
			if tier, _ := jobEnv(t, tmpl, "A2A_PROFILE_TIER"); tier != c.tier {
				t.Fatalf("A2A_PROFILE_TIER = %q, want %q beside the mode", tier, c.tier)
			}
		})
	}
	// The profile's own template is at its unattended-mode tier, so it says unattended.
	if got, _ := jobEnv(t, buildProfileJobTemplate(agent, &custom, false, a2aTaskSigningKeyPlaceholder), profileWorkerTierModeEnvVar); got != agentv1alpha1.TierModeUnattended {
		t.Fatalf("the profile's own template: mode %q, want %q", got, agentv1alpha1.TierModeUnattended)
	}
}

// The operator's name and value are the worker's (a2a/lib's EnvProfileTierMode and
// ProfileTierModeUnattended), and the value is the Tier CRD's unattended mode: either side
// renamed alone, the worker reads no mode and holds every custom tier to the built-in rule.
func TestTheTierModeEnvIsTheWorkersName(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "a2a", "lib", "session.go"))
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"EnvProfileTierMode": profileWorkerTierModeEnvVar, "ProfileTierModeUnattended": agentv1alpha1.TierModeUnattended} {
		m := regexp.MustCompile(`(?m)^\s*` + name + `\s*=\s*"([^"]*)"`).FindSubmatch(raw)
		if m == nil || string(m[1]) != want {
			t.Errorf("a2a/lib %s = %q, want %q", name, m, want)
		}
	}
}

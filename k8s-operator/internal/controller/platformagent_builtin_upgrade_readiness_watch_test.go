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
	"path/filepath"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The canary row runs the helpers profile's upgrade-readiness-watch script on
// its own schedule and stream, dry and delivered locally, and replaces nothing.
func TestUpgradeReadinessWatchCanaryRow(t *testing.T) {
	agent := builtinTestAgent()
	row := upgradeReadinessWatchRow()
	if row.Name != "upgrade-readiness-watch-canary" || !row.Canary || !row.StoredReport || row.ReplacesHermes {
		t.Fatalf("row %s canary=%v storedReport=%v replacesHermes=%v, want a stored-report canary that replaces nothing",
			row.Name, row.Canary, row.StoredReport, row.ReplacesHermes)
	}
	if row.Spec.ProfileRef.Name != "helpers" || row.Spec.Script != "upgrade-readiness-watch" || row.Spec.Prompt != "" || row.Spec.Schedule != "40 10 * * *" {
		t.Fatalf("row spec %+v, want the helpers profile's upgrade-readiness-watch script at 10:40 with no prompt", row.Spec)
	}
	if row.Spec.ActiveDeadlineSeconds != nil || len(row.Spec.Parameters) != 0 {
		t.Fatalf("row deadline %v, parameters %v: it sets neither", row.Spec.ActiveDeadlineSeconds, row.Spec.Parameters)
	}
	spec, _ := desiredBuiltinSpec(agent, row, nil)
	if spec.Parameters[builtinDryRunParameter] != "true" || spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("rendered parameters %v, delivery %s: a canary runs dry and delivers locally", spec.Parameters, spec.Delivery.Mode)
	}
	found := false
	for _, r := range builtinSchedules(agent) {
		found = found || r.Name == row.Name
	}
	if !found {
		t.Fatal("the built-in table has no upgrade-readiness-watch canary row")
	}
}

// The row's script is the chart helpers profile's entry, at the path the
// helpers script-paths admission policy pins: a row naming a script the
// profile doesn't carry would fail every run.
func TestUpgradeReadinessWatchScriptIsTheProfilesEntry(t *testing.T) {
	root := filepath.Join("..", "..", "..", "charts", "kube-agents", "templates")
	profiles, err := os.ReadFile(filepath.Join(root, "profiles.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	policy, err := os.ReadFile(filepath.Join(root, "helpers-script-paths-admission-policy.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	const path = "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"
	if !strings.Contains(string(profiles), "- name: "+upgradeReadinessWatchScript+"\n      path: "+path+"\n") {
		t.Fatalf("charts/kube-agents/templates/profiles.yaml has no helpers entry %s at %s", upgradeReadinessWatchScript, path)
	}
	if !strings.Contains(string(policy), "'"+upgradeReadinessWatchScript+"': '"+path+"'") {
		t.Fatalf("the helpers script-paths policy doesn't pin %s to %s", upgradeReadinessWatchScript, path)
	}
}

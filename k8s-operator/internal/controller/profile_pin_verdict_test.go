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
	"encoding/json"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// pinDocEdit is pinDoc's helpers entry with edit applied to its fields.
func pinDocEdit(t *testing.T, admissionPolicy bool, paths map[string]string, edit func(map[string]any)) map[string]json.RawMessage {
	t.Helper()
	d := pinDoc(t, admissionPolicy, paths)
	var e map[string]any
	if err := json.Unmarshal(d[helpersProfileName], &e); err != nil {
		t.Fatal(err)
	}
	edit(e)
	raw, err := json.Marshal(e)
	if err != nil {
		t.Fatal(err)
	}
	d[helpersProfileName] = raw
	return d
}

// profilePinVerdict is pinVerdict's steps for the profile as a whole: the document, the
// checks and the profile decide, with no row, so no row's script or requirement counts,
// and whether the chart ships the profile doesn't either.
func TestProfilePinVerdictTable(t *testing.T) {
	paths := map[string]string{saRoleWatchScript: testSARoleWatchPath, upgradeReadinessWatchScriptForTest: "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"}
	edited := func(edit func(*agentv1alpha1.AgentProfile)) *agentv1alpha1.AgentProfile {
		p := passingHelpersProfile("ns")
		edit(p)
		return p
	}
	for _, c := range []struct {
		name    string
		doc     map[string]json.RawMessage
		profile *agentv1alpha1.AgentProfile
		pass    bool
		names   []string
	}{
		{"the chart's profile passes", pinDoc(t, true, paths), passingHelpersProfile("ns"), true, nil},
		{"a hand-made profile the chart doesn't ship passes", pinDocEdit(t, true, paths, func(e map[string]any) { e["profileShips"] = false }), passingHelpersProfile("ns"), true, nil},
		{"a pinned script it doesn't list is no failure", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = p.Spec.Scripts[:1]
		}), true, nil},
		{"a script with no pinned name is no failure", pinDoc(t, true, map[string]string{}), passingHelpersProfile("ns"), true, nil},
		{"no admission policy", pinDoc(t, false, paths), passingHelpersProfile("ns"), false, []string{"no-admission-policy"}},
		{"a pinned script repointed", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = append(p.Spec.Scripts, agentv1alpha1.AgentProfileScript{Name: upgradeReadinessWatchScriptForTest, Path: "/opt/kube-agents/scripts/fleet-audit/collect.py"})
		}), false, []string{"scriptPaths." + upgradeReadinessWatchScriptForTest + ": its path is"}},
		{"scriptsOnly off", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = false }), false, []string{"scriptsOnly"}},
		{"a tool added", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
		}), false, []string{"tools:"}},
		{"a harness image outside the repository", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image = "registry.example/elsewhere:1"
		}), false, []string{"images.harness"}},
		{"a persona image outside the repository", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Persona.Image = "registry.example/elsewhere:1"
		}), false, []string{"images.persona"}},
		{"an empty document", map[string]json.RawMessage{}, passingHelpersProfile("ns"), false, []string{"no pins configured for profile helpers"}},
		{"a null entry", map[string]json.RawMessage{helpersProfileName: json.RawMessage("null")}, passingHelpersProfile("ns"), false, []string{"no pins configured for profile helpers"}},
		{"a malformed entry", map[string]json.RawMessage{helpersProfileName: json.RawMessage(`{"admissionPolicy":true}`)}, passingHelpersProfile("ns"), false, []string{"the pins for profile helpers are malformed"}},
		{"a profile the operator can't check", map[string]json.RawMessage{"other": json.RawMessage(`{}`)}, edited(func(p *agentv1alpha1.AgentProfile) { p.Name = "other" }), false, []string{"the operator has no pin checks for profile other"}},
		// An older chart's entry (no scriptBus or scriptBusAllowed): a row withholds silently,
		// but the profile as a whole fails closed and says so, naming what the entry lacks.
		{"an older chart's entry, with neither bus list", pinDocEdit(t, true, paths, func(e map[string]any) {
			delete(e, "scriptBus")
			delete(e, "scriptBusAllowed")
		}), passingHelpersProfile("ns"), false, []string{"the pin document is from an older chart: helpers lacks scriptBus and scriptBusAllowed; apply the chart that matches this operator"}},
		{"an older chart's entry, with no scriptBusAllowed", pinDocEdit(t, true, paths, func(e map[string]any) { delete(e, "scriptBusAllowed") }),
			passingHelpersProfile("ns"), false, []string{"the pin document is from an older chart: helpers lacks scriptBusAllowed"}},
		{"an older chart's entry with no admission policy stays loud about the policy", pinDocEdit(t, false, paths, func(e map[string]any) {
			delete(e, "scriptBus")
			delete(e, "scriptBusAllowed")
		}), passingHelpersProfile("ns"), false, []string{"no-admission-policy"}},
		{"bus on a script the chart doesn't allow", pinDoc(t, true, paths), edited(func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts[0].Bus = true }),
			false, []string{"scripts." + feedbackPromptScript + ".bus"}},
		{"an unknown key beside the entry", func() map[string]json.RawMessage {
			d := pinDoc(t, true, paths)
			d["a-profile-from-a-later-release"] = json.RawMessage(`{"anything":[1,2,3]}`)
			return d
		}(), passingHelpersProfile("ns"), true, nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			pass, failed := profilePinVerdict(c.doc, c.profile)
			if pass != c.pass {
				t.Fatalf("pass = %v, failed = %q, want %v", pass, failed, c.pass)
			}
			joined := strings.Join(failed, "; ")
			for _, n := range c.names {
				if !strings.Contains(joined, n) {
					t.Errorf("failures %q don't name %q", failed, n)
				}
			}
		})
	}
}

// upgradeReadinessWatchScriptForTest is the helpers profile's second pinned script.
const upgradeReadinessWatchScriptForTest = "upgrade-readiness-watch"

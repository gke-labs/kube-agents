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
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// testUpgradeReadinessWatchPath is the script's pinned path, as the chart's pin document
// carries it (kube-agents.helpersScriptPaths).
const testUpgradeReadinessWatchPath = "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"

// withUpgradeReadinessWatchPins sets the chart's pin document with the helpers entry pinning
// sa-role-watch's and upgrade-readiness-watch's paths, as the chart renders it.
func withUpgradeReadinessWatchPins(t *testing.T) {
	t.Helper()
	entry := map[string]any{
		"admissionPolicy": true,
		"profileShips":    true,
		"images":          map[string]string{"harness": saRoleWatchTestWorkerRepo, "persona": saRoleWatchTestPersonaRepo},
		"scriptsOnly":     true,
		"tools":           "none",
		"scriptPaths":     map[string]string{saRoleWatchScript: testSARoleWatchPath, upgradeReadinessWatchScript: testUpgradeReadinessWatchPath},
	}
	raw, err := json.Marshal(map[string]any{helpersProfileName: entry})
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(profilePinsEnv, string(raw))
}

// upgradeReadinessWatchProfile is the chart's helpers profile, which carries the script's
// entry, passing every pin.
func upgradeReadinessWatchProfile(namespace string) *agentv1alpha1.AgentProfile {
	return passingHelpersProfile(namespace)
}

// watchEntry is the profile's upgrade-readiness-watch entry.
func watchEntry(t *testing.T, p *agentv1alpha1.AgentProfile) *agentv1alpha1.AgentProfileScript {
	t.Helper()
	for i := range p.Spec.Scripts {
		if p.Spec.Scripts[i].Name == upgradeReadinessWatchScript {
			return &p.Spec.Scripts[i]
		}
	}
	t.Fatal("the profile has no upgrade-readiness-watch entry")
	return nil
}

// upgradeReadinessWatchOnly is a table of the upgrade-readiness-watch canary row alone.
func upgradeReadinessWatchOnly(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	return []builtinSchedule{upgradeReadinessWatchRow(agent)}
}

func renderedUpgradeReadinessWatch(t *testing.T, c client.Client) *agentv1alpha1.AgentSchedule {
	t.Helper()
	return scheduleIn(t, c, builtinTestNS, upgradeReadinessWatchCanaryName)
}

// The row is in the table and pin-gated, and renders on a pinned profile with its
// management project carried as a parameter.
func TestUpgradeReadinessWatchRendersOnAPinnedProfile(t *testing.T) {
	withUpgradeReadinessWatchPins(t)
	agent := saRoleWatchTestAgent()
	rows := builtinSchedules(agent)
	i := slices.IndexFunc(rows, func(r builtinSchedule) bool { return r.Name == upgradeReadinessWatchCanaryName })
	if i < 0 || !rows[i].PinGate {
		t.Fatalf("shipped rows %v: want the upgrade-readiness-watch row, pin-gated", builtinScheduleNames(rows))
	}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, upgradeReadinessWatchProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	sched := renderedUpgradeReadinessWatch(t, c)
	if sched == nil {
		t.Fatal("upgrade-readiness-watch-canary wasn't rendered on a pinned helpers profile")
	}
	if !ownedBuiltinSchedule(sched, agent) {
		t.Fatalf("the schedule doesn't carry the operator's marks: %+v", sched.ObjectMeta)
	}
	s := sched.Spec
	if s.Script != upgradeReadinessWatchScript || s.ProfileRef.Name != helpersProfileName || s.Schedule != upgradeReadinessWatchCanarySchedule || s.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("schedule spec %+v", s)
	}
	if s.Parameters[builtinDryRunParameter] != "true" || s.Parameters["management_project"] != saRoleWatchTestProject {
		t.Fatalf("parameters %v: a canary runs dry, with the management project", s.Parameters)
	}
	if cond != nil && strings.Contains(cond.Message, upgradeReadinessWatchCanaryName) {
		t.Fatalf("condition %+v names the rendered row", cond)
	}
}

// With no management project the broker's projects route can only fail, so the row is
// withheld with a condition that says so, as sa-role-watch-canary is.
func TestUpgradeReadinessWatchIsWithheldWithoutAManagementProject(t *testing.T) {
	withUpgradeReadinessWatchPins(t)
	agent := builtinTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, upgradeReadinessWatchProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, upgradeReadinessWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if renderedUpgradeReadinessWatch(t, c) != nil {
		t.Fatal("the row was rendered with no management project")
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, upgradeReadinessWatchCanaryName+" is not rendered") || !strings.Contains(cond.Message, "no management project") {
		t.Fatalf("condition %+v, want the row withheld for its missing management project", cond)
	}
}

// Each failed pin of the row's entry, and a profile-wide pin, withholds the row with the
// condition naming the row and that pin; a failure of sa-role-watch's entry alone leaves this
// row rendered, and the other way round.
func TestUpgradeReadinessWatchIsWithheldOnEachFailedPin(t *testing.T) {
	withUpgradeReadinessWatchPins(t)
	pin := "scriptPaths." + upgradeReadinessWatchScript + ":"
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentProfile)
		pin    string
		says   string
	}{
		{"path repointed", func(p *agentv1alpha1.AgentProfile) {
			watchEntry(t, p).Path = "/opt/kube-agents/scripts/helpers/other.py"
		}, pin, `"/opt/kube-agents/scripts/helpers/other.py"`},
		{"path at sa-role-watch's", func(p *agentv1alpha1.AgentProfile) { watchEntry(t, p).Path = testSARoleWatchPath }, pin, testSARoleWatchPath},
		{"no entry", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = slices.DeleteFunc(p.Spec.Scripts, func(s agentv1alpha1.AgentProfileScript) bool { return s.Name == upgradeReadinessWatchScript })
		}, pin, "no upgrade-readiness-watch entry"},
		{"scriptsOnly off", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = false }, "scriptsOnly:", "isn't true"},
		{"persona elsewhere", func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = "example.com/evil/persona-helpers:1" }, "images.persona:", "example.com/evil/persona-helpers:1"},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			profile := upgradeReadinessWatchProfile(agent.Namespace)
			c.mutate(profile)
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(cl, upgradeReadinessWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if renderedUpgradeReadinessWatch(t, cl) != nil {
				t.Fatal("the row was rendered on a profile that fails a pin")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld {
				t.Fatalf("condition %+v, want reason %s", cond, builtinSchedulesReasonWithheld)
			}
			if !strings.Contains(cond.Message, upgradeReadinessWatchCanaryName+" is not rendered") || !strings.Contains(cond.Message, c.pin) || !strings.Contains(cond.Message, c.says) {
				t.Fatalf("message %q doesn't name the row, %s and %s", cond.Message, c.pin, c.says)
			}
		})
	}
	t.Run("each entry's path is its own row's", func(t *testing.T) {
		agent := builtinTestAgent()
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: saRoleWatchTestProject, Location: "us-central1"}
		saOff := upgradeReadinessWatchProfile(agent.Namespace)
		for i := range saOff.Spec.Scripts {
			if saOff.Spec.Scripts[i].Name == saRoleWatchScript {
				saOff.Spec.Scripts[i].Path = "/opt/kube-agents/scripts/helpers/other.py"
			}
		}
		cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, saOff).Build()
		if _, _, err := saRoleWatchReconciler(cl, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
		if renderedUpgradeReadinessWatch(t, cl) == nil || renderedSARoleWatch(t, cl) != nil {
			t.Fatal("a repointed sa-role-watch entry should withhold sa-role-watch-canary alone")
		}
		watchOff := upgradeReadinessWatchProfile(agent.Namespace)
		watchEntry(t, watchOff).Path = "/opt/kube-agents/scripts/helpers/other.py"
		cl = fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, watchOff).Build()
		if _, _, err := saRoleWatchReconciler(cl, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
		if renderedUpgradeReadinessWatch(t, cl) != nil || renderedSARoleWatch(t, cl) == nil {
			t.Fatal("a repointed upgrade-readiness-watch entry should withhold upgrade-readiness-watch-canary alone")
		}
	})
}

// No row without the profile, outside the release namespace, or without the pin document,
// and nothing is said in any of those cases.
func TestUpgradeReadinessWatchIsSilentlyWithheldWhereThePinCannotHold(t *testing.T) {
	for name, c := range map[string]struct {
		pins      bool
		namespace string
		profile   bool
	}{
		"no profile":        {pins: true, namespace: builtinTestNS},
		"another namespace": {pins: true, namespace: "team-a", profile: true},
		"no pin document":   {namespace: builtinTestNS, profile: true},
	} {
		t.Run(name, func(t *testing.T) {
			if c.pins {
				withUpgradeReadinessWatchPins(t)
			} else {
				t.Setenv(profilePinsEnv, "")
			}
			agent := saRoleWatchTestAgent()
			agent.Namespace = c.namespace
			objs := []client.Object{agent}
			if c.profile {
				objs = append(objs, upgradeReadinessWatchProfile(c.namespace))
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			cond, _, err := saRoleWatchReconciler(cl, upgradeReadinessWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil || cond != nil {
				t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
			}
			if scheduleIn(t, cl, c.namespace, upgradeReadinessWatchCanaryName) != nil {
				t.Fatal("the row was rendered where its pin can't hold")
			}
		})
	}
}

// A rendered row whose profile then fails the row's pin is deleted by the step at the top
// of the pass, and the step leaves sa-role-watch-canary, which still passes.
func TestUpgradeReadinessWatchIsWithdrawnAtTheTopOfThePass(t *testing.T) {
	withUpgradeReadinessWatchPins(t)
	agent := builtinTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: saRoleWatchTestProject, Location: "us-central1"}
	profile := upgradeReadinessWatchProfile(agent.Namespace)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if renderedUpgradeReadinessWatch(t, c) == nil || renderedSARoleWatch(t, c) == nil {
		t.Fatal("setup: both pinned rows should render")
	}
	var live agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(profile), &live); err != nil {
		t.Fatal(err)
	}
	watchEntry(t, &live).Path = "/tmp/watch.py"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %v after a clean withdraw", d)
	}
	if renderedUpgradeReadinessWatch(t, c) != nil {
		t.Fatal("the withdraw left an upgrade-readiness-watch row whose entry fails its pin")
	}
	if renderedSARoleWatch(t, c) == nil {
		t.Fatal("the withdraw took sa-role-watch-canary, which still passes")
	}
}

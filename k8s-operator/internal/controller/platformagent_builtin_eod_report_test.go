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
	"maps"
	"slices"
	"strings"
	"testing"

	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	eodReportTestCluster = "prod-east"
	// testEodReportPath is the recap script's pinned path, as the chart's pin document
	// carries it (kube-agents.helpersScriptPaths).
	testEodReportPath = "/opt/kube-agents/scripts/helpers/eod_report_generator.py"
)

// withEodReportPins sets the chart's pin document with the helpers entry pinning both
// gated helpers scripts and no script required or allowed on the bus, as the chart renders it.
func withEodReportPins(t *testing.T) {
	t.Helper()
	entry := map[string]any{
		"admissionPolicy":  true,
		"profileShips":     true,
		"images":           map[string]string{"harness": saRoleWatchTestWorkerRepo, "persona": saRoleWatchTestPersonaRepo},
		"scriptsOnly":      true,
		"tools":            "none",
		"scriptPaths":      map[string]string{saRoleWatchScript: testSARoleWatchPath, eodReportScript: testEodReportPath},
		"scriptBus":        []string{},
		"scriptBusAllowed": []string{},
	}
	raw, err := json.Marshal(map[string]any{helpersProfileName: entry})
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(profilePinsEnv, string(raw))
}

// withFindingsListener has the operator see the findings listener rendered, for the test.
func withFindingsListener(t *testing.T) {
	t.Helper()
	prev := findingsListenerRenderedStub
	findingsListenerRenderedStub = func() bool { return true }
	t.Cleanup(func() { findingsListenerRenderedStub = prev })
}

// eodHelpersProfile is the chart's helpers profile, with the recap's entry, passing every pin.
func eodHelpersProfile(namespace string) *agentv1alpha1.AgentProfile {
	p := passingHelpersProfile(namespace)
	p.Spec.Scripts = append(p.Spec.Scripts, agentv1alpha1.AgentProfileScript{Name: eodReportScript, Path: testEodReportPath})
	return p
}

// recapEntry is the profile's recap entry.
func recapEntry(t *testing.T, p *agentv1alpha1.AgentProfile) *agentv1alpha1.AgentProfileScript {
	t.Helper()
	for i := range p.Spec.Scripts {
		if p.Spec.Scripts[i].Name == eodReportScript {
			return &p.Spec.Scripts[i]
		}
	}
	t.Fatal("no recap entry")
	return nil
}

// eodReportTestAgent is a PlatformAgent whose harness names its cluster, on GKE, with a
// management project so sa-role-watch-canary renders beside it.
func eodReportTestAgent() *agentv1alpha1.PlatformAgent {
	agent := builtinTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: saRoleWatchTestProject, Location: "us-central1", ClusterName: eodReportTestCluster}
	return agent
}

// eodReportOnly is a table of the weekday recap's row alone.
func eodReportOnly(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	return []builtinSchedule{eodReportRow(agent)}
}

func renderedEodReport(t *testing.T, c client.Client) *agentv1alpha1.AgentSchedule {
	t.Helper()
	return scheduleIn(t, c, builtinTestNS, eodReportCanaryName)
}

// ownedEodReportSchedule is eod-event-watcher-daily-report-canary as an earlier pass
// rendered it.
func ownedEodReportSchedule(t *testing.T, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentSchedule {
	t.Helper()
	row := eodReportRow(agent)
	spec, applied := desiredBuiltinSpec(agent, row, nil)
	sched := &agentv1alpha1.AgentSchedule{Spec: spec}
	sched.Name, sched.Namespace = row.Name, agent.Namespace
	sched.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}
	setBuiltinAnnotations(row, sched, applied)
	if err := controllerutil.SetControllerReference(agent, sched, setupScheme()); err != nil {
		t.Fatal(err)
	}
	return sched
}

// The stub that stands in for #10067's findingsListenerRendered says false: nothing in this
// release can tell the listener renders, so the row must stay out of the table until the real
// signal replaces it. A default that says true would render the row where no listener answers.
func TestTheFindingsListenerStubSaysFalse(t *testing.T) {
	if findingsListenerRenderedStub() {
		t.Fatal("findingsListenerRenderedStub says true by default: it would put the recap's row in every table")
	}
	if rows := eodReportRows(eodReportTestAgent()); rows != nil {
		t.Fatalf("eodReportRows = %v by default, want none", builtinScheduleNames(rows))
	}
}

// The canary runs the helpers profile's weekday recap script at the Hermes job's time, in
// shadow: as a canary it runs dry and delivers locally, so it posts nothing and records its
// recap only on its own report-store stream, marked shadow; it passes the cluster the Hermes job titles the recap with. It is pin-gated, on
// the retired list, and has no requirement of its own.
func TestEodReportCanaryRow(t *testing.T) {
	agent := eodReportTestAgent()
	row := eodReportRow(agent)
	if row.Name != "eod-event-watcher-daily-report-canary" || !row.Canary || !row.PinGate || row.StoredReport || row.RunNowOnly || row.ReplacesHermes || len(row.WriteCeiling) != 0 {
		t.Fatalf("row %+v, want eod-event-watcher-daily-report-canary, a gated canary with no write ceiling that replaces nothing", row)
	}
	if row.Spec.ProfileRef.Name != "helpers" || row.Spec.Script != "eod-event-watcher-daily-report" || row.Spec.Prompt != "" || row.Spec.Schedule != "0 21 * * 1-5" {
		t.Fatalf("row spec %+v, want the helpers profile's recap script at 21:00 UTC on weekdays with no prompt", row.Spec)
	}
	if row.Spec.Delivery.SilentWhenClean {
		t.Fatal("the row sets silentWhenClean: the recap says a quiet day was quiet")
	}
	want := map[string]string{"cluster_name": eodReportTestCluster}
	if !maps.Equal(row.Spec.Parameters, want) {
		t.Fatalf("parameters %v, want %v", row.Spec.Parameters, want)
	}
	if !slices.Contains(pinGateRetiredRows, row.Name) {
		t.Fatalf("%s isn't on pinGateRetiredRows: a row rendered while the listener did would stay once it doesn't", row.Name)
	}
	if _, ok := pinRowRequirements[row.Name]; ok {
		t.Fatalf("%s has a pinRowRequirements entry; it needs nothing of the PlatformAgent", row.Name)
	}
	spec, _ := desiredBuiltinSpec(agent, row, nil)
	if spec.Parameters[builtinDryRunParameter] != "true" || spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("rendered parameters %v, delivery %+v: a canary runs dry and delivers locally", spec.Parameters, spec.Delivery)
	}
	// An override can't make it post: delivery stays local whatever the row or override says.
	posting := row
	posting.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryChat
	if spec, _ := desiredBuiltinSpec(agent, posting, nil); spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("a canary row asking for chat rendered delivery %+v", spec.Delivery)
	}
}

// The cluster_name parameter is the GKE_CLUSTER_NAME the Hermes job reads: the harness's
// cluster name, left off with no harness, no name, or a kind harness.
func TestEodReportParameters(t *testing.T) {
	for name, c := range map[string]struct {
		harness *agentv1alpha1.HarnessSpec
		want    map[string]string
	}{
		"gke":     {&agentv1alpha1.HarnessSpec{Location: "us-central1", ClusterName: "c1"}, map[string]string{"cluster_name": "c1"}},
		"no zone": {&agentv1alpha1.HarnessSpec{ClusterName: "c1"}, map[string]string{"cluster_name": "c1"}},
		"no name": {&agentv1alpha1.HarnessSpec{ProjectID: "p"}, nil},
		"kind":    {&agentv1alpha1.HarnessSpec{Location: kindLocation, ClusterName: "kind-dev"}, nil},
		"none":    {nil, nil},
	} {
		t.Run(name, func(t *testing.T) {
			agent := builtinTestAgent()
			agent.Spec.Harness = c.harness
			if got := eodReportParameters(agent); !maps.Equal(got, c.want) {
				t.Fatalf("parameters %v, want %v", got, c.want)
			}
		})
	}
}

// Where the findings listener doesn't render, the row is left out of the table: not rendered,
// not withheld, and nothing said, on a profile that passes its pins and on one that fails
// the recap's. A schedule an earlier pass rendered is withdrawn at the top of the pass, as a
// row that has left the table.
func TestEodReportIsLeftOutWithoutTheListener(t *testing.T) {
	withEodReportPins(t)
	agent := eodReportTestAgent()
	if slices.ContainsFunc(builtinSchedules(agent), func(r builtinSchedule) bool { return r.Name == eodReportCanaryName }) {
		t.Fatal("the shipped table has the recap's row with no findings listener")
	}
	failing := eodHelpersProfile(agent.Namespace)
	recapEntry(t, failing).Path = "/opt/kube-agents/scripts/helpers/other.py"
	for name, profile := range map[string]*agentv1alpha1.AgentProfile{
		"pinned profile":            eodHelpersProfile(agent.Namespace),
		"recap entry fails its pin": failing,
	} {
		t.Run(name, func(t *testing.T) {
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(c, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if cond != nil {
				t.Fatalf("condition %+v, want none: the row isn't in the table", cond)
			}
			if renderedEodReport(t, c) != nil {
				t.Fatal("the recap's row rendered with no findings listener")
			}
			if renderedSARoleWatch(t, c) == nil {
				t.Fatal("sa-role-watch-canary didn't render beside it")
			}
		})
	}
	t.Run("an earlier row is withdrawn", func(t *testing.T) {
		c := fake.NewClientBuilder().WithScheme(setupScheme()).
			WithObjects(agent, eodHelpersProfile(agent.Namespace), ownedEodReportSchedule(t, agent)).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
		if d := saRoleWatchReconciler(c, builtinSchedules).withdrawPinGateRows(context.Background(), agent); d != 0 {
			t.Fatalf("requeue %v after a clean withdraw", d)
		}
		if renderedEodReport(t, c) != nil {
			t.Fatal("the withdraw left a recap row that has left the table")
		}
	})
}

// Where the findings listener renders, the row is in the table, still pin-gated: it renders on
// a profile that passes the recap's pins (it needs no management project, so it renders where
// sa-role-watch-canary is withheld for want of one), and is withheld, named, on one that fails.
func TestEodReportRendersWithTheListener(t *testing.T) {
	withEodReportPins(t)
	withFindingsListener(t)
	agent := eodReportTestAgent()
	agent.Spec.Harness.ProjectID = ""
	rows := builtinSchedules(agent)
	i := slices.IndexFunc(rows, func(r builtinSchedule) bool { return r.Name == eodReportCanaryName })
	if i < 0 || !rows[i].PinGate {
		t.Fatalf("shipped rows %v: want the recap's row, pin-gated", builtinScheduleNames(rows))
	}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, eodHelpersProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	sched := renderedEodReport(t, c)
	if sched == nil {
		t.Fatal("eod-event-watcher-daily-report-canary wasn't rendered on a pinned helpers profile")
	}
	if !ownedBuiltinSchedule(sched, agent) {
		t.Fatalf("the schedule doesn't carry the operator's marks: %+v", sched.ObjectMeta)
	}
	s := sched.Spec
	if s.Script != eodReportScript || s.ProfileRef.Name != helpersProfileName || s.Schedule != eodReportSchedule || s.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("schedule spec %+v", s)
	}
	want := map[string]string{"cluster_name": eodReportTestCluster, "dry_run": "true"}
	if !maps.Equal(s.Parameters, want) {
		t.Fatalf("parameters %v, want %v", s.Parameters, want)
	}
	if renderedSARoleWatch(t, c) != nil {
		t.Fatal("sa-role-watch-canary rendered with no management project")
	}
	if cond == nil || strings.Contains(cond.Message, eodReportCanaryName) || !strings.Contains(cond.Message, saRoleWatchCanaryName) {
		t.Fatalf("condition %+v, want sa-role-watch-canary's reason alone", cond)
	}
}

// With the listener, each failed pin of the recap's entry, and a profile-wide pin, withholds
// the row with the condition naming the row and that pin; a failure of sa-role-watch's entry
// alone leaves the recap's row rendered, and the other way round.
func TestEodReportIsWithheldOnEachFailedPin(t *testing.T) {
	withEodReportPins(t)
	withFindingsListener(t)
	pin := "scriptPaths." + eodReportScript + ":"
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentProfile)
		pin    string
		says   string
	}{
		{"path repointed", func(p *agentv1alpha1.AgentProfile) {
			recapEntry(t, p).Path = "/opt/kube-agents/scripts/helpers/other.py"
		}, pin, `"/opt/kube-agents/scripts/helpers/other.py"`},
		{"path at sa-role-watch's", func(p *agentv1alpha1.AgentProfile) { recapEntry(t, p).Path = testSARoleWatchPath }, pin, testSARoleWatchPath},
		{"no entry", func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = p.Spec.Scripts[:2] }, pin, "no eod-event-watcher-daily-report entry"},
		{"scriptsOnly off", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = false }, "scriptsOnly:", "isn't true"},
		{"persona elsewhere", func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = "example.com/evil/persona-helpers:1" }, "images.persona:", "example.com/evil/persona-helpers:1"},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := eodReportTestAgent()
			profile := eodHelpersProfile(agent.Namespace)
			c.mutate(profile)
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(cl, eodReportOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if renderedEodReport(t, cl) != nil {
				t.Fatal("the row was rendered on a profile that fails a pin")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld {
				t.Fatalf("condition %+v, want reason %s", cond, builtinSchedulesReasonWithheld)
			}
			if !strings.Contains(cond.Message, eodReportCanaryName+" is not rendered") || !strings.Contains(cond.Message, c.pin) || !strings.Contains(cond.Message, c.says) {
				t.Fatalf("message %q doesn't name the row, %s and %s", cond.Message, c.pin, c.says)
			}
		})
	}
	t.Run("each entry's path is its own row's", func(t *testing.T) {
		agent := eodReportTestAgent()
		saOff := eodHelpersProfile(agent.Namespace)
		saOff.Spec.Scripts[1].Path = "/opt/kube-agents/scripts/helpers/other.py"
		cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, saOff).Build()
		if _, _, err := saRoleWatchReconciler(cl, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
		if renderedEodReport(t, cl) == nil || renderedSARoleWatch(t, cl) != nil {
			t.Fatal("a repointed sa-role-watch entry should withhold sa-role-watch-canary alone")
		}
		recapOff := eodHelpersProfile(agent.Namespace)
		recapEntry(t, recapOff).Path = "/opt/kube-agents/scripts/helpers/other.py"
		cl = fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, recapOff).Build()
		if _, _, err := saRoleWatchReconciler(cl, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
		if renderedEodReport(t, cl) != nil || renderedSARoleWatch(t, cl) == nil {
			t.Fatal("a repointed recap entry should withhold eod-event-watcher-daily-report-canary alone")
		}
	})
}

// With the listener, no row without the profile, outside the release namespace, or without
// the pin document, and nothing is said in any of those cases.
func TestEodReportIsSilentlyWithheldWhereThePinCannotHold(t *testing.T) {
	withFindingsListener(t)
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
				withEodReportPins(t)
			} else {
				t.Setenv(profilePinsEnv, "")
			}
			agent := eodReportTestAgent()
			agent.Namespace = c.namespace
			objs := []client.Object{agent}
			if c.profile {
				objs = append(objs, eodHelpersProfile(c.namespace))
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			cond, _, err := saRoleWatchReconciler(cl, eodReportOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil || cond != nil {
				t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
			}
			if scheduleIn(t, cl, c.namespace, eodReportCanaryName) != nil {
				t.Fatal("the row was rendered where its pin can't hold")
			}
		})
	}
}

// With the listener, a rendered row whose profile then fails the recap's pin is deleted by
// the step at the top of the pass, and the step leaves sa-role-watch-canary, which still
// passes.
func TestEodReportIsWithdrawnAtTheTopOfThePass(t *testing.T) {
	withEodReportPins(t)
	withFindingsListener(t)
	agent := eodReportTestAgent()
	profile := eodHelpersProfile(agent.Namespace)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if renderedEodReport(t, c) == nil || renderedSARoleWatch(t, c) == nil {
		t.Fatal("setup: both pinned rows should render")
	}
	var live agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(profile), &live); err != nil {
		t.Fatal(err)
	}
	recapEntry(t, &live).Path = "/tmp/recap.py"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %v after a clean withdraw", d)
	}
	if renderedEodReport(t, c) != nil {
		t.Fatal("the withdraw left a recap row whose entry fails its pin")
	}
	if renderedSARoleWatch(t, c) == nil {
		t.Fatal("the withdraw took sa-role-watch-canary, which still passes")
	}
}

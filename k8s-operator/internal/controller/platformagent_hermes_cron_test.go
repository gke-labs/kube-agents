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
	"context"
	"encoding/json"
	"os"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func rosterIDs(t *testing.T, path string) []string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var roster struct {
		Jobs []struct {
			ID string `json:"id"`
		} `json:"jobs"`
	}
	if err := json.Unmarshal(raw, &roster); err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, j := range roster.Jobs {
		ids = append(ids, j.ID)
	}
	return ids
}

// Every job the image's two Hermes cron rosters ship has exactly one gate, and
// every gate names a shipped job, so a roster edit fails here until the table
// says how that job leaves Hermes cron.
func TestHermesCronGatesCoverTheRosters(t *testing.T) {
	shipped := append(rosterIDs(t, "../../../agents/platform/cron/jobs.json"), rosterIDs(t, "../../../agents/chat/defaults/cron/jobs.json")...)
	slices.Sort(shipped)
	if !slices.Equal(shipped, hermesCronShippedRoster) {
		t.Fatalf("hermesCronGates is out of step with the rosters:\n got %v\nwant %v", hermesCronShippedRoster, shipped)
	}
	for id, g := range hermesCronGates {
		if g.replaced == (g.retiresWith != "") {
			t.Errorf("%s: a gate is either replaced or retires with an issue, not both or neither", id)
		}
	}
}

// In this release no Hermes cron job has a live replacement, and the
// migration isn't in, so Off is refused and names them.
func TestHermesCronGatesAreUnmetInThisRelease(t *testing.T) {
	unmet := hermesCronUnmetInRelease(builtinSchedules(a2aTestAgent()), hermesCronShippedRoster)
	for _, want := range []string{"compliance-audit", "post-merge-check", "oobe", "profile-cron-tick (retires with #5625)", hermesCronMigrationPrerequisite} {
		if !slices.Contains(unmet, want) {
			t.Errorf("unmet gates lack %q: %v", want, unmet)
		}
	}
	// A canary isn't live.
	if slices.Contains(unmet, "compliance-audit-canary") {
		t.Errorf("a canary row was read as a roster job: %v", unmet)
	}
}

// ownedBuiltin is name as the operator's own built-in AgentSchedule for agent.
func ownedBuiltin(agent *agentv1alpha1.PlatformAgent, name, profile string, suspend bool) *agentv1alpha1.AgentSchedule {
	return &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: name, Namespace: agent.Namespace,
			Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
			OwnerReferences: []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
				Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: profile}, Schedule: "0 6 * * *", Suspend: suspend},
	}
}

func liveRow(name string) builtinSchedule {
	return builtinSchedule{Name: name, Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Schedule: "0 6 * * *"}}
}

func TestHermesCronYieldAndDecide(t *testing.T) {
	rows := []builtinSchedule{liveRow("compliance-audit"), liveRow("stall-watch"), {Name: "ai-security-audit" + builtinCanarySuffix, Canary: true}}
	owner := hermesCronAgent("", 0)
	rows = append(rows, liveRow("post-merge-check"))
	scheds := map[string]*agentv1alpha1.AgentSchedule{
		"compliance-audit": ownedBuiltin(owner, "compliance-audit", "fleet-audit", false),
		"stall-watch":      ownedBuiltin(owner, "stall-watch", "helpers", true),
		// A schedule someone else made at a built-in's name never silences
		// the Hermes cron job.
		"post-merge-check": {ObjectMeta: metav1.ObjectMeta{Name: "post-merge-check", Namespace: owner.Namespace}},
	}
	yield, lost := hermesCronYield(owner, rows, scheds)
	if !slices.Equal(yield, []string{"compliance-audit"}) || !slices.Equal(lost, []string{"post-merge-check", "stall-watch"}) {
		t.Fatalf("yield %v lost %v", yield, lost)
	}
	for _, tc := range []struct {
		name                  string
		was                   bool
		unmet, missing, lostL []string
		reason                string
		inEffect              bool
		contains              string
	}{
		{"unmet release", false, []string{"oobe"}, nil, nil, reasonHermesCronGatesUnmet, false, "oobe"},
		{"install missing", false, nil, []string{"the built-in AgentSchedule x"}, nil, reasonHermesCronInstallNotReady, false, "the built-in AgentSchedule x"},
		{"all met", false, nil, nil, nil, reasonHermesCronOff, true, "1 jobs"},
		{"sticky through unmet", true, []string{"oobe"}, []string{"y"}, nil, reasonHermesCronOff, true, "1 jobs"},
		{"replacement lost", true, nil, nil, []string{"stall-watch"}, reasonHermesCronReplacementLost, true, "stall-watch"},
	} {
		v := decideHermesCron(tc.was, tc.unmet, tc.missing, yield, tc.lostL)
		if v.reason != tc.reason || v.inEffect != tc.inEffect || !strings.Contains(v.message, tc.contains) {
			t.Errorf("%s: verdict %+v", tc.name, v)
		}
	}
}

// The env, the volume and the mount render only while Off is in effect.
func TestHermesCronRendersOnlyInEffect(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"unset":          a2aTestAgent(),
		"Off, not yet":   hermesCronAgent(hermesCronOff, 0),
		"On after Off":   hermesCronAgent("On", 4),
		"Off, in effect": hermesCronAgent(hermesCronOff, 4),
	} {
		want := name == "Off, in effect"
		if got := hermesCronEnv(agent) != nil; got != want {
			t.Errorf("%s: env %v, want %v", name, got, want)
		}
		if got := hermesCronVolumes(agent) != nil && hermesCronMounts(agent) != nil; got != want {
			t.Errorf("%s: volume and mount %v, want %v", name, got, want)
		}
	}
}

func hermesCronAgent(setting string, offSince int64) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.UID, agent.Generation = "agent-uid", 4
	if setting != "" {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{HermesCron: setting}
	}
	if offSince > 0 {
		agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{OffSinceGeneration: offSince}
	}
	return agent
}

// The switch's life on one agent, with this release's gates met by a narrowed
// roster: On records lastImage alone; Off takes effect and renders the yield
// list; a replacement lost drops out with a Warning; On removes the list.
func TestReconcileHermesCron(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit", "stall-watch"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)

	agent := hermesCronAgent("", 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	scheme := setupScheme()
	scheds := []client.Object{
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false),
		ownedBuiltin(agent, "stall-watch", "helpers", false),
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append(scheds, agent)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit"), liveRow("stall-watch")}
		}}
	live := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		return got
	}
	yieldFile := func() (string, bool) {
		t.Helper()
		cm := &corev1.ConfigMap{}
		err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm)
		if apierrors.IsNotFound(err) {
			return "", false
		}
		if err != nil {
			t.Fatal(err)
		}
		return cm.Data[hermesCronYieldKey], true
	}

	// Unset: lastImage only, no condition, no list.
	if err := r.reconcileHermesCron(ctx, agent, "img:1"); err != nil {
		t.Fatal(err)
	}
	if got := live(); got.Status.HermesCron == nil || got.Status.HermesCron.LastImage != "img:1" || apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType) != nil {
		t.Fatalf("unset: status %+v", got.Status.HermesCron)
	}
	if _, ok := yieldFile(); ok {
		t.Fatalf("unset: a yield list exists")
	}

	// A status write reads the stored object back, spec included, so a spec
	// change goes to the store first.
	setSpec := func(setting string) {
		t.Helper()
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{HermesCron: setting}
		if err := cl.Update(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}

	// Off: takes effect, yields both.
	setSpec(hermesCronOff)
	if err := r.reconcileHermesCron(ctx, agent, "img:1"); err != nil {
		t.Fatal(err)
	}
	c := apimeta.FindStatusCondition(live().Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronOff || !hermesCronInEffect(agent) {
		t.Fatalf("Off: condition %+v, in effect %v", c, hermesCronInEffect(agent))
	}
	if data, ok := yieldFile(); !ok || !strings.Contains(data, `"compliance-audit"`) || !strings.Contains(data, `"stall-watch"`) {
		t.Fatalf("Off: yield list %q", data)
	}

	// A replacement suspended: it leaves the list, Warning event, still in effect.
	sw := &agentv1alpha1.AgentSchedule{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: "stall-watch"}, sw); err != nil {
		t.Fatal(err)
	}
	sw.Spec.Suspend = true
	if err := cl.Update(ctx, sw); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileHermesCron(ctx, agent, "img:1"); err != nil {
		t.Fatal(err)
	}
	c = apimeta.FindStatusCondition(live().Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronReplacementLost || !strings.Contains(c.Message, "stall-watch") || !hermesCronInEffect(agent) {
		t.Fatalf("lost: condition %+v", c)
	}
	if data, _ := yieldFile(); strings.Contains(data, "stall-watch") {
		t.Fatalf("lost: stall-watch still yields: %q", data)
	}
	select {
	case e := <-rec.Events:
		if !strings.Contains(e, "ReplacementLost") {
			t.Errorf("event %q", e)
		}
	default:
		t.Errorf("no Warning event for the lost replacement")
	}

	// On: the condition and the list go, history kept.
	setSpec("On")
	if err := r.reconcileHermesCron(ctx, agent, "img:1"); err != nil {
		t.Fatal(err)
	}
	got := live()
	if apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType) != nil || got.Status.HermesCron.OffSinceGeneration != 0 {
		t.Fatalf("On: status %+v", got.Status.HermesCron)
	}
	if _, ok := yieldFile(); ok {
		t.Fatalf("On: the yield list remains")
	}
}

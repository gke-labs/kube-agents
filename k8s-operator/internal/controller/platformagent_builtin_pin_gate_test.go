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
	"errors"
	"slices"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// pinDoc is a pin document holding the helpers entry, with the script paths given.
func pinDoc(t *testing.T, admissionPolicy bool, paths map[string]string) map[string]json.RawMessage {
	t.Helper()
	entry := map[string]any{
		"admissionPolicy": admissionPolicy,
		"profileShips":    true,
		"images":          map[string]string{"harness": saRoleWatchTestWorkerRepo, "persona": saRoleWatchTestPersonaRepo},
		"scriptsOnly":     true,
		"tools":           "none",
		"scriptPaths":     paths,
	}
	raw, err := json.Marshal(entry)
	if err != nil {
		t.Fatal(err)
	}
	return map[string]json.RawMessage{helpersProfileName: raw}
}

// gatedRow is a PinGate row on profile running script.
func gatedRow(name, profile, script string) builtinSchedule {
	row := builtinTestRow(name, nil)
	row.PinGate = true
	row.Spec.ProfileRef.Name = profile
	row.Spec.Script = script
	row.Spec.Prompt = ""
	return row
}

// pinVerdict is pure: the document, the profile and the row decide, each failure named by
// its pin, and a profile the document doesn't cover fails closed.
func TestPinVerdictTable(t *testing.T) {
	paths := map[string]string{saRoleWatchScript: testSARoleWatchPath, "other-watch": "/opt/kube-agents/scripts/helpers/other_watch.py"}
	profile := passingHelpersProfile("ns")
	profile.Spec.Scripts = append(profile.Spec.Scripts, agentv1alpha1.AgentProfileScript{Name: "other-watch", Path: "/opt/kube-agents/scripts/helpers/other_watch.py"})
	sa := saRoleWatchRow(saRoleWatchTestAgent())
	for _, c := range []struct {
		name  string
		doc   map[string]json.RawMessage
		row   builtinSchedule
		pass  bool
		names []string
	}{
		{"sa-role-watch passes", pinDoc(t, true, paths), sa, true, nil},
		{"another pinned script on helpers passes", pinDoc(t, true, paths), gatedRow("other-watch-canary", helpersProfileName, "other-watch"), true, nil},
		{"no admission policy", pinDoc(t, false, paths), sa, false, []string{"no-admission-policy"}},
		{"the chart doesn't ship the profile", func() map[string]json.RawMessage {
			d := pinDoc(t, true, paths)
			var e map[string]any
			_ = json.Unmarshal(d[helpersProfileName], &e)
			e["profileShips"] = false
			d[helpersProfileName], _ = json.Marshal(e)
			return d
		}(), sa, false, []string{"profile-not-shipped"}},
		{"no profileShips field", func() map[string]json.RawMessage {
			d := pinDoc(t, true, paths)
			var e map[string]any
			_ = json.Unmarshal(d[helpersProfileName], &e)
			delete(e, "profileShips")
			d[helpersProfileName], _ = json.Marshal(e)
			return d
		}(), sa, false, []string{"the pins for profile helpers are malformed"}},
		{"a script with no pinned path", pinDoc(t, true, map[string]string{}), sa, false, []string{"scriptPaths.sa-role-watch: no pinned path"}},
		{"a row that runs no script", pinDoc(t, true, paths), gatedRow("prompt-canary", helpersProfileName, ""), false, []string{"scriptPaths: the row runs no script"}},
		{"a profile the document doesn't cover", pinDoc(t, true, paths), gatedRow("fap-canary", "fleet-audit-project", "x"), false, []string{"no pins configured for profile fleet-audit-project"}},
		{"an empty document", map[string]json.RawMessage{}, sa, false, []string{"no pins configured for profile helpers"}},
		{"a null entry", map[string]json.RawMessage{helpersProfileName: json.RawMessage("null")}, sa, false, []string{"no pins configured for profile helpers"}},
		{"a profile the operator can't check", map[string]json.RawMessage{"other": json.RawMessage(`{}`)}, gatedRow("x-canary", "other", "x"), false, []string{"the operator has no pin checks for profile other"}},
		{"a malformed entry", map[string]json.RawMessage{helpersProfileName: json.RawMessage(`{"admissionPolicy":true}`)}, sa, false, []string{"the pins for profile helpers are malformed"}},
		{"the row's own requirement", pinDoc(t, true, paths), func() builtinSchedule {
			r := saRoleWatchRow(builtinTestAgent())
			return r
		}(), false, []string{"no management project"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			pass, failed := pinVerdict(c.doc, profile, c.row)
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

// A newer chart's extra profile key, one the operator doesn't know, doesn't break the
// verdict for a profile it does: a rollback past a release that added a profile stays safe.
func TestAnUnknownProfileKeyInThePinDocumentIsIgnored(t *testing.T) {
	doc := pinDoc(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath})
	doc["a-profile-from-a-later-release"] = json.RawMessage(`{"anything":[1,2,3]}`)
	if pass, failed := pinVerdict(doc, passingHelpersProfile("ns"), saRoleWatchRow(saRoleWatchTestAgent())); !pass {
		t.Fatalf("failed = %q with an extra profile key, want pass", failed)
	}
}

// A pin document with no fleet-audit-project entry (an operator newer than its chart, which
// writes the entry since #10297) withholds a gated row naming that profile, loudly, with the
// reason. With the entry, the row is checked against it
// (TestTheGCECanaryRendersOnAPinnedProjectProfile and its neighbours).
func TestAGatedFleetAuditProjectRowIsWithheldWithNoPinsConfigured(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	fap := passingHelpersProfile(agent.Namespace)
	fap.Name = "fleet-audit-project"
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, fap).Build()
	row := gatedRow("fleet-audit-project-canary", "fleet-audit-project", "audit")
	table := func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }
	cond, _, err := saRoleWatchReconciler(c, table).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if scheduleIn(t, c, agent.Namespace, row.Name) != nil {
		t.Fatal("a fleet-audit-project row rendered with no pins configured for its profile")
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "no pins configured for profile fleet-audit-project") {
		t.Fatalf("condition %+v, want %s naming no pins for fleet-audit-project", cond, builtinSchedulesReasonWithheld)
	}
}

// The gate is generic: a second gated helpers row whose script the document pins renders
// beside sa-role-watch, and is withheld on its own pin, naming its own script.
func TestASecondGatedHelpersRowGoesThroughTheSameGate(t *testing.T) {
	const otherPath = "/opt/kube-agents/scripts/helpers/other_watch.py"
	doc, _ := json.Marshal(map[string]json.RawMessage{helpersProfileName: pinDoc(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath, "other-watch": otherPath})[helpersProfileName]})
	t.Setenv(profilePinsEnv, string(doc))
	agent := saRoleWatchTestAgent()
	profile := passingHelpersProfile(agent.Namespace)
	profile.Spec.Scripts = append(profile.Spec.Scripts, agentv1alpha1.AgentProfileScript{Name: "other-watch", Path: otherPath})
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
	other := gatedRow("other-watch-canary", helpersProfileName, "other-watch")
	table := func(a *agentv1alpha1.PlatformAgent) []builtinSchedule {
		return []builtinSchedule{saRoleWatchRow(a), other}
	}
	if _, _, err := saRoleWatchReconciler(c, table).reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if renderedSARoleWatch(t, c) == nil || scheduleIn(t, c, agent.Namespace, other.Name) == nil {
		t.Fatal("both gated rows should render on a pinned profile")
	}
	var live agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(profile), &live); err != nil {
		t.Fatal(err)
	}
	live.Spec.Scripts[len(live.Spec.Scripts)-1].Path = "/tmp/evil.py"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	r := saRoleWatchReconciler(c, table)
	r.withdrawPinGateRows(context.Background(), agent)
	cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if scheduleIn(t, c, agent.Namespace, other.Name) != nil || renderedSARoleWatch(t, c) == nil {
		t.Fatal("only the row whose script was repointed should be withheld")
	}
	if cond == nil || !strings.Contains(cond.Message, "scriptPaths.other-watch:") || strings.Contains(cond.Message, "sa-role-watch-canary is not rendered") {
		t.Fatalf("condition %+v, want the other row alone withheld on its own pin", cond)
	}
}

// Two gated rows whose withdraw both fail in one pass write the condition once: only the
// pass's first failure writes it, so two rows can't write over each other and loop.
func TestTwoFailingWithdrawalsWriteTheConditionOnce(t *testing.T) {
	agent := brokerPodAgent()
	other := gatedRow("other-watch-canary", helpersProfileName, "other-watch")
	ownedOther := ownedSARoleWatchSchedule(t, agent)
	ownedOther.Name = other.Name
	refused := func(op string, obj client.Object) error {
		if op == "delete" {
			return apierrors.NewInternalError(errors.New("etcd"))
		}
		return nil
	}
	writes := 0
	r, cl := withdrawRig(t, agent, refused, failingHelpersProfile(agent.Namespace), ownedOther)
	r.BuiltinSchedules = func(a *agentv1alpha1.PlatformAgent) []builtinSchedule {
		return []builtinSchedule{saRoleWatchRow(a), other}
	}
	before, _ := agentRV(t, cl, agent)
	if d := r.withdrawPinGateRows(context.Background(), agent); d != pinGateWithdrawRequeue {
		t.Fatalf("requeue %v, want %v", d, pinGateWithdrawRequeue)
	}
	after, cond := agentRV(t, cl, agent)
	if after != before {
		writes++
	}
	if writes != 1 || cond == nil || !strings.HasPrefix(cond.Message, pinGateWithdrawPrefix(other.Name, pinGateWithdrawDelete, apierrors.NewInternalError(errors.New("etcd")))) {
		t.Fatalf("writes %d, condition %+v, want one write naming the first row by name order", writes, cond)
	}
	// Later passes with the same failures write nothing: the stored condition covers the
	// first row, and the second is never reported, so the condition never flips between them.
	for pass := 2; pass <= 5; pass++ {
		r.withdrawPinGateRows(context.Background(), agent)
		if again, _ := agentRV(t, cl, agent); again != after {
			t.Fatalf("pass %d with the same failures wrote the condition again", pass)
		}
	}
}

// Two gated rows withheld in the same pass go in one BuiltinWithheld condition, every one
// named, in row-name order whatever the table's order, so the message is the same on every
// pass and no pass rewrites it.
func TestTwoWithheldRowsGiveTheSameConditionEveryPass(t *testing.T) {
	doc, _ := json.Marshal(map[string]json.RawMessage{helpersProfileName: pinDoc(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath, "other-watch": "/opt/kube-agents/scripts/helpers/other_watch.py"})[helpersProfileName]})
	t.Setenv(profilePinsEnv, string(doc))
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, failingHelpersProfile(agent.Namespace)).Build()
	other := gatedRow("other-watch-canary", helpersProfileName, "other-watch")
	table := func(a *agentv1alpha1.PlatformAgent) []builtinSchedule {
		return []builtinSchedule{saRoleWatchRow(a), other}
	}
	first := ""
	for pass := 1; pass <= 4; pass++ {
		r := saRoleWatchReconciler(c, table)
		r.withdrawPinGateRows(context.Background(), agent)
		cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
		if err != nil {
			t.Fatal(err)
		}
		if cond == nil {
			t.Fatalf("pass %d: no condition, want both rows withheld", pass)
		}
		o := strings.Index(cond.Message, other.Name+" is not rendered")
		s := strings.Index(cond.Message, saRoleWatchCanaryName+" is not rendered")
		if o < 0 || s < 0 || o > s {
			t.Fatalf("pass %d: condition %q, want both rows named, %s first", pass, cond.Message, other.Name)
		}
		if pass == 1 {
			first = cond.Message
		} else if cond.Message != first {
			t.Fatalf("pass %d: condition %q, want the first pass's %q", pass, cond.Message, first)
		}
	}
}

// Every gated row in the table is on pinGateRetiredRows, so the withdraw at the top of each
// pass still deletes its schedule after a later release drops the row from the table.
func TestEveryGatedRowIsOnTheRetiredList(t *testing.T) {
	r := &PlatformAgentReconciler{}
	for _, row := range r.builtinScheduleRows(saRoleWatchTestAgent()) {
		if row.PinGate && !slices.Contains(pinGateRetiredRows, row.Name) {
			t.Errorf("%s sets PinGate but isn't on pinGateRetiredRows", row.Name)
		}
	}
}

// A row that has left the table is still withdrawn at the top of the pass when its name is
// on the retired list.
func TestARetiredGatedRowIsWithdrawn(t *testing.T) {
	agent := brokerPodAgent()
	r, cl := withdrawRig(t, agent, nil, passingHelpersProfile(agent.Namespace))
	r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return nil }
	if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %v", d)
	}
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
		t.Fatal("a gated row that left the table stayed")
	}
}

// On a role that can't read AgentProfiles no informer runs, so the verdict makes no read and
// says nothing.
func TestThePinGateOnAnUnreadableProfilesRoleIsSilent(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	reads := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
				reads++
			}
			return c.Get(ctx, key, obj, opts...)
		}}).Build()
	r := saRoleWatchReconciler(c, saRoleWatchOnly)
	r.agentProfilesUnreadable = true
	reason, render := r.pinGateVerdict(context.Background(), agent, saRoleWatchRow(agent))
	if render || reason != "" || reads != 0 {
		t.Fatalf("render %v, reason %q, %d profile reads, want withheld silently with no read", render, reason, reads)
	}
}

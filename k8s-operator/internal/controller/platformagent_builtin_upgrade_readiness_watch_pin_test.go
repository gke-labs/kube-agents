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
	"errors"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// upgradeReadinessWatchOnly is a table of the upgrade-readiness-watch canary row alone.
func upgradeReadinessWatchOnly(*agentv1alpha1.PlatformAgent) []builtinSchedule {
	return []builtinSchedule{upgradeReadinessWatchRow()}
}

// ownedUpgradeReadinessWatchSchedule is upgrade-readiness-watch-canary as an earlier pass
// rendered it.
func ownedUpgradeReadinessWatchSchedule(t *testing.T, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentSchedule {
	t.Helper()
	row := upgradeReadinessWatchRow()
	spec, applied := desiredBuiltinSpec(agent, row, nil)
	sched := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{
		Name: row.Name, Namespace: agent.Namespace,
		Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
	}, Spec: spec}
	setBuiltinAnnotations(row, sched, applied)
	if err := controllerutil.SetControllerReference(agent, sched, setupScheme()); err != nil {
		t.Fatal(err)
	}
	return sched
}

// The row is pinned: the broker grants its script's task the upgrade-readiness routes on
// the script and profile names alone, as it grants sa-role-watch's the sa-role-watch
// routes.
func TestUpgradeReadinessWatchCanaryIsPinned(t *testing.T) {
	row := upgradeReadinessWatchRow()
	if !row.HelpersPinGate {
		t.Fatal("upgrade-readiness-watch-canary doesn't set HelpersPinGate")
	}
	pin, ok := helpersPinFor(row.Name)
	if !ok || pin.script != row.Spec.Script || pin.path != upgradeReadinessWatchScriptPath {
		t.Fatalf("pin %+v (found %v), want %s at %s", pin, ok, row.Spec.Script, upgradeReadinessWatchScriptPath)
	}
}

// On a profile that passes every pin the row renders, and it needs no management project:
// the script reads its projects from the broker.
func TestUpgradeReadinessWatchRendersOnAPinnedProfileWithoutAManagementProject(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := builtinTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, upgradeReadinessWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	if scheduleIn(t, c, agent.Namespace, upgradeReadinessWatchCanaryName) == nil {
		t.Fatal("upgrade-readiness-watch-canary wasn't rendered on a pinned helpers profile")
	}
}

// The row is judged against its own script entry: its path repointed, or no entry, withholds
// it with the reason, while sa-role-watch-canary, whose entry still matches, renders.
func TestUpgradeReadinessWatchIsWithheldOnItsOwnEntry(t *testing.T) {
	withHelpersImageRepositories(t)
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentProfile)
		says   string
	}{
		{"path repointed", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts[2].Path = "/opt/kube-agents/scripts/helpers/other.py"
		}, `"/opt/kube-agents/scripts/helpers/other.py"`},
		{"no entry", func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = p.Spec.Scripts[:2] }, "no upgrade-readiness-watch entry"},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			profile := passingHelpersProfile(agent.Namespace)
			if profile.Spec.Scripts[2].Name != upgradeReadinessWatchScript {
				t.Fatalf("setup: entry 2 is %s", profile.Spec.Scripts[2].Name)
			}
			c.mutate(profile)
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			both := func(a *agentv1alpha1.PlatformAgent) []builtinSchedule {
				return []builtinSchedule{saRoleWatchRow(a), upgradeReadinessWatchRow()}
			}
			cond, _, err := saRoleWatchReconciler(cl, both).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if scheduleIn(t, cl, agent.Namespace, upgradeReadinessWatchCanaryName) != nil {
				t.Fatal("the row rendered on a profile that fails its entry's pin")
			}
			if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) == nil {
				t.Fatal("sa-role-watch-canary was withheld for another script's entry")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld ||
				!strings.Contains(cond.Message, upgradeReadinessWatchCanaryName+" is not rendered") || !strings.Contains(cond.Message, c.says) {
				t.Fatalf("condition %+v, want %s naming %s", cond, builtinSchedulesReasonWithheld, c.says)
			}
			if strings.Contains(cond.Message, saRoleWatchCanaryName+" is not rendered") {
				t.Fatalf("condition %q withholds sa-role-watch-canary too", cond.Message)
			}
		})
	}
}

// A row under one pinned name running the other pinned row's script is withheld: each name
// is held to its own script.
func TestAPinnedNameOnAnotherScriptIsWithheld(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
	crossed := func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
		row := upgradeReadinessWatchRow()
		row.Spec.Script = saRoleWatchScript
		return []builtinSchedule{row}
	}
	cond, _, err := saRoleWatchReconciler(c, crossed).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond == nil || !strings.Contains(cond.Message, "not a pinned helpers script row") {
		t.Fatalf("err = %v, condition = %+v, want the crossed row withheld with the reason", err, cond)
	}
	if scheduleIn(t, c, agent.Namespace, upgradeReadinessWatchCanaryName) != nil {
		t.Fatal("the crossed row rendered")
	}
}

// The pass-start withdrawal deletes a rendered upgrade-readiness-watch-canary whose profile
// fails a pin, as it does sa-role-watch-canary, and leaves it while the profile passes.
func TestThePassStartWithdrawalCoversUpgradeReadinessWatch(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	profile := passingHelpersProfile(agent.Namespace)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).
		WithObjects(agent, profile, ownedUpgradeReadinessWatchSchedule(t, agent)).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	if d := r.withdrawSARoleWatchRow(context.Background(), agent); d != 0 || scheduleIn(t, c, agent.Namespace, upgradeReadinessWatchCanaryName) == nil {
		t.Fatalf("requeue %v: the row went, or a requeue was asked for, on a passing profile", d)
	}
	var live agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(profile), &live); err != nil {
		t.Fatal(err)
	}
	live.Spec.Scripts[2].Path = "/opt/kube-agents/scripts/helpers/other.py"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	if d := r.withdrawSARoleWatchRow(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %v after a delete that worked", d)
	}
	if scheduleIn(t, c, agent.Namespace, upgradeReadinessWatchCanaryName) != nil {
		t.Fatal("the pass-start withdrawal left a row whose pin fails")
	}
}

// Two pinned rows whose deletes are both refused settle: the step writes the condition for
// the first alone, once, and asks to look again; it never writes the PlatformAgent on a
// later pass, as two rows writing over each other's condition would on every pass.
func TestTwoRefusedWithdrawalsWriteOneCondition(t *testing.T) {
	refused := func(op string, obj client.Object) error {
		if op == "delete" && (obj.GetName() == saRoleWatchCanaryName || obj.GetName() == upgradeReadinessWatchCanaryName) {
			return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("no delete"))
		}
		return nil
	}
	// No helpers profile installed: both rows may not render.
	agent := brokerPodAgent()
	_, cl := withdrawRig(t, agent, refused, ownedUpgradeReadinessWatchSchedule(t, agent))
	r := &PlatformAgentReconciler{Client: cl, Scheme: cl.Scheme(), BuiltinSchedules: builtinSchedules, OperatorNamespace: agent.Namespace}
	var stored agentv1alpha1.PlatformAgent
	read := func() {
		t.Helper()
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), &stored); err != nil {
			t.Fatal(err)
		}
	}
	read()
	if d := r.withdrawSARoleWatchRow(context.Background(), &stored); d != saRoleWatchWithdrawRequeue {
		t.Fatalf("requeue %v, want %v", d, saRoleWatchWithdrawRequeue)
	}
	read()
	settled := stored.ResourceVersion
	cond := meta.FindStatusCondition(stored.Status.Conditions, builtinSchedulesConditionType)
	if cond == nil || !strings.HasPrefix(cond.Message, saRoleWatchWithdrawPrefix(saRoleWatchCanaryName, saRoleWatchWithdrawDelete, refused("delete", &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: saRoleWatchCanaryName}}))) {
		t.Fatalf("condition %+v, want the first row's refused delete", cond)
	}
	// The second row's refused delete reaches the log and the requeue only, while the
	// first's keeps failing.
	if strings.Contains(cond.Message, upgradeReadinessWatchCanaryName) {
		t.Fatalf("condition %q names the second row too", cond.Message)
	}
	for i := 1; i <= 3; i++ {
		read()
		if d := r.withdrawSARoleWatchRow(context.Background(), &stored); d != saRoleWatchWithdrawRequeue {
			t.Fatalf("pass %d: requeue %v, want %v", i, d, saRoleWatchWithdrawRequeue)
		}
		read()
		if stored.ResourceVersion != settled {
			t.Fatalf("pass %d: the PlatformAgent was written again (resourceVersion %s, settled at %s)", i, stored.ResourceVersion, settled)
		}
	}
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) == nil || scheduleIn(t, cl, agent.Namespace, upgradeReadinessWatchCanaryName) == nil {
		t.Fatal("setup: a row went under a refused delete")
	}
}

// Every pinned row is held to the gate's install-wide terms, not only sa-role-watch's: none
// renders, and an earlier one goes, outside the release namespace or without the image
// repositories (an install without the admission policy), and neither says anything.
func TestEveryPinnedRowNeedsTheReleaseNamespaceAndThePolicy(t *testing.T) {
	tables := map[string]func(*agentv1alpha1.PlatformAgent) []builtinSchedule{
		saRoleWatchCanaryName:           saRoleWatchOnly,
		upgradeReadinessWatchCanaryName: upgradeReadinessWatchOnly,
	}
	owned := map[string]func(*testing.T, *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentSchedule{
		saRoleWatchCanaryName:           ownedSARoleWatchSchedule,
		upgradeReadinessWatchCanaryName: ownedUpgradeReadinessWatchSchedule,
	}
	for _, pin := range helpersPinnedRows {
		table, existing := tables[pin.name], owned[pin.name]
		if table == nil || existing == nil {
			t.Fatalf("pinned row %s has no case here", pin.name)
		}
		for _, c := range []struct {
			name      string
			namespace string
			policy    bool
		}{
			{"another namespace", "team-a", true},
			{"no admission policy", builtinTestNS, false},
		} {
			t.Run(pin.name+"/"+c.name, func(t *testing.T) {
				if c.policy {
					withHelpersImageRepositories(t)
				} else {
					t.Setenv(helpersImageRepositoriesEnv, "")
				}
				agent := saRoleWatchTestAgent()
				agent.Namespace = c.namespace
				cl := fake.NewClientBuilder().WithScheme(setupScheme()).
					WithObjects(agent, passingHelpersProfile(agent.Namespace), existing(t, agent)).Build()
				r := saRoleWatchReconciler(cl, table)
				cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
				if err != nil || cond != nil {
					t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
				}
				if scheduleIn(t, cl, agent.Namespace, pin.name) != nil {
					t.Fatalf("%s rendered, or stayed", pin.name)
				}
			})
		}
	}
}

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

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// ownedSARoleWatchSchedule is sa-role-watch-canary as an earlier pass rendered it.
func ownedSARoleWatchSchedule(t *testing.T, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentSchedule {
	t.Helper()
	row := saRoleWatchRow(agent)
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

// scheduleIn reads a schedule, nil when there is none.
func scheduleIn(t *testing.T, c client.Client, namespace, name string) *agentv1alpha1.AgentSchedule {
	t.Helper()
	var sched agentv1alpha1.AgentSchedule
	err := c.Get(context.Background(), client.ObjectKey{Namespace: namespace, Name: name}, &sched)
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	return &sched
}

// failingHelpersProfile fails one pin (scriptsOnly), so sa-role-watch-canary may not render.
func failingHelpersProfile(namespace string) *agentv1alpha1.AgentProfile {
	p := passingHelpersProfile(namespace)
	p.Spec.ScriptsOnly = false
	return p
}

// withdrawRig is a full PlatformAgent reconcile over a fake API server holding a broker-pod
// agent in the release namespace, its helpers profile, the sa-role-watch row an earlier pass
// rendered, and extra; fail is an interceptor stage failure, nil for none.
func withdrawRig(t *testing.T, agent *agentv1alpha1.PlatformAgent, fail func(op string, obj client.Object) error, extra ...client.Object) (*PlatformAgentReconciler, client.Client) {
	t.Helper()
	withHelpersImageRepositories(t)
	scheme := setupScheme()
	base := fakeServerSideApplyInterceptors()
	check := func(op string, obj client.Object) error {
		if fail == nil {
			return nil
		}
		return fail(op, obj)
	}
	objs := append([]client.Object{agent, shellSandboxKeysSecret(agent), ownedSARoleWatchSchedule(t, agent)}, extra...)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}, &corev1.PersistentVolumeClaim{}).
		WithInterceptorFuncs(interceptor.Funcs{
			Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				obj.SetName(key.Name)
				if err := check("get", obj); err != nil {
					return err
				}
				return c.Get(ctx, key, obj, opts...)
			},
			List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
				if l, ok := list.(*agentv1alpha1.AgentScheduleList); ok {
					if err := check("list", &agentv1alpha1.AgentSchedule{}); err != nil {
						return err
					}
					return c.List(ctx, l, opts...)
				}
				return c.List(ctx, list, opts...)
			},
			Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, p client.Patch, opts ...client.PatchOption) error {
				if err := check("patch", obj); err != nil {
					return err
				}
				return base.Patch(ctx, c, obj, p, opts...)
			},
			Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if err := check("update", obj); err != nil {
					return err
				}
				return c.Update(ctx, obj, opts...)
			},
			Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
				if err := check("delete", obj); err != nil {
					return err
				}
				return c.Delete(ctx, obj, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(512),
		BuiltinSchedules: builtinSchedules, OperatorNamespace: agent.Namespace}
	return r, cl
}

// stageBoom fails every op on an object whose name ends in suffix (and, when op is set,
// only that op), naming the stage.
func stageBoom(suffix, op string) func(string, client.Object) error {
	return func(gotOp string, obj client.Object) error {
		if strings.HasSuffix(obj.GetName(), suffix) && (op == "" || op == gotOp) {
			return apierrors.NewInternalError(errors.New("stage failure on " + obj.GetName()))
		}
		return nil
	}
}

// A pass that fails at any stage, ahead of the built-in schedules or inside them, still
// deletes every withheld gated row first: the sa-role-watch row on a failing helpers profile
// and the gce-compute-fleet-audit row on a failing fleet-audit-project profile are gone in
// every case.
func TestAWithheldGatedRowGoesWhicheverStageFails(t *testing.T) {
	for _, c := range []struct {
		name    string
		agent   func() *agentv1alpha1.PlatformAgent
		env     map[string]string
		fail    func(string, client.Object) error
		extra   func(*agentv1alpha1.PlatformAgent) []client.Object
		unread  bool
		wantErr string
	}{{
		name: "the Teams inbound receiver fails", agent: brokerPodAgent,
		fail: stageBoom(teamsInboundNameSuffix, "get"), wantErr: "Teams inbound receiver",
	}, {
		name: "the curator fails", agent: brokerPodAgent, env: map[string]string{a2aCuratorEnvVar: "false"},
		fail: stageBoom(a2aCuratorNameSuffix, "get"), wantErr: "curator",
	}, {
		name: "the scope publisher fails", agent: brokerPodAgent,
		fail: stageBoom(scopeResolvedConfigMapSuffix, "patch"), wantErr: "scope publisher",
	}, {
		name: "a fleet-audit row's update fails", agent: brokerPodAgent,
		fail: stageBoom(complianceAuditCanaryName, "update"), wantErr: complianceAuditCanaryName,
		extra: func(agent *agentv1alpha1.PlatformAgent) []client.Object {
			drifted := ownedSARoleWatchSchedule(t, agent)
			drifted.Name = complianceAuditCanaryName
			drifted.Spec.Script = ""
			drifted.Spec.Prompt = "drifted"
			profile := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditProfileName, Namespace: agent.Namespace}}
			return []client.Object{drifted, profile}
		},
	}, {
		name: "the schedule list fails", agent: brokerPodAgent,
		fail: stageBoom("", "list"), wantErr: "list agent schedules",
	}, {
		name: "the role can't read AgentProfiles", agent: brokerPodAgent, unread: true,
	}} {
		t.Run(c.name, func(t *testing.T) {
			for k, v := range c.env {
				t.Setenv(k, v)
			}
			agent := c.agent()
			failingProject := passingFleetAuditProjectProfile(agent.Namespace)
			failingProject.Spec.Delegates = true
			extra := []client.Object{failingHelpersProfile(agent.Namespace), failingProject, ownedGCECanarySchedule(t, agent)}
			if c.extra != nil {
				extra = append(extra, c.extra(agent)...)
			}
			r, cl := withdrawRig(t, agent, c.fail, extra...)
			// After the rig, which sets the helpers entry alone: the document with both.
			withFleetAuditProjectImageRepositories(t)
			r.agentProfilesUnreadable = c.unread
			_, err := reconcileAgent(t, r, agent)
			if c.wantErr != "" && (err == nil || !strings.Contains(err.Error(), c.wantErr)) {
				t.Fatalf("Reconcile err %v, want the stage's failure naming %q (the stage under test wasn't reached)", err, c.wantErr)
			}
			if c.wantErr == "" && err != nil {
				t.Fatalf("Reconcile: %v", err)
			}
			if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
				t.Fatalf("the withheld sa-role-watch row survived a pass where %s (err %v)", c.name, err)
			}
			if scheduleIn(t, cl, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
				t.Fatalf("the withheld gce-compute-fleet-audit row survived a pass where %s (err %v)", c.name, err)
			}
		})
	}
}

// The step at the top of the pass deletes only the operator's own sa-role-watch row: a
// schedule on that name without the operator's marks, and every other built-in, stay; and a
// row that may render stays.
func TestTheSARoleWatchWithdrawalTouchesNothingElse(t *testing.T) {
	agent := brokerPodAgent()
	r, cl := withdrawRig(t, agent, nil, failingHelpersProfile(agent.Namespace))
	other := ownedSARoleWatchSchedule(t, agent)
	other.Name = feedbackPromptCanaryName
	if err := cl.Create(context.Background(), other); err != nil {
		t.Fatal(err)
	}
	if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %v after a clean withdrawal", d)
	}
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
		t.Fatal("the owned row on a failing profile wasn't deleted")
	}
	if scheduleIn(t, cl, agent.Namespace, feedbackPromptCanaryName) == nil {
		t.Fatal("the withdrawal deleted another built-in")
	}

	// A schedule on the name without the operator's marks is the renderer's to replace, not
	// this step's.
	foreign := ownedSARoleWatchSchedule(t, agent)
	foreign.OwnerReferences = nil
	if err := cl.Create(context.Background(), foreign); err != nil {
		t.Fatal(err)
	}
	r.withdrawPinGateRows(context.Background(), agent)
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatal("the withdrawal deleted a schedule the operator didn't render")
	}

	// On a passing profile the owned row stays.
	pass := brokerPodAgent()
	r2, cl2 := withdrawRig(t, pass, nil, passingHelpersProfile(pass.Namespace))
	if d := r2.withdrawPinGateRows(context.Background(), pass); d != 0 || scheduleIn(t, cl2, pass.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatalf("requeue %v; the row on a passing profile was deleted", d)
	}
}

// Each reason the row may not render deletes it at the top of the pass: an unreadable
// profile (a 403 included), a failed pin, a missing project, a namespace that isn't the
// release's.
func TestTheSARoleWatchWithdrawalFailsClosed(t *testing.T) {
	forbidden := apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentprofiles"}, helpersProfileName, errors.New("denied"))
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.PlatformAgent, *PlatformAgentReconciler)
		fail   func(string, client.Object) error
		pin    bool
	}{
		{name: "profile read forbidden", fail: func(op string, obj client.Object) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok && op == "get" {
				return forbidden
			}
			return nil
		}},
		{name: "profile read fails", fail: func(op string, obj client.Object) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok && op == "get" {
				return apierrors.NewInternalError(errors.New("etcd"))
			}
			return nil
		}},
		{name: "a pin fails", pin: true},
		{name: "no management project", mutate: func(a *agentv1alpha1.PlatformAgent, _ *PlatformAgentReconciler) { a.Spec.Harness.ProjectID = "" }},
		{name: "not the release namespace", mutate: func(_ *agentv1alpha1.PlatformAgent, r *PlatformAgentReconciler) {
			r.OperatorNamespace = "kubeagents-system"
		}},
		{name: "operator namespace unknown", mutate: func(_ *agentv1alpha1.PlatformAgent, r *PlatformAgentReconciler) { r.OperatorNamespace = "" }},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := brokerPodAgent()
			profile := passingHelpersProfile(agent.Namespace)
			if c.pin {
				profile = failingHelpersProfile(agent.Namespace)
			}
			r, cl := withdrawRig(t, agent, c.fail, profile)
			if c.mutate != nil {
				c.mutate(agent, r)
			}
			if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
				t.Fatalf("requeue %v after a clean withdrawal", d)
			}
			if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
				t.Fatal("the owned row survived")
			}
		})
	}
}

// The step's own failures never stop the pass: a refused delete or a failed read is
// logged, written to the BuiltinSchedules condition, and answered with a requeue, and the
// rest of the pass runs.
func TestTheSARoleWatchWithdrawalNeverBlocksThePass(t *testing.T) {
	refusedDelete := func(op string, obj client.Object) error {
		if op == "delete" && obj.GetName() == saRoleWatchCanaryName {
			return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("no delete"))
		}
		return nil
	}
	// The read fails for the step alone, then once more for the pass's own step: the
	// renderer's own read of the row (deleteWithheldPinGateRows) is its own stage, whose
	// failure fails the pass as any renderer read does.
	failedReads := 0
	failedRead := func(op string, obj client.Object) error {
		if _, ok := obj.(*agentv1alpha1.AgentSchedule); ok && op == "get" && obj.GetName() == saRoleWatchCanaryName && failedReads < 2 {
			failedReads++
			return apierrors.NewInternalError(errors.New("cache read failed"))
		}
		return nil
	}
	for name, fail := range map[string]func(string, client.Object) error{"a refused delete": refusedDelete, "a failed read": failedRead} {
		t.Run(name, func(t *testing.T) {
			agent := brokerPodAgent()
			r, cl := withdrawRig(t, agent, fail, failingHelpersProfile(agent.Namespace))
			// The step alone: the condition at once, and a requeue.
			if d := r.withdrawPinGateRows(context.Background(), agent); d != pinGateWithdrawRequeue {
				t.Fatalf("requeue %v, want %v", d, pinGateWithdrawRequeue)
			}
			var stored agentv1alpha1.PlatformAgent
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), &stored); err != nil {
				t.Fatal(err)
			}
			cond := meta.FindStatusCondition(stored.Status.Conditions, builtinSchedulesConditionType)
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, saRoleWatchCanaryName) {
				t.Fatalf("stored condition %+v, want %s naming the row", cond, builtinSchedulesReasonWithheld)
			}
			// The whole pass: it runs to the end, and asks to look again within the step's requeue.
			res, err := reconcileAgent(t, r, agent)
			if err != nil {
				t.Fatalf("the pass stopped: %v", err)
			}
			if res.RequeueAfter == 0 || res.RequeueAfter > pinGateWithdrawRequeue {
				t.Fatalf("result %+v, want a requeue within %v", res, pinGateWithdrawRequeue)
			}
			// A refused delete leaves the row, which the condition shows; once the read works
			// again, the renderer's own step deletes it.
			if left := scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil; left != (name == "a refused delete") {
				t.Fatalf("row left: %v", left)
			}
			// A stage after the built-in schedules ran: the schedule destinations ConfigMap.
			var cm corev1.ConfigMap
			if err := cl.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + "-schedule-destinations"}, &cm); err != nil {
				t.Fatalf("the rest of the pass didn't run: %v", err)
			}
		})
	}
}

// The in-loop gate withholds the row silently outside the release namespace, and withholds
// with a reason any other row that sets the gate.
func TestSARoleWatchRendersOnlyInTheReleaseNamespace(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	agent.Namespace = "team-a"
	existing := ownedSARoleWatchSchedule(t, agent)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace), existing).Build()
	cond, _, err := saRoleWatchReconciler(c, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	if scheduleIn(t, c, agent.Namespace, saRoleWatchCanaryName) != nil {
		t.Fatal("the row rendered, or stayed, outside the release namespace")
	}

	home := saRoleWatchTestAgent()
	c2 := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(home, passingHelpersProfile(home.Namespace)).Build()
	impostor := func(a *agentv1alpha1.PlatformAgent) []builtinSchedule {
		row := builtinTestRow("other-canary", nil)
		row.PinGate = true
		row.Spec.ProfileRef.Name = helpersProfileName
		return []builtinSchedule{row}
	}
	cond, _, err = saRoleWatchReconciler(c2, impostor).reconcileBuiltinSchedules(context.Background(), home)
	if err != nil || cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "scriptPaths: the row runs no script") {
		t.Fatalf("err = %v, condition = %+v, want another gated row withheld with the reason", err, cond)
	}
	if scheduleIn(t, c2, home.Namespace, "other-canary") != nil {
		t.Fatal("another row that sets the gate rendered")
	}
}

// The renderer deletes a withheld sa-role-watch row before its other reads and writes, so a
// failing schedule list or a failing update of another row doesn't leave it.
func TestTheRendererDeletesAWithheldRowBeforeItsOtherWrites(t *testing.T) {
	for name, fail := range map[string]func(string, client.Object) error{
		"the list fails":               stageBoom("", "list"),
		"a fleet-audit update fails":   stageBoom(complianceAuditCanaryName, "update"),
		"the fleet-audit profile read": stageBoom(fleetAuditProfileName, "get"),
	} {
		t.Run(name, func(t *testing.T) {
			agent := brokerPodAgent()
			drifted := ownedSARoleWatchSchedule(t, agent)
			drifted.Name = complianceAuditCanaryName
			drifted.Spec.Script = ""
			drifted.Spec.Prompt = "drifted"
			fleet := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditProfileName, Namespace: agent.Namespace}}
			r, cl := withdrawRig(t, agent, fail, failingHelpersProfile(agent.Namespace), drifted, fleet)
			if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err == nil {
				t.Fatal("the renderer didn't fail, so this didn't test a failing pass")
			}
			if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
				t.Fatalf("the withheld row survived a renderer pass where %s", name)
			}
		})
	}
}

// agentRV is the stored PlatformAgent's resourceVersion and BuiltinSchedules condition.
func agentRV(t *testing.T, c client.Client, agent *agentv1alpha1.PlatformAgent) (string, *metav1.Condition) {
	t.Helper()
	var stored agentv1alpha1.PlatformAgent
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(agent), &stored); err != nil {
		t.Fatal(err)
	}
	return stored.ResourceVersion, meta.FindStatusCondition(stored.Status.Conditions, builtinSchedulesConditionType)
}

// A delete refused for good settles: after the first pass the PlatformAgent isn't written
// again (each write would enqueue another pass), the step still asks to look again, and the
// condition names the row. Once the delete is allowed, the next pass deletes the row and the
// condition no longer names it.
func TestARefusedWithdrawalSettlesWithoutLooping(t *testing.T) {
	refusing := true
	refusedDelete := func(op string, obj client.Object) error {
		if refusing && op == "delete" && obj.GetName() == saRoleWatchCanaryName {
			return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("no delete"))
		}
		return nil
	}
	// No helpers profile: the row is withheld silently, so once it is gone nothing need be said.
	agent := brokerPodAgent()
	r, cl := withdrawRig(t, agent, refusedDelete)
	pass := func(i int) {
		t.Helper()
		res, err := reconcileAgent(t, r, agent)
		if err != nil {
			t.Fatalf("pass %d: %v", i, err)
		}
		if res.RequeueAfter == 0 || res.RequeueAfter > pinGateWithdrawRequeue {
			t.Fatalf("pass %d: result %+v, want a requeue within %v", i, res, pinGateWithdrawRequeue)
		}
	}
	pass(0)
	settled, _ := agentRV(t, cl, agent)
	for i := 1; i <= 3; i++ {
		pass(i)
		// The step alone, on the agent as stored, so its guard sees the stored condition:
		// no write, and still the requeue.
		var stored agentv1alpha1.PlatformAgent
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), &stored); err != nil {
			t.Fatal(err)
		}
		if d := r.withdrawPinGateRows(context.Background(), &stored); d != pinGateWithdrawRequeue {
			t.Fatalf("pass %d: the step's requeue %v, want %v", i, d, pinGateWithdrawRequeue)
		}
		if stored.ResourceVersion != settled {
			t.Fatalf("pass %d: the step wrote the PlatformAgent (resourceVersion %s, settled at %s)", i, stored.ResourceVersion, settled)
		}
		rv, cond := agentRV(t, cl, agent)
		if rv != settled {
			t.Fatalf("pass %d: the PlatformAgent was written again (resourceVersion %s, settled at %s): each write enqueues a pass", i, rv, settled)
		}
		if cond == nil || !strings.Contains(cond.Message, saRoleWatchCanaryName) ||
			(cond.Reason != builtinSchedulesReasonForbidden && cond.Reason != builtinSchedulesReasonWithheld) {
			t.Fatalf("pass %d: condition %+v, want one naming %s", i, cond, saRoleWatchCanaryName)
		}
		if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) == nil {
			t.Fatal("setup: the row went under a refused delete")
		}
	}
	refusing = false
	if _, err := reconcileAgent(t, r, agent); err != nil {
		t.Fatal(err)
	}
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
		t.Fatal("the row survived once the delete was allowed")
	}
	if _, cond := agentRV(t, cl, agent); cond != nil && strings.Contains(cond.Message, saRoleWatchCanaryName) {
		t.Fatalf("condition %+v still names the row after it was deleted", cond)
	}
}

// The step's guard is exactly what this failure would produce: its own BuiltinWithheld for
// the same op and status reason, or, for a 403, the renderer's WritesForbidden entry for
// deleting this row. A stale condition about another failure, another row, or another
// reason is written over; error text aside, a matching one is not.
func TestTheWithdrawalConditionGuardIsTheFailureItself(t *testing.T) {
	forbidden := apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, saRoleWatchCanaryName, errors.New("no delete"))
	internal := apierrors.NewInternalError(errors.New("webhook said no"))
	renderer := func(name string) string {
		return "a built-in schedule write was refused: " + builtinRefusedWriteEntry("delete", name, errors.New("old text")) + ". If RBAC refused it, apply the chart's RBAC"
	}
	for _, c := range []struct {
		name      string
		stored    metav1.Condition
		deleteErr error
		writes    bool
	}{
		{"another row withheld", metav1.Condition{Reason: builtinSchedulesReasonWithheld, Message: "other-canary is not rendered: x"}, forbidden, true},
		{"another reason naming the row", metav1.Condition{Reason: builtinSchedulesReasonOverrideUnknown, Message: "override(s) naming no built-in schedule: " + saRoleWatchCanaryName}, forbidden, true},
		{"the renderer's 403, a 403 again", metav1.Condition{Reason: builtinSchedulesReasonForbidden, Message: renderer(saRoleWatchCanaryName)}, forbidden, false},
		{"the step's own 403, a 403 again", metav1.Condition{Reason: builtinSchedulesReasonWithheld, Message: pinGateWithdrawPrefix(saRoleWatchCanaryName, pinGateWithdrawDelete, forbidden) + "old text"}, forbidden, false},
		{"the step's own 500, a 500 again", metav1.Condition{Reason: builtinSchedulesReasonWithheld, Message: pinGateWithdrawPrefix(saRoleWatchCanaryName, pinGateWithdrawDelete, internal) + "old text"}, internal, false},
		{"the renderer's 403, then a 500", metav1.Condition{Reason: builtinSchedulesReasonForbidden, Message: renderer(saRoleWatchCanaryName)}, internal, true},
		{"the step's own 403, then a 500", metav1.Condition{Reason: builtinSchedulesReasonWithheld, Message: pinGateWithdrawPrefix(saRoleWatchCanaryName, pinGateWithdrawDelete, forbidden) + "old text"}, internal, true},
		{"the step's read failure, then a delete failure", metav1.Condition{Reason: builtinSchedulesReasonWithheld, Message: pinGateWithdrawPrefix(saRoleWatchCanaryName, pinGateWithdrawRead, forbidden) + "old text"}, forbidden, true},
		{"an override named after the row", metav1.Condition{Reason: builtinSchedulesReasonForbidden, Message: renderer(saRoleWatchCanaryName + "-x")}, forbidden, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := brokerPodAgent()
			c.stored.Type, c.stored.Status, c.stored.LastTransitionTime = builtinSchedulesConditionType, metav1.ConditionFalse, metav1.Now()
			agent.Status.Conditions = []metav1.Condition{c.stored}
			failDelete := func(op string, obj client.Object) error {
				if op == "delete" && obj.GetName() == saRoleWatchCanaryName {
					return c.deleteErr
				}
				return nil
			}
			r, cl := withdrawRig(t, agent, failDelete)
			before, _ := agentRV(t, cl, agent)
			if d := r.withdrawPinGateRows(context.Background(), agent); d != pinGateWithdrawRequeue {
				t.Fatalf("requeue %v", d)
			}
			after, cond := agentRV(t, cl, agent)
			if wrote := after != before; wrote != c.writes {
				t.Fatalf("wrote %v, want %v (condition now %+v)", wrote, c.writes, cond)
			}
			if c.writes && (cond.Reason != builtinSchedulesReasonWithheld || !strings.HasPrefix(cond.Message, pinGateWithdrawPrefix(saRoleWatchCanaryName, pinGateWithdrawDelete, c.deleteErr))) {
				t.Fatalf("condition %+v, want this delete failure", cond)
			}
		})
	}
}

// A delete that fails its UID precondition (the schedule was replaced since the read) is
// not a failure to report: the step writes no condition and looks again soon, and the
// renderer goes on and asks for a pass soon rather than failing this one.
func TestAReplacedScheduleIsLookedAtAgainNotReported(t *testing.T) {
	// The rig's check doesn't see delete options. Both deletes of the row carry the UID
	// precondition (the step's, then the renderer's withheld delete), and both conflict; the
	// renderer's retired-row delete skips a row it has just handled as withheld
	// (deleteWithheldPinGateRows returns it), so no third delete reaches it.
	conflicts := 0
	conflict := func(op string, obj client.Object) error {
		if op == "delete" && obj.GetName() == saRoleWatchCanaryName && conflicts < 2 {
			conflicts++
			return apierrors.NewConflict(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("UID precondition failed"))
		}
		return nil
	}
	agent := brokerPodAgent()
	r, cl := withdrawRig(t, agent, conflict)
	before, _ := agentRV(t, cl, agent)
	if d := r.withdrawPinGateRows(context.Background(), agent); d != builtinSchedulesPendingRequeue {
		t.Fatalf("requeue %v, want %v", d, builtinSchedulesPendingRequeue)
	}
	if after, cond := agentRV(t, cl, agent); after != before || cond != nil {
		t.Fatalf("the step wrote the PlatformAgent on a conflict (condition %+v)", cond)
	}
	cond, requeue, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatalf("the renderer failed the pass on a conflict: %v", err)
	}
	if requeue == 0 || requeue > builtinSchedulesPendingRequeue {
		t.Fatalf("renderer requeue %v, want within %v", requeue, builtinSchedulesPendingRequeue)
	}
	if cond != nil && strings.Contains(cond.Message, saRoleWatchCanaryName) {
		t.Fatalf("condition %+v reports the conflict", cond)
	}
}

// With no image repositories (no admission policy) the row is withheld silently, whatever a
// profile read would say: no row, and no condition, on a 403 or a server error.
func TestNoImageRepositoriesIsSilentEvenWhenTheProfileReadFails(t *testing.T) {
	for name, readErr := range map[string]error{
		"forbidden":    apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentprofiles"}, helpersProfileName, errors.New("denied")),
		"server error": apierrors.NewInternalError(errors.New("etcd")),
	} {
		t.Run(name, func(t *testing.T) {
			agent := brokerPodAgent()
			failRead := func(op string, obj client.Object) error {
				if _, ok := obj.(*agentv1alpha1.AgentProfile); ok && op == "get" && obj.GetName() == helpersProfileName {
					return readErr
				}
				return nil
			}
			r, cl := withdrawRig(t, agent, failRead, passingHelpersProfile(agent.Namespace))
			t.Setenv(profilePinsEnv, "")
			if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
				t.Fatalf("requeue %v", d)
			}
			if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) != nil {
				t.Fatal("the row stayed with no image repositories")
			}
			r.BuiltinSchedules = saRoleWatchOnly
			cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil || cond != nil {
				t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
			}
			if _, stored := agentRV(t, cl, agent); stored != nil {
				t.Fatalf("stored condition %+v, want none", stored)
			}
		})
	}
}

// The step's delete carries the UID it read: a schedule deleted and created again under the
// name in between is a different object, and stays. The fake client doesn't check a UID
// precondition, so the interceptor does what the API server does.
func TestTheWithdrawalDeletesOnlyTheScheduleItRead(t *testing.T) {
	agent := brokerPodAgent()
	var uids []types.UID
	replaceThenDelete := func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
		if obj.GetName() != saRoleWatchCanaryName {
			return c.Delete(ctx, obj, opts...)
		}
		// Someone replaces the schedule after the read.
		var live agentv1alpha1.AgentSchedule
		if err := c.Get(ctx, client.ObjectKeyFromObject(obj), &live); err != nil {
			return err
		}
		if err := c.Delete(ctx, &live); err != nil {
			return err
		}
		replacement := ownedSARoleWatchSchedule(t, agent)
		replacement.UID = "replacement-uid"
		if err := c.Create(ctx, replacement); err != nil {
			return err
		}
		var del client.DeleteOptions
		del.ApplyOptions(opts)
		if del.Preconditions == nil || del.Preconditions.UID == nil {
			return c.Delete(ctx, replacement)
		}
		uids = append(uids, *del.Preconditions.UID)
		if *del.Preconditions.UID != replacement.UID {
			return apierrors.NewConflict(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("UID precondition failed"))
		}
		return c.Delete(ctx, replacement)
	}
	withHelpersImageRepositories(t)
	scheme := setupScheme()
	original := ownedSARoleWatchSchedule(t, agent)
	original.UID = "original-uid"
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, original, failingHelpersProfile(agent.Namespace)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{Delete: replaceThenDelete}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, BuiltinSchedules: builtinSchedules, OperatorNamespace: agent.Namespace}
	if d := r.withdrawPinGateRows(context.Background(), agent); d != builtinSchedulesPendingRequeue {
		t.Fatalf("requeue %v, want the conflict answered with a requeue soon", d)
	}
	left := scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName)
	if left == nil || left.UID != "replacement-uid" {
		t.Fatalf("schedule left %+v, want the replacement untouched", left)
	}
	if len(uids) != 1 || uids[0] != "original-uid" {
		t.Fatalf("delete preconditions %v, want the UID read", uids)
	}

	// The renderer's withheld delete carries one too.
	var renderer []types.UID
	cl2 := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, original.DeepCopy(), failingHelpersProfile(agent.Namespace)).
		WithInterceptorFuncs(interceptor.Funcs{Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			var del client.DeleteOptions
			del.ApplyOptions(opts)
			if obj.GetName() == saRoleWatchCanaryName && del.Preconditions != nil && del.Preconditions.UID != nil {
				renderer = append(renderer, *del.Preconditions.UID)
			}
			return c.Delete(ctx, obj, opts...)
		}}).Build()
	r2 := &PlatformAgentReconciler{Client: cl2, Scheme: scheme, BuiltinSchedules: saRoleWatchOnly, OperatorNamespace: agent.Namespace}
	if _, _, err := r2.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if len(renderer) != 1 || renderer[0] != "original-uid" {
		t.Fatalf("renderer delete preconditions %v, want the UID read", renderer)
	}
}

// The renderer deletes a withheld row once, with its UID precondition. Its own delete of an
// owned row that left the table must not send a second one: without the precondition that
// would remove a schedule replaced since the read, and a refused delete would be named twice.
func TestTheRendererDeletesAWithheldRowOnceWithItsPrecondition(t *testing.T) {
	gr := schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}
	for name, answer := range map[string]func(string) error{
		"refused":    func(n string) error { return apierrors.NewForbidden(gr, n, errors.New("no delete")) },
		"conflicted": func(n string) error { return apierrors.NewConflict(gr, n, errors.New("UID precondition failed")) },
	} {
		t.Run(name, func(t *testing.T) {
			agent := brokerPodAgent()
			var deletes, unguarded int
			deleteOnce := func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
				if obj.GetName() != saRoleWatchCanaryName {
					return c.Delete(ctx, obj, opts...)
				}
				deletes++
				var del client.DeleteOptions
				del.ApplyOptions(opts)
				if del.Preconditions == nil || del.Preconditions.UID == nil {
					unguarded++
				}
				return answer(obj.GetName())
			}
			withHelpersImageRepositories(t)
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).
				WithObjects(agent, shellSandboxKeysSecret(agent), ownedSARoleWatchSchedule(t, agent), failingHelpersProfile(agent.Namespace)).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(interceptor.Funcs{Delete: deleteOnce}).Build()
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(512),
				BuiltinSchedules: builtinSchedules, OperatorNamespace: agent.Namespace}
			cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if deletes != 1 || unguarded != 0 {
				t.Fatalf("%d deletes of %s, %d without a UID precondition; want one, guarded", deletes, saRoleWatchCanaryName, unguarded)
			}
			if name == "refused" {
				entry := builtinRefusedWritePrefix("delete", saRoleWatchCanaryName)
				if cond == nil || strings.Count(cond.Message, entry) != 1 {
					t.Fatalf("condition %+v, want the refused delete named once", cond)
				}
			}
		})
	}
}

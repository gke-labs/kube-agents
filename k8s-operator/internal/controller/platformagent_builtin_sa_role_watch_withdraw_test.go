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
// deletes a withheld sa-role-watch row first: the row is gone in every case.
func TestAWithheldSARoleWatchRowGoesWhicheverStageFails(t *testing.T) {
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
			extra := []client.Object{failingHelpersProfile(agent.Namespace)}
			if c.extra != nil {
				extra = append(extra, c.extra(agent)...)
			}
			r, cl := withdrawRig(t, agent, c.fail, extra...)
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
	if d := r.withdrawSARoleWatchRow(context.Background(), agent); d != 0 {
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
	r.withdrawSARoleWatchRow(context.Background(), agent)
	if scheduleIn(t, cl, agent.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatal("the withdrawal deleted a schedule the operator didn't render")
	}

	// On a passing profile the owned row stays.
	pass := brokerPodAgent()
	r2, cl2 := withdrawRig(t, pass, nil, passingHelpersProfile(pass.Namespace))
	if d := r2.withdrawSARoleWatchRow(context.Background(), pass); d != 0 || scheduleIn(t, cl2, pass.Namespace, saRoleWatchCanaryName) == nil {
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
			if d := r.withdrawSARoleWatchRow(context.Background(), agent); d != 0 {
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
	// renderer's own read of the row (deleteWithheldSARoleWatchRows) is its own stage, whose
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
			if d := r.withdrawSARoleWatchRow(context.Background(), agent); d != saRoleWatchWithdrawRequeue {
				t.Fatalf("requeue %v, want %v", d, saRoleWatchWithdrawRequeue)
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
			if res.RequeueAfter == 0 || res.RequeueAfter > saRoleWatchWithdrawRequeue {
				t.Fatalf("result %+v, want a requeue within %v", res, saRoleWatchWithdrawRequeue)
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
		row.SARoleWatchGate = true
		row.Spec.ProfileRef.Name = helpersProfileName
		return []builtinSchedule{row}
	}
	cond, _, err = saRoleWatchReconciler(c2, impostor).reconcileBuiltinSchedules(context.Background(), home)
	if err != nil || cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "not the sa-role-watch row") {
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

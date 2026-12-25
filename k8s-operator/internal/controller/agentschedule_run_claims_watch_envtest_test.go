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
	"testing"
	"time"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/config"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The PlatformAgent's RunClaims condition is a status write, which the
// generation predicate drops, so SetupWithManager wires runClaimsChanged
// beside it and schedulesInNamespace re-queues the user schedules there: an
// admitted user schedule reads UserSchedulesDeferred, then
// UserScheduleAdmitted once the condition turns True, then deferred again once
// it turns False, with no edit to the schedule and no retry to wait for.
func TestAUserScheduleFollowsItsAgentsRunClaimsEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	logf.SetLogger(logr.Discard())
	mgr, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsserver.Options{BindAddress: metricsDisabledBindAddress},
		HealthProbeBindAddress: metricsDisabledBindAddress,
		Controller:             config.Controller{SkipNameValidation: ptr.To(true)},
	})
	if err != nil {
		t.Fatalf("building the manager: %v", err)
	}
	const ns = "schedule-run-claims-watch"
	policy, binding := shippedCreatorPolicy(t)
	r := &AgentScheduleReconciler{
		Client: mgr.GetClient(), Scheme: scheme,
		Submitter: &fakeScheduleGateway{}, Tracker: &fakeScheduleTracker{state: ScheduleTaskState{Found: true}}, Stopper: &fakeScheduleStopper{result: triggerStopStopped},
		BuiltinNames: func(*agentv1alpha1.PlatformAgent) []string { return nil },
		// The creator admission policy read from a fake, as the unit
		// fixture has it: this envtest serves no admission policy.
		CreatorPolicySignalled: func() bool { return true },
		OperatorUsername:       func(context.Context) (string, error) { return testOperatorUsername, nil },
		APIReader:              fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(policy, binding, testRunners(ns)).Build(),
	}
	if err := r.SetupWithManager(mgr); err != nil {
		t.Fatalf("SetupWithManager: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	managerDone := make(chan error, 1)
	go func() { managerDone <- mgr.Start(ctx) }()
	t.Cleanup(func() {
		cancel()
		if err := <-managerDone; err != nil {
			t.Errorf("manager stopped with: %v", err)
		}
	})
	if !mgr.GetCache().WaitForCacheSync(ctx) {
		t.Fatal("the manager's caches did not sync")
	}
	direct, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	mustCreate(ctx, t, direct, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, direct, agent)
	profile := testAgentProfile(ns, "fleet-audit", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	})
	mustCreate(ctx, t, direct, &profile)
	// Daily, so no slot falls due while the test runs.
	mustCreate(ctx, t, direct, &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: "mine", Namespace: ns,
			Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser},
			Annotations: map[string]string{
				agentv1alpha1.AgentScheduleCreatedByBackendAnnotation:   "slack",
				agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation:   testCreatorSubject,
				agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation: testPolicyUID,
			},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   "0 0 * * *",
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"},
			Prompt:     "Summarise my alerts.",
		},
	})
	waitFor := func(reason string) {
		t.Helper()
		var last *metav1.Condition
		for deadline := time.Now().Add(30 * time.Second); time.Now().Before(deadline); time.Sleep(100 * time.Millisecond) {
			var s agentv1alpha1.AgentSchedule
			if err := direct.Get(ctx, client.ObjectKey{Namespace: ns, Name: "mine"}, &s); err != nil {
				t.Fatal(err)
			}
			if last = meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted); last != nil && last.Reason == reason {
				return
			}
		}
		t.Fatalf("Accepted = %+v, want reason %s", last, reason)
	}
	setRunClaims := func(status metav1.ConditionStatus) {
		t.Helper()
		var a agentv1alpha1.PlatformAgent
		if err := direct.Get(ctx, client.ObjectKeyFromObject(agent), &a); err != nil {
			t.Fatal(err)
		}
		meta.SetStatusCondition(&a.Status.Conditions, metav1.Condition{
			Type: runClaimsCondition, Status: status, Reason: runClaimsReasonEnabled, Message: "test", ObservedGeneration: a.Generation,
		})
		if err := direct.Status().Update(ctx, &a); err != nil {
			t.Fatal(err)
		}
	}

	waitFor(agentScheduleReasonUserDeferred)
	setRunClaims(metav1.ConditionTrue)
	waitFor(agentScheduleReasonUserAdmitted)
	setRunClaims(metav1.ConditionFalse)
	waitFor(agentScheduleReasonUserDeferred)
}

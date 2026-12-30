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
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The profile pins in a real API server, with the chart's rendered policies
// (testdata/helpers-script-paths-policy-default.yaml and
// testdata/fleet-audit-policy-default.yaml): what the operator withholds at
// each step, as the policy, its binding and the profile arrive, change and go.

const (
	// pinEnvtestSettle bounds how long the API server may take to apply a
	// policy or binding change to admission, which the dry-run update reads.
	pinEnvtestSettle = 30 * time.Second
	pinEnvtestPoll   = 250 * time.Millisecond
	pinEnvtestToken  = "now-please"
)

// pinEnvtestStep is one state of the cluster and whether the pin is in force
// in it.
type pinEnvtestStep struct {
	name string
	// change brings the cluster to this step's state.
	change func(t *testing.T)
	// why is part of the reason the pin is not in force, or "" for in force.
	why string
	// notExpected: the pin is not expected at this step, so nothing it
	// gates is held back (why is "").
	notExpected bool
}

// pinEnvtestSteps is the cluster's states, in order, for a profile created
// with its harness image outside the policy's repository before the policy
// exists: no policy; the policy with no binding; a binding that warns only; a
// binding that denies, with the live image outside the repository (imageWhy
// names why that is not in force); the image moved into it; the policy's
// image rule edited; the rule restored; the operator's pin document unset;
// it set again; the policy deleted while in force. With the pin document
// unset the helpers pin is not in force and the fleet-audit pin not expected.
func pinEnvtestSteps(ctx context.Context, admin client.Client, policyFile string, profile *agentv1alpha1.AgentProfile, inRepository, imageWhy string) []pinEnvtestStep {
	policy, binding := (*admissionregistrationv1.ValidatingAdmissionPolicy)(nil), (*admissionregistrationv1.ValidatingAdmissionPolicyBinding)(nil)
	must := func(t *testing.T, err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	setRule := func(t *testing.T, from, to string) {
		t.Helper()
		var stored admissionregistrationv1.ValidatingAdmissionPolicy
		must(t, admin.Get(ctx, types.NamespacedName{Name: policy.Name}, &stored))
		for i, v := range stored.Spec.Validations {
			if normalizeCEL(v.Expression) == normalizeCEL(from) {
				stored.Spec.Validations[i].Expression = to
				must(t, admin.Update(ctx, &stored))
				return
			}
		}
		t.Fatalf("the stored policy has no rule %q", from)
	}
	unset := pinEnvtestStep{name: "the operator's pin document unset", change: func(t *testing.T) {
		t.Setenv(profilePinsEnv, "")
	}, why: profilePinNoDocument}
	if policyFile == fleetAuditPinPolicyFile {
		unset.why, unset.notExpected = "", true
	}
	return []pinEnvtestStep{
		{name: "no policy", change: func(t *testing.T) {
			must(t, admin.Create(ctx, profile.DeepCopy()))
		}, why: "ValidatingAdmissionPolicy kube-agents-"},
		{name: "the policy with no binding", change: func(t *testing.T) {
			policy, binding = pinPolicyObjects(t, policyFile)
			must(t, admin.Create(ctx, policy.DeepCopy()))
		}, why: "ValidatingAdmissionPolicyBinding"},
		{name: "a binding that warns only", change: func(t *testing.T) {
			warn := binding.DeepCopy()
			warn.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
			must(t, admin.Create(ctx, warn))
		}, why: "it does not deny"},
		{name: "a binding that denies, the live image outside the repository", change: func(t *testing.T) {
			var stored admissionregistrationv1.ValidatingAdmissionPolicyBinding
			must(t, admin.Get(ctx, types.NamespacedName{Name: binding.Name}, &stored))
			stored.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Deny}
			must(t, admin.Update(ctx, &stored))
		}, why: imageWhy},
		{name: "everything in force", change: func(t *testing.T) {
			var stored agentv1alpha1.AgentProfile
			must(t, admin.Get(ctx, types.NamespacedName{Namespace: profile.Namespace, Name: profile.Name}, &stored))
			stored.Spec.Harness.Image = inRepository
			must(t, admin.Update(ctx, &stored))
		}},
		{name: "the image rule edited", change: func(t *testing.T) {
			setRule(t, profilePinHarnessImageRule, "true")
		}, why: "it lacks validation"},
		{name: "the image rule restored", change: func(t *testing.T) {
			setRule(t, "true", profilePinHarnessImageRule)
		}},
		unset,
		{name: "the operator's pin document set again", change: func(t *testing.T) {
			pinRepositories(t)
		}},
		{name: "the policy deleted", change: func(t *testing.T) {
			must(t, admin.Delete(ctx, &admissionregistrationv1.ValidatingAdmissionPolicy{ObjectMeta: metav1.ObjectMeta{Name: policy.Name}}))
		}, why: "ValidatingAdmissionPolicy kube-agents-"},
	}
}

// pinEventually waits until check holds, within pinEnvtestSettle: the API
// server applies a policy or binding change to admission a moment after it
// stores it. check returns whether it holds and what it saw.
func pinEventually(t *testing.T, what string, check func() (bool, string)) {
	t.Helper()
	deadline := time.Now().Add(pinEnvtestSettle)
	for {
		ok, saw := check()
		if ok {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s: not within %s (last: %s)", what, pinEnvtestSettle, saw)
		}
		time.Sleep(pinEnvtestPoll)
	}
}

// pinScheduleReconciler is an AgentSchedule reconciler over the envtest
// client, its clock at *clock, that takes names as built-in.
func pinScheduleReconciler(c client.Client, clock *time.Time, names ...string) (*AgentScheduleReconciler, *fakeScheduleGateway) {
	gw := &fakeScheduleGateway{}
	return &AgentScheduleReconciler{
		Client: c, Scheme: c.Scheme(), APIReader: c, Recorder: record.NewFakeRecorder(pinTestEventBuffer),
		Submitter: gw, Tracker: &fakeScheduleTracker{state: ScheduleTaskState{Found: true}}, Stopper: &fakeScheduleStopper{result: triggerStopStopped},
		Now:             func() time.Time { return *clock },
		BuiltinNames:    func(*agentv1alpha1.PlatformAgent) []string { return names },
		TiersUnreadable: true,
	}, gw
}

// pinScheduleAccepted reconciles the schedule name and returns its Accepted
// condition and the pass's requeue.
func pinScheduleAccepted(t *testing.T, r *AgentScheduleReconciler, namespace, name string) (*metav1.Condition, time.Duration, *agentv1alpha1.AgentSchedule) {
	t.Helper()
	res, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: types.NamespacedName{Namespace: namespace, Name: name}})
	if err != nil {
		t.Fatalf("reconcile %s: %v", name, err)
	}
	var sched agentv1alpha1.AgentSchedule
	if err := r.Get(context.Background(), types.NamespacedName{Namespace: namespace, Name: name}, &sched); err != nil {
		t.Fatal(err)
	}
	return meta.FindStatusCondition(sched.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted), res.RequeueAfter, &sched
}

// TestTheHelperRoutesFollowTheHelpersPinEnvtest: the broker's helper route
// switches are withheld at each step where the helpers pin is not in force,
// and granted where it is.
func TestTheHelperRoutesFollowTheHelpersPinEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	harness, persona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	profile := pinnedHelpersProfile(helpersProfileName, "registry.example/elsewhere:1", persona+":1.2.3", saRoleWatchAt(helpersSaRoleWatchPath))
	agent := pinTestAgent(pinRoutes()...)
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer)}

	for _, step := range pinEnvtestSteps(ctx, admin, helpersPinPolicyFile, profile, harness+":1.2.3", "images.harness") {
		step.change(t)
		want := 0
		if step.why == "" {
			want = 1
		}
		pinEventually(t, step.name, func() (bool, string) {
			read := r.helpersPinForBroker(ctx, agent)
			env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HelpersPin: read})
			for _, route := range helperRoutesEnv {
				if _, count := envValueCount(env, route); count != want {
					return false, "read " + read.notInForce
				}
			}
			return step.why == "" || strings.Contains(read.notInForce, step.why), "read " + read.notInForce
		})
	}
}

// TestTheFleetAuditBuiltinsFollowTheirPinEnvtest: the built-ins on the
// fleet-audit profile render suspended, and the AgentSchedule reconciler
// refuses them, at each step where its pin is expected and not in force; they
// run where it is in force.
func TestTheFleetAuditBuiltinsFollowTheirPinEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	chart := chartFleetAuditProfile(t, fleetAuditPinProfile)
	inRepository := chart.Spec.Harness.Image
	profile := chart.DeepCopy()
	profile.Spec.Harness.Image = "registry.example/elsewhere:1"
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: pinTestNS},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster},
		},
	}
	mustCreate(ctx, t, admin, agent)
	rows := []builtinSchedule{builtinTestRow(pinRowFirst, nil)}
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }}
	clock := time.Now()
	scheds, _ := pinScheduleReconciler(admin, &clock, pinRowFirst)

	for _, step := range pinEnvtestSteps(ctx, admin, fleetAuditPinPolicyFile, profile, inRepository, "images.harness") {
		step.change(t)
		withheld := step.why != ""
		pinEventually(t, step.name, func() (bool, string) {
			var stored agentv1alpha1.PlatformAgent
			if err := admin.Get(ctx, client.ObjectKeyFromObject(agent), &stored); err != nil {
				t.Fatal(err)
			}
			cond, requeue, err := r.reconcileBuiltinSchedules(ctx, &stored)
			if err != nil {
				t.Fatalf("%s: %v", step.name, err)
			}
			var sched agentv1alpha1.AgentSchedule
			if err := admin.Get(ctx, types.NamespacedName{Namespace: pinTestNS, Name: pinRowFirst}, &sched); err != nil {
				t.Fatalf("%s: %v", step.name, err)
			}
			if sched.Spec.Suspend != withheld || (requeue != profilePinRetry) != step.notExpected {
				return false, "suspend " + boolWord(sched.Spec.Suspend) + ", requeue " + requeue.String()
			}
			if withheld && (cond == nil || cond.Reason != builtinSchedulesReasonProfilePinNotInForce || !strings.Contains(cond.Message, step.why)) {
				return false, "condition " + conditionText(cond)
			}
			if !withheld && cond != nil {
				return false, "condition " + conditionText(cond)
			}
			accepted, schedRequeue, _ := pinScheduleAccepted(t, scheds, pinTestNS, pinRowFirst)
			refused := accepted != nil && accepted.Reason == agentScheduleReasonProfilePinNotInForce
			if refused != withheld || (refused && schedRequeue != profilePinRetry) {
				return false, "Accepted " + conditionText(accepted)
			}
			return true, ""
		})
	}
}

// TestASaRoleWatchRowIsRefusedAtFireTimeWhileTheHelpersPinIsNotInForceEnvtest:
// the sa-role-watch row renders under its own rule (the live helpers profile
// passes its pins) with the helpers policy absent. While the helper routes
// are requested and the pin is not in force, the AgentSchedule reconciler
// refuses it: Accepted=False ProfilePinNotInForce, nothing submitted, and a
// run-now asked for meanwhile marked handled. Once the policy and binding
// are in force, the next pass accepts it again and its next slot runs; the
// run-now handled while refused does not.
func TestASaRoleWatchRowIsRefusedAtFireTimeWhileTheHelpersPinIsNotInForceEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	profile := pinnedHelpersProfileFor(t)
	profile.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierUnattended}
	mustCreate(ctx, t, admin, profile)
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: pinTestNS},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness:    &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster},
			Deployment: &agentv1alpha1.DeploymentSpec{Env: pinRoutes()},
		},
	}
	mustCreate(ctx, t, admin, agent)
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer),
		BuiltinSchedules: saRoleWatchOnly, OperatorNamespace: pinTestNS}
	if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
		t.Fatal(err)
	}
	var row agentv1alpha1.AgentSchedule
	if err := admin.Get(ctx, types.NamespacedName{Namespace: pinTestNS, Name: saRoleWatchCanaryName}, &row); err != nil {
		t.Fatalf("the sa-role-watch row was not rendered under its own rule: %v", err)
	}

	clock := time.Now()
	scheds, gw := pinScheduleReconciler(admin, &clock, saRoleWatchCanaryName)
	row.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: pinEnvtestToken}
	if err := admin.Update(ctx, &row); err != nil {
		t.Fatal(err)
	}
	accepted, requeue, stored := pinScheduleAccepted(t, scheds, pinTestNS, saRoleWatchCanaryName)
	if accepted == nil || accepted.Status != metav1.ConditionFalse || accepted.Reason != agentScheduleReasonProfilePinNotInForce {
		t.Fatalf("not in force: Accepted = %s, want False %s", conditionText(accepted), agentScheduleReasonProfilePinNotInForce)
	}
	if !strings.Contains(accepted.Message, helpersProfilePinPolicyName) || strings.Contains(accepted.Message, "image") || strings.Contains(accepted.Message, "not in the cluster") {
		t.Errorf("not in force: the message %q should name the policy and say nothing else of it", accepted.Message)
	}
	if requeue != profilePinRetry || stored.Status.LastHandledRunNow != pinEnvtestToken || len(gw.sends) != 0 {
		t.Fatalf("not in force: requeue %v, run-now handled %q, sends %v; want %v, %q, none", requeue, stored.Status.LastHandledRunNow, gw.sends, profilePinRetry, pinEnvtestToken)
	}
	// Its slot comes due while still refused: nothing is submitted.
	clock = nextSlotAfter(t, stored, clock).Add(time.Minute)
	if accepted, _, _ = pinScheduleAccepted(t, scheds, pinTestNS, saRoleWatchCanaryName); accepted.Reason != agentScheduleReasonProfilePinNotInForce || len(gw.sends) != 0 {
		t.Fatalf("not in force, a slot due: Accepted = %s, sends %v; want refused, none", conditionText(accepted), gw.sends)
	}

	// The policy and binding arrive: accepted again, and the next slot runs.
	// The pin is in force only once the API server enforces the policy, a
	// moment after the write: that is waited for.
	applyAdmissionPolicyFile(ctx, t, admin, helpersPinPolicyFile)
	awaitPinProbeOutcome(ctx, t, admin, types.NamespacedName{Namespace: pinTestNS, Name: helpersProfileName}, helpersProfilePin, helpersProfilePinPolicyName, profilePinProbeRefusedByPolicyOutcome)
	clock = nextSlotAfter(t, stored, clock).Add(time.Minute)
	accepted, _, stored = pinScheduleAccepted(t, scheds, pinTestNS, saRoleWatchCanaryName)
	if accepted == nil || accepted.Status != metav1.ConditionTrue {
		t.Fatalf("in force: Accepted = %s, want True", conditionText(accepted))
	}
	if len(gw.sends) != 1 || strings.HasPrefix(gw.sends[0], "run-now/") {
		t.Fatalf("in force: sends %v, want the slot alone", gw.sends)
	}
}

// nextSlotAfter is the sa-role-watch row's first slot after from.
func nextSlotAfter(t *testing.T, sched *agentv1alpha1.AgentSchedule, from time.Time) time.Time {
	t.Helper()
	cronSched, err := parseAgentScheduleIn(sched.Spec.Schedule, sched.Spec.TimeZone)
	if err != nil {
		t.Fatal(err)
	}
	return cronSched.Next(from)
}

func boolWord(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

func conditionText(c *metav1.Condition) string {
	if c == nil {
		return "none"
	}
	return string(c.Status) + " " + c.Reason + ": " + c.Message
}

// On an install where the helpers admission policy doesn't ship, the pin
// document absent or its helpers entry's admissionPolicy false, the
// sa-role-watch row, a built-in whose script reaches broker routes that trust
// the helpers profile, still doesn't run, even with the helper route switches
// set by hand in spec.deployment.env: a rendered row is refused at fire time
// (nothing submitted, its run-now marked handled), the next PlatformAgent
// pass withdraws it and renders it no more, and the broker gets none of the
// route switches.
func TestACredentialedBuiltinRowDoesNotRunWhereThePolicyDoesNotShipEnvtest(t *testing.T) {
	for name, noPolicy := range map[string]func(t *testing.T){
		"pin document absent":   func(t *testing.T) { t.Setenv(profilePinsEnv, "") },
		"admissionPolicy false": func(t *testing.T) { pinRepositories(t, pinAdmissionPolicy(helpersProfileName, false)) },
	} {
		t.Run(name, func(t *testing.T) {
			pinRepositories(t)
			cfg, scheme := startEnvtestConfig(t)
			admin, err := client.New(cfg, client.Options{Scheme: scheme})
			if err != nil {
				t.Fatal(err)
			}
			ctx := context.Background()
			mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
			profile := pinnedHelpersProfileFor(t)
			profile.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierUnattended}
			mustCreate(ctx, t, admin, profile)
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: pinTestNS},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Harness:    &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster},
					Deployment: &agentv1alpha1.DeploymentSpec{Env: pinRoutes()},
				},
			}
			mustCreate(ctx, t, admin, agent)
			r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer),
				BuiltinSchedules: saRoleWatchOnly, OperatorNamespace: pinTestNS}
			// With the document saying the policy ships, the row renders under
			// its own rule: the setup reaches it.
			if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
				t.Fatal(err)
			}
			var row agentv1alpha1.AgentSchedule
			if err := admin.Get(ctx, types.NamespacedName{Namespace: pinTestNS, Name: saRoleWatchCanaryName}, &row); err != nil {
				t.Fatalf("the sa-role-watch row was not rendered with the policy shipping: %v", err)
			}

			noPolicy(t)
			clock := time.Now()
			scheds, gw := pinScheduleReconciler(admin, &clock, saRoleWatchCanaryName)
			row.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: pinEnvtestToken}
			if err := admin.Update(ctx, &row); err != nil {
				t.Fatal(err)
			}
			accepted, _, stored := pinScheduleAccepted(t, scheds, pinTestNS, saRoleWatchCanaryName)
			if accepted == nil || accepted.Status != metav1.ConditionFalse || accepted.Reason != agentScheduleReasonProfilePinNotInForce ||
				stored.Status.LastHandledRunNow != pinEnvtestToken || len(gw.sends) != 0 {
				t.Fatalf("at fire time: Accepted = %s, run-now handled %q, sends %v; want refused, handled, none", conditionText(accepted), stored.Status.LastHandledRunNow, gw.sends)
			}
			clock = nextSlotAfter(t, stored, clock).Add(time.Minute)
			if accepted, _, _ = pinScheduleAccepted(t, scheds, pinTestNS, saRoleWatchCanaryName); accepted.Reason != agentScheduleReasonProfilePinNotInForce || len(gw.sends) != 0 {
				t.Fatalf("a slot due: Accepted = %s, sends %v; want refused, none", conditionText(accepted), gw.sends)
			}

			r.withdrawPinGateRows(ctx, agent)
			if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
				t.Fatal(err)
			}
			var gone agentv1alpha1.AgentSchedule
			err = admin.Get(ctx, types.NamespacedName{Namespace: pinTestNS, Name: saRoleWatchCanaryName}, &gone)
			if err == nil && gone.DeletionTimestamp == nil {
				t.Fatal("the sa-role-watch row is still rendered")
			}
			if err != nil && !apierrors.IsNotFound(err) {
				t.Fatal(err)
			}

			read := r.helpersPinForBroker(ctx, agent)
			env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HelpersPin: read})
			for _, route := range helperRoutesEnv {
				if _, count := envValueCount(env, route); count != 0 {
					t.Errorf("the broker has %s (pin read %+v)", route, read)
				}
			}
		})
	}
}

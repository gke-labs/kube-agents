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

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The profile pins in a real API server, with the chart's rendered policies
// (testdata/helpers-script-paths-policy-default.yaml and
// testdata/fleet-audit-policy-default.yaml): what the operator withholds at
// each step, as the policy, its binding and the profile arrive, change and go.

// pinEnvtestStep is one state of the cluster and whether the pin is in force
// in it.
type pinEnvtestStep struct {
	name string
	// change brings the cluster to this step's state.
	change func(t *testing.T)
	// why is part of the reason the pin is not in force, or "" for in force.
	why string
}

// pinEnvtestSteps is the cluster's states, in order, for a profile created
// outside the policy's repository before the policy exists: no policy; the
// policy with no binding; a binding that warns only; a binding that denies,
// with the live image outside the repository; the image moved into it; the
// policy's image rule edited; the rule restored; the binding deleted.
func pinEnvtestSteps(ctx context.Context, admin client.Client, policyFile string, profile *agentv1alpha1.AgentProfile, inRepository string) []pinEnvtestStep {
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
		}, why: "harness image"},
		{name: "everything in force", change: func(t *testing.T) {
			var stored agentv1alpha1.AgentProfile
			must(t, admin.Get(ctx, types.NamespacedName{Namespace: profile.Namespace, Name: profile.Name}, &stored))
			stored.Spec.Harness.Image = inRepository
			must(t, admin.Update(ctx, &stored))
		}},
		{name: "the image rule edited", change: func(t *testing.T) {
			setRule(t, profilePinHarnessImageRule, "true")
		}, why: "it lacks an image rule"},
		{name: "the image rule restored", change: func(t *testing.T) {
			setRule(t, "true", profilePinHarnessImageRule)
		}},
		{name: "the binding deleted", change: func(t *testing.T) {
			must(t, admin.Delete(ctx, &admissionregistrationv1.ValidatingAdmissionPolicyBinding{ObjectMeta: metav1.ObjectMeta{Name: binding.Name}}))
		}, why: "ValidatingAdmissionPolicyBinding"},
	}
}

// TestTheHelperRoutesFollowTheHelpersPinEnvtest: the broker's helper route
// switches are withheld at each step where the helpers pin is not in force,
// and granted where it is.
func TestTheHelperRoutesFollowTheHelpersPinEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	harness, persona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	profile := pinnedHelpersProfile(helpersProfileName, "registry.example/elsewhere:1", persona+":1.2.3", saRoleWatchAt(helpersSaRoleWatchPath))
	agent := pinTestAgent(corev1.EnvVar{Name: helperRoutesSaRoleWatchEnv, Value: "1"}, corev1.EnvVar{Name: helperRoutesUpgradeReadinessEnv, Value: "1"})
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer)}

	for _, step := range pinEnvtestSteps(ctx, admin, helpersPinPolicyFile, profile, harness+":1.2.3") {
		step.change(t)
		read, err := r.helpersPinForBroker(ctx, agent)
		if err != nil {
			t.Fatalf("%s: %v", step.name, err)
		}
		env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HelpersPin: read})
		want := 0
		if step.why == "" {
			want = 1
		}
		for _, route := range helperRoutesEnv {
			if _, count := envValueCount(env, route); count != want {
				t.Errorf("%s: the broker has %s %d times, want %d (read %+v)", step.name, route, count, want, read)
			}
		}
		if step.why != "" && !strings.Contains(read.notInForce, step.why) {
			t.Errorf("%s: the reason is %q, want it to name %q", step.name, read.notInForce, step.why)
		}
	}
}

// TestTheFleetAuditBuiltinsFollowTheirPinEnvtest: the built-ins on the
// fleet-audit profile render suspended at each step where its pin is expected
// and not in force, and running where it is in force.
func TestTheFleetAuditBuiltinsFollowTheirPinEnvtest(t *testing.T) {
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
			// The chart's entry: the fleet-audit pin ships with this release.
			Deployment: &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{pinEnv(fleetAuditProfilePinExpectedEnv)}},
		},
	}
	mustCreate(ctx, t, admin, agent)
	rows := []builtinSchedule{builtinTestRow(pinRowFirst, nil)}
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme, Recorder: record.NewFakeRecorder(pinTestEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }}

	for _, step := range pinEnvtestSteps(ctx, admin, fleetAuditPinPolicyFile, profile, inRepository) {
		step.change(t)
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
		if withheld := step.why != ""; sched.Spec.Suspend != withheld {
			t.Errorf("%s: spec.suspend = %v, want %v", step.name, sched.Spec.Suspend, withheld)
		}
		switch {
		case step.why == "" && (cond != nil || requeue != 0):
			t.Errorf("%s: condition = %+v, requeue = %v, want none", step.name, cond, requeue)
		case step.why != "" && (cond == nil || cond.Reason != builtinSchedulesReasonProfilePinNotInForce || !strings.Contains(cond.Message, step.why) || requeue != profilePinRetry):
			t.Errorf("%s: condition = %+v, requeue = %v, want %s naming %q and a pass again in %v", step.name, cond, requeue, builtinSchedulesReasonProfilePinNotInForce, step.why, profilePinRetry)
		}
	}
}

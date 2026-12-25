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
	"fmt"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	pinProbeActivation  = 30 * time.Second
	pinProbePoll        = 50 * time.Millisecond
	pinProbeOtherPolicy = "kube-agents-test-no-tools"
)

// pinProbeCase is one pin with its rendered policy and a profile in its
// pinned shape.
type pinProbeCase struct {
	name, policyFile string
	pin              profilePin
	pinned           func(t *testing.T) *agentv1alpha1.AgentProfile
}

func pinProbeCases() []pinProbeCase {
	return []pinProbeCase{
		{name: "helpers", policyFile: helpersPinPolicyFile, pin: helpersProfilePin, pinned: pinnedHelpersProfileFor},
		{name: "fleet-audit", policyFile: fleetAuditPinPolicyFile, pin: fleetAuditProfilePin, pinned: func(t *testing.T) *agentv1alpha1.AgentProfile {
			p := chartFleetAuditProfile(t, fleetAuditPinProfile)
			p.Namespace = pinTestNS
			return p
		}},
	}
}

// pinProbeServer starts an API server holding the namespace and c's profile
// in its pinned shape, and returns an admin client and the profile's key.
func pinProbeServer(t *testing.T, c pinProbeCase) (client.Client, types.NamespacedName) {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	profile := c.pinned(t)
	mustCreate(ctx, t, admin, profile)
	return admin, types.NamespacedName{Namespace: profile.Namespace, Name: profile.Name}
}

// sendPinProbe sends pin's probe on the stored profile at key, as the check
// does, and returns the API server's answer.
func sendPinProbe(ctx context.Context, t *testing.T, admin client.Client, key types.NamespacedName, pin profilePin) error {
	t.Helper()
	var live agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, key, &live); err != nil {
		t.Fatal(err)
	}
	return pinDryRunPatch(ctx, admin, key, profilePinProbePatch(pin.probe, live.ResourceVersion))
}

// awaitPinProbeOutcome sends the probe until its outcome is want, or fails
// the test at pinProbeActivation, and returns the last answer.
func awaitPinProbeOutcome(ctx context.Context, t *testing.T, admin client.Client, key types.NamespacedName, pin profilePin, policy string, want profilePinProbeOutcome) error {
	t.Helper()
	deadline := time.Now().Add(pinProbeActivation)
	for {
		err := sendPinProbe(ctx, t, admin, key, pin)
		if profilePinProbeOutcomeOf(err, key.Name, policy) == want {
			return err
		}
		if time.Now().After(deadline) {
			t.Fatalf("the probe's outcome did not become %d within %s (last: %v)", want, pinProbeActivation, err)
		}
		time.Sleep(pinProbePoll)
	}
}

// renderedPolicyReader is a reader holding the pin's rendered policy and
// binding: the operator's reads of them, while the API server serving the
// profile enforces whatever it holds, or nothing, as it does while a new
// policy is not in its admission cache or with the admission plugin off.
func renderedPolicyReader(t *testing.T, policyFile string) client.Reader {
	t.Helper()
	policy, binding := pinPolicyObjects(t, policyFile)
	return fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(policy, binding).Build()
}

// TestThePinProbeTellsAnEnforcedPolicyEnvtest: in a real API server, the
// pin reads in force only while the API server enforces the pin's policy.
// With the policy and binding as the chart renders them in the operator's
// reads but not enforced, the probe is admitted and the pin is not in force.
// With another policy refusing the probe, it is not in force either. Right
// after the pin's own policy is created, every read is not in force for the
// probe admitted until the API server loads it, and from then on in force,
// with the probe refused by the policy by name.
func TestThePinProbeTellsAnEnforcedPolicyEnvtest(t *testing.T) {
	for _, c := range pinProbeCases() {
		t.Run(c.name+", the policy not enforced", func(t *testing.T) {
			pinRepositories(t)
			admin, key := pinProbeServer(t, c)
			ctx := context.Background()
			if err := sendPinProbe(ctx, t, admin, key, c.pin); err != nil {
				t.Fatalf("the probe with no policy enforced: %v, want admitted", err)
			}
			checker := profilePinChecker{policies: renderedPolicyReader(t, c.policyFile), profiles: admin}
			read := checker.read(ctx, pinTestNS, c.pin)
			if want := profilePinProbeAdmitted; read.inForce() || read.notInForce != want {
				t.Errorf("the pin with its policy not enforced: %+v, want not in force: %q", read, want)
			}
		})
		t.Run(c.name+", the probe refused by another policy", func(t *testing.T) {
			pinRepositories(t)
			admin, key := pinProbeServer(t, c)
			ctx := context.Background()
			createNoToolsPolicy(ctx, t, admin, pinProbeOtherPolicy)
			err := awaitPinProbeOutcome(ctx, t, admin, key, c.pin, pinProbeOtherPolicy, profilePinProbeRefusedByPolicyOutcome)
			t.Logf("the probe refused by another policy: %v", err)
			if got := profilePinProbeOutcomeOf(err, key.Name, c.pin.policy); got != profilePinProbeRefusedElsewhereOutcome {
				t.Errorf("the probe refused by another policy: outcome %d for the pin's policy, want refused elsewhere", got)
			}
			checker := profilePinChecker{policies: renderedPolicyReader(t, c.policyFile), profiles: admin}
			read := checker.read(ctx, pinTestNS, c.pin)
			if want := fmt.Sprintf(profilePinProbeRefusedAnother, key.Name, c.pin.policy); read.inForce() || read.notInForce != want {
				t.Errorf("the pin with the probe refused by another policy: %+v, want not in force: %q", read, want)
			}
		})
		t.Run(c.name+", right after the policy is created", func(t *testing.T) {
			pinRepositories(t)
			admin, key := pinProbeServer(t, c)
			ctx := context.Background()
			checker := profilePinChecker{policies: admin, profiles: admin}
			applyAdmissionPolicyFile(ctx, t, admin, c.policyFile)
			admitted := profilePinProbeAdmitted
			deadline := time.Now().Add(pinProbeActivation)
			notInForce := 0
			for {
				read := checker.read(ctx, pinTestNS, c.pin)
				if read.inForce() {
					break
				}
				if read.notInForce != admitted {
					t.Fatalf("a read right after the policy was created: %+v, want in force or not for the probe admitted", read)
				}
				notInForce++
				if time.Now().After(deadline) {
					t.Fatalf("the pin did not read in force within %s of the policy's creation", pinProbeActivation)
				}
				time.Sleep(pinProbePoll)
			}
			t.Logf("%d reads not in force, for the probe admitted, before the API server enforced the policy", notInForce)
			// Once in force, the API server enforces the policy: the probe is
			// refused by it, by name, and the pin stays in force.
			err := sendPinProbe(ctx, t, admin, key, c.pin)
			t.Logf("the probe with the policy enforced: %v", err)
			if got := profilePinProbeOutcomeOf(err, key.Name, c.pin.policy); got != profilePinProbeRefusedByPolicyOutcome {
				t.Errorf("the probe after an in-force read: outcome %d (%v), want refused by the pin's policy", got, err)
			}
			if read := checker.read(ctx, pinTestNS, c.pin); !read.inForce() {
				t.Errorf("the pin read again: %+v, want in force", read)
			}
		})
	}
}

// TestThePinProbeIsRefusedByTheValidationItNamesEnvtest ties each pin's
// probe to the validation of the policy copy it names (probe.refusedBy):
// with the pin's rendered policy holding that validation alone, the API
// server admits the empty dry-run of the pinned profile and refuses the
// probe, by the policy's name.
func TestThePinProbeIsRefusedByTheValidationItNamesEnvtest(t *testing.T) {
	for _, c := range pinProbeCases() {
		t.Run(c.name, func(t *testing.T) {
			pinRepositories(t)
			admin, key := pinProbeServer(t, c)
			ctx := context.Background()
			policy, binding := pinPolicyObjects(t, c.policyFile)
			forbidden := metav1.StatusReasonForbidden
			policy.Spec.Validations = []admissionregistrationv1.Validation{{Expression: c.pin.probe.refusedBy, Reason: &forbidden}}
			mustCreate(ctx, t, admin, policy)
			mustCreate(ctx, t, admin, binding)
			err := awaitPinProbeOutcome(ctx, t, admin, key, c.pin, c.pin.policy, profilePinProbeRefusedByPolicyOutcome)
			t.Logf("the probe against its validation alone: %v", err)
			var live agentv1alpha1.AgentProfile
			if err := admin.Get(ctx, key, &live); err != nil {
				t.Fatal(err)
			}
			if err := pinDryRunPatch(ctx, admin, key, profilePinDryRunPatch(live.ResourceVersion)); err != nil {
				t.Errorf("the empty dry-run of the pinned profile against the probe's validation alone: %v, want admitted", err)
			}
		})
	}
}

// createNoToolsPolicy creates a policy named name, bound by the same name,
// that refuses any spec.tools entry on every AgentProfile.
func createNoToolsPolicy(ctx context.Context, t *testing.T, admin client.Client, name string) {
	t.Helper()
	fail := admissionregistrationv1.Fail
	forbidden := metav1.StatusReasonForbidden
	mustCreate(ctx, t, admin, &admissionregistrationv1.ValidatingAdmissionPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec: admissionregistrationv1.ValidatingAdmissionPolicySpec{
			FailurePolicy: &fail,
			MatchConstraints: &admissionregistrationv1.MatchResources{ResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{
				RuleWithOperations: admissionregistrationv1.RuleWithOperations{
					Operations: []admissionregistrationv1.OperationType{admissionregistrationv1.Create, admissionregistrationv1.Update},
					Rule: admissionregistrationv1.Rule{
						APIGroups: []string{agentv1alpha1.GroupVersion.Group}, APIVersions: []string{"*"}, Resources: []string{profilePinAgentProfileResource},
					},
				},
			}}},
			Validations: []admissionregistrationv1.Validation{{Expression: profilePinHelpersToolsRule, Reason: &forbidden, Message: "no tools"}},
		},
	})
	mustCreate(ctx, t, admin, &admissionregistrationv1.ValidatingAdmissionPolicyBinding{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec: admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec{
			PolicyName:        name,
			ValidationActions: []admissionregistrationv1.ValidationAction{admissionregistrationv1.Deny},
		},
	})
}

// TestAnUnenforcedPinPolicyTellsTheWayOutEnvtest: with both entries'
// admissionPolicy true, the operator seeing both policies and bindings as the
// chart renders them, and the API server enforcing neither (as with the
// ValidatingAdmissionPolicy admission plugin off), both pins read not in
// force, and the BuiltinSchedules condition gives, for the fleet-audit
// schedules and for the helper routes alike, the fixed reason that says how
// to get out of it.
func TestAnUnenforcedPinPolicyTellsTheWayOutEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	for _, c := range pinProbeCases() {
		mustCreate(ctx, t, admin, c.pinned(t))
	}
	helpersPolicy, helpersBinding := pinPolicyObjects(t, helpersPinPolicyFile)
	auditPolicy, auditBinding := pinPolicyObjects(t, fleetAuditPinPolicyFile)
	policies := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(helpersPolicy, helpersBinding, auditPolicy, auditBinding).Build()
	r := &PlatformAgentReconciler{Client: admin, APIReader: policies, Scheme: scheme}
	agent := pinTestAgent(pinRoutes()...)

	routes := r.helpersPinForBroker(ctx, agent)
	rows, problems := r.rowsWithProfilePins(ctx, agent, pinRows())
	problems = problems.helpersRoutes(agent, routes)
	for _, read := range []profilePinRead{routes, r.readProfilePin(ctx, agent, fleetAuditProfilePin)} {
		if read.inForce() || read.notInForce != profilePinProbeAdmitted {
			t.Errorf("a pin whose policy the API server doesn't enforce: %+v, want not in force: %q", read, profilePinProbeAdmitted)
		}
	}
	for _, row := range rows {
		if row.Spec.ProfileRef.Name == fleetAuditProfileName && !row.PinNotInForce {
			t.Errorf("the row %s on the fleet-audit profile is not held back", row.Name)
		}
	}
	cond := problems.onto(agent, nil)
	if cond == nil {
		t.Fatal("no BuiltinSchedules condition")
	}
	schedules := fmt.Sprintf(profilePinConditionFormat, fleetAuditProfileName, profilePinProbeAdmitted, fmt.Sprintf(profilePinSuspendedFormat, pinRowFirst+profilePinNameSeparator+pinRowSecond))
	helperRoutes := fmt.Sprintf(profilePinConditionFormat, helpersProfileName, profilePinProbeAdmitted, profilePinRoutesOff)
	if cond.Reason != builtinSchedulesReasonProfilePinNotInForce || cond.Message != schedules+profilePinPartSeparator+helperRoutes {
		t.Errorf("the condition: %s %q, want %s %q", cond.Reason, cond.Message, builtinSchedulesReasonProfilePinNotInForce, schedules+profilePinPartSeparator+helperRoutes)
	}
}

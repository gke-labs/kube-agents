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

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The AgentSchedule reconciler's fire-time refusal for a schedule on a pinned
// profile (scheduleProfilePinRefusal), on the schedule fixture: its schedule
// is on the fleet-audit profile.

const pinRunNowToken = "once"

// pinFailingReader fails each read of a pin's policy or binding with err.
type pinFailingReader struct {
	client.Reader
	err error
}

func (r pinFailingReader) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if key.Name == fleetAuditProfilePinPolicyName || key.Name == helpersProfilePinPolicyName {
		return r.err
	}
	return r.Reader.Get(ctx, key, obj, opts...)
}

// pinScheduleFixture is the schedule fixture with env as the PlatformAgent's
// spec.deployment.env, a recorder, and the rendered policy and binding in
// policyFile in the API reader ("" for none).
func pinScheduleFixture(t *testing.T, mutate func(*agentv1alpha1.AgentSchedule), policyFile string, env ...corev1.EnvVar) (*scheduleFixture, *record.FakeRecorder) {
	t.Helper()
	pinRepositories(t)
	f := newScheduleFixture(t, mutate)
	// The fixture's fleet-audit profile, with its images in the repositories
	// the rendered policy and the operator env name.
	harness, persona := helpersPolicyRepositories(t, fleetAuditPinPolicyFile)
	var profile agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: fleetAuditProfileName}, &profile); err != nil {
		t.Fatal(err)
	}
	profile.Spec.Harness.Image, profile.Spec.Persona.Image = harness+":1.2.3", persona+":1.2.3"
	if err := f.c.Update(context.Background(), &profile); err != nil {
		t.Fatal(err)
	}
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKeyFromObject(scheduleAgent()), &agent); err != nil {
		t.Fatal(err)
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: env}
	if err := f.c.Update(context.Background(), &agent); err != nil {
		t.Fatal(err)
	}
	if policyFile != "" {
		pinInstallPolicy(t, f, policyFile)
	}
	rec := record.NewFakeRecorder(pinTestEventBuffer)
	f.r.Recorder = rec
	return f, rec
}

// pinInstallPolicy puts the rendered policy and binding in policyFile in the
// fixture's API reader.
func pinInstallPolicy(t *testing.T, f *scheduleFixture, policyFile string) {
	t.Helper()
	policy, binding := pinPolicyObjects(t, policyFile)
	writer := f.r.APIReader.(client.Client)
	for _, obj := range []client.Object{policy, binding} {
		if err := writer.Create(context.Background(), obj); err != nil {
			t.Fatal(err)
		}
	}
}

// pinAnnotateRunNow asks the fixture's schedule for a run now.
func pinAnnotateRunNow(t *testing.T, f *scheduleFixture) {
	t.Helper()
	s := f.get(t)
	if s.Annotations == nil {
		s.Annotations = map[string]string{}
	}
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = pinRunNowToken
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
}

// pinRefused checks the fixture's schedule reads Accepted=False
// ProfilePinNotInForce with a message that names policy and nothing more of
// why, and that nothing was submitted.
func pinRefused(t *testing.T, f *scheduleFixture, what, policy string) {
	t.Helper()
	cond := acceptedOf(t, f)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonProfilePinNotInForce {
		t.Fatalf("%s: Accepted = %+v, want False/%s", what, cond, agentScheduleReasonProfilePinNotInForce)
	}
	if !strings.Contains(cond.Message, policy) || strings.Contains(cond.Message, "not in the cluster") || strings.Contains(cond.Message, "could not read") {
		t.Errorf("%s: the message %q should name %s and say nothing else of it", what, cond.Message, policy)
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("%s: sends = %v, want none", what, f.gw.sends)
	}
}

// A built-in on the fleet-audit profile, while the chart says the pin ships
// and it is not in force: its run-now is refused and marked handled, with a
// Warning, its due slot doesn't fire, and the schedule is looked at again in
// profilePinRetry. Once the policy and binding are in, the next pass accepts
// it and the next slot runs; the run-now handled meanwhile doesn't.
func TestARunNowOnAFleetAuditBuiltinIsRefusedWhileItsPinIsNotInForce(t *testing.T) {
	f, rec := pinScheduleFixture(t, nil, "", pinEnv(fleetAuditProfilePinExpectedEnv))
	pinAnnotateRunNow(t, f)
	res := f.at(t, hourAt(0, 45))
	pinRefused(t, f, "run-now, not in force", fleetAuditProfilePinPolicyName)
	if s := f.get(t); s.Status.LastHandledRunNow != pinRunNowToken || s.Status.PendingSlot != nil {
		t.Errorf("run-now, not in force: status = %+v, want the token handled and no slot claimed", s.Status)
	}
	if res.RequeueAfter != profilePinRetry {
		t.Errorf("run-now, not in force: requeue = %v, want %v", res.RequeueAfter, profilePinRetry)
	}
	if events := drainEvents(rec); len(eventsNaming(events, agentScheduleEventRunNowIgnored, pinRunNowToken)) != 1 {
		t.Errorf("run-now, not in force: events = %q, want one %s", events, agentScheduleEventRunNowIgnored)
	}
	f.at(t, hourAt(1, 0))
	pinRefused(t, f, "a slot due, not in force", fleetAuditProfilePinPolicyName)

	pinInstallPolicy(t, f, fleetAuditPinPolicyFile)
	f.at(t, hourAt(2, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("in force: Accepted = %+v, want True", cond)
	}
	if len(f.gw.sends) != 1 || strings.HasPrefix(f.gw.sends[0], scheduleRunNowKeyPrefixForTest) {
		t.Fatalf("in force: sends = %v, want the slot alone", f.gw.sends)
	}
}

// scheduleRunNowKeyPrefixForTest begins a run-now's idempotency key
// (runNowKey).
const scheduleRunNowKeyPrefixForTest = "run-now/"

// A user schedule on the fleet-audit profile reads ProfilePinNotInForce while
// the pin is expected and not in force, and its run-now is marked handled;
// once the pin is in force it reads what it reads today.
func TestAUserScheduleOnFleetAuditIsRefusedWhileItsPinIsNotInForce(t *testing.T) {
	f, _ := pinScheduleFixture(t, userScheduleMut(true), "", pinEnv(fleetAuditProfilePinExpectedEnv))
	pinAnnotateRunNow(t, f)
	f.at(t, hourAt(0, 45))
	pinRefused(t, f, "user schedule, not in force", fleetAuditProfilePinPolicyName)
	if s := f.get(t); s.Status.LastHandledRunNow != pinRunNowToken {
		t.Errorf("user schedule, not in force: the run-now %q was not marked handled (%q)", pinRunNowToken, s.Status.LastHandledRunNow)
	}

	pinInstallPolicy(t, f, fleetAuditPinPolicyFile)
	f.at(t, hourAt(1, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("user schedule, in force: Accepted = %+v, want %s as today", cond, agentScheduleReasonUserDeferred)
	}
}

// Where the chart says the fleet-audit pin does not ship, a schedule on the
// profile runs as it does today, with no policy in the cluster.
func TestAScheduleOnFleetAuditRunsAsTodayWhereItsPinIsNotExpected(t *testing.T) {
	for name, env := range map[string][]corev1.EnvVar{
		"no entry":      nil,
		"another value": {{Name: fleetAuditProfilePinExpectedEnv, Value: "0"}},
		"helper routes": pinRoutes(),
	} {
		f, _ := pinScheduleFixture(t, nil, "", env...)
		pinAnnotateRunNow(t, f)
		f.at(t, hourAt(0, 45))
		if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
			t.Fatalf("%s: Accepted = %+v, want True", name, cond)
		}
		if len(f.gw.sends) != 1 || !strings.HasPrefix(f.gw.sends[0], scheduleRunNowKeyPrefixForTest) {
			t.Fatalf("%s: sends = %v, want the run-now", name, f.gw.sends)
		}
	}
}

// A read of the policy that fails is not in force: the schedule is refused,
// never run on an earlier reading.
func TestAFleetAuditPinReadThatFailsRefusesTheSchedule(t *testing.T) {
	f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile, pinEnv(fleetAuditProfilePinExpectedEnv))
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("in force: Accepted = %+v, want True", cond)
	}
	f.r.APIReader = pinFailingReader{Reader: f.r.APIReader, err: apierrors.NewServiceUnavailable("busy")}
	f.at(t, hourAt(1, 0))
	pinRefused(t, f, "read failing", fleetAuditProfilePinPolicyName)
}

// A schedule on the helpers profile is refused while the helper routes are
// requested and the helpers pin is not in force, and runs while it is in
// force, or where the routes are not requested.
func TestAScheduleOnHelpersFollowsTheHelpersPinWhileTheRoutesAreRequested(t *testing.T) {
	onHelpers := func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.ProfileRef.Name = helpersProfileName
		s.Spec.Script, s.Spec.Prompt = saRoleWatchScript, ""
	}
	withHelpersProfile := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		p := pinnedHelpersProfileFor(t)
		p.Namespace = "kubeagents-system"
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierUnattended}
		if err := f.c.Create(context.Background(), p); err != nil {
			t.Fatal(err)
		}
	}
	for name, c := range map[string]struct {
		env     []corev1.EnvVar
		policy  string
		refused bool
	}{
		"routes requested, not in force": {pinRoutes(), "", true},
		"routes requested, in force":     {pinRoutes(), helpersPinPolicyFile, false},
		"routes not requested":           {nil, "", false},
	} {
		f, _ := pinScheduleFixture(t, onHelpers, c.policy, c.env...)
		withHelpersProfile(t, f)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if c.refused {
			pinRefused(t, f, name, helpersProfilePinPolicyName)
			continue
		}
		if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue || len(f.gw.sends) != 1 {
			t.Errorf("%s: Accepted = %+v, sends = %v, want True and the slot", name, cond, f.gw.sends)
		}
	}
}

// A fleet-audit profile being deleted, held by a finalizer, is not absent:
// the pin is not in force and the schedule is refused.
func TestAScheduleOnAFleetAuditProfileBeingDeletedIsRefused(t *testing.T) {
	f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile, pinEnv(fleetAuditProfilePinExpectedEnv))
	var profile agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: fleetAuditProfileName}, &profile); err != nil {
		t.Fatal(err)
	}
	profile.Finalizers = []string{"kubeagents.x-k8s.io/agentprofile-finalizer"}
	if err := f.c.Update(context.Background(), &profile); err != nil {
		t.Fatal(err)
	}
	if err := f.c.Delete(context.Background(), &profile); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	pinRefused(t, f, "profile being deleted", fleetAuditProfilePinPolicyName)
}

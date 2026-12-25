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
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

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
	// The reconciler's writes go to an API server that enforces each pin's
	// policy once it is installed: the pin probe is refused by it.
	f.r.Client = pinEnforcingClient(f.c.(client.WithWatch), f.r.APIReader)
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

// A built-in on the fleet-audit profile, while the pin document says the policy ships
// and it is not in force: its run-now is refused and marked handled, with a
// Warning, its due slot doesn't fire, and the schedule is looked at again in
// profilePinRetry. Once the policy and binding are in, the next pass accepts
// it and the next slot runs; the run-now handled meanwhile doesn't.
func TestARunNowOnAFleetAuditBuiltinIsRefusedWhileItsPinIsNotInForce(t *testing.T) {
	f, rec := pinScheduleFixture(t, nil, "")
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
	f, _ := pinScheduleFixture(t, userScheduleMut(true), "")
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

// Where the pin document says the fleet-audit policy does not ship, a
// schedule on the profile runs as it does today, with no policy in the
// cluster and none read.
func TestAScheduleOnFleetAuditRunsAsTodayWhereItsPinIsNotExpected(t *testing.T) {
	for name, env := range map[string][]corev1.EnvVar{
		"no route switches": nil,
		"helper routes":     pinRoutes(),
	} {
		f, _ := pinScheduleFixture(t, nil, "", env...)
		pinRepositories(t, pinAdmissionPolicy(fleetAuditProfileName, false))
		f.r.APIReader = pinFailingReader{Reader: f.r.APIReader, err: errors.New("the policy was read")}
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

// With no pin document, as on an install made without the chart, a schedule
// on the fleet-audit profile runs as it would without the policy, with no
// read of the policy; with a malformed document it is refused as not in
// force. A schedule on any other profile runs as it does today either way,
// and with the document in place, also beside a helpers profile whose pin
// waits for the document.
func TestThePinDocumentGatesOnlyPinnedProfilesSchedules(t *testing.T) {
	unset := func(t *testing.T) { t.Setenv(profilePinsEnv, "") }
	malformed := func(t *testing.T) { t.Setenv(profilePinsEnv, "{") }
	present := func(t *testing.T) {}
	onOther := func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Spec.ProfileRef.Name = "another-profile"
	}
	withOtherProfile := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		var p agentv1alpha1.AgentProfile
		if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: fleetAuditProfileName}, &p); err != nil {
			t.Fatal(err)
		}
		other := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "another-profile", Namespace: p.Namespace}, Spec: p.Spec}
		if err := f.c.Create(context.Background(), other); err != nil {
			t.Fatal(err)
		}
	}
	withHelpers := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		p := pinnedHelpersProfileFor(t)
		p.Namespace = "kubeagents-system"
		if err := f.c.Create(context.Background(), p); err != nil {
			t.Fatal(err)
		}
	}
	for name, c := range map[string]struct {
		doc     func(t *testing.T)
		other   bool
		helpers bool
		refused string
	}{
		"fleet-audit, no document":                        {doc: unset},
		"another profile, no document, helpers installed": {doc: unset, other: true, helpers: true},
		"fleet-audit, malformed document":                 {doc: malformed, refused: fleetAuditProfilePinPolicyName},
		"another profile, no document":                    {doc: unset, other: true},
		"another profile, malformed":                      {doc: malformed, other: true},
		"another profile, document":                       {doc: present, other: true},
	} {
		t.Run(name, func(t *testing.T) {
			mutate := func(*agentv1alpha1.AgentSchedule) {}
			if c.other {
				mutate = onOther
			}
			f, _ := pinScheduleFixture(t, mutate, "")
			if c.other {
				withOtherProfile(t, f)
			}
			if c.helpers {
				withHelpers(t, f)
			}
			if c.other || c.refused == "" {
				f.r.APIReader = pinFailingReader{Reader: f.r.APIReader, err: errors.New("the policy was read")}
			}
			c.doc(t)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			cond := acceptedOf(t, f)
			if c.refused != "" {
				pinRefused(t, f, name, c.refused)
				return
			}
			if cond == nil || cond.Reason == agentScheduleReasonProfilePinNotInForce {
				t.Fatalf("Accepted = %+v, want what it reads without the pin", cond)
			}
			if !c.other && (cond.Status != metav1.ConditionTrue || len(f.gw.sends) != 1) {
				t.Fatalf("Accepted = %+v, sends = %v, want True and the slot", cond, f.gw.sends)
			}
		})
	}
}

// A read of the policy that fails is not in force: the schedule is refused,
// never run on an earlier reading.
func TestAFleetAuditPinReadThatFailsRefusesTheSchedule(t *testing.T) {
	f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("in force: Accepted = %+v, want True", cond)
	}
	f.r.APIReader = pinFailingReader{Reader: f.r.APIReader, err: apierrors.NewServiceUnavailable("busy")}
	f.at(t, hourAt(1, 0))
	pinRefused(t, f, "read failing", fleetAuditProfilePinPolicyName)
}

// A schedule on the helpers profile is refused while the pin document says
// the helpers policy ships and it is not in force, route switches or not, or
// while the route switches are requested and the document says it doesn't
// ship; it runs while the policy is in force, or where the document says it
// doesn't ship and no route switch is requested.
func TestAScheduleOnHelpersFollowsTheHelpersPin(t *testing.T) {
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
		env         []corev1.EnvVar
		policy      string
		notExpected bool
		noDocument  bool
		refused     bool
	}{
		"routes requested, not in force":     {env: pinRoutes(), refused: true},
		"routes requested, in force":         {env: pinRoutes(), policy: helpersPinPolicyFile},
		"routes not requested, not in force": {refused: true},
		"routes not requested, in force":     {policy: helpersPinPolicyFile},
		"not expected, routes requested":     {env: pinRoutes(), notExpected: true, refused: true},
		"not expected":                       {notExpected: true},
		"no document, routes requested":      {env: pinRoutes(), policy: helpersPinPolicyFile, noDocument: true, refused: true},
		"no document":                        {policy: helpersPinPolicyFile, noDocument: true, refused: true},
	} {
		f, _ := pinScheduleFixture(t, onHelpers, c.policy, c.env...)
		withHelpersProfile(t, f)
		if c.notExpected {
			pinRepositories(t, pinAdmissionPolicy(helpersProfileName, false))
		}
		if c.noDocument {
			t.Setenv(profilePinsEnv, "")
		}
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if c.refused && c.noDocument {
			pinRefused(t, f, name, profilePinNoDocument)
			continue
		}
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
	f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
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

// pinRemovePolicy takes the policy and binding out of the fixture's API
// reader.
func pinRemovePolicy(t *testing.T, f *scheduleFixture, policyFile string) {
	t.Helper()
	policy, binding := pinPolicyObjects(t, policyFile)
	writer := f.r.APIReader.(client.Client)
	for _, obj := range []client.Object{policy, binding} {
		if err := writer.Delete(context.Background(), obj); err != nil {
			t.Fatal(err)
		}
	}
}

// A run in flight on the fleet-audit profile when its pin stops being in
// force is still tracked and still stopped: an admin's stop token ends it
// through the gateway, and its canceled terminal settles it, while the
// schedule reads ProfilePinNotInForce throughout.
func TestAnAdminStopEndsARunInFlightWhileItsPinIsNotInForce(t *testing.T) {
	f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	active := f.get(t).Status.ActiveTaskID
	if active == "" {
		t.Fatal("in force: no run in flight")
	}
	pinRemovePolicy(t, f, fleetAuditPinPolicyFile)
	f.gw.sends = nil
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 2))
	pinRefused(t, f, "a stop, not in force", fleetAuditProfilePinPolicyName)
	if s := f.get(t); len(f.stopper.stops) != 1 || f.stopper.stops[0] != active || s.Status.LastHandledStop != "s1" {
		t.Fatalf("a stop, not in force: stops = %v, lastHandledStop = %q, want %s stopped and the token handled", f.stopper.stops, s.Status.LastHandledStop, active)
	}
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: scheduleOutcomeFor(a2aStateCanceled), CompletedAt: hourAt(1, 4)}
	f.at(t, hourAt(1, 5))
	pinRefused(t, f, "the canceled terminal, not in force", fleetAuditProfilePinPolicyName)
	if s := f.get(t); s.Status.ActiveTaskID != "" || len(s.Status.RecentRuns) != 1 || s.Status.RecentRuns[0].Outcome != agentv1alpha1.AgentScheduleOutcomeCancelled {
		t.Fatalf("the canceled terminal, not in force: status = %+v, want the run settled Cancelled", s.Status)
	}
}

// A slot claimed while the pin was in force, and not yet taken by the gateway
// when the pin stops being in force, is dropped at the refusal: it is not
// sent once the pin is in force again, and the schedule's next slot is the
// one after it. A run-now claimed the same way is marked handled.
func TestAClaimedSlotIsDroppedWhenItsPinStopsBeingInForce(t *testing.T) {
	for _, runNow := range []bool{false, true} {
		name := map[bool]string{false: "a cadence slot", true: "a run-now"}[runNow]
		t.Run(name, func(t *testing.T) {
			f, _ := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
			f.at(t, hourAt(0, 45))
			f.gw.err = fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
			if runNow {
				pinAnnotateRunNow(t, f)
				f.at(t, hourAt(0, 50))
			} else {
				f.at(t, hourAt(1, 0))
			}
			if f.get(t).Status.PendingSlot == nil {
				t.Fatal("in force, the gateway down: no slot claimed")
			}
			pinRemovePolicy(t, f, fleetAuditPinPolicyFile)
			f.gw.err = nil
			f.gw.sends = nil
			f.at(t, hourAt(1, 1))
			pinRefused(t, f, "the claim, not in force", fleetAuditProfilePinPolicyName)
			s := f.get(t)
			if s.Status.PendingSlot != nil {
				t.Fatalf("the claim, not in force: PendingSlot = %+v, want it dropped", s.Status.PendingSlot)
			}
			if runNow && s.Status.LastHandledRunNow != pinRunNowToken {
				t.Errorf("the run-now claim, not in force: lastHandledRunNow = %q, want %q", s.Status.LastHandledRunNow, pinRunNowToken)
			}

			pinInstallPolicy(t, f, fleetAuditPinPolicyFile)
			f.at(t, hourAt(1, 30))
			if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
				t.Fatalf("in force again: Accepted = %+v, want True", cond)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("in force again: sends = %v, want the dropped claim not sent", f.gw.sends)
			}
			f.at(t, hourAt(2, 0))
			if want := slotKey(f.get(t), hourAt(2, 0)); len(f.gw.sends) != 1 || f.gw.sends[0] != want {
				t.Fatalf("the next slot: sends = %v, want [%s]", f.gw.sends, want)
			}
		})
	}
}

// A claim dropped at the refusal after a submission the gateway took and
// didn't answer gets one Warning naming the slot (its time, or the run-now
// token) and the submission's idempotency key: the gateway may have started
// the run. A claim whose submission never reached the gateway, or that the
// gateway refused, gets none.
func TestADroppedClaimWhoseSubmissionGotNoAnswerIsReported(t *testing.T) {
	noAnswer := fmt.Errorf("%w: %w: no answer", ErrScheduleGatewayUnavailable, ErrScheduleSubmitOutcomeUnknown)
	neverSent := fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
	for name, c := range map[string]struct {
		err    error
		runNow bool
		warned bool
	}{
		"a cadence slot, no answer":  {err: noAnswer, warned: true},
		"a run-now, no answer":       {err: noAnswer, runNow: true, warned: true},
		"a cadence slot, never sent": {err: neverSent},
		"a run-now, never sent":      {err: neverSent, runNow: true},
	} {
		t.Run(name, func(t *testing.T) {
			f, rec := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
			f.at(t, hourAt(0, 45))
			f.gw.err = c.err
			if c.runNow {
				pinAnnotateRunNow(t, f)
				f.at(t, hourAt(0, 50))
			} else {
				f.at(t, hourAt(1, 0))
			}
			claim := f.get(t).Status.PendingSlot
			if claim == nil || claim.SubmitOutcomeUnknown != c.warned {
				t.Fatalf("in force, the submission failing: PendingSlot = %+v, want one with submitOutcomeUnknown %v", claim, c.warned)
			}
			drainEvents(rec)
			pinRemovePolicy(t, f, fleetAuditPinPolicyFile)
			f.gw.err = nil
			f.gw.sends = nil
			f.at(t, hourAt(1, 1))
			pinRefused(t, f, "the claim, not in force", fleetAuditProfilePinPolicyName)
			if s := f.get(t); s.Status.PendingSlot != nil {
				t.Fatalf("PendingSlot = %+v, want it dropped", s.Status.PendingSlot)
			}
			slot := "slot " + claim.SlotTime.UTC().Format(time.RFC3339)
			if c.runNow {
				slot = fmt.Sprintf("run-now %q", pinRunNowToken)
			}
			events := drainEvents(rec)
			got := eventsNaming(events, agentScheduleEventClaimDroppedOutcomeUnknown)
			if want := map[bool]int{true: 1, false: 0}[c.warned]; len(got) != want {
				t.Fatalf("events = %q, want %d %s", events, want, agentScheduleEventClaimDroppedOutcomeUnknown)
			}
			if c.warned && (!strings.Contains(got[0], slot) || !strings.Contains(got[0], claim.IdempotencyKey) || !strings.HasPrefix(got[0], corev1.EventTypeWarning)) {
				t.Errorf("event = %q, want a Warning naming %s and %s", got[0], slot, claim.IdempotencyKey)
			}
			f.at(t, hourAt(1, 2))
			if again := eventsNaming(drainEvents(rec), agentScheduleEventClaimDroppedOutcomeUnknown); len(again) != 0 {
				t.Errorf("the next pass: events = %q, want none", again)
			}
		})
	}

	// A claim the gateway refuses outright is dropped at the submission:
	// nothing is left for the refusal to drop or report.
	f, rec := pinScheduleFixture(t, nil, fleetAuditPinPolicyFile)
	f.at(t, hourAt(0, 45))
	f.gw.err = fmt.Errorf("%w (invalid): bad", errTriggerRefused)
	f.at(t, hourAt(1, 0))
	if claim := f.get(t).Status.PendingSlot; claim != nil {
		t.Fatalf("refused: PendingSlot = %+v, want none", claim)
	}
	pinRemovePolicy(t, f, fleetAuditPinPolicyFile)
	f.at(t, hourAt(1, 1))
	if got := eventsNaming(drainEvents(rec), agentScheduleEventClaimDroppedOutcomeUnknown); len(got) != 0 {
		t.Errorf("refused: events = %q, want none", got)
	}
}

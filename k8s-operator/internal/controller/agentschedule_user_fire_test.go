package controller

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/event"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// setRunClaims sets the fixture PlatformAgent's RunClaims condition to status
// (with its reason), or removes it when status is "".
func (f *scheduleFixture) setRunClaims(t *testing.T, status metav1.ConditionStatus) {
	t.Helper()
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), f.key, &agent); err != nil {
		// The fixture's agent and schedule share a namespace but not a name.
		key := f.key
		key.Name = "platform-agent"
		if err := f.c.Get(context.Background(), key, &agent); err != nil {
			t.Fatal(err)
		}
	}
	if status == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, runClaimsCondition)
	} else {
		reason := runClaimsReasonEnabled
		if status != metav1.ConditionTrue {
			reason = runClaimsReasonVersionUnknown
		}
		meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: runClaimsCondition, Status: status, Reason: reason, Message: "test"})
	}
	if err := f.c.Update(context.Background(), &agent); err != nil {
		t.Fatal(err)
	}
}

// An admitted user schedule with a creator fires once its PlatformAgent's run
// claims are on (#5624 Track 7): Accepted=True, UserScheduleAdmitted, and its
// slot is submitted under the user origin carrying its creator and schedule,
// so the gateway runs it at the creator's tier.
func TestAnAdmittedUserScheduleFiresOnceRunClaimsAreOn(t *testing.T) {
	f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	cond := acceptedOf(t, f)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != agentScheduleReasonUserAdmitted ||
		!strings.Contains(cond.Message, "its creator's tier") {
		t.Fatalf("Accepted = %+v, want True/%s at its creator's tier", cond, agentScheduleReasonUserAdmitted)
	}
	if len(f.gw.subs) != 1 {
		t.Fatalf("submissions = %d (%v), want the one slot", len(f.gw.subs), f.gw.sends)
	}
	sub := f.gw.subs[0]
	if f.gw.origins[0] != agentv1alpha1.AgentScheduleOriginUser {
		t.Errorf("origin %q, want %q", f.gw.origins[0], agentv1alpha1.AgentScheduleOriginUser)
	}
	if sub.Creator == nil || sub.Creator.Backend != "slack" || sub.Creator.Subject != testCreatorSubject {
		t.Errorf("creator %+v, want slack/%s", sub.Creator, testCreatorSubject)
	}
	if sub.Schedule.Namespace != "kubeagents-system" || sub.Schedule.Name != "compliance-audit" {
		t.Errorf("schedule ref %+v, want kubeagents-system/compliance-audit", sub.Schedule)
	}
}

// Without run claims in force (the condition absent, or False because the
// operator refused the field) an admitted user schedule stays deferred and
// submits nothing: the gateway would refuse every user run run_claims_off.
// The message says what it waits for.
func TestAnAdmittedUserScheduleStaysDeferredWithoutRunClaims(t *testing.T) {
	for _, c := range []struct {
		name   string
		status metav1.ConditionStatus
	}{{"absent", ""}, {"refused", metav1.ConditionFalse}} {
		t.Run(c.name, func(t *testing.T) {
			f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
			if c.status != "" {
				f.setRunClaims(t, c.status)
			}
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			cond := acceptedOf(t, f)
			if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonUserDeferred ||
				!strings.Contains(cond.Message, "run claims are on") {
				t.Fatalf("Accepted = %+v, want False/%s waiting for run claims", cond, agentScheduleReasonUserDeferred)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("sends = %v, want none", f.gw.sends)
			}
		})
	}
}

// The PlatformAgent watch passes an update whose run claims turned on or off,
// a status write the generation predicate drops, so a deferred user schedule
// is re-decided when they turn on rather than at an unrelated event; any other
// status write still passes nothing.
func TestRunClaimsTurningOnOrOffRequeuesTheSchedules(t *testing.T) {
	agentWith := func(status metav1.ConditionStatus, other string) *agentv1alpha1.PlatformAgent {
		a := &agentv1alpha1.PlatformAgent{}
		if status != "" {
			a.Status.Conditions = append(a.Status.Conditions, metav1.Condition{Type: runClaimsCondition, Status: status, Reason: runClaimsReasonEnabled})
		}
		if other != "" {
			a.Status.Conditions = append(a.Status.Conditions, metav1.Condition{Type: other, Status: metav1.ConditionTrue, Reason: "Test"})
		}
		return a
	}
	for _, c := range []struct {
		name     string
		old, new *agentv1alpha1.PlatformAgent
		want     bool
	}{
		{"turned on", agentWith("", ""), agentWith(metav1.ConditionTrue, ""), true},
		{"False to True", agentWith(metav1.ConditionFalse, ""), agentWith(metav1.ConditionTrue, ""), true},
		{"turned off", agentWith(metav1.ConditionTrue, ""), agentWith(metav1.ConditionFalse, ""), true},
		{"still on, another condition moved", agentWith(metav1.ConditionTrue, ""), agentWith(metav1.ConditionTrue, "Ready"), false},
		{"still off, another condition moved", agentWith("", ""), agentWith("", "Ready"), false},
	} {
		if got := runClaimsChanged.Update(event.UpdateEvent{ObjectOld: c.old, ObjectNew: c.new}); got != c.want {
			t.Errorf("%s: passed %v, want %v", c.name, got, c.want)
		}
	}
}

// Run claims turning on releases a deferred user schedule at its next pass.
func TestADeferredUserScheduleFiresAfterRunClaimsTurnOn(t *testing.T) {
	f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want deferred first", cond)
	}
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 50))
	f.at(t, hourAt(1, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("Accepted = %+v, want True once run claims are on", cond)
	}
	if len(f.gw.sends) != 1 {
		t.Fatalf("sends = %v, want the one slot", f.gw.sends)
	}
}

// A run-now on an admitted user schedule runs once run claims are on, and is
// still consumed with a Warning (not run) while they aren't.
func TestAUserSchedulesRunNowRunsOnlyWithRunClaims(t *testing.T) {
	for _, on := range []bool{true, false} {
		t.Run(map[bool]string{true: "run claims on", false: "run claims off"}[on], func(t *testing.T) {
			f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
			if on {
				f.setRunClaims(t, metav1.ConditionTrue)
			}
			f.at(t, hourAt(0, 45))
			s := f.get(t)
			s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
			if err := f.c.Update(context.Background(), s); err != nil {
				t.Fatal(err)
			}
			f.at(t, hourAt(0, 50))
			s = f.get(t)
			if s.Status.LastHandledRunNow != "t1" {
				t.Fatalf("run-now not handled: %+v", s.Status)
			}
			want := 0
			if on {
				want = 1
			}
			if len(f.gw.sends) != want {
				t.Fatalf("sends = %v, want %d", f.gw.sends, want)
			}
			if on && f.gw.sends[0] != "run-now/kubeagents-system/compliance-audit/t1" {
				t.Errorf("send %q, want the run-now key", f.gw.sends[0])
			}
		})
	}
}

// Run claims on change nothing for a user schedule that isn't admitted: each
// keeps its own reason and submits nothing.
func TestRunClaimsDontAdmitAUserScheduleThatIsntAdmitted(t *testing.T) {
	for _, c := range []struct {
		name  string
		mut   func(*agentv1alpha1.AgentSchedule)
		setup func(*testing.T, *scheduleFixture)
		want  string
	}{
		{"no creator", userScheduleMut(false), nil, agentScheduleReasonNeedsAdoption},
		{"stale policy uid", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "an-earlier-policy"
		}, nil, agentScheduleReasonNeedsAdoption},
		{"subject not a pseudonym", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "U0123ABCD"
		}, nil, agentScheduleReasonNeedsAdoption},
		{"blank subject", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "  "
		}, nil, agentScheduleReasonNeedsAdoption},
		{"no backend", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
		}, nil, agentScheduleReasonNeedsAdoption},
		{"too frequent", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Spec.Schedule = "* * * * *"
		}, nil, agentScheduleReasonUserLimitExceeded},
		{"profile missing", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Spec.ProfileRef.Name = "no-such-profile"
		}, nil, agentScheduleReasonProfileNotFound},
		{"scriptsOnly profile", userScheduleMut(true), func(t *testing.T, f *scheduleFixture) { f.setScriptsOnly(t, true) },
			agentScheduleReasonProfileScriptsOnly},
		{"creator policy missing", userScheduleMut(true), func(_ *testing.T, f *scheduleFixture) {
			f.r.CreatorPolicySignalled = func() bool { return false }
		}, agentScheduleReasonCreatorPolicyMissing},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := newScheduleFixture(t, c.mut, agentv1alpha1.AgentProfileTierRead)
			if c.setup != nil {
				c.setup(t, f)
			}
			f.setRunClaims(t, metav1.ConditionTrue)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != c.want {
				t.Fatalf("Accepted = %+v, want False/%s", cond, c.want)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("sends = %v, want none", f.gw.sends)
			}
		})
	}
}

// A built-in schedule fires as before whatever the run claims say.
func TestABuiltInScheduleFiresWhateverTheRunClaims(t *testing.T) {
	for _, on := range []bool{true, false} {
		t.Run(map[bool]string{true: "on", false: "off"}[on], func(t *testing.T) {
			f := newScheduleFixture(t, nil)
			if on {
				f.setRunClaims(t, metav1.ConditionTrue)
			}
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonValid {
				t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonValid)
			}
			if len(f.gw.sends) != 1 || f.gw.origins[0] != agentv1alpha1.AgentScheduleOriginBuiltin {
				t.Fatalf("sends = %v origins = %v, want one built-in slot", f.gw.sends, f.gw.origins)
			}
		})
	}
}

// Run claims don't touch a migrated schedule: it has no creator, so it is
// accepted by its own path (acceptMigrated, ScheduleValid) and anything it
// submits goes under the migrated origin, never the user one.
func TestRunClaimsLeaveAMigratedScheduleOnItsOwnPath(t *testing.T) {
	f := newScheduleFixture(t, migratedMut, agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended)
	pinFixtureProfile(t, f)
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != agentScheduleReasonValid {
		t.Fatalf("Accepted = %+v, want True/%s from the migrated path", cond, agentScheduleReasonValid)
	}
	for _, o := range f.gw.origins {
		if o == agentv1alpha1.AgentScheduleOriginUser {
			t.Fatalf("origins = %v, want none under the user origin", f.gw.origins)
		}
	}
}

// Nor do run claims let in a user schedule beyond the install's cap.
func TestRunClaimsDontAdmitAUserScheduleOverTheCap(t *testing.T) {
	f, mk := capFixture(t)
	for i := range maxUserSchedules {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(1, 45))
	f.at(t, hourAt(2, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonUserLimitExceeded {
		t.Fatalf("Accepted = %+v, want False/%s", cond, agentScheduleReasonUserLimitExceeded)
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends = %v, want none", f.gw.sends)
	}
}

// A claim waiting on a gateway retry when run claims turn off is dropped, not
// held: held, it would be sent the moment they turn on again, however late
// (a slot past its starting deadline, or a run-now the user was meanwhile
// told was ignored). The drop is counted as a run-claims refusal and a
// Warning says so; turning run claims back on doesn't send it.
func TestAClaimPendingWhenRunClaimsTurnOffIsDropped(t *testing.T) {
	for _, runNow := range []bool{false, true} {
		t.Run(map[bool]string{false: "slot", true: "run-now"}[runNow], func(t *testing.T) {
			f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
			rec := record.NewFakeRecorder(8)
			f.r.Recorder = rec
			f.setRunClaims(t, metav1.ConditionTrue)
			f.at(t, hourAt(0, 45))
			f.gw.err = fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
			if runNow {
				s := f.get(t)
				s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
				if err := f.c.Update(context.Background(), s); err != nil {
					t.Fatal(err)
				}
				f.at(t, hourAt(0, 50))
			} else {
				f.at(t, hourAt(1, 0))
			}
			if f.get(t).Status.PendingSlot == nil {
				t.Fatal("no claim held on the gateway retry")
			}
			tried := len(f.gw.sends)
			dropped := f.gw.sends[tried-1]
			f.gw.err = nil
			f.setRunClaims(t, metav1.ConditionFalse)
			f.at(t, hourAt(1, 1))
			s := f.get(t)
			if s.Status.PendingSlot != nil || s.Status.SkipCounts.RunClaimsOff != 1 || len(f.gw.sends) != tried {
				t.Fatalf("status = %+v, sends = %v; want the claim dropped, counted, nothing sent", s.Status, f.gw.sends)
			}
			if runNow && s.Status.LastHandledRunNow != "t1" {
				t.Fatalf("lastHandledRunNow = %q, want the dropped run-now handled", s.Status.LastHandledRunNow)
			}
			select {
			case e := <-rec.Events:
				if !strings.Contains(e, "Warning") || !strings.Contains(e, agentScheduleEventClaimDropped) || !strings.Contains(e, "run claims turned off") {
					t.Fatalf("event = %q, want a ClaimDropped Warning", e)
				}
			default:
				t.Fatal("no Warning for the dropped claim")
			}
			// Back on inside the starting deadline: the dropped claim isn't
			// sent again (a run-now's 01:00 slot, never claimed, still runs);
			// the 02:00 slot runs as usual.
			f.setRunClaims(t, metav1.ConditionTrue)
			f.at(t, hourAt(1, 5))
			f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 30)}
			f.at(t, hourAt(1, 30))
			f.at(t, hourAt(2, 0))
			for _, k := range f.gw.sends[tried:] {
				if k == dropped {
					t.Fatalf("sends = %v, want the dropped claim %q not sent again", f.gw.sends, dropped)
				}
			}
			if last := f.gw.sends[len(f.gw.sends)-1]; last != slotKey(s, hourAt(2, 0)) {
				t.Fatalf("sends = %v, want the 02:00 slot last", f.gw.sends)
			}
		})
	}
}

// A run in flight when run claims turn off is still tracked and still
// stoppable: a stop token reaches the gateway, and the run is settled when it
// ends or goes missing, rather than its activeTaskID going stale. Nothing new
// is submitted, and the schedule is polled while the run is in flight.
func TestARunInFlightWhenRunClaimsTurnOffIsStillTrackedAndStoppable(t *testing.T) {
	for _, c := range []struct {
		name    string
		end     ScheduleTaskState
		outcome string
	}{
		{"stopped", ScheduleTaskState{Found: true, Terminal: true, Outcome: scheduleOutcomeFor(a2aStateCanceled), CompletedAt: hourAt(1, 4)}, agentv1alpha1.AgentScheduleOutcomeCancelled},
		{"lost", ScheduleTaskState{Found: false}, agentv1alpha1.AgentScheduleOutcomeLost},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
			f.setRunClaims(t, metav1.ConditionTrue)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			active := f.get(t).Status.ActiveTaskID
			if active == "" {
				t.Fatal("no run in flight")
			}
			f.setRunClaims(t, metav1.ConditionFalse)
			f.annotateStop(t, "s1")
			res := f.at(t, hourAt(1, 2))
			s := f.get(t)
			if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
				t.Fatalf("Accepted = %+v, want deferred once run claims are off", cond)
			}
			if len(f.stopper.stops) != 1 || f.stopper.stops[0] != active || s.Status.LastHandledStop != "s1" {
				t.Fatalf("stops = %v, lastHandledStop = %q; want the run in flight stopped", f.stopper.stops, s.Status.LastHandledStop)
			}
			if s.Status.ActiveTaskID != active || res.RequeueAfter != agentScheduleActivePoll {
				t.Fatalf("activeTaskID = %q, requeue %v; want the run still tracked, polled", s.Status.ActiveTaskID, res.RequeueAfter)
			}
			f.tracker.state = c.end
			f.at(t, hourAt(1, 5))
			s = f.get(t)
			if s.Status.ActiveTaskID != "" || len(s.Status.RecentRuns) != 1 || s.Status.RecentRuns[0].Outcome != c.outcome {
				t.Fatalf("after the run ended: %+v, want it settled %s", s.Status, c.outcome)
			}
			if len(f.gw.sends) != 1 {
				t.Fatalf("sends = %v, want only the run started while run claims were on", f.gw.sends)
			}
		})
	}
}

// Run claims turning off after a schedule has fired stop its later slots.
func TestRunClaimsTurningOffAfterAFireStopTheNextSlots(t *testing.T) {
	f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 30)}
	f.at(t, hourAt(1, 30))
	f.setRunClaims(t, metav1.ConditionFalse)
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(3, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want deferred", cond)
	}
	if len(f.gw.sends) != 1 {
		t.Fatalf("sends = %v, want only the 01:00 slot", f.gw.sends)
	}
}

// A True RunClaims condition from an older generation still reads on
// (runClaimsOn documents why); False or absent reads off whatever its
// generation.
func TestRunClaimsOnIgnoresTheConditionsGeneration(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Generation: 3}}
	agent.Status.Conditions = []metav1.Condition{{Type: runClaimsCondition, Status: metav1.ConditionTrue, Reason: runClaimsReasonEnabled, ObservedGeneration: 2}}
	if !runClaimsOn(agent) {
		t.Error("a True condition from generation 2 on generation 3 reads off")
	}
	agent.Status.Conditions[0].Status = metav1.ConditionFalse
	if runClaimsOn(agent) {
		t.Error("a False condition reads on")
	}
	if runClaimsOn(nil) {
		t.Error("no agent reads on")
	}
}

// An admitted user schedule whose place under the cap counted migrated
// schedules by the provenance policy is still retried once run claims are on
// and it takes the fire path, as the deferred path retries it: nothing
// watches the policy, and its return would push the schedule past the cap.
func TestAnAdmittedScheduleCappedByMigratedNeighboursIsRetriedWithRunClaims(t *testing.T) {
	f, mk := capFixture(t)
	pinFixtureProfile(t, f)
	for i := range maxUserSchedules {
		mk(fmt.Sprintf("m%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), migratedMut)
	}
	f.setRunClaims(t, metav1.ConditionTrue)
	deleteProvenanceBinding(t, f)
	res := f.at(t, hourAt(1, 47))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != agentScheduleReasonUserAdmitted {
		t.Fatalf("policy gone, run claims on: Accepted = %+v, want True/%s", cond, agentScheduleReasonUserAdmitted)
	}
	if res.RequeueAfter <= 0 || res.RequeueAfter > creatorPolicyRetry {
		t.Fatalf("admitted on a policy-read cap verdict: RequeueAfter = %s, want within %s", res.RequeueAfter, creatorPolicyRetry)
	}
}

// A claim held on a gateway retry is resubmitted only after the pass's status
// is stored (#11140): the gateway takes a user schedule's run only for a
// schedule Accepted at its current generation, so a spec edited while the
// claim waits is judged and that verdict written before the retry reaches the
// gateway.
func TestAPendingRetryStoresTheCurrentAcceptedBeforeItSubmits(t *testing.T) {
	f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 45))
	f.gw.err = fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
	f.at(t, hourAt(1, 0))
	if f.get(t).Status.PendingSlot == nil {
		t.Fatal("no claim held on the gateway retry")
	}
	s := f.get(t)
	s.Spec.Prompt = "Run the compliance audit, edited."
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	edited := f.get(t)
	if edited.Generation == s.Generation {
		// The fake client may not bump generation on a spec write; do it
		// as the API server would.
		edited.Generation++
		if err := f.c.Update(context.Background(), edited); err != nil {
			t.Fatal(err)
		}
		edited = f.get(t)
	}
	var atSubmit []string
	f.gw.onSubmit = func(ScheduleSubmission) {
		stored := f.get(t)
		c := meta.FindStatusCondition(stored.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
		if c == nil || c.Status != metav1.ConditionTrue || c.ObservedGeneration != stored.Generation {
			atSubmit = append(atSubmit, fmt.Sprintf("stored Accepted %+v at generation %d", c, stored.Generation))
		}
	}
	f.gw.err = nil
	f.at(t, hourAt(1, 1))
	if len(atSubmit) != 0 {
		t.Fatalf("the retry reached the gateway before the current verdict was stored: %v", atSubmit)
	}
	if f.get(t).Status.PendingSlot != nil {
		t.Fatalf("the claim is still pending after the retry: %+v", f.get(t).Status)
	}
}

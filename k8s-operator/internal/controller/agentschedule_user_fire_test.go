package controller

import (
	"context"
	"strings"
	"testing"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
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
		name string
		mut  func(*agentv1alpha1.AgentSchedule)
		want string
	}{
		{"no creator", userScheduleMut(false), agentScheduleReasonNeedsAdoption},
		{"stale policy uid", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "an-earlier-policy"
		}, agentScheduleReasonNeedsAdoption},
		{"too frequent", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Spec.Schedule = "* * * * *"
		}, agentScheduleReasonUserLimitExceeded},
		{"profile missing", func(s *agentv1alpha1.AgentSchedule) {
			userScheduleMut(true)(s)
			s.Spec.ProfileRef.Name = "no-such-profile"
		}, agentScheduleReasonProfileNotFound},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := newScheduleFixture(t, c.mut, agentv1alpha1.AgentProfileTierRead)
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

// Run claims on leave a migrated schedule (marked, creatorless) exactly as
// before: it has no creator to run at, and its own path decides when it fires.
func TestRunClaimsLeaveAMigratedScheduleDeferred(t *testing.T) {
	f := newScheduleFixture(t, migratedMut, agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended)
	f.setRunClaims(t, metav1.ConditionTrue)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonUserDeferred ||
		!strings.Contains(cond.Message, "migrated") {
		t.Fatalf("Accepted = %+v, want False/%s as migrated", cond, agentScheduleReasonUserDeferred)
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends = %v, want none", f.gw.sends)
	}
}

package controller

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// keptOnlyMut turns the fixture's schedule into a record the Hermes cron
// import kept from a job it couldn't import to run (#10783): migrated, with
// a store-only code that isn't one that runs, store-only and suspended.
func keptOnlyMut(code string) func(*agentv1alpha1.AgentSchedule) {
	return func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Annotations[MigratedStoreOnlyAnnotation] = code
		s.Annotations[MigratedOriginalSHA256Annotation] = strings.Repeat("a", 64)
		s.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryLocal
		s.Spec.Suspend = true
	}
}

// A kept-only record never runs: whatever its code (an unknown one, or one
// a later release adds, included), and whatever spec.suspend says, since
// anyone who may write the schedule may resume it. Only the codes that run
// (migratedStoreOnlyRunnable) skip the hold. Default deny.
func TestAKeptOnlyRecordNeverRunsWhateverItsSuspend(t *testing.T) {
	for _, code := range []string{"script", "not-cron", "invalid", "out-of-bounds", "edited-builtin", "unreadable-store", "over-cap", "refused", "name-taken", "unlisted-profile", "a-code-from-a-later-release", ""} {
		for _, suspend := range []bool{true, false} {
			t.Run(fmt.Sprintf("%q suspend=%v", code, suspend), func(t *testing.T) {
				f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
					keptOnlyMut(code)(s)
					s.Spec.Suspend = suspend
				})
				f.at(t, hourAt(0, 45))
				cond := acceptedOf(t, f)
				if cond == nil || cond.Reason != agentScheduleReasonKeptOnly || !strings.Contains(cond.Message, MigratedKeptOnlyReason) {
					t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonKeptOnly)
				}
				if !strings.HasPrefix(migratedWaitsForAdoption(f.get(t)), MigratedKeptOnlyReason) {
					t.Fatalf("migratedWaitsForAdoption = %q, want the kept-only hold", migratedWaitsForAdoption(f.get(t)))
				}
			})
		}
	}
}

// The KeptOnly message says the original record is in the originals Secret
// only where the import stored it (the migrated-original mark); otherwise
// only its sha256 is kept, and the message says so.
func TestAKeptOnlyMessageSaysWhetherTheRecordIsStored(t *testing.T) {
	for _, stored := range []bool{false, true} {
		t.Run(fmt.Sprintf("stored=%v", stored), func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				keptOnlyMut("over-cap")(s)
				if stored {
					s.Annotations[MigratedOriginalAnnotation] = "user-a"
				}
			})
			f.at(t, hourAt(0, 45))
			want, not := keptOnlySHA256OnlyNote, keptOnlyStoredNote
			if stored {
				want, not = not, want
			}
			cond := acceptedOf(t, f)
			if cond == nil || !strings.HasSuffix(cond.Message, want) || strings.Contains(cond.Message, not) {
				t.Fatalf("Accepted = %+v, want a message ending %q", cond, want)
			}
		})
	}
}

// The only code that runs today is a delivery the CRD can't carry yet
// (I-1013 D): such a record runs store-only and switches to its target once
// the destination ships. It gets no kept-only hold, and its other holds lift
// as for any migrated job: the time-zone hold once spec.timeZone matches.
func TestAnUncarriedDeliveryRecordStaysLiftable(t *testing.T) {
	s := &agentv1alpha1.AgentSchedule{}
	s.Labels = map[string]string{}
	keptOnlyMut(MigratedStoreOnlyUncarriedDelivery)(s)
	s.Spec.Suspend = false
	if why := migratedWaitsForAdoption(s); why != "" {
		t.Fatalf("migratedWaitsForAdoption = %q, want none: an uncarried delivery runs", why)
	}
	s.Annotations[MigratedTimezoneAnnotation] = "America/Toronto"
	if why := migratedWaitsForAdoption(s); why != MigratedNonUTCReason {
		t.Fatalf("with a time zone: %q, want %q", why, MigratedNonUTCReason)
	}
	s.Spec.TimeZone = "America/Toronto"
	if why := migratedWaitsForAdoption(s); why != "" {
		t.Fatalf("time zone set: %q, want the hold lifted", why)
	}
	s.Annotations[MigratedPausedAnnotation] = "true"
	if why := migratedWaitsForAdoption(s); why != migratedPausedReason {
		t.Fatalf("paused: %q, want %q", why, migratedPausedReason)
	}

	f := newScheduleFixture(t, keptOnlyMut(MigratedStoreOnlyUncarriedDelivery))
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason == agentScheduleReasonKeptOnly || cond.Reason == agentScheduleReasonNeedsAdoption {
		t.Fatalf("Accepted = %+v, want admitted", cond)
	}
}

// A job on a profile the operator doesn't list keeps its original profile
// name (I-1047 A) and never runs, the profile's absence named; a profile of
// that name appearing later doesn't make it run.
func TestAnUnlistedProfileRecordNamesItsProfileAndNeverRuns(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		keptOnlyMut("unlisted-profile")(s)
		s.Spec.ProfileRef.Name = "gone-profile"
	})
	f.at(t, hourAt(0, 45))
	cond := acceptedOf(t, f)
	want := "its profile gone-profile is not an AgentProfile a user schedule may name"
	if cond == nil || cond.Reason != agentScheduleReasonKeptOnly || !strings.Contains(cond.Message, want) {
		t.Fatalf("Accepted = %+v, want %s naming %q", cond, agentScheduleReasonKeptOnly, want)
	}
	profile := testAgentProfile("kubeagents-system", "gone-profile", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierUnattended}
	})
	if err := f.c.Create(context.Background(), &profile); err != nil {
		t.Fatal(err)
	}
	s := f.get(t)
	s.Spec.Suspend = false
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonKeptOnly {
		t.Fatalf("after the profile appears and it is resumed: Accepted = %+v, want still %s", cond, agentScheduleReasonKeptOnly)
	}
}

// A kept-only record takes no place under the cap: with 31 admissible user
// schedules ahead and kept-only records older than all of them, the newest
// is still admitted.
func TestAKeptOnlyRecordTakesNoPlaceUnderTheCap(t *testing.T) {
	g, mk := capFixture(t)
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	for i, code := range []string{"script", "unlisted-profile", "a-code-from-a-later-release"} {
		mk(fmt.Sprintf("k%02d", i), "kubeagents-system", scheduleCreated.Add(-time.Duration(i+1)*time.Minute), func(s *agentv1alpha1.AgentSchedule) {
			keptOnlyMut(code)(s)
			s.Spec.Suspend = false
		})
	}
	// One with a creator stamped on it, so it no longer reads as migrated.
	mk("k-stamped", "kubeagents-system", scheduleCreated.Add(-10*time.Minute), func(s *agentv1alpha1.AgentSchedule) {
		keptOnlyMut("script")(s)
		userScheduleMut(true)(s)
		s.Annotations[MigratedStoreOnlyAnnotation] = "script"
		s.Spec.Suspend = false
	})
	g.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, g); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want admitted: a kept-only record took a place", cond)
	}
}

// The hold keys on the store-only code alone: a kept record that a creator
// was stamped on later (so it no longer reads as migrated) still never runs.
func TestAKeptOnlyRecordWithACreatorStillNeverRuns(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		keptOnlyMut("script")(s)
		userScheduleMut(true)(s)
		s.Annotations[MigratedStoreOnlyAnnotation] = "script"
		s.Spec.Suspend = false
	})
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonKeptOnly {
		t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonKeptOnly)
	}
}

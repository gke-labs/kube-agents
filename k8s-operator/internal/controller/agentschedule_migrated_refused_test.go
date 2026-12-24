/*
Copyright 2026 The Kube Agents Authors.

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
	"strings"
	"testing"
	"unicode/utf8"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// firingMigrated is a migrated schedule that fires: listed in the yield list
// with Off in effect, so its runs are submitted.
func firingMigrated(t *testing.T) (*scheduleFixture, *record.FakeRecorder) {
	t.Helper()
	f := newScheduleFixture(t, migratedMut)
	yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
	hermesCronOffInEffect(t, f, reasonHermesCronOff)
	rec := record.NewFakeRecorder(16)
	f.r.Recorder = rec
	return f, rec
}

var refusedByGateway = fmt.Errorf("%w (invalid): profile fleet-audit requires parameter namespace", errTriggerRefused)

func acceptedReason(t *testing.T, f *scheduleFixture) string {
	t.Helper()
	if c := acceptedOf(t, f); c != nil {
		return c.Reason
	}
	return ""
}

func eventsWith(rec *record.FakeRecorder, want string) int {
	n := 0
	for {
		select {
		case e := <-rec.Events:
			if strings.Contains(e, want) {
				n++
			}
		default:
			return n
		}
	}
}

// One refused run is counted and the schedule still fires; the second in a
// row stops it (Accepted=False, MigratedRunRefused), so it no longer reads as
// firing, its Hermes copy yields no more, and the cap leaves it out. A
// Warning names the job and the refusal.
func TestAMigratedScheduleTheGatewayKeepsRefusingStopsFiring(t *testing.T) {
	f, rec := firingMigrated(t)
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	s := f.get(t)
	if s.Status.MigratedRefused == nil || s.Status.MigratedRefused.Count != 1 || acceptedReason(t, f) != agentScheduleReasonValid {
		t.Fatalf("after one refusal: refused %+v, Accepted %s; want count 1, still %s", s.Status.MigratedRefused, acceptedReason(t, f), agentScheduleReasonValid)
	}
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(2, 1))
	s = f.get(t)
	if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused || hermesCronScheduleFires(s) {
		t.Fatalf("after two refusals: Accepted %s, fires %t; want %s and not firing", acceptedReason(t, f), hermesCronScheduleFires(s), agentScheduleReasonMigratedRunRefused)
	}
	if c := acceptedOf(t, f); !strings.Contains(c.Message, "a1b2c3d4e5f6") || !strings.Contains(c.Message, "requires parameter namespace") || !strings.Contains(c.Message, "runs on Hermes cron again") {
		t.Fatalf("message = %q", c.Message)
	}
	if n := eventsWith(rec, agentScheduleEventMigratedRunRefused); n != 1 {
		t.Fatalf("%d %s Warnings, want 1", n, agentScheduleEventMigratedRunRefused)
	}
	subs := len(f.gw.subs)
	f.at(t, hourAt(3, 0))
	if len(f.gw.subs) != subs {
		t.Fatal("a stopped schedule was submitted again")
	}
	byName := map[string]*agentv1alpha1.AgentProfile{}
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	byName[p.Name] = &p
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &agent); err != nil {
		t.Fatal(err)
	}
	if userScheduleAdmissible(f.get(t), &agent, nil, map[string]bool{"fleet-audit": true}, byName, hourAt(3, 0)) {
		t.Fatal("a stopped schedule still takes a place under the cap")
	}
}

// A run the gateway takes between two refusals starts the count again.
func TestARunTheGatewayTakesResetsTheRefusals(t *testing.T) {
	f, _ := firingMigrated(t)
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.gw.err = nil
	f.at(t, hourAt(2, 0))
	if s := f.get(t); s.Status.MigratedRefused != nil {
		t.Fatalf("after an accepted run: refused %+v, want cleared", s.Status.MigratedRefused)
	}
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(2, 20)}
	f.at(t, hourAt(2, 30))
	f.gw.err = refusedByGateway
	f.at(t, hourAt(3, 0))
	if acceptedReason(t, f) != agentScheduleReasonValid {
		t.Fatalf("one refusal after a reset: Accepted %s, want %s", acceptedReason(t, f), agentScheduleReasonValid)
	}
}

// The install's weather isn't a refusal of the run: the gateway unreachable
// or rate limited counts nothing.
func TestTheGatewaysWeatherIsNotARefusal(t *testing.T) {
	for _, err := range []error{ErrScheduleGatewayUnavailable, ErrScheduleRateLimited} {
		t.Run(err.Error(), func(t *testing.T) {
			f, _ := firingMigrated(t)
			f.gw.err = err
			f.at(t, hourAt(0, 45))
			for h := 1; h <= 3; h++ {
				f.at(t, hourAt(h, 0))
				f.at(t, hourAt(h, 20))
			}
			if s := f.get(t); s.Status.MigratedRefused != nil || acceptedReason(t, f) != agentScheduleReasonValid {
				t.Fatalf("refused %+v, Accepted %s; want nothing counted", s.Status.MigratedRefused, acceptedReason(t, f))
			}
		})
	}
}

// A stop lasts while its basis is unchanged, and ends when any part of it
// changes: the profile's generation or UID, the PlatformAgent's generation,
// or the schedule's own generation. A Normal event says it fires again.
func TestAStoppedMigratedScheduleResumesWhenItsBasisChanges(t *testing.T) {
	stopped := func(t *testing.T) (*scheduleFixture, *record.FakeRecorder) {
		t.Helper()
		f, rec := firingMigrated(t)
		f.gw.err = refusedByGateway
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		f.at(t, hourAt(2, 0))
		f.at(t, hourAt(2, 1))
		if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused {
			t.Fatalf("setup: Accepted %s", acceptedReason(t, f))
		}
		f.gw.err = nil
		return f, rec
	}
	t.Run("nothing changed: still stopped", func(t *testing.T) {
		f, _ := stopped(t)
		f.at(t, hourAt(2, 30))
		if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused {
			t.Fatalf("Accepted %s, want still %s", acceptedReason(t, f), agentScheduleReasonMigratedRunRefused)
		}
	})
	// Releases are cut daily, so a new one doesn't end a stop.
	t.Run("a new operator release: still stopped", func(t *testing.T) {
		f, _ := stopped(t)
		saved := hermesCronThisRelease
		t.Cleanup(func() { hermesCronThisRelease = saved })
		hermesCronThisRelease = func() string { return "9.9.9" }
		f.at(t, hourAt(2, 30))
		if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused {
			t.Fatalf("Accepted %s, want still %s", acceptedReason(t, f), agentScheduleReasonMigratedRunRefused)
		}
	})
	bump := map[string]func(t *testing.T, f *scheduleFixture){
		"the profile's generation": func(t *testing.T, f *scheduleFixture) {
			var p agentv1alpha1.AgentProfile
			if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
				t.Fatal(err)
			}
			p.Generation++
			if err := f.c.Update(context.Background(), &p); err != nil {
				t.Fatal(err)
			}
		},
		"the profile's uid": func(t *testing.T, f *scheduleFixture) {
			var p agentv1alpha1.AgentProfile
			if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
				t.Fatal(err)
			}
			if err := f.c.Delete(context.Background(), &p); err != nil {
				t.Fatal(err)
			}
			p.ResourceVersion, p.UID = "", "uid-fleet-audit-2"
			if err := f.c.Create(context.Background(), &p); err != nil {
				t.Fatal(err)
			}
		},
		"the PlatformAgent's generation": func(t *testing.T, f *scheduleFixture) {
			var a agentv1alpha1.PlatformAgent
			if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
				t.Fatal(err)
			}
			a.Generation++
			if err := f.c.Update(context.Background(), &a); err != nil {
				t.Fatal(err)
			}
		},
		"the schedule's own spec (spec.suspend toggled twice)": func(t *testing.T, f *scheduleFixture) {
			s := f.get(t)
			s.Generation += 2
			if err := f.c.Update(context.Background(), s); err != nil {
				t.Fatal(err)
			}
		},
	}
	for name, change := range bump {
		t.Run(name+": resumes", func(t *testing.T) {
			f, rec := stopped(t)
			change(t, f)
			f.at(t, hourAt(2, 30))
			if acceptedReason(t, f) != agentScheduleReasonValid {
				t.Fatalf("Accepted %s, want %s", acceptedReason(t, f), agentScheduleReasonValid)
			}
			if s := f.get(t); s.Status.MigratedRefused != nil {
				t.Fatalf("refused %+v, want cleared on resume", s.Status.MigratedRefused)
			}
			if n := eventsWith(rec, agentScheduleEventMigratedRunResumed); n != 1 {
				t.Fatalf("%d %s events, want 1", n, agentScheduleEventMigratedRunResumed)
			}
		})
	}
}

// From the release that removes Hermes cron there's nothing to fall back to:
// the stop still sets the condition and the Warning, which say the job runs
// nowhere, and nothing yields back.
func TestAStopAfterHermesCronIsRemovedSaysTheJobRunsNowhere(t *testing.T) {
	savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
	t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
	hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
	f := newScheduleFixture(t, migratedMut)
	// The install is no longer held on Hermes cron, so its runs go out.
	var a agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
		t.Fatal(err)
	}
	zero := int32(0)
	a.Status.HermesCron = &agentv1alpha1.HermesCronStatus{Remaining: &zero}
	if err := f.c.Update(context.Background(), &a); err != nil {
		t.Fatal(err)
	}
	rec := record.NewFakeRecorder(16)
	f.r.Recorder = rec
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(2, 1))
	c := acceptedOf(t, f)
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonMigratedRunRefused || !strings.Contains(c.Message, "runs nowhere") {
		t.Fatalf("Accepted = %+v, want False/%s saying it runs nowhere", c, agentScheduleReasonMigratedRunRefused)
	}
	if n := eventsWith(rec, "runs nowhere"); n != 1 {
		t.Fatalf("%d Warnings saying it runs nowhere, want 1", n)
	}
}

// At the removal release, on an install still held on the Hermes image, a
// stopped schedule's job is back on Hermes cron, so the stop says so rather
// than that it runs nowhere.
func TestAStopOnAHeldInstallAtRemovalSaysHermesRunsTheJob(t *testing.T) {
	savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
	t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
	hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
	f := newScheduleFixture(t, migratedMut)
	yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
	hermesCronOffInEffect(t, f, reasonHermesCronOff) // status written, remaining unset: held
	rec := record.NewFakeRecorder(16)
	f.r.Recorder = rec
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(2, 1))
	c := acceptedOf(t, f)
	if c == nil || c.Reason != agentScheduleReasonMigratedRunRefused || !strings.Contains(c.Message, "runs on Hermes cron again") || strings.Contains(c.Message, "runs nowhere") {
		t.Fatalf("Accepted = %+v, want %s saying Hermes cron runs the job", c, agentScheduleReasonMigratedRunRefused)
	}
	if n := eventsWith(rec, "runs on Hermes cron again"); n != 1 {
		t.Fatalf("%d Warnings saying Hermes cron runs the job, want 1", n)
	}
}

// Only migrated schedules count refusals: a built-in's refused run is shown
// on Submitted as before and stops nothing.
func TestABuiltinsRefusalsStopNothing(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	for h := 1; h <= 3; h++ {
		f.at(t, hourAt(h, 0))
	}
	if s := f.get(t); s.Status.MigratedRefused != nil || acceptedReason(t, f) != agentScheduleReasonValid {
		t.Fatalf("refused %+v, Accepted %s; want a built-in untouched", s.Status.MigratedRefused, acceptedReason(t, f))
	}
}

// A long refusal is clipped within the CRD's maxLength (1024), ellipsis
// included, so the status write that records it can't fail.
func TestALongRefusalFitsTheCRD(t *testing.T) {
	sched := &agentv1alpha1.AgentSchedule{}
	recordMigratedRefusal(sched, nil, nil, strings.Repeat("é", 2000), hourAt(0, 0))
	if got := sched.Status.MigratedRefused.Reason; len(got) > 1024 || utf8.RuneCountInString(got) > 1024 {
		t.Fatalf("kept reason is %d bytes, %d characters; want at most 1024", len(got), utf8.RuneCountInString(got))
	}
}

// The count runs across basis changes: a job whose basis moves between its
// slots (a daily upgrade, a profile edit) still stops after two refusals in
// a row, so a low-frequency job never runs nowhere for good.
func TestRefusalsAcrossABasisChangeStillStopIt(t *testing.T) {
	f, _ := firingMigrated(t)
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	var a agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
		t.Fatal(err)
	}
	a.Generation++
	if err := f.c.Update(context.Background(), &a); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(2, 1))
	if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused {
		t.Fatalf("two refusals across a basis change: Accepted %s, want %s", acceptedReason(t, f), agentScheduleReasonMigratedRunRefused)
	}
}

// A stop cleared after another hold replaced its reason (the profile deleted,
// so ProfileNotFound, then recreated) still starts the count afresh: one
// refusal after it doesn't stop the schedule again.
func TestAStopClearedBehindAnotherReasonStartsTheCountAfresh(t *testing.T) {
	f, rec := firingMigrated(t)
	f.gw.err = refusedByGateway
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.at(t, hourAt(2, 0))
	f.at(t, hourAt(2, 1))
	if acceptedReason(t, f) != agentScheduleReasonMigratedRunRefused {
		t.Fatalf("setup: Accepted %s", acceptedReason(t, f))
	}
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	if err := f.c.Delete(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(2, 10))
	if acceptedReason(t, f) != agentScheduleReasonProfileNotFound {
		t.Fatalf("profile gone: Accepted %s, want %s", acceptedReason(t, f), agentScheduleReasonProfileNotFound)
	}
	p.ResourceVersion, p.UID = "", "uid-fleet-audit-2"
	if err := f.c.Create(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(2, 20))
	if s := f.get(t); s.Status.MigratedRefused != nil || acceptedReason(t, f) != agentScheduleReasonValid {
		t.Fatalf("profile back: refused %+v, Accepted %s; want cleared and %s", s.Status.MigratedRefused, acceptedReason(t, f), agentScheduleReasonValid)
	}
	if n := eventsWith(rec, agentScheduleEventMigratedRunResumed); n != 1 {
		t.Fatalf("%d %s events, want 1", n, agentScheduleEventMigratedRunResumed)
	}
	f.at(t, hourAt(3, 0))
	f.at(t, hourAt(3, 1))
	if acceptedReason(t, f) != agentScheduleReasonValid {
		t.Fatalf("one refusal after the clear: Accepted %s, want still %s", acceptedReason(t, f), agentScheduleReasonValid)
	}
}

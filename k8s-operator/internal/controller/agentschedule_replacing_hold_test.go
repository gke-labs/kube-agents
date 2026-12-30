package controller

import (
	"context"
	"strings"
	"testing"

	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// yieldBuiltin renders the yield list with the PlatformAgent reconciler's
// own writer (hermesCronYieldConfigMap), listing names as the built-in rows
// Hermes cron stands down for, so the hold reads what the writer writes.
// controlled false leaves out the PlatformAgent's controller reference.
func yieldBuiltin(t *testing.T, f *scheduleFixture, controlled bool, names ...string) {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kubeagents-system", UID: "agent-uid"}}
	cm, err := hermesCronYieldConfigMap(agent, names, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if controlled {
		cm.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	}
	if err := provenanceReader(t, f).Create(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
}

// hermesCronRemainingOn sets the fixture's PlatformAgent's
// status.hermesCron.remaining to n, writing the status if it has none.
func hermesCronRemainingOn(t *testing.T, f *scheduleFixture, n *int32) {
	t.Helper()
	var a agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
		t.Fatal(err)
	}
	if a.Status.HermesCron == nil {
		a.Status.HermesCron = &agentv1alpha1.HermesCronStatus{}
	}
	a.Status.HermesCron.Remaining = n
	if err := f.c.Update(context.Background(), &a); err != nil {
		t.Fatal(err)
	}
}

// replacingFixture is the default fixture with its built-in row,
// compliance-audit, one that replaces the Hermes cron job of its name.
func replacingFixture(t *testing.T) *scheduleFixture {
	t.Helper()
	f := newScheduleFixture(t, nil)
	f.r.ReplacingNames = func(*agentv1alpha1.PlatformAgent) []string { return []string{"compliance-audit"} }
	return f
}

// A built-in row that replaces a Hermes cron job runs on the same report
// stream as that job, so it's held, as a migrated job is, while Hermes cron
// still runs it: submitted only once the job is in the rendered yield list
// with Off in effect, or Hermes cron is removed. A built-in row that replaces
// nothing is unaffected.
func TestAReplacingBuiltinRowIsHeldWhileItsHermesJobRuns(t *testing.T) {
	held := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.subs) != 0 {
			t.Fatalf("submitted %d runs while the Hermes job runs", len(f.gw.subs))
		}
		if c := acceptedOf(t, f); c == nil || c.Status != metav1.ConditionTrue {
			t.Fatalf("Accepted = %+v, want True so the job can yield", c)
		}
		c := apimeta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonHermesStillRunning {
			t.Fatalf("Submitted = %+v, want False/%s", c, agentScheduleReasonHermesStillRunning)
		}
	}
	fires := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.subs) != 1 || f.gw.subs[0].Trigger.Origin != agentv1alpha1.AgentScheduleOriginBuiltin {
			t.Fatalf("submissions = %+v, want one built-in run", f.gw.subs)
		}
	}
	t.Run("Off not in effect: no yield list, held", func(t *testing.T) {
		held(t, replacingFixture(t))
	})
	t.Run("Off in effect, its job not listed: held", func(t *testing.T) {
		f := replacingFixture(t)
		yieldBuiltin(t, f, true, "another-job")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("listed, but Off not in effect (a stale list): held", func(t *testing.T) {
		f := replacingFixture(t)
		yieldBuiltin(t, f, true, "compliance-audit")
		held(t, f)
	})
	for _, reason := range []string{reasonHermesCronYieldUnreadable, reasonHermesCronYieldNotApplied, reasonHermesCronImagesOverridden} {
		t.Run("listed, but nothing yields ("+reason+"): held", func(t *testing.T) {
			f := replacingFixture(t)
			yieldBuiltin(t, f, true, "compliance-audit")
			hermesCronOffInEffect(t, f, reason)
			held(t, f)
		})
	}
	t.Run("listed only under a profile, as a migrated job id: held", func(t *testing.T) {
		f := replacingFixture(t)
		yieldMigrated(t, f, true, "fleet-audit", "compliance-audit")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("a list the PlatformAgent doesn't control: held", func(t *testing.T) {
		f := replacingFixture(t)
		yieldBuiltin(t, f, false, "compliance-audit")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("its job listed: submitted", func(t *testing.T) {
		f := replacingFixture(t)
		yieldBuiltin(t, f, true, "compliance-audit")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		fires(t, f)
	})
	t.Run("the removal release, the install no longer held: submitted with no list", func(t *testing.T) {
		savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
		t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
		hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
		f := replacingFixture(t)
		hermesCronRemainingOn(t, f, ptr.To(int32(0)))
		fires(t, f)
	})
	// At the removal release an install still held on Hermes cron (remaining
	// unset or above 0) runs the job there, so the removal shortcut doesn't
	// count a replacing row as yielded: it waits for the yield list, as a
	// migrated schedule does.
	for _, tc := range []struct {
		name string
		n    *int32
		set  bool
	}{
		{"no status", nil, false},
		{"status written, remaining unset", nil, true},
		{"remaining 2", ptr.To(int32(2)), true},
	} {
		t.Run("the removal release, the install held ("+tc.name+"): held", func(t *testing.T) {
			savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
			t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
			hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
			f := replacingFixture(t)
			if tc.set {
				hermesCronRemainingOn(t, f, tc.n)
			}
			held(t, f)
		})
	}
	t.Run("the removal release, the install held, its job listed: submitted", func(t *testing.T) {
		savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
		t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
		hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
		f := replacingFixture(t)
		yieldBuiltin(t, f, true, "compliance-audit")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		hermesCronRemainingOn(t, f, ptr.To(int32(2)))
		fires(t, f)
	})
	t.Run("the release before removal: held", func(t *testing.T) {
		savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
		t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
		hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.69.3" }
		held(t, replacingFixture(t))
	})
	t.Run("a built-in row that replaces nothing: submitted with no list", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.r.ReplacingNames = func(*agentv1alpha1.PlatformAgent) []string { return []string{"another-row"} }
		fires(t, f)
	})
	t.Run("the shipped rows: compliance-audit replaces nothing yet, so it's submitted", func(t *testing.T) {
		fires(t, newScheduleFixture(t, nil))
	})
}

// A run-now on a held replacing row runs nothing: the token is handled and a
// Warning says Hermes cron still runs the job.
func TestARunNowOnAHeldReplacingRowIsIgnoredWithAWarning(t *testing.T) {
	f := replacingFixture(t)
	rec := record.NewFakeRecorder(8)
	f.r.Recorder = rec
	f.at(t, hourAt(0, 45))
	s := f.get(t)
	s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: "tok-1"}
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 50))
	if s = f.get(t); len(f.gw.sends) != 0 || s.Status.LastHandledRunNow != "tok-1" || s.Status.PendingSlot != nil {
		t.Fatalf("sends = %v, status = %+v; want the token handled and nothing sent", f.gw.sends, s.Status)
	}
	for _, e := range drainEvents(rec) {
		if strings.Contains(e, "Warning") && strings.Contains(e, agentScheduleEventRunNowIgnored) &&
			strings.Contains(e, "tok-1") && strings.Contains(e, "built-in row") {
			return
		}
	}
	t.Fatal("no RunNowIgnored Warning naming the token and the built-in row")
}

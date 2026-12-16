package controller

import (
	"context"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var onboardingTestNow = time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)

// onboardingTestAgent is a PlatformAgent created age before onboardingTestNow, on route.
func onboardingTestAgent(age time.Duration, route string, overrides ...agentv1alpha1.AgentScheduleOverride) *agentv1alpha1.PlatformAgent {
	agent := builtinTestAgent(overrides...)
	agent.CreationTimestamp = metav1.NewTime(onboardingTestNow.Add(-age))
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: ptr.To(route)}}
	return agent
}

func newOnboardingRig(t *testing.T, agent *agentv1alpha1.PlatformAgent) *builtinRig {
	t.Helper()
	g := newBuiltinRig(t, agent, []builtinSchedule{onboardingRow()})
	g.r.builtinClock = func() time.Time { return onboardingTestNow }
	return g
}

func (g *builtinRig) runNow(t *testing.T) string {
	t.Helper()
	s, ok := g.get(t, onboardingCanaryName)
	if !ok {
		t.Fatal("the onboarding schedule wasn't rendered")
	}
	return s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation]
}

// The shipped row: run-now only, a canary storing its report, on the fleet-audit profile, and
// the table's only first-boot row.
func TestTheShippedOnboardingRowIsARunNowOnlyCanary(t *testing.T) {
	var first []string
	for _, row := range builtinSchedules(builtinTestAgent()) {
		if row.FirstBootRunNow {
			first = append(first, row.Name)
		}
		if row.Name != onboardingCanaryName {
			continue
		}
		if !row.RunNowOnly || !row.Canary || !row.StoredReport || row.Spec.ProfileRef.Name != fleetAuditProfileName {
			t.Errorf("onboarding row = %+v", row)
		}
	}
	if len(first) != 1 || first[0] != onboardingCanaryName {
		t.Fatalf("first-boot rows = %v, want only %s", first, onboardingCanaryName)
	}
}

// A session-route install's first boot sets the first-boot run-now on the schedule it creates,
// once: a token handled and then removed isn't set again.
func TestASessionRouteFirstBootRunsOnboardingOnce(t *testing.T) {
	g := newOnboardingRig(t, onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession))
	g.pass(t)
	if got := g.runNow(t); got != onboardingFirstBootToken {
		t.Fatalf("run-now = %q, want %q", got, onboardingFirstBootToken)
	}
	s, _ := g.get(t, onboardingCanaryName)
	if !s.Spec.Suspend {
		t.Fatal("the onboarding schedule rendered unsuspended")
	}
	// The schedule reconciler handles it, and someone removes the annotation.
	s.Status.LastHandledRunNow = onboardingFirstBootToken
	delete(s.Annotations, agentv1alpha1.AgentScheduleRunNowAnnotation)
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now set again after it was handled: %q", got)
	}
}

// A run-now someone else set (a person running onboarding by hand) is left as it is.
func TestAnotherRunNowOnTheOnboardingScheduleIsLeftAlone(t *testing.T) {
	g := newOnboardingRig(t, onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession))
	g.pass(t)
	s, _ := g.get(t, onboardingCanaryName)
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "by-hand"
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if got := g.runNow(t); got != "by-hand" {
		t.Fatalf("run-now = %q, want the one set by hand", got)
	}
}

// The platform route renders the row and leaves it alone: oobe onboards that install. A route
// that becomes session within the window onboards on the existing schedule.
func TestThePlatformRouteDoesNotOnboardUntilTheRouteIsSession(t *testing.T) {
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRoutePlatform)
	g := newOnboardingRig(t, agent)
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("a platform-route install got run-now %q", got)
	}
	agent.Spec.Harness.Tuning.DefaultRoute = ptr.To(agentv1alpha1.DefaultRouteSession)
	g.pass(t)
	if got := g.runNow(t); got != onboardingFirstBootToken {
		t.Fatalf("run-now after the route became session = %q", got)
	}
}

// The route that counts is the one rendered: a session route held on platform (a session cap
// below one) doesn't onboard.
func TestASessionRouteHeldOnPlatformDoesNotOnboard(t *testing.T) {
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	agent.Status.EffectiveSessionCap = ptr.To(0)
	if onboardingRunNowDue(agent, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("onboarding due while the route renders platform")
	}
}

// An install older than the window isn't on its first boot: a schedule created on it later
// (a release adding the row, the profile enabled later, the schedule deleted and created
// again) doesn't onboard.
func TestAScheduleCreatedOnAnOlderPlatformAgentDoesNotOnboard(t *testing.T) {
	g := newOnboardingRig(t, onboardingTestAgent(onboardingFirstBootWindow+time.Minute, agentv1alpha1.DefaultRouteSession))
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now on an older install = %q", got)
	}
	s, _ := g.get(t, onboardingCanaryName)
	if err := g.c.Delete(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now on a schedule created again on an older install = %q", got)
	}
}

// A PlatformAgent deleted and created again (a reinstall, a GitOps re-apply) has a new
// creation time, so it onboards again.
func TestARecreatedPlatformAgentOnboardsAgain(t *testing.T) {
	old := onboardingTestAgent(48*time.Hour, agentv1alpha1.DefaultRouteSession)
	if onboardingRunNowDue(old, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("onboarding due on a two-day-old install")
	}
	again := onboardingTestAgent(time.Minute, agentv1alpha1.DefaultRouteSession)
	if !onboardingRunNowDue(again, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("a re-created PlatformAgent didn't onboard")
	}
}

// The operator's clock behind the API server's reads a new PlatformAgent as just created.
func TestAClockBehindTheCreationTimeStillOnboards(t *testing.T) {
	agent := onboardingTestAgent(-time.Second, agentv1alpha1.DefaultRouteSession)
	if !onboardingRunNowDue(agent, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("a creation time a second ahead of the clock didn't onboard")
	}
	agent.CreationTimestamp = metav1.Time{}
	if onboardingRunNowDue(agent, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("a PlatformAgent with no creation time onboarded")
	}
}

// An override suspending onboarding stops its run-now; suspendAll doesn't.
func TestASuspendingOverrideStopsOnboarding(t *testing.T) {
	g := newOnboardingRig(t, onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession,
		agentv1alpha1.AgentScheduleOverride{Name: onboardingCanaryName, Suspend: true}))
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now under a suspending override = %q", got)
	}
	all := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	all.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{SuspendAll: true}
	if !onboardingRunNowDue(all, onboardingRow(), nil, onboardingTestNow) {
		t.Fatal("suspendAll stopped onboarding")
	}
}

// A run-now-only row that isn't a first-boot one is never run by the operator.
func TestOnlyAFirstBootRowIsRunOnFirstBoot(t *testing.T) {
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	row := onboardingRow()
	row.FirstBootRunNow = false
	if onboardingRunNowDue(agent, row, nil, onboardingTestNow) {
		t.Fatal("a run-now-only row without FirstBootRunNow was run")
	}
	row = builtinTestRow("compliance-audit", func(r *builtinSchedule) { r.FirstBootRunNow = true })
	if onboardingRunNowDue(agent, row, nil, onboardingTestNow) {
		t.Fatal("a row on a cron was given a first-boot run-now")
	}
}

func (g *builtinRig) note(t *testing.T) (string, bool) {
	t.Helper()
	s, ok := g.get(t, onboardingCanaryName)
	if !ok {
		t.Fatal("the onboarding schedule wasn't rendered")
	}
	v, ok := s.Annotations[onboardingNoteAnnotation]
	return v, ok
}

// The schedule says why it is idle, so a suspended schedule that never runs reads as meant to,
// and the note follows what the operator did.
func TestTheOnboardingScheduleSaysWhyItIsIdle(t *testing.T) {
	for name, tc := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		"platform route":     {onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRoutePlatform), onboardingNotePlatform},
		"past its first day": {onboardingTestAgent(48*time.Hour, agentv1alpha1.DefaultRouteSession), onboardingNotePastDay},
		"suspended by an override": {onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession,
			agentv1alpha1.AgentScheduleOverride{Name: onboardingCanaryName, Suspend: true}), onboardingNoteOverride},
		// Set on the create, so it reads as had.
		"first boot": {onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession), onboardingNoteHadRunNow},
	} {
		g := newOnboardingRig(t, tc.agent)
		g.pass(t)
		if got, _ := g.note(t); got != tc.want {
			t.Errorf("%s: note = %q, want %q", name, got, tc.want)
		}
	}
}

// The note is put back when it's edited or removed, and a route that becomes session updates it
// in the same write that sets the run-now.
func TestTheOnboardingNoteIsKeptCurrent(t *testing.T) {
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRoutePlatform)
	g := newOnboardingRig(t, agent)
	g.pass(t)
	s, _ := g.get(t, onboardingCanaryName)
	delete(s.Annotations, onboardingNoteAnnotation)
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if got, _ := g.note(t); got != onboardingNotePlatform {
		t.Fatalf("a removed note came back as %q", got)
	}
	agent.Spec.Harness.Tuning.DefaultRoute = ptr.To(agentv1alpha1.DefaultRouteSession)
	g.pass(t)
	if got, _ := g.note(t); got != onboardingNoteHadRunNow || g.runNow(t) != onboardingFirstBootToken {
		t.Fatalf("note %q, run-now %q after the route became session", got, g.runNow(t))
	}
	// Steady: a pass with nothing to change writes nothing.
	before, _ := g.get(t, onboardingCanaryName)
	g.pass(t)
	after, _ := g.get(t, onboardingCanaryName)
	if before.ResourceVersion != after.ResourceVersion {
		t.Fatal("a steady pass rewrote the onboarding schedule")
	}
}

// A row that isn't a first-boot one carries no note.
func TestOnlyTheFirstBootRowCarriesANote(t *testing.T) {
	g := newBuiltinRig(t, builtinTestAgent(), []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	g.pass(t)
	s, _ := g.get(t, "compliance-audit")
	if _, ok := s.Annotations[onboardingNoteAnnotation]; ok {
		t.Fatalf("a cron row carries an onboarding note: %v", s.Annotations)
	}
}

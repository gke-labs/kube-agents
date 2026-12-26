package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/event"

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

// withFirstBootShipped turns the onboarding row's first-boot run-now on for t.
func withFirstBootShipped(t *testing.T) {
	t.Helper()
	was := onboardingFirstBootShipped
	onboardingFirstBootShipped = true
	t.Cleanup(func() { onboardingFirstBootShipped = was })
}

// The row ships with its first-boot run-now off until its eval case has had three green nights:
// a first-boot run that fails leaves a Failed record that keeps the PlatformAgent from onboarding
// again. A session-route first boot sets no run-now and records nothing.
func TestTheOnboardingRowShipsWithItsFirstBootRunNowOff(t *testing.T) {
	if onboardingFirstBootShipped {
		t.Fatal("the onboarding row ships with its first-boot run-now on")
	}
	for _, row := range builtinSchedules(builtinTestAgent()) {
		if row.FirstBootRunNow {
			t.Fatalf("shipped first-boot row %s", row.Name)
		}
	}
	g := newOnboardingRig(t, onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession))
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now = %q on a shipped row, want none", got)
	}
}

// The row, with its first-boot run-now on: run-now only, a canary storing its report, on the
// fleet-audit profile, and the table's only first-boot row.
func TestTheShippedOnboardingRowIsARunNowOnlyCanary(t *testing.T) {
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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
	withFirstBootShipped(t)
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

func onboardingSchedule(annotation string, st agentv1alpha1.AgentScheduleStatus) *agentv1alpha1.AgentSchedule {
	s := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: onboardingCanaryName, Namespace: builtinTestNS}, Status: st}
	if annotation != "" {
		s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: annotation}
	}
	return s
}

// status.onboarding follows the first-boot run from the run-now to its end, and the ended
// record never changes again.
func TestOnboardingStatusFollowsTheFirstBootRun(t *testing.T) {
	now := onboardingTestNow
	later := metav1.NewTime(now.Add(10 * time.Minute))
	if got := onboardingStatusFor(nil, onboardingSchedule("", agentv1alpha1.AgentScheduleStatus{}), now); got != nil {
		t.Fatalf("no run-now: %+v", got)
	}
	if got := onboardingStatusFor(nil, onboardingSchedule("by-hand", agentv1alpha1.AgentScheduleStatus{LastHandledRunNow: "by-hand", ActiveTaskID: "t1"}), now); got != nil {
		t.Fatalf("a run-now set by hand read as onboarding: %+v", got)
	}
	req := onboardingStatusFor(nil, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{}), now)
	if req == nil || req.Phase != onboardingPhaseRequested || !req.RequestedAt.Time.Equal(now) {
		t.Fatalf("requested: %+v", req)
	}
	// Claimed and not yet accepted is still requested, and keeps its first time.
	claimed := onboardingStatusFor(req, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken, PendingSlot: &agentv1alpha1.AgentSchedulePendingSlot{RunNow: onboardingFirstBootToken}}), now.Add(time.Minute))
	if claimed.Phase != onboardingPhaseRequested || !claimed.RequestedAt.Time.Equal(now) {
		t.Fatalf("claimed: %+v", claimed)
	}
	running := onboardingStatusFor(claimed, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken, ActiveTaskID: "t1"}), now)
	if running.Phase != onboardingPhaseRunning || running.TaskID != "t1" {
		t.Fatalf("running: %+v", running)
	}
	failed := onboardingStatusFor(running, onboardingSchedule("", agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken, LastTaskID: "t1", LastOutcome: agentv1alpha1.AgentScheduleOutcomeFailed,
		LastReason: "no-stored-report", LastCompletionTime: &later}), now)
	if failed.Phase != onboardingPhaseFailed || failed.Reason != "no-stored-report" || failed.CompletedAt == nil || !failed.CompletedAt.Equal(&later) {
		t.Fatalf("failed: %+v", failed)
	}
	// A later run changes nothing once it has ended, whatever the schedule reads.
	for _, st := range []agentv1alpha1.AgentScheduleStatus{
		{LastHandledRunNow: "by-hand", ActiveTaskID: "t2"},
		{LastHandledRunNow: onboardingFirstBootToken, ActiveTaskID: "t2"},
	} {
		if again := onboardingStatusFor(failed, onboardingSchedule("", st), now); again != failed {
			t.Fatalf("an ended record changed on %+v: %+v", st, again)
		}
	}
	ok := onboardingStatusFor(running, onboardingSchedule("", agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken, LastTaskID: "t1", LastOutcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, LastCompletionTime: &later}), now)
	if ok.Phase != onboardingPhaseSucceeded || ok.Reason != "" {
		t.Fatalf("succeeded: %+v", ok)
	}
}

// A run-now a person sets before the record sees the first-boot task ends the record Failed
// Superseded rather than Requested forever, whether the schedule ran theirs instead or
// adopted the first-boot task under their token.
func TestAFirstBootRunNowReplacedBeforeItsTaskEndsSuperseded(t *testing.T) {
	now := onboardingTestNow
	req := onboardingStatusFor(nil, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{}), now)
	for name, st := range map[string]agentv1alpha1.AgentScheduleStatus{
		"theirs set before first-boot was claimed": {},
		"theirs claimed instead":                   {LastHandledRunNow: "by-hand", PendingSlot: &agentv1alpha1.AgentSchedulePendingSlot{RunNow: "by-hand"}},
		"first-boot's task adopted under theirs":   {LastHandledRunNow: "by-hand", ActiveTaskID: "t1"},
		"first-boot's task ended under theirs":     {LastHandledRunNow: "by-hand", LastTaskID: "t1", LastOutcome: agentv1alpha1.AgentScheduleOutcomeSucceeded},
	} {
		got := onboardingStatusFor(req, onboardingSchedule("by-hand", st), now.Add(time.Minute))
		if got == nil || got.Phase != onboardingPhaseFailed || got.Reason != onboardingReasonSuperseded || got.CompletedAt == nil || got.TaskID != "" || !got.RequestedAt.Time.Equal(now) {
			t.Fatalf("%s: %+v", name, got)
		}
	}
	// First-boot's slot still pending under the gateway's retries is still requested.
	pending := onboardingStatusFor(req, onboardingSchedule("by-hand", agentv1alpha1.AgentScheduleStatus{
		PendingSlot: &agentv1alpha1.AgentSchedulePendingSlot{RunNow: onboardingFirstBootToken}}), now.Add(time.Minute))
	if pending != req {
		t.Fatalf("a pending first-boot slot ended the record: %+v", pending)
	}
}

// A first-boot run-now the schedule dropped without starting a task (a gateway refusal, or the
// gateway unreachable past the starting deadline) ends Failed NotStarted rather than reading
// Requested forever: the row runs only by run-now, so nothing tries it again.
func TestADroppedFirstBootRunNowEndsNotStarted(t *testing.T) {
	now := onboardingTestNow
	req := onboardingStatusFor(nil, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{}), now)
	dropped := onboardingStatusFor(req, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken}), now.Add(20*time.Minute))
	if dropped.Phase != onboardingPhaseFailed || dropped.Reason != onboardingReasonNotStarted || dropped.CompletedAt == nil || dropped.TaskID != "" {
		t.Fatalf("dropped: %+v", dropped)
	}
	if !dropped.RequestedAt.Time.Equal(now) {
		t.Fatalf("dropped lost its request time: %+v", dropped)
	}
	// Still claimed (the gateway retried until the deadline) is still requested.
	held := onboardingStatusFor(req, onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: onboardingFirstBootToken, PendingSlot: &agentv1alpha1.AgentSchedulePendingSlot{RunNow: onboardingFirstBootToken}}), now)
	if held.Phase != onboardingPhaseRequested {
		t.Fatalf("held: %+v", held)
	}
}

// Once the first-boot run has a task, a run-now set later by hand neither freezes the record
// nor lends it that run's outcome.
func TestALaterRunNowDoesNotTakeOverTheFirstBootRecord(t *testing.T) {
	now := onboardingTestNow
	later := metav1.NewTime(now.Add(10 * time.Minute))
	running := &agentv1alpha1.PlatformAgentOnboardingStatus{Phase: onboardingPhaseRunning, RequestedAt: metav1.NewTime(now), TaskID: "t1"}
	// The person's run-now replaced the token while t1 ran; t1 then succeeded.
	ended := onboardingStatusFor(running, onboardingSchedule("by-hand", agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: "by-hand", LastTaskID: "t1", LastOutcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, LastCompletionTime: &later}), now)
	if ended.Phase != onboardingPhaseSucceeded || ended.TaskID != "t1" {
		t.Fatalf("the first-boot run's end was missed after a later run-now: %+v", ended)
	}
	// The person's own run, t2, ending failed is not the first-boot run's outcome.
	other := onboardingStatusFor(running, onboardingSchedule("by-hand", agentv1alpha1.AgentScheduleStatus{
		LastHandledRunNow: "by-hand", LastTaskID: "t2", LastOutcome: agentv1alpha1.AgentScheduleOutcomeFailed, LastCompletionTime: &later}), now)
	if other.Phase != onboardingPhaseRunning || other.TaskID != "t1" {
		t.Fatalf("a later run's outcome was taken as the first-boot run's: %+v", other)
	}
}

// The schedule pass that settles the first-boot run can start a person's run-now in the same
// pass, so LastTaskID names t2 before the PlatformAgent pass reads it: t1's end is read from
// the recent runs, and t2's own outcome is never lent to it.
func TestAFirstBootRunSettledInTheSamePassAsALaterRunNowStillEnds(t *testing.T) {
	now := onboardingTestNow
	ended := metav1.NewTime(now.Add(10 * time.Minute))
	running := &agentv1alpha1.PlatformAgentOnboardingStatus{Phase: onboardingPhaseRunning, RequestedAt: metav1.NewTime(now), TaskID: "t1"}
	for name, tc := range map[string]struct {
		t1         agentv1alpha1.AgentScheduleRun
		wantPhase  string
		wantReason string
	}{
		"t1 succeeded": {agentv1alpha1.AgentScheduleRun{TaskID: "t1", Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletionTime: &ended}, onboardingPhaseSucceeded, ""},
		"t1 failed":    {agentv1alpha1.AgentScheduleRun{TaskID: "t1", Outcome: agentv1alpha1.AgentScheduleOutcomeFailed, Reason: "worker_lost", CompletionTime: &ended}, onboardingPhaseFailed, "worker_lost"},
		"t1 not ended": {agentv1alpha1.AgentScheduleRun{TaskID: "t1"}, onboardingPhaseRunning, ""},
	} {
		t.Run(name, func(t *testing.T) {
			got := onboardingStatusFor(running, onboardingSchedule("by-hand", agentv1alpha1.AgentScheduleStatus{
				LastHandledRunNow: "by-hand", ActiveTaskID: "t2", LastTaskID: "t2",
				RecentRuns: []agentv1alpha1.AgentScheduleRun{{TaskID: "t2"}, tc.t1},
			}), now)
			if got.Phase != tc.wantPhase || got.Reason != tc.wantReason || got.TaskID != "t1" {
				t.Fatalf("got %+v, want phase %q reason %q on t1", got, tc.wantPhase, tc.wantReason)
			}
			if tc.wantPhase != onboardingPhaseRunning && (got.CompletedAt == nil || !got.CompletedAt.Equal(&ended)) {
				t.Fatalf("CompletedAt = %v, want t1's completion %v", got.CompletedAt, ended)
			}
		})
	}
}

// A refused read of the onboarding schedule leaves status.onboarding as it is and doesn't fail
// the pass: the BuiltinSchedules condition shows a refused read.
func TestARefusedOnboardingScheduleReadLeavesTheStatus(t *testing.T) {
	withFirstBootShipped(t)
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	g := newOnboardingRig(t, agent)
	g.pass(t)
	refused := 0
	g.r.Client = interceptor.NewClient(g.c.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
				refused++
				return apierrors.NewForbidden(schema.GroupResource{Resource: "agentschedules"}, key.Name, errors.New("denied"))
			}
			return c.Get(ctx, key, obj, opts...)
		},
	})
	if got, err := g.r.onboardingStatus(context.Background(), agent); err != nil || got != nil {
		t.Fatalf("a refused read: %+v, %v", got, err)
	}
	if refused == 0 {
		t.Fatal("onboardingStatus never read the onboarding schedule")
	}
}

// A PlatformAgent that has onboarded doesn't onboard again when its schedule is deleted and
// created again, inside its first day too.
func TestARecordedOnboardingStopsAnotherFirstBootRun(t *testing.T) {
	withFirstBootShipped(t)
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	agent.Status.Onboarding = &agentv1alpha1.PlatformAgentOnboardingStatus{Phase: onboardingPhaseSucceeded}
	g := newOnboardingRig(t, agent)
	g.pass(t)
	if got := g.runNow(t); got != "" {
		t.Fatalf("run-now on a PlatformAgent that has onboarded: %q", got)
	}
	if got, _ := g.note(t); got != onboardingNoteHadRunNow {
		t.Fatalf("note = %q", got)
	}
}

// The pass reads the operator's own onboarding schedule only.
func TestOnboardingStatusReadsOnlyTheOperatorsSchedule(t *testing.T) {
	withFirstBootShipped(t)
	agent := onboardingTestAgent(time.Hour, agentv1alpha1.DefaultRouteSession)
	g := newOnboardingRig(t, agent)
	if got, err := g.r.onboardingStatus(context.Background(), agent); err != nil || got != nil {
		t.Fatalf("no schedule: %+v, %v", got, err)
	}
	g.pass(t) // creates it with the first-boot run-now
	got, err := g.r.onboardingStatus(context.Background(), agent)
	if err != nil || got == nil || got.Phase != onboardingPhaseRequested {
		t.Fatalf("operator's schedule: %+v, %v", got, err)
	}
	squat := onboardingSchedule(onboardingFirstBootToken, agentv1alpha1.AgentScheduleStatus{LastHandledRunNow: onboardingFirstBootToken, ActiveTaskID: "x"})
	g2 := newBuiltinRig(t, agent, []builtinSchedule{onboardingRow()}, squat)
	if got, err := g2.r.onboardingStatus(context.Background(), agent); err != nil || got != nil {
		t.Fatalf("a squatter's schedule read as onboarding: %+v, %v", got, err)
	}
}

// A CRD that prunes status.onboarding is noted from the echo, and no write is wanted while the
// note is fresh; an echo that carries the field clears it.
func TestAPrunedOnboardingStatusIsNotWrittenAgain(t *testing.T) {
	r := &PlatformAgentReconciler{}
	agent := builtinTestAgent()
	want := &agentv1alpha1.PlatformAgentOnboardingStatus{Phase: onboardingPhaseRequested}
	if r.onboardingStatusCurrent(agent, want) {
		t.Fatal("a new record read as current")
	}
	if !r.onboardingStatusCurrent(agent, nil) {
		t.Fatal("nothing to write read as stale")
	}
	if !setOnboardingStatus(agent, want) {
		t.Fatal("the write didn't carry the record")
	}
	agent.Status.Onboarding = nil // the server's echo, pruned
	r.noteOnboardingEcho(agent, true)
	if !r.onboardingStatusCurrent(agent, want) {
		t.Fatal("a pruned field is written again")
	}
	agent.Status.Onboarding = want.DeepCopy()
	r.noteOnboardingEcho(agent, true)
	if r.onboardingStatusPruned(agent) {
		t.Fatal("an echo carrying the field didn't clear the record")
	}
	if setOnboardingStatus(agent, nil); agent.Status.Onboarding == nil {
		t.Fatal("nil cleared the record")
	}
}

// A pruned status.onboarding alone brings the steady-state requeue down to the
// pruned-status reprobe, as its field comment says, so a CRD applied later takes
// the record on time rather than at the secret re-read's interval.
func TestAPrunedOnboardingStatusAloneShortensTheRequeue(t *testing.T) {
	agent := sessionRouteTestAgent()
	r := &PlatformAgentReconciler{}
	if got := r.usageStatusRequeue(agent); got != secretEnvReprobeInterval {
		t.Fatalf("precondition: usageStatusRequeue with no record = %s, want %s", got, secretEnvReprobeInterval)
	}
	r.prunedOnboardingStatus.Store(client.ObjectKeyFromObject(agent), time.Now())
	if got := r.usageStatusRequeue(agent); got != usageStatusReprobeInterval {
		t.Errorf("usageStatusRequeue with only status.onboarding pruned = %s, want %s", got, usageStatusReprobeInterval)
	}
	r.prunedOnboardingStatus.Store(client.ObjectKeyFromObject(agent), time.Now().Add(-2*usageStatusReprobeInterval))
	if got := r.usageStatusRequeue(agent); got != secretEnvReprobeInterval {
		t.Errorf("usageStatusRequeue after the record expired = %s, want %s", got, secretEnvReprobeInterval)
	}
}

// The owned AgentSchedule watch admits the onboarding canary's run-now and run-status moves, which
// change no generation, so status.onboarding follows the run without waiting for the steady-state
// requeue; any other schedule's status still doesn't enqueue the PlatformAgent.
func TestTheOnboardingScheduleStatusMovesEnqueueThePlatformAgent(t *testing.T) {
	p := onboardingScheduleStatusChanged()
	base := func(name string) *agentv1alpha1.AgentSchedule {
		s := &agentv1alpha1.AgentSchedule{}
		s.Name = name
		s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: onboardingFirstBootToken}
		return s
	}
	now := metav1.Now()
	for _, tc := range []struct {
		name string
		edit func(*agentv1alpha1.AgentSchedule)
		want bool
	}{
		{"nothing moved", func(*agentv1alpha1.AgentSchedule) {}, false},
		{"a by-hand run-now", func(s *agentv1alpha1.AgentSchedule) {
			s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "by-hand"
		}, true},
		{"the run-now handled", func(s *agentv1alpha1.AgentSchedule) { s.Status.LastHandledRunNow = onboardingFirstBootToken }, true},
		{"a run in flight", func(s *agentv1alpha1.AgentSchedule) { s.Status.ActiveTaskID = "t1" }, true},
		{"a run finished", func(s *agentv1alpha1.AgentSchedule) {
			s.Status.LastTaskID, s.Status.LastOutcome, s.Status.LastCompletionTime = "t1", "Succeeded", &now
		}, true},
		{"a slot claimed", func(s *agentv1alpha1.AgentSchedule) { s.Status.PendingSlot = &agentv1alpha1.AgentSchedulePendingSlot{} }, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			old, updated := base(onboardingCanaryName), base(onboardingCanaryName)
			tc.edit(updated)
			if got := p.Update(event.UpdateEvent{ObjectOld: old, ObjectNew: updated}); got != tc.want {
				t.Errorf("onboarding canary: admitted = %v, want %v", got, tc.want)
			}
			other, otherUpdated := base("compliance-audit-canary"), base("compliance-audit-canary")
			tc.edit(otherUpdated)
			if p.Update(event.UpdateEvent{ObjectOld: other, ObjectNew: otherUpdated}) {
				t.Error("another schedule's status move enqueued the PlatformAgent")
			}
		})
	}
}

// The child's command is the one the worker's allowlist returns verbatim (verbatimresult_test's
// inventoryCmd).
func TestTheOnboardingChildsCommandIsTheOneTheWorkerReturnsVerbatim(t *testing.T) {
	const inventoryCmd = "python3 /opt/kube-agents/scripts/fleet-audit/cluster_inventory_collect.py --record --project p1 --location us-central1 --cluster c1"
	filled := strings.NewReplacer("<project>", "p1", "<location>", "us-central1", "<cluster>", "c1").Replace(onboardingChildCommand)
	if filled != inventoryCmd {
		t.Errorf("the child's command = %q, want the worker test's %q", filled, inventoryCmd)
	}
}

func TestTheOnboardingCanaryRunsTheRecordRoute(t *testing.T) {
	for _, part := range []string{
		"audit id onboarding",
		"as its own command, exactly `" + onboardingChildCommand + "`",
		"the worker returns the record that command prints",
		"each child's report has a line `Saved verbatim to <path>`",
		"Never copy a child's quoted text",
		"--merge-records <project>/<location>/<cluster>=<that child's saved path> ... --out /tmp/manifest-onboarding.json",
		"never edit a saved file or run the merge again",
		"references/onboarding-audit.md",
	} {
		if !strings.Contains(onboardingCanaryPrompt, part) {
			t.Errorf("the onboarding canary's prompt doesn't say %q", part)
		}
	}
	assertTheRecordRoute(t, "onboarding", onboardingCanaryPrompt, "onboarding",
		"--manifest-file /tmp/manifest-onboarding.json", "--manifest-file /tmp/manifest-onboarding.json")
	if m, a := strings.Index(onboardingCanaryPrompt, "--merge-records"), strings.Index(onboardingCanaryPrompt, "`assemble "); m < 0 || a < m {
		t.Error("the onboarding canary's prompt doesn't merge before it assembles")
	}
}

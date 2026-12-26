package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// triggerScriptNamesPath is the script-name case list a2a/lib's trigger test
// and the AgentProfile CRD's spec.scripts test read too.
const triggerScriptNamesPath = "../../../a2a/lib/testdata/trigger-script-names.json"

// fakeScheduleGateway is the gateway as the reconciler sees it: the same
// idempotency key returns the same task, as the gateway's KV record does.
type fakeScheduleGateway struct {
	mu      sync.Mutex
	err     error
	tasks   map[string]string
	sends   []string
	origins []string
	// subs are the submissions as the bus submitter would send them.
	subs []triggerSubmitWire
	// onSubmit, when set, runs at each submission, before it is answered.
	onSubmit func(ScheduleSubmission)
}

func (g *fakeScheduleGateway) Submit(_ context.Context, sub ScheduleSubmission) (string, error) {
	if g.onSubmit != nil {
		g.onSubmit(sub)
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	g.sends = append(g.sends, sub.IdempotencyKey)
	g.origins = append(g.origins, sub.Origin)
	if sub.Schedule != nil {
		g.subs = append(g.subs, triggerSubmitFor(sub))
	}
	if g.err != nil {
		return "", g.err
	}
	if g.tasks == nil {
		g.tasks = map[string]string{}
	}
	if id, ok := g.tasks[sub.IdempotencyKey]; ok {
		return id, nil
	}
	id := fmt.Sprintf("task-%d", len(g.tasks)+1)
	g.tasks[sub.IdempotencyKey] = id
	return id, nil
}

func (g *fakeScheduleGateway) distinctRuns() int {
	g.mu.Lock()
	defer g.mu.Unlock()
	return len(g.tasks)
}

type fakeScheduleTracker struct {
	state ScheduleTaskState
	calls int
}

func (t *fakeScheduleTracker) State(context.Context, *agentv1alpha1.AgentSchedule, string) (ScheduleTaskState, error) {
	t.calls++
	return t.state, nil
}

// fakeScheduleStopper is the gateway's stop: it records the tasks it was
// asked to stop and answers result, or err.
type fakeScheduleStopper struct {
	result string
	err    error
	stops  []string
}

func (s *fakeScheduleStopper) Stop(_ context.Context, _ *agentv1alpha1.AgentSchedule, taskID string) (string, error) {
	s.stops = append(s.stops, taskID)
	return s.result, s.err
}

type scheduleFixture struct {
	r       *AgentScheduleReconciler
	c       client.Client
	gw      *fakeScheduleGateway
	tracker *fakeScheduleTracker
	stopper *fakeScheduleStopper
	clock   time.Time
	key     types.NamespacedName
}

// created is every fixture schedule's creation time: an hourly schedule's
// first slot is 01:00.
var scheduleCreated = time.Date(2026, 11, 11, 0, 30, 0, 0, time.UTC)

// scheduleAgent is the fixture's install: the PlatformAgent in the
// schedules' namespace.
func scheduleAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kubeagents-system", UID: "agent-uid"}}
}

func newScheduleFixture(t *testing.T, mutate func(*agentv1alpha1.AgentSchedule), profileTiers ...string) *scheduleFixture {
	t.Helper()
	return newScheduleFixtureWith(t, mutate, true, profileTiers...)
}

func newScheduleFixtureWith(t *testing.T, mutate func(*agentv1alpha1.AgentSchedule), withAgent bool, profileTiers ...string) *scheduleFixture {
	t.Helper()
	if len(profileTiers) == 0 {
		profileTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	}
	profile := testAgentProfile("kubeagents-system", "fleet-audit", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = profileTiers
		// The run deadline the dispatcher applies, equal to the fixture
		// schedule's own, so the deadline tests read either way (#8276).
		p.Spec.Lifecycle.ActiveDeadlineSeconds = 3600
		// Ten minutes of queue: a run is Lost only past the queue, the
		// Job's five-minute start, the deadline and five minutes' grace,
		// so 20 minutes past the deadline.
		p.Spec.QueueTimeoutSeconds = 600
	})
	sched := &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: "compliance-audit", Namespace: "kubeagents-system", Generation: 1,
			CreationTimestamp: metav1.NewTime(scheduleCreated),
			Labels:            map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
			// Built-in by default: the install's PlatformAgent controls it.
			// User schedules don't fire yet (an admitted one reads UserSchedulesDeferred).
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
				Name: "platform-agent", UID: "agent-uid", Controller: ptr.To(true),
			}},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:                "0 * * * *",
			ProfileRef:              agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"},
			Prompt:                  "Run the compliance audit.",
			StartingDeadlineSeconds: ptr.To[int64](900),
			ActiveDeadlineSeconds:   ptr.To[int64](3600),
		},
	}
	if mutate != nil {
		mutate(sched)
	}
	// A migrated run must name a cluster (migratedClusterProblem), so a
	// migrated schedule that names no target gets a profile pinned to one,
	// as an install's cluster agent is.
	if migratedLabelled(sched) && len(sched.Spec.Parameters) == 0 {
		profile.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
	}
	objs := []client.Object{&profile, sched}
	if withAgent {
		objs = append(objs, scheduleAgent())
	}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).
		WithObjects(objs...).WithStatusSubresource(&agentv1alpha1.AgentSchedule{}).Build()
	f := &scheduleFixture{c: c, gw: &fakeScheduleGateway{}, tracker: &fakeScheduleTracker{state: ScheduleTaskState{Found: true}},
		stopper: &fakeScheduleStopper{result: triggerStopStopped}, key: client.ObjectKeyFromObject(sched)}
	// The fixture's schedule is one the PlatformAgent renders, so a labelled,
	// controlled one runs as built-in.
	builtin := sched.Name
	f.r = &AgentScheduleReconciler{Client: c, Scheme: c.Scheme(), Submitter: f.gw, Tracker: f.tracker, Stopper: f.stopper, Now: func() time.Time { return f.clock },
		BuiltinNames: func(*agentv1alpha1.PlatformAgent) []string { return []string{builtin} },
		// The creator admission policy in place, as the chart ships it, so a
		// user schedule that passes everything else is admitted.
		CreatorPolicySignalled: func() bool { return true },
		OperatorUsername:       func(context.Context) (string, error) { return testOperatorUsername, nil }}
	policy, binding := shippedCreatorPolicy(t)
	// The policy takes the namespace's ScheduleRunners as its param (#9233),
	// so that list is in place too: this reader holds no PlatformAgent, so the
	// list it expects is empty.
	// The provenance policy in place too, installed before any schedule, so
	// a migrated schedule that passes everything else is admitted.
	prov, provBinding := shippedProvenancePolicy(t)
	prov.UID = testProvenancePolicyUID
	prov.CreationTimestamp = metav1.NewTime(provenancePolicyCreated)
	provBinding.CreationTimestamp = metav1.NewTime(provenancePolicyCreated)
	f.r.APIReader = fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(policy, binding, prov, provBinding, testRunners(sched.Namespace)).Build()
	return f
}

func (f *scheduleFixture) at(t *testing.T, when time.Time) ctrl.Result {
	t.Helper()
	f.clock = when
	res, err := f.r.Reconcile(context.Background(), ctrl.Request{NamespacedName: f.key})
	if err != nil {
		t.Fatalf("Reconcile at %s: %v", when.Format(time.RFC3339), err)
	}
	return res
}

func (f *scheduleFixture) get(t *testing.T) *agentv1alpha1.AgentSchedule {
	t.Helper()
	var s agentv1alpha1.AgentSchedule
	if err := f.c.Get(context.Background(), f.key, &s); err != nil {
		t.Fatal(err)
	}
	return &s
}

// listScripts sets the fixture profile's spec.scripts to names, the
// allowlist a script schedule's script must be on.
func (f *scheduleFixture) listScripts(t *testing.T, names ...string) {
	t.Helper()
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: f.key.Namespace, Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.Scripts = nil
	for _, n := range names {
		p.Spec.Scripts = append(p.Spec.Scripts, agentv1alpha1.AgentProfileScript{
			Name: n, Path: agentv1alpha1.AgentProfileScriptRoot + n + ".py", TimeoutSeconds: 300,
		})
	}
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
}

func hourAt(h, m int) time.Time { return time.Date(2026, 11, 11, h, m, 0, 0, time.UTC) }

// A due slot is claimed, submitted with its idempotency key, and recorded;
// the schedule moves to its next slot.
func TestAgentScheduleFiresADueSlotOnce(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	if n := len(f.gw.sends); n != 0 {
		t.Fatalf("submitted %d runs before the first slot", n)
	}
	if got := f.get(t).Status.NextScheduleTime.UTC(); !got.Equal(hourAt(1, 0)) {
		t.Fatalf("next = %s, want 01:00", got)
	}
	f.at(t, hourAt(1, 0).Add(10*time.Second))
	s := f.get(t)
	if want := fmt.Sprintf("schedule/kubeagents-system/compliance-audit/%d", hourAt(1, 0).Unix()); len(f.gw.sends) != 1 || f.gw.sends[0] != want {
		t.Fatalf("sends = %v, want one with key %s", f.gw.sends, want)
	}
	if s.Status.ActiveTaskID != "task-1" || !s.Status.LastScheduleTime.UTC().Equal(hourAt(1, 0)) ||
		!s.Status.NextScheduleTime.UTC().Equal(hourAt(2, 0)) || s.Status.PendingSlot != nil {
		t.Fatalf("status after the run = %+v", s.Status)
	}
	if c := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("Accepted = %+v", c)
	}
}

// The claim is in the API before the gateway sees the submission: a crash
// at the gateway call leaves the slot claimed, so the next leader re-sends it.
func TestAgentScheduleTheClaimIsStoredBeforeTheSubmission(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	var stored *agentv1alpha1.AgentSchedulePendingSlot
	f.gw.onSubmit = func(sub ScheduleSubmission) {
		var s agentv1alpha1.AgentSchedule
		if err := f.c.Get(context.Background(), f.key, &s); err != nil {
			t.Error(err)
			return
		}
		stored = s.Status.PendingSlot
		if stored == nil || stored.IdempotencyKey != sub.IdempotencyKey {
			t.Errorf("at submission the stored claim is %+v, want key %s", stored, sub.IdempotencyKey)
		}
	}
	f.at(t, hourAt(1, 0))
	if stored == nil {
		t.Fatal("no claim was stored before the submission")
	}
}

// A restart after the claim (and perhaps after the gateway took it) re-sends
// the same key, so the run is neither doubled nor dropped.
func TestAgentScheduleARestartAfterTheClaimResendsTheSameKey(t *testing.T) {
	slot := hourAt(1, 0)
	key := fmt.Sprintf("schedule/kubeagents-system/compliance-audit/%d", slot.Unix())
	f := newScheduleFixture(t, nil)
	// The gateway took it before the crash.
	if _, err := f.gw.Submit(context.Background(), ScheduleSubmission{IdempotencyKey: key}); err != nil {
		t.Fatal(err)
	}
	s := f.get(t)
	s.Status.NextScheduleTime = ptrTime(slot)
	s.Status.PendingSlot = &agentv1alpha1.AgentSchedulePendingSlot{SlotTime: metav1.NewTime(slot), IdempotencyKey: key, ClaimedAt: metav1.NewTime(slot)}
	if err := f.c.Status().Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, slot.Add(time.Minute))
	s = f.get(t)
	if f.gw.distinctRuns() != 1 || s.Status.ActiveTaskID != "task-1" || s.Status.PendingSlot != nil {
		t.Fatalf("runs = %d, status = %+v; want the one run adopted", f.gw.distinctRuns(), s.Status)
	}
}

// A gateway that stays down holds the claim and retries until the starting
// deadline, then counts the slot once as gatewayUnavailable, not again as a
// missed window.
func TestAgentScheduleAGatewayDownUntilTheDeadlineCountsOnce(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
	f.at(t, hourAt(0, 45))
	res := f.at(t, hourAt(1, 1))
	if s := f.get(t); s.Status.PendingSlot == nil || res.RequeueAfter != agentScheduleRetry {
		t.Fatalf("pending = %+v, requeue = %s; want the claim held and a retry", s.Status.PendingSlot, res.RequeueAfter)
	}
	f.at(t, hourAt(1, 20))
	s := f.get(t)
	if s.Status.PendingSlot != nil || s.Status.SkipCounts.GatewayUnavailable != 1 || s.Status.SkipCounts.MissedWindow != 0 ||
		!s.Status.NextScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("status = %+v", s.Status)
	}
	f.gw.err = nil
	f.at(t, hourAt(2, 0))
	if s := f.get(t); s.Status.SkipCounts.MissedWindow != 0 || s.Status.ActiveTaskID == "" ||
		!s.Status.LastScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("after the gateway came back: %+v; want the 02:00 slot run and nothing counted again", s.Status)
	}
}

// A slot that passes while suspended is counted and not run later.
func TestAgentScheduleSuspendedSlotsAreCountedNotRun(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true })
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 5))
	s := f.get(t)
	if len(f.gw.sends) != 0 || s.Status.SkipCounts.Suspended != 1 || !s.Status.NextScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("sends = %v, status = %+v", f.gw.sends, s.Status)
	}
	s.Spec.Suspend = false
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(1, 30))
	if len(f.gw.sends) != 0 {
		t.Fatalf("unsuspending ran the stale slot: %v", f.gw.sends)
	}
	f.at(t, hourAt(2, 0))
	if s := f.get(t); len(f.gw.sends) != 1 || !s.Status.LastScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("sends = %v, status = %+v; want the first slot after unsuspending run", f.gw.sends, s.Status)
	}
}

// An outage past the starting deadline counts one missed window and runs the
// latest slot still inside it.
func TestAgentScheduleAnOutageRunsTheLatestSlotInsideTheDeadline(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(4, 10))
	s := f.get(t)
	if s.Status.SkipCounts.MissedWindow != 1 || len(f.gw.sends) != 1 || !s.Status.LastScheduleTime.UTC().Equal(hourAt(4, 0)) {
		t.Fatalf("sends = %v, status = %+v; want one missed window and the 04:00 slot run", f.gw.sends, s.Status)
	}
}

// An outage that ends past the latest slot's deadline runs nothing.
func TestAgentScheduleAnOutagePastEveryDeadlineRunsNothing(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(4, 30))
	s := f.get(t)
	if s.Status.SkipCounts.MissedWindow != 1 || len(f.gw.sends) != 0 || !s.Status.NextScheduleTime.UTC().Equal(hourAt(5, 0)) {
		t.Fatalf("sends = %v, status = %+v", f.gw.sends, s.Status)
	}
}

// Forbid: a slot that comes due while the last run is live is skipped.
func TestAgentScheduleASlotDuringALiveRunIsSkipped(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.at(t, hourAt(2, 0))
	s := f.get(t)
	if f.gw.distinctRuns() != 1 || s.Status.SkipCounts.AlreadyRunning != 1 || s.Status.ActiveTaskID != "task-1" {
		t.Fatalf("runs = %d, status = %+v", f.gw.distinctRuns(), s.Status)
	}
}

// A run whose task vanished is recorded Lost, and the due slot runs.
func TestAgentScheduleAVanishedRunIsLostAndDoesNotWedge(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: false}
	f.at(t, hourAt(2, 0))
	s := f.get(t)
	if s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost || s.Status.ActiveTaskID != "task-2" {
		t.Fatalf("status = %+v; want the first run Lost and the 02:00 slot running", s.Status)
	}
}

// A run past its active deadline plus grace, with no terminal, is Lost.
func TestAgentScheduleARunPastItsDeadlineIsLost(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 6 * * *" })
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(7, 19))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was given up inside its queue, Job start, deadline and grace")
	}
	f.at(t, hourAt(7, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost || s.Status.ActiveTaskID != "" {
		t.Fatalf("status = %+v", s.Status)
	}
}

// A terminal is recorded, on the status and in the recent-runs ring.
func TestAgentScheduleRecordsATerminal(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 20)}
	f.at(t, hourAt(1, 21))
	s := f.get(t)
	if s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeSucceeded || s.Status.ActiveTaskID != "" ||
		len(s.Status.RecentRuns) != 1 || s.Status.RecentRuns[0].Outcome != agentv1alpha1.AgentScheduleOutcomeSucceeded {
		t.Fatalf("status = %+v", s.Status)
	}
}

// A terminal's reason is recorded on the run and as the last reason; a reason
// off the CRD's shape is dropped rather than failing the status write; a Lost
// run carries none.
func TestAgentScheduleRecordsARunsReason(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeFailed, CompletedAt: hourAt(1, 20), Reason: "deadline-exceeded"}
	f.at(t, hourAt(1, 21))
	s := f.get(t)
	if s.Status.LastReason != "deadline-exceeded" || len(s.Status.RecentRuns) != 1 || s.Status.RecentRuns[0].Reason != "deadline-exceeded" {
		t.Fatalf("status = %+v; want the run and the last reason deadline-exceeded", s.Status)
	}
	// The next run is Lost: the last reason is cleared, not carried over.
	f.tracker.state = ScheduleTaskState{Found: true}
	f.at(t, hourAt(2, 0))
	f.tracker.state = ScheduleTaskState{Found: false}
	f.at(t, hourAt(3, 0))
	s = f.get(t)
	if s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost || s.Status.LastReason != "" {
		t.Fatalf("status = %+v; want a Lost run with no reason", s.Status)
	}
	// A reason off the CRD's shape is dropped (knownReason). The fixture's
	// client doesn't validate the CRD pattern; TestRunReasonShapeIsTheCRDsPattern
	// pins that knownReason is that pattern.
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeFailed, CompletedAt: hourAt(3, 20), Reason: "not a token; with detail"}
	f.at(t, hourAt(3, 21))
	s = f.get(t)
	if s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeFailed || s.Status.LastReason != "" || s.Status.RecentRuns[0].Reason != "" {
		t.Fatalf("status = %+v; want an off-shape reason dropped", s.Status)
	}
}

func TestKnownReason(t *testing.T) {
	for in, want := range map[string]string{
		"write-refused":          "write-refused",
		"error_during_execution": "error_during_execution",
		"":                       "",
		"has space":              "",
		"reason: x":              "",
		strings.Repeat("a", 65):  "",
	} {
		if got := knownReason(in); got != want {
			t.Errorf("knownReason(%q) = %q, want %q", in, got, want)
		}
	}
}

// run-now starts a run with its own key and leaves the cadence alone; a
// second token while that run is live adopts it.
func TestAgentScheduleRunNowStartsOrAdoptsARun(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	s := f.get(t)
	s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: "t1"}
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 50))
	s = f.get(t)
	if len(f.gw.sends) != 1 || f.gw.sends[0] != "run-now/kubeagents-system/compliance-audit/t1" ||
		s.Status.LastHandledRunNow != "t1" || !s.Status.NextScheduleTime.UTC().Equal(hourAt(1, 0)) || s.Status.LastScheduleTime != nil {
		t.Fatalf("sends = %v, status = %+v", f.gw.sends, s.Status)
	}
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t2"
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 55))
	if s = f.get(t); len(f.gw.sends) != 1 || s.Status.LastHandledRunNow != "t2" || s.Status.ActiveTaskID != "task-1" {
		t.Fatalf("a run-now during a live run started a second one: sends = %v, status = %+v", f.gw.sends, s.Status)
	}
}

// annotate sets the schedule's stop token.
func (f *scheduleFixture) annotateStop(t *testing.T, token string) {
	t.Helper()
	s := f.get(t)
	if s.Annotations == nil {
		s.Annotations = map[string]string{}
	}
	s.Annotations[agentv1alpha1.AgentScheduleStopAnnotation] = token
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
}

// A new stop token ends the run in flight through the gateway, once (#6052):
// the token is recorded as handled, the same token again stops nothing, and
// the run's canceled terminal lands as Cancelled.
func TestAgentScheduleAStopTokenEndsTheRunInFlightOnce(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	active := f.get(t).Status.ActiveTaskID
	if active == "" {
		t.Fatal("no run in flight")
	}
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 2))
	s := f.get(t)
	if len(f.stopper.stops) != 1 || f.stopper.stops[0] != active || s.Status.LastHandledStop != "s1" {
		t.Fatalf("stops = %v, lastHandledStop = %q", f.stopper.stops, s.Status.LastHandledStop)
	}
	f.at(t, hourAt(1, 3))
	if len(f.stopper.stops) != 1 {
		t.Fatalf("a handled token stopped again: %v", f.stopper.stops)
	}
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: scheduleOutcomeFor(a2aStateCanceled), CompletedAt: hourAt(1, 4)}
	f.at(t, hourAt(1, 5))
	s = f.get(t)
	if s.Status.ActiveTaskID != "" || len(s.Status.RecentRuns) != 1 || s.Status.RecentRuns[0].Outcome != agentv1alpha1.AgentScheduleOutcomeCancelled {
		t.Fatalf("after the canceled terminal: %+v", s.Status)
	}
}

// With nothing running, a stop token is handled at once and asks the gateway
// nothing. A claim still in flight isn't dropped (the gateway may already have
// taken it): the token waits until the claim resolves into a run, which the
// next pass stops.
func TestAgentScheduleAStopWaitsForAClaimInFlight(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.annotateStop(t, "s0")
	f.at(t, hourAt(0, 45))
	if s := f.get(t); s.Status.LastHandledStop != "s0" || len(f.stopper.stops) != 0 {
		t.Fatalf("with nothing running: lastHandledStop = %q, stops = %v", s.Status.LastHandledStop, f.stopper.stops)
	}
	f.gw.err = fmt.Errorf("dial: %w", ErrScheduleGatewayUnavailable)
	f.at(t, hourAt(1, 0))
	if f.get(t).Status.PendingSlot == nil {
		t.Fatal("no claim held")
	}
	f.annotateStop(t, "s1")
	f.gw.err = nil
	f.at(t, hourAt(1, 1))
	s := f.get(t)
	if s.Status.ActiveTaskID == "" || s.Status.LastHandledStop != "s0" || len(f.stopper.stops) != 0 {
		t.Fatalf("the claim in flight: status = %+v, stops = %v", s.Status, f.stopper.stops)
	}
	f.at(t, hourAt(1, 2))
	s = f.get(t)
	if s.Status.LastHandledStop != "s1" || len(f.stopper.stops) != 1 || f.stopper.stops[0] != s.Status.ActiveTaskID {
		t.Fatalf("the run the claim became: lastHandledStop = %q, stops = %v", s.Status.LastHandledStop, f.stopper.stops)
	}
}

// A run-now asked for after a stop isn't an adoption of the run being
// stopped: it waits for that run to settle, then starts a new one.
func TestAgentScheduleARunNowAfterAStopStartsANewRun(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	first := f.get(t).Status.ActiveTaskID
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 1))
	s := f.get(t)
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "r1"
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(1, 2))
	if s = f.get(t); s.Status.LastHandledRunNow != "" || len(f.gw.sends) != 1 {
		t.Fatalf("the run-now adopted the stopping run: lastHandledRunNow = %q, sends = %v", s.Status.LastHandledRunNow, f.gw.sends)
	}
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: scheduleOutcomeFor(a2aStateCanceled), CompletedAt: hourAt(1, 3)}
	f.at(t, hourAt(1, 4))
	s = f.get(t)
	if s.Status.LastHandledRunNow != "r1" || len(f.gw.sends) != 2 || s.Status.ActiveTaskID == first || s.Status.StoppedTaskID != "" {
		t.Fatalf("after the stopped run settled: status = %+v, sends = %v", s.Status, f.gw.sends)
	}
}

// A stop the gateway refuses for good is handled, not retried.
func TestAgentScheduleARefusedStopIsNotRetried(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.stopper.err = fmt.Errorf("%w (invalid): the run predates the record of its trigger", errTriggerStopRefused)
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 1))
	f.at(t, hourAt(1, 2))
	if s := f.get(t); s.Status.LastHandledStop != "s1" || len(f.stopper.stops) != 1 {
		t.Fatalf("lastHandledStop = %q, stops = %v", s.Status.LastHandledStop, f.stopper.stops)
	}
}

// An API server serving a CRD from before lastHandledStop prunes it. The
// stop isn't sent then: a token that can't be recorded would read as new on
// every pass and stop every later run.
func TestAgentScheduleAStopIsNotSentWhenTheTokenCantBeRecorded(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.r.Client = interceptor.NewClient(f.c.(client.WithWatch), interceptor.Funcs{
		SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			if s, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
				s.Status.LastHandledStop, s.Status.StoppedTaskID = "", ""
			}
			return c.SubResource(sub).Update(ctx, obj, opts...)
		},
	})
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 1))
	f.at(t, hourAt(1, 2))
	if len(f.stopper.stops) != 0 {
		t.Fatalf("a stop was sent with its token pruned: %v", f.stopper.stops)
	}
}

// A gateway that doesn't answer the stop (an older one, say) leaves the token
// unhandled and comes back soon; the next pass that's answered handles it.
func TestAgentScheduleAnUnansweredStopIsTriedAgain(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.stopper.err = fmt.Errorf("no answer: %w", ErrScheduleGatewayUnavailable)
	f.annotateStop(t, "s1")
	res := f.at(t, hourAt(1, 1))
	if s := f.get(t); s.Status.LastHandledStop != "" || res.RequeueAfter > agentScheduleRetry {
		t.Fatalf("an unanswered stop: lastHandledStop = %q, requeue = %s", s.Status.LastHandledStop, res.RequeueAfter)
	}
	f.stopper.err = nil
	f.at(t, hourAt(1, 2))
	if s := f.get(t); s.Status.LastHandledStop != "s1" || len(f.stopper.stops) != 2 {
		t.Fatalf("the retry: lastHandledStop = %q, stops = %v", s.Status.LastHandledStop, f.stopper.stops)
	}
}

// A refusal under the trigger's cap counts the slot and does not retry it.
func TestAgentScheduleARateLimitedSlotIsCountedNotRetried(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = ErrScheduleRateLimited
	f.at(t, hourAt(0, 45))
	res := f.at(t, hourAt(1, 0))
	s := f.get(t)
	if s.Status.SkipCounts.RateLimited != 1 || s.Status.PendingSlot != nil || res.RequeueAfter == agentScheduleRetry {
		t.Fatalf("status = %+v, requeue = %s", s.Status, res.RequeueAfter)
	}
}

// A creator the install no longer accepts (#5624) is counted on its own and
// shown on the Submitted condition, and the slot is dropped, not retried; no
// other counter moves.
func TestAgentScheduleACreatorUnauthorizedSlotIsCountedNotRetried(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = fmt.Errorf("%w: the schedule's creator no longer has an identity this install accepts", ErrScheduleCreatorUnauthorized)
	f.at(t, hourAt(0, 45))
	res := f.at(t, hourAt(1, 0))
	s := f.get(t)
	if s.Status.SkipCounts.CreatorUnauthorized != 1 || s.Status.PendingSlot != nil || res.RequeueAfter == agentScheduleRetry {
		t.Fatalf("status = %+v, requeue = %s", s.Status, res.RequeueAfter)
	}
	if c := s.Status.SkipCounts; c.RateLimited != 0 || c.GatewayUnavailable != 0 || c.MissedWindow != 0 {
		t.Errorf("another counter moved: %+v", c)
	}
	cond := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
	if cond == nil || cond.Status != metav1.ConditionFalse || !strings.Contains(cond.Message, "creator") {
		t.Errorf("Submitted = %+v, want False naming the creator", cond)
	}
}

// A user run refused because the gateway mints no run claims is counted on
// its own, and the Submitted condition says user schedules need run claims
// on, so a creator whose schedule never fires can see why. The slot is
// dropped, not retried.
func TestAgentScheduleARunClaimsOffSlotIsCountedNotRetried(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = fmt.Errorf("%w: the gateway mints no run claims", ErrScheduleRunClaimsOff)
	f.at(t, hourAt(0, 45))
	res := f.at(t, hourAt(1, 0))
	s := f.get(t)
	if s.Status.SkipCounts.RunClaimsOff != 1 || s.Status.SkipCounts.CreatorUnauthorized != 0 || s.Status.PendingSlot != nil || res.RequeueAfter == agentScheduleRetry {
		t.Fatalf("status = %+v, requeue = %s", s.Status, res.RequeueAfter)
	}
	cond := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
	if cond == nil || cond.Status != metav1.ConditionFalse || !strings.Contains(cond.Message, "user schedules need run claims on") {
		t.Errorf("Submitted = %+v, want False saying user schedules need run claims on", cond)
	}
}

// A run that ends with no final delivery yet is asked about once on the pass
// that settles it, not a second time for its delivery on the same pass: that
// answer was just read. The next pass asks for the delivery.
func TestAgentScheduleASettlingRunIsAskedAboutOncePerPass(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 5)}
	f.tracker.calls = 0
	f.at(t, hourAt(1, 6))
	if s := f.get(t); s.Status.ActiveTaskID != "" || f.tracker.calls != 1 {
		t.Fatalf("settling pass: active = %q, tracker calls = %d, want 1", s.Status.ActiveTaskID, f.tracker.calls)
	}
	f.at(t, hourAt(1, 7))
	if f.tracker.calls != 2 {
		t.Fatalf("the next pass: tracker calls = %d, want 2 (its delivery)", f.tracker.calls)
	}
}

// A refusal of the submission itself (here tier_not_allowed) drops the slot
// at once, without retrying it inside the starting deadline or counting it as
// an outage, and says so on the Submitted condition. The next slot tries
// again, and a run the gateway takes sets the condition back to True.
func TestAgentScheduleARefusedSubmissionIsShownNotRetried(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = fmt.Errorf("%w (tier_not_allowed): the profile does not allow unattended", errTriggerRefused)
	f.at(t, hourAt(0, 45))
	res := f.at(t, hourAt(1, 0))
	s := f.get(t)
	if len(f.gw.sends) != 1 || s.Status.PendingSlot != nil || res.RequeueAfter == agentScheduleRetry {
		t.Fatalf("sends = %v, status = %+v, requeue = %s", f.gw.sends, s.Status, res.RequeueAfter)
	}
	if s.Status.SkipCounts.GatewayUnavailable != 0 || !s.Status.NextScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("a refusal was counted as an outage or held the slot: %+v", s.Status)
	}
	c := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonGatewayRefused || !strings.Contains(c.Message, "tier_not_allowed") {
		t.Fatalf("Submitted = %+v", c)
	}
	f.at(t, hourAt(1, 10))
	if len(f.gw.sends) != 1 {
		t.Fatalf("the refused slot was sent again: %v", f.gw.sends)
	}
	f.gw.err = nil
	f.at(t, hourAt(2, 0))
	s = f.get(t)
	c = meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
	if len(f.gw.sends) != 2 || s.Status.ActiveTaskID == "" || c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("the next slot: sends = %v, status = %+v", f.gw.sends, s.Status)
	}
}

// A name the run's trigger can't carry (a dot, or past 63 characters) reads
// Accepted=False and fires nothing, rather than being refused at every slot.
func TestAgentScheduleANameTheTriggerCantCarryIsNotAccepted(t *testing.T) {
	for _, name := range []string{"team.a.nightly", strings.Repeat("a", 64)} {
		f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Name = name })
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.sends) != 0 {
			t.Fatalf("%s: submitted %v", name, f.gw.sends)
		}
		c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonInvalidName {
			t.Fatalf("%s: Accepted = %+v", name, c)
		}
	}
}

// Nothing fires for a schedule that doesn't parse, or whose profile is
// missing or doesn't allow the unattended tier.
func TestAgentScheduleNotAcceptedFiresNothing(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
		tiers  []string
		reason string
	}{
		{"bad cron", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "61 * * * *" }, nil, agentScheduleReasonInvalidSchedule},
		{"time zone", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "CRON_TZ=Asia/Tokyo 0 * * * *" }, nil, agentScheduleReasonInvalidSchedule},
		{"never matches", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 0 30 2 *" }, nil, agentScheduleReasonInvalidSchedule},
		{"no profile", func(s *agentv1alpha1.AgentSchedule) { s.Spec.ProfileRef.Name = "missing" }, nil, agentScheduleReasonProfileNotFound},
		{"read only", nil, []string{agentv1alpha1.AgentProfileTierRead}, agentScheduleReasonProfileDisallowed},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, tc.mutate, tc.tiers...)
			f.at(t, hourAt(1, 0))
			f.at(t, hourAt(2, 0))
			s := f.get(t)
			c := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
			if len(f.gw.sends) != 0 || c == nil || c.Status != metav1.ConditionFalse || c.Reason != tc.reason {
				t.Fatalf("sends = %v, Accepted = %+v; want none and reason %s", f.gw.sends, c, tc.reason)
			}
		})
	}
}

// A built-in schedule's profile is held to a tier of the unattended mode by
// its mode (#9769): a Tier resource the operator rendered at that mode fires,
// as the built-in unattended does. One rendered interactive, or listed but
// not yet rendered with a mode, doesn't.
func TestAgentScheduleTakesAProfilesUnattendedModeTierResource(t *testing.T) {
	cluster := func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Parameters = map[string]string{"project": "p1", "location": "us-east1", "cluster": "prod"}
	}
	// The Tier resource itself, as an install holds it: the profile as stored
	// carries no tier modes, so the schedule check reads them from the Tiers
	// as the profile's renderers do. mode "" is no Tier at all.
	for _, tc := range []struct {
		name, mode string
		mutate     func(*agentv1alpha1.AgentSchedule)
		pinned     bool
		script     bool
		fires      bool
	}{
		{name: "a Tier of the unattended mode, naming a cluster", mode: tierModeUnattended, mutate: cluster, fires: true},
		{name: "a Tier of the unattended mode, on a pinned profile", mode: tierModeUnattended, pinned: true, fires: true},
		// A run naming no cluster gets its report credential at the tier's
		// mode, so a Tier resource of the unattended mode takes it too.
		{name: "a Tier of the unattended mode, naming no cluster", mode: tierModeUnattended, fires: true},
		// A script run's credential is re-verified by the worker with no tier
		// table, so a script schedule there still needs a cluster.
		{name: "a script at a Tier of the unattended mode, naming no cluster", mode: tierModeUnattended, script: true},
		{name: "a script at a Tier of the unattended mode, naming a cluster", mode: tierModeUnattended, script: true, mutate: cluster, fires: true},
		{name: "a Tier of the interactive mode", mode: tierModeInteractive, mutate: cluster},
		{name: "no Tier", mode: "", mutate: cluster},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mutate := tc.mutate
			if tc.script {
				mutate = func(s *agentv1alpha1.AgentSchedule) {
					s.Spec.Prompt, s.Spec.Script = "", "stall-watch"
					if tc.mutate != nil {
						tc.mutate(s)
					}
				}
			}
			f := newScheduleFixture(t, mutate, agentv1alpha1.AgentProfileTierRead, "nightly")
			if tc.script {
				f.listScripts(t, "stall-watch")
			}
			var p agentv1alpha1.AgentProfile
			if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
				t.Fatal(err)
			}
			if tc.mode != "" {
				tier := testTier("nightly", tc.mode)
				tier.Namespace = "kubeagents-system"
				if err := f.c.Create(context.Background(), &tier); err != nil {
					t.Fatal(err)
				}
			}
			if tc.pinned {
				p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
			}
			if err := f.c.Update(context.Background(), &p); err != nil {
				t.Fatal(err)
			}
			f.at(t, hourAt(1, 0))
			f.at(t, hourAt(2, 0))
			c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
			if tc.fires {
				if len(f.gw.sends) == 0 || c == nil || c.Reason == agentScheduleReasonProfileDisallowed {
					t.Fatalf("sends = %v, Accepted = %+v; want it fired", f.gw.sends, c)
				}
				return
			}
			if len(f.gw.sends) != 0 || c == nil || c.Reason != agentScheduleReasonProfileDisallowed {
				t.Fatalf("sends = %v, Accepted = %+v; want none and reason %s", f.gw.sends, c, agentScheduleReasonProfileDisallowed)
			}
		})
	}
}

// A schedule outside an install's namespace never fires.
func TestAgentScheduleWithNoPlatformAgentFiresNothing(t *testing.T) {
	f := newScheduleFixtureWith(t, nil, false)
	f.at(t, hourAt(1, 0))
	f.at(t, hourAt(2, 0))
	c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if len(f.gw.sends) != 0 || c == nil || c.Reason != agentScheduleReasonNoPlatformAgent {
		t.Fatalf("sends = %v, Accepted = %+v", f.gw.sends, c)
	}
}

// A schedule is builtin only when the install's PlatformAgent controls it
// and its origin label reads builtin: a broker kept to origin: user by the
// admission policy can add the controller reference but not the label, and a
// hand-written schedule can set the label but has no controller reference.
// Anything else is a user schedule, which with no creator stamped on it reads
// NeedsAdoption and never submits (#5624).
func TestAgentScheduleOriginNeedsTheControllerAndTheLabel(t *testing.T) {
	for _, tc := range []struct {
		name       string
		controlled bool
		label      string
		rendered   bool
		builtin    bool
		reason     string
	}{
		{"labelled builtin, not controlled", false, agentv1alpha1.AgentScheduleOriginBuiltin, true, false, agentScheduleReasonBuiltinNotFromOperator},
		{"controlled, labelled user", true, agentv1alpha1.AgentScheduleOriginUser, true, false, agentScheduleReasonNeedsAdoption},
		{"controlled, unlabelled", true, "", true, false, agentScheduleReasonNeedsAdoption},
		{"controlled and labelled builtin, not a schedule the install renders", true, agentv1alpha1.AgentScheduleOriginBuiltin, false, false, agentScheduleReasonBuiltinNotFromOperator},
		{"controlled by the install, labelled builtin, rendered", true, agentv1alpha1.AgentScheduleOriginBuiltin, true, true, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				if tc.label == "" {
					delete(s.Labels, agentv1alpha1.AgentScheduleOriginLabel)
				} else {
					s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = tc.label
				}
				if !tc.controlled {
					s.OwnerReferences = nil
				}
			})
			if !tc.rendered {
				f.r.BuiltinNames = func(*agentv1alpha1.PlatformAgent) []string { return nil }
			}
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if tc.builtin {
				if len(f.gw.origins) != 1 || f.gw.origins[0] != agentv1alpha1.AgentScheduleOriginBuiltin {
					t.Fatalf("origins = %v, want [builtin]", f.gw.origins)
				}
				return
			}
			if len(f.gw.origins) != 0 {
				t.Fatalf("submitted %v; a user schedule must not fire yet", f.gw.origins)
			}
			got := f.get(t)
			cond := meta.FindStatusCondition(got.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
			if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != tc.reason {
				t.Fatalf("Accepted = %+v, want False/%s", cond, tc.reason)
			}
		})
	}
}

// The operator renders no built-in schedules yet, so with the rendered set
// every builtin-labelled schedule reads BuiltinNotFromOperator and fires
// nothing, however it was written.
func TestAgentScheduleNoScheduleIsBuiltinUntilTheOperatorRendersOne(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.r.BuiltinNames = nil
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	cond := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if len(f.gw.sends) != 0 || cond == nil || cond.Reason != agentScheduleReasonBuiltinNotFromOperator {
		t.Fatalf("sends = %v, Accepted = %+v", f.gw.sends, cond)
	}
}

// A built-in schedule's script reaches the gateway on the run's trigger.
func TestAgentScheduleABuiltinScriptIsForwarded(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt, s.Spec.Script = "", "stall-watch"
	})
	f.listScripts(t, "stall-watch")
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if len(f.gw.subs) != 1 {
		t.Fatalf("submitted %d runs, want 1", len(f.gw.subs))
	}
	if sub := f.gw.subs[0]; sub.Skills != nil || sub.MaxTurns != 0 {
		t.Errorf("a script run's submission carries skills %v and maxTurns %d", sub.Skills, sub.MaxTurns)
	}
	got := f.gw.subs[0].Trigger
	if got != (triggerClaimWire{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit", Script: "stall-watch"}) {
		t.Fatalf("trigger = %+v, want the script on the built-in trigger", got)
	}
	c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("Accepted = %+v", c)
	}
}

// Only a built-in schedule may name a script: any other one that does reads
// Accepted=False, InvalidSchedule, whatever else would have held it back,
// and nothing is submitted. So does one naming both a prompt and a script,
// or neither, which the CRD refuses but a stored object might carry.
func TestAgentScheduleAScriptOffABuiltinIsNotAccepted(t *testing.T) {
	script := func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt, s.Spec.Script = "", "stall-watch" }
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
		notIn  bool
	}{
		{"a user schedule", func(s *agentv1alpha1.AgentSchedule) {
			script(s)
			s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginUser
			s.OwnerReferences = nil
		}, false},
		{"labelled builtin, not controlled", func(s *agentv1alpha1.AgentSchedule) {
			script(s)
			s.OwnerReferences = nil
		}, false},
		{"controlled and labelled, not one the install renders", script, true},
		{"a prompt and a script", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Script = "stall-watch" }, false},
		{"neither", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "" }, false},
		// The fake client stores what the CRD's CEL rule would refuse: a
		// script beside skills or maxTurns, on a built-in schedule whose
		// profile lists the script.
		{"a script with skills", func(s *agentv1alpha1.AgentSchedule) {
			script(s)
			s.Spec.Skills = []string{"fleet-audit"}
		}, false},
		{"a script with maxTurns", func(s *agentv1alpha1.AgentSchedule) {
			script(s)
			s.Spec.MaxTurns = ptr.To[int32](5)
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, tc.mutate)
			f.listScripts(t, "stall-watch")
			if tc.notIn {
				f.r.BuiltinNames = func(*agentv1alpha1.PlatformAgent) []string { return nil }
			}
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if len(f.gw.sends) != 0 {
				t.Fatalf("submitted %v", f.gw.sends)
			}
			c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
			if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonInvalidSchedule {
				t.Fatalf("Accepted = %+v, want False/%s", c, agentScheduleReasonInvalidSchedule)
			}
		})
	}
}

// A built-in schedule's script must be on its profile's spec.scripts: one the
// profile doesn't list reads Accepted=False, ProfileScriptUnknown, and
// nothing is submitted.
func TestAgentScheduleAScriptTheProfileDoesNotListIsNotAccepted(t *testing.T) {
	for _, listed := range [][]string{nil, {"other-script"}} {
		f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
			s.Spec.Prompt, s.Spec.Script = "", "stall-watch"
		})
		if listed != nil {
			f.listScripts(t, listed...)
		}
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.sends) != 0 {
			t.Fatalf("listed %v: submitted %v", listed, f.gw.sends)
		}
		c := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonProfileScriptUnknown ||
			!strings.Contains(c.Message, `"stall-watch"`) {
			t.Fatalf("listed %v: Accepted = %+v, want False/%s naming the script", listed, c, agentScheduleReasonProfileScriptUnknown)
		}
	}
}

// A built-in schedule with no script sends what it sent before spec.script
// existed, byte for byte: the operator's prompt-run fixture, which predates
// the field, with only the reconciler's own slot key and schedule.
func TestAgentScheduleAPromptRunIsUnchanged(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if len(f.gw.subs) != 1 {
		t.Fatalf("submitted %d runs, want 1", len(f.gw.subs))
	}
	got, err := json.Marshal(f.gw.subs[0])
	if err != nil {
		t.Fatal(err)
	}
	want := fmt.Sprintf(`{"trigger":{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"},`+
		`"idempotencyKey":"schedule/kubeagents-system/compliance-audit/%d",`+
		`"schedule":{"namespace":"kubeagents-system","name":"compliance-audit"},"profile":"fleet-audit",`+
		`"prompt":"Run the compliance audit.","activeDeadlineSeconds":3600,`+
		`"delivery":{"mode":"chat","jobKey":"compliance-audit"}}`, hourAt(1, 0).Unix())
	if string(got) != want {
		t.Fatalf("submission =\n%s\nwant\n%s", got, want)
	}
}

// TestAgentScheduleScriptNamesEnvtest holds spec.script to the names
// lib.ValidateTrigger takes, on the one case list a2a/lib's
// TestValidateTriggerScriptNamesMatchTheCRD reads, and holds prompt and
// script to exactly one.
func TestAgentScheduleScriptNamesEnvtest(t *testing.T) {
	raw, err := os.ReadFile(triggerScriptNamesPath)
	if err != nil {
		t.Fatal(err)
	}
	var names struct {
		Accepted []string `json:"accepted"`
		Refused  []string `json:"refused"`
	}
	if err := json.Unmarshal(raw, &names); err != nil {
		t.Fatal(err)
	}
	if len(names.Accepted) == 0 || len(names.Refused) == 0 {
		t.Fatalf("the case list is empty: %+v", names)
	}
	cl, _ := startEnvtest(t)
	ctx := context.Background()
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-system"}}); err != nil {
		t.Fatal(err)
	}
	n := 0
	mk := func(prompt, script string) *agentv1alpha1.AgentSchedule {
		n++
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: fmt.Sprintf("s-%d", n), Namespace: "kubeagents-system"},
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule: "20 6 * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "helpers"},
				Prompt: prompt, Script: script,
			},
		}
	}
	for _, name := range names.Accepted {
		s := mk("", name)
		if err := cl.Create(ctx, s); err != nil {
			t.Errorf("script %q refused: %v", name, err)
			continue
		}
		var back agentv1alpha1.AgentSchedule
		if err := cl.Get(ctx, client.ObjectKeyFromObject(s), &back); err != nil || back.Spec.Script != name {
			t.Errorf("script %q read back as %q (%v)", name, back.Spec.Script, err)
		}
	}
	for _, name := range names.Refused {
		if err := cl.Create(ctx, mk("", name)); err == nil || !apierrors.IsInvalid(err) {
			t.Errorf("script %q: create = %v, want refused as invalid", name, err)
		}
	}
	if err := cl.Create(ctx, mk("Run the audit.", "stall-watch")); err == nil || !apierrors.IsInvalid(err) ||
		!strings.Contains(err.Error(), "exactly one of spec.prompt and spec.script") {
		t.Errorf("a prompt and a script: create = %v, want the CEL rule's refusal", err)
	}
	if err := cl.Create(ctx, mk("", "")); err == nil || !apierrors.IsInvalid(err) ||
		!strings.Contains(err.Error(), "exactly one of spec.prompt and spec.script") {
		t.Errorf("neither: create = %v, want the CEL rule's refusal", err)
	}
	// skills and maxTurns shape a model run: beside a script they are
	// refused, and on a prompt run (an object as it was before script
	// existed) they still validate.
	turns := int32(5)
	withSkills := mk("", "stall-watch")
	withSkills.Spec.Skills = []string{"fleet-audit"}
	withTurns := mk("", "stall-watch")
	withTurns.Spec.MaxTurns = &turns
	for what, s := range map[string]*agentv1alpha1.AgentSchedule{"skills": withSkills, "maxTurns": withTurns} {
		if err := cl.Create(ctx, s); err == nil || !apierrors.IsInvalid(err) ||
			!strings.Contains(err.Error(), "a script run takes neither") {
			t.Errorf("a script with %s: create = %v, want the CEL rule's refusal", what, err)
		}
	}
	promptRun := mk("Run the audit.", "")
	promptRun.Spec.Skills = []string{"fleet-audit"}
	promptRun.Spec.MaxTurns = &turns
	if err := cl.Create(ctx, promptRun); err != nil {
		t.Errorf("a prompt run with skills and maxTurns: create = %v, want accepted", err)
	}
	// An empty script sent explicitly is refused too, not read as absent.
	u := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": agentv1alpha1.GroupVersion.String(), "kind": "AgentSchedule",
		"metadata": map[string]any{"name": "empty-script", "namespace": "kubeagents-system"},
		"spec":     map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "prompt": "no-op", "script": ""},
	}}
	if err := cl.Create(ctx, u); err == nil || !apierrors.IsInvalid(err) {
		t.Errorf("an explicit empty script: create = %v, want refused as invalid", err)
	}
}

// Editing the schedule moves the next slot to the new schedule's.
func TestAgentScheduleASpecEditMovesTheNextSlot(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 0 1 1 *" })
	f.at(t, hourAt(0, 45))
	s := f.get(t)
	s.Spec.Schedule = "*/5 * * * *"
	s.Generation = 2
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 46))
	if got := f.get(t).Status.NextScheduleTime.UTC(); !got.Equal(hourAt(0, 50)) {
		t.Fatalf("next after the edit = %s, want 00:50", got)
	}
}

// An error the reconciler doesn't know holds the claim until the starting
// deadline, then counts the slot and moves on, rather than wedging.
func TestAgentScheduleAnUnknownSubmitErrorDoesNotWedge(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.gw.err = fmt.Errorf("profile tier re-check refused: 403")
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 1))
	if s := f.get(t); s.Status.PendingSlot == nil {
		t.Fatal("the claim was dropped inside the deadline")
	}
	f.at(t, hourAt(1, 20))
	s := f.get(t)
	if s.Status.PendingSlot != nil || s.Status.SkipCounts.GatewayUnavailable != 1 || !s.Status.NextScheduleTime.UTC().Equal(hourAt(2, 0)) {
		t.Fatalf("status = %+v", s.Status)
	}
}

type erringScheduleTracker struct{}

func (erringScheduleTracker) State(context.Context, *agentv1alpha1.AgentSchedule, string) (ScheduleTaskState, error) {
	return ScheduleTaskState{}, fmt.Errorf("bus unavailable")
}

// A tracker that keeps failing still lets the deadline settle the run.
func TestAgentScheduleATrackerErrorStillHonoursTheDeadline(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 6 * * *" })
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.r.Tracker = erringScheduleTracker{}
	f.at(t, hourAt(6, 30))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("a tracker error settled the run inside its deadline")
	}
	f.at(t, hourAt(7, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost || s.Status.ActiveTaskID != "" {
		t.Fatalf("status = %+v; want Lost past the deadline", s.Status)
	}
}

// An outcome the status can't hold is recorded as Failed, and the status
// write goes through.
func TestAgentScheduleAnUnknownOutcomeIsFailed(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: "Canceled", CompletedAt: hourAt(1, 10)}
	f.at(t, hourAt(1, 11))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeFailed || s.Status.ActiveTaskID != "" {
		t.Fatalf("status = %+v", s.Status)
	}
}

// Unset, the run deadline is the profile's: a profile that allows two hours
// keeps a run alive past one, so Forbid holds.
func TestAgentScheduleTheRunDeadlineDefaultsToTheProfiles(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.Lifecycle.ActiveDeadlineSeconds = 7200
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(8, 19))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside a profile that allows two hours, plus queue, Job start and grace")
	}
	f.at(t, hourAt(8, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the profile's deadline plus grace", s.Status)
	}
}

// setProfileDeadline sets the fixture profile's lifecycle.activeDeadlineSeconds.
func (f *scheduleFixture) setProfileDeadline(t *testing.T, seconds int64) {
	t.Helper()
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.Lifecycle.ActiveDeadlineSeconds = seconds
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
}

// setProfileTurnBudget sets the profile's spec.harness.maxTurns.
func (f *scheduleFixture) setProfileTurnBudget(t *testing.T, n int32) {
	t.Helper()
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.Harness.MaxTurns = n
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
}

// setMaxTaskDeadline sets the install's cap on a profile's task deadline.
func (f *scheduleFixture) setMaxTaskDeadline(t *testing.T, seconds int) {
	t.Helper()
	var a agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
		t.Fatal(err)
	}
	if a.Spec.Harness == nil {
		a.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	}
	if a.Spec.Harness.Tuning == nil {
		a.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{}
	}
	a.Spec.Harness.Tuning.Profiles = &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(seconds)}
	if err := f.c.Update(context.Background(), &a); err != nil {
		t.Fatal(err)
	}
}

// A capped profile deadline is the one runs get, so Lost comes at the cap:
// profile 3600 capped at 1800, plus the queue, Job start and grace.
func TestAgentScheduleACappedProfileDeadlineIsLostAtTheCap(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setMaxTaskDeadline(t, 1800)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(6, 49))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside the capped deadline, plus queue, Job start and grace")
	}
	f.at(t, hourAt(6, 51))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the capped 30 minutes", s.Status)
	}
}

// A schedule's own deadline shorter than its profile's doesn't end the run
// (the dispatcher applies the profile's, #8276), so the run isn't recorded
// Lost while it can still be running: Forbid holds.
func TestAgentScheduleAShorterScheduleDeadlineDoesNotLoseARunTheProfileStillAllows(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = ptr.To[int64](600)
	})
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(8, 19))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside a profile that allows two hours, plus queue, Job start and grace")
	}
	f.at(t, hourAt(8, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the profile's deadline plus grace", s.Status)
	}
}

// A schedule's own deadline longer than its profile's doesn't keep the run
// alive: the run is recorded Lost past the profile's deadline, when the
// dispatcher has ended it.
func TestAgentScheduleALongerScheduleDeadlineIsLostAtTheProfiles(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = ptr.To[int64](7200)
	})
	f.setProfileDeadline(t, 1800)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(6, 49))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside the profile's deadline, plus queue, Job start and grace")
	}
	f.at(t, hourAt(6, 51))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the profile's 30 minutes plus grace", s.Status)
	}
}

// clearRecordedDeadline drops the run's recorded deadline from status, as a
// run accepted by an operator without the field has it, and as an older
// operator's full status write leaves it.
func (f *scheduleFixture) clearRecordedDeadline(t *testing.T) {
	t.Helper()
	s := f.get(t)
	s.Status.ActiveTaskDeadlineSeconds = nil
	if err := f.c.Status().Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
}

// A profile's deadline lowered while a run is in flight doesn't get the run
// recorded Lost: the dispatcher set the task's deadline at the offer, so the
// run still has two hours, and Forbid holds (#8284).
func TestAgentScheduleALoweredProfileDeadlineDoesNotLoseARunInFlight(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	if d := f.get(t).Status.ActiveTaskDeadlineSeconds; d == nil || *d != 600+300+7200 {
		t.Fatalf("recorded deadline = %v; want the queue, Job start and the profile's 7200", d)
	}
	f.at(t, hourAt(6, 20))
	f.setProfileDeadline(t, 900)
	for _, when := range []time.Time{hourAt(6, 21), hourAt(6, 40), hourAt(8, 19)} {
		f.at(t, when)
		if s := f.get(t); s.Status.ActiveTaskID == "" {
			t.Fatalf("at %s the run was Lost against the lowered profile; it was given two hours", when.Format("15:04"))
		}
	}
	f.at(t, hourAt(8, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost || s.Status.ActiveTaskDeadlineSeconds != nil {
		t.Fatalf("status = %+v; want Lost past the deadline it was given, and the deadline cleared", s.Status)
	}
}

// A profile's deadline raised while a run is in flight doesn't keep the run
// alive past the deadline it was given, when the dispatcher has ended it.
func TestAgentScheduleARaisedProfileDeadlineIsLostAtTheGivenDeadline(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setProfileDeadline(t, 1800)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.at(t, hourAt(6, 20))
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(6, 49))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside the deadline it was given, plus queue, Job start and grace")
	}
	f.at(t, hourAt(6, 51))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the 30 minutes it was given", s.Status)
	}
}

// A profile's deadline raised while the run may still be queued is taken up:
// the dispatcher's offer, which may come after the edit, gives the run the
// raised deadline, so the run isn't recorded Lost before it ends.
func TestAgentScheduleADeadlineRaisedWhileQueuedIsTakenUp(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setProfileDeadline(t, 1800)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(6, 5))
	if d := f.get(t).Status.ActiveTaskDeadlineSeconds; d == nil || *d != 600+300+7200 {
		t.Fatalf("recorded deadline = %v; want the raised profile's, taken up inside the queue and Job start", d)
	}
	f.at(t, hourAt(8, 19))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside the deadline the offer could have given it")
	}
	f.at(t, hourAt(8, 21))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the raised deadline plus grace", s.Status)
	}
}

// A profile's deadline lowered while the run may still be queued doesn't
// shorten the recorded one: the run is at worst recorded Lost late.
func TestAgentScheduleADeadlineLoweredWhileQueuedKeepsTheRecorded(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.setProfileDeadline(t, 900)
	f.at(t, hourAt(6, 5))
	if d := f.get(t).Status.ActiveTaskDeadlineSeconds; d == nil || *d != 600+300+7200 {
		t.Fatalf("recorded deadline = %v; want it kept", d)
	}
}

// A run with no recorded deadline, accepted by an operator that doesn't
// record one (an upgrade mid-run) or left without it by one (a rollback, whose
// status write drops the field), is judged as before: against the profile's
// current deadline.
func TestAgentScheduleARunWithNoRecordedDeadlineUsesTheProfiles(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "0 6 * * *"
		s.Spec.ActiveDeadlineSeconds = nil
	})
	f.setProfileDeadline(t, 7200)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(6, 0))
	f.clearRecordedDeadline(t)
	f.setProfileDeadline(t, 900)
	f.at(t, hourAt(6, 34))
	if s := f.get(t); s.Status.ActiveTaskID == "" {
		t.Fatal("the run was Lost inside the profile's current deadline, plus queue, Job start and grace")
	}
	f.at(t, hourAt(6, 36))
	if s := f.get(t); s.Status.LastOutcome != agentv1alpha1.AgentScheduleOutcomeLost {
		t.Fatalf("status = %+v; want Lost past the profile's current 15 minutes", s.Status)
	}
	// The next run records its deadline again.
	f.at(t, hourAt(6, 37))
	f.at(t, hourAt(6, 0).Add(24*time.Hour))
	if d := f.get(t).Status.ActiveTaskDeadlineSeconds; d == nil || *d != 600+300+900 {
		t.Fatalf("recorded deadline = %v; want the next run's own", d)
	}
}

// The Accepted condition says when a schedule's deadline or turn cap isn't
// what its runs get, and says nothing when it is.
func TestAgentScheduleTheConditionNotesRunLimitsThatAreNotApplied(t *testing.T) {
	cases := []struct {
		name     string
		deadline *int64
		turns    *int32
		maxTask  int
		budget   int32 // the profile's spec.harness.maxTurns; 0 leaves the fixture's
		noBudget bool  // the profile sets no spec.harness.maxTurns
		exact    string
		want     []string
		notWant  []string
	}{
		{name: "equal", deadline: ptr.To[int64](3600), notWant: []string{"not applied"}},
		{name: "unset", notWant: []string{"not applied"}},
		{name: "differs", deadline: ptr.To[int64](900), want: []string{"spec.activeDeadlineSeconds 900 is not applied", "profile's 3600"}},
		// A schedule's maxTurns is held below the profile's turn budget, or
		// the worker's default (20) on a profile that sets none (#8659).
		{name: "turns within the profile's budget", deadline: ptr.To[int64](3600), turns: ptr.To[int32](50), budget: 90, notWant: []string{"maxTurns", "not applied"}},
		{name: "turns equal to the profile's budget", deadline: ptr.To[int64](3600), turns: ptr.To[int32](90), budget: 90, notWant: []string{"maxTurns"}},
		{name: "turns above the profile's budget", deadline: ptr.To[int64](3600), turns: ptr.To[int32](250), budget: 120,
			want: []string{`spec.maxTurns 250 is above AgentProfile "fleet-audit"'s turn budget 120: each turn gets 120`}, notWant: []string{"activeDeadlineSeconds", "not applied"}},
		{name: "turns within the default budget", deadline: ptr.To[int64](3600), turns: ptr.To[int32](20), noBudget: true, notWant: []string{"maxTurns"}},
		{name: "turns above the default budget", deadline: ptr.To[int64](3600), turns: ptr.To[int32](50), noBudget: true,
			want: []string{`spec.maxTurns 50 is above AgentProfile "fleet-audit"'s turn budget 20: each turn gets 20`}},
		// The whole message, so the join and the notes' order are pinned too.
		{name: "both notes", deadline: ptr.To[int64](900), turns: ptr.To[int32](300), budget: 120,
			exact: `the schedule parses and its profile allows the unattended tier; spec.activeDeadlineSeconds 900 is not applied: runs have the profile's 3600; spec.maxTurns 300 is above AgentProfile "fleet-audit"'s turn budget 120: each turn gets 120`},
		// The install caps the profile's 3600 at 1800, so 1800 is what runs get.
		{name: "capped equal", deadline: ptr.To[int64](1800), maxTask: 1800, notWant: []string{"not applied"}},
		{name: "capped differs", deadline: ptr.To[int64](3600), maxTask: 1800, want: []string{"spec.activeDeadlineSeconds 3600 is not applied", "profile's 1800"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				s.Spec.ActiveDeadlineSeconds = tc.deadline
				s.Spec.MaxTurns = tc.turns
			})
			if tc.maxTask > 0 {
				f.setMaxTaskDeadline(t, tc.maxTask)
			}
			switch {
			case tc.noBudget:
				f.setProfileTurnBudget(t, 0)
			case tc.budget > 0:
				f.setProfileTurnBudget(t, tc.budget)
			}
			f.at(t, hourAt(0, 45))
			cond := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
			if cond == nil || cond.Status != metav1.ConditionTrue {
				t.Fatalf("Accepted = %+v; want True (a note, not a refusal)", cond)
			}
			if tc.exact != "" && cond.Message != tc.exact {
				t.Errorf("message %q, want exactly %q", cond.Message, tc.exact)
			}
			for _, w := range tc.want {
				if !strings.Contains(cond.Message, w) {
					t.Errorf("message %q lacks %q", cond.Message, w)
				}
			}
			for _, w := range tc.notWant {
				if strings.Contains(cond.Message, w) {
					t.Errorf("message %q has %q", cond.Message, w)
				}
			}
		})
	}
}

// The recent-runs ring keeps the newest ten.
func TestAgentScheduleTheRecentRunsRingKeepsTen(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "*/5 * * * *" })
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded}
	f.at(t, hourAt(0, 31))
	for m := 35; m <= 59+60; m += 5 {
		f.at(t, hourAt(0, 0).Add(time.Duration(m)*time.Minute))
		f.at(t, hourAt(0, 0).Add(time.Duration(m)*time.Minute+time.Minute))
	}
	s := f.get(t)
	if len(s.Status.RecentRuns) != agentScheduleRecentRuns || s.Status.RecentRuns[0].TaskID != s.Status.LastTaskID {
		t.Fatalf("ring = %d runs, newest %q, last task %q", len(s.Status.RecentRuns), s.Status.RecentRuns[0].TaskID, s.Status.LastTaskID)
	}
}

// The CRD's schema against a real API server: defaults land, and the CEL
// rule and enums refuse what the reconciler would otherwise have to.
func TestAgentScheduleSchemaEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()
	ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-system"}}
	if err := cl.Create(ctx, ns); err != nil {
		t.Fatal(err)
	}
	mk := func(name string, mutate func(*agentv1alpha1.AgentSchedule)) *agentv1alpha1.AgentSchedule {
		s := &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "kubeagents-system"},
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule:   "20 6 * * *",
				ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"},
				Prompt:     "Run the compliance audit.",
			},
		}
		if mutate != nil {
			mutate(s)
		}
		return s
	}
	ok := mk("valid", nil)
	if err := cl.Create(ctx, ok); err != nil {
		t.Fatalf("a valid schedule was refused: %v", err)
	}
	if ok.Spec.ConcurrencyPolicy != agentv1alpha1.AgentScheduleConcurrencyForbid || ok.Spec.StartingDeadlineSeconds == nil ||
		*ok.Spec.StartingDeadlineSeconds != 900 || ok.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryChat ||
		ok.Spec.ActiveDeadlineSeconds != nil {
		t.Fatalf("defaults = %+v; want Forbid, 900, chat, and no active deadline (the profile's applies)", ok.Spec)
	}
	// A manifest that omits delivery, as kubectl sends it (the Go client
	// always sends delivery: {}), still defaults to the home channel.
	raw := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": agentv1alpha1.GroupVersion.String(), "kind": "AgentSchedule",
		"metadata": map[string]any{"name": "no-delivery", "namespace": "kubeagents-system"},
		"spec":     map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "fleet-audit"}, "prompt": "no-op"},
	}}
	if err := cl.Create(ctx, raw); err != nil {
		t.Fatalf("a schedule without delivery was refused: %v", err)
	}
	var noDelivery agentv1alpha1.AgentSchedule
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "kubeagents-system", Name: "no-delivery"}, &noDelivery); err != nil {
		t.Fatal(err)
	}
	if noDelivery.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryChat {
		t.Errorf("delivery.mode with delivery omitted = %q, want chat", noDelivery.Spec.Delivery.Mode)
	}
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
	}{
		{"four-fields", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 * * *" }},
		{"time-zone", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "CRON_TZ=UTC 0 * * * *" }},
		{"seconds", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 0 * * * *" }},
		{"allow", func(s *agentv1alpha1.AgentSchedule) { s.Spec.ConcurrencyPolicy = "Allow" }},
		{"delivery", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Delivery.Mode = "slack" }},
		{"no-prompt", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "" }},
		{"short-deadline", func(s *agentv1alpha1.AgentSchedule) { s.Spec.StartingDeadlineSeconds = ptr.To[int64](5) }},
	} {
		if err := cl.Create(ctx, mk(tc.name, tc.mutate)); err == nil || !apierrors.IsInvalid(err) {
			t.Errorf("%s: create = %v, want refused as invalid", tc.name, err)
		}
	}
}

// A schedule edited while not accepted takes its new cadence once accepted;
// an edit to anything but the schedule keeps a due slot.
func TestAgentScheduleTheResetFollowsTheExpressionNotTheGeneration(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 0 1 1 *" })
	f.at(t, hourAt(0, 45))
	var p agentv1alpha1.AgentProfile
	key := types.NamespacedName{Namespace: "kubeagents-system", Name: "fleet-audit"}
	if err := f.c.Get(context.Background(), key, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
	s := f.get(t)
	s.Spec.Schedule, s.Generation = "*/5 * * * *", 2
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 46)) // not accepted: the profile disallows unattended
	if err := f.c.Get(context.Background(), key, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 47))
	if got := f.get(t).Status.NextScheduleTime.UTC(); !got.Equal(hourAt(0, 50)) {
		t.Fatalf("next after an edit made while not accepted = %s, want 00:50", got)
	}

	g := newScheduleFixture(t, nil)
	g.at(t, hourAt(0, 45))
	gs := g.get(t)
	gs.Spec.Prompt, gs.Generation = "A different prompt.", 2
	if err := g.c.Update(context.Background(), gs); err != nil {
		t.Fatal(err)
	}
	g.at(t, hourAt(1, 5))
	if st := g.get(t).Status; len(g.gw.sends) != 1 || !st.LastScheduleTime.UTC().Equal(hourAt(1, 0)) {
		t.Fatalf("a prompt edit dropped the due 01:00 slot: sends = %v, status = %+v", g.gw.sends, st)
	}
}

// A pass that changes nothing writes nothing.
func TestAgentScheduleAnUnchangedPassWritesNoStatus(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	before := f.get(t).ResourceVersion
	f.at(t, hourAt(0, 46))
	if after := f.get(t).ResourceVersion; after != before {
		t.Fatalf("an idle pass wrote status: resourceVersion %s -> %s", before, after)
	}
}

// How a run's report was delivered (Track 3): a final value on the terminal
// is recorded at once; posting is asked after on later passes, inside the
// window, without holding the next slot; post_failed is counted once; an
// unknown spelling and anything past the window leave the run as it was.
func TestAgentScheduleRecordsHowARunsReportWasDelivered(t *testing.T) {
	ended := func(delivery string) ScheduleTaskState {
		return ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 20), Delivery: delivery}
	}
	t.Run("final on the terminal", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPosted)
		f.at(t, hourAt(1, 21))
		if s := f.get(t); s.Status.RecentRuns[0].Delivery != agentv1alpha1.AgentScheduleReportPosted || s.Status.PostFailed != 0 {
			t.Fatalf("status = %+v", s.Status)
		}
	})
	t.Run("posting, then post_failed", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPosting)
		res := f.at(t, hourAt(1, 21))
		s := f.get(t)
		if s.Status.ActiveTaskID != "" || s.Status.RecentRuns[0].Delivery != "" {
			t.Fatalf("posting: the run is settled with no delivery yet; status = %+v", s.Status)
		}
		if res.RequeueAfter > agentScheduleActivePoll {
			t.Errorf("requeue %v while a delivery is awaited, want at most %v", res.RequeueAfter, agentScheduleActivePoll)
		}
		f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPostFailed)
		f.at(t, hourAt(1, 23))
		f.at(t, hourAt(1, 24))
		if s := f.get(t); s.Status.RecentRuns[0].Delivery != agentv1alpha1.AgentScheduleReportPostFailed || s.Status.PostFailed != 1 {
			t.Fatalf("post_failed: want it recorded and counted once; status = %+v", s.Status)
		}
	})
	t.Run("post_unknown counts apart", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPostUnknown)
		f.at(t, hourAt(1, 21))
		f.at(t, hourAt(1, 22))
		if s := f.get(t); s.Status.RecentRuns[0].Delivery != agentv1alpha1.AgentScheduleReportPostUnknown || s.Status.PostUnknown != 1 || s.Status.PostFailed != 0 {
			t.Fatalf("status = %+v", s.Status)
		}
	})
	t.Run("unknown, then past the window", func(t *testing.T) {
		f := newScheduleFixture(t, nil)
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		f.tracker.state = ended("bounced")
		f.at(t, hourAt(1, 21))
		if s := f.get(t); s.Status.RecentRuns[0].Delivery != "" {
			t.Fatalf("an unknown spelling was recorded: %+v", s.Status.RecentRuns[0])
		}
		f.tracker.state = ended(agentv1alpha1.AgentScheduleReportPosted)
		f.at(t, hourAt(1, 20).Add(agentScheduleDeliveryWindow+time.Minute))
		if s := f.get(t); s.Status.RecentRuns[0].Delivery != "" {
			t.Fatalf("a delivery was asked after past the window: %+v", s.Status.RecentRuns[0])
		}
	})
}

// A stop whose answer never made it into status (the stop failed and the
// pass's last status write failed too, or the operator died meanwhile) is
// sent again on the next pass: the token is recorded only once the gateway
// has answered, never before.
func TestAgentScheduleAStopLostBeforeItsAnswerIsSentAgain(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	inner := f.r.Client
	writes := 0
	f.r.Client = interceptor.NewClient(f.c.(client.WithWatch), interceptor.Funcs{
		SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			writes++
			if writes > 1 {
				return errors.New("the API server is unavailable")
			}
			return c.SubResource(sub).Update(ctx, obj, opts...)
		},
	})
	f.stopper.err = fmt.Errorf("no answer: %w", ErrScheduleGatewayUnavailable)
	f.annotateStop(t, "s1")
	f.clock = hourAt(1, 1)
	_, _ = f.r.Reconcile(context.Background(), ctrl.Request{NamespacedName: f.key})
	if s := f.get(t); s.Status.LastHandledStop == "s1" {
		t.Fatal("the token was persisted as handled before the gateway answered")
	}
	f.r.Client = inner
	f.stopper.err = nil
	f.at(t, hourAt(1, 2))
	if s := f.get(t); s.Status.LastHandledStop != "s1" || len(f.stopper.stops) != 2 {
		t.Fatalf("the lost stop: lastHandledStop = %q, stops = %v", s.Status.LastHandledStop, f.stopper.stops)
	}
}

// While a stop is retried after a transient failure, the run being stopped
// stays recorded (as a claimed slot does): a run-now set meanwhile isn't an
// adoption of it and starts a new run once it has ended, and a retry pass that
// changes nothing writes nothing.
func TestAgentScheduleARetriedStopKeepsTheRunItStops(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	active := f.get(t).Status.ActiveTaskID
	f.stopper.err = fmt.Errorf("no answer: %w", ErrScheduleGatewayUnavailable)
	s := f.get(t)
	s.Annotations = map[string]string{
		agentv1alpha1.AgentScheduleStopAnnotation:   "s1",
		agentv1alpha1.AgentScheduleRunNowAnnotation: "r1",
	}
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(1, 1))
	s = f.get(t)
	if s.Status.StoppedTaskID != active || s.Status.LastHandledRunNow != "" || s.Status.LastHandledStop != "" {
		t.Fatalf("after a failed stop: stoppedTaskID = %q, lastHandledRunNow = %q, lastHandledStop = %q",
			s.Status.StoppedTaskID, s.Status.LastHandledRunNow, s.Status.LastHandledStop)
	}
	inner := f.r.Client
	writes := 0
	f.r.Client = interceptor.NewClient(f.c.(client.WithWatch), interceptor.Funcs{
		SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			writes++
			return c.SubResource(sub).Update(ctx, obj, opts...)
		},
	})
	f.at(t, hourAt(1, 2))
	if writes != 0 {
		t.Fatalf("a retry pass that changed nothing wrote status %d times", writes)
	}
	f.r.Client = inner
	f.stopper.err = nil
	f.at(t, hourAt(1, 3))
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: scheduleOutcomeFor(a2aStateCanceled), CompletedAt: hourAt(1, 4)}
	f.at(t, hourAt(1, 5))
	s = f.get(t)
	if s.Status.LastHandledStop != "s1" || s.Status.LastHandledRunNow != "r1" || s.Status.ActiveTaskID == active || len(f.gw.sends) != 2 {
		t.Fatalf("after the stop and the run's end: status = %+v, sends = %v", s.Status, f.gw.sends)
	}
}

// A stop the gateway refuses for good clears the run being stopped, so a
// run-now afterwards adopts the run still going, as it would with no stop.
func TestAgentScheduleARefusedStopClearsTheRunItStops(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	f.stopper.err = fmt.Errorf("%w (invalid): the run predates the record of its trigger", errTriggerStopRefused)
	f.annotateStop(t, "s1")
	f.at(t, hourAt(1, 1))
	if s := f.get(t); s.Status.StoppedTaskID != "" || s.Status.LastHandledStop != "s1" {
		t.Fatalf("after a refused stop: stoppedTaskID = %q, lastHandledStop = %q", s.Status.StoppedTaskID, s.Status.LastHandledStop)
	}
}

// A controller reference of another kind that carries the PlatformAgent's uid
// doesn't make a schedule built-in: metav1.IsControlledBy matches uids alone,
// so the reconciler checks the kind too.
func TestAgentScheduleAControllerOfAnotherKindIsNotThePlatformAgent(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.OwnerReferences = []metav1.OwnerReference{{
			APIVersion: "v1", Kind: "ConfigMap", Name: "not-an-agent", UID: "agent-uid", Controller: ptr.To(true),
		}}
	})
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	cond := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if len(f.gw.sends) != 0 || cond == nil || cond.Reason != agentScheduleReasonBuiltinNotFromOperator {
		t.Fatalf("sends = %v, Accepted = %+v", f.gw.sends, cond)
	}
}

// TestRunReasonShapeIsTheCRDsPattern: the reconciler drops what the CRD would
// refuse, so its shape and the generated CRD's pattern for both reason
// fields are the same expression.
func TestRunReasonShapeIsTheCRDsPattern(t *testing.T) {
	crd, err := os.ReadFile(filepath.Join("..", "..", "config", "crd", "bases", "kubeagents.x-k8s.io_agentschedules.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	want := "pattern: " + runReasonShape.String()
	if n := strings.Count(string(crd), want); n < 2 {
		t.Fatalf("the CRD has %d %q lines, want one each for reason and lastReason", n, want)
	}
}

// run-now runs a suspended schedule. A run-now-only built-in (the onboarding
// row, builtinSchedule.RunNowOnly) renders suspended on a nominal schedule
// and relies on this: the reconciler handles a run-now token before it skips
// a suspended slot. Reordering those two turns onboarding off with nothing to
// show for it, so this pins the order.
func TestARunNowRunsASuspendedSchedule(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true })
	f.at(t, hourAt(0, 45))
	s := f.get(t)
	s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: "once"}
	if err := f.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 50))
	if s = f.get(t); len(f.gw.sends) != 1 || s.Status.LastHandledRunNow != "once" {
		t.Fatalf("a run-now on a suspended schedule ran nothing: sends = %v, status = %+v", f.gw.sends, s.Status)
	}
	// Its slots stay skipped.
	f.at(t, hourAt(2, 0))
	if s = f.get(t); s.Status.SkipCounts.Suspended == 0 {
		t.Fatalf("a suspended schedule's slot wasn't skipped: %+v", s.Status)
	}
}

// testCreatorSubject is a creator subject in the gateway's pseudonym form.
const testCreatorSubject = "hmac:0123456789abcdef0123456789abcdef"

// userScheduleMut turns the fixture's schedule into a user one: labelled user,
// controlled by nothing, stamped with a creator unless stamped is false.
func userScheduleMut(stamped bool) func(*agentv1alpha1.AgentSchedule) {
	return func(s *agentv1alpha1.AgentSchedule) {
		s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginUser
		s.OwnerReferences = nil
		if stamped {
			s.Annotations = map[string]string{
				agentv1alpha1.AgentScheduleCreatedByBackendAnnotation:   "slack",
				agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation:   testCreatorSubject,
				agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation: testPolicyUID,
			}
		}
	}
}

func acceptedOf(t *testing.T, f *scheduleFixture) *metav1.Condition {
	t.Helper()
	return meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
}

// creator is creator annotations with backend and subject, each left off when
// empty.
func creator(backend, subject string) map[string]string {
	ann := map[string]string{}
	if backend != "" {
		ann[agentv1alpha1.AgentScheduleCreatedByBackendAnnotation] = backend
	}
	if subject != "" {
		ann[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = subject
	}
	return ann
}

// A user schedule with no creator stamped on it (a migrated job, or one
// written around the broker), or one the gateway couldn't resolve a tier for
// (not a backend and its pseudonym), has no one whose tier it could run at:
// it reads NeedsAdoption and fires nothing.
func TestAUserScheduleWithNoCreatorNeedsAdoption(t *testing.T) {
	for _, tc := range []struct {
		name string
		ann  map[string]string
	}{
		{"neither", nil},
		{"backend only", creator("slack", "")},
		{"subject only", creator("", testCreatorSubject)},
		{"blank backend", creator(" ", testCreatorSubject)},
		{"padded backend", creator(" slack", testCreatorSubject)},
		{"backend with a dot", creator("slack.x", testCreatorSubject)},
		{"upper-case backend", creator("Slack", testCreatorSubject)},
		{"subject not a pseudonym", creator("slack", "U0123ABCD")},
		{"subject another prefix", creator("slack", "sha1:0123456789abcdef0123456789abcdef")},
		{"subject short", creator("slack", "hmac:0123456789abcdef0123456789abcde")},
		{"subject long", creator("slack", testCreatorSubject+"0")},
		{"subject upper-case hex", creator("slack", "hmac:0123456789ABCDEF0123456789abcdef")},
		{"subject not hex", creator("slack", "hmac:0123456789abcdef0123456789abcdeg")},
		{"subject padded", creator("slack", testCreatorSubject+" ")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				userScheduleMut(false)(s)
				s.Annotations = tc.ann
			})
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonNeedsAdoption {
				t.Fatalf("Accepted = %+v, want False/%s", cond, agentScheduleReasonNeedsAdoption)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("sends = %v, want none", f.gw.sends)
			}
		})
	}
}

// A stamped user schedule within the limits whose profile exists is admitted,
// whatever tiers the profile allows (the run's tier is its creator's, which
// only the gateway can resolve). It still fires nothing until the gateway
// takes user submissions: it reads UserSchedulesDeferred, saying it was
// admitted.
func TestAnAdmittedUserScheduleIsNotTierCheckedAndStillFiresNothing(t *testing.T) {
	f := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	cond := acceptedOf(t, f)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonUserDeferred || !strings.Contains(cond.Message, "admitted") {
		t.Fatalf("Accepted = %+v, want False/%s saying it was admitted", cond, agentScheduleReasonUserDeferred)
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends = %v, want none", f.gw.sends)
	}
}

// An admitted user schedule whose maxTurns is above its profile's turn
// budget says so beside its admission, as a built-in's Accepted note does:
// a built-in carries no maxTurns of its own (its row sets none, and the
// operator puts its spec back), so a user schedule is where the note is
// read (#8659). One within the budget says nothing of it.
func TestAnAdmittedUserScheduleAboveItsProfilesTurnBudgetSaysSo(t *testing.T) {
	for _, c := range []struct {
		name  string
		turns int32
		want  bool
	}{{"above", 80, true}, {"within", 50, false}} {
		t.Run(c.name, func(t *testing.T) {
			mut := userScheduleMut(true)
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				mut(s)
				s.Spec.MaxTurns = ptr.To(c.turns)
			}, agentv1alpha1.AgentProfileTierRead)
			f.at(t, hourAt(0, 45))
			cond := acceptedOf(t, f)
			if cond == nil || cond.Reason != agentScheduleReasonUserDeferred || !strings.HasPrefix(cond.Message, "admitted") {
				t.Fatalf("Accepted = %+v, want %s, admitted", cond, agentScheduleReasonUserDeferred)
			}
			// The admission's own wording is the code's; what's pinned is the
			// note after it and the join.
			want := userScheduleAdmittedMessage
			if c.want {
				want += `; spec.maxTurns 80 is above AgentProfile "fleet-audit"'s turn budget 50: each turn gets 50`
			}
			if cond.Message != want {
				t.Errorf("message %q, want exactly %q", cond.Message, want)
			}
		})
	}
}

// A prompt schedule on a scriptsOnly profile can't run (the gateway refuses
// every prompt run there), so its condition says that and carries no
// maxTurns note: the note is about how a run is capped, and there is no run
// (#8719).
func TestAPromptScheduleOnAScriptsOnlyProfileCarriesNoTurnsNote(t *testing.T) {
	for _, user := range []bool{false, true} {
		t.Run(map[bool]string{false: "built-in path", true: "user schedule"}[user], func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				if user {
					userScheduleMut(true)(s)
				}
				s.Spec.MaxTurns = ptr.To[int32](300)
			})
			f.setScriptsOnly(t, true)
			f.at(t, hourAt(0, 45))
			cond := acceptedOf(t, f)
			if cond == nil || cond.Reason != agentScheduleReasonProfileScriptsOnly {
				t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonProfileScriptsOnly)
			}
			if strings.Contains(cond.Message, "maxTurns") {
				t.Errorf("message %q carries a maxTurns note on a schedule that can't run", cond.Message)
			}
		})
	}
}

// A run-now on a user schedule that isn't admitted (here deferred) doesn't
// run: the token is marked handled, so it can't fire later once the schedule
// is admitted, and a Warning names why. A built-in schedule that isn't
// accepted keeps its token for when it is.
func TestAUserSchedulesRunNowIsIgnoredWithAWarningWhileNotAdmitted(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
	}, agentv1alpha1.AgentProfileTierRead)
	rec := record.NewFakeRecorder(8)
	f.r.Recorder = rec
	f.at(t, hourAt(0, 45))
	s := f.get(t)
	if s.Status.LastHandledRunNow != "tok-1" || s.Status.PendingSlot != nil || len(f.gw.sends) != 0 {
		t.Fatalf("status = %+v, sends = %v; want the token handled and nothing sent", s.Status, f.gw.sends)
	}
	select {
	case e := <-rec.Events:
		if !strings.Contains(e, "Warning") || !strings.Contains(e, agentScheduleEventRunNowIgnored) ||
			!strings.Contains(e, "tok-1") || !strings.Contains(e, agentScheduleReasonUserDeferred) {
			t.Fatalf("event = %q, want a RunNowIgnored Warning naming the token and why", e)
		}
	default:
		t.Fatal("no Warning for the ignored run-now")
	}
	// Once handled it isn't warned about again.
	f.at(t, hourAt(0, 50))
	select {
	case e := <-rec.Events:
		t.Fatalf("a second Warning for a handled token: %q", e)
	default:
	}
}

// A user schedule accept() stops on before it reads the origin (here a bad
// cron) consumes its run-now too: the token can't wait out the fault and fire
// at its creator's tier once the cron is fixed.
func TestAUserScheduleStoppedEarlyStillConsumesItsRunNow(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Spec.Schedule = "not a cron"
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
	}, agentv1alpha1.AgentProfileTierRead)
	rec := record.NewFakeRecorder(8)
	f.r.Recorder = rec
	f.at(t, hourAt(0, 45))
	if s := f.get(t); s.Status.LastHandledRunNow != "tok-1" || len(f.gw.sends) != 0 {
		t.Fatalf("status = %+v, sends = %v; want the token handled and nothing sent", s.Status, f.gw.sends)
	}
	if len(rec.Events) != 1 {
		t.Fatalf("events = %d, want the RunNowIgnored Warning", len(rec.Events))
	}
}

func TestANotAcceptedBuiltInSchedulesRunNowIsLeftForLater(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Schedule = "not a cron"
		s.Annotations = map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: "tok-1"}
	})
	rec := record.NewFakeRecorder(8)
	f.r.Recorder = rec
	f.at(t, hourAt(0, 45))
	if s := f.get(t); s.Status.LastHandledRunNow != "" {
		t.Fatalf("a not-accepted built-in schedule's token was handled: %+v", s.Status)
	}
	if len(rec.Events) != 0 {
		t.Fatalf("events = %d, want none", len(rec.Events))
	}
}

// A stamped user schedule whose profile doesn't exist reads ProfileNotFound.
func TestAUserScheduleNamingNoProfileIsNotAdmitted(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Spec.ProfileRef.Name = "missing"
	})
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonProfileNotFound {
		t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonProfileNotFound)
	}
}

// A user schedule may fire at most every 5 minutes (design §6): one that
// fires more often reads UserLimitExceeded, measured from its fire times, so
// an uneven expression is caught by its shortest gap.
func TestAUserScheduleFiringMoreOftenThanEveryFiveMinutesIsOverTheLimit(t *testing.T) {
	for _, tc := range []struct {
		expr string
		over bool
	}{
		{"*/5 * * * *", false},
		{"0 * * * *", false},
		{"*/4 * * * *", true},
		{"* * * * *", true},
		{"0,3 * * * *", true},
		{"0,55 * * * *", false},
		{"0 9 * * 1-5", false},
	} {
		t.Run(tc.expr, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				userScheduleMut(true)(s)
				s.Spec.Schedule = tc.expr
			})
			f.at(t, hourAt(0, 45))
			cond := acceptedOf(t, f)
			if tc.over {
				if cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded || !strings.Contains(cond.Message, "5 minutes") {
					t.Fatalf("Accepted = %+v, want %s naming the floor", cond, agentScheduleReasonUserLimitExceeded)
				}
				return
			}
			if cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
				t.Fatalf("Accepted = %+v, want admitted (%s)", cond, agentScheduleReasonUserDeferred)
			}
		})
	}
}

// An install admits its 32 oldest user schedules (design §6): the 33rd by
// creation time reads UserLimitExceeded. Only otherwise-admissible ones
// count, so a migrated job nobody adopted doesn't take a place.
func TestTheThirtyThirdUserScheduleIsOverTheLimit(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Name = "z-newest"
		s.CreationTimestamp = metav1.NewTime(scheduleCreated.Add(time.Hour))
	})
	f.key.Name = "z-newest"
	mk := func(name string, at time.Time, stamped bool) {
		s := &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "kubeagents-system", Labels: map[string]string{}, CreationTimestamp: metav1.NewTime(at)},
			Spec:       agentv1alpha1.AgentScheduleSpec{Schedule: "0 * * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Prompt: "p"},
		}
		userScheduleMut(stamped)(s)
		if err := f.c.Create(context.Background(), s); err != nil {
			t.Fatal(err)
		}
	}
	// An older, unadopted one takes no place.
	mk("unadopted", scheduleCreated.Add(-time.Hour), false)
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), scheduleCreated.Add(time.Duration(i)*time.Minute), true)
	}
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("the 32nd: Accepted = %+v, want admitted", cond)
	}
	mk("u31", scheduleCreated.Add(31*time.Minute), true)
	f.at(t, hourAt(1, 50))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded || !strings.Contains(cond.Message, "32") {
		t.Fatalf("the 33rd: Accepted = %+v, want %s naming the cap", cond, agentScheduleReasonUserLimitExceeded)
	}
}

// capFixture is a stamped user schedule "z-newest" created an hour after the
// fixture's, plus mk to add others beside it.
func capFixture(t *testing.T) (*scheduleFixture, func(name, ns string, at time.Time, mutate func(*agentv1alpha1.AgentSchedule))) {
	t.Helper()
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Name = "z-newest"
		s.CreationTimestamp = metav1.NewTime(scheduleCreated.Add(time.Hour))
	})
	f.key.Name = "z-newest"
	mk := func(name, ns string, at time.Time, mutate func(*agentv1alpha1.AgentSchedule)) {
		t.Helper()
		s := &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns, Labels: map[string]string{}, CreationTimestamp: metav1.NewTime(at)},
			Spec:       agentv1alpha1.AgentScheduleSpec{Schedule: "0 * * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Prompt: "p"},
		}
		userScheduleMut(true)(s)
		if mutate != nil {
			mutate(s)
		}
		if err := f.c.Create(context.Background(), s); err != nil {
			t.Fatal(err)
		}
	}
	return f, mk
}

// Only a schedule that would itself be admitted takes a place under the cap:
// none of these does, so with 31 admissible ones ahead, the newest is still
// admitted. Any one of them counted would push it over.
func TestTheCapCountsOnlyUserSchedulesThatWouldRun(t *testing.T) {
	older := scheduleCreated.Add(-time.Hour)
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
	}{
		{"unadopted", func(s *agentv1alpha1.AgentSchedule) { s.Annotations = nil }},
		{"blank subject", func(s *agentv1alpha1.AgentSchedule) {
			s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "  "
		}},
		{"a creator not written under the live policy", func(s *agentv1alpha1.AgentSchedule) {
			s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "a-reinstalled-policy-uid"
		}},
		{"subject not a pseudonym", func(s *agentv1alpha1.AgentSchedule) {
			s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "U0123ABCD"
		}},
		{"over the floor", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "*/2 * * * *" }},
		{"names a script", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt, s.Spec.Script = "", "stall-watch" }},
		{"never matches a date", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "0 0 30 2 *" }},
		{"no profile", func(s *agentv1alpha1.AgentSchedule) { s.Spec.ProfileRef.Name = "missing" }},
		{"labelled builtin", func(s *agentv1alpha1.AgentSchedule) {
			s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginBuiltin
		}},
		{"a name the trigger can't carry", func(s *agentv1alpha1.AgentSchedule) { s.Name = "u.junk" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f, mk := capFixture(t)
			for i := range 31 {
				mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
			}
			mk("junk", "kubeagents-system", older, tc.mutate)
			f.at(t, hourAt(1, 45))
			if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
				t.Fatalf("Accepted = %+v, want admitted: the %s schedule took a place", cond, tc.name)
			}
		})
	}
}

// A schedule being deleted takes no place either.
func TestTheCapDoesNotCountAScheduleBeingDeleted(t *testing.T) {
	f, mk := capFixture(t)
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	mk("going", "kubeagents-system", scheduleCreated.Add(-time.Hour), func(s *agentv1alpha1.AgentSchedule) { s.Finalizers = []string{"test/hold"} })
	going := &agentv1alpha1.AgentSchedule{}
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: "kubeagents-system", Name: "going"}, going); err != nil {
		t.Fatal(err)
	}
	if err := f.c.Delete(context.Background(), going); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want admitted beside a schedule being deleted", cond)
	}
}

// The cap is the install's: user schedules in another namespace take no place.
func TestTheCapCountsOnlyThisNamespace(t *testing.T) {
	f, mk := capFixture(t)
	for i := range 40 {
		mk(fmt.Sprintf("o%02d", i), "elsewhere", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want admitted: another namespace's schedules took places", cond)
	}
}

// Schedules created at the same moment are ordered by name: with 31 older
// ones, of two created together the earlier name is the 32nd and admitted,
// and the later one is over the cap.
func TestTheCapBreaksATieByName(t *testing.T) {
	f, mk := capFixture(t)
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	mk("a-first", "kubeagents-system", scheduleCreated.Add(time.Hour), nil)
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded {
		t.Fatalf("z-newest: Accepted = %+v, want %s: a-first, created with it, sorts first", cond, agentScheduleReasonUserLimitExceeded)
	}
}

// The floor is the shortest gap between fire times, found wherever it falls:
// a gap that appears only at a month end late in the walk, or only on 29
// February, still counts, and the answer doesn't depend on when it's asked.
func TestTheFloorFindsAShortGapWhereverItFalls(t *testing.T) {
	for _, tc := range []struct {
		name, expr string
		want       time.Duration
	}{
		// 23:56 on 31 March to 00:00 on 1 April: past the 4600th fire.
		{"a late month end", "0,5,10,15,20,25,30,35,40,45,50,56 0,2,4,6,8,10,12,14,16,18,20,23 1,3,5,7,9,11,13,15,17,19,21,23,25,27,29,31 1,3,4 *", 4 * time.Minute},
		// 23:58 on 29 February to 00:00 on 1 March, in a leap year only.
		{"29 February", "0,58 0,23 1,3,5,7,9,11,13,15,17,19,21,23,25,27,29 1,2,3,4,5,6,7,8,9,10,11,12 *", 2 * time.Minute},
		// 23:58 on 28 February to 00:00 on 1 March, in a common year only
		// (reported in review): a leap year puts 29 February between them.
		{"28 February in a common year", "0,58 0,23 1,28 * *", 2 * time.Minute},
		// 23:58 on 31 December to 00:00 on 1 January: only at the year end.
		{"the year end", "0,58 0,23 1,31 1,12 *", 2 * time.Minute},
		{"every five minutes", "*/5 * * * *", 5 * time.Minute},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cs, err := parseAgentSchedule(tc.expr)
			if err != nil {
				t.Fatal(err)
			}
			if got := shortestFireInterval(tc.expr, cs); got > tc.want {
				t.Fatalf("shortest gap = %s, want at most %s", got, tc.want)
			}
		})
	}
}

// A schedule's neighbours are re-queued when it changes, since each one's
// place under the cap depends on the others: the user schedules beside it,
// not itself, and not a built-in.
func TestAChangedScheduleRequeuesTheUserSchedulesBesideIt(t *testing.T) {
	f, mk := capFixture(t)
	mk("u00", "kubeagents-system", scheduleCreated, nil)
	mk("u01", "kubeagents-system", scheduleCreated, nil)
	mk("o00", "elsewhere", scheduleCreated, nil)
	mk("b00", "kubeagents-system", scheduleCreated, func(s *agentv1alpha1.AgentSchedule) {
		s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginBuiltin
		s.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: "platform-agent", UID: "agent-uid", Controller: ptr.To(true)}}
	})
	changed := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: "u00", Namespace: "kubeagents-system"}}
	reqs := f.r.userSchedulesInNamespace(context.Background(), changed)
	var got []string
	for _, r := range reqs {
		got = append(got, r.Name)
	}
	slices.Sort(got)
	if want := []string{"u01", "z-newest"}; !slices.Equal(got, want) {
		t.Fatalf("re-queued %v, want %v (not itself, not the built-in b00, not another namespace)", got, want)
	}
}

// Creating or deleting a profile can move a user schedule on another profile
// across the cap, since only a schedule whose profile exists takes a place: a
// profile event re-queues every user schedule beside it, as well as any
// schedule naming it, but not a built-in on another profile or a schedule in
// another namespace.
func TestAProfileChangeRequeuesTheUserSchedulesBesideIt(t *testing.T) {
	f, mk := capFixture(t)
	mk("u-other", "kubeagents-system", scheduleCreated, func(s *agentv1alpha1.AgentSchedule) { s.Spec.ProfileRef.Name = "another" })
	mk("o00", "elsewhere", scheduleCreated, nil)
	mk("b-other", "kubeagents-system", scheduleCreated, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.ProfileRef.Name = "another"
		s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginBuiltin
		s.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: "platform-agent", UID: "agent-uid", Controller: ptr.To(true)}}
	})
	mk("b-named", "kubeagents-system", scheduleCreated, func(s *agentv1alpha1.AgentSchedule) {
		s.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginBuiltin
		s.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: "platform-agent", UID: "agent-uid", Controller: ptr.To(true)}}
	})
	changed := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit", Namespace: "kubeagents-system"}}
	reqs := f.r.schedulesForProfile(context.Background(), changed)
	var got []string
	for _, r := range reqs {
		got = append(got, r.Name)
	}
	slices.Sort(got)
	if want := []string{"b-named", "u-other", "z-newest"}; !slices.Equal(got, want) {
		t.Fatalf("re-queued %v, want %v (every user schedule and any schedule naming the profile; not b-other, not another namespace)", got, want)
	}
}

// setScriptsOnly sets fleet-audit's spec.scriptsOnly.
func (f *scheduleFixture) setScriptsOnly(t *testing.T, on bool) {
	t.Helper()
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: f.key.Namespace, Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.ScriptsOnly = on
	if err := f.c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
}

// A prompt schedule on a scriptsOnly profile (#5622) reads Accepted=False,
// ProfileScriptsOnly, and nothing is submitted: the gateway would refuse
// every run. A built-in script schedule on the same profile still runs.
func TestAgentSchedulePromptRunsOnAScriptsOnlyProfileAreNotAccepted(t *testing.T) {
	f := newScheduleFixture(t, nil)
	f.setScriptsOnly(t, true)
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if len(f.gw.sends) != 0 {
		t.Fatalf("a prompt schedule on a scriptsOnly profile submitted %v", f.gw.sends)
	}
	c := acceptedOf(t, f)
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonProfileScriptsOnly || !strings.Contains(c.Message, `"fleet-audit"`) {
		t.Fatalf("Accepted = %+v, want False/%s naming the profile", c, agentScheduleReasonProfileScriptsOnly)
	}

	script := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt, s.Spec.Script, s.Spec.Skills, s.Spec.MaxTurns = "", "stall-watch", nil, nil
	})
	script.listScripts(t, "stall-watch")
	script.setScriptsOnly(t, true)
	script.at(t, hourAt(0, 45))
	script.at(t, hourAt(1, 0))
	if c := acceptedOf(t, script); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("a script schedule on a scriptsOnly profile: Accepted = %+v, want True", c)
	}
	if len(script.gw.subs) != 1 {
		t.Fatalf("a script schedule on a scriptsOnly profile submitted %d runs, want 1", len(script.gw.subs))
	}
}

// A user schedule always asks a prompt, so one on a scriptsOnly profile is
// never admitted.
func TestAUserScheduleOnAScriptsOnlyProfileIsNotAdmitted(t *testing.T) {
	f, _ := capFixture(t)
	f.setScriptsOnly(t, true)
	f.at(t, hourAt(1, 45))
	if c := acceptedOf(t, f); c == nil || c.Reason != agentScheduleReasonProfileScriptsOnly {
		t.Fatalf("Accepted = %+v, want %s", c, agentScheduleReasonProfileScriptsOnly)
	}
}

// Nor does one take a place under the cap: with 31 admissible ones ahead and
// an older one on a scriptsOnly profile, the newest is still admitted.
func TestTheCapDoesNotCountAUserScheduleOnAScriptsOnlyProfile(t *testing.T) {
	f, mk := capFixture(t)
	var p agentv1alpha1.AgentProfile
	if err := f.c.Get(context.Background(), types.NamespacedName{Namespace: f.key.Namespace, Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	so := p.DeepCopy()
	so.ObjectMeta = metav1.ObjectMeta{Name: "helpers", Namespace: p.Namespace}
	so.Spec.ScriptsOnly = true
	if err := f.c.Create(context.Background(), so); err != nil {
		t.Fatal(err)
	}
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	mk("on-helpers", "kubeagents-system", scheduleCreated.Add(-time.Hour), func(s *agentv1alpha1.AgentSchedule) { s.Spec.ProfileRef.Name = "helpers" })
	f.at(t, hourAt(1, 45))
	if c := acceptedOf(t, f); c == nil || c.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want admitted: the schedule on a scriptsOnly profile took a place", c)
	}
}

// With a newer PlatformAgent beside the install (parked: the oldest is the
// active agent), a schedule is judged against the active agent, whichever
// one a list returns first. The newer one's name sorts first, so taking the
// list's first item would read the install's built-in schedule as not the
// operator's and fire nothing.
func TestAScheduleIsJudgedAgainstTheActiveAgentBesideANewerOne(t *testing.T) {
	f := newScheduleFixture(t, nil)
	newer := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{
		Name: "aaa-newer", Namespace: "kubeagents-system", UID: "newer-uid",
		CreationTimestamp: metav1.NewTime(scheduleCreated.Add(time.Hour)),
	}}
	if err := f.c.Create(context.Background(), newer); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	cond := meta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("Accepted = %+v; the active agent's built-in schedule must stay accepted beside a newer agent", cond)
	}
	if len(f.gw.subs) != 1 || f.gw.subs[0].Trigger.Origin != "builtin" {
		t.Fatalf("submissions = %+v; want the one built-in run", f.gw.subs)
	}
}

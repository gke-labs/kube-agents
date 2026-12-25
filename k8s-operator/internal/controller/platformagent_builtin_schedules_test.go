package controller

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	authorizationv1 "k8s.io/api/authorization/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const builtinTestNS = "kubeagents-system"

func builtinTestAgent(overrides ...agentv1alpha1.AgentScheduleOverride) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: builtinTestNS, UID: "agent-uid", Generation: 3}}
	if len(overrides) > 0 {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{Overrides: overrides}
	}
	return agent
}

func builtinTestRow(name string, mutate func(*builtinSchedule)) builtinSchedule {
	row := builtinSchedule{Name: name, Spec: agentv1alpha1.AgentScheduleSpec{
		Schedule:   "0 6 * * *",
		ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"},
		Prompt:     "Run " + name + ".",
		Delivery:   agentv1alpha1.AgentScheduleDelivery{Mode: "chat"},
	}}
	if mutate != nil {
		mutate(&row)
	}
	return row
}

type builtinRig struct {
	c     client.Client
	r     *PlatformAgentReconciler
	agent *agentv1alpha1.PlatformAgent
	rec   *record.FakeRecorder
}

func newBuiltinRig(t *testing.T, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, objs ...client.Object) *builtinRig {
	t.Helper()
	// The profiles the rows run on are installed: a row whose profile isn't is not rendered
	// (installedProfileRows), which TestABuiltinWhoseProfileIsNotInstalledIsNotRendered covers.
	base := []client.Object{agent}
	seen := map[string]bool{}
	for _, row := range rows {
		if name := row.Spec.ProfileRef.Name; name != "" && !seen[name] {
			seen[name] = true
			base = append(base, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}})
		}
	}
	// The status subresource: the pass stores the operator's record of the unattended writes
	// list with a status update (unattendedWritesOfThisPass).
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append(base, objs...)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }}
	return &builtinRig{c: c, r: r, agent: agent, rec: rec}
}

func (g *builtinRig) pass(t *testing.T) (*metav1.Condition, time.Duration) {
	t.Helper()
	cond, requeue, err := g.r.reconcileBuiltinSchedules(context.Background(), g.agent)
	if err != nil {
		t.Fatal(err)
	}
	return cond, requeue
}

func (g *builtinRig) get(t *testing.T, name string) (*agentv1alpha1.AgentSchedule, bool) {
	t.Helper()
	var s agentv1alpha1.AgentSchedule
	if err := g.c.Get(context.Background(), types.NamespacedName{Namespace: builtinTestNS, Name: name}, &s); err != nil {
		return nil, false
	}
	return &s, true
}

// userSchedule is a schedule the operator didn't render: no controller
// reference and no origin label.
func userSchedule(name string) *agentv1alpha1.AgentSchedule {
	return &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: builtinTestNS},
		Spec: agentv1alpha1.AgentScheduleSpec{Schedule: "*/5 * * * *",
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "cluster"}, Prompt: "mine"},
	}
}

// A row is rendered with the operator's marks: controlled by the
// PlatformAgent, named by kind, and labelled builtin, so the schedule
// reconciler reads it as built-in.
func TestABuiltinRowIsRenderedWithTheOperatorsMarks(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("condition = %+v, requeue = %v", cond, requeue)
	}
	s, ok := g.get(t, "compliance-audit")
	if !ok {
		t.Fatal("the built-in wasn't created")
	}
	if !ownedBuiltinSchedule(s, agent) || agentScheduleOrigin(s, agent, []string{"compliance-audit"}) != agentv1alpha1.AgentScheduleOriginBuiltin {
		t.Fatalf("the rendered schedule doesn't carry the operator's marks: %+v", s.ObjectMeta)
	}
	if s.Spec.Prompt != "Run compliance-audit." || s.Spec.Delivery.Mode != "chat" || s.Spec.Suspend {
		t.Fatalf("spec = %+v", s.Spec)
	}
}

// A canary row always delivers locally and carries the dry-run parameter,
// whatever its spec says.
func TestACanaryRowIsLocalAndDryRun(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit"+builtinCanarySuffix, func(r *builtinSchedule) {
		r.Canary = true
		r.Spec.Parameters = map[string]string{"scope": "all"}
	})})
	g.pass(t)
	s, ok := g.get(t, "compliance-audit-canary")
	if !ok {
		t.Fatal("the canary wasn't created")
	}
	if s.Spec.Delivery.Mode != "local" || s.Spec.Parameters[builtinDryRunParameter] != "true" || s.Spec.Parameters["scope"] != "all" {
		t.Fatalf("canary spec = %+v", s.Spec)
	}
}

// Every canary row in the shipped table is named <name>-canary, and every
// row name is unique, so the reserved set means what the docs say.
func TestTheShippedTablesNamesAreWellFormed(t *testing.T) {
	seen := map[string]bool{}
	for _, row := range builtinSchedules(builtinTestAgent()) {
		if seen[row.Name] {
			t.Errorf("row %s appears twice", row.Name)
		}
		seen[row.Name] = true
		if row.Canary != strings.HasSuffix(row.Name, builtinCanarySuffix) {
			t.Errorf("row %s: Canary = %v, but its name says otherwise", row.Name, row.Canary)
		}
	}
}

// A schedule on an exact reserved name that the operator didn't render is
// deleted, reported, and created again as the built-in on the next pass:
// never adopted with its content kept.
func TestAnUnownedScheduleOnAReservedNameIsReplacedAndReported(t *testing.T) {
	agent := builtinTestAgent()
	squatter := userSchedule("compliance-audit")
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)}, squatter)
	cond, requeue := g.pass(t)
	if requeue != builtinSchedulesPendingRequeue || cond == nil || cond.Reason != builtinSchedulesReasonReplaced || !strings.Contains(cond.Message, "compliance-audit") {
		t.Fatalf("condition = %+v, requeue = %v", cond, requeue)
	}
	if _, ok := g.get(t, "compliance-audit"); ok {
		t.Fatal("the squatter is still there after the first pass")
	}
	select {
	case e := <-g.rec.Events:
		if !strings.Contains(e, builtinSchedulesReasonReplaced) || !strings.Contains(e, "compliance-audit") {
			t.Fatalf("event = %q", e)
		}
	default:
		t.Fatal("no Event for the replacement")
	}
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("second pass: condition = %+v, requeue = %v", cond, requeue)
	}
	s, ok := g.get(t, "compliance-audit")
	if !ok || !ownedBuiltinSchedule(s, agent) || s.Spec.Prompt != "Run compliance-audit." {
		t.Fatalf("the built-in wasn't created in the squatter's place: %+v", s)
	}
}

// A schedule whose name isn't in the built-in set is never touched, however
// close its name is to one, and whatever it carries.
func TestANearMissNameIsLeftAlone(t *testing.T) {
	agent := builtinTestAgent()
	near := []*agentv1alpha1.AgentSchedule{
		userSchedule("compliance-audit-2"),
		userSchedule("compliance-audit-canary"), // the canary of a row that isn't in this table
		userSchedule("Compliance-audit"),
	}
	objs := []client.Object{}
	for _, s := range near {
		objs = append(objs, s)
	}
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)}, objs...)
	g.pass(t)
	for _, want := range near {
		got, ok := g.get(t, want.Name)
		if !ok || got.Spec.Prompt != "mine" || len(got.OwnerReferences) != 0 {
			t.Errorf("%s was touched: %+v", want.Name, got)
		}
	}
}

// A schedule the operator rendered whose row is gone is deleted, and with
// schedules off every rendered one goes. A user's schedule stays.
func TestARetiredBuiltinIsDeletedAndUserSchedulesStay(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)}, userSchedule("nightly-mine"))
	g.pass(t)
	if _, ok := g.get(t, "compliance-audit"); !ok {
		t.Fatal("the built-in wasn't created")
	}
	g.r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return nil }
	g.pass(t)
	if _, ok := g.get(t, "compliance-audit"); ok {
		t.Fatal("a built-in whose row is gone is still there")
	}
	if _, ok := g.get(t, "nightly-mine"); !ok {
		t.Fatal("a user's schedule was deleted")
	}
}

// An edit to a built-in's spec is put back. A suspend someone set on it
// stands while no override names it; an override decides it when one does.
func TestABuiltinsSpecIsPutBackAndItsSuspendFollowsTheOverride(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	g.pass(t)
	s, _ := g.get(t, "compliance-audit")
	s.Spec.Prompt = "something else"
	s.Spec.Suspend = true
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if s, _ = g.get(t, "compliance-audit"); s.Spec.Prompt != "Run compliance-audit." || !s.Spec.Suspend {
		t.Fatalf("after an edit: spec = %+v; want the prompt put back and the suspend kept", s.Spec)
	}
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{Overrides: []agentv1alpha1.AgentScheduleOverride{{Name: "compliance-audit", Suspend: false}}}
	g.pass(t)
	if s, _ = g.get(t, "compliance-audit"); s.Spec.Suspend {
		t.Fatal("an override of suspend: false didn't unsuspend a scheduled built-in")
	}
}

// suspendAll suspends every row no override names, a directly unsuspended one included; an
// override of suspend: false turns one back on; and clearing suspendAll returns a row to its
// default.
func TestSuspendAllSuspendsEveryRowButAnOverriddenOne(t *testing.T) {
	agent := builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: "stockout-prevention", Suspend: false})
	rows := []builtinSchedule{builtinTestRow("compliance-audit", nil), builtinTestRow("stockout-prevention", nil)}
	g := newBuiltinRig(t, agent, rows)
	g.pass(t)
	agent.Spec.Schedules.SuspendAll = true
	if cond, _ := g.pass(t); cond != nil {
		t.Fatalf("condition = %+v", cond)
	}
	if s, _ := g.get(t, "compliance-audit"); !s.Spec.Suspend {
		t.Fatal("suspendAll left a row with no override running")
	}
	if s, _ := g.get(t, "stockout-prevention"); s.Spec.Suspend {
		t.Fatal("suspendAll suspended a row whose override says suspend: false")
	}
	s, _ := g.get(t, "compliance-audit")
	s.Spec.Suspend = false
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if s, _ = g.get(t, "compliance-audit"); !s.Spec.Suspend {
		t.Fatal("a suspend set directly on the schedule outranked suspendAll")
	}
	agent.Spec.Schedules.SuspendAll = false
	g.pass(t)
	if s, _ = g.get(t, "compliance-audit"); s.Spec.Suspend {
		t.Fatal("clearing suspendAll left the row suspended")
	}
}

// suspendAll leaves a run-now-only row to its override: it doesn't stop the run-now.
func TestSuspendAllDoesNotStopARunNowOnlyRow(t *testing.T) {
	row := builtinTestRow("onboarding", func(r *builtinSchedule) { r.RunNowOnly = true })
	agent := builtinTestAgent()
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{SuspendAll: true}
	if builtinRunNowSuspended(agent, row) {
		t.Fatal("suspendAll stopped a run-now-only row's run-now")
	}
}

// An override naming a job in the image's cron roster names something, so it isn't reported;
// one naming neither a row nor a roster job still is.
func TestAnOverrideNamingAnImageCronJobIsNotReported(t *testing.T) {
	agent := builtinTestAgent(
		agentv1alpha1.AgentScheduleOverride{Name: "stall-watch", Suspend: true},
		agentv1alpha1.AgentScheduleOverride{Name: "stall-wach", Suspend: true},
	)
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	cond, _ := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown || strings.Contains(cond.Message, "stall-watch") || !strings.Contains(cond.Message, "stall-wach") {
		t.Fatalf("condition = %+v", cond)
	}
}

// A run-now-only row renders suspended whatever an override says: suspend:
// true is taken (and stops the operator setting its run-now), suspend: false
// is refused and reported, since it would put the row on its nominal cron.
func TestARunNowOnlyRowTakesOnlyASuspendingOverride(t *testing.T) {
	row := builtinTestRow("onboarding", func(r *builtinSchedule) { r.RunNowOnly = true })
	agent := builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: "onboarding", Suspend: false})
	g := newBuiltinRig(t, agent, []builtinSchedule{row})
	cond, _ := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideRefused || !strings.Contains(cond.Message, "onboarding") {
		t.Fatalf("condition = %+v", cond)
	}
	if s, ok := g.get(t, "onboarding"); !ok || !s.Spec.Suspend {
		t.Fatalf("a run-now-only row was rendered unsuspended: %+v", s)
	}
	if builtinRunNowSuspended(agent, row) {
		t.Fatal("a refused override stopped the run-now")
	}
	agent.Spec.Schedules.Overrides[0].Suspend = true
	if cond, _ := g.pass(t); cond != nil {
		t.Fatalf("an accepted override still reported: %+v", cond)
	}
	if !builtinRunNowSuspended(agent, row) {
		t.Fatal("suspend: true on a run-now-only row didn't stop its run-now")
	}
}

// An override naming no built-in is reported and changes nothing. Overrides
// key on the rendered name: the canary's entry doesn't reach the live row.
func TestAnOverrideNamingNoBuiltinIsReported(t *testing.T) {
	agent := builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: "compliance-audit-canary", Suspend: true})
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	cond, _ := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown || !strings.Contains(cond.Message, "compliance-audit-canary") {
		t.Fatalf("condition = %+v", cond)
	}
	if s, _ := g.get(t, "compliance-audit"); s.Spec.Suspend {
		t.Fatal("the canary's override reached the live row")
	}
}

// The schedule reconciler's built-in set is the table's names, so nothing
// outside the table reads as built-in.
func TestTheBuiltinNameSetIsTheTables(t *testing.T) {
	t.Setenv(AgentSchedulesEnvVar, "true")
	got := agentScheduleBuiltinNames(builtinTestAgent())
	want := builtinScheduleNames(builtinSchedules(builtinTestAgent()))
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("names = %v, want %v", got, want)
	}
	t.Setenv(AgentSchedulesEnvVar, "false")
	if got := agentScheduleBuiltinNames(builtinTestAgent()); len(got) != 0 {
		t.Fatalf("names with schedules off = %v", got)
	}
}

// A role that refuses the renderer's writes, as an operator image ahead of
// its RBAC would have, is reported on the condition and doesn't fail
// the PlatformAgent's reconcile.
func TestARefusedBuiltinWriteIsReportedNotFatal(t *testing.T) {
	agent := builtinTestAgent()
	profile := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit", Namespace: agent.Namespace}}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).
		WithInterceptorFuncs(interceptor.Funcs{Create: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
				return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("no create"))
			}
			return cl.Create(ctx, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{builtinTestRow("compliance-audit", nil)}
		}}
	cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatalf("a refused write failed the reconcile: %v", err)
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonForbidden || !strings.Contains(cond.Message, "create compliance-audit") ||
		!strings.Contains(cond.Message, "no create") {
		t.Fatalf("condition = %+v", cond)
	}
}

// Removing an override resumes what the row says, and a release changing a
// row's default reaches an existing schedule, since the operator records the
// value it applied. A suspend someone set directly still stands.
func TestASuspendTheOperatorAppliedFollowsTheRowOnceTheOverrideGoes(t *testing.T) {
	row := builtinTestRow("compliance-audit", nil)
	agent := builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: "compliance-audit", Suspend: true})
	g := newBuiltinRig(t, agent, []builtinSchedule{row})
	g.r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }
	g.pass(t)
	if s, _ := g.get(t, "compliance-audit"); !s.Spec.Suspend {
		t.Fatal("the override's suspend wasn't applied")
	}
	agent.Spec.Schedules = nil
	g.pass(t)
	if s, _ := g.get(t, "compliance-audit"); s.Spec.Suspend {
		t.Fatal("removing the override didn't resume the schedule")
	}
	// A release flips the row's default.
	row.Spec.Suspend = true
	g.pass(t)
	if s, _ := g.get(t, "compliance-audit"); !s.Spec.Suspend {
		t.Fatal("a new row default didn't reach the existing schedule")
	}
	// Someone unsuspends it directly: that stands while no override names it.
	s, _ := g.get(t, "compliance-audit")
	s.Spec.Suspend = false
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if s, _ := g.get(t, "compliance-audit"); s.Spec.Suspend {
		t.Fatal("a suspend set directly was overwritten with no override")
	}
}

// A squatter whose deletion something else holds isn't deleted again, and
// the next look comes at the slower interval.
func TestAHeldSquatterIsNotHammered(t *testing.T) {
	agent := builtinTestAgent()
	squatter := userSchedule("compliance-audit")
	now := metav1.Now()
	squatter.DeletionTimestamp = &now
	squatter.Finalizers = []string{"example.com/hold"}
	deletes := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, squatter, builtinTestProfile(agent)).
		WithInterceptorFuncs(interceptor.Funcs{Delete: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			deletes++
			return cl.Delete(ctx, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{builtinTestRow("compliance-audit", nil)}
		}}
	cond, requeue, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || deletes != 0 || requeue != builtinSchedulesTerminatingRequeue || cond == nil || cond.Reason != builtinSchedulesReasonReplaced {
		t.Fatalf("err = %v, deletes = %d, requeue = %v, condition = %+v", err, deletes, requeue, cond)
	}
}

// A refused delete of a squatter creates nothing in its place, and a
// conflicting update (the schedule reconciler wrote status since the read)
// asks for another pass rather than failing this one.
func TestARefusedSquatterDeleteCreatesNothingAndAConflictRequeues(t *testing.T) {
	agent := builtinTestAgent()
	creates := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, userSchedule("compliance-audit"), builtinTestProfile(agent)).
		WithInterceptorFuncs(interceptor.Funcs{
			Delete: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
				return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("no delete"))
			},
			Create: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
				creates++
				return cl.Create(ctx, obj, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{builtinTestRow("compliance-audit", nil)}
		}}
	cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || creates != 0 || cond == nil || cond.Reason != builtinSchedulesReasonForbidden || !strings.Contains(cond.Message, "delete compliance-audit") {
		t.Fatalf("err = %v, creates = %d, condition = %+v", err, creates, cond)
	}

	owned := builtinTestAgent()
	g := newBuiltinRig(t, owned, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	g.pass(t)
	conflicting := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(owned, builtinTestProfile(owned)).
		WithInterceptorFuncs(interceptor.Funcs{Update: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			return apierrors.NewConflict(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, obj.GetName(), errors.New("stale"))
		}}).Build()
	s, _ := g.get(t, "compliance-audit")
	s.ResourceVersion = ""
	s.Spec.Prompt = "drifted"
	if err := conflicting.Create(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	r2 := &PlatformAgentReconciler{Client: conflicting, Scheme: conflicting.Scheme(), BuiltinSchedules: g.r.BuiltinSchedules}
	if _, requeue, err := r2.reconcileBuiltinSchedules(context.Background(), owned); err != nil || requeue != builtinSchedulesPendingRequeue {
		t.Fatalf("a conflicting update: err = %v, requeue = %v", err, requeue)
	}
}

// With the CRD missing or the role unable to read schedules, the renderer
// reads and writes nothing.
func TestAnUnreadableScheduleKindRendersNothing(t *testing.T) {
	agent := builtinTestAgent()
	r := unreadableBuiltinReconciler(t, agent, builtinTestRow("compliance-audit", nil))
	if cond, requeue, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil || cond != nil || requeue != 0 {
		t.Fatalf("cond = %+v, requeue = %v, err = %v", cond, requeue, err)
	}
}

// An override naming a row of the table is not reported while that row can't be rendered: it
// applies once the kind is readable. The row's name is no roster job, so only the table can
// vouch for it; a name in neither is still reported.
func TestAnOverrideNamingATableRowIsNotReportedWhileSchedulesAreUnreadable(t *testing.T) {
	agent := builtinTestAgent(
		agentv1alpha1.AgentScheduleOverride{Name: "fleet-digest", Suspend: true},
		agentv1alpha1.AgentScheduleOverride{Name: "fleet-digset", Suspend: true},
	)
	r := unreadableBuiltinReconciler(t, agent, builtinTestRow("fleet-digest", nil))
	cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown {
		t.Fatalf("cond = %+v, err = %v", cond, err)
	}
	if strings.Contains(cond.Message, "fleet-digest") || !strings.Contains(cond.Message, "fleet-digset") {
		t.Fatalf("message = %q; want only the name in neither the table nor the roster", cond.Message)
	}
}

// unreadableBuiltinReconciler is a reconciler that can't read schedules, and
// fails the test if it lists or writes anything.
func unreadableBuiltinReconciler(t *testing.T, agent *agentv1alpha1.PlatformAgent, rows ...builtinSchedule) *PlatformAgentReconciler {
	t.Helper()
	touched := func(verb string) error {
		t.Errorf("the renderer %s a schedule it can't read", verb)
		return nil
	}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).
		WithInterceptorFuncs(interceptor.Funcs{
			List: func(context.Context, client.WithWatch, client.ObjectList, ...client.ListOption) error {
				return touched("listed")
			},
			Create: func(context.Context, client.WithWatch, client.Object, ...client.CreateOption) error {
				return touched("created")
			},
			Update: func(context.Context, client.WithWatch, client.Object, ...client.UpdateOption) error {
				return touched("updated")
			},
			Delete: func(context.Context, client.WithWatch, client.Object, ...client.DeleteOption) error {
				return touched("deleted")
			},
		}).Build()
	return &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), schedulesUnreadable: true,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }}
}

// With schedules off (A2A_AGENT_SCHEDULES=false), an override naming neither a
// roster job nor a shipped built-in can never apply, and is reported. One
// naming a roster job applies in the agent pod, and isn't.
func TestAnOverrideNamingNothingIsReportedWhileSchedulesAreOff(t *testing.T) {
	t.Setenv(AgentSchedulesEnvVar, "false")
	agent := builtinTestAgent(
		agentv1alpha1.AgentScheduleOverride{Name: "compliance-audit", Suspend: true},
		agentv1alpha1.AgentScheduleOverride{Name: "complaince-audit", Suspend: true},
	)
	// The shipped table and the env switch, with no test table in the way.
	g := newBuiltinRig(t, agent, nil)
	g.r.BuiltinSchedules = nil
	cond, requeue := g.pass(t)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != builtinSchedulesReasonOverrideUnknown ||
		!strings.Contains(cond.Message, "complaince-audit") || strings.Contains(cond.Message, "compliance-audit") {
		t.Fatalf("condition with schedules off = %+v", cond)
	}
	if requeue != 0 {
		t.Fatalf("requeue = %v", requeue)
	}
	agent.Spec.Schedules.Overrides = agent.Spec.Schedules.Overrides[:1]
	if cond, _ := g.pass(t); cond != nil {
		t.Fatalf("the report outlived the mistyped entry: %+v", cond)
	}
}

// With schedules off, an override naming a shipped built-in names something:
// it applies once schedules are on. It isn't reported as naming nothing, and
// with nothing rendered a run-now-only row's suspend: false isn't refused.
func TestAnOverrideNamingAShippedBuiltinIsNotReportedWhileSchedulesAreOff(t *testing.T) {
	agent := builtinTestAgent(
		agentv1alpha1.AgentScheduleOverride{Name: "compliance-audit-canary", Suspend: true},
		agentv1alpha1.AgentScheduleOverride{Name: "onboarding", Suspend: false},
	)
	shipped := []string{"compliance-audit-canary", "onboarding"}
	if cond := builtinSchedulesCondition(agent, nil, nil, nil, shipped, scheduleDestinationProblems{}); cond != nil {
		t.Fatalf("condition for shipped names with schedules off = %+v", cond)
	}
	agent.Spec.Schedules.Overrides = append(agent.Spec.Schedules.Overrides,
		agentv1alpha1.AgentScheduleOverride{Name: "onbording", Suspend: true})
	cond := builtinSchedulesCondition(agent, nil, nil, nil, shipped, scheduleDestinationProblems{})
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown ||
		!strings.Contains(cond.Message, "onbording") || strings.Contains(cond.Message, "onboarding") ||
		strings.Contains(cond.Message, "compliance-audit-canary") {
		t.Fatalf("condition = %+v", cond)
	}
}

// With the CRD missing or the role unable to read schedules, an override
// naming nothing is still reported, from the PlatformAgent's spec alone: the
// renderer reads and writes no schedule. A roster job's entry isn't reported.
func TestAnOverrideNamingNothingIsReportedWhileSchedulesAreUnreadable(t *testing.T) {
	for _, env := range []string{"false", "", "true"} {
		t.Run("A2A_AGENT_SCHEDULES="+env, func(t *testing.T) {
			t.Setenv(AgentSchedulesEnvVar, env)
			agent := builtinTestAgent(
				agentv1alpha1.AgentScheduleOverride{Name: "stall-watch", Suspend: true},
				agentv1alpha1.AgentScheduleOverride{Name: "stall-wach", Suspend: true},
			)
			r := unreadableBuiltinReconciler(t, agent)
			r.BuiltinSchedules = nil
			cond, requeue, err := r.reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil || requeue != 0 {
				t.Fatalf("requeue = %v, err = %v", requeue, err)
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown ||
				!strings.Contains(cond.Message, "stall-wach") || strings.Contains(cond.Message, "stall-watch") {
				t.Fatalf("condition = %+v", cond)
			}
		})
	}
}

// The reasons other than OverrideUnknown are as they were: a refused
// run-now-only override outranks a mistyped name, and both are in the
// message; a replaced squatter and a refused write outrank both.
func TestTheOtherReasonsOutrankAnOverrideNamingNothing(t *testing.T) {
	row := builtinTestRow("onboarding", func(r *builtinSchedule) { r.RunNowOnly = true })
	agent := builtinTestAgent(
		agentv1alpha1.AgentScheduleOverride{Name: "onboarding", Suspend: false},
		agentv1alpha1.AgentScheduleOverride{Name: "onbording", Suspend: true},
	)
	rows := []builtinSchedule{row}
	shipped := builtinScheduleNames(rows)
	cond := builtinSchedulesCondition(agent, rows, nil, nil, shipped, scheduleDestinationProblems{})
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideRefused ||
		!strings.Contains(cond.Message, "run-now-only schedule(s) onboarding") || !strings.Contains(cond.Message, "onbording") {
		t.Fatalf("condition = %+v", cond)
	}
	if cond := builtinSchedulesCondition(agent, rows, []string{"onboarding"}, nil, shipped, scheduleDestinationProblems{}); cond == nil || cond.Reason != builtinSchedulesReasonReplaced {
		t.Fatalf("condition with a replaced squatter = %+v", cond)
	}
	if cond := builtinSchedulesCondition(agent, rows, []string{"onboarding"}, []string{"create onboarding (refused)"}, shipped, scheduleDestinationProblems{}); cond == nil || cond.Reason != builtinSchedulesReasonForbidden {
		t.Fatalf("condition with a refused write = %+v", cond)
	}
}

// The schedule controller's denials count reads and the status write only:
// a role with no create, update or delete on agentschedules (an image ahead
// of its RBAC) keeps the controller running, and one without list
// doesn't.
func TestAgentScheduleAccessDeniedIgnoresTheRenderersWrites(t *testing.T) {
	writes := NewRBACChecker((&fakeAuthorizer{deny: func(a *authorizationv1.ResourceAttributes) bool {
		return a.Resource == "agentschedules" && a.Subresource == "" && slices.Contains(agentScheduleWriteVerbs, a.Verb)
	}}).reviews(), "")
	if _, err := writes.Probe(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := AgentScheduleAccessDenied(writes); len(got) != 0 {
		t.Fatalf("write denials disable the schedule controller: %v", got)
	}
	reads := NewRBACChecker((&fakeAuthorizer{deny: func(a *authorizationv1.ResourceAttributes) bool {
		return a.Resource == "agentschedules" && a.Verb == "list"
	}}).reviews(), "")
	if _, err := reads.Probe(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := AgentScheduleAccessDenied(reads); len(got) != 1 {
		t.Fatalf("a list denial = %v, want it", got)
	}
}

// The dry-run parameter is a name the gateway accepts: a task parameter's
// name is a2a/lib's TaskParameterNameRE, ^[a-z][a-z0-9_]{0,62}$, and an
// undeclared or ill-formed one refuses the run. (dryRun, the first spelling,
// would have refused every canary run.)
func TestTheDryRunParameterIsANameTheGatewayAccepts(t *testing.T) {
	if !regexp.MustCompile(`^[a-z][a-z0-9_]{0,62}$`).MatchString(builtinDryRunParameter) {
		t.Fatalf("%q isn't a task parameter name the gateway accepts", builtinDryRunParameter)
	}
}

// An older Role without the renderer's writes doesn't degrade the agent: the
// renderer reports the refusal as WritesForbidden, and the rest of the
// reconcile runs. Other namespaced denials still degrade it.
func TestScheduleWriteDenialsDoNotDegradeTheAgent(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "team-a"}}
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	writes := NewRBACChecker((&fakeAuthorizer{deny: func(a *authorizationv1.ResourceAttributes) bool {
		return a.Resource == "agentschedules" && a.Subresource == "" && slices.Contains(agentScheduleWriteVerbs, a.Verb)
	}}).reviews(), builtinTestNS)
	if _, err := writes.Probe(context.Background()); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: cl, Scheme: cl.Scheme(), RBAC: writes}
	degraded, err := r.reportRBACSkew(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if degraded {
		t.Fatalf("schedule write denials degraded the agent: %v", agent.Status.Conditions)
	}
	others := NewRBACChecker((&fakeAuthorizer{deny: func(a *authorizationv1.ResourceAttributes) bool {
		return a.Resource == "configmaps" && a.Verb == "create"
	}}).reviews(), builtinTestNS)
	if _, err := others.Probe(context.Background()); err != nil {
		t.Fatal(err)
	}
	r.RBAC = others
	if degraded, err = r.reportRBACSkew(context.Background(), agent); err != nil || !degraded {
		t.Fatalf("a configmaps create denial: degraded=%v err=%v, want degraded", degraded, err)
	}
}

// Once the API server has applied the CRD's defaults, a schedule that matches
// its row isn't written again: the comparison is against the defaulted row.
func TestADefaultedBuiltinIsNotRewritten(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinTestRow("compliance-audit", func(r *builtinSchedule) { r.Spec.Delivery = agentv1alpha1.AgentScheduleDelivery{} })
	updates := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).
		WithInterceptorFuncs(interceptor.Funcs{
			Create: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
				if s, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
					// What the API server does with the CRD's defaults.
					if s.Spec.ConcurrencyPolicy == "" {
						s.Spec.ConcurrencyPolicy = agentv1alpha1.AgentScheduleConcurrencyForbid
					}
					if s.Spec.StartingDeadlineSeconds == nil {
						d := int64(900)
						s.Spec.StartingDeadlineSeconds = &d
					}
					if s.Spec.Delivery.Mode == "" {
						s.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryChat
					}
				}
				return cl.Create(ctx, obj, opts...)
			},
			Update: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if _, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
					updates++
				}
				return cl.Update(ctx, obj, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }}
	for range 3 {
		if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
	}
	if updates != 0 {
		t.Fatalf("a defaulted schedule matching its row was rewritten %d times", updates)
	}
}

// A built-in missing the applied-suspend annotation (stripped by a GitOps
// tool, say) follows its row and gets the annotation back; it isn't read as
// a suspend someone set directly.
func TestABuiltinWithoutTheAppliedAnnotationFollowsItsRow(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{builtinTestRow("compliance-audit", nil)})
	g.pass(t)
	s, _ := g.get(t, "compliance-audit")
	delete(s.Annotations, builtinAppliedSuspendAnnotation)
	s.Spec.Suspend = true
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	s, _ = g.get(t, "compliance-audit")
	if s.Spec.Suspend || s.Annotations[builtinAppliedSuspendAnnotation] != "false" {
		t.Fatalf("suspend=%v annotations=%v; want the row's suspend and the annotation back", s.Spec.Suspend, s.Annotations)
	}
}

// A built-in renders only where the AgentProfile it runs on is installed: with the profile
// absent (the chart's fleet-audit profile is off by default) no schedule is created, and an
// existing one is deleted when the profile goes.
func TestABuiltinWhoseProfileIsNotInstalledIsNotRendered(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary = true })
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }}
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	var list agentv1alpha1.AgentScheduleList
	if err := c.List(context.Background(), &list, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(list.Items) != 0 {
		t.Fatalf("with no %s profile, schedules %v were rendered", row.Spec.ProfileRef.Name, list.Items)
	}
	// Installed, it renders; removed again, the schedule goes with it.
	profile := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: row.Spec.ProfileRef.Name, Namespace: agent.Namespace}}
	if err := c.Create(context.Background(), profile); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	var sched agentv1alpha1.AgentSchedule
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: row.Name}, &sched); err != nil {
		t.Fatalf("with the profile installed, the built-in wasn't rendered: %v", err)
	}
	if err := c.Delete(context.Background(), profile); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: row.Name}, &sched); !apierrors.IsNotFound(err) {
		t.Errorf("with the profile removed, the built-in reads %v, want deleted", err)
	}
}

// The shipped table holds the fleet-audit canaries: each a shadow run on the fleet-audit
// profile, local delivery and dry_run=true forced, at its Hermes job's time
// (agents/platform/cron/jobs.json).
func TestTheShippedTableIsTheCanaries(t *testing.T) {
	want := map[string]string{
		"compliance-audit-canary":            "20 6 * * *",
		"fleet-consistency-drift-canary":     "20 8 * * 1",
		"ai-security-audit-canary":           "50 8 * * *",
		"upgrade-retrospective-canary":       "0 18 * * 0",
		"obtainability-audit-canary":         "50 6 * * *",
		"security-patch-orchestrator-canary": "20 7 * * 1",
		"stockout-prevention-canary":         "20 9 * * *",
		"gce-compute-fleet-audit-canary":     "45 7 * * *",
	}
	// Each canary's deadline: an hour, the fleet-audit profile's own
	// (lifecycle.activeDeadlineSeconds), since a schedule's isn't applied to its runs.
	deadline := func(string) int64 { return 3600 }
	// The project-shaped canaries run on the fleet-audit-project profile, for the
	// install's management project; the rest on fleet-audit.
	projectRows := map[string]bool{"gce-compute-fleet-audit-canary": true}
	agent := builtinTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: "mgmt-project"}
	rows := builtinSchedules(agent)
	// The fleet-audit canaries, the helpers profile's canaries: feedback-prompt,
	// memory-dream and sa-role-watch (TestFeedbackPromptCanaryRow, TestMemoryDreamCanaryRow
	// and TestSARoleWatchCanaryRow hold their shapes), and the run-now-only onboarding
	// canary (TestTheShippedOnboardingRowIsARunNowOnlyCanary holds its).
	others := []string{feedbackPromptCanaryName, memoryDreamCanaryName, saRoleWatchCanaryName, onboardingCanaryName}
	if len(rows) != len(want)+len(others) || !slices.ContainsFunc(rows, func(r builtinSchedule) bool { return r.Name == feedbackPromptCanaryName }) ||
		!slices.ContainsFunc(rows, func(r builtinSchedule) bool { return r.Name == memoryDreamCanaryName }) ||
		!slices.ContainsFunc(rows, func(r builtinSchedule) bool { return r.Name == saRoleWatchCanaryName }) ||
		!slices.ContainsFunc(rows, func(r builtinSchedule) bool { return r.Name == onboardingCanaryName }) {
		t.Fatalf("shipped rows %v, want %d fleet-audit canaries and %v", builtinScheduleNames(rows), len(want), others)
	}
	for _, row := range rows {
		// Only sa-role-watch, whose script the broker grants reads to, and the
		// fleet-audit-project rows, whose runs get a project credential, are pin-gated.
		if row.PinGate != (row.Name == saRoleWatchCanaryName || projectRows[row.Name]) {
			t.Errorf("%s pinned %v", row.Name, row.PinGate)
		}
		if slices.Contains(others, row.Name) {
			continue
		}
		schedule, ok := want[row.Name]
		if !ok || !row.Canary || row.RunNowOnly || !row.StoredReport {
			t.Errorf("row %+v, want one of the fleet-audit canaries, storing its report, not run-now-only", row)
			continue
		}
		profile := "fleet-audit"
		if projectRows[row.Name] {
			profile = "fleet-audit-project"
			if got, want := row.Spec.Parameters["project"], "mgmt-project"; got != want {
				t.Errorf("%s runs for project %q, want the management project %q", row.Name, got, want)
			}
		} else if _, ok := row.Spec.Parameters["project"]; ok {
			t.Errorf("%s names a project, %q, on a cluster-shaped profile", row.Name, row.Spec.Parameters["project"])
		}
		if row.Spec.ProfileRef.Name != profile || row.Spec.Schedule != schedule {
			t.Errorf("%s runs %q at %q, want %s at the Hermes job's %s", row.Name, row.Spec.ProfileRef.Name, row.Spec.Schedule, profile, schedule)
		}
		audit := strings.TrimSuffix(row.Name, "-canary")
		if !strings.Contains(row.Spec.Prompt, "(audit id "+audit+")") {
			t.Errorf("%s prompt %q doesn't name audit id %s", row.Name, row.Spec.Prompt, audit)
		}
		if row.Spec.ActiveDeadlineSeconds == nil || *row.Spec.ActiveDeadlineSeconds != deadline(row.Name) {
			t.Errorf("%s deadline %v, want %d", row.Name, row.Spec.ActiveDeadlineSeconds, deadline(row.Name))
		}
		// A canary stands in for no Hermes job: the job it shadows keeps running.
		if row.ReplacesHermes {
			t.Errorf("%s replaces its Hermes job, want a shadow row", row.Name)
		}
		spec, _ := desiredBuiltinSpec(builtinTestAgent(), row, nil)
		if spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal || spec.Parameters["dry_run"] != "true" {
			t.Errorf("%s rendered delivery %q and dry_run %q, want local and true", row.Name, spec.Delivery.Mode, spec.Parameters["dry_run"])
		}
	}
}

// The retrospective canary's prompt names the three collector modes the split runs on, the
// slice's and the record's prefixes, and a collector path the worker image carries. It takes
// both forms of the slices output: a task file per cluster, on a worker whose delegate tool
// takes text_file (the collector decides, from A2A_DELEGATE_TASK_DIR, #9058), and the slice
// line inline otherwise, so the prompt works with either worker image.
func TestTheRetrospectiveCanaryRunsSlicesReviewsAndTheMerge(t *testing.T) {
	for _, part := range []string{"--slices", "--cluster-review", "--slice-file -", "--merge-reviews", "=<that child's saved path>", "UPGRADE_RETROSPECTIVE_SLICE", "UPGRADE_RETROSPECTIVE_REVIEW", "--manifest-file", "/opt/kube-agents/scripts/fleet-audit/upgrade_retrospective.py",
		// Forward-compatible with a worker whose collector writes each task to a file for the
		// delegate tool's text_file (#9058): the prompt takes either line, so no release ships a
		// prompt that knows only slice lines, whatever the order the two changes merge in.
		"either the path of a file holding that cluster's whole task or that cluster's slice line", "text_file set to the path exactly as printed, and no text", "For a slice line, the cluster task's text"} {
		if !strings.Contains(upgradeRetroCanaryPrompt, part) {
			t.Errorf("the retrospective canary's prompt doesn't name %q", part)
		}
	}
	if strings.Contains(upgradeRetroCanaryPrompt, "--task-files") {
		t.Errorf("the prompt passes a flag an older collector refuses; the collector chooses the form")
	}
	if len(upgradeRetroCanaryPrompt) > 16384 {
		t.Errorf("the prompt is %d characters, over the AgentSchedule cap", len(upgradeRetroCanaryPrompt))
	}
}

// A merge that refuses a review leaves that cluster not reviewed: the prompt says to run it once
// and never to edit a review file. A record reaches the merge only as the file the worker saved
// (#8359): never retyped, and a report with no saved path, as on a worker from before that
// change, is not reviewed. A live run's parent, told nothing, rewrote a refused review by
// hand and ran the merge again, which a sealed record refuses anyway and the write-once state
// record refuses as a second save.
func TestTheRetrospectiveCanaryMergesOnceAndNeverEditsAReview(t *testing.T) {
	for _, part := range []string{"Run that merge once.", "that cluster is not reviewed", "never edit a review file or run the merge again", "Saved verbatim to <path>", "Never copy a child's quoted text into a file yourself.", "has no `Saved verbatim to` line, or no report, is not reviewed", "Finish once, after the merge: run no other collector pass and no finish before it"} {
		if !strings.Contains(upgradeRetroCanaryPrompt, part) {
			t.Errorf("the retrospective canary's prompt doesn't say %q", part)
		}
	}
}

// The parent runs the skill's start and the slices command, and delegates, before it reads
// anything (#8843): a parent whose first read failed left the prompt's steps, explored, and
// never delegated, and the slices command is the one step before delegation that gives it a
// turn to read in. start stays first, as the persona's skill says.
func TestTheRetrospectiveCanaryRunsItsFirstCommandBeforeAnyRead(t *testing.T) {
	line := "Run the skill's `start` and then the slices command below before you open a skill reference or read any file, since neither needs anything they hold, and delegate as soon as the slices print: the findings-document reference is for after the merge."
	first := "First run `python3 " + upgradeRetroCollector + " --full"
	if !strings.Contains(upgradeRetroCanaryPrompt, "\n\n"+line+" "+first) {
		t.Errorf("the retrospective canary's prompt doesn't open its steps with %q right before its first command", line)
	}
}

// The slices command ends its output with the parent's next step (SLICES_NEXT_STEP_PREFIX in
// upgrade_retrospective.py, #8843), and the prompt tells the parent that line is its next step.
func TestTheRetrospectiveCanaryPromptNamesTheSlicesNextStepLine(t *testing.T) {
	if !strings.Contains(upgradeRetroCanaryPrompt, "a last line starting NEXT STEP:, which is your next step:") {
		t.Errorf("the retrospective canary's prompt doesn't name the slices command's NEXT STEP: line")
	}
}

// The drift canary's prompt names the two collector modes the split runs on, and a collector
// path the worker image carries.
func TestTheDriftCanaryRunsTheRecordAndTheVote(t *testing.T) {
	for _, part := range []string{"--cluster-record", "--vote-records", "=<that child's saved path>", "Saved verbatim to", "Never copy a child's quoted text", "FLEET_DRIFT_RECORD", "--manifest-file", "/opt/kube-agents/scripts/fleet-audit/fleet_drift.py"} {
		if !strings.Contains(fleetDriftCanaryPrompt, part) {
			t.Errorf("the drift canary's prompt doesn't name %q", part)
		}
	}
	// A cluster with no saved file is named with an empty one, so the vote reports it rather
	// than the parent dropping it, and the vote runs once over what the children returned.
	for _, part := range []string{"each child's report has a line `Saved verbatim to <path>`", "name an empty file for it", "Run that vote once", "never edit a record file or run the vote again"} {
		if !strings.Contains(fleetDriftCanaryPrompt, part) {
			t.Errorf("the drift canary's prompt doesn't say %q", part)
		}
	}
	// The parent never writes a child's result into a file itself (#8365 saves it).
	if strings.Contains(fleetDriftCanaryPrompt, "write each child's result text") {
		t.Error("the drift canary's prompt still tells the parent to write each child's result into a file")
	}
	assertTheRecordRoute(t, "drift", fleetDriftCanaryPrompt, "fleet-consistency-drift", "--manifest-file <that manifest>", "--manifest-file <that manifest>")
}

// The parent builds its document on the record route (#9572): one assemble from the source
// its prompt names, a fill per finding, and finish --assembled, on one absolute findings path,
// after the vote or merge that writes the manifest, and never by composing the document itself.
func assertTheRecordRoute(t *testing.T, label, prompt, audit, source, finishFlag string) {
	t.Helper()
	path := "/tmp/findings-" + audit + ".json"
	for _, part := range []string{
		path,
		"`assemble --audit " + audit + " --out <that path> " + source + "` once",
		"`--listing-unavailable <project id>` for each project the delegate tool names among the projects whose clusters are listed elsewhere",
		"`fill --audit " + audit + " --findings-file <that path> --finding <id>",
		"once for each finding it lists",
		"`finish --audit " + audit + " --findings-file <that path> --assembled " + finishFlag + " --store-only`",
		"Never write the document by hand",
	} {
		if !strings.Contains(prompt, part) {
			t.Errorf("the %s canary's prompt doesn't say %q", label, part)
		}
	}
	for _, stale := range []string{"Compose the findings document", "findings.json"} {
		if strings.Contains(prompt, stale) {
			t.Errorf("the %s canary's prompt still says %q", label, stale)
		}
	}
	if a, f := strings.Index(prompt, "`assemble "), strings.Index(prompt, "`finish "); a < 0 || f < a {
		t.Errorf("the %s canary's prompt doesn't put assemble before finish", label)
	}
}

// The retrospective assembles from the merge's manifest, after the merge.
func TestTheRetrospectiveCanaryAssemblesFromTheMergesManifest(t *testing.T) {
	assertTheRecordRoute(t, "retrospective", upgradeRetroCanaryPrompt, "upgrade-retrospective", "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>")
	if m, a := strings.Index(upgradeRetroCanaryPrompt, "--merge-reviews"), strings.Index(upgradeRetroCanaryPrompt, "`assemble "); m < 0 || a < m {
		t.Error("the retrospective canary's prompt doesn't put assemble after the merge")
	}
}

// The collector canaries' children collect their own cluster and return a sealed record built
// from the collector's manifest, so no canary's prompt carries the check roster; the parent merges
// the records by saved path, each bound to its delegated cluster, and finishes with the waiver,
// since it holds no collector manifest of its own.
// The seal a cluster child runs, placeholders filled, qualifies under the shipped verbatim
// allowlist (agents/platform/skills/fleet-audit/scripts/verbatim-results.json) as the worker
// matches it: python3, the entry's script, its flag, and its args pattern anchored whole.
// Changing the prompt or the allowlist without the other takes the record off the verbatim
// route, and this test reads the allowlist itself, so it fails either way.
func TestTheChildsSealCommandIsTheOneTheWorkerReturnsVerbatim(t *testing.T) {
	const rel = "../../../agents/platform/skills/fleet-audit/scripts/verbatim-results.json"
	raw, err := os.ReadFile(rel)
	if err != nil {
		t.Fatal(err)
	}
	var allow struct {
		Commands []struct {
			Script, Flag, Prefix, Args string
		} `json:"commands"`
	}
	if err := json.Unmarshal(raw, &allow); err != nil {
		t.Fatalf("the shipped allowlist doesn't decode: %v", err)
	}
	// The audits come from the shipped table, every built-in whose prompt carries a child's
	// seal command, never from a list: a loop over the audits the allowlist already admits
	// can't see a prompt whose seal it doesn't (#9462's obtainability canary).
	// Every `audit_report.py record` command in a prompt is a whole backticked command, compared
	// whole to the helper's: interpreter, script path, flag order and spelling, and nothing after
	// --seal, as the worker's anchored entry reads it. A mention outside backticks fails too.
	sealCall := regexp.MustCompile("`([^`\\n]*audit_report\\.py record\\b[^`\\n]*)`")
	auditFlag := regexp.MustCompile(`--audit[ =]([a-z0-9-]+)`)
	var audits []string
	for _, row := range builtinSchedules(builtinTestAgent()) {
		calls := sealCall.FindAllStringSubmatch(row.Spec.Prompt, -1)
		if mentions := strings.Count(row.Spec.Prompt, "audit_report.py record"); mentions != len(calls) {
			t.Errorf("%s: its prompt names audit_report.py record %d times, %d of them a whole backticked command", row.Name, mentions, len(calls))
		}
		for _, c := range calls {
			call := c[1]
			m := auditFlag.FindStringSubmatch(call)
			if m == nil {
				t.Errorf("%s: its prompt runs a record command naming no audit: %q", row.Name, call)
				continue
			}
			// A seal spelled any other way than the helper's would never qualify for the
			// worker's verbatim route, so it fails here rather than drop out of the scan.
			if call != collectorChildSealCommand(m[1]) {
				t.Errorf("%s: its prompt runs a %s record command that isn't collectorChildSealCommand's: %q", row.Name, m[1], call)
				continue
			}
			if !slices.Contains(audits, m[1]) {
				audits = append(audits, m[1])
			}
		}
	}
	if !slices.Contains(audits, "compliance-audit") {
		t.Fatalf("no built-in prompt carries the compliance canary's seal command (found %v): the scan reads nothing", audits)
	}
	var entries int
	for _, c := range allow.Commands {
		if !strings.HasSuffix(c.Script, "/audit_report.py") {
			continue
		}
		entries++
		args := regexp.MustCompile(`^(?:` + c.Args + `)$`)
		for _, audit := range audits {
			filled := strings.NewReplacer("<project>", "p1", "<location>", "us-central1", "<cluster>", "c1").Replace(collectorChildSealCommand(audit))
			fields := strings.Fields(filled)
			if len(fields) < 3 || fields[0] != "python3" || fields[1] != c.Script || !slices.Contains(fields[2:], c.Flag) || !args.MatchString(strings.Join(fields[2:], " ")) {
				t.Errorf("%s: the child's seal command %q doesn't qualify under the allowlist's entry for %s (flag %s, args %s)", audit, filled, c.Script, c.Flag, c.Args)
			}
		}
	}
	if entries != 1 {
		t.Fatalf("the shipped allowlist has %d entries for audit_report.py, want 1", entries)
	}
}

// The security-patch canary's child command, placeholders filled, qualifies under the shipped
// verbatim allowlist's one entry for patch_readiness.py as the worker matches it, so changing the
// prompt or the allowlist without the other fails here.
func TestThePatchChildsCommandIsTheOneTheWorkerReturnsVerbatim(t *testing.T) {
	const rel = "../../../agents/platform/skills/fleet-audit/scripts/verbatim-results.json"
	raw, err := os.ReadFile(rel)
	if err != nil {
		t.Fatal(err)
	}
	var allow struct {
		Commands []struct {
			Script, Flag, Prefix, Args string
		} `json:"commands"`
	}
	if err := json.Unmarshal(raw, &allow); err != nil {
		t.Fatalf("the shipped allowlist doesn't decode: %v", err)
	}
	filled := strings.NewReplacer("<project>", "p1", "<location>", "us-central1", "<cluster>", "c1").Replace(patchReadinessChildCommand)
	fields := strings.Fields(filled)
	var entries int
	for _, c := range allow.Commands {
		if !strings.HasSuffix(c.Script, "/patch_readiness.py") {
			continue
		}
		entries++
		args := regexp.MustCompile(`^(?:` + c.Args + `)$`)
		if c.Args == "" || len(fields) < 3 || fields[0] != "python3" || fields[1] != c.Script || !slices.Contains(fields[2:], c.Flag) || !args.MatchString(strings.Join(fields[2:], " ")) {
			t.Errorf("the child's command %q doesn't qualify under the allowlist's entry for %s (flag %s, args %q)", filled, c.Script, c.Flag, c.Args)
		}
		if c.Prefix != "FLEET_PATCH_RECORD " {
			t.Errorf("the entry's prefix is %q, want the collector's FLEET_PATCH_RECORD", c.Prefix)
		}
	}
	if entries != 1 {
		t.Fatalf("the shipped allowlist has %d entries for patch_readiness.py, want 1", entries)
	}
	if !strings.Contains(securityPatchCanaryPrompt, "as its own command, exactly `"+patchReadinessChildCommand+"`") {
		t.Errorf("the security-patch canary's prompt doesn't give the child %q as its own command", patchReadinessChildCommand)
	}
}

// The security-patch canary runs patch_readiness.py's profile modes: start restores the served
// order, the parent delegates in the order --delegation-order prints, each child prints its
// cluster's record (--cluster-record), and the parent merges the saved records once
// (--merge-records) into the manifest it assembles and finishes from, storing only.
func TestThePatchCanaryOrdersDelegatesAndMergesTheRecords(t *testing.T) {
	collector := "/opt/kube-agents/scripts/fleet-audit/patch_readiness.py"
	for _, part := range []string{
		"(audit id security-patch-orchestrator)",
		"Run the skill's `start` first",
		"`python3 " + collector + " --delegation-order <project>/<location>/<cluster> ...`",
		"in the order it prints",
		"`python3 " + collector + " --cluster-record --project <project> --location <location> --cluster <cluster> --scope-projects <project> --config-connector`",
		"the worker returns the record that command prints",
		"each child's report has a line `Saved verbatim to <path>`",
		"Never copy a child's quoted text",
		"--merge-records <project>/<location>/<cluster>=<that child's saved path> ... --cluster-set \"$KA_SCOPE_CLUSTER_SET_FILE\" > ",
		"--scope-projects <every in-scope cluster's project, comma-separated>",
		"name an empty file, `/dev/null`, for it",
		"Run that merge once.",
		"never edit a saved file or run the merge again",
	} {
		if !strings.Contains(securityPatchCanaryPrompt, part) {
			t.Errorf("the security-patch canary's prompt doesn't say %q", part)
		}
	}
	s, o, c, m := strings.Index(securityPatchCanaryPrompt, "`start`"), strings.Index(securityPatchCanaryPrompt, "--delegation-order"), strings.Index(securityPatchCanaryPrompt, "--cluster-record"), strings.Index(securityPatchCanaryPrompt, "--merge-records")
	if s < 0 || o < s || c < o || m < c {
		t.Error("the security-patch canary's prompt doesn't run start, the order, the children and the merge in that order")
	}
	assertTheRecordRoute(t, "security-patch", securityPatchCanaryPrompt, "security-patch-orchestrator", "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>")
	// The merge reads the cluster set the worker wrote, so it can judge 3.3 and name the fleet's
	// topic; the child's verbatim command takes none.
	if strings.Count(securityPatchCanaryPrompt, "--cluster-set") != 1 || strings.Contains(patchReadinessChildCommand, "--cluster-set") {
		t.Error("the security-patch canary's prompt doesn't give --cluster-set to the merge alone")
	}
	if m, a := strings.Index(securityPatchCanaryPrompt, "--merge-records"), strings.Index(securityPatchCanaryPrompt, "`assemble "); m < 0 || a < m {
		t.Error("the security-patch canary's prompt doesn't put assemble after the merge")
	}
	// Its own steps, not the collect.py record route's.
	for _, other := range []string{"collect.py", "audit_report.py record", collectorRecordWaiver} {
		if strings.Contains(securityPatchCanaryPrompt, other) {
			t.Errorf("the security-patch canary's prompt names %q, the collect.py route's", other)
		}
	}
	if len(securityPatchCanaryPrompt) > 16384 {
		t.Errorf("the prompt is %d characters, over the AgentSchedule cap", len(securityPatchCanaryPrompt))
	}
}

// The stockout canary's two child commands, placeholders filled, qualify under the shipped
// verbatim allowlist's one entry for fleet_stockout.py (#10995) as the worker matches it:
// python3, the entry's script, its flag, and its args pattern anchored whole. Changing the
// prompt or the allowlist without the other takes the record off the verbatim route, and this
// test reads the allowlist itself, so it fails either way.
func TestTheStockoutChildsCommandIsTheOneTheWorkerReturnsVerbatim(t *testing.T) {
	const rel = "../../../agents/platform/skills/fleet-audit/scripts/verbatim-results.json"
	raw, err := os.ReadFile(rel)
	if err != nil {
		t.Fatal(err)
	}
	var allow struct {
		Commands []struct {
			Script, Flag, Prefix, Args string
		} `json:"commands"`
	}
	if err := json.Unmarshal(raw, &allow); err != nil {
		t.Fatalf("the shipped allowlist doesn't decode: %v", err)
	}
	var entries int
	for _, c := range allow.Commands {
		if c.Script != stockoutCollector {
			continue
		}
		entries++
		if c.Prefix != "FLEET_STOCKOUT_RECORD " {
			t.Errorf("the allowlist's stockout prefix is %q, the prompt names FLEET_STOCKOUT_RECORD", c.Prefix)
		}
		args := regexp.MustCompile(`^(?:` + c.Args + `)$`)
		for _, projectReads := range []bool{true, false} {
			filled := strings.NewReplacer("<project>", "p1", "<location>", "us-central1", "<cluster>", "c1").Replace(stockoutChildCommand(projectReads))
			fields := strings.Fields(filled)
			if len(fields) < 3 || fields[0] != "python3" || fields[1] != c.Script || !slices.Contains(fields[2:], c.Flag) || !args.MatchString(strings.Join(fields[2:], " ")) {
				t.Errorf("project reads %v: the child's command %q doesn't qualify under the allowlist's entry (flag %s, args %s)", projectReads, filled, c.Flag, c.Args)
			}
		}
	}
	if entries != 1 {
		t.Fatalf("the shipped allowlist has %d entries for %s, want 1", entries, stockoutCollector)
	}
}

// The stockout canary delegates a record per cluster, reads each project's reservations from
// exactly one child (the first it delegates there), merges the saved records once into the
// manifest, a missing one as /dev/null, and builds its document from that manifest.
func TestTheStockoutCanaryDelegatesRecordsAndMergesOnce(t *testing.T) {
	prompt := stockoutCanaryPrompt
	withReads, withoutReads := stockoutChildCommand(true), stockoutChildCommand(false)
	for _, part := range []string{
		"exactly `" + withReads + "` for the first cluster you delegate in its project",
		"exactly `" + withoutReads + "` for every other cluster",
		"In each project, the first cluster you delegate reads the project's reservations, and no other cluster of that project does.",
		"starting FLEET_STOCKOUT_RECORD, so never copy it into your reply",
		"each child's report has a line `Saved verbatim to <path>`",
		"Never copy a child's quoted text",
		"--scope-projects <every in-scope cluster's project, comma-separated> --merge-records <project>/<location>/<cluster>=<that child's saved path> ... > " + stockoutManifestFile + "`",
		"name an empty file, `/dev/null`, for it",
		"Run that merge once",
		"never edit a saved file or run the merge again",
	} {
		if !strings.Contains(prompt, part) {
			t.Errorf("the stockout canary's prompt doesn't say %q", part)
		}
	}
	// Exactly one form carries --project-reads, and the merge carries none of the child's flags.
	if strings.Count(prompt, "--project-reads") != 1 || strings.Contains(withoutReads, "--project-reads") || !strings.Contains(withReads, " --project-reads ") {
		t.Errorf("the stockout canary's prompt names --project-reads %d times, want once, on the first child's form", strings.Count(prompt, "--project-reads"))
	}
	// The whole merge command, from its python3 to its closing backtick, so a refused flag
	// anywhere in it, before --merge-records too, is seen.
	start := "`python3 " + stockoutCollector + " --scope-projects"
	at := strings.Index(prompt, start)
	if at < 0 {
		t.Fatalf("the stockout canary's prompt has no merge command starting %q", start)
	}
	merge := prompt[at+1:]
	merge = merge[:strings.Index(merge, "`")]
	if !strings.Contains(merge, " --merge-records ") {
		t.Fatalf("the stockout canary's merge command %q has no --merge-records", merge)
	}
	for _, refused := range []string{"--project ", "--config-connector", "--primary-region"} {
		if strings.Contains(merge, refused) {
			t.Errorf("the stockout merge %q passes %s, which the collector refuses with --merge-records", merge, refused)
		}
	}
	assertTheRecordRoute(t, "stockout", prompt, stockoutAudit, "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>")
	if m, a := strings.Index(prompt, "--merge-records"), strings.Index(prompt, "`assemble "); m < 0 || a < m {
		t.Error("the stockout canary's prompt doesn't put assemble after the merge")
	}
	if len(prompt) > 16384 {
		t.Errorf("the stockout canary's prompt is %d characters, over the AgentSchedule prompt's 16384", len(prompt))
	}
}

func TestTheCollectorCanariesRunTheRecordRoute(t *testing.T) {
	for audit, prompt := range map[string]string{"compliance-audit": complianceAuditCanaryPrompt, "ai-security-audit": aiSecurityAuditCanaryPrompt, "obtainability-audit": obtainabilityAuditCanaryPrompt} {
		for _, part := range []string{
			"/opt/kube-agents/scripts/fleet-audit/collect.py " + audit + " --project <project> --cluster <location>/<cluster> --scope-projects <project> --out /tmp/fleet-audit-manifest.json`",
			"then, as its own command, exactly `python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py record --audit " + audit + " --file /tmp/fleet-audit-record.json --from-manifest /tmp/fleet-audit-manifest.json --cluster <project>/<location>/<cluster> --seal`",
			"the worker returns the record that command prints, so never copy it into your reply",
			"each child's report has a line `Saved verbatim to <path>`",
			"Never copy a child's quoted text",
			"gets its pair with nothing after the `=`",
			"never edit a saved file or run `assemble` again",
		} {
			if !strings.Contains(prompt, part) {
				t.Errorf("the %s canary's prompt doesn't say %q", audit, part)
			}
		}
		assertTheRecordRoute(t, audit, prompt, audit, "--record-file <project>/<location>/<cluster>=<that child's saved path> ...", collectorRecordWaiver)
	}
}

// With its checkout on, a record-route parent clones the GitOps repository before `assemble` and
// passes the checkout to it (#10462), so its manual fixes carry where they belong. No canary turns
// it on yet: the broker's scheduled reads table lists no canary's schedule, and a refused
// clone is a blocked request on every run (complianceAuditCanaryClones).
func TestARecordRouteParentWithItsCheckoutAssemblesWithIt(t *testing.T) {
	prompt := collectorChildRecordSteps("compliance-audit", true)
	for _, part := range []string{
		"run the skill's `audit_report.py workspace --audit compliance-audit` once, as its own command",
		"If it prints a path, that is the checkout path",
		"if it prints a `no candidate will carry a declaration` line, or anything else, leave `--workspace` out of `assemble`",
		"A `no candidate will carry a declaration` line from `assemble` itself only means some findings get no location note: never run `assemble` again for it",
	} {
		if !strings.Contains(prompt, part) {
			t.Errorf("the record route with a checkout doesn't say %q", part)
		}
	}
	assertTheRecordRoute(t, "compliance-audit with a checkout", prompt, "compliance-audit",
		"--record-file <project>/<location>/<cluster>=<that child's saved path> ... --workspace <the checkout path>", collectorRecordWaiver)
	if w, a := strings.Index(prompt, "audit_report.py workspace"), strings.Index(prompt, "`assemble --audit"); w < 0 || a < w {
		t.Error("the record route with a checkout doesn't run workspace before assemble")
	}
	for name, canary := range map[string]string{"compliance": complianceAuditCanaryPrompt, "obtainability": obtainabilityAuditCanaryPrompt, "AI security": aiSecurityAuditCanaryPrompt} {
		if strings.Contains(canary, "workspace") {
			t.Errorf("the %s canary's prompt asks for a checkout, but the scheduled reads table doesn't list its schedule", name)
		}
	}
}

// With the schedule reconciler off (A2A_AGENT_SCHEDULES=false; it's on by default), the shipped
// table renders nothing.
func TestTheShippedTableRendersNothingWithSchedulesOff(t *testing.T) {
	t.Setenv(AgentSchedulesEnvVar, "false")
	r := &PlatformAgentReconciler{}
	if rows := r.builtinScheduleRows(builtinTestAgent()); len(rows) != 0 {
		t.Errorf("with schedules off, rows %v", builtinScheduleNames(rows))
	}
	t.Setenv(AgentSchedulesEnvVar, "true")
	if names := builtinScheduleNames(r.builtinScheduleRows(builtinTestAgent())); !slices.Contains(names, "compliance-audit-canary") {
		t.Errorf("with schedules on, rows %v, want compliance-audit-canary among them", names)
	}
}

// A profile worker has no fleet_scope tool and mounts no scope file, so every collector command a
// built-in prompt gives it names the projects itself (--scope-projects): a collector handed no
// scope flags on a worker whose pod says the install declares a scope refuses to run. The drift
// vote reads only its children's records and sweeps nothing, so it takes none.
func TestEveryBuiltinCollectorCommandNamesItsProjects(t *testing.T) {
	command := regexp.MustCompile("`python3 (/opt/kube-agents/scripts/fleet-audit/[a-z_]+\\.py)([^`]*)`")
	for name, prompt := range map[string]string{"drift": fleetDriftCanaryPrompt, "retrospective": upgradeRetroCanaryPrompt, "security-patch": securityPatchCanaryPrompt, "stockout": stockoutCanaryPrompt} {
		if strings.Contains(prompt, "fleet_scope") || strings.Contains(prompt, "collector_args") {
			t.Errorf("the %s canary's prompt names the fleet_scope tool, which a profile worker doesn't have", name)
		}
		found := command.FindAllStringSubmatch(prompt, -1)
		if len(found) == 0 {
			t.Errorf("the %s canary's prompt gives no collector command", name)
		}
		for _, m := range found {
			// The security-patch order reads only the scratch's served-order files.
			if strings.Contains(m[2], "--vote-records") || strings.Contains(m[2], "--delegation-order") {
				continue
			}
			if !strings.Contains(m[2], "--scope-projects ") {
				t.Errorf("the %s canary's command %q names no --scope-projects", name, m[0])
			}
		}
	}
}

// An operator role that can't read AgentProfiles renders no built-in and fails nothing.
func TestABuiltinIsNotRenderedWhenProfilesAreUnreadable(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary = true })
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
				return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentprofiles"}, key.Name, errors.New("no get"))
			}
			return cl.Get(ctx, key, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }}
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatalf("unreadable profiles failed the reconcile: %v", err)
	}
	var list agentv1alpha1.AgentScheduleList
	if err := c.List(context.Background(), &list, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(list.Items) != 0 {
		t.Errorf("with profiles unreadable, schedules %v were rendered", list.Items)
	}
}

// With the role's AgentProfile read off (the controller skipped that watch), no read is made at
// all: a cached read would start an informer that never syncs.
func TestABuiltinIsNotRenderedAndNothingIsReadWhenProfilesAreMarkedUnreadable(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary = true })
	profile := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit", Namespace: agent.Namespace}}
	reads := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
				reads++
			}
			return cl.Get(ctx, key, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), agentProfilesUnreadable: true,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }}
	if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if reads != 0 {
		t.Errorf("%d AgentProfile reads with profiles marked unreadable, want none", reads)
	}
	var list agentv1alpha1.AgentScheduleList
	if err := c.List(context.Background(), &list, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(list.Items) != 0 {
		t.Errorf("schedules %v rendered with profiles marked unreadable", list.Items)
	}
}

// builtinTestProfile is the fleet-audit AgentProfile builtinTestRow's rows run on, for a test
// that builds its own client: a row renders only where its profile is installed.
func builtinTestProfile(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentProfile {
	return &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit", Namespace: agent.Namespace}}
}

// A row that stores its report is rendered with the stored-report annotation, and one that
// doesn't carries none.
func TestAStoredReportRowCarriesTheAnnotation(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{
		builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary, r.StoredReport = true, true }),
		builtinTestRow("onboarding", nil),
	})
	g.pass(t)
	s, ok := g.get(t, "compliance-audit-canary")
	if !ok || s.Annotations[builtinStoredReportAnnotation] != builtinStoredReportRequired {
		t.Fatalf("annotations = %v, want %s=%s", s.Annotations, builtinStoredReportAnnotation, builtinStoredReportRequired)
	}
	o, ok := g.get(t, "onboarding")
	if !ok {
		t.Fatal("the plain row wasn't created")
	}
	if _, has := o.Annotations[builtinStoredReportAnnotation]; has {
		t.Fatalf("a row that stores no report carries %s: %v", builtinStoredReportAnnotation, o.Annotations)
	}
}

// The operator reasserts the stored-report annotation as it does the rest of a row: removed or
// changed by hand it comes back on the next pass, and set by hand on a row that stores no
// report it is taken off. Other annotations (run-now) are left alone.
func TestTheStoredReportAnnotationIsPutBack(t *testing.T) {
	agent := builtinTestAgent()
	g := newBuiltinRig(t, agent, []builtinSchedule{
		builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary, r.StoredReport = true, true }),
		builtinTestRow("onboarding", nil),
	})
	g.pass(t)
	for name, edit := range map[string]func(map[string]string){
		"compliance-audit-canary": func(a map[string]string) { delete(a, builtinStoredReportAnnotation) },
		"onboarding":              func(a map[string]string) { a[builtinStoredReportAnnotation] = builtinStoredReportRequired },
	} {
		s, _ := g.get(t, name)
		if s.Annotations == nil {
			s.Annotations = map[string]string{}
		}
		edit(s.Annotations)
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
		if err := g.c.Update(context.Background(), s); err != nil {
			t.Fatal(err)
		}
	}
	g.pass(t)
	s, _ := g.get(t, "compliance-audit-canary")
	if s.Annotations[builtinStoredReportAnnotation] != builtinStoredReportRequired || s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != "tok-1" {
		t.Fatalf("canary annotations = %v, want the stored-report mark back and run-now kept", s.Annotations)
	}
	o, _ := g.get(t, "onboarding")
	if _, has := o.Annotations[builtinStoredReportAnnotation]; has || o.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != "tok-1" {
		t.Fatalf("plain row annotations = %v, want no stored-report mark and run-now kept", o.Annotations)
	}
}

// A row already carrying its annotations is not rewritten on every pass.
func TestAStoredReportRowIsNotRewrittenOncePut(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinTestRow("compliance-audit-canary", func(r *builtinSchedule) { r.Canary, r.StoredReport = true, true })
	updates := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent,
		&agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit", Namespace: builtinTestNS}}).
		WithInterceptorFuncs(interceptor.Funcs{
			Update: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if _, ok := obj.(*agentv1alpha1.AgentSchedule); ok {
					updates++
				}
				return cl.Update(ctx, obj, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return []builtinSchedule{row} }}
	for range 3 {
		if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
	}
	if updates != 0 {
		t.Fatalf("a schedule matching its row was rewritten %d times", updates)
	}
}

// With the shipped table and none of its profiles (each is off by default), no built-in renders,
// and a row renders once its own profile is installed and not before.
func TestNoShippedBuiltinRendersWithoutItsProfile(t *testing.T) {
	// The gated canaries also need what their pins check (TestSARoleWatchRendersOnAPinnedProfile,
	// TestTheGCECanaryRendersOnAPinnedProjectProfile).
	withHelpersImageRepositories(t)
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), BuiltinSchedules: builtinSchedules, OperatorNamespace: builtinTestNS}
	rendered := func() map[string]bool {
		t.Helper()
		if _, _, err := r.reconcileBuiltinSchedules(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
		var list agentv1alpha1.AgentScheduleList
		if err := c.List(context.Background(), &list, client.InNamespace(agent.Namespace)); err != nil {
			t.Fatal(err)
		}
		names := map[string]bool{}
		for _, s := range list.Items {
			names[s.Name] = true
		}
		return names
	}
	if got := rendered(); len(got) != 0 {
		t.Fatalf("with no profiles, schedules %v were rendered", got)
	}
	var profiles []string
	for _, row := range builtinSchedules(agent) {
		if !slices.Contains(profiles, row.Spec.ProfileRef.Name) {
			profiles = append(profiles, row.Spec.ProfileRef.Name)
		}
	}
	if len(profiles) < 2 {
		t.Fatalf("the shipped table runs on profiles %v; this test means to install them one at a time", profiles)
	}
	installed := map[string]bool{}
	for _, name := range profiles {
		profile := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}}
		if name == helpersProfileName {
			profile = passingHelpersProfile(agent.Namespace)
		}
		if name == fleetAuditProjectProfileName {
			profile = passingFleetAuditProjectProfile(agent.Namespace)
		}
		if err := c.Create(context.Background(), profile); err != nil {
			t.Fatal(err)
		}
		installed[name] = true
		got := rendered()
		for _, row := range builtinSchedules(agent) {
			if want := installed[row.Spec.ProfileRef.Name]; got[row.Name] != want {
				t.Errorf("with profiles %v installed, %s (on %s) rendered: %v, want %v", installed, row.Name, row.Spec.ProfileRef.Name, got[row.Name], want)
			}
		}
	}
}

// Every fleet-audit canary says what each cluster task's text is, so the fleet-audit persona,
// which adds the item route's record steps only to a request that doesn't
// (TestTheFleetAuditPersonaGivesChildrenTheRecordStepsOnlyWhenTheRequestDoesNot in
// a2a/lib/persona/coreagent), sends a canary's child one route, never two.
func TestEveryFleetAuditCanaryGivesEachClusterTasksText(t *testing.T) {
	seen := 0
	for _, row := range builtinSchedules(builtinTestAgent()) {
		if row.Spec.ProfileRef.Name != fleetAuditProfileName {
			continue
		}
		seen++
		// The onboarding canary's prompt takes the record route with #10424 (its children's
		// CLUSTER_INVENTORY_RECORD steps); until then it is a shadow run that stores no report.
		if row.Name == onboardingCanaryName {
			continue
		}
		if !strings.Contains(row.Spec.Prompt, "cluster task's text: ") {
			t.Errorf("%s's prompt doesn't say what each cluster task's text is, so the persona would add its own record steps", row.Name)
		}
	}
	if seen == 0 {
		t.Fatal("no built-in schedule runs on the fleet-audit profile")
	}
}

// The GCE compute canary's prompt names its audit id, the collector the worker image carries,
// one project by --project-id with the matching --scope-projects, and the finish it ends with,
// on that manifest: everything the fleet-audit-project persona takes from the request.
func TestTheGCEComputeCanaryNamesItsCollectorForOneProject(t *testing.T) {
	for _, part := range []string{
		"(audit id gce-compute-fleet-audit)",
		"python3 /opt/kube-agents/scripts/fleet-audit/compute_fleet_audit.py --project-id <your project> --scope-projects <your project>",
		"--output /tmp/manifest-gce-compute-fleet-audit.json",
		"`audit_report.py finish --audit gce-compute-fleet-audit --findings-file <your findings document> --manifest-file /tmp/manifest-gce-compute-fleet-audit.json --store-only`",
	} {
		if !strings.Contains(gceComputeFleetAuditCanaryPrompt, part) {
			t.Errorf("the GCE compute canary's prompt doesn't name %q", part)
		}
	}
	for _, banned := range []string{"delegate", "cluster task", "kubectl"} {
		if strings.Contains(gceComputeFleetAuditCanaryPrompt, banned) {
			t.Errorf("the GCE compute canary's prompt says %q, which a project task has no use for", banned)
		}
	}
}

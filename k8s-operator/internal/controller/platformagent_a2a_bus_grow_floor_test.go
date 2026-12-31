package controller

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// growFloorRig is a provisioned bus of servers servers, each answering /varz
// at version, its PlatformAgent asking for want servers, on an operator with
// its own image and its own NATS pin.
func growFloorRig(t *testing.T, servers, want int, version string) *busWalkRig {
	t.Helper()
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	t.Setenv(a2aNATSImageEnvVar, "")
	t.Setenv(a2aNATSHopImagesEnvVar, "")
	rig := newBusWalkRig(t, servers, version)
	agent := rig.agent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{BusReplicas: ptr.To(want)}}
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.poller.r.Recorder = record.NewFakeRecorder(16)
	return rig
}

// resolve runs one pass of the server count's resolution on the stored CR
// and returns the CR as the pass left it, with the hold's message.
func (rig *busWalkRig) resolve() (*agentv1alpha1.PlatformAgent, string) {
	rig.t.Helper()
	agent := rig.agent()
	held, err := rig.poller.r.resolveA2ABusReplicasHeld(context.Background(), agent)
	if err != nil {
		rig.t.Fatal(err)
	}
	return agent, held
}

func (rig *busWalkRig) events() []string {
	var out []string
	rec := rig.poller.r.Recorder.(*record.FakeRecorder)
	for {
		select {
		case e := <-rec.Events:
			out = append(out, e)
		default:
			return out
		}
	}
}

// A one-to-three change starts only on servers at 2.12.8 or later, where a
// raise after a restore can't crash them (nats-server 44b6d0b730). Below
// it the start is held, and the message names the server and its version,
// the floor, and the ways out, with a Warning Event of the same reason.
func TestAOneToThreeChangeWaitsForEveryServerAtTheGrowFloor(t *testing.T) {
	for _, c := range []struct {
		version string
		held    bool
	}{
		{"2.10.29", true},
		{"2.11.17", true},
		{"2.12.7", true},
		{"2.12.8", false},
		{"2.12.15", false},
		{"2.14.11", false},
	} {
		t.Run(c.version, func(t *testing.T) {
			rig := growFloorRig(t, 1, 3, c.version)
			agent, held := rig.resolve()
			if !c.held {
				if held != "" {
					t.Fatalf("held at %s: %q", c.version, held)
				}
				if run := agent.Status.BusMigration; run == nil || busMigrationLeg(run.Leg) != busMigrationGrow {
					t.Fatalf("no one-to-three run started at %s: %+v", c.version, run)
				}
				if ev := rig.events(); len(ev) != 0 {
					t.Errorf("events %v for a run that started", ev)
				}
				return
			}
			if agent.Status.BusMigration != nil {
				t.Fatalf("a one-to-three run started at %s: %+v", c.version, agent.Status.BusMigration)
			}
			if stored := rig.agent().Status.BusMigration; stored != nil {
				t.Fatalf("a run was persisted at %s: %+v", c.version, stored)
			}
			if agent.Status.BusReplicas != 1 {
				t.Errorf("status.busReplicas %d while held, want 1", agent.Status.BusReplicas)
			}
			for _, want := range []string{
				"asks for 3 NATS servers and the bus runs 1",
				"test-agent-a2a-nats-0 runs NATS server " + c.version,
				"before 2.12.8 can crash", "fixed upstream in 2.12.8",
				"walk the bus to its own NATS version", "pin a NATS image at 2.12.8 or later",
			} {
				if !strings.Contains(held, want) {
					t.Errorf("message %q lacks %q", held, want)
				}
			}
			if len(held) > maxConditionMessageBytesForTest {
				t.Errorf("message is %d bytes, over the condition message cap", len(held))
			}
			ev := rig.events()
			if len(ev) != 1 || !strings.HasPrefix(ev[0], corev1.EventTypeWarning+" "+a2aBusGrowHeldReason+" ") || !strings.Contains(ev[0], c.version) {
				t.Fatalf("events %v, want one Warning %s naming %s", ev, a2aBusGrowHeldReason, c.version)
			}
		})
	}
}

// maxConditionMessageBytesForTest is the CRD schema's cap on a condition
// message.
const maxConditionMessageBytesForTest = 32768

// The read of three servers: the oldest that answered decides, and a server
// that is down, doesn't answer, or reports no full version holds the start,
// named, since it may run anything.
func TestTheGrowFloorReadsEveryServer(t *testing.T) {
	const n0, n1, n2 = "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2"
	for _, c := range []struct {
		name     string
		versions map[string]string
		fail     string // a server whose /varz read fails
		down     string // a server with no running pod
		want     []string
	}{
		{name: "all at the floor", versions: map[string]string{n0: "2.12.8", n1: "2.12.8", n2: "2.12.8"}},
		{name: "mixed above the floor", versions: map[string]string{n0: "2.12.15", n1: "2.14.11", n2: "2.12.8"}},
		{name: "one of three old", versions: map[string]string{n0: "2.14.11", n1: "2.11.17", n2: "2.14.11"},
			want: []string{n1 + " runs NATS server 2.11.17"}},
		{name: "two at the oldest", versions: map[string]string{n0: "2.12.7", n1: "2.14.11", n2: "2.12.7"},
			want: []string{n0 + ", " + n2 + " run NATS server 2.12.7"}},
		{name: "one doesn't answer", versions: map[string]string{n0: "2.14.11", n1: "2.14.11", n2: "2.14.11"}, fail: n1,
			want: []string{"the NATS server version of " + n1 + " could not be read"}},
		{name: "one unparseable", versions: map[string]string{n0: "2.14.11", n1: "2.14.11", n2: "2.12.8-RC.1"},
			want: []string{"the NATS server version of " + n2 + " could not be read"}},
		{name: "one down", versions: map[string]string{n0: "2.14.11", n1: "2.14.11", n2: "2.14.11"}, down: n0,
			want: []string{"the NATS server version of " + n0 + " could not be read"}},
		{name: "old and unread", versions: map[string]string{n0: "2.11.17", n1: "2.14.11", n2: "2.14.11"}, fail: n2,
			want: []string{n0 + " runs NATS server 2.11.17", "the NATS server version of " + n2 + " could not be read"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			rig := growFloorRig(t, 3, 3, "")
			for pod, v := range c.versions {
				rig.version[pod] = v
			}
			if c.fail != "" {
				inner := rig.poller.r.busVarz
				rig.poller.r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
					if pod.Name == c.fail {
						return a2aBusVarz{}, errors.New("connection refused")
					}
					return inner(ctx, a, pod)
				}
			}
			if c.down != "" {
				pod := &corev1.Pod{}
				if err := rig.cl.Get(context.Background(), client.ObjectKey{Namespace: "test-ns", Name: c.down}, pod); err != nil {
					t.Fatal(err)
				}
				pod.Status.Phase = corev1.PodPending
				if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
					t.Fatal(err)
				}
			}
			got := a2aBusGrowRefusal(rig.poller.r.readA2ABusServers(context.Background(), rig.agent(), rig.sts()))
			if len(c.want) == 0 {
				if got != "" {
					t.Fatalf("refusal %q, want none", got)
				}
				return
			}
			for _, w := range c.want {
				if !strings.Contains(got, w) {
					t.Errorf("refusal %q lacks %q", got, w)
				}
			}
		})
	}
	t.Run("nothing listed", func(t *testing.T) {
		if got := a2aBusGrowRefusal(a2aBusServers{}); !strings.Contains(got, "no bus server could be listed") {
			t.Fatalf("refusal %q, want one saying no server could be listed", got)
		}
	})
}

// With no bus StatefulSet to read (its claims left behind decide the count),
// nothing says the servers are new enough, so the start waits.
func TestTheGrowFloorHoldsWithNoStatefulSetToRead(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	t.Setenv(a2aNATSImageEnvVar, "")
	m := newMigrationRig(t, busMigrationGrow, busMigrationFreezing, 1, time.Now().Add(time.Hour))
	m.agent.Status.BusMigration = nil
	setBusProvisionedCondition(m.agent, true, "provision-job", metav1.Now())
	if msg := m.r.a2aBusGrowRefusalForStart(context.Background(), m.agent, 1, 3, nil); !strings.Contains(msg, "no bus server could be listed") {
		t.Fatalf("refusal %q with no StatefulSet, want a hold", msg)
	}
}

// Three servers to one never reads the floor: the shrink lowers replicas,
// and the crash is on a raise.
func TestTheGrowFloorNeverHoldsAShrink(t *testing.T) {
	rig := growFloorRig(t, 3, 1, "2.11.17")
	agent, held := rig.resolve()
	if held != "" {
		t.Fatalf("a shrink is held: %q", held)
	}
	if run := agent.Status.BusMigration; run == nil || busMigrationLeg(run.Leg) != busMigrationShrink {
		t.Fatalf("no three-to-one run started on 2.11.17: %+v", run)
	}
}

// A run already under way is left to its phases, whatever the servers run;
// so is a Failed one waiting for a person.
func TestTheGrowFloorLeavesARunUnderWayAlone(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	t.Setenv(a2aNATSImageEnvVar, "")
	for _, phase := range []busMigrationPhase{busMigrationFreezing, busMigrationRestoring, busMigrationFailed} {
		t.Run(string(phase), func(t *testing.T) {
			m := newMigrationRig(t, busMigrationGrow, phase, 1, time.Now().Add(time.Hour))
			// Its server answers below the floor: a read would hold.
			busServersAnswerAt(t, m.cl, m.r, m.agent, "2.11.17")
			m.r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
				return a2aBusVarz{Name: pod.Name, Version: "2.11.17"}, nil
			}
			if refusal := a2aBusGrowRefusal(m.r.readA2ABusServers(context.Background(), m.agent, m.sts)); refusal == "" {
				t.Fatal("the rig's server reads at the floor; the case would prove nothing")
			}
			if msg := m.r.a2aBusGrowRefusalForStart(context.Background(), m.agent, 1, 3, m.sts); msg != "" {
				t.Fatalf("a run in %s is held: %q", phase, msg)
			}
			held, err := m.r.resolveA2ABusReplicasHeld(context.Background(), m.agent)
			if err != nil {
				t.Fatal(err)
			}
			if held != "" {
				t.Fatalf("a pass over a run in %s reports a hold: %q", phase, held)
			}
			if run := m.agent.Status.BusMigration; run == nil || run.RunID != "3-1" {
				t.Fatalf("the run in %s was replaced or dropped: %+v", phase, run)
			}
		})
	}
}

// The operator's own walk ends with every server on its pin, 2.14.11, before
// any migration starts; the floor never holds that bus.
func TestTheGrowFloorNeverHoldsTheDefaultWalk(t *testing.T) {
	rig := growFloorRig(t, 1, 3, "2.14.11")
	agent := rig.agent()
	agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.11")}
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.poller.r.busServersSettled.Store(agent.UID, true)
	if rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("the walk reads as under way at the operator's version")
	}
	got, held := rig.resolve()
	if held != "" {
		t.Fatalf("the default walk's bus is held: %q", held)
	}
	if got.Status.BusMigration == nil {
		t.Fatal("no run started on the operator's own version")
	}
}

// The hold clears once the servers reach the floor: the next pass starts
// the run, and the condition goes.
func TestTheGrowFloorReleasesOnceTheServersReachIt(t *testing.T) {
	rig := growFloorRig(t, 1, 3, "2.11.17")
	agent, held := rig.resolve()
	if held == "" || agent.Status.BusMigration != nil {
		t.Fatalf("not held at 2.11.17: %q %+v", held, agent.Status.BusMigration)
	}
	setA2ABusMigrationHeldCondition(agent, held, metav1.Now())
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.events()
	// The same hold again: no second Event.
	if _, again := rig.resolve(); again != held {
		t.Fatalf("message changed between identical passes: %q then %q", held, again)
	}
	if ev := rig.events(); len(ev) != 0 {
		t.Errorf("events %v for an unchanged hold, want none", ev)
	}
	rig.rolledTo("2.12.8")
	agent, held = rig.resolve()
	if held != "" || agent.Status.BusMigration == nil {
		t.Fatalf("still held at 2.12.8: %q %+v", held, agent.Status.BusMigration)
	}
	setA2ABusMigrationHeldCondition(agent, held, metav1.Now())
	if meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigrationHeldConditionType) != nil {
		t.Error("the condition stayed once the hold cleared")
	}
}

func (rig *busWalkRig) rolledTo(v string) {
	for pod := range rig.version {
		rig.version[pod] = v
	}
}

// The condition: True with its reason and the message while held, absent
// otherwise, and current only when it says exactly that.
func TestTheGrowFloorCondition(t *testing.T) {
	agent := a2aTestAgent()
	if !a2aBusMigrationHeldConditionCurrent(agent, "") {
		t.Fatal("no condition is not current for no hold")
	}
	msg := a2aBusGrowHeldMessage(3, 1, "test-agent-a2a-nats-0 runs NATS server 2.11.17")
	if a2aBusMigrationHeldConditionCurrent(agent, msg) {
		t.Fatal("no condition is current for a hold")
	}
	setA2ABusMigrationHeldCondition(agent, msg, metav1.Now())
	c := meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigrationHeldConditionType)
	if c == nil || c.Status != metav1.ConditionTrue || c.Reason != a2aBusGrowHeldReason || c.Message != msg {
		t.Fatalf("condition %+v", c)
	}
	if !a2aBusMigrationHeldConditionCurrent(agent, msg) || a2aBusMigrationHeldConditionCurrent(agent, msg+".") || a2aBusMigrationHeldConditionCurrent(agent, "") {
		t.Fatal("currency is wrong")
	}
	setA2ABusMigrationHeldCondition(agent, "", metav1.Now())
	if meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigrationHeldConditionType) != nil {
		t.Fatal("the condition stayed with no hold")
	}
}

// A held change comes back by the walk's poll: nothing watches the servers'
// versions.
func TestTheGrowFloorHoldRequeues(t *testing.T) {
	for _, c := range []struct {
		held        string
		walk, want  time.Duration
		description string
	}{
		{"held", 0, a2aBusWalkPoll, "a hold with no walk requeue"},
		{"held", time.Minute, a2aBusWalkPoll, "a hold sooner than a later walk read"},
		{"held", time.Second, time.Second, "a sooner walk read kept"},
		{"", 0, 0, "no hold, no requeue"},
	} {
		if got := a2aBusGrowHeldRequeue(c.held, c.walk); got != c.want {
			t.Errorf("%s: %s, want %s", c.description, got, c.want)
		}
	}
}

// The floor is the release that carries the upstream fix.
func TestTheGrowFloorIs2128(t *testing.T) {
	if a2aBusGrowFloor.String() != "2.12.8" {
		t.Fatalf("floor %s", a2aBusGrowFloor)
	}
}

// busServersAnswerAt gives the bus StatefulSet stored in cl, if any, a
// running pod for each of its replicas, controlled by it, and has r read
// each one's /varz at version: the servers the one-to-three floor reads before a run
// starts (a2aBusGrowRefusalForStart).
func busServersAnswerAt(t *testing.T, cl client.Client, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, version string) {
	t.Helper()
	ctx := context.Background()
	r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		return a2aBusVarz{Name: pod.Name, Version: version}, nil
	}
	sts := &appsv1.StatefulSet{}
	switch err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); {
	case apierrors.IsNotFound(err):
		return // no StatefulSet, so no servers
	case err != nil:
		t.Fatal(err)
	}
	n := int32(1)
	if sts.Spec.Replicas != nil {
		n = *sts.Spec.Replicas
	}
	for i := int32(0); i < n; i++ {
		pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
			Name: fmt.Sprintf("%s-%d", sts.Name, i), Namespace: agent.Namespace,
			Labels:          map[string]string{"app": a2aNATSName(agent)},
			OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(sts, appsv1.SchemeGroupVersion.WithKind("StatefulSet"))},
		}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: a2aNATSServerContainer, Image: "nats:" + version}}}}
		if err := cl.Create(ctx, pod); err != nil {
			t.Fatal(err)
		}
		pod.Status.Phase, pod.Status.PodIP = corev1.PodRunning, "10.0.0.1"
		if err := cl.Status().Update(ctx, pod); err != nil {
			t.Fatal(err)
		}
	}
}

// busServersAtThePin is busServersAnswerAt at the operator's own NATS pin.
func busServersAtThePin(t *testing.T, cl client.Client, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	v, ok := a2aBusImageVersion(defaultA2ANATSImage)
	if !ok {
		t.Fatalf("the NATS pin %s has no version", defaultA2ANATSImage)
	}
	busServersAnswerAt(t, cl, r, agent, v.String())
}

// withBusReplicas sets spec.harness.tuning.busReplicas, keeping the rest of
// the harness.
func withBusReplicas(n int) func(*agentv1alpha1.PlatformAgent) {
	return func(a *agentv1alpha1.PlatformAgent) {
		if a.Spec.Harness == nil {
			a.Spec.Harness = &agentv1alpha1.HarnessSpec{}
		}
		if a.Spec.Harness.Tuning == nil {
			a.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{}
		}
		a.Spec.Harness.Tuning.BusReplicas = ptr.To(n)
	}
}

// aProvisionedOneServerBus is a PlatformAgent whose bus was provisioned at
// one server, as a status a past pass wrote.
func aProvisionedOneServerBus(a *agentv1alpha1.PlatformAgent) {
	withBusReplicas(1)(a)
	a.Status.BusReplicas = 1
	meta.SetStatusCondition(&a.Status.Conditions, metav1.Condition{Type: busProvisionedConditionType, Status: metav1.ConditionTrue, Reason: "Provisioned"})
}

// Through a whole A2A pass: a one-server bus pinned at 2.11.17 and asked for
// three carries the hold in the pass's state, for the status writers'
// A2ABusMigrationHeld, and reads the servers again within a2aBusWalkPoll.
// The same bus asked for one carries neither.
func TestTheGrowFloorReachesThePassState(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	held := newGuardRigWith(t, guardImage211, recordJSON(t, "2.11.17"), guardImage211, aProvisionedOneServerBus, withBusReplicas(3))
	if held.state.busGrowHeld == "" || !strings.Contains(held.state.busGrowHeld, "runs NATS server 2.11.17") {
		t.Fatalf("pass state busGrowHeld = %q, want the hold naming 2.11.17", held.state.busGrowHeld)
	}
	if held.agent.Status.BusMigration != nil {
		t.Fatalf("a one-to-three run started on 2.11.17: %+v", held.agent.Status.BusMigration)
	}
	if rq := held.state.busWalkRequeue; rq <= 0 || rq > a2aBusWalkPoll {
		t.Fatalf("held pass requeues after %s, want within %s", rq, a2aBusWalkPoll)
	}
	if e := held.warned(a2aBusGrowHeldReason); !strings.Contains(e, "2.11.17") {
		t.Errorf("warning %q, want one naming 2.11.17", e)
	}

	steady := newGuardRigWith(t, guardImage211, recordJSON(t, "2.11.17"), guardImage211, aProvisionedOneServerBus, nil)
	if steady.state.busGrowHeld != "" {
		t.Fatalf("pass state busGrowHeld = %q on a bus asked for the count it runs", steady.state.busGrowHeld)
	}
}

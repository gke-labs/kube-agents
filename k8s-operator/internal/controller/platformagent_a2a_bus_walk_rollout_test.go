package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

// setBusRollout sets the bus StatefulSet's status: updated of its replicas
// on the new revision, all of them Ready, the new revision current only
// once every one is updated.
func setBusRollout(t *testing.T, cl client.Client, key client.ObjectKey, updated int32) {
	t.Helper()
	sts := &appsv1.StatefulSet{}
	if err := cl.Get(context.Background(), key, sts); err != nil {
		t.Fatal(err)
	}
	n := int32(1)
	if sts.Spec.Replicas != nil {
		n = *sts.Spec.Replicas
	}
	sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: n, ReadyReplicas: n, UpdatedReplicas: updated,
		CurrentRevision: "rev-old", UpdateRevision: "rev-new"}
	if updated == n {
		sts.Status.CurrentRevision = "rev-new"
	}
	if err := cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
}

// #8986: once the record reaches the operator's version, a roll still in
// flight (the walk's last one, seen by an operator that restarted during
// it, with no walk progress in memory) holds a busReplicas migration until
// it finishes, and the Event says why.
func TestABusReplicasChangeWaitsForTheBusRollToFinish(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	t.Setenv(a2aNATSImageEnvVar, "")
	m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
	setBusProvisionedCondition(m.agent, true, "provision-job", metav1.Now())
	recorder := record.NewFakeRecorder(16)
	m.r.Recorder = recorder
	m.agent.Status.BusMigration = nil
	m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
	// A read found every server on the record; the StatefulSet still rolls.
	m.r.busServersSettled.Store(m.agent.UID, true)
	setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 1)
	if err := m.r.resolveA2ABusReplicas(context.Background(), m.agent); err != nil {
		t.Fatal(err)
	}
	if run := m.agent.Status.BusMigration; run != nil {
		t.Fatalf("a migration started with the bus roll in flight: %+v", run)
	}
	select {
	case e := <-recorder.Events:
		if !strings.Contains(e, "test-agent-a2a-nats") || !strings.Contains(e, "1 of 3 updated") {
			t.Errorf("event %q, want one naming the bus StatefulSet and its roll (1 of 3 updated)", e)
		}
	default:
		t.Error("no Event for the waiting migration")
	}
	setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 3)
	if err := m.r.resolveA2ABusReplicas(context.Background(), m.agent); err != nil {
		t.Fatal(err)
	}
	if m.agent.Status.BusMigration == nil {
		t.Error("no migration started once the roll finished")
	}
}

// #8986: a roll in flight on a settled bus (every server read on the
// record, the StatefulSet's template changed) doesn't let a bus reshape
// start; the refusal names the StatefulSet and its roll. Servers behind the
// record are held earlier, as a walk under way.
func TestABusReshapeIsRefusedWhileTheBusRollIsInFlight(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	rig.reconcile()
	if rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("every server read on the record and the walk still reads as under way")
	}
	setBusRollout(t, rig.cl, client.ObjectKeyFromObject(rig.sts()), 1)
	agent := rig.agent()
	setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
	refusal, kind, answered := rig.poller.r.busReshapeRefusal(context.Background(), agent, "n1")
	if answered || !strings.Contains(refusal, "test-agent-a2a-nats") || !strings.Contains(refusal, "1 of 3 updated") {
		t.Fatalf("refusal %q kind %q answered %v; want a refusal naming the bus StatefulSet and its roll (1 of 3 updated)", refusal, kind, answered)
	}
}

// #8986: a roll stuck on a server that took the new revision and never went
// Ready keeps holding, because the StatefulSet controller advances
// currentRevision only once every replica is updated and Ready
// (completeRollingUpdate, kubernetes pkg/controller/statefulset). A server
// that isn't Ready on a settled revision doesn't hold: a three-to-one shrink
// is how a person brings down a bus that can't schedule its third server.
func TestAStuckBusRollHoldsAndAnUnreadyServerOnASettledBusDoesnt(t *testing.T) {
	t.Setenv(a2aNATSImageEnvVar, "")
	m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
	m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
	key := client.ObjectKeyFromObject(m.sts)
	for _, c := range []struct {
		name            string
		current, update string
		updated, ready  int32
		observedBehind  bool
		wantHeld        bool
	}{
		{"stuck: every server updated, one never Ready", "rev-old", "rev-new", 3, 2, false, true},
		{"settled: one server not Ready", "rev-new", "rev-new", 3, 2, false, false},
		{"no revisions reported, one server not updated", "", "", 2, 3, false, true},
		// A pod left Terminating on a lost node, or missing, isn't counted as
		// updated; on a settled revision that is no roll, and a shrink is how
		// a person brings the bus down.
		{"settled: one server terminating or missing", "rev-new", "rev-new", 2, 2, false, false},
		{"settled: two servers terminating or missing", "rev-new", "rev-new", 1, 1, false, false},
		{"spec not yet observed, all else settled", "rev-new", "rev-new", 3, 3, true, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			sts := &appsv1.StatefulSet{}
			if err := m.cl.Get(context.Background(), key, sts); err != nil {
				t.Fatal(err)
			}
			observed := sts.Generation
			if c.observedBehind {
				observed--
			}
			sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: observed, Replicas: 3, ReadyReplicas: c.ready, UpdatedReplicas: c.updated,
				CurrentRevision: c.current, UpdateRevision: c.update}
			if err := m.cl.Status().Update(context.Background(), sts); err != nil {
				t.Fatal(err)
			}
			msg, _ := m.r.a2aBusRollInFlight(context.Background(), m.agent)
			if (msg != "") != c.wantHeld {
				t.Fatalf("roll in flight %q, want held %v", msg, c.wantHeld)
			}
			if c.current != c.update && c.wantHeld && (!strings.Contains(msg, "3 of 3 updated, 2 ready") || !strings.Contains(msg, "every server on the new revision is Ready")) {
				t.Errorf("message %q, want the counts (3 of 3 updated, 2 ready) and what the roll waits for", msg)
			}
		})
	}
}

// A pinned bus isn't walked, so its rolls don't hold a busReplicas change;
// and a change that wouldn't start a run (a Failed run waits for a person)
// gets no Event about the roll.
func TestTheRollHoldIsOnlyForAWalkedBusAndAStartableRun(t *testing.T) {
	t.Run("pinned", func(t *testing.T) {
		t.Setenv(a2aNATSImageEnvVar, busWalkImage21215)
		m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
		m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.12.15")}
		setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 1)
		if msg, _ := m.r.a2aBusRollInFlight(context.Background(), m.agent); msg != "" {
			t.Fatalf("a pinned bus is held: %q", msg)
		}
	})
	t.Run("failed run", func(t *testing.T) {
		t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
		t.Setenv(a2aNATSImageEnvVar, "")
		m := newMigrationRig(t, busMigrationShrink, busMigrationFailed, 3, time.Now().Add(time.Hour))
		setBusProvisionedCondition(m.agent, true, "provision-job", metav1.Now())
		recorder := record.NewFakeRecorder(16)
		m.r.Recorder = recorder
		m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
		setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 1)
		if msg, _ := m.r.a2aBusRollInFlightForStart(context.Background(), m.agent, 3, 1); msg != "" {
			t.Fatalf("a change that wouldn't start a run waits on the roll: %q", msg)
		}
	})
}

// The roll hold's other edges: no record is no walked bus; a change that
// asks for the count the bus runs gets no wait; a roll is noted once; and a
// StatefulSet that can't be read holds.
func TestTheRollHoldsEdges(t *testing.T) {
	t.Setenv(a2aNATSImageEnvVar, "")
	t.Run("no record", func(t *testing.T) {
		m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
		setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 1)
		if msg, _ := m.r.a2aBusRollInFlight(context.Background(), m.agent); msg != "" {
			t.Fatalf("a bus with no record is held: %q", msg)
		}
	})
	t.Run("no change asked", func(t *testing.T) {
		m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
		m.agent.Status.BusMigration = nil
		m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
		setBusRollout(t, m.cl, client.ObjectKeyFromObject(m.sts), 1)
		if msg, _ := m.r.a2aBusRollInFlightForStart(context.Background(), m.agent, 3, 3); msg != "" {
			t.Fatalf("a change to the count the bus runs waits on the roll: %q", msg)
		}
	})
	t.Run("noted once per roll", func(t *testing.T) {
		m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
		recorder := record.NewFakeRecorder(16)
		m.r.Recorder = recorder
		m.r.noteBusMigrationWaitsForRoll(m.agent, 1, 3, "waiting", "5/rev-new")
		m.r.noteBusMigrationWaitsForRoll(m.agent, 1, 3, "waiting", "5/rev-new")
		if n := len(recorder.Events); n != 1 {
			t.Fatalf("%d Events for one roll, want 1", n)
		}
	})
	t.Run("unreadable StatefulSet", func(t *testing.T) {
		m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
		m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
		m.r.Client = interceptor.NewClient(m.cl.(client.WithWatch), interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*appsv1.StatefulSet); ok {
				return errors.New("the API server is unavailable")
			}
			return cl.Get(ctx, key, obj, opts...)
		}})
		if msg, _ := m.r.a2aBusRollInFlight(context.Background(), m.agent); !strings.Contains(msg, "to be read") {
			t.Fatalf("an unreadable StatefulSet: %q, want held until it is read", msg)
		}
	})
}

// A roll reverted to the current revision (kubectl rollout undo, or the
// guard's repair back to the recorded image) reuses that revision, so the
// StatefulSet reads current == update while pods on the abandoned revision
// still roll back: a pod that isn't terminating and isn't on the update
// revision is a roll in flight. A pod that is missing, or terminating, on a
// settled revision isn't.
func TestARollRevertedToTheCurrentRevisionStillHolds(t *testing.T) {
	setPodRevision := func(t *testing.T, rig *walkRig, name, rev string) {
		t.Helper()
		pod := &corev1.Pod{}
		if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: name}, pod); err != nil {
			t.Fatal(err)
		}
		if pod.Labels == nil {
			pod.Labels = map[string]string{}
		}
		pod.Labels[appsv1.ControllerRevisionHashLabelKey] = rev
		if err := rig.cl.Update(context.Background(), pod); err != nil {
			t.Fatal(err)
		}
	}
	setStatus := func(t *testing.T, rig *walkRig, updated int32) {
		t.Helper()
		sts := rig.sts()
		sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: 3, ReadyReplicas: 3, UpdatedReplicas: updated,
			CurrentRevision: "rev-a", UpdateRevision: "rev-a"}
		if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
			t.Fatal(err)
		}
	}
	t.Run("reverted mid-roll", func(t *testing.T) {
		rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
		setPodRevision(t, rig, "test-agent-a2a-nats-0", "rev-a")
		setPodRevision(t, rig, "test-agent-a2a-nats-1", "rev-b")
		setPodRevision(t, rig, "test-agent-a2a-nats-2", "rev-b")
		setStatus(t, rig, 1)
		if msg, _ := rig.poller.r.a2aBusRollInFlight(context.Background(), rig.agent()); !strings.Contains(msg, "1 of 3 updated") {
			t.Fatalf("pods on another revision than current == update: %q, want held", msg)
		}
	})
	t.Run("one pod missing on a settled revision", func(t *testing.T) {
		rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
		setPodRevision(t, rig, "test-agent-a2a-nats-0", "rev-a")
		setPodRevision(t, rig, "test-agent-a2a-nats-1", "rev-a")
		pod := &corev1.Pod{}
		if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
			t.Fatal(err)
		}
		if err := rig.cl.Delete(context.Background(), pod); err != nil {
			t.Fatal(err)
		}
		setStatus(t, rig, 2)
		if msg, _ := rig.poller.r.a2aBusRollInFlight(context.Background(), rig.agent()); msg != "" {
			t.Fatalf("a missing pod on a settled revision: %q, want not held", msg)
		}
	})
	t.Run("one pod terminating on a settled revision", func(t *testing.T) {
		rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
		setPodRevision(t, rig, "test-agent-a2a-nats-0", "rev-a")
		setPodRevision(t, rig, "test-agent-a2a-nats-1", "rev-a")
		setPodRevision(t, rig, "test-agent-a2a-nats-2", "rev-a")
		pod := &corev1.Pod{}
		if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
			t.Fatal(err)
		}
		pod.Finalizers = append(pod.Finalizers, "test/hold")
		pod.Labels[appsv1.ControllerRevisionHashLabelKey] = "rev-b"
		if err := rig.cl.Update(context.Background(), pod); err != nil {
			t.Fatal(err)
		}
		if err := rig.cl.Delete(context.Background(), pod); err != nil {
			t.Fatal(err)
		}
		setStatus(t, rig, 2)
		if msg, _ := rig.poller.r.a2aBusRollInFlight(context.Background(), rig.agent()); msg != "" {
			t.Fatalf("a terminating pod on a settled revision: %q, want not held", msg)
		}
	})
}

package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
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

// #8986: the record raised to the operator's version over servers still
// rolling forward one released line doesn't let a bus reshape start; the
// refusal names the StatefulSet and its roll.
func TestABusReshapeIsRefusedWhileTheBusRollIsInFlight(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	rig := newWalkRig(t, 3, "2.12.15", defaultA2ANATSImage, recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	rig.reconcile()
	if rig.record() != "2.14.10" {
		t.Fatalf("record %s, want it raised to 2.14.10", rig.record())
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
		wantHeld        bool
	}{
		{"stuck: every server updated, one never Ready", "rev-old", "rev-new", 3, 2, true},
		{"settled: one server not Ready", "rev-new", "rev-new", 3, 2, false},
		{"no revisions reported, one server not updated", "", "", 2, 3, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			sts := &appsv1.StatefulSet{}
			if err := m.cl.Get(context.Background(), key, sts); err != nil {
				t.Fatal(err)
			}
			sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: 3, ReadyReplicas: c.ready, UpdatedReplicas: c.updated,
				CurrentRevision: c.current, UpdateRevision: c.update}
			if err := m.cl.Status().Update(context.Background(), sts); err != nil {
				t.Fatal(err)
			}
			msg, _ := m.r.a2aBusRollInFlight(context.Background(), m.agent)
			if (msg != "") != c.wantHeld {
				t.Fatalf("roll in flight %q, want held %v", msg, c.wantHeld)
			}
			if c.updated == 3 && c.wantHeld && (!strings.Contains(msg, "3 of 3 updated, 2 ready") || !strings.Contains(msg, "every server on the new revision is Ready")) {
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

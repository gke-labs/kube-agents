package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// #8986: servers one released line behind a record the read raised to the
// operator's version, under the operator's image, are mid-roll, not Current:
// the condition says Stepping on every pass until every server runs it.
func TestServersBehindTheRecordAreReportedSteppingNotCurrent(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", defaultA2ANATSImage, recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	for pass := 1; pass <= 2; pass++ {
		g := rig.reconcile()
		if g.version.reason != a2aBusVersionReasonStepping || !strings.Contains(g.version.message, "2.12.15") || g.requeue != a2aBusWalkPoll {
			t.Fatalf("pass %d = %+v, record %s; want Stepping naming the servers on 2.12.15, looking again in %v", pass, g, rig.record(), a2aBusWalkPoll)
		}
	}
	rig.rolled("2.14.10")
	restartBusPod(t, rig, "test-agent-a2a-nats-0")
	if g := rig.reconcile(); g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("after the roll = %+v; want Current", g)
	}
}

// #8986: the walk counts as under way, holding a busReplicas change and a
// reshape, while the last read found a server behind the record, though
// the StatefulSet has settled (the mixed hold of #8951: the guard holds the
// StatefulSet, so it never rolls).
func TestTheWalkIsUnderWayWhileAServerIsBehindTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	rig.reconcile()
	setBusRollout(t, rig.cl, client.ObjectKeyFromObject(rig.sts()), 3)
	agent := rig.agent()
	if !rig.poller.r.a2aBusWalking(agent) {
		t.Fatalf("record %s, servers behind it: the walk reads as done", rig.record())
	}
	setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
	if _, kind, _ := rig.poller.r.busReshapeRefusal(context.Background(), agent, "n1"); kind != "walking" {
		t.Fatalf("reshape refusal kind %q, want walking", kind)
	}
	rig.rolled("2.14.10")
	restartBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("every server runs the record and the walk still reads as under way")
	}
}

// #8986: an operator that restarted (no memory of a read) counts the walk
// as under way until its first read of the servers settles it.
func TestAnOperatorRestartCountsTheWalkUnderWayUntilItReadsTheServers(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	setBusRollout(t, rig.cl, client.ObjectKeyFromObject(rig.sts()), 3)
	// A busReplicas change asked for and held for the first read.
	agent := rig.agent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{BusReplicas: ptr.To(1)}}
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	agent.Status.BusReplicas = 3
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if !rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("before any read the walk reads as done")
	}
	// The pass whose read settles the walk comes back soon, so a change
	// held for that read starts without waiting for an unrelated pass.
	if g := rig.reconcile(); g.requeue == 0 {
		t.Fatalf("the read that settled the walk = %+v; want a requeue", g)
	}
	if rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("a read found every server at the record and the walk still reads as under way")
	}
	if g := rig.reconcile(); g.requeue != 0 {
		t.Fatalf("a settled steady bus = %+v; want no requeue", g)
	}
}

// restartBusPod gives a bus pod a new start time, as a restarted pod has,
// so the next pass reads the servers again.
func restartBusPod(t *testing.T, rig *walkRig, name string) {
	t.Helper()
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: name}, pod); err != nil {
		t.Fatal(err)
	}
	now := metav1.Now()
	pod.Status.StartTime = &now
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
}

// At the operator's version, a busReplicas change held for the first read
// of the servers says so (not "from 2.14.10 to 2.14.10"), under a key of its
// own, and a run already under way gets no such Event.
func TestTheWaitForTheFirstReadIsNotedAsSuch(t *testing.T) {
	t.Setenv(a2aNATSImageEnvVar, "")
	m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
	m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.14.10")}
	recorder := record.NewFakeRecorder(16)
	m.r.Recorder = recorder
	m.r.noteBusMigrationWaitsForWalk(m.agent, 1, 3)
	if n := len(recorder.Events); n != 0 {
		t.Fatalf("%d Events with a run under way, want none", n)
	}
	m.agent.Status.BusMigration = nil
	m.r.noteBusMigrationWaitsForWalk(m.agent, 1, 3)
	select {
	case e := <-recorder.Events:
		if strings.Contains(e, "from 2.14.10 to 2.14.10") || !strings.Contains(e, "read") {
			t.Errorf("event %q, want one saying it waits for a read of the servers", e)
		}
	default:
		t.Fatal("no Event for the change held for the first read")
	}
	if _, seen := m.r.busWalkMigrationNoted.Load(string(m.agent.UID) + "/2.14.10"); seen {
		t.Error("the first-read note took the walk's own key for 2.14.10")
	}
}

// With nothing asked for that the walk holds, the read that settles it
// doesn't requeue: the pass keeps the pace the rest of the reconcile sets.
func TestTheFirstReadRequeuesOnlyWhenSomethingWaitsForIt(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	setBusRollout(t, rig.cl, client.ObjectKeyFromObject(rig.sts()), 3)
	if g := rig.reconcile(); g.requeue != 0 {
		t.Fatalf("the settling read with nothing waiting = %+v; want no requeue", g)
	}
}

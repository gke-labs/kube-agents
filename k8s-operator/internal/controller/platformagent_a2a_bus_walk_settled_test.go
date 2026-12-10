package controller

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// #8986: servers one released line behind a record the read raised to the
// operator's version, under the operator's image, are mid-roll, not Current:
// the condition says Stepping on every pass until every server runs it.
func TestServersBehindTheRecordAreReportedSteppingNotCurrent(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", defaultA2ANATSImage, recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	for pass := 1; pass <= 2; pass++ {
		g := rig.reconcile()
		if g.version.reason != a2aBusVersionReasonStepping || !strings.Contains(g.version.message, "2.12.15") {
			t.Fatalf("pass %d = %+v, record %s; want Stepping naming the servers on 2.12.15", pass, g, rig.record())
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
	if !rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("before any read the walk reads as done")
	}
	rig.reconcile()
	if rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatal("a read found every server at the record and the walk still reads as under way")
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

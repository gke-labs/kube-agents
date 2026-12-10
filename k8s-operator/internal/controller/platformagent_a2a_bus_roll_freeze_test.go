package controller

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

// restartFrozenBusPod gives a bus pod a new start time, as a restarted pod
// has, so the next pass reads the servers again.
func restartFrozenBusPod(t *testing.T, rig *walkRig, name string) {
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

// busRollPartition is the bus StatefulSet's rollingUpdate partition, 0 when
// unset.
func busRollPartition(t *testing.T, rig *walkRig) int32 {
	t.Helper()
	sts := rig.sts()
	if ru := sts.Spec.UpdateStrategy.RollingUpdate; ru != nil && ru.Partition != nil {
		return *ru.Partition
	}
	return 0
}

// #8688: a hold leaves the StatefulSet as it is, and a held spec image that
// would move a server more than a released line keeps rolling every pod onto
// it. The guard freezes the roll (partition = replicas) while it holds over
// such an image: a hand-set image two lines above the servers, of which one
// pod has already started on it.
func TestAHoldOverAHandSetImageTwoLinesUpFreezesTheRoll(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("guard = %+v; want the bus held", g)
	}
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the hold, want 3: the hand-set image keeps rolling servers on 2.12.15 onto 2.15.0", p)
	}
	// The hold says the roll is paused and how to move it on.
	g := rig.reconcile()
	if !strings.Contains(g.message, "partition") || !strings.Contains(g.message, "paused") {
		t.Fatalf("message %q; want it to say the roll is paused at the partition and how to go on", g.message)
	}
}

// #8688: the same with the operator's own image in the spec over servers two
// lines behind it (#8951's inputs): the hold doesn't apply, and the spec's own
// image would roll the 2.11 servers straight to 2.14.
func TestAHoldOverTheOperatorsImageTwoLinesUpFreezesTheRoll(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("guard = %+v; want the bus held", g)
	}
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the hold, want 3: the spec's 2.14.10 keeps rolling servers on 2.11.17", p)
	}
}

// A normal step isn't frozen: the walk's own roll proceeds.
func TestANormalStepIsNotFrozen(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	for i := 0; i < 6; i++ {
		rig.reconcile()
	}
	if p := busRollPartition(t, rig); p != 0 {
		t.Fatalf("partition %d on a walking bus, want 0", p)
	}
}

// #8688: the freeze is released once the hold clears: here the servers are
// brought forward and the hand-set image is safe for every one.
func TestTheFreezeIsReleasedOnceTheHoldClears(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the hold, want 3", p)
	}
	rig.rolled("2.15.0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 0 {
		t.Fatalf("partition %d once every server runs 2.15.0, want 0", p)
	}
}

// A hold whose spec image would roll no server isn't frozen: a record naming
// a version the bus never ran holds it, but every server already runs the
// StatefulSet's image, so the controller has nothing to roll.
func TestAHoldWhoseSpecImageRollsNoServerIsNotFrozen(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", busWalkImage21017, recJSON("2.11.20"))
	if g := rig.reconcile(); g.image != "" || g.message == "" {
		t.Fatalf("guard = %+v; want the record hold", g)
	}
	if p := busRollPartition(t, rig); p != 0 {
		t.Fatalf("partition %d on a hold whose spec image every server runs, want 0", p)
	}
}

// The state #9008 keeps open for a three-to-one shrink, a settled bus with a
// server that doesn't answer, isn't a hold and isn't frozen.
func TestASettledBusWithAServerDownIsNotFrozen(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	if g := rig.reconcile(); g.message != "" {
		t.Fatalf("guard = %+v; want no hold", g)
	}
	if p := busRollPartition(t, rig); p != 0 {
		t.Fatalf("partition %d with one server down on a settled bus, want 0", p)
	}
}

// A person moving servers forward by hand lowers the partition one step at
// a time; the freeze doesn't raise it back while the hold lasts. It only
// freezes a roll that isn't frozen (partition 0).
func TestAPartitionLoweredByHandIsLeftWhileHeld(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	rig.reconcile()
	sts := rig.sts()
	two := int32(2)
	sts.Spec.UpdateStrategy.RollingUpdate.Partition = &two
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-1")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d after a person lowered it to 2 during the hold, want 2", p)
	}
}

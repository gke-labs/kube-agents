package controller

import (
	"context"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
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

// #8688 review H1: a server that doesn't answer never releases a freeze: one
// answering on 2.11.17 would be rolled to 2.14.10 the moment it is released.
func TestAnUnreadServerDoesntReleaseTheFreeze(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	rig.reconcile()
	unreadBusServers(rig, "test-agent-a2a-nats-0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d with pod-1 answering 2.11.17 under a 2.14.10 spec, want the freeze kept at 3", p)
	}
}

// #8688 review M1: a frozen bus is read on every pass, so once the image is
// set back to a safe one the freeze is released, though the pass would
// otherwise count as steady.
func TestAFrozenBusIsReadUntilTheFreezeIsReleased(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.16.0-alpine", recJSON("2.14.10"))
	rig.version["test-agent-a2a-nats-2"] = "2.16.0"
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the hold, want 3", p)
	}
	// The image set back by hand, and pod-2's server rolled back too (its
	// stores aside: this is the operator's view).
	rig.setLiveImage(defaultA2ANATSImage)
	rig.rolled("2.14.10")
	for i := 0; i < 3; i++ {
		rig.reconcile()
	}
	if p := busRollPartition(t, rig); p != 0 {
		t.Fatalf("partition %d with every server on the safe spec image, want it released", p)
	}
}

// #8688 review M2: a hold that keeps the live image (an unreadable record)
// over servers the image would move unsafely freezes as well, and keeps an
// existing freeze.
func TestAHoldThatKeepsAnUnsafeLiveImageFreezes(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	rig.reconcile()
	agent := rig.agent()
	agent.Annotations[a2aBusVersionAnnotation] = "{garbage"
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d under an unreadable-record hold keeping 2.14.10 over 2.11.17 servers, want 3", p)
	}
}

// #8688 review M5: the unsafe test itself, on the branches the reconcile
// tests reach only through holds: an unversioned spec image, one below the
// floor, one more than a released line up, and one every server runs.
func TestTheSpecImageUnsafeTest(t *testing.T) {
	v := func(s string) a2aBusServerVersion { return mustBusVersion(t, s) }
	srv := a2aBusServers{read: true, known: true, anyRead: true, running: []a2aBusRunningVersion{
		{Pod: "p0", Version: v("2.12.15")}, {Pod: "p1", Version: v("2.12.15")},
	}}
	for _, c := range []struct {
		name, spec string
		floor      a2aBusServerVersion
		want       bool
	}{
		{"unversioned", "mirror.example/nats@sha256:00", v("2.12.15"), true},
		{"below the floor", busWalkImage21117, v("2.12.15"), true},
		{"two lines up", "nats:2.15.0-alpine", v("2.12.15"), true},
		{"one line up", defaultA2ANATSImage, v("2.12.15"), false},
		{"every server runs it", busWalkImage21215, v("2.12.15"), false},
	} {
		if got := a2aBusSpecImageMovesUnsafely(c.spec, c.floor, true, srv); got != c.want {
			t.Errorf("%s: unsafe %v, want %v", c.name, got, c.want)
		}
	}
}

// #8688 review L1: a partition someone set before the hold doesn't stop the
// freeze from raising it to the replicas.
func TestAPartitionSetBeforeTheHoldIsRaised(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	sts := rig.sts()
	one := int32(1)
	sts.Spec.UpdateStrategy.RollingUpdate = &appsv1.RollingUpdateStatefulSetStrategy{Partition: &one}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the hold over a partition of 1 set beforehand, want 3", p)
	}
}

// #8688 review L2: a partition the operator didn't set is never released: a
// canary partition set on purpose on a safe bus stays.
func TestAPartitionTheOperatorDidntSetIsLeft(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	sts := rig.sts()
	two := int32(2)
	sts.Spec.UpdateStrategy.RollingUpdate = &appsv1.RollingUpdateStatefulSetStrategy{Partition: &two}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d after the operator read a safe bus, want the person's 2 left", p)
	}
}

// #8688 review L3: an OnDelete StatefulSet rolls nothing by itself, and isn't
// turned into a RollingUpdate one.
func TestAnOnDeleteBusIsNotFrozen(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	sts := rig.sts()
	sts.Spec.UpdateStrategy = appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	if got := rig.sts().Spec.UpdateStrategy.Type; got != appsv1.OnDeleteStatefulSetStrategyType {
		t.Fatalf("update strategy %s after the hold, want OnDelete kept", got)
	}
}

// #8688 review L5: while the operator itself has paused the roll, a change
// held for the roll says so, rather than only that it waits for the roll.
func TestARollPausedByTheFreezeSaysSo(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	rig.reconcile()
	sts := rig.sts()
	sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: 3, ReadyReplicas: 3, UpdatedReplicas: 1,
		CurrentRevision: "rev-old", UpdateRevision: "rev-new"}
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	if msg, _ := rig.poller.r.a2aBusRollInFlight(context.Background(), rig.agent()); !strings.Contains(msg, "paused") {
		t.Fatalf("roll in flight %q, want it to say the operator paused the roll", msg)
	}
}

package controller

import (
	"context"
	"errors"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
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
	return a2aBusRollPartition(rig.sts())
}

// setBusRollState puts the bus StatefulSet mid-roll from rev-old to rev-new,
// with the named pods on rev-new and the rest on rev-old (pod
// controller-revision-hash labels and the StatefulSet's status).
func setBusRollState(t *testing.T, rig *walkRig, updated ...string) {
	t.Helper()
	ctx := context.Background()
	on := map[string]bool{}
	for _, n := range updated {
		on[n] = true
	}
	for i := 0; i < 3; i++ {
		name := "test-agent-a2a-nats-" + string(rune('0'+i))
		pod := &corev1.Pod{}
		if err := rig.cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: name}, pod); err != nil {
			t.Fatal(err)
		}
		if pod.Labels == nil {
			pod.Labels = map[string]string{}
		}
		pod.Labels[appsv1.ControllerRevisionHashLabelKey] = "rev-old"
		if on[name] {
			pod.Labels[appsv1.ControllerRevisionHashLabelKey] = "rev-new"
		}
		if err := rig.cl.Update(ctx, pod); err != nil {
			t.Fatal(err)
		}
	}
	sts := rig.sts()
	sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: 3, ReadyReplicas: 3,
		UpdatedReplicas: int32(len(updated)), CurrentRevision: "rev-old", UpdateRevision: "rev-new"}
	if err := rig.cl.Status().Update(ctx, sts); err != nil {
		t.Fatal(err)
	}
}

// #8688 (A'): a hold leaves the StatefulSet as it is, and a spec image that
// would move a server more than a released line keeps rolling every pod onto
// it. The freeze stops the roll at the lowest ordinal already on the new
// revision, so pod-2, which started on the hand-set 2.15.0, stays on it if
// recreated, and pods 0 and 1 stay on theirs.
func TestAHoldOverAHandSetImageTwoLinesUpFreezesAtTheMovedPods(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("guard = %+v; want the bus held", g)
	}
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d after the hold, want 2: pod-2 moved, pods 0 and 1 didn't", p)
	}
	g := rig.reconcile()
	if !strings.Contains(g.message, "paused") {
		t.Fatalf("message %q; want it to say the roll is paused", g.message)
	}
}

// The same with the operator's own image in the spec over servers two lines
// behind it (#8951's inputs): the hold alone didn't stop that roll either.
func TestAHoldOverTheOperatorsImageTwoLinesUpFreezesAtTheMovedPods(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("guard = %+v; want the bus held", g)
	}
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d after the hold, want 2", p)
	}
}

// Before any pod has moved, the freeze holds every pod (partition =
// replicas).
func TestAFreezeBeforeAnyPodMovedHoldsThemAll(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig)
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d with no pod on the new revision yet, want 3", p)
	}
}

// Planner case 1: pods on the new revision that aren't the top ordinals
// (deleted by hand, or an earlier partition) can't all be kept by one
// partition: the freeze holds every pod and says so.
func TestANonContiguousRollIsFrozenWholeAndSaysSo(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-0"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-0")
	g := rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d with only pod-0 on the new revision, want 3", p)
	}
	g = rig.reconcile()
	if !strings.Contains(g.message, "top ordinals") {
		t.Fatalf("message %q; want it to say the moved pods aren't the top ordinals", g.message)
	}
}

// Planner case 3: the partition follows the live pods on every pass, so a
// roll that moved on between passes moves it.
func TestTheFreezeFollowsTheLivePods(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.version["test-agent-a2a-nats-1"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-1")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 1 {
		t.Fatalf("partition %d with pods 1 and 2 on the new revision, want 1", p)
	}
}

// A hold over an unsafe image with no roll pending (every pod on the
// current revision) has nothing to freeze.
func TestNoRollPendingIsNotFrozen(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	sts := rig.sts()
	sts.Status.CurrentRevision = sts.Status.UpdateRevision
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	if p, frozen := busRollPartition(t, rig), a2aBusRollFrozen(rig.sts()); p != 0 || frozen {
		t.Fatalf("partition %d, frozen %v with no roll pending; want neither", p, frozen)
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

// The freeze is released once every server answers and the live image is
// safe for each.
func TestTheFreezeIsReleasedOnceTheLiveImageIsSafe(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.rolled("2.15.0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p, frozen := busRollPartition(t, rig), a2aBusRollFrozen(rig.sts()); p != 0 || frozen {
		t.Fatalf("partition %d, frozen %v once every server runs 2.15.0; want released", p, frozen)
	}
}

// Review H1 (second): the freeze is judged on the live image, not on the
// image this pass would apply. The guard repairs a hand downgrade to the
// record (2.14.10) in this same pass, but the StatefulSet still names the
// 2.12.15 image, below what has run, with a roll of it pending: the freeze
// stands on that pass, so nothing rolls onto 2.12.15 before the repair lands.
func TestTheFreezeIsJudgedOnTheLiveImageOnARepairPass(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", busWalkImage21215, recJSON("2.14.10"))
	rig.version["test-agent-a2a-nats-2"] = "2.12.15"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	g, err := rig.poller.r.guardA2ABusVersion(context.Background(), rig.agent(), rig.confHash)
	if err != nil {
		t.Fatal(err)
	}
	if g.image == "" {
		t.Fatalf("guard = %+v; this test wants a pass that applies a repair", g)
	}
	if !a2aBusRollFrozen(rig.sts()) {
		t.Fatalf("not frozen on a pass whose live image (2.12.15, below the record) would still roll; guard image %s", g.image)
	}
}

// Review H1 (first review): a server that doesn't answer never releases a
// freeze.
func TestAnUnreadServerDoesntReleaseTheFreeze(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.rolled("2.14.10")
	unreadBusServers(rig, "test-agent-a2a-nats-0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if !a2aBusRollFrozen(rig.sts()) {
		t.Fatal("released with pod-0 not answering")
	}
}

// Review M1: a frozen bus is read on every pass, though the pass would
// otherwise count as steady, so a freeze left on a safe bus is released.
func TestAFrozenSteadyBusIsReadAndReleased(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	rig.reconcile()
	// A freeze left standing (an operator restarted mid-freeze, the image
	// since put right), written as the operator writes it.
	if err := rig.poller.r.setA2ABusRollFreeze(context.Background(), rig.agent(), rig.sts(), a2aBusRollFreeze, 3); err != nil {
		t.Fatal(err)
	}
	if !a2aBusRollFrozen(rig.sts()) {
		t.Fatal("setup: the freeze didn't stand")
	}
	rig.reconcile()
	if p, frozen := busRollPartition(t, rig), a2aBusRollFrozen(rig.sts()); p != 0 || frozen {
		t.Fatalf("partition %d, frozen %v on a steady safe bus; want it read and released", p, frozen)
	}
}

// Review M2: a hold that keeps the live image (an unreadable record) over
// servers the image would move unsafely freezes as well.
func TestAHoldThatKeepsAnUnsafeLiveImageFreezes(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, "{garbage")
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d under an unreadable-record hold keeping 2.14.10 over 2.11.17 servers, want 2", p)
	}
}

// The unsafe test itself, on branches the reconcile tests reach only through
// holds.
func TestTheSpecImageUnsafeTest(t *testing.T) {
	v := func(s string) a2aBusServerVersion { return mustBusVersion(t, s) }
	srv := a2aBusServers{read: true, known: true, anyRead: true, running: []a2aBusRunningVersion{
		{Pod: "p0", Version: v("2.11.17")}, {Pod: "p1", Version: v("2.12.15")},
	}}
	for _, c := range []struct {
		name, spec string
		floor      a2aBusServerVersion
		want       bool
	}{
		{"unversioned", "mirror.example/nats@sha256:00", v("2.12.15"), true},
		{"below the floor though one line up for every server", busWalkImage21215, v("2.14.10"), true},
		{"two lines up", "nats:2.15.0-alpine", v("2.12.15"), true},
		{"one line up for every server", busWalkImage21215, v("2.12.15"), false},
	} {
		if got := a2aBusSpecImageMovesUnsafely(c.spec, c.floor, true, true, srv); got != c.want {
			t.Errorf("%s: unsafe %v, want %v", c.name, got, c.want)
		}
	}
}

// A partition the operator didn't set is never released: a canary partition
// set on purpose on a safe bus stays.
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

// Planner case 2: the freeze can't hold an OnDelete StatefulSet (a deleted
// pod comes back on the StatefulSet's image), so it doesn't touch the
// strategy, and the hold says so.
func TestAnOnDeleteBusIsNotFrozenAndTheHoldSaysSo(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	sts := rig.sts()
	sts.Spec.UpdateStrategy = appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	g := rig.reconcile()
	if got := rig.sts().Spec.UpdateStrategy.Type; got != appsv1.OnDeleteStatefulSetStrategyType {
		t.Fatalf("update strategy %s after the hold, want OnDelete kept", got)
	}
	if !strings.Contains(g.message, "OnDelete") {
		t.Fatalf("message %q; want it to say the roll can't be paused under OnDelete", g.message)
	}
}

// Review M2 (second): a release doesn't turn a strategy a person set to
// OnDelete while frozen back into RollingUpdate.
func TestAReleaseKeepsAnOnDeleteStrategy(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	sts := rig.sts()
	sts.Spec.UpdateStrategy = appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.rolled("2.15.0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	got := rig.sts()
	if got.Spec.UpdateStrategy.Type != appsv1.OnDeleteStatefulSetStrategyType || a2aBusRollFrozen(got) {
		t.Fatalf("after the release: strategy %s, frozen %v; want OnDelete kept and the mark dropped", got.Spec.UpdateStrategy.Type, a2aBusRollFrozen(got))
	}
}

// Review M1 (second): a freeze that stands after the hold clears (a server
// never answers) is reported on A2ABusServerVersion, not left silent.
func TestAStandingFreezeIsReported(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.rolled("2.14.10")
	unreadBusServers(rig, "test-agent-a2a-nats-0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	g := rig.reconcile()
	if g.message != "" || g.version.reason != a2aBusVersionReasonRollPaused || !strings.Contains(g.version.message, "test-agent-a2a-nats") {
		t.Fatalf("guard = %+v; want no hold and the standing freeze reported (RollPaused, naming the StatefulSet)", g)
	}
}

// Review L5: a change held for a roll the operator paused says so.
func TestARollPausedByTheFreezeSaysSo(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	if msg, _ := rig.poller.r.a2aBusRollInFlight(context.Background(), rig.agent()); !strings.Contains(msg, "paused") {
		t.Fatalf("roll in flight %q, want it to say the operator paused the roll", msg)
	}
}

// A settled bus with a server down isn't a hold and isn't frozen.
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

// Third review H1: a moved pod that is terminating or missing keeps its place
// above the partition on a standing freeze; the partition isn't raised over
// it, so it comes back on the revision it ran.
func TestAMovedPodGoneOrTerminatingKeepsThePartition(t *testing.T) {
	for _, c := range []struct {
		name      string
		terminate bool
	}{{"deleted", false}, {"terminating", true}} {
		t.Run(c.name, func(t *testing.T) {
			rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
			rig.version["test-agent-a2a-nats-2"] = "2.14.10"
			setBusRollState(t, rig, "test-agent-a2a-nats-2")
			rig.reconcile()
			if p := busRollPartition(t, rig); p != 2 {
				t.Fatalf("setup: partition %d, want 2", p)
			}
			pod := &corev1.Pod{}
			if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
				t.Fatal(err)
			}
			if c.terminate {
				pod.Finalizers = append(pod.Finalizers, "test/hold")
				if err := rig.cl.Update(context.Background(), pod); err != nil {
					t.Fatal(err)
				}
			}
			if err := rig.cl.Delete(context.Background(), pod); err != nil {
				t.Fatal(err)
			}
			restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
			rig.reconcile()
			if p := busRollPartition(t, rig); p != 2 {
				t.Fatalf("partition %d with the moved pod-2 %s, want 2 kept: raising it brings pod-2 back on the older revision", p, c.name)
			}
		})
	}
}

// Third review H2: an image set back by hand while frozen makes the update
// revision the current one again, so no roll reads as pending by revision;
// pod-2, still on the abandoned revision, would be rolled down. A pod off the
// update revision counts as a roll pending, and the freeze holds every pod.
func TestAnImageSetBackWhileFrozenStillHoldsTheMovedPod(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	// The image set back: the StatefulSet's update revision is rev-old again,
	// the current one; pod-2 is still on rev-new.
	rig.setLiveImage(busWalkImage21215)
	sts := rig.sts()
	sts.Status.UpdateRevision, sts.Status.CurrentRevision, sts.Status.UpdatedReplicas = "rev-old", "rev-old", 2
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after the image was set back, want 3 so pod-2 isn't rolled down", p)
	}
}

// Third review M1: a standing freeze with no server answering is still
// reported, not Current.
func TestAStandingFreezeWithNoServerAnsweringIsReported(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.rolled("2.14.10")
	unreadBusServers(rig, "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	g := rig.reconcile()
	if g.version.reason == a2aBusVersionReasonCurrent {
		t.Fatalf("guard = %+v; want the standing freeze reported, not Current", g)
	}
}

// Planner: a freeze that takes over a partition a person set restores their
// value on release, not 0: they were holding pods on purpose.
func TestAReleaseRestoresAPartitionAPersonHadSet(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	sts := rig.sts()
	one := int32(1)
	sts.Spec.UpdateStrategy.RollingUpdate = &appsv1.RollingUpdateStatefulSetStrategy{Partition: &one}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("setup: partition %d after the freeze took over the person's 1, want 2", p)
	}
	// The freeze moves (the partition re-derived) and the prior value survives it.
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-1")
	rig.reconcile()
	rig.rolled("2.15.0")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	rig.reconcile()
	got := rig.sts()
	if p := a2aBusRollPartition(got); p != 1 || a2aBusRollFrozen(got) || got.Annotations[a2aBusRollPriorPartitionAnnotation] != "" {
		t.Fatalf("after the release: partition %d, frozen %v, prior annotation %q; want the person's 1 back and both marks dropped", p, a2aBusRollFrozen(got), got.Annotations[a2aBusRollPriorPartitionAnnotation])
	}
}

// Bot round 1 (Medium): only the StatefulSet's own pods, at their canonical
// names, decide the partition. A pod carrying the bus label that the
// StatefulSet doesn't own (a copied debug pod, say) is ignored, whatever its
// name parses as.
func TestAPodTheStatefulSetDoesntOwnIsIgnored(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	// An ordinal that overflows int32, on the update revision: counted, it
	// wraps negative and sends the derivation round billions of ordinals.
	stray := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-a2a-nats-2147483648", Namespace: "test-ns",
		Labels: map[string]string{"app": "test-agent-a2a-nats", appsv1.ControllerRevisionHashLabelKey: "rev-new"}},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: a2aNATSServerContainer, Image: "debug"}}}}
	if err := rig.cl.Create(context.Background(), stray); err != nil {
		t.Fatal(err)
	}
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d with a stray unowned pod at an overflowing ordinal, want 2", p)
	}
}

// An unversioned pin the guard accepts (no record, nothing to keep) is not
// a hold, so it never freezes the roll.
func TestAnUnversionedPinTheGuardAcceptsDoesNotFreeze(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "mirror.example/nats:custom", "")
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/nats:custom")
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	g := rig.reconcile()
	if g.image != "mirror.example/nats:custom" {
		t.Fatalf("guard = %+v; want the pin accepted", g)
	}
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 0 || a2aBusRollFrozen(rig.sts()) {
		t.Fatalf("partition %d, frozen %v under an accepted unversioned pin; want no freeze", p, a2aBusRollFrozen(rig.sts()))
	}
	if strings.Contains(rig.last.message, "paused") || rig.last.version.reason == a2aBusVersionReasonRollPaused {
		t.Fatalf("guard reports a pause under an accepted pin: %+v", rig.last)
	}
}

// With a record, the guard refuses an unversioned pin, and the roll it would
// make is frozen as before.
func TestAnUnversionedPinOverARecordStillFreezes(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "mirror.example/nats:custom", recJSON("2.14.10"))
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/nats:custom")
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("guard = %+v; want the unversioned pin refused over a record", g)
	}
	if p := busRollPartition(t, rig); p != 2 || !a2aBusRollFrozen(rig.sts()) {
		t.Fatalf("partition %d, frozen %v; want the roll frozen at 2", p, a2aBusRollFrozen(rig.sts()))
	}
}

// #9300: a third unsafe image while frozen moves the update revision off the
// one the moved pod runs. No partition keeps that pod on its revision: one at
// its ordinal would roll it onto the third image now, so the partition goes to
// the replicas, and the hold has to say that a recreated pod comes back on the
// pre-roll revision.
func TestAThirdImageWhileFrozenSaysAMovedPodComesBackOnThePreRollRevision(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	if p := busRollPartition(t, rig); p != 2 {
		t.Fatalf("partition %d after the hold, want 2", p)
	}
	// pod-0, on the current revision, runs 2.12.15: what a recreate brings
	// back.
	pod0 := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-0"}, pod0); err != nil {
		t.Fatal(err)
	}
	pod0.Spec.Containers = []corev1.Container{{Name: a2aNATSServerContainer, Image: "nats:2.12.15-alpine"}}
	if err := rig.cl.Update(context.Background(), pod0); err != nil {
		t.Fatal(err)
	}
	// A third image: the update revision is rev-third; pod-2 is still on
	// rev-new, pods 0 and 1 on rev-old.
	rig.setLiveImage("nats:2.16.0-alpine")
	sts := rig.sts()
	sts.Status.UpdateRevision, sts.Status.UpdatedReplicas = "rev-third", 0
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	g := rig.reconcile()
	if p := busRollPartition(t, rig); p != 3 {
		t.Fatalf("partition %d after a third image, want 3 so pod-2 isn't rolled onto it", p)
	}
	if !strings.Contains(g.message, "test-agent-a2a-nats-2 runs") || !strings.Contains(g.message, "instead of the image it ran") {
		t.Fatalf("hold %q; want it to name pod-2 as running a revision a recreate won't bring back, and what it comes back on instead", g.message)
	}
	if !strings.Contains(g.message, "comes back on the StatefulSet's current revision, nats:2.12.15-alpine instead of the image it ran") {
		t.Fatalf("hold %q; want it to name the current revision's image, what a recreate brings back", g.message)
	}
	if strings.Contains(g.message, "an older server over stores the newer one wrote") {
		t.Fatalf("hold %q; the note mustn't assume which server is older: a freeze also stands over a downgrade", g.message)
	}
}

// #9301: under OnDelete, with an unsafe image left in the StatefulSet that
// this pass replaces (the guard applies a safe image), nothing is frozen and
// nothing is held, so A2ABusServerVersion isn't RollPaused.
func TestAnOnDeleteBusTheGuardDoesntHoldIsntReportedPaused(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	sts := rig.sts()
	sts.Spec.UpdateStrategy = appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	g := rig.reconcile()
	if g.image == "" || g.message != "" {
		t.Fatalf("guard = %+v; want a safe image applied with no hold", g)
	}
	if g.version.reason == a2aBusVersionReasonRollPaused {
		t.Fatalf("A2ABusServerVersion %+v; want no RollPaused: nothing is frozen or held", g.version)
	}
}

// Review M (#9300): after the image is set back while frozen, a moved pod
// that is gone keeps the partition (as before this change), and is recreated
// on the StatefulSet's image, not the one it ran. The hold doesn't promise a
// recreated pod its own revision once the image has changed again.
func TestAHoldDoesntPromiseARecreatedPodItsRevisionAfterTheImageChanged(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.setLiveImage("nats:2.16.0-alpine")
	sts := rig.sts()
	sts.Status.UpdateRevision, sts.Status.UpdatedReplicas = "rev-third", 0
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
		t.Fatal(err)
	}
	if err := rig.cl.Delete(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	g := rig.reconcile()
	if !strings.Contains(g.message, "as long as the StatefulSet's image isn't changed again") {
		t.Fatalf("hold %q; want the recreate promise qualified once the image has changed", g.message)
	}
}

// Review round 1 (M): a standing freeze names a stranded pod on every pass
// that reports it, not only the pass that set it. Here the image is set back
// by hand while frozen and pod-2, stranded on the moved revision, doesn't
// answer: the frozen branch reports the freeze, and names pod-2.
func TestAStandingFreezeNamesAStrandedPodWhoseServerIsDown(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.setLiveImage(busWalkImage21215)
	sts := rig.sts()
	sts.Status.UpdateRevision, sts.Status.CurrentRevision, sts.Status.UpdatedReplicas = "rev-old", "rev-old", 2
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	g := rig.reconcile()
	msg := g.message
	if msg == "" {
		msg = g.version.message
	}
	if !strings.Contains(msg, "test-agent-a2a-nats-2 runs") {
		t.Fatalf("freeze report %q; want it to name the stranded pod-2", msg)
	}
}

// frozenWithPod2Stranded freezes at pod-2, then sets the image back by hand,
// leaving pod-2 on neither revision.
func frozenWithPod2Stranded(t *testing.T) *walkRig {
	t.Helper()
	rig := newWalkRig(t, 3, "2.12.15", "nats:2.15.0-alpine", recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	setBusRollState(t, rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	rig.setLiveImage(busWalkImage21215)
	sts := rig.sts()
	sts.Status.UpdateRevision, sts.Status.CurrentRevision, sts.Status.UpdatedReplicas = "rev-old", "rev-old", 2
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	return rig
}

// Review (toshiowang): the no-server-answered pass names a stranded pod too.
func TestAFreezeWithNoServerAnsweringNamesAStrandedPod(t *testing.T) {
	rig := frozenWithPod2Stranded(t)
	unreadBusServers(rig, "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	g := rig.reconcile()
	msg := g.message
	if msg == "" {
		msg = g.version.message
	}
	if !strings.Contains(msg, "test-agent-a2a-nats-2 runs") {
		t.Fatalf("freeze report %q with no server answering; want it to name the stranded pod-2", msg)
	}
}

// podGetFails is the rig's reader with every Pod Get failing, as an API
// error does.
type podGetFails struct{ client.Reader }

func (r podGetFails) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if _, ok := obj.(*corev1.Pod); ok {
		return errors.New("the API server is unavailable")
	}
	return r.Reader.Get(ctx, key, obj, opts...)
}

// Review (toshiowang): a standing freeze that can't read the pods still
// reports itself, without the stranded line, rather than failing the bus
// reconcile on a pass that before this change read no pods.
func TestAStandingFreezeThatCantReadThePodsStillReportsItself(t *testing.T) {
	rig := frozenWithPod2Stranded(t)
	unreadBusServers(rig, "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	restartFrozenBusPod(t, rig, "test-agent-a2a-nats-0")
	r := rig.poller.r
	r.APIReader = podGetFails{Reader: rig.cl}
	g, err := r.guardA2ABusVersion(context.Background(), rig.agent(), rig.confHash)
	if err != nil {
		t.Fatalf("guard failed on a pod read error: %v; want the freeze reported without the stranded line", err)
	}
	msg := g.message
	if msg == "" {
		msg = g.version.message
	}
	if !strings.Contains(msg, "paused the roll") {
		t.Fatalf("freeze report %q; want the freeze reported", msg)
	}
}

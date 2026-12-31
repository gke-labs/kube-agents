package controller

import (
	"context"
	"fmt"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// a2aBusGrowFloor is the oldest NATS server a one-to-three bus migration
// starts on. The grow leg restores each stream at one replica and then raises
// it to three, and a server before 2.12.8 can panic on that raise (a nil
// pointer in startClusterSubs, reached from processClusterUpdateStream's
// scale-up branch, when the stream was just recreated by a restore). Fixed
// upstream in nats-io/nats-server commit 44b6d0b730, first released in
// v2.12.8; the 2.11 line ended at 2.11.17 without it.
var a2aBusGrowFloor = a2aBusServerVersion{Major: 2, Minor: 12, Patch: 8}

const (
	// a2aBusMigrationHeldConditionType is present, True, while a busReplicas
	// change from one server to three waits because a bus server runs, or
	// may run, a NATS server below a2aBusGrowFloor; absent otherwise.
	a2aBusMigrationHeldConditionType = "A2ABusMigrationHeld"
	// a2aBusGrowHeldReason is its reason, and the Warning Event's.
	a2aBusGrowHeldReason = "ServerBelowGrowFloor"
)

// a2aBusGrowRefusalForStart reads the bus servers when a busReplicas change
// would start a one-to-three run, and says why it can't start on them: ""
// when the counts agree, the change is to fewer servers, no run would start
// (one under way, whose phases this doesn't touch, or a Failed one waiting
// for a person), or every server answered at a2aBusGrowFloor or later. sts
// is the bus StatefulSet as this pass read it, nil when there was none: with
// no servers to read, nothing says they are new enough, and the start waits.
func (r *PlatformAgentReconciler) a2aBusGrowRefusalForStart(ctx context.Context, agent *agentv1alpha1.PlatformAgent, running, want int, sts *appsv1.StatefulSet) string {
	if running == 0 || want <= running || !busMigrationWouldStart(agent, want) {
		return ""
	}
	var srv a2aBusServers
	if sts != nil {
		srv = r.readA2ABusServers(ctx, agent, sts)
	}
	return a2aBusGrowRefusal(srv)
}

// a2aBusGrowRefusal says what in one read of the servers keeps a
// one-to-three run from starting, "" when nothing does: every server listed
// answered with a full version, the oldest at a2aBusGrowFloor or later. A
// server that is down or whose version can't be read holds the start, since
// it may run anything.
func a2aBusGrowRefusal(srv a2aBusServers) string {
	if len(srv.running) == 0 {
		return "no bus server could be listed to read its NATS server version"
	}
	var unread, oldest []string
	for _, rv := range srv.running {
		switch {
		case rv.Err != nil || rv.Down:
			unread = append(unread, rv.Pod)
		case rv.Version == srv.oldest:
			oldest = append(oldest, rv.Pod)
		}
	}
	var parts []string
	if srv.anyRead && srv.oldest.Less(a2aBusGrowFloor) {
		parts = append(parts, fmt.Sprintf("%s %s NATS server %s", strings.Join(oldest, ", "), runVerb(len(oldest)), srv.oldest))
	}
	if len(unread) > 0 {
		parts = append(parts, fmt.Sprintf("the NATS server version of %s could not be read", strings.Join(unread, ", ")))
	}
	return strings.Join(parts, ", and ")
}

// runVerb agrees "run" with the number of servers it follows.
func runVerb(n int) string {
	if n == 1 {
		return "runs"
	}
	return "run"
}

// a2aBusGrowHeldRequeue is the walk's requeue, brought to a2aBusWalkPoll at
// the latest while a one-to-three change is held: nothing watches the
// servers' versions, so the pass reads them again by then.
func a2aBusGrowHeldRequeue(held string, walk time.Duration) time.Duration {
	if held == "" {
		return walk
	}
	return requeueNoLaterThan(walk, a2aBusWalkPoll)
}

// a2aBusGrowHeldMessage is the A2ABusMigrationHeld message for a one-to-three
// change held by refusal (a2aBusGrowRefusal).
func a2aBusGrowHeldMessage(want, running int, refusal string) string {
	return fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d, but the migration doesn't start: %s. "+
		"A NATS server before %s can crash when a stream just restored is raised to three replicas, which this migration does (fixed upstream in %s). "+
		"Let the operator walk the bus to its own NATS version (remove a NATS image pin, A2A_NATS_IMAGE or a2aBus.images.nats; A2ABusImageHeld names any other hold), "+
		"or pin a NATS image at %s or later. The migration starts once every bus server reports %s or later.",
		want, running, refusal, a2aBusGrowFloor, a2aBusGrowFloor, a2aBusGrowFloor, a2aBusGrowFloor)
}

// noteBusMigrationWaitsForServerVersion logs a held one-to-three change and
// sends the Warning Event when the hold's message changes, and returns the
// A2ABusMigrationHeld message for the pass's status write.
func (r *PlatformAgentReconciler) noteBusMigrationWaitsForServerVersion(ctx context.Context, agent *agentv1alpha1.PlatformAgent, want, running int, refusal string) string {
	msg := a2aBusGrowHeldMessage(want, running, refusal)
	logf.FromContext(ctx).Info("a busReplicas change waits for every A2A bus server to run a NATS server that a raise after a restore can't crash",
		"want", want, "running", running, "floor", a2aBusGrowFloor.String(), "servers", refusal)
	if existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigrationHeldConditionType); existing == nil || existing.Message != msg {
		r.recordEvent(agent, corev1.EventTypeWarning, a2aBusGrowHeldReason, msg)
	}
	return msg
}

func a2aBusMigrationHeldConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigrationHeldConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == a2aBusGrowHeldReason && existing.Message == msg
}

func setA2ABusMigrationHeldCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusMigrationHeldConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aBusMigrationHeldConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             a2aBusGrowHeldReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

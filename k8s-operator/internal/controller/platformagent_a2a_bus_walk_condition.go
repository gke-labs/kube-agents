package controller

import (
	"context"
	"fmt"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// a2aBusServerVersionConditionType reports the bus's NATS server version
	// and the walk to the operator's pin (#8031).
	a2aBusServerVersionConditionType = "A2ABusServerVersion"

	a2aBusVersionReasonCurrent    = "Current"             // True: the bus is on the operator's version
	a2aBusVersionReasonStepping   = "Stepping"            // False: the walk is under way
	a2aBusVersionReasonHopStuck   = "HopStuck"            // False: a hop hasn't passed its gate in a2aBusWalkStuckAfter
	a2aBusVersionReasonPinned     = "Pinned"              // True: A2A_NATS_IMAGE sets another version; not walked
	a2aBusVersionReasonBelowFloor = "BelowSupportedFloor" // False: pinned below a2aBusSupportedFloor

	// conditionReasonA2ABusVersionHopStuck is Degraded's reason while a hop
	// is stuck.
	conditionReasonA2ABusVersionHopStuck = "A2ABusVersionHopStuck"
)

const (
	// a2aBusWalkPoll is how often the reconcile reads the gate while walking.
	a2aBusWalkPoll = 15 * time.Second
	// a2aBusWalkDwell is how many passing reads, at least a2aBusWalkPoll
	// apart and none failing between, a hop needs before the next.
	a2aBusWalkDwell = 4
	// a2aBusWalkStuckAfter is how long after a hop's roll finished it may
	// go without passing before it is reported stuck.
	a2aBusWalkStuckAfter = 15 * time.Minute
)

// a2aBusWalkNow is the walk's clock; a variable for tests.
var a2aBusWalkNow = time.Now

// a2aBusVersionState is the A2ABusServerVersion condition a reconcile calls
// for; a zero reason leaves it out.
type a2aBusVersionState struct {
	status  metav1.ConditionStatus
	reason  string
	message string
}

// a2aBusWalkProgress is the walk's memory of the hop it is on: the passing
// reads in a row, when the last was counted, and when the hop's roll was
// first seen finished. It is kept in the operator only: a restart reads the
// hop from the record and counts afresh, which only delays the next step.
type a2aBusWalkProgress struct {
	Hop       a2aBusServerVersion
	Passes    int
	LastPass  time.Time
	SettledAt time.Time
}

func (r *PlatformAgentReconciler) busWalkProgressOf(agent *agentv1alpha1.PlatformAgent, hop a2aBusServerVersion) *a2aBusWalkProgress {
	v, _ := r.busWalkProgress.LoadOrStore(agent.UID, &a2aBusWalkProgress{Hop: hop})
	p := v.(*a2aBusWalkProgress)
	if p.Hop != hop {
		*p = a2aBusWalkProgress{Hop: hop}
	}
	return p
}

// a2aBusHopImage is the image to keep rendering for hop: the live image when
// it is that version, so a running bus isn't rolled to a respelling of what
// it runs, else the hop table's. "" when neither has it.
func a2aBusHopImage(hop a2aBusServerVersion, live, target string, hops []a2aBusHop) string {
	if v, ok := a2aBusImageVersion(live); ok && v == hop {
		return live
	}
	if v, ok := a2aBusImageVersion(target); ok && v == hop {
		return target
	}
	for _, h := range hops {
		if h.Version == hop {
			return h.Image
		}
	}
	return ""
}

// a2aBusWalkStep is what the walk renders this reconcile.
type a2aBusWalkStep struct {
	decision a2aBusImageDecision
	version  a2aBusVersionState
}

// walkA2ABus decides one reconcile of the walk from start, the version the
// bus has run (the record, or the live image's when there is none, in which
// case seeded is that record to write), toward target. The hop is start. It
// is kept until readA2ABusWalkGate has passed a2aBusWalkDwell reads in a row,
// and never while a bus migration holds provisioning. The next step's
// version is recorded before it is rendered, as the guard does.
func (r *PlatformAgentReconciler) walkA2ABus(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, start a2aBusServerVersion, seeded *a2aBusVersionRecord, target a2aBusServerVersion, want, live string) a2aBusWalkStep {
	hops := a2aBusHops()
	hop := start
	keep := a2aBusHopImage(hop, live, want, hops)
	next, _ := nextA2ABusStep(hop, target, want, hops)
	progress := r.busWalkProgressOf(agent, hop)
	now := a2aBusWalkNow()
	if keep == "" {
		// Nothing renders the recorded version (no bus running it, and no
		// hop for it): the stores were last written by it, so the next hop
		// up is the one step a server may take from them.
		*progress = a2aBusWalkProgress{Hop: next.Version}
		return a2aBusWalkStep{
			decision: a2aBusImageDecision{Image: next.Image, Record: &a2aBusVersionRecord{Version: next.Version}},
			version:  a2aBusSteppingState(next.Version, target, nextAfter(next.Version, target, want, hops), ""),
		}
	}
	stay := a2aBusWalkStep{decision: a2aBusImageDecision{Image: keep, Record: seeded}}
	if busMigrationHoldsProvision(agent) {
		progress.Passes = 0
		stay.version = a2aBusSteppingState(hop, target, next.Version, "waits for the bus migration to finish before the next step")
		return stay
	}
	gate := r.readA2ABusWalkGate(ctx, agent, sts, hop)
	if gate.Settled && progress.SettledAt.IsZero() {
		progress.SettledAt = now
	}
	switch {
	case !gate.Pass:
		progress.Passes = 0
	case progress.Passes == 0 || now.Sub(progress.LastPass) >= a2aBusWalkPoll:
		progress.Passes++
		progress.LastPass = now
	}
	if progress.Passes >= a2aBusWalkDwell {
		*progress = a2aBusWalkProgress{Hop: next.Version}
		return a2aBusWalkStep{
			decision: a2aBusImageDecision{Image: next.Image, Record: &a2aBusVersionRecord{Version: next.Version}},
			version:  a2aBusSteppingState(next.Version, target, nextAfter(next.Version, target, want, hops), ""),
		}
	}
	if !gate.Pass && !progress.SettledAt.IsZero() && now.Sub(progress.SettledAt) >= a2aBusWalkStuckAfter {
		stay.version = a2aBusVersionState{
			status: metav1.ConditionFalse,
			reason: a2aBusVersionReasonHopStuck,
			message: fmt.Sprintf("The A2A bus is stepping its NATS server to %s, one version at a time, and has been on %s for %s or more since its roll finished without every server current on it: %s. Check that the %s image pulled on every bus pod (a mirrored install needs every hop image), and that the bus has a quorum of running, current servers. The operator keeps the bus on %s, which upstream supports, and takes the next step by itself once they are.",
				target, hop, a2aBusWalkStuckAfter, gate.Failed, hop, hop),
		}
		return stay
	}
	stay.version = a2aBusSteppingState(hop, target, next.Version, "")
	return stay
}

// nextAfter is the version the walk takes after v, for the message; v itself
// when v is the target.
func nextAfter(v, target a2aBusServerVersion, want string, hops []a2aBusHop) a2aBusServerVersion {
	if n, ok := nextA2ABusStep(v, target, want, hops); ok {
		return n.Version
	}
	return v
}

func a2aBusSteppingState(hop, target, next a2aBusServerVersion, waiting string) a2aBusVersionState {
	then := fmt.Sprintf("moves to %s once every server is current on it", next)
	if hop == target {
		then = "is there once every server is current on it"
	}
	if waiting != "" {
		then = waiting
	}
	return a2aBusVersionState{
		status:  metav1.ConditionFalse,
		reason:  a2aBusVersionReasonStepping,
		message: fmt.Sprintf("The A2A bus is stepping its NATS server to %s, one version at a time: it runs %s and %s.", target, hop, then),
	}
}

// a2aBusPinnedState reports an image someone set: Pinned, or
// BelowSupportedFloor when its version is under upstream's oldest supported
// line. An image with no version says so.
func a2aBusPinnedState(want string, v a2aBusServerVersion, versioned bool) a2aBusVersionState {
	if !versioned {
		return a2aBusVersionState{status: metav1.ConditionTrue, reason: a2aBusVersionReasonPinned,
			message: fmt.Sprintf("The A2A bus runs %s, set in %s, which this operator doesn't step; its tag doesn't say a NATS server version.", want, a2aNATSImageEnvVar)}
	}
	if v.Less(a2aBusSupportedFloor) {
		return a2aBusVersionState{status: metav1.ConditionFalse, reason: a2aBusVersionReasonBelowFloor,
			message: fmt.Sprintf("The A2A bus runs NATS server %s, set in %s, which is out of upstream support: the oldest supported line is %s. Unset %s so the operator steps the bus to its own version, or set a supported one.", v, a2aNATSImageEnvVar, a2aBusSupportedFloor, a2aNATSImageEnvVar)}
	}
	return a2aBusVersionState{status: metav1.ConditionTrue, reason: a2aBusVersionReasonPinned,
		message: fmt.Sprintf("The A2A bus runs NATS server %s from the image set in %s, which this operator doesn't step.", v, a2aNATSImageEnvVar)}
}

func a2aBusCurrentState(v a2aBusServerVersion) a2aBusVersionState {
	return a2aBusVersionState{status: metav1.ConditionTrue, reason: a2aBusVersionReasonCurrent,
		message: fmt.Sprintf("The A2A bus runs NATS server %s.", v)}
}

func a2aBusVersionConditionCurrent(agent *agentv1alpha1.PlatformAgent, s a2aBusVersionState) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusServerVersionConditionType)
	if s.reason == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == s.status && existing.Reason == s.reason && existing.Message == s.message
}

func setA2ABusVersionCondition(agent *agentv1alpha1.PlatformAgent, s a2aBusVersionState, now metav1.Time) {
	if s.reason == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusServerVersionConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: a2aBusServerVersionConditionType, Status: s.status, Reason: s.reason, Message: s.message,
		ObservedGeneration: agent.Generation, LastTransitionTime: now,
	})
}

// warnA2ABusVersion sends the Warning a floor breach or a stuck hop calls
// for, once per change of message.
func (r *PlatformAgentReconciler) warnA2ABusVersion(agent *agentv1alpha1.PlatformAgent, s a2aBusVersionState) {
	if s.reason != a2aBusVersionReasonBelowFloor && s.reason != a2aBusVersionReasonHopStuck {
		return
	}
	if existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusServerVersionConditionType); existing != nil && existing.Message == s.message {
		return
	}
	r.recordEvent(agent, corev1.EventTypeWarning, s.reason, s.message)
}

// a2aBusWalking reports whether the bus is stepping toward the operator's
// version: the record readable and below it, and the operator's image not
// one someone pinned.
func a2aBusWalking(agent *agentv1alpha1.PlatformAgent) bool {
	want := a2aNATSImage()
	pinned, wantV, _ := a2aBusPinned(want)
	if pinned {
		return false
	}
	rec, err := a2aBusVersionRecordOf(agent)
	return err == nil && rec != nil && rec.Version.Less(wantV)
}

// noteBusMigrationWaitsForWalk says, once per recorded hop, that a
// busReplicas change waits for the version walk.
func (r *PlatformAgentReconciler) noteBusMigrationWaitsForWalk(agent *agentv1alpha1.PlatformAgent, want, running int) {
	rec, _ := a2aBusVersionRecordOf(agent)
	target, _ := a2aBusImageVersion(a2aNATSImage())
	key := fmt.Sprintf("%s/%s", agent.UID, rec.Version)
	if _, seen := r.busWalkMigrationNoted.LoadOrStore(key, true); seen {
		return
	}
	r.recordEvent(agent, corev1.EventTypeNormal, reasonA2ABusMigrationWaitsForWalk,
		fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d; the migration starts once the bus has stepped its NATS server from %s to %s", want, running, rec.Version, target))
}

// reasonA2ABusMigrationWaitsForWalk is the Event a busReplicas change gets
// while the version walk is under way.
const reasonA2ABusMigrationWaitsForWalk = "A2ABusMigrationWaitsForVersionWalk"

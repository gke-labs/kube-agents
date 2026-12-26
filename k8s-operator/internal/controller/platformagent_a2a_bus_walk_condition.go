package controller

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// a2aBusServerVersionConditionType reports the bus's NATS server version
	// and the walk to the operator's pin (#8031).
	a2aBusServerVersionConditionType = "A2ABusServerVersion"

	a2aBusVersionReasonCurrent    = "Current"             // True: the bus is on the operator's version
	a2aBusVersionReasonStepping   = "Stepping"            // False: the walk is under way
	a2aBusVersionReasonRollPaused = "RollPaused"          // False: the operator paused the bus roll and can't yet release it (#8688)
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
// reads in a row, when the last was counted, when the hop's roll was first
// seen finished, and when the gate last passed at all. Done marks the
// operator's own version reached and gated, after which the gate isn't read.
// Stepped marks a hop this operator rendered, which the dwell applies to in
// full; the target found already running (an operator restart, a fresh
// install) needs one passing read. It is kept in the operator only: a
// restart reads the hop from the record and counts afresh, which only
// delays the next step.
type a2aBusWalkProgress struct {
	Hop       a2aBusServerVersion
	Passes    int
	LastPass  time.Time
	SettledAt time.Time
	PassedAt  time.Time
	StepAt    time.Time
	Stepped   bool
	Done      bool
}

func (r *PlatformAgentReconciler) busWalkProgressOf(agent *agentv1alpha1.PlatformAgent, hop a2aBusServerVersion) *a2aBusWalkProgress {
	v, _ := r.busWalkProgress.LoadOrStore(agent.UID, &a2aBusWalkProgress{Hop: hop})
	p := v.(*a2aBusWalkProgress)
	if p.Hop != hop {
		*p = a2aBusWalkProgress{Hop: hop}
	}
	return p
}

// forgetA2ABusWalk drops a deleted PlatformAgent's walk memory.
func (r *PlatformAgentReconciler) forgetA2ABusWalk(agent *agentv1alpha1.PlatformAgent) {
	r.busWalkProgress.Delete(agent.UID)
	r.busHopsIgnoredWarned.Delete(agent.UID)
	r.busServersSeen.Delete(agent.UID)
	r.busServersSettled.Delete(agent.UID)
	prefix := string(agent.UID) + "/"
	r.busWalkMigrationNoted.Range(func(k, _ any) bool {
		if key, ok := k.(string); ok && strings.HasPrefix(key, prefix) {
			r.busWalkMigrationNoted.Delete(k)
		}
		return true
	})
}

// a2aBusWalkDone reports whether the walk is over at target: unless this
// operator rendered target as a step and hasn't yet seen it pass its gate. A
// bus found on target (a fresh install, an operator restart) is done; after
// a restart in the middle of the last step's roll, that reports Current
// before the roll ends, which only the step's own gate would catch.
func (r *PlatformAgentReconciler) a2aBusWalkDone(agent *agentv1alpha1.PlatformAgent, target a2aBusServerVersion) bool {
	v, ok := r.busWalkProgress.Load(agent.UID)
	if !ok {
		return true
	}
	p := v.(*a2aBusWalkProgress)
	return p.Hop != target || !p.Stepped || p.Done
}

// a2aBusHopImage is the image to keep rendering for hop: the live image when
// it is that version from the hop's own repository or the operator's (so a
// running bus isn't rolled to a respelling of what it runs, and an image
// edited into the StatefulSet isn't kept), else the operator's image when hop
// is its version, else the hop table's. A version neither has (an older pin
// the walk starts from) keeps the running image at that version from any
// repository, since nothing else can render it. "" when none has it. While
// A2A_NATS_HOP_IMAGES is ignored, walkA2ABusOn also keeps a live step image
// from the list's or the operator's registry path (a2aBusIgnoredListMayKeep).
func a2aBusHopImage(hop a2aBusServerVersion, live, target string, hops []a2aBusHop) string {
	own := ""
	if v, ok := a2aBusImageVersion(target); ok && v == hop {
		own = target
	}
	for _, h := range hops {
		if own == "" && h.Version == hop {
			own = h.Image
		}
	}
	if v, ok := a2aBusImageVersion(live); ok && v == hop {
		repo := a2aBusImageRepository(live)
		// With no image of its own for hop (a version below the first hop),
		// the running image at the recorded version is the only one there is:
		// the stores and the image agree, so it's kept and the walk steps on
		// to the operator's own hop from it.
		if own == "" || repo == a2aBusImageRepository(target) || repo == a2aBusImageRepository(own) {
			return live
		}
	}
	return own
}

// a2aBusIgnoredListMayKeep reports whether live, the StatefulSet's image,
// comes from a repository the ignored A2A_NATS_HOP_IMAGES names (read as
// version=image pairs, whatever made the list fail), or from the operator's
// own registry path (directly under want's repository without its last
// segment, where a mirror's hop images sit).
func a2aBusIgnoredListMayKeep(live, want string) bool {
	repo := a2aBusImageRepository(live)
	for _, entry := range strings.Split(os.Getenv(a2aNATSHopImagesEnvVar), ",") {
		if _, image, ok := strings.Cut(strings.TrimSpace(entry), "="); ok && image != "" && a2aBusImageRepository(strings.TrimSpace(image)) == repo {
			return true
		}
	}
	own := a2aBusImageRepository(want)
	dir := own[:strings.LastIndex(own, "/")+1]
	// Directly under that path only, as hop images are mirrored there; a
	// repository nested deeper isn't the operator's.
	return strings.HasPrefix(repo, dir) && !strings.Contains(strings.TrimPrefix(repo, dir), "/")
}

// a2aBusHopEntry is the hop table's image for hop, below target; "" for the
// operator's own version or one the table doesn't list.
func a2aBusHopEntry(hop, target a2aBusServerVersion, hops []a2aBusHop) string {
	if hop == target {
		return ""
	}
	for _, h := range hops {
		if h.Version == hop {
			return h.Image
		}
	}
	return ""
}

// a2aBusImageNeverStarted reports whether at least one bus pod names image
// for its server container and none of them has started it
// (a2aBusContainerStarted). Pods that can't be listed count as started.
func (r *PlatformAgentReconciler) a2aBusImageNeverStarted(ctx context.Context, agent *agentv1alpha1.PlatformAgent, image string) bool {
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{"app": a2aNATSName(agent)}); err != nil {
		return false
	}
	n := 0
	for i := range pods.Items {
		p := &pods.Items[i]
		named := false
		for _, c := range p.Spec.Containers {
			if c.Name == a2aNATSServerContainer && c.Image == image {
				named = true
			}
		}
		if !named {
			continue
		}
		if a2aBusContainerStarted(p) {
			return false
		}
		n++
	}
	return n > 0
}

// a2aBusWalkStep is what the walk renders this reconcile.
type a2aBusWalkStep struct {
	decision a2aBusImageDecision
	version  a2aBusVersionState
	// done is the walk finished: the bus is current on target.
	done bool
}

// a2aBusRecordAhead: the record names a version neither the hop table nor
// the running bus has, over a bus running another version.
const a2aBusRecordAhead = "RecordNotRunning"

// walkA2ABus decides one reconcile of the walk from start, the version the
// bus has run (the record, or the live image's when there is none, in which
// case seeded is that record to write), toward target. The hop is start. It
// is kept until readA2ABusWalkGate has passed a2aBusWalkDwell reads in a row,
// and never while a bus migration holds provisioning. The next step's
// version is recorded before it is rendered, as the guard does. At target
// the gate is read until it holds, and the walk is done.
// While A2A_NATS_HOP_IMAGES is ignored, the condition says so and why.
func (r *PlatformAgentReconciler) walkA2ABus(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, start a2aBusServerVersion, seeded *a2aBusVersionRecord, target a2aBusServerVersion, want, live string, configRolls bool, srv a2aBusServers) a2aBusWalkStep {
	hops, ignored := a2aBusHopsRead()
	step := r.walkA2ABusOn(ctx, agent, sts, start, seeded, target, want, live, configRolls, srv, hops, ignored == nil)
	// Hop images apply below the operator's own version only.
	if ignored != nil && start != target && (step.version.reason == a2aBusVersionReasonStepping || step.version.reason == a2aBusVersionReasonHopStuck) {
		step.version.message += " " + a2aBusHopsIgnoredNote(ignored)
	}
	return step
}

// hopsSet is whether hops is the list A2A_NATS_HOP_IMAGES gave, not the
// operator's own hops in its place.
func (r *PlatformAgentReconciler) walkA2ABusOn(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, start a2aBusServerVersion, seeded *a2aBusVersionRecord, target a2aBusServerVersion, want, live string, configRolls bool, srv a2aBusServers, hops []a2aBusHop, hopsSet bool) a2aBusWalkStep {
	hop := start
	keep := a2aBusHopImage(hop, live, want, hops)
	// While A2A_NATS_HOP_IMAGES is ignored, hops is the operator's own, which
	// an install that mirrors its images may not reach: the image the
	// StatefulSet names for a step below the operator's version is kept, so
	// servers that run aren't rolled onto them, when the ignored list or the
	// operator's own registry path names its repository. An image edited in
	// from elsewhere is replaced, as with a list that reads. A step the
	// StatefulSet doesn't name yet takes the operator's hop.
	if v, ok := a2aBusImageVersion(live); !hopsSet && ok && v == hop && hop != target && a2aBusIgnoredListMayKeep(live, want) {
		keep = live
	}
	next, more := nextA2ABusStep(hop, target, want, hops)
	progress := r.busWalkProgressOf(agent, hop)
	now := a2aBusWalkNow()
	if keep == "" {
		// The guard's one read of the servers decides here too.
		if live != "" && !srv.read {
			srv = r.readA2ABusServers(ctx, agent, sts)
		}
		if live != "" && !srv.allRun(hop) {
			// The record names a version nothing renders, over a bus running
			// an image that isn't it (another version, or one whose tag says
			// none): stepping from the record could start a server lines
			// away from the stores. The bus is held, as the guard holds it on
			// a record it can't use. The guard has already raised the record
			// to the newest server it could read, so the hold's advice (an
			// image at the record) is never below a server that runs. If a
			// server can't be read now, the newest isn't known, and the bus
			// is held without advice until every server answers.
			if !srv.known {
				return a2aBusWalkStep{decision: a2aBusImageDecision{Refused: a2aBusServersUnread, Live: live, Record: seeded}}
			}
			return a2aBusWalkStep{decision: a2aBusImageDecision{Refused: a2aBusRecordAhead, Live: live, Record: seeded}}
		}
		// No bus runs (the StatefulSet is gone, the volumes kept), or every
		// server runs the recorded version from an image the operator can't
		// render again (its own newer image set by hand below the first
		// step): the stores were last written by the recorded version, so the
		// next hop up is the one step a server may take from them.
		*progress = a2aBusWalkProgress{Hop: next.Version, Stepped: true, StepAt: now}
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
	if configRolls {
		// The bus config changes on this reconcile, which rolls the bus: the
		// roll goes alone, at the version the bus runs, and the step waits
		// for the gate to hold again after it.
		progress.Passes = 0
		stay.version = a2aBusSteppingState(hop, target, next.Version, "rolls its new config at that version before the next step")
		return stay
	}
	// A step's image that no server has started is replaced by the step's
	// entry when that differs (a corrected tag or digest, or a mirror):
	// nothing runs it, so there's no running server to respell. It is judged
	// per pod, so a pod that ran the image and was replaced by one that can't
	// pull it counts as never started; the entry is the same version, so the
	// stores are safe either way. Only a list someone set counts as entries
	// (an ignored one leaves the operator's own hops, which a mirrored install
	// may not reach), and the operator's own image, the last step, is left to
	// the guard. It waits, like a step, for a migration or a config roll.
	if own := a2aBusHopEntry(hop, target, hops); hopsSet && live != "" && keep == live && own != "" && own != live && r.a2aBusImageNeverStarted(ctx, agent, live) {
		stay.decision.Image = own
	}
	if progress.StepAt.IsZero() {
		progress.StepAt = now
	}
	gate := r.readA2ABusWalkGateFrom(ctx, agent, sts, hop, srv)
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
	if gate.Pass {
		progress.PassedAt = now
	}
	if progress.Passes >= a2aBusWalkDwell {
		if !more {
			progress.Done = true
			stay.version = a2aBusCurrentState(target)
			stay.done = true
			return stay
		}
		*progress = a2aBusWalkProgress{Hop: next.Version, Stepped: true, StepAt: now}
		return a2aBusWalkStep{
			decision: a2aBusImageDecision{Image: next.Image, Record: &a2aBusVersionRecord{Version: next.Version}},
			version:  a2aBusSteppingState(next.Version, target, nextAfter(next.Version, target, want, hops), ""),
		}
	}
	// The stuck clock runs from when the hop's roll finished, or its gate
	// last passed; for a roll that never finishes (a pod that can't pull the
	// hop's image), from the step once the roll has had as long to finish.
	since := progress.SettledAt
	if since.IsZero() {
		since = progress.StepAt.Add(a2aBusWalkStuckAfter)
	}
	if progress.PassedAt.After(since) {
		since = progress.PassedAt
	}
	if !gate.Pass && !since.IsZero() && now.Sub(since) >= a2aBusWalkStuckAfter {
		stay.version = a2aBusVersionState{
			status: metav1.ConditionFalse,
			reason: a2aBusVersionReasonHopStuck,
			message: fmt.Sprintf("The A2A bus is stepping its NATS server to %s, one version at a time, and its step to %s hasn't had every server current for %s or more after its roll: %s. Check that the %s image pulled on every bus pod (a mirrored install needs every hop image), and that the bus has a quorum of running, current servers. The operator keeps the bus on that step, a version upstream supports, and takes the next by itself once they are; a pod that never pulled its image retries on its own once the image is there. To use another reference instead, change the step's entry in a2aBus.hopImages (%s) to an image of the same version: the operator renders it while no server has started the image the step renders. Once the StatefulSet names it, delete the pod stuck on the old image, which an OrderedReady StatefulSet doesn't replace while it was never Ready: it comes back on the new reference unless a partition above its ordinal is set. If a server has started on the old image, the operator keeps it; a tag or digest corrected in the same repository then goes on the StatefulSet's nats container by hand. That isn't the %s fix-up for a pinned image that never pulled: the step's version stays the same, so it needs no partition step and no image set back.",
				target, hop, a2aBusWalkStuckAfter, gate.Failed, hop, a2aNATSHopImagesEnvVar, a2aBusImageHeldConditionType),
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
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusServerVersionConditionType)
	if existing != nil && existing.Reason == s.reason && (s.reason == a2aBusVersionReasonHopStuck || existing.Message == s.message) {
		// A stuck hop warns when it turns stuck, not each time its failing
		// signal's detail changes; a floor breach when its message does.
		return
	}
	r.recordEvent(agent, corev1.EventTypeWarning, s.reason, s.message)
}

// a2aBusWalking reports whether the bus is stepping toward the operator's
// version: the record readable and below it, or at it and not yet gated or
// not yet settled (the last read of the servers found one behind the record,
// or there has been no read since the operator started: #8986), and the
// operator's image not one someone pinned.
func (r *PlatformAgentReconciler) a2aBusWalking(agent *agentv1alpha1.PlatformAgent) bool {
	pinned, wantV, _ := a2aBusPinned(a2aNATSImage())
	if pinned {
		return false
	}
	rec, err := a2aBusVersionRecordOf(agent)
	if err != nil || rec == nil {
		return false
	}
	return rec.Version.Less(wantV) || (rec.Version == wantV && (!r.a2aBusWalkDone(agent, wantV) || !r.a2aBusServersSettled(agent)))
}

// a2aBusRollInFlight says why a bus migration or reshape waits for the bus
// StatefulSet's roll, "" when none is under way: the walk counts as done
// once the record reaches the operator's version, which a server read
// raises before the roll to it finishes, and an operator that restarted
// during the walk's last roll has no walk progress to go on (#8986). Only a
// walked bus is held (a record, not a pin). A roll counts while the
// controller hasn't observed the spec, its current revision isn't the
// update revision (which it becomes only once every server is updated and
// Ready, so a stuck roll holds too), or a pod that isn't terminating is on
// another revision (a roll reverted to the current one). A server that isn't
// Ready, or is terminating or missing, on a settled revision doesn't, since a
// shrink is how a person brings such a bus down. key names the roll, for an Event once per roll.
func (r *PlatformAgentReconciler) a2aBusRollInFlight(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (msg, key string) {
	if pinned, _, _ := a2aBusPinned(a2aNATSImage()); pinned {
		return "", ""
	}
	if rec, err := a2aBusVersionRecordOf(agent); err != nil || rec == nil {
		return "", ""
	}
	sts := &appsv1.StatefulSet{}
	name := a2aNATSName(agent)
	switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, sts); {
	case apierrors.IsNotFound(err):
		return "", ""
	case err != nil:
		return fmt.Sprintf("waiting for the bus StatefulSet %s to be read (%v)", name, err), "unread"
	}
	want := int32(1)
	if sts.Spec.Replicas != nil {
		want = *sts.Spec.Replicas
	}
	st := sts.Status
	// The revisions say whether a roll is under way. Only a StatefulSet that
	// reports none is judged by its updated count: on a settled revision, a
	// pod left Terminating or missing isn't counted as updated, and that is
	// no roll.
	settled := st.CurrentRevision == st.UpdateRevision
	switch {
	case st.UpdateRevision == "":
		settled = st.UpdatedReplicas >= want
	case settled && st.UpdatedReplicas < want:
		// current == update with servers not updated: pods missing or
		// terminating, which is no roll, or a roll reverted to the current
		// revision (kubectl rollout undo, or the guard's repair back to the
		// recorded image), whose revision is reused while pods on the
		// abandoned one still roll back. Each pod says which.
		pods := &corev1.PodList{}
		if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{"app": name}); err != nil {
			return fmt.Sprintf("waiting for the bus pods of %s to be read (%v)", name, err), "unread"
		}
		for _, p := range pods.Items {
			if p.DeletionTimestamp == nil && p.Labels[appsv1.ControllerRevisionHashLabelKey] != st.UpdateRevision {
				settled = false
				break
			}
		}
	}
	if st.ObservedGeneration >= sts.Generation && settled {
		return "", ""
	}
	msg = fmt.Sprintf("waiting for the bus StatefulSet %s to finish rolling out: %d of %d updated, %d ready", name, st.UpdatedReplicas, want, st.ReadyReplicas)
	if st.UpdatedReplicas >= want && st.ObservedGeneration >= sts.Generation {
		// Every server took the new revision; the StatefulSet controller
		// completes the roll only once each is Ready.
		msg += " (it completes once every server on the new revision is Ready)"
	}
	if a2aBusRollFrozen(sts) {
		// The operator paused this roll itself while the version guard holds
		// (#8688); A2ABusImageHeld says why.
		msg += "; the operator has paused that roll over an image that would move a server unsafely (A2ABusImageHeld, or A2ABusServerVersion RollPaused, says why)"
	}
	return msg, fmt.Sprintf("%d/%s", sts.Generation, st.UpdateRevision)
}

// a2aBusWalkHoldsARequest reports whether a person has asked for something
// a2aBusWalking holds: a busReplicas count other than the one the bus runs,
// or a bus reshape whose nonce hasn't been consumed.
func (r *PlatformAgentReconciler) a2aBusWalkHoldsARequest(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	if limits := agentTuning(agent); limits != nil && limits.BusReplicas != nil {
		if running := int(agent.Status.BusReplicas); running != 0 && *limits.BusReplicas != running {
			return true
		}
	}
	nonce := agent.Annotations[a2aBusReshapeAnnotation]
	return nonce != "" && !r.busReshapeConsumed(ctx, agent, nonce)
}

// a2aBusRollInFlightForStart is a2aBusRollInFlight for a busReplicas change
// that would start a run: "" when the counts agree or no run would start (a
// run under way, whose own phases roll the bus, or a Failed one waiting for
// a person).
func (r *PlatformAgentReconciler) a2aBusRollInFlightForStart(ctx context.Context, agent *agentv1alpha1.PlatformAgent, running, want int) (msg, key string) {
	if running == 0 || want == running || !busMigrationWouldStart(agent, want) {
		return "", ""
	}
	return r.a2aBusRollInFlight(ctx, agent)
}

// noteBusMigrationWaitsForRoll says, once per roll, that a busReplicas
// change waits for the bus StatefulSet's roll to finish.
func (r *PlatformAgentReconciler) noteBusMigrationWaitsForRoll(agent *agentv1alpha1.PlatformAgent, want, running int, msg, key string) {
	if _, seen := r.busWalkMigrationNoted.LoadOrStore(fmt.Sprintf("%s/roll/%s", agent.UID, key), true); seen {
		return
	}
	r.recordEvent(agent, corev1.EventTypeNormal, reasonA2ABusMigrationWaitsForWalk,
		fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d; the migration is %s", want, running, msg))
}

// noteBusMigrationWaitsForWalk says, once per recorded hop, that a
// busReplicas change waits for the version walk.
func (r *PlatformAgentReconciler) noteBusMigrationWaitsForWalk(agent *agentv1alpha1.PlatformAgent, want, running int) {
	if !busMigrationWouldStart(agent, want) {
		// A run under way, or a Failed one waiting for a person: no run
		// would start, so none waits.
		return
	}
	rec, _ := a2aBusVersionRecordOf(agent)
	target, _ := a2aBusImageVersion(a2aNATSImage())
	key := fmt.Sprintf("%s/%s", agent.UID, rec.Version)
	msg := fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d; the migration starts once the bus has stepped its NATS server from %s to %s", want, running, rec.Version, target)
	if rec.Version == target {
		// At the operator's version, the walk waits for a read of the
		// servers to find every one that answers on it (#8986).
		key = fmt.Sprintf("%s/settle/%s", agent.UID, rec.Version)
		msg = fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d; the migration starts once a read of the bus servers finds every one that answers on NATS server %s", want, running, target)
	}
	if _, seen := r.busWalkMigrationNoted.LoadOrStore(key, true); seen {
		return
	}
	r.recordEvent(agent, corev1.EventTypeNormal, reasonA2ABusMigrationWaitsForWalk, msg)
}

// reasonA2ABusMigrationWaitsForWalk is the Event a busReplicas change gets
// while the version walk is under way.
const reasonA2ABusMigrationWaitsForWalk = "A2ABusMigrationWaitsForVersionWalk"

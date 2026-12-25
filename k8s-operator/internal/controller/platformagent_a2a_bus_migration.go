package controller

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	goerrors "errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
)

// The A2A bus migration (#4225): converting an existing bus between one NATS
// server and three without emptying it. This file holds the run's phases and
// the one function that moves between them; the reconcile that observes each
// phase's work and renders what a phase needs builds on it.

// busMigrationConvertDeadline is the Converting phase's own deadline, from
// when it begins (status.busMigration.phaseDeadline). The phase only waits
// for three servers to be Ready and in one JetStream meta group
// (busMigrationMetaHolds), which takes minutes where they can be scheduled
// and never happens where they cannot (a node short of the hostname
// spread). It waits write-frozen with the bus's only copy on the
// staging claim, so a conversion that cannot finish turns back in this
// time rather than at the run's two-hour deadline.
const busMigrationConvertDeadline = 15 * time.Minute

// busMigrationNameHashLength is how many hex characters of a hash stand in
// for the run in an object name that would otherwise be too long
// (busMigrationWorkloadName).
const busMigrationNameHashLength = 10

// busMigrationStepInfixFmt makes the part between the agent's name and the
// run in the name of a step's objects (busMigrationWorkloadName). The run
// Secret has its own infix, agentv1alpha1.BusRunSecretInfix.
const busMigrationStepInfixFmt = "-bus-%s-"

const (
	errNoStreamPolicyFmt        = "no stream policy for %s"
	errOperatorBusConnectFmt    = "connecting to the bus at %s as the operator: %w"
	operatorBusConnName         = "kubeagents-operator"
	operatorInboxPrefix         = "_INBOX." + a2aOperatorBusUser
	busMigrationSettledReason   = "BusMigrationSettled"
	busMigrationSettledEventFmt = "the A2A bus migration's restored streams reached three replicas, every replica current at or above its snapshot's last sequence and every restored durable consumer answering from its leader, in %s of settle wait"
)

// busMigrationLeg is the direction of a run.
type busMigrationLeg string

const (
	// busMigrationShrink is three servers to one, in place: every stream is
	// led by server 0 and scaled to R1 while the bus is still a cluster,
	// then the bus renders one server. Writes keep flowing.
	busMigrationShrink busMigrationLeg = "ThreeToOne"
	// busMigrationGrow is one server to three, by snapshot and restore,
	// behind a write freeze.
	busMigrationGrow busMigrationLeg = "OneToThree"
	// busMigrationReshape recreates TASKS at the width the CR renders, at
	// the server count the bus runs, by snapshot and restore behind a write
	// freeze: JetStream never changes a stream's max_consumers after it is
	// created. Started only by a person, with the bus-reshape annotation
	// (maybeStartBusReshape). Its phases are only names #6479's operator knows
	// (busReshapePhases), so an operator rolled back to that release holds
	// the run, with an identity in the frozen map for every pod it has.
	busMigrationReshape busMigrationLeg = "Reshape"
)

// busReshapePhases is every phase the Reshape leg may be in: the names the
// operator that first held unknown legs (#6479) knows, so a rollback to it
// holds a reshape in any of them. TestTheReshapeLegUsesOnlyPhasesTheHoldKnows
// holds the step table to it.
var busReshapePhases = []busMigrationPhase{
	busMigrationFreezing, busMigrationSnapshot, busMigrationHashing, busMigrationClearing,
	busMigrationRestoring, busMigrationRollingBack, busMigrationRollbackRestoring, busMigrationReleasing,
	busMigrationDone, busMigrationAbandoned, busMigrationFailed,
}

// busMigrationLegKnown reports a leg this operator runs. Any other leg is a
// run a newer operator started (the CRD's enum names legs this one does not
// run, so a rollback mid-run can find one): it is held, never advanced
// (holdUnknownBusMigrationLeg).
func busMigrationLegKnown(leg busMigrationLeg) bool {
	return leg == busMigrationGrow || leg == busMigrationShrink || leg == busMigrationReshape
}

// busMigrationPhase is where a run is.
type busMigrationPhase string

const (
	busMigrationPinning           busMigrationPhase = "Pinning"           // shrink: the pin Job runs
	busMigrationShrinking         busMigrationPhase = "Shrinking"         // shrink: one server rendered, waiting for it
	busMigrationUnpinning         busMigrationPhase = "Unpinning"         // shrink failed before the shrink: streams back to R3
	busMigrationFreezing          busMigrationPhase = "Freezing"          // grow: only the migration's principals admitted
	busMigrationSnapshot          busMigrationPhase = "Snapshotting"      // grow: the snapshot pod stages every stream
	busMigrationHashing           busMigrationPhase = "Hashing"           // grow: the operator's hashing pod digests the stage
	busMigrationClearing          busMigrationPhase = "Clearing"          // grow: the streams deleted ahead of the conversion, or of the rollback after a failed restore
	busMigrationConverting        busMigrationPhase = "Converting"        // grow: three servers rendered, waiting for them
	busMigrationRestoring         busMigrationPhase = "Restoring"         // grow: the restore pod restores, raises to R3 and waits for it to settle
	busMigrationRollingBack       busMigrationPhase = "RollingBack"       // grow failed in or after the conversion: one server rendered again
	busMigrationRollbackRestoring busMigrationPhase = "RollbackRestoring" // grow: the same snapshot restored into one server
	busMigrationReleasing         busMigrationPhase = "Releasing"         // grow: the freeze lifted
	busMigrationDone              busMigrationPhase = "Done"              // converted, data kept
	busMigrationAbandoned         busMigrationPhase = "Abandoned"         // not converted; the bus runs as before, data kept
	busMigrationFailed            busMigrationPhase = "Failed"            // stopped where a person has to act
)

// busMigrationOutcome is what a pass observed of the current phase's work.
type busMigrationOutcome int

const (
	busMigrationPending   busMigrationOutcome = iota // still running
	busMigrationSucceeded                            // the phase's work completed
	busMigrationErred                                // the phase's work failed, or the run passed its deadline
)

// busMigrationStep is one transition: the next phase, whether the run is
// converting (Releasing after a success) or abandoning (Releasing after a
// rollback), and for Failed the manual step the condition names.
type busMigrationStep struct {
	next       busMigrationPhase
	abandoning bool
	manual     string
}

// nextBusMigrationPhase moves a run on. Failure is bounded: nothing leaves an
// install write-frozen unless the automatic way back has itself failed.
//   - Three to one, failing before the shrink: the pinned streams go back to
//     R3 and the bus stays three servers (Abandoned).
//   - One to three, failing before the conversion: the freeze is lifted and
//     the bus stays one server (Abandoned); nothing has changed.
//   - One to three, failing in the conversion or after it: one server is
//     rendered again and the same snapshot restored into it, then the
//     freeze is lifted (Abandoned). A failed restore first clears the
//     cluster's partial copies; a failed conversion has none to clear.
//   - A failed undo or rollback stops at Failed, frozen for one to three,
//     with the step a person has to take; so does a failure with no way
//     back, after the shrink or in Releasing, where the bus stays at the
//     count it reached.
//
// abandoning carries whether the run is already on its way back, which
// Releasing needs to tell Done from Abandoned.
func nextBusMigrationPhase(leg busMigrationLeg, phase busMigrationPhase, abandoning bool, outcome busMigrationOutcome) busMigrationStep {
	stay := busMigrationStep{next: phase, abandoning: abandoning}
	if outcome == busMigrationPending {
		return stay
	}
	ok := outcome == busMigrationSucceeded
	switch leg {
	case busMigrationShrink:
		switch phase {
		case busMigrationPinning:
			if ok {
				return busMigrationStep{next: busMigrationShrinking}
			}
			return busMigrationStep{next: busMigrationUnpinning, abandoning: true}
		case busMigrationShrinking:
			if ok {
				return busMigrationStep{next: busMigrationDone}
			}
			return busMigrationStep{next: busMigrationFailed, manual: "server 0 did not come up alone after the shrink; its store holds every stream at R1: check the a2a-nats-0 pod, and once it serves, give the run up to allow another migration"}
		case busMigrationUnpinning:
			if ok {
				return busMigrationStep{next: busMigrationAbandoned, abandoning: true}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "streams pinned to R1 on server 0 could not be raised back to R3; the bus is three servers with some single-copy streams"}
		}
	case busMigrationReshape:
		// One to three's walk without the conversion: TASKS is cleared and
		// restored at the count the bus runs. The way back is the same
		// as one to three's, at that count.
		if phase == busMigrationClearing && ok && !abandoning {
			return busMigrationStep{next: busMigrationRestoring}
		}
		switch phase {
		case busMigrationClearing:
			if ok {
				return busMigrationStep{next: busMigrationRollingBack, abandoning: true}
			}
			if abandoning {
				return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "deleting the partially restored TASKS before the rollback failed; the bus is write-frozen and the snapshot is kept on the staging volume"}
			}
			return busMigrationStep{next: busMigrationFailed, manual: "deleting TASKS before its restore failed; the bus is write-frozen and the snapshot is kept on the staging volume"}
		case busMigrationRollingBack:
			if ok {
				return busMigrationStep{next: busMigrationRollbackRestoring, abandoning: true}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "the bus did not come back up for the rollback; it is write-frozen and the snapshot is kept on the staging volume: check the a2a-nats pods (docs: bus migration runbook)"}
		case busMigrationRollbackRestoring:
			if ok {
				return busMigrationStep{next: busMigrationReleasing, abandoning: true}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "restoring TASKS as it was failed; the bus is write-frozen and the snapshot is kept on the staging volume: see the bus migration runbook"}
		}
		return nextBusMigrationPhase(busMigrationGrow, phase, abandoning, outcome)
	case busMigrationGrow:
		switch phase {
		case busMigrationFreezing, busMigrationSnapshot, busMigrationHashing:
			if ok {
				return busMigrationStep{next: map[busMigrationPhase]busMigrationPhase{
					busMigrationFreezing: busMigrationSnapshot,
					busMigrationSnapshot: busMigrationHashing,
					busMigrationHashing:  busMigrationClearing,
				}[phase]}
			}
			// Nothing has changed yet: lift the freeze, stay one server.
			return busMigrationStep{next: busMigrationReleasing, abandoning: true}
		case busMigrationClearing:
			// Going forward, the single server's streams are deleted (the
			// snapshot, pinned by the hash, holds them) so it joins the
			// cluster with nothing on disk or reserved; on the way back the
			// cluster's partial copies are, so the server left alone holds
			// no replica of a stream it cannot recover. A failed clear stops
			// for a person, with everything it needs kept: a retry clears
			// again, and streams already gone count as cleared.
			if ok {
				if abandoning {
					return busMigrationStep{next: busMigrationRollingBack, abandoning: true}
				}
				return busMigrationStep{next: busMigrationConverting}
			}
			if abandoning {
				return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "deleting the partial streams on the three servers before the rollback failed; the bus is write-frozen at three servers and the snapshot is kept on the staging volume"}
			}
			return busMigrationStep{next: busMigrationFailed, manual: "deleting the single server's streams before the conversion failed; the bus is write-frozen at one server and the snapshot is kept on the staging volume"}
		case busMigrationConverting:
			if ok {
				return busMigrationStep{next: busMigrationRestoring}
			}
			// No restore has run, so the cluster holds no stream to clear (the
			// forward clear emptied server 0 and the provision Job is held),
			// and a clear on three servers that never all came up would need
			// a quorum they may not have. Straight back to one server, whose
			// init step removes the cluster metadata it kept
			// (a2aNATSStaleMetaContainer); the forward clear's record still
			// names every stream, which lets the rollback's restore start.
			return busMigrationStep{next: busMigrationRollingBack, abandoning: true}
		case busMigrationRestoring:
			if ok {
				return busMigrationStep{next: busMigrationReleasing}
			}
			return busMigrationStep{next: busMigrationClearing, abandoning: true}
		case busMigrationRollingBack:
			if ok {
				return busMigrationStep{next: busMigrationRollbackRestoring, abandoning: true}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "the bus did not come back up as one server for the rollback; it is write-frozen and its snapshot is kept on the staging volume: check the a2a-nats-0 pod (docs: bus migration runbook)"}
		case busMigrationRollbackRestoring:
			if ok {
				return busMigrationStep{next: busMigrationReleasing, abandoning: true}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: true, manual: "restoring the snapshot into one server failed; the bus is write-frozen and the snapshot is kept on the staging volume: see the bus migration runbook"}
		case busMigrationReleasing:
			if ok {
				if abandoning {
					return busMigrationStep{next: busMigrationAbandoned, abandoning: true}
				}
				return busMigrationStep{next: busMigrationDone}
			}
			return busMigrationStep{next: busMigrationFailed, abandoning: abandoning, manual: "the servers did not come back with the static logins after the freeze: check the a2a-nats pods (docs: bus migration runbook)"}
		}
	}
	return stay
}

// busMigrationFrozen reports whether a phase holds the write freeze: only
// the migration's principals reach the bus. Three to one never freezes. A
// leg this operator does not know keeps the freeze in every phase that is
// not over: it may have deleted streams it has not put back, and lifting
// the freeze would let the provision Job and the workloads write over them.
func busMigrationFrozen(leg busMigrationLeg, phase busMigrationPhase) bool {
	if leg == busMigrationShrink {
		return false
	}
	switch phase {
	case busMigrationDone, busMigrationAbandoned:
		return false
	}
	return true
}

// busMigrationTerminal reports a phase no pass moves on from.
func busMigrationTerminal(phase busMigrationPhase) bool {
	return phase == busMigrationDone || phase == busMigrationAbandoned || phase == busMigrationFailed
}

// busMigrationReplicas is the server count the bus renders in a phase. Three
// to one keeps three until it shrinks; one to three keeps one until it
// converts, and a rollback renders one again. A run that ended keeps the
// count it ended on: the new one when Done, the old one when Abandoned or
// when it failed on its way back.
// busMigrationRunReplicas is the count a run renders: its phase's, and for a
// Failed run the phase it failed in, so it stays where it stopped (a clear
// that failed on three servers is not shrunk onto their partial copies).
func busMigrationRunReplicas(run *agentv1alpha1.BusMigrationStatus) int {
	leg, phase := busMigrationLeg(run.Leg), busMigrationPhase(run.Phase)
	if phase == busMigrationFailed && run.FailedIn != "" {
		phase = busMigrationPhase(run.FailedIn)
	}
	return busMigrationReplicas(leg, phase, run.Abandoning)
}

func busMigrationReplicas(leg busMigrationLeg, phase busMigrationPhase, abandoning bool) int {
	from, to := 3, 1
	if leg == busMigrationGrow {
		from, to = 1, 3
	}
	switch phase {
	case busMigrationShrinking, busMigrationConverting, busMigrationRestoring, busMigrationDone:
		return to
	case busMigrationClearing:
		// Before the conversion, one server; before the rollback, the
		// cluster, still three.
		if abandoning {
			return to
		}
		return from
	case busMigrationReleasing:
		if abandoning {
			return from
		}
		return to
	case busMigrationFailed:
		// Where it stopped: a run that failed on its way back is at the old
		// count; one that failed going forward is at the new one, which is
		// where its streams are (three to one after the shrink: server 0
		// alone, at R1; one to three in Releasing: a converted cluster at R3).
		if abandoning {
			return from
		}
		return to
	}
	return from
}

// jobOutcome reads a migration Job's outcome from its conditions.
func jobOutcome(job *batchv1.Job) busMigrationOutcome {
	for _, c := range job.Status.Conditions {
		if c.Status != corev1.ConditionTrue {
			continue
		}
		switch c.Type {
		case batchv1.JobComplete:
			return busMigrationSucceeded
		case batchv1.JobFailed:
			return busMigrationErred
		}
	}
	return busMigrationPending
}

// jobDeadlineExceeded reports a Job the API server stopped at its
// activeDeadlineSeconds, which the run's deadline sets.
func jobDeadlineExceeded(job *batchv1.Job) bool {
	for _, c := range job.Status.Conditions {
		if c.Type == batchv1.JobFailed && c.Status == corev1.ConditionTrue && c.Reason == batchv1.JobReasonDeadlineExceeded {
			return true
		}
	}
	return false
}

// withDeadline turns a pending outcome into a failure once the run is past
// its deadline.
func withDeadline(outcome busMigrationOutcome, deadline, now time.Time) busMigrationOutcome {
	if outcome == busMigrationPending && !deadline.IsZero() && now.After(deadline) {
		return busMigrationErred
	}
	return outcome
}

// busMigrationWorkName names a run's Job or pod for its current attempt: the
// run's own name until it is retried, then suffixed with the retry, so a
// retry runs fresh work and is never read off the attempt that failed. Its
// ServiceAccounts, staging claim and run Secret keep the run's name, which a
// retry reuses.
func busMigrationWorkName(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, name string) string {
	return busMigrationWorkloadName(agent, name, busMigrationAttemptID(run.RunID, len(run.Retries)))
}

// busMigrationAttemptID is the ID a run's attempt names its work with: the
// run's own for the first, suffixed with the retry after.
func busMigrationAttemptID(runID string, retry int) string {
	if retry == 0 {
		return runID
	}
	return fmt.Sprintf("%s-r%d", runID, retry)
}

// busMigrationWorkloadName names a run's objects: its Jobs and pods (through
// busMigrationWorkName), its ServiceAccounts, staging claim and run Secret.
// A Job's name goes into its pods' job-name label, which takes 63
// characters, and the run ID alone is about 15, so a long agent name made a
// Job the API server refused. A name past 63 keeps the agent name's start
// and the step, and ends in a hash of the whole name in place of the run:
// still one name per agent, step, run and attempt, the same on every pass.
// A name that fits is unchanged, so a run under way keeps its objects
// across an upgrade.
func busMigrationWorkloadName(agent *agentv1alpha1.PlatformAgent, step, runID string) string {
	return busMigrationInfixName(agent, fmt.Sprintf(busMigrationStepInfixFmt, step), runID)
}

// busMigrationInfixName is the agent's name, the infix of a step and the
// run, shortened as busMigrationWorkloadName says.
func busMigrationInfixName(agent *agentv1alpha1.PlatformAgent, infix, runID string) string {
	name := agent.Name + infix + runID
	if len(name) <= maxLabelValueLength {
		return name
	}
	sum := sha256.Sum256([]byte(name))
	suffix := infix + hex.EncodeToString(sum[:])[:busMigrationNameHashLength]
	prefix := agent.Name[:min(len(agent.Name), max(maxLabelValueLength-len(suffix), 0))]
	return strings.TrimRight(prefix, "-.") + suffix
}

// busNATSRolledOutAt reports the bus StatefulSet rolled out at replicas: the
// spec asks for that count and every server is updated and Ready, as of the
// generation the controller observed.
func busNATSRolledOutAt(sts *appsv1.StatefulSet, replicas int32) bool {
	return sts.Spec.Replicas != nil && *sts.Spec.Replicas == replicas &&
		sts.Status.ObservedGeneration >= sts.Generation &&
		sts.Status.ReadyReplicas == replicas && sts.Status.UpdatedReplicas == replicas
}

// busMigrationMetaHolds reports whether Converting must wait for the JetStream
// meta group before Restoring starts. Ready is not enough: a cluster member's
// readiness probe passes once JetStream is enabled (a2aNATSReadinessPath), so
// the third server can be Ready before it has joined the meta group, and the
// restore's raise to three replicas is then refused (no suitable peers,
// peer offline) until its retries run out and the run rolls back from
// Restoring. Holding here keeps that wait inside Converting's own deadline,
// where turning back needs no clear. As for the provision Job
// (checkA2ABusMeta), a server not running holds and a verdict that can't be
// read does not: a monitor the operator can't reach must not turn back every
// migration. Nothing is restarted here; the migration owns the bus's pods.
func (r *PlatformAgentReconciler) busMigrationMetaHolds(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, replicas int) (bool, error) {
	views, err := r.readA2ABusServerViews(ctx, agent, sts)
	if err != nil {
		return false, err
	}
	v := judgeA2ABusMeta(views, replicas)
	switch {
	case !v.Known:
		ctrl.LoggerFrom(ctx).Info("bus migration: the meta group verdict is unknown; Converting is not held on it", "unreadable", v.Unreadable)
		return false, nil
	case len(v.Down) > 0:
		return true, nil
	case !v.Formed:
		ctrl.LoggerFrom(ctx).Info("bus migration: Converting waits for every server to join the JetStream meta group", "leader", v.Leader, "outside", v.Outside)
		return true, nil
	}
	return false, nil
}

// observeBusMigration reads the current phase's outcome from what runs:
// the phase's Job or pod, or the StatefulSet's rollout at the count the
// phase renders and, for a multi-server Converting, the JetStream meta
// group (busMigrationMetaHolds). late reports a Job or pod stopped at its
// deadline.
func (r *PlatformAgentReconciler) observeBusMigration(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (busMigrationOutcome, bool, error) {
	leg, phase := busMigrationLeg(run.Leg), busMigrationPhase(run.Phase)
	// foreign fails the phase on an object under the run's name that this
	// PlatformAgent does not control: its outcome, a hashing pod's digests
	// above all, is never read, and nothing is adopted.
	foreign := func(name string) (busMigrationOutcome, bool, error) {
		if run.Cause == "" {
			run.Cause = fmt.Sprintf("%s exists and is not this PlatformAgent's", name)
		}
		return busMigrationErred, false, nil
	}
	job := func(step string) (busMigrationOutcome, bool, error) {
		j := &batchv1.Job{}
		// Uncached, like every Job read here: a cached read would start a
		// cluster-wide Job informer (a2aReader).
		switch err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationWorkName(agent, run, step)}, j); {
		case errors.IsNotFound(err):
			return busMigrationPending, false, nil
		case err != nil:
			return busMigrationPending, false, err
		}
		if !metav1.IsControlledBy(j, agent) {
			return foreign(j.Name)
		}
		return jobOutcome(j), jobDeadlineExceeded(j), nil
	}
	if phase == busMigrationClearing {
		refused, err := r.busMigrationSnapshotKept(ctx, agent, run)
		if err != nil {
			return busMigrationPending, false, err
		}
		if refused != "" {
			if run.Cause == "" {
				run.Cause = "the snapshot is not intact, so nothing was cleared: " + refused
			}
			return busMigrationErred, false, nil
		}
	}
	if work := busMigrationRunWork(run); work.name != "" {
		if work.name == "snapshot" {
			// The snapshot goes only to this PlatformAgent's live claim
			// (ensureBusMigrationWorkloadFor creates nothing else).
			pvc := &corev1.PersistentVolumeClaim{}
			switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationStageClaim(agent, run.RunID)}, pvc); {
			case err == nil && !busStageClaimUsable(pvc, agent):
				return foreign("PersistentVolumeClaim " + pvc.Name + " (or it is being deleted)")
			case err != nil && !errors.IsNotFound(err):
				return busMigrationPending, false, err
			}
		}
		// The phase's identity must be this PlatformAgent's own: a
		// ServiceAccount someone else made under its name is never adopted.
		sa := &corev1.ServiceAccount{}
		switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationWorkloadName(agent, work.identity, run.RunID)}, sa); {
		case err == nil && !metav1.IsControlledBy(sa, agent):
			return foreign("ServiceAccount " + sa.Name)
		case err != nil && !errors.IsNotFound(err):
			return busMigrationPending, false, err
		}
		if !work.pod {
			return job(work.name)
		}
		pod, err := r.busMigrationPod(ctx, agent, run, work.name)
		if goerrors.Is(err, errBusMigrationForeign) {
			return foreign(busMigrationWorkName(agent, run, work.name))
		}
		if pod == nil || err != nil {
			return busMigrationPending, false, err
		}
		switch pod.Status.Phase {
		case corev1.PodSucceeded:
			return busMigrationSucceeded, false, nil
		case corev1.PodFailed:
			return busMigrationErred, pod.Status.Reason == "DeadlineExceeded", nil
		}
		return busMigrationPending, false, nil
	}
	switch phase {
	case busMigrationFreezing, busMigrationShrinking, busMigrationConverting, busMigrationRollingBack, busMigrationReleasing:
		sts := &appsv1.StatefulSet{}
		switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); {
		case errors.IsNotFound(err):
			return busMigrationPending, false, nil
		case err != nil:
			return busMigrationPending, false, err
		}
		want := int32(busMigrationReplicas(leg, phase, run.Abandoning)) // #nosec G115 -- 1 or 3
		if leg == busMigrationReshape {
			// A reshape never changes the count: the bus is rolled out at
			// the count it runs.
			want = int32(busReshapeServers(agent)) // #nosec G115 -- 1 or 3
		}
		if !busNATSRolledOutAt(sts, want) {
			return busMigrationPending, false, nil
		}
		// On the one to three leg the rollout must also be the right side
		// of the freeze: Freezing completes only on a restart into the
		// freeze, rendered after the callout confirmed it (a restart before
		// that, a drain say, is not one), the phases inside it keep it, and
		// Releasing completes only on a restart out of it.
		if leg != busMigrationShrink {
			want := run.RunID
			if phase == busMigrationReleasing {
				want = ""
			}
			if busNATSFrozenFor(sts) != want || (phase == busMigrationFreezing && !run.FreezeConfirmed) {
				return busMigrationPending, false, nil
			}
		}
		if phase == busMigrationConverting && want > 1 {
			hold, err := r.busMigrationMetaHolds(ctx, agent, sts, int(want))
			if err != nil || hold {
				return busMigrationPending, false, err
			}
		}
		return busMigrationSucceeded, false, nil
	}
	return busMigrationPending, false, nil
}

// busMigrationPod reads one of the run's pods, nil when it is not there.
func (r *PlatformAgentReconciler) busMigrationPod(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, name string) (*corev1.Pod, error) {
	pod := &corev1.Pod{}
	switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationWorkName(agent, run, name)}, pod); {
	case errors.IsNotFound(err):
		return nil, nil
	case err != nil:
		return nil, err
	}
	if !metav1.IsControlledBy(pod, agent) {
		return nil, errBusMigrationForeign
	}
	return pod, nil
}

// errBusMigrationForeign is an object under a run's name that the
// PlatformAgent does not control.
var errBusMigrationForeign = goerrors.New("not controlled by this PlatformAgent")

// terminationMessage is a pod's first container's termination message.
func terminationMessage(pod *corev1.Pod) string {
	for _, cs := range pod.Status.ContainerStatuses {
		if cs.State.Terminated != nil {
			return cs.State.Terminated.Message
		}
	}
	return ""
}

// advanceBusMigration moves a running migration on by what this pass
// observes, the deadline included, and returns the server count the bus
// renders in the phase it is in after that.
func (r *PlatformAgentReconciler) advanceBusMigration(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) (int, error) {
	run := agent.Status.BusMigration
	leg := busMigrationLeg(run.Leg)
	if !busMigrationTerminal(busMigrationPhase(run.Phase)) {
		observed, late, err := r.observeBusMigration(ctx, agent, run)
		if err != nil {
			return 0, err
		}
		if busMigrationPhase(run.Phase) == busMigrationConverting && run.PhaseDeadline == nil {
			// A run that entered Converting under an operator without the
			// phase's own deadline gets it from the first pass that finds
			// none.
			run.PhaseDeadline = ptr.To(metav1.NewTime(now.Add(busMigrationConvertDeadline)))
		}
		outcome := withDeadline(observed, run.Deadline.Time, now)
		if run.PhaseDeadline != nil {
			outcome = withDeadline(outcome, run.PhaseDeadline.Time, now)
		}
		if busMigrationPhase(run.Phase) == busMigrationFreezing && !run.FreezeConfirmed && outcome == busMigrationPending {
			// The handshake: the bus restarts into the freeze only once
			// every callout replica serves the frozen map.
			served, err := r.busMigrationCalloutServesTheFreeze(ctx, agent, run)
			if err != nil {
				return 0, err
			}
			run.FreezeConfirmed = served
		}
		switch phase := busMigrationPhase(run.Phase); {
		case phase == busMigrationHashing && outcome == busMigrationSucceeded:
			// The digests go from the hashing pod's termination message into
			// the operator's own Secret, beside its policy; the restore pods
			// read them from there and never from the staging volume.
			refused, err := r.ensureBusRunSecret(ctx, agent, run)
			if err != nil {
				return 0, err
			}
			if refused != "" {
				outcome, run.Cause = busMigrationErred, "the hashing pod's report was refused: "+refused
			}
		case phase == busMigrationClearing && observed != busMigrationPending:
			if failure, err := r.recordClearReport(ctx, agent, run); err != nil {
				return 0, err
			} else if failure != "" && outcome == busMigrationErred && run.Cause == "" && !late {
				run.Cause = "the Clearing phase failed: " + failure
			}
		case (phase == busMigrationRestoring || phase == busMigrationRollbackRestoring) && observed != busMigrationPending:
			if failure, err := r.recordRestoreReport(ctx, agent, run); err != nil {
				return 0, err
			} else if failure != "" && outcome == busMigrationErred && run.Cause == "" && !late {
				// A pod stopped at its deadline is named for the deadline
				// below, whatever it managed to report.
				run.Cause = fmt.Sprintf("the %s phase failed: %s", run.Phase, failure)
			}
		}
		if outcome == busMigrationErred && run.Cause == "" {
			run.Cause = busMigrationCause(run, late || observed == busMigrationPending, now)
		}
		step := nextBusMigrationPhase(leg, busMigrationPhase(run.Phase), run.Abandoning, outcome)
		if step.next == busMigrationFailed && busMigrationPhase(run.Phase) != busMigrationFailed {
			run.FailedIn = run.Phase
		}
		if step.abandoning && !run.Abandoning && run.ForwardDeadline == nil {
			// Turning back: the way back gets its own deadline, once per
			// run, so an undo that starts at the forward deadline has the
			// time to run, with credentials that last it.
			run.ForwardDeadline = run.Deadline.DeepCopy()
			run.Deadline = metav1.NewTime(now.Add(busMigrationRunDeadline))
		}
		if step.next == busMigrationClearing && busMigrationPhase(run.Phase) != busMigrationClearing {
			run.Cleared = nil
		}
		if step.next != busMigrationPhase(run.Phase) {
			// The phase's own deadline starts when it begins and ends with it.
			run.PhaseDeadline = nil
			if step.next == busMigrationConverting {
				run.PhaseDeadline = ptr.To(metav1.NewTime(now.Add(busMigrationConvertDeadline)))
			}
		}
		run.Phase, run.Abandoning = string(step.next), step.abandoning
		if step.manual != "" {
			run.Message = step.manual
		}
		if err := r.ensureBusMigrationWorkload(ctx, agent, run, now); err != nil {
			return 0, err
		}
		if busMigrationTerminal(busMigrationPhase(run.Phase)) {
			if err := r.cleanupBusMigration(ctx, agent, run); err != nil {
				return 0, err
			}
		}
	}
	return busMigrationRunReplicas(run), nil
}

// busMigrationCause says why a run turned back: the phase that failed, and
// the deadline when that is what stopped it, so a slow run is not read as a
// broken one.
func busMigrationCause(run *agentv1alpha1.BusMigrationStatus, late bool, now time.Time) string {
	if late && run.PhaseDeadline != nil && now.After(run.PhaseDeadline.Time) && run.PhaseDeadline.Before(&run.Deadline) {
		return fmt.Sprintf("the %s phase was still running at its own deadline, %s, %s after it began", run.Phase, run.PhaseDeadline.UTC().Format(time.RFC3339), busMigrationConvertDeadline)
	}
	if late {
		return fmt.Sprintf("the %s phase was still running at the run's deadline, %s", run.Phase, run.Deadline.UTC().Format(time.RFC3339))
	}
	return fmt.Sprintf("the %s phase failed", run.Phase)
}

// busMigrationHoldsProvision reports a migration under way, during which the
// provision Job is not created: on one to three it would create the streams
// empty on the new cluster ahead of the restore, which then finds every name
// taken, and on three to one there is nothing for it to do until the bus is
// one server. Once the run ends, a Job for the bus's new shape runs as usual
// and finds every stream there.
func busMigrationHoldsProvision(agent *agentv1alpha1.PlatformAgent) bool {
	run := agent.Status.BusMigration
	// A Failed run holding its freeze holds the Job too: streams it would
	// create empty would take the names a retried restore needs.
	return run != nil && (!busMigrationTerminal(busMigrationPhase(run.Phase)) || busMigrationFreezeActive(agent))
}

// a2aBusMigratingConditionType reports the bus's migration: True while one
// runs, False when the last one ended without converting (Abandoned) or
// stopped for a person (Failed), and absent once one converted the bus or
// none has run.
const a2aBusMigratingConditionType = "A2ABusMigrating"

// busMigratingCondition is the condition this pass's run calls for; ok is
// false when it is to be absent.
func busMigratingCondition(agent *agentv1alpha1.PlatformAgent) (cond metav1.Condition, ok bool) {
	run := agent.Status.BusMigration
	if run == nil {
		return metav1.Condition{}, false
	}
	leg, phase := busMigrationLeg(run.Leg), busMigrationPhase(run.Phase)
	if !busMigrationLegKnown(leg) {
		return unknownLegCondition(agent, run), phase != busMigrationDone
	}
	if leg == busMigrationReshape {
		return reshapeCondition(agent, run), phase != busMigrationDone
	}
	from, to := 3, 1
	if leg == busMigrationGrow {
		from, to = 1, 3
	}
	switch phase {
	case busMigrationDone:
		return metav1.Condition{}, false
	case busMigrationAbandoned:
		return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionFalse, Reason: "Abandoned",
			Message: fmt.Sprintf("the migration from %d NATS servers to %d did not complete and was undone (%s); the bus runs %d servers with its data. To try again, annotate the PlatformAgent %s=%s.", from, to, run.Cause, from, a2aBusMigrationStartAnnotation, run.RunID)}, true
	case busMigrationFailed:
		return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionFalse, Reason: "Failed",
			Message: fmt.Sprintf("the migration from %d NATS servers to %d stopped (%s): %s.%s", from, to, run.Cause, run.Message, busMigrationFailedActions(agent))}, true
	}
	msg := fmt.Sprintf("migrating the A2A bus from %d NATS servers to %d (phase %s)", from, to, phase)
	if run.Abandoning {
		msg = fmt.Sprintf("undoing the A2A bus migration from %d NATS servers to %d (phase %s)", from, to, phase)
	}
	if busMigrationFrozen(leg, phase) {
		msg += "; writes are frozen: only the migration reaches the bus, and the console and web logins are off until it ends"
	}
	return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionTrue, Reason: "InProgress", Message: msg}, true
}

// busMigratingConditionCurrent reports whether the CR already carries the
// condition this pass calls for.
func busMigratingConditionCurrent(agent *agentv1alpha1.PlatformAgent) bool {
	want, ok := busMigratingCondition(agent)
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusMigratingConditionType)
	if !ok {
		return existing == nil
	}
	return existing != nil && existing.Status == want.Status && existing.Reason == want.Reason && existing.Message == want.Message
}

// setBusMigratingCondition writes the condition this pass calls for, or
// removes it. The caller does the API write.
func setBusMigratingCondition(agent *agentv1alpha1.PlatformAgent, now metav1.Time) {
	want, ok := busMigratingCondition(agent)
	if !ok {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusMigratingConditionType)
		return
	}
	want.ObservedGeneration, want.LastTransitionTime = agent.Generation, now
	meta.SetStatusCondition(&agent.Status.Conditions, want)
}

// busMigrationIdentities are the bus principals the migration run holds in
// the phase it is in, and none outside it: the callout map names a run's
// principal only while its Job or pod runs, so a token left behind
// authenticates nothing once the phase has moved on. Each is its own
// ServiceAccount, named for the run, and its grants are the JetStream API
// verbs its work sends, on the provisioned streams by name and nothing else;
// it subscribes to its own inbox only.
//
// Two kinds. The three to one leg's pin Job (and its undo, unpin) moves
// stream leaders and replica counts. The one to three leg's stream identity
// is the operator's own pods, which take the snapshot, restore it and roll
// it back: the only principal holding SNAPSHOT, RESTORE or DELETE, each per
// stream name and each only in the phase that sends it, its chunk subjects per name too (a restore's data travels on
// the chunk subject, which the server derives from the request's stream
// name, so a request can only deliver data to a stream whose chunk subject
// it is granted).
// The hashing pod between them has no bus identity at all.
func busMigrationIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	run := agent.Status.BusMigration
	if run == nil || busMigrationTerminal(busMigrationPhase(run.Phase)) {
		return nil
	}
	var step string
	var verbs []string
	var extra func(stream string) []string
	switch busMigrationPhase(run.Phase) {
	case busMigrationPinning:
		step, verbs = "pin", []string{"INFO", "LEADER.STEPDOWN", "UPDATE"}
	case busMigrationUnpinning:
		step, verbs = "unpin", []string{"INFO", "UPDATE"}
	case busMigrationSnapshot:
		// One identity for the leg's pods, its grants narrowed to the phase:
		// the snapshot reads, and acks the chunks it receives.
		step, verbs = busMigrationStreamIdentity, []string{"INFO", "SNAPSHOT"}
		extra = func(stream string) []string { return []string{"$JS.SNAPSHOT.ACK." + stream + ".>"} }
	case busMigrationClearing:
		// The clear reads and deletes, the provisioned names only.
		step, verbs = busMigrationStreamIdentity, []string{"INFO", "DELETE"}
	case busMigrationRestoring, busMigrationRollbackRestoring:
		// The restores create each stream, send its chunks, raise its
		// replicas, and delete a stream whose restore went wrong. The
		// forward restore then reads each stream's consumers by name, and
		// changes none, until every durable is up on its leader (#6174):
		// the stream's own consumer count is the cluster's assignments, not
		// consumers that answer.
		step, verbs = busMigrationStreamIdentity, []string{"INFO", "RESTORE", "UPDATE", "DELETE"}
		extra = func(stream string) []string {
			return []string{"$JS.SNAPSHOT.RESTORE." + stream + ".>", "$JS.API.CONSUMER.NAMES." + stream, "$JS.API.CONSUMER.INFO." + stream + ".*"}
		}
	default:
		return nil
	}
	user := busMigrationPrincipal(step, run.RunID)
	var publish []string
	// The run's own streams only: a reshape's principal reaches TASKS and
	// nothing else. The other legs' grants keep the provisioned order the
	// rendered identity map has always had.
	granted := a2aProvisionedStreams
	if busMigrationLeg(run.Leg) == busMigrationReshape {
		granted = a2aBusMigrationStreamsFor(busMigrationReshape)
	}
	for _, stream := range granted {
		for _, verb := range verbs {
			publish = append(publish, "$JS.API.STREAM."+verb+"."+stream)
		}
		if extra != nil {
			publish = append(publish, extra(stream)...)
		}
	}
	return []a2aIdentity{{
		user: user,
		// The account the streams live in: a migration identity anywhere
		// else would reach none of them.
		account:        a2aAccountControl,
		comment:        "the bus migration's " + step + " identity for run " + run.RunID + "; present only while its work runs",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(agent.Namespace, busMigrationWorkloadName(agent, step, run.RunID)),
		publish:        publish,
		subscribe:      []string{"_INBOX." + user + ".>"},
		// The callout refuses this principal from the run's deadline on and
		// mints it no JWT that outlives it, so nothing valid outlasts the
		// run. The step's Job or pod stops busMigrationJobMargin earlier, so
		// a slow step fails on its own time limit, which Cause names, before
		// its credential does.
		notAfter: ptr.To(run.Deadline.UTC()),
	}}
}

// a2aBusMigrationStreams is a2aProvisionedStreams in the order the bus
// migration's pods walk them: PROFILE_SUBMITS last, after both streams that
// index it (KV_PROFILE_LEASES, the claimed submits; DISPATCH_STOPS, the
// stopped ones). The clear deletes last to first and the restore goes
// first to last, so one that stops partway leaves an index without the
// submits, never the submits without an index: a give-up recreates the
// missing streams empty, and an empty index next to full submits would
// admit claimed or stopped submits again (#6287). A separate list, so the
// rendered bus config, which follows a2aProvisionedStreams, is unchanged.
func a2aBusMigrationStreams() []string {
	streams := slices.DeleteFunc(slices.Clone(a2aProvisionedStreams), func(s string) bool { return s == a2aProfileSubmitStream })
	return append(streams, a2aProfileSubmitStream)
}

// a2aBusMigrationStreamsFor is the streams a run of leg snapshots, clears
// and restores: every provisioned stream, or TASKS alone for a reshape,
// which indexes nothing and is indexed by nothing.
func a2aBusMigrationStreamsFor(leg busMigrationLeg) []string {
	if leg == busMigrationReshape {
		return []string{"TASKS"}
	}
	return a2aBusMigrationStreams()
}

// busMigrationPrincipal is a migration step's bus user, which is also its
// inbox prefix.
func busMigrationPrincipal(step, runID string) string {
	return "migrate-" + step + "-" + runID
}

const (
	// busMigrationJobMargin is how long before the run's deadline a step's
	// Job is stopped, so it fails on its own time limit while its credential
	// still works, never on an authorization error mid-stream.
	busMigrationJobMargin = 5 * time.Minute
	// busMigrationStageMount is where the staging volume is mounted in the
	// snapshot, hashing and restore pods.
	busMigrationStageMount = "/stage"
	// busMigrationStageVolume names that volume in their pod specs.
	busMigrationStageVolume = "stage"
	// busMigrationBinary is the operator image's entrypoint, which runs the
	// migration's subcommands (cmd/main.go).
	busMigrationBinary = "/manager"
)

// busMigrationStageClaim is the run's staging volume claim.
func busMigrationStageClaim(agent *agentv1alpha1.PlatformAgent, runID string) string {
	return busMigrationWorkloadName(agent, "stage", runID)
}

// busMigrationImage is the image the migration's pods run: the operator's
// own (OPERATOR_IMAGE), so their version is the operator's. "" when the
// manager was deployed without it, and then no run starts its pods.
func busMigrationImage() string {
	return os.Getenv(operatorImageEnvVar)
}

// busMigrationPodSpec is what every migration pod shares: its own
// ServiceAccount with no token mounted (the bus token is projected
// separately and only where a pod connects), the hardened pod and container
// security, and no restarts, so a failure is the phase's failure.
func busMigrationPodSpec(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, step, identity string, command []string, volumes []corev1.Volume, mounts []corev1.VolumeMount) corev1.PodSpec {
	return corev1.PodSpec{
		ServiceAccountName:           busMigrationWorkloadName(agent, identity, run.RunID),
		AutomountServiceAccountToken: ptr.To(false),
		RestartPolicy:                corev1.RestartPolicyNever,
		SecurityContext: &corev1.PodSecurityContext{
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			RunAsNonRoot:   ptr.To(true),
			RunAsUser:      ptr.To(int64(65532)),
			FSGroup:        ptr.To(int64(65532)),
		},
		Volumes: volumes,
		Containers: []corev1.Container{{
			Name:                     "bus-" + step,
			Image:                    busMigrationImage(),
			Command:                  command,
			SecurityContext:          hardenedSecurityContext(),
			Resources:                a2aProvisionResources(),
			VolumeMounts:             mounts,
			TerminationMessagePolicy: corev1.TerminationMessageReadFile,
		}},
	}
}

// buildBusMigrationJob is a run's pin or unpin Job: bus-migrate
// connecting as the step's own principal with its projected bus token, over
// TLS verified against the bus CA, bounded by the run's deadline.
func buildBusMigrationJob(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, step string, now time.Time) *batchv1.Job {
	command := []string{busMigrationBinary, "bus-migrate", step,
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", busMigrationPrincipal(step, run.RunID),
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--streams", strings.Join(a2aBusMigrationStreams(), ","),
	}
	volumes := []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)}
	mounts := []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()}
	switch step {
	case "pin":
		command = append(command, "--target", a2aNATSName(agent)+"-0")
	case "unpin":
		command = append(command, "--replicas", "3")
	}
	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      busMigrationWorkName(agent, run, step),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, busMigrationComponent),
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(2)),
			ActiveDeadlineSeconds:   ptr.To(busMigrationActiveDeadline(run, now)),
			TTLSecondsAfterFinished: ptr.To(int32(86400)),
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, busMigrationComponent)},
				Spec:       busMigrationPodSpec(agent, run, step, step, command, volumes, mounts),
			},
		},
	}
}

// buildBusHashPod is a run's hashing pod: bus-hash over the staging volume,
// mounted read-only, writing the digests to its termination message for the
// operator to read. It holds no bus credential at all.
func buildBusHashPod(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) *corev1.Pod {
	command := []string{busMigrationBinary, "bus-hash", "--dir", busMigrationStageMount, "--streams", strings.Join(a2aBusMigrationStreamsFor(busMigrationLeg(run.Leg)), ",")}
	volumes := []corev1.Volume{{Name: busMigrationStageVolume, VolumeSource: corev1.VolumeSource{
		PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: busMigrationStageClaim(agent, run.RunID), ReadOnly: true},
	}}}
	mounts := []corev1.VolumeMount{{Name: busMigrationStageVolume, MountPath: busMigrationStageMount, ReadOnly: true}}
	spec := busMigrationPodSpec(agent, run, "hash", "hash", command, volumes, mounts)
	// Bounded like the rest, so a hung hash never outlives the run holding
	// the one-pod staging claim.
	spec.ActiveDeadlineSeconds = ptr.To(busMigrationActiveDeadline(run, time.Now()))
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      busMigrationWorkName(agent, run, "hash"),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, busMigrationComponent),
		},
		Spec: spec,
	}
}

// busMigrationActiveDeadline is a Job's or pod's activeDeadlineSeconds: the
// time left on the run less busMigrationJobMargin, so the work stops while
// its credential still works.
func busMigrationActiveDeadline(run *agentv1alpha1.BusMigrationStatus, now time.Time) int64 {
	return max(int64(run.Deadline.Add(-busMigrationJobMargin).Sub(now).Seconds()), 1)
}

// busMigrationComponent labels the migration's Jobs and pods, and admits
// them to the bus port (buildA2ANATSNetworkPolicy).
const busMigrationComponent = "bus-migration"

// busMigrationStreamIdentity names the one to three leg's bus identity:
// its ServiceAccount, its principal, and the pods that hold it.
const busMigrationStreamIdentity = "stream"

const (
	// busMigrationRunMount is where the restore pods read the run Secret.
	busMigrationRunMount = "/run/bus-migration"
	// busMigrationRunKey is the run Secret's one key (busmigrate.RunFile).
	busMigrationRunKey = "run.json"
)

// busMigrationRunSecret is the run's Secret: the hashing pod's digests and
// the operator's stream policies, which the restore pods read.
func busMigrationRunSecret(agent *agentv1alpha1.PlatformAgent, runID string) string {
	return busMigrationInfixName(agent, agentv1alpha1.BusRunSecretInfix, runID)
}

// buildBusStreamPod is one of the one to three leg's pods, all holding the
// stream identity: "snapshot" stages every stream to the staging volume,
// mounted read-write; "restore" restores them into three servers and
// raises each to R3; "rollback" restores the same snapshot into one server.
// The two restores mount the staging volume read-only and take the digests
// and policies from the run Secret. Each is bounded by the run's deadline
// less the margin.
func buildBusStreamPod(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, kind string, now time.Time) *corev1.Pod {
	leg := map[string]string{"snapshot": "snapshot", "restore": "restore", "rollback": "restore", busMigrationClearWork: "clear", busMigrationClearBackWork: "clear"}[kind]
	command := []string{busMigrationBinary, "bus-migrate", leg,
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", busMigrationPrincipal(busMigrationStreamIdentity, run.RunID),
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--streams", strings.Join(a2aBusMigrationStreamsFor(busMigrationLeg(run.Leg)), ","),
	}
	volumes := []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)}
	mounts := []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()}
	if leg != "clear" {
		// The clear needs no stage: it deletes by name.
		readOnly := kind != "snapshot"
		command = append(command, "--dir", busMigrationStageMount)
		volumes = append(volumes, corev1.Volume{Name: busMigrationStageVolume, VolumeSource: corev1.VolumeSource{
			PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: busMigrationStageClaim(agent, run.RunID), ReadOnly: readOnly},
		}})
		mounts = append(mounts, corev1.VolumeMount{Name: busMigrationStageVolume, MountPath: busMigrationStageMount, ReadOnly: readOnly})
	}
	if leg == "restore" {
		replicas := "3"
		if kind == "rollback" {
			replicas = "1"
		}
		command = append(command, "--run-file", busMigrationRunMount+"/"+busMigrationRunKey)
		if busMigrationLeg(run.Leg) == busMigrationReshape {
			// At the count the bus runs, both ways; the direction is named,
			// since a one-server reshape restores forward.
			direction := "forward"
			if kind == "rollback" {
				direction = "back"
			}
			replicas = strconv.Itoa(busReshapeServers(agent))
			command = append(command, "--direction", direction)
		}
		command = append(command, "--replicas", replicas)
		volumes = append(volumes, corev1.Volume{Name: "run", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName: busMigrationRunSecret(agent, run.RunID), DefaultMode: ptr.To(int32(0o440)),
		}}})
		mounts = append(mounts, corev1.VolumeMount{Name: "run", MountPath: busMigrationRunMount, ReadOnly: true})
	}
	spec := busMigrationPodSpec(agent, run, kind, busMigrationStreamIdentity, command, volumes, mounts)
	spec.ActiveDeadlineSeconds = ptr.To(busMigrationActiveDeadline(run, now))
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      busMigrationWorkName(agent, run, kind),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, busMigrationComponent),
		},
		Spec: spec,
	}
}

// busMigrationWork is what a phase runs: the Job or pod's name in the run,
// the identity (ServiceAccount) it holds, and whether it is a bare pod.
type busMigrationWork struct {
	name, identity string
	pod            bool
}

// busMigrationPhaseWorkload is the work a phase runs, zero for the phases
// that run none of their own (rollouts).
// The two clears' work names: one for the clear before the conversion, one
// for the clear on the way back, so the way back's never reads the forward
// one's finished pod as its own.
const (
	busMigrationClearWork     = "clear"
	busMigrationClearBackWork = "clear-back"
)

// busMigrationRunWork is the work the run's current phase runs.
func busMigrationRunWork(run *agentv1alpha1.BusMigrationStatus) busMigrationWork {
	work := busMigrationPhaseWorkload(busMigrationPhase(run.Phase))
	if work.name == busMigrationClearWork && run.Abandoning {
		work.name = busMigrationClearBackWork
	}
	return work
}

func busMigrationPhaseWorkload(phase busMigrationPhase) busMigrationWork {
	switch phase {
	case busMigrationPinning:
		return busMigrationWork{name: "pin", identity: "pin"}
	case busMigrationUnpinning:
		return busMigrationWork{name: "unpin", identity: "unpin"}
	case busMigrationSnapshot:
		return busMigrationWork{name: "snapshot", identity: busMigrationStreamIdentity, pod: true}
	case busMigrationHashing:
		return busMigrationWork{name: "hash", identity: "hash", pod: true}
	case busMigrationClearing:
		return busMigrationWork{name: busMigrationClearWork, identity: busMigrationStreamIdentity, pod: true}
	case busMigrationRestoring:
		return busMigrationWork{name: "restore", identity: busMigrationStreamIdentity, pod: true}
	case busMigrationRollbackRestoring:
		return busMigrationWork{name: "rollback", identity: busMigrationStreamIdentity, pod: true}
	}
	return busMigrationWork{}
}

// ensureBusMigrationWorkload creates the current phase's ServiceAccount and
// then its Job or pod, both owned by the CR, if they are not there yet. The
// ServiceAccount is the identity the callout resolves the pod's token to, so
// it comes first; it holds no RBAC. Nothing is created without
// OPERATOR_IMAGE, and the phase then waits out the run's deadline.
func (r *PlatformAgentReconciler) ensureBusMigrationWorkload(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, now time.Time) error {
	return r.ensureBusMigrationWorkloadFor(ctx, agent, run, busMigrationRunWork(run), now)
}

// ensureBusMigrationWorkloadFor is ensureBusMigrationWorkload for one work.
func (r *PlatformAgentReconciler) ensureBusMigrationWorkloadFor(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, work busMigrationWork, now time.Time) error {
	if work.name == "" || busMigrationImage() == "" {
		return nil
	}
	if work.identity == busMigrationSentinelIdentity {
		// Never: the sentinel's ServiceAccount must not exist, or its
		// entry would be an identity something could hold.
		return fmt.Errorf("refusing to create the freeze sentinel's ServiceAccount")
	}
	if work.name == "snapshot" {
		pvc := buildBusStagePVC(agent, run)
		if err := ctrl.SetControllerReference(agent, pvc, r.Scheme); err != nil {
			return err
		}
		withCommonLabels(pvc, agent)
		if err := r.Create(ctx, pvc); errors.IsAlreadyExists(err) {
			// Only this PlatformAgent's live claim takes the snapshot: one
			// made under the run's name by anything else would be handed
			// every stream. Nothing more is created; the phase fails on it
			// (observeBusMigration).
			existing := &corev1.PersistentVolumeClaim{}
			if err := r.Get(ctx, client.ObjectKeyFromObject(pvc), existing); err != nil {
				return err
			}
			if !busStageClaimUsable(existing, agent) {
				return nil
			}
		} else if err != nil {
			return err
		}
	}
	saName := busMigrationWorkloadName(agent, work.identity, run.RunID)
	existing := &corev1.ServiceAccount{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: saName}, existing); err == nil && !metav1.IsControlledBy(existing, agent) {
		// Never adopted; the phase fails on it (observeBusMigration).
		return nil
	} else if err != nil && !errors.IsNotFound(err) {
		return err
	}
	if err := ReconcileServiceAccount(ctx, r.Client, r.Scheme, agent, saName, agent.Namespace, nil, commonLabels(agent), fieldOwner); err != nil {
		return err
	}
	if work.name == busMigrationClearWork || work.name == busMigrationClearBackWork {
		if refused, err := r.busMigrationSnapshotKept(ctx, agent, run); err != nil || refused != "" {
			// Nothing is deleted unless the snapshot that replaces it is
			// there (observeBusMigration fails the phase on it).
			return err
		}
	}
	if (work.name == "restore" || work.name == "rollback") && !busMigrationClearedAll(run, busMigrationLeg(run.Leg)) {
		// No restore onto a bus that still holds copies the clear has not
		// removed: on a converted cluster those are the old server's,
		// reserving its store twice over, and on the way back the
		// cluster's partial copies.
		return nil
	}
	var obj client.Object
	switch {
	case work.name == "hash":
		obj = buildBusHashPod(agent, run)
	case work.pod:
		obj = buildBusStreamPod(agent, run, work.name, now)
	default:
		obj = buildBusMigrationJob(agent, run, work.name, now)
	}
	if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
		return err
	}
	withCommonLabels(obj, agent)
	if err := r.Create(ctx, obj); err != nil && !errors.IsAlreadyExists(err) {
		return err
	}
	return nil
}

// a2aStreamPolicies is the provision script's streams on the fields a
// restore checks (busmigrate.StreamPolicy), at replicas. Literal for literal
// with the script's `stream add` and `kv add` lines, which
// TestTheStreamPoliciesAreTheProvisionScripts holds it to; a `kv add`
// implies the KV fields (its subjects, rollup, deny delete, direct, discard
// new), which TestTheStreamPoliciesMatchAFreshInstall holds to a fresh
// install. The restore pod reads it from the operator's run Secret.
// TASKS's max_consumers is agent's (a2aTasksMaxConsumers), so a one to three
// restore can widen a TASKS created narrower than this CR renders.
func a2aStreamPolicies(agent *agentv1alpha1.PlatformAgent, replicas int) []busmigrate.StreamPolicy {
	const day = 24 * time.Hour
	stream := func(name string, subjects []string, maxAge time.Duration, maxBytes, perSubject int64, maxConsumers int) busmigrate.StreamPolicy {
		return busmigrate.StreamPolicy{Name: name, Subjects: subjects, Retention: nats.LimitsPolicy, Storage: nats.FileStorage,
			MaxBytes: maxBytes, MaxAge: maxAge, Discard: nats.DiscardOld, MaxMsgsPerSubject: perSubject, AllowDirect: true, Replicas: replicas,
			MaxConsumers: maxConsumers}
	}
	kv := func(bucket string, maxBytes int64, ttl time.Duration) busmigrate.StreamPolicy {
		return busmigrate.StreamPolicy{Name: "KV_" + bucket, Subjects: []string{"$KV." + bucket + ".>"}, Retention: nats.LimitsPolicy, Storage: nats.FileStorage,
			MaxBytes: maxBytes, MaxAge: ttl, Discard: nats.DiscardNew, MaxMsgsPerSubject: 1, AllowRollup: true, DenyDelete: true, AllowDirect: true, Replicas: replicas}
	}
	// The capability bucket's age only rises: the live stream carries its
	// high-water mark, so a restore keeps a live age wider than this render
	// (busmigrate's KeepWiderMaxAge) rather than drop entries a task may
	// still resolve (gke-labs/kube-agents#8910).
	capBucket := kv("cap", 268435456, a2aCapBucketMinAge)
	capBucket.KeepWiderMaxAge = true
	return []busmigrate.StreamPolicy{
		stream("TASKS", []string{"a2a.tasks.>"}, 3*day, a2aTasksMaxBytes, 4096, a2aTasksMaxConsumers(agent)),
		stream("DIRECTORY", []string{"a2a.agents.>"}, 0, 1073741824, 1, 64),
		stream(a2aTopicsStateStream, []string{a2aUpgradeReadinessSubject, a2aTopologySkewSubject, a2aSharedBlueprintSubject, a2aSharedProbeSubject}, 0, 1073741824, 8, 64),
		stream("TOPICS-JOURNAL", []string{"a2a.topics.shared.annotations"}, 30*day, a2aTopicsJournalMaxBytes, -1, 64),
		kv("runtime-state", 268435456, 0),
		kv("session-state", 268435456, 0),
		capBucket,
		kv("feedback", 67108864, 30*day),
		kv("people", 33554432, 30*day),
		kv("PROFILE_LEASES", 67108864, 0),
		stream("PROFILE_SUBMITS", []string{"a2a.submit.>"}, 3*day, 1073741824, 1, a2aProfileDurablesAllowed),
		stream(a2aDispatchStopStream, []string{"a2a.stop.>"}, day, 67108864, 1, 1),
		kv(a2aScheduledReportsBucket, 268435456, 90*day),
		kv(a2aScheduleThreadsBucket, 8388608, 2*day),
		kv(a2aNotifyThreadsBucket, 8388608, 7*day),
		kv(a2aScheduleProposalsBucket, 8388608, time.Hour),
		kv(a2aEventReportsBucket, 67108864, 14*day),
		kv(a2aScheduledRunStepsBucket, 1073741824, 90*day),
		kv(a2aEventRunStepsBucket, 268435456, 14*day),
		kv(a2aUserMemoryBucket, a2aUserMemoryMaxBucketBytes, 0),
	}
}

// a2aCapBucketMinAge is the capability bucket's max_age at creation, and the
// least it is ever raised to: longer than a chat or session turn can use a
// capability (the gateway's task deadline, 30 minutes by default, or a
// reused session pod's lifetime, 4 hours), and than a profile task's with
// the defaults (its queue timeout plus the install's task deadline cap).
const a2aCapBucketMinAge = 7 * 24 * time.Hour

// a2aTopicsStatePolicy is the operator's StreamPolicy for TOPICS-STATE, used
// when appending missing rendered subjects on upgrade (busmigrate.AppendMissingSubjects).
func a2aTopicsStatePolicy(agent *agentv1alpha1.PlatformAgent) (busmigrate.StreamPolicy, bool) {
	for _, policy := range a2aStreamPolicies(agent, 1) {
		if policy.Name == a2aTopicsStateStream {
			return policy, true
		}
	}
	return busmigrate.StreamPolicy{}, false
}

// operatorTopicsStateConn opens a bus connection as the operator principal to
// append missing rendered subjects to TOPICS-STATE on upgrade. When the
// manager's own namespace and ServiceAccount are not configured
// (operatorBusPrincipal), the operator renders no bus identity for itself and
// returns (nil, nil) so reportA2AProvisionFindings falls back to recording the
// TopicsStateSubjectMissing Event.
func (r *PlatformAgentReconciler) operatorTopicsStateConn(_ context.Context, agent *agentv1alpha1.PlatformAgent) (*nats.Conn, error) {
	if _, _, ok := operatorBusPrincipal(); !ok {
		return nil, nil
	}
	url := a2aNATSClientURL(agent)
	tokenFile := operatorBusAuthFile()
	nc, err := nats.Connect(url, (&natsCardPublisher{reader: r.a2aReader()}).busTLS(agent),
		nats.Name(operatorBusConnName),
		nats.TokenHandler(func() string {
			b, err := os.ReadFile(tokenFile) // #nosec G304 -- the manager's own projected token path
			if err != nil {
				return ""
			}
			return string(b)
		}),
		nats.CustomInboxPrefix(operatorInboxPrefix),
		nats.Timeout(cardBusTimeout),
	)
	if err != nil {
		return nil, fmt.Errorf(errOperatorBusConnectFmt, url, err)
	}
	return nc, nil
}

// appendTopicsStateSubjects appends missing rendered subjects to TOPICS-STATE
// through busmigrate.AppendMissingSubjects, which refuses any change other
// than added policy subjects (no removed subject, no changed limit or
// retention, no RePublish). checked is true when the operator connected to the
// bus and inspected TOPICS-STATE (including when every rendered subject was
// already present and added is empty). When the operator's bus identity is not
// configured (and no test seam is set), it returns (nil, false, nil) so
// reportA2AProvisionFindings falls back to recording the
// TopicsStateSubjectMissing Event.
func (r *PlatformAgentReconciler) appendTopicsStateSubjects(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (added []string, checked bool, err error) {
	connFn := r.busTopicsStateConn
	if connFn == nil {
		connFn = r.operatorTopicsStateConn
	}
	policy, ok := a2aTopicsStatePolicy(agent)
	if !ok {
		return nil, false, fmt.Errorf(errNoStreamPolicyFmt, a2aTopicsStateStream)
	}
	nc, err := connFn(ctx, agent)
	if err != nil || nc == nil {
		return nil, false, err
	}
	defer nc.Close()
	added, err = busmigrate.AppendMissingSubjects(ctx, nc, policy)
	return added, err == nil, err
}

// ensureBusRunSecret writes the run Secret once the hashing pod has
// succeeded: its digests, read from its termination message, beside the
// operator's stream policies at one replica (each stream is restored at R1,
// then raised). A report that is not exactly one well-formed digest pair
// per provisioned stream is refused, and refused says why; the run then
// turns back without the Secret.
func (r *PlatformAgentReconciler) ensureBusRunSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (refused string, err error) {
	key := client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationRunSecret(agent, run.RunID)}
	// Read uncached: the operator may not list or watch Secrets.
	existing := &corev1.Secret{}
	if err := r.a2aReader().Get(ctx, key, existing); err == nil {
		if !metav1.IsControlledBy(existing, agent) {
			return "the run Secret exists and is not this PlatformAgent's", nil
		}
		return "", nil
	} else if !errors.IsNotFound(err) {
		return "", err
	}
	pod, err := r.busMigrationPod(ctx, agent, run, "hash")
	if goerrors.Is(err, errBusMigrationForeign) {
		return "the hashing pod is not this PlatformAgent's", nil
	}
	if err != nil {
		return "", err
	}
	if pod == nil {
		return "the hashing pod is gone", nil
	}
	digests, refused := parseBusDigests(terminationMessage(pod), a2aBusMigrationStreamsFor(busMigrationLeg(run.Leg)))
	if refused != "" {
		return refused, nil
	}
	body, err := json.Marshal(busmigrate.RunFile{Digests: digests, Policies: a2aStreamPolicies(agent, 1)})
	if err != nil {
		return "", err
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: key.Name, Namespace: key.Namespace, Labels: a2aLabels(agent, busMigrationComponent)},
		Data:       map[string][]byte{busMigrationRunKey: body},
	}
	if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
		return "", err
	}
	withCommonLabels(secret, agent)
	if err := r.Create(ctx, secret); err != nil && !errors.IsAlreadyExists(err) {
		return "", err
	}
	return "", nil
}

// parseBusDigests reads the hashing pod's report: exactly the run's streams
// (a2aBusMigrationStreamsFor), each with a data and a metadata digest of 64
// lowercase hex.
func parseBusDigests(msg string, streams []string) (map[string]busmigrate.StagedDigest, string) {
	var digests map[string]busmigrate.StagedDigest
	if err := json.Unmarshal([]byte(msg), &digests); err != nil {
		return nil, "it is not a digest report"
	}
	hex64 := func(s string) bool {
		return len(s) == 64 && strings.Trim(s, "0123456789abcdef") == ""
	}
	if len(digests) != len(streams) {
		return nil, fmt.Sprintf("it names %d streams, not the run's %d", len(digests), len(streams))
	}
	for _, name := range streams {
		d, ok := digests[name]
		if !ok {
			return nil, "it has no digest for " + name
		}
		if !hex64(d.Data) || !hex64(d.Meta) {
			return nil, "its digests for " + name + " are not SHA-256 hex"
		}
	}
	return digests, ""
}

// busMigrationEventLimit bounds the warnings Event's message.
const busMigrationEventLimit = 1024

// recordRestoreReport reads a finished restore pod's report. Its warnings
// go onto the run's status, once, with one Warning Event, so nothing the
// restore accepted outside its policy goes unreported; its error, when it
// failed, is returned for the run's cause.
func (r *PlatformAgentReconciler) recordRestoreReport(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (failure string, err error) {
	pod, err := r.busMigrationPod(ctx, agent, run, busMigrationRunWork(run).name)
	if goerrors.Is(err, errBusMigrationForeign) {
		return "the restore pod is not this PlatformAgent's", nil
	}
	if err != nil || pod == nil {
		return "", err
	}
	msg := terminationMessage(pod)
	if msg == "" {
		// Killed before it wrote one: at its deadline, or evicted.
		return "", nil
	}
	var report busmigrate.Report
	if err := json.Unmarshal([]byte(msg), &report); err != nil {
		return "its report could not be read", nil
	}
	// Only a restore that finished settled: a failed one is turning back.
	if report.SettleSeconds > 0 && report.Error == "" && run.SettleTime == "" {
		settled := time.Duration(report.SettleSeconds * float64(time.Second)).Round(time.Millisecond)
		run.SettleTime = settled.String()
		if r.Recorder != nil {
			r.Recorder.Event(agent, corev1.EventTypeNormal, busMigrationSettledReason,
				fmt.Sprintf(busMigrationSettledEventFmt, settled))
		}
	}
	if len(report.Warnings) > 0 && run.Warnings == nil {
		run.Warnings = report.Warnings
		if r.Recorder != nil {
			msg := fmt.Sprintf("the A2A bus migration restored streams that differ from a fresh install (%d): %s",
				len(report.Warnings), strings.Join(report.Warnings, "; "))
			if len(msg) > busMigrationEventLimit {
				msg = msg[:busMigrationEventLimit-3] + "..."
			}
			r.Recorder.Event(agent, corev1.EventTypeWarning, "BusMigrationDrift", msg)
		}
	}
	return report.Error, nil
}

// busMigrationStageHeadroom is the staging volume's margin over the streams'
// caps, for the snapshots' metadata and the filesystem's own overhead.
const busMigrationStageHeadroom = 1.1

// busMigrationStageSize is the staging volume's request: every provisioned
// stream full to its max_bytes cap, with headroom, in whole GiB. A snapshot
// is at most its stream's size, so the stage never runs out before the bus
// it copies would.
func busMigrationStageSize(agent *agentv1alpha1.PlatformAgent) resource.Quantity {
	var total int64
	for _, p := range a2aStreamPolicies(agent, 1) {
		total += p.MaxBytes
	}
	const gib = 1 << 30
	n := int64(math.Ceil(float64(total) * busMigrationStageHeadroom / gib))
	return *resource.NewQuantity(n*gib, resource.BinarySI)
}

// busStageClaimUsable reports a staging claim the snapshot may write to:
// this PlatformAgent controls it and it is not being deleted.
func busStageClaimUsable(pvc *corev1.PersistentVolumeClaim, agent *agentv1alpha1.PlatformAgent) bool {
	return metav1.IsControlledBy(pvc, agent) && pvc.DeletionTimestamp == nil
}

// buildBusStagePVC is the run's staging volume, ReadWriteOncePod so only
// one pod at a time holds it: the snapshot pod writes it, then the hashing
// pod reads it, then a restore pod does, and no second pod can open it in
// between. The cluster's default StorageClass, as the bus's own claims use.
func buildBusStagePVC(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) *corev1.PersistentVolumeClaim {
	return &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      busMigrationStageClaim(agent, run.RunID),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, busMigrationComponent),
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{corev1.ResourceStorage: busMigrationStageSize(agent)},
			},
		},
	}
}

// cleanupBusMigration removes what a run made once it has ended: every
// per-run ServiceAccount, and, unless the run Failed and was not given up,
// the staging volume and the run Secret. A Failed run keeps those two for a
// retry, which needs the snapshot and its digests; its ServiceAccounts go
// regardless, since the map no longer names them. A run given up while the
// stage holds the streams' only copy keeps them too
// (busMigrationStageIsTheOnlyCopy), for a person to recover from. With the
// end of the run go the run's pods that mount the stage (snapshot, hash,
// restore and rollback, every attempt): a claim stays bound while a pod that
// names it exists, finished or not, so leaving them would pin the stage for
// good, and a kept one would refuse the pod a person mounts it in. Their
// outcomes are already in status. The pin and unpin Jobs stay for their logs
// until their TTL.
func (r *PlatformAgentReconciler) cleanupBusMigration(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) error {
	// Each object is deleted only if this PlatformAgent controls it: one
	// someone else made under a run's name was never used, and isn't the
	// run's to remove (deleteA2AObjectIfOwned).
	var owned []client.Object
	for _, identity := range []string{"pin", "unpin", "hash", busMigrationStreamIdentity} {
		owned = append(owned, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: busMigrationWorkloadName(agent, identity, run.RunID), Namespace: agent.Namespace}})
	}
	var objs []client.Object
	if busMigrationPhase(run.Phase) != busMigrationFailed || run.GivenUp {
		pods := &corev1.PodList{}
		if err := r.List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{a2aComponentLabel: busMigrationComponent}); err != nil {
			return err
		}
		for i := range pods.Items {
			pod := &pods.Items[i]
			if metav1.IsControlledBy(pod, agent) && busMigrationPodOfRun(agent, run, pod.Name) {
				objs = append(objs, pod)
			}
		}
		if !busMigrationStageIsTheOnlyCopy(run) {
			owned = append(owned,
				&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: busMigrationRunSecret(agent, run.RunID), Namespace: agent.Namespace}},
				&corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: busMigrationStageClaim(agent, run.RunID), Namespace: agent.Namespace}})
		}
	}
	for _, obj := range objs { // the pods, already checked
		if err := r.Delete(ctx, obj); err != nil && !errors.IsNotFound(err) {
			return err
		}
	}
	for _, obj := range owned {
		if err := r.deleteA2AObjectIfOwned(ctx, agent, obj, r.a2aReader(), nil); err != nil {
			return err
		}
	}
	return nil
}

// busMigrationStageIsTheOnlyCopy reports a one to three run given up where
// its staging claim may hold the streams' only full copy: it failed at or
// after its forward clear, which emptied the single server. Whatever a
// restore put on the cluster, or a rollback restore put back on one server,
// may be partial, and the give-up recreates missing streams empty; deleting
// the claim then could lose the data for good. So it is kept, with the run
// Secret's digests, and the condition names it. A run that turns out to have
// put everything back leaves a claim a person deletes: that leak is the
// accepted cost. Before the forward clear the single server still holds every
// stream, and the claim goes as before.
func busMigrationStageIsTheOnlyCopy(run *agentv1alpha1.BusMigrationStatus) bool {
	if busMigrationLeg(run.Leg) == busMigrationShrink || !run.GivenUp {
		return false
	}
	switch busMigrationPhase(run.FailedIn) {
	case "", busMigrationFreezing, busMigrationSnapshot, busMigrationHashing:
		return false
	}
	return true
}

// busMigrationFreezeActive reports the one to three leg's write freeze in
// force: from Freezing until Releasing begins. While it is, the identity map
// holds only busMigrationFrozenIdentities, and, once the callout serves that
// map (FreezeConfirmed), the bus renders without its application accounts' static
// users.
func busMigrationFreezeActive(agent *agentv1alpha1.PlatformAgent) bool {
	run := agent.Status.BusMigration
	if run == nil {
		return false
	}
	phase := busMigrationPhase(run.Phase)
	if phase == busMigrationFailed {
		// A run that failed inside the freeze keeps it, over a bus whose
		// streams were not all put back and the snapshot that can, until a
		// person retries or gives it up (busMigrationActOnFailed). An
		// unrelated spec change does not lift it.
		if run.GivenUp || run.FailedIn == "" {
			return false
		}
		phase = busMigrationPhase(run.FailedIn)
	}
	return busMigrationFrozen(busMigrationLeg(run.Leg), phase) && phase != busMigrationReleasing && !busMigrationTerminal(phase)
}

// busMigrationSentinelIdentity names the freeze's sentinel: an identity-map
// entry that keeps the frozen map non-empty in the phases where no migration
// principal is present (the callout refuses an empty map and goes on serving
// the previous one, which would end the freeze unannounced). Its
// ServiceAccount is one the operator never creates
// (ensureBusMigrationWorkload refuses it), and it grants its own inbox only.
const busMigrationSentinelIdentity = "frozen"

// busMigrationSentinel is the run's sentinel entry.
func busMigrationSentinel(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) a2aIdentity {
	user := busMigrationPrincipal(busMigrationSentinelIdentity, run.RunID)
	return a2aIdentity{
		user:           user,
		account:        a2aAccountControl,
		comment:        "the bus migration's freeze sentinel for run " + run.RunID + "; keeps the frozen map non-empty, bound to a ServiceAccount nothing creates",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(agent.Namespace, busMigrationWorkloadName(agent, busMigrationSentinelIdentity, run.RunID)),
		publish:        []string{"_INBOX." + user + ".>"},
		subscribe:      []string{"_INBOX." + user + ".>"},
		notAfter:       ptr.To(run.Deadline.UTC()),
	}
}

// busMigrationFrozenIdentities is the whole callout identity map during the
// freeze: the migration principal of the phase, if any, and the sentinel.
func busMigrationFrozenIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	return append(busMigrationIdentities(agent), busMigrationSentinel(agent, agent.Status.BusMigration))
}

// a2aBusFreezeAnnotation marks a pod template rendered for a run's write
// freeze, with the run's ID: on the callout, the template whose replicas
// must all be serving the frozen map before the bus restarts into the
// freeze; on the bus, the template that restart runs.
const a2aBusFreezeAnnotation = "kubeagents.x-k8s.io/bus-freeze"

// busMigrationFrozenMapVersion is the version of the freeze's identity map.
// It takes no profiles (the frozen map has none), so the callout's builder
// can render it. A render that fails yields a version no map has, so no
// callout replica becomes ready on it and the freeze fails at the deadline
// rather than going ahead unconfirmed.
func busMigrationFrozenMapVersion(agent *agentv1alpha1.PlatformAgent) string {
	doc, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		return "unrenderable"
	}
	return doc.Version
}

// busMigrationFreezeCallout renders the callout for the write freeze: its
// pod template carries the run's ID, so every replica is replaced, and,
// until the freeze is confirmed, the frozen map's version as the one its
// readiness requires (A2A_EXPECT_MAP_VERSION), so a ready replica is one
// serving the frozen map itself. Once confirmed nothing reads that
// readiness, and the version changes with each phase's identities, so it is
// dropped: kept, it would roll the callout on every phase and fail each
// replica's readiness as it loaded the next phase's map. Outside the freeze
// it does nothing.
func busMigrationFreezeCallout(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) {
	if !busMigrationFreezeActive(agent) {
		return
	}
	tmpl := &dep.Spec.Template
	if tmpl.Annotations == nil {
		tmpl.Annotations = map[string]string{}
	}
	tmpl.Annotations[a2aBusFreezeAnnotation] = agent.Status.BusMigration.RunID
	if agent.Status.BusMigration.FreezeConfirmed {
		return
	}
	for i := range tmpl.Spec.Containers {
		tmpl.Spec.Containers[i].Env = append(tmpl.Spec.Containers[i].Env,
			corev1.EnvVar{Name: a2aCalloutExpectMapVersionEnv, Value: busMigrationFrozenMapVersion(agent)})
	}
}

// a2aCalloutExpectMapVersionEnv mirrors the callout's EnvExpectMapVersion
// (a2a/authcallout/status.go); the modules cannot import each other.
const a2aCalloutExpectMapVersionEnv = "A2A_EXPECT_MAP_VERSION"

// busMigrationCalloutServesTheFreeze reports every callout replica serving
// the freeze's map: at least the Deployment's desired count of pods carry the
// run's annotation and are Ready (which, with A2A_EXPECT_MAP_VERSION, means
// serving the frozen map's exact version), and no pod without it is left,
// terminating or not, since a pod on the old template may still answer an
// authorization request from the old map.
func (r *PlatformAgentReconciler) busMigrationCalloutServesTheFreeze(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (bool, error) {
	dep := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aCalloutName(agent)}, dep); err != nil {
		return false, client.IgnoreNotFound(err)
	}
	desired := ptr.Deref(dep.Spec.Replicas, 1)
	pods := &corev1.PodList{}
	if err := r.List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(a2aCalloutPodSelector(agent))); err != nil {
		return false, err
	}
	var serving int32
	for i := range pods.Items {
		pod := &pods.Items[i]
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			// Exited (an evicted pod left for collection): it answers
			// nothing, whatever map it had.
			continue
		}
		if pod.Annotations[a2aBusFreezeAnnotation] != run.RunID {
			return false, nil
		}
		if pod.DeletionTimestamp == nil && podIsReady(pod) {
			serving++
		}
	}
	return serving >= desired, nil
}

// busMigrationFreezeConfigured reports the bus rendered for the freeze:
// the freeze is in force and the callout confirmed serving its map. Only
// then does nats.conf drop the application accounts' static users (every static user outside SYS), and the bus's
// pod template carry the run's ID, so the restart into the freeze begins
// after every replica refuses everyone but the migration.
func busMigrationFreezeConfigured(agent *agentv1alpha1.PlatformAgent) bool {
	return busMigrationFreezeActive(agent) && agent.Status.BusMigration.FreezeConfirmed
}

// busNATSFrozenFor reports the bus StatefulSet's template rendered for the
// run's freeze ("" for one rendered without it).
func busNATSFrozenFor(sts *appsv1.StatefulSet) string {
	return sts.Spec.Template.Annotations[a2aBusFreezeAnnotation]
}

const (
	// a2aBusMigrationRetryAnnotation, set on the PlatformAgent to
	// "<run>-<attempt>", retries a Failed run: the way back it failed on
	// (RollingBack, from the start of it, or Unpinning) runs again with a
	// fresh deadline, with the same identity, snapshot and digests. The value
	// names the attempt, so each retry is its own deliberate act and an
	// annotation left in place never retries twice.
	a2aBusMigrationRetryAnnotation = "kubeagents.x-k8s.io/bus-migration-retry"
	// a2aBusMigrationAbandonAnnotation, set to the run's ID, gives a Failed
	// run up: its freeze lifts, and streams it did not put back are
	// recreated empty by the provision Job.
	a2aBusMigrationAbandonAnnotation = "kubeagents.x-k8s.io/bus-migration-abandon"
	// busMigrationMaxRetries bounds the retries of one run.
	busMigrationMaxRetries = 3
)

// busMigrationRetryPhase is where a retry of a run that failed in failedIn
// starts, "" when that failure has no retry: the two ways back, from their
// start.
func busMigrationRetryPhase(failedIn busMigrationPhase) busMigrationPhase {
	switch failedIn {
	case busMigrationRollingBack, busMigrationRollbackRestoring:
		return busMigrationRollingBack
	case busMigrationUnpinning:
		return busMigrationUnpinning
	case busMigrationClearing:
		return busMigrationClearing
	}
	return ""
}

// busMigrationRetryValue is the retry annotation's value for a Failed run's
// next attempt.
func busMigrationRetryValue(run *agentv1alpha1.BusMigrationStatus) string {
	return fmt.Sprintf("%s-%d", run.RunID, len(run.Retries)+1)
}

// busMigrationActOnFailed applies a person's decision on a Failed run, read
// from the PlatformAgent's annotations: a retry naming its next attempt, while
// attempts remain, puts it back on its way back with a fresh deadline; an
// abandon naming the run gives it up. Anything else, an annotation naming
// another run or attempt included, is ignored. gaveUp reports a run given up
// on this call, whose stage and run Secret are then no longer kept.
func busMigrationActOnFailed(agent *agentv1alpha1.PlatformAgent, now metav1.Time) (gaveUp bool) {
	run := agent.Status.BusMigration
	if run == nil || busMigrationPhase(run.Phase) != busMigrationFailed || run.GivenUp {
		return false
	}
	if agent.Annotations[a2aBusMigrationAbandonAnnotation] == run.RunID {
		run.GivenUp = true
		return true
	}
	retry := busMigrationRetryPhase(busMigrationPhase(run.FailedIn))
	if !busMigrationLegKnown(busMigrationLeg(run.Leg)) {
		// Only the operator that knows the leg knows its way back.
		retry = ""
	}
	if retry == "" || len(run.Retries) >= busMigrationMaxRetries || agent.Annotations[a2aBusMigrationRetryAnnotation] != busMigrationRetryValue(run) {
		return false
	}
	run.Retries = append(run.Retries, agentv1alpha1.BusMigrationRetry{At: now, FailedIn: run.FailedIn, Cause: run.Cause})
	run.Phase, run.FailedIn, run.Cause, run.Message = string(retry), "", "", ""
	run.Deadline = metav1.NewTime(now.Add(busMigrationRunDeadline))
	return false
}

// busMigrationFailedActions is what the Failed condition tells a person
// they can do, with the exact annotations.
func busMigrationFailedActions(agent *agentv1alpha1.PlatformAgent) string {
	run := agent.Status.BusMigration
	if run.GivenUp {
		if busMigrationStageIsTheOnlyCopy(run) {
			if !busMigrationLegKnown(busMigrationLeg(run.Leg)) {
				// A leg this operator does not run may not have made the claim
				// or the Secret; what it made is kept all the same.
				return fmt.Sprintf(" It was given up: the freeze is lifted, and streams it did not put back are recreated empty. Their data may be only on the staging claim %s, if the run made one, which is kept, with the run Secret %s, until a person deletes it, or the PlatformAgent is deleted.",
					busMigrationStageClaim(agent, run.RunID), busMigrationRunSecret(agent, run.RunID))
			}
			return fmt.Sprintf(" It was given up: the freeze is lifted, and streams it did not put back are recreated empty. Their data is only on the staging claim %s, which is kept, with the run Secret %s, until a person deletes it, or the PlatformAgent is deleted.",
				busMigrationStageClaim(agent, run.RunID), busMigrationRunSecret(agent, run.RunID))
		}
		if busMigrationLeg(run.Leg) != busMigrationShrink {
			return " It was given up: the freeze is lifted, and streams it did not put back are recreated empty."
		}
		// Three to one never freezes or deletes a stream: its streams are
		// where the run left them, data kept.
		return " It was given up; its streams keep their data where the run left them, and another migration may start."
	}
	var b strings.Builder
	if busMigrationLegKnown(busMigrationLeg(run.Leg)) && busMigrationRetryPhase(busMigrationPhase(run.FailedIn)) != "" {
		if left := busMigrationMaxRetries - len(run.Retries); left > 0 {
			fmt.Fprintf(&b, " To retry (%d of %d left): annotate the PlatformAgent %s=%s.", left, busMigrationMaxRetries, a2aBusMigrationRetryAnnotation, busMigrationRetryValue(run))
		} else {
			b.WriteString(" No retries are left.")
		}
	}
	fmt.Fprintf(&b, " To give it up: annotate the PlatformAgent %s=%s", a2aBusMigrationAbandonAnnotation, run.RunID)
	if busMigrationFreezeActive(agent) {
		b.WriteString(", which lifts the write freeze and recreates every stream the run did not put back, empty")
	}
	b.WriteString(". Until then no other migration starts, and spec changes leave the bus as it is.")
	return b.String()
}

// busMigrationRequeueInterval is how often a pass runs while a migration is
// under way: its Jobs and pods are outside the controller's watch set, so
// their finishing wakes nothing.
const busMigrationRequeueInterval = 10 * time.Second

// busMigrationRequeue is the requeue a pass asks for while a migration is
// under way, or a Failed run holds its freeze waiting for a person's
// annotation; 0 otherwise.
func busMigrationRequeue(agent *agentv1alpha1.PlatformAgent) time.Duration {
	run := agent.Status.BusMigration
	if run == nil {
		return 0
	}
	if !busMigrationTerminal(busMigrationPhase(run.Phase)) || busMigrationFreezeActive(agent) {
		return busMigrationRequeueInterval
	}
	return 0
}

// busMigrationPodOfRun reports a pod name as one of the run's work pods
// (snapshot, hash, the clears, restore and rollback), any attempt.
func busMigrationPodOfRun(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus, name string) bool {
	// Each attempt's name is compared whole (busMigrationWorkName): a
	// shortened name carries a hash, which no prefix of the first attempt's
	// matches.
	for _, kind := range []string{"snapshot", "hash", "restore", "rollback", busMigrationClearWork, busMigrationClearBackWork} {
		for attempt := 0; attempt <= max(busMigrationMaxRetries, len(run.Retries)); attempt++ {
			if name == busMigrationWorkloadName(agent, kind, busMigrationAttemptID(run.RunID, attempt)) {
				return true
			}
		}
	}
	return false
}

// busMigrationSnapshotKept checks, before anything is cleared, that what the
// streams are restored from is there: the run Secret, the PlatformAgent's
// own, with one well-formed digest pair per provisioned stream, and the
// staging claim, its own, bound and not being deleted. refused says what is
// missing.
func (r *PlatformAgentReconciler) busMigrationSnapshotKept(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (refused string, err error) {
	secret := &corev1.Secret{}
	switch err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationRunSecret(agent, run.RunID)}, secret); {
	case errors.IsNotFound(err):
		return "the run Secret is gone", nil
	case err != nil:
		return "", err
	}
	if !metav1.IsControlledBy(secret, agent) {
		return "the run Secret is not this PlatformAgent's", nil
	}
	var file busmigrate.RunFile
	if err := json.Unmarshal(secret.Data[busMigrationRunKey], &file); err != nil {
		return "the run Secret cannot be read", nil
	}
	b, _ := json.Marshal(file.Digests)
	if _, bad := parseBusDigests(string(b), a2aBusMigrationStreamsFor(busMigrationLeg(run.Leg))); bad != "" {
		return "the run Secret's digests: " + bad, nil
	}
	pvc := &corev1.PersistentVolumeClaim{}
	switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: busMigrationStageClaim(agent, run.RunID)}, pvc); {
	case errors.IsNotFound(err):
		return "the staging claim is gone", nil
	case err != nil:
		return "", err
	}
	if !metav1.IsControlledBy(pvc, agent) || pvc.DeletionTimestamp != nil || pvc.Status.Phase != corev1.ClaimBound {
		return "the staging claim is not this PlatformAgent's, or is not bound, or is being deleted", nil
	}
	return "", nil
}

// busMigrationClearedAll reports the current Clearing having deleted every
// stream a run of leg clears.
func busMigrationClearedAll(run *agentv1alpha1.BusMigrationStatus, leg busMigrationLeg) bool {
	for _, name := range a2aBusMigrationStreamsFor(leg) {
		if !slices.Contains(run.Cleared, name) {
			return false
		}
	}
	return true
}

// recordClearReport reads a finished clear pod's report into the run's
// status: each stream it deleted, kept across a retry (a stream deleted
// once stays deleted), and its error, returned for the cause.
func (r *PlatformAgentReconciler) recordClearReport(ctx context.Context, agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) (failure string, err error) {
	pod, err := r.busMigrationPod(ctx, agent, run, busMigrationRunWork(run).name)
	if goerrors.Is(err, errBusMigrationForeign) {
		return "the clear pod is not this PlatformAgent's", nil
	}
	if err != nil || pod == nil {
		return "", err
	}
	msg := terminationMessage(pod)
	if msg == "" {
		return "", nil
	}
	var report busmigrate.Report
	if err := json.Unmarshal([]byte(msg), &report); err != nil {
		return "its report could not be read", nil
	}
	for _, name := range report.Cleared {
		if slices.Contains(a2aProvisionedStreams, name) && !slices.Contains(run.Cleared, name) {
			run.Cleared = append(run.Cleared, name)
		}
	}
	return report.Error, nil
}

// reasonA2ABusMigrationStreamsOverCap is the Warning when a one to three
// migration is refused before its freeze because a stream holds more than
// the cap the restore would put on it (busMigrationStreamsOverCap).
const reasonA2ABusMigrationStreamsOverCap = "A2ABusMigrationStreamsOverCap"

// a2aBusJszStreamsPath is the monitoring endpoint's JetStream report, with
// each stream's state (the meta group check reads the summary alone,
// a2aBusJszPath). The session cap reads TASKS' max_consumers from it
// (resolveA2ASessionCap).
const a2aBusJszStreamsPath = "/jsz?streams=true&config=true"

// a2aBusStream is one stream's state as the bus's /jsz reports it: what
// the restore's rendered-limit check reads from the snapshot, and the
// stream's configured max_consumers, which the session cap is fitted to.
// MaxConsumers is nil when the report carried no config for the stream.
type a2aBusStream struct {
	Bytes     int64
	Msgs      int64
	FirstTime time.Time
	// MaxConsumers is the stream's configured max_consumers, read with
	// config=true; zero when the server did not report a config.
	MaxConsumers int
	// MaxAge is the stream's configured max_age, read the same way; zero
	// is no age, or no config reported.
	MaxAge time.Duration
	// RePublishDest is the destination of the stream's republish, "" for
	// none; Sources counts the streams it sources from, and Mirror is true
	// when it mirrors one. Read the same way, for A2ACapBucketHealthy.
	RePublishDest string
	Sources       int
	Mirror        bool
	// SubjectTransform is true when the stream rewrites the subjects of the
	// messages it stores.
	SubjectTransform bool
	// Origins names the streams it mirrors or sources from.
	Origins []string
	// Settings is the rest of the stream's config A2ACapBucketHealthy
	// checks on the cap bucket, nil when the server reported no config.
	Settings *a2aBusStreamSettings
	// SettingsUnread is true when the server reported a config whose
	// settings the operator couldn't decode (a field of another type).
	// Settings is then nil too, but the settings are unknown rather than
	// absent, so A2ACapBucketHealthy stands until a poll reads them.
	SettingsUnread bool
}

// a2aBusStreamSettings is the part of a stream's /jsz config that
// capBucketSettingDrift reads.
type a2aBusStreamSettings struct {
	DenyDelete        bool
	Discard           string
	Subjects          []string
	MaxMsgsPerSubject int64
	MaxBytes          int64
	Sealed            bool
}

// busMigrationStreamsOverCap says why a one to three migration can't start,
// or "": each provisioned stream that holds more bytes than the max_bytes
// a2aStreamPolicies renders for it, or whose oldest message is already older
// than the rendered max_age by more than busmigrate.MaxAgeSlack (a stream an
// earlier install kept longer). The
// restore refuses either with the bus already frozen (busmigrate's
// fitsRenderedLimits, which measures age at the snapshot), and the staging
// volume is sized from the same caps. A report the operator can't read, or
// one listing none of the provisioned streams, refuses too: the check fails
// closed. A stream the policies don't name isn't judged here; the restore's
// own checks hold it.
func (r *PlatformAgentReconciler) busMigrationStreamsOverCap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) string {
	return r.busMigrationStreamsOverCapIn(ctx, agent, a2aProvisionedStreams)
}

// busMigrationStreamsOverCapIn is busMigrationStreamsOverCap for the named
// streams only: a reshape restores TASKS alone.
func (r *PlatformAgentReconciler) busMigrationStreamsOverCapIn(ctx context.Context, agent *agentv1alpha1.PlatformAgent, names []string) string {
	live, err := r.a2aBusStreamState(ctx, agent)
	if err != nil {
		return "the bus's stream sizes could not be read (" + err.Error() + "), and a stream over the limits the restore puts on it would fail the run with writes frozen"
	}
	return busMigrationStreamsOverCapFrom(agent, live, names)
}

// busMigrationStreamsOverCapFrom is the over-cap check against a stream
// report already read, so a caller that read it once doesn't read it again.
func busMigrationStreamsOverCapFrom(agent *agentv1alpha1.PlatformAgent, live map[string]a2aBusStream, names []string) string {
	now := time.Now()
	var over []string
	listed := 0
	for _, p := range a2aStreamPolicies(agent, 1) {
		st, ok := live[p.Name]
		if !ok || !slices.Contains(names, p.Name) {
			continue
		}
		listed++
		if p.MaxBytes > 0 && st.Bytes > p.MaxBytes {
			over = append(over, fmt.Sprintf("%s holds %d bytes, over its %d-byte cap", p.Name, st.Bytes, p.MaxBytes))
		}
		// The age the restore will hold the stream to: the render's, or the
		// live stream's own where the policy keeps a longer one, or none
		// (the capability bucket; widenedMaxAge says why).
		maxAge := p.MaxAge
		if p.KeepWiderMaxAge && maxAge > 0 {
			if st.MaxAge <= 0 {
				maxAge = 0
			} else {
				maxAge = max(maxAge, st.MaxAge)
			}
		}
		// The restore's own allowance for the server's lateness in trimming
		// (busmigrate.MaxAgeSlack), so the two checks agree.
		if st.Msgs > 0 && busmigrate.OlderThanMaxAge(st.FirstTime, now, maxAge) {
			over = append(over, fmt.Sprintf("%s keeps a message from %s, older than its %s max age by more than %s", p.Name, st.FirstTime.UTC().Format(time.RFC3339), maxAge, busmigrate.MaxAgeSlack))
		}
	}
	if listed == 0 {
		return "the bus's stream report lists none of its provisioned streams, so their sizes are unknown"
	}
	if len(over) == 0 {
		return ""
	}
	return strings.Join(over, "; ") + ". The restore puts each stream under these limits, so wait for the stream to age under them, or lower what it holds"
}

// a2aBusStreamState reads each stream's state from the bus's monitoring
// endpoint, as nats-server reports it in /jsz.
func (r *PlatformAgentReconciler) a2aBusStreamState(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
	if r.busStreamState != nil {
		return r.busStreamState(ctx, agent)
	}
	if a2aBusStreamStateDefault != nil {
		return a2aBusStreamStateDefault(ctx, agent)
	}
	ctx, cancel := context.WithTimeout(ctx, a2aBusVarzTimeout)
	defer cancel()
	url := fmt.Sprintf("http://%s.%s.svc:%d%s", a2aNATSName(agent), agent.Namespace, a2aNATSMonitorPort, a2aBusJszStreamsPath)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := a2aBusVarzClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%s answered %s", url, resp.Status)
	}
	return decodeA2AJsz(url, resp.Body)
}

// decodeA2AJsz reads /jsz's per-stream state, keyed by stream name. Only one
// account (TRUSTED) runs JetStream, so names don't collide across accounts.
func decodeA2AJsz(url string, body io.Reader) (map[string]a2aBusStream, error) {
	var jsz struct {
		AccountDetails []struct {
			Streams []struct {
				Name   string `json:"name"`
				Config struct {
					Name         string        `json:"name"`
					MaxConsumers int           `json:"max_consumers"`
					MaxAge       time.Duration `json:"max_age"`
					RePublish    *struct {
						Dest string `json:"dest"`
					} `json:"republish"`
					Sources          []json.RawMessage `json:"sources"`
					Mirror           json.RawMessage   `json:"mirror"`
					SubjectTransform json.RawMessage   `json:"subject_transform"`
				} `json:"config"`
				State struct {
					Bytes     int64     `json:"bytes"`
					Msgs      int64     `json:"messages"`
					FirstTime time.Time `json:"first_ts"`
				} `json:"state"`
			} `json:"stream_detail"`
		} `json:"account_details"`
	}
	// The settings are read again from the same bytes the decode read
	// (decodeA2AJszSettings), so the decode stops where it did before:
	// at the end of the report's one value.
	var read bytes.Buffer
	if err := json.NewDecoder(io.TeeReader(body, &read)).Decode(&jsz); err != nil {
		return nil, fmt.Errorf("decoding %s: %w", url, err)
	}
	settings, unread := decodeA2AJszSettings(read.Bytes())
	streams := map[string]a2aBusStream{}
	for _, account := range jsz.AccountDetails {
		for _, stream := range account.Streams {
			st := a2aBusStream{Bytes: stream.State.Bytes, Msgs: stream.State.Msgs, FirstTime: stream.State.FirstTime, MaxConsumers: stream.Config.MaxConsumers, MaxAge: stream.Config.MaxAge,
				Sources: len(stream.Config.Sources), Mirror: jszObjectSet(stream.Config.Mirror), SubjectTransform: jszObjectSet(stream.Config.SubjectTransform)}
			st.Settings, st.SettingsUnread = settings[stream.Name], unread[stream.Name]
			if stream.Config.RePublish != nil {
				st.RePublishDest = stream.Config.RePublish.Dest
			}
			st.Origins = jszOriginNames(stream.Config.Mirror, stream.Config.Sources)
			streams[stream.Name] = st
		}
	}
	return streams, nil
}

// decodeA2AJszSettings reads, for each stream in a /jsz report, the
// settings capBucketSettingDrift checks, keyed by stream name. It is a
// second, separate read of the report, and each stream's config is decoded
// on its own: a setting the operator can't decode (a field a server reports
// with another type) leaves that stream's settings unread (nil, and named in
// unread, so A2ACapBucketHealthy stands) and fails none of the report's other readers, the session cap, the
// migration's limit check and the cap bucket's fill and routes. A stream
// whose report carries no config has none either.
//
// unread names the streams whose reported config it couldn't decode, apart
// from those reported without one.
func decodeA2AJszSettings(data []byte) (settings map[string]*a2aBusStreamSettings, unread map[string]bool) {
	var jsz struct {
		AccountDetails []struct {
			Streams []struct {
				Name   string          `json:"name"`
				Config json.RawMessage `json:"config"`
			} `json:"stream_detail"`
		} `json:"account_details"`
	}
	if json.NewDecoder(bytes.NewReader(data)).Decode(&jsz) != nil {
		return nil, nil
	}
	settings, unread = map[string]*a2aBusStreamSettings{}, map[string]bool{}
	for _, account := range jsz.AccountDetails {
		for _, stream := range account.Streams {
			var c struct {
				Name              string   `json:"name"`
				DenyDelete        bool     `json:"deny_delete"`
				Discard           string   `json:"discard"`
				Subjects          []string `json:"subjects"`
				MaxMsgsPerSubject int64    `json:"max_msgs_per_subject"`
				MaxBytes          int64    `json:"max_bytes"`
				Sealed            bool     `json:"sealed"`
			}
			if !jszObjectSet(stream.Config) {
				continue
			}
			if json.Unmarshal(stream.Config, &c) != nil || c.Name == "" {
				unread[stream.Name] = true
				continue
			}
			settings[stream.Name] = &a2aBusStreamSettings{DenyDelete: c.DenyDelete, Discard: c.Discard, Subjects: c.Subjects,
				MaxMsgsPerSubject: c.MaxMsgsPerSubject, MaxBytes: c.MaxBytes, Sealed: c.Sealed}
		}
	}
	return settings, unread
}

// jszObjectSet is true when a /jsz config field holds an object rather than
// being absent or null.
func jszObjectSet(raw json.RawMessage) bool { return len(raw) != 0 && string(raw) != "null" }

// jszOriginNames is the names of the streams a /jsz stream config's mirror and
// sources name, mirror first; one it can't decode is left out.
func jszOriginNames(mirror json.RawMessage, sources []json.RawMessage) []string {
	var names []string
	for _, raw := range append([]json.RawMessage{mirror}, sources...) {
		var origin struct {
			Name string `json:"name"`
		}
		if jszObjectSet(raw) && json.Unmarshal(raw, &origin) == nil && origin.Name != "" {
			names = append(names, origin.Name)
		}
	}
	return names
}

// reasonA2ABusMigrationLegUnknown is the Warning for a run whose leg this
// operator does not run.
const reasonA2ABusMigrationLegUnknown = "A2ABusMigrationLegUnknown"

// busMigrationLegUnknownMessage says what holding a run of an unknown leg
// means, and the two ways out.
func busMigrationLegUnknownMessage(run *agentv1alpha1.BusMigrationStatus) string {
	return fmt.Sprintf("unrecognised migration leg %s (run %s, phase %s): holding; nothing advances, the bus keeps its server count and the write freeze, and the provision Job waits. Upgrade the operator to the release that started the run, which carries it on, or turns it back if its deadline has passed meanwhile, or abandon the run: annotate the PlatformAgent %s=%s, which lifts the freeze and recreates every stream the run did not put back, empty",
		run.Leg, run.RunID, run.Phase, a2aBusMigrationAbandonAnnotation, run.RunID)
}

// holdUnknownBusMigrationLeg is a pass over a run whose leg this operator
// does not run: one a newer operator started, found after a rollback. It
// writes nothing to the run, so nothing the run's own operator reads
// changes: no phase moves, no pod or Job is made or deleted, the deadline
// does not apply, and the freeze and the provision hold stay
// (busMigrationFrozen, busMigrationHoldsProvision). Upgrading back resumes
// the run where it was. A Warning says so, once per run and phase
// (heldBusMigrationWarned); the A2ABusMigrating condition says it on every
// pass (unknownLegCondition). A person who gives the run up with the abandon annotation
// moves it to Failed, given up, on the next pass, as busMigrationActOnFailed
// does for any Failed run: the freeze lifts, and the provision Job recreates
// what the run did not put back.
func (r *PlatformAgentReconciler) holdUnknownBusMigrationLeg(agent *agentv1alpha1.PlatformAgent) {
	run := agent.Status.BusMigration
	if agent.Annotations[a2aBusMigrationAbandonAnnotation] == run.RunID {
		run.FailedIn, run.Phase = run.Phase, string(busMigrationFailed)
		run.Cause = fmt.Sprintf("this operator does not run the %s leg", run.Leg)
		run.Message = "held, then given up by the abandon annotation"
		return
	}
	key, seen := client.ObjectKeyFromObject(agent), run.RunID+"/"+run.Phase
	if prev, ok := r.heldBusMigrationWarned.Load(key); !ok || prev != seen {
		r.heldBusMigrationWarned.Store(key, seen)
		r.recordEvent(agent, corev1.EventTypeWarning, reasonA2ABusMigrationLegUnknown, busMigrationLegUnknownMessage(run))
	}
}

// unknownLegCondition is A2ABusMigrating for a run whose leg this operator
// does not run.
func unknownLegCondition(agent *agentv1alpha1.PlatformAgent, run *agentv1alpha1.BusMigrationStatus) metav1.Condition {
	if busMigrationPhase(run.Phase) == busMigrationAbandoned {
		return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionFalse, Reason: "Abandoned",
			Message: fmt.Sprintf("the %s migration %s did not complete and was undone (%s); the bus runs as it did before it", run.Leg, run.RunID, run.Cause)}
	}
	if busMigrationPhase(run.Phase) == busMigrationFailed {
		return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionFalse, Reason: "Failed",
			Message: fmt.Sprintf("the %s migration %s stopped (%s): %s.%s", run.Leg, run.RunID, run.Cause, run.Message, busMigrationFailedActions(agent))}
	}
	return metav1.Condition{Type: a2aBusMigratingConditionType, Status: metav1.ConditionTrue, Reason: "LegUnknown", Message: busMigrationLegUnknownMessage(run)}
}

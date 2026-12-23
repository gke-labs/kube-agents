package controller

import (
	"context"
	"time"

	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The onboarding built-in (#5623, cron Track 6): a session-route install's first look at its
// fleet, which the Platform Agent's oobe cron job does on the platform route today. It is a
// run-now-only row: it renders suspended on a nominal schedule and runs only when the operator
// sets its run-now annotation, once, on a first boot (onboardingRunNowDue). Until onboarding
// reaches parity with oobe it is a canary: it runs in shadow, delivers locally and stores its
// report on its own stream, beside oobe, which keeps running.
//
// The row is in the table on every install, whatever the route, so its name stays reserved and
// a route that changes doesn't delete and create the schedule again; only the run-now is keyed
// on the session route.
const (
	onboardingCanaryName = "onboarding" + builtinCanarySuffix
	// onboardingNominalSchedule is the cron spec.schedule requires. The row is always
	// suspended, so the slot never runs.
	onboardingNominalSchedule = "0 0 1 1 *"
	// onboardingFirstBootToken is the run-now token the operator sets on a first boot. A token
	// is handled once (status.lastHandledRunNow), so a fixed one can't run twice.
	onboardingFirstBootToken = "first-boot"
	// onboardingFirstBootWindow bounds a first boot: a PlatformAgent created longer ago than
	// this is an install that already ran, whose onboarding (by oobe, on the platform route) is
	// behind it, so a schedule created later (a release that adds the row, the profile enabled
	// later, the schedule deleted and created again) doesn't onboard it a second time.
	// Deleting and creating the PlatformAgent again is a reinstall, and onboards again.
	onboardingFirstBootWindow = 24 * time.Hour
	// onboardingCollector is the per-cluster inventory collector in the worker image
	// (a2a/Dockerfile.worker), and onboardingManifestFile where the parent saves its merge.
	onboardingCollector    = fleetAuditScripts + "cluster_inventory_collect.py"
	onboardingManifestFile = "/tmp/manifest-onboarding.json"
)

// onboardingChildCommand is the one command a cluster child runs, alone, so the worker returns
// the record it prints verbatim: every token is plain once the placeholders are filled, the form
// verbatim-results.json's entry for the collector matches and no other.
const onboardingChildCommand = "python3 " + onboardingCollector + " --record --project <project> --location <location> --cluster <cluster>"

// onboardingCanaryPrompt is the drift canary's route on the inventory collector
// (governance/onboarding_audit_sop.md): each child prints its cluster's sealed record, the
// parent, which reaches no cluster, merges the records into the stream's collector manifest
// (`--merge-records`), each paired with the cluster its child was delegated, so a changed, cut,
// missing or misnamed one is a coverage gap, and builds the findings document from it with
// #9572's assemble, fill and finish. The ranking is the parent's, in each fill.
var onboardingCanaryPrompt = "Run the onboarding inventory fleet audit (audit id onboarding) on every cluster the delegate tool lists as in scope.\n\n" +
	"Each cluster task's text: run, as its own command, exactly `" + onboardingChildCommand + "`, " +
	"and end with a one-line reply; the worker returns the record that command prints, starting CLUSTER_INVENTORY_RECORD, so never copy it into your reply.\n\n" +
	"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
	"Run `python3 " + onboardingCollector + " --merge-records <project>/<location>/<cluster>=<that child's saved path> ... --out " + onboardingManifestFile + "`, one pair for each cluster you delegated. " +
	"A cluster whose report has no `Saved verbatim to` line, or no report, is not inspected: name an empty file for it. " +
	"Run that merge once. If it refuses a record, that cluster is not inspected: never edit a saved file or run the merge again. " +
	fleetAuditFinishSteps("onboarding", "--manifest-file "+onboardingManifestFile, "--manifest-file "+onboardingManifestFile, fleetAuditFinishShadow) +
	" In each `fill`, rank the finding by the scoring in section 5 of the skill's onboarding reference (`/var/lib/agent-persona/skills/fleet-audit/references/onboarding-audit.md`): `--rationale` names B, L, detect, recover and C and their product, " +
	"and `--risk` says what that product means for this cluster. The severity stays the collector's."

// onboardingFirstBootShipped turns the row's first-boot run-now on. It ships off until the
// onboarding eval case (onboarding-canary-merges-sealed-child-records) has had three green
// nights: a first-boot run that fails leaves a Failed status.onboarding, and that record keeps
// the PlatformAgent from onboarding again. Tests of the first-boot path turn it on with
// withFirstBootShipped; none of them run in parallel.
var onboardingFirstBootShipped = false

// onboardingRow is the onboarding built-in's row.
func onboardingRow() builtinSchedule {
	return builtinSchedule{
		Name:            onboardingCanaryName,
		Canary:          true,
		RunNowOnly:      true,
		FirstBootRunNow: onboardingFirstBootShipped,
		StoredReport:    true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              onboardingNominalSchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                onboardingCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}
}

// onboardingNoteAnnotation says on the onboarding schedule why the operator does or doesn't set
// its first-boot run-now, so a suspended schedule that never runs reads as meant to. The
// operator writes it on every first-boot row and puts it back if it is edited or removed.
const onboardingNoteAnnotation = "kubeagents.x-k8s.io/onboarding-note"

// The notes onboardingRunNow gives.
const (
	onboardingNoteFirstBoot = "The operator sets the first-boot run-now: a session-route install on its first day."
	onboardingNotePlatform  = "Idle: onboarding runs only where the default route is session. This install routes to platform, where oobe onboards it."
	onboardingNoteOverride  = "Idle: an override in the PlatformAgent's spec.schedules suspends onboarding, so the operator sets no run-now."
	onboardingNoteHadRunNow = "The schedule has had a run-now, and the operator sets the first-boot one only once. See status.lastOutcome."
	onboardingNotePastDay   = "Idle: the PlatformAgent is more than a day old, so this isn't a first boot and the operator sets no run-now."
)

// onboardingRunNow reports whether the operator sets the first-boot run-now on the onboarding
// schedule sched (nil: the one it is about to create), at now, and the note saying why or why
// not ("" for a row that isn't a first-boot one). All of these must hold:
//   - the row is a first-boot one (onboarding), and the install routes to sessions
//     (resolveA2ADefaultRoute);
//   - no override suspends it (builtinRunNowSuspended);
//   - the schedule has had no run-now: no annotation, and none handled;
//   - the PlatformAgent was created within onboardingFirstBootWindow of now.
//
// An install whose route becomes session after the window never onboards this way; that is
// harmless while oobe runs on the platform route, and a gap to close before oobe is retired.
func onboardingRunNow(agent *agentv1alpha1.PlatformAgent, row builtinSchedule, sched *agentv1alpha1.AgentSchedule, now time.Time) (bool, string) {
	if !row.FirstBootRunNow || !row.RunNowOnly {
		return false, ""
	}
	if builtinRunNowSuspended(agent, row) {
		return false, onboardingNoteOverride
	}
	// status.onboarding is set once the first-boot run-now is: a schedule deleted and created
	// again doesn't onboard the PlatformAgent a second time.
	if agent.Status.Onboarding != nil {
		return false, onboardingNoteHadRunNow
	}
	if sched != nil && (sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != "" || sched.Status.LastHandledRunNow != "") {
		return false, onboardingNoteHadRunNow
	}
	if resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession {
		return false, onboardingNotePlatform
	}
	created := agent.CreationTimestamp.Time
	// A clock behind the API server's reads a new PlatformAgent as not yet created: age zero.
	if created.IsZero() || now.Sub(created) >= onboardingFirstBootWindow {
		return false, onboardingNotePastDay
	}
	return true, onboardingNoteFirstBoot
}

// onboardingRunNowDue is onboardingRunNow's answer alone.
func onboardingRunNowDue(agent *agentv1alpha1.PlatformAgent, row builtinSchedule, sched *agentv1alpha1.AgentSchedule, now time.Time) bool {
	due, _ := onboardingRunNow(agent, row, sched, now)
	return due
}

// setOnboardingNote writes note on sched, or removes the annotation for "".
func setOnboardingNote(sched *agentv1alpha1.AgentSchedule, note string) {
	if note == "" {
		delete(sched.Annotations, onboardingNoteAnnotation)
		if len(sched.Annotations) == 0 {
			sched.Annotations = nil
		}
		return
	}
	if sched.Annotations == nil {
		sched.Annotations = map[string]string{}
	}
	sched.Annotations[onboardingNoteAnnotation] = note
}

// setOnboardingRunNow sets the first-boot run-now token on sched.
func setOnboardingRunNow(sched *agentv1alpha1.AgentSchedule) {
	if sched.Annotations == nil {
		sched.Annotations = map[string]string{}
	}
	sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = onboardingFirstBootToken
}

// builtinNow is the clock the built-in renderer reads; nil builtinClock is time.Now.
func (r *PlatformAgentReconciler) builtinNow() time.Time {
	if r.builtinClock != nil {
		return r.builtinClock()
	}
	return time.Now()
}

// The status.onboarding phases.
const (
	onboardingPhaseRequested = "Requested"
	onboardingPhaseRunning   = "Running"
	onboardingPhaseSucceeded = "Succeeded"
	onboardingPhaseFailed    = "Failed"

	// onboardingReasonNotStarted is a first-boot run-now the schedule dropped without starting
	// a task.
	onboardingReasonNotStarted = "NotStarted"

	// onboardingReasonSuperseded is a first-boot run-now a person's run-now replaced before
	// the record saw its task.
	onboardingReasonSuperseded = "Superseded"
)

// onboardingStatus is the status.onboarding this pass writes, from the operator's onboarding
// schedule, or nil to leave the field as it is: no first-boot row rendered, no schedule of the
// operator's on its name, or nothing new to say.
func (r *PlatformAgentReconciler) onboardingStatus(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*agentv1alpha1.PlatformAgentOnboardingStatus, error) {
	if r.schedulesUnreadable {
		return nil, nil
	}
	for _, row := range r.builtinScheduleRows(agent) {
		if !row.FirstBootRunNow {
			continue
		}
		var sched agentv1alpha1.AgentSchedule
		err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: row.Name}, &sched)
		switch {
		case apierrors.IsNotFound(err):
			return nil, nil
		case err != nil:
			// The field is left as it is: a refused read is the BuiltinSchedules condition's
			// to show, and it mustn't fail the A2A pass.
			logf.FromContext(ctx).Error(err, "reading the onboarding schedule; status.onboarding is left as it is", "schedule", row.Name)
			return nil, nil
		case !ownedBuiltinSchedule(&sched, agent):
			return nil, nil
		}
		return onboardingStatusFor(agent.Status.Onboarding, &sched, r.builtinNow()), nil
	}
	return nil, nil
}

// onboardingStatusFor is status.onboarding after reading sched, the operator's onboarding
// schedule, given have, what the PlatformAgent carries. It follows the first-boot run only, and
// an ended run's record never changes again. nil when no first-boot run-now has been set.
//
// Once the run has a task, it is followed by that task's id, not by the token: a run-now a
// person sets later replaces the annotation and LastHandledRunNow, and must neither freeze this
// record nor lend it its own run's outcome. A first-boot run-now the schedule dropped without
// starting a task (a gateway refusal such as profile_unknown, or the gateway unreachable past
// the starting deadline) ends Failed with onboardingReasonNotStarted: the row runs only by
// run-now, so nothing tries it again. One a person's run-now replaced before the record saw
// its task ends Failed with onboardingReasonSuperseded.
func onboardingStatusFor(have *agentv1alpha1.PlatformAgentOnboardingStatus, sched *agentv1alpha1.AgentSchedule, now time.Time) *agentv1alpha1.PlatformAgentOnboardingStatus {
	if have != nil && (have.Phase == onboardingPhaseSucceeded || have.Phase == onboardingPhaseFailed) {
		return have
	}
	st := sched.Status
	if have != nil && have.TaskID != "" {
		return onboardingStatusOfTask(have, st)
	}
	handled := st.LastHandledRunNow == onboardingFirstBootToken
	if !handled && sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != onboardingFirstBootToken {
		if have == nil || (st.PendingSlot != nil && st.PendingSlot.RunNow == onboardingFirstBootToken) {
			return have
		}
		// A person's run-now replaced the first-boot one before this record saw a task: the
		// schedule ran theirs instead, or adopted the first-boot task under their token, so
		// no task can be told apart as the first-boot run's.
		out := have.DeepCopy()
		out.Phase, out.Reason, out.CompletedAt = onboardingPhaseFailed, onboardingReasonSuperseded, ptrTime(now)
		return out
	}
	out := &agentv1alpha1.PlatformAgentOnboardingStatus{Phase: onboardingPhaseRequested, RequestedAt: metav1.NewTime(now)}
	if have != nil {
		out = have.DeepCopy()
	}
	switch {
	case !handled:
		out.Phase = onboardingPhaseRequested
	case st.ActiveTaskID != "":
		out.Phase, out.TaskID = onboardingPhaseRunning, st.ActiveTaskID
	case st.LastOutcome != "" && st.LastCompletionTime != nil && st.PendingSlot == nil && st.LastTaskID != "":
		// The row never runs on its slot and the first-boot run-now is its first, so the last
		// run is that one.
		out.TaskID = st.LastTaskID
		return onboardingStatusOfTask(out, st)
	case st.PendingSlot == nil && st.LastTaskID == "":
		// Handled with no task ever started: the schedule dropped the run-now.
		out.Phase, out.Reason, out.CompletedAt = onboardingPhaseFailed, onboardingReasonNotStarted, ptrTime(now)
	}
	return out
}

// onboardingStatusOfTask is have, which names its task, after reading st: Running while that
// task is the schedule's active one, ended once it is the schedule's last or a settled entry in
// its recent runs, else unchanged. The recent runs hold its end after a person's run-now starts
// another run in the same schedule pass that settled it, when LastTaskID has already moved on.
func onboardingStatusOfTask(have *agentv1alpha1.PlatformAgentOnboardingStatus, st agentv1alpha1.AgentScheduleStatus) *agentv1alpha1.PlatformAgentOnboardingStatus {
	out := have.DeepCopy()
	switch {
	case st.ActiveTaskID == out.TaskID:
		out.Phase = onboardingPhaseRunning
	case st.LastTaskID == out.TaskID && st.LastOutcome != "" && st.LastCompletionTime != nil:
		settleOnboardingStatus(out, st.LastOutcome, st.LastReason, st.LastCompletionTime)
	default:
		for _, run := range st.RecentRuns {
			if run.TaskID == out.TaskID && run.Outcome != "" && run.CompletionTime != nil {
				settleOnboardingStatus(out, run.Outcome, run.Reason, run.CompletionTime)
				break
			}
		}
	}
	return out
}

// settleOnboardingStatus ends out with its run's outcome: Succeeded, or Failed with the run's
// reason, falling back to its outcome.
func settleOnboardingStatus(out *agentv1alpha1.PlatformAgentOnboardingStatus, outcome, reason string, completed *metav1.Time) {
	out.CompletedAt = completed.DeepCopy()
	if outcome == agentv1alpha1.AgentScheduleOutcomeSucceeded {
		out.Phase = onboardingPhaseSucceeded
		return
	}
	out.Phase, out.Reason = onboardingPhaseFailed, outcome
	if reason != "" {
		out.Reason = reason
	}
}

// onboardingStatusCurrent reports whether status.onboarding needs no write: want is nil, the
// PlatformAgent carries it already, or the served CRD was seen to prune the field recently.
func (r *PlatformAgentReconciler) onboardingStatusCurrent(agent *agentv1alpha1.PlatformAgent, want *agentv1alpha1.PlatformAgentOnboardingStatus) bool {
	return want == nil || r.onboardingStatusPruned(agent) || equality.Semantic.DeepEqual(agent.Status.Onboarding, want)
}

// setOnboardingStatus writes want onto agent, never clearing the field, and reports whether
// the write carries one.
func setOnboardingStatus(agent *agentv1alpha1.PlatformAgent, want *agentv1alpha1.PlatformAgentOnboardingStatus) bool {
	if want != nil {
		agent.Status.Onboarding = want.DeepCopy()
	}
	return agent.Status.Onboarding != nil
}

// onboardingStatusPruned reports a fresh record that the served CRD drops status.onboarding
// (noteOnboardingEcho), reprobed on the status.usage cadence.
func (r *PlatformAgentReconciler) onboardingStatusPruned(agent *agentv1alpha1.PlatformAgent) bool {
	recorded, pruned := r.prunedOnboardingStatus.Load(client.ObjectKeyFromObject(agent))
	return pruned && time.Since(recorded.(time.Time)) < usageStatusReprobeInterval
}

// noteOnboardingEcho reads status.onboarding back after a status write that carried it: an echo
// without it is the served CRD pruning it.
func (r *PlatformAgentReconciler) noteOnboardingEcho(agent *agentv1alpha1.PlatformAgent, written bool) {
	if !written {
		return
	}
	key := client.ObjectKeyFromObject(agent)
	if agent.Status.Onboarding != nil {
		r.prunedOnboardingStatus.Delete(key)
		return
	}
	r.prunedOnboardingStatus.Store(key, time.Now())
}

// onboardingScheduleStatusChanged admits an update to the onboarding canary's schedule that moves
// its run-now annotation or the run status status.onboarding reads (onboardingStatusFor). The
// schedule controller writes those through /status and an annotation, neither of which moves the
// generation, so without it status.onboarding would wait for the steady-state requeue, and a
// by-hand run-now set before the pass saw the first-boot run would leave the record at Requested.
func onboardingScheduleStatusChanged() predicate.Predicate {
	return predicate.Funcs{
		UpdateFunc: func(e event.UpdateEvent) bool {
			oldSchedule, okOld := e.ObjectOld.(*agentv1alpha1.AgentSchedule)
			newSchedule, okNew := e.ObjectNew.(*agentv1alpha1.AgentSchedule)
			if !okOld || !okNew || newSchedule.Name != onboardingCanaryName {
				return false
			}
			if oldSchedule.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != newSchedule.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] {
				return true
			}
			was, is := oldSchedule.Status, newSchedule.Status
			return was.LastHandledRunNow != is.LastHandledRunNow || was.ActiveTaskID != is.ActiveTaskID ||
				was.LastTaskID != is.LastTaskID || was.LastOutcome != is.LastOutcome ||
				!equality.Semantic.DeepEqual(was.LastCompletionTime, is.LastCompletionTime) ||
				!equality.Semantic.DeepEqual(was.PendingSlot, is.PendingSlot)
		},
		CreateFunc:  func(event.CreateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

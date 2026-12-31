/*
Copyright 2026 The Kubernetes Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The service-account role watch as a helpers script row (#5622): the Hermes job
// sa-role-watch's replacement. It ships as a canary beside the unchanged Hermes job:
// its result is delivered locally and it carries dry_run, so it posts nothing.
//
// A run of the sa-role-watch script on the helpers profile is the one task the
// credential broker gives the sa-role-watch routes (credential_proxy.report_sa_role_watch_permits),
// which read the PlatformAgent, the install's ServiceAccounts and IAM policies on the
// broker's own credential. The broker trusts the script and profile names, so those names
// are only as good as what the profile runs under them. The chart's
// kube-agents-helpers-script-paths admission policy pins the profile, but only on a create
// or update: a profile written before the policy existed, or before Helm applied it in the
// same release, is never checked (#9905). So the row sets PinGate: it renders only while the
// live helpers profile matches the same pins, read on every pass from the chart's pin
// document (pinGateVerdict), and only in the release's own namespace, the one the policy
// matches. Its script's path is the document's, not a constant here.
const (
	saRoleWatchCanaryName = "sa-role-watch" + builtinCanarySuffix
	// The Hermes job's time (agents/platform/cron/jobs.json: sa-role-watch).
	saRoleWatchSchedule = "25 * * * *"
	// The helpers profile's spec.scripts name for sa_role_watch.py.
	saRoleWatchScript = "sa-role-watch"

	// The row's parameters (agents/helpers/persona/persona.yaml), which sa_role_watch.py
	// reads as KA_PARAM_MANAGEMENT_PROJECT and KA_PARAM_NAMESPACE.
	saRoleWatchManagementProjectParameter = "management_project"
	saRoleWatchNamespaceParameter         = "namespace"
)

// helpersImageSuffix is what may follow a pinned repository in an image reference: a tag,
// a sha256 digest, or a tag and then a digest. The admission policy's `imageSuffix`.
var helpersImageSuffix = regexp.MustCompile(`^(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?$`)

// pinGateWithdrawRequeue is how soon a pass looks again after withdrawPinGateRows could not
// finish: a read or delete that failed. The retry comes from this requeue alone, never from
// a status write: the condition is written at most once per pass, and once per fault
// (pinGateWithdrawFailed), so a delete refused for good costs one pass a minute, not a loop.
const pinGateWithdrawRequeue = time.Minute

// The operations withdrawPinGateRows reports a failure of.
const (
	pinGateWithdrawRead   = "read"
	pinGateWithdrawDelete = "deleted"
)

// pinGateRetiredRows are gated rows' names that may still be rendered from an earlier
// release though their row has left the table: the withdraw deletes them too.
// listing-none-watch-canary is on it for a second reason: it leaves the table whenever the
// install's incident count stops reading the proposal listing (listingNoneWatchRows).
var pinGateRetiredRows = []string{saRoleWatchCanaryName, listingNoneWatchCanaryName, eodReportCanaryName, memoryDreamCanaryName, memoryDreamName}

// saRoleWatchRow is the canary row. Its parameters are the PlatformAgent's management
// project, which the script requires, and the PlatformAgent's own namespace, where the
// script reads the PlatformAgent and its ServiceAccounts. A run that finds nothing posts
// nothing (silentWhenClean): the script prints [SILENT] then.
func saRoleWatchRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	return builtinSchedule{
		Name:    saRoleWatchCanaryName,
		Canary:  true,
		PinGate: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   saRoleWatchSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     saRoleWatchScript,
			Delivery:   agentv1alpha1.AgentScheduleDelivery{SilentWhenClean: true},
			// No activeDeadlineSeconds: a run takes the profile's deadline whatever the row
			// says, as feedback-prompt-canary's does.
			Parameters: map[string]string{
				saRoleWatchManagementProjectParameter: scopeManagementProject(agent),
				saRoleWatchNamespaceParameter:         agent.Namespace,
			},
		},
	}
}

// helpersImageInRepository is the admission policy's image check: the image is the
// repository followed by a tag, a digest, or both.
func helpersImageInRepository(image, repository string) bool {
	return len(image) > len(repository) && strings.HasPrefix(image, repository) &&
		helpersImageSuffix.MatchString(image[len(repository):])
}

// withdrawPinGateRows runs first in every PlatformAgent pass, before any stage that can fail
// or park it: it deletes the operator's own schedule for each PinGate row that may not render
// (pinGateVerdict), so a pass that stops early, before reconcileBuiltinSchedules, never
// leaves a withheld row in place to fire. It touches no other schedule, and nothing that
// isn't the operator's (ownedBuiltinSchedule). It never stops the pass: a failure is logged,
// written to the BuiltinSchedules condition (the pass's first failure only, so two failing
// rows don't write over each other and loop), and answered with a requeue (the returned
// duration, the soonest any row asked for; zero when every row finished).
func (r *PlatformAgentReconciler) withdrawPinGateRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent) time.Duration {
	if r.schedulesUnreadable {
		// No AgentSchedule CRD, or a role that can't read schedules: there is no row to see.
		return 0
	}
	rows := map[string]builtinSchedule{}
	names := map[string]bool{}
	for _, row := range r.builtinScheduleRows(agent) {
		if row.PinGate {
			rows[row.Name] = row
			names[row.Name] = true
		}
	}
	for _, name := range pinGateRetiredRows {
		names[name] = true
	}
	sorted := make([]string, 0, len(names))
	for name := range names {
		sorted = append(sorted, name)
	}
	sort.Strings(sorted)
	var requeue time.Duration
	reported := false
	for _, name := range sorted {
		row, inTable := rows[name]
		var rowp *builtinSchedule
		if inTable {
			rowp = &row
		}
		d, failed := r.withdrawPinGateRow(ctx, agent, name, rowp, !reported)
		if failed {
			reported = true
		}
		if d > 0 && (requeue == 0 || d < requeue) {
			requeue = d
		}
	}
	return requeue
}

// withdrawPinGateRow is withdrawPinGateRows for one row, by name; row is nil for a name no
// longer in the table. failed is whether it could not finish; report whether it may write
// the condition.
func (r *PlatformAgentReconciler) withdrawPinGateRow(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name string, row *builtinSchedule, report bool) (requeue time.Duration, failed bool) {
	log := logf.FromContext(ctx)
	var sched agentv1alpha1.AgentSchedule
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &sched)
	switch {
	case apierrors.IsNotFound(err):
		return 0, false
	case err != nil:
		return r.pinGateWithdrawFailed(ctx, agent, name, pinGateWithdrawRead, "", err, report), true
	case !ownedBuiltinSchedule(&sched, agent) || sched.DeletionTimestamp != nil:
		return 0, false
	}
	reason := "it is no longer in the built-in table"
	if row != nil {
		why, render := r.pinGateVerdict(ctx, agent, *row)
		if render {
			return 0, false
		}
		reason = why
	}
	// The UID precondition: a schedule deleted and created again under the name since the
	// read is not this one, and is left for the next pass to judge.
	if err := r.Delete(ctx, &sched, client.Preconditions{UID: &sched.UID}); err != nil && !apierrors.IsNotFound(err) {
		if apierrors.IsConflict(err) {
			// Replaced since the read: not a failure to report. The next pass judges the
			// schedule now under the name.
			log.Info("a pin-gated built-in schedule was replaced since it was read; looking again soon", "schedule", name)
			return builtinSchedulesPendingRequeue, false
		}
		if reason == "" {
			reason = "it may not render here"
		}
		return r.pinGateWithdrawFailed(ctx, agent, name, pinGateWithdrawDelete, reason, err, report), true
	}
	log.Info("deleted a pin-gated built-in schedule, which may not render", "schedule", name, "reason", reason)
	return 0, false
}

// pinGateWithdrawFailed logs what withdrawPinGateRow could not do for row name, and asks for
// another look. When report is true it writes the BuiltinSchedules condition at once, since
// the pass may stop before the status write at its end, but only when the stored condition
// doesn't already cover the row (pinGateConditionCovers): the renderer reports the same
// refused delete as WritesForbidden, and every status write enqueues another pass (the
// PlatformAgent watch has no generation predicate), so writing over it would loop. A failed
// status write is logged and goes no further.
func (r *PlatformAgentReconciler) pinGateWithdrawFailed(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name, op, why string, err error, report bool) time.Duration {
	message := pinGateWithdrawPrefix(name, op, err) + fmt.Sprintf("%v", err)
	if why != "" {
		message = pinGateWithdrawPrefix(name, op, err) + fmt.Sprintf("it is withheld (%s); %v", why, err)
	}
	logf.FromContext(ctx).Info("could not withdraw a pin-gated built-in schedule; looking again", "message", message)
	if !report {
		return pinGateWithdrawRequeue
	}
	want := &metav1.Condition{
		Type:               builtinSchedulesConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             builtinSchedulesReasonWithheld,
		Message:            message,
		ObservedGeneration: agent.Generation,
	}
	if !pinGateConditionCovers(agent, name, op, err) {
		setBuiltinSchedulesCondition(agent, want, metav1.Now())
		if err := r.Status().Update(ctx, agent); err != nil {
			logf.FromContext(ctx).Info("could not write the BuiltinSchedules condition", "err", err)
		}
	}
	return pinGateWithdrawRequeue
}

// pinGateWithdrawPrefix opens the step's own BuiltinWithheld message for a failed op on row
// name: the row, the op, and the API status reason of err (Unknown for an error that carries
// none). pinGateWithdrawFailed writes it and pinGateConditionCovers matches it, so the two
// can't drift apart; the error text after it may change from pass to pass.
func pinGateWithdrawPrefix(name, op string, err error) string {
	reason := string(apierrors.ReasonForError(err))
	if reason == "" {
		reason = string(metav1.StatusReasonUnknown)
	}
	return fmt.Sprintf("%s could not be %s (%s): ", name, op, reason)
}

// pinGateConditionCovers reports a stored BuiltinSchedules condition that is already what
// this failure (row name, op, err) would produce, its error text aside: the step's own
// BuiltinWithheld for the same row, op and status reason, or, for a refused (403) delete, the
// renderer's WritesForbidden entry for deleting this row. Anything else, a stale condition
// about another failure included, is written over.
func pinGateConditionCovers(agent *agentv1alpha1.PlatformAgent, name, op string, err error) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType)
	switch {
	case existing == nil:
		return false
	case existing.Reason == builtinSchedulesReasonWithheld:
		return strings.HasPrefix(existing.Message, pinGateWithdrawPrefix(name, op, err))
	case existing.Reason == builtinSchedulesReasonForbidden:
		return op == pinGateWithdrawDelete && apierrors.IsForbidden(err) &&
			strings.Contains(existing.Message, builtinRefusedWritePrefix("delete", name))
	}
	return false
}

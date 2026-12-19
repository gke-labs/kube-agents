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
	"encoding/json"
	"fmt"
	"os"
	"regexp"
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
// same release, is never checked (#9905). So the row renders only while the live helpers
// profile matches the same pins (helpersScriptPinFailures), read on every pass, and only in the
// release's own namespace, the one the policy matches.
const (
	saRoleWatchCanaryName = "sa-role-watch" + builtinCanarySuffix
	// The Hermes job's time (agents/platform/cron/jobs.json: sa-role-watch).
	saRoleWatchSchedule = "25 * * * *"
	// The helpers profile's spec.scripts name for sa_role_watch.py.
	saRoleWatchScript = "sa-role-watch"
	// saRoleWatchScriptPath is where a2a/Dockerfile.worker puts the script, the path the
	// chart's profile entry and its admission policy's `pinned` variable name
	// (TestSARoleWatchScriptPathIsTheChartsPin holds the three equal).
	saRoleWatchScriptPath = "/opt/kube-agents/scripts/helpers/sa_role_watch.py"

	// The row's parameters (agents/helpers/persona/persona.yaml), which sa_role_watch.py
	// reads as KA_PARAM_MANAGEMENT_PROJECT and KA_PARAM_NAMESPACE.
	saRoleWatchManagementProjectParameter = "management_project"
	saRoleWatchNamespaceParameter         = "namespace"

	// helpersImageRepositoriesEnv is the helpers profile's harness and persona image
	// repositories, as the admission policy pins them: JSON {"harness": ..., "persona": ...}.
	// The chart sets it on the operator from kube-agents.helpersProfileImageRepositories, the
	// helper the policy renders its repositories from, and under the guard the policy ships
	// under (kube-agents.helpersScriptPinShips). Unset, the row never renders: there is no
	// compiled default, so the operator can't pin repositories the policy doesn't.
	helpersImageRepositoriesEnv = "HELPERS_PROFILE_IMAGE_REPOSITORIES"
)

// helpersImageSuffix is what may follow a pinned repository in an image reference: a tag,
// a sha256 digest, or a tag and then a digest. The admission policy's `imageSuffix`.
var helpersImageSuffix = regexp.MustCompile(`^(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?$`)

// saRoleWatchRow is the canary row. Its parameters are the PlatformAgent's management
// project, which the script requires, and the PlatformAgent's own namespace, where the
// script reads the PlatformAgent and its ServiceAccounts. A run that finds nothing posts
// nothing (silentWhenClean): the script prints [SILENT] then.
func saRoleWatchRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	return builtinSchedule{
		Name:           saRoleWatchCanaryName,
		Canary:         true,
		HelpersPinGate: true,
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

// helpersImageRepositories reads helpersImageRepositoriesEnv. set is false when it is unset
// or empty; ok is false too when it isn't the JSON object the chart writes, or leaves either
// repository empty.
func helpersImageRepositories() (harness, persona string, set, ok bool) {
	raw := strings.TrimSpace(os.Getenv(helpersImageRepositoriesEnv))
	if raw == "" {
		return "", "", false, false
	}
	var repos struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	}
	if err := json.Unmarshal([]byte(raw), &repos); err != nil {
		return "", "", true, false
	}
	if repos.Harness == "" || repos.Persona == "" {
		return "", "", true, false
	}
	return repos.Harness, repos.Persona, true, true
}

// helpersImageInRepository is the admission policy's image check: the image is the
// repository followed by a tag, a digest, or both.
func helpersImageInRepository(image, repository string) bool {
	return len(image) > len(repository) && strings.HasPrefix(image, repository) &&
		helpersImageSuffix.MatchString(image[len(repository):])
}

// helpersPinnedRow is a row that may set HelpersPinGate: its name, and its helpers script's
// spec.scripts name and the path the admission policy pins it to.
type helpersPinnedRow struct {
	name, script, path string
}

// helpersPinnedRows is every row that may set HelpersPinGate, each a script the credential
// broker grants reads to on the script and profile names alone: sa-role-watch
// (report_sa_role_watch_permits) and upgrade-readiness-watch
// (report_upgrade_readiness_watch_permits). Every one is judged by the same verdict against
// the same image repositories; only the script entry differs. In the order the pass-start
// withdrawal visits them.
var helpersPinnedRows = []helpersPinnedRow{
	{saRoleWatchCanaryName, saRoleWatchScript, saRoleWatchScriptPath},
	{upgradeReadinessWatchCanaryName, upgradeReadinessWatchScript, upgradeReadinessWatchScriptPath},
}

// helpersPinFor is the pinned row named name, if there is one.
func helpersPinFor(name string) (helpersPinnedRow, bool) {
	for _, pin := range helpersPinnedRows {
		if pin.name == name {
			return pin, true
		}
	}
	return helpersPinnedRow{}, false
}

// helpersScriptPinFailures is each of the admission policy's pins the helpers profile fails,
// named: the entry script's path, scriptsOnly, tools, and the persona and harness images
// with the image seen. Empty when it passes every one.
func helpersScriptPinFailures(profile *agentv1alpha1.AgentProfile, script, path, harnessRepo, personaRepo string) []string {
	var failed []string
	found := false
	for _, s := range profile.Spec.Scripts {
		if s.Name != script {
			continue
		}
		found = true
		if s.Path != path {
			failed = append(failed, fmt.Sprintf("path: its %s script's path is %q, not %q", script, truncateForCondition(s.Path, saRoleWatchValueCap), path))
		}
	}
	if !found {
		failed = append(failed, fmt.Sprintf("path: spec.scripts has no %s entry", script))
	}
	if !profile.Spec.ScriptsOnly {
		failed = append(failed, "scriptsOnly: spec.scriptsOnly isn't true")
	}
	if n := len(profile.Spec.Tools); n > 0 {
		failed = append(failed, fmt.Sprintf("tools: spec.tools has %d entries, and must have none", n))
	}
	if !helpersImageInRepository(profile.Spec.Persona.Image, personaRepo) {
		failed = append(failed, fmt.Sprintf("persona image: %q isn't in the repository %q", truncateForCondition(profile.Spec.Persona.Image, saRoleWatchValueCap), personaRepo))
	}
	if !helpersImageInRepository(profile.Spec.Harness.Image, harnessRepo) {
		failed = append(failed, fmt.Sprintf("harness image: %q isn't in the repository %q", truncateForCondition(profile.Spec.Harness.Image, saRoleWatchValueCap), harnessRepo))
	}
	return failed
}

// saRoleWatchNoPolicyLogMsg is the line logged once per operator process while
// helpersImageRepositoriesEnv is unset: the chart renders it only where it ships the
// kube-agents-helpers-script-paths admission policy.
const saRoleWatchNoPolicyLogMsg = saRoleWatchCanaryName + " and " + upgradeReadinessWatchCanaryName + " withheld: no admission policy (" + helpersImageRepositoriesEnv + " unset)"

// saRoleWatchNoPolicyNoted logs saRoleWatchNoPolicyLogMsg once per operator process, and
// only where the profile is installed: where it isn't, the row wouldn't render anyway. A
// read that fails says nothing, as the verdict says nothing without the repositories.
func (r *PlatformAgentReconciler) saRoleWatchNoPolicyNoted(ctx context.Context, namespace, name string) {
	if r.saRoleWatchNoPolicyLogged.Load() || r.agentProfilesUnreadable {
		return
	}
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &profile); err != nil || profile.DeletionTimestamp != nil {
		return
	}
	if r.saRoleWatchNoPolicyLogged.CompareAndSwap(false, true) {
		logf.FromContext(ctx).Info(saRoleWatchNoPolicyLogMsg)
	}
}

// saRoleWatchValueCap caps a value a namespace admin wrote in the condition message.
const saRoleWatchValueCap = 200

// withheldSARoleWatchRows is rows less each HelpersPinGate row that may not render, and
// why, one entry per row withheld with a reason (a row withheld silently has none). It fails
// closed: a row it withholds is not rendered, and one already rendered is deleted
// (deleteWithheldSARoleWatchRows, and withdrawSARoleWatchRow at the top of every pass).
func (r *PlatformAgentReconciler) withheldSARoleWatchRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) (kept []builtinSchedule, withheld []string) {
	for _, row := range rows {
		if !row.HelpersPinGate {
			kept = append(kept, row)
			continue
		}
		reason, render := r.saRoleWatchVerdict(ctx, agent, row)
		if render {
			kept = append(kept, row)
			continue
		}
		if reason != "" {
			withheld = append(withheld, row.Name+" is not rendered: "+reason)
		}
	}
	return kept, withheld
}

// saRoleWatchVerdict decides whether a pinned row (helpersPinnedRows: sa-role-watch's or
// upgrade-readiness-watch's) renders: render, or the reason not to (empty to withhold it
// silently). It renders only when all hold:
//   - the row is a pinned row, on its own script and the helpers profile. Another row that
//     sets HelpersPinGate is withheld, with the reason, rather than checked against pins
//     that are not its own;
//   - the agent is in the release's own namespace (r.OperatorNamespace), the one namespace
//     where the chart's admission policy holds a profile named helpers. Withheld silently
//     anywhere else, and where the operator's namespace is unknown;
//   - its profile is installed. Not installed (absent, being deleted, or no AgentProfile
//     CRD) withholds it silently, as installedProfileRows drops any row whose profile is
//     not installed: that is the default install (profiles.helpers is off), not a fault. A
//     role that cannot read AgentProfiles withholds it silently too: no informer runs;
//   - the profile reads. Any other read error, a 403 included, withholds it with the error;
//   - the operator has the image repositories (helpersImageRepositoriesEnv). Unset, as on an
//     install without the admission policy (where the broker serves no sa-role-watch or
//     upgrade-readiness-watch routes either) or an operator ahead of its chart, withholds it
//     with no condition, and with one log line per operator process where the profile is
//     installed (saRoleWatchNoPolicyNoted). Checked before the profile is read for the verdict, so a
//     read error there says nothing either; set to something the chart wouldn't write
//     withholds it with the reason;
//   - for the sa-role-watch row, the PlatformAgent names a management project.
//     sa_role_watch.py requires it and exits with an error without one, so a row without it
//     would only fail every hour; withheld with the reason instead, so the condition says
//     what to set. upgrade_readiness_watch.py reads its projects from the broker and takes
//     no parameter;
//   - the profile passes every pin for the row's own script entry (helpersScriptPinFailures).
func (r *PlatformAgentReconciler) saRoleWatchVerdict(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule) (reason string, render bool) {
	pin, pinned := helpersPinFor(row.Name)
	if !pinned || row.Spec.Script != pin.script || row.Spec.ProfileRef.Name != helpersProfileName {
		return "it sets the helpers pin gate but is not a pinned helpers script row", false
	}
	if r.OperatorNamespace == "" || agent.Namespace != r.OperatorNamespace {
		return "", false
	}
	// No image repositories: an install without the admission policy (or an operator ahead of
	// its chart), where the broker serves no sa-role-watch or upgrade-readiness-watch routes
	// either. No condition, whatever a profile read would say; logged once per operator
	// process where the profile is installed (saRoleWatchNoPolicyNoted).
	harnessRepo, personaRepo, set, ok := helpersImageRepositories()
	name := row.Spec.ProfileRef.Name
	if !set {
		r.saRoleWatchNoPolicyNoted(ctx, agent.Namespace, name)
		return "", false
	}
	if r.agentProfilesUnreadable {
		// No AgentProfile informer runs, and a cached read would start one that never
		// syncs; installedProfileRows renders nothing on this role either.
		return "", false
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &profile)
	switch {
	case apierrors.IsNotFound(err), meta.IsNoMatchError(err):
		return "", false
	case err != nil:
		return fmt.Sprintf("the %s AgentProfile could not be read (%v)", name, err), false
	case profile.DeletionTimestamp != nil:
		return "", false
	}
	if !ok {
		return fmt.Sprintf("%s is not the {\"harness\": ..., \"persona\": ...} the chart writes, so there is nothing to check the %s profile's images against", helpersImageRepositoriesEnv, name), false
	}
	if row.Name == saRoleWatchCanaryName && row.Spec.Parameters[saRoleWatchManagementProjectParameter] == "" {
		return "the PlatformAgent sets no management project (spec.harness.projectId), which the script requires", false
	}
	if failed := helpersScriptPinFailures(&profile, pin.script, pin.path, harnessRepo, personaRepo); len(failed) > 0 {
		return fmt.Sprintf("the %s AgentProfile fails the kube-agents-helpers-script-paths pins: %s", name, strings.Join(failed, "; ")), false
	}
	return "", true
}

// saRoleWatchWithdrawRequeue is how soon a pass looks again after withdrawSARoleWatchRow
// could not finish: a read or delete that failed. The retry comes from this requeue alone,
// never from a status write: the condition is written once per fault (saRoleWatchWithdrawFailed),
// so a delete refused for good costs one pass a minute, not a loop.
const saRoleWatchWithdrawRequeue = time.Minute

// withdrawSARoleWatchRow runs first in every PlatformAgent pass, before any stage that can
// fail or park it: it deletes the operator's own schedule for each pinned row
// (helpersPinnedRows) that may not render (saRoleWatchVerdict), so a pass that stops early,
// before reconcileBuiltinSchedules, never leaves a withheld row in place to fire. It touches
// no other schedule, and nothing that isn't the operator's (ownedBuiltinSchedule). It never
// stops the pass: a failure is logged, written to the BuiltinSchedules condition, and
// answered with a requeue (the returned duration, the soonest any row asked for; zero when
// every row finished). Only the pass's first failure writes the condition: two rows writing
// over each other's would enqueue a pass every time, since every status write does. So while
// an earlier row's withdrawal keeps failing, a later row's failure reaches only the log and
// the requeue, never the condition, until the earlier row's clears.
func (r *PlatformAgentReconciler) withdrawSARoleWatchRow(ctx context.Context, agent *agentv1alpha1.PlatformAgent) time.Duration {
	if r.schedulesUnreadable {
		// No AgentSchedule CRD, or a role that can't read schedules: there is no row to see.
		return 0
	}
	var soonest time.Duration
	reported := false
	for _, pin := range helpersPinnedRows {
		d, failed := r.withdrawHelpersPinnedRow(ctx, agent, pin.name, !reported)
		reported = reported || failed
		if d > 0 && (soonest == 0 || d < soonest) {
			soonest = d
		}
	}
	return soonest
}

// withdrawHelpersPinnedRow is withdrawSARoleWatchRow for the one pinned row named name.
// failed reports a read or delete that failed; report says whether it may write the
// condition for it.
func (r *PlatformAgentReconciler) withdrawHelpersPinnedRow(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name string, report bool) (requeue time.Duration, failed bool) {
	log := logf.FromContext(ctx)
	var sched agentv1alpha1.AgentSchedule
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &sched)
	switch {
	case apierrors.IsNotFound(err):
		return 0, false
	case err != nil:
		return r.saRoleWatchWithdrawFailed(ctx, agent, name, saRoleWatchWithdrawRead, "", err, report), true
	case !ownedBuiltinSchedule(&sched, agent) || sched.DeletionTimestamp != nil:
		return 0, false
	}
	var row *builtinSchedule
	for _, candidate := range r.builtinScheduleRows(agent) {
		if candidate.Name == name {
			row = &candidate
			break
		}
	}
	reason := "it is no longer in the built-in table"
	if row != nil {
		why, render := r.saRoleWatchVerdict(ctx, agent, *row)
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
			log.Info("a pinned built-in schedule was replaced since it was read; looking again soon", "schedule", name)
			return builtinSchedulesPendingRequeue, false
		}
		if reason == "" {
			reason = "it may not render here"
		}
		return r.saRoleWatchWithdrawFailed(ctx, agent, name, saRoleWatchWithdrawDelete, reason, err, report), true
	}
	log.Info("deleted a pinned built-in schedule, which may not render", "schedule", name, "reason", reason)
	return 0, false
}

// saRoleWatchWithdrawFailed logs what withdrawHelpersPinnedRow could not do for the row
// name, and asks for another look. When report is set it writes the BuiltinSchedules
// condition at once, since the pass may stop before the status write at its end, but only
// when the stored condition doesn't already cover the row (saRoleWatchConditionCovers): the renderer reports the same refused delete
// as WritesForbidden, and every status write enqueues another pass (the PlatformAgent watch
// has no generation predicate), so writing over it would loop. A failed status write is
// logged and goes no further.
func (r *PlatformAgentReconciler) saRoleWatchWithdrawFailed(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name, op, why string, err error, report bool) time.Duration {
	message := saRoleWatchWithdrawPrefix(name, op, err) + fmt.Sprintf("%v", err)
	if why != "" {
		message = saRoleWatchWithdrawPrefix(name, op, err) + fmt.Sprintf("it is withheld (%s); %v", why, err)
	}
	logf.FromContext(ctx).Info("could not withdraw a pinned built-in schedule; looking again", "schedule", name, "message", message)
	want := &metav1.Condition{
		Type:               builtinSchedulesConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             builtinSchedulesReasonWithheld,
		Message:            message,
		ObservedGeneration: agent.Generation,
	}
	if report && !saRoleWatchConditionCovers(agent, name, op, err) {
		setBuiltinSchedulesCondition(agent, want, metav1.Now())
		if err := r.Status().Update(ctx, agent); err != nil {
			logf.FromContext(ctx).Info("could not write the BuiltinSchedules condition", "err", err)
		}
	}
	return saRoleWatchWithdrawRequeue
}

// The operations withdrawHelpersPinnedRow reports a failure of.
const (
	saRoleWatchWithdrawRead   = "read"
	saRoleWatchWithdrawDelete = "deleted"
)

// saRoleWatchWithdrawPrefix opens the step's own BuiltinWithheld message for the row name's
// failed op:
// the row, the op, and the API status reason of err (Unknown for an error that carries
// none). saRoleWatchWithdrawFailed writes it and saRoleWatchConditionCovers matches it, so
// the two can't drift apart; the error text after it may change from pass to pass.
func saRoleWatchWithdrawPrefix(name, op string, err error) string {
	reason := string(apierrors.ReasonForError(err))
	if reason == "" {
		reason = string(metav1.StatusReasonUnknown)
	}
	return fmt.Sprintf("%s could not be %s (%s): ", name, op, reason)
}

// saRoleWatchConditionCovers reports a stored BuiltinSchedules condition that is already
// what this failure (the row name, op, err) would produce, its error text aside: the step's own
// BuiltinWithheld for the same op and status reason, or, for a refused (403) delete, the
// renderer's WritesForbidden entry for deleting this row. Anything else, a stale condition
// about another failure included, is written over.
func saRoleWatchConditionCovers(agent *agentv1alpha1.PlatformAgent, name, op string, err error) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType)
	switch {
	case existing == nil:
		return false
	case existing.Reason == builtinSchedulesReasonWithheld:
		return strings.HasPrefix(existing.Message, saRoleWatchWithdrawPrefix(name, op, err))
	case existing.Reason == builtinSchedulesReasonForbidden:
		return op == saRoleWatchWithdrawDelete && apierrors.IsForbidden(err) &&
			strings.Contains(existing.Message, builtinRefusedWritePrefix("delete", name))
	}
	return false
}

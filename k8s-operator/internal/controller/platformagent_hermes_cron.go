/*
Copyright 2026.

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
	"sort"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The agent image's Hermes cron, turned off job by job (#5625, design in the
// issue's thread). spec.schedules.hermesCron Disabled, once in effect, makes every
// Hermes cron job that a live built-in AgentSchedule replaces yield to it: the
// operator renders the yielding job ids into a ConfigMap the agent mounts, and
// the image's cron patch skips them. Every other job keeps running on Hermes
// cron, so nothing is left running nowhere.
//
// Disabled is refused until this release replaces the roster (hermesCronGates) and
// this install runs the replacements; once in effect it stays in effect, and a
// replacement that is lost drops back out of the yield list (ReplacementLost).
const (
	hermesCronConditionType = "HermesCron"
	// hermesCronOff is spec.schedules.hermesCron's value that turns Hermes
	// cron off ("Disabled": not "Off", which YAML 1.1 reads as a boolean).
	hermesCronOff = "Disabled"

	reasonHermesCronGatesUnmet      = "GatesUnmet"
	reasonHermesCronInstallNotReady = "InstallNotReady"
	reasonHermesCronReplacementLost = "ReplacementLost"
	reasonHermesCronYieldNotApplied = "YieldNotApplied"
	reasonHermesCronOff             = "Off"
	hermesCronMaxNamed              = 5
	// hermesCronMessageMaxChars bounds the HermesCron condition's message, which
	// can carry an API error and a list of job ids.
	hermesCronMessageMaxChars = 1024
	// hermesCronNewerField is the status field a CRD from before #5625 prunes
	// (hermesCronPruned).
	hermesCronNewerField             = "status.hermesCron"
	hermesCronYieldConfigMapSuffix   = "-hermes-cron-yield"
	hermesCronYieldKey               = "yield.json"
	hermesCronYieldVolumeName        = "hermes-cron-yield"
	hermesCronYieldDir               = "/etc/kube-agents-hermes-cron"
	hermesCronEnvVar                 = "KUBE_AGENTS_HERMES_CRON"
	hermesCronYieldFileEnvVar        = "KUBE_AGENTS_HERMES_CRON_YIELD_FILE"
	hermesCronEnvOff                 = "off"
	hermesCronMigrationPrerequisite  = "#5624 Track 7 piece 5 (the migration of hand-made jobs)"
	hermesCronYieldConfigMapFileMode = int32(0o444)
)

// hermesCronGate is one Hermes cron job's way off the roster: replaced by the
// built-in AgentSchedule of the same name once it is live, or retired with an
// issue's change. Exactly one of the two is set.
type hermesCronGate struct {
	replaced    bool
	retiresWith string
}

// hermesCronGates names every job in the image's two Hermes cron rosters
// (agents/platform/cron/jobs.json and agents/chat/defaults/cron/jobs.json),
// held equal to them by TestHermesCronGatesCoverTheRosters. A replaced job's
// gate is met once builtinSchedules carries a live (non-canary) row of its
// name; a retired job's once it leaves the roster.
var hermesCronGates = map[string]hermesCronGate{
	// The fleet audits (#5620).
	"compliance-audit":            {replaced: true},
	"obtainability-audit":         {replaced: true},
	"security-patch-orchestrator": {replaced: true},
	"fleet-wide-cost-analysis":    {replaced: true},
	"fleet-consistency-drift":     {replaced: true},
	"ai-security-audit":           {replaced: true},
	"stockout-prevention":         {replaced: true},
	"gcp-networking-fabric-audit": {replaced: true},
	"gce-compute-fleet-audit":     {replaced: true},
	"upgrade-retrospective":       {replaced: true},
	// The helper scripts (#5622) and post-merge-check (#9819).
	"findings-morning-nudge":          {replaced: true},
	"github-repo-watcher":             {replaced: true},
	"feedback-prompt":                 {replaced: true},
	"eod-event-watcher-daily-report":  {replaced: true},
	"stall-watch":                     {replaced: true},
	"post-merge-check":                {replaced: true},
	"upgrade-preflight-check":         {replaced: true},
	"upgrade-readiness-watch":         {replaced: true},
	"upgrade-readiness-weekly-review": {replaced: true},
	"upgrade-readiness-weekly-brief":  {replaced: true},
	"sa-role-watch":                   {replaced: true},
	"leeway-watch":                    {replaced: true},
	// Replaced by the PlatformAgent's ChatDeliveryHealthy condition, not a
	// built-in row (#5622): the Hermes job watches Hermes-scheduled reports
	// only, and leaves the roster when the last chat-delivered Hermes job
	// moves to a built-in row.
	"chat-delivery-watch": {retiresWith: "#5622"},
	// Onboarding (#5623).
	"oobe":                         {replaced: true},
	"bootstrap-inventory-delivery": {retiresWith: "#5623"},
	// Retired with kanban and the Hermes volume (#6526, #6538).
	"kanban-workspace-gc":     {retiresWith: "#6526"},
	"kanban-board-health":     {retiresWith: "#6526"},
	"kanban-block-recheck":    {retiresWith: "#6526"},
	"session-retention":       {retiresWith: "#6526"},
	"cluster-agent-reconcile": {retiresWith: "#6526"},
	// Already off in the roster.
	"bootstrap-inventory-scan": {retiresWith: "#5625"},
	// The tick runs every profile's own jobs, so it stays while any does.
	"profile-cron-tick": {retiresWith: "#5625"},
}

// hermesCronShippedRoster is every job id the image's two rosters ship,
// sorted. TestHermesCronGatesCoverTheRosters holds it to the files.
var hermesCronShippedRoster = func() []string {
	ids := make([]string, 0, len(hermesCronGates))
	for id := range hermesCronGates {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}()

// hermesCronRoster is the roster the release gate checks: the shipped one.
// Tests narrow it.
var hermesCronRoster = hermesCronShippedRoster

// hermesCronMigrationInRelease is whether this release carries the migration
// of a person's hand-made Hermes cron jobs into AgentSchedules (#5624 Track 7
// piece 5). That pull request sets it.
var hermesCronMigrationInRelease = false

// hermesCronSetting is spec.schedules.hermesCron, "" when unset.
func hermesCronSetting(agent *agentv1alpha1.PlatformAgent) string {
	if agent == nil || agent.Spec.Schedules == nil {
		return ""
	}
	return agent.Spec.Schedules.HermesCron
}

// hermesCronUnmetInRelease lists the release's unmet gates: each roster job
// with no live built-in row of its name, or still rostered though it retires,
// and the migration when this release lacks it. The live rows are rows'
// non-canary names.
func hermesCronUnmetInRelease(rows []builtinSchedule, roster []string) []string {
	live := map[string]bool{}
	for _, row := range rows {
		if !row.Canary {
			live[row.Name] = true
		}
	}
	var unmet []string
	for _, id := range roster {
		gate, known := hermesCronGates[id]
		switch {
		case !known:
			unmet = append(unmet, id+" (no gate)")
		case gate.replaced && !live[id]:
			unmet = append(unmet, id)
		case gate.retiresWith != "":
			unmet = append(unmet, fmt.Sprintf("%s (retires with %s)", id, gate.retiresWith))
		}
	}
	if !hermesCronMigrationInRelease {
		unmet = append(unmet, hermesCronMigrationPrerequisite)
	}
	return unmet
}

// hermesCronYield is the job ids that yield: every replaced roster job whose
// live built-in AgentSchedule this install runs: applied, not suspended, not
// being deleted, and the operator's own (ownedBuiltinSchedule: controlled by
// this PlatformAgent and labelled a built-in), so a schedule someone else made
// at the same name never silences the Hermes cron job. lost are the replaced
// jobs with no such schedule.
func hermesCronYield(agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, schedules map[string]*agentv1alpha1.AgentSchedule) (yield, lost []string) {
	for _, row := range rows {
		gate, known := hermesCronGates[row.Name]
		if row.Canary || !known || !gate.replaced {
			continue
		}
		s, ok := schedules[row.Name]
		if ok && ownedBuiltinSchedule(s, agent) && !s.Spec.Suspend && s.DeletionTimestamp == nil {
			yield = append(yield, row.Name)
		} else {
			lost = append(lost, row.Name)
		}
	}
	sort.Strings(yield)
	sort.Strings(lost)
	return yield, lost
}

// hermesCronVerdict is the HermesCron condition and whether Off is in effect.
type hermesCronVerdict struct {
	status   metav1.ConditionStatus
	reason   string
	message  string
	inEffect bool
	yield    []string
}

func namedList(items []string) string {
	if len(items) <= hermesCronMaxNamed {
		return strings.Join(items, ", ")
	}
	return fmt.Sprintf("%s and %d more", strings.Join(items[:hermesCronMaxNamed], ", "), len(items)-hermesCronMaxNamed)
}

// decideHermesCron decides the switch. unmet are the release's unmet gates;
// installMissing what this install lacks (replacing schedules, run claims);
// wasInEffect whether Off already took effect (sticky).
func decideHermesCron(wasInEffect bool, unmet, installMissing, yield, lost []string) hermesCronVerdict {
	if wasInEffect {
		v := hermesCronVerdict{status: metav1.ConditionTrue, reason: reasonHermesCronOff, inEffect: true, yield: yield,
			message: fmt.Sprintf("Hermes cron is off for %d jobs, which yield to their built-in AgentSchedules; every other job keeps running on Hermes cron", len(yield))}
		if len(lost) > 0 {
			v.status, v.reason = metav1.ConditionFalse, reasonHermesCronReplacementLost
			v.message = fmt.Sprintf("the built-in AgentSchedules of %s are missing or suspended, so those jobs run on Hermes cron again until they're back; %d jobs still yield", namedList(lost), len(yield))
		}
		return v
	}
	if len(unmet) > 0 {
		return hermesCronVerdict{status: metav1.ConditionFalse, reason: reasonHermesCronGatesUnmet,
			message: "spec.schedules.hermesCron Disabled can't take effect in this release; it needs: " + namedList(unmet) + "; nothing has changed"}
	}
	if len(installMissing) > 0 {
		return hermesCronVerdict{status: metav1.ConditionFalse, reason: reasonHermesCronInstallNotReady,
			message: "spec.schedules.hermesCron Disabled can't take effect on this install yet: " + namedList(installMissing) + "; nothing has changed"}
	}
	return hermesCronVerdict{status: metav1.ConditionTrue, reason: reasonHermesCronOff, inEffect: true, yield: yield,
		message: fmt.Sprintf("Hermes cron is off for %d jobs, which yield to their built-in AgentSchedules; every other job keeps running on Hermes cron", len(yield))}
}

// hermesCronInEffect is whether the yield list renders: Off, and it took
// effect (status.hermesCron.offSinceGeneration).
func hermesCronInEffect(agent *agentv1alpha1.PlatformAgent) bool {
	return hermesCronSetting(agent) == hermesCronOff && agent.Status.HermesCron != nil && agent.Status.HermesCron.OffSinceGeneration > 0
}

func hermesCronYieldConfigMapName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + hermesCronYieldConfigMapSuffix
}

// hermesCronEnv, hermesCronVolumes and hermesCronMounts are the platform agent
// container's share of the switch: the env and the mounted yield list, while
// Off is in effect; nothing otherwise.
func hermesCronEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.EnvVar{
		{Name: hermesCronEnvVar, Value: hermesCronEnvOff},
		{Name: hermesCronYieldFileEnvVar, Value: hermesCronYieldDir + "/" + hermesCronYieldKey},
	}
}

func hermesCronVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.Volume{{
		Name: hermesCronYieldVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: hermesCronYieldConfigMapName(agent)},
			// Optional: a pod that starts before the ConfigMap exists runs with
			// nothing yielded, which is the safe side (every job on Hermes cron).
			Optional:    ptr.To(true),
			DefaultMode: ptr.To(hermesCronYieldConfigMapFileMode),
		}},
	}}
}

func hermesCronMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.VolumeMount{{Name: hermesCronYieldVolumeName, MountPath: hermesCronYieldDir, ReadOnly: true}}
}

// hermesCronYieldConfigMap is the yield list the agent mounts read-only.
func hermesCronYieldConfigMap(agent *agentv1alpha1.PlatformAgent, yield []string) (*corev1.ConfigMap, error) {
	if yield == nil {
		yield = []string{}
	}
	raw, err := json.Marshal(map[string]any{"yield": yield})
	if err != nil {
		return nil, err
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		// No labels of its own: applyManaged adds commonLabels, so the
		// managed-by label matches the operator's field owner and the agent's
		// name reaches a label value only through instanceLabel's truncation.
		ObjectMeta: metav1.ObjectMeta{
			Name:      hermesCronYieldConfigMapName(agent),
			Namespace: agent.Namespace,
		},
		Data: map[string]string{hermesCronYieldKey: string(raw) + "\n"},
	}, nil
}

// reconcileHermesCron writes the HermesCron condition and status.hermesCron
// onto agent and applies the yield list, before the render copy is taken so
// the platform agent's builder reads what it records. lastImage is the image
// the agent runs, which carries Hermes cron. It never fails the reconcile.
func (r *PlatformAgentReconciler) reconcileHermesCron(ctx context.Context, agent *agentv1alpha1.PlatformAgent, lastImage string) error {
	log := logf.FromContext(ctx)
	before := agent.Status.DeepCopy()
	st := agent.Status.HermesCron
	if st == nil {
		st = &agentv1alpha1.HermesCronStatus{}
	}
	st.LastImage = lastImage
	setting := hermesCronSetting(agent)
	var yield []string
	if setting != hermesCronOff {
		apimeta.RemoveStatusCondition(&agent.Status.Conditions, hermesCronConditionType)
		st.OffSinceGeneration, st.Yielded = 0, 0
	} else {
		rows := r.builtinScheduleRows(agent)
		unmet := hermesCronUnmetInRelease(rows, hermesCronRoster)
		schedules := map[string]*agentv1alpha1.AgentSchedule{}
		var installMissing []string
		var list agentv1alpha1.AgentScheduleList
		// A role that can't read AgentSchedules, or a cluster without the CRD,
		// gets no list call: one would wait on an informer that never syncs
		// (schedulesUnreadable). Nothing then yields.
		if r.schedulesUnreadable {
			installMissing = append(installMissing, "the operator can't read AgentSchedules (the CRD is missing or the role can't list them)")
		} else if err := r.List(ctx, &list, client.InNamespace(agent.Namespace)); err != nil {
			installMissing = append(installMissing, "the operator can't list AgentSchedules: "+err.Error())
		} else {
			for i := range list.Items {
				schedules[list.Items[i].Name] = &list.Items[i]
			}
		}
		yielding, lost := hermesCronYield(agent, rows, schedules)
		if !runClaimsDecide(agent).on {
			installMissing = append(installMissing, "run claims (spec.harness.tuning.runClaims true, and the RunClaims condition Enabled), so migrated user schedules can run")
		}
		for _, name := range lost {
			installMissing = append(installMissing, "the built-in AgentSchedule "+name)
		}
		v := decideHermesCron(st.OffSinceGeneration > 0, unmet, installMissing, yielding, lost)
		if v.inEffect && st.OffSinceGeneration == 0 {
			st.OffSinceGeneration = agent.Generation
		}
		st.Yielded = int32(len(v.yield)) // #nosec G115 -- the yield list holds roster ids, a few dozen at most
		yield = v.yield
		prior := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
		if v.reason == reasonHermesCronReplacementLost && (prior == nil || prior.Reason != v.reason || prior.Message != v.message) {
			r.recordEvent(agent, corev1.EventTypeWarning, v.reason, v.message)
		}
		apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type: hermesCronConditionType, Status: v.status, Reason: v.reason,
			Message: truncateForCondition(v.message, hermesCronMessageMaxChars), ObservedGeneration: agent.Generation,
		})
	}
	agent.Status.HermesCron = st
	wasInEffect := before.HermesCron != nil && before.HermesCron.OffSinceGeneration > 0
	if err := r.syncHermesCronYield(ctx, agent, yield, wasInEffect); err != nil {
		if !wasInEffect || !hermesCronInEffect(agent) {
			// Not yet in effect (or leaving it): leave the status as it was, so
			// nothing renders a switch whose list wasn't applied.
			log.Error(err, "Hermes cron: can't apply the yield list; leaving the status as it was")
			agent.Status = *before
			return nil
		}
		// In effect: the list the agent mounts may be stale, so a job whose
		// replacement was lost may still yield and run nowhere. Say so,
		// loudly, naming the jobs the list should hold.
		msg := fmt.Sprintf("the yield list can't be updated (%v); the agent may still skip a job whose built-in AgentSchedule was lost; it should yield exactly: %s", err, namedList(yield))
		prior := apimeta.FindStatusCondition(before.Conditions, hermesCronConditionType)
		if prior == nil || prior.Reason != reasonHermesCronYieldNotApplied {
			r.recordEvent(agent, corev1.EventTypeWarning, reasonHermesCronYieldNotApplied, msg)
		}
		apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type: hermesCronConditionType, Status: metav1.ConditionFalse, Reason: reasonHermesCronYieldNotApplied,
			Message: truncateForCondition(msg, hermesCronMessageMaxChars), ObservedGeneration: agent.Generation,
		})
	}
	if hermesCronStatusEqual(before, &agent.Status) {
		return nil
	}
	// A CRD from before #5625 prunes status.hermesCron, so the cache never
	// holds what was written and every pass would differ: while the echo
	// record is fresh, write only a change to the condition.
	if r.hermesCronPruned(agent) && hermesCronConditionEqual(before, &agent.Status) {
		return nil
	}
	wrote := agent.Status.HermesCron.DeepCopy()
	if err := r.Status().Update(ctx, agent); err != nil {
		log.Error(err, "Hermes cron: can't write the HermesCron condition; leaving the status as it was")
		agent.Status = *before
		return nil
	}
	r.noteHermesCronEcho(ctx, agent, wrote)
	return nil
}

// hermesCronPruned reports a fresh record that the served CRD prunes
// status.hermesCron, as universeDomainPruned does for its field.
func (r *PlatformAgentReconciler) hermesCronPruned(agent *agentv1alpha1.PlatformAgent) bool {
	r.prunedNewerFieldsMu.Lock()
	defer r.prunedNewerFieldsMu.Unlock()
	recorded, ok := r.prunedNewerFields[usagePollKey(agent)][hermesCronNewerField]
	return ok && time.Since(recorded) < usageStatusReprobeInterval
}

// noteHermesCronEcho compares the status.hermesCron the write sent with the
// one the API server stored: a CRD that prunes it gets a record, re-probed
// after usageStatusReprobeInterval; one that stores it clears the record.
func (r *PlatformAgentReconciler) noteHermesCronEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, wrote *agentv1alpha1.HermesCronStatus) {
	key := usagePollKey(agent)
	r.prunedNewerFieldsMu.Lock()
	defer r.prunedNewerFieldsMu.Unlock()
	if wrote == nil || (agent.Status.HermesCron != nil && *agent.Status.HermesCron == *wrote) {
		delete(r.prunedNewerFields[key], hermesCronNewerField)
		return
	}
	if r.prunedNewerFields == nil {
		r.prunedNewerFields = map[string]map[string]time.Time{}
	}
	if r.prunedNewerFields[key] == nil {
		r.prunedNewerFields[key] = map[string]time.Time{}
	}
	recorded, held := r.prunedNewerFields[key][hermesCronNewerField]
	fresh := held && time.Since(recorded) < usageStatusReprobeInterval
	r.prunedNewerFields[key][hermesCronNewerField] = time.Now()
	if !fresh {
		logf.FromContext(ctx).Info("the served CRD does not serve a status field this operator writes; apply this release's CRD to get it, which is probed again after the interval",
			"platformagent", key, "field", hermesCronNewerField, "reprobeAfter", usageStatusReprobeInterval.String())
	}
}

// syncHermesCronYield applies the yield list while Off is in effect, and
// removes it on the pass that leaves Off (wasInEffect), so an install that
// never turned it off makes no call.
func (r *PlatformAgentReconciler) syncHermesCronYield(ctx context.Context, agent *agentv1alpha1.PlatformAgent, yield []string, wasInEffect bool) error {
	if !hermesCronInEffect(agent) {
		if !wasInEffect {
			return nil
		}
		cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: hermesCronYieldConfigMapName(agent), Namespace: agent.Namespace}}
		if err := r.Delete(ctx, cm); err != nil && !apierrors.IsNotFound(err) {
			return err
		}
		return nil
	}
	cm, err := hermesCronYieldConfigMap(agent, yield)
	if err != nil {
		return err
	}
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, cm)
}

// hermesCronStatusEqual compares what the switch writes: its condition (time
// aside) and status.hermesCron.
func hermesCronStatusEqual(a, b *agentv1alpha1.AgentStatus) bool {
	if !hermesCronConditionEqual(a, b) {
		return false
	}
	sa, sb := a.HermesCron, b.HermesCron
	if (sa == nil) != (sb == nil) {
		return false
	}
	return sa == nil || *sa == *sb
}

// hermesCronConditionEqual compares the HermesCron condition of two statuses.
func hermesCronConditionEqual(a, b *agentv1alpha1.AgentStatus) bool {
	ca := apimeta.FindStatusCondition(a.Conditions, hermesCronConditionType)
	cb := apimeta.FindStatusCondition(b.Conditions, hermesCronConditionType)
	if (ca == nil) != (cb == nil) {
		return false
	}
	return ca == nil || (ca.Status == cb.Status && ca.Reason == cb.Reason && ca.Message == cb.Message && ca.ObservedGeneration == cb.ObservedGeneration)
}

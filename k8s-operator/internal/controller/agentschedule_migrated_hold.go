/*
Copyright 2026 The Kube Agents Authors.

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
	"maps"
	"regexp"
	"slices"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentScheduleReasonHermesStillRunning is Submitted=False on an admitted
// migrated schedule, or a built-in row that replaces a Hermes cron job, whose
// Hermes cron copy still runs: its run isn't submitted, so the job doesn't
// run twice (I-1020's transition).
const agentScheduleReasonHermesStillRunning = "HermesStillRunning"

// agentScheduleSkipHermesStillRunning counts a migrated or replacing built-in
// slot dropped because its Hermes copy ran it.
const agentScheduleSkipHermesStillRunning = "hermes_still_running"

// hermesCronRemovalReleased is whether this release is at or after the one
// that removes Hermes cron (hermesCronRemovalSince). An install that release
// still holds on the image carrying Hermes cron (hermesCronHeldOnHermes)
// still runs Hermes copies, so hermesCronGoneHere is what says none is left.
func hermesCronRemovalReleased() bool {
	rMajor, rMinor, ok := hermesCronRowRelease(hermesCronRemovalSince)
	if !ok {
		return false
	}
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	return ok && !hermesCronBefore(major, minor, rMajor, rMinor)
}

// migratedYielded is whether sched's Hermes cron job stands down: its
// profile and job id are in the yield list the operator renders for agent
// (hermesCronYieldConfigMap's profiles map), which the agent applies. Until
// then the Hermes copy runs the job, so the schedule's run isn't submitted,
// and it never runs twice. Off not in effect renders no list, and a job Off
// leaves on Hermes (its yield withheld by a release or a bound) isn't in it.
// A list the PlatformAgent doesn't control, or that doesn't parse, is read as
// yielding nothing. Once Hermes cron is gone from the install
// (hermesCronGoneHere), nothing holds.
// The agent reads the mounted list on its own sync, so a run may overlap the
// Hermes copy's for up to the kubelet's sync period once a job is listed.
func migratedYielded(ctx context.Context, c client.Reader, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	return hermesCronYieldListHas(ctx, c, agent, func(doc hermesCronYieldDoc) bool {
		return slices.Contains(doc.Profiles[sched.Spec.ProfileRef.Name].Yield, sched.Annotations[MigratedJobIDAnnotation])
	})
}

// replacingBuiltinYielded is migratedYielded for a built-in row that replaces
// the Hermes cron job of its name (hermesCronReplacingRow): its run is
// submitted only once that job is in the rendered yield list's own yield
// entries, or Hermes cron is removed. Until then the Hermes copy runs the job
// on the same report stream (the stream is the schedule's name), and two runs
// there would each read the other's report as their baseline. The yield list
// names a replacing row from the schedule's existence, not from its runs
// (hermesCronYield), so holding the row never keeps it off the list.
func replacingBuiltinYielded(ctx context.Context, c client.Reader, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	return hermesCronYieldListHas(ctx, c, agent, func(doc hermesCronYieldDoc) bool {
		return slices.Contains(doc.Yield, sched.Name)
	})
}

// hermesCronYieldDoc is the part of the yield list (hermesCronYieldConfigMap)
// the hold reads: the built-in jobs that yield, and the migrated ones by
// profile.
type hermesCronYieldDoc struct {
	Yield    []string `json:"yield"`
	Profiles map[string]struct {
		Yield []string `json:"yield"`
	} `json:"profiles"`
}

// hermesCronYieldListHas reads agent's rendered yield list and reports
// whether listed finds the job in it. It is true once Hermes cron is gone
// here (hermesCronGoneHere: the removal release, on an install not held on
// Hermes cron), and false whenever the list isn't what the agent
// applies (hermesCronYieldStandsDown), is missing, isn't controlled by agent,
// or doesn't parse: in each case the Hermes copy still runs every job.
func hermesCronYieldListHas(ctx context.Context, c client.Reader, agent *agentv1alpha1.PlatformAgent, listed func(hermesCronYieldDoc) bool) (bool, error) {
	if hermesCronGoneHere(agent) {
		return true, nil
	}
	if agent == nil || !hermesCronYieldStandsDown(agent) {
		return false, nil
	}
	var cm corev1.ConfigMap
	switch err := c.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, &cm); {
	case apierrors.IsNotFound(err):
		return false, nil
	case err != nil:
		return false, err
	}
	if !metav1.IsControlledBy(&cm, agent) {
		return false, nil
	}
	var doc hermesCronYieldDoc
	if json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc) != nil {
		return false, nil
	}
	return listed(doc), nil
}

// The bounds the gateway holds a task's parameters to (a2a/lib
// TaskParametersMax, TaskParameterValueMaxLen, TaskParameterNameRE and the
// value pattern), copied since the operator doesn't import a2a/lib; a test
// reads them from that source.
const (
	migratedParamsMax        = 16
	migratedParamValueMaxLen = 128
)

var (
	migratedParamNameRE  = regexp.MustCompile(`^[a-z][a-z0-9_]{0,62}$`)
	migratedParamValueRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]*$`)
)

// The parameter names a run's target is read from, as the gateway's
// resolveProfile reads them (paramProject, paramLocation, paramCluster).
const (
	targetParamProject  = "project"
	targetParamLocation = "location"
	targetParamCluster  = "cluster"
)

// hermesCronHeldOnHermes is whether agent may still run jobs on Hermes cron:
// status.hermesCron.remaining unset (not known to be none) or above zero. The
// release that removes Hermes cron holds such an install on the image that
// carries it, so a migrated job there still runs on Hermes until it yields,
// and migratedYielded keeps holding its schedule (a stopped one that resumes
// included) rather than run it alongside.
//
// It isn't a latch: remaining counts every migrated job not yielded,
// suspended and stopped ones included, so suspending one on an install that
// reached 0 reads as held again, and its other migrated schedules then fire
// only through the yield list. The image hold the removal release needs, and
// any release that stops rendering the yield list, must share this check or
// replace it with one keyed on what the install runs (#11352).
func hermesCronHeldOnHermes(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Status.HermesCron == nil || agent.Status.HermesCron.Remaining == nil {
		return true
	}
	return *agent.Status.HermesCron.Remaining > 0
}

// hermesCronGoneHere is whether no Hermes copy of a job can run on agent's
// install: this release removes Hermes cron and the install isn't held on
// the image that carries it.
func hermesCronGoneHere(agent *agentv1alpha1.PlatformAgent) bool {
	return hermesCronRemovalReleased() && !hermesCronHeldOnHermes(agent)
}

// hermesCronYieldStandsDown is whether the yield list the operator renders is
// what the agent applies: Off in effect (so the agent mounts it), and the
// HermesCron condition not one that says nothing yields there (the agent can't
// read the list, the list couldn't be updated, or the images are overridden).
// Otherwise every job runs on Hermes cron whatever the list says, so a listed
// job still runs there and its AgentSchedule holds it.
func hermesCronYieldStandsDown(agent *agentv1alpha1.PlatformAgent) bool {
	if !hermesCronInEffect(agent) {
		return false
	}
	c := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
	if c == nil {
		return false
	}
	switch c.Reason {
	case reasonHermesCronYieldUnreadable, reasonHermesCronYieldNotApplied, reasonHermesCronImagesOverridden:
		return false
	}
	return true
}

// migratedClusterProblem is why a migrated schedule's run on profile with
// params would reach the gateway naming no cluster, or "". The gateway
// routes a run to a cluster in two ways only (a2a/gateway resolveProfile):
// the profile's clusterRef, with the run naming no target or that same
// cluster; or a profile that takes a target (it declares project, location
// and cluster) with the run naming all three. A profile that hands its tasks
// to a pinned profile (yieldToPinned) routes the run away from the schedule's
// profile, which the gateway refuses too, and a project-shaped profile gives
// a project, not a cluster.
func migratedClusterProblem(profile *agentv1alpha1.AgentProfile, params map[string]string) string {
	project, location, cluster := params[targetParamProject], params[targetParamLocation], params[targetParamCluster]
	named := 0
	for _, v := range []string{project, location, cluster} {
		if v != "" {
			named++
		}
	}
	if why := migratedParamsProblem(profile, params); why != "" {
		return why
	}
	if ref := profile.Spec.ClusterRef; ref != nil {
		if named == 0 || (project == ref.ProjectID && location == ref.Location && cluster == ref.Cluster) {
			return ""
		}
		return fmt.Sprintf("AgentProfile %q is pinned to cluster %s, and the schedule names another target", profile.Name, ref.Cluster)
	}
	declared := map[string]bool{}
	for _, p := range profile.Spec.Parameters {
		declared[p.Name] = true
	}
	switch {
	case !declared[targetParamProject] || !declared[targetParamLocation] || !declared[targetParamCluster]:
		return fmt.Sprintf("AgentProfile %q is pinned to no cluster and doesn't take a cluster target", profile.Name)
	case named != 3:
		return fmt.Sprintf("AgentProfile %q is pinned to no cluster and the schedule doesn't name all of project, location and cluster", profile.Name)
	case profile.Spec.YieldToPinned:
		return fmt.Sprintf("AgentProfile %q may hand its tasks to a pinned profile (yieldToPinned), and the gateway refuses a migrated run it routes away", profile.Name)
	}
	return ""
}

// migratedParamsGrammarProblem is why params break the grammar the gateway
// holds every task's parameters to (a2a/lib ValidateTaskParameters: the
// count, each name, each value), or "". whose names whose they are.
func migratedParamsGrammarProblem(params map[string]string, whose string) string {
	if len(params) > migratedParamsMax {
		return fmt.Sprintf("%s %d parameters, and a run takes at most %d", whose, len(params), migratedParamsMax)
	}
	for _, name := range slices.Sorted(maps.Keys(params)) {
		if v := params[name]; !migratedParamNameRE.MatchString(name) || len(v) > migratedParamValueMaxLen || !migratedParamValueRE.MatchString(v) {
			return fmt.Sprintf("%s parameter %q, which isn't one the gateway takes (a lower-case name, and a value of one token: a letter or digit, then letters, digits, . _ : -, at most %d characters)", whose, name, migratedParamValueMaxLen)
		}
	}
	return ""
}

// migratedParamsProblem is why the gateway would refuse a migrated run's
// parameters, or "", in its order: the grammar first (ValidateTaskParameters,
// in resolveProfile), then, once a pinned profile has filled project,
// location and cluster from its pin for a run naming no target, the grammar
// again over the merged set and the profile's declarations
// (profileRouteRunning, checkDeclaredParameters): each named one declared (a
// pinned profile also takes the three), and each required one named. The
// import names none, so a profile requiring one keeps the job on Hermes cron
// rather than standing it down for runs that are all refused.
func migratedParamsProblem(profile *agentv1alpha1.AgentProfile, params map[string]string) string {
	if why := migratedParamsGrammarProblem(params, "the schedule names"); why != "" {
		return why
	}
	declared := map[string]bool{}
	for _, p := range profile.Spec.Parameters {
		declared[p.Name] = true
	}
	if profile.Spec.ClusterRef != nil {
		declared[targetParamProject], declared[targetParamLocation], declared[targetParamCluster] = true, true, true
	}
	for _, name := range slices.Sorted(maps.Keys(params)) {
		if !declared[name] {
			return fmt.Sprintf("AgentProfile %q doesn't declare the schedule's parameter %q", profile.Name, name)
		}
	}
	// On a pinned profile the gateway fills project, location and cluster
	// from the pin before it checks what's required (profileRouteRunning), so
	// a run naming none of them still has them.
	pinFills := profile.Spec.ClusterRef != nil && params[targetParamProject] == "" && params[targetParamLocation] == "" && params[targetParamCluster] == ""
	if pinFills {
		merged := maps.Clone(params)
		if merged == nil {
			merged = map[string]string{}
		}
		ref := profile.Spec.ClusterRef
		merged[targetParamProject], merged[targetParamLocation], merged[targetParamCluster] = ref.ProjectID, ref.Location, ref.Cluster
		if why := migratedParamsGrammarProblem(merged, fmt.Sprintf("with AgentProfile %q's pin filled in, the run names", profile.Name)); why != "" {
			return why
		}
	}
	for _, p := range profile.Spec.Parameters {
		if pinFills && (p.Name == targetParamProject || p.Name == targetParamLocation || p.Name == targetParamCluster) {
			continue
		}
		if _, ok := params[p.Name]; p.Required && !ok {
			return fmt.Sprintf("AgentProfile %q requires parameter %q, which the schedule doesn't name", profile.Name, p.Name)
		}
	}
	return ""
}

// agentScheduleReasonMigratedRunRefused is Accepted=False on a migrated
// schedule whose runs the gateway refused migratedRefusedStop times in a row
// under the same basis: it stops firing, so its Hermes cron copy runs again.
const agentScheduleReasonMigratedRunRefused = "MigratedRunRefused"

// agentScheduleEventMigratedRunRefused is the Warning a stop records, and
// agentScheduleEventMigratedRunResumed the one its clearing does.
const (
	agentScheduleEventMigratedRunRefused = "MigratedRunRefused"
	agentScheduleEventMigratedRunResumed = "MigratedRunResumed"
)

// migratedRefusedStop is how many consecutive refused runs stop a migrated
// schedule: one can be transient (a profile mid-publish reads unknown).
const migratedRefusedStop = 2

// migratedRefusedBasis is what a migrated schedule's refusals were made
// under. A change to any part can have fixed the cause (the profile edited or
// recreated, or the install's config), so it ends a stop, as the schedule's
// own spec change does (migratedRefusedStopped). The operator release isn't
// part of it: releases are cut daily, so it would end every stop within a day
// and refuse a low-frequency job's every slot. A fix on the gateway alone is
// retried by toggling spec.suspend twice, which changes the generation.
func migratedRefusedBasis(profile *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent) agentv1alpha1.AgentScheduleMigratedRefused {
	var b agentv1alpha1.AgentScheduleMigratedRefused
	if profile != nil {
		b.ProfileUID, b.ProfileGeneration = string(profile.UID), profile.Generation
	}
	if agent != nil {
		b.AgentGeneration = agent.Generation
	}
	return b
}

func sameMigratedRefusedBasis(a, b agentv1alpha1.AgentScheduleMigratedRefused) bool {
	return a.ProfileUID == b.ProfileUID && a.ProfileGeneration == b.ProfileGeneration && a.AgentGeneration == b.AgentGeneration
}

// migratedRefusedStopped is whether sched's refusals stop it under the basis
// profile and agent give now: migratedRefusedStop in a row, all under this
// basis, at the schedule's current generation.
func migratedRefusedStopped(sched *agentv1alpha1.AgentSchedule, profile *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent) bool {
	r := sched.Status.MigratedRefused
	if r == nil || r.Count < migratedRefusedStop {
		return false
	}
	if c := apimeta.FindStatusCondition(sched.Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted); c != nil && c.ObservedGeneration != sched.Generation {
		return false
	}
	return sameMigratedRefusedBasis(*r, migratedRefusedBasis(profile, agent))
}

// recordMigratedRefusal counts a refused migrated run, recording the basis
// it was refused under. The count runs across basis changes: only a run the
// gateway takes resets it (or the stop clearing, in acceptMigrated), so a
// job whose basis moves between slots still stops.
func recordMigratedRefusal(sched *agentv1alpha1.AgentSchedule, profile *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent, reason string, now time.Time) {
	basis := migratedRefusedBasis(profile, agent)
	r := sched.Status.MigratedRefused
	if r == nil {
		since := metav1.NewTime(now)
		r = &agentv1alpha1.AgentScheduleMigratedRefused{Since: &since}
	}
	r.ProfileUID, r.ProfileGeneration, r.AgentGeneration = basis.ProfileUID, basis.ProfileGeneration, basis.AgentGeneration
	r.Count++
	r.Reason = truncateForCondition(reason, migratedRefusedReasonMax)
	sched.Status.MigratedRefused = r
}

// migratedRefusedReasonMax bounds the refusal kept in status: the CRD's
// maxLength (1024) less the three bytes of the ellipsis truncateForCondition
// appends, so a clipped reason never fails the status write. Bytes bound
// characters from above, so the CRD's character count holds too.
const migratedRefusedReasonMax = 1024 - len("…")

// recordMigratedRefusal is the reconciler's half of a refused migrated run:
// counted under its profile's and the PlatformAgent's current basis, and at
// the count that stops it a Warning naming the job and the refusal, the only
// signal once Hermes cron is gone from the install and nothing runs the job.
func (r *AgentScheduleReconciler) recordMigratedRefusal(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, reason string, now time.Time, pass *schedulePass) error {
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, client.ObjectKey{Namespace: sched.Namespace, Name: sched.Spec.ProfileRef.Name}, &profile); err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	recordMigratedRefusal(sched, &profile, agent, reason, now)
	if sched.Status.MigratedRefused.Count == migratedRefusedStop && r.Recorder != nil {
		// Sent once the status recording the stop is written, as the
		// reconciler's other Warnings are, so a conflict retried doesn't
		// repeat it.
		msg := migratedRefusedMessage(sched, agent)
		pass.events = append(pass.events, func() {
			r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventMigratedRunRefused, "%s", msg)
		})
	}
	return nil
}

// migratedRefusedMessage says why sched stopped and what clears it, naming
// its Hermes job, and whether Hermes cron still runs it on agent's install.
func migratedRefusedMessage(sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) string {
	reason := ""
	if r := sched.Status.MigratedRefused; r != nil {
		reason = r.Reason
	}
	where := "its job runs on Hermes cron again"
	if hermesCronGoneHere(agent) {
		where = "Hermes cron is removed, so its job runs nowhere until the cause is fixed"
	}
	return fmt.Sprintf("the gateway refused %d runs in a row of migrated job %q (profile %q): %s; it stopped firing and %s. It fires again once the profile or the PlatformAgent changes, or after spec.suspend is toggled",
		migratedRefusedStop, sched.Annotations[MigratedJobIDAnnotation], sched.Spec.ProfileRef.Name, reason, where)
}

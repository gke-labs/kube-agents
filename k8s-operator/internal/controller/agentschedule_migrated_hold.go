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

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentScheduleReasonHermesStillRunning is Submitted=False on an admitted
// migrated schedule whose Hermes cron copy still runs: its run isn't
// submitted, so the job doesn't run twice (I-1020's transition).
const agentScheduleReasonHermesStillRunning = "HermesStillRunning"

// agentScheduleSkipHermesStillRunning counts a migrated slot dropped because
// its Hermes copy ran it.
const agentScheduleSkipHermesStillRunning = "hermes_still_running"

// hermesCronRemovalReleased is whether this release is at or after the one
// that removes Hermes cron (hermesCronRemovalSince): no Hermes copy is left
// to stand down, so nothing holds a migrated schedule.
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
// yielding nothing. From the release that removes Hermes cron, nothing holds.
// The agent reads the mounted list on its own sync, so a run may overlap the
// Hermes copy's for up to the kubelet's sync period once a job is listed.
func migratedYielded(ctx context.Context, c client.Reader, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	if hermesCronRemovalReleased() {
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
	var doc struct {
		Profiles map[string]struct {
			Yield []string `json:"yield"`
		} `json:"profiles"`
	}
	if json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc) != nil {
		return false, nil
	}
	return slices.Contains(doc.Profiles[sched.Spec.ProfileRef.Name].Yield, sched.Annotations[MigratedJobIDAnnotation]), nil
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

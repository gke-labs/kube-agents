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
	"slices"
	"strings"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The pin gate on the fleet-audit-project profile's rows (#10241), the sa-role-watch gate's
// pattern (platformagent_builtin_sa_role_watch.go) for a project-shaped profile.
//
// A built-in schedule's run of fleet-audit-project gets a project target, a credential that
// reaches one Google Cloud project, read-only (#10275). The mint checks the profile's name and
// shape and that the run is a built-in's, not who wrote the profile or which images it runs. The
// chart's kube-agents-fleet-audit-project-shape admission policy pins the profile to the chart's
// shape and images, but only on a create or update, and only where it ships: a profile written
// before the policy existed, or on an install without admission policies (off, Kubernetes before
// 1.30, a kustomize install), is never checked. So a row on the profile renders only while the
// live profile matches the same pins (fleetAuditProjectPinFailures), read on every pass, and only
// in the release's own namespace, the one the policy matches. A row withheld is deleted, first in
// every pass (withdrawGatedBuiltinRows), as sa-role-watch-canary is.

const (
	// fleetAuditProjectImageRepositoriesEnv is the fleet-audit-project profile's harness and
	// persona image repositories, as the admission policy pins them: JSON {"harness": ...,
	// "persona": ...}. The chart sets it on the operator from
	// kube-agents.fleetAuditProjectProfileImageRepositories, the helper the policy renders its
	// repositories from, and under the guard the policy ships under. Unset, no row on the
	// profile renders: there is no compiled default, so the operator can't pin repositories the
	// policy doesn't.
	fleetAuditProjectImageRepositoriesEnv = "FLEET_AUDIT_PROJECT_PROFILE_IMAGE_REPOSITORIES"
	// fleetAuditProjectPolicyName is the admission policy whose pins the gate mirrors.
	fleetAuditProjectPolicyName = "kube-agents-fleet-audit-project-shape"
	// fleetAuditProjectDryRunParameter is the profile's one optional parameter.
	fleetAuditProjectDryRunParameter = "dry_run"
)

// fleetAuditProjectGatedRows are the rows that set ProjectProfileGate, by name: the ones
// withdrawGatedBuiltinRows looks for at the top of every pass, whether or not the table still
// holds them.
var fleetAuditProjectGatedRows = []string{gceComputeFleetAuditCanaryName}

// fleetAuditProjectTiers are the tiers the policy admits on the profile (the design's row 10).
var fleetAuditProjectTiers = []string{"read", "unattended"}

// fleetAuditProjectImageRepositories reads fleetAuditProjectImageRepositoriesEnv, as
// helpersImageRepositories reads its own.
func fleetAuditProjectImageRepositories() (harness, persona string, set, ok bool) {
	return imageRepositoriesFromEnv(fleetAuditProjectImageRepositoriesEnv)
}

// fleetAuditProjectPinFailures is each of the admission policy's pins the profile fails, named,
// in the policy's order: its parameters, no pin, no delegation, repository reads, scripts or
// tools, no bus topics or ServiceAccount of its own, its tiers, and the harness and persona
// images with the image seen. Empty when it passes every one.
func fleetAuditProjectPinFailures(profile *agentv1alpha1.AgentProfile, harnessRepo, personaRepo string) []string {
	var failed []string
	spec := &profile.Spec
	if !fleetAuditProjectParametersPinned(spec.Parameters) {
		names := make([]string, 0, len(spec.Parameters))
		for _, p := range spec.Parameters {
			n := truncateForCondition(p.Name, saRoleWatchValueCap)
			if p.Required {
				n += " (required)"
			}
			names = append(names, n)
		}
		failed = append(failed, fmt.Sprintf("parameters: [%s], not %s (required) and %s", strings.Join(names, ", "), builtinProjectParameter, fleetAuditProjectDryRunParameter))
	}
	if spec.ClusterRef != nil {
		failed = append(failed, "clusterRef: the profile is pinned to a cluster")
	}
	if spec.TargetShape != "" {
		failed = append(failed, fmt.Sprintf("targetShape: %q is set", truncateForCondition(spec.TargetShape, saRoleWatchValueCap)))
	}
	if spec.YieldToPinned {
		failed = append(failed, "yieldToPinned: spec.yieldToPinned is true")
	}
	if spec.Delegates {
		failed = append(failed, "delegates: spec.delegates is true")
	}
	if spec.RepositoryReads {
		failed = append(failed, "repositoryReads: spec.repositoryReads is true")
	}
	if spec.ScriptsOnly {
		failed = append(failed, "scriptsOnly: spec.scriptsOnly is true")
	}
	if n := len(spec.Tools); n > 0 {
		failed = append(failed, fmt.Sprintf("tools: spec.tools has %d entries, and must have none", n))
	}
	if n := len(spec.Scripts); n > 0 {
		failed = append(failed, fmt.Sprintf("scripts: spec.scripts has %d entries, and must have none", n))
	}
	if n := len(spec.Bus.PublishTopics) + len(spec.Bus.SubscribeTopics); n > 0 {
		failed = append(failed, fmt.Sprintf("bus: spec.bus names %d topics, and must name none", n))
	}
	if spec.Identity.ServiceAccountName != "" {
		failed = append(failed, fmt.Sprintf("identity: spec.identity.serviceAccountName is %q, and must be empty", truncateForCondition(spec.Identity.ServiceAccountName, saRoleWatchValueCap)))
	}
	for _, tier := range spec.AllowedTiers {
		if !slices.Contains(fleetAuditProjectTiers, tier) {
			failed = append(failed, fmt.Sprintf("allowedTiers: %q isn't read or unattended", truncateForCondition(tier, saRoleWatchValueCap)))
		}
	}
	if !helpersImageInRepository(spec.Harness.Image, harnessRepo) {
		failed = append(failed, fmt.Sprintf("harness image: %q isn't in the repository %q", truncateForCondition(spec.Harness.Image, saRoleWatchValueCap), harnessRepo))
	}
	if !helpersImageInRepository(spec.Persona.Image, personaRepo) {
		failed = append(failed, fmt.Sprintf("persona image: %q isn't in the repository %q", truncateForCondition(spec.Persona.Image, saRoleWatchValueCap), personaRepo))
	}
	return failed
}

// fleetAuditProjectParametersPinned is the policy's first rule: exactly two parameters, project
// (required) and dry_run (not required). The CRD refuses a duplicate name, so two entries that
// are each one of the two are both.
func fleetAuditProjectParametersPinned(params []agentv1alpha1.AgentProfileParameter) bool {
	if len(params) != 2 {
		return false
	}
	project, dryRun := false, false
	for _, p := range params {
		switch p.Name {
		case builtinProjectParameter:
			project = p.Required
		case fleetAuditProjectDryRunParameter:
			dryRun = !p.Required
		default:
			return false
		}
	}
	return project && dryRun
}

// fleetAuditProjectNoPolicyLogMsg is the line logged once per operator process while
// fleetAuditProjectImageRepositoriesEnv is unset: the chart renders it only where it ships the
// admission policy.
const fleetAuditProjectNoPolicyLogMsg = "the " + fleetAuditProjectProfileName + " profile's built-in rows withheld: no admission policy (" + fleetAuditProjectImageRepositoriesEnv + " unset)"

// fleetAuditProjectNoPolicyNoted logs fleetAuditProjectNoPolicyLogMsg once per operator process,
// and only where the profile is installed, as saRoleWatchNoPolicyNoted does.
func (r *PlatformAgentReconciler) fleetAuditProjectNoPolicyNoted(ctx context.Context, namespace string) {
	if r.fleetAuditProjectNoPolicyLogged.Load() || r.agentProfilesUnreadable {
		return
	}
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, client.ObjectKey{Namespace: namespace, Name: fleetAuditProjectProfileName}, &profile); err != nil || profile.DeletionTimestamp != nil {
		return
	}
	if r.fleetAuditProjectNoPolicyLogged.CompareAndSwap(false, true) {
		logf.FromContext(ctx).Info(fleetAuditProjectNoPolicyLogMsg)
	}
}

// fleetAuditProjectVerdict decides whether a row on the fleet-audit-project profile renders:
// render, or the reason not to (empty to withhold it silently). It renders only when all hold,
// each as saRoleWatchVerdict has it:
//   - the row is one of fleetAuditProjectGatedRows, sets ProjectProfileGate, and runs the
//     fleet-audit-project profile. Anything else is withheld with the reason, rather than
//     checked against pins that are not its profile's;
//   - the agent is in the release's own namespace (r.OperatorNamespace), the one namespace where
//     the policy holds a profile of that name. Withheld silently anywhere else;
//   - the operator has the image repositories (fleetAuditProjectImageRepositoriesEnv). Unset, as
//     on an install without the admission policy, withholds it with no condition and one log
//     line per operator process where the profile is installed; set to something the chart
//     wouldn't write withholds it with the reason;
//   - its profile is installed (absent, being deleted, or no CRD: silent), and reads (any other
//     error: the reason). A role that cannot read AgentProfiles withholds it silently;
//   - the row names a project: the PlatformAgent's management project, which a scheduled run's
//     project target is admitted for. Without one the run would be refused every time; withheld
//     with the reason, so the condition says what to set;
//   - the profile passes every pin (fleetAuditProjectPinFailures).
func (r *PlatformAgentReconciler) fleetAuditProjectVerdict(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule) (reason string, render bool) {
	if !slices.Contains(fleetAuditProjectGatedRows, row.Name) || !row.ProjectProfileGate || row.Spec.ProfileRef.Name != fleetAuditProjectProfileName {
		return "it sets the " + fleetAuditProjectProfileName + " pin gate but is not one of that profile's built-in rows", false
	}
	if r.OperatorNamespace == "" || agent.Namespace != r.OperatorNamespace {
		return "", false
	}
	harnessRepo, personaRepo, set, ok := fleetAuditProjectImageRepositories()
	if !set {
		r.fleetAuditProjectNoPolicyNoted(ctx, agent.Namespace)
		return "", false
	}
	if r.agentProfilesUnreadable {
		return "", false
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: fleetAuditProjectProfileName}, &profile)
	switch {
	case apierrors.IsNotFound(err), meta.IsNoMatchError(err):
		return "", false
	case err != nil:
		return fmt.Sprintf("the %s AgentProfile could not be read (%v)", fleetAuditProjectProfileName, err), false
	case profile.DeletionTimestamp != nil:
		return "", false
	}
	if !ok {
		return fmt.Sprintf("%s is not the {\"harness\": ..., \"persona\": ...} the chart writes, so there is nothing to check the %s profile's images against", fleetAuditProjectImageRepositoriesEnv, fleetAuditProjectProfileName), false
	}
	if row.Spec.Parameters[builtinProjectParameter] == "" {
		return "the PlatformAgent sets no management project (spec.harness.projectId), which the row runs for", false
	}
	if failed := fleetAuditProjectPinFailures(&profile, harnessRepo, personaRepo); len(failed) > 0 {
		return fmt.Sprintf("the %s AgentProfile fails the %s pins: %s", fleetAuditProjectProfileName, fleetAuditProjectPolicyName, strings.Join(failed, "; ")), false
	}
	return "", true
}

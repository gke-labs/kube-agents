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

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"sigs.k8s.io/controller-runtime/pkg/client"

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
// profile matches the same pins (saRoleWatchPinFailures), read on every pass.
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
		Name:   saRoleWatchCanaryName,
		Canary: true,
		Pinned: true,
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

// helpersImageRepositories reads helpersImageRepositoriesEnv. ok is false when it is unset,
// isn't the JSON object the chart writes, or leaves either repository empty.
func helpersImageRepositories() (harness, persona string, ok bool) {
	raw := strings.TrimSpace(os.Getenv(helpersImageRepositoriesEnv))
	if raw == "" {
		return "", "", false
	}
	var repos struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	}
	if err := json.Unmarshal([]byte(raw), &repos); err != nil {
		return "", "", false
	}
	if repos.Harness == "" || repos.Persona == "" {
		return "", "", false
	}
	return repos.Harness, repos.Persona, true
}

// helpersImageInRepository is the admission policy's image check: the image is the
// repository followed by a tag, a digest, or both.
func helpersImageInRepository(image, repository string) bool {
	return len(image) > len(repository) && strings.HasPrefix(image, repository) &&
		helpersImageSuffix.MatchString(image[len(repository):])
}

// saRoleWatchPinFailures is each of the admission policy's pins the helpers profile fails,
// named: the sa-role-watch entry's path, scriptsOnly, tools, and the persona and harness
// images with the image seen. Empty when it passes every one.
func saRoleWatchPinFailures(profile *agentv1alpha1.AgentProfile, harnessRepo, personaRepo string) []string {
	var failed []string
	found := false
	for _, s := range profile.Spec.Scripts {
		if s.Name != saRoleWatchScript {
			continue
		}
		found = true
		if s.Path != saRoleWatchScriptPath {
			failed = append(failed, fmt.Sprintf("path: its %s script's path is %q, not %q", saRoleWatchScript, truncateForCondition(s.Path, saRoleWatchValueCap), saRoleWatchScriptPath))
		}
	}
	if !found {
		failed = append(failed, fmt.Sprintf("path: spec.scripts has no %s entry", saRoleWatchScript))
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

// saRoleWatchValueCap caps a value a namespace admin wrote in the condition message.
const saRoleWatchValueCap = 200

// withheldPinnedRows is rows less each Pinned row that may not render, and why, one entry
// per withheld row (empty when every row renders or no profile is installed). It fails
// closed: a row it withholds is not rendered, and one already rendered is deleted as a row
// that left the table is. A pinned row renders only when all hold:
//   - its profile is installed. Not installed (absent, being deleted, or no AgentProfile
//     CRD) withholds it silently, as installedProfileRows drops any row whose profile is
//     not installed: that is the default install (profiles.helpers is off), not a fault;
//   - the profile reads. Any other read error, a 403 included, withholds it with the error;
//   - the PlatformAgent names a management project. sa_role_watch.py requires it and exits
//     with an error without one, so a row without it would only fail every hour; withheld
//     with the reason instead, so the condition says what to set;
//   - the operator has the image repositories (helpersImageRepositoriesEnv);
//   - the profile passes every pin (saRoleWatchPinFailures).
func (r *PlatformAgentReconciler) withheldPinnedRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) (kept []builtinSchedule, withheld []string) {
	for _, row := range rows {
		if !row.Pinned {
			kept = append(kept, row)
			continue
		}
		reason, render := r.pinnedRowVerdict(ctx, agent, row)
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

// pinnedRowVerdict is withheldPinnedRows' decision on one row: render, or the reason not to
// (empty for a profile that isn't installed).
func (r *PlatformAgentReconciler) pinnedRowVerdict(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule) (reason string, render bool) {
	name := row.Spec.ProfileRef.Name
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
	if row.Spec.Parameters[saRoleWatchManagementProjectParameter] == "" {
		return "the PlatformAgent sets no management project (spec.harness.projectId), which the script requires", false
	}
	harnessRepo, personaRepo, ok := helpersImageRepositories()
	if !ok {
		return fmt.Sprintf("the operator has no %s image repositories to check the profile against (%s, which the chart sets where its kube-agents-helpers-script-paths admission policy ships)", name, helpersImageRepositoriesEnv), false
	}
	if failed := saRoleWatchPinFailures(&profile, harnessRepo, personaRepo); len(failed) > 0 {
		return fmt.Sprintf("the %s AgentProfile fails the kube-agents-helpers-script-paths pins: %s", name, strings.Join(failed, "; ")), false
	}
	return "", true
}

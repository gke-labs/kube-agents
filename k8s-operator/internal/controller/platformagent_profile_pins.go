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
	"os"
	"slices"
	"strings"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Profile pins: the chart's admission policies that hold an AgentProfile's
// content (charts/kube-agents/templates/helpers-script-paths-admission-policy.yaml
// and fleet-audit-admission-policy.yaml). The operator uses two things only
// while the admission policy that pins the profile they run on is in force:
//
//   - the credential broker's helper routes, which the chart turns on with
//     CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES and
//     CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES in spec.deployment.env:
//     the operator leaves both out of the broker's env unless the policy that
//     pins the helpers profile is in force;
//   - the AgentSchedules on the fleet-audit profile: while the chart says
//     the policy that pins that profile ships (a reserved entry of
//     spec.deployment.env) and the policy is not in force, no AgentSchedule
//     whose spec.profileRef names the profile runs, scheduled or run-now
//     (the AgentSchedule reconciler refuses it at fire time,
//     scheduleProfilePinRefusal), and the built-in rows on it render
//     suspended. Where the chart says it does not ship, they run as they
//     would without the policy.
//
// In force, for a profile's pin: the policy and its binding are in the
// cluster; the binding names the policy, denies, takes no params and narrows
// nothing; the policy fails closed, matches every create and update of an
// AgentProfile in the PlatformAgent's namespace, carries the match conditions,
// and exactly the variables (each name once) and validation expressions the
// chart renders (helpersPinPolicyCopy, fleetAuditPinPolicyCopy, which
// tests/test_chart_profile_pins.py holds equal to the render), and its
// repository variables are the repositories in the pin's operator env
// (the helpers entry of the pin document, fleetAuditImageRepositoriesEnv), the trusted
// source; the live profile, not being deleted, passes the pin's own checks
// against those repositories (for helpers, helpersPinFailures; for
// fleet-audit, its images); and a server-side
// dry-run of a merge patch carrying only the resourceVersion read, on the live profile, is admitted, so the
// stored profile is one the policy admits. The
// operator reads the policy and the binding by name with no cache, at each
// pass that needs them, and the PlatformAgent pass looks again every
// profilePinRetry while the helper routes are requested or the fleet-audit
// pin is expected, in force or not: nothing watches the two, and Helm may
// apply them after the operator rolls. A read or a check that fails reads as
// not in force; no pass keeps an earlier reading.
const (
	// The policy and binding name of each pin. One place: a later change of
	// the names changes these two and the RBAC marker below.
	helpersProfilePinPolicyName    = "kube-agents-helpers-script-paths"
	fleetAuditProfilePinPolicyName = "kube-agents-fleet-audit-shape"

	// The chart's entry in spec.deployment.env that says the fleet-audit
	// profile's pin ships with the release: set to profilePinExpectedValue
	// under the guard the policy renders under, and no value may name it
	// (charts/kube-agents/templates/platform-agent-cr.yaml). The helpers pin
	// has none: the helper route switches, which the chart sets under the
	// same guard, are its expectation.
	fleetAuditProfilePinExpectedEnv = "KUBEAGENTS_FLEET_AUDIT_PROFILE_PIN_EXPECTED"
	profilePinExpectedValue         = "1"

	// The broker's switches for the helper routes, which the chart sets in
	// spec.deployment.env under the helpers pin's guard.
	helperRoutesSaRoleWatchEnv        = "CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES"
	helperRoutesUpgradeReadinessEnv   = "CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES"
	profilePinAgentProfileResource    = "agentprofiles"
	profilePinPolicyKind              = "ValidatingAdmissionPolicy"
	profilePinBindingKind             = "ValidatingAdmissionPolicyBinding"
	profilePinAgentProfileKind        = "AgentProfile"
	profilePinImageSuffixName         = "imageSuffix"
	profilePinPinnedName              = "pinned"
	profilePinParametersName          = "parameters"
	profilePinHarnessRepositoryName   = "harnessRepository"
	profilePinPersonaRepositoryName   = "personaRepository"
	profilePinHarnessImageName        = "harnessImage"
	profilePinPersonaImageName        = "personaImage"
	profilePinNameConditionNameFormat = "is-the-%s-profile"
	profilePinNamespaceConditionName  = "is-this-releases-namespace"
	profilePinFinalizerConditionName  = "is-not-a-finalizer-removal"

	// profilePinRetry is how soon a pass looks again at a pin it needs: the
	// PlatformAgent pass while the helper routes are requested or the
	// fleet-audit pin is expected, and the AgentSchedule pass while it
	// refuses a schedule for its pin.
	profilePinRetry = 2 * time.Minute

	// profilePinDryRunPatchFormat is the merge patch the pin check sends, as
	// a server-side dry-run, on the live pinned AgentProfile: the
	// resourceVersion the check read, so it changes nothing, the API server
	// refuses it with a conflict if the profile changed since, and admission
	// still runs the pin's policy on it.
	profilePinDryRunPatchFormat = `{"metadata":{"resourceVersion":%s}}`

	// builtinSchedulesReasonProfilePinNotInForce: the admission policy that
	// pins a profile is not in force, so the AgentSchedules on the
	// fleet-audit profile don't run or the broker's helper routes are off.
	// The AgentSchedule's Accepted condition takes the same reason
	// (agentScheduleReasonProfilePinNotInForce).
	builtinSchedulesReasonProfilePinNotInForce = "ProfilePinNotInForce"
)

// The chart's rendering of each policy's match conditions, variables and
// validation expressions, with whitespace runs folded to one space
// (normalizeCEL). Raw strings on one line each:
// tests/test_chart_profile_pins.py reads them from this file, with
// helpersPinPolicyCopy and fleetAuditPinPolicyCopy, and holds them equal to
// the render.
const (
	profilePinImageSuffixVariable    = `'^(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?$'`
	profilePinHarnessImageVariable   = `has(object.spec.harness) && has(object.spec.harness.image) ? object.spec.harness.image : ''`
	profilePinPersonaImageVariable   = `has(object.spec.persona) && has(object.spec.persona.image) ? object.spec.persona.image : ''`
	profilePinHarnessImageRule       = `size(variables.harnessImage) > size(variables.harnessRepository) && variables.harnessImage.startsWith(variables.harnessRepository) && variables.harnessImage.substring(size(variables.harnessRepository)).matches(variables.imageSuffix)`
	profilePinPersonaImageRule       = `size(variables.personaImage) > size(variables.personaRepository) && variables.personaImage.startsWith(variables.personaRepository) && variables.personaImage.substring(size(variables.personaRepository)).matches(variables.imageSuffix)`
	profilePinNameConditionFormat    = `object.metadata.name == '%s'`
	profilePinNamespaceCondition     = `object.metadata.namespace == '%s'`
	profilePinFinalizerCondition     = `request.operation != 'UPDATE' || !has(object.metadata.deletionTimestamp) || has(object.spec) != has(oldObject.spec) || (has(object.spec) && object.spec != oldObject.spec)`

	profilePinHelpersPinnedVariable  = `{'sa-role-watch': '/opt/kube-agents/scripts/helpers/sa_role_watch.py', 'upgrade-readiness-watch': '/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py'}`
	profilePinHelpersScriptsRule     = `!has(object.spec.scripts) || object.spec.scripts.all(s, !(s.name in variables.pinned) || s.path == variables.pinned[s.name])`
	profilePinHelpersScriptsOnlyRule = `has(object.spec.scriptsOnly) && object.spec.scriptsOnly == true`
	profilePinHelpersToolsRule       = `!has(object.spec.tools) || size(object.spec.tools) == 0`

	profilePinFleetAuditParametersVariable = `has(object.spec.parameters) ? object.spec.parameters : []`
	profilePinFleetAuditParametersRule     = `variables.parameters.all(p, p.name in ['dry_run', 'report_only'] && (!has(p.required) || p.required == false)) && variables.parameters.exists(p, p.name == 'dry_run')`
	profilePinFleetAuditTargetRule         = `!has(object.spec.clusterRef) && !has(object.spec.targetShape) && (!has(object.spec.yieldToPinned) || object.spec.yieldToPinned == false)`
	profilePinFleetAuditContentRule        = `(!has(object.spec.repositoryReads) || object.spec.repositoryReads == false) && (!has(object.spec.scriptsOnly) || object.spec.scriptsOnly == false) && (!has(object.spec.tools) || size(object.spec.tools) == 0) && (!has(object.spec.scripts) || size(object.spec.scripts) == 0)`
	profilePinFleetAuditBusRule            = `(!has(object.spec.bus) || ((!has(object.spec.bus.publishTopics) || size(object.spec.bus.publishTopics) == 0) && (!has(object.spec.bus.subscribeTopics) || size(object.spec.bus.subscribeTopics) == 0))) && (!has(object.spec.identity) || !has(object.spec.identity.serviceAccountName) || object.spec.identity.serviceAccountName == '')`
	profilePinFleetAuditTiersRule          = `!has(object.spec.allowedTiers) || object.spec.allowedTiers.all(t, t in ['read', 'unattended'])`
)

// profilePinPolicyCopy is the operator's copy of what a pin's policy
// declares, beyond its match conditions and its two repository variables
// (held to the trusted repositories, profilePinRepositoriesDiffer).
type profilePinPolicyCopy struct {
	// variables is each other variable, name and expression.
	variables [][2]string
	// validations is every validation expression. A validation's message
	// does not change what it admits, so it is not held.
	validations []string
}

// The copy of each pin's policy. One entry per line:
// tests/test_chart_profile_pins.py reads these blocks.
var (
	helpersPinPolicyCopy = profilePinPolicyCopy{
		variables: [][2]string{
			{profilePinPinnedName, profilePinHelpersPinnedVariable},
			{profilePinImageSuffixName, profilePinImageSuffixVariable},
			{profilePinHarnessImageName, profilePinHarnessImageVariable},
			{profilePinPersonaImageName, profilePinPersonaImageVariable},
		},
		validations: []string{
			profilePinHelpersScriptsRule,
			profilePinHelpersScriptsOnlyRule,
			profilePinHelpersToolsRule,
			profilePinHarnessImageRule,
			profilePinPersonaImageRule,
		},
	}
	fleetAuditPinPolicyCopy = profilePinPolicyCopy{
		variables: [][2]string{
			{profilePinImageSuffixName, profilePinImageSuffixVariable},
			{profilePinHarnessImageName, profilePinHarnessImageVariable},
			{profilePinPersonaImageName, profilePinPersonaImageVariable},
			{profilePinParametersName, profilePinFleetAuditParametersVariable},
		},
		validations: []string{
			profilePinFleetAuditParametersRule,
			profilePinFleetAuditTargetRule,
			profilePinFleetAuditContentRule,
			profilePinFleetAuditBusRule,
			profilePinFleetAuditTiersRule,
			profilePinHarnessImageRule,
			profilePinPersonaImageRule,
		},
	}
)

// Why a pin is not in force, as the condition's message gives it.
const (
	profilePinNotInClusterFormat = "the %s %s is not in the cluster"
	profilePinNoGetGrantFormat   = "the operator can't read the %s %s (its role lacks the get grant)"
	profilePinReadFailedFormat   = "the operator could not read the %s %s: %v"
	profilePinDryRunRefused      = "a server-side dry-run of an unchanged update of the AgentProfile %s is refused: %v"
	profilePinDryRunFailed       = "a server-side dry-run of an unchanged update of the AgentProfile %s failed: %v"
	profilePinDryRunStale        = "the AgentProfile %s changed while the operator checked it"
	profilePinNotAsRendered      = "the %s %s is not as the chart renders it: %s"
	profilePinNoRepositories     = "%s is unset, so there is nothing to check the AgentProfile %s against"
	profilePinBadRepositories    = "%s is not what the chart writes, so there is nothing to check the AgentProfile %s against"
	profilePinRepositoryDiffers  = "its variable %s is not the one string %q that %s names"
	profilePinProfileDeleting    = "the AgentProfile %s is being deleted"
	profilePinImageOutside       = "%s image: %q isn't in the repository %q"
	profilePinFailsPinsFormat    = "the AgentProfile %s fails the pins: %s"
	profilePinProfilesUnreadable = "the operator can't read AgentProfiles"
	// profilePinConditionFormat is the condition's text for one pin: the
	// profile, why, and what the operator does meanwhile.
	profilePinConditionFormat = "the admission policy that pins the %s profile is not in force: %s; %s"
	profilePinSuspendedFormat = "its built-in schedule(s) %s are suspended, and no AgentSchedule on it runs"
	profilePinNoneRuns        = "no AgentSchedule on it runs"
	// profilePinScheduleRefusedFormat is an AgentSchedule's Accepted
	// message while its profile's pin is expected and not in force.
	profilePinScheduleRefusedFormat = "the admission policy %s that pins the %s AgentProfile is not in force, so no scheduled run or run-now of this schedule runs; the operator looks again every 2 minutes"
	profilePinRoutesOff             = "the credential broker's sa-role-watch and upgrade-readiness watch routes are off"
	profilePinPartSeparator         = "; "
	profilePinNameSeparator         = ", "
)

// `get` on the two pins' admission policies and bindings, by name: the reads
// of profilePinChecker. No list, watch or write. The dry-run patch of the
// pinned AgentProfile takes the role's existing patch on agentprofiles.
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-helpers-script-paths,verbs=get
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-fleet-audit-shape,verbs=get

// helperRoutesEnv is the broker's helper route switches.
var helperRoutesEnv = []string{helperRoutesSaRoleWatchEnv, helperRoutesUpgradeReadinessEnv}

// profilePin is one profile and the admission policy that pins it.
type profilePin struct {
	// profile is the AgentProfile's name, in the PlatformAgent's namespace.
	profile string
	// policy names the admission policy and its binding.
	policy string
	// expectedEnv is the chart's entry of spec.deployment.env that says the
	// policy ships with the release, or "" for a pin with none.
	expectedEnv string
	// expectedByRoutes: the pin is expected while spec.deployment.env names a
	// helper route switch (helperRoutesRequested).
	expectedByRoutes bool
	// repositoriesEnv names the operator env the chart sets to the
	// profile's harness and persona image repositories, under the policy's
	// guard: the source the policy's repository variables and the live
	// profile are both checked against.
	repositoriesEnv string
	// repositories reads repositoriesEnv: set is false when it is unset or
	// empty, ok false too when it isn't what the chart writes.
	repositories func() (harness, persona string, set, ok bool)
	// policyCopy is the operator's copy of the pin's policy.
	policyCopy profilePinPolicyCopy
	// liveMatch is why the live profile fails the pin's own checks against
	// the repositories, or "".
	liveMatch func(profile *agentv1alpha1.AgentProfile, harness, persona string) string
}

var (
	helpersProfilePin = profilePin{profile: helpersProfileName, policy: helpersProfilePinPolicyName, expectedByRoutes: true,
		repositoriesEnv: profilePinsEnv, repositories: helpersImageRepositories, policyCopy: helpersPinPolicyCopy, liveMatch: helpersProfileLiveMatch}
	fleetAuditProfilePin = profilePin{profile: fleetAuditProfileName, policy: fleetAuditProfilePinPolicyName, expectedEnv: fleetAuditProfilePinExpectedEnv,
		repositoriesEnv: fleetAuditImageRepositoriesEnv, repositories: fleetAuditImageRepositories, policyCopy: fleetAuditPinPolicyCopy, liveMatch: fleetAuditProfileLiveMatch}
)

// scheduleProfilePins are the pins whose built-in rows render suspended
// while the pin is expected and not in force. The helpers profile's
// sa-role-watch row renders by its own rule (saRoleWatchVerdict).
var scheduleProfilePins = []profilePin{fleetAuditProfilePin}

// fireTimeProfilePins are the pins that gate AgentSchedules at fire time:
// while one is expected and not in force, no AgentSchedule whose
// spec.profileRef names its profile runs (scheduleProfilePinRefusal).
var fireTimeProfilePins = []profilePin{fleetAuditProfilePin, helpersProfilePin}

// helpersImageRepositories is the helpers pin's trusted repositories: the
// images of the helpers entry in the chart's pin document (profilePinsEnv,
// readProfilePins). set is false while the document is unset or has no
// helpers entry; ok is false too when the document or the entry isn't what
// the chart writes.
func helpersImageRepositories() (harness, persona string, set, ok bool) {
	doc, docSet, err := readProfilePins()
	if !docSet {
		return "", "", false, false
	}
	if err != nil {
		return "", "", true, false
	}
	entry, listed := doc[helpersProfileName]
	if !listed {
		return "", "", false, false
	}
	var pins helpersPins
	if err := json.Unmarshal(entry, &pins); err != nil || pins.Images.Harness == "" || pins.Images.Persona == "" {
		return "", "", true, false
	}
	return pins.Images.Harness, pins.Images.Persona, true, true
}

// helpersProfileLiveMatch is the helpers pin's live check: the profile's
// pins in the helpers entry of the chart's pin document
// (helpersPinFailures), for the sa-role-watch script, less the two that
// say whether a gated row may render (the profile shipped by the chart, the
// policy rendering): the pin read checks the policy itself.
func helpersProfileLiveMatch(profile *agentv1alpha1.AgentProfile, _, _ string) string {
	doc, _, _ := readProfilePins()
	row := builtinSchedule{Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName}, Script: saRoleWatchScript}}
	failed, err := helpersPinFailures(doc[helpersProfileName], profile, row)
	if err != nil {
		return fmt.Sprintf(profilePinBadRepositories, profilePinsEnv, profile.Name)
	}
	failed = slices.DeleteFunc(failed, func(f string) bool {
		return strings.HasPrefix(f, "profile-not-shipped:") || strings.HasPrefix(f, "no-admission-policy:")
	})
	if len(failed) > 0 {
		return fmt.Sprintf(profilePinFailsPinsFormat, profile.Name, strings.Join(failed, profilePinPartSeparator))
	}
	return ""
}

// fleetAuditImageRepositoriesEnv is the fleet-audit profile's harness and
// persona image repositories, as its admission policy pins them: JSON
// {"harness": ..., "persona": ...}. The chart sets it on the operator from
// kube-agents.fleetAuditProfileImageRepositories, the helper the policy
// renders its repositories from, under the guard the policy ships under
// (kube-agents.fleetAuditPinShips), and no value may name it. Unset, the
// fleet-audit pin is never in force: there is no compiled default.
const fleetAuditImageRepositoriesEnv = "FLEET_AUDIT_PROFILE_IMAGE_REPOSITORIES"

// fleetAuditImageRepositories reads fleetAuditImageRepositoriesEnv, as
// helpersImageRepositories reads its own.
func fleetAuditImageRepositories() (harness, persona string, set, ok bool) {
	raw := strings.TrimSpace(os.Getenv(fleetAuditImageRepositoriesEnv))
	if raw == "" {
		return "", "", false, false
	}
	var repos struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	}
	if err := json.Unmarshal([]byte(raw), &repos); err != nil || repos.Harness == "" || repos.Persona == "" {
		return "", "", true, false
	}
	return repos.Harness, repos.Persona, true, true
}

// fleetAuditProfileLiveMatch is the fleet-audit pin's live check: the
// profile's harness and persona images are in the repositories, followed by
// a tag, a digest or both (helpersImageInRepository, the policies' own
// rule).
func fleetAuditProfileLiveMatch(profile *agentv1alpha1.AgentProfile, harness, persona string) string {
	var failed []string
	if !helpersImageInRepository(profile.Spec.Persona.Image, persona) {
		failed = append(failed, fmt.Sprintf(profilePinImageOutside, "persona", truncateForCondition(profile.Spec.Persona.Image, pinValueCap), persona))
	}
	if !helpersImageInRepository(profile.Spec.Harness.Image, harness) {
		failed = append(failed, fmt.Sprintf(profilePinImageOutside, "harness", truncateForCondition(profile.Spec.Harness.Image, pinValueCap), harness))
	}
	if len(failed) > 0 {
		return fmt.Sprintf(profilePinFailsPinsFormat, profile.Name, strings.Join(failed, profilePinPartSeparator))
	}
	return ""
}

// profilePinRepositoriesDiffer is why the policy's repository variables are
// not each one string literal equal to the repository the operator env
// names, or "".
func profilePinRepositoriesDiffer(policy *admissionregistrationv1.ValidatingAdmissionPolicy, env, harness, persona string) string {
	for _, want := range [][2]string{{profilePinHarnessRepositoryName, harness}, {profilePinPersonaRepositoryName, persona}} {
		got, ok := profilePinStringVariable(policy, want[0])
		if !ok || got != want[1] {
			return fmt.Sprintf(profilePinRepositoryDiffers, want[0], want[1], env)
		}
	}
	return ""
}

// profilePinStringVariable is the string the policy's variable name holds
// when its expression is one string literal, as the chart renders it (a JSON
// string, which CEL reads as the same string), and whether it is.
func profilePinStringVariable(policy *admissionregistrationv1.ValidatingAdmissionPolicy, name string) (string, bool) {
	for _, v := range policy.Spec.Variables {
		if v.Name != name {
			continue
		}
		var literal string
		if err := json.Unmarshal([]byte(strings.TrimSpace(v.Expression)), &literal); err != nil {
			return "", false
		}
		return literal, true
	}
	return "", false
}

// profilePinExpectedEnvNames are the chart's entries that say a pin ships.
var profilePinExpectedEnvNames = []string{fleetAuditProfilePinExpectedEnv}

// literalDeploymentEnv is the literal value of spec.deployment.env's entry
// named name, and whether there is one. An entry with a valueFrom is none.
func literalDeploymentEnv(agent *agentv1alpha1.PlatformAgent, name string) (string, bool) {
	if agent.Spec.Deployment == nil {
		return "", false
	}
	for _, env := range agent.Spec.Deployment.Env {
		if env.Name == name && env.ValueFrom == nil {
			return env.Value, true
		}
	}
	return "", false
}

// profilePinExpected reports whether the pin is expected: for a pin with an
// entry, spec.deployment.env carries it set to profilePinExpectedValue (the
// chart says the policy ships); for the helpers pin, spec.deployment.env
// names a helper route switch.
func profilePinExpected(agent *agentv1alpha1.PlatformAgent, pin profilePin) bool {
	if pin.expectedByRoutes {
		return helperRoutesRequested(agent)
	}
	if pin.expectedEnv == "" {
		return false
	}
	value, ok := literalDeploymentEnv(agent, pin.expectedEnv)
	return ok && value == profilePinExpectedValue
}

// helperRoutesRequested reports whether spec.deployment.env names a helper
// route switch.
func helperRoutesRequested(agent *agentv1alpha1.PlatformAgent) bool {
	return slices.ContainsFunc(helperRoutesEnv, func(name string) bool { return deploymentEnvSets(agent, name) })
}

// withoutHelperRoutes is env with no helper route switch. env is not changed.
func withoutHelperRoutes(env []corev1.EnvVar) []corev1.EnvVar {
	out := make([]corev1.EnvVar, 0, len(env))
	for _, e := range env {
		if !slices.Contains(helperRoutesEnv, e.Name) {
			out = append(out, e)
		}
	}
	return out
}

// profilePinRead is one pass's reading of a pin.
type profilePinRead struct {
	// checked: the pass read the pin. The zero value is a pin not read,
	// which is not in force.
	checked bool
	// notInForce says why the pin is not in force, or "".
	notInForce string
	// noProfile: the pinned AgentProfile is not in the cluster. The pin is
	// not in force, and nothing runs on the profile, so the pass reports
	// nothing and looks again on the profile's create, which the operator
	// watches.
	noProfile bool
}

// inForce reports whether the pass read the pin in force.
func (p profilePinRead) inForce() bool {
	return p.checked && p.notInForce == ""
}

// reportable reports whether the pass read the pin not in force for a
// reason the condition gives.
func (p profilePinRead) reportable() bool {
	return p.checked && p.notInForce != "" && !p.noProfile
}

// profilePinChecker reads whether a pin is in force. The PlatformAgent pass
// and the AgentSchedule pass share it.
type profilePinChecker struct {
	// policies reads the policy and the binding: uncached, since the role
	// may get them by name and nothing more.
	policies client.Reader
	// profiles reads the pinned AgentProfile and sends the dry-run patch on
	// it.
	profiles client.Client
	// profilesUnreadable is the role refusing to read AgentProfiles.
	profilesUnreadable bool
}

// profilePinChecker is the reconciler's checker.
func (r *PlatformAgentReconciler) profilePinChecker() profilePinChecker {
	return profilePinChecker{policies: r.a2aReader(), profiles: r.Client, profilesUnreadable: r.agentProfilesUnreadable}
}

// readProfilePin is the reconciler's reading of the pin for the
// PlatformAgent (profilePinChecker.read).
func (r *PlatformAgentReconciler) readProfilePin(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pin profilePin) profilePinRead {
	return r.profilePinChecker().read(ctx, agent.Namespace, pin)
}

// read reads the pin's policy and binding by name, with no cache, and the
// pinned AgentProfile in namespace, and says whether the pin is in force: the
// policy and binding as the chart renders them, the live profile passing the
// pin's own checks (liveMatch), and a server-side dry-run of the empty merge
// patch on the live profile admitted. Anything else is not in force, with the
// reason: an object not in the cluster, a kind the API server does not serve,
// a read the role refuses, any other failed read, and a dry-run refused or
// failed.
func (c profilePinChecker) read(ctx context.Context, namespace string, pin profilePin) profilePinRead {
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if read := profilePinGet(ctx, c.policies, profilePinPolicyKind, pin.policy, &policy); read != nil {
		return *read
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if read := profilePinGet(ctx, c.policies, profilePinBindingKind, pin.policy, &binding); read != nil {
		return *read
	}
	if why := profilePinPolicyLoosened(&policy, pin, namespace); why != "" {
		return profilePinNotInForce(fmt.Sprintf(profilePinNotAsRendered, profilePinPolicyKind, pin.policy, why))
	}
	if why := profilePinBindingLoosened(&binding, pin, namespace); why != "" {
		return profilePinNotInForce(fmt.Sprintf(profilePinNotAsRendered, profilePinBindingKind, pin.policy, why))
	}
	// The operator env is the trusted source of the repositories: the
	// policy's variables and the live profile are both held to it.
	harness, persona, set, ok := pin.repositories()
	switch {
	case !set:
		return profilePinNotInForce(fmt.Sprintf(profilePinNoRepositories, pin.repositoriesEnv, pin.profile))
	case !ok:
		return profilePinNotInForce(fmt.Sprintf(profilePinBadRepositories, pin.repositoriesEnv, pin.profile))
	}
	if why := profilePinRepositoriesDiffer(&policy, pin.repositoriesEnv, harness, persona); why != "" {
		return profilePinNotInForce(fmt.Sprintf(profilePinNotAsRendered, profilePinPolicyKind, pin.policy, why))
	}
	if c.profilesUnreadable {
		return profilePinNotInForce(profilePinProfilesUnreadable)
	}
	var profile agentv1alpha1.AgentProfile
	err := c.profiles.Get(ctx, client.ObjectKey{Namespace: namespace, Name: pin.profile}, &profile)
	switch {
	case err == nil:
	case apierrors.IsNotFound(err):
		return profilePinRead{checked: true, noProfile: true, notInForce: fmt.Sprintf(profilePinNotInClusterFormat, profilePinAgentProfileKind, pin.profile)}
	case apierrors.IsForbidden(err), apimeta.IsNoMatchError(err):
		return profilePinNotInForce(profilePinProfilesUnreadable)
	default:
		return profilePinNotInForce(fmt.Sprintf(profilePinReadFailedFormat, profilePinAgentProfileKind, pin.profile, err))
	}
	if profile.DeletionTimestamp != nil {
		// Only a profile that is gone counts as absent: one held by a
		// finalizer is still there, and not in force.
		return profilePinNotInForce(fmt.Sprintf(profilePinProfileDeleting, pin.profile))
	}
	if why := pin.liveMatch(&profile, harness, persona); why != "" {
		return profilePinNotInForce(why)
	}
	if why := c.dryRunRefused(ctx, &profile); why != "" {
		return profilePinNotInForce(why)
	}
	return profilePinRead{checked: true}
}

// profilePinDryRunPatch is profilePinDryRunPatchFormat for the
// resourceVersion read.
func profilePinDryRunPatch(resourceVersion string) []byte {
	rv, _ := json.Marshal(resourceVersion)
	return fmt.Appendf(nil, profilePinDryRunPatchFormat, rv)
}

// dryRunRefused sends a server-side dry-run of profilePinDryRunPatch, at the
// resourceVersion read, on the live profile and is why it was not admitted,
// or "". The API server runs the profile's admission policies on it as on
// any update, so a stored profile the policy would refuse (written while the
// policy was absent) is refused here
// (TestAnEmptyDryRunPatchOfAProfileIsHeldToItsPinEnvtest), and one changed
// since the read is refused with a conflict: what the check read is not what
// is stored.
func (c profilePinChecker) dryRunRefused(ctx context.Context, profile *agentv1alpha1.AgentProfile) string {
	probe := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Namespace: profile.Namespace, Name: profile.Name}}
	err := c.profiles.Patch(ctx, probe, client.RawPatch(types.MergePatchType, profilePinDryRunPatch(profile.ResourceVersion)), client.DryRunAll)
	switch {
	case err == nil:
		return ""
	case apierrors.IsConflict(err):
		return fmt.Sprintf(profilePinDryRunStale, profile.Name)
	case apierrors.IsForbidden(err), apierrors.IsInvalid(err):
		return fmt.Sprintf(profilePinDryRunRefused, profile.Name, err)
	}
	return fmt.Sprintf(profilePinDryRunFailed, profile.Name, err)
}

// profilePinNotInForce is a reading of a pin not in force, for why.
func profilePinNotInForce(why string) profilePinRead {
	return profilePinRead{checked: true, notInForce: why}
}

// profilePinGet reads one object of a pin by name. It returns the reading
// for a read that failed, and nil for a read that worked.
func profilePinGet(ctx context.Context, reader client.Reader, kind, name string, obj client.Object) *profilePinRead {
	err := reader.Get(ctx, types.NamespacedName{Name: name}, obj)
	var read profilePinRead
	switch {
	case err == nil:
		return nil
	case apierrors.IsNotFound(err), apimeta.IsNoMatchError(err):
		// An API server that does not serve the kind (Kubernetes 1.29,
		// where the chart renders no policy) has no such object.
		read = profilePinNotInForce(fmt.Sprintf(profilePinNotInClusterFormat, kind, name))
	case apierrors.IsForbidden(err):
		read = profilePinNotInForce(fmt.Sprintf(profilePinNoGetGrantFormat, kind, name))
	default:
		read = profilePinNotInForce(fmt.Sprintf(profilePinReadFailedFormat, kind, name, err))
	}
	return &read
}

// profilePinMatchConditions is the chart's match conditions of the pin's
// policy for a profile in namespace, name to expression, in order.
func profilePinMatchConditions(pin profilePin, namespace string) [][2]string {
	return [][2]string{
		{fmt.Sprintf(profilePinNameConditionNameFormat, pin.profile), fmt.Sprintf(profilePinNameConditionFormat, pin.profile)},
		{profilePinNamespaceConditionName, fmt.Sprintf(profilePinNamespaceCondition, namespace)},
		{profilePinFinalizerConditionName, profilePinFinalizerCondition},
	}
}

// profilePinPolicyLoosened is why policy is not as the chart renders it for
// the pin and a profile in namespace, or "".
func profilePinPolicyLoosened(policy *admissionregistrationv1.ValidatingAdmissionPolicy, pin profilePin, namespace string) string {
	ps := policy.Spec
	switch {
	case ps.FailurePolicy == nil || *ps.FailurePolicy != admissionregistrationv1.Fail:
		return "its failurePolicy is not Fail"
	case !admissionMatchesEveryWrite(ps.MatchConstraints, namespace, profilePinAgentProfileResource):
		return "it doesn't match every create and update of an AgentProfile in namespace " + namespace
	}
	want := profilePinMatchConditions(pin, namespace)
	if len(ps.MatchConditions) != len(want) {
		return fmt.Sprintf("it has %d match conditions, not %d", len(ps.MatchConditions), len(want))
	}
	for i, c := range ps.MatchConditions {
		if c.Name != want[i][0] || normalizeCEL(c.Expression) != normalizeCEL(want[i][1]) {
			return fmt.Sprintf("its match condition %q differs", c.Name)
		}
	}
	if why := profilePinVariablesDiffer(ps.Variables, pin.policyCopy); why != "" {
		return why
	}
	return profilePinValidationsDiffer(ps.Validations, pin.policyCopy)
}

// profilePinVariablesDiffer is why variables are not the copy's plus the two
// repository variables, each declared once, or "". The API server takes a
// name declared twice, and CEL then reads one of them, so a name declared
// twice is never as the chart renders it.
func profilePinVariablesDiffer(variables []admissionregistrationv1.Variable, policyCopy profilePinPolicyCopy) string {
	declared := map[string]bool{}
	for _, v := range variables {
		if declared[v.Name] {
			return fmt.Sprintf("it declares the variable %s more than once", v.Name)
		}
		declared[v.Name] = true
	}
	want := map[string]string{}
	for _, held := range policyCopy.variables {
		want[held[0]] = held[1]
	}
	for _, v := range variables {
		if v.Name == profilePinHarnessRepositoryName || v.Name == profilePinPersonaRepositoryName {
			continue
		}
		expr, ok := want[v.Name]
		switch {
		case !ok:
			return fmt.Sprintf("it declares the variable %s, which the chart doesn't render", v.Name)
		case normalizeCEL(v.Expression) != normalizeCEL(expr):
			return fmt.Sprintf("its variable %s differs", v.Name)
		}
	}
	for _, held := range policyCopy.variables {
		if !declared[held[0]] {
			return fmt.Sprintf("it lacks the variable %s", held[0])
		}
	}
	return ""
}

// profilePinValidationsDiffer is why the validation expressions are not the
// copy's, each once, in any order, or "".
func profilePinValidationsDiffer(validations []admissionregistrationv1.Validation, policyCopy profilePinPolicyCopy) string {
	got := make([]string, 0, len(validations))
	for _, v := range validations {
		got = append(got, normalizeCEL(v.Expression))
	}
	want := make([]string, 0, len(policyCopy.validations))
	for _, rule := range policyCopy.validations {
		want = append(want, normalizeCEL(rule))
	}
	for i, rule := range want {
		if !slices.Contains(got, rule) {
			return fmt.Sprintf("it lacks validation %d of the %d the chart renders", i+1, len(want))
		}
	}
	slices.Sort(got)
	slices.Sort(want)
	if !slices.Equal(got, want) {
		return fmt.Sprintf("it has %d validations, not the %d the chart renders", len(got), len(want))
	}
	return ""
}

// profilePinBindingLoosened is why binding does not apply the pin's policy,
// with deny, to every AgentProfile in namespace, or "".
func profilePinBindingLoosened(binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding, pin profilePin, namespace string) string {
	bs := binding.Spec
	switch {
	case bs.PolicyName != pin.policy:
		return fmt.Sprintf("it names policy %q", bs.PolicyName)
	case !slices.Contains(bs.ValidationActions, admissionregistrationv1.Deny):
		return "it does not deny"
	case bs.ParamRef != nil:
		return "it takes params"
	case !matchResourcesSelectsEverything(bs.MatchResources, namespace):
		return "it narrows the AgentProfiles it applies to"
	}
	return ""
}

// admissionMatchesEveryWrite is whether mc matches every CREATE and UPDATE of
// resource in the operator's group, at every version and by any name, in
// namespace, and excludes none.
func admissionMatchesEveryWrite(mc *admissionregistrationv1.MatchResources, namespace, resource string) bool {
	if mc == nil || len(mc.ExcludeResourceRules) != 0 || !coversNamespace(mc.NamespaceSelector, namespace) || !selectsEverything(mc.ObjectSelector) {
		return false
	}
	for _, r := range mc.ResourceRules {
		if slices.Contains(r.APIGroups, agentv1alpha1.GroupVersion.Group) && slices.Contains(r.APIVersions, "*") &&
			slices.Contains(r.Resources, resource) && len(r.ResourceNames) == 0 &&
			slices.Contains(r.Operations, admissionregistrationv1.Create) && slices.Contains(r.Operations, admissionregistrationv1.Update) &&
			(r.Scope == nil || *r.Scope == admissionregistrationv1.AllScopes || *r.Scope == admissionregistrationv1.NamespacedScope) {
			return true
		}
	}
	return false
}

// helpersPinForBroker is the pass's reading of the helpers pin for the
// broker's env: read only while spec.deployment.env names a helper route
// switch, and the zero reading, not in force, otherwise.
func (r *PlatformAgentReconciler) helpersPinForBroker(ctx context.Context, agent *agentv1alpha1.PlatformAgent) profilePinRead {
	if !helperRoutesRequested(agent) {
		return profilePinRead{}
	}
	return r.readProfilePin(ctx, agent, helpersProfilePin)
}

// helpersPinRecheck is how soon the PlatformAgent pass looks at the helpers
// pin again: profilePinRetry while spec.deployment.env names a helper route
// switch, in force or not, and zero otherwise. Nothing watches the policy or
// its binding.
func helpersPinRecheck(agent *agentv1alpha1.PlatformAgent) time.Duration {
	if helperRoutesRequested(agent) {
		return profilePinRetry
	}
	return 0
}

// helpersPinReadKey carries the broker step's reading of the helpers pin on
// the pass's context to the BuiltinSchedules condition, as
// profileKubeProxyRouteKey carries kube-proxy's reading.
type helpersPinReadKey struct{}

func withHelpersPinRead(ctx context.Context, read profilePinRead) context.Context {
	return context.WithValue(ctx, helpersPinReadKey{}, read)
}

// helpersPinReadFrom is the broker step's reading, or the zero reading on a
// context without one.
func helpersPinReadFrom(ctx context.Context) profilePinRead {
	read, _ := ctx.Value(helpersPinReadKey{}).(profilePinRead)
	return read
}

// profilePinProblems is what the BuiltinSchedules condition reports about
// the pins at a pass.
type profilePinProblems struct {
	// parts is the condition's text for each pin not in force.
	parts []string
	// recheck: a pin the pass read is one it looks at again in
	// profilePinRetry, in force or not.
	recheck bool
}

// any reports whether there is anything to say.
func (p profilePinProblems) any() bool {
	return len(p.parts) > 0
}

// requeue is how soon the pass looks again for the pins: profilePinRetry
// while one is not in force or a pin the pass read is rechecked, zero
// otherwise.
func (p profilePinProblems) requeue() time.Duration {
	if p.any() || p.recheck {
		return profilePinRetry
	}
	return 0
}

// helpersRoutes adds the helpers pin to the problems when spec.deployment.env
// names a helper route switch and the broker step read the pin not in force.
func (p profilePinProblems) helpersRoutes(agent *agentv1alpha1.PlatformAgent, read profilePinRead) profilePinProblems {
	if helperRoutesRequested(agent) && read.reportable() {
		p.parts = append(p.parts, fmt.Sprintf(profilePinConditionFormat, helpersProfilePin.profile, read.notInForce, profilePinRoutesOff))
	}
	return p
}

// onto adds the problems to the BuiltinSchedules condition of the pass (nil:
// none). The reason of a condition that already holds stays; the message
// lists both.
func (p profilePinProblems) onto(agent *agentv1alpha1.PlatformAgent, condition *metav1.Condition) *metav1.Condition {
	if !p.any() {
		return condition
	}
	message := strings.Join(p.parts, profilePinPartSeparator)
	if condition == nil {
		return &metav1.Condition{
			Type:               builtinSchedulesConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             builtinSchedulesReasonProfilePinNotInForce,
			Message:            message,
			ObservedGeneration: agent.Generation,
		}
	}
	condition.Message += profilePinPartSeparator + message
	return condition
}

// rowsWithProfilePins is rows with PinNotInForce set on each row whose
// profile's pin is expected (profilePinExpected) and not in force, and what
// the condition says about them. Each expected pin is read, whether or not a
// row runs on its profile, and rechecked. rows is not changed.
func (r *PlatformAgentReconciler) rowsWithProfilePins(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) ([]builtinSchedule, profilePinProblems) {
	var problems profilePinProblems
	out := slices.Clone(rows)
	for _, pin := range scheduleProfilePins {
		if !profilePinExpected(agent, pin) {
			continue
		}
		problems.recheck = true
		read := r.readProfilePin(ctx, agent, pin)
		if read.inForce() {
			continue
		}
		var names []string
		for i, row := range out {
			if row.Spec.ProfileRef.Name == pin.profile {
				out[i].PinNotInForce = true
				names = append(names, row.Name)
			}
		}
		if !read.reportable() {
			continue
		}
		what := profilePinNoneRuns
		if len(names) > 0 {
			what = fmt.Sprintf(profilePinSuspendedFormat, strings.Join(names, profilePinNameSeparator))
		}
		problems.parts = append(problems.parts, fmt.Sprintf(profilePinConditionFormat, pin.profile, read.notInForce, what))
	}
	return out, problems
}

// scheduleProfilePinRefusal is why sched may not run at this pass, or "":
// its spec.profileRef names a profile whose pin the PlatformAgent expects and
// that is not in force. A profile not in the cluster is no refusal here: the
// schedule's own checks refuse it for that.
func scheduleProfilePinRefusal(ctx context.Context, checker profilePinChecker, agent *agentv1alpha1.PlatformAgent, sched *agentv1alpha1.AgentSchedule) string {
	for _, pin := range fireTimeProfilePins {
		if sched.Spec.ProfileRef.Name != pin.profile || !profilePinExpected(agent, pin) {
			continue
		}
		if read := checker.read(ctx, agent.Namespace, pin); !read.inForce() && !read.noProfile {
			return fmt.Sprintf(profilePinScheduleRefusedFormat, pin.policy, pin.profile)
		}
	}
	return ""
}

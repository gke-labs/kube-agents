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
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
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
//     the switches in helperRoutesEnv (CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES,
//     CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES,
//     CREDENTIAL_PROXY_LISTING_NONE_WATCH_ROUTES and
//     CREDENTIAL_PROXY_EOD_REPORT_ROUTES) in spec.deployment.env: the
//     operator leaves all of them out of the broker's env unless the policy
//     that pins the helpers profile is in force;
//   - the AgentSchedules on the helpers and fleet-audit profiles: while the
//     chart's pin document (profilePinsEnv, readProfilePins) says the
//     profile's policy ships (its entry's admissionPolicy is true) and the
//     policy is not in force, no AgentSchedule whose spec.profileRef names
//     the profile runs, scheduled or run-now (the AgentSchedule reconciler
//     refuses it at fire time, scheduleProfilePinRefusal), and the built-in
//     rows on the fleet-audit profile render suspended. Where the entry says
//     the policy does not ship, they run as they would without the policy.
//     Where the document is malformed, has no entry for the profile, or
//     names one the operator has no checks for, the profile's pin reads not
//     in force (profilePinGateFor). Where the document is unset, the helpers
//     pin reads not in force (an operator ahead of its chart) and the
//     fleet-audit pin reads not expected: an install made without the chart
//     has no fleet-audit policy, and the chart always sets the document, so
//     the fleet-audit profile's AgentSchedules run as they would without the
//     policy and the FleetAuditNotGated condition says so.
//
// In force, for a profile's pin: the policy and its binding are in the
// cluster; the binding names the policy, denies, takes no params and narrows
// nothing; the policy fails closed, matches every create and update of an
// AgentProfile in the PlatformAgent's namespace, carries the match conditions,
// and exactly the variables (each name once) and validation expressions the
// chart renders (helpersPinPolicyCopy, fleetAuditPinPolicyCopy, which
// tests/test_chart_profile_pins.py holds equal to the render), and its
// repository variables are the images in the profile's entry of the pin
// document, the trusted source; the live profile, not being deleted, passes
// its pins in that entry (profilePinVerdict); a server-side dry-run of
// the pin probe (profilePinProbe), a fixed update the policy refuses on any
// profile, sent on the live profile at the resourceVersion read, is refused
// by this policy by name, so the API server enforces the policy at that
// moment; and after it a server-side dry-run of a merge patch carrying only
// the resourceVersion read is admitted, so the stored profile passes the
// policies the API server then enforces. The empty dry-run alone shows
// nothing about the pin's policy: the API server also admits it while a new
// policy and binding are not yet in its admission cache, and wherever the
// ValidatingAdmissionPolicy admission plugin is off. A dry-run that meets a
// conflict reads the profile once more, uncached, and the check runs again
// on that reading. The
// operator reads the policy and the binding by name with no cache, at each
// pass that needs them, and the PlatformAgent pass looks again every
// profilePinRetry while the helper routes are requested or the fleet-audit
// entry's admissionPolicy is true, in force or not: nothing watches the two, and Helm may
// apply them after the operator rolls. A read or a check that fails reads as
// not in force; no pass keeps an earlier reading.
const (
	// The policy and binding name of each pin. One place: a later change of
	// the names changes these two and the RBAC marker below.
	helpersProfilePinPolicyName    = "kube-agents-helpers-script-paths"
	fleetAuditProfilePinPolicyName = "kube-agents-fleet-audit-shape"

	// The broker's switches for the helper routes, which the chart sets in
	// spec.deployment.env under the helpers pin's guard.
	helperRoutesSaRoleWatchEnv        = "CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES"
	helperRoutesUpgradeReadinessEnv   = "CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES"
	helperRoutesListingNoneEnv        = "CREDENTIAL_PROXY_LISTING_NONE_WATCH_ROUTES"
	helperRoutesEodReportEnv          = "CREDENTIAL_PROXY_EOD_REPORT_ROUTES"
	profilePinAgentProfileResource    = "agentprofiles"
	profilePinPolicyKind              = "ValidatingAdmissionPolicy"
	profilePinBindingKind             = "ValidatingAdmissionPolicyBinding"
	profilePinAgentProfileKind        = "AgentProfile"
	profilePinImageSuffixName         = "imageSuffix"
	profilePinPinnedName              = "pinned"
	profilePinBusAllowedName          = "busAllowed"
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

	// profilePinProbePatchFormat is the merge patch of the pin probe: the
	// resourceVersion read, as in profilePinDryRunPatchFormat, and the
	// probe's fixed spec (profilePinProbe.spec).
	profilePinProbePatchFormat = `{"metadata":{"resourceVersion":%s},"spec":%s}`
	// profilePinHelpersProbeSpec and profilePinFleetAuditProbeSpec are each
	// pin's probe: one tools image. Each pin's policy refuses any spec.tools
	// entry on its profile, whatever else the profile holds
	// (profilePinHelpersToolsRule, and the tools clause of
	// profilePinFleetAuditContentRule), and the CRD's schema and rules admit
	// it on any AgentProfile, so only the policy refuses it. Fixed values:
	// nothing of the profile goes into them.
	profilePinHelpersProbeSpec    = `{"tools":[{"name":"pin-probe","image":"kube-agents.invalid/pin-probe:0"}]}`
	profilePinFleetAuditProbeSpec = `{"tools":[{"name":"pin-probe","image":"kube-agents.invalid/pin-probe:0"}]}`
	// profilePinProbeLabel is the one name the condition gives the probe.
	profilePinProbeLabel = "the pin probe"
	// profilePinPolicyDenialFormat is how the API server begins the message
	// of an update a ValidatingAdmissionPolicy refuses through a binding: the
	// resource, the object's name, then the policy and the binding
	// (k8s.io/apiserver's validating admission policy dispatcher).
	profilePinPolicyDenialFormat = "%s %q is forbidden: ValidatingAdmissionPolicy '%s' with binding '%s' denied request: "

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
	profilePinImageSuffixVariable  = `'^(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?$'`
	profilePinHarnessImageVariable = `has(object.spec.harness) && has(object.spec.harness.image) ? object.spec.harness.image : ''`
	profilePinPersonaImageVariable = `has(object.spec.persona) && has(object.spec.persona.image) ? object.spec.persona.image : ''`
	profilePinHarnessImageRule     = `size(variables.harnessImage) > size(variables.harnessRepository) && variables.harnessImage.startsWith(variables.harnessRepository) && variables.harnessImage.substring(size(variables.harnessRepository)).matches(variables.imageSuffix)`
	profilePinPersonaImageRule     = `size(variables.personaImage) > size(variables.personaRepository) && variables.personaImage.startsWith(variables.personaRepository) && variables.personaImage.substring(size(variables.personaRepository)).matches(variables.imageSuffix)`
	profilePinNameConditionFormat  = `object.metadata.name == '%s'`
	profilePinNamespaceCondition   = `object.metadata.namespace == '%s'`
	profilePinFinalizerCondition   = `request.operation != 'UPDATE' || !has(object.metadata.deletionTimestamp) || has(object.spec) != has(oldObject.spec) || (has(object.spec) && object.spec != oldObject.spec)`

	profilePinHelpersPinnedVariable  = `{'eod-event-watcher-daily-report': '/opt/kube-agents/scripts/helpers/eod_report_generator.py', 'listing-none-watch': '/opt/kube-agents/scripts/helpers/listing_none_watch.py', 'sa-role-watch': '/opt/kube-agents/scripts/helpers/sa_role_watch.py', 'upgrade-readiness-watch': '/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py'}`
	profilePinHelpersScriptsRule     = `!has(object.spec.scripts) || object.spec.scripts.all(s, !(s.name in variables.pinned) || s.path == variables.pinned[s.name])`
	profilePinHelpersScriptsOnlyRule = `has(object.spec.scriptsOnly) && object.spec.scriptsOnly == true`
	profilePinHelpersToolsRule       = `!has(object.spec.tools) || size(object.spec.tools) == 0`
	// The bus pin (#11168): kube-agents.helpersScriptBusAllowed as the chart renders it, and
	// the rule that refuses bus on any other script.
	profilePinHelpersBusAllowedVariable = `[]`
	profilePinHelpersBusRule            = `!has(object.spec.scripts) || object.spec.scripts.all(s, !(has(s.bus) && s.bus) || s.name in variables.busAllowed)`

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
			{profilePinBusAllowedName, profilePinHelpersBusAllowedVariable},
			{profilePinImageSuffixName, profilePinImageSuffixVariable},
			{profilePinHarnessImageName, profilePinHarnessImageVariable},
			{profilePinPersonaImageName, profilePinPersonaImageVariable},
		},
		validations: []string{
			profilePinHelpersScriptsRule,
			profilePinHelpersBusRule,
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
	// The pin probe's outcomes other than a refusal by the pin's policy. They
	// carry no error text: the API server's answer may quote the probe.
	// profilePinProbeAdmitted is the reason where the API server admits the
	// probe: what to do about it, which holds as well for the moment after a
	// new policy is created, before the API server loads it.
	profilePinProbeAdmitted       = "the API server does not enforce the pin's admission policy: if this persists, enable the ValidatingAdmissionPolicy admission plugin, or set the chart's admissionPolicy.enabled=false"
	profilePinProbeRefusedAnother = "a server-side dry-run of " + profilePinProbeLabel + " on the AgentProfile %s is refused, but not by the policy %s"
	profilePinProbeFailed         = "a server-side dry-run of " + profilePinProbeLabel + " on the AgentProfile %s failed"
	profilePinNotAsRendered       = "the %s %s is not as the chart renders it: %s"
	// profilePinNoDocument: the chart's pin document is not on the operator,
	// an operator ahead of its chart. The condition says the operator waits
	// for the chart (profilePinWaitingFormat).
	profilePinNoDocument         = "the chart's profile pin document (" + profilePinsEnv + ") is not set on the operator"
	profilePinMalformedDoc       = "the pin document is malformed: %v"
	profilePinNoEntry            = "no pins configured for profile %s"
	profilePinNoChecks           = "the operator has no pin checks for profile %s"
	profilePinMalformedEntry     = "the pins for profile %s are malformed: %v"
	profilePinEntryWithoutKeys   = "not the {admissionPolicy, images: {harness, persona}} the chart writes"
	profilePinRepositoryDiffers  = "its variable %s is not the one string %q that the pin document (%s) names"
	profilePinProfileDeleting    = "the AgentProfile %s is being deleted"
	profilePinImageOutside       = "images.%s: %q isn't in the repository %q"
	profilePinFailsPinsFormat    = "the AgentProfile %s fails the pins: %s"
	profilePinProfilesUnreadable = "the operator can't read AgentProfiles"
	// profilePinConditionFormat is the condition's text for one pin: the
	// profile, why, and what the operator does meanwhile.
	profilePinConditionFormat = "the admission policy that pins the %s profile is not in force: %s; %s"
	profilePinSuspendedFormat = "its built-in schedule(s) %s are suspended, and no AgentSchedule on it runs"
	profilePinNoneRuns        = "no AgentSchedule on it runs"
	// profilePinWaitingFormat is the condition's one text while the pin
	// document is unset, for every pin it holds back: what the operator
	// does meanwhile, for each.
	profilePinWaitingFormat = profilePinNoDocument + ", so until the chart sets it: %s"
	profilePinWaitingPart   = "on the %s profile, %s"
	// profilePinScheduleRefusedFormat is an AgentSchedule's Accepted
	// message while its profile's pin is expected and not in force.
	profilePinScheduleRefusedFormat = "the admission policy %s that pins the %s AgentProfile is not in force, so no scheduled run or run-now of this schedule runs; the operator looks again every 2 minutes"
	// profilePinScheduleWaitingFormat is that message while the chart's pin
	// document is not set on the operator.
	profilePinScheduleWaitingFormat = profilePinNoDocument + ", so no scheduled run or run-now of this schedule on the %s AgentProfile runs; the operator looks again every 2 minutes"
	profilePinRoutesOff             = "the credential broker's helper routes (sa-role-watch, upgrade-readiness watch, listing-none watch and weekday recap) are off"
	// profilePinNotShipped is why a pin the document says doesn't ship is
	// not in force, where something still asks for it: the helper route
	// switches.
	profilePinNotShipped    = "the chart's pin document says the policy doesn't render on this install"
	profilePinPartSeparator = "; "
	profilePinNameSeparator = ", "
)

// `get` on the two pins' admission policies and bindings, by name: the reads
// of profilePinChecker. No list, watch or write. The dry-run patch of the
// pinned AgentProfile takes the role's existing patch on agentprofiles.
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-helpers-script-paths,verbs=get
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-fleet-audit-shape,verbs=get

// helperRoutesEnv is the broker's helper route switches: the one list the
// broker's and agent-api-auth's strip (withoutHelperRoutes), the fire-time
// refusal and the BuiltinSchedules condition (helperRoutesRequested) read.
// tests/test_chart_profile_pins.py holds it equal to the switches the chart
// renders under the helpers pin's guard.
var helperRoutesEnv = []string{helperRoutesSaRoleWatchEnv, helperRoutesUpgradeReadinessEnv, helperRoutesListingNoneEnv, helperRoutesEodReportEnv}

// profilePin is one profile and the admission policy that pins it.
type profilePin struct {
	// profile is the AgentProfile's name, in the PlatformAgent's namespace.
	profile string
	// policy names the admission policy and its binding.
	policy string
	// policyCopy is the operator's copy of the pin's policy.
	policyCopy profilePinPolicyCopy
	// notExpectedWithoutDocument: with no pin document on the operator the
	// pin is not expected, rather than not in force (profilePinGateFor).
	notExpectedWithoutDocument bool
	// probe is the update the pin's policy refuses on any profile.
	probe profilePinProbe
}

// profilePinProbe is an update a pin's policy refuses on any profile. The
// check sends it as a server-side dry-run on the live profile: refused by
// the policy, by name, the API server enforces the policy; admitted, it does
// not, though the policy and binding are in the cluster.
type profilePinProbe struct {
	// spec is the merge patch's spec: a constant, never derived from the
	// profile or anything a user wrote.
	spec string
	// refusedBy is the validation of the pin's policy copy that refuses spec
	// whatever else the profile holds.
	refusedBy string
}

var (
	helpersProfilePin = profilePin{
		profile: helpersProfileName, policy: helpersProfilePinPolicyName, policyCopy: helpersPinPolicyCopy,
		probe: profilePinProbe{spec: profilePinHelpersProbeSpec, refusedBy: profilePinHelpersToolsRule},
	}
	fleetAuditProfilePin = profilePin{
		profile: fleetAuditProfileName, policy: fleetAuditProfilePinPolicyName, policyCopy: fleetAuditPinPolicyCopy, notExpectedWithoutDocument: true,
		probe: profilePinProbe{spec: profilePinFleetAuditProbeSpec, refusedBy: profilePinFleetAuditContentRule},
	}
)

// scheduleProfilePins are the pins whose built-in rows render suspended
// while the pin is expected and not in force. The helpers profile's
// sa-role-watch row renders by its own rule (pinGateVerdict).
var scheduleProfilePins = []profilePin{fleetAuditProfilePin}

// fireTimeProfilePins are the pins that gate AgentSchedules at fire time:
// while one is expected and not in force, no AgentSchedule whose
// spec.profileRef names its profile runs (scheduleProfilePinRefusal). An
// AgentSchedule on any other profile is never held to the pin document.
var fireTimeProfilePins = []profilePin{fleetAuditProfilePin, helpersProfilePin}

// profilePinGate is what the chart's pin document says of one pin at one
// read: the seam between the document and the in-force check.
type profilePinGate struct {
	// expected: the pin must be in force for the paths it gates. False
	// where the profile's entry says its admission policy does not ship, and
	// for a pin not expected without a document where the document is unset.
	expected bool
	// why the pin is not in force before any read of the cluster, or "": the
	// document unset or malformed, no entry for the profile, an entry that
	// isn't what the chart writes, or a profile with no checks here.
	why string
	// waiting: why is the document unset.
	waiting bool
	// doc is the document, for profilePinVerdict.
	doc map[string]json.RawMessage
	// harness and persona are the entry's image repositories: the trusted
	// source the policy's repository variables are held to.
	harness, persona string
}

// profilePinEntryHead is the part of a profile's entry every pin reads.
type profilePinEntryHead struct {
	AdmissionPolicy *bool `json:"admissionPolicy"`
	Images          struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	} `json:"images"`
}

// profilePinGateFor reads the chart's pin document (readProfilePins) for
// pin. It fails closed: the document malformed, no entry for the profile, an
// entry without admissionPolicy or images, or a profile with no checks
// (profilePinChecks) all read not in force, and so does the document unset,
// for a pin expected without one. An entry whose admissionPolicy is false
// leaves the pin not expected, and so does the document unset, for a pin not
// expected without one (notExpectedWithoutDocument). Keys for other profiles
// are not read.
func profilePinGateFor(pin profilePin) profilePinGate {
	doc, set, err := readProfilePins()
	switch {
	case !set && pin.notExpectedWithoutDocument:
		return profilePinGate{}
	case !set:
		return profilePinGate{expected: true, waiting: true, why: profilePinNoDocument}
	case err != nil:
		return profilePinGate{expected: true, why: fmt.Sprintf(profilePinMalformedDoc, err)}
	}
	entry, ok := doc[pin.profile]
	if !ok || len(entry) == 0 || string(entry) == "null" {
		return profilePinGate{expected: true, why: fmt.Sprintf(profilePinNoEntry, pin.profile)}
	}
	var head profilePinEntryHead
	if err := json.Unmarshal(entry, &head); err != nil {
		return profilePinGate{expected: true, why: fmt.Sprintf(profilePinMalformedEntry, pin.profile, err)}
	}
	if head.AdmissionPolicy == nil || head.Images.Harness == "" || head.Images.Persona == "" {
		return profilePinGate{expected: true, why: fmt.Sprintf(profilePinMalformedEntry, pin.profile, profilePinEntryWithoutKeys)}
	}
	if !*head.AdmissionPolicy {
		return profilePinGate{}
	}
	if _, ok := profilePinChecks[pin.profile]; !ok {
		return profilePinGate{expected: true, why: fmt.Sprintf(profilePinNoChecks, pin.profile)}
	}
	return profilePinGate{expected: true, doc: doc, harness: head.Images.Harness, persona: head.Images.Persona}
}

// fleetAuditPinFailures is the fleet-audit profile's pin check
// (profilePinChecks): its entry's admission policy rendering, and the
// profile's harness and persona images in the entry's repositories, followed
// by a tag, a digest or both (helpersImageInRepository, the policies' own
// rule). It checks the profile as a whole, whatever the row.
func fleetAuditPinFailures(entry json.RawMessage, profile *agentv1alpha1.AgentProfile, _ builtinSchedule) ([]string, error) {
	var head profilePinEntryHead
	if err := json.Unmarshal(entry, &head); err != nil {
		return nil, err
	}
	if head.AdmissionPolicy == nil || head.Images.Harness == "" || head.Images.Persona == "" {
		return nil, errors.New(profilePinEntryWithoutKeys)
	}
	var failed []string
	if !*head.AdmissionPolicy {
		failed = append(failed, "no-admission-policy: the "+fleetAuditProfilePinPolicyName+" admission policy doesn't render on this install")
	}
	if !helpersImageInRepository(profile.Spec.Persona.Image, head.Images.Persona) {
		failed = append(failed, fmt.Sprintf(profilePinImageOutside, "persona", truncateForCondition(profile.Spec.Persona.Image, pinValueCap), head.Images.Persona))
	}
	if !helpersImageInRepository(profile.Spec.Harness.Image, head.Images.Harness) {
		failed = append(failed, fmt.Sprintf(profilePinImageOutside, "harness", truncateForCondition(profile.Spec.Harness.Image, pinValueCap), head.Images.Harness))
	}
	return failed, nil
}

// profilePinRepositoriesDiffer is why the policy's repository variables are
// not each one string literal equal to the repository source (the pin
// document) names, or "".
func profilePinRepositoriesDiffer(policy *admissionregistrationv1.ValidatingAdmissionPolicy, source, harness, persona string) string {
	for _, want := range [][2]string{{profilePinHarnessRepositoryName, harness}, {profilePinPersonaRepositoryName, persona}} {
		got, ok := profilePinStringVariable(policy, want[0])
		if !ok || got != want[1] {
			return fmt.Sprintf(profilePinRepositoryDiffers, want[0], want[1], source)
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
	// notExpected: the pin document says the profile's admission policy does
	// not ship, so nothing waits on the pin; it is not in force either.
	notExpected bool
	// waiting: the pin document is unset (profilePinNoDocument).
	waiting bool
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
	// profiles reads the pinned AgentProfile and sends the dry-run patches
	// on it.
	profiles client.Client
	// fresh reads the pinned AgentProfile again, uncached, where a dry-run
	// met a conflict (nil: profiles).
	fresh client.Reader
	// profilesUnreadable is the role refusing to read AgentProfiles.
	profilesUnreadable bool
}

// profilePinChecker is the reconciler's checker.
func (r *PlatformAgentReconciler) profilePinChecker() profilePinChecker {
	return profilePinChecker{policies: r.a2aReader(), profiles: r.Client, fresh: r.a2aReader(), profilesUnreadable: r.agentProfilesUnreadable}
}

// readProfilePin is the reconciler's reading of the pin for the
// PlatformAgent (profilePinChecker.read).
func (r *PlatformAgentReconciler) readProfilePin(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pin profilePin) profilePinRead {
	return r.profilePinChecker().read(ctx, agent.Namespace, pin)
}

// read reads the inputs of the pin's gate decision and takes it
// (profilePinChecker.decide): the profile's entry in the chart's pin document
// (profilePinGateFor) and, where the entry expects the pin and the role can
// read AgentProfiles, the pinned AgentProfile in namespace. The fire-time
// refusal of an AgentSchedule (scheduleProfilePinRefusal, which a run-now
// takes too), the broker's helper route strip (helpersPinForBroker) and the
// built-in rows' suspension (rowsWithProfilePins) all read the pin here.
func (c profilePinChecker) read(ctx context.Context, namespace string, pin profilePin) profilePinRead {
	gate := profilePinGateFor(pin)
	if !gate.expected || c.profilesUnreadable {
		return c.decide(ctx, namespace, pin, gate, nil, nil)
	}
	var profile agentv1alpha1.AgentProfile
	if err := c.profiles.Get(ctx, client.ObjectKey{Namespace: namespace, Name: pin.profile}, &profile); err != nil {
		return c.decide(ctx, namespace, pin, gate, nil, err)
	}
	return c.decide(ctx, namespace, pin, gate, &profile, nil)
}

// decide is the one gate decision for pin: given the profile's entry in the
// pin document (gate) and the live AgentProfile (profile, or profileErr from
// its read; both nil where the entry doesn't expect the pin or the role can't
// read AgentProfiles), it says whether the pin is in force: the policy and
// binding, read by name with no cache, as the chart renders them, the live
// profile passing its pins in the pin document (profilePinVerdict), the pin
// probe refused by the pin's policy and then a server-side dry-run of a
// merge patch of the resourceVersion read admitted, both on the live
// profile (liveProfileRead). A dry-run that meets a conflict reads the
// profile once more, uncached, and liveProfileRead runs again on that
// reading; a second conflict is not in force. The entry comes first: one
// that says the policy doesn't ship reads not expected, with nothing read.
// Anything else is not in force, with the reason: an object not in the
// cluster, a kind the API server does not serve, a read the role refuses,
// any other failed read, a probe admitted, refused otherwise or failed, and
// a dry-run refused or failed.
func (c profilePinChecker) decide(ctx context.Context, namespace string, pin profilePin, gate profilePinGate, profile *agentv1alpha1.AgentProfile, profileErr error) profilePinRead {
	switch {
	case !gate.expected:
		return profilePinRead{notExpected: true}
	case gate.why != "":
		// A pinned profile not in the cluster is nothing to say, as below;
		// any other reading of it leaves the pin document's failure.
		read := profilePinRead{checked: true, notInForce: gate.why, waiting: gate.waiting}
		if !c.profilesUnreadable && apierrors.IsNotFound(profileErr) {
			read.noProfile = true
		}
		return read
	}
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
	// The pin document is the trusted source of the repositories: the
	// policy's variables and the live profile are both held to it.
	if why := profilePinRepositoriesDiffer(&policy, profilePinsEnv, gate.harness, gate.persona); why != "" {
		return profilePinNotInForce(fmt.Sprintf(profilePinNotAsRendered, profilePinPolicyKind, pin.policy, why))
	}
	if c.profilesUnreadable {
		return profilePinNotInForce(profilePinProfilesUnreadable)
	}
	switch {
	case profileErr != nil:
		return profilePinProfileReadFailed(pin, profileErr)
	case profile == nil:
		// No read was made, which read only skips where the entry doesn't
		// expect the pin or the role can't read AgentProfiles.
		return profilePinNotInForce(profilePinProfilesUnreadable)
	}
	read, stale := c.liveProfileRead(ctx, pin, gate, profile)
	if !stale {
		return read
	}
	// The profile changed since it was read, or the read came from a cache
	// behind the API server: read it once more from the API server and check
	// that reading.
	fresh := c.fresh
	if fresh == nil {
		fresh = c.profiles
	}
	var live agentv1alpha1.AgentProfile
	if err := fresh.Get(ctx, client.ObjectKeyFromObject(profile), &live); err != nil {
		return profilePinProfileReadFailed(pin, err)
	}
	read, _ = c.liveProfileRead(ctx, pin, gate, &live)
	return read
}

// profilePinProfileReadFailed is the reading of a pin whose AgentProfile read
// failed with err.
func profilePinProfileReadFailed(pin profilePin, err error) profilePinRead {
	switch {
	case apierrors.IsNotFound(err):
		return profilePinRead{checked: true, noProfile: true, notInForce: fmt.Sprintf(profilePinNotInClusterFormat, profilePinAgentProfileKind, pin.profile)}
	case apierrors.IsForbidden(err), apimeta.IsNoMatchError(err):
		return profilePinNotInForce(profilePinProfilesUnreadable)
	}
	return profilePinNotInForce(fmt.Sprintf(profilePinReadFailedFormat, profilePinAgentProfileKind, pin.profile, err))
}

// liveProfileRead is the reading of pin from the live profile, as read: not
// being deleted, passing its pins in the pin document (profilePinVerdict),
// the pin probe refused by the pin's policy, and then the empty dry-run
// admitted. The probe goes first: once the API server refuses it by the
// policy, the policy is in its admission cache, so the empty dry-run after
// it is held to the policy. stale: a dry-run met a conflict, so the reading
// is of a profile that is no longer the stored one.
func (c profilePinChecker) liveProfileRead(ctx context.Context, pin profilePin, gate profilePinGate, profile *agentv1alpha1.AgentProfile) (profilePinRead, bool) {
	if profile.DeletionTimestamp != nil {
		// Only a profile that is gone counts as absent: one held by a
		// finalizer is still there, and not in force.
		return profilePinNotInForce(fmt.Sprintf(profilePinProfileDeleting, pin.profile)), false
	}
	if pass, failed := profilePinVerdict(gate.doc, profile); !pass {
		return profilePinNotInForce(fmt.Sprintf(profilePinFailsPinsFormat, profile.Name, strings.Join(failed, profilePinPartSeparator))), false
	}
	if why, stale := c.probeNotRefused(ctx, pin, profile); why != "" {
		return profilePinNotInForce(why), stale
	}
	if why, stale := c.dryRunRefused(ctx, profile); why != "" {
		return profilePinNotInForce(why), stale
	}
	return profilePinRead{checked: true}, false
}

// profilePinDryRunPatch is profilePinDryRunPatchFormat for the
// resourceVersion read.
func profilePinDryRunPatch(resourceVersion string) []byte {
	rv, _ := json.Marshal(resourceVersion)
	return fmt.Appendf(nil, profilePinDryRunPatchFormat, rv)
}

// profilePinProbePatch is profilePinProbePatchFormat for probe and the
// resourceVersion read.
func profilePinProbePatch(probe profilePinProbe, resourceVersion string) []byte {
	rv, _ := json.Marshal(resourceVersion)
	return fmt.Appendf(nil, profilePinProbePatchFormat, rv, probe.spec)
}

// sendDryRun sends patch, a merge patch, as a server-side dry-run on the live
// profile.
func (c profilePinChecker) sendDryRun(ctx context.Context, profile *agentv1alpha1.AgentProfile, patch []byte) error {
	target := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Namespace: profile.Namespace, Name: profile.Name}}
	return c.profiles.Patch(ctx, target, client.RawPatch(types.MergePatchType, patch), client.DryRunAll)
}

// dryRunRefused sends a server-side dry-run of profilePinDryRunPatch, at the
// resourceVersion read, on the live profile and is why it was not admitted,
// or "". The API server runs the profile's admission policies on it as on
// any update, so a stored profile the policy would refuse (written while the
// policy was absent) is refused here
// (TestAnEmptyDryRunPatchOfAProfileIsHeldToItsPinEnvtest), and one changed
// since the read is refused with a conflict (stale): what the check read is
// not what is stored.
func (c profilePinChecker) dryRunRefused(ctx context.Context, profile *agentv1alpha1.AgentProfile) (string, bool) {
	err := c.sendDryRun(ctx, profile, profilePinDryRunPatch(profile.ResourceVersion))
	switch {
	case err == nil:
		return "", false
	case apierrors.IsConflict(err):
		return fmt.Sprintf(profilePinDryRunStale, profile.Name), true
	case apierrors.IsForbidden(err), apierrors.IsInvalid(err):
		return fmt.Sprintf(profilePinDryRunRefused, profile.Name, err), false
	}
	return fmt.Sprintf(profilePinDryRunFailed, profile.Name, err), false
}

// profilePinProbeOutcome is what the API server answered the pin probe. The
// zero value is a failure.
type profilePinProbeOutcome int

const (
	profilePinProbeFailedOutcome profilePinProbeOutcome = iota
	profilePinProbeAdmittedOutcome
	profilePinProbeRefusedElsewhereOutcome
	profilePinProbeConflictOutcome
	profilePinProbeRefusedByPolicyOutcome
)

// profilePinProbeOutcomeOf classifies the API server's answer err to the pin
// probe on the AgentProfile profile, for the pin whose policy and binding
// are both named policy. Refused by the policy only where err is Forbidden,
// about that AgentProfile, and its message is the API server's refusal by
// that policy through that binding (profilePinPolicyDenialFormat): a
// refusal by another policy or by a webhook, which words its message after
// its own name, is refused elsewhere.
func profilePinProbeOutcomeOf(err error, profile, policy string) profilePinProbeOutcome {
	switch {
	case err == nil:
		return profilePinProbeAdmittedOutcome
	case apierrors.IsConflict(err):
		return profilePinProbeConflictOutcome
	case profilePinRefusedByPolicy(err, profile, policy):
		return profilePinProbeRefusedByPolicyOutcome
	case apierrors.IsForbidden(err), apierrors.IsInvalid(err):
		return profilePinProbeRefusedElsewhereOutcome
	}
	return profilePinProbeFailedOutcome
}

// profilePinRefusedByPolicy reports whether err is the API server's refusal
// of an update of the AgentProfile profile by the ValidatingAdmissionPolicy
// policy through its binding of the same name, read from the error's status.
func profilePinRefusedByPolicy(err error, profile, policy string) bool {
	var status apierrors.APIStatus
	if !errors.As(err, &status) {
		return false
	}
	s := status.Status()
	resource := schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}
	if s.Reason != metav1.StatusReasonForbidden || s.Details == nil ||
		s.Details.Group != resource.Group || s.Details.Kind != resource.Resource || s.Details.Name != profile {
		return false
	}
	return strings.HasPrefix(s.Message, fmt.Sprintf(profilePinPolicyDenialFormat, resource.String(), profile, policy, policy))
}

// probeNotRefused sends pin's probe (profilePinProbePatch), as a server-side
// dry-run at the resourceVersion read, on the live profile, and is why the
// pin is not in force by the answer, or "" where the pin's policy refused
// it. stale: the answer was a conflict. The reasons name the probe by
// profilePinProbeLabel alone.
func (c profilePinChecker) probeNotRefused(ctx context.Context, pin profilePin, profile *agentv1alpha1.AgentProfile) (string, bool) {
	err := c.sendDryRun(ctx, profile, profilePinProbePatch(pin.probe, profile.ResourceVersion))
	switch profilePinProbeOutcomeOf(err, profile.Name, pin.policy) {
	case profilePinProbeRefusedByPolicyOutcome:
		return "", false
	case profilePinProbeAdmittedOutcome:
		return profilePinProbeAdmitted, false
	case profilePinProbeRefusedElsewhereOutcome:
		return fmt.Sprintf(profilePinProbeRefusedAnother, profile.Name, pin.policy), false
	case profilePinProbeConflictOutcome:
		return fmt.Sprintf(profilePinDryRunStale, profile.Name), true
	}
	return fmt.Sprintf(profilePinProbeFailed, profile.Name), false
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
// switch, and the zero reading, not in force, otherwise. Where the pin
// document says the helpers policy does not ship, the reading is not
// expected, which is not in force: the switches stay off, as the chart sets
// them only where the policy ships.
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
	// waiting is, while the pin document is unset, what the operator does
	// meanwhile on each pin's profile: one text in the condition
	// (profilePinWaitingFormat).
	waiting []string
	// recheck: a pin the pass read is one it looks at again in
	// profilePinRetry, in force or not.
	recheck bool
}

// any reports whether there is anything to say.
func (p profilePinProblems) any() bool {
	return len(p.parts) > 0 || len(p.waiting) > 0
}

// add adds what the condition says of pin, read not in force, with what the
// operator does meanwhile.
func (p profilePinProblems) add(pin profilePin, read profilePinRead, what string) profilePinProblems {
	if read.waiting {
		p.waiting = append(p.waiting, fmt.Sprintf(profilePinWaitingPart, pin.profile, what))
		return p
	}
	p.parts = append(p.parts, fmt.Sprintf(profilePinConditionFormat, pin.profile, read.notInForce, what))
	return p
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
	if !helperRoutesRequested(agent) {
		return p
	}
	if read.notExpected {
		read = profilePinRead{checked: true, notInForce: profilePinNotShipped}
	}
	if read.reportable() {
		return p.add(helpersProfilePin, read, profilePinRoutesOff)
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
	parts := p.parts
	if len(p.waiting) > 0 {
		parts = append(slices.Clone(parts), fmt.Sprintf(profilePinWaitingFormat, strings.Join(p.waiting, profilePinPartSeparator)))
	}
	message := strings.Join(parts, profilePinPartSeparator)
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
// profile's pin is expected (profilePinGateFor) and not in force, and what
// the condition says about them. Each expected pin is read, whether or not a
// row runs on its profile, and rechecked. rows is not changed.
func (r *PlatformAgentReconciler) rowsWithProfilePins(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) ([]builtinSchedule, profilePinProblems) {
	var problems profilePinProblems
	out := slices.Clone(rows)
	for _, pin := range scheduleProfilePins {
		read := r.readProfilePin(ctx, agent, pin)
		if read.notExpected {
			continue
		}
		problems.recheck = true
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
		problems = problems.add(pin, read, what)
	}
	return out, problems
}

// scheduleProfilePinRefusal is why sched may not run at this pass, or "":
// its spec.profileRef names a pinned profile whose pin is expected
// (profilePinGateFor) and not in force. A schedule on the helpers profile is
// refused too while the helper route switches are requested and the
// document says the helpers policy doesn't ship. A schedule on any other
// profile is refused nothing here and the pin document is not read for it. A profile not
// in the cluster is no refusal here: the schedule's own checks refuse it for
// that.
func scheduleProfilePinRefusal(ctx context.Context, checker profilePinChecker, agent *agentv1alpha1.PlatformAgent, sched *agentv1alpha1.AgentSchedule) string {
	for _, pin := range fireTimeProfilePins {
		if sched.Spec.ProfileRef.Name != pin.profile {
			continue
		}
		read := checker.read(ctx, agent.Namespace, pin)
		switch {
		case read.notExpected && pin.profile == helpersProfileName && helperRoutesRequested(agent):
		case read.notExpected, read.inForce(), read.noProfile:
			continue
		case read.waiting:
			return fmt.Sprintf(profilePinScheduleWaitingFormat, pin.profile)
		}
		return fmt.Sprintf(profilePinScheduleRefusedFormat, pin.policy, pin.profile)
	}
	return ""
}

// The FleetAuditNotGated condition: informational, never a failure. It is
// True while the chart's pin document is not set on the operator and the
// fleet-audit AgentProfile is in the PlatformAgent's namespace: the profile's
// pin is then not expected (profilePinGateFor), so its AgentSchedules run as
// they would without its admission policy.
const (
	fleetAuditNotGatedConditionType = "FleetAuditNotGated"
	fleetAuditNotGatedReason        = "NoPinDocument"
	fleetAuditNotGatedMessage       = profilePinNoDocument + ", so the AgentSchedules on the fleet-audit profile are not gated by its admission policy and run as they would without it"
)

// fleetAuditNotGatedCondition is the FleetAuditNotGated condition to write,
// nil for none: none while the pin document is set, the role can't read
// AgentProfiles, or the fleet-audit profile is not in the namespace. A read
// of the profile that fails otherwise keeps the condition as it stands.
func (r *PlatformAgentReconciler) fleetAuditNotGatedCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
	if _, set, _ := readProfilePins(); set || r.agentProfilesUnreadable {
		return nil
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: fleetAuditProfileName}, &profile)
	switch {
	case apierrors.IsNotFound(err):
		return nil
	case err != nil:
		existing := apimeta.FindStatusCondition(agent.Status.Conditions, fleetAuditNotGatedConditionType)
		if existing == nil {
			return nil
		}
		kept := *existing
		return &kept
	}
	return &metav1.Condition{
		Type:               fleetAuditNotGatedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             fleetAuditNotGatedReason,
		Message:            fleetAuditNotGatedMessage,
		ObservedGeneration: agent.Generation,
	}
}

// fleetAuditNotGatedConditionCurrent reports whether the agent already
// carries want (nil: none).
func fleetAuditNotGatedConditionCurrent(agent *agentv1alpha1.PlatformAgent, want *metav1.Condition) bool {
	existing := apimeta.FindStatusCondition(agent.Status.Conditions, fleetAuditNotGatedConditionType)
	if want == nil {
		return existing == nil
	}
	return existing != nil && existing.Status == want.Status && existing.Reason == want.Reason &&
		existing.Message == want.Message && existing.ObservedGeneration == want.ObservedGeneration
}

// setFleetAuditNotGatedCondition writes want, or removes the condition for
// nil.
func setFleetAuditNotGatedCondition(agent *agentv1alpha1.PlatformAgent, want *metav1.Condition, now metav1.Time) {
	if want == nil {
		apimeta.RemoveStatusCondition(&agent.Status.Conditions, fleetAuditNotGatedConditionType)
		return
	}
	condition := *want
	condition.LastTransitionTime = now
	apimeta.SetStatusCondition(&agent.Status.Conditions, condition)
}

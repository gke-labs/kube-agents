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
	"regexp"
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
//   - the built-in schedules on the fleet-audit profile: while the chart says
//     the policy that pins that profile ships (a reserved entry of
//     spec.deployment.env) and the policy is not in force, each such row is
//     rendered suspended. Where the chart says it does not ship, the rows
//     render as they would without the policy.
//
// In force, for a profile's pin: the policy and its binding are in the
// cluster; the binding names the policy, denies, takes no params and narrows
// nothing; the policy fails closed, matches every create and update of an
// AgentProfile in the PlatformAgent's namespace, carries the match conditions,
// the image variables and the two image rules the chart renders
// (profilePin*Rule and the rest below, which
// tests/test_chart_profile_pins.py holds equal to the render); and the
// profile's live harness and persona images are in the repositories the policy
// names. The operator reads the policy and the binding by name with no cache,
// at each pass that needs them, and looks again after profilePinRetry while
// they are not in force: nothing watches the two, and Helm may apply them
// after the operator rolls.
const (
	// The policy and binding name of each pin. One place: a later change of
	// the names changes these two and the RBAC marker below.
	helpersProfilePinPolicyName    = "kube-agents-helpers-script-paths"
	fleetAuditProfilePinPolicyName = "kube-agents-fleet-audit-shape"

	// The chart's entries in spec.deployment.env that say the pin of a
	// profile ships with the release: set to profilePinExpectedValue under
	// the guard the policy renders under, and no value may name them
	// (charts/kube-agents/templates/platform-agent-cr.yaml).
	helpersProfilePinExpectedEnv    = "KUBEAGENTS_HELPERS_PROFILE_PIN_EXPECTED"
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
	profilePinHarnessRepositoryName   = "harnessRepository"
	profilePinPersonaRepositoryName   = "personaRepository"
	profilePinImageSuffixName         = "imageSuffix"
	profilePinHarnessImageName        = "harnessImage"
	profilePinPersonaImageName        = "personaImage"
	profilePinNameConditionNameFormat = "is-the-%s-profile"
	profilePinNamespaceConditionName  = "is-this-releases-namespace"
	profilePinFinalizerConditionName  = "is-not-a-finalizer-removal"

	// profilePinRetry is how soon a pass looks again while a pin the pass
	// needs is not in force.
	profilePinRetry = 2 * time.Minute

	// builtinSchedulesReasonProfilePinNotInForce: the admission policy that
	// pins a profile is not in force, so the built-in schedules on the
	// fleet-audit profile are suspended or the broker's helper routes are off.
	builtinSchedulesReasonProfilePinNotInForce = "ProfilePinNotInForce"
)

// The chart's rendering of the parts of each pin that the operator holds,
// with whitespace runs folded to one space (normalizeCEL). Raw strings on one
// line each: tests/test_chart_profile_pins.py reads them from this file.
const (
	profilePinImageSuffix            = `^(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[a-f0-9]{64})?$`
	profilePinHarnessImageVariable   = `has(object.spec.harness) && has(object.spec.harness.image) ? object.spec.harness.image : ''`
	profilePinPersonaImageVariable   = `has(object.spec.persona) && has(object.spec.persona.image) ? object.spec.persona.image : ''`
	profilePinHarnessImageRule       = `size(variables.harnessImage) > size(variables.harnessRepository) && variables.harnessImage.startsWith(variables.harnessRepository) && variables.harnessImage.substring(size(variables.harnessRepository)).matches(variables.imageSuffix)`
	profilePinPersonaImageRule       = `size(variables.personaImage) > size(variables.personaRepository) && variables.personaImage.startsWith(variables.personaRepository) && variables.personaImage.substring(size(variables.personaRepository)).matches(variables.imageSuffix)`
	profilePinNameConditionFormat    = `object.metadata.name == '%s'`
	profilePinNamespaceCondition     = `object.metadata.namespace == '%s'`
	profilePinFinalizerCondition     = `request.operation != 'UPDATE' || !has(object.metadata.deletionTimestamp) || has(object.spec) != has(oldObject.spec) || (has(object.spec) && object.spec != oldObject.spec)`
	profilePinCELStringLiteralFormat = `'%s'`
)

// Why a pin is not in force, as the condition's message gives it.
const (
	profilePinNotInClusterFormat = "the %s %s is not in the cluster"
	profilePinNoGetGrantFormat   = "the operator can't read the %s %s (its role lacks the get grant)"
	profilePinReadFailedFormat   = "read the %s %s: %w"
	profilePinNotAsRendered      = "the %s %s is not as the chart renders it: %s"
	profilePinImageOutsideFormat = "the %s image %q of the AgentProfile %s is outside the repository %q that the policy names"
	profilePinRepositoryFormat   = "its variable %s is not one string"
	profilePinProfilesUnreadable = "the operator can't read AgentProfiles"
	// profilePinConditionFormat is the condition's text for one pin: the
	// profile, why, and what the operator does meanwhile.
	profilePinConditionFormat = "the admission policy that pins the %s profile is not in force: %s; %s"
	profilePinSuspendedFormat = "its built-in schedule(s) %s are suspended"
	profilePinRoutesOff       = "the credential broker's sa-role-watch and upgrade-readiness watch routes are off"
	profilePinPartSeparator   = "; "
	profilePinNameSeparator   = ", "
	harnessImageField         = "harness"
	personaImageField         = "persona"
)

// `get` on the two pins' admission policies and bindings, by name: the reads
// of readProfilePin. No list, watch or write.
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-helpers-script-paths,verbs=get
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-fleet-audit-shape,verbs=get

// profilePinImageSuffixPattern is profilePinImageSuffix compiled: CEL's
// matches() and Go's regexp both take RE2.
var profilePinImageSuffixPattern = regexp.MustCompile(profilePinImageSuffix)

// helperRoutesEnv is the broker's helper route switches.
var helperRoutesEnv = []string{helperRoutesSaRoleWatchEnv, helperRoutesUpgradeReadinessEnv}

// profilePin is one profile and the admission policy that pins it.
type profilePin struct {
	// profile is the AgentProfile's name, in the PlatformAgent's namespace.
	profile string
	// policy names the admission policy and its binding.
	policy string
	// expectedEnv is the chart's entry of spec.deployment.env that says the
	// policy ships with the release.
	expectedEnv string
}

var (
	helpersProfilePin    = profilePin{profile: helpersProfileName, policy: helpersProfilePinPolicyName, expectedEnv: helpersProfilePinExpectedEnv}
	fleetAuditProfilePin = profilePin{profile: fleetAuditProfileName, policy: fleetAuditProfilePinPolicyName, expectedEnv: fleetAuditProfilePinExpectedEnv}
)

// scheduleProfilePins are the pins that gate built-in schedules: a row on
// one of these profiles is rendered suspended while its pin is expected and
// not in force.
var scheduleProfilePins = []profilePin{fleetAuditProfilePin}

// profilePinExpectedEnvNames are the chart's entries that say a pin ships.
var profilePinExpectedEnvNames = []string{helpersProfilePinExpectedEnv, fleetAuditProfilePinExpectedEnv}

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

// profilePinExpected reports whether the chart says the pin ships with the
// release: spec.deployment.env carries the pin's entry, set to
// profilePinExpectedValue.
func profilePinExpected(agent *agentv1alpha1.PlatformAgent, pin profilePin) bool {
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

// readProfilePin reads the pin's policy and binding by name, with no cache,
// and the pinned AgentProfile, and says whether the pin is in force for the
// PlatformAgent. Not in the cluster, a kind the API server does not serve, a
// read the role refuses and a policy or binding that is not as the chart
// renders it are not in force. Any other failed read says nothing either way
// and comes back as err.
func (r *PlatformAgentReconciler) readProfilePin(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pin profilePin) (profilePinRead, error) {
	reader := r.a2aReader()
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if read, err := profilePinGet(ctx, reader, profilePinPolicyKind, pin.policy, &policy); read != nil || err != nil {
		return profilePinValue(read), err
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if read, err := profilePinGet(ctx, reader, profilePinBindingKind, pin.policy, &binding); read != nil || err != nil {
		return profilePinValue(read), err
	}
	if why := profilePinPolicyLoosened(&policy, pin, agent.Namespace); why != "" {
		return profilePinRead{checked: true, notInForce: fmt.Sprintf(profilePinNotAsRendered, profilePinPolicyKind, pin.policy, why)}, nil
	}
	if why := profilePinBindingLoosened(&binding, pin, agent.Namespace); why != "" {
		return profilePinRead{checked: true, notInForce: fmt.Sprintf(profilePinNotAsRendered, profilePinBindingKind, pin.policy, why)}, nil
	}
	if r.agentProfilesUnreadable {
		return profilePinRead{checked: true, notInForce: profilePinProfilesUnreadable}, nil
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: pin.profile}, &profile)
	switch {
	case err == nil:
	case apierrors.IsNotFound(err):
		return profilePinRead{checked: true, noProfile: true, notInForce: fmt.Sprintf(profilePinNotInClusterFormat, profilePinAgentProfileKind, pin.profile)}, nil
	case apierrors.IsForbidden(err), apimeta.IsNoMatchError(err):
		return profilePinRead{checked: true, notInForce: profilePinProfilesUnreadable}, nil
	default:
		return profilePinRead{}, fmt.Errorf(profilePinReadFailedFormat, profilePinAgentProfileKind, pin.profile, err)
	}
	if why := profilePinImagesOutside(&policy, &profile); why != "" {
		return profilePinRead{checked: true, notInForce: why}, nil
	}
	return profilePinRead{checked: true}, nil
}

// profilePinGet reads one object of a pin by name. It returns the reading
// for an object that is not in the cluster or that the role can't read, an
// error for any other failed read, and neither for a read that worked.
func profilePinGet(ctx context.Context, reader client.Reader, kind, name string, obj client.Object) (*profilePinRead, error) {
	err := reader.Get(ctx, types.NamespacedName{Name: name}, obj)
	switch {
	case err == nil:
		return nil, nil
	case apierrors.IsNotFound(err), apimeta.IsNoMatchError(err):
		// An API server that does not serve the kind (Kubernetes 1.29,
		// where the chart renders no policy) has no such object.
		return &profilePinRead{checked: true, notInForce: fmt.Sprintf(profilePinNotInClusterFormat, kind, name)}, nil
	case apierrors.IsForbidden(err):
		return &profilePinRead{checked: true, notInForce: fmt.Sprintf(profilePinNoGetGrantFormat, kind, name)}, nil
	}
	return nil, fmt.Errorf(profilePinReadFailedFormat, kind, name, err)
}

// profilePinValue is read, or the zero reading for nil.
func profilePinValue(read *profilePinRead) profilePinRead {
	if read == nil {
		return profilePinRead{}
	}
	return *read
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

// profilePinHeldVariables is each variable of the pin's policy whose
// expression the operator holds to the chart's.
var profilePinHeldVariables = [][2]string{
	{profilePinImageSuffixName, fmt.Sprintf(profilePinCELStringLiteralFormat, profilePinImageSuffix)},
	{profilePinHarnessImageName, profilePinHarnessImageVariable},
	{profilePinPersonaImageName, profilePinPersonaImageVariable},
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
	variables := map[string]string{}
	for _, v := range ps.Variables {
		variables[v.Name] = v.Expression
	}
	for _, held := range profilePinHeldVariables {
		if expr, ok := variables[held[0]]; !ok || normalizeCEL(expr) != normalizeCEL(held[1]) {
			return fmt.Sprintf("its variable %s differs", held[0])
		}
	}
	for _, rule := range []string{profilePinHarnessImageRule, profilePinPersonaImageRule} {
		if !slices.ContainsFunc(ps.Validations, func(v admissionregistrationv1.Validation) bool {
			return normalizeCEL(v.Expression) == normalizeCEL(rule)
		}) {
			return "it lacks an image rule"
		}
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

// profilePinRepository is the string that the policy's variable name holds:
// the chart renders it as a JSON string literal, which CEL reads as the same
// string.
func profilePinRepository(policy *admissionregistrationv1.ValidatingAdmissionPolicy, name string) (string, bool) {
	for _, v := range policy.Spec.Variables {
		if v.Name != name {
			continue
		}
		var repository string
		if err := json.Unmarshal([]byte(strings.TrimSpace(v.Expression)), &repository); err != nil || repository == "" {
			return "", false
		}
		return repository, true
	}
	return "", false
}

// inPinnedRepository is the policy's image rule: image is repository
// followed by a tag, a sha256 digest, or a tag and then a digest.
func inPinnedRepository(image, repository string) bool {
	return len(image) > len(repository) && strings.HasPrefix(image, repository) &&
		profilePinImageSuffixPattern.MatchString(image[len(repository):])
}

// profilePinImagesOutside is why profile's live harness or persona image is
// outside the repository the policy names for it, or "".
func profilePinImagesOutside(policy *admissionregistrationv1.ValidatingAdmissionPolicy, profile *agentv1alpha1.AgentProfile) string {
	for _, image := range []struct{ field, variable, value string }{
		{harnessImageField, profilePinHarnessRepositoryName, profile.Spec.Harness.Image},
		{personaImageField, profilePinPersonaRepositoryName, profile.Spec.Persona.Image},
	} {
		repository, ok := profilePinRepository(policy, image.variable)
		if !ok {
			return fmt.Sprintf(profilePinNotAsRendered, profilePinPolicyKind, policy.Name, fmt.Sprintf(profilePinRepositoryFormat, image.variable))
		}
		if !inPinnedRepository(image.value, repository) {
			return fmt.Sprintf(profilePinImageOutsideFormat, image.field, image.value, profile.Name, repository)
		}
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
// switch, and the zero reading otherwise.
func (r *PlatformAgentReconciler) helpersPinForBroker(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (profilePinRead, error) {
	if !helperRoutesRequested(agent) {
		return profilePinRead{}, nil
	}
	return r.readProfilePin(ctx, agent, helpersProfilePin)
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
}

// any reports whether there is anything to say.
func (p profilePinProblems) any() bool {
	return len(p.parts) > 0
}

// requeue is how soon the pass looks again for the pins: profilePinRetry
// while one is not in force, zero otherwise.
func (p profilePinProblems) requeue() time.Duration {
	if p.any() {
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
// the condition says about them. A pin is read only when it is expected and a
// row runs on its profile. rows is not changed.
func (r *PlatformAgentReconciler) rowsWithProfilePins(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) ([]builtinSchedule, profilePinProblems, error) {
	var problems profilePinProblems
	out := slices.Clone(rows)
	for _, pin := range scheduleProfilePins {
		if !profilePinExpected(agent, pin) {
			continue
		}
		var on []int
		for i, row := range out {
			if row.Spec.ProfileRef.Name == pin.profile {
				on = append(on, i)
			}
		}
		if len(on) == 0 {
			continue
		}
		read, err := r.readProfilePin(ctx, agent, pin)
		if err != nil {
			return nil, profilePinProblems{}, err
		}
		if read.inForce() {
			continue
		}
		names := make([]string, 0, len(on))
		for _, i := range on {
			out[i].PinNotInForce = true
			names = append(names, out[i].Name)
		}
		p := fmt.Sprintf(profilePinConditionFormat, pin.profile, read.notInForce, fmt.Sprintf(profilePinSuspendedFormat, strings.Join(names, profilePinNameSeparator)))
		problems.parts = append(problems.parts, p)
	}
	return out, problems, nil
}

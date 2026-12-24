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
	"fmt"
	"os"
	"slices"
	"strings"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	authenticationv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// creatorPolicyRetry is how soon a user schedule waiting on the creator
// policy is reconciled again: nothing watches the policy, and Helm may apply
// it after the operator rolls.
const creatorPolicyRetry = 2 * time.Minute

// agentScheduleResource is the AgentSchedule's resource name, as an
// admission rule names it.
const agentScheduleResource = "agentschedules"

// agentScheduleCreatorPolicyName names the creator admission policy and its
// binding (config/admission/agentschedule-creator-policy.yaml).
const agentScheduleCreatorPolicyName = "kube-agents-agentschedule-creator"

// AgentScheduleCreatorPolicyEnvVar is the chart's signal that it rendered the
// creator policy (kube-agents.agentScheduleCreatorPolicyEnabled). Absent, as
// on the kustomize path or with admissionPolicy.enabled=false, no user schedule
// is admitted.
const AgentScheduleCreatorPolicyEnvVar = "A2A_AGENTSCHEDULE_CREATOR_POLICY"

// agentScheduleCreatorPolicyValidations are the policy's three rules
// without a param, as the release before #9233's second step shipped them:
// the operator still reads that shape as in place (creatorPolicyLoosened), so
// a chart rolled back beside this operator admits as before. The shipped file
// carries agentScheduleCreatorPolicyRunnerValidations instead
// (agentschedule_creator_policy_test.go holds it and the operator equal). A
// policy whose rules differ in any way is not in place: a loosened rule could
// let anyone name a creator.
var agentScheduleCreatorPolicyValidations = []string{
	"variables.creatorKeys.all(k, !(k in variables.newAnnotations) ||\n  (k in variables.oldAnnotations && variables.newAnnotations[k] == variables.oldAnnotations[k]))",
	"!variables.specChanged || variables.creatorKeys.all(k, !(k in variables.newAnnotations))",
	// A user schedule's run-now is held to the operator and admins (#5624):
	// it fires the schedule at its creator's tier.
	"'system:masters' in request.userInfo.groups ||\n" +
		"!variables.creatorKeys.exists(k, k in variables.newAnnotations || k in variables.oldAnnotations) ||\n" +
		"!('" + agentv1alpha1.AgentScheduleRunNowAnnotation + "' in variables.newAnnotations) ||\n" +
		"('" + agentv1alpha1.AgentScheduleRunNowAnnotation + "' in variables.oldAnnotations &&\n" +
		"  variables.newAnnotations['" + agentv1alpha1.AgentScheduleRunNowAnnotation + "'] == variables.oldAnnotations['" + agentv1alpha1.AgentScheduleRunNowAnnotation + "'])",
}

// agentScheduleCreatorPolicyRunnerIs is the condition every runner
// alternative starts with: the writer is a username the namespace's
// ScheduleRunners lists (#9233), which the operator writes from the
// namespace's PlatformAgents and is its only writer: the A2A gateway, which
// verifies the requester's credential before it writes (#4685). With no param
// (a namespace with no PlatformAgent) params is null and every alternative is
// false; the binding's parameterNotFoundAction Deny refuses such a
// namespace's matched writes before the rules run.
const agentScheduleCreatorPolicyRunnerIs = "params != null && has(params.spec.usernames) && request.userInfo.username in params.spec.usernames"

// agentScheduleCreatorPolicyCreatorAlternative is rule 1's runner
// alternative: a listed gateway may set the creator and its provenance on
// CREATE, the schedule tool's confirmed create. Admission bounds who may
// stamp a creator; which stamps count stays the reconciler's: a provenance
// that isn't the live policy's uid reads NeedsAdoption (creatorWrittenUnder),
// and a creator not in the gateway's form reads NeedsAdoption too
// (hasUserScheduleCreator). A VAP can't name its own uid, so the policy
// doesn't compare it. On UPDATE the gateway gets nothing here: rule 1 holds it
// as it holds anyone.
const agentScheduleCreatorPolicyCreatorAlternative = "(" + agentScheduleCreatorPolicyRunnerIs + " &&\n" +
	"  request.operation == 'CREATE')"

// agentScheduleCreatorPolicySpecAlternative is rule 2's runner alternative:
// a listed gateway may change a creator's schedule's spec (the schedule
// tool's confirmed update) while every creator key stays exactly as it was,
// so it can never move a schedule to another person, claim one, or move its
// provenance.
const agentScheduleCreatorPolicySpecAlternative = "(" + agentScheduleCreatorPolicyRunnerIs + " &&\n" +
	"  request.operation == 'UPDATE' &&\n" +
	"  variables.creatorKeys.all(k, k in variables.newAnnotations && k in variables.oldAnnotations &&\n" +
	"    variables.newAnnotations[k] == variables.oldAnnotations[k]))"

// agentScheduleCreatorPolicyRunnerAlternative is rule 3's runner
// alternative: a listed gateway (relaying a person's own run) may set a
// creator's schedule's run-now, by an update that changes nothing else: no
// spec field (spec.suspend aside, which anyone may change), no label, no
// other annotation. Unchanged from #9233's first step, whose operator checks
// for it.
const agentScheduleCreatorPolicyRunnerAlternative = "(" + agentScheduleCreatorPolicyRunnerIs + " &&\n" +
	"  request.operation == 'UPDATE' && !variables.specChanged &&\n" +
	"  (has(object.metadata.labels) ? object.metadata.labels : {}) == (has(oldObject.metadata.labels) ? oldObject.metadata.labels : {}) &&\n" +
	"  variables.newAnnotations.all(k, k == '" + agentv1alpha1.AgentScheduleRunNowAnnotation + "' ||\n" +
	"    (k in variables.oldAnnotations && variables.newAnnotations[k] == variables.oldAnnotations[k])) &&\n" +
	"  variables.oldAnnotations.all(k, k == '" + agentv1alpha1.AgentScheduleRunNowAnnotation + "' || k in variables.newAnnotations))"

// agentScheduleCreatorPolicyRunnerValidations are the policy's rules with
// ScheduleRunners as its param: each paramless rule or its runner
// alternative.
func agentScheduleCreatorPolicyRunnerValidations() []string {
	return []string{
		agentScheduleCreatorPolicyValidations[0] + " ||\n" + agentScheduleCreatorPolicyCreatorAlternative,
		agentScheduleCreatorPolicyValidations[1] + " ||\n" + agentScheduleCreatorPolicySpecAlternative,
		agentScheduleCreatorPolicyValidations[2] + " ||\n" + agentScheduleCreatorPolicyRunnerAlternative,
	}
}

// creatorPolicyTakesRunners is whether policy takes ScheduleRunners as its
// param: the shape whose run-now exemption the namespace's ScheduleRunners
// object names.
func creatorPolicyTakesRunners(policy *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
	return policy.Spec.ParamKind != nil
}

// creatorPolicyParamKindIsRunners is whether pk names ScheduleRunners at the
// operator's group and version.
func creatorPolicyParamKindIsRunners(pk *admissionregistrationv1.ParamKind) bool {
	return pk != nil && pk.APIVersion == agentv1alpha1.GroupVersion.String() && pk.Kind == "ScheduleRunners"
}

// creatorPolicyParamRefIsRunners is whether ref asks for the schedule's own
// namespace's ScheduleRunners by its one name, and denies when it's missing.
// A namespace set would read another namespace's list for every schedule; a
// selector, another name, or Allow (which makes a missing param switch the
// whole binding off for that request, the creator rules included) is not the
// shape shipped.
func creatorPolicyParamRefIsRunners(ref *admissionregistrationv1.ParamRef) bool {
	return ref != nil && ref.Name == agentv1alpha1.ScheduleRunnersName && ref.Namespace == "" && ref.Selector == nil &&
		ref.ParameterNotFoundAction != nil && *ref.ParameterNotFoundAction == admissionregistrationv1.DenyAction
}

// agentScheduleCreatorPolicyVariables are the policy's variables, name and
// expression, as the source file spells them.
var agentScheduleCreatorPolicyVariables = [][2]string{
	{"creatorKeys", "['" + agentv1alpha1.AgentScheduleCreatedByBackendAnnotation + "', '" + agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation +
		"', '" + agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation + "']"},
	{"newAnnotations", "has(object.metadata.annotations) ? object.metadata.annotations : {}"},
	{"oldAnnotations", "request.operation == 'UPDATE' && has(oldObject.metadata.annotations) ?\noldObject.metadata.annotations : {}"},
	{"specChanged", "request.operation == 'UPDATE' &&\n!(object.spec.all(k, k == 'suspend' || (k in oldObject.spec && object.spec[k] == oldObject.spec[k])) &&\n  oldObject.spec.all(k, k == 'suspend' || k in object.spec))"},
}

// agentScheduleCreatorPolicySignalled is whether the chart says it rendered
// the creator policy.
func agentScheduleCreatorPolicySignalled() bool {
	return strings.EqualFold(strings.TrimSpace(os.Getenv(AgentScheduleCreatorPolicyEnvVar)), "true")
}

// creatorPolicyInPlace reports, for a chart that signalled the policy
// (signalled) and a schedule in namespace, whether the creator admission policy and its
// binding hold in the cluster as the chart renders them, and if not, why. The
// chart's signal says only that it rendered them: a Helm disable deletes them,
// and anyone with the rights can delete or loosen either. So before a user
// schedule is admitted, every reconcile reads both (uncached, by name: the
// operator holds get on these two names alone) and checks what the policy's
// guarantee rests on: it fails closed, matches every create and update of an
// AgentSchedule, exempts exactly one identity, the operator's own username as
// the API server reports it (self), and carries exactly the shipped
// variables and rules; and
// its binding names it, denies, and narrows it to no subset of schedules.
// In place, it returns the policy's uid, which a creator's provenance must
// name; otherwise "" and why. Gone (NotFound), unreadable for want of the
// grant (Forbidden), or loosened is not in place. Any other read error says nothing either way and comes back
// as err, for a requeue.
func creatorPolicyInPlace(ctx context.Context, signalled bool, reader client.Reader, self func(context.Context) (string, error), namespace string) (types.UID, string, error) {
	if !signalled {
		return "", fmt.Sprintf("the install didn't render the AgentSchedule creator admission policy (%s is unset; it needs Kubernetes 1.30 or later and admissionPolicy.enabled)", AgentScheduleCreatorPolicyEnvVar), nil
	}
	if reader == nil {
		return "", "the operator has no reader for the AgentSchedule creator admission policy", nil
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleCreatorPolicyName}, &policy); err != nil {
		return creatorPolicyReadFailure("ValidatingAdmissionPolicy", err)
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleCreatorPolicyName}, &binding); err != nil {
		return creatorPolicyReadFailure("ValidatingAdmissionPolicyBinding", err)
	}
	operator, err := self(ctx)
	if err != nil {
		return "", "", fmt.Errorf("ask the API server who the operator is: %w", err)
	}
	if why := creatorPolicyLoosened(&policy, &binding, operator, namespace); why != "" {
		return "", "the AgentSchedule creator admission policy is not as shipped: " + why, nil
	}
	if creatorPolicyTakesRunners(&policy) {
		// Its run-now exemption is whoever the namespace's ScheduleRunners
		// lists, so that list is part of what the guarantee rests on.
		why, err := scheduleRunnersInPlace(ctx, reader, namespace)
		if err != nil || why != "" {
			if why != "" {
				why = "the AgentSchedule creator admission policy is not as shipped: " + why
			}
			return "", why, err
		}
	}
	if policy.UID == "" {
		return "", "the AgentSchedule creator admission policy has no uid", nil
	}
	return policy.UID, "", nil
}

// creatorPolicyLoosened is why policy and binding don't hold the creator
// annotations as shipped for a schedule in namespace, or "".
func creatorPolicyLoosened(policy *admissionregistrationv1.ValidatingAdmissionPolicy, binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding, operator, namespace string) string {
	ps := policy.Spec
	switch {
	case ps.FailurePolicy == nil || *ps.FailurePolicy != admissionregistrationv1.Fail:
		return "its failurePolicy is not Fail"
	case !creatorPolicyMatchesEverySchedule(ps.MatchConstraints, namespace):
		return "it doesn't match every create and update of an AgentSchedule in namespace " + namespace
	case len(ps.MatchConditions) != 1:
		return fmt.Sprintf("it has %d match conditions, not the one that exempts the operator", len(ps.MatchConditions))
	case stripSpace(ps.MatchConditions[0].Expression) != creatorPolicyMatchCondition(operator):
		return "its match condition exempts someone other than this operator (" + operator + ")"
	case len(ps.Variables) != len(agentScheduleCreatorPolicyVariables):
		return "its variables differ"
	case len(ps.Validations) != len(agentScheduleCreatorPolicyValidations):
		return "its rules differ"
	case ps.AuditAnnotations != nil:
		return "it carries audit annotations it doesn't ship with"
	case ps.ParamKind != nil && !creatorPolicyParamKindIsRunners(ps.ParamKind):
		return "it takes a param other than ScheduleRunners"
	}
	rules := agentScheduleCreatorPolicyValidations
	if creatorPolicyTakesRunners(policy) {
		rules = agentScheduleCreatorPolicyRunnerValidations()
	}
	for i, v := range ps.Variables {
		if v.Name != agentScheduleCreatorPolicyVariables[i][0] || normalizeCEL(v.Expression) != normalizeCEL(agentScheduleCreatorPolicyVariables[i][1]) {
			return fmt.Sprintf("its variable %q differs", v.Name)
		}
	}
	for i, v := range ps.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(rules[i]) {
			return fmt.Sprintf("its rule %d differs", i+1)
		}
	}
	bs := binding.Spec
	switch {
	case bs.PolicyName != agentScheduleCreatorPolicyName:
		return fmt.Sprintf("its binding names policy %q", bs.PolicyName)
	case !slices.Contains(bs.ValidationActions, admissionregistrationv1.Deny):
		return "its binding does not deny"
	case creatorPolicyTakesRunners(policy) && !creatorPolicyParamRefIsRunners(bs.ParamRef):
		return "its binding doesn't ask for the schedule's namespace's " + agentv1alpha1.ScheduleRunnersName + " and deny without it"
	case !creatorPolicyTakesRunners(policy) && bs.ParamRef != nil:
		return "its binding takes params its policy doesn't"
	case !matchResourcesSelectsEverything(bs.MatchResources, namespace):
		return "its binding narrows the schedules it applies to"
	}
	return ""
}

// creatorPolicyMatchesEverySchedule is whether mc matches every CREATE and
// UPDATE of agentschedules in the operator's group, at every version and by
// any name, in namespace, and excludes none.
func creatorPolicyMatchesEverySchedule(mc *admissionregistrationv1.MatchResources, namespace string) bool {
	if mc == nil || len(mc.ExcludeResourceRules) != 0 || !coversNamespace(mc.NamespaceSelector, namespace) || !selectsEverything(mc.ObjectSelector) {
		return false
	}
	for _, r := range mc.ResourceRules {
		if slices.Contains(r.APIGroups, agentv1alpha1.GroupVersion.Group) && slices.Contains(r.APIVersions, "*") &&
			slices.Contains(r.Resources, agentScheduleResource) && len(r.ResourceNames) == 0 &&
			slices.Contains(r.Operations, admissionregistrationv1.Create) && slices.Contains(r.Operations, admissionregistrationv1.Update) &&
			(r.Scope == nil || *r.Scope == admissionregistrationv1.AllScopes || *r.Scope == admissionregistrationv1.NamespacedScope) {
			return true
		}
	}
	return false
}

// creatorPolicyMatchCondition is the shipped match condition for an operator
// running as username, with no whitespace: it exempts that one username.
// Whitespace is dropped on both sides, since a username holds none.
func creatorPolicyMatchCondition(username string) string {
	return stripSpace("!(request.userInfo.username in ['" + username + "'])")
}

// stripSpace is s with every whitespace character removed.
func stripSpace(s string) string {
	return strings.Join(strings.Fields(s), "")
}

// selectsEverything is whether s selects every object: absent, or with no
// labels and no expressions (the API server defaults an omitted selector to
// that).
func selectsEverything(s *metav1.LabelSelector) bool {
	return s == nil || (len(s.MatchLabels) == 0 && len(s.MatchExpressions) == 0)
}

// coversNamespace is whether s, a namespace selector, keeps namespace in:
// it selects everything (selectsEverything), or holds only expressions that
// leave out namespaces by name (kubernetes.io/metadata.name NotIn), none of
// them namespace. GKE Autopilot writes such an expression onto every
// admission policy it admits (its AdmissionWebhookController leaves out
// kube-system and its gke- namespaces), and the policy then still holds the
// schedule's own namespace. Selecting by label or by any other operator is
// read as narrowing, since the operator can't tell what it keeps in without
// the namespace's labels.
func coversNamespace(s *metav1.LabelSelector, namespace string) bool {
	if selectsEverything(s) {
		return true
	}
	if len(s.MatchLabels) != 0 {
		return false
	}
	for _, e := range s.MatchExpressions {
		if e.Key != corev1.LabelMetadataName || e.Operator != metav1.LabelSelectorOpNotIn || slices.Contains(e.Values, namespace) {
			return false
		}
	}
	return true
}

// matchResourcesSelectsEverything is whether a binding's matchResources
// narrows nothing that holds namespace: absent, or with no resource rules, no
// exclusions, an object selector that selects everything and a namespace
// selector that keeps namespace in (coversNamespace).
func matchResourcesSelectsEverything(mr *admissionregistrationv1.MatchResources, namespace string) bool {
	if mr == nil {
		return true
	}
	return len(mr.ResourceRules) == 0 && len(mr.ExcludeResourceRules) == 0 &&
		coversNamespace(mr.NamespaceSelector, namespace) && selectsEverything(mr.ObjectSelector)
}

// normalizeCEL is expr with its whitespace runs folded to one space, so a
// rule reads the same however YAML folded it.
func normalizeCEL(expr string) string {
	return strings.Join(strings.Fields(expr), " ")
}

func creatorPolicyReadFailure(kind string, err error) (types.UID, string, error) {
	switch {
	case apierrors.IsNotFound(err):
		return "", fmt.Sprintf("the %s %s is not in the cluster", kind, agentScheduleCreatorPolicyName), nil
	case apierrors.IsForbidden(err):
		return "", fmt.Sprintf("the operator can't read the %s %s (its role lacks the get grant)", kind, agentScheduleCreatorPolicyName), nil
	}
	return "", "", fmt.Errorf("read the %s %s: %w", kind, agentScheduleCreatorPolicyName, err)
}

// operatorUsername is the operator's own username as the API server reports
// it (a SelfSubjectReview, which every authenticated identity may create),
// asked once and kept. The creator policy may exempt this identity and no
// other, so a policy rewritten to exempt another ServiceAccount reads as
// loosened.
func (r *AgentScheduleReconciler) operatorUsername(ctx context.Context) (string, error) {
	r.selfMu.Lock()
	defer r.selfMu.Unlock()
	if r.selfName != "" {
		return r.selfName, nil
	}
	review := &authenticationv1.SelfSubjectReview{}
	if err := r.Create(ctx, review); err != nil {
		return "", err
	}
	if review.Status.UserInfo.Username == "" {
		return "", fmt.Errorf("the API server reported no username")
	}
	r.selfName = review.Status.UserInfo.Username
	return r.selfName, nil
}

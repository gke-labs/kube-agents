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

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentScheduleCreatorPolicyName names the creator admission policy and its
// binding (config/admission/agentschedule-creator-policy.yaml).
const agentScheduleCreatorPolicyName = "kube-agents-agentschedule-creator"

// AgentScheduleCreatorPolicyEnvVar is the chart's signal that it rendered the
// creator policy (kube-agents.agentScheduleCreatorPolicyEnabled). Absent, as
// on the kustomize path or Kubernetes 1.29, no user schedule is admitted.
const AgentScheduleCreatorPolicyEnvVar = "A2A_AGENTSCHEDULE_CREATOR_POLICY"

// agentScheduleCreatorPolicyValidations are the policy's two rules, as the
// source file spells them (agentschedule_creator_policy_test.go holds the
// two equal). A policy whose rules differ in any way is not in place: a
// loosened rule could let anyone name a creator.
var agentScheduleCreatorPolicyValidations = []string{
	"variables.creatorKeys.all(k, !(k in variables.newAnnotations) ||\n  (k in variables.oldAnnotations && variables.newAnnotations[k] == variables.oldAnnotations[k]))",
	"!variables.specChanged || variables.creatorKeys.all(k, !(k in variables.newAnnotations))",
}

// agentScheduleCreatorPolicyVariables are the policy's variables, name and
// expression, as the source file spells them.
var agentScheduleCreatorPolicyVariables = [][2]string{
	{"creatorKeys", "['" + agentv1alpha1.AgentScheduleCreatedByBackendAnnotation + "', '" + agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation + "']"},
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
// (signalled), whether the creator admission policy and its
// binding hold in the cluster as the chart renders them, and if not, why. The
// chart's signal says only that it rendered them: a Helm disable deletes them,
// and anyone with the rights can delete or loosen either. So before a user
// schedule is admitted, every reconcile reads both (uncached, by name: the
// operator holds get on these two names alone) and checks what the policy's
// guarantee rests on: it fails closed, matches every create and update of an
// AgentSchedule, exempts one identity at most (the operator's, by the one
// match condition), and carries exactly the shipped variables and rules; and
// its binding names it, denies, and narrows it to no subset of schedules.
// Gone (NotFound), unreadable for want of the grant (Forbidden), or loosened
// is not in place. Any other read error says nothing either way and comes back
// as err, for a requeue.
func creatorPolicyInPlace(ctx context.Context, signalled bool, reader client.Reader) (bool, string, error) {
	if !signalled {
		return false, fmt.Sprintf("the install didn't render the AgentSchedule creator admission policy (%s is unset; it needs Kubernetes 1.30 or later and admissionPolicy.enabled)", AgentScheduleCreatorPolicyEnvVar), nil
	}
	if reader == nil {
		return false, "the operator has no reader for the AgentSchedule creator admission policy", nil
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleCreatorPolicyName}, &policy); err != nil {
		return creatorPolicyReadFailure("ValidatingAdmissionPolicy", err)
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleCreatorPolicyName}, &binding); err != nil {
		return creatorPolicyReadFailure("ValidatingAdmissionPolicyBinding", err)
	}
	if why := creatorPolicyLoosened(&policy, &binding); why != "" {
		return false, "the AgentSchedule creator admission policy is not as shipped: " + why, nil
	}
	return true, "", nil
}

// creatorPolicyLoosened is why policy and binding don't hold the creator
// annotations as shipped, or "".
func creatorPolicyLoosened(policy *admissionregistrationv1.ValidatingAdmissionPolicy, binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding) string {
	ps := policy.Spec
	switch {
	case ps.FailurePolicy == nil || *ps.FailurePolicy != admissionregistrationv1.Fail:
		return "its failurePolicy is not Fail"
	case !creatorPolicyMatchesEverySchedule(ps.MatchConstraints):
		return "it doesn't match every create and update of an AgentSchedule"
	case len(ps.MatchConditions) != 1:
		return fmt.Sprintf("it has %d match conditions, not the one that exempts the operator", len(ps.MatchConditions))
	case !creatorPolicyExemptsOnlyTheOperator(ps.MatchConditions[0].Expression):
		return "its match condition exempts more than the operator"
	case len(ps.Variables) != len(agentScheduleCreatorPolicyVariables):
		return "its variables differ"
	case len(ps.Validations) != len(agentScheduleCreatorPolicyValidations):
		return "its rules differ"
	case ps.AuditAnnotations != nil || ps.ParamKind != nil:
		return "it carries params or audit annotations it doesn't ship with"
	}
	for i, v := range ps.Variables {
		if v.Name != agentScheduleCreatorPolicyVariables[i][0] || normalizeCEL(v.Expression) != normalizeCEL(agentScheduleCreatorPolicyVariables[i][1]) {
			return fmt.Sprintf("its variable %q differs", v.Name)
		}
	}
	for i, v := range ps.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(agentScheduleCreatorPolicyValidations[i]) {
			return fmt.Sprintf("its rule %d differs", i+1)
		}
	}
	bs := binding.Spec
	switch {
	case bs.PolicyName != agentScheduleCreatorPolicyName:
		return fmt.Sprintf("its binding names policy %q", bs.PolicyName)
	case !slices.Contains(bs.ValidationActions, admissionregistrationv1.Deny):
		return "its binding does not deny"
	case bs.ParamRef != nil:
		return "its binding takes params"
	case !matchResourcesSelectsEverything(bs.MatchResources):
		return "its binding narrows the schedules it applies to"
	}
	return ""
}

// creatorPolicyMatchesEverySchedule is whether mc matches every CREATE and
// UPDATE of agentschedules in the operator's group, at every version, and
// excludes none.
func creatorPolicyMatchesEverySchedule(mc *admissionregistrationv1.MatchResources) bool {
	if mc == nil || len(mc.ExcludeResourceRules) != 0 || !selectsEverything(mc.NamespaceSelector) || !selectsEverything(mc.ObjectSelector) {
		return false
	}
	for _, r := range mc.ResourceRules {
		if slices.Contains(r.APIGroups, agentv1alpha1.GroupVersion.Group) && slices.Contains(r.APIVersions, "*") &&
			slices.Contains(r.Resources, "agentschedules") &&
			slices.Contains(r.Operations, admissionregistrationv1.Create) && slices.Contains(r.Operations, admissionregistrationv1.Update) &&
			(r.Scope == nil || *r.Scope == admissionregistrationv1.AllScopes || *r.Scope == admissionregistrationv1.NamespacedScope) {
			return true
		}
	}
	return false
}

// creatorPolicyExemptsOnlyTheOperator is whether expr is the shipped match
// condition: a negated list of the operator's two usernames, the kustomize
// path's and one chart release's, and nothing else.
func creatorPolicyExemptsOnlyTheOperator(expr string) bool {
	e := normalizeCEL(expr)
	body, ok := strings.CutPrefix(e, "!(request.userInfo.username in [")
	if !ok {
		return false
	}
	body, ok = strings.CutSuffix(body, "])")
	if !ok {
		return false
	}
	names := strings.Split(body, ",")
	if len(names) != 2 || strings.TrimSpace(names[0]) != "'system:serviceaccount:kubeagents-system:kubeagents-controller'" {
		return false
	}
	chart := strings.TrimSpace(names[1])
	rest, ok := strings.CutPrefix(chart, "'system:serviceaccount:")
	if !ok {
		return false
	}
	rest, ok = strings.CutSuffix(rest, "-operator-sa'")
	ns, release, found := strings.Cut(rest, ":")
	return ok && found && ns != "" && release != "" && !strings.ContainsAny(ns+release, "':,[]() ")
}

// selectsEverything is whether s selects every object: absent, or with no
// labels and no expressions (the API server defaults an omitted selector to
// that).
func selectsEverything(s *metav1.LabelSelector) bool {
	return s == nil || (len(s.MatchLabels) == 0 && len(s.MatchExpressions) == 0)
}

// matchResourcesSelectsEverything is whether a binding's matchResources
// narrows nothing: absent, or with no resource rules, no exclusions and
// selectors that select every object.
func matchResourcesSelectsEverything(mr *admissionregistrationv1.MatchResources) bool {
	if mr == nil {
		return true
	}
	return len(mr.ResourceRules) == 0 && len(mr.ExcludeResourceRules) == 0 &&
		selectsEverything(mr.NamespaceSelector) && selectsEverything(mr.ObjectSelector)
}

// normalizeCEL is expr with its whitespace runs folded to one space, so a
// rule reads the same however YAML folded it.
func normalizeCEL(expr string) string {
	return strings.Join(strings.Fields(expr), " ")
}

func creatorPolicyReadFailure(kind string, err error) (bool, string, error) {
	switch {
	case apierrors.IsNotFound(err):
		return false, fmt.Sprintf("the %s %s is not in the cluster", kind, agentScheduleCreatorPolicyName), nil
	case apierrors.IsForbidden(err):
		return false, fmt.Sprintf("the operator can't read the %s %s (its role lacks the get grant)", kind, agentScheduleCreatorPolicyName), nil
	}
	return false, "", fmt.Errorf("read the %s %s: %w", kind, agentScheduleCreatorPolicyName, err)
}

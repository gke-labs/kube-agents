package controller

import (
	"context"
	"fmt"
	"slices"
	"strings"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// agentScheduleProvenancePolicyName is the admission policy, and its binding,
// that keep a migrated AgentSchedule's origin marks and spec to the operator
// (config/admission/agentschedule-provenance-policy.yaml).
const agentScheduleProvenancePolicyName = "kube-agents-agentschedule-provenance"

// The PlatformAgent condition that says whether that policy holds, which the
// unattended tier of a migrated schedule, and the Hermes cron retirement's
// yield list, rest on.
const (
	platformAgentConditionProvenancePolicy = "ProvenancePolicy"
	provenancePolicyReasonInPlace          = "ProvenancePolicyInPlace"
	provenancePolicyReasonMissing          = "ProvenancePolicyMissing"
)

// provenancePolicyOperatorVariable is the one variable that names an
// identity: the operator, as the API server reports its username.
const provenancePolicyOperatorVariable = "isOperator"

// agentScheduleProvenancePolicyVariables are the policy's variables, name and
// expression, as the source file spells them; isOperator is checked against
// this operator's own username instead (provenancePolicyIsOperator).
var agentScheduleProvenancePolicyVariables = [][2]string{
	{"newLabels", "has(object.metadata.labels) ? object.metadata.labels : {}"},
	{"oldLabels", "request.operation == 'UPDATE' && has(oldObject.metadata.labels) ? oldObject.metadata.labels : {}"},
	{"newAnnotations", "has(object.metadata.annotations) ? object.metadata.annotations : {}"},
	{"oldAnnotations", "request.operation == 'UPDATE' && has(oldObject.metadata.annotations) ? oldObject.metadata.annotations : {}"},
	{"fromLabel", "'kubeagents.x-k8s.io/migrated-from'"},
	{"jobAnnotation", "'kubeagents.x-k8s.io/migrated-job-id'"},
	{"marked", "variables.fromLabel in variables.newLabels || variables.jobAnnotation in variables.newAnnotations"},
	{"wasMarked", "variables.fromLabel in variables.oldLabels || variables.jobAnnotation in variables.oldAnnotations"},
	{"specChanged", "request.operation == 'UPDATE' && !(object.spec.all(k, k == 'suspend' || (k in oldObject.spec && object.spec[k] == oldObject.spec[k])) && oldObject.spec.all(k, k == 'suspend' || k in object.spec))"},
	{provenancePolicyOperatorVariable, ""},
}

// agentScheduleProvenancePolicyValidations are the policy's four rules, as
// the source file spells them.
var agentScheduleProvenancePolicyValidations = []string{
	"request.operation != 'CREATE' || !variables.marked || variables.isOperator",
	"request.operation != 'UPDATE' || ((variables.fromLabel in variables.newLabels) == (variables.fromLabel in variables.oldLabels) && " +
		"(!(variables.fromLabel in variables.newLabels) || variables.newLabels[variables.fromLabel] == variables.oldLabels[variables.fromLabel]) && " +
		"(variables.jobAnnotation in variables.newAnnotations) == (variables.jobAnnotation in variables.oldAnnotations) && " +
		"(!(variables.jobAnnotation in variables.newAnnotations) || variables.newAnnotations[variables.jobAnnotation] == variables.oldAnnotations[variables.jobAnnotation]))",
	"request.operation != 'UPDATE' || !variables.wasMarked || variables.isOperator || !variables.specChanged",
	"request.operation != 'UPDATE' || !variables.wasMarked || variables.isOperator || 'system:masters' in request.userInfo.groups || " +
		"!('kubeagents.x-k8s.io/run-now' in variables.newAnnotations) || ('kubeagents.x-k8s.io/run-now' in variables.oldAnnotations && " +
		"variables.newAnnotations['kubeagents.x-k8s.io/run-now'] == variables.oldAnnotations['kubeagents.x-k8s.io/run-now'])",
}

// provenancePolicyIsOperator is the shipped isOperator expression for an
// operator running as username, with whitespace runs folded (normalizeCEL),
// as every other variable is compared. Whitespace is folded, never removed:
// removing it would also remove it inside the username literal, so a stored
// expression naming a different string could compare equal.
func provenancePolicyIsOperator(username string) string {
	return normalizeCEL("request.userInfo.username in [ '" + username + "']")
}

// provenancePolicyInPlace reports, for a schedule in namespace, whether the
// provenance admission policy and its binding hold in the cluster as shipped,
// and if not, why. A creatorless schedule carrying the migration's marks runs
// at its profile's unattended tier, and retiring Hermes cron stops a job's
// Hermes copy once a schedule carries its marks; both trust the marks only
// because this policy keeps them to the operator. So every reconcile reads
// both objects (uncached, by name: the operator holds get on these two names
// alone) and checks that the policy fails closed, matches every create and
// update of an AgentSchedule in namespace, names exactly this operator, and
// carries exactly the shipped variables and rules, and that its binding
// names it, denies, and narrows it to no subset of schedules. In place, it
// returns the policy's uid; otherwise "" and why. Gone (NotFound), unreadable
// for want of the grant (Forbidden), or loosened is not in place. Any other
// read error says nothing either way and comes back as err, for a requeue.
func provenancePolicyInPlace(ctx context.Context, reader client.Reader, self func(context.Context) (string, error), namespace string) (types.UID, string, error) {
	if reader == nil {
		return "", "the operator has no reader for the AgentSchedule provenance admission policy", nil
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleProvenancePolicyName}, &policy); err != nil {
		return provenancePolicyReadFailure("ValidatingAdmissionPolicy", err)
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleProvenancePolicyName}, &binding); err != nil {
		return provenancePolicyReadFailure("ValidatingAdmissionPolicyBinding", err)
	}
	operator, err := self(ctx)
	if err != nil {
		return "", "", fmt.Errorf("ask the API server who the operator is: %w", err)
	}
	if why := provenancePolicyLoosened(&policy, &binding, operator, namespace); why != "" {
		return "", "the AgentSchedule provenance admission policy is not as shipped: " + why, nil
	}
	if policy.UID == "" {
		return "", "the AgentSchedule provenance admission policy has no uid", nil
	}
	return policy.UID, "", nil
}

// provenancePolicyLoosened is why policy and binding don't hold a migrated
// schedule's marks as shipped for a schedule in namespace, or "".
func provenancePolicyLoosened(policy *admissionregistrationv1.ValidatingAdmissionPolicy, binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding, operator, namespace string) string {
	ps := policy.Spec
	switch {
	case ps.FailurePolicy == nil || *ps.FailurePolicy != admissionregistrationv1.Fail:
		return "its failurePolicy is not Fail"
	case !creatorPolicyMatchesEverySchedule(ps.MatchConstraints, namespace):
		return "it doesn't match every create and update of an AgentSchedule in namespace " + namespace
	case len(ps.MatchConditions) != 0:
		return fmt.Sprintf("it has %d match conditions, and ships with none", len(ps.MatchConditions))
	case len(ps.Variables) != len(agentScheduleProvenancePolicyVariables):
		return "its variables differ"
	case len(ps.Validations) != len(agentScheduleProvenancePolicyValidations):
		return "its rules differ"
	case ps.AuditAnnotations != nil:
		return "it carries audit annotations it doesn't ship with"
	case ps.ParamKind != nil:
		return "it takes a param it doesn't ship with"
	}
	for i, v := range ps.Variables {
		want := agentScheduleProvenancePolicyVariables[i]
		if v.Name != want[0] {
			return fmt.Sprintf("its variable %d is %q, not %q", i+1, v.Name, want[0])
		}
		if v.Name == provenancePolicyOperatorVariable {
			if normalizeCEL(strings.ReplaceAll(v.Expression, "[", "[ ")) != provenancePolicyIsOperator(operator) {
				return "it names an operator other than this one (" + operator + ")"
			}
			continue
		}
		if normalizeCEL(v.Expression) != normalizeCEL(want[1]) {
			return fmt.Sprintf("its variable %q differs", v.Name)
		}
	}
	for i, v := range ps.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(agentScheduleProvenancePolicyValidations[i]) {
			return fmt.Sprintf("its rule %d differs", i+1)
		}
	}
	bs := binding.Spec
	switch {
	case bs.PolicyName != agentScheduleProvenancePolicyName:
		return fmt.Sprintf("its binding names policy %q", bs.PolicyName)
	case !slices.Contains(bs.ValidationActions, admissionregistrationv1.Deny):
		return "its binding does not deny"
	case bs.ParamRef != nil:
		return "its binding takes params its policy doesn't"
	case !matchResourcesSelectsEverything(bs.MatchResources, namespace):
		return "its binding narrows the schedules it applies to"
	}
	return ""
}

func provenancePolicyReadFailure(kind string, err error) (types.UID, string, error) {
	switch {
	case apierrors.IsNotFound(err):
		return "", fmt.Sprintf("the %s %s is not in the cluster", kind, agentScheduleProvenancePolicyName), nil
	case apierrors.IsForbidden(err):
		return "", fmt.Sprintf("the operator can't read the %s %s (its role lacks the get grant)", kind, agentScheduleProvenancePolicyName), nil
	}
	return "", "", fmt.Errorf("read the %s %s: %w", kind, agentScheduleProvenancePolicyName, err)
}

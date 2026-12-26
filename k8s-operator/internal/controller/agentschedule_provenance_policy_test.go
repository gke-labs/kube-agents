package controller

import (
	"context"
	"errors"
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func shippedProvenancePolicy(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	return creatorPolicyFromFile(t, agentScheduleProvenancePolicyFile)
}

// The shipped file is what the operator checks against: the same variables,
// in order, and rules, and an isOperator naming the kustomize path's
// operator; run as the chart's operator over the chart's copy, in place too;
// run as anyone else, not.
func TestTheShippedProvenancePolicyIsInPlace(t *testing.T) {
	policy, binding := shippedProvenancePolicy(t)
	if why := provenancePolicyLoosened(policy, binding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the shipped provenance policy reads as loosened: %s", why)
	}
	chart := policy.DeepCopy()
	chartOperator := "system:serviceaccount:agents-prod:kagents-operator-sa"
	for i, v := range chart.Spec.Variables {
		if v.Name == provenancePolicyOperatorVariable {
			chart.Spec.Variables[i].Expression = strings.Replace(v.Expression, testOperatorUsername, chartOperator, 1)
		}
	}
	if why := provenancePolicyLoosened(chart, binding, chartOperator, "kubeagents-system"); why != "" {
		t.Fatalf("the chart's copy reads as loosened: %s", why)
	}
	if why := provenancePolicyLoosened(policy, binding, chartOperator, "kubeagents-system"); why == "" {
		t.Fatal("a policy naming another operator reads as in place")
	}
}

// As GKE Autopilot stores it, with its namespace selector on the policy and
// the binding, the policy still holds the schedule's namespace.
func TestTheProvenancePolicyAsAutopilotStoresItIsInPlace(t *testing.T) {
	autopilot := &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
		Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kube-system", "gke-gmp-system"},
	}}}
	policy, binding := shippedProvenancePolicy(t)
	policy.Spec.MatchConstraints.NamespaceSelector = autopilot
	binding.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: autopilot.DeepCopy()}
	if why := provenancePolicyLoosened(policy, binding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the policy as Autopilot stores it reads as loosened: %s", why)
	}
}

// Each way of loosening the policy or its binding that would let anyone but
// the operator set the marks, or change a marked schedule, is not in place.
func TestALoosenedProvenancePolicyIsNotInPlace(t *testing.T) {
	type pb = struct {
		p *admissionregistrationv1.ValidatingAdmissionPolicy
		b *admissionregistrationv1.ValidatingAdmissionPolicyBinding
	}
	ignore := admissionregistrationv1.Ignore
	variable := func(name string) func(pb) *admissionregistrationv1.Variable {
		return func(x pb) *admissionregistrationv1.Variable {
			for i := range x.p.Spec.Variables {
				if x.p.Spec.Variables[i].Name == name {
					return &x.p.Spec.Variables[i]
				}
			}
			t.Fatalf("no variable %s", name)
			return nil
		}
	}
	for _, tc := range []struct {
		name   string
		loosen func(pb)
	}{
		{"failurePolicy Ignore", func(x pb) { x.p.Spec.FailurePolicy = &ignore }},
		{"failurePolicy unset", func(x pb) { x.p.Spec.FailurePolicy = nil }},
		{"no match constraints", func(x pb) { x.p.Spec.MatchConstraints = nil }},
		{"create only", func(x pb) {
			x.p.Spec.MatchConstraints.ResourceRules[0].Operations = []admissionregistrationv1.OperationType{admissionregistrationv1.Create}
		}},
		{"a namespace selector", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchLabels: map[string]string{"policed": "true"}}
		}},
		{"a match condition", func(x pb) {
			x.p.Spec.MatchConditions = []admissionregistrationv1.MatchCondition{{Name: "skip", Expression: "false"}}
		}},
		{"isOperator names anyone", func(x pb) { variable("isOperator")(x).Expression = "true" }},
		{"isOperator's literal differs only in spacing", func(x pb) {
			v := variable("isOperator")(x)
			v.Expression = strings.Replace(v.Expression, "kubeagents-controller", "kubeagents- controller", 1)
		}},
		{"isOperator names another namespace's operator too", func(x pb) {
			variable("isOperator")(x).Expression = "request.userInfo.username.endsWith(':kubeagents-controller')"
		}},
		{"a mark's name changed", func(x pb) { variable("fromLabel")(x).Expression = "'kubeagents.x-k8s.io/other'" }},
		{"a variable dropped", func(x pb) { x.p.Spec.Variables = x.p.Spec.Variables[:len(x.p.Spec.Variables)-1] }},
		{"the create rule opened", func(x pb) { x.p.Spec.Validations[0].Expression = "true" }},
		{"the marks made mutable", func(x pb) { x.p.Spec.Validations[1].Expression = "true" }},
		{"a marked schedule's spec opened", func(x pb) { x.p.Spec.Validations[2].Expression = "true" }},
		{"run-now opened", func(x pb) { x.p.Spec.Validations[3].Expression = "true" }},
		{"the wait annotations opened", func(x pb) { x.p.Spec.Validations[4].Expression = "true" }},
		{"a wait annotation dropped", func(x pb) {
			variable("importAnnotations")(x).Expression = "['kubeagents.x-k8s.io/migrated-paused']"
		}},
		{"a marked schedule's creator opened", func(x pb) { x.p.Spec.Validations[5].Expression = "true" }},
		{"a creator annotation dropped", func(x pb) {
			variable("creatorAnnotations")(x).Expression = "['kubeagents.x-k8s.io/created-by-backend', 'kubeagents.x-k8s.io/created-by-subject']"
		}},
		{"a rule dropped", func(x pb) { x.p.Spec.Validations = x.p.Spec.Validations[:5] }},
		{"audit annotations", func(x pb) {
			x.p.Spec.AuditAnnotations = []admissionregistrationv1.AuditAnnotation{{Key: "k", ValueExpression: "'v'"}}
		}},
		{"a param", func(x pb) {
			x.p.Spec.ParamKind = &admissionregistrationv1.ParamKind{APIVersion: "v1", Kind: "ConfigMap"}
		}},
		{"a binding for another policy", func(x pb) { x.b.Spec.PolicyName = "something-else" }},
		{"a binding that warns", func(x pb) {
			x.b.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
		}},
		{"a binding narrowed to one namespace", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{"kubernetes.io/metadata.name": "prov-test"}}}
		}},
		{"a binding with a param", func(x pb) {
			x.b.Spec.ParamRef = &admissionregistrationv1.ParamRef{Name: "p"}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy, binding := shippedProvenancePolicy(t)
			tc.loosen(pb{policy, binding})
			if why := provenancePolicyLoosened(policy, binding, testOperatorUsername, "kubeagents-system"); why == "" {
				t.Error("reads as in place")
			}
		})
	}
}

// Read from the cluster: gone or unreadable is not in place, with a reason;
// any other read error is an error, so the reconcile retries.
func TestProvenancePolicyInPlaceReadsTheCluster(t *testing.T) {
	ctx := context.Background()
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	scheme := setupScheme()
	full := fake.NewClientBuilder().WithScheme(scheme).WithObjects(policy.DeepCopy(), binding.DeepCopy()).Build()
	if p, why, err := provenancePolicyInPlace(ctx, full, self, "kubeagents-system"); err != nil || p.uid != "the-policy-uid" || why != "" {
		t.Fatalf("in place = %+v, %q, %v", p, why, err)
	}
	noBinding := fake.NewClientBuilder().WithScheme(scheme).WithObjects(policy.DeepCopy()).Build()
	if p, why, err := provenancePolicyInPlace(ctx, noBinding, self, "kubeagents-system"); err != nil || p.uid != "" || !strings.Contains(why, "not in the cluster") {
		t.Fatalf("no binding = %+v, %q, %v", p, why, err)
	}
	forbidden := interceptor.NewClient(full, interceptor.Funcs{Get: func(context.Context, client.WithWatch, client.ObjectKey, client.Object, ...client.GetOption) error {
		return apierrors.NewForbidden(schema.GroupResource{Group: "admissionregistration.k8s.io", Resource: "validatingadmissionpolicies"}, agentScheduleProvenancePolicyName, errors.New("no"))
	}})
	if p, why, err := provenancePolicyInPlace(ctx, forbidden, self, "kubeagents-system"); err != nil || p.uid != "" || !strings.Contains(why, "lacks the get grant") {
		t.Fatalf("forbidden = %+v, %q, %v", p, why, err)
	}
	broken := interceptor.NewClient(full, interceptor.Funcs{Get: func(context.Context, client.WithWatch, client.ObjectKey, client.Object, ...client.GetOption) error {
		return errors.New("the API server is unavailable")
	}})
	if _, _, err := provenancePolicyInPlace(ctx, broken, self, "kubeagents-system"); err == nil {
		t.Fatal("a read error came back as an answer")
	}
}

// An API server that doesn't serve ValidatingAdmissionPolicy (Kubernetes
// 1.29, where the chart installs none) reads as the policy missing, not as a
// read failure: a marked schedule then records ProvenancePolicyMissing
// instead of failing its reconcile with backoff forever.
func TestAnUnservedPolicyKindReadsAsMissing(t *testing.T) {
	noKind := &apimeta.NoKindMatchError{GroupKind: admissionregistrationv1.SchemeGroupVersion.WithKind("ValidatingAdmissionPolicy").GroupKind(), SearchedVersions: []string{"v1"}}
	p, why, err := provenancePolicyReadFailure("ValidatingAdmissionPolicy", noKind)
	if err != nil || p.uid != "" || !strings.Contains(why, "not in the cluster") {
		t.Fatalf("got (%+v, %q, %v), want missing with no error", p, why, err)
	}
}

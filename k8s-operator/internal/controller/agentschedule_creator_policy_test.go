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
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// testPolicyUID is the creator policy's uid in the fake readers, which a
// creator's provenance names.
const testPolicyUID = "0c4a2b1e-creator-policy"

// testOperatorUsername is the kustomize path's operator, the identity the source file exempts.
const testOperatorUsername = "system:serviceaccount:kubeagents-system:kubeagents-controller"

// The creator policy source the chart's copy is generated from, relative to this package.
var agentScheduleCreatorPolicyFile = filepath.Join("..", "..", "config", "admission", "agentschedule-creator-policy.yaml")

// shippedCreatorPolicy is the policy and binding the source file ships.
func shippedCreatorPolicy(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	return creatorPolicyFromFile(t, agentScheduleCreatorPolicyFile)
}

// creatorPolicyFromFile is the policy and binding in path.
func creatorPolicyFromFile(t *testing.T, path string) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var policy *admissionregistrationv1.ValidatingAdmissionPolicy
	var binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding
	dec := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), len(raw))
	for {
		u := &unstructured.Unstructured{}
		if err := dec.Decode(&u.Object); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		switch u.GetKind() {
		case "ValidatingAdmissionPolicy":
			policy = &admissionregistrationv1.ValidatingAdmissionPolicy{}
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, policy); err != nil {
				t.Fatal(err)
			}
		case "ValidatingAdmissionPolicyBinding":
			binding = &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, binding); err != nil {
				t.Fatal(err)
			}
		}
	}
	if policy == nil || binding == nil {
		t.Fatalf("%s holds no policy and binding", path)
	}
	policy.UID = testPolicyUID
	return policy, binding
}

// The operator's idea of the shipped policy is the file's: its rules and
// variables, word for word, so editing one without the other fails here
// rather than every user schedule reading CreatorPolicyMissing on every install.
func TestTheShippedCreatorPolicyIsInPlace(t *testing.T) {
	policy, binding := shippedCreatorPolicy(t)
	if why := creatorPolicyLoosened(policy, binding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the shipped creator policy reads as loosened: %s", why)
	}
	// The chart's copy names its release's operator in place of the
	// kustomize path's; run by that operator, it reads as in place too.
	chart := policy.DeepCopy()
	chartOperator := "system:serviceaccount:agents-prod:kagents-operator-sa"
	chart.Spec.MatchConditions[0].Expression = strings.Replace(chart.Spec.MatchConditions[0].Expression,
		testOperatorUsername, chartOperator, 1)
	if why := creatorPolicyLoosened(chart, binding, chartOperator, "kubeagents-system"); why != "" {
		t.Fatalf("the chart's copy reads as loosened: %s", why)
	}
	// And run by any other identity, it doesn't: the policy exempts someone
	// who isn't this operator.
	if why := creatorPolicyLoosened(policy, binding, chartOperator, "kubeagents-system"); why == "" {
		t.Fatal("a policy exempting another operator reads as in place")
	}
}

// GKE Autopilot writes a namespace selector onto every admission policy it
// admits, leaving out kube-system and its gke- namespaces (seen on a dev
// install, 2026-12-01). That policy still holds every namespace an install's
// schedules live in, so it reads as in place, on the policy and on a binding.
func TestTheCreatorPolicyAsAutopilotStoresItIsInPlace(t *testing.T) {
	autopilot := &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
		Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn,
		Values: []string{"kube-system", "gke-gmp-system", "gke-managed-cim", "gke-managed-volumepopulator", "gke-managed-checkpointing",
			"gke-managed-parallelstorecsi", "gke-managed-lustrecsi", "gke-managed-otel", "gke-managed-mldiagnostics",
			"gke-managed-networking-dra-driver", "gke-managed-pod-snapshots"},
	}}}
	policy, binding := shippedCreatorPolicy(t)
	policy.Spec.MatchConstraints.NamespaceSelector = autopilot
	binding.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: autopilot.DeepCopy()}
	if why := creatorPolicyLoosened(policy, binding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the policy as Autopilot stores it reads as loosened: %s", why)
	}
}

// Each way of loosening the policy or its binding that would let anyone but
// the operator name a creator is not in place.
func TestALoosenedCreatorPolicyIsNotInPlace(t *testing.T) {
	type pb = struct {
		p *admissionregistrationv1.ValidatingAdmissionPolicy
		b *admissionregistrationv1.ValidatingAdmissionPolicyBinding
	}
	ignore := admissionregistrationv1.Ignore
	cluster := admissionregistrationv1.ClusterScope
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
		{"one version", func(x pb) { x.p.Spec.MatchConstraints.ResourceRules[0].APIVersions = []string{"v1alpha1"} }},
		{"another resource", func(x pb) { x.p.Spec.MatchConstraints.ResourceRules[0].Resources = []string{"agentprofiles"} }},
		{"cluster scope only", func(x pb) { x.p.Spec.MatchConstraints.ResourceRules[0].Scope = &cluster }},
		{"an exclusion", func(x pb) {
			x.p.Spec.MatchConstraints.ExcludeResourceRules = x.p.Spec.MatchConstraints.ResourceRules
		}},
		{"a namespace selector", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchLabels: map[string]string{"policed": "true"}}
		}},
		{"a namespace left out by name", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kube-system", "kubeagents-system"},
			}}}
		}},
		{"the schedule's namespace left out among gke- names", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{
				{Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"gke-gmp-system"}},
				{Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kubeagents-system"}},
			}}
		}},
		{"namespaces chosen by name", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpIn, Values: []string{"gke-nothing"},
			}}}
		}},
		{"namespaces left out by another label", func(x pb) {
			x.p.Spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "team", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"gke-x"},
			}}}
		}},
		{"binding leaves out a namespace by name", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kubeagents-system"},
			}}}}
		}},
		{"an object selector", func(x pb) {
			x.p.Spec.MatchConstraints.ObjectSelector = &metav1.LabelSelector{MatchLabels: map[string]string{"policed": "true"}}
		}},
		{"a second match condition", func(x pb) {
			x.p.Spec.MatchConditions = append(x.p.Spec.MatchConditions, admissionregistrationv1.MatchCondition{Name: "never", Expression: "false"})
		}},
		{"no match condition", func(x pb) { x.p.Spec.MatchConditions = nil }},
		{"a second exempt name", func(x pb) {
			x.p.Spec.MatchConditions[0].Expression = strings.Replace(x.p.Spec.MatchConditions[0].Expression,
				"'])", "', 'system:serviceaccount:kubeagents-system:platform-agent'])", 1)
		}},
		{"another operator-sa exempt", func(x pb) {
			x.p.Spec.MatchConditions[0].Expression = "!(request.userInfo.username in ['system:serviceaccount:evil:x-operator-sa'])"
		}},
		{"resource names", func(x pb) { x.p.Spec.MatchConstraints.ResourceRules[0].ResourceNames = []string{"nothing"} }},
		{"binding adds resource rules", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{ResourceNames: []string{"nothing"}}}}
		}},
		{"the condition matches nobody", func(x pb) { x.p.Spec.MatchConditions[0].Expression = "false" }},
		{"an injected disjunct", func(x pb) {
			x.p.Spec.MatchConditions[0].Expression = strings.Replace(x.p.Spec.MatchConditions[0].Expression,
				"kubeagents-controller'", "kubeagents-controller'] || true || request.userInfo.username in ['x'", 1)
		}},
		{"a rule loosened", func(x pb) { x.p.Spec.Validations[0].Expression = "true" }},
		{"a rule removed", func(x pb) { x.p.Spec.Validations = x.p.Spec.Validations[:1] }},
		{"a variable changed", func(x pb) { x.p.Spec.Variables[0].Expression = "[]" }},
		{"a variable renamed", func(x pb) { x.p.Spec.Variables[3].Name = "unused" }},
		{"params", func(x pb) {
			x.p.Spec.ParamKind = &admissionregistrationv1.ParamKind{APIVersion: "v1", Kind: "ConfigMap"}
		}},
		{"binding names another policy", func(x pb) { x.b.Spec.PolicyName = "something-else" }},
		{"binding warns only", func(x pb) {
			x.b.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
		}},
		{"binding takes params", func(x pb) { x.b.Spec.ParamRef = &admissionregistrationv1.ParamRef{Name: "p"} }},
		{"binding narrows by namespace", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"policed": "true"}}}
		}},
		{"binding narrows by object", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ObjectSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"policed": "true"}}}
		}},
		{"binding excludes schedules", func(x pb) {
			x.b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ExcludeResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{}}}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, b := shippedCreatorPolicy(t)
			tc.loosen(pb{p, b})
			if why := creatorPolicyLoosened(p, b, testOperatorUsername, "kubeagents-system"); why == "" {
				t.Fatal("reads as in place")
			}
		})
	}
}

// An admitted user schedule needs the creator policy in place: without the
// chart's signal, with the policy or its binding gone, unreadable or
// loosened, it reads CreatorPolicyMissing; with it in place, admitted. A read
// that fails otherwise is an error, for a requeue, not a verdict.
func TestAUserScheduleIsAdmittedOnlyWithTheCreatorPolicyInPlace(t *testing.T) {
	for _, tc := range []struct {
		name      string
		signalled bool
		objects   func(*testing.T) []client.Object
		want      string
	}{
		{"in place", true, func(t *testing.T) []client.Object { p, b := shippedCreatorPolicy(t); return []client.Object{p, b} }, agentScheduleReasonUserDeferred},
		{"not signalled", false, func(t *testing.T) []client.Object { p, b := shippedCreatorPolicy(t); return []client.Object{p, b} }, agentScheduleReasonCreatorPolicyMissing},
		{"no policy", true, func(t *testing.T) []client.Object { _, b := shippedCreatorPolicy(t); return []client.Object{b} }, agentScheduleReasonCreatorPolicyMissing},
		{"no binding", true, func(t *testing.T) []client.Object { p, _ := shippedCreatorPolicy(t); return []client.Object{p} }, agentScheduleReasonCreatorPolicyMissing},
		{"loosened", true, func(t *testing.T) []client.Object {
			p, b := shippedCreatorPolicy(t)
			p.Spec.FailurePolicy = ptr.To(admissionregistrationv1.Ignore)
			return []client.Object{p, b}
		}, agentScheduleReasonCreatorPolicyMissing},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, userScheduleMut(true))
			f.r.CreatorPolicySignalled = func() bool { return tc.signalled }
			f.r.OperatorUsername = func(context.Context) (string, error) { return testOperatorUsername, nil }
			objs := append(tc.objects(t), testRunners(f.key.Namespace))
			f.r.APIReader = fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			f.at(t, hourAt(0, 45))
			res := f.at(t, hourAt(1, 0))
			cond := acceptedOf(t, f)
			if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != tc.want {
				t.Fatalf("Accepted = %+v, want False/%s", cond, tc.want)
			}
			if tc.want == agentScheduleReasonUserDeferred && !strings.HasPrefix(cond.Message, "admitted") {
				t.Fatalf("message %q, want admitted", cond.Message)
			}
			// Nothing watches the policy, so a schedule waiting on it is
			// retried; an admitted one waits on nothing.
			if waiting := tc.want == agentScheduleReasonCreatorPolicyMissing; waiting != (res.RequeueAfter == creatorPolicyRetry) {
				t.Fatalf("requeue after %s, want the policy retry only while it's missing", res.RequeueAfter)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("submitted %d runs, want none", len(f.gw.sends))
			}
		})
	}
}

// A read of the policy that fails for any reason but NotFound or Forbidden
// says nothing either way: it is an error, so the schedule is retried rather
// than flipped to CreatorPolicyMissing on a passing blip.
func TestACreatorPolicyReadFailureIsAnError(t *testing.T) {
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	reader := failingReader{err: errors.New("the API server is restarting")}
	if _, _, err := creatorPolicyInPlace(context.Background(), true, reader, self, "kubeagents-system"); err == nil {
		t.Fatal("no error")
	}
	// Forbidden, the operator's role lacking the grant, is a verdict: not in
	// place.
	forbidden := failingReader{err: apierrors.NewForbidden(schema.GroupResource{Group: "admissionregistration.k8s.io", Resource: "validatingadmissionpolicies"}, agentScheduleCreatorPolicyName, errors.New("no"))}
	if inPlace, why, err := creatorPolicyInPlace(context.Background(), true, forbidden, self, "kubeagents-system"); err != nil || inPlace != "" || why == "" {
		t.Fatalf("Forbidden read: in place %v, %q, %v; want not in place with a reason", inPlace, why, err)
	}
	// Not knowing who the operator is says nothing either way.
	p, b := shippedCreatorPolicy(t)
	present := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(p, b).Build()
	unknown := func(context.Context) (string, error) { return "", errors.New("no review") }
	if _, _, err := creatorPolicyInPlace(context.Background(), true, present, unknown, "kubeagents-system"); err == nil {
		t.Fatal("no error when the operator's username can't be read")
	}
}

type failingReader struct {
	client.Reader
	err error
}

func (r failingReader) Get(context.Context, client.ObjectKey, client.Object, ...client.GetOption) error {
	return r.err
}

// A creator counts only if it was written under the creator admission policy
// in force (decided on #5624, 2026-12-01): its provenance names the live
// policy's uid. Without it, or naming another (a creator stamped before the
// policy, or under a copy since reinstalled), the schedule reads
// NeedsAdoption, and nothing is submitted.
func TestACreatorNotWrittenUnderTheLivePolicyNeedsAdoption(t *testing.T) {
	for _, tc := range []struct {
		name       string
		provenance *string
	}{
		{"no provenance", nil},
		{"an earlier policy's uid", ptr.To("a-reinstalled-policy-uid")},
		{"blank", ptr.To("")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				userScheduleMut(true)(s)
				delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation)
				if tc.provenance != nil {
					s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = *tc.provenance
				}
			})
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			cond := acceptedOf(t, f)
			if cond == nil || cond.Reason != agentScheduleReasonNeedsAdoption || !strings.Contains(cond.Message, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation) {
				t.Fatalf("Accepted = %+v, want NeedsAdoption naming the provenance", cond)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("submitted %d runs, want none", len(f.gw.sends))
			}
		})
	}
}

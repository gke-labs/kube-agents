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
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator's read of the unattended writes admission policy and of its
// binding (platformagent_unattended_writes_policy.go), against a real API
// server and the shipped policy file.

// storedUnattendedWritesPolicy reads the policy and its binding from the API
// server.
func storedUnattendedWritesPolicy(ctx context.Context, t *testing.T, c client.Client) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	policy := &admissionregistrationv1.ValidatingAdmissionPolicy{}
	binding := &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}
	for _, object := range []client.Object{policy, binding} {
		if err := c.Get(ctx, client.ObjectKey{Name: unattendedWritesPolicyName}, object); err != nil {
			t.Fatal(err)
		}
	}
	return policy, binding
}

// TestASpecChangeRaisesTheGenerationOfThePolicyAndOfItsBinding is the fact
// that tests 5 and 13 rest on: the API server raises metadata.generation of
// the binding and of the policy at each change of the spec, so a change and
// the change back leave a generation that no earlier read saw.
func TestASpecChangeRaisesTheGenerationOfThePolicyAndOfItsBinding(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	applyAdmissionPolicyFile(ctx, t, c, unattendedWritesPolicyFile)
	policy, binding := storedUnattendedWritesPolicy(ctx, t, c)
	policyAtFirst, bindingAtFirst := policy.Generation, binding.Generation
	if policyAtFirst == 0 || bindingAtFirst == 0 {
		t.Fatalf("the generation after the create: policy %d, binding %d, want both set", policyAtFirst, bindingAtFirst)
	}

	// Test 5's change: the binding to Warn, and back.
	shippedActions := binding.Spec.ValidationActions
	binding.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
	if err := c.Update(ctx, binding); err != nil {
		t.Fatal(err)
	}
	if binding.Generation <= bindingAtFirst {
		t.Errorf("the binding's generation after a spec change = %d, want above %d", binding.Generation, bindingAtFirst)
	}
	bindingChanged := binding.Generation
	binding.Spec.ValidationActions = shippedActions
	if err := c.Update(ctx, binding); err != nil {
		t.Fatal(err)
	}
	if binding.Generation <= bindingChanged {
		t.Errorf("the binding's generation after the change back = %d, want above %d", binding.Generation, bindingChanged)
	}

	// Test 13's change: one expression of the policy, and back.
	shippedExpression := policy.Spec.Validations[0].Expression
	policy.Spec.Validations[0].Expression = "true"
	if err := c.Update(ctx, policy); err != nil {
		t.Fatal(err)
	}
	if policy.Generation <= policyAtFirst {
		t.Errorf("the policy's generation after a spec change = %d, want above %d", policy.Generation, policyAtFirst)
	}
	policyChanged := policy.Generation
	policy.Spec.Validations[0].Expression = shippedExpression
	if err := c.Update(ctx, policy); err != nil {
		t.Fatal(err)
	}
	if policy.Generation <= policyChanged {
		t.Errorf("the policy's generation after the change back = %d, want above %d", policy.Generation, policyChanged)
	}

	// A change of the metadata alone leaves the generation as it is.
	policyAfter, bindingAfter := policy.Generation, binding.Generation
	for _, object := range []client.Object{policy, binding} {
		object.SetAnnotations(map[string]string{"unattended-writes.test/edit": "metadata-only"})
		if err := c.Update(ctx, object); err != nil {
			t.Fatal(err)
		}
	}
	if policy.Generation != policyAfter || binding.Generation != bindingAfter {
		t.Errorf("the generation after a metadata change: policy %d, binding %d, want %d and %d", policy.Generation, binding.Generation, policyAfter, bindingAfter)
	}
}

// unattendedNamespacesLeftOut is a namespace selector that leaves out
// namespaces by name, the form that GKE Autopilot writes.
func unattendedNamespacesLeftOut(namespaces ...string) *metav1.LabelSelector {
	return &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
		Key: corev1.LabelMetadataName, Operator: metav1.LabelSelectorOpNotIn, Values: namespaces,
	}}}
}

// TestThePolicyAndItsBindingAreInForceOnlyWithTheShippedSpec is the compare
// that tests 1 and 7 rest on, in both directions, against the objects as the
// API server stores them. The shipped file, with the defaults that the API
// server adds, is in force. Each change of the spec of the policy or of the
// binding is not in force, and the reason names the kind. The spec set back
// is in force again, in another version. A namespace selector that only
// leaves out other namespaces by name, as GKE Autopilot writes it, is in
// force too.
func TestThePolicyAndItsBindingAreInForceOnlyWithTheShippedSpec(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	r := &PlatformAgentReconciler{Client: c, APIReader: c, Scheme: c.Scheme()}

	if read := r.readUnattendedWritesPolicy(ctx, builtinTestNS); read.inForce() || !strings.Contains(read.notInForce, unattendedWritesPolicyKind+" ") || !strings.Contains(read.notInForce, "not in the cluster") {
		t.Fatalf("before the policy is applied: %+v, want not in force, naming the %s that is not in the cluster", read, unattendedWritesPolicyKind)
	}
	applyAdmissionPolicyFile(ctx, t, c, unattendedWritesPolicyFile)
	policy, binding := storedUnattendedWritesPolicy(ctx, t, c)
	// The fixture shows the direction "a default does not fail the compare"
	// only if the API server stored the defaults.
	constraints := policy.Spec.MatchConstraints
	if constraints.MatchPolicy == nil || constraints.NamespaceSelector == nil || constraints.ObjectSelector == nil || constraints.ResourceRules[0].Scope == nil {
		t.Fatalf("the API server stored no default on the policy's matchConstraints (%+v); the test would not show that a default passes", constraints)
	}
	inForce := func(what string) unattendedWritesPolicyRead {
		t.Helper()
		read := r.readUnattendedWritesPolicy(ctx, builtinTestNS)
		if !read.inForce() {
			t.Fatalf("%s: not in force (%s), want in force", what, read.notInForce)
		}
		policy, binding := storedUnattendedWritesPolicy(ctx, t, c)
		wantPolicy := agentv1alpha1.UnattendedWritesObjectVersion{UID: string(policy.UID), Generation: policy.Generation}
		wantBinding := agentv1alpha1.UnattendedWritesObjectVersion{UID: string(binding.UID), Generation: binding.Generation}
		if read.policy != wantPolicy || read.binding != wantBinding {
			t.Fatalf("%s: the versions are %+v and %+v, want %+v and %+v", what, read.policy, read.binding, wantPolicy, wantBinding)
		}
		return read
	}
	notInForce := func(what, kind string) {
		t.Helper()
		read := r.readUnattendedWritesPolicy(ctx, builtinTestNS)
		if read.inForce() || !strings.Contains(read.notInForce, kind+" ") || !strings.Contains(read.notInForce, "differs") {
			t.Errorf("%s: %+v, want not in force, naming the %s whose spec differs", what, read, kind)
		}
		if read.policy != (agentv1alpha1.UnattendedWritesObjectVersion{}) || read.binding != (agentv1alpha1.UnattendedWritesObjectVersion{}) {
			t.Errorf("%s: the read holds a version (%+v, %+v) while the two are not in force", what, read.policy, read.binding)
		}
	}
	first := inForce("the shipped file as the API server stores it")

	selector := &metav1.LabelSelector{MatchLabels: map[string]string{"team": "a"}}
	for _, tc := range []struct {
		name   string
		change func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec)
	}{
		{"one changed expression of a validation", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.Validations[1].Expression = "true"
		}},
		{"one changed expression of a variable", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.Variables[2].Expression = "[]"
		}},
		{"one validation less", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.Validations = spec.Validations[1:]
		}},
		{"an added matchCondition", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConditions = []admissionregistrationv1.MatchCondition{{Name: "skip", Expression: "false"}}
		}},
		{"narrower resourceRules: one operation less", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.ResourceRules[0].Operations = []admissionregistrationv1.OperationType{admissionregistrationv1.Create}
		}},
		{"narrower resourceRules: a resource name", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.ResourceRules[0].ResourceNames = []string{"one-agent"}
		}},
		{"narrower resourceRules: another scope", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			scope := admissionregistrationv1.NamespacedScope
			spec.MatchConstraints.ResourceRules[0].Scope = &scope
		}},
		{"an excludeResourceRules", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.ExcludeResourceRules = []admissionregistrationv1.NamedRuleWithOperations{{
				RuleWithOperations: admissionregistrationv1.RuleWithOperations{
					Operations: []admissionregistrationv1.OperationType{admissionregistrationv1.Update},
					Rule:       admissionregistrationv1.Rule{APIGroups: []string{agentv1alpha1.GroupVersion.Group}, APIVersions: []string{"*"}, Resources: []string{"platformagents"}},
				},
			}}
		}},
		{"a namespaceSelector that is not empty", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.NamespaceSelector = selector
		}},
		{"a namespaceSelector that leaves out the namespace of the PlatformAgent", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.NamespaceSelector = unattendedNamespacesLeftOut("kube-system", builtinTestNS)
		}},
		{"a namespaceSelector that takes namespaces in by name", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: corev1.LabelMetadataName, Operator: metav1.LabelSelectorOpIn, Values: []string{builtinTestNS},
			}}}
		}},
		{"a namespaceSelector that leaves out namespaces by another label", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.NamespaceSelector = &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "team", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"a"},
			}}}
		}},
		{"an objectSelector that is not empty", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.MatchConstraints.ObjectSelector = selector
		}},
		{"another matchPolicy", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			exact := admissionregistrationv1.Exact
			spec.MatchConstraints.MatchPolicy = &exact
		}},
		{"another failurePolicy", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			ignore := admissionregistrationv1.Ignore
			spec.FailurePolicy = &ignore
		}},
		{"an added auditAnnotation", func(spec *admissionregistrationv1.ValidatingAdmissionPolicySpec) {
			spec.AuditAnnotations = []admissionregistrationv1.AuditAnnotation{{Key: "seen", ValueExpression: "'yes'"}}
		}},
	} {
		policy, _ := storedUnattendedWritesPolicy(ctx, t, c)
		shipped := *policy.Spec.DeepCopy()
		tc.change(&policy.Spec)
		if err := c.Update(ctx, policy); err != nil {
			t.Fatalf("the policy with %s: %v", tc.name, err)
		}
		notInForce("the policy with "+tc.name, unattendedWritesPolicyKind)
		policy.Spec = shipped
		if err := c.Update(ctx, policy); err != nil {
			t.Fatalf("the policy set back after %s: %v", tc.name, err)
		}
		inForce("the policy set back after " + tc.name)
	}

	for _, tc := range []struct {
		name   string
		change func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec)
	}{
		{"Warn", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
		}},
		{"Audit beside Deny", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.ValidationActions = append(spec.ValidationActions, admissionregistrationv1.Audit)
		}},
		{"a matchResources with a namespaceSelector", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: selector}
		}},
		{"a matchResources with an objectSelector", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.MatchResources = &admissionregistrationv1.MatchResources{ObjectSelector: selector}
		}},
		{"a matchResources with a resource rule", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.MatchResources = &admissionregistrationv1.MatchResources{ResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{
				RuleWithOperations: admissionregistrationv1.RuleWithOperations{
					Operations: []admissionregistrationv1.OperationType{admissionregistrationv1.Update},
					Rule:       admissionregistrationv1.Rule{APIGroups: []string{agentv1alpha1.GroupVersion.Group}, APIVersions: []string{"*"}, Resources: []string{"platformagents"}},
				},
			}}}
		}},
		{"a matchResources whose namespaceSelector leaves out the namespace of the PlatformAgent", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: unattendedNamespacesLeftOut(builtinTestNS)}
		}},
		{"another policyName", func(spec *admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec) {
			spec.PolicyName = "another-policy"
		}},
	} {
		_, binding := storedUnattendedWritesPolicy(ctx, t, c)
		shipped := *binding.Spec.DeepCopy()
		tc.change(&binding.Spec)
		if err := c.Update(ctx, binding); err != nil {
			t.Fatalf("the binding with %s: %v", tc.name, err)
		}
		notInForce("the binding with "+tc.name, unattendedWritesBindingKind)
		binding.Spec = shipped
		if err := c.Update(ctx, binding); err != nil {
			t.Fatalf("the binding set back after %s: %v", tc.name, err)
		}
		inForce("the binding set back after " + tc.name)
	}

	// The form that GKE Autopilot stores: a namespace selector that leaves out
	// system namespaces by name, on the policy and on the binding. The API
	// server adds its defaults to the binding's matchResources. The two are in
	// force for a PlatformAgent in another namespace, also with a
	// matchResources that narrows nothing.
	autopilot := unattendedNamespacesLeftOut("kube-system", "gke-gmp-system", "gke-managed-cim")
	storedPolicy, storedBinding := storedUnattendedWritesPolicy(ctx, t, c)
	shippedPolicy, shippedBinding := *storedPolicy.Spec.DeepCopy(), *storedBinding.Spec.DeepCopy()
	storedPolicy.Spec.MatchConstraints.NamespaceSelector = autopilot
	if err := c.Update(ctx, storedPolicy); err != nil {
		t.Fatal(err)
	}
	inForce("the policy with the namespace selector of GKE Autopilot")
	storedBinding.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: autopilot.DeepCopy()}
	if err := c.Update(ctx, storedBinding); err != nil {
		t.Fatal(err)
	}
	if resources := storedBinding.Spec.MatchResources; resources.MatchPolicy == nil {
		t.Fatalf("the API server stored no default on the binding's matchResources (%+v); the test would not show that the default passes", resources)
	}
	inForce("the policy and the binding with the namespace selector of GKE Autopilot")
	storedBinding.Spec.MatchResources = &admissionregistrationv1.MatchResources{}
	if err := c.Update(ctx, storedBinding); err != nil {
		t.Fatal(err)
	}
	inForce("a binding whose matchResources narrows nothing")
	storedPolicy.Spec, storedBinding.Spec = shippedPolicy, shippedBinding
	for _, object := range []client.Object{storedPolicy, storedBinding} {
		if err := c.Update(ctx, object); err != nil {
			t.Fatal(err)
		}
	}

	// Each change and each change back gave another version, with the same uid.
	last := inForce("after each change is set back")
	if last.policy.UID != first.policy.UID || last.binding.UID != first.binding.UID ||
		last.policy.Generation <= first.policy.Generation || last.binding.Generation <= first.binding.Generation {
		t.Errorf("the versions after the changes are %+v and %+v, want the uids of %+v and %+v with a later generation", last.policy, last.binding, first.policy, first.binding)
	}

	// A binding that is deleted and made again has another uid.
	if err := c.Delete(ctx, binding); err != nil {
		t.Fatal(err)
	}
	if read := r.readUnattendedWritesPolicy(ctx, builtinTestNS); read.inForce() || !strings.Contains(read.notInForce, unattendedWritesBindingKind+" ") {
		t.Errorf("without the binding: %+v, want not in force, naming the %s", read, unattendedWritesBindingKind)
	}
	binding.ResourceVersion, binding.UID = "", ""
	if err := c.Create(ctx, binding); err != nil {
		t.Fatal(err)
	}
	if again := inForce("the binding made again"); again.binding.UID == last.binding.UID {
		t.Errorf("the binding made again has the uid of the deleted one: %s", again.binding.UID)
	}
}

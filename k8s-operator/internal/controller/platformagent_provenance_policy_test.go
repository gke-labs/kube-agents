package controller

import (
	"context"
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The ProvenancePolicy condition follows the cluster on every pass: True
// while the policy and its binding hold as shipped, False in the same pass
// once either is gone or loosened, and True again once restored. It is never
// kept from a pass before, and it is what the PlatformAgent stores.
func TestTheProvenancePolicyConditionFollowsThePolicyEveryPass(t *testing.T) {
	ctx := context.Background()
	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	agent := hermesCronAgent("", 0)
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, policy, binding).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	r.self.name = testOperatorUsername

	stored := func() *metav1.Condition {
		t.Helper()
		var got agentv1alpha1.PlatformAgent
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), &got); err != nil {
			t.Fatal(err)
		}
		return apimeta.FindStatusCondition(got.Status.Conditions, platformAgentConditionProvenancePolicy)
	}
	pass := func() *metav1.Condition {
		t.Helper()
		var cur agentv1alpha1.PlatformAgent
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), &cur); err != nil {
			t.Fatal(err)
		}
		r.reconcileProvenancePolicy(ctx, &cur)
		return stored()
	}
	if c := pass(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != provenancePolicyReasonInPlace {
		t.Fatalf("with the policy in place: %+v", c)
	}

	// Gone: False in one pass.
	if err := cl.Delete(ctx, binding.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	if c := pass(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != provenancePolicyReasonMissing || !strings.Contains(c.Message, "not in the cluster") {
		t.Fatalf("with the binding gone: %+v", c)
	}

	// Back: True again.
	restored := binding.DeepCopy()
	restored.ResourceVersion = ""
	if err := cl.Create(ctx, restored); err != nil {
		t.Fatal(err)
	}
	if c := pass(); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("with the binding back: %+v", c)
	}

	// Loosened (a binding narrowed to one namespace, as a lane test would):
	// False in one pass.
	var b admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := cl.Get(ctx, client.ObjectKey{Name: agentScheduleProvenancePolicyName}, &b); err != nil {
		t.Fatal(err)
	}
	b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{
		MatchLabels: map[string]string{"kubernetes.io/metadata.name": "prov-test"}}}
	if err := cl.Update(ctx, &b); err != nil {
		t.Fatal(err)
	}
	if c := pass(); c == nil || c.Status != metav1.ConditionFalse || !strings.Contains(c.Message, "narrows") {
		t.Fatalf("with the binding narrowed: %+v", c)
	}
}

package controller

import (
	"context"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The controller refuses a restricted spec.security.serviceAccountName before
// step 3, as it refuses one the operator mints for another workload: the
// agent parks Degraded under RestrictedServiceAccountName, no ServiceAccount
// of that name is written (above all, not with the broker's Workload Identity
// annotation), and no broker or agent Deployment is rendered.
func TestARestrictedServiceAccountNameParksBeforeAnyServiceAccountIsWritten(t *testing.T) {
	agent := brokerPodAgent()
	if agent.Spec.Security == nil {
		agent.Spec.Security = &agentv1alpha1.SecuritySpec{}
	}
	agent.Spec.Security.ServiceAccountName = "cluster-admin"
	agent.Spec.Security.ServiceAccountAnnotations = map[string]string{
		"iam.gke.io/gcp-service-account": "broker@p.iam.gserviceaccount.com",
	}
	if ReservedServiceAccountOverride(agent) != "" {
		t.Fatal("the name is also an operator ServiceAccount; the case can't tell the two refusals apart")
	}
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	key := types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
		t.Fatalf("a refusal is a Degraded status, not a reconcile error: %v", err)
	}

	sa := &corev1.ServiceAccount{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "cluster-admin", Namespace: agent.Namespace}, sa); err == nil {
		t.Fatalf("a ServiceAccount named %q was written, annotations %v", sa.Name, sa.Annotations)
	} else if !errors.IsNotFound(err) {
		t.Fatalf("get: %v", err)
	}
	var deployments appsv1.DeploymentList
	if err := cl.List(ctx, &deployments); err != nil {
		t.Fatal(err)
	}
	for _, d := range deployments.Items {
		t.Errorf("Deployment %s was rendered for an agent parked on its ServiceAccount", d.Name)
	}

	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, key, got); err != nil {
		t.Fatal(err)
	}
	if got.Status.Phase != "Degraded" {
		t.Errorf("phase %q, want Degraded", got.Status.Phase)
	}
	ready := meta.FindStatusCondition(got.Status.Conditions, "Ready")
	if ready == nil || ready.Reason != reasonRestrictedServiceAccount {
		t.Fatalf("Ready condition %+v, want reason %s", ready, reasonRestrictedServiceAccount)
	}
	if ready.Message != RestrictedServiceAccountMessage("cluster-admin") {
		t.Errorf("message %q, want the webhook's %q", ready.Message, RestrictedServiceAccountMessage("cluster-admin"))
	}
}

// RestrictedServiceAccountOverride answers for exactly the names
// RestrictedServiceAccountName does, and only when the override is set.
func TestRestrictedServiceAccountOverrideFollowsTheName(t *testing.T) {
	for _, tc := range []struct {
		name string
		want bool
	}{
		{"cluster-admin", true},
		{"system:admin", true},
		{"", false},
		{"cluster-admins", false},
		{"my-broker", false},
	} {
		agent := brokerPodAgent()
		agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: tc.name}
		if got := RestrictedServiceAccountOverride(agent) != ""; got != tc.want {
			t.Errorf("%q: refused %v, want %v", tc.name, got, tc.want)
		}
		if got := RestrictedServiceAccountName(tc.name); got != tc.want {
			t.Errorf("%q: RestrictedServiceAccountName %v, want %v", tc.name, got, tc.want)
		}
	}
	agent := brokerPodAgent()
	agent.Spec.Security = nil
	if RestrictedServiceAccountOverride(agent) != "" {
		t.Error("an agent with no security spec is refused")
	}
}

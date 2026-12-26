package webhook

import (
	"context"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// The webhook and the controller apply one rule to
// spec.security.serviceAccountName: the webhook refuses exactly the names
// controller.RestrictedServiceAccountName holds restricted, with the
// controller's message.
func TestTheWebhookRefusesTheRestrictedServiceAccountNamesTheControllerParksOn(t *testing.T) {
	val := &PlatformAgentCustomValidator{}
	for _, name := range []string{"cluster-admin", "system:admin", "cluster-admins", "Cluster-Admin", "admin", "system:serviceaccount", "default", "my-broker"} {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				AgentSpec: agentv1alpha1.AgentSpec{Security: &agentv1alpha1.SecuritySpec{ServiceAccountName: name}},
			},
		}
		_, err := val.ValidateCreate(context.Background(), agent)
		refused := err != nil && strings.Contains(err.Error(), controller.RestrictedServiceAccountMessage(name))
		if want := controller.RestrictedServiceAccountName(name); refused != want {
			t.Errorf("%q: refused with the restricted message %v, controller says restricted %v (err %v)", name, refused, want, err)
		}
	}
}

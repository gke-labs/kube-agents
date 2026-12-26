package webhook

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The admission half of the gateway pod's container names (#9120). A CR
// container under one of the operator's fixed container names, on either
// list, is refused at its name. A sidecar named hermes-bridge is the declared
// bridge and is admitted. A staging name is admitted: only the render knows
// whether it collides.
func TestOperatorContainerNamesAreReserved(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	c := func(name string) corev1.Container {
		return corev1.Container{Name: name, Image: "example.com/" + name + ":1"}
	}

	for _, tc := range []struct {
		name string
		dep  *agentv1alpha1.DeploymentSpec
		path string // empty means admitted
	}{
		{"an init container under fluent-bit", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{c("prep"), c("fluent-bit")}}, "spec.deployment.initContainers[1].name"},
		{"an init container under sandbox-credential-cleanup", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{c("sandbox-credential-cleanup")}}, "spec.deployment.initContainers[0].name"},
		{"an init container under hermes-bridge", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{c("hermes-bridge")}}, "spec.deployment.initContainers[0].name"},
		{"a sidecar under platform-agent", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c("platform-agent")}}, "spec.deployment.sidecars[0].name"},
		{"a sidecar under agent-api-auth", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c("logger"), c("agent-api-auth")}}, "spec.deployment.sidecars[1].name"},
		{"a sidecar under sandbox-ssh-key", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c("sandbox-ssh-key")}}, "spec.deployment.sidecars[0].name"},
		{"a sidecar under platform-agent-dashboard", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c("platform-agent-dashboard")}}, "spec.deployment.sidecars[0].name"},
		{"the declared bridge sidecar", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c("hermes-bridge")}}, ""},
		{"an init container under a staging name", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{c("stage-x")}}, ""},
		{"containers under free names", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{c("prep")}, Sidecars: []corev1.Container{c("logger")}}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, gatewayVolumesTestAgent(tc.dep))
			if tc.path == "" {
				if err != nil {
					t.Fatalf("refused: %v", err)
				}
				return
			}
			assertFieldError(t, err, tc.path)
			if !strings.Contains(err.Error(), "the operator renders a container of this name") {
				t.Errorf("the refusal does not say why: %v", err)
			}
		})
	}
}

// The ratchet: an update keeping an entry under an operator name that the
// stored object has on the same list is admitted with a warning naming
// ContainersDropped. One the update adds, or one the stored object had on the
// other list, is refused.
func TestOperatorContainerNamesRatchet(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	c := func(name string) corev1.Container {
		return corev1.Container{Name: name, Image: "example.com/" + name + ":1"}
	}
	withInit := func(cs ...corev1.Container) *agentv1alpha1.PlatformAgent {
		return gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{InitContainers: cs})
	}
	withSidecars := func(cs ...corev1.Container) *agentv1alpha1.PlatformAgent {
		return gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{Sidecars: cs})
	}

	for _, tc := range []struct {
		name     string
		old, new *agentv1alpha1.PlatformAgent
		path     string // the refusal's field; empty means admitted with a warning
	}{
		{"an init container kept", withInit(c("fluent-bit")), withInit(c("prep"), c("fluent-bit")), ""},
		{"a sidecar kept", withSidecars(c("platform-agent")), withSidecars(c("platform-agent")), ""},
		{"an init container the update adds", withInit(c("prep")), withInit(c("prep"), c("fluent-bit")), "spec.deployment.initContainers[1].name"},
		{"a sidecar the stored object had as an init container", withInit(c("fluent-bit")), withSidecars(c("fluent-bit")), "spec.deployment.sidecars[0].name"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.new.Labels = map[string]string{"touched": "yes"}
			warnings, err := val.ValidateUpdate(ctx, tc.old, tc.new)
			if tc.path != "" {
				assertFieldError(t, err, tc.path)
				return
			}
			if err != nil {
				t.Fatalf("an update keeping a stored entry was refused: %v", err)
			}
			var warned bool
			for _, w := range warnings {
				if strings.Contains(w, "the operator renders a container named") && strings.Contains(w, "ContainersDropped") {
					warned = true
				}
			}
			if !warned {
				t.Errorf("the kept entry was admitted without the warning: %q", warnings)
			}
		})
	}
}

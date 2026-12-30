package webhook

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func claimVol(name, claim string) corev1.Volume {
	return corev1.Volume{Name: name, VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim}}}
}

// A volume source naming a claim the operator or the chart manages for
// another component is refused at its field: a persistentVolumeClaim volume on
// either list, or a storage. The agent's own claims and a claim of its own are
// admitted.
func TestVolumeSourcesNamingAManagedClaimAreRefused(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	for _, tc := range []struct {
		name string
		dep  *agentv1alpha1.DeploymentSpec
		path string // the refusal's field; empty means admitted
	}{
		{"an extra volume naming the sandbox's data claim", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "data-test-agent-shell-0")},
		}, "spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName"},
		{"an extra volume naming the sandbox's sshd claim", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "sshd-test-agent-shell-0")},
		}, "spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName"},
		{"a sidecar volume naming a bus claim", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{claimVol("ok", "mine"), claimVol("v", "data-test-agent-a2a-nats-2")},
		}, "spec.deployment.sidecarVolumes[1].persistentVolumeClaim.claimName"},
		{"an extra volume naming a bus staging claim", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "test-agent-bus-stage-1-1")},
		}, "spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName"},
		{"an extra volume naming the report seed clone", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "test-agent-report-seed-clone")},
		}, "spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName"},
		{"a sidecar volume naming the report seed clone", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{claimVol("v", "test-agent-report-seed-clone")},
		}, "spec.deployment.sidecarVolumes[0].persistentVolumeClaim.claimName"},
		{"a storage named like the report seed clone", &agentv1alpha1.DeploymentSpec{
			Storages: []agentv1alpha1.StorageSpec{{Name: "test-agent-report-seed-clone"}},
		}, "spec.deployment.storages[0].name"},
		{"another agent's sandbox claim", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "data-other-shell-0")},
		}, "spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName"},
		{"a storage named like the chart's claim", &agentv1alpha1.DeploymentSpec{
			Storages: []agentv1alpha1.StorageSpec{{Name: "cache"}, {Name: "data-hindsight-postgresql-0"}},
		}, "spec.deployment.storages[1].name"},
		{"the agent's own data claim", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "test-agent-data")},
		}, ""},
		{"the system metadata claim", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{claimVol("v", "system-metadata")},
		}, ""},
		{"a claim of its own and a plain storage", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{claimVol("v", "my-shell-claim")},
			Storages:     []agentv1alpha1.StorageSpec{{Name: "cache"}},
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, gatewayVolumesTestAgent(tc.dep))
			if tc.path != "" {
				assertFieldError(t, err, tc.path)
				if err != nil && !strings.Contains(err.Error(), "managed by the operator or the chart for another component") {
					t.Errorf("the refusal does not say why: %v", err)
				}
				return
			}
			if err != nil {
				t.Errorf("refused: %v", err)
			}
		})
	}
}

// An update that keeps an entry the stored object already had is admitted
// with a warning, on each field; one that adds a new entry is refused, as is
// a stored claim moved to the other volume list.
func TestAStoredManagedClaimEntryIsAdmittedWithAWarning(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	stored := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
		ExtraVolumes:   []corev1.Volume{claimVol("v", "data-test-agent-shell-0")},
		SidecarVolumes: []corev1.Volume{claimVol("b", "data-test-agent-a2a-nats-0")},
		Storages:       []agentv1alpha1.StorageSpec{{Name: "data-hindsight-postgresql-0"}},
	})

	kept := stored.DeepCopy()
	kept.Spec.Deployment.Image = "example.com/agent:2"
	warnings, err := val.ValidateUpdate(ctx, stored, kept)
	if err != nil {
		t.Fatalf("an update keeping the stored entries is refused: %v", err)
	}
	for _, path := range []string{
		"spec.deployment.extraVolumes[0].persistentVolumeClaim.claimName",
		"spec.deployment.sidecarVolumes[0].persistentVolumeClaim.claimName",
		"spec.deployment.storages[0].name",
	} {
		found := false
		for _, w := range warnings {
			if strings.HasPrefix(w, path+":") && strings.Contains(w, "no longer mounts it") {
				found = true
			}
		}
		if !found {
			t.Errorf("no warning for the stored entry at %s: %v", path, warnings)
		}
	}

	added := stored.DeepCopy()
	added.Spec.Deployment.ExtraVolumes = append(added.Spec.Deployment.ExtraVolumes, claimVol("w", "sshd-test-agent-shell-0"))
	_, err = val.ValidateUpdate(ctx, stored, added)
	assertFieldError(t, err, "spec.deployment.extraVolumes[1].persistentVolumeClaim.claimName")

	moved := stored.DeepCopy()
	moved.Spec.Deployment.SidecarVolumes = append(moved.Spec.Deployment.SidecarVolumes, claimVol("v", "data-test-agent-shell-0"))
	moved.Spec.Deployment.ExtraVolumes = nil
	_, err = val.ValidateUpdate(ctx, stored, moved)
	assertFieldError(t, err, "spec.deployment.sidecarVolumes[1].persistentVolumeClaim.claimName")
}

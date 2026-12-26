package controller

import (
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus CA bundle's volume name and mount path are the operator's in the
// agent pod (#3698). The pod already carries a volume named a2a-nats-ca and the
// platform-agent container already mounts it at /etc/a2a-nats-ca, so a CR
// volume under that name, or an extraVolumeMounts or storages entry at that
// path, renders a
// Deployment the API server refuses (a duplicate volume name, or a duplicate
// mountPath in one container), and every reconcile of the CR wedges with
// nothing in status. The render drops the CR's entries; the webhook refuses
// them and says why.
//
// Unlike the bus token, the bundle is public: a sidecar mounting it by name is
// legitimate and stays. The reservation blocks shadowing and the path, not use.
func TestTheBusCABundleVolumeAndPathCannotBeShadowed(t *testing.T) {
	const (
		userCerts   = "my-certs"
		bridgeName  = "my-bridge"
		otherCAPath = "/opt/bus-ca"
		keptPath    = "/etc/ssl/my-certs"
	)
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{
			{Name: userCerts, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
			{Name: a2aNATSCABundleVolumeName, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
		},
		SidecarVolumes: []corev1.Volume{
			{Name: a2aNATSCABundleVolumeName, VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: "not-the-bus-ca"}},
			}},
		},
		ExtraVolumeMounts: []corev1.VolumeMount{
			{Name: userCerts, MountPath: a2aNATSCABundleMountDir},
			// Under the path: a file over the bundle's certificate.
			{Name: userCerts, MountPath: a2aNATSCABundleMountDir + "/" + a2aNATSCACertKey, SubPath: a2aNATSCACertKey},
			// Above it: a parent that hides it.
			{Name: userCerts, MountPath: "/etc"},
			// Beside it, and kept.
			{Name: userCerts, MountPath: keptPath},
		},
		// A storage renders its own mount into the same container.
		Storages: []agentv1alpha1.StorageSpec{{Name: "ca-store", MountPath: a2aNATSCABundleMountDir + "/"}},
		Sidecars: []corev1.Container{{
			Name:         bridgeName,
			Image:        "example/bridge",
			VolumeMounts: []corev1.VolumeMount{{Name: a2aNATSCABundleVolumeName, MountPath: otherCAPath, ReadOnly: true}},
		}},
	}
	pod := buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{})

	var named []corev1.Volume
	for _, v := range pod.Spec.Volumes {
		if v.Name == a2aNATSCABundleVolumeName {
			named = append(named, v)
		}
	}
	if len(named) != 1 {
		t.Fatalf("the pod carries %d volumes named %s, want exactly 1: a CR entry survived the render, "+
			"and two volumes with one name is a Deployment the API server refuses", len(named), a2aNATSCABundleVolumeName)
	}
	if named[0].ConfigMap == nil || named[0].ConfigMap.Name != a2aNATSCABundleName(agent) {
		t.Errorf("the pod's %s volume is %+v, not the operator's ConfigMap %s", a2aNATSCABundleVolumeName, named[0], a2aNATSCABundleName(agent))
	}

	for _, c := range append(append([]corev1.Container{}, pod.Spec.Containers...), pod.Spec.InitContainers...) {
		var at []corev1.VolumeMount
		for _, m := range c.VolumeMounts {
			if agentv1alpha1.A2ANATSCAMountPathOverlaps(m.MountPath) {
				at = append(at, m)
			}
		}
		if len(at) > 1 {
			t.Errorf("container %s mounts %d volumes at, under or above %s, want at most 1 (the operator's): a duplicate is refused by the API server, and a nested or parent mount replaces or hides the bundle: %+v",
				c.Name, len(at), a2aNATSCABundleMountDir, at)
		}
		if len(at) == 1 && at[0].Name != a2aNATSCABundleVolumeName {
			t.Errorf("container %s mounts %s at %s, not the operator's bundle", c.Name, at[0].Name, a2aNATSCABundleMountDir)
		}
	}

	agentContainer := containerByName(t, pod.Spec.Containers, a2aAgentContainerName)
	var mounted bool
	for _, m := range agentContainer.VolumeMounts {
		if m.Name == a2aNATSCABundleVolumeName && m.MountPath == a2aNATSCABundleMountDir {
			mounted = true
		}
	}
	if !mounted {
		t.Errorf("the platform-agent container lost its bundle mount: %+v", agentContainer.VolumeMounts)
	}

	// The public half: a sidecar's by-name mount of the bundle stays, at the
	// path it asked for.
	bridge := containerByName(t, pod.Spec.Containers, bridgeName)
	var kept bool
	for _, m := range bridge.VolumeMounts {
		if m.Name == a2aNATSCABundleVolumeName && m.MountPath == otherCAPath {
			kept = true
		}
	}
	if !kept {
		t.Errorf("the sidecar's by-name mount of the bundle was dropped; the bundle is public and that mount is legitimate: %+v", bridge.VolumeMounts)
	}

	var keptMount bool
	for _, m := range agentContainer.VolumeMounts {
		if m.Name == userCerts && m.MountPath == keptPath {
			keptMount = true
		}
	}
	if !keptMount {
		t.Errorf("the extraVolumeMounts entry beside the bundle's path, at %s, was dropped: %+v", keptPath, agentContainer.VolumeMounts)
	}

	// And the CR says what was left out, on VolumesDropped, entry by entry.
	if got := volumesDroppedReason(agent, noPluginVolumes); got != caBundleDroppedReason {
		t.Errorf("VolumesDropped reason = %q, want %q", got, caBundleDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes)
	for _, want := range []string{
		`spec.deployment.extraVolumes[1] "a2a-nats-ca"`,
		`spec.deployment.sidecarVolumes[0] "a2a-nats-ca"`,
		`spec.deployment.extraVolumeMounts[0] "my-certs" (mountPath /etc/a2a-nats-ca)`,
		`spec.deployment.extraVolumeMounts[1] "my-certs" (mountPath /etc/a2a-nats-ca/ca.crt)`,
		`spec.deployment.extraVolumeMounts[2] "my-certs" (mountPath /etc)`,
		`spec.deployment.storages[0] "ca-store" (mountPath /etc/a2a-nats-ca/)`,
	} {
		if !strings.Contains(msg, want) {
			t.Errorf("VolumesDropped message does not name %s: %q", want, msg)
		}
	}
	if strings.Contains(msg, keptPath) || strings.Contains(msg, otherCAPath) {
		t.Errorf("VolumesDropped message names an entry the render kept: %q", msg)
	}
}

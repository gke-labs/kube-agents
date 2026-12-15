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
	"maps"
	"slices"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestRenderDropsVolumesWithTheNameOfAnOperatorSecret is the render half of
// the name rule of the volume refusals
// (agentv1alpha1.IsOperatorCredentialSecretName). A volume of
// spec.deployment that names a Secret with the form of one that the operator
// writes for its own workloads stays out of the pod, together with
// each mount that names it, on each surface a mount can come from: for both
// families (the bus credentials, the inference gateway's caller keys), with
// the agent's own name or another name in front, as a secret volume and as a
// projected source. A Secret with another name stays.
//
// Literal Secret names, so a rename of the operator's names fails here on
// behaviour.
func TestRenderDropsVolumesWithTheNameOfAnOperatorSecret(t *testing.T) {
	dropped := map[string]corev1.VolumeSource{
		"own-caller-key":      busSourceSecretVolume("test-agent-inference-key-agent"),
		"other-caller-key":    busSourceSecretVolume("other-agent-inference-key-curator"),
		"caller-key-map":      busSourceSecretVolume("litellm-caller-keys"),
		"caller-key-bundle":   busSourceSecretProjection("test-agent-inference-key-tier-unattended"),
		"other-bus-creds":     busSourceSecretVolume("other-agent-a2a-nats-creds"),
		"other-signing-seeds": busSourceSecretProjection("other-agent-a2a-task-signing-key"),
	}
	kept := map[string]corev1.VolumeSource{
		"my-tls":            busSourceSecretVolume("my-tls"),
		"no-class":          busSourceSecretVolume("test-agent-inference-key-"),
		"no-name-in-front":  busSourceSecretVolume("-a2a-nats-creds"),
		"my-tls-projection": busSourceSecretProjection("my-tls"),
	}
	lists := []string{"sidecarVolumes", "extraVolumes"}
	for _, list := range lists {
		t.Run(list, func(t *testing.T) {
			var volumes []corev1.Volume
			var mounts []corev1.VolumeMount
			for _, set := range []map[string]corev1.VolumeSource{dropped, kept} {
				for _, name := range slices.Sorted(maps.Keys(set)) {
					volumes = append(volumes, corev1.Volume{Name: name, VolumeSource: set[name]})
					mounts = append(mounts, corev1.VolumeMount{Name: name, MountPath: "/mnt/" + name, ReadOnly: true})
				}
			}
			agent := a2aTestAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Sidecars:          []corev1.Container{{Name: "hermes-bridge", Image: "bridge:dev", VolumeMounts: slices.Clone(mounts)}},
				InitContainers:    []corev1.Container{{Name: "peek", Image: "busybox", VolumeMounts: slices.Clone(mounts)}},
				ExtraVolumeMounts: slices.Clone(mounts),
			}
			if list == "sidecarVolumes" {
				agent.Spec.Deployment.SidecarVolumes = volumes
			} else {
				agent.Spec.Deployment.ExtraVolumes = volumes
			}
			pt := buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{})
			holders := busSourceHolders(pt.Spec)

			for name := range dropped {
				if v := podVolume(pt, name); v != nil {
					t.Errorf("user volume %q reached the pod: %+v; its Secret has the name of one that the operator writes for its own workloads", name, v)
				}
				if got := holders[name]; len(got) != 0 {
					t.Errorf("containers %v still mount %q; the volume is gone, so the API server refuses this Deployment", got, name)
				}
			}
			wantHolders := []string{"peek", "platform-agent", "platform-agent-dashboard", "hermes-bridge"}
			for name := range kept {
				if podVolume(pt, name) == nil {
					t.Errorf("the pod lost user volume %q; the name rule is wider than the form of an operator Secret", name)
				}
				for _, want := range wantHolders {
					if !slices.Contains(holders[name], want) {
						t.Errorf("%q is mounted by %v, want %s among them", name, holders[name], want)
					}
				}
			}
			// The CR's own slices are the manager's cached copy.
			if n := len(agent.Spec.Deployment.SidecarVolumes) + len(agent.Spec.Deployment.ExtraVolumes); n != len(dropped)+len(kept) {
				t.Errorf("the CR has %d user volumes after the render, want %d; the strip edited the cached CR", n, len(dropped)+len(kept))
			}
		})
	}
}

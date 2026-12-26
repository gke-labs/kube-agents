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

// TestTheBusCredentialSourceHelpersFindAnInferenceKeyNameByThemselves holds
// the answer of a2aHasBusCredentialRoute for a volume whose Secret has the
// name of an inference key Secret, through the two helpers that the render
// calls with it: the name set whose mounts go (a2aBusCredentialVolumeNames)
// and the volume strip (a2aStripBusCredentialSources).
//
// In the render, another reader of the name runs first for such a volume:
// InferenceKeySources leaves the volume and each mount of it out before the
// render reads these two helpers. So a render test with such a name passes
// also when a2aHasBusCredentialRoute stops finding it (the inference cases of
// TestRenderDropsVolumesWithTheNameOfAnOperatorSecret reach that reader).
// This test calls the helpers with the CR alone, so the first reader is not
// in its path. It also holds that the two readers agree on each name here.
//
// The agent's own name comes from inferenceKeySecretName, and the other names
// are literals, so a change of the name's form fails here.
func TestTheBusCredentialSourceHelpersFindAnInferenceKeyNameByThemselves(t *testing.T) {
	found := map[string]corev1.VolumeSource{
		"own-caller-key":    busSourceSecretVolume(inferenceKeySecretName(a2aTestAgent(), "agent")),
		"other-caller-key":  busSourceSecretVolume("other-agent-inference-key-curator"),
		"caller-key-map":    busSourceSecretVolume("litellm-caller-keys"),
		"caller-key-bundle": busSourceSecretProjection("other-agent-inference-key-tier-unattended"),
	}
	notFound := map[string]corev1.VolumeSource{
		"my-tls":            busSourceSecretVolume("my-tls"),
		"no-class":          busSourceSecretVolume("test-agent-inference-key-"),
		"my-tls-projection": busSourceSecretProjection("my-tls"),
	}
	for name, source := range found {
		vol := corev1.Volume{Name: name, VolumeSource: source}
		if !a2aHasBusCredentialRoute(vol) {
			t.Errorf("a2aHasBusCredentialRoute(%q) = false; its Secret has the name of an inference key Secret", name)
		}
		if len(InferenceKeySources(vol)) == 0 {
			t.Errorf("InferenceKeySources(%q) is empty; the two readers of the name do not agree", name)
		}
	}
	for name, source := range notFound {
		vol := corev1.Volume{Name: name, VolumeSource: source}
		if a2aHasBusCredentialRoute(vol) {
			t.Errorf("a2aHasBusCredentialRoute(%q) = true; its Secret has the name of no operator Secret", name)
		}
		if got := InferenceKeySources(vol); len(got) != 0 {
			t.Errorf("InferenceKeySources(%q) = %+v; the two readers of the name do not agree", name, got)
		}
	}

	wantDropped := slices.Sorted(maps.Keys(found))
	wantKept := slices.Sorted(maps.Keys(notFound))
	for _, list := range []string{"sidecarVolumes", "extraVolumes"} {
		t.Run(list, func(t *testing.T) {
			var volumes []corev1.Volume
			for _, set := range []map[string]corev1.VolumeSource{found, notFound} {
				for _, name := range slices.Sorted(maps.Keys(set)) {
					volumes = append(volumes, corev1.Volume{Name: name, VolumeSource: set[name]})
				}
			}
			agent := a2aTestAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
			if list == "sidecarVolumes" {
				agent.Spec.Deployment.SidecarVolumes = volumes
			} else {
				agent.Spec.Deployment.ExtraVolumes = volumes
			}

			if got := slices.Sorted(maps.Keys(a2aBusCredentialVolumeNames(agent))); !slices.Equal(got, wantDropped) {
				t.Errorf("a2aBusCredentialVolumeNames = %v, want %v; the render strips the mounts of this set", got, wantDropped)
			}
			var kept []string
			for _, v := range a2aStripBusCredentialSources(volumes) {
				kept = append(kept, v.Name)
			}
			slices.Sort(kept)
			if !slices.Equal(kept, wantKept) {
				t.Errorf("a2aStripBusCredentialSources keeps %v, want %v", kept, wantKept)
			}
		})
	}
}

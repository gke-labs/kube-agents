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
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The schedule destinations table
// (docs/designs/scheduling-on-profiles.md, "A destination override per
// schedule"): the channels a built-in schedule's reports post to instead of
// the home channel, in a ConfigMap the operator owns and mounts as a
// directory in the A2A gateway pod and, for the Hermes bridge, in the agent
// pod. It is the home-channel projection's shape
// (platformagent_home_channel_record.go) with two differences: it is mounted
// for any chat backend on the gateway, the gateway's Teams backend included,
// and in the agent pod only the bridge mounts it, never the agent container.
// Nothing but the operator writes it. The Hermes bridge's incident route
// reads it (a2a/hermes-bridge/report_incident_destinations.go), and so does
// the gateway's delivery of a scheduled report
// (a2a/gateway/schedule_destinations.go); a test of each holds its path to
// the directory and key below. No API field fills it yet, so the table is
// always the empty document.
const (
	// scheduleDestinationsSuffix names the ConfigMap after the agent.
	scheduleDestinationsSuffix = "-schedule-destinations"
	// One key, so one file: a reader sees the whole table or the previous
	// whole table across a kubelet refresh, never half of each.
	scheduleDestinationsKey = "destinations.json"
	// The table with no entry: a JSON object (schedule name to platform to
	// channel), so a reader that decodes strictly takes it as it takes a
	// filled one.
	scheduleDestinationsEmptyDocument = "{}"
	scheduleDestinationsVolumeName    = "schedule-destinations"
	// World-readable: the bridge runs as the agent's user, not root.
	scheduleDestinationsFileMode int32 = 0444
	// Where each reader finds the directory: beside the home-channel
	// projection's in both pods.
	agentScheduleDestinationsDir      = "/etc/kube-agents/schedule-destinations"
	a2aGatewayScheduleDestinationsDir = "/etc/a2a/schedule-destinations"
	// The ConfigMap's component label, the home-channel projection's.
	scheduleDestinationsComponent = "gateway"
)

// scheduleDestinationsName is the table ConfigMap's name.
func scheduleDestinationsName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + scheduleDestinationsSuffix
}

// buildScheduleDestinations is the table for this pass. The operator owns the
// data, so a hand edit of the document is rewritten on the next pass.
func buildScheduleDestinations(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{Name: scheduleDestinationsName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, scheduleDestinationsComponent)},
		Data:       map[string]string{scheduleDestinationsKey: scheduleDestinationsEmptyDocument},
	}
}

// scheduleDestinationsMounted reports whether the pods mount the table: the
// gateway holds a chat backend, any of the three. It is wider than
// a2aHomeChannelProjected, which leaves Teams out.
func scheduleDestinationsMounted(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aSlackArmed(agent) || a2aChatArmed(agent) || a2aTeamsArmed(agent)
}

// scheduleDestinationsVolume mounts the table as a directory: Optional, so a
// pod under an operator that has not written it yet starts with an empty
// directory instead of waiting in ContainerCreating; no subPath, so the
// kubelet refreshes the file in place and a change rolls no pod.
func scheduleDestinationsVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: scheduleDestinationsVolumeName,
		VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: scheduleDestinationsName(agent)},
				Optional:             ptr.To(true),
				DefaultMode:          ptr.To(scheduleDestinationsFileMode),
			},
		},
	}
}

// scheduleDestinationsMount is the read-only directory mount of the table at
// dir, in the gateway container and in the bridge's.
func scheduleDestinationsMount(dir string) corev1.VolumeMount {
	return corev1.VolumeMount{Name: scheduleDestinationsVolumeName, MountPath: dir, ReadOnly: true}
}

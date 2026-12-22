/*
Copyright 2026 The Kube Agents Authors.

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
	"encoding/json"
	"slices"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentScheduleReasonHermesStillRunning is Submitted=False on an admitted
// migrated schedule whose Hermes cron copy still runs: its run isn't
// submitted, so the job doesn't run twice (I-1020's transition).
const agentScheduleReasonHermesStillRunning = "HermesStillRunning"

// agentScheduleSkipHermesStillRunning counts a migrated slot dropped because
// its Hermes copy ran it.
const agentScheduleSkipHermesStillRunning = "hermes_still_running"

// hermesCronRemovalReleased is whether this release is at or after the one
// that removes Hermes cron (hermesCronRemovalSince): no Hermes copy is left
// to stand down, so nothing holds a migrated schedule.
func hermesCronRemovalReleased() bool {
	rMajor, rMinor, ok := hermesCronRowRelease(hermesCronRemovalSince)
	if !ok {
		return false
	}
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	return ok && !hermesCronBefore(major, minor, rMajor, rMinor)
}

// migratedYielded is whether sched's Hermes cron job stands down: its
// profile and job id are in the yield list the operator renders for agent
// (hermesCronYieldConfigMap's profiles map), which the agent applies. Until
// then the Hermes copy runs the job, so the schedule's run isn't submitted,
// and it never runs twice. Off not in effect renders no list, and a job Off
// leaves on Hermes (its yield withheld by a release or a bound) isn't in it.
// A list the PlatformAgent doesn't control, or that doesn't parse, is read as
// yielding nothing. From the release that removes Hermes cron, nothing holds.
// The agent reads the mounted list on its own sync, so a run may overlap the
// Hermes copy's for up to the kubelet's sync period once a job is listed.
func migratedYielded(ctx context.Context, c client.Reader, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	if hermesCronRemovalReleased() {
		return true, nil
	}
	if agent == nil {
		return false, nil
	}
	var cm corev1.ConfigMap
	switch err := c.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, &cm); {
	case apierrors.IsNotFound(err):
		return false, nil
	case err != nil:
		return false, err
	}
	if !metav1.IsControlledBy(&cm, agent) {
		return false, nil
	}
	var doc struct {
		Profiles map[string]struct {
			Yield []string `json:"yield"`
		} `json:"profiles"`
	}
	if json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc) != nil {
		return false, nil
	}
	return slices.Contains(doc.Profiles[sched.Spec.ProfileRef.Name].Yield, sched.Annotations[MigratedJobIDAnnotation]), nil
}

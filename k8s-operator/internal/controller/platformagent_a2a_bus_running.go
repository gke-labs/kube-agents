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
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// a2aBusRunningVersion is the NATS server version one bus server says it
// runs, from its /varz version. The image can't say: it is overridable (the
// chart's bus image, A2A_NATS_IMAGE, a mirror), and a tag needn't name a
// version. Down means the ordinal had no running pod to ask, and Err means
// it couldn't be read or reported no full version. Either way Version is
// unset rather than guessed.
type a2aBusRunningVersion struct {
	Pod     string
	Version a2aBusServerVersion
	// Reported is /varz's version as the server sent it.
	Reported string
	Down     bool
	Err      error
}

// readA2ABusRunningVersions reads each bus server's running version, one per
// ordinal of the StatefulSet, sorted by pod name. It uses the same fence as
// the /jsz views (listA2ABusOrdinals): only this StatefulSet's own ordinal
// pods are asked, each by its pod IP on the monitor port.
func (r *PlatformAgentReconciler) readA2ABusRunningVersions(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) ([]a2aBusRunningVersion, error) {
	ordinals, err := r.listA2ABusOrdinals(ctx, agent, sts)
	if err != nil {
		return nil, err
	}
	out := make([]a2aBusRunningVersion, 0, len(ordinals))
	for _, o := range ordinals {
		if o.Pod == nil {
			out = append(out, a2aBusRunningVersion{Pod: o.Name, Down: true})
			continue
		}
		out = append(out, r.a2aBusRunningVersionOf(ctx, agent, o.Pod))
	}
	return out, nil
}

// a2aBusRunningVersionOf reads one server's /varz. An answer whose
// server_name isn't the pod's is no answer, as for a reload (a2aBusVarz): an
// address reused by another pod mustn't speak for this one.
func (r *PlatformAgentReconciler) a2aBusRunningVersionOf(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pod *corev1.Pod) a2aBusRunningVersion {
	out := a2aBusRunningVersion{Pod: pod.Name}
	var varz a2aBusVarz
	var err error
	if r.busVarz != nil {
		varz, err = r.busVarz(ctx, agent, pod)
	} else {
		varz, err = a2aBusReadVarz(ctx, pod)
	}
	if err != nil {
		out.Err = err
		return out
	}
	if varz.Name != pod.Name {
		out.Err = fmt.Errorf("A2A bus pod %s answered as server %q", pod.Name, varz.Name)
		return out
	}
	out.Reported = varz.Version
	// Only the plain form a release reports counts. A pre-release or build
	// suffix isn't the release it names (2.12.0-RC.1 is not 2.12.0), and a
	// v prefix or a leading zero is no string nats-server sends.
	v, ok := parseA2ABusServerVersion(varz.Version)
	if !ok || varz.Version != v.String() {
		out.Err = fmt.Errorf("A2A bus pod %s reports version %q, not a full server version", pod.Name, varz.Version)
		return out
	}
	out.Version = v
	return out
}

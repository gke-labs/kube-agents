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

// platformagent_cluster_profile_available.go — the ClusterProfileAvailable
// condition (docs/designs/spec-chatops-gateway.md, "Sessions by default").
//
// On the session route the cluster AgentProfile is the profile a session's
// delegate tool hands a task for one cluster to, and so the one a fleet
// fan-out sends its children to. The chart ships that profile off
// (profiles.cluster.enabled), and the route does not turn it on. This
// condition tells an install on the session route whether a session has that
// profile to delegate to. The gateway offers a profile only once its agent
// card is on the directory, so the profile's CardPublished condition is what
// this one reads.

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// clusterProfileAvailableCondition is present while the route the
	// operator resolved is session, and absent on the platform route.
	clusterProfileAvailableCondition = "ClusterProfileAvailable"
	// clusterProfileAvailableReasonReady: the cluster profile's agent card is
	// published, so a session at a tier the profile allows can delegate to it.
	clusterProfileAvailableReasonReady = "ClusterProfileReady"
	// clusterProfileAvailableReasonNoClusterProfile: the agent's namespace has no
	// AgentProfile named cluster, or only one being deleted. The one reason
	// with a Warning event.
	clusterProfileAvailableReasonNoClusterProfile = "NoClusterProfile"
	// clusterProfileAvailableReasonNotReady: the profile exists and its
	// CardPublished condition isn't True. That condition says why: a card not
	// published yet, or published with its durables not synced.
	clusterProfileAvailableReasonNotReady = "ClusterProfileNotReady"

	// clusterProfileName is the chart's generic cluster AgentProfile,
	// rendered only under profiles.cluster.enabled
	// (charts/kube-agents/templates/profiles.yaml).
	clusterProfileName = "cluster"

	// The condition's messages: the namespace, then the profile name. A
	// message names no figure, so the condition is written when the state
	// changes and not on every pass.
	clusterProfileAvailableReadyMessage     = "the AgentProfile %[2]s in %[1]s has a published agent card: a session at a tier the profile allows can delegate a task for one cluster to it"
	clusterProfileAvailableNoProfileMessage = "the default route is session and namespace %[1]s has no AgentProfile named %[2]s, so a session's delegate tool doesn't offer %[2]s and a delegation to it is refused. Set the chart's profiles.cluster.enabled to true, or create an AgentProfile named %[2]s in %[1]s that declares the parameters project, location and cluster"
	clusterProfileAvailableNotReadyMessage  = "the default route is session and the AgentProfile %[2]s in %[1]s isn't ready; its CardPublished condition says why"
)

// syncClusterProfileAvailable writes the ClusterProfileAvailable condition on
// the session route: True while the cluster AgentProfile's card is published,
// and False otherwise. NoClusterProfile gets a Warning event once it is first
// stored. Off the session route the condition is removed, which reads no
// AgentProfile. On it, the condition is left as it is while the operator
// can't read AgentProfiles, since a cached read would start an informer that
// never syncs (installedProfileRows).
func (r *PlatformAgentReconciler) syncClusterProfileAvailable(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession {
		if meta.RemoveStatusCondition(&agent.Status.Conditions, clusterProfileAvailableCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	if r.agentProfilesUnreadable {
		return nil
	}
	status, reason, msg, err := r.clusterProfileAvailableState(ctx, agent)
	if err != nil {
		return err
	}
	prior := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition)
	first := prior == nil || prior.Reason != reason || prior.Message != msg
	if !meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: clusterProfileAvailableCondition, Status: status, Reason: reason,
		Message: msg, ObservedGeneration: agent.Generation,
	}) {
		return nil
	}
	// The event only once the condition is stored, as in syncSessionHarness:
	// a write that conflicts leaves the condition unstored, and the next pass
	// would read it as first and warn again.
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if first && reason == clusterProfileAvailableReasonNoClusterProfile {
		r.recordEvent(agent, corev1.EventTypeWarning, reason, msg)
	}
	return nil
}

// clusterProfileAvailableState is what ClusterProfileAvailable holds on the
// session route, from the AgentProfile named cluster in the agent's
// namespace: the namespace is the binding (boundAgentProfiles).
func (r *PlatformAgentReconciler) clusterProfileAvailableState(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (metav1.ConditionStatus, string, string, error) {
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: clusterProfileName}, &profile)
	switch {
	case err == nil && profile.DeletionTimestamp == nil:
		if agentProfileCardPublished(&profile) {
			return metav1.ConditionTrue, clusterProfileAvailableReasonReady, fmt.Sprintf(clusterProfileAvailableReadyMessage, agent.Namespace, clusterProfileName), nil
		}
		return metav1.ConditionFalse, clusterProfileAvailableReasonNotReady, fmt.Sprintf(clusterProfileAvailableNotReadyMessage, agent.Namespace, clusterProfileName), nil
	case err == nil, apierrors.IsNotFound(err), meta.IsNoMatchError(err):
		// Deleted, absent, or no AgentProfile CRD at all.
		return metav1.ConditionFalse, clusterProfileAvailableReasonNoClusterProfile, fmt.Sprintf(clusterProfileAvailableNoProfileMessage, agent.Namespace, clusterProfileName), nil
	default:
		return "", "", "", fmt.Errorf("read AgentProfile %s: %w", clusterProfileName, err)
	}
}

// agentProfileCardPublished reports obj an AgentProfile whose CardPublished
// condition is True.
func agentProfileCardPublished(obj client.Object) bool {
	p, ok := obj.(*agentv1alpha1.AgentProfile)
	return ok && meta.IsStatusConditionTrue(p.Status.Conditions, agentv1alpha1.AgentProfileConditionCardPublished)
}

// clusterProfileCardChanged passes an update to the cluster AgentProfile whose
// CardPublished condition turns True or stops being True. The AgentProfile
// reconciler writes that condition on passes that no spec change starts, so
// the generation predicate on the PlatformAgent's AgentProfile watch misses
// it, and ClusterProfileAvailable would wait for the next resync. Creates and
// deletes already pass that predicate.
func clusterProfileCardChanged() predicate.Predicate {
	return predicate.Funcs{
		UpdateFunc: func(e event.UpdateEvent) bool {
			if e.ObjectOld == nil || e.ObjectNew == nil || e.ObjectNew.GetName() != clusterProfileName {
				return false
			}
			return agentProfileCardPublished(e.ObjectOld) != agentProfileCardPublished(e.ObjectNew)
		},
		CreateFunc:  func(event.CreateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

/*
Copyright 2026 Google LLC.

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
	"errors"
	"fmt"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// One PlatformAgent per cluster is supported. The cluster's oldest
// PlatformAgent (clusterActiveAgentOf) is the active one. A PlatformAgent
// that is the active agent of its own namespace but not of the cluster is
// parked here, under its own Ready reason: it renders nothing below the park
// step and winds down (holdParkedInCluster). A newer agent in the same
// namespace as an older one is parked by the namespace rule first
// (parkIfNotActive), under that rule's reason. When the
// cluster's active agent is gone, the next oldest is the active agent, and a
// PlatformAgent's deletion enqueues every other one (enqueueOtherPlatformAgents),
// so it renders without waiting for its requeue.

// reasonAnotherPlatformAgentInCluster is Ready's reason on an agent parked
// by an older one in another namespace, one of
// agentv1alpha1.PlatformAgentParkedReasons().
const reasonAnotherPlatformAgentInCluster = agentv1alpha1.PlatformAgentParkedInCluster

// parkedInClusterHolds is what a PlatformAgent parked in the cluster does
// with what it already runs, as its status says it.
const parkedInClusterHolds = "this one renders nothing new and scales what it already runs to zero, its warm pools included; once their pods are gone its RBAC is removed, and its namespace keeps its network fences and profile quota"

// parkInCluster parks agent beside the cluster's active agent, active, in
// another namespace, winds down what agent runs (holdParkedInCluster), and
// says on its status which agent is active.
func (r *PlatformAgentReconciler) parkInCluster(ctx context.Context, agent, active *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) (bool, ctrl.Result, error) {
	msg := parkedInClusterMessage(agent, active)
	logf.FromContext(ctx).Info(msg)
	res, podsLeft, holdErr := r.holdParkedInCluster(ctx, agent, others)
	if podsLeft > 0 {
		msg += fmt.Sprintf(" %d of its pods are still terminating.", podsLeft)
	}
	if err := r.updateStatusDegraded(ctx, agent, reasonAnotherPlatformAgentInCluster, msg, brokerNotReconciled); err != nil {
		return true, ctrl.Result{}, err
	}
	// controller-runtime ignores a Result returned with an error, and warns
	// about the pair: a failing guardrail write requeues on the error's
	// backoff instead.
	if holdErr != nil {
		return true, ctrl.Result{}, holdErr
	}
	return true, res, nil
}

// holdParkedInCluster winds down a PlatformAgent parked by an older one in
// another namespace, as a park in its own namespace does (parkIfNotActive):
// after parkSettle from the first pass that found it parked, it scales its
// Deployments and StatefulSets to zero and deletes its Jobs and bus migration
// pods (windDownParkedAgent), scales its warm pools in its profile namespace
// to zero (windDownParkedProfilePools), and once their pods are gone it removes its RBAC
// (removeParkedAgentRBAC). others are the agents parked behind it in its own
// namespace, for the shared-name guard (parkedAgentMayTouch). It returns how
// many of its pods are left.
//
// Unlike a park in its own namespace, it keeps its fences, its profile quota
// and its network guardrails, and reconciles the guardrails each pass. A
// same-namespace park removes those because they widen or cap the active
// agent's pods in the namespace both share, and only while the active agent's
// own fence covers it. Here no other agent's fence covers this agent's
// namespace or its profile namespace, so removing them would leave those
// namespaces unfenced. Every object it acts on is in its own namespace or its
// own profile namespace, controlled by it, or a cluster-scoped name carrying
// its namespace and name: none is the active agent's.
func (r *PlatformAgentReconciler) holdParkedInCluster(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) (ctrl.Result, int, error) {
	// A guardrail error doesn't hold the wind-down back: it is returned
	// alongside the pass's result, so a guardrail write that keeps failing never leaves
	// the parked agent's workloads and RBAC in place.
	var guardErr error
	if err := r.reconcileAgentNetworkGuardrails(ctx, agent); err != nil {
		guardErr = fmt.Errorf("reconcile the network guardrails of parked PlatformAgent %s/%s: %w", agent.Namespace, agent.Name, err)
	}
	if r.clockNow().Sub(r.markParked(agent.UID)) < parkSettle {
		return ctrl.Result{RequeueAfter: parkWindDownRequeue}, 0, guardErr
	}
	podsLeft, err := r.windDownParkedAgent(ctx, agent, others)
	if err != nil {
		return ctrl.Result{}, 0, errors.Join(err, guardErr)
	}
	poolPods, err := r.windDownParkedProfilePools(ctx, agent, others)
	if err != nil {
		return ctrl.Result{}, 0, errors.Join(err, guardErr)
	}
	podsLeft += poolPods
	if podsLeft > 0 {
		return ctrl.Result{RequeueAfter: parkWindDownRequeue}, podsLeft, guardErr
	}
	if err := r.removeParkedAgentRBAC(ctx, agent, others); err != nil {
		return ctrl.Result{}, 0, errors.Join(err, guardErr)
	}
	return ctrl.Result{RequeueAfter: parkRequeue}, 0, guardErr
}

// windDownParkedProfilePools scales a cluster-parked agent's warm pools to
// zero and returns how many of their pods are left. The pools are Deployments
// in its profile namespace with no owner reference (another namespace from the
// agent's), so each is matched by this agent's labels and the worker
// component (agentLabelsMarkComponent), as deleteProfilePoolsExcept does. A
// pool whose labels an agent parked behind it in its namespace also matches
// (their namespace-and-name strings sharing their first 63 characters, #9512)
// is left alone: those agents share its profile namespace.
// The workers hold bus and broker credentials, so their pods count toward
// the wind-down: the agent's RBAC stays until they are gone. Read uncached:
// the profile namespace's Deployments aren't in the manager's cache.
func (r *PlatformAgentReconciler) windDownParkedProfilePools(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) (int, error) {
	profileNS := profileNamespaceName(agent)
	var pools appsv1.DeploymentList
	if err := r.a2aReader().List(ctx, &pools, client.InNamespace(profileNS),
		client.MatchingLabels{a2aComponentLabel: agentProfileWorkerComponent}); err != nil {
		return 0, fmt.Errorf("list the warm pools of parked PlatformAgent %s/%s: %w", agent.Namespace, agent.Name, err)
	}
	pods := 0
	for i := range pools.Items {
		pool := &pools.Items[i]
		if !agentLabelsMarkComponent(pool, agent, agentProfileWorkerComponent) || anotherAgentMarksPool(pool, others) {
			continue
		}
		if err := r.scaleToZero(ctx, pool, pool.Spec.Replicas); err != nil {
			return 0, err
		}
		n, err := r.podsSelectedBy(ctx, profileNS, pool.Spec.Selector)
		if err != nil {
			return 0, err
		}
		pods += n
	}
	return pods, nil
}

// anotherAgentMarksPool reports whether any of others carries the labels
// pool carries, so a label match alone can't tell whose pool it is.
func anotherAgentMarksPool(pool client.Object, others []agentv1alpha1.PlatformAgent) bool {
	for i := range others {
		if agentLabelsMarkComponent(pool, &others[i], agentProfileWorkerComponent) {
			return true
		}
	}
	return false
}

// parkedInClusterMessage says which agent is active and what this one does,
// and names a terminating active agent's finalizers: until they clear, this
// one stays parked.
func parkedInClusterMessage(agent, active *agentv1alpha1.PlatformAgent) string {
	key := platformAgentKey(active)
	msg := fmt.Sprintf("PlatformAgent %s is the cluster's active agent, created before this one; one PlatformAgent per cluster is supported, so %s. Its namespace's AgentProfiles aren't bound and its AgentSchedules don't fire. It becomes the active agent when %s is deleted, unless another older one remains.",
		key, parkedInClusterHolds, key)
	if !active.DeletionTimestamp.IsZero() {
		msg += fmt.Sprintf(" %s is being deleted and is waiting on finalizers %s.", key, strings.Join(active.Finalizers, ", "))
	}
	return msg
}

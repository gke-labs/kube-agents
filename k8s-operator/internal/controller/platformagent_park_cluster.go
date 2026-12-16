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
	"fmt"
	"strings"

	ctrl "sigs.k8s.io/controller-runtime"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// One PlatformAgent per cluster is supported. The cluster's oldest
// PlatformAgent (clusterActiveAgentOf) is the active one. A PlatformAgent
// that is the active agent of its own namespace but not of the cluster is
// parked here, under its own Ready reason: it renders nothing below the park
// step. A newer agent in the same namespace as an older one is parked by the
// namespace rule first (parkIfNotActive), under that rule's reason. When the
// cluster's active agent is gone, the next oldest is the active agent, and a
// PlatformAgent's deletion enqueues every other one (enqueueOtherPlatformAgents),
// so it renders without waiting for its requeue.

// reasonAnotherPlatformAgentInCluster is Ready's reason on an agent parked
// by an older one in another namespace.
const reasonAnotherPlatformAgentInCluster = "AnotherPlatformAgentInCluster"

// parkInCluster parks agent beside the cluster's active agent, active, in
// another namespace: what agent does with what it already runs is
// holdParkedInCluster's, and its status says which agent is active.
func (r *PlatformAgentReconciler) parkInCluster(ctx context.Context, agent, active *agentv1alpha1.PlatformAgent) (bool, ctrl.Result, error) {
	msg := parkedInClusterMessage(agent, active)
	logf.FromContext(ctx).Info(msg)
	res, holdErr := r.holdParkedInCluster(ctx, agent)
	if err := r.updateStatusDegraded(ctx, agent, reasonAnotherPlatformAgentInCluster, msg, brokerNotReconciled); err != nil {
		return true, ctrl.Result{}, err
	}
	return true, res, holdErr
}

// parkedInClusterHolds is what a PlatformAgent parked in the cluster does
// with what it already runs, as its status says it.
const parkedInClusterHolds = "this one renders nothing new and leaves what it already runs as it is, with its network guardrails kept"

// holdParkedInCluster is what a PlatformAgent parked in the cluster does
// with what it already runs: it keeps its network guardrails and touches
// nothing else, so its running workloads stay as the last pass left them and
// take no further updates.
func (r *PlatformAgentReconciler) holdParkedInCluster(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (ctrl.Result, error) {
	if err := r.reconcileAgentNetworkGuardrails(ctx, agent); err != nil {
		return ctrl.Result{}, fmt.Errorf("reconcile the network guardrails of parked PlatformAgent %s/%s: %w", agent.Namespace, agent.Name, err)
	}
	return ctrl.Result{RequeueAfter: parkRequeue}, nil
}

// parkedInClusterMessage says which agent is active and what this one does,
// and names a terminating active agent's finalizers: until they clear, this
// one stays parked.
func parkedInClusterMessage(agent, active *agentv1alpha1.PlatformAgent) string {
	key := platformAgentKey(active)
	msg := fmt.Sprintf("PlatformAgent %s is the cluster's active agent, created before this one; one PlatformAgent per cluster is supported, so %s. It becomes the active agent when %s is deleted, unless another older one remains.",
		key, parkedInClusterHolds, key)
	if !active.DeletionTimestamp.IsZero() {
		msg += fmt.Sprintf(" %s is being deleted and is waiting on finalizers %s.", key, strings.Join(active.Finalizers, ", "))
	}
	return msg
}

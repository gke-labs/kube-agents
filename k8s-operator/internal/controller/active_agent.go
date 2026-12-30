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

	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator runs one PlatformAgent per cluster. When there is more than
// one (possible with the admission webhook off, as the chart ships it), the
// cluster's oldest is the active agent and every newer one is parked
// (platformagent_park.go, platformagent_park_cluster.go): it winds down, and
// nothing else in the operator sees it. Every place that resolves "the agent
// in this namespace" goes through activeAgent or the cluster rule
// (clusterActiveAgentOf), so the answer is the same everywhere.

// olderPlatformAgent reports whether a was created before b: the earlier
// creationTimestamp, then the lower name. The API server stores the timestamp
// to the second, so the name breaks a tie the same way on every read.
func olderPlatformAgent(a, b *agentv1alpha1.PlatformAgent) bool {
	if !a.CreationTimestamp.Equal(&b.CreationTimestamp) {
		return a.CreationTimestamp.Before(&b.CreationTimestamp)
	}
	return a.Name < b.Name
}

// activeAgentOf is the oldest of agents, the one that runs. A terminating
// agent counts: it stays the active agent until it is gone, so a newer one
// cannot take over its accounts and objects in the middle of its deletion.
// Nil for an empty list.
func activeAgentOf(agents []agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	var active *agentv1alpha1.PlatformAgent
	for i := range agents {
		if active == nil || olderPlatformAgent(&agents[i], active) {
			active = &agents[i]
		}
	}
	return active
}

// activeAgent lists the cluster's PlatformAgents through reader and returns
// namespace's agent when it is the cluster's active one (clusterActiveAgentOf),
// nil otherwise. A namespace whose agent is parked, by an older one in its own
// namespace or in another, has no active agent: its profiles aren't bound and
// its schedules don't fire, as for a namespace with none.
func activeAgent(ctx context.Context, reader client.Reader, namespace string) (*agentv1alpha1.PlatformAgent, error) {
	var agents agentv1alpha1.PlatformAgentList
	if err := reader.List(ctx, &agents); err != nil {
		return nil, err
	}
	if active := clusterActiveAgentOf(agents.Items); active != nil && active.Namespace == namespace {
		return active, nil
	}
	return nil, nil
}

// isClusterActiveAgent reports whether agent is the cluster's active agent
// among agents, a list across namespaces.
func isClusterActiveAgent(agent *agentv1alpha1.PlatformAgent, agents []agentv1alpha1.PlatformAgent) bool {
	active := clusterActiveAgentOf(agents)
	return active != nil && sameAgent(active, agent)
}

// isActiveAgent reports whether agent is the active one among agents, by UID
// (and by name for an object read without one, as a test's fake can be).
func isActiveAgent(agent *agentv1alpha1.PlatformAgent, agents []agentv1alpha1.PlatformAgent) bool {
	active := activeAgentOf(agents)
	return active != nil && sameAgent(active, agent)
}

// activeAgentKeys is the namespace/name of the cluster's active agent in
// agents, a list across namespaces (the pollers' cluster-wide list): what a
// poller polls, so a parked agent's status is never written by one, whether an
// older agent parked it in its own namespace or in another.
func activeAgentKeys(agents []agentv1alpha1.PlatformAgent) map[types.NamespacedName]bool {
	active := map[types.NamespacedName]bool{}
	if a := clusterActiveAgentOf(agents); a != nil {
		active[types.NamespacedName{Namespace: a.Namespace, Name: a.Name}] = true
	}
	return active
}

// olderInCluster is olderPlatformAgent across namespaces: the earlier
// creationTimestamp, then the lower namespace/name. Within one namespace it
// orders agents as olderPlatformAgent does.
func olderInCluster(a, b *agentv1alpha1.PlatformAgent) bool {
	if !a.CreationTimestamp.Equal(&b.CreationTimestamp) {
		return a.CreationTimestamp.Before(&b.CreationTimestamp)
	}
	return platformAgentKey(a) < platformAgentKey(b)
}

// clusterActiveAgentOf is the oldest of agents, a list across namespaces: the
// cluster's active agent, which is also the active agent of its own
// namespace. As in activeAgentOf, a terminating agent counts until it is
// gone. Nil for an empty list.
func clusterActiveAgentOf(agents []agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	var active *agentv1alpha1.PlatformAgent
	for i := range agents {
		if active == nil || olderInCluster(&agents[i], active) {
			active = &agents[i]
		}
	}
	return active
}

// sameAgent reports whether a and b are one agent, by UID (and by
// namespace/name for an object read without one, as a test's fake can be).
func sameAgent(a, b *agentv1alpha1.PlatformAgent) bool {
	if a.UID != "" && b.UID != "" {
		return a.UID == b.UID
	}
	return platformAgentKey(a) == platformAgentKey(b)
}

// platformAgentNamespaces is every namespace holding a PlatformAgent, read
// through reader, with event's own namespace first (the agent an event names
// may already be gone from the list). Which namespace has the cluster's
// active agent changes with any PlatformAgent's create or delete, so the
// controllers that bind by it (profiles, schedules) re-queue every such
// namespace on one, and a promoted agent's namespace binds without waiting
// for a resync. A failed list falls back to event's namespace alone.
func platformAgentNamespaces(ctx context.Context, reader client.Reader, event string) []string {
	namespaces := []string{event}
	var agents agentv1alpha1.PlatformAgentList
	if err := reader.List(ctx, &agents); err != nil {
		return namespaces
	}
	seen := map[string]bool{event: true}
	for i := range agents.Items {
		if ns := agents.Items[i].Namespace; !seen[ns] {
			seen[ns] = true
			namespaces = append(namespaces, ns)
		}
	}
	return namespaces
}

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
	"slices"
	"strings"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// singlePlatformAgentConditionType is the PlatformAgent condition that names
// the cluster's other PlatformAgents. One PlatformAgent per cluster is
// supported. The condition reports; the park is Ready's
// (platformagent_park.go, platformagent_park_cluster.go), and neither Ready
// nor Degraded follows the condition.
//
// It is True, reason Single, when no other agent exists, leaving out any
// being deleted that isn't the oldest, and False, reason OtherPlatformAgents,
// naming them, when any does.
// It also names the oldest (clusterActiveAgentOf), the cluster's active
// agent; every other one is parked, and a parked agent's pass still sets this
// condition. Both status writers set it from what
// the pass read (withPlatformAgentPeers), and a pass that could not list the
// agents leaves it as it stands.
const singlePlatformAgentConditionType = "SinglePlatformAgent"

const (
	singlePlatformAgentReasonSingle = "Single"
	singlePlatformAgentReasonOthers = "OtherPlatformAgents"

	// singlePlatformAgentNamesMax bounds the names the message lists, so it
	// stays readable in kubectl describe and is the same from one pass to the
	// next however many agents there are.
	singlePlatformAgentNamesMax = 10

	singlePlatformAgentSingleMessage = "This is the only PlatformAgent in the cluster."
)

// platformAgentPeers is what one pass read of the cluster's PlatformAgents,
// for the SinglePlatformAgent condition.
type platformAgentPeers struct {
	// others are the other agents not being deleted, and the oldest if it is
	// another being deleted, as namespace/name, sorted.
	others []string
	// oldest is the cluster's active agent, as namespace/name.
	oldest string
	// oldestDeleting says the oldest is being deleted: it stays the active
	// agent until it is gone.
	oldestDeleting bool
	// self says the oldest is the agent being reconciled.
	self bool
}

// platformAgentKey is an agent's namespace/name.
func platformAgentKey(a *agentv1alpha1.PlatformAgent) string {
	return a.Namespace + "/" + a.Name
}

// platformAgentPeersOf is agent's peers among agents, the cluster's
// PlatformAgents as listed. agent itself may or may not be in the list.
func platformAgentPeersOf(agent *agentv1alpha1.PlatformAgent, agents []agentv1alpha1.PlatformAgent) platformAgentPeers {
	self := platformAgentKey(agent)
	all := make([]agentv1alpha1.PlatformAgent, 0, len(agents)+1)
	var p platformAgentPeers
	for _, a := range agents {
		if platformAgentKey(&a) == self {
			continue
		}
		all = append(all, a)
		if a.DeletionTimestamp == nil {
			p.others = append(p.others, platformAgentKey(&a))
		}
	}
	all = append(all, *agent)
	slices.Sort(p.others)
	if o := clusterActiveAgentOf(all); o != nil {
		p.oldest, p.oldestDeleting, p.self = platformAgentKey(o), o.DeletionTimestamp != nil, platformAgentKey(o) == self
		// An older agent being deleted stays the active one until it is
		// gone, so it still counts as another.
		if p.oldestDeleting && !p.self {
			p.others = append(p.others, p.oldest)
			slices.Sort(p.others)
		}
	}
	return p
}

// singlePlatformAgentCondition is the condition for p.
func singlePlatformAgentCondition(p platformAgentPeers) (metav1.ConditionStatus, string, string) {
	if len(p.others) == 0 {
		return metav1.ConditionTrue, singlePlatformAgentReasonSingle, singlePlatformAgentSingleMessage
	}
	names := p.others
	more := ""
	if len(names) > singlePlatformAgentNamesMax {
		more = fmt.Sprintf(" and %d more", len(names)-singlePlatformAgentNamesMax)
		names = names[:singlePlatformAgentNamesMax]
	}
	which := ""
	if p.oldestDeleting {
		which = ", being deleted"
	}
	if p.self {
		which += ", this one"
	}
	return metav1.ConditionFalse, singlePlatformAgentReasonOthers, fmt.Sprintf(
		"The cluster has %d other PlatformAgent(s): %s%s. Only one PlatformAgent per cluster is supported. "+
			"The oldest, the active agent, is %s%s. Every other PlatformAgent is parked: Ready reason %s beside an older one in its namespace, %s otherwise.",
		len(p.others), strings.Join(names, ", "), more, p.oldest, which, reasonAnotherPlatformAgent, reasonAnotherPlatformAgentInCluster)
}

type platformAgentPeersKey struct{}

// withPlatformAgentPeers returns ctx carrying the pass's read of the
// cluster's PlatformAgents for agent. A failed list carries nothing, so the
// status writers leave the condition as it stands.
func (r *PlatformAgentReconciler) withPlatformAgentPeers(ctx context.Context, agent *agentv1alpha1.PlatformAgent) context.Context {
	var list agentv1alpha1.PlatformAgentList
	if err := r.List(ctx, &list); err != nil {
		return ctx
	}
	p := platformAgentPeersOf(agent, list.Items)
	return context.WithValue(ctx, platformAgentPeersKey{}, &p)
}

// platformAgentPeersFrom is the pass's read, or nil when ctx carries none
// (a failed list, or a helper called outside Reconcile, as tests do).
func platformAgentPeersFrom(ctx context.Context) *platformAgentPeers {
	p, _ := ctx.Value(platformAgentPeersKey{}).(*platformAgentPeers)
	return p
}

// singlePlatformAgentConditionCurrent says whether agent's condition already
// is what p gives. True with no read: the condition stays as it stands.
func singlePlatformAgentConditionCurrent(agent *agentv1alpha1.PlatformAgent, p *platformAgentPeers) bool {
	if p == nil {
		return true
	}
	status, reason, msg := singlePlatformAgentCondition(*p)
	c := meta.FindStatusCondition(agent.Status.Conditions, singlePlatformAgentConditionType)
	return c != nil && c.Status == status && c.Reason == reason && c.Message == msg && c.ObservedGeneration == agent.Generation
}

// setSinglePlatformAgentCondition writes agent's condition from p, and
// leaves it as it stands with no read.
func setSinglePlatformAgentCondition(agent *agentv1alpha1.PlatformAgent, p *platformAgentPeers, now metav1.Time) {
	if p == nil {
		return
	}
	status, reason, msg := singlePlatformAgentCondition(*p)
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: singlePlatformAgentConditionType, Status: status,
		Reason: reason, Message: msg, ObservedGeneration: agent.Generation, LastTransitionTime: now})
}

// platformAgentPeerEvents are the PlatformAgent events that change another
// agent's SinglePlatformAgent condition: a create, a delete, and the start of
// a deletion, after which the agent drops out of the others' lists unless it
// is the cluster's active agent, which counts until it is gone. A spec or status
// change of one agent changes nothing for the others.
var platformAgentPeerEvents = predicate.Funcs{
	CreateFunc: func(event.CreateEvent) bool { return true },
	DeleteFunc: func(event.DeleteEvent) bool { return true },
	UpdateFunc: func(e event.UpdateEvent) bool {
		return e.ObjectOld != nil && e.ObjectNew != nil &&
			e.ObjectOld.GetDeletionTimestamp() == nil && e.ObjectNew.GetDeletionTimestamp() != nil
	},
	GenericFunc: func(event.GenericEvent) bool { return false },
}

// enqueueOtherPlatformAgents maps an event on one PlatformAgent to every
// other one in the cluster, so each rewrites its SinglePlatformAgent
// condition. The agent itself is enqueued by For.
func enqueueOtherPlatformAgents(c client.Reader) func(context.Context, client.Object) []reconcile.Request {
	return func(ctx context.Context, obj client.Object) []reconcile.Request {
		var list agentv1alpha1.PlatformAgentList
		if err := c.List(ctx, &list); err != nil {
			return nil
		}
		var reqs []reconcile.Request
		for _, a := range list.Items {
			if a.Namespace == obj.GetNamespace() && a.Name == obj.GetName() {
				continue
			}
			reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Namespace: a.Namespace, Name: a.Name}})
		}
		return reqs
	}
}

package controller

import (
	"k8s.io/apimachinery/pkg/api/equality"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// ignoreUsageStampOnlyUpdates drops the one PlatformAgent update the usage
// poller makes on every poll that would otherwise cost a reconcile: a status
// write whose only change is status.usage.clustersUnmonitoredObservedAt
// (#10285). The PlatformAgent watch has no other predicate, so every status
// write re-enqueues the agent (see updateStatusDegraded); without this, the
// stamp rewritten each poll would add one reconcile per agent per poll.
//
// The comparison clears only the stamp, resourceVersion and managedFields from
// deep copies of the two objects and compares the rest, rather than listing the
// fields that may change: any field added later still enqueues, as every
// update does today. Create, Delete and Generic are untouched, and an object
// that isn't a PlatformAgent enqueues.
var ignoreUsageStampOnlyUpdates = predicate.Funcs{
	UpdateFunc: func(e event.UpdateEvent) bool { return !usageStampOnlyChange(e.ObjectOld, e.ObjectNew) },
}

// usageStampOnlyChange reports whether newObj differs from oldObj in
// status.usage.clustersUnmonitoredObservedAt and nothing else. An update with
// no change at all, or between objects that aren't both PlatformAgents, is not
// a stamp-only change.
func usageStampOnlyChange(oldObj, newObj client.Object) bool {
	o, okOld := oldObj.(*agentv1alpha1.PlatformAgent)
	n, okNew := newObj.(*agentv1alpha1.PlatformAgent)
	if !okOld || !okNew || o == nil || n == nil {
		return false
	}
	if usageStampsEqual(o.Status.Usage.ClustersUnmonitoredObservedAt, n.Status.Usage.ClustersUnmonitoredObservedAt) {
		return false
	}
	oc, nc := o.DeepCopy(), n.DeepCopy()
	for _, a := range []*agentv1alpha1.PlatformAgent{oc, nc} {
		a.ResourceVersion = ""
		a.ManagedFields = nil
		a.Status.Usage.ClustersUnmonitoredObservedAt = nil
	}
	return equality.Semantic.DeepEqual(oc, nc)
}

// usageStampsEqual reports whether two stamps are both absent or the same
// instant.
func usageStampsEqual(a, b *metav1.Time) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	return a.Equal(b)
}

package controller

import (
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/event"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A status write re-enqueues the agent, except one that changes only the usage
// poller's per-poll stamp (#10285): the stamp moving alone enqueues nothing,
// and the stamp moving with anything else, or anything moving without it,
// enqueues as today.
func TestAStampOnlyUsageWriteEnqueuesNoReconcile(t *testing.T) {
	t0 := metav1.NewTime(time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC))
	t1 := metav1.NewTime(t0.Add(5 * time.Minute))
	base := func() *agentv1alpha1.PlatformAgent {
		a := a2aTestAgent()
		a.ResourceVersion = "1"
		a.Status.Usage.ClustersRegistered, a.Status.Usage.ClustersMonitored = ptr.To(int64(3)), ptr.To(int64(2))
		a.Status.Usage.ClustersUnmonitored = []agentv1alpha1.UsageClusterRef{{Project: "proj-a1", Location: "us-central1", Cluster: "c1"}}
		a.Status.Usage.ClustersUnmonitoredObservedAt = &t0
		return a
	}
	enqueues := func(oldObj, newObj *agentv1alpha1.PlatformAgent) bool {
		return ignoreUsageStampOnlyUpdates.Update(event.UpdateEvent{ObjectOld: oldObj, ObjectNew: newObj})
	}
	for name, tc := range map[string]struct {
		change func(a *agentv1alpha1.PlatformAgent)
		want   bool
	}{
		"stamp only": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.ResourceVersion = "2"
			a.ManagedFields = []metav1.ManagedFieldsEntry{{Manager: "kube-agents-operator", Operation: metav1.ManagedFieldsOperationUpdate, Time: &t1}}
		}, false},
		"stamp with the list": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.Status.Usage.ClustersUnmonitored = append(a.Status.Usage.ClustersUnmonitored, agentv1alpha1.UsageClusterRef{Cluster: "c2"})
		}, true},
		"stamp with a gauge": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.Status.Usage.ClustersMonitored = ptr.To(int64(3))
		}, true},
		"stamp with a condition": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.Status.Conditions = append(a.Status.Conditions, metav1.Condition{Type: "Ready", Status: metav1.ConditionTrue})
		}, true},
		"stamp with the spec": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.Generation++ // a spec edit bumps it
		}, true},
		"stamp with a label": {func(a *agentv1alpha1.PlatformAgent) {
			a.Status.Usage.ClustersUnmonitoredObservedAt = &t1
			a.Labels = map[string]string{"k": "v"}
		}, true},
		"another status field, no stamp": {func(a *agentv1alpha1.PlatformAgent) { a.Status.Phase = "Degraded" }, true},
		"nothing changed":                {func(*agentv1alpha1.PlatformAgent) {}, true},
		"stamp cleared":                  {func(a *agentv1alpha1.PlatformAgent) { a.Status.Usage.ClustersUnmonitoredObservedAt = nil }, false},
	} {
		oldObj, newObj := base(), base()
		tc.change(newObj)
		if got := enqueues(oldObj, newObj); got != tc.want {
			t.Errorf("%s: enqueues %v, want %v", name, got, tc.want)
		}
	}
	// Anything that isn't two PlatformAgents enqueues, and the other events
	// are untouched.
	if !ignoreUsageStampOnlyUpdates.Update(event.UpdateEvent{ObjectOld: &corev1.ConfigMap{}, ObjectNew: &corev1.ConfigMap{}}) {
		t.Error("an update of another kind was dropped")
	}
	if !ignoreUsageStampOnlyUpdates.Update(event.UpdateEvent{ObjectOld: nil, ObjectNew: base()}) {
		t.Error("an update with no old object was dropped")
	}
	if !ignoreUsageStampOnlyUpdates.Create(event.CreateEvent{Object: base()}) ||
		!ignoreUsageStampOnlyUpdates.Delete(event.DeleteEvent{Object: base()}) ||
		!ignoreUsageStampOnlyUpdates.Generic(event.GenericEvent{Object: base()}) {
		t.Error("a create, delete or generic event was dropped")
	}
}

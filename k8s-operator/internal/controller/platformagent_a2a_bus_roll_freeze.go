package controller

import (
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus roll freeze (#8688).
//
// A hold leaves the bus StatefulSet as it stands. When the image in its spec
// would move a server against the hold rule (below the newest version that
// has run, or more than one released line in one step), the StatefulSet
// controller keeps rolling pods onto it all the same: a hand-set image two
// lines up, or the operator's own image over servers two lines behind it.
// While the guard holds over such an image, the operator sets the
// StatefulSet's rollingUpdate partition to its replicas, so no further pod
// rolls, and a pod recreated below the partition comes back at the current
// revision. Once the image would move no server unsafely, the partition goes
// back to 0.
//
// The partition is written with its own field manager, a2aBusRollFreezeOwner,
// never the operator's apply (fieldOwner). An operator from before this change
// applies the StatefulSet without an update strategy under fieldOwner, so it
// never owned the partition and leaves it as it stands: a freeze set by this
// operator survives a rollback to it, and only this operator, or a person,
// releases it.
const a2aBusRollFreezeOwner = "kubeagents-bus-roll-freeze"

// a2aBusSpecImageMovesUnsafely reports whether the bus StatefulSet's image,
// spec, would move a server that answered against the hold rule: a server not
// already on its version, taken below floor (the newest version that has
// run) or more than one released line up. A spec image that says no version
// can't be judged, and counts as unsafe while any server answered.
func a2aBusSpecImageMovesUnsafely(spec string, floor a2aBusServerVersion, hasFloor bool, srv a2aBusServers) bool {
	x, versioned := a2aBusImageVersion(spec)
	for _, rv := range srv.running {
		if rv.Err != nil || rv.Down {
			continue
		}
		if !versioned {
			return true
		}
		if rv.Version == x {
			continue
		}
		if (hasFloor && x.Less(floor)) || !a2aBusStepAllowed(rv.Version, x) {
			return true
		}
	}
	return false
}

// a2aBusRollFreezeNote is what the hold adds while the roll is frozen: the
// StatefulSet's name.
const a2aBusRollFreezeNote = "Meanwhile the operator has paused the roll of StatefulSet %s (its rollingUpdate partition is set to its replicas), so no further server moves onto that image; it releases the partition once the image is safe for every server. To move servers by hand one released line at a time, lower the partition one step at a time."

// a2aBusRollPartition is the bus StatefulSet's rollingUpdate partition, 0
// when unset.
func a2aBusRollPartition(sts *appsv1.StatefulSet) int32 {
	if ru := sts.Spec.UpdateStrategy.RollingUpdate; ru != nil && ru.Partition != nil {
		return *ru.Partition
	}
	return 0
}

// setA2ABusRollFreeze sets the bus StatefulSet's partition to its replicas
// (frozen) or 0, with a2aBusRollFreezeOwner, when it isn't already. A freeze
// only raises a partition of 0: one above 0 is already frozen, or lowered by
// a person moving servers forward by hand, and is left.
func (r *PlatformAgentReconciler) setA2ABusRollFreeze(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, frozen bool) error {
	want := int32(0)
	if frozen {
		want = 1
		if sts.Spec.Replicas != nil {
			want = *sts.Spec.Replicas
		}
	}
	current := a2aBusRollPartition(sts)
	if current == want || (frozen && current > 0) {
		// Already as wanted; or frozen at a partition a person has lowered
		// to move servers forward one at a time, which the freeze leaves.
		return nil
	}
	patch := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "apps/v1",
		"kind":       "StatefulSet",
		"metadata":   map[string]any{"name": sts.Name, "namespace": sts.Namespace},
		"spec": map[string]any{"updateStrategy": map[string]any{
			"type":          string(appsv1.RollingUpdateStatefulSetStrategyType),
			"rollingUpdate": map[string]any{"partition": int64(want)},
		}},
	}}
	if err := r.Patch(ctx, patch, client.Apply, client.ForceOwnership, client.FieldOwner(a2aBusRollFreezeOwner)); err != nil {
		return fmt.Errorf("setting the A2A bus StatefulSet's roll partition to %d: %w", want, err)
	}
	return nil
}

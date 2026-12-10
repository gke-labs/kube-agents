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

// a2aBusRollFrozenAnnotation marks, on the bus StatefulSet's own metadata
// (not its pod template, so it rolls nothing), a partition this operator set
// to freeze the roll. Only a freeze so marked is released, so a partition a
// person set for their own reasons is never undone; and a marked freeze
// isn't raised again, so a person lowering it to move servers forward keeps
// their value.
const a2aBusRollFrozenAnnotation = "kubeagents.x-k8s.io/a2a-bus-roll-frozen"

// a2aBusRollFreezeNote is what the hold adds while the roll is frozen: the
// StatefulSet's name.
const a2aBusRollFreezeNote = "Meanwhile the operator has paused the roll of StatefulSet %s (its rollingUpdate partition is set to its replicas, and the StatefulSet is annotated " + a2aBusRollFrozenAnnotation + "), so no further server moves onto an image that would move it unsafely. It releases the partition once every server answers and the image is safe for each. Lowering the partition rolls the next server onto the StatefulSet's image as it stands, so set an image that is safe for that server first."

// a2aBusRollPartition is the bus StatefulSet's rollingUpdate partition, 0
// when unset.
func a2aBusRollPartition(sts *appsv1.StatefulSet) int32 {
	if ru := sts.Spec.UpdateStrategy.RollingUpdate; ru != nil && ru.Partition != nil {
		return *ru.Partition
	}
	return 0
}

// a2aBusRollFrozen reports whether this operator froze the bus roll.
func a2aBusRollFrozen(sts *appsv1.StatefulSet) bool {
	return sts != nil && sts.Annotations[a2aBusRollFrozenAnnotation] != ""
}

// a2aBusRollFreezeAction is what one pass does to the freeze.
type a2aBusRollFreezeAction int

const (
	a2aBusRollLeave a2aBusRollFreezeAction = iota
	a2aBusRollFreeze
	a2aBusRollRelease
)

// setA2ABusRollFreeze applies action to the bus StatefulSet with
// a2aBusRollFreezeOwner. A freeze sets the partition to the replicas and
// marks the StatefulSet, unless it is already marked (a partition a person
// lowered is left) or its strategy is OnDelete (nothing rolls by itself). A
// release sets the partition to 0 and drops the mark, only on a marked
// StatefulSet; it takes the field back (ForceOwnership) from a person who
// edited it meanwhile.
func (r *PlatformAgentReconciler) setA2ABusRollFreeze(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, action a2aBusRollFreezeAction) error {
	var partition int32
	metadata := map[string]any{"name": sts.Name, "namespace": sts.Namespace}
	switch action {
	case a2aBusRollFreeze:
		if a2aBusRollFrozen(sts) || sts.Spec.UpdateStrategy.Type == appsv1.OnDeleteStatefulSetStrategyType {
			return nil
		}
		partition = 1
		if sts.Spec.Replicas != nil {
			partition = *sts.Spec.Replicas
		}
		metadata["annotations"] = map[string]any{a2aBusRollFrozenAnnotation: "true"}
	case a2aBusRollRelease:
		if !a2aBusRollFrozen(sts) {
			return nil
		}
	default:
		return nil
	}
	patch := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "apps/v1",
		"kind":       "StatefulSet",
		"metadata":   metadata,
		"spec": map[string]any{"updateStrategy": map[string]any{
			"type":          string(appsv1.RollingUpdateStatefulSetStrategyType),
			"rollingUpdate": map[string]any{"partition": int64(partition)},
		}},
	}}
	if err := r.Patch(ctx, patch, client.Apply, client.ForceOwnership, client.FieldOwner(a2aBusRollFreezeOwner)); err != nil {
		return fmt.Errorf("setting the A2A bus StatefulSet's roll partition to %d: %w", partition, err)
	}
	return nil
}

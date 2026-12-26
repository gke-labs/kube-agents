package controller

import (
	"context"
	"fmt"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus roll freeze (#8688).
//
// A hold leaves the bus StatefulSet as it stands. When the image in its spec
// would move a server against the hold rule (below the newest version that
// has run, or more than one released line in one step), the StatefulSet
// controller keeps rolling pods onto it all the same: a hand-set image two
// lines up, or the operator's own image over servers two lines behind it.
// While such an image is in the spec and a roll of it is pending, the
// operator sets the StatefulSet's rollingUpdate partition at the lowest
// ordinal already on the new revision (a2aBusFreezePartition), so no further
// pod rolls and a recreated pod comes back on the revision it ran. Once every
// server answers and the image is safe for each, the partition goes back to
// 0.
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
// can't be judged: it counts as unsafe while any server answered and recorded
// is true (a record, or one that can't be read), the terms on which
// guardA2ABusImage refuses it. With no record the guard accepts such an
// image, so it doesn't freeze the roll either.
func a2aBusSpecImageMovesUnsafely(spec string, floor a2aBusServerVersion, hasFloor, recorded bool, srv a2aBusServers) bool {
	x, versioned := a2aBusImageVersion(spec)
	for _, rv := range srv.running {
		if rv.Err != nil || rv.Down {
			continue
		}
		if !versioned {
			return recorded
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
// person set for their own reasons is never undone.
const a2aBusRollFrozenAnnotation = "kubeagents.x-k8s.io/a2a-bus-roll-frozen"

// a2aBusRollPriorPartitionAnnotation records, when a freeze takes over a
// partition a person had set (above 0), that value, written under the same
// field manager; the release restores it rather than 0, since the person was
// holding pods on purpose.
const a2aBusRollPriorPartitionAnnotation = "kubeagents.x-k8s.io/a2a-bus-roll-prior-partition"

// The notes the hold carries about the freeze: the StatefulSet's name, then
// the partition.
const (
	a2aBusRollFreezeNote      = "Meanwhile the operator has paused the roll of StatefulSet %s at partition %d (annotated " + a2aBusRollFrozenAnnotation + "): no further server moves onto that image, and a recreated pod comes back on the revision it ran, as long as the StatefulSet's image isn't changed again. It releases the partition once every server answers and the StatefulSet's image is safe for each; until then it reads the pods again on every reconcile."
	a2aBusRollFreezeWholeNote = " The pods on the new revision aren't the top ordinals, so no partition keeps every pod where it is: it holds them all, and a pod on the new revision below it that is recreated comes back on the older one."
	a2aBusRollStrandedNote    = " %s, from a revision the StatefulSet no longer names, so no partition keeps it there: one at its ordinal would roll it onto the StatefulSet's image now. A pod among them that is recreated comes back on %s instead of the image it ran."
	a2aBusRollOnDeleteNote    = "The operator can't pause the roll of StatefulSet %s: its update strategy is OnDelete, so any pod deleted comes back on the StatefulSet's image."
)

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

// a2aBusRollPending reports whether the StatefulSet's revisions say a roll is
// under way: an update revision other than the current one. The pods can say
// so too (a2aBusFreezePartition).
func a2aBusRollPending(sts *appsv1.StatefulSet) bool {
	st := sts.Status
	return st.UpdateRevision != "" && st.UpdateRevision != st.CurrentRevision
}

// a2aBusStrandedPod is a live bus pod on neither the StatefulSet's current
// nor its update revision, and the server image it runs.
type a2aBusStrandedPod struct {
	name, image string
}

// a2aBusFreezeRead is what a2aBusFreezePartition reads off the live pods.
type a2aBusFreezeRead struct {
	partition int32
	// whole: the pods on the update revision aren't the top ordinals.
	whole bool
	// pending: a roll is pending.
	pending bool
	// stranded: live pods on neither revision (#9300), lowest ordinal first.
	stranded []a2aBusStrandedPod
	// currentImage is the server image of a live pod on the current
	// revision, "" when none is read.
	currentImage string
}

// a2aBusFreezePartition is the partition that stops the bus roll where it
// stands, read from the live pods and the StatefulSet's update revision on
// every call: the lowest ordinal on the update revision, so every pod keeps
// the revision it ran when recreated (a RollingUpdate moves the top ordinals
// first). With none on it, the replicas. When the pods on it aren't the top
// ordinals (deleted by hand, or an earlier partition), no partition keeps
// them all, and it is the replicas with whole set.
//
// On a freeze that already stands (frozenAt >= 0, the partition it set), a
// pod at or above frozenAt that is missing or terminating counts as moved:
// it was on the new revision when frozen, and raising the partition over it
// would bring it back on the older one.
//
// pending reports a roll the StatefulSet controller would carry on: an
// update revision other than the current one, or a pod (not terminating) on
// a revision other than the update revision, as after an image set back by
// hand while frozen, which makes the update revision the current one again.
//
// A pod can be stranded on neither revision: one that moved to an earlier
// update revision before the StatefulSet's image changed again (a third
// image, #9300, or an image set back). No partition keeps such a pod on its
// revision. The StatefulSet controller rolls every pod at or above the
// partition onto the update revision, so a partition at its ordinal would
// roll it onto the newest image now. Below the partition, a pod is left as
// it runs until it is recreated, and then comes back on the current
// revision. So the partition stays above every stranded pod (the replicas
// when no pod is on the update revision): the stranded pod keeps running
// what it ran, and the hold names it and what a recreate does. A moved pod
// that is missing or terminating after the image changed again still counts
// as moved under a standing freeze, as above, and is recreated on the update
// revision: no partition brings back a revision the StatefulSet no longer
// names, so the hold no longer promises one once the image has changed.
func (r *PlatformAgentReconciler) a2aBusFreezePartition(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, frozenAt int32) (a2aBusFreezeRead, error) {
	replicas := int32(1)
	if sts.Spec.Replicas != nil {
		replicas = *sts.Spec.Replicas
	}
	update, current := sts.Status.UpdateRevision, sts.Status.CurrentRevision
	pending := a2aBusRollPending(sts)
	var stranded []a2aBusStrandedPod
	currentImage := ""
	updated, live := map[int32]bool{}, map[int32]bool{}
	// Only the StatefulSet's own pods, read at their canonical names, as
	// every other bus pod reader does: a pod carrying the bus label that the
	// StatefulSet doesn't control is no ordinal of it.
	for ord := int32(0); ord < replicas; ord++ {
		p := &corev1.Pod{}
		switch err := r.podReader().Get(ctx, client.ObjectKey{Namespace: sts.Namespace, Name: fmt.Sprintf("%s-%d", sts.Name, ord)}, p); {
		case apierrors.IsNotFound(err):
			continue
		case err != nil:
			return a2aBusFreezeRead{}, fmt.Errorf("reading A2A bus pod %d for the roll freeze: %w", ord, err)
		}
		if owner := metav1.GetControllerOf(p); owner == nil || owner.UID != sts.UID {
			continue
		}
		rev := p.Labels[appsv1.ControllerRevisionHashLabelKey]
		onUpdate := rev == update
		if onUpdate {
			updated[ord] = true
		}
		if p.DeletionTimestamp == nil {
			live[ord] = true
			if !onUpdate {
				pending = true
			}
			switch {
			case rev == current && currentImage == "":
				currentImage = a2aBusPodServerImage(p)
			case !onUpdate && rev != current:
				stranded = append(stranded, a2aBusStrandedPod{name: p.Name, image: a2aBusPodServerImage(p)})
			}
		}
	}
	if frozenAt >= 0 {
		for ord := frozenAt; ord < replicas; ord++ {
			if !live[ord] {
				updated[ord] = true
			}
		}
	}
	lowest := replicas
	for ord := range updated {
		lowest = min(lowest, ord)
	}
	read := a2aBusFreezeRead{partition: lowest, pending: pending, stranded: stranded, currentImage: currentImage}
	for ord := lowest; ord < replicas; ord++ {
		if !updated[ord] && live[ord] {
			read.partition, read.whole = replicas, true
			break
		}
	}
	return read, nil
}

// a2aBusPodServerImage is the image of a bus pod's server container, "" when
// it has none.
func a2aBusPodServerImage(p *corev1.Pod) string {
	for _, c := range p.Spec.Containers {
		if c.Name == a2aNATSServerContainer {
			return c.Image
		}
	}
	return ""
}

// a2aBusStandingFreezeNote is the note for a freeze that stands at its
// partition on a pass that doesn't move it: the partition, and any pod on
// neither revision, read from the live pods as the pass that set it does.
// A pod read that fails leaves the note without the stranded line rather
// than failing the pass: these passes read no pods before #9300, and the one
// where no server answers is the likeliest to meet an API error.
func (r *PlatformAgentReconciler) a2aBusStandingFreezeNote(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) string {
	partition := a2aBusRollPartition(sts)
	note := fmt.Sprintf(a2aBusRollFreezeNote, sts.Name, partition)
	read, err := r.a2aBusFreezePartition(ctx, agent, sts, partition)
	if err != nil {
		logf.FromContext(ctx).Info("couldn't read the A2A bus pods to name any stranded on a standing roll freeze", "statefulset", sts.Name, "error", err.Error())
		return note
	}
	return note + a2aBusStrandedNote(read)
}

// a2aBusStrandedNote names the stranded pods and what a recreate does to
// them, or "" when there are none.
func a2aBusStrandedNote(read a2aBusFreezeRead) string {
	if len(read.stranded) == 0 {
		return ""
	}
	parts := make([]string, 0, len(read.stranded))
	for _, p := range read.stranded {
		parts = append(parts, fmt.Sprintf("%s runs %s", p.name, p.image))
	}
	back := "the StatefulSet's current revision"
	if read.currentImage != "" {
		back = fmt.Sprintf("the StatefulSet's current revision, %s", read.currentImage)
	}
	return fmt.Sprintf(a2aBusRollStrandedNote, strings.Join(parts, ", "), back)
}

// a2aBusRollFreezeAction is what one pass does to the freeze.
type a2aBusRollFreezeAction int

const (
	a2aBusRollLeave a2aBusRollFreezeAction = iota
	a2aBusRollFreeze
	a2aBusRollRelease
)

// setA2ABusRollFreeze applies action to the bus StatefulSet with
// a2aBusRollFreezeOwner. A freeze sets partition and the mark unless both
// already stand. A release, only on a marked StatefulSet, sets the partition
// back to the partition a person had set before the freeze took it over (0
// if none) and drops the marks, taking the field back from a person who
// edited it meanwhile (ForceOwnership); under an OnDelete strategy a person set meanwhile it only
// drops the mark and its own fields, leaving the strategy as it is.
func (r *PlatformAgentReconciler) setA2ABusRollFreeze(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, action a2aBusRollFreezeAction, partition int32) error {
	metadata := map[string]any{"name": sts.Name, "namespace": sts.Namespace}
	obj := map[string]any{"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": metadata}
	strategy := map[string]any{
		"type":          string(appsv1.RollingUpdateStatefulSetStrategyType),
		"rollingUpdate": map[string]any{"partition": int64(partition)},
	}
	switch action {
	case a2aBusRollFreeze:
		if a2aBusRollFrozen(sts) && a2aBusRollPartition(sts) == partition {
			return nil
		}
		annotations := map[string]any{a2aBusRollFrozenAnnotation: "true"}
		// Every write of the freeze carries the prior partition it recorded
		// (a field this manager owns and omits is dropped); the first records
		// a partition a person had set.
		if prior, ok := sts.Annotations[a2aBusRollPriorPartitionAnnotation]; ok {
			annotations[a2aBusRollPriorPartitionAnnotation] = prior
		} else if p := a2aBusRollPartition(sts); !a2aBusRollFrozen(sts) && p > 0 {
			annotations[a2aBusRollPriorPartitionAnnotation] = strconv.FormatInt(int64(p), 10)
		}
		metadata["annotations"] = annotations
		obj["spec"] = map[string]any{"updateStrategy": strategy}
	case a2aBusRollRelease:
		if !a2aBusRollFrozen(sts) {
			return nil
		}
		partition = 0
		if prior, err := strconv.ParseInt(sts.Annotations[a2aBusRollPriorPartitionAnnotation], 10, 32); err == nil && prior > 0 {
			partition = int32(prior)
		}
		if sts.Spec.UpdateStrategy.Type != appsv1.OnDeleteStatefulSetStrategyType {
			strategy["rollingUpdate"] = map[string]any{"partition": int64(partition)}
			obj["spec"] = map[string]any{"updateStrategy": strategy}
		}
	default:
		return nil
	}
	if err := r.Patch(ctx, &unstructured.Unstructured{Object: obj}, client.Apply, client.ForceOwnership, client.FieldOwner(a2aBusRollFreezeOwner)); err != nil {
		return fmt.Errorf("setting the A2A bus StatefulSet's roll partition to %d: %w", partition, err)
	}
	return nil
}

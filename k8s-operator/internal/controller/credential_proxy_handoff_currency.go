package controller

import (
	"context"
	"fmt"
	"strconv"
	"sync"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Which broker pod is current (#9535). The handoff hands the active role to a
// pod on the Deployment's current template. Matching on the template hash the
// operator stamps sees only the operator's own changes: an edit another
// field manager makes (kubectl set env, a rollout undo) leaves the stamped
// hash as it was, so the old and new pods both match, the active old pod
// wins the tie and the new pod waits as standby for good. The Deployment
// controller already knows which pods are current: those of its newest
// ReplicaSet. So once it has observed the Deployment's spec, a pod matches
// when that ReplicaSet controls it, whoever changed the template.
//
// Except when the template carries fields another manager added, as
// reportForeignTemplateFields finds them. The handoff would then make a
// template someone changed outside the operator the one that holds the
// broker's credentials, so it falls back to the hash: the operator's own
// changes and `kubectl rollout restart` promote as before, and an outside
// edit stays standby, with the CredentialProxyHandoffHeld condition naming
// the fields. An operator change made while such a field is on the template
// moves the hash, so it promotes as it always has, field included; removing
// such fields is #9514's.

// credentialProxyHandoffHeldConditionType is the PlatformAgent condition a
// held handoff writes.
const (
	credentialProxyHandoffHeldConditionType = "CredentialProxyHandoffHeld" // #nosec G101 -- Condition type name, not a credential.
	reasonForeignTemplateFieldsOnRollout    = "ForeignTemplateFieldsOnRollout"
	credentialProxyHandoffHeldMessageMax    = 1024
)

// credentialProxyCurrentReplicaSet is the UID of the broker Deployment's
// newest ReplicaSet, the one the Deployment controller is rolling to, and
// whether it is known. It is not known while the Deployment controller has
// not observed the Deployment's current spec (this pass's apply may have just
// changed it, and the newest ReplicaSet is then the previous one), or when no
// ReplicaSet the Deployment controls carries a revision. Read uncached, as
// a2aCalloutHasOlderPods reads them: ReplicaSets aren't in the cache.
func (r *PlatformAgentReconciler) credentialProxyCurrentReplicaSet(ctx context.Context, dep *appsv1.Deployment) (types.UID, bool, error) {
	if dep == nil || dep.UID == "" || dep.Status.ObservedGeneration < dep.Generation {
		return "", false, nil
	}
	selector, err := metav1.LabelSelectorAsSelector(dep.Spec.Selector)
	if err != nil {
		return "", false, err
	}
	sets := &appsv1.ReplicaSetList{}
	if err := r.podReader().List(ctx, sets, client.InNamespace(dep.Namespace), client.MatchingLabelsSelector{Selector: selector}); err != nil {
		return "", false, fmt.Errorf("listing credential-proxy ReplicaSets: %w", err)
	}
	var current types.UID
	newest := int64(0)
	for i := range sets.Items {
		rs := &sets.Items[i]
		if !metav1.IsControlledBy(rs, dep) {
			continue
		}
		revision, err := strconv.ParseInt(rs.Annotations[a2aDeploymentRevisionAnnotation], 10, 64)
		if err == nil && revision > newest {
			current, newest = rs.UID, revision
		}
	}
	return current, current != "", nil
}

// podOnReplicaSet reports whether the ReplicaSet with uid controls pod.
func podOnReplicaSet(pod metav1.Object, uid types.UID) bool {
	ref := metav1.GetControllerOf(pod)
	return ref != nil && uid != "" && ref.UID == uid
}

// credentialProxyForeignFields is what this pass's report found on the broker
// Deployment (reportForeignTemplateFields, which applyManaged ran on the
// apply that returned dep), or nil when it found none.
func (r *PlatformAgentReconciler) credentialProxyForeignFields(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) []foreignField {
	mem := r.foreignFieldMemoryFor(agent)
	mem.mu.Lock()
	defer mem.mu.Unlock()
	found := mem.remembered[client.ObjectKeyFromObject(dep)]
	if len(found) == 0 {
		return nil
	}
	out := make([]foreignField, len(found))
	copy(out, found)
	return out
}

// credentialProxyHandoffHeldMessage is the condition's message for a rollout
// the handoff won't promote.
func credentialProxyHandoffHeldMessage(dep *appsv1.Deployment, fields []foreignField) string {
	sorted := make([]foreignField, len(fields))
	copy(sorted, fields)
	sortForeignFields(sorted)
	const advice = ". The active pod keeps serving. Remove the field(s), or roll the Deployment back, to let the rollout finish"
	prefix := fmt.Sprintf("The credential broker Deployment %s/%s is rolling out a template with %d field(s) another manager added, so its new pod is not activated: ", dep.Namespace, dep.Name, len(sorted))
	return truncateOnRune(describeForeignFields(prefix, sorted, len(advice))+advice, credentialProxyHandoffHeldMessageMax)
}

// credentialProxyHandoffHeld carries one reconcile pass's held handoff, for
// the status writers. Reconcile puts one in the pass's context
// (withCredentialProxyHandoffHeld).
type credentialProxyHandoffHeld struct {
	mu  sync.Mutex
	msg string
}

type credentialProxyHandoffHeldKey struct{}

func withCredentialProxyHandoffHeld(ctx context.Context) context.Context {
	return context.WithValue(ctx, credentialProxyHandoffHeldKey{}, &credentialProxyHandoffHeld{})
}

// credentialProxyHandoffHeldFrom is the pass's record, or nil when ctx
// carries none (a helper called outside Reconcile, as some tests do).
func credentialProxyHandoffHeldFrom(ctx context.Context) *credentialProxyHandoffHeld {
	h, _ := ctx.Value(credentialProxyHandoffHeldKey{}).(*credentialProxyHandoffHeld)
	return h
}

func (h *credentialProxyHandoffHeld) set(msg string) {
	if h == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.msg = msg
}

// message is the condition's message for the pass, or "" when the handoff
// held nothing.
func (h *credentialProxyHandoffHeld) message() string {
	if h == nil {
		return ""
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.msg
}

// credentialProxyHandoffHeldConditionCurrent reports whether the condition
// already says what a writer would make it say: msg when the pass held a
// rollout; absent when it did not and clearClean is set (a full pass);
// anything when it did not and clearClean is unset (a park, which may not
// have reached the handoff and leaves the condition as it stands).
func credentialProxyHandoffHeldConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, credentialProxyHandoffHeldConditionType)
	if msg == "" {
		return !clearClean || existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == reasonForeignTemplateFieldsOnRollout && existing.Message == msg &&
		existing.ObservedGeneration == agent.Generation
}

// setCredentialProxyHandoffHeldCondition writes the condition True with msg
// when the pass held a rollout and, when it did not, removes it on a full
// pass (clearClean) and leaves it on a park. The caller does the API write.
func setCredentialProxyHandoffHeldCondition(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool, now metav1.Time) {
	if msg == "" {
		if clearClean {
			meta.RemoveStatusCondition(&agent.Status.Conditions, credentialProxyHandoffHeldConditionType)
		}
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               credentialProxyHandoffHeldConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             reasonForeignTemplateFieldsOnRollout,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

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
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	"github.com/nats-io/nkeys"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Overlapped rotation of an operator-generated key (#9150). A rotation keeps
// the old key trusted beside the new one for as long as anything it signed
// can still be read, so nothing in flight is refused. Deleting the key's
// Secret is still the immediate cut, for a key that may be compromised.
//
// It is asked for by setting the rotate annotation on the key's Secret
// (a2aKeyRotation.annotation(a2aKeyRotateRequest)) to a value other than
// the last one acted on: whoever can write that Secret can already replace
// the seed. The operator doesn't watch Secrets, so a request is picked up
// on the next pass.
//
// The phases, all kept in the Secret:
//
//  1. Staged. A new key is generated into the next slot. The readers list
//     both; the signer still holds the old key.
//  2. Draining. Once every reader replica runs a template that lists both
//     (a2aDeploymentRollout.complete), one Update makes the new key active
//     and the old one previous. The signer's mounted seed follows the Secret
//     in place, within the kubelet's sync window.
//  3. Steady again. Once the drain clock says nothing the old key signed is
//     still readable, the readers list the new key alone.
//
// The readers' list is rendered previous, active, next: the same two keys in
// the same order while staged and while draining, so promotion doesn't roll
// the readers again.
//
// The keys are data entries, and the phase, its start, each slot's key ID
// (a2aKeyID) and its key type are annotations, so an operator that predates
// rotation reads the active seed from the entry it always has and leaves the
// rest alone. The release before this one also lists the previous or next
// slot's key (#9889), so an operator rolled back to it mid-rotation keeps
// both keys listed; it doesn't advance the rotation, which resumes from the
// annotations when this one is back. An operator older than that renders one
// key, and refuses what the previous key signed until it ages out; the
// upgrade note says not to roll back that far during a rotation.

const (
	// a2aKeyPhaseStaged and a2aKeyPhaseDraining are the phase annotation's
	// values; no annotation is steady.
	a2aKeyPhaseStaged   = "staged"
	a2aKeyPhaseDraining = "draining"

	// The annotation suffixes (a2aKeyRotation.annotation).
	a2aKeyRotateRequest = "rotate"
	a2aKeyRotateHandled = "rotate-handled"
	a2aKeyPhase         = "rotation-phase"
	a2aKeyPhaseSince    = "rotation-phase-since"

	// a2aKeySlotActive, a2aKeySlotNext and a2aKeySlotPrevious name a key's
	// slot in the annotations: <slot>-id and <slot>-type.
	a2aKeySlotActive   = "active"
	a2aKeySlotNext     = "next"
	a2aKeySlotPrevious = "previous"

	// a2aClusterKeyType is the key type recorded for a cluster nkey: an
	// Ed25519 key in NATS's encoding. Every key the engine rotates today is
	// one; a slot recording another type is left alone (a2aKeyRotation
	// refuses to advance), not misread.
	a2aClusterKeyType = "nkey-ed25519"

	// a2aKeyRotatingConditionType is present, True, while a key is staged,
	// draining, or held in either, and absent otherwise. Informational: it
	// changes neither Ready nor the phase.
	a2aKeyRotatingConditionType  = "A2AKeyRotating"
	a2aKeyRotatingReasonStaged   = "Staged"
	a2aKeyRotatingReasonDraining = "Draining"
	a2aKeyRotatingReasonHeld     = "Held"

	// The Events, one at each phase change.
	a2aKeyRotationStagedEvent   = "A2AKeyRotationStaged"
	a2aKeyRotationPromotedEvent = "A2AKeyRotationPromoted"
	a2aKeyRotationFinishedEvent = "A2AKeyRotationFinished"
	a2aKeyRotationStoppedEvent  = "A2AKeyRotationStopped"

	// a2aKeyRotationStagedRequeue is how soon a staged rotation looks at its
	// readers again; their Deployments are watched, so this is a backstop.
	a2aKeyRotationStagedRequeue = time.Minute
	// a2aKeyRotationHeldRequeue is how soon a held drain reads again, the
	// bus poll's cadence.
	a2aKeyRotationHeldRequeue = 5 * time.Minute
)

const (
	// a2aKeyAnnotationPrefix starts every annotation the rotation keeps on a
	// key's Secret; the key's component and the annotation's own name follow.
	a2aKeyAnnotationPrefix = "kubeagents.x-k8s.io/"
	// a2aKeyIDBytes is how many bytes of a public key's SHA-256 make its
	// fingerprint (a2aKeyID): enough to tell two keys apart in a condition
	// or an Event, and short enough to read there.
	a2aKeyIDBytes = 6
	// a2aKeyMessageValueMaxRunes caps, in runes (fmt's precision for a
	// string), an annotation value or key type quoted into a condition
	// message or an error (truncatedValue). Whoever can write the Secret
	// sets them. The cap bounds the input, not the quoted output: %q can
	// escape one rune to ten bytes, so a quoted value stays under about
	// 650 bytes, far inside a condition message's 32768-byte limit.
	a2aKeyMessageValueMaxRunes = 64
)

// a2aKeyReader is a Deployment that checks what the key signs, and the
// container in it that carries the key list.
type a2aKeyReader struct {
	deployment func(*agentv1alpha1.PlatformAgent) string
	container  string
}

// a2aKeyRotation is one key's rotation.
type a2aKeyRotation struct {
	key a2aClusterKeySecret
	// ensure creates the key's Secret once and repairs a corrupt one: the
	// key's own ensure, so each Secret name form keeps one writer
	// (operatorSecretWriters).
	ensure func(r *PlatformAgentReconciler, ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*a2aClusterKey, error)
	// readers must each run a template listing both keys before the new
	// one signs anything.
	readers []a2aKeyReader
	// env is the readers' key list variable.
	env string
	// drain says when nothing the previous key signed can still be read,
	// counting from `from` (the promotion, plus the kubelet's sync window
	// for the signer to pick up the new seed). A non-empty hold says why it
	// can't say yet; the previous key then stays listed. now is the pass's
	// one clock read, which the caller decides on too: a second read could
	// fall on the other side of a wall-clock step.
	drain func(ctx context.Context, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, from, now time.Time) (due time.Time, hold string)
}

// a2aKeyRotationState is a pass's outcome: the active key (the signer's),
// the readers' list, and the condition message and requeue while a rotation
// is in flight.
type a2aKeyRotationState struct {
	active  *a2aClusterKey
	list    string
	message string
	reason  string
	requeue time.Duration
}

func (k a2aKeyRotation) annotation(suffix string) string {
	return a2aKeyAnnotationPrefix + k.key.component + "-" + suffix
}

// dataKey is a slot's data entry: the active slot's are the key's own
// (seedKey, publicKey); the others share their stem.
func (k a2aKeyRotation) dataKey(slot, half string) string {
	if slot == a2aKeySlotActive {
		if half == "seed" {
			return k.key.seedKey
		}
		return k.key.publicKey
	}
	return strings.TrimSuffix(k.key.seedKey, "-seed") + "-" + slot + "-" + half
}

// foreignActiveA2AKey reads the key's Secret, if this agent controls one,
// and stops the pass when its active slot records a key type this operator
// doesn't know. A seed that still reads as a cluster key is held: rendered
// with the keys the Secret holds, nothing written. One that doesn't read
// can't be rendered to a verifier, which takes only cluster keys, and must
// not be replaced, so the pass fails with the reason and requeues, leaving
// every component as it stands. A missing or unowned Secret is the
// ensure's to handle; any other failed read stops the pass too, since the
// ensure's own read could then succeed and replace a key never checked.
func (r *PlatformAgentReconciler) foreignActiveA2AKey(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation) (a2aKeyRotationState, bool, error) {
	secret := &corev1.Secret{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Name: k.key.name(agent), Namespace: agent.Namespace}, secret); err != nil {
		if apierrors.IsNotFound(err) {
			return a2aKeyRotationState{}, false, nil
		}
		return a2aKeyRotationState{}, true, fmt.Errorf("reading the %s's Secret: %w", k.key.what, err)
	}
	if !metav1.IsControlledBy(secret, agent) {
		return a2aKeyRotationState{}, false, nil
	}
	t := secret.Annotations[k.annotation(a2aKeySlotActive+"-type")]
	if t == "" || t == a2aClusterKeyType {
		return a2aKeyRotationState{}, false, nil
	}
	why := fmt.Sprintf("the active key's type is %s, and this operator rotates only %q", truncatedValue(t), a2aClusterKeyType)
	active, ok := readA2AClusterKey(secret, k.key)
	if !ok {
		return a2aKeyRotationState{}, true, fmt.Errorf("the %s's Secret %s holds an active key of type %s, which this operator can't read and won't replace; restore the operator that wrote it, or delete the Secret to cut to a new key at once", k.key.what, secret.Name, truncatedValue(t))
	}
	return k.heldState(active, k.renderList(secret, active.Public), why), true, nil
}

// a2aKeyID is a short public fingerprint of a public key, for the
// annotations, the condition and the Events: enough to tell keys apart and
// match a Secret to a status, without the key itself.
func a2aKeyID(public string) string {
	sum := sha256.Sum256([]byte(public))
	return hex.EncodeToString(sum[:a2aKeyIDBytes])
}

// clusterPublic validates a stored public cluster key.
func clusterPublic(raw []byte) (string, bool) {
	p := string(raw)
	if !nkeys.IsValidPublicClusterKey(p) {
		return "", false
	}
	return p, true
}

// reconcileA2AKeyRotation ensures the key, advances a rotation that is due,
// and returns what to render.
func (r *PlatformAgentReconciler) reconcileA2AKeyRotation(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation) (a2aKeyRotationState, error) {
	// An active key of a type this operator doesn't know, perhaps from a
	// later one rolled back from, is never written over, in any phase. It
	// is checked before the ensure, which would replace a seed it can't
	// read with a fresh key.
	if held, stop, err := r.foreignActiveA2AKey(ctx, agent, k); stop {
		return held, err
	}
	active, err := k.ensure(r, ctx, agent)
	if err != nil {
		return a2aKeyRotationState{}, err
	}
	secret := &corev1.Secret{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Name: k.key.name(agent), Namespace: agent.Namespace}, secret); err != nil {
		return a2aKeyRotationState{}, err
	}
	// The ensure above is the only writer of a fresh key. A read that
	// doesn't match it is a Secret changed between the two reads: fail the
	// pass and requeue rather than render from either. A Secret the ensure
	// repaired keeps its annotations but loses its slots, so this same pass
	// stops a staged rotation (its key can't be read) or finishes a draining
	// one (no previous key is left).
	if p, ok := readA2AClusterKey(secret, k.key); !ok || p.Public != active.Public {
		return a2aKeyRotationState{}, fmt.Errorf("the %s's Secret changed while it was read; retrying", k.key.what)
	}
	ann := secret.Annotations
	now := r.clockNow()
	switch ann[k.annotation(a2aKeyPhase)] {
	case "":
		if want := ann[k.annotation(a2aKeyRotateRequest)]; want != "" && want != ann[k.annotation(a2aKeyRotateHandled)] {
			return r.stageA2AKey(ctx, agent, k, secret, active, want, now)
		}
		if ann[k.annotation(a2aKeySlotActive+"-id")] != a2aKeyID(active.Public) || ann[k.annotation(a2aKeySlotActive+"-type")] != a2aClusterKeyType {
			setAnnotation(secret, k.annotation(a2aKeySlotActive+"-id"), a2aKeyID(active.Public))
			setAnnotation(secret, k.annotation(a2aKeySlotActive+"-type"), a2aClusterKeyType)
			if err := r.Update(ctx, secret); err != nil {
				return a2aKeyRotationState{}, err
			}
		}
		return a2aKeyRotationState{active: active, list: k.renderList(secret, active.Public)}, nil
	case a2aKeyPhaseStaged:
		return r.advanceStagedA2AKey(ctx, agent, k, secret, active, now)
	case a2aKeyPhaseDraining:
		return r.advanceDrainingA2AKey(ctx, agent, k, secret, active, now)
	default:
		// A phase this operator doesn't know, from a later one: render the
		// keys the Secret holds and leave it alone.
		list := k.renderList(secret, active.Public)
		return a2aKeyRotationState{active: active, list: list, reason: a2aKeyRotatingReasonHeld, requeue: a2aKeyRotationHeldRequeue,
			message: fmt.Sprintf("The %s's Secret is in rotation phase %s, which this operator doesn't know; it renders the keys the Secret holds and leaves the rotation as it is.", k.key.what, truncatedValue(ann[k.annotation(a2aKeyPhase)]))}, nil
	}
}

// renderList is the readers' list: the previous slot's key then the active
// one, or the active one then the next slot's, or the active one alone. A
// slot counts when it holds a valid public cluster key other than the active
// one. At most two keys (capability.MaxEntryKeys): with both slots filled,
// which no phase writes, the previous one wins, since what it signed may
// still be read and a staged key signs nothing yet. The order keeps the
// list the same string while a key is staged and after it is promoted.
func (k a2aKeyRotation) renderList(secret *corev1.Secret, active string) string {
	if p, ok := clusterPublic(secret.Data[k.dataKey(a2aKeySlotPrevious, "public")]); ok && p != active {
		return p + "," + active
	}
	if n, ok := clusterPublic(secret.Data[k.dataKey(a2aKeySlotNext, "public")]); ok && n != active {
		return active + "," + n
	}
	return active
}

// slotSpec is k.key with a slot's data entries, for readA2AClusterKey and
// generateA2AClusterKey.
func (k a2aKeyRotation) slotSpec(slot string) a2aClusterKeySecret {
	s := k.key
	s.seedKey, s.publicKey = k.dataKey(slot, "seed"), k.dataKey(slot, "public")
	return s
}

func setAnnotation(obj metav1.Object, key, value string) {
	ann := obj.GetAnnotations()
	if ann == nil {
		ann = map[string]string{}
	}
	ann[key] = value
	obj.SetAnnotations(ann)
}

func deleteAnnotations(obj metav1.Object, keys ...string) {
	ann := obj.GetAnnotations()
	for _, key := range keys {
		delete(ann, key)
	}
	obj.SetAnnotations(ann)
}

func (r *PlatformAgentReconciler) stageA2AKey(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, secret *corev1.Secret, active *a2aClusterKey, want string, now time.Time) (a2aKeyRotationState, error) {
	next, data, err := generateA2AClusterKey(k.slotSpec(a2aKeySlotNext))
	if err != nil {
		return a2aKeyRotationState{}, err
	}
	for name, v := range data {
		secret.Data[name] = v
	}
	setAnnotation(secret, k.annotation(a2aKeyPhase), a2aKeyPhaseStaged)
	setAnnotation(secret, k.annotation(a2aKeyPhaseSince), now.UTC().Format(time.RFC3339))
	setAnnotation(secret, k.annotation(a2aKeyRotateHandled), want)
	setAnnotation(secret, k.annotation(a2aKeySlotActive+"-id"), a2aKeyID(active.Public))
	setAnnotation(secret, k.annotation(a2aKeySlotActive+"-type"), a2aClusterKeyType)
	setAnnotation(secret, k.annotation(a2aKeySlotNext+"-id"), a2aKeyID(next.Public))
	setAnnotation(secret, k.annotation(a2aKeySlotNext+"-type"), a2aClusterKeyType)
	if err := r.Update(ctx, secret); err != nil {
		return a2aKeyRotationState{}, err
	}
	r.recordEvent(agent, corev1.EventTypeNormal, a2aKeyRotationStagedEvent,
		fmt.Sprintf("Staged a new %s, %s, beside %s; the readers roll out listing both, then the new key signs.", k.key.what, a2aKeyID(next.Public), a2aKeyID(active.Public)))
	return a2aKeyRotationState{active: active, list: active.Public + "," + next.Public, reason: a2aKeyRotatingReasonStaged, requeue: a2aKeyRotationStagedRequeue,
		message: k.stagedMessage(active.Public, next.Public, "the readers are rolling out with both keys listed")}, nil
}

func (k a2aKeyRotation) stagedMessage(active, next, progress string) string {
	return fmt.Sprintf("Rotating the %s from %s to %s: %s. The old key signs until every reader replica lists both.", k.key.what, a2aKeyID(active), a2aKeyID(next), progress)
}

// stopA2AKeyRotation clears a staged rotation whose next slot can't be read:
// the readers go back to the active key alone, which still signs.
func (r *PlatformAgentReconciler) stopA2AKeyRotation(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, secret *corev1.Secret, active *a2aClusterKey, why string) (a2aKeyRotationState, error) {
	delete(secret.Data, k.dataKey(a2aKeySlotNext, "seed"))
	delete(secret.Data, k.dataKey(a2aKeySlotNext, "public"))
	deleteAnnotations(secret, k.annotation(a2aKeyPhase), k.annotation(a2aKeyPhaseSince),
		k.annotation(a2aKeySlotNext+"-id"), k.annotation(a2aKeySlotNext+"-type"))
	if err := r.Update(ctx, secret); err != nil {
		return a2aKeyRotationState{}, err
	}
	r.recordEvent(agent, corev1.EventTypeWarning, a2aKeyRotationStoppedEvent,
		fmt.Sprintf("Stopped rotating the %s: %s. %s still signs and is the only key listed; set the rotate annotation to a new value to try again.", k.key.what, why, a2aKeyID(active.Public)))
	return a2aKeyRotationState{active: active, list: active.Public}, nil
}

func (r *PlatformAgentReconciler) advanceStagedA2AKey(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, secret *corev1.Secret, active *a2aClusterKey, now time.Time) (a2aKeyRotationState, error) {
	ann := secret.Annotations
	if t := ann[k.annotation(a2aKeySlotNext+"-type")]; t != a2aClusterKeyType {
		// Perhaps a later operator's key, rolled back from: leave it staged
		// and listed, and don't promote it.
		return k.heldState(active, k.renderList(secret, active.Public),
			fmt.Sprintf("the staged key's type is %s, and this operator rotates only %q", truncatedValue(t), a2aClusterKeyType)), nil
	}
	next, ok := readA2AClusterKey(secret, k.slotSpec(a2aKeySlotNext))
	if !ok {
		return r.stopA2AKeyRotation(ctx, agent, k, secret, active, "the staged key in its Secret can't be read, as after a repair of the Secret")
	}
	list := active.Public + "," + next.Public
	converged, progress, err := r.a2aKeyReadersConverged(ctx, agent, k, list)
	if err != nil {
		return a2aKeyRotationState{}, err
	}
	if !converged {
		return a2aKeyRotationState{active: active, list: list, reason: a2aKeyRotatingReasonStaged, requeue: a2aKeyRotationStagedRequeue,
			message: k.stagedMessage(active.Public, next.Public, progress)}, nil
	}

	// Promote, in one Update: the next key becomes active and the active
	// one previous.
	previousID := a2aKeyID(active.Public)
	secret.Data[k.dataKey(a2aKeySlotActive, "seed")] = []byte(next.Seed)
	secret.Data[k.dataKey(a2aKeySlotActive, "public")] = []byte(next.Public)
	secret.Data[k.dataKey(a2aKeySlotPrevious, "public")] = []byte(active.Public)
	delete(secret.Data, k.dataKey(a2aKeySlotNext, "seed"))
	delete(secret.Data, k.dataKey(a2aKeySlotNext, "public"))
	setAnnotation(secret, k.annotation(a2aKeyPhase), a2aKeyPhaseDraining)
	setAnnotation(secret, k.annotation(a2aKeyPhaseSince), now.UTC().Format(time.RFC3339))
	setAnnotation(secret, k.annotation(a2aKeySlotPrevious+"-id"), previousID)
	setAnnotation(secret, k.annotation(a2aKeySlotPrevious+"-type"), a2aClusterKeyType)
	setAnnotation(secret, k.annotation(a2aKeySlotActive+"-id"), a2aKeyID(next.Public))
	setAnnotation(secret, k.annotation(a2aKeySlotActive+"-type"), a2aClusterKeyType)
	deleteAnnotations(secret, k.annotation(a2aKeySlotNext+"-id"), k.annotation(a2aKeySlotNext+"-type"))
	if err := r.Update(ctx, secret); err != nil {
		return a2aKeyRotationState{}, err
	}
	r.recordEvent(agent, corev1.EventTypeNormal, a2aKeyRotationPromotedEvent,
		fmt.Sprintf("The %s %s now signs; %s stays listed until nothing it signed can still be read.", k.key.what, a2aKeyID(next.Public), previousID))
	promoted := &a2aClusterKey{Seed: next.Seed, Public: next.Public}
	return r.drainingA2AKeyState(ctx, agent, k, promoted, active.Public, now, now), nil
}

func (r *PlatformAgentReconciler) advanceDrainingA2AKey(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, secret *corev1.Secret, active *a2aClusterKey, now time.Time) (a2aKeyRotationState, error) {
	// The type first: a previous key of a type this operator doesn't know,
	// perhaps a later one's, is neither read nor deleted. A later operator,
	// rolled back from, may write a type or a drain start differently; so
	// may a hand edit.
	t := secret.Annotations[k.annotation(a2aKeySlotPrevious+"-type")]
	if t != "" && t != a2aClusterKeyType {
		return k.heldState(active, k.renderList(secret, active.Public), fmt.Sprintf("the previous key's type is %s, and this operator rotates only %q", truncatedValue(t), a2aClusterKeyType)), nil
	}
	previous, ok := clusterPublic(secret.Data[k.dataKey(a2aKeySlotPrevious, "public")])
	if !ok || previous == active.Public {
		// Nothing readable to keep listed: the drain is over.
		return r.finishA2AKeyRotation(ctx, agent, k, secret, active, "")
	}
	// A previous key that can still be read stays listed while its type or
	// the drain clock can't be trusted: dropping it would refuse what it
	// signed.
	list := previous + "," + active.Public
	if t == "" {
		return k.heldState(active, list, "the previous key's type isn't recorded"), nil
	}
	raw := secret.Annotations[k.annotation(a2aKeyPhaseSince)]
	since, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		return k.heldState(active, list, fmt.Sprintf("the Secret's annotation %s is %s, not an RFC 3339 time, so the drain has no start", k.annotation(a2aKeyPhaseSince), truncatedValue(raw))), nil
	}
	if st := r.drainingA2AKeyState(ctx, agent, k, active, previous, since, now); st.list != active.Public {
		return st, nil
	}
	return r.finishA2AKeyRotation(ctx, agent, k, secret, active, previous)
}

// truncatedValue quotes an annotation's value or a key type for a
// condition message or an error, cut to a2aKeyMessageValueMaxRunes.
func truncatedValue(v string) string {
	return fmt.Sprintf("%.*q", a2aKeyMessageValueMaxRunes, v)
}

// heldState is a rotation this operator won't advance: the Secret's keys
// stay listed as they are, and the condition says why.
func (k a2aKeyRotation) heldState(active *a2aClusterKey, list, why string) a2aKeyRotationState {
	return a2aKeyRotationState{active: active, list: list, reason: a2aKeyRotatingReasonHeld, requeue: a2aKeyRotationHeldRequeue,
		message: fmt.Sprintf("Rotating the %s: held, because %s. The keys the Secret holds stay listed; fix the annotation, or delete the Secret to cut to a new key at once.", k.key.what, why)}
}

// drainingA2AKeyState asks the drain clock whether the previous key is due
// to go. Due, it returns the active key alone as the list, and the caller
// finishes.
func (r *PlatformAgentReconciler) drainingA2AKeyState(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, active *a2aClusterKey, previous string, since, now time.Time) a2aKeyRotationState {
	list := previous + "," + active.Public
	due, hold := k.drain(ctx, r, agent, since.Add(a2aBusKubeletSyncWindow), now)
	if hold != "" {
		return a2aKeyRotationState{active: active, list: list, reason: a2aKeyRotatingReasonHeld, requeue: a2aKeyRotationHeldRequeue,
			message: fmt.Sprintf("Rotating the %s: %s signs since %s, and %s stays listed because %s.", k.key.what, a2aKeyID(active.Public), since.UTC().Format(time.RFC3339), a2aKeyID(previous), hold)}
	}
	if now.Before(due) {
		return a2aKeyRotationState{active: active, list: list, reason: a2aKeyRotatingReasonDraining, requeue: max(due.Sub(now), time.Second),
			message: fmt.Sprintf("Rotating the %s: %s signs since %s, and %s stays listed until %s, when nothing it signed can still be read.", k.key.what, a2aKeyID(active.Public), since.UTC().Format(time.RFC3339), a2aKeyID(previous), due.UTC().Format(time.RFC3339))}
	}
	return a2aKeyRotationState{active: active, list: active.Public}
}

func (r *PlatformAgentReconciler) finishA2AKeyRotation(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, secret *corev1.Secret, active *a2aClusterKey, previous string) (a2aKeyRotationState, error) {
	delete(secret.Data, k.dataKey(a2aKeySlotPrevious, "public"))
	deleteAnnotations(secret, k.annotation(a2aKeyPhase), k.annotation(a2aKeyPhaseSince),
		k.annotation(a2aKeySlotPrevious+"-id"), k.annotation(a2aKeySlotPrevious+"-type"))
	if err := r.Update(ctx, secret); err != nil {
		return a2aKeyRotationState{}, err
	}
	dropped := "the previous key"
	if previous != "" {
		dropped = a2aKeyID(previous)
	}
	r.recordEvent(agent, corev1.EventTypeNormal, a2aKeyRotationFinishedEvent,
		fmt.Sprintf("Finished rotating the %s: %s is the only key listed, and %s is dropped.", k.key.what, a2aKeyID(active.Public), dropped))
	return a2aKeyRotationState{active: active, list: active.Public}, nil
}

// a2aKeyReadersConverged: every reader's Deployment has finished rolling out
// a template whose list is `list`. progress says where the first one that
// hasn't stands.
//
// A pod shutting down is counted from the Deployment's terminatingReplicas.
// A server that doesn't report it (the field is beta) hides such a pod, so a
// reader stuck shutting down on an unresponsive node, still subscribed with
// the old list, doesn't hold the promotion. Listing the pods would close
// that; the condition docs name the limit instead.
func (r *PlatformAgentReconciler) a2aKeyReadersConverged(ctx context.Context, agent *agentv1alpha1.PlatformAgent, k a2aKeyRotation, list string) (bool, string, error) {
	for _, reader := range k.readers {
		name := reader.deployment(agent)
		dep := &appsv1.Deployment{}
		if err := r.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, dep); err != nil {
			if apierrors.IsNotFound(err) {
				return false, fmt.Sprintf("Deployment %s is not there yet", name), nil
			}
			return false, "", err
		}
		if a2aKeyReaderList(dep.Spec.Template.Spec, reader.container, k.env) != list {
			return false, fmt.Sprintf("Deployment %s is not yet rendered with both keys", name), nil
		}
		if ro := readA2ADeploymentRollout(dep); !ro.complete() {
			return false, fmt.Sprintf("Deployment %s has %d of %d replicas ready and %d of %d on the template listing both%s", name, ro.ready, ro.desired, ro.updated, ro.desired, ro.earlierText()), nil
		}
	}
	return true, "", nil
}

// a2aKeyReaderList is the reader container's key list variable in a pod
// spec; the last wins, as the kubelet resolves duplicates.
func a2aKeyReaderList(spec corev1.PodSpec, container, name string) string {
	value := ""
	for _, c := range spec.Containers {
		if c.Name != container {
			continue
		}
		for _, e := range c.Env {
			if e.Name == name {
				value = e.Value
			}
		}
	}
	return value
}

// a2aKeyRotatingConditionCurrent and setA2AKeyRotatingCondition carry
// a2aKeyRotatingConditionType on the A2AProvisionRetrying pattern: present
// while a2aProvisionState.keyRotation holds a message, and written by both
// status writers.
func a2aKeyRotatingConditionCurrent(agent *agentv1alpha1.PlatformAgent, st a2aKeyRotationState) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aKeyRotatingConditionType)
	if st.message == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue && existing.Reason == st.reason && existing.Message == st.message
}

func setA2AKeyRotatingCondition(agent *agentv1alpha1.PlatformAgent, st a2aKeyRotationState, now metav1.Time) {
	if st.message == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aKeyRotatingConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aKeyRotatingConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             st.reason,
		Message:            st.message,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

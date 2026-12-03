package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A bus never runs an older NATS server than it has run (#8031).
// Upgrading the server can change its stream store, and a server older than
// the one that wrote a store isn't promised to read it. An operator rolled
// back a release would render its own, older bus image and start that older
// server on the newer one's stores. So the operator records the highest
// server version it has rendered for the bus, on the PlatformAgent, before
// the roll that starts it. It never applies an older image than that, or one
// whose tag doesn't say its version: it keeps the image the bus StatefulSet
// already runs, or, with none, holds the StatefulSet.
//
// The record holds a version and never an image. An annotation is anyone's
// to write who can edit the PlatformAgent, while the bus image comes only from
// the operator's own environment; an image read from the annotation would let
// that edit choose what runs in the bus pod. A forged version can only hold
// the bus where it is.

// a2aBusVersionAnnotation holds the record: the highest NATS server version
// the bus has been rendered with (JSON a2aBusVersionRecord). A later operator
// that steps the bus through several versions keeps it in the same shape,
// which is what an operator rolled back to this one reads. Removing it
// clears the guard.
const a2aBusVersionAnnotation = "kubeagents.x-k8s.io/a2a-bus-server-version"

// a2aBusServerVersion is a NATS server release, major.minor.patch.
type a2aBusServerVersion struct {
	Major, Minor, Patch int
}

func (v a2aBusServerVersion) String() string {
	return fmt.Sprintf("%d.%d.%d", v.Major, v.Minor, v.Patch)
}

// Less reports whether v is an older release than o.
func (v a2aBusServerVersion) Less(o a2aBusServerVersion) bool {
	if v.Major != o.Major {
		return v.Major < o.Major
	}
	if v.Minor != o.Minor {
		return v.Minor < o.Minor
	}
	return v.Patch < o.Patch
}

// parseA2ABusServerVersion reads "2.11.17", or the version at the start of a
// tag such as "2.11.17-alpine". All three parts are required: "2.11" names
// a line, not a release.
func parseA2ABusServerVersion(s string) (a2aBusServerVersion, bool) {
	if i := strings.IndexAny(s, "-+"); i >= 0 {
		s = s[:i]
	}
	parts := strings.Split(s, ".")
	if len(parts) != 3 {
		return a2aBusServerVersion{}, false
	}
	var n [3]int
	for i, p := range parts {
		v, err := strconv.Atoi(p)
		if err != nil || v < 0 || p == "" {
			return a2aBusServerVersion{}, false
		}
		n[i] = v
	}
	return a2aBusServerVersion{Major: n[0], Minor: n[1], Patch: n[2]}, true
}

// a2aBusImageVersion reads the server version from an image reference's tag.
// A reference by digest alone, or a tag that doesn't start with a full
// version (latest, alpine, 2.11), has none.
func a2aBusImageVersion(image string) (a2aBusServerVersion, bool) {
	ref, _, _ := strings.Cut(image, "@")
	slash := strings.LastIndex(ref, "/")
	colon := strings.LastIndex(ref, ":")
	if colon <= slash {
		return a2aBusServerVersion{}, false
	}
	return parseA2ABusServerVersion(ref[colon+1:])
}

// a2aBusVersionRecord is the guard's record.
type a2aBusVersionRecord struct {
	Version a2aBusServerVersion
}

type a2aBusVersionRecordJSON struct {
	Version string `json:"version"`
}

func (r a2aBusVersionRecord) MarshalJSON() ([]byte, error) {
	return json.Marshal(a2aBusVersionRecordJSON{Version: r.Version.String()})
}

func (r *a2aBusVersionRecord) UnmarshalJSON(b []byte) error {
	var raw a2aBusVersionRecordJSON
	if err := json.Unmarshal(b, &raw); err != nil {
		return err
	}
	v, ok := parseA2ABusServerVersion(raw.Version)
	if !ok {
		return fmt.Errorf("bus version record %q: want a full server version", string(b))
	}
	r.Version = v
	return nil
}

// a2aBusVersionRecordOf reads the record from agent. A missing record is nil;
// an unreadable one is an error, which holds the bus rather than drop the
// guard.
func a2aBusVersionRecordOf(agent *agentv1alpha1.PlatformAgent) (*a2aBusVersionRecord, error) {
	raw, ok := agent.Annotations[a2aBusVersionAnnotation]
	if !ok {
		return nil, nil
	}
	var rec a2aBusVersionRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return nil, fmt.Errorf("the %s annotation: %w", a2aBusVersionAnnotation, err)
	}
	return &rec, nil
}

// Why the guard refused the image it was given.
const (
	// a2aBusImageOlder: its version is older than the record's.
	a2aBusImageOlder = "OlderThanRecorded"
	// a2aBusImageUnversioned: its tag doesn't say its version, so it can't be
	// checked against the record.
	a2aBusImageUnversioned = "UnversionedImage"
)

// a2aBusImageDecision is what the guard applies: Image ("" holds the bus
// StatefulSet), why the operator's image was refused (Refused, empty when it
// wasn't), and the record to write before the roll (Record, nil when it
// stands).
type a2aBusImageDecision struct {
	Image   string
	Refused string
	Record  *a2aBusVersionRecord
}

// guardA2ABusImage decides the bus image from the one the operator would
// render (want), the record (nil when there is none), and the server image
// the bus StatefulSet already runs (live, "" when there is none).
func guardA2ABusImage(want string, rec *a2aBusVersionRecord, live string) a2aBusImageDecision {
	v, versioned := a2aBusImageVersion(want)
	refuse := func(why string) a2aBusImageDecision {
		return a2aBusImageDecision{Image: live, Refused: why}
	}
	switch {
	case rec == nil && !versioned:
		return a2aBusImageDecision{Image: want}
	case rec == nil:
		return a2aBusImageDecision{Image: want, Record: &a2aBusVersionRecord{Version: v}}
	case !versioned:
		return refuse(a2aBusImageUnversioned)
	case v.Less(rec.Version):
		return refuse(a2aBusImageOlder)
	case rec.Version.Less(v):
		return a2aBusImageDecision{Image: want, Record: &a2aBusVersionRecord{Version: v}}
	default:
		return a2aBusImageDecision{Image: want}
	}
}

const (
	// a2aBusImageHeldConditionType is present, True, while the version guard
	// renders the recorded bus image instead of the one the operator would
	// render, and absent otherwise. The bus keeps running on the recorded
	// server; nothing else changes.
	a2aBusImageHeldConditionType = "A2ABusImageHeld"
	// a2aBusImageHeldReason is its reason, and the Warning event's.
	a2aBusImageHeldReason = "OlderBusImageRefused"
)

// a2aBusGuard is the guard's outcome for one reconcile: the server image to
// apply ("" holds the bus StatefulSet), and the A2ABusImageHeld message ("" when
// the operator's own image is applied).
type a2aBusGuard struct {
	image, message string
}

// guardA2ABusVersion applies the guard before the bus StatefulSet is built:
// it writes a newer image's record on the agent first, so the record is
// there before the roll that starts it. An unreadable record is an error:
// the bus isn't applied past it.
func (r *PlatformAgentReconciler) guardA2ABusVersion(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (a2aBusGuard, error) {
	rec, err := a2aBusVersionRecordOf(agent)
	if err != nil {
		return a2aBusGuard{}, fmt.Errorf("holding the A2A bus: %w; remove the annotation to clear the version guard", err)
	}
	want := a2aNATSImage()
	live := ""
	if rec != nil {
		sts := &appsv1.StatefulSet{}
		switch err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); {
		case err == nil:
			live = a2aBusServerImageOf(sts)
		case !apierrors.IsNotFound(err):
			return a2aBusGuard{}, fmt.Errorf("reading the A2A bus StatefulSet for its version guard: %w", err)
		}
	}
	d := guardA2ABusImage(want, rec, live)
	if d.Record != nil {
		raw, err := json.Marshal(d.Record)
		if err != nil {
			return a2aBusGuard{}, err
		}
		// A copy is patched, and only the annotation and resource version are
		// taken back: the patch answers with the stored object, which would
		// overwrite the status this reconcile has computed and not yet
		// written. A plain merge patch, not an optimistic one: it sets one
		// key that only the operator writes, and the reconcile's copy often
		// carries no current resource version.
		patched := agent.DeepCopy()
		if patched.Annotations == nil {
			patched.Annotations = map[string]string{}
		}
		patched.Annotations[a2aBusVersionAnnotation] = string(raw)
		if err := r.Patch(ctx, patched, client.MergeFrom(agent.DeepCopy())); err != nil {
			return a2aBusGuard{}, fmt.Errorf("recording the A2A bus server version before its roll: %w", err)
		}
		if agent.Annotations == nil {
			agent.Annotations = map[string]string{}
		}
		agent.Annotations[a2aBusVersionAnnotation] = string(raw)
		agent.ResourceVersion = patched.ResourceVersion
	}
	if d.Refused == "" {
		return a2aBusGuard{image: d.Image}, nil
	}
	msg := a2aBusImageHeldMessage(want, d, rec)
	if existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusImageHeldConditionType); existing == nil || existing.Message != msg {
		r.recordEvent(agent, corev1.EventTypeWarning, a2aBusImageHeldReason, msg)
	}
	return a2aBusGuard{image: d.Image, message: msg}, nil
}

// a2aBusServerImageOf is the image of the bus StatefulSet's server
// container, "" when it has none.
func a2aBusServerImageOf(sts *appsv1.StatefulSet) string {
	for _, c := range sts.Spec.Template.Spec.Containers {
		if c.Name == "nats" {
			return c.Image
		}
	}
	return ""
}

// setA2ABusServerImage puts image on the bus StatefulSet's server container
// and its one-server stale-meta step, which run the same binary. An empty
// image changes nothing: the StatefulSet isn't applied then.
func setA2ABusServerImage(sts *appsv1.StatefulSet, image string) {
	if image == "" {
		return
	}
	spec := &sts.Spec.Template.Spec
	for i := range spec.Containers {
		if spec.Containers[i].Name == "nats" {
			spec.Containers[i].Image = image
		}
	}
	for i := range spec.InitContainers {
		if spec.InitContainers[i].Name == a2aNATSStaleMetaContainer {
			spec.InitContainers[i].Image = image
		}
	}
}

// a2aBusImageHeldMessage says which image was refused, why, what runs
// instead, and how to change it.
func a2aBusImageHeldMessage(want string, d a2aBusImageDecision, rec *a2aBusVersionRecord) string {
	why := "its tag doesn't say its server version, so it can't be checked against the newest version the bus has run"
	if d.Refused == a2aBusImageOlder {
		v, _ := a2aBusImageVersion(want)
		why = fmt.Sprintf("it is NATS server %s, older than %s, which the bus has run, and an older server isn't promised to read a newer one's stores", v, rec.Version)
	}
	kept := fmt.Sprintf("The A2A bus keeps running %s", d.Image)
	if d.Image == "" {
		kept = "The A2A bus StatefulSet isn't applied"
	}
	return fmt.Sprintf("%s instead of %s: %s. Upgrade the operator, or set a bus image whose tag starts with NATS server version %s or later. Removing the %s annotation clears this guard; do that only for a bus whose data you can lose.",
		kept, want, why, rec.Version, a2aBusVersionAnnotation)
}

func a2aBusImageHeldConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusImageHeldConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == a2aBusImageHeldReason && existing.Message == msg
}

func setA2ABusImageHeldCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusImageHeldConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aBusImageHeldConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             a2aBusImageHeldReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

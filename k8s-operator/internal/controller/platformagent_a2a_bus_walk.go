package controller

import (
	"fmt"
	"os"
	"strings"
	"sync"

	corev1 "k8s.io/api/core/v1"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A bus walks to the NATS server version the operator pins one hop at
// a time (#8031). Upstream supports upgrading a cluster one minor line at a
// time, 2.10 to 2.11 to 2.12 to 2.14, and an install may take several of the
// operator's daily releases at once. So the operator renders each listed hop
// above the version the bus has run in turn, and the next only once the bus
// is current on the last (readA2ABusWalkGate), before the pin itself.

// a2aNATSHopImagesEnvVar lists the hop images: comma-separated version=image
// pairs, versions ascending, as the chart renders them from a2aBus.hopImages
// under global.thirdPartyImageRegistry.
const a2aNATSHopImagesEnvVar = "A2A_NATS_HOP_IMAGES"

// a2aBusHop is one NATS server version the walk renders, with its image.
type a2aBusHop struct {
	Version a2aBusServerVersion
	Image   string
}

// defaultA2ANATSHopImages are the hops for an operator rendered outside the
// chart, or one whose A2A_NATS_HOP_IMAGES can't be read. They are the
// inventory's nats-hop-* rows (TestTheCompiledHopsMatchTheInventory).
var defaultA2ANATSHopImages = []a2aBusHop{
	{Version: a2aBusServerVersion{Major: 2, Minor: 11, Patch: 17}, Image: "nats:2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"},
	{Version: a2aBusServerVersion{Major: 2, Minor: 12, Patch: 15}, Image: "nats:2.12.15-alpine@sha256:b270f5e2428354c0335612694d7dd2fb588148e567a5757fdff325ef9c9332e6"},
	{Version: a2aBusServerVersion{Major: 2, Minor: 14, Patch: 10}, Image: "nats:2.14.10-alpine@sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e"},
}

// a2aBusSupportedFloor is the oldest NATS server line upstream supports. An
// image pinned below it is reported (A2ABusServerVersion, BelowSupportedFloor)
// rather than refused: the operator doesn't step a pinned image.
var a2aBusSupportedFloor = a2aBusServerVersion{Major: 2, Minor: 11, Patch: 0}

// parseA2ABusHops reads A2A_NATS_HOP_IMAGES. Every entry needs a plain
// release version, as nats-server reports one, and an image with no space;
// versions must ascend with none twice, so a list edited out of order can't
// make the walk jump.
func parseA2ABusHops(s string) ([]a2aBusHop, error) {
	var hops []a2aBusHop
	for _, entry := range strings.Split(s, ",") {
		entry = strings.TrimSpace(entry)
		version, image, ok := strings.Cut(entry, "=")
		if !ok || image == "" || strings.ContainsAny(image, " \t") {
			return nil, fmt.Errorf("%s entry %q: want version=image", a2aNATSHopImagesEnvVar, entry)
		}
		v, ok := parseA2ABusServerVersion(version)
		if !ok || version != v.String() {
			return nil, fmt.Errorf("%s entry %q: %q is not a NATS server release such as 2.12.15", a2aNATSHopImagesEnvVar, entry, version)
		}
		if n := len(hops); n > 0 && !hops[n-1].Version.Less(v) {
			return nil, fmt.Errorf("%s: %s follows %s; list the versions once each, ascending", a2aNATSHopImagesEnvVar, v, hops[n-1].Version)
		}
		hops = append(hops, a2aBusHop{Version: v, Image: image})
	}
	return hops, nil
}

var a2aBusHopsLogOnce sync.Once

// a2aBusHopImagesIgnoredReason is the Warning sent when A2A_NATS_HOP_IMAGES
// is ignored.
const a2aBusHopImagesIgnoredReason = "A2ABusHopImagesIgnored"

// a2aBusHops is the hop table: A2A_NATS_HOP_IMAGES when it reads, else the
// compiled defaults.
func a2aBusHops() []a2aBusHop {
	hops, _ := a2aBusHopsRead()
	return hops
}

// a2aBusHopsRead is the hop table and, when A2A_NATS_HOP_IMAGES is set but
// ignored, why. A value that doesn't read is logged once and never leaves the
// walk without hops, which would jump the bus to the pin; the reconcile
// reports it on the PlatformAgent (warnA2ABusHopsIgnored, a2aBusHopsIgnoredNote).
func a2aBusHopsRead() ([]a2aBusHop, error) {
	raw := os.Getenv(a2aNATSHopImagesEnvVar)
	if strings.TrimSpace(raw) == "" {
		return defaultA2ANATSHopImages, nil
	}
	hops, err := parseA2ABusHops(raw)
	if err == nil {
		err = a2aBusHopsCoverTheDefaults(hops)
	}
	if err != nil {
		a2aBusHopsLogOnce.Do(func() {
			logf.Log.Error(err, "the A2A bus hop images can't be read; the walk uses the operator's own, keeping a step image it already renders from the list's or the operator's registry path")
		})
		return defaultA2ANATSHopImages, err
	}
	return hops, nil
}

// a2aBusHopsIgnoredNote is the sentence a walk's condition message carries
// while A2A_NATS_HOP_IMAGES is ignored, naming why: on an install that can't
// reach the operator's own images, it is why a step won't pull.
func a2aBusHopsIgnoredNote(err error) string {
	return fmt.Sprintf("%s (a2aBus.hopImages) was ignored, so the image the StatefulSet names for a step is kept when the list or the operator's registry names its repository, and a step it doesn't name yet takes the operator's own hop, which a mirrored install may not be able to pull: %v.", a2aNATSHopImagesEnvVar, err)
}

// warnA2ABusHopsIgnored sends a Warning when A2A_NATS_HOP_IMAGES is ignored,
// once per PlatformAgent and reason, and forgets it once the list reads.
func (r *PlatformAgentReconciler) warnA2ABusHopsIgnored(agent *agentv1alpha1.PlatformAgent, err error) {
	if err == nil {
		r.busHopsIgnoredWarned.Delete(agent.UID)
		return
	}
	if prev, ok := r.busHopsIgnoredWarned.Load(agent.UID); ok && prev.(string) == err.Error() {
		return
	}
	r.busHopsIgnoredWarned.Store(agent.UID, err.Error())
	r.recordEvent(agent, corev1.EventTypeWarning, a2aBusHopImagesIgnoredReason, a2aBusHopsIgnoredNote(err))
}

// a2aBusPinned reports whether want, the image the operator renders, is one
// someone set rather than the operator's pin: its version differs from
// defaultA2ANATSImage's, or it has none. A mirror of the pin has the pin's
// version and isn't pinned. A pinned image isn't walked; the guard still
// applies to it.
func a2aBusPinned(want string) (pinned bool, v a2aBusServerVersion, versioned bool) {
	v, versioned = a2aBusImageVersion(want)
	pin, _ := a2aBusImageVersion(defaultA2ANATSImage)
	return !versioned || v != pin, v, versioned
}

// nextA2ABusStep is the image to render after rec, the version the bus has
// run: the lowest listed hop above rec and below target, else the target's
// own image. None once rec is at or above target. A hop at target's version
// is skipped, so the walk ends on the operator's image, not the table's.
func nextA2ABusStep(rec, target a2aBusServerVersion, targetImage string, hops []a2aBusHop) (a2aBusHop, bool) {
	if !rec.Less(target) {
		return a2aBusHop{}, false
	}
	for _, h := range hops {
		if rec.Less(h.Version) && h.Version.Less(target) {
			return h, true
		}
	}
	return a2aBusHop{Version: target, Image: targetImage}, true
}

// a2aBusHopsCoverTheDefaults refuses a hop list that would walk differently
// from the operator's own: one that leaves out a version the operator steps
// through, or adds one, or whose image's tag says another version than its
// entry. A mirror changes the images, never the versions; a list that skips
// a hop would jump the bus a minor line upstream doesn't support.
func a2aBusHopsCoverTheDefaults(hops []a2aBusHop) error {
	if len(hops) != len(defaultA2ANATSHopImages) {
		return fmt.Errorf("%s lists %d versions; the operator steps through %d (%s)", a2aNATSHopImagesEnvVar, len(hops), len(defaultA2ANATSHopImages), a2aBusHopVersions(defaultA2ANATSHopImages))
	}
	for i, h := range hops {
		if h.Version != defaultA2ANATSHopImages[i].Version {
			return fmt.Errorf("%s lists %s; the operator steps through %s", a2aNATSHopImagesEnvVar, a2aBusHopVersions(hops), a2aBusHopVersions(defaultA2ANATSHopImages))
		}
		if v, ok := a2aBusImageVersion(h.Image); !ok || v != h.Version {
			return fmt.Errorf("%s entry %s=%s: the image's tag must start with %s", a2aNATSHopImagesEnvVar, h.Version, h.Image, h.Version)
		}
	}
	return nil
}

func a2aBusHopVersions(hops []a2aBusHop) string {
	out := make([]string, len(hops))
	for i, h := range hops {
		out[i] = h.Version.String()
	}
	return strings.Join(out, ", ")
}

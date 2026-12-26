package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"time"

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
// that edit choose what runs in the bus pod. A forged or unreadable record can
// only hold the bus where it is, and a refused image keeps the live one only
// when it is the operator's own repository at or above the record.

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
	s = strings.TrimPrefix(s, "v")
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

// a2aBusEarlierPinDigests are the NATS server images earlier releases of
// this operator pinned, by their multi-arch index digest. The current pin
// (defaultA2ANATSImage) isn't listed: its entry is read from that constant
// (a2aBusKnownDigestVersion), so moving the pin can't leave this table behind.
// When the pin moves, its old digest is added here.
var a2aBusEarlierPinDigests = map[string]string{
	"sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927": "2.10.29", // nats:2.10.29-alpine
	"sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00": "2.11.17", // nats:2.11.17-alpine
	"sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e": "2.14.10", // nats:2.14.10-alpine
}

// a2aBusKnownDigestVersion is the version of a pinned image's digest: the
// current pin's from defaultA2ANATSImage's own tag, or an earlier pin's.
// A reference by digest alone to one of them, as a mirror that keeps digests
// may serve it, still says its version.
func a2aBusKnownDigestVersion(digest string) (string, bool) {
	if ref, pinned, ok := strings.Cut(defaultA2ANATSImage, "@"); ok && pinned == digest {
		if colon := strings.LastIndex(ref, ":"); colon > strings.LastIndex(ref, "/") {
			return ref[colon+1:], true
		}
	}
	v, ok := a2aBusEarlierPinDigests[digest]
	return v, ok
}

// a2aBusImageVersion reads the server version from an image reference's tag,
// or, with none in the tag, from a digest this operator pins or pinned
// (a2aBusKnownDigestVersion). Any other
// reference by digest alone, or a tag that doesn't start with a full version
// (latest, alpine, 2.11), has none.
func a2aBusImageVersion(image string) (a2aBusServerVersion, bool) {
	ref, digest, _ := strings.Cut(image, "@")
	slash := strings.LastIndex(ref, "/")
	if colon := strings.LastIndex(ref, ":"); colon > slash {
		tag := ref[colon+1:]
		if a2aBusTagIsPreRelease(tag) {
			// A pre-release (2.15.0-rc.1) isn't the release its number
			// names, and its /varz says so: it says no version here.
			return a2aBusServerVersion{}, false
		}
		if v, ok := parseA2ABusServerVersion(tag); ok {
			return v, true
		}
	}
	if known, ok := a2aBusKnownDigestVersion(digest); ok {
		return parseA2ABusServerVersion(known)
	}
	return a2aBusServerVersion{}, false
}

// a2aBusTagIsPreRelease reports whether a tag's suffix after the version
// names a pre-release (rc, beta, alpha, preview, dev), not a variant such as
// alpine.
func a2aBusTagIsPreRelease(tag string) bool {
	_, rest, ok := strings.Cut(tag, "-")
	if !ok {
		return false
	}
	rest = strings.ToLower(rest)
	for _, p := range []string{"rc", "beta", "alpha", "pre", "dev"} {
		if strings.HasPrefix(rest, p) {
			return true
		}
	}
	return false
}

// a2aBusImageRepository is an image reference without its tag and digest, in
// Docker's normalized form, so the spellings of one Docker Hub repository
// (nats, library/nats, docker.io/library/nats, index.docker.io/...) compare
// equal: the chart renders the long one and the operator's built-in default
// the short one.
func a2aBusImageRepository(image string) string {
	ref, _, _ := strings.Cut(image, "@")
	if colon := strings.LastIndex(ref, ":"); colon > strings.LastIndex(ref, "/") {
		ref = ref[:colon]
	}
	domain, path := "docker.io", ref
	if first, rest, ok := strings.Cut(ref, "/"); ok && (strings.ContainsAny(first, ".:") || first == "localhost") {
		domain, path = first, rest
	}
	switch domain {
	case "index.docker.io", "registry-1.docker.io":
		domain = "docker.io"
	}
	if domain == "docker.io" && !strings.Contains(path, "/") {
		path = "library/" + path
	}
	return domain + "/" + path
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
		return nil, err
	}
	return &rec, nil
}

// a2aBusRanAnnotation records, apart from the version record, the newest NATS
// server version a bus server has reported from /varz: what has run on the
// stores, never a target (#9227). It is only raised, by the operator, from
// the servers. The version record keeps its meaning (the newest of what ran
// and what a roll is about to run), so an operator that doesn't know this
// annotation is guarded as before; this one lowers the record to it only
// where the record names a version no server ran.
//
// It is stamped with the record this operator last wrote beside it. A record
// that doesn't match the stamp was changed by another writer (an older
// operator after a rollback, which raises the record from the servers but
// doesn't know this annotation, or a person), so this one can't tell whether
// it ran: it counts as run.
const a2aBusRanAnnotation = "kubeagents.x-k8s.io/a2a-bus-server-version-ran"

// a2aBusRanRecord is the ran annotation: the version (nil when no server has
// answered yet) and the record it was stamped beside ("" for none).
type a2aBusRanRecord struct {
	Version *a2aBusServerVersion
	Record  string
}

type a2aBusRanRecordJSON struct {
	Version string `json:"version"`
	Record  string `json:"record"`
}

func (r a2aBusRanRecord) MarshalJSON() ([]byte, error) {
	raw := a2aBusRanRecordJSON{Record: r.Record}
	if r.Version != nil {
		raw.Version = r.Version.String()
	}
	return json.Marshal(raw)
}

func (r *a2aBusRanRecord) UnmarshalJSON(b []byte) error {
	var raw a2aBusRanRecordJSON
	if err := json.Unmarshal(b, &raw); err != nil {
		return err
	}
	r.Record = raw.Record
	r.Version = nil
	if raw.Version == "" {
		return nil
	}
	v, ok := parseA2ABusServerVersion(raw.Version)
	if !ok {
		return fmt.Errorf("bus ran record %q: want a full server version", string(b))
	}
	r.Version = &v
	return nil
}

// a2aBusRecordStamp is the stamp for a record: its version, or "" for none.
func a2aBusRecordStamp(rec *a2aBusVersionRecord) string {
	if rec == nil {
		return ""
	}
	return rec.Version.String()
}

// a2aBusRanOf reads what has run, given the record as it stands (rec, or
// recErr when it can't be read), and whether it is to be written back.
//   - Absent or unreadable, with a record: seeded from the record. That is
//     state from before the annotation, or one a person broke, and is never
//     taken as proof that its record didn't run, so a record stranded then
//     is not lowered.
//   - Absent with no record: nothing has run yet, as far as it shows.
//   - Stamped beside another record than the one standing: another writer
//     changed the record, and that version counts as run.
func a2aBusRanOf(agent *agentv1alpha1.PlatformAgent, rec *a2aBusVersionRecord, recErr error) (ran *a2aBusServerVersion, changed bool) {
	var r a2aBusRanRecord
	raw, ok := agent.Annotations[a2aBusRanAnnotation]
	if ok && json.Unmarshal([]byte(raw), &r) != nil {
		ok = false
	}
	switch {
	case recErr != nil:
		return r.Version, false
	case !ok && rec == nil:
		return nil, false
	case !ok:
		v := rec.Version
		return &v, true
	case r.Record != a2aBusRecordStamp(rec):
		ran = r.Version
		if rec != nil && (ran == nil || ran.Less(rec.Version)) {
			v := rec.Version
			ran = &v
		}
		return ran, true
	}
	return r.Version, false
}

// Why the guard refused the image it was given.
const (
	// a2aBusImageOlder: its version is older than the record's.
	a2aBusImageOlder = "OlderThanRecorded"
	// a2aBusImageUnversioned: its tag doesn't say its version, so it can't be
	// checked against the record.
	a2aBusImageUnversioned = "UnversionedImage"
	// a2aBusRecordUnreadable: the record annotation can't be read, so nothing
	// can be checked against it.
	a2aBusRecordUnreadable = "UnreadableRecord"
	// a2aBusServersUnread: a server's version can't be read, and the change
	// the bus would take waits on it (a roll above the record, a repair an
	// unread server blocks, or the walk's own hold).
	a2aBusServersUnread = "ServersUnread"
)

// a2aBusImageDecision is what the guard applies: Image ("" holds the bus
// StatefulSet), why the operator's image was refused (Refused, empty when it
// wasn't), and the record to write before the roll (Record, nil when it
// stands).
type a2aBusImageDecision struct {
	Image   string
	Refused string
	Record  *a2aBusVersionRecord
	// Live is the image the bus StatefulSet runs, for a refusal's message.
	Live string
	// For an UnsafeRoll refusal: the version the bus would run, the newest
	// that has run on the stores, and the servers it breaks the rule for.
	unsafeTarget  a2aBusServerVersion
	unsafeNewest  a2aBusServerVersion
	unsafeServers []string
	// unsafeAtNewest are the servers an image at unsafeNewest itself would
	// move more than one released line: when set, no image is safe.
	unsafeAtNewest []string
	// For a ServersUnread refusal from the final gate: what blocks the roll.
	unreadBlockers []string
}

// guardA2ABusImage decides the bus image from the one the operator would
// render (want), the record (nil when there is none; recErr when it can't be
// read), and the server image the bus StatefulSet already runs (live, ""
// when there is none).
//
// A refused image keeps live only when live is plausibly the newer server the
// record speaks of: the operator's own repository (want's), a tag with a full
// version, at or above the record. Anything else holds the StatefulSet: an
// image someone edited into it isn't re-applied while the bus is held.
func guardA2ABusImage(want string, rec *a2aBusVersionRecord, recErr error, live string) a2aBusImageDecision {
	liveV, liveVersioned := a2aBusImageVersion(live)
	keepable := func(floor *a2aBusServerVersion) bool {
		if live == "" || !liveVersioned || a2aBusImageRepository(live) != a2aBusImageRepository(want) {
			return false
		}
		return floor == nil || !liveV.Less(*floor)
	}
	refuse := func(why string, floor *a2aBusServerVersion, record *a2aBusVersionRecord) a2aBusImageDecision {
		d := a2aBusImageDecision{Refused: why, Record: record}
		if keepable(floor) {
			d.Image = live
		}
		return d
	}
	if recErr != nil {
		return refuse(a2aBusRecordUnreadable, nil, nil)
	}
	v, versioned := a2aBusImageVersion(want)
	var seeded *a2aBusVersionRecord
	if rec == nil && keepable(nil) {
		// No record (an install from before the guard, a re-created
		// PlatformAgent, or one stripped of it), but a bus running: it counts
		// as the record, and is written as one.
		rec = &a2aBusVersionRecord{Version: liveV}
		seeded = rec
		if !versioned || v.Less(liveV) {
			why := a2aBusImageOlder
			if !versioned {
				why = a2aBusImageUnversioned
			}
			return refuse(why, &liveV, rec)
		}
	}
	switch {
	case rec == nil && !versioned:
		return a2aBusImageDecision{Image: want}
	case rec == nil:
		return a2aBusImageDecision{Image: want, Record: &a2aBusVersionRecord{Version: v}}
	case !versioned:
		return refuse(a2aBusImageUnversioned, &rec.Version, nil)
	case v.Less(rec.Version):
		return refuse(a2aBusImageOlder, &rec.Version, nil)
	case rec.Version.Less(v):
		return a2aBusImageDecision{Image: want, Record: &a2aBusVersionRecord{Version: v}}
	default:
		return a2aBusImageDecision{Image: want, Record: seeded}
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
	// version is the A2ABusServerVersion condition to write, and requeue how
	// soon to read the walk's gate again (0 when no walk is under way).
	version a2aBusVersionState
	requeue time.Duration
}

// guardA2ABusVersion applies the guard before the bus StatefulSet is built:
// it writes a newer image's record on the agent first, so the record is
// there before the roll that starts it. An unreadable record is a refusal
// (a2aBusRecordUnreadable), never an error: the rest of the A2A reconcile
// goes on and only the bus waits on it.
// confHash is the config hash the bus StatefulSet is about to be built with
// ("" when unknown): a walk doesn't take a step on a reconcile that also
// changes it, so a config roll goes alone, at the version the bus runs.
func (r *PlatformAgentReconciler) guardA2ABusVersion(ctx context.Context, agent *agentv1alpha1.PlatformAgent, confHash string) (a2aBusGuard, error) {
	rec, recErr := a2aBusVersionRecordOf(agent)
	stored := rec
	want := a2aNATSImage()
	_, hopsIgnored := a2aBusHopsRead()
	r.warnA2ABusHopsIgnored(agent, hopsIgnored)
	live := ""
	sts := &appsv1.StatefulSet{}
	switch err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); {
	case err == nil:
		live = a2aBusServerImageOf(sts)
	case !apierrors.IsNotFound(err):
		return a2aBusGuard{}, fmt.Errorf("reading the A2A bus StatefulSet for its version guard: %w", err)
	}
	var stsRead *appsv1.StatefulSet
	if live != "" {
		stsRead = sts
	}
	var version a2aBusVersionState
	var requeue time.Duration
	var d a2aBusImageDecision
	pinned, wantV, wantVersioned := a2aBusPinned(want)
	// One read of the servers decides this reconcile (the hold rule's
	// invariant 4). A steady bus (on the operator's image at its record,
	// not walking, every server that answered the last read at the record,
	// its pods unchanged since) isn't read.
	var srv a2aBusServers
	steady := recErr == nil && rec != nil && wantVersioned && rec.Version == wantV && live == want && r.a2aBusWalkDone(agent, wantV) && !a2aBusRollFrozen(stsRead) && r.a2aBusServersSettled(agent)
	if podsChanged := stsRead != nil && r.a2aBusPodsChanged(ctx, agent); stsRead != nil && (!steady || podsChanged) {
		srv = r.readA2ABusServers(ctx, agent, stsRead)
	}
	// A server that answered above the record has written the stores with
	// its version: the record is raised to it first, and lowered only to a
	// version a server ran (invariant 3; #9227, below).
	var raised *a2aBusVersionRecord
	if recErr == nil && rec != nil && srv.anyRead && rec.Version.Less(srv.newest) {
		raised = &a2aBusVersionRecord{Version: srv.newest}
		rec = raised
	}
	// What has run, apart from what is meant to (#9227): ran is raised from
	// the servers here, before anything reads it, so a value set down by
	// hand can't fall below a server that runs now. A record above every
	// version that ran, while every server answers and the operator no
	// longer targets it, was raised from a tag no server ever ran (a pin
	// reverted before any pod moved, or a tag that doesn't name its binary):
	// it goes back to ran, so the bus isn't held over it.
	ran, ranChanged := a2aBusRanOf(agent, stored, recErr)
	if srv.anyRead && (ran == nil || ran.Less(srv.newest)) {
		v := srv.newest
		ran, ranChanged = &v, true
	}
	var lowered *a2aBusVersionRecord
	if recErr == nil && rec != nil && ran != nil && ran.Less(rec.Version) && srv.known && wantVersioned && wantV.Less(rec.Version) {
		lowered = &a2aBusVersionRecord{Version: *ran}
		rec = lowered
	}
	// A read that found a server answering behind the record keeps the next
	// pass reading: a hold is recomputed on every pass, never reported
	// Current because the bus looks steady (#8951). A server that doesn't
	// answer doesn't: alone it holds nothing on a bus that doesn't roll, and
	// reading it each pass would cost a timeout every reconcile.
	settledNow := false
	if srv.read {
		wasSettled := r.a2aBusServersSettled(agent)
		settledNow = !wasSettled && recErr == nil && rec != nil && srv.answeredRun(rec.Version)
		r.busServersSettled.Store(agent.UID, recErr == nil && rec != nil && srv.answeredRun(rec.Version))
	}
	switch {
	case recErr != nil:
		d = guardA2ABusImage(want, rec, recErr, live)
	case pinned:
		if rec == nil && srv.anyRead && wantVersioned {
			// With no record, a versioned pin is judged against the newest
			// server that answered, which becomes the record. An unversioned
			// pin can't be judged by version and renders as before.
			raised = &a2aBusVersionRecord{Version: srv.newest}
			rec = raised
		}
		d = guardA2ABusImage(want, rec, recErr, live)
		if d.Refused == "" {
			// A refused pin isn't what runs; A2ABusImageHeld reports it.
			version = a2aBusPinnedState(want, wantV, wantVersioned)
		}
	default:
		// The walk starts from the record, or with none from the version the
		// bus runs, which is then written as the record (as the guard seeds
		// one).
		var start *a2aBusServerVersion
		seeded := raised
		liveV, liveVersioned := a2aBusImageVersion(live)
		untrusted := rec == nil && liveVersioned && liveV.Less(wantV) && !a2aBusImageIsOwn(live, liveV, want)
		switch {
		case rec != nil:
			start = &rec.Version
		case untrusted:
			// No record, and an image that isn't the operator's runs an older
			// server: its version can't be trusted to walk from.
		case liveVersioned:
			v := liveV
			if srv.anyRead && v.Less(srv.newest) {
				v = srv.newest
			}
			start = &v
			seeded = &a2aBusVersionRecord{Version: v}
		}
		if untrusted && start == nil {
			d = a2aBusImageDecision{Refused: a2aBusRecordAhead, Live: live}
		} else if start != nil && (start.Less(wantV) || (*start == wantV && !r.a2aBusWalkDone(agent, wantV))) {
			configRolls := confHash != "" && stsRead != nil && stsRead.Spec.Template.Annotations[a2aConfigHashAnnotation] != confHash
			step := r.walkA2ABus(ctx, agent, stsRead, *start, seeded, wantV, want, live, configRolls, srv)
			d, version = step.decision, step.version
			if !step.done {
				requeue = a2aBusWalkPoll
			}
		} else {
			if seeded != nil && rec == nil {
				rec = seeded
			}
			d = guardA2ABusImage(want, rec, recErr, live)
			if d.Refused == "" {
				version = a2aBusCurrentState(wantV)
				// Servers that answered behind the operator's version are
				// mid-roll to it, whatever the record says: Current waits for
				// them (#8986), and the pass looks again soon.
				if behind := a2aBusServersBehind(srv, wantV); len(behind) > 0 {
					version = a2aBusSteppingState(srv.oldest, wantV, wantV, "is there once every server is current on it ("+strings.Join(behind, ", ")+")")
					requeue = a2aBusWalkPoll
				}
			}
			if seeded != nil && d.Record == nil {
				d.Record = seeded
			}
		}
	}
	if raised != nil && d.Record == nil {
		d.Record = raised
	}
	// The record is lowered only where the StatefulSet is left on an image no
	// newer than it: one that stays on the recorded version keeps the record,
	// so a rollback mid-roll is still guarded.
	if lowered != nil && d.Record == nil {
		image := d.Image
		if image == "" {
			image = live
		}
		if v, ok := a2aBusImageVersion(image); ok && !lowered.Version.Less(v) {
			d.Record = lowered
		} else {
			// Not lowered: the hold names the record as it stands.
			rec = stored
			if raised != nil {
				rec = raised
			}
		}
	}
	// A hold that advises an image (the record hold, an older image refused)
	// advises one at or above the record. If an image at the record itself
	// would move a server that answered more than one released line, no
	// single image is safe, and the hold says so in its place.
	if (d.Refused == a2aBusRecordAhead || d.Refused == a2aBusImageOlder) && rec != nil && srv.known {
		if bad := a2aBusUnsafeTarget(rec.Version, srv); len(bad) > 0 {
			d = a2aBusImageDecision{Refused: a2aBusUnsafeRoll, Live: live, Record: d.Record, unsafeTarget: rec.Version, unsafeNewest: rec.Version, unsafeServers: bad, unsafeAtNewest: bad}
		}
	}
	// The final gate (invariants 1 and 2): any change of the StatefulSet's
	// image waits for every server to answer, and the image the bus would
	// run must be no older than what has run on the stores and at most one
	// released line above every server. Keeping the StatefulSet as it is
	// never waits on a read; a kept image that breaks the rule is held
	// when every server answered, which leaves the StatefulSet as it is.
	if recErr == nil && d.Refused == "" && d.Image != "" && live != "" {
		if x, ok := a2aBusImageVersion(d.Image); ok {
			roll := d.Image != live
			if roll && !srv.read {
				srv = r.readA2ABusServers(ctx, agent, stsRead)
			}
			n := x
			if rec != nil && x.Less(rec.Version) {
				n = rec.Version
			}
			if srv.anyRead && n.Less(srv.newest) {
				n = srv.newest
			}
			bad := a2aBusUnsafeTarget(x, srv)
			unsafe := x.Less(n) || len(bad) > 0
			switch {
			case unsafe && (roll || srv.known):
				// "No image is safe" is judged at the floor (the record, or the
				// newest server above it), not at x: an image too far above a
				// uniform bus has a safe one below it.
				var atFloor []string
				if floor, ok := a2aBusFloor(rec, srv); ok {
					atFloor = a2aBusUnsafeTarget(floor, srv)
				}
				d = a2aBusImageDecision{Refused: a2aBusUnsafeRoll, Live: live, Record: raised, unsafeTarget: x, unsafeNewest: n, unsafeServers: bad, unsafeAtNewest: atFloor}
				version = a2aBusVersionState{}
			case roll && !srv.known:
				// A roll to the record's version is a repair: it never goes
				// below what is known to have run. It goes ahead with servers
				// unread, unless one of them may have run something newer.
				// A roll above the record waits for every server.
				var blockers []string
				if rec == nil {
					blockers = []string{"no recorded version to repair to"}
				} else if x != rec.Version {
					blockers = []string{"a roll above the recorded version"}
				} else {
					blockers = r.a2aBusUnreadBlockers(ctx, agent, srv, rec.Version)
				}
				if len(blockers) > 0 {
					d = a2aBusImageDecision{Refused: a2aBusServersUnread, Live: live, Record: raised, unreadBlockers: blockers}
					version = a2aBusVersionState{}
				}
			}
		}
	}
	// The roll freeze (#8688), judged on the image in the StatefulSet's spec
	// now, never on one this pass may apply: frozen at the lowest ordinal on
	// the new revision while that image would move a server that answered
	// against the hold rule and a roll is pending; released only once every
	// server answers and it is safe for each; otherwise left as it is.
	freezeNote := ""
	// freezeStands: a freeze is set or stands after this pass. Only then is
	// a freeze with no hold reported as RollPaused: the OnDelete note alone
	// freezes nothing (#9301).
	freezeStands := false
	if stsRead != nil && srv.read && srv.anyRead {
		floor, hasFloor := a2aBusFloor(rec, srv)
		unsafeLive := a2aBusSpecImageMovesUnsafely(live, floor, hasFloor, rec != nil || recErr != nil, srv)
		switch {
		case unsafeLive && stsRead.Spec.UpdateStrategy.Type == appsv1.OnDeleteStatefulSetStrategyType:
			freezeNote = fmt.Sprintf(a2aBusRollOnDeleteNote, stsRead.Name)
		case unsafeLive:
			frozenAt := int32(-1)
			if a2aBusRollFrozen(stsRead) {
				frozenAt = a2aBusRollPartition(stsRead)
			}
			read, err := r.a2aBusFreezePartition(ctx, agent, stsRead, frozenAt)
			if err != nil {
				return a2aBusGuard{}, err
			}
			if read.pending {
				if err := r.setA2ABusRollFreeze(ctx, agent, stsRead, a2aBusRollFreeze, read.partition); err != nil {
					return a2aBusGuard{}, err
				}
				freezeNote = fmt.Sprintf(a2aBusRollFreezeNote, stsRead.Name, read.partition)
				if read.whole {
					freezeNote += a2aBusRollFreezeWholeNote
				}
				freezeNote += a2aBusStrandedNote(read)
				freezeStands = true
			} else if frozenAt >= 0 {
				// Nothing pending means every live pod is on the update
				// revision, so none is stranded and there's no line to add.
				freezeNote = fmt.Sprintf(a2aBusRollFreezeNote, stsRead.Name, frozenAt)
				freezeStands = true
			}
		case !unsafeLive && srv.known:
			if err := r.setA2ABusRollFreeze(ctx, agent, stsRead, a2aBusRollRelease, 0); err != nil {
				return a2aBusGuard{}, err
			}
		case a2aBusRollFrozen(stsRead):
			freezeNote, freezeStands = r.a2aBusStandingFreezeNote(ctx, agent, stsRead), true
		}
	}
	// A freeze stands on a pass that couldn't judge it (no server answered):
	// still reported.
	if freezeNote == "" && a2aBusRollFrozen(stsRead) && !(srv.read && srv.anyRead && srv.known) {
		freezeNote, freezeStands = r.a2aBusStandingFreezeNote(ctx, agent, stsRead), true
	}
	// A freeze that stands with no hold to report it (a server that doesn't
	// answer keeps it from being released) is reported here.
	if freezeNote != "" && d.Refused == "" && freezeStands {
		version = a2aBusVersionState{status: metav1.ConditionFalse, reason: a2aBusVersionReasonRollPaused, message: freezeNote}
	}
	if settledNow && requeue == 0 && !pinned && r.a2aBusWalkHoldsARequest(ctx, agent) {
		// This read is what a busReplicas change or a reshape held as a walk
		// under way (a2aBusWalking) waits for, and the hold is decided before
		// this guard in a pass: come back soon so it is decided again.
		requeue = a2aBusWalkPoll
	}
	r.warnA2ABusVersion(agent, version)
	if d.Record != nil || (ranChanged && recErr == nil) {
		patch := map[string]string{}
		if d.Record != nil {
			raw, err := json.Marshal(d.Record)
			if err != nil {
				return a2aBusGuard{}, err
			}
			patch[a2aBusVersionAnnotation] = string(raw)
		}
		// ran goes with every record this operator writes, stamped with it.
		stamp := a2aBusRecordStamp(stored)
		if d.Record != nil {
			stamp = a2aBusRecordStamp(d.Record)
		}
		if recErr == nil {
			raw, err := json.Marshal(a2aBusRanRecord{Version: ran, Record: stamp})
			if err != nil {
				return a2aBusGuard{}, err
			}
			patch[a2aBusRanAnnotation] = string(raw)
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
		for k, v := range patch {
			patched.Annotations[k] = v
		}
		if err := r.Patch(ctx, patched, client.MergeFrom(agent.DeepCopy())); err != nil {
			return a2aBusGuard{}, fmt.Errorf("recording the A2A bus server version before its roll: %w", err)
		}
		if agent.Annotations == nil {
			agent.Annotations = map[string]string{}
		}
		for k, v := range patch {
			agent.Annotations[k] = v
		}
		agent.ResourceVersion = patched.ResourceVersion
	}
	if d.Refused == "" {
		return a2aBusGuard{image: d.Image, version: version, requeue: requeue}, nil
	}
	if d.Record != nil {
		rec = d.Record
	}
	msg := a2aBusImageHeldMessage(want, d, rec, recErr)
	if freezeNote != "" {
		msg += " " + freezeNote
	}
	if existing := meta.FindStatusCondition(agent.Status.Conditions, a2aBusImageHeldConditionType); existing == nil || existing.Message != msg {
		r.recordEvent(agent, corev1.EventTypeWarning, a2aBusImageHeldReason, msg)
	}
	return a2aBusGuard{image: d.Image, message: msg, version: version}, nil
}

// a2aBusServerImageOf is the image of the bus StatefulSet's server
// container, "" when it has none.
func a2aBusServerImageOf(sts *appsv1.StatefulSet) string {
	for _, c := range sts.Spec.Template.Spec.Containers {
		if c.Name == a2aNATSServerContainer {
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
		if spec.Containers[i].Name == a2aNATSServerContainer {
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
func a2aBusImageHeldMessage(want string, d a2aBusImageDecision, rec *a2aBusVersionRecord, recErr error) string {
	kept := "The A2A bus keeps running " + d.Image + " instead of " + want
	switch d.Image {
	case "":
		kept = "The A2A bus StatefulSet isn't applied instead of " + want
	case want:
		kept = "The A2A bus keeps running " + want
	}
	if d.Refused == a2aBusUnsafeRoll {
		return a2aBusUnsafeRollMessage(kept, d.unsafeTarget, d.unsafeNewest, d.unsafeServers, d.unsafeAtNewest)
	}
	if d.Refused == a2aBusServersUnread {
		names := d.Live
		switch liveV, ok := a2aBusImageVersion(d.Live); {
		case rec == nil:
			// A bus with no record: there is no recorded version to name.
			names += ", the " + a2aBusVersionAnnotation + " annotation records no version,"
		case ok && rec.Version.Less(liveV):
			names += ", newer than NATS server " + rec.Version.String() + ", which the " + a2aBusVersionAnnotation + " annotation records,"
		default:
			names += ", the " + a2aBusVersionAnnotation + " annotation records NATS server " + rec.Version.String() + ","
		}
		msg := fmt.Sprintf("%s: the bus StatefulSet names %s and not every bus server's version can be read from its /varz, so the operator can't tell the newest version that has run on the stores. It holds the change until every server answers; a roll back to the recorded version waits only for what may have run something newer. A server that can't start never answers. If a pod is stuck on an image that never pulled, %s",
			kept, names, a2aBusFixUpOrder)
		if len(d.unreadBlockers) > 0 {
			msg += " What holds it: " + strings.Join(d.unreadBlockers, ", ") + "."
		}
		return msg
	}
	if d.Refused == a2aBusRecordAhead && rec == nil {
		return fmt.Sprintf("%s: the bus runs %s, which isn't this operator's image, and the %s annotation records no version, so the operator can't step the bus from it. Record the version the bus runs in the annotation as {\"version\": \"<major.minor.patch>\"}; the operator then steps it on from there, one version at a time.",
			kept, d.Live, a2aBusVersionAnnotation)
	}
	if d.Refused == a2aBusRecordAhead {
		// A record hold: the recorded version is the newest a server has
		// run (the guard writes it), and not every server runs it. An image
		// at the record is safe for every server that answered (otherwise
		// the hold became UnsafeRoll above). Whatever the
		// StatefulSet's tag says, the safe way on is an image at the recorded
		// version: lowering the record would put an older server on stores a
		// newer one has written, and raising it to a version no server has
		// run would let the operator's image roll over servers further behind.
		runs := d.Live + ", whose tag doesn't say a NATS server version,"
		if liveV, ok := a2aBusImageVersion(d.Live); ok {
			runs = "NATS server " + liveV.String() + " from " + d.Live + ","
		}
		return fmt.Sprintf("%s: the bus StatefulSet names %s and the %s annotation records NATS server %s as the newest version the bus has run, and not every bus server runs it, so the bus can't be stepped from there. To go on, set the bus StatefulSet's server container image to one that is NATS server %s; once every server runs it, the operator steps the bus on from there, one version at a time. Set it on the StatefulSet, not through %s, which would pin the bus at that version instead of stepping it. Don't change the annotation to another version: an older one would put an older server on stores a newer one has written, and one no server has run would let the operator's image roll over servers further behind. The one exception is a record no server ever ran, left by an operator before %s existed (a pin reverted before any pod moved, or a tag that doesn't name its binary): if every server's /varz shows one version, set the annotation to that version and remove %s in the same step. Removing the annotation clears this guard, for a bus whose data you can lose.",
			kept, runs, a2aBusVersionAnnotation, rec.Version, rec.Version, a2aNATSImageEnvVar, a2aBusRanAnnotation, a2aBusRanAnnotation)
	}
	if d.Refused == a2aBusRecordUnreadable {
		return fmt.Sprintf("%s: the %s annotation can't be read (%v), so the image can't be checked against the newest NATS server version the bus has run. Fix the annotation to {\"version\": \"<major.minor.patch>\"}, or remove it to clear this guard; remove it only for a bus whose data you can lose.",
			kept, a2aBusVersionAnnotation, recErr)
	}
	why := "its tag doesn't start with a NATS server version, so it can't be checked against the newest version the bus has run"
	fix := fmt.Sprintf("set a bus image whose tag starts with NATS server version %s or later", rec.Version)
	if ref, digest, ok := strings.Cut(want, "@"); ok && d.Refused == a2aBusImageUnversioned {
		// A digest alone: the same reference with the version tag in front
		// of the digest is the fix, and pins the same image.
		fix = fmt.Sprintf("put the image's version tag in front of its digest, such as %s:%s-alpine@%s for NATS server %s", a2aBusImageRepository(ref), rec.Version, digest, rec.Version)
	}
	if d.Refused == a2aBusImageOlder {
		v, _ := a2aBusImageVersion(want)
		why = fmt.Sprintf("it is NATS server %s, older than %s, the version the %s annotation records, and an older server isn't promised to read a newer one's stores", v, rec.Version, a2aBusVersionAnnotation)
	}
	if d.Image == "" {
		kept += " (the image it runs isn't this operator's repository with a version at or above that)"
	}
	msg := fmt.Sprintf("%s: %s. Upgrade the operator, or %s. Removing the %s annotation clears this guard; do that only for a bus whose data you can lose.",
		kept, why, fix, a2aBusVersionAnnotation)
	if d.Refused == a2aBusImageOlder {
		// A record above every server can be one that really ran (an
		// operator rollback) or a pinned image recorded before any server
		// ran it that then never pulled; the fix-up is for the second.
		msg += " If the record holds that version only because a pinned image never pulled and a pod is stuck on it, " + a2aBusFixUpOrder
	}
	return msg
}

// a2aBusFixUpOrder is the hand fix-up for bus pods stuck on an image that
// never pulled, in the order that keeps a server from being moved onto an
// image it can't run: the partition first, so a pod that starts late isn't
// rolled down; a check that each stuck pod never started, since one that did
// ran its version; and a pod deleted only once the StatefulSet's current
// revision is the image set back, since a pod below the partition comes back
// on the current revision, which after an unfinished roll is an older one.
// The operator's freeze releases a partition it set itself.
const a2aBusFixUpOrder = "note the bus StatefulSet's spec.updateStrategy.rollingUpdate.partition, then set it to the replica count, so the StatefulSet controller rolls no pod onto another image. " +
	"Check that each stuck pod's server container never started (restart count 0, no running or terminated state); if one started, that version ran: don't set the image back, roll forward instead. " +
	"Otherwise set the StatefulSet's server image back to one the bus ran, and check the pods again. " +
	"Then check that the StatefulSet's status.currentRevision equals its status.updateRevision; a deleted pod comes back on the current revision, so if they differ, delete nothing, since a pod could come back on an older server. " +
	"If they match, delete each stuck pod. Once every server answers, the operator lowers the record; then set the partition back to the value you noted, unless the StatefulSet carries the " + a2aBusRollFrozenAnnotation + " annotation, which the operator releases itself."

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

// a2aBusImageIsOwn reports whether image, running version v, comes from the
// operator's own repository or the hop table's for v.
func a2aBusImageIsOwn(image string, v a2aBusServerVersion, want string) bool {
	repo := a2aBusImageRepository(image)
	if repo == a2aBusImageRepository(want) {
		return true
	}
	for _, h := range a2aBusHops() {
		if h.Version == v && repo == a2aBusImageRepository(h.Image) {
			return true
		}
	}
	return false
}

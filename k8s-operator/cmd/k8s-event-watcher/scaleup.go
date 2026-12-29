// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"strings"
	"sync"
	"time"
)

const (
	// reasonFailedScheduling is the scheduler's event for a pod it could not
	// place. It is the scheduler's normal output during a scale-up as much as
	// the first sign of a stuck pod, which is why it has a gate of its own.
	reasonFailedScheduling = "FailedScheduling"
	// reasonTriggeredScaleUp is cluster-autoscaler's event on a pod it has
	// decided to add a node for. While one is live the pod is waiting for
	// capacity that is on its way, not stuck.
	reasonTriggeredScaleUp = "TriggeredScaleUp"
	// reasonNotTriggerScaleUp is cluster-autoscaler's event on a pod it has
	// decided it cannot help ("max node group size reached", "pod didn't
	// trigger scale-up"). It is the point at which an unschedulable pod stops
	// being a scale-up in progress and becomes an incident.
	reasonNotTriggerScaleUp = "NotTriggerScaleUp"
	// scaleUpReporter is the component name cluster-autoscaler records its
	// events under (source.component on the legacy recorder, which client-go
	// copies to reportingController as well). A TriggeredScaleUp or
	// NotTriggerScaleUp from any other reporter is not a verdict: the reason
	// alone would let any controller that reused the two names, on purpose
	// or by accident, hold or release a pod's FailedScheduling. The check
	// authenticates nothing — a principal that can create events in a
	// namespace writes the reporter field too — so it narrows the marks to
	// what says it is the autoscaler's; who may write events there is the
	// cluster's RBAC and admission policy, not this binary's.
	scaleUpReporter = "cluster-autoscaler"

	// defaultScaleUpTTL bounds how long a verdict is remembered when the
	// caller passes none. The dispatcher passes scaleUpMemoTTL, the dedup
	// window with a floor; this is what a caller that passes nothing gets,
	// and the deployed install's dedup window.
	defaultScaleUpTTL = 24 * time.Hour
	// defaultScaleUpEntries caps the memo per cluster. The same bound as
	// pullClassMemo: pending pods are a small fraction of a cluster's pods,
	// and a cluster churning through them must not grow the map without limit.
	// A full memo gives up expired marks first and then the oldest mark in
	// the namespace holding the most (boundedEntries.evictee), so the cap is
	// shared by the cluster's namespaces but a burst of marks in one of them
	// displaces its own before another's. A namespace therefore loses a mark
	// once the memo is full and no other namespace holds more: against one
	// namespace flooding the memo its share is about half the cap, against k
	// of them about cap/(k+1). A TriggeredScaleUp whose FirstAt is older than
	// the hold plus the staleness check holds nothing any more (filter.go):
	// all it still decides is that its pod skips the count and span backstops
	// (which matters when the scheduler's message churns and restarts the
	// event object at count 1). Expiry still ages from the latest mark (At)
	// so a pod being retried keeps its FirstAt, while eviction within a
	// namespace orders TriggeredScaleUp entries by FirstAt (and
	// NotTriggerScaleUp entries by At, via scaleUpEvictAt). That spends any
	// TriggeredScaleUp past the hold plus the staleness check — including one
	// whose At is kept fresh by retries — before any TriggeredScaleUp still
	// holding a pod; what costs a live mark is a namespace holding its share
	// with every mark still inside the hold, and such a pod falls to the
	// count and span backstops.
	defaultScaleUpEntries = 4096
	// scaleUpMemoKeySep joins a pod's namespace and UID into the memo's key.
	// A UID is a UUID and carries no slash, so the join is unambiguous.
	scaleUpMemoKeySep = "/"
)

// scaleUpMemoTTL is how long a dispatcher remembers a pod's marks: the dedup
// window, past which the pod's next FailedScheduling
// is a new incident anyway, but never less than the hold plus the staleness
// check. The floor is what the hold needs. A TriggeredScaleUp holds any
// FailedScheduling sighted within scaleUpHold of the pod's first one (FirstAt,
// never later than the latest), and such an event is
// still judged rather than held as stale for failedSchedulingStaleAfter after
// that sighting, so a mark can be consulted up to the sum of the two after it
// was recorded. Bounded by the dedup window alone, the binary's own defaults
// (a 5m window, a 15m hold) would drop a mark five minutes after the
// scale-up triggered and the next FailedScheduling would read as having no
// verdict at all, with nothing in the log saying the hold had been cut short.
func scaleUpMemoTTL(dedupWindow, scaleUpHold time.Duration) time.Duration {
	floor := scaleUpHold + failedSchedulingStaleAfter
	if dedupWindow > floor {
		return dedupWindow
	}
	return floor
}

// scaleUpVerdict is cluster-autoscaler's most recent ruling on a pod, read off
// the events it records against the pod itself.
type scaleUpVerdict int

const (
	// scaleUpNone means the autoscaler has said nothing about the pod: the
	// cluster has no autoscaler, or it has not evaluated the pod yet.
	scaleUpNone scaleUpVerdict = iota
	// scaleUpTriggered means a node is being provisioned for the pod.
	scaleUpTriggered
	// scaleUpDeclined means the autoscaler will not add a node that helps.
	scaleUpDeclined
)

func (v scaleUpVerdict) String() string {
	switch v {
	case scaleUpTriggered:
		return "triggered"
	case scaleUpDeclined:
		return "declined"
	default:
		return "none"
	}
}

// scaleUpMarkReasons is the two reasons recordMark admits, in the order the
// paged list's mark pass asks the API server for them.
var scaleUpMarkReasons = [...]string{reasonTriggeredScaleUp, reasonNotTriggerScaleUp}

// scaleUpVerdictFor maps the two autoscaler reasons onto a verdict, and
// everything else onto scaleUpNone.
func scaleUpVerdictFor(reason string) scaleUpVerdict {
	switch reason {
	case reasonTriggeredScaleUp:
		return scaleUpTriggered
	case reasonNotTriggerScaleUp:
		return scaleUpDeclined
	default:
		return scaleUpNone
	}
}

// scaleUpMark is one remembered verdict. At is the latest mark's own event
// timestamp, not the time the watcher saw it: an informer relist after a
// restart replays every event still inside the API server's TTL, and a
// TriggeredScaleUp from forty minutes ago must not read as a scale-up in
// progress for a pod that is pending now.
//
// FirstAt is the earliest TriggeredScaleUp stamp the memo has recorded for the
// pod while its entry has been live, zero until one is recorded. The
// scale-up hold is measured from it (filter.go), so a pod cluster-autoscaler
// keeps retrying, each retry a fresh TriggeredScaleUp, is held for the hold
// from its first attempt and not from its latest. A NotTriggerScaleUp in
// between leaves it alone: a decline is not a scale-up attempt, and the pod
// has been waiting since the first one. It goes with the entry, which ages
// from At, so it is dropped when the marks stop (the pod scheduled or was
// deleted, and a bound pod never returns to Pending under the same UID) and
// shares the entry's cap.
type scaleUpMark struct {
	Verdict scaleUpVerdict
	At      time.Time
	FirstAt time.Time
}

// scaleUpEntry is what the memo stores per pod: the latest verdict and the
// pod's first TriggeredScaleUp stamp. The latest stamp is the entry's own
// date in boundedEntries, so expiry ages from it; eviction within a namespace
// orders TriggeredScaleUp entries by firstAt and NotTriggerScaleUp entries by
// the latest stamp (scaleUpEvictAt).
type scaleUpEntry struct {
	verdict scaleUpVerdict
	firstAt time.Time
}

// scaleUpMemo remembers, per involved-object namespace and UID, the latest
// verdict cluster-autoscaler recorded against the pod. It exists because the
// verdict and the FailedScheduling it qualifies are two different events, and
// the dedup key is (UID, Reason), so nothing downstream would correlate them.
//
// The namespace is in the key because the UID alone is the author's word. The
// API server binds an event's namespace to its involved object's, so a mark
// can only be written where its author may create events, but it does not
// check that involvedObject.uid names a real object there; keyed on the UID
// alone, a mark written in one namespace against the UID of a pod in another
// (kube-system's, say, read off kube_pod_info or an owner reference) would be
// found by that pod's FailedScheduling and hold or release its card from a
// namespace with no access to it. With the namespace in the key the mark
// reaches only a pod in the namespace it was written in, which is the reach
// the reporter check (scaleUpReporter) already assumes.
//
// The namespace is also what a full memo evicts by: the cap is one per
// cluster, and evicting the oldest mark in the cluster regardless of namespace
// would let the same principal, writing marks under the autoscaler's reporter
// against invented UIDs in its own namespace, push every other namespace's
// marks out of the memo — not a hold or a release but a forget, which sends a
// kube-system pod mid-scale-up to the count backstop. The memo instead evicts
// from the namespace holding the most marks, so a namespace loses a mark only
// to one holding at least as many, and the flooding namespace loses its own.
//
// Latest is by event time, not arrival order, so a replayed older mark cannot
// overwrite a newer one. A later TriggeredScaleUp supersedes a NotTriggerScaleUp
// (the autoscaler changed its mind, a node group was resized) and the reverse
// supersedes too (the scale-up it started did not help). Among marks whose
// latest stamp is still within the memo's TTL, FirstAt is earliest by event
// time in the same way, so it does not depend on the order a relist delivers
// a pod's marks in. The map, the expiry and the eviction are
// boundedEntries (memo.go), shared with pullClassMemo; expiry ages from the
// latest mark's At, while eviction orders TriggeredScaleUp entries by FirstAt
// and NotTriggerScaleUp entries by At (scaleUpEvictAt).
type scaleUpMemo struct {
	mu      sync.Mutex
	entries boundedEntries[scaleUpEntry]
	now     func() time.Time
}

func newScaleUpMemo(ttl time.Duration, max int) *scaleUpMemo {
	if ttl <= 0 {
		ttl = defaultScaleUpTTL
	}
	if max <= 0 {
		max = defaultScaleUpEntries
	}
	entries := newBoundedEntries[scaleUpEntry](ttl, max)
	entries.groupOf = scaleUpMemoNamespace
	entries.evictAt = scaleUpEvictAt
	return &scaleUpMemo{entries: entries}
}

func (m *scaleUpMemo) clock() time.Time {
	if m.now != nil {
		return m.now()
	}
	return time.Now()
}

// scaleUpMemoKey is the memo's key for the pod uid in namespace, or "" when
// either is empty: a FailedScheduling is always a namespaced pod's, so a mark
// missing either half names no pod this memo will be asked about.
func scaleUpMemoKey(namespace, uid string) string {
	if namespace == "" || uid == "" {
		return ""
	}
	return namespace + scaleUpMemoKeySep + uid
}

// scaleUpMemoNamespace is the namespace half of a key scaleUpMemoKey built;
// it is the group a full memo evicts within.
func scaleUpMemoNamespace(key string) string {
	namespace, _, _ := strings.Cut(key, scaleUpMemoKeySep)
	return namespace
}

// scaleUpEvictAt is the timestamp boundedEntries.evictee compares for a
// scale-up entry. TriggeredScaleUp entries are ordered by firstAt (the hold
// clock) so a retry-loop mark whose latest stamp is kept fresh still loses to
// a newer TriggeredScaleUp still inside its hold. NotTriggerScaleUp entries
// keep their latest stamp, so a fresh decline after an earlier trigger is not
// pushed ahead of older entries by that earlier firstAt. RecordWithFirst
// always populates firstAt for scaleUpTriggered entries.
func scaleUpEvictAt(entry scaleUpEntry, at time.Time) time.Time {
	if entry.verdict == scaleUpTriggered {
		return entry.firstAt
	}
	return at
}

// Record remembers verdict for the pod uid in namespace as of at, taking at
// as both the event's first and latest occurrence. Call RecordWithFirst when
// the event carries an earlier first-occurrence timestamp (such as FirstSeen
// from core/v1 firstTimestamp or events.k8s.io/v1 eventTime).
func (m *scaleUpMemo) Record(namespace, uid string, verdict scaleUpVerdict, at time.Time) {
	m.RecordWithFirst(namespace, uid, verdict, at, at)
}

// RecordWithFirst remembers verdict for the pod uid in namespace as of at
// (the latest occurrence), unless a newer mark is already held, and tracks the
// earliest first-occurrence timestamp (firstAt) across the pod's
// TriggeredScaleUp marks. A zero at (an emitter that set no timestamp) is
// taken as now, which is the most recent reading the mark can honestly claim,
// and so is an at in the future: the hold is measured from the mark, so a
// TriggeredScaleUp stamped ahead of the watcher's clock (skew, or an author
// who chose the stamp) would otherwise hold the pod's FailedScheduling for the
// hold plus the lead, and the memo's own expiry, which ages from the same
// stamp, would keep it for as long again. A zero firstAt, or one after the
// clamped at, is taken as at. A mark whose clamped at has already aged past
// the memo's TTL (now.Sub(at) > ttl) is ignored in both arrival orders — it
// would be expired on the next lookup anyway, so ignoring it keeps relist
// FirstAt independent of delivery order when the API server's event TTL
// exceeds the memo's TTL (for example with the binary's 5m default dedup
// window, where scaleUpMemoTTL is 30m) and avoids inserting a dead entry or
// evicting a live one. Note that a single live mark whose at is inside the TTL
// and whose firstAt is older than the TTL is kept with that older firstAt.
// Safe on a nil receiver and a no-op for an empty namespace or uid, or
// scaleUpNone.
//
// Both Kubernetes event recorders preserve the first occurrence of each
// repeated event object keyed on the pod's UID (firstTimestamp on core/v1,
// eventTime on events.k8s.io/v1), so passing FirstSeen lets a restarted
// watcher recover the original first attempt for a same-message retry loop
// (one object still held by the API server whose latest stamp is within the
// memo's TTL) — and for a multi-message loop whenever the earliest event
// object's latest stamp is still inside both the API server's event TTL and
// the memo's TTL — even when firstAt is older than the memo's TTL while at is
// still fresh. A TriggeredScaleUp whose firstAt is older than the pod's
// recorded FirstAt moves FirstAt back even when its at is older than the
// latest verdict, without replacing that verdict. Only when the autoscaler's
// message changed and the earlier object already expired from the API server
// or its latest stamp aged past the memo's TTL (for example when the memo TTL
// is shorter than the API server's event TTL, such as 30m under the binary's
// 5m default dedup window against a 1h event TTL) does FirstAt start later
// than the real first attempt (delaying the alert, never bringing it forward).
// A same-message object whose latest stamp aged past the memo's TTL is dropped
// outright.
func (m *scaleUpMemo) RecordWithFirst(namespace, uid string, verdict scaleUpVerdict, firstAt, at time.Time) {
	key := scaleUpMemoKey(namespace, uid)
	if m == nil || key == "" || verdict == scaleUpNone {
		return
	}
	now := m.clock()
	if at.IsZero() || at.After(now) {
		at = now
	}
	if firstAt.IsZero() || firstAt.After(at) {
		firstAt = at
	}
	if now.Sub(at) > m.entries.ttl {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	prev, prevAt, ok := m.entries.lookup(key, now)
	earliest := prev.firstAt
	if verdict == scaleUpTriggered && (earliest.IsZero() || firstAt.Before(earliest)) {
		earliest = firstAt
	}
	if ok && prevAt.After(at) {
		if !earliest.Equal(prev.firstAt) {
			m.entries.store(key, scaleUpEntry{verdict: prev.verdict, firstAt: earliest}, prevAt, now)
		}
		return
	}
	m.entries.store(key, scaleUpEntry{verdict: verdict, firstAt: earliest}, at, now)
}

// Lookup returns the live mark for the pod uid in namespace, or the zero mark
// when none is held or the held one has aged past ttl. A mark recorded under
// the same UID in another namespace is not this pod's. Safe on a nil receiver.
func (m *scaleUpMemo) Lookup(namespace, uid string) scaleUpMark {
	key := scaleUpMemoKey(namespace, uid)
	if m == nil || key == "" {
		return scaleUpMark{}
	}
	now := m.clock()
	m.mu.Lock()
	defer m.mu.Unlock()
	entry, at, ok := m.entries.lookup(key, now)
	if !ok {
		return scaleUpMark{}
	}
	return scaleUpMark{Verdict: entry.verdict, At: at, FirstAt: entry.firstAt}
}

// Len reports the current entry count. Test helper.
func (m *scaleUpMemo) Len() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.entries.len()
}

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
	"bytes"
	"encoding/json"
	"encoding/json/jsontext"
	"errors"
	"fmt"
	"log"
	"os"
	"slices"
	"strings"
	"sync"
	"time"
)

const (
	// maxDedupEntries caps active deduplication entries per cluster to bound
	// resident memory.
	maxDedupEntries = 10_000
	// dedupInitialMapCap is the initial map capacity allocated lazily on first
	// entry insertion so idle clusters hold a nil map.
	dedupInitialMapCap = 8
	// dedupSnapshotBufInitCap is the initial capacity of pooled snapshot
	// encoding buffers.
	dedupSnapshotBufInitCap = 4096
	// dedupSnapshotBufMaxCap bounds the capacity of buffers returned to the
	// snapshot pool so occasional spikes to maxDedupEntries do not pin
	// multi-MiB buffers indefinitely, while retaining typical medium-cache
	// buffers (~500 entries plus Flush headroom).
	dedupSnapshotBufMaxCap = 512 * 1024
	// dedupSnapshotEstBytesPerEntry estimates compact JSON size per entry
	// including >25% headroom so jsontext.Encoder.Flush does not double the
	// backing slice at EndObject.
	dedupSnapshotEstBytesPerEntry = 512
	// dedupSnapshotObjOverhead accounts for the outer braces and trailing
	// newline in a compact JSON snapshot.
	dedupSnapshotObjOverhead = 3
	// dedupKeyStackBufSize is the stack buffer size for assembling UID|Reason
	// keys before quoting; longer keys grow onto the heap automatically.
	dedupKeyStackBufSize = 128
	// dedupKeyDelimiter separates UID and canonical Reason in persisted keys.
	dedupKeyDelimiter = '|'
	// dedupSnapshotTmpSuffix is appended to persistPath for atomic writes.
	dedupSnapshotTmpSuffix = ".tmp"
	// dedupSnapshotFileMode restricts persisted snapshot files to owner r/w.
	dedupSnapshotFileMode = 0o600
	// jsonStringQuote delimits RFC 3339 timestamps written as raw JSON values.
	jsonStringQuote = '"'
)

var (
	emptyDedupSnapshotJSON = []byte("{}\n")

	// Pre-built JSON member-name tokens matching dedupEntry's struct tags.
	// Kept in sync with dedupEntry via TestDedupSnapshotMatchesJSONMarshal.
	tokSessionID         = jsontext.String("session_id")
	tokFirstSeen         = jsontext.String("first_seen")
	tokLastSeen          = jsontext.String("last_seen")
	tokEventLastTS       = jsontext.String("event_last_ts")
	tokCount             = jsontext.String("count")
	tokPolicyFiltered    = jsontext.String("policy_filtered")
	tokReopened          = jsontext.String("reopened")
	tokNamespace         = jsontext.String("namespace")
	tokKind              = jsontext.String("kind")
	tokName              = jsontext.String("name")
	tokEventFirstSeen    = jsontext.String("event_first_seen")
	tokEventCount        = jsontext.String("event_count")
	tokFollowupSupported = jsontext.String("followup_supported")
	tokQuietNotified     = jsontext.String("quiet_notified")
	tokLastDelivered     = jsontext.String("last_delivered")

	dedupSnapshotEncOpts = []jsontext.Options{
		// Keys come from map[EventKey]*dedupEntry, so skipping jsontext's
		// internal duplicate-name hash table avoids per-snapshot map allocations.
		jsontext.AllowDuplicateNames(true),
		// Match encoding/json.Marshal by replacing invalid UTF-8 with U+FFFD
		// rather than failing the snapshot.
		jsontext.AllowInvalidUTF8(true),
	}

	dedupSnapshotPool = sync.Pool{
		New: func() any {
			s := &dedupSnapshotEncoder{}
			s.buf.Grow(dedupSnapshotBufInitCap)
			s.enc = jsontext.NewEncoder(&s.buf, dedupSnapshotEncOpts...)
			return s
		},
	}
)

// dedupEntry holds deduplication metadata tracked for a specific event key.
type dedupEntry struct {
	// SessionID identifies the active troubleshooter session created for this event.
	SessionID string `json:"session_id"`
	// FirstSeen records when this event key was first cached.
	FirstSeen time.Time `json:"first_seen"`
	// LastSeen tracks the wall-clock time of the last real (non-replay) observation.
	LastSeen time.Time `json:"last_seen"`
	// EventLastTS stores the LastTimestamp of the raw Kubernetes event to recognize replays.
	EventLastTS time.Time `json:"event_last_ts"`
	// Count is the total occurrences observed within the current deduplication window.
	Count int `json:"count"`
	// PolicyFiltered records that the daemon accepted the event this entry was
	// opened for and then dropped it on purpose, grading it Info. The entry is
	// kept in that case — see injectStatusFiltered — so the flag marks a key
	// that is held on behalf of an alert nobody received.
	PolicyFiltered bool `json:"policy_filtered,omitempty"`
	// Reopened records that ReopenIfPolicyFiltered has already fired for this
	// window, and is deliberately not cleared when it does. It bounds the
	// escape hatch at one extra session per window per key.
	Reopened bool `json:"reopened,omitempty"`
	// Namespace, Kind and Name describe the involved object, and
	// EventFirstSeen and EventCount the alerted event's own first sighting
	// and kubelet count, written by BindObject once the alert has gone out,
	// so the quiet follow-up can describe the incident as the alert did
	// without an event in hand (FirstSeen above is the watcher's clock at the
	// forwarding sighting, after the gates, and Count the window's). Empty on
	// an entry no alert was sent for, and on one restored from a snapshot an
	// older binary wrote.
	Namespace      string    `json:"namespace,omitempty"`
	Kind           string    `json:"kind,omitempty"`
	Name           string    `json:"name,omitempty"`
	EventFirstSeen time.Time `json:"event_first_seen,omitzero"`
	EventCount     int       `json:"event_count,omitempty"`
	// FollowupSupported records that the daemon answered this incident's
	// inject listing the followup feature (injectResponse.Features), so a
	// k8s-event-followup on its session lands in the alert's thread rather
	// than opening a second alert on a daemon that predates the kind's handler.
	FollowupSupported bool `json:"followup_supported,omitempty"`
	// QuietNotified records that the quiet follow-up for this incident has been
	// sent (dispatcher.Sweep), and is sticky for the entry's life: one
	// follow-up per incident, however long the window keeps the entry.
	QuietNotified bool `json:"quiet_notified,omitempty"`
	// LastDelivered is the watcher's clock at the last sighting the informer
	// delivered for this key whose event timestamp advanced, whichever gate
	// took it. LastSeen above moves only for the sightings Observe accepts,
	// and an alerted object a hold keeps from Observe (a Pending pod under
	// the scale-up hold) is still being sighted. Written by Sighted, read by
	// QuietIncidents beside LastSeen.
	LastDelivered time.Time `json:"last_delivered,omitzero"`

	// Intrusive doubly-linked LRU links ordered by LastSeen ascending
	// (head = oldest, tail = newest). Unexported so JSON snapshots ignore them.
	key  EventKey
	prev *dedupEntry
	next *dedupEntry
}

// quietIncident is an incident whose alert went out and whose object has
// not been sighted for the quiet period: what dispatcher.Sweep sends the
// follow-up for. Key carries the canonical reason; FirstSeen and Count are
// the alerted event's own (BindObject), LastSeen the watcher's clock at the
// last real sighting.
type quietIncident struct {
	Key       EventKey
	SessionID string
	Namespace string
	Kind      string
	Name      string
	FirstSeen time.Time
	LastSeen  time.Time
	Count     int
}

// dedupResult dictates whether an event should trigger a new session or be suppressed.
type dedupResult struct {
	Kind      dedupResultKind
	SessionID string // only set when Kind==dedupDuplicate (referencing the existing active session)
	Count     int    // window count (1 for new incident, N for duplicates)
	// Replay marks a duplicate whose LastTimestamp had not advanced. Observe
	// consumes that timestamp, so the caller cannot re-derive this afterwards.
	Replay bool
}

type dedupResultKind int

const (
	// dedupNewIncident: no prior entry exists, or the prior window has expired.
	// Caller must create a new session.
	dedupNewIncident dedupResultKind = iota
	// dedupDuplicate: an active deduplication entry is running within the window.
	// Caller suppresses this event.
	dedupDuplicate
)

// dedupCache is an in-memory store that suppresses repeat alerts for the same failure
// within a rolling time window (e.g., 5 minutes). To prevent the program from running out
// of memory, the cache is limited to a maximum of 10,000 active incidents. If this limit
// is reached, the least-recently-seen entry (earliest LastSeen) is evicted in O(1) via an
// intrusive doubly-linked list to make room.
type dedupCache struct {
	mu sync.Mutex
	// writeMu serialises Snapshot's encode-write-rename: the snapshot loop and
	// the dispatcher's sweep both call it, and two writers on one .tmp path
	// would interleave into a file neither wrote.
	writeMu       sync.Mutex
	entries       map[EventKey]*dedupEntry
	head          *dedupEntry // oldest LastSeen
	tail          *dedupEntry // newest LastSeen
	dirty         bool
	persistedOnce bool
	window        time.Duration
	max           int
	persistPath   string
	now           func() time.Time
}

// newDedupCache constructs a new deduplication cache with a rolling window.
func newDedupCache(window time.Duration, persistPath string) (*dedupCache, error) {
	if window <= 0 {
		return nil, fmt.Errorf("dedup: window must be > 0 (got %s)", window)
	}
	c := &dedupCache{
		window:      window,
		max:         maxDedupEntries,
		persistPath: persistPath,
	}
	if persistPath != "" {
		c.restore()
	}
	return c, nil
}

// clock returns the current time, supporting time overrides in tests.
func (c *dedupCache) clock() time.Time {
	if c.now != nil {
		return c.now()
	}
	return time.Now()
}

// canonicalizeReason returns the canonical reason name, checking the event message for
// generic reasons (like Failed or BackOff) to group them into their specific failure families.
func canonicalizeReason(reason, message string) string {
	if reason == "BackOff" {
		if strings.Contains(message, "pulling image") {
			return "ImagePullBackOff"
		}
		return "CrashLoopBackOff"
	}
	if reason == "Failed" {
		if strings.Contains(message, "Failed to pull image") ||
			strings.Contains(message, "ErrImagePull") ||
			strings.Contains(message, "ImagePullBackOff") {
			return "ImagePullBackOff"
		}
	}
	if reason == "ErrImagePull" {
		return "ImagePullBackOff"
	}
	return reason
}

// Observe evaluates an incoming event target key, message, and timestamp against cached state.
// It returns a dedupResult indicating whether to create a new session or suppress the event.
//
// Evaluates the following three cases:
//  1. Replays: EventLastTS is unchanged (caused by Informer connection rotations).
//     Result: suppressed as a duplicate. LastSeen is NOT advanced.
//  2. Cooldown Expiry: New EventLastTS observed after the rolling window has elapsed.
//     Result: classified as a new incident to trigger a retry session.
//  3. Ongoing Incidents: New EventLastTS observed within the rolling window.
//     Result: suppressed as a duplicate. LastSeen is advanced.
func (c *dedupCache) Observe(key EventKey, message string, eventLastTS time.Time) dedupResult {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok {
		// First sighting for this key.
		now := c.clock()
		var reused *dedupEntry
		if c.max > 0 && len(c.entries) >= c.max {
			for len(c.entries) > c.max {
				if c.evictOldest() == nil {
					break
				}
			}
			reused = c.evictOldest()
		}
		if reused == nil {
			reused = &dedupEntry{}
		}
		*reused = dedupEntry{
			FirstSeen:   now,
			LastSeen:    now,
			EventLastTS: eventLastTS,
			Count:       1,
			key:         key,
		}
		if c.entries == nil {
			c.entries = make(map[EventKey]*dedupEntry, dedupInitialMapCap)
		}
		c.entries[key] = reused
		c.lruPushBack(reused)
		c.dirty = true
		return dedupResult{Kind: dedupNewIncident, Count: 1}
	}
	if !eventLastTS.After(entry.EventLastTS) {
		// Case 1: Replay of an event we already processed.
		entry.Count++
		c.dirty = true
		return dedupResult{Kind: dedupDuplicate, SessionID: entry.SessionID, Count: entry.Count, Replay: true}
	}
	now := c.clock()
	if now.Sub(entry.LastSeen) > c.window {
		// Case 2: Cooldown expired. Overwrite the existing entry in place to avoid allocation.
		c.lruUnlink(entry)
		*entry = dedupEntry{
			FirstSeen:   now,
			LastSeen:    now,
			EventLastTS: eventLastTS,
			Count:       1,
			key:         key,
		}
		c.lruPushBack(entry)
		c.dirty = true
		return dedupResult{Kind: dedupNewIncident, Count: 1}
	}
	// Case 3: Incident is ongoing within the active window.
	entry.Count++
	entry.LastSeen = now
	entry.EventLastTS = eventLastTS
	c.lruMoveToBack(entry)
	c.dirty = true
	return dedupResult{Kind: dedupDuplicate, SessionID: entry.SessionID, Count: entry.Count}
}

// BindSession attaches the SessionID from a successful CreateSession
// call to the entry created by the preceding Observe. No-op if capacity
// eviction has since dropped the entry, which is a possible but harmless race.
//
// Applies the same reason canonicalization Observe does so a caller
// that saw a `dedupNewIncident` result on one reason variant can
// bind the session using the wire-level reason without having to
// know about the family mapping.
func (c *dedupCache) BindSession(key EventKey, message string, sessionID string) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok {
		entry.SessionID = sessionID
		c.dirty = true
	}
}

// BindObject records the involved object, and the alerted event's own first
// sighting and count, on the entry created by the preceding Observe, so a
// quiet follow-up sent long after the event has gone can describe the
// incident as the alert did. Canonicalizes the reason as BindSession does.
// No-op if the entry has since been evicted.
func (c *dedupCache) BindObject(key EventKey, message, namespace, kind, name string, firstSeen time.Time, count int) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok {
		entry.Namespace, entry.Kind, entry.Name = namespace, kind, name
		entry.EventFirstSeen, entry.EventCount = firstSeen, count
		c.dirty = true
	}
}

// MarkFollowupSupported records that the daemon will post a follow-up for
// key's incident (canonicalizes the reason as BindSession does). No-op if the
// entry is gone.
func (c *dedupCache) MarkFollowupSupported(key EventKey, message string) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok {
		entry.FollowupSupported = true
		c.dirty = true
	}
}

// QuietIncidents lists the incidents whose alert went out (a session is
// bound) to a daemon that posts follow-ups, that the daemon did not grade
// Info, whose follow-up has not been sent, and whose last real sighting is
// at least after ago: the later of LastSeen (Observe, case 3) and
// LastDelivered (Sighted, a sighting a gate stopped). Both move only on a
// sighting whose timestamp advanced, so an informer replay after a restart
// does not make a quiet object look live, and the clock is the watcher's
// own, as the window's is.
func (c *dedupCache) QuietIncidents(now time.Time, after time.Duration) []quietIncident {
	if after <= 0 {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	var out []quietIncident
	for key, e := range c.entries {
		last := e.LastSeen
		if e.LastDelivered.After(last) {
			last = e.LastDelivered
		}
		if e.SessionID == "" || !e.FollowupSupported || e.PolicyFiltered || e.QuietNotified || now.Sub(last) < after {
			continue
		}
		first, count := e.EventFirstSeen, e.EventCount
		if first.IsZero() {
			first = e.FirstSeen // an entry an older binary wrote
		}
		if count == 0 {
			count = e.Count
		}
		out = append(out, quietIncident{
			Key: key, SessionID: e.SessionID, Namespace: e.Namespace, Kind: e.Kind, Name: e.Name,
			FirstSeen: first, LastSeen: last, Count: count,
		})
	}
	return out
}

// MarkQuietNotified records that the follow-up for key (canonical, as
// QuietIncidents returned it) has been sent. No-op if the entry is gone.
func (c *dedupCache) MarkQuietNotified(key EventKey) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok {
		entry.QuietNotified = true
		c.dirty = true
	}
}

// Sighted records a sighting of key that a gate stopped short of Observe:
// the informer delivered it, so the object is not quiet. Only a sighting
// whose timestamp advanced counts, as in Observe, so a relist's replay moves
// nothing; the timestamp is consumed here too, so the same event is a replay
// to Observe afterwards. No-op for a key with no entry.
func (c *dedupCache) Sighted(key EventKey, message string, eventLastTS time.Time) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok || !eventLastTS.After(entry.EventLastTS) {
		return
	}
	entry.EventLastTS = eventLastTS
	entry.LastDelivered = c.clock()
	c.dirty = true
}

// MarkPolicyFiltered flags the entry for a key as being held on behalf
// of an event the daemon graded Info and dropped. Called by the dispatch
// path when an inject comes back injectStatusFiltered, which — unlike
// every other undelivered outcome — keeps its entry rather than
// forgetting it.
//
// Canonicalizes the reason exactly as Observe does. No-op if the entry
// is already gone.
//
// An entry that has already been reopened is *deleted* rather than
// flagged, because for that entry there is no state left worth holding.
// ReopenIfPolicyFiltered needs PolicyFiltered set and Reopened clear, and
// a reopened entry fails the second clause whatever this method writes —
// so flagging it, or declining to, leaves the same dead key either way,
// with Observe's Case 3 sliding LastSeen on every later sighting so it
// never expires and all three Forget callers sitting behind an attempted
// inject no sighting now reaches. Restarting does not help; restore
// rehydrates the flags verbatim. Deleting gives the family its way back:
// the next sighting opens a new incident, at the cost of one session per
// sighting until the daemon stops filtering it — the same price the
// "suppressed" path already pays, and cheap against permanent silence.
//
// It should not be reachable at all. reopenPolicyFiltered admits only
// events daemonWouldAlert says the daemon posts, so the reopened entry's
// own inject should never come back filtered. That mirror is a rule
// written in another language on another image, which is exactly the kind
// of agreement that decays without anything failing, so the recovery is
// here rather than in a comment asserting it cannot happen.
func (c *dedupCache) MarkPolicyFiltered(key EventKey, message string) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok {
		return
	}
	if entry.Reopened {
		c.lruUnlink(entry)
		delete(c.entries, key)
		c.dirty = true
		return
	}
	entry.PolicyFiltered = true
	c.dirty = true
}

// ReopenIfPolicyFiltered re-opens an incident whose entry is held by a
// policy-filtered event, and reports whether it did. The caller should
// then treat its own event as a new incident.
//
// The problem it solves is that the dedup key is (uid, *canonical*
// reason), and canonicalizeReason deliberately folds a whole failure
// family onto one key: kubelet's Normal-type `BackOff` ("Back-off
// pulling image"), the `ErrImagePull` beside it and the Warning-type
// `Failed` that follows are one incident, not three. That is right for
// deduplication and wrong for a policy filter. The daemon grades the
// Normal member Info and asks us to keep its entry, and the key is then
// held on behalf of the one member of the family nobody needed to hear
// about. Every Warning behind it takes Case 3, which slides LastSeen
// forward, so an image pull that keeps failing keeps its own window
// alive and the alert never comes — permanent silence on a real
// failure, with only k8s_event_watcher_events_policy_filtered_total to
// show for it.
//
// Bounded at one firing per entry by the sticky Reopened flag, so the
// escape hatch cannot turn into a session per sighting — the churn
// keeping the entry exists to avoid. Dispatch withholds replays, so only
// a fresh sighting can spend that firing. reopenPolicyFiltered admits only
// events daemonWouldAlert says the daemon posts, which rules out the
// obvious way to spend the firing repeatedly; the flag is what holds if
// that mirror is ever wrong. An emitter leaving Event.Type empty is not
// an example of such a family: inject_message coerces an absent type to
// Warning, so the daemon posts those rather than grading them Info.
func (c *dedupCache) ReopenIfPolicyFiltered(key EventKey, message string, eventLastTS time.Time) bool {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok || !entry.PolicyFiltered || entry.Reopened {
		return false
	}
	now := c.clock()
	c.lruUnlink(entry)
	*entry = dedupEntry{
		FirstSeen:   now,
		LastSeen:    now,
		EventLastTS: eventLastTS,
		Count:       1,
		Reopened:    true,
		key:         key,
	}
	c.lruPushBack(entry)
	c.dirty = true
	return true
}

// Forget drops the entry for a key, so the next sighting of the same
// failure is classified as a new incident rather than suppressed.
//
// This exists for one caller: the dispatch path, when the daemon did
// not accept the alert the entry was created for — a failed
// CreateSession, a non-2xx inject, or a 2xx inject the daemon reports
// as suppressed against its daily ceiling — or was not offered it,
// because the session breaker was holding creates. It is not a claim that the
// alert reached a human; the daemon answers the inject before it posts
// to chat, so a failure after that point is beyond what any caller here
// can observe. Observe writes the entry before CreateSession or Inject
// is attempted, and nothing else
// removes entries — capacity eviction (evictOldest) is capacity-driven and
// there is no expiry sweep — so without this an entry created for an alert that
// never went out stays live, and every later sighting of that failure
// takes Case 3 and slides LastSeen forward. Case 2 is then the only
// escape, and it needs a quiet gap longer than the whole window, which
// a steadily-failing workload never produces. The result is a failure
// that is silently suppressed for as long as it keeps failing.
//
// The cost of forgetting is that a daemon outage is retried at the
// event's own repeat cadence rather than once, which is the intended
// trade: an alert nobody received is not a duplicate.
//
// Canonicalizes the reason exactly as Observe and BindSession do, so a
// caller can pass the wire-level reason. No-op if the entry is already
// gone.
func (c *dedupCache) Forget(key EventKey, message string) {
	key.Reason = canonicalizeReason(key.Reason, message)
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok {
		c.lruUnlink(entry)
		delete(c.entries, key)
		c.dirty = true
	}
}

func (c *dedupCache) lruPushBack(e *dedupEntry) {
	e.prev = c.tail
	e.next = nil
	if c.tail != nil {
		c.tail.next = e
	} else {
		c.head = e
	}
	c.tail = e
}

func (c *dedupCache) lruUnlink(e *dedupEntry) {
	if e.prev != nil {
		e.prev.next = e.next
	} else if c.head == e {
		c.head = e.next
	}
	if e.next != nil {
		e.next.prev = e.prev
	} else if c.tail == e {
		c.tail = e.prev
	}
	e.prev = nil
	e.next = nil
}

func (c *dedupCache) lruMoveToBack(e *dedupEntry) {
	if c.tail == e {
		return
	}
	c.lruUnlink(e)
	c.lruPushBack(e)
}

// evictOldest is called under lock. It removes the least-recently-seen entry
// (head of the intrusive LRU list) in O(1) and returns its *dedupEntry for
// in-place reuse.
func (c *dedupCache) evictOldest() *dedupEntry {
	oldest := c.head
	if oldest == nil {
		return nil
	}
	c.lruUnlink(oldest)
	delete(c.entries, oldest.key)
	return oldest
}

// Len returns the current cache size. Test / metrics helper.
func (c *dedupCache) Len() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.entries)
}

type dedupSnapshotEncoder struct {
	buf bytes.Buffer
	enc *jsontext.Encoder
}

func (s *dedupSnapshotEncoder) encode(entries map[EventKey]*dedupEntry) ([]byte, error) {
	s.buf.Reset()
	if need := len(entries)*dedupSnapshotEstBytesPerEntry + dedupSnapshotObjOverhead; s.buf.Cap() < need {
		s.buf.Grow(need)
	}
	s.enc.Reset(&s.buf, dedupSnapshotEncOpts...)
	if err := s.enc.WriteToken(jsontext.BeginObject); err != nil {
		return nil, err
	}
	for k, e := range entries {
		if err := writeDedupKeyJSON(s.enc, k); err != nil {
			return nil, err
		}
		if err := writeDedupEntryJSON(s.enc, e); err != nil {
			return nil, err
		}
	}
	if err := s.enc.WriteToken(jsontext.EndObject); err != nil {
		return nil, err
	}
	return s.buf.Bytes(), nil
}

// writeDedupKeyJSON writes the same UID|Reason key as serializeKey using a
// stack buffer and stdlib jsontext.AppendQuote to avoid a per-entry heap string.
func writeDedupKeyJSON(enc *jsontext.Encoder, k EventKey) error {
	var keyBuf [dedupKeyStackBufSize]byte
	kb := append(keyBuf[:0], k.UID...)
	kb = append(kb, dedupKeyDelimiter)
	kb = append(kb, k.Reason...)
	// AppendQuote always produces a valid RFC 8785 JSON string, replacing
	// invalid UTF-8 with U+FFFD even when it returns an invalid-UTF-8 error.
	// That matches encoding/json.Marshal, and enc.WriteValue still validates
	// the quoted token.
	qb, _ := jsontext.AppendQuote(enc.AvailableBuffer(), kb)
	return enc.WriteValue(qb)
}

func writeJSONTime(enc *jsontext.Encoder, t time.Time) error {
	b := enc.AvailableBuffer()
	b = append(b, jsonStringQuote)
	var err error
	// AppendText uses time's strict RFC 3339 encoder (matching time.Time.MarshalJSON),
	// enforcing both year [0, 9999] and timezone hour [0, 23] bounds with zero allocations.
	b, err = t.AppendText(b)
	if err != nil {
		return err
	}
	b = append(b, jsonStringQuote)
	return enc.WriteValue(b)
}

func writeDedupEntryJSON(enc *jsontext.Encoder, e *dedupEntry) error {
	if err := enc.WriteToken(jsontext.BeginObject); err != nil {
		return err
	}
	if err := enc.WriteToken(tokSessionID); err != nil {
		return err
	}
	if err := enc.WriteToken(jsontext.String(e.SessionID)); err != nil {
		return err
	}
	if err := enc.WriteToken(tokFirstSeen); err != nil {
		return err
	}
	if err := writeJSONTime(enc, e.FirstSeen); err != nil {
		return err
	}
	if err := enc.WriteToken(tokLastSeen); err != nil {
		return err
	}
	if err := writeJSONTime(enc, e.LastSeen); err != nil {
		return err
	}
	if err := enc.WriteToken(tokEventLastTS); err != nil {
		return err
	}
	if err := writeJSONTime(enc, e.EventLastTS); err != nil {
		return err
	}
	if err := enc.WriteToken(tokCount); err != nil {
		return err
	}
	if err := enc.WriteToken(jsontext.Int(int64(e.Count))); err != nil {
		return err
	}
	if e.PolicyFiltered {
		if err := enc.WriteToken(tokPolicyFiltered); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.True); err != nil {
			return err
		}
	}
	if e.Reopened {
		if err := enc.WriteToken(tokReopened); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.True); err != nil {
			return err
		}
	}
	if e.Namespace != "" {
		if err := enc.WriteToken(tokNamespace); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.String(e.Namespace)); err != nil {
			return err
		}
	}
	if e.Kind != "" {
		if err := enc.WriteToken(tokKind); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.String(e.Kind)); err != nil {
			return err
		}
	}
	if e.Name != "" {
		if err := enc.WriteToken(tokName); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.String(e.Name)); err != nil {
			return err
		}
	}
	if !e.EventFirstSeen.IsZero() {
		if err := enc.WriteToken(tokEventFirstSeen); err != nil {
			return err
		}
		if err := writeJSONTime(enc, e.EventFirstSeen); err != nil {
			return err
		}
	}
	if e.EventCount != 0 {
		if err := enc.WriteToken(tokEventCount); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.Int(int64(e.EventCount))); err != nil {
			return err
		}
	}
	if e.FollowupSupported {
		if err := enc.WriteToken(tokFollowupSupported); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.True); err != nil {
			return err
		}
	}
	if e.QuietNotified {
		if err := enc.WriteToken(tokQuietNotified); err != nil {
			return err
		}
		if err := enc.WriteToken(jsontext.True); err != nil {
			return err
		}
	}
	if !e.LastDelivered.IsZero() {
		if err := enc.WriteToken(tokLastDelivered); err != nil {
			return err
		}
		if err := writeJSONTime(enc, e.LastDelivered); err != nil {
			return err
		}
	}
	return enc.WriteToken(jsontext.EndObject)
}

func (c *dedupCache) encodeSnapshot() (*dedupSnapshotEncoder, []byte, bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.persistedOnce && !c.dirty {
		return nil, nil, true, nil
	}
	if len(c.entries) == 0 {
		c.dirty = false
		return nil, emptyDedupSnapshotJSON, false, nil
	}
	state := dedupSnapshotPool.Get().(*dedupSnapshotEncoder)
	data, err := state.encode(c.entries)
	if err != nil {
		if state.buf.Cap() <= dedupSnapshotBufMaxCap {
			state.buf.Reset()
			dedupSnapshotPool.Put(state)
		}
		return nil, nil, false, err
	}
	c.dirty = false
	return state, data, false, nil
}

// Snapshot writes the current cache state to persistPath. Idempotent;
// no-op when persistPath is empty or when already persisted with no changes.
// Callers should call this on graceful shutdown (SIGTERM handler in main.go)
// and periodically while running (e.g., every 30s ticker) so a crash doesn't
// lose more than 30s of dedup state.
//
// Format: compact RFC 8259 JSON streamed via encoding/json/jsontext directly
// into a pooled buffer, avoiding an intermediate map copy and key sort.
// On-disk schema is identical to older pretty-printed snapshots, and restore
// parses both formats through encoding/json.
func (c *dedupCache) Snapshot() error {
	if c.persistPath == "" {
		return nil
	}
	c.writeMu.Lock()
	defer c.writeMu.Unlock()

	state, data, skip, err := c.encodeSnapshot()
	if err != nil {
		return fmt.Errorf("dedup: marshal snapshot: %w", err)
	}
	if skip {
		return nil
	}
	// Atomic write: temp file + rename so an interrupted write
	// doesn't corrupt the persisted state.
	tmp := c.persistPath + dedupSnapshotTmpSuffix
	writeErr := os.WriteFile(tmp, data, dedupSnapshotFileMode)
	if state != nil && state.buf.Cap() <= dedupSnapshotBufMaxCap {
		state.buf.Reset()
		dedupSnapshotPool.Put(state)
	}
	if writeErr != nil {
		c.mu.Lock()
		c.dirty = true
		c.mu.Unlock()
		return fmt.Errorf("dedup: write %s: %w", tmp, writeErr)
	}
	if err := os.Rename(tmp, c.persistPath); err != nil {
		c.mu.Lock()
		c.dirty = true
		c.mu.Unlock()
		return fmt.Errorf("dedup: rename %s → %s: %w", tmp, c.persistPath, err)
	}
	c.mu.Lock()
	c.persistedOnce = true
	c.mu.Unlock()
	return nil
}

// restore reads persistPath (if it exists) and hydrates the cache.
// Called by newDedupCache during construction.
//
// No read failure is fatal. A missing file is the normal first startup, and
// anything else — EIO on a network-backed volume, a restored PVC whose
// ownership no longer matches, a UID change on an image bump — costs at most
// one replay of the events still inside the API server's TTL. The alternative
// is worse: the caller treats a construction error as "this cluster will NOT
// be watched", and because restore runs once at process start, a transient
// read error would silently take that cluster out until someone restarts the
// pod. Other clusters keep the process alive, so nothing would exit and no
// supervisor alert would fire. Corrupt JSON below is tolerated for the same
// reason; an unreadable file is not a stronger signal than an unparseable one.
//
// It returns nothing for that reason: there is no failure a caller could act
// on, and an error return here previously meant dropping the cluster.
func (c *dedupCache) restore() {
	data, err := os.ReadFile(c.persistPath)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			log.Printf("dedup: read %s (starting fresh, incidents inside the dedup window may be re-reported): %v", c.persistPath, err)
		}
		return
	}
	var snapshot map[string]dedupEntry
	if err := json.Unmarshal(data, &snapshot); err != nil {
		log.Printf("dedup: unmarshal snapshot (starting fresh): %v", err)
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil && len(snapshot) > 0 {
		c.entries = make(map[EventKey]*dedupEntry, len(snapshot))
	}
	for keyStr, entry := range snapshot {
		key, ok := deserializeKey(keyStr)
		if !ok {
			continue // silently skip malformed keys
		}
		e := entry
		e.key = key
		c.entries[key] = &e
	}
	if len(c.entries) > 0 {
		ordered := make([]*dedupEntry, 0, len(c.entries))
		for _, e := range c.entries {
			ordered = append(ordered, e)
		}
		slices.SortFunc(ordered, func(a, b *dedupEntry) int {
			if cmp := a.LastSeen.Compare(b.LastSeen); cmp != 0 {
				return cmp
			}
			if cmp := strings.Compare(a.key.UID, b.key.UID); cmp != 0 {
				return cmp
			}
			return strings.Compare(a.key.Reason, b.key.Reason)
		})
		for _, e := range ordered {
			c.lruPushBack(e)
		}
	}
	c.persistedOnce = true
	c.dirty = false
}

// serializeKey / deserializeKey encode an EventKey for use as a
// JSON map key (which must be a string). Using a delimiter that
// can't appear in a k8s UID (which is hex + hyphens) or an Event
// reason (which is CamelCase alphanumeric).
//
// No cluster component: each watched cluster owns a cache and so a
// separate snapshot file, and the file path already identifies the
// cluster (see dedupPersistPath).
func serializeKey(k EventKey) string {
	return k.UID + string(dedupKeyDelimiter) + k.Reason
}

func deserializeKey(s string) (EventKey, bool) {
	for i := 0; i < len(s); i++ {
		if s[i] == dedupKeyDelimiter {
			return EventKey{UID: s[:i], Reason: s[i+1:]}, true
		}
	}
	return EventKey{}, false
}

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
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// TestUnreadableSnapshotStartsFresh pins the blast radius of a snapshot the
// process cannot read — EIO on a network-backed volume, a restored PVC whose
// ownership no longer matches, a UID change on an image bump.
//
// The caller treats a construction error as "this cluster will NOT be
// watched", and restore runs once at process start, so returning an error
// here would take that cluster out until someone restarted the pod. With
// other clusters still running, nothing exits and no supervisor alert fires,
// which makes it a silent loss. Starting fresh costs one replay instead.
func TestUnreadableSnapshotStartsFresh(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("running as root, an unreadable file is still readable")
	}
	path := filepath.Join(t.TempDir(), "dedup.json")
	if err := os.WriteFile(path, []byte(`{"u|Reason":{"count":1}}`), 0o000); err != nil {
		t.Fatalf("write: %v", err)
	}
	t.Cleanup(func() { _ = os.Chmod(path, 0o600) })

	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("an unreadable snapshot must not take the cluster down: %v", err)
	}
	if got := c.Len(); got != 0 {
		t.Errorf("expected an empty cache after an unreadable snapshot, got %d entries", got)
	}
}

func TestDedupObserve(t *testing.T) {
	window := 5 * time.Minute
	c, err := newDedupCache(window, "")
	if err != nil {
		t.Fatalf("Failed to create dedup cache: %v", err)
	}

	// Mock clock
	now := time.Now()
	c.now = func() time.Time { return now }

	key := EventKey{Reason: "CrashLoopBackOff", UID: "pod-123"}
	eventTime := now

	// 1. First event should be a new incident
	res := c.Observe(key, "", eventTime)
	if res.Kind != dedupNewIncident {
		t.Errorf("Observe (first) got kind %v; want dedupNewIncident", res.Kind)
	}
	if res.Count != 1 {
		t.Errorf("Observe (first) got count %d; want 1", res.Count)
	}

	// Bind a mock session to it
	c.BindSession(key, "", "session-abc")

	// 2. Immediate repeat should be a duplicate
	res = c.Observe(key, "", eventTime)
	if res.Kind != dedupDuplicate {
		t.Errorf("Observe (immediate repeat) got kind %v; want dedupDuplicate", res.Kind)
	}
	if res.SessionID != "session-abc" {
		t.Errorf("Observe (immediate repeat) got session %q; want 'session-abc'", res.SessionID)
	}
	if res.Count != 2 {
		t.Errorf("Observe (immediate repeat) got count %d; want 2", res.Count)
	}

	// 3. Advancing time past window should result in a new incident
	now = now.Add(6 * time.Minute)
	res = c.Observe(key, "", now)
	if res.Kind != dedupNewIncident {
		t.Errorf("Observe (expired window) got kind %v; want dedupNewIncident", res.Kind)
	}
	if res.Count != 1 {
		t.Errorf("Observe (expired window) got count %d; want 1", res.Count)
	}
}

func TestForgetReopensTheIncidentWithoutWaitingOutTheWindow(t *testing.T) {
	// The window is long on purpose: this is what a deployed install runs,
	// and the point of Forget is that recovery must not depend on outliving
	// it. Waiting out a 24h window is not a recovery path.
	c, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("Failed to create dedup cache: %v", err)
	}
	now := time.Now()
	c.now = func() time.Time { return now }

	key := EventKey{Reason: "CrashLoopBackOff", UID: "pod-123"}

	if res := c.Observe(key, "", now); res.Kind != dedupNewIncident {
		t.Fatalf("Observe (first) got kind %v; want dedupNewIncident", res.Kind)
	}

	// Without Forget, this is the state a failed dispatch leaves behind: an
	// entry for an alert nobody received. Confirm the repeat really is
	// suppressed, so the assertion after Forget means something.
	now = now.Add(5 * time.Minute)
	if res := c.Observe(key, "", now); res.Kind != dedupDuplicate {
		t.Fatalf("Observe (repeat inside window) got kind %v; want dedupDuplicate", res.Kind)
	}

	c.Forget(key, "")
	if c.Len() != 0 {
		t.Errorf("Forget left %d entries; want 0", c.Len())
	}

	now = now.Add(5 * time.Minute)
	res := c.Observe(key, "", now)
	if res.Kind != dedupNewIncident {
		t.Errorf("Observe (after Forget) got kind %v; want dedupNewIncident", res.Kind)
	}
	if res.Count != 1 {
		t.Errorf("Observe (after Forget) got count %d; want 1", res.Count)
	}
}

func TestForgetCanonicalizesTheReason(t *testing.T) {
	// The dispatcher passes the wire-level reason, which Observe stored
	// under its canonical family name. A Forget that skipped the mapping
	// would delete nothing and silently leave the poisoned entry in place.
	c, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("Failed to create dedup cache: %v", err)
	}

	const msg = "Back-off pulling image \"example.com/nope:v1\""
	key := EventKey{Reason: "BackOff", UID: "pod-123"}

	if res := c.Observe(key, msg, time.Now()); res.Kind != dedupNewIncident {
		t.Fatalf("Observe got kind %v; want dedupNewIncident", res.Kind)
	}
	c.Forget(key, msg)
	if c.Len() != 0 {
		t.Errorf("Forget(%q) left %d entries; want 0 (stored as ImagePullBackOff)", key.Reason, c.Len())
	}
}

func TestPerClusterCachesAreIndependent(t *testing.T) {
	// Cluster isolation now comes from each cluster owning a cache, not
	// from the key. Identical UID+Reason on two clusters must still be
	// treated as two separate incidents, and one cluster's activity must
	// not affect the other's state.
	window := 5 * time.Minute
	now := time.Now()

	newCache := func() *dedupCache {
		c, err := newDedupCache(window, "")
		if err != nil {
			t.Fatalf("Failed to create dedup cache: %v", err)
		}
		c.now = func() time.Time { return now }
		return c
	}
	clusterA, clusterB := newCache(), newCache()

	key := EventKey{UID: "pod-shared-uid", Reason: "OOMKilled"}

	if res := clusterA.Observe(key, "", now); res.Kind != dedupNewIncident {
		t.Errorf("cluster-a first observe: got kind %v; want dedupNewIncident", res.Kind)
	}
	// Same key, other cluster: must be a new incident, not suppressed by A.
	if res := clusterB.Observe(key, "", now); res.Kind != dedupNewIncident {
		t.Errorf("cluster-b first observe (same UID+Reason as A): got kind %v; want dedupNewIncident", res.Kind)
	}
	// Each cluster still dedups against itself.
	if res := clusterA.Observe(key, "", now); res.Kind != dedupDuplicate {
		t.Errorf("cluster-a second observe: got kind %v; want dedupDuplicate", res.Kind)
	}
	// Sessions bound in one cache must not leak into the other.
	clusterA.BindSession(key, "", "session-a")
	if res := clusterB.Observe(key, "", now); res.SessionID == "session-a" {
		t.Errorf("cluster-b saw cluster-a's session %q; caches must not share state", res.SessionID)
	}
	if got, want := clusterA.Len(), 1; got != want {
		t.Errorf("cluster-a Len() = %d; want %d", got, want)
	}
	if got, want := clusterB.Len(), 1; got != want {
		t.Errorf("cluster-b Len() = %d; want %d", got, want)
	}
}

func TestSerializeDeserializeKeyRoundTrip(t *testing.T) {
	// UIDs and reasons round-trip through the persist format. Includes a
	// hex UID with hyphens to catch delimiter-handling regressions.
	cases := []EventKey{
		{UID: "8f2a1b6c-1234-4567-89ab-cdef01234567", Reason: "OOMKilled"},
		{UID: "uid-1", Reason: "CrashLoopBackOff"},
		{UID: "u", Reason: "r"},
	}
	for _, want := range cases {
		got, ok := deserializeKey(serializeKey(want))
		if !ok {
			t.Errorf("deserializeKey(serializeKey(%+v)) returned ok=false", want)
			continue
		}
		if got != want {
			t.Errorf("round-trip mismatch: got %+v, want %+v", got, want)
		}
	}
	// A key with no delimiter is malformed and must be skipped, not panic.
	if _, ok := deserializeKey("no-delimiter"); ok {
		t.Errorf("delimiter-less key should be rejected, but deserializeKey returned ok=true")
	}
}

func TestCanonicalReasonMatching(t *testing.T) {
	window := 5 * time.Minute
	c, err := newDedupCache(window, "")
	if err != nil {
		t.Fatalf("Failed to create dedup cache: %v", err)
	}

	now := time.Now()
	c.now = func() time.Time { return now }

	// ErrImagePull should map to ImagePullBackOff canonical key
	key1 := EventKey{Reason: "ErrImagePull", UID: "pod-image-pull"}
	key2 := EventKey{Reason: "ImagePullBackOff", UID: "pod-image-pull"}

	// First event: ErrImagePull
	res1 := c.Observe(key1, "", now)
	if res1.Kind != dedupNewIncident {
		t.Errorf("Observe key1 got kind %v; want dedupNewIncident", res1.Kind)
	}
	c.BindSession(key1, "", "session-image-pull")

	// Second event: ImagePullBackOff for same pod should be duplicate
	res2 := c.Observe(key2, "", now)
	if res2.Kind != dedupDuplicate {
		t.Errorf("Observe key2 got kind %v; want dedupDuplicate", res2.Kind)
	}
	if res2.SessionID != "session-image-pull" {
		t.Errorf("Observe key2 got session %q; want 'session-image-pull'", res2.SessionID)
	}
}

func TestMessageAwareReasonMatching(t *testing.T) {
	window := 5 * time.Minute
	c, err := newDedupCache(window, "")
	if err != nil {
		t.Fatalf("Failed to create dedup cache: %v", err)
	}

	now := time.Now()
	c.now = func() time.Time { return now }

	podUID := "pod-pull-failure"

	// All these events should canonicalize to ImagePullBackOff:
	// 1. Failed (msg: Failed to pull image...)
	// 2. Failed (msg: Error: ErrImagePull)
	// 3. BackOff (msg: Back-off pulling image...)
	// 4. Failed (msg: Error: ImagePullBackOff)

	e1Key := EventKey{Reason: "Failed", UID: podUID}
	e1Msg := `Failed to pull image "nginx:invalid-tag-for-testing": rpc error: code = NotFound ...`

	e2Key := EventKey{Reason: "Failed", UID: podUID}
	e2Msg := "Error: ErrImagePull"

	e3Key := EventKey{Reason: "BackOff", UID: podUID}
	e3Msg := `Back-off pulling image "nginx:invalid-tag-for-testing"`

	e4Key := EventKey{Reason: "Failed", UID: podUID}
	e4Msg := "Error: ImagePullBackOff"

	// 1st: Failed (Failed to pull image)
	res1 := c.Observe(e1Key, e1Msg, now)
	if res1.Kind != dedupNewIncident {
		t.Errorf("1st event got %v; want dedupNewIncident", res1.Kind)
	}
	c.BindSession(e1Key, e1Msg, "session-shared")

	// 2nd: Failed (ErrImagePull)
	res2 := c.Observe(e2Key, e2Msg, now)
	if res2.Kind != dedupDuplicate {
		t.Errorf("2nd event got %v; want dedupDuplicate", res2.Kind)
	}
	if res2.SessionID != "session-shared" {
		t.Errorf("2nd event got session %q; want 'session-shared'", res2.SessionID)
	}

	// 3rd: BackOff (Back-off pulling image)
	res3 := c.Observe(e3Key, e3Msg, now)
	if res3.Kind != dedupDuplicate {
		t.Errorf("3rd event got %v; want dedupDuplicate", res3.Kind)
	}
	if res3.SessionID != "session-shared" {
		t.Errorf("3rd event got session %q; want 'session-shared'", res3.SessionID)
	}

	// 4th: Failed (ImagePullBackOff)
	res4 := c.Observe(e4Key, e4Msg, now)
	if res4.Kind != dedupDuplicate {
		t.Errorf("4th event got %v; want dedupDuplicate", res4.Kind)
	}
	if res4.SessionID != "session-shared" {
		t.Errorf("4th event got session %q; want 'session-shared'", res4.SessionID)
	}
}

func assertDedupLRUInvariants(t *testing.T, c *dedupCache) {
	t.Helper()
	c.mu.Lock()
	defer c.mu.Unlock()
	if got, want := c.lru.Len(), len(c.entries); got != want {
		t.Fatalf("lru.Len() = %d, len(entries) = %d (must match)", got, want)
	}
	seen := make(map[EventKey]struct{}, len(c.entries))
	for elem := c.lru.Front(); elem != nil; elem = elem.Next() {
		k, ok := elem.Value.(EventKey)
		if !ok {
			t.Fatalf("lru element holds %T; want EventKey", elem.Value)
		}
		if _, dup := seen[k]; dup {
			t.Fatalf("duplicate key %+v in lru list", k)
		}
		seen[k] = struct{}{}
		entry, ok := c.entries[k]
		if !ok {
			t.Fatalf("lru key %+v missing from entries map", k)
		}
		if entry.lruElem != elem {
			t.Fatalf("entry[%+v].lruElem mismatch", k)
		}
	}
}

// dedupLRUKeys returns the keys of c.lru from the front, the next eviction, to
// the back.
func dedupLRUKeys(c *dedupCache) []EventKey {
	c.mu.Lock()
	defer c.mu.Unlock()
	keys := make([]EventKey, 0, c.lru.Len())
	for elem := c.lru.Front(); elem != nil; elem = elem.Next() {
		keys = append(keys, elem.Value.(EventKey))
	}
	return keys
}

// TestDedupReplaceInPlaceAtCapacityEvictsNothing replaces a key that is not at
// the front of the list while the cache is full, through both paths that
// replace an entry. The replaced entry frees its own slot, so the key at the
// front, which nothing touched, stays. A replacement of the front key cannot
// tell: evicting the front and replacing it leave the same cache.
func TestDedupReplaceInPlaceAtCapacityEvictsNothing(t *testing.T) {
	front := EventKey{UID: "pod-front", Reason: "OOMKilled"}
	middle := EventKey{UID: "pod-middle", Reason: "OOMKilled"}
	back := EventKey{UID: "pod-back", Reason: "OOMKilled"}

	for _, tc := range []struct {
		name string
		// replace replaces middle's entry; now is the clock the cache reads.
		replace func(t *testing.T, c *dedupCache, now *time.Time)
	}{
		{
			name: "reopen of a policy-filtered entry",
			replace: func(t *testing.T, c *dedupCache, now *time.Time) {
				c.MarkPolicyFiltered(middle, "")
				if !c.ReopenIfPolicyFiltered(middle, "", *now) {
					t.Fatalf("ReopenIfPolicyFiltered(middle) = false; want true")
				}
			},
		},
		{
			name: "new incident on an expired entry",
			replace: func(t *testing.T, c *dedupCache, now *time.Time) {
				*now = now.Add(2 * c.window)
				if res := c.Observe(middle, "", *now); res.Kind != dedupNewIncident || res.Count != 1 {
					t.Fatalf("Observe(middle) past the window = %+v; want a new incident", res)
				}
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, err := newDedupCache(10*time.Minute, "")
			if err != nil {
				t.Fatalf("newDedupCache: %v", err)
			}
			c.max = 3
			now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
			c.now = func() time.Time { return now }
			for _, k := range []EventKey{front, middle, back} {
				c.Observe(k, "", now)
				now = now.Add(time.Minute)
			}

			tc.replace(t, c, &now)

			if got := c.Len(); got != 3 {
				t.Errorf("Len() after the replacement = %d; want 3", got)
			}
			if _, ok := c.entries[front]; !ok {
				t.Errorf("the replacement evicted the front key, which it did not touch")
			}
			if got, want := dedupLRUKeys(c), []EventKey{front, back, middle}; !slices.Equal(got, want) {
				t.Errorf("list order after the replacement = %v; want %v", got, want)
			}
			assertDedupLRUInvariants(t, c)
		})
	}
}

// TestDedupRestoreKeepsTheNewestEntriesOfASnapshotOverTheCap writes a snapshot
// in the format on disk with one entry more than the cap, as a binary with a
// higher cap or a cache restored before the list would leave, and restores it.
func TestDedupRestoreKeepsTheNewestEntriesOfASnapshotOverTheCap(t *testing.T) {
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	key := func(i int) EventKey {
		return EventKey{UID: fmt.Sprintf("pod-%d", i), Reason: "FailedScheduling"}
	}
	// Entry i was last seen i seconds after base, so entry 0 is the oldest.
	snapshot := make(map[string]dedupEntry, maxDedupEntries+1)
	for i := 0; i <= maxDedupEntries; i++ {
		at := base.Add(time.Duration(i) * time.Second)
		snapshot[serializeKey(key(i))] = dedupEntry{FirstSeen: at, LastSeen: at, EventLastTS: at, Count: 1}
	}
	data, err := json.Marshal(snapshot)
	if err != nil {
		t.Fatalf("marshal the snapshot: %v", err)
	}
	path := filepath.Join(t.TempDir(), "dedup.json")
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatalf("write the snapshot: %v", err)
	}

	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}

	if got := c.Len(); got != maxDedupEntries {
		t.Fatalf("Len() after the restore = %d; want the cap, %d", got, maxDedupEntries)
	}
	if _, ok := c.entries[key(0)]; ok {
		t.Errorf("the restore kept the entry with the oldest LastSeen")
	}
	for _, i := range []int{1, maxDedupEntries} {
		if _, ok := c.entries[key(i)]; !ok {
			t.Errorf("the restore dropped entry %d; only entry 0 is over the cap", i)
		}
	}
	if got := dedupLRUKeys(c)[0]; got != key(1) {
		t.Errorf("list front after the restore = %+v; want %+v", got, key(1))
	}
	assertDedupLRUInvariants(t, c)
}

func TestDedupLRUEvictionOrder(t *testing.T) {
	c, err := newDedupCache(10*time.Minute, "")
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	c.max = 3
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	c.now = func() time.Time { return now }

	k1 := EventKey{UID: "pod-1", Reason: "OOMKilled"}
	k2 := EventKey{UID: "pod-2", Reason: "OOMKilled"}
	k3 := EventKey{UID: "pod-3", Reason: "OOMKilled"}
	k4 := EventKey{UID: "pod-4", Reason: "OOMKilled"}

	// Insert k1, k2, k3 in order.
	c.Observe(k1, "", now)
	now = now.Add(time.Minute)
	c.Observe(k2, "", now)
	t2 := now
	now = now.Add(time.Minute)
	c.Observe(k3, "", now)
	assertDedupLRUInvariants(t, c)

	// Refresh k1 with a newer EventLastTS inside the window -> moves k1 to MRU tail.
	now = now.Add(time.Minute)
	if res := c.Observe(k1, "", now); res.Kind != dedupDuplicate {
		t.Fatalf("refresh k1 got %v; want dedupDuplicate", res.Kind)
	}

	// Replay k2 with unchanged EventLastTS -> must NOT promote k2 in LRU.
	now = now.Add(time.Minute)
	if res := c.Observe(k2, "", t2); !res.Replay {
		t.Fatalf("replay k2 got Replay=false; want true")
	}
	assertDedupLRUInvariants(t, c)

	// Inserting k4 at capacity must evict k2 (least recently seen), keeping k1 and k3.
	now = now.Add(time.Minute)
	c.Observe(k4, "", now)
	assertDedupLRUInvariants(t, c)

	if _, ok := c.entries[k2]; ok {
		t.Fatalf("expected least-recently-seen key %+v to be evicted", k2)
	}
	if _, ok := c.entries[k1]; !ok {
		t.Fatalf("expected refreshed key %+v to survive eviction", k1)
	}
	if _, ok := c.entries[k3]; !ok {
		t.Fatalf("expected active key %+v to survive eviction", k3)
	}

	// Forget, ReopenIfPolicyFiltered, and MarkPolicyFiltered on a reopened entry
	// must keep the LRU list in sync with entries without leaking elements.
	c.MarkPolicyFiltered(k3, "")
	now = now.Add(time.Minute)
	if !c.ReopenIfPolicyFiltered(k3, "", now) {
		t.Fatalf("expected ReopenIfPolicyFiltered(k3) to return true")
	}
	assertDedupLRUInvariants(t, c)

	c.MarkPolicyFiltered(k3, "") // reopened entry is deleted
	if _, ok := c.entries[k3]; ok {
		t.Fatalf("expected reopened entry %+v to be deleted on MarkPolicyFiltered", k3)
	}
	assertDedupLRUInvariants(t, c)

	c.Forget(k4, "")
	assertDedupLRUInvariants(t, c)

	// Refill to capacity, expire k1's window, and observe k1 again: replacing an
	// expired key in place must not evict an innocent active key.
	c.Observe(k3, "", now)
	now = now.Add(time.Minute)
	c.Observe(k4, "", now)
	assertDedupLRUInvariants(t, c)

	// Advance past window for k1 (last seen at t+3m, now t+15m -> 12m > 10m)
	// while k4 (last seen at t+7m -> 8m <= 10m) stays inside the window.
	now = now.Add(8 * time.Minute)
	if res := c.Observe(k1, "", now); res.Kind != dedupNewIncident {
		t.Fatalf("expired k1 got %v; want dedupNewIncident", res.Kind)
	}
	assertDedupLRUInvariants(t, c)
	if got := c.Len(); got != 3 {
		t.Fatalf("Len() after in-place expired replacement = %d; want 3", got)
	}
}

func TestDedupRestorePreservesLRUOrder(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	c1, err := newDedupCache(30*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	now := base
	c1.now = func() time.Time { return now }

	k1 := EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"}
	k2 := EventKey{UID: "pod-2", Reason: "CrashLoopBackOff"}
	k3 := EventKey{UID: "pod-3", Reason: "CrashLoopBackOff"}
	k4 := EventKey{UID: "pod-4", Reason: "CrashLoopBackOff"}

	c1.Observe(k1, "", now)
	now = now.Add(time.Minute)
	c1.Observe(k2, "", now)
	now = now.Add(time.Minute)
	c1.Observe(k3, "", now)
	// Refresh k1 so k2 is the oldest LastSeen.
	now = now.Add(time.Minute)
	c1.Observe(k1, "", now)
	want := []EventKey{k2, k3, k1}
	// Twelve more keys, so a restore that loads the snapshot in map order has
	// one chance in 15! of the right list.
	for i := 0; i < 12; i++ {
		now = now.Add(time.Minute)
		k := EventKey{UID: fmt.Sprintf("pod-later-%02d", i), Reason: "CrashLoopBackOff"}
		c1.Observe(k, "", now)
		want = append(want, k)
	}
	if err := c1.Snapshot(); err != nil {
		t.Fatalf("Snapshot: %v", err)
	}

	c2, err := newDedupCache(30*time.Minute, path)
	if err != nil {
		t.Fatalf("restore newDedupCache: %v", err)
	}
	if got := dedupLRUKeys(c2); !slices.Equal(got, want) {
		t.Fatalf("restored list order = %v; want oldest LastSeen first: %v", got, want)
	}
	c2.max = len(want)
	now = now.Add(time.Minute)
	c2.now = func() time.Time { return now }
	assertDedupLRUInvariants(t, c2)

	c2.Observe(k4, "", now)
	assertDedupLRUInvariants(t, c2)
	if _, ok := c2.entries[k2]; ok {
		t.Fatalf("expected oldest restored key %+v to be evicted first", k2)
	}
	if _, ok := c2.entries[k1]; !ok {
		t.Fatalf("expected newest restored key %+v to survive", k1)
	}
}

// TestDedupRestoreOrdersEqualLastSeenByKey: entries a snapshot holds with one
// LastSeen come back in key order, by UID and then by reason, so the list a
// restart builds does not depend on the order a map is read in.
func TestDedupRestoreOrdersEqualLastSeenByKey(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	c1, err := newDedupCache(30*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	c1.now = func() time.Time { return now }
	// Twelve pods seen at one instant, the last one for two reasons, observed
	// in the reverse of key order.
	var want []EventKey
	for i := 0; i < 12; i++ {
		want = append(want, EventKey{UID: fmt.Sprintf("pod-%02d", i), Reason: "CrashLoopBackOff"})
	}
	want = append(want, EventKey{UID: "pod-11", Reason: "OOMKilled"})
	for i := len(want) - 1; i >= 0; i-- {
		c1.Observe(want[i], "", now)
	}
	if err := c1.Snapshot(); err != nil {
		t.Fatalf("Snapshot: %v", err)
	}

	c2, err := newDedupCache(30*time.Minute, path)
	if err != nil {
		t.Fatalf("restore newDedupCache: %v", err)
	}
	assertDedupLRUInvariants(t, c2)
	if got := dedupLRUKeys(c2); !slices.Equal(got, want) {
		t.Fatalf("restored list order = %v; want key order for one LastSeen: %v", got, want)
	}
}

// TestDedupCapHoldsUnderChurn pins the cap's value and that a stream of
// distinct keys past it leaves the cache at the cap with the newest keys. It
// says nothing about what an eviction costs: TestDedupEvictionReadsTheListFront
// is the test the old full-map scan fails.
func TestDedupCapHoldsUnderChurn(t *testing.T) {
	c, err := newDedupCache(5*time.Minute, "")
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	// The cap is the steady-state size of every watched cluster's cache, so
	// raising it is a fleet memory decision: this literal makes that a
	// deliberate edit.
	if c.max != 10_000 {
		t.Fatalf("default maxDedupEntries = %d; want 10000", c.max)
	}

	totalEvents := 15_000
	if testing.Short() {
		c.max = 1_000
		totalEvents = 2_000
	}

	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	now := base
	c.now = func() time.Time { return now }

	for i := 0; i < totalEvents; i++ {
		now = base.Add(time.Duration(i) * time.Millisecond)
		key := EventKey{UID: fmt.Sprintf("pod-%d", i), Reason: "FailedScheduling"}
		c.Observe(key, "", now)
	}

	if got := c.Len(); got != c.max {
		t.Fatalf("Len() = %d; want %d", got, c.max)
	}
	assertDedupLRUInvariants(t, c)

	// The earliest key must have been evicted; the newest must be retained.
	if _, ok := c.entries[EventKey{UID: "pod-0", Reason: "FailedScheduling"}]; ok {
		t.Fatalf("expected pod-0 to be evicted")
	}
	lastKey := EventKey{UID: fmt.Sprintf("pod-%d", totalEvents-1), Reason: "FailedScheduling"}
	if _, ok := c.entries[lastKey]; !ok {
		t.Fatalf("expected %+v to remain in cache", lastKey)
	}
}

// TestDedupEvictionReadsTheListFront is the constant-time claim as an
// assertion: an eviction removes the key at the front of the list and reads no
// other entry. The entry at the back is given the oldest LastSeen in the
// cache, which no caller can do; an eviction that scanned the map for the
// lowest LastSeen, as the cache did before the list, removes that entry and
// fails here.
func TestDedupEvictionReadsTheListFront(t *testing.T) {
	c, err := newDedupCache(10*time.Minute, "")
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	c.max = 3
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	c.now = func() time.Time { return now }

	front := EventKey{UID: "pod-front", Reason: "OOMKilled"}
	middle := EventKey{UID: "pod-middle", Reason: "OOMKilled"}
	back := EventKey{UID: "pod-back", Reason: "OOMKilled"}
	for _, k := range []EventKey{front, middle, back} {
		c.Observe(k, "", now)
		now = now.Add(time.Minute)
	}
	c.mu.Lock()
	c.entries[back].LastSeen = c.entries[front].LastSeen.Add(-time.Hour)
	c.mu.Unlock()

	c.Observe(EventKey{UID: "pod-new", Reason: "OOMKilled"}, "", now)

	if _, ok := c.entries[front]; ok {
		t.Errorf("the key at the front of the list survived the eviction")
	}
	if _, ok := c.entries[back]; !ok {
		t.Errorf("the eviction removed the entry with the lowest LastSeen, not the list front: it scanned the map")
	}
	if _, ok := c.entries[middle]; !ok {
		t.Errorf("the eviction removed more than the list front")
	}
	assertDedupLRUInvariants(t, c)
}

func TestDedupRestoreWithPeerLogging(t *testing.T) {
	now := time.Now()
	seedValid := func(t *testing.T, path string, key EventKey, mtime time.Time) {
		t.Helper()
		c, err := newDedupCache(5*time.Minute, path)
		if err != nil {
			t.Fatal(err)
		}
		c.Observe(key, "msg", now)
		if err := c.Snapshot(); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, mtime, mtime); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("newer corrupt peer falls back to primary without logging starting fresh", func(t *testing.T) {
		logs := captureLog(t)
		dir := t.TempDir()
		primaryPath := filepath.Join(dir, "primary.json")
		peerPath := filepath.Join(dir, "peer.json")
		kPrimary := EventKey{UID: "uid-primary", Reason: "BackOff"}
		seedValid(t, primaryPath, kPrimary, now.Add(-2*time.Minute))
		if err := os.WriteFile(peerPath, []byte("{corrupt"), 0o600); err != nil {
			t.Fatal(err)
		}
		newer := now.Add(-time.Minute)
		if err := os.Chtimes(peerPath, newer, newer); err != nil {
			t.Fatal(err)
		}

		c, err := newDedupCacheWithPeer(5*time.Minute, primaryPath, peerPath)
		if err != nil {
			t.Fatal(err)
		}
		if res := c.Observe(kPrimary, "msg", now.Add(time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("primary entry was not restored on corrupt newer peer fallback: %+v", res)
		}
		out := logs.String()
		if !strings.Contains(out, "dedup: unmarshal snapshot "+peerPath) {
			t.Errorf("log missing failing peer path %q:\n%s", peerPath, out)
		}
		if !strings.Contains(out, "fell back to primary snapshot "+primaryPath) {
			t.Errorf("log missing primary fallback message:\n%s", out)
		}
		if strings.Contains(out, "starting fresh") {
			t.Errorf("log falsely claimed 'starting fresh' despite falling back to primary:\n%s", out)
		}
	})

	t.Run("newer unreadable peer falls back to primary without logging starting fresh", func(t *testing.T) {
		logs := captureLog(t)
		dir := t.TempDir()
		primaryPath := filepath.Join(dir, "primary.json")
		peerPath := filepath.Join(dir, "peer.json")
		kPrimary := EventKey{UID: "uid-primary-2", Reason: "OOMKilled"}
		seedValid(t, primaryPath, kPrimary, now.Add(-2*time.Minute))
		// A directory at peerPath makes os.ReadFile fail with EISDIR while os.Stat succeeds.
		if err := os.Mkdir(peerPath, 0o700); err != nil {
			t.Fatal(err)
		}
		newer := now.Add(-time.Minute)
		if err := os.Chtimes(peerPath, newer, newer); err != nil {
			t.Fatal(err)
		}

		c, err := newDedupCacheWithPeer(5*time.Minute, primaryPath, peerPath)
		if err != nil {
			t.Fatal(err)
		}
		if res := c.Observe(kPrimary, "msg", now.Add(time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("primary entry was not restored on unreadable newer peer fallback: %+v", res)
		}
		out := logs.String()
		if !strings.Contains(out, "dedup: read "+peerPath) {
			t.Errorf("log missing failing peer read path %q:\n%s", peerPath, out)
		}
		if !strings.Contains(out, "fell back to primary snapshot "+primaryPath) {
			t.Errorf("log missing primary fallback message:\n%s", out)
		}
		if strings.Contains(out, "starting fresh") {
			t.Errorf("log falsely claimed 'starting fresh' despite falling back to primary:\n%s", out)
		}
	})

	t.Run("both newer peer and primary corrupt logs starting fresh with both paths", func(t *testing.T) {
		logs := captureLog(t)
		dir := t.TempDir()
		primaryPath := filepath.Join(dir, "primary.json")
		peerPath := filepath.Join(dir, "peer.json")
		if err := os.WriteFile(primaryPath, []byte("{bad-primary"), 0o600); err != nil {
			t.Fatal(err)
		}
		older := now.Add(-2 * time.Minute)
		if err := os.Chtimes(primaryPath, older, older); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(peerPath, []byte("{bad-peer"), 0o600); err != nil {
			t.Fatal(err)
		}
		newer := now.Add(-time.Minute)
		if err := os.Chtimes(peerPath, newer, newer); err != nil {
			t.Fatal(err)
		}

		c, err := newDedupCacheWithPeer(5*time.Minute, primaryPath, peerPath)
		if err != nil {
			t.Fatal(err)
		}
		if c.Len() != 0 {
			t.Fatalf("Len = %d, want 0", c.Len())
		}
		out := logs.String()
		if !strings.Contains(out, "dedup: unmarshal snapshot "+peerPath) || !strings.Contains(out, "dedup: unmarshal snapshot "+primaryPath) {
			t.Errorf("log missing both corrupt paths:\n%s", out)
		}
		if !strings.Contains(out, "starting fresh") {
			t.Errorf("log missing 'starting fresh' when both snapshots failed:\n%s", out)
		}
	})

	t.Run("single corrupt primary and missing primary with corrupt peer both log starting fresh", func(t *testing.T) {
		dir := t.TempDir()
		primaryPath := filepath.Join(dir, "solo.json")
		if err := os.WriteFile(primaryPath, []byte("{bad"), 0o600); err != nil {
			t.Fatal(err)
		}
		logs1 := captureLog(t)
		if _, err := newDedupCache(5*time.Minute, primaryPath); err != nil {
			t.Fatal(err)
		}
		if out := logs1.String(); !strings.Contains(out, "dedup: unmarshal snapshot "+primaryPath) || !strings.Contains(out, "starting fresh") {
			t.Errorf("solo corrupt primary log missing path or 'starting fresh':\n%s", out)
		}

		missingPrimary := filepath.Join(dir, "missing.json")
		corruptPeer := filepath.Join(dir, "corrupt-peer.json")
		if err := os.WriteFile(corruptPeer, []byte("{bad"), 0o600); err != nil {
			t.Fatal(err)
		}
		logs2 := captureLog(t)
		if _, err := newDedupCacheWithPeer(5*time.Minute, missingPrimary, corruptPeer); err != nil {
			t.Fatal(err)
		}
		if out := logs2.String(); !strings.Contains(out, "dedup: unmarshal snapshot "+corruptPeer) || !strings.Contains(out, "starting fresh") {
			t.Errorf("missing primary + corrupt peer log missing path or 'starting fresh':\n%s", out)
		}
	})
}

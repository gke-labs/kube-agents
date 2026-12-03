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
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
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

func TestDedupSnapshotMatchesJSONMarshal(t *testing.T) {
	ist := time.FixedZone("IST", 5*3600+30*60)
	pdt := time.FixedZone("PDT", -7*3600)
	odd := time.FixedZone("ODD", 123)

	base := time.Date(2026, 12, 2, 6, 30, 5, 0, time.UTC)
	fullEntry := &dedupEntry{
		SessionID:         "sess-\"quoted\"\\\t\r\n\x00<>&-日本語-🚀-\xff",
		FirstSeen:         time.Date(2026, 12, 2, 6, 30, 5, 500_000_000, time.UTC),
		LastSeen:          time.Date(2026, 12, 2, 6, 30, 5, 123_456_789, pdt),
		EventLastTS:       time.Date(2026, 12, 2, 23, 59, 59, 1, ist),
		Count:             42,
		PolicyFiltered:    true,
		Reopened:          true,
		Namespace:         "ns-\"quoted\"\\日本語",
		Kind:              "Pod<v1>&",
		Name:              "pod/weird\x00\t\n-\xfe",
		EventFirstSeen:    time.Date(1969, 12, 31, 23, 59, 59, 42, time.UTC),
		EventCount:        17,
		FollowupSupported: true,
		QuietNotified:     true,
		LastDelivered:     time.Date(2026, 1, 1, 0, 0, 0, 0, odd),
	}

	// Guard against adding a field to dedupEntry without updating writeDedupEntryJSON:
	// every exported field on fullEntry must be non-zero so the parity check below covers it.
	rv := reflect.ValueOf(*fullEntry)
	for i := 0; i < rv.NumField(); i++ {
		if !rv.Type().Field(i).IsExported() {
			continue
		}
		if rv.Field(i).IsZero() {
			t.Fatalf("dedupEntry.%s is zero in fullEntry fixture; update fullEntry and writeDedupEntryJSON", rv.Type().Field(i).Name)
		}
	}

	path := filepath.Join(t.TempDir(), "dedup.json")
	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}

	longUID := strings.Repeat("a", dedupKeyStackBufSize+32)
	minimalKey := EventKey{UID: "pod-min", Reason: "OOMKilled"}
	specialKey := EventKey{UID: "uid-\"q\"\\\n\x00\xff", Reason: "Reason<>&日本語🚀"}
	longKey := EventKey{UID: longUID, Reason: "CrashLoopBackOff"}

	c.mu.Lock()
	c.entries = map[EventKey]*dedupEntry{
		minimalKey: {
			FirstSeen:   base,
			LastSeen:    base,
			EventLastTS: base,
			Count:       1,
		},
		specialKey: fullEntry,
		longKey: {
			SessionID:   "sess-long",
			FirstSeen:   base,
			LastSeen:    base,
			EventLastTS: base,
			Count:       3,
		},
	}
	c.dirty = true
	c.mu.Unlock()

	if err := c.Snapshot(); err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	gotRaw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	if bytes.Contains(gotRaw, []byte("\n  ")) {
		t.Errorf("expected compact JSON without indentation, got:\n%s", gotRaw)
	}

	// Compare key presence and decoded values strictly against stdlib encoding/json.Marshal.
	expectedMap := make(map[string]dedupEntry, len(c.entries))
	for k, e := range c.entries {
		expectedMap[serializeKey(k)] = *e
	}
	wantRaw, err := json.Marshal(expectedMap)
	if err != nil {
		t.Fatalf("json.Marshal: %v", err)
	}

	var gotGeneric, wantGeneric map[string]any
	if err := json.Unmarshal(gotRaw, &gotGeneric); err != nil {
		t.Fatalf("unmarshal gotRaw: %v\n%s", err, gotRaw)
	}
	if err := json.Unmarshal(wantRaw, &wantGeneric); err != nil {
		t.Fatalf("unmarshal wantRaw: %v", err)
	}
	if !reflect.DeepEqual(gotGeneric, wantGeneric) {
		t.Errorf("snapshot JSON structure differs from encoding/json.Marshal:\ngot:  %s\nwant: %s", gotRaw, wantRaw)
	}

	// Restore through newDedupCache and verify struct equality for valid-UTF-8 keys.
	restored, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("restore newDedupCache: %v", err)
	}
	if got, want := restored.Len(), 3; got != want {
		t.Fatalf("restored.Len() = %d; want %d", got, want)
	}
	if got := restored.entries[longKey]; got == nil || got.SessionID != "sess-long" || got.Count != 3 {
		t.Errorf("restored longKey = %+v; want sess-long count=3", got)
	}
	sanitizedSpecialKey := EventKey{UID: "uid-\"q\"\\\n\x00\ufffd", Reason: "Reason<>&日本語🚀"}
	gotSpecial := restored.entries[sanitizedSpecialKey]
	if gotSpecial == nil {
		t.Fatalf("restored missing sanitized special key %+v", sanitizedSpecialKey)
	}
	var wantDecoded map[string]dedupEntry
	if err := json.Unmarshal(wantRaw, &wantDecoded); err != nil {
		t.Fatalf("unmarshal wantRaw into map: %v", err)
	}
	wantSpecial := wantDecoded[serializeKey(sanitizedSpecialKey)]
	if !gotSpecial.FirstSeen.Equal(fullEntry.FirstSeen) ||
		!gotSpecial.LastSeen.Equal(fullEntry.LastSeen) ||
		!gotSpecial.EventLastTS.Equal(fullEntry.EventLastTS) ||
		!gotSpecial.EventFirstSeen.Equal(fullEntry.EventFirstSeen) ||
		!gotSpecial.LastDelivered.Equal(wantSpecial.LastDelivered) {
		t.Errorf("restored timestamps mismatch: got %+v, want %+v", gotSpecial, wantSpecial)
	}
	if gotSpecial.Count != fullEntry.Count ||
		gotSpecial.EventCount != fullEntry.EventCount ||
		!gotSpecial.PolicyFiltered || !gotSpecial.Reopened ||
		!gotSpecial.FollowupSupported || !gotSpecial.QuietNotified ||
		gotSpecial.Namespace != fullEntry.Namespace ||
		gotSpecial.Kind != fullEntry.Kind {
		t.Errorf("restored fields mismatch: got %+v, want %+v", gotSpecial, fullEntry)
	}

	// Out-of-range year and invalid timezone offset (>=24h) must both fail cleanly,
	// preserve dirty=true, and leave the prior snapshot on disk intact.
	invalidTimes := []struct {
		name string
		ts   time.Time
	}{
		{name: "year_10000", ts: time.Date(10000, 1, 1, 0, 0, 0, 0, time.UTC)},
		{name: "tz_offset_25h", ts: time.Date(2026, 12, 2, 6, 30, 5, 0, time.FixedZone("BAD", 25*3600))},
	}
	for _, tc := range invalidTimes {
		c.mu.Lock()
		c.entries[minimalKey].FirstSeen = tc.ts
		c.dirty = true
		c.mu.Unlock()
		if err := c.Snapshot(); err == nil {
			t.Fatalf("expected Snapshot error for %s, got nil", tc.name)
		}
		c.mu.Lock()
		stillDirty := c.dirty
		c.mu.Unlock()
		if !stillDirty {
			t.Errorf("%s: expected dirty=true to remain set after marshal error", tc.name)
		}
		afterErrRaw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("%s: ReadFile after error: %v", tc.name, err)
		}
		if !bytes.Equal(afterErrRaw, gotRaw) {
			t.Errorf("%s: marshal error modified existing snapshot on disk", tc.name)
		}
	}
}

func TestDedupSnapshotOverwritesCorruptRestore(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	if err := os.WriteFile(path, []byte("{not valid json"), 0o600); err != nil {
		t.Fatalf("write corrupt snapshot: %v", err)
	}

	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	if c.Len() != 0 {
		t.Fatalf("expected empty cache after corrupt restore, got %d", c.Len())
	}
	// Failed restore must leave persistedOnce=false so the next Snapshot replaces
	// the corrupt file on disk even before any new incident arrives.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("Snapshot after corrupt restore: %v", err)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile after Snapshot: %v", err)
	}
	var decoded map[string]dedupEntry
	if err := json.Unmarshal(raw, &decoded); err != nil || len(decoded) != 0 {
		t.Fatalf("replaced snapshot = %q (err=%v); want valid empty JSON object", raw, err)
	}

	// Once replaced cleanly, an unchanged subsequent Snapshot must skip disk I/O.
	sentinel := []byte("SENTINEL_AFTER_REPAIR")
	if err := os.WriteFile(path, sentinel, 0o600); err != nil {
		t.Fatalf("plant sentinel: %v", err)
	}
	if err := c.Snapshot(); err != nil {
		t.Fatalf("second Snapshot: %v", err)
	}
	afterSkip, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile after skip: %v", err)
	}
	if !bytes.Equal(afterSkip, sentinel) {
		t.Errorf("expected second Snapshot to skip unchanged repaired cache, but file was rewritten")
	}
}

func TestDedupSnapshotRestoreLegacyPrettyAndCompact(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	now := time.Date(2026, 12, 2, 10, 0, 0, 123_000_000, time.UTC)
	key := EventKey{UID: "pod-legacy", Reason: "CrashLoopBackOff"}

	legacy := map[string]dedupEntry{
		serializeKey(key): {
			SessionID:         "sess-legacy",
			FirstSeen:         now,
			LastSeen:          now,
			EventLastTS:       now,
			Count:             5,
			Namespace:         "prod",
			Kind:              "Pod",
			Name:              "api-0",
			EventFirstSeen:    now.Add(-time.Minute),
			EventCount:        5,
			FollowupSupported: true,
		},
	}
	prettyBytes, err := json.MarshalIndent(legacy, "", "  ")
	if err != nil {
		t.Fatalf("MarshalIndent: %v", err)
	}
	if err := os.WriteFile(path, prettyBytes, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	c, err := newDedupCache(24*time.Hour, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	if c.Len() != 1 {
		t.Fatalf("restored Len() = %d; want 1", c.Len())
	}
	// Restored cache is already persisted and clean; Snapshot must be a no-op.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("clean Snapshot after restore: %v", err)
	}
	afterNoOp, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	if !bytes.Equal(afterNoOp, prettyBytes) {
		t.Errorf("clean Snapshot after restore rewrote unchanged legacy file")
	}

	// Mutating the cache writes compact JSON that restores cleanly.
	c.MarkQuietNotified(key)
	if err := c.Snapshot(); err != nil {
		t.Fatalf("dirty Snapshot: %v", err)
	}
	compactBytes, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile compact: %v", err)
	}
	if bytes.Contains(compactBytes, []byte("\n  ")) {
		t.Errorf("expected compact JSON after dirty Snapshot, got:\n%s", compactBytes)
	}
	c2, err := newDedupCache(24*time.Hour, path)
	if err != nil {
		t.Fatalf("re-restore: %v", err)
	}
	e := c2.entries[key]
	if e == nil || e.SessionID != "sess-legacy" || !e.QuietNotified || !e.FollowupSupported || e.Count != 5 {
		t.Fatalf("re-restored entry = %+v; want sess-legacy QuietNotified=true FollowupSupported=true Count=5", e)
	}
}

func TestDedupSnapshotDirtyGatingAndEmptyCache(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	c.now = func() time.Time { return now }

	// First Snapshot on a fresh empty cache still creates the persist file.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("initial empty Snapshot: %v", err)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile initial empty: %v", err)
	}
	var decoded map[string]dedupEntry
	if err := json.Unmarshal(raw, &decoded); err != nil || len(decoded) != 0 {
		t.Fatalf("initial empty snapshot = %q (err=%v); want empty JSON object", raw, err)
	}

	sentinel := []byte("SENTINEL_UNTOUCHED")
	plantSentinel := func() {
		t.Helper()
		if err := os.WriteFile(path, sentinel, 0o600); err != nil {
			t.Fatalf("plant sentinel: %v", err)
		}
	}
	assertSkipped := func(label string) {
		t.Helper()
		plantSentinel()
		if err := c.Snapshot(); err != nil {
			t.Fatalf("%s Snapshot: %v", label, err)
		}
		got, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("%s ReadFile: %v", label, err)
		}
		if !bytes.Equal(got, sentinel) {
			t.Errorf("%s: expected Snapshot to skip unchanged cache, but disk file was rewritten", label)
		}
	}
	assertWrote := func(label string) {
		t.Helper()
		plantSentinel()
		if err := c.Snapshot(); err != nil {
			t.Fatalf("%s Snapshot: %v", label, err)
		}
		got, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("%s ReadFile: %v", label, err)
		}
		if bytes.Equal(got, sentinel) {
			t.Errorf("%s: expected Snapshot to write dirty cache, but disk file was untouched", label)
		}
	}

	// Unchanged empty cache and read-only/no-op operations must not trigger writes.
	assertSkipped("unchanged empty")
	_ = c.Len()
	_ = c.QuietIncidents(now.Add(time.Hour), time.Minute)
	c.Forget(EventKey{UID: "missing", Reason: "OOMKilled"}, "")
	c.Sighted(EventKey{UID: "missing", Reason: "OOMKilled"}, "", now)
	c.MarkPolicyFiltered(EventKey{UID: "missing", Reason: "OOMKilled"}, "")
	c.ReopenIfPolicyFiltered(EventKey{UID: "missing", Reason: "OOMKilled"}, "", now)
	assertSkipped("read-only and missing-key no-ops")

	// Every mutating method must mark dirty and flush on the next Snapshot.
	key := EventKey{UID: "pod-dirty", Reason: "OOMKilled"}
	c.Observe(key, "", now)
	assertWrote("Observe new")
	assertSkipped("after Observe new")

	// Replay increments count -> dirty.
	c.Observe(key, "", now)
	assertWrote("Observe replay")

	// Ongoing sighting within window -> dirty.
	now = now.Add(time.Minute)
	c.Observe(key, "", now)
	assertWrote("Observe ongoing")

	c.BindSession(key, "", "sess-1")
	assertWrote("BindSession")

	c.BindObject(key, "", "default", "Pod", "web-0", now, 3)
	assertWrote("BindObject")

	c.MarkFollowupSupported(key, "")
	assertWrote("MarkFollowupSupported")

	c.MarkQuietNotified(key)
	assertWrote("MarkQuietNotified")

	// Non-advancing Sighted is a no-op -> must stay clean.
	c.Sighted(key, "", now)
	assertSkipped("Sighted replay")

	// Advancing Sighted -> dirty.
	now = now.Add(time.Minute)
	c.Sighted(key, "", now)
	assertWrote("Sighted advancing")

	c.MarkPolicyFiltered(key, "")
	assertWrote("MarkPolicyFiltered flag")

	if !c.ReopenIfPolicyFiltered(key, "", now.Add(time.Second)) {
		t.Fatalf("expected ReopenIfPolicyFiltered to succeed")
	}
	assertWrote("ReopenIfPolicyFiltered")

	// Second ReopenIfPolicyFiltered on already-reopened entry is a no-op -> clean.
	if c.ReopenIfPolicyFiltered(key, "", now.Add(2*time.Second)) {
		t.Fatalf("expected second ReopenIfPolicyFiltered to return false")
	}
	assertSkipped("ReopenIfPolicyFiltered no-op")

	// MarkPolicyFiltered on a reopened entry deletes it -> dirty.
	c.MarkPolicyFiltered(key, "")
	assertWrote("MarkPolicyFiltered delete reopened")
	if c.Len() != 0 {
		t.Fatalf("expected Len()=0 after deleting reopened entry, got %d", c.Len())
	}

	// Re-add then expire window (Case 2) -> dirty, then Forget -> dirty and writes empty JSON.
	now = now.Add(time.Minute)
	c.Observe(key, "", now)
	assertWrote("Observe re-add")
	now = now.Add(10 * time.Minute)
	c.Observe(key, "", now)
	assertWrote("Observe expired window")

	c.Forget(key, "")
	assertWrote("Forget existing")
	raw, err = os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile after Forget: %v", err)
	}
	decoded = nil
	if err := json.Unmarshal(raw, &decoded); err != nil || len(decoded) != 0 {
		t.Fatalf("snapshot after Forget = %q (err=%v); want empty JSON object", raw, err)
	}
	assertSkipped("after Forget empty")
}

func TestDedupSnapshotWriteErrorResetsDirty(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "dedup.json")
	tmpPath := path + dedupSnapshotTmpSuffix

	c, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	now := time.Date(2026, 12, 2, 13, 0, 0, 0, time.UTC)
	c.now = func() time.Time { return now }
	key := EventKey{UID: "pod-err", Reason: "OOMKilled"}
	c.Observe(key, "", now)
	c.BindSession(key, "", "sess-err")

	// 1. Fail os.WriteFile by placing a directory at tmpPath (works even as root).
	if err := os.Mkdir(tmpPath, 0o700); err != nil {
		t.Fatalf("mkdir tmpPath: %v", err)
	}
	if err := c.Snapshot(); err == nil {
		t.Fatalf("expected Snapshot write error when tmpPath is a directory")
	}
	if err := os.Remove(tmpPath); err != nil {
		t.Fatalf("remove tmpPath dir: %v", err)
	}
	// Retry without any new mutation must succeed because dirty was reset to true.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("retry Snapshot after write error: %v", err)
	}
	restored, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("restore after write retry: %v", err)
	}
	if e := restored.entries[key]; e == nil || e.SessionID != "sess-err" {
		t.Fatalf("restored entry = %+v; want sess-err", e)
	}

	// 2. Fail os.Rename by replacing persistPath with a non-empty directory.
	if err := os.Remove(path); err != nil {
		t.Fatalf("remove persistPath: %v", err)
	}
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatalf("mkdir persistPath: %v", err)
	}
	if err := os.WriteFile(filepath.Join(path, "blocker"), []byte("x"), 0o600); err != nil {
		t.Fatalf("write blocker: %v", err)
	}
	c.BindSession(key, "", "sess-after-rename-err")
	if err := c.Snapshot(); err == nil {
		t.Fatalf("expected Snapshot rename error when persistPath is a non-empty directory")
	}
	if err := os.RemoveAll(path); err != nil {
		t.Fatalf("remove persistPath dir: %v", err)
	}
	// Retry without new mutations must persist sess-after-rename-err.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("retry Snapshot after rename error: %v", err)
	}
	restored2, err := newDedupCache(5*time.Minute, path)
	if err != nil {
		t.Fatalf("restore after rename retry: %v", err)
	}
	if e := restored2.entries[key]; e == nil || e.SessionID != "sess-after-rename-err" {
		t.Fatalf("restored2 entry = %+v; want sess-after-rename-err", e)
	}
}

func assertDedupLRUInvariants(t *testing.T, c *dedupCache) {
	t.Helper()
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.entries) == 0 {
		if c.head != nil || c.tail != nil {
			t.Fatalf("empty map has non-nil LRU endpoints: head=%v tail=%v", c.head, c.tail)
		}
		return
	}
	if c.head == nil || c.tail == nil {
		t.Fatalf("non-empty map (%d) has nil LRU endpoint: head=%v tail=%v", len(c.entries), c.head, c.tail)
	}
	if c.head.prev != nil {
		t.Fatalf("head.prev != nil")
	}
	if c.tail.next != nil {
		t.Fatalf("tail.next != nil")
	}
	count := 0
	var prev *dedupEntry
	for cur := c.head; cur != nil; cur = cur.next {
		if cur.prev != prev {
			t.Fatalf("broken prev link at %+v", cur.key)
		}
		if mapped, ok := c.entries[cur.key]; !ok || mapped != cur {
			t.Fatalf("LRU node %+v does not match map entry", cur.key)
		}
		prev = cur
		count++
		if count > len(c.entries) {
			t.Fatalf("cycle detected in LRU list")
		}
	}
	if prev != c.tail {
		t.Fatalf("LRU traversal did not end at tail")
	}
	if count != len(c.entries) {
		t.Fatalf("LRU node count = %d; want len(entries) = %d", count, len(c.entries))
	}
}

func TestDedupEvictionAtCapAndInPlaceReuse(t *testing.T) {
	// Deterministic check at cap > 8: the exact oldest entry must be evicted and
	// its struct slot cleanly zeroed and reused in place.
	t.Run("ExactOldestEvictionAndReuseAtCap", func(t *testing.T) {
		c, err := newDedupCache(24*time.Hour, "")
		if err != nil {
			t.Fatalf("newDedupCache: %v", err)
		}
		const capLimit = 32
		c.max = capLimit
		base := time.Date(2026, 12, 2, 14, 0, 0, 0, time.UTC)
		cur := base
		c.now = func() time.Time { return cur }

		oldestKey := EventKey{UID: "pod-0", Reason: "OOMKilled"}
		for i := 0; i < capLimit; i++ {
			cur = base.Add(time.Duration(i) * time.Second)
			k := EventKey{UID: fmt.Sprintf("pod-%d", i), Reason: "OOMKilled"}
			c.Observe(k, "", cur)
			c.BindSession(k, "", fmt.Sprintf("sess-%d", i))
			c.BindObject(k, "", "ns", "Pod", fmt.Sprintf("p-%d", i), cur, 9)
			c.MarkFollowupSupported(k, "")
			c.MarkQuietNotified(k)
			c.MarkPolicyFiltered(k, "")
		}
		oldestPtr := c.entries[oldestKey]

		cur = base.Add(time.Minute)
		freshKey := EventKey{UID: "pod-fresh", Reason: "OOMKilled"}
		res := c.Observe(freshKey, "", cur)
		if res.Kind != dedupNewIncident || res.Count != 1 {
			t.Fatalf("fresh Observe = %+v; want new incident count=1", res)
		}
		if got := c.Len(); got != capLimit {
			t.Fatalf("Len() = %d; want %d", got, capLimit)
		}
		if _, stillPresent := c.entries[oldestKey]; stillPresent {
			t.Errorf("expected oldest entry %+v to be evicted at cap", oldestKey)
		}
		// Reused struct slot must be the evicted pointer with zeroed optional fields.
		fresh := c.entries[freshKey]
		if fresh == nil {
			t.Fatalf("fresh entry missing")
		}
		if fresh != oldestPtr {
			t.Errorf("expected evicted *dedupEntry slot to be reused in place")
		}
		if fresh.SessionID != "" || fresh.PolicyFiltered || fresh.Reopened ||
			fresh.Namespace != "" || fresh.Kind != "" || fresh.Name != "" ||
			!fresh.EventFirstSeen.IsZero() || fresh.EventCount != 0 ||
			fresh.FollowupSupported || fresh.QuietNotified || !fresh.LastDelivered.IsZero() {
			t.Errorf("reused entry leaked stale fields: %+v", fresh)
		}
		assertDedupLRUInvariants(t, c)
	})

	// At cap well above any sample size, expired entries must always be evicted
	// before any in-window entry, and an actively failing pod whose LastSeen
	// advances (Case 3) must retain its bound session and quiet follow-up.
	t.Run("ExpiredEvictedBeforeInWindowAndActivePodSurvives", func(t *testing.T) {
		const (
			capLimit = 64
			window   = 5 * time.Minute
			quiet    = 2 * time.Minute
		)
		c, err := newDedupCache(window, "")
		if err != nil {
			t.Fatalf("newDedupCache: %v", err)
		}
		c.max = capLimit
		base := time.Date(2026, 12, 2, 14, 30, 0, 0, time.UTC)
		cur := base
		c.now = func() time.Time { return cur }

		// Insert 1 entry that will expire, then later insert an actively failing
		// pod A so that when expiredKey ages past window, podA is still in-window.
		expiredKey := EventKey{UID: "pod-expired", Reason: "CrashLoopBackOff"}
		c.Observe(expiredKey, "", cur)

		podA := EventKey{UID: "pod-active-a", Reason: "CrashLoopBackOff"}
		cur = base.Add(3 * time.Minute)
		c.Observe(podA, "", cur)
		c.BindSession(podA, "", "sess-pod-a")
		c.BindObject(podA, "", "prod", "Pod", "pod-a", cur, 3)
		c.MarkFollowupSupported(podA, "")

		// Advance past window for expiredKey (5m30s > 5m) while podA is still
		// in-window (2m30s < 5m), refresh podA (Case 3), and fill remaining slots.
		cur = base.Add(window + 30*time.Second)
		if res := c.Observe(podA, "", cur); res.Kind != dedupDuplicate || res.SessionID != "sess-pod-a" {
			t.Fatalf("podA Case 3 Observe = %+v; want duplicate with sess-pod-a", res)
		}
		for i := 2; i < capLimit; i++ {
			cur = cur.Add(time.Second)
			k := EventKey{UID: fmt.Sprintf("pod-live-%03d", i), Reason: "CrashLoopBackOff"}
			c.Observe(k, "", cur)
			c.BindSession(k, "", fmt.Sprintf("sess-live-%03d", i))
		}
		if got := c.Len(); got != capLimit {
			t.Fatalf("Len() = %d; want %d", got, capLimit)
		}

		// Trigger one eviction at cap: the single expired entry must be evicted,
		// leaving every in-window entry (including podA) intact.
		cur = cur.Add(time.Second)
		c.Observe(EventKey{UID: "pod-trigger-1", Reason: "OOMKilled"}, "", cur)
		if _, present := c.entries[expiredKey]; present {
			t.Fatalf("expired entry %+v remained while an in-window entry was evicted", expiredKey)
		}
		if _, present := c.entries[podA]; !present {
			t.Fatalf("in-window podA was evicted while expired entry existed")
		}

		// Now all capLimit entries are in-window. Keep podA actively failing while
		// capLimit/2 new incidents arrive: podA's Case 3 refresh keeps it near the
		// tail so it is never re-alerted and its bound session + quiet follow-up survive.
		for i := 0; i < capLimit/2; i++ {
			cur = cur.Add(time.Second)
			if res := c.Observe(podA, "", cur); res.Kind != dedupDuplicate || res.SessionID != "sess-pod-a" {
				t.Fatalf("step %d: podA re-alerted or lost session: %+v", i, res)
			}
			cur = cur.Add(time.Second)
			c.Observe(EventKey{UID: fmt.Sprintf("pod-churn-%03d", i), Reason: "OOMKilled"}, "", cur)
		}

		// Once podA goes quiet for the quiet period, QuietIncidents must still find it.
		quietNow := cur.Add(quiet + time.Second)
		var foundPodA bool
		for _, q := range c.QuietIncidents(quietNow, quiet) {
			if q.Key == podA && q.SessionID == "sess-pod-a" {
				foundPodA = true
				break
			}
		}
		if !foundPodA {
			t.Errorf("quiet follow-up for podA was lost after cap pressure")
		}
		assertDedupLRUInvariants(t, c)
	})

	// High-volume cap enforcement, Case-2 in-place overwrite at cap, Forget,
	// ReopenIfPolicyFiltered, MarkPolicyFiltered delete, over-cap trim, and post-restore order.
	t.Run("CapInvariantCase2RestoreAndMutations", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "dedup.json")
		c, err := newDedupCache(5*time.Minute, path)
		if err != nil {
			t.Fatalf("newDedupCache: %v", err)
		}
		const capLimit = 64
		c.max = capLimit
		base := time.Date(2026, 12, 2, 15, 0, 0, 0, time.UTC)
		cur := base
		c.now = func() time.Time { return cur }

		for i := 0; i < capLimit*3; i++ {
			cur = base.Add(time.Duration(i) * time.Millisecond)
			k := EventKey{UID: fmt.Sprintf("uid-%04d", i), Reason: "CrashLoopBackOff"}
			c.Observe(k, "", cur)
			c.BindSession(k, "", fmt.Sprintf("sess-%04d", i))
			if got := c.Len(); got > capLimit {
				t.Fatalf("step %d: Len() = %d exceeds cap %d", i, got, capLimit)
			}
		}
		if got := c.Len(); got != capLimit {
			t.Fatalf("Len() after fill = %d; want %d", got, capLimit)
		}
		assertDedupLRUInvariants(t, c)

		// Verify the surviving entries are the exact newest capLimit keys.
		for i := 0; i < capLimit*2; i++ {
			k := EventKey{UID: fmt.Sprintf("uid-%04d", i), Reason: "CrashLoopBackOff"}
			if _, ok := c.entries[k]; ok {
				t.Fatalf("older key %+v survived past cap", k)
			}
		}
		oldestSurviving := EventKey{UID: fmt.Sprintf("uid-%04d", capLimit*2), Reason: "CrashLoopBackOff"}

		// Case 2 (cooldown expired on the oldest key at cap): must overwrite in place
		// without evicting an unrelated entry, clear stale fields, and move to tail.
		c.MarkFollowupSupported(oldestSurviving, "")
		c.MarkQuietNotified(oldestSurviving)
		cur = cur.Add(10 * time.Minute)
		res := c.Observe(oldestSurviving, "", cur)
		if res.Kind != dedupNewIncident || res.Count != 1 {
			t.Fatalf("Case 2 Observe = %+v; want new incident count=1", res)
		}
		if got := c.Len(); got != capLimit {
			t.Fatalf("Case 2 at cap changed Len() to %d; want %d", got, capLimit)
		}
		if e := c.entries[oldestSurviving]; e.SessionID != "" || e.FollowupSupported || e.QuietNotified {
			t.Errorf("Case 2 in-place overwrite left stale fields: %+v", e)
		}
		if c.tail == nil || c.tail.key != oldestSurviving {
			t.Errorf("Case 2 entry should be at LRU tail, got %+v", c.tail)
		}
		assertDedupLRUInvariants(t, c)

		// Snapshot and restore: restored LRU order must evict the exact oldest
		// LastSeen entry first (not oldestSurviving which was just refreshed).
		if err := c.Snapshot(); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		restored, err := newDedupCache(5*time.Minute, path)
		if err != nil {
			t.Fatalf("restore: %v", err)
		}
		restored.max = capLimit
		restored.now = func() time.Time { return cur }
		assertDedupLRUInvariants(t, restored)
		expectedOldestAfterRestore := EventKey{UID: fmt.Sprintf("uid-%04d", capLimit*2+1), Reason: "CrashLoopBackOff"}
		cur = cur.Add(time.Second)
		restored.Observe(EventKey{UID: "uid-post-restore", Reason: "OOMKilled"}, "", cur)
		if _, ok := restored.entries[expectedOldestAfterRestore]; ok {
			t.Errorf("expected oldest restored entry %+v to be evicted first", expectedOldestAfterRestore)
		}
		if _, ok := restored.entries[oldestSurviving]; !ok {
			t.Errorf("recently refreshed entry %+v was evicted after restore", oldestSurviving)
		}
		assertDedupLRUInvariants(t, restored)

		// Exercise ReopenIfPolicyFiltered, MarkPolicyFiltered delete, and Forget.
		reopenKey := EventKey{UID: fmt.Sprintf("uid-%04d", capLimit*2+2), Reason: "CrashLoopBackOff"}
		restored.MarkPolicyFiltered(reopenKey, "")
		cur = cur.Add(time.Second)
		if !restored.ReopenIfPolicyFiltered(reopenKey, "", cur) {
			t.Fatalf("ReopenIfPolicyFiltered(%+v) = false; want true", reopenKey)
		}
		assertDedupLRUInvariants(t, restored)
		restored.MarkPolicyFiltered(reopenKey, "") // reopened entry is deleted
		if _, ok := restored.entries[reopenKey]; ok {
			t.Errorf("expected reopened key %+v to be deleted by MarkPolicyFiltered", reopenKey)
		}
		assertDedupLRUInvariants(t, restored)

		forgetKey := EventKey{UID: fmt.Sprintf("uid-%04d", capLimit*2+3), Reason: "CrashLoopBackOff"}
		restored.Forget(forgetKey, "")
		if _, ok := restored.entries[forgetKey]; ok {
			t.Errorf("expected forgotten key %+v to be deleted", forgetKey)
		}
		assertDedupLRUInvariants(t, restored)

		// Lower cap below current len (simulating restoring a larger snapshot) and verify trim.
		restored.max = 16
		cur = cur.Add(time.Second)
		restored.Observe(EventKey{UID: "uid-trim-trigger", Reason: "OOMKilled"}, "", cur)
		if got := restored.Len(); got != 16 {
			t.Fatalf("Len() after over-cap trim = %d; want 16", got)
		}
		assertDedupLRUInvariants(t, restored)
	})
}

func TestDedupConcurrentObserveAndSnapshot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "dedup.json")
	c, err := newDedupCache(24*time.Hour, path)
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	c.max = 128

	const workers = 4
	const opsPerWorker = 100
	base := time.Date(2026, 12, 2, 16, 0, 0, 0, time.UTC)

	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < opsPerWorker; i++ {
				ts := base.Add(time.Duration(id*opsPerWorker+i) * time.Millisecond)
				k := EventKey{UID: fmt.Sprintf("w%d-pod-%d", id, i), Reason: "CrashLoopBackOff"}
				c.Observe(k, "", ts)
				c.BindSession(k, "", fmt.Sprintf("sess-%d-%d", id, i))
				if i%10 == 0 {
					if err := c.Snapshot(); err != nil {
						t.Errorf("worker %d Snapshot: %v", id, err)
					}
				}
			}
		}(w)
	}
	wg.Wait()

	// Final Snapshot must capture every surviving entry cleanly.
	if err := c.Snapshot(); err != nil {
		t.Fatalf("final Snapshot: %v", err)
	}
	restored, err := newDedupCache(24*time.Hour, path)
	if err != nil {
		t.Fatalf("restore: %v", err)
	}
	if got, want := restored.Len(), c.Len(); got != want || got != 128 {
		t.Fatalf("restored.Len() = %d, live Len() = %d; want both 128", got, want)
	}
}

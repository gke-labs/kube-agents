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
	"fmt"
	"testing"
	"time"
)

func TestScaleUpVerdictFor(t *testing.T) {
	cases := map[string]scaleUpVerdict{
		"TriggeredScaleUp":  scaleUpTriggered,
		"NotTriggerScaleUp": scaleUpDeclined,
		"FailedScheduling":  scaleUpNone,
		"BackOff":           scaleUpNone,
		"":                  scaleUpNone,
	}
	for reason, want := range cases {
		if got := scaleUpVerdictFor(reason); got != want {
			t.Errorf("scaleUpVerdictFor(%q) = %v; want %v", reason, got, want)
		}
	}
}

func TestScaleUpMemoRecordsLatestByEventTime(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, now.Add(-time.Minute))
	m.Record("default", "pod-1", scaleUpDeclined, now)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpDeclined || !got.At.Equal(now) {
		t.Errorf("after a newer decline, mark = %+v; want declined at %v", got, now)
	}

	// A replayed older mark must not overwrite the newer verdict.
	m.Record("default", "pod-1", scaleUpTriggered, now.Add(-2*time.Minute))
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpDeclined {
		t.Errorf("older replayed mark overwrote the newer one: %+v", got)
	}

	// A newer TriggeredScaleUp does supersede a decline: the autoscaler changed its mind.
	m.Record("default", "pod-1", scaleUpTriggered, now.Add(time.Minute))
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered {
		t.Errorf("newer trigger did not supersede the decline: %+v", got)
	}
}

func TestScaleUpMemoZeroTimestampIsNow(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, time.Time{})
	if got := m.Lookup("default", "pod-1"); !got.At.Equal(now) {
		t.Errorf("zero event time recorded as %v; want now (%v)", got.At, now)
	}
}

func TestScaleUpMemoExpires(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(10*time.Minute, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpDeclined, now)
	now = now.Add(11 * time.Minute)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpNone {
		t.Errorf("mark past ttl = %+v; want none", got)
	}
	if got := m.Len(); got != 0 {
		t.Errorf("expired entry left %d entries; want 0", got)
	}
}

func TestScaleUpMemoIsPerUID(t *testing.T) {
	m := newScaleUpMemo(0, 0)
	m.Record("default", "pod-1", scaleUpTriggered, time.Now())
	if got := m.Lookup("default", "pod-2"); got.Verdict != scaleUpNone {
		t.Errorf("unrelated pod inherited a mark: %+v", got)
	}
}

// TestScaleUpMemoIsPerNamespace: a mark is the pod's only in the namespace it
// was written in. The API server does not check that a mark's
// involvedObject.uid names a real object, so a mark written in one namespace
// against another namespace's pod UID must not be found by that pod.
func TestScaleUpMemoIsPerNamespace(t *testing.T) {
	m := newScaleUpMemo(0, 0)
	m.Record("tenant-a", "pod-1", scaleUpTriggered, time.Now())
	if got := m.Lookup("kube-system", "pod-1"); got.Verdict != scaleUpNone {
		t.Errorf("a pod in another namespace inherited a mark written against its UID: %+v", got)
	}
	if got := m.Lookup("tenant-a", "pod-1"); got.Verdict != scaleUpTriggered {
		t.Errorf("the mark is not found in its own namespace: %+v", got)
	}
	if got := m.Lookup("", "pod-1"); got.Verdict != scaleUpNone {
		t.Errorf("an empty namespace found a mark: %+v", got)
	}
}

func TestScaleUpMemoIsBounded(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 4)
	m.now = func() time.Time { return now }

	for i := 0; i < 20; i++ {
		m.Record("default", string(rune('a'+i)), scaleUpTriggered, now)
		now = now.Add(time.Second)
	}
	if got := m.Len(); got > 4 {
		t.Errorf("memo holds %d entries; want <= 4", got)
	}
	// The newest survives the eviction of the oldest.
	if got := m.Lookup("default", string(rune('a'+19))); got.Verdict != scaleUpTriggered {
		t.Errorf("newest entry was evicted: %+v", got)
	}
}

// TestScaleUpMemoEvictsFromTheNamespaceHoldingTheMost: the cap is one per
// cluster, so a burst of marks in one namespace must give up that namespace's
// own marks and not another's. kube-system's two marks are the oldest in the
// memo and survive a tenant writing five times the cap.
func TestScaleUpMemoEvictsFromTheNamespaceHoldingTheMost(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 8)
	m.now = func() time.Time { return now }

	m.Record("kube-system", "ks-1", scaleUpTriggered, now)
	now = now.Add(time.Second)
	m.Record("kube-system", "ks-2", scaleUpDeclined, now)
	for i := 0; i < 40; i++ {
		now = now.Add(time.Second)
		m.Record("tenant-a", fmt.Sprintf("forged-%02d", i), scaleUpTriggered, now)
	}
	if got := m.Len(); got > 8 {
		t.Errorf("memo holds %d entries; want <= 8", got)
	}
	if got := m.Lookup("kube-system", "ks-1"); got.Verdict != scaleUpTriggered {
		t.Errorf("kube-system's oldest mark was evicted by tenant-a's burst: %+v", got)
	}
	if got := m.Lookup("kube-system", "ks-2"); got.Verdict != scaleUpDeclined {
		t.Errorf("kube-system's second mark was evicted by tenant-a's burst: %+v", got)
	}
	if got := m.Lookup("tenant-a", "forged-39"); got.Verdict != scaleUpTriggered {
		t.Errorf("tenant-a's newest mark was not kept: %+v", got)
	}
	if got := m.Lookup("tenant-a", "forged-00"); got.Verdict != scaleUpNone {
		t.Errorf("tenant-a's oldest mark survived its own burst: %+v", got)
	}
}

// TestScaleUpMemoEvictionShareAgainstOneFloodingNamespace: a namespace loses
// a mark once the memo is full and no other namespace holds more, not once it
// holds more than the cap. At cap 8, kube-system's five marks are the most in
// the memo when tenant-a's fourth write fills it, so that write costs
// kube-system its oldest; the tie that follows goes to kube-system again as
// the older namespace; from then on tenant-a holds the most and spends only
// its own, and kube-system keeps three however long the flood runs.
func TestScaleUpMemoEvictionShareAgainstOneFloodingNamespace(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 8)
	m.now = func() time.Time { return now }

	for i := 1; i <= 5; i++ {
		now = now.Add(time.Second)
		m.Record("kube-system", fmt.Sprintf("ks-%d", i), scaleUpTriggered, now)
	}
	for i := 0; i < 3; i++ {
		now = now.Add(time.Second)
		m.Record("tenant-a", fmt.Sprintf("forged-%02d", i), scaleUpTriggered, now)
	}
	if got := m.Len(); got != 8 {
		t.Fatalf("memo holds %d entries before the crossing; want 8", got)
	}
	if got := m.Lookup("kube-system", "ks-1"); got.Verdict != scaleUpTriggered {
		t.Fatalf("kube-system's oldest mark was evicted before the memo was full: %+v", got)
	}

	// The fourth write fills the memo with kube-system holding the most.
	now = now.Add(time.Second)
	m.Record("tenant-a", "forged-03", scaleUpTriggered, now)
	if got := m.Lookup("kube-system", "ks-1"); got.Verdict != scaleUpNone {
		t.Errorf("kube-system held the most and kept its oldest mark: %+v", got)
	}
	if got := m.Lookup("kube-system", "ks-2"); got.Verdict != scaleUpTriggered {
		t.Errorf("kube-system lost more than its oldest mark on one write: %+v", got)
	}

	for i := 4; i < 40; i++ {
		now = now.Add(time.Second)
		m.Record("tenant-a", fmt.Sprintf("forged-%02d", i), scaleUpTriggered, now)
	}
	if got := m.Len(); got != 8 {
		t.Errorf("memo holds %d entries after the flood; want 8", got)
	}
	if got := m.Lookup("kube-system", "ks-2"); got.Verdict != scaleUpNone {
		t.Errorf("kube-system kept its second mark through the tie: %+v", got)
	}
	for i := 3; i <= 5; i++ {
		if got := m.Lookup("kube-system", fmt.Sprintf("ks-%d", i)); got.Verdict != scaleUpTriggered {
			t.Errorf("kube-system/ks-%d was evicted; want its share of three kept: %+v", i, got)
		}
	}
	if got := m.Lookup("tenant-a", "forged-39"); got.Verdict != scaleUpTriggered {
		t.Errorf("tenant-a's newest mark was not kept: %+v", got)
	}
	if got := m.Lookup("tenant-a", "forged-35"); got.Verdict != scaleUpTriggered {
		t.Errorf("tenant-a's share was cut below five: %+v", got)
	}
	if got := m.Lookup("tenant-a", "forged-34"); got.Verdict != scaleUpNone {
		t.Errorf("tenant-a kept more than its share: %+v", got)
	}
}

// TestScaleUpMemoEvictionTieGoesToTheOlderNamespace: between namespaces
// holding the same number of marks, the one whose oldest mark is older gives
// it up, and a third namespace's first mark displaces neither of the other's
// newer ones.
func TestScaleUpMemoEvictionTieGoesToTheOlderNamespace(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 4)
	m.now = func() time.Time { return now }

	// The clock advances with the stamps: a stamp ahead of the memo's clock
	// is read as now, which would collapse the four onto one instant.
	for _, mark := range []struct{ ns, uid string }{
		{"ns-a", "a-old"}, {"ns-b", "b-old"}, {"ns-a", "a-new"}, {"ns-b", "b-new"}, {"ns-c", "c-1"},
	} {
		now = now.Add(time.Second)
		m.Record(mark.ns, mark.uid, scaleUpTriggered, now)
	}

	if got := m.Len(); got != 4 {
		t.Errorf("memo holds %d entries; want 4", got)
	}
	if got := m.Lookup("ns-a", "a-old"); got.Verdict != scaleUpNone {
		t.Errorf("the older of the two equal namespaces kept its oldest mark: %+v", got)
	}
	for ns, uid := range map[string]string{"ns-a": "a-new", "ns-b": "b-old", "ns-c": "c-1"} {
		if got := m.Lookup(ns, uid); got.Verdict == scaleUpNone {
			t.Errorf("%s/%s was evicted; want kept", ns, uid)
		}
	}
	if got := m.Lookup("ns-b", "b-new"); got.Verdict != scaleUpTriggered {
		t.Errorf("ns-b/b-new was evicted; want kept: %+v", got)
	}
}

func TestScaleUpMemoNilAndEmptyUIDAreInert(t *testing.T) {
	var nilMemo *scaleUpMemo
	nilMemo.Record("default", "pod-1", scaleUpDeclined, time.Now())
	if got := nilMemo.Lookup("default", "pod-1"); got.Verdict != scaleUpNone {
		t.Errorf("nil memo returned %+v; want the zero mark", got)
	}

	m := newScaleUpMemo(0, 0)
	m.Record("default", "", scaleUpDeclined, time.Now())
	m.Record("", "pod-1", scaleUpDeclined, time.Now())
	m.Record("default", "pod-1", scaleUpNone, time.Now())
	if got := m.Len(); got != 0 {
		t.Errorf("empty uid, empty namespace or none verdict recorded %d entries; want 0", got)
	}
}

// TestScaleUpMemoTTL: the memo outlives the dedup window whenever the window
// is shorter than the hold plus the staleness check, since a mark can be
// consulted for that long after it was recorded. Bounded by the window alone,
// the binary's own defaults would cut a 15m hold to 5m with nothing logged.
func TestScaleUpMemoTTL(t *testing.T) {
	tests := []struct {
		name        string
		dedupWindow time.Duration
		hold        time.Duration
		want        time.Duration
	}{
		{name: "binary defaults: 5m window, 15m hold", dedupWindow: 5 * time.Minute, hold: defaultScaleUpHold, want: defaultScaleUpHold + failedSchedulingStaleAfter},
		{name: "deployed install: 24h window keeps its window", dedupWindow: 24 * time.Hour, hold: defaultScaleUpHold, want: 24 * time.Hour},
		{name: "a longer hold raises the floor", dedupWindow: 24 * time.Hour, hold: 24 * time.Hour, want: 24*time.Hour + failedSchedulingStaleAfter},
		{name: "window equal to the floor keeps the floor", dedupWindow: defaultScaleUpHold + failedSchedulingStaleAfter, hold: defaultScaleUpHold, want: defaultScaleUpHold + failedSchedulingStaleAfter},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := scaleUpMemoTTL(tc.dedupWindow, tc.hold); got != tc.want {
				t.Errorf("scaleUpMemoTTL(%v, %v) = %v; want %v", tc.dedupWindow, tc.hold, got, tc.want)
			}
		})
	}
}

// TestScaleUpMemoFutureTimestampIsReadAsNow: a mark stamped ahead of the
// watcher's clock is recorded as of now. The hold is measured from the mark,
// so a stamp with a lead would hold the pod's FailedScheduling for the hold
// plus the lead, and the memo's expiry, aged from the same stamp, would keep
// the mark for as long again.
func TestScaleUpMemoFutureTimestampIsReadAsNow(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, now.Add(48*time.Hour))
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered || !got.At.Equal(now) {
		t.Fatalf("a future mark was recorded as %+v; want triggered at %v", got, now)
	}
	// Clamped to now, it expires with the TTL like any other mark.
	now = now.Add(time.Hour + time.Second)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpNone {
		t.Errorf("the clamped mark outlived the TTL: %+v", got)
	}
}

// TestScaleUpMemoKeepsTheFirstTrigger: a retry moves the latest mark and
// leaves the first, so the hold can be measured from the pod's first attempt.
// A decline in between is not an attempt and leaves the first in place, and a
// decline before any trigger sets none.
func TestScaleUpMemoKeepsTheFirstTrigger(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, t0)
	for i := 1; i <= 5; i++ {
		now = t0.Add(time.Duration(i) * time.Minute)
		m.Record("default", "pod-1", scaleUpTriggered, now)
	}
	if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(t0) || !got.At.Equal(now) {
		t.Fatalf("after five retries mark = %+v; want first %v, latest %v", got, t0, now)
	}

	now = now.Add(time.Minute)
	m.Record("default", "pod-1", scaleUpDeclined, now)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpDeclined || !got.FirstAt.Equal(t0) {
		t.Errorf("after a decline mark = %+v; want declined, first still %v", got, t0)
	}
	now = now.Add(time.Minute)
	m.Record("default", "pod-1", scaleUpTriggered, now)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered || !got.FirstAt.Equal(t0) {
		t.Errorf("a trigger after the decline = %+v; want triggered, first still %v", got, t0)
	}

	m.Record("default", "pod-2", scaleUpDeclined, now)
	if got := m.Lookup("default", "pod-2"); !got.FirstAt.IsZero() {
		t.Errorf("a decline alone set FirstAt to %v; want zero", got.FirstAt)
	}
	declinedAt := now
	now = now.Add(20 * time.Minute)
	m.Record("default", "pod-2", scaleUpTriggered, now)
	if got := m.Lookup("default", "pod-2"); !got.FirstAt.Equal(now) {
		t.Errorf("first trigger after a decline at %v: FirstAt = %v; want %v", declinedAt, got.FirstAt, now)
	}
}

// TestScaleUpMemoFirstTriggerIsEarliestByEventTime: a relist hands a pod's
// marks over in name order or in map order. Among marks whose latest stamp is
// still within the memo's TTL, FirstAt is the earliest by event time whatever
// the order, and an older trigger behind a newer verdict moves FirstAt without
// replacing the verdict. A mark whose latest stamp is already past the TTL is
// ignored symmetrically in both arrival orders (for example when dedupWindow
// is <= 30m and a 1h Kubernetes event TTL still retains an older object) and
// neither increases Len nor evicts a live entry.
func TestScaleUpMemoFirstTriggerIsEarliestByEventTime(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	early, late := now.Add(-12*time.Minute), now.Add(-time.Minute)
	for _, order := range [][]time.Time{{early, late}, {late, early}} {
		m := newScaleUpMemo(time.Hour, 0)
		m.now = func() time.Time { return now }
		for _, at := range order {
			m.Record("default", "pod-1", scaleUpTriggered, at)
		}
		if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(early) || !got.At.Equal(late) {
			t.Errorf("order %v: mark = %+v; want first %v, latest %v", order, got, early, late)
		}
	}

	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }
	m.Record("default", "pod-1", scaleUpDeclined, late)
	m.Record("default", "pod-1", scaleUpTriggered, early)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpDeclined || !got.At.Equal(late) || !got.FirstAt.Equal(early) {
		t.Errorf("older trigger behind a newer decline: mark = %+v; want declined at %v, first %v", got, late, early)
	}

	// Symmetry across the TTL boundary (Probe A): with ttl = 30m (the floor
	// for dedupWindow <= 30m and default 15m hold), an earlier object at
	// ttl-1s or ttl is kept in both orders, while one at ttl+1s (or 45m) is
	// ignored in both orders.
	const ttl = 30 * time.Minute
	for _, tc := range []struct {
		name      string
		earlyAge  time.Duration
		wantFirst time.Duration
	}{
		{name: "ttl-1s kept in both orders", earlyAge: ttl - time.Second, wantFirst: ttl - time.Second},
		{name: "ttl kept in both orders", earlyAge: ttl, wantFirst: ttl},
		{name: "ttl+1s ignored in both orders", earlyAge: ttl + time.Second, wantFirst: time.Minute},
		{name: "45m ignored in both orders", earlyAge: 45 * time.Minute, wantFirst: time.Minute},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := now.Add(-tc.earlyAge)
			for _, order := range [][]time.Time{{e, late}, {late, e}} {
				m := newScaleUpMemo(ttl, 0)
				m.now = func() time.Time { return now }
				for _, at := range order {
					m.Record("default", "pod-1", scaleUpTriggered, at)
				}
				want := now.Add(-tc.wantFirst)
				if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(want) || !got.At.Equal(late) {
					t.Errorf("order %v: mark = %+v; want first %v, latest %v", order, got, want, late)
				}
			}
		})
	}

	// An already-expired mark must neither consume a slot nor evict a live mark.
	bounded := newScaleUpMemo(ttl, 1)
	bounded.now = func() time.Time { return now }
	bounded.Record("default", "expired-first", scaleUpTriggered, now.Add(-ttl-time.Second))
	if got := bounded.Len(); got != 0 {
		t.Errorf("expired mark on empty memo left len=%d; want 0", got)
	}
	bounded.Record("default", "live", scaleUpTriggered, late)
	bounded.Record("default", "expired-second", scaleUpTriggered, now.Add(-ttl-time.Second))
	if got := bounded.Lookup("default", "live"); got.Verdict != scaleUpTriggered {
		t.Errorf("expired mark evicted live entry: %+v", got)
	}
}

// TestScaleUpMemoFirstTriggerGoesWithTheEntry: the entry ages from the latest
// mark, so a pod still being retried keeps its first attempt for as long as
// the retries come, however far past the TTL that is, and once they stop the
// entry and its FirstAt go together. A mark after that starts a fresh clock.
func TestScaleUpMemoFirstTriggerGoesWithTheEntry(t *testing.T) {
	const ttl = 10 * time.Minute
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	m := newScaleUpMemo(ttl, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, now)
	for now.Sub(t0) < 3*ttl {
		now = now.Add(ttl - time.Minute)
		m.Record("default", "pod-1", scaleUpTriggered, now)
	}
	if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(t0) {
		t.Fatalf("retries past three TTLs: FirstAt = %v; want %v", got.FirstAt, t0)
	}

	lastMark := now
	now = lastMark.Add(ttl - time.Second)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered || !got.FirstAt.Equal(t0) {
		t.Fatalf("mark 1s before the TTL = %+v; want triggered with first %v", got, t0)
	}
	now = lastMark.Add(ttl)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered {
		t.Fatalf("mark at exactly the TTL = %+v; want still held", got)
	}
	now = lastMark.Add(ttl + time.Second)
	if got := m.Lookup("default", "pod-1"); got.Verdict != scaleUpNone || !got.FirstAt.IsZero() {
		t.Fatalf("mark past the TTL = %+v; want none", got)
	}
	if got := m.Len(); got != 0 {
		t.Errorf("expired entry left %d entries; want 0", got)
	}

	m.Record("default", "pod-1", scaleUpTriggered, now)
	if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(now) {
		t.Errorf("a trigger after the entry expired: FirstAt = %v; want a fresh %v", got.FirstAt, now)
	}
}

// TestScaleUpMemoFirstTriggerFutureStampIsReadAsNow: the first attempt is
// clamped to the watcher's clock as the latest is, so a stamp with a lead
// cannot start the hold in the future.
func TestScaleUpMemoFirstTriggerFutureStampIsReadAsNow(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(time.Hour, 0)
	m.now = func() time.Time { return now }

	m.Record("default", "pod-1", scaleUpTriggered, now.Add(48*time.Hour))
	if got := m.Lookup("default", "pod-1"); !got.FirstAt.Equal(now) {
		t.Errorf("a future first trigger was recorded at %v; want %v", got.FirstAt, now)
	}
}

// TestScaleUpMemoRecordWithFirst covers recording an event carrying both a
// first-occurrence stamp (core/v1 firstTimestamp or events.k8s.io/v1
// eventTime) and a latest-occurrence stamp, including clamping, zero values,
// out-of-order replay, declines, and a firstAt older than the memo's TTL.
func TestScaleUpMemoRecordWithFirst(t *testing.T) {
	const ttl = 30 * time.Minute
	now := time.Unix(1_700_000_000, 0)
	m := newScaleUpMemo(ttl, 0)
	m.now = func() time.Time { return now }

	// Nil receiver, empty namespace/uid, and scaleUpNone are no-ops.
	var nilMemo *scaleUpMemo
	nilMemo.RecordWithFirst("default", "pod-0", scaleUpTriggered, now.Add(-time.Minute), now)
	m.RecordWithFirst("", "pod-0", scaleUpTriggered, now.Add(-time.Minute), now)
	m.RecordWithFirst("default", "", scaleUpTriggered, now.Add(-time.Minute), now)
	m.RecordWithFirst("default", "pod-0", scaleUpNone, now.Add(-time.Minute), now)
	if got := m.Len(); got != 0 {
		t.Fatalf("inert calls recorded %d entries; want 0", got)
	}

	// firstAt older than TTL while at is fresh: entry stays live with FirstAt kept.
	oldFirst := now.Add(-2 * time.Hour)
	freshAt := now.Add(-time.Minute)
	m.RecordWithFirst("default", "pod-old", scaleUpTriggered, oldFirst, freshAt)
	if got := m.Lookup("default", "pod-old"); got.Verdict != scaleUpTriggered || !got.FirstAt.Equal(oldFirst) || !got.At.Equal(freshAt) {
		t.Errorf("firstAt older than TTL: got %+v; want triggered first=%v at=%v", got, oldFirst, freshAt)
	}

	// Zero firstAt falls back to at.
	m.RecordWithFirst("default", "pod-zero-first", scaleUpTriggered, time.Time{}, freshAt)
	if got := m.Lookup("default", "pod-zero-first"); !got.FirstAt.Equal(freshAt) || !got.At.Equal(freshAt) {
		t.Errorf("zero firstAt: got %+v; want first=at=%v", got, freshAt)
	}

	// Zero at is read as now while keeping an earlier firstAt.
	earlier := now.Add(-5 * time.Minute)
	m.RecordWithFirst("default", "pod-zero-at", scaleUpTriggered, earlier, time.Time{})
	if got := m.Lookup("default", "pod-zero-at"); !got.FirstAt.Equal(earlier) || !got.At.Equal(now) {
		t.Errorf("zero at with earlier firstAt: got %+v; want first=%v at=%v", got, earlier, now)
	}

	// firstAt after at is clamped to at; future at and firstAt clamp to now.
	m.RecordWithFirst("default", "pod-inverted", scaleUpTriggered, now.Add(-10*time.Second), freshAt)
	if got := m.Lookup("default", "pod-inverted"); !got.FirstAt.Equal(freshAt) || !got.At.Equal(freshAt) {
		t.Errorf("firstAt after at: got %+v; want first=at=%v", got, freshAt)
	}
	m.RecordWithFirst("default", "pod-future", scaleUpTriggered, now.Add(5*time.Minute), now.Add(10*time.Minute))
	if got := m.Lookup("default", "pod-future"); !got.FirstAt.Equal(now) || !got.At.Equal(now) {
		t.Errorf("future firstAt and at: got %+v; want first=at=%v", got, now)
	}

	// Older at with earlier firstAt moves FirstAt back without replacing the latest verdict.
	m.RecordWithFirst("default", "pod-ooo", scaleUpDeclined, now.Add(-2*time.Minute), freshAt)
	if got := m.Lookup("default", "pod-ooo"); !got.FirstAt.IsZero() {
		t.Errorf("decline with earlier firstAt set FirstAt=%v; want zero", got.FirstAt)
	}
	m.RecordWithFirst("default", "pod-ooo", scaleUpTriggered, now.Add(-14*time.Minute), now.Add(-3*time.Minute))
	if got := m.Lookup("default", "pod-ooo"); got.Verdict != scaleUpDeclined || !got.At.Equal(freshAt) || !got.FirstAt.Equal(now.Add(-14*time.Minute)) {
		t.Errorf("older trigger behind decline: got %+v; want declined at=%v first=%v", got, freshAt, now.Add(-14*time.Minute))
	}
	// A subsequent decline with an even earlier firstAt must not lower FirstAt.
	m.RecordWithFirst("default", "pod-ooo", scaleUpDeclined, now.Add(-50*time.Minute), now)
	if got := m.Lookup("default", "pod-ooo"); !got.FirstAt.Equal(now.Add(-14 * time.Minute)) {
		t.Errorf("decline lowered FirstAt to %v; want %v", got.FirstAt, now.Add(-14*time.Minute))
	}
}

// TestScaleUpMemoEvictsByFirstTriggerAtCap pins eviction order at cap-1, cap,
// and cap+1: TriggeredScaleUp entries are ordered by FirstAt (so a retry-loop
// mark whose latest stamp is fresh is evicted before a newer TriggeredScaleUp
// still holding a pod), while NotTriggerScaleUp entries keep their latest
// stamp. Per-namespace fairness still applies first, and ties between
// equal-sized namespaces compare the same eviction timestamps.
func TestScaleUpMemoEvictsByFirstTriggerAtCap(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	const capSize = 3
	m := newScaleUpMemo(24*time.Hour, capSize)
	m.now = func() time.Time { return now }

	// cap - 1: two entries, nothing evicted.
	m.RecordWithFirst("default", "pod-loop", scaleUpTriggered, now.Add(-40*time.Minute), now.Add(-time.Minute))
	m.Record("default", "pod-live", scaleUpTriggered, now.Add(-10*time.Minute))
	if got := m.Len(); got != capSize-1 {
		t.Fatalf("at cap-1: len=%d; want %d", got, capSize-1)
	}

	// cap: three entries, nothing evicted. pod-declined had an older trigger
	// (-60m) before a fresh decline (-2m); eviction must use the decline time.
	m.Record("default", "pod-declined", scaleUpTriggered, now.Add(-60*time.Minute))
	m.Record("default", "pod-declined", scaleUpDeclined, now.Add(-2*time.Minute))
	if got := m.Len(); got != capSize {
		t.Fatalf("at cap: len=%d; want %d", got, capSize)
	}
	for _, uid := range []string{"pod-loop", "pod-live", "pod-declined"} {
		if got := m.Lookup("default", uid); got.Verdict == scaleUpNone {
			t.Fatalf("at cap: %s was evicted early", uid)
		}
	}

	// cap + 1: pod-loop has the oldest FirstAt (-40m) despite the freshest At (-1m),
	// so it is evicted ahead of pod-live (-10m) and pod-declined (decline at -2m).
	m.Record("default", "pod-new", scaleUpTriggered, now)
	if got := m.Len(); got != capSize {
		t.Fatalf("at cap+1: len=%d; want %d", got, capSize)
	}
	if got := m.Lookup("default", "pod-loop"); got.Verdict != scaleUpNone || !got.FirstAt.IsZero() {
		t.Errorf("pod-loop (past-hold retry loop) survived eviction: %+v", got)
	}
	if got := m.Lookup("default", "pod-live"); got.Verdict != scaleUpTriggered {
		t.Errorf("pod-live (still inside hold) was evicted ahead of retry loop: %+v", got)
	}
	if got := m.Lookup("default", "pod-declined"); got.Verdict != scaleUpDeclined {
		t.Errorf("pod-declined (fresh decline at -2m) was evicted by its old FirstAt: %+v", got)
	}
	if got := m.Lookup("default", "pod-new"); got.Verdict != scaleUpTriggered {
		t.Errorf("pod-new was not retained: %+v", got)
	}

	// Re-inserting an evicted pod with a single-stamp mark starts a fresh FirstAt
	// (nothing stale lingered), and evicts pod-live (-10m) next.
	now = now.Add(time.Second)
	m.Record("default", "pod-loop", scaleUpTriggered, now)
	if got := m.Lookup("default", "pod-loop"); !got.FirstAt.Equal(now) {
		t.Errorf("re-recorded pod-loop after eviction: FirstAt=%v; want fresh %v", got.FirstAt, now)
	}
	if got := m.Lookup("default", "pod-live"); got.Verdict != scaleUpNone {
		t.Errorf("pod-live (-10m) survived second eviction ahead of pod-declined (-2m): %+v", got)
	}

	// Namespace holding strictly more entries still pays even when another
	// namespace holds an older retry loop.
	iso := newScaleUpMemo(24*time.Hour, 4)
	iso.now = func() time.Time { return now }
	iso.RecordWithFirst("kube-system", "ks-loop", scaleUpTriggered, now.Add(-2*time.Hour), now.Add(-time.Minute))
	for i := range 5 {
		iso.Record("tenant-a", fmt.Sprintf("t-%d", i), scaleUpTriggered, now.Add(-time.Duration(5-i)*time.Second))
	}
	if got := iso.Lookup("kube-system", "ks-loop"); got.Verdict != scaleUpTriggered {
		t.Errorf("kube-system lost its lone entry to a larger flooding namespace: %+v", got)
	}

	// Equal-sized namespaces break the tie using the eviction timestamp (FirstAt
	// for TriggeredScaleUp), so ns-a gives up its retry loop rather than ns-b
	// giving up a still-holding pod.
	tie := newScaleUpMemo(24*time.Hour, 4)
	tie.now = func() time.Time { return now }
	tie.RecordWithFirst("ns-a", "a-loop", scaleUpTriggered, now.Add(-40*time.Minute), now.Add(-time.Minute))
	tie.Record("ns-a", "a-new", scaleUpTriggered, now.Add(-2*time.Minute))
	tie.Record("ns-b", "b-live", scaleUpTriggered, now.Add(-10*time.Minute))
	tie.Record("ns-b", "b-new", scaleUpTriggered, now.Add(-3*time.Minute))
	tie.Record("ns-c", "c-1", scaleUpTriggered, now)
	if got := tie.Lookup("ns-a", "a-loop"); got.Verdict != scaleUpNone {
		t.Errorf("ns-a kept its older retry loop across a namespace tie: %+v", got)
	}
	if got := tie.Lookup("ns-b", "b-live"); got.Verdict != scaleUpTriggered {
		t.Errorf("ns-b lost a still-holding pod across a namespace tie: %+v", got)
	}

	// Equal eviction timestamps inside the same namespace break ties
	// deterministically by lexicographically lower key, even when the stored
	// At timestamps differ (repeat across map-order iterations).
	tiedFirst := now.Add(-40 * time.Minute)
	const tieTrials = 32
	t.Run("equal_evictAt_triggered", func(t *testing.T) {
		for trial := range tieTrials {
			tm := newScaleUpMemo(24*time.Hour, 2)
			tm.now = func() time.Time { return now }
			tm.RecordWithFirst("default", "a-tie", scaleUpTriggered, tiedFirst, now.Add(-time.Minute))
			tm.RecordWithFirst("default", "b-tie", scaleUpTriggered, tiedFirst, now.Add(-10*time.Minute))
			tm.Record("default", "c-new", scaleUpTriggered, now)
			if got := tm.Lookup("default", "a-tie"); got.Verdict != scaleUpNone || !got.FirstAt.IsZero() {
				t.Fatalf("trial %d: a-tie survived equal-evictAt tie-break: %+v", trial, got)
			}
			if got := tm.Lookup("default", "b-tie"); got.Verdict != scaleUpTriggered {
				t.Fatalf("trial %d: b-tie was evicted instead of lexicographically lower a-tie: %+v", trial, got)
			}
		}
	})
	t.Run("equal_evictAt_mixed_verdict", func(t *testing.T) {
		for trial := range tieTrials {
			tm := newScaleUpMemo(24*time.Hour, 2)
			tm.now = func() time.Time { return now }
			tm.RecordWithFirst("default", "a-trig", scaleUpTriggered, tiedFirst, now.Add(-time.Minute))
			tm.Record("default", "b-dec", scaleUpDeclined, tiedFirst)
			tm.Record("default", "c-new", scaleUpTriggered, now)
			if got := tm.Lookup("default", "a-trig"); got.Verdict != scaleUpNone || !got.FirstAt.IsZero() {
				t.Fatalf("trial %d: a-trig survived equal-evictAt cross-verdict tie-break: %+v", trial, got)
			}
			if got := tm.Lookup("default", "b-dec"); got.Verdict != scaleUpDeclined {
				t.Fatalf("trial %d: b-dec was evicted instead of lexicographically lower a-trig: %+v", trial, got)
			}
		}
	})
}

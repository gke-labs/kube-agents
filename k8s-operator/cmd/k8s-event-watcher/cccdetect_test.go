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
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func cccTestCluster(name string) cccClusterKey {
	return cccClusterKey{Project: "proj-a", Location: "us-central1", Cluster: name}
}

func cccTestKey(cluster, entity string) cccEpisodeKey {
	return cccEpisodeKey{Project: "proj-a", Location: "us-central1", Cluster: cluster, EntityName: entity}
}

// cccSustainedPoints builds 6 trailing 1-minute points ending at newestEnd
// with value 1 each (fires under the 5-of-6 rule when newestEnd is fresh).
func cccSustainedPoints(key cccEpisodeKey, newestEnd time.Time) []cccPoint {
	pts := make([]cccPoint, 0, cccFireWindowBuckets)
	for step := range cccFireWindowBuckets {
		pts = append(pts, cccPoint{
			Key:     key,
			EndTime: newestEnd.Add(-time.Duration(step) * time.Minute),
			Value:   1,
		})
	}
	return pts
}

// cccHealthyPoints builds a single explicit-zero sample at newestEnd.
func cccHealthyPoints(key cccEpisodeKey, newestEnd time.Time) []cccPoint {
	return []cccPoint{{Key: key, EndTime: newestEnd, Value: 0}}
}

func newTestCCCDetector(t *testing.T, cfg cccDetectorConfig, now *time.Time) *cccDetector {
	t.Helper()
	if cfg.Now == nil {
		cfg.Now = func() time.Time { return *now }
	}
	return newCCCDetector(cfg)
}

func mustEvaluate(t *testing.T, d *cccDetector, batches []cccPollBatch) cccPollDecision {
	t.Helper()
	dec, err := d.Evaluate(batches)
	if err != nil {
		t.Fatalf("Evaluate() unexpected error: %v", err)
	}
	return dec
}

func mustCandidates(t *testing.T, dec cccPollDecision, want int) []cccAlertCandidate {
	t.Helper()
	if len(dec.Candidates) != want {
		t.Fatalf("got %d candidates (%+v); want %d", len(dec.Candidates), dec.Candidates, want)
	}
	return dec.Candidates
}

func TestCCCEpisodesPersistPath(t *testing.T) {
	tests := []struct {
		in   string
		want string
	}{
		{in: "", want: ""},
		{in: "/var/lib/watcher/dedup.json", want: "/var/lib/watcher/ccc-episodes.json"},
		{in: "dedup.json", want: "ccc-episodes.json"},
	}
	for _, tc := range tests {
		if got := cccEpisodesPersistPath(tc.in); got != tc.want {
			t.Errorf("cccEpisodesPersistPath(%q) = %q; want %q", tc.in, got, tc.want)
		}
	}
}

func TestCCCClusterKeyValidAndConfigDefaults(t *testing.T) {
	if !cccClusterKeyValid(cccClusterKey{Project: "p", Location: "l", Cluster: "c"}) {
		t.Error("complete cluster key reported invalid")
	}
	for _, bad := range []cccClusterKey{
		{Location: "l", Cluster: "c"},
		{Project: "p", Cluster: "c"},
		{Project: "p", Location: "l"},
		{},
	} {
		if cccClusterKeyValid(bad) {
			t.Errorf("incomplete cluster key %+v reported valid", bad)
		}
	}
	now := time.Unix(1_700_000_000, 0).UTC()
	for _, val := range []int{0, -1, -100} {
		d := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: val, MaxAlertsPerPoll: val}, &now)
		if d.maxEpisodes != maxCCCEpisodes {
			t.Errorf("MaxEpisodes=%d: got %d; want %d", val, d.maxEpisodes, maxCCCEpisodes)
		}
		if d.maxAlertsPerPoll != maxCCCAlertsPerPoll {
			t.Errorf("MaxAlertsPerPoll=%d: got %d; want %d", val, d.maxAlertsPerPoll, maxCCCAlertsPerPoll)
		}
	}
}

func TestCCCEvaluateBucketsFireRule(t *testing.T) {
	now := time.Unix(1_700_000_040, 0).UTC()
	newest := now.Truncate(time.Minute)

	makeBuckets := func(vals []int64, includeZero bool) map[time.Time]int64 {
		// vals[0] is newest, vals[1] is newest-1m, etc.
		m := make(map[time.Time]int64)
		for i, v := range vals {
			if v == 0 && !includeZero {
				continue
			}
			m[newest.Add(-time.Duration(i)*time.Minute)] = v
		}
		return m
	}

	if obs := evaluateCCCBuckets(nil, time.Time{}, now); obs.State != cccSeriesAbsent {
		t.Fatalf("empty buckets = %v; want absent", obs.State)
	}

	tests := []struct {
		name        string
		vals        []int64
		includeZero bool
		wantState   cccSeriesState
		wantStuck   int
	}{
		{name: "4 of 6 stuck does not fire", vals: []int64{1, 1, 1, 1, 0, 0}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "5 of 6 stuck fires", vals: []int64{1, 1, 1, 1, 1, 0}, includeZero: true, wantState: cccSeriesSustained, wantStuck: 5},
		{name: "6 of 6 stuck fires", vals: []int64{1, 1, 1, 1, 1, 1}, includeZero: true, wantState: cccSeriesSustained, wantStuck: 6},
		{name: "5 stuck plus newest zero does not fire (healthy)", vals: []int64{0, 1, 1, 1, 1, 1}, includeZero: true, wantState: cccSeriesHealthy, wantStuck: 0},
		{name: "5 stuck plus newest negative does not fire (healthy)", vals: []int64{-1, 1, 1, 1, 1, 1}, includeZero: true, wantState: cccSeriesHealthy, wantStuck: 0},
		{name: "older negative does not count as stuck", vals: []int64{1, 1, 1, 1, -1, 0}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "two dips adjacent do not fire", vals: []int64{1, 0, 0, 1, 1, 1}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "two dips separated do not fire", vals: []int64{1, 0, 1, 1, 0, 1}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "two dips sparse do not fire", vals: []int64{1, 0, 1, 0, 1, 1}, includeZero: false, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "seventh older bucket does not rescue two dips in last 6", vals: []int64{1, 1, 1, 1, 0, 0, 1}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 4},
		{name: "unable=1 boundary fires with 5 buckets", vals: []int64{1, 1, 1, 1, 1}, includeZero: false, wantState: cccSeriesSustained, wantStuck: 5},
		{name: "only newest=1 does not fire", vals: []int64{1}, includeZero: true, wantState: cccSeriesPendingShort, wantStuck: 1},
	}

	// One dip at each of the five older positions (1..5), both explicit 0 and absent.
	for dip := 1; dip < cccFireWindowBuckets; dip++ {
		for _, includeZero := range []bool{true, false} {
			vals := []int64{1, 1, 1, 1, 1, 1}
			vals[dip] = 0
			kind := "absent"
			if includeZero {
				kind = "explicit-zero"
			}
			tests = append(tests, struct {
				name        string
				vals        []int64
				includeZero bool
				wantState   cccSeriesState
				wantStuck   int
			}{
				name:        fmt.Sprintf("one %s dip at position %d fires", kind, dip),
				vals:        vals,
				includeZero: includeZero,
				wantState:   cccSeriesSustained,
				wantStuck:   5,
			})
		}
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			obs := evaluateCCCBuckets(makeBuckets(tc.vals, tc.includeZero), newest, now)
			if obs.State != tc.wantState || obs.StuckBuckets != tc.wantStuck {
				t.Errorf("got state=%v stuck=%d; want state=%v stuck=%d", obs.State, obs.StuckBuckets, tc.wantState, tc.wantStuck)
			}
		})
	}

	// Uniform non-UTC bucket keys still locate newest and fire.
	loc := time.FixedZone("UTC+2", 2*3600)
	nonUTCNewest := newest.In(loc)
	nonUTCBuckets := make(map[time.Time]int64, 6)
	for step := range 6 {
		nonUTCBuckets[nonUTCNewest.Add(-time.Duration(step)*time.Minute)] = 2
	}
	obs := evaluateCCCBuckets(nonUTCBuckets, time.Time{}, now)
	if obs.State != cccSeriesSustained || obs.LatestCount != 2 || obs.NewestEnd.Location() != time.UTC {
		t.Errorf("non-UTC buckets = %+v; want sustained latest=2 UTC", obs)
	}
}

func TestCCCEvaluateBucketsRecency(t *testing.T) {
	now := time.Date(2026, 12, 22, 12, 10, 30, 0, time.UTC)

	tests := []struct {
		name      string
		offset    time.Duration
		newestVal int64
		wantState cccSeriesState
		wantRec   bool
	}{
		{name: "3m59s past stuck is fresh", offset: -(3*time.Minute + 59*time.Second), newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "4m00s past stuck is fresh", offset: -4 * time.Minute, newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "4m01s past stuck is stale", offset: -(4*time.Minute + time.Second), newestVal: 1, wantState: cccSeriesStale, wantRec: false},
		{name: "4m00s past healthy is fresh", offset: -4 * time.Minute, newestVal: 0, wantState: cccSeriesHealthy, wantRec: true},
		{name: "4m01s past healthy is stale", offset: -(4*time.Minute + time.Second), newestVal: 0, wantState: cccSeriesStale, wantRec: false},
		{name: "59s future stuck is fresh", offset: 59 * time.Second, newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "1m00s future stuck is fresh", offset: time.Minute, newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "1m01s future stuck is stale", offset: time.Minute + time.Second, newestVal: 1, wantState: cccSeriesStale, wantRec: false},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			newestEnd := now.Add(tc.offset)
			bucket := newestEnd.Truncate(time.Minute)
			buckets := make(map[time.Time]int64, 6)
			buckets[bucket] = tc.newestVal
			for step := 1; step < 6; step++ {
				buckets[bucket.Add(-time.Duration(step)*time.Minute)] = 1
			}
			obs := evaluateCCCBuckets(buckets, newestEnd, now)
			if obs.State != tc.wantState {
				t.Errorf("offset %s: state=%v; want %v", tc.offset, obs.State, tc.wantState)
			}
			cand := cccAlertCandidate{NewestEnd: newestEnd}
			if got := cand.IsRecent(now); got != tc.wantRec {
				t.Errorf("offset %s: IsRecent=%t; want %t", tc.offset, got, tc.wantRec)
			}
		})
	}

	if (cccAlertCandidate{}).IsRecent(now) {
		t.Error("zero NewestEnd reported recent; want false")
	}
	if (cccAlertCandidate{}).IsRecent(time.Time{}) {
		t.Error("zero NewestEnd with zero now reported recent; want false")
	}
}

func TestCCCBucketPointsAndFutureSkew(t *testing.T) {
	now := time.Date(2026, 12, 22, 12, 15, 0, 0, time.UTC)
	c1 := cccTestCluster("c1")
	allowed := map[cccClusterKey]bool{c1: true}
	key := cccTestKey("c1", "gpu-l4")
	loc := time.FixedZone("UTC-5", -5*3600)

	points := []cccPoint{
		// Invalid keys and timestamps.
		{Key: cccTestKey("c1", ""), EndTime: now, Value: 5},
		{Key: cccEpisodeKey{Location: "us-central1", Cluster: "c1", EntityName: "gpu-l4"}, EndTime: now, Value: 5},
		{Key: cccEpisodeKey{Project: "proj-a", Cluster: "c1", EntityName: "gpu-l4"}, EndTime: now, Value: 5},
		{Key: cccEpisodeKey{Project: "proj-a", Location: "us-central1", EntityName: "gpu-l4"}, EndTime: now, Value: 5},
		{Key: key, EndTime: time.Time{}, Value: 5},
		// Disallowed cluster.
		{Key: cccTestKey("c2", "gpu-l4"), EndTime: now, Value: 5},
		// Outside [now - 15m, now + cccMaxFutureSkew].
		{Key: key, EndTime: now.Add(-15*time.Minute - time.Second), Value: 9},
		{Key: key, EndTime: now.Add(cccMaxFutureSkew + time.Second), Value: 9},
		// Exact window start boundary (included).
		{Key: key, EndTime: now.Add(-15 * time.Minute), Value: 1},
		// Multiple points in one 1-minute bucket: positive summed, zero does not erase positive.
		{Key: key, EndTime: now.Add(-40 * time.Second), Value: 2},
		{Key: key, EndTime: now.Add(-30 * time.Second), Value: 0},
		{Key: key, EndTime: now.Add(-20 * time.Second).In(loc), Value: 3},
		// Explicit zero before positive in another bucket.
		{Key: key, EndTime: now.Add(-2*time.Minute + 10*time.Second), Value: 0},
		{Key: key, EndTime: now.Add(-2*time.Minute + 20*time.Second), Value: 1},
		// Explicit zero alone.
		{Key: key, EndTime: now.Add(-3 * time.Minute), Value: 0},
		// Exact now boundary (included).
		{Key: key, EndTime: now, Value: 0},
	}

	bucketsByKey, newestEnd := bucketCCCPoints(allowed, points, now)
	if len(bucketsByKey) != 1 {
		t.Fatalf("got %d keys; want 1", len(bucketsByKey))
	}
	b := bucketsByKey[key]
	if got := len(b); got != 5 {
		t.Fatalf("got %d buckets (%v); want 5", got, b)
	}
	if b[now.Add(-15*time.Minute)] != 1 {
		t.Errorf("window start bucket = %d; want 1", b[now.Add(-15*time.Minute)])
	}
	if b[now.Add(-time.Minute)] != 5 {
		t.Errorf("summed bucket = %d; want 5", b[now.Add(-time.Minute)])
	}
	if b[now.Add(-2*time.Minute)] != 1 {
		t.Errorf("zero-then-positive bucket = %d; want 1", b[now.Add(-2*time.Minute)])
	}
	if v, ok := b[now.Add(-3*time.Minute)]; !ok || v != 0 {
		t.Errorf("explicit-zero bucket = (%d, %t); want (0, true)", v, ok)
	}
	if v, ok := b[now]; !ok || v != 0 {
		t.Errorf("now bucket = (%d, %t); want (0, true)", v, ok)
	}
	if !newestEnd[key].Equal(now) {
		t.Errorf("newestEnd = %v; want %v", newestEnd[key], now)
	}

	// Future skew boundaries: (now, now + cccMaxFutureSkew] is kept unclamped so
	// skew across a minute boundary does not collapse two 1-minute buckets;
	// strictly past now + cccMaxFutureSkew is dropped.
	for _, skew := range []time.Duration{time.Second, cccMaxFutureSkew - time.Second, cccMaxFutureSkew} {
		wantEnd := now.Add(skew)
		bs, ns := bucketCCCPoints(allowed, []cccPoint{{Key: key, EndTime: wantEnd, Value: 4}}, now)
		if !ns[key].Equal(wantEnd) {
			t.Errorf("skew +%s: newestEnd = %v; want %v", skew, ns[key], wantEnd)
		}
		if got := bs[key][wantEnd.Truncate(time.Minute)]; got != 4 {
			t.Errorf("skew +%s: bucket = %d; want 4", skew, got)
		}
		if len(bs[key]) != 1 {
			t.Errorf("skew +%s: got %d buckets (%v); want 1", skew, len(bs[key]), bs[key])
		}
	}
	if bs, _ := bucketCCCPoints(allowed, []cccPoint{{Key: key, EndTime: now.Add(cccMaxFutureSkew + time.Second), Value: 4}}, now); len(bs) != 0 {
		t.Errorf("skew +%s: expected dropped, got %v", cccMaxFutureSkew+time.Second, bs)
	}

	// Cross-minute 1-second skew (now=12:05:59, newest=12:06:00) with 1 older dip
	// must keep 12:05 and 12:06 as distinct buckets (5/6 Sustained, LatestCount=1).
	crossNow := time.Date(2026, 12, 22, 12, 5, 59, 0, time.UTC)
	crossPts := []cccPoint{
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 1, 0, 0, time.UTC), Value: 1},
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 2, 0, 0, time.UTC), Value: 1},
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 3, 0, 0, time.UTC), Value: 0},
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 4, 0, 0, time.UTC), Value: 1},
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 5, 0, 0, time.UTC), Value: 1},
		{Key: key, EndTime: time.Date(2026, 12, 22, 12, 6, 0, 0, time.UTC), Value: 1},
	}
	cb, cn := bucketCCCPoints(allowed, crossPts, crossNow)
	if obs := evaluateCCCBuckets(cb[key], cn[key], crossNow); obs.State != cccSeriesSustained || obs.StuckBuckets != 5 || obs.LatestCount != 1 {
		t.Errorf("cross-minute 1s skew = %+v; want Sustained stuck=5 latest=1", obs)
	}

	// 1 second of positive skew after a single tolerated zero dip must remain
	// Sustained (not drop the newest point into a false Healthy reading).
	skewedAfterDip := []cccPoint{
		{Key: key, EndTime: now.Add(time.Second), Value: 1},
		{Key: key, EndTime: now.Add(-time.Minute), Value: 0},
		{Key: key, EndTime: now.Add(-2 * time.Minute), Value: 1},
		{Key: key, EndTime: now.Add(-3 * time.Minute), Value: 1},
		{Key: key, EndTime: now.Add(-4 * time.Minute), Value: 1},
		{Key: key, EndTime: now.Add(-5 * time.Minute), Value: 1},
	}
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: skewedAfterDip}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != key || dec.Candidates[0].StuckBuckets != 5 {
		t.Fatalf("1s skew after zero dip = %+v; want sustained candidate stuck=5", dec)
	}

	// Six samples inside a single minute collapse to 1 bucket and do not fire.
	sameMin := make([]cccPoint, 0, 6)
	base := now.Truncate(time.Minute)
	for i := range 6 {
		sameMin = append(sameMin, cccPoint{Key: key, EndTime: base.Add(-time.Minute + time.Duration(i)*10*time.Second), Value: 1})
	}
	bOne, nOne := bucketCCCPoints(allowed, sameMin, now)
	if obs := evaluateCCCBuckets(bOne[key], nOne[key], now); obs.State != cccSeriesPendingShort || obs.StuckBuckets != 1 {
		t.Errorf("6 points in 1 minute = %+v; want PendingShort stuck=1", obs)
	}
}

func TestCCCDetectorBatchScopingAndCombining(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	c2 := cccTestCluster("c2")
	k1 := cccTestKey("c1", "gpu-l4")
	k2 := cccTestKey("c2", "gpu-l4")
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	pts1 := cccSustainedPoints(k1, now)

	// Two complete batches for c1 combine; a stray point for c2 inside c1's
	// batch is ignored even when c2's complete batch appears earlier in the slice
	// (so completeClusters already contains c2).
	dec := mustEvaluate(t, d, []cccPollBatch{
		{Clusters: []cccClusterKey{c2}, Status: cccReadComplete},
		{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: append(pts1[:3:3], cccSustainedPoints(k2, now)...)},
		{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts1[3:]},
	})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != k1 {
		t.Fatalf("candidates = %+v; want only [%v]", dec.Candidates, k1)
	}
}

func TestCCCDetectorOncePerIncidentOutcomesAndBackoffUnlocked(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	t0 := now
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "class-a")
	kB := cccTestKey("c1", "class-b")
	kC := cccTestKey("c1", "class-c")

	backedOff := map[cccEpisodeKey]bool{}
	var acceptInCallback *cccEpisodeKey
	var d *cccDetector
	d = newTestCCCDetector(t, cccDetectorConfig{
		IsBackedOff: func(k cccEpisodeKey, _ time.Time) bool {
			// Must run outside d.mu so calling Episode/Len never deadlocks.
			_ = d.Len()
			ep, _ := d.Episode(k)
			if acceptInCallback != nil && k == *acceptInCallback {
				if err := d.RecordOutcome(k, ep.FirstUnhealthyAt, cccOutcomeAccepted); err != nil {
					t.Errorf("concurrent RecordOutcome inside IsBackedOff: %v", err)
				}
			}
			return backedOff[k]
		},
	}, &now)

	// Poll 1: kA fires.
	dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
	if len(dec.Candidates) != 1 || !dec.Candidates[0].FirstUnhealthyAt.Equal(t0) {
		t.Fatalf("poll 1 candidates = %+v; want kA at %v", dec.Candidates, t0)
	}

	// Non-accepted outcomes do not mark the episode alerted.
	for _, outcome := range []cccAlertOutcome{cccOutcomeUnknown, cccOutcomeRetryLater, cccOutcomeRefused} {
		if err := d.RecordOutcome(kA, t0, outcome); err != nil {
			t.Fatalf("RecordOutcome(%v) error: %v", outcome, err)
		}
		ep, ok := d.Episode(kA)
		if !ok || !ep.LastAlertAt.IsZero() {
			t.Fatalf("after outcome %v: ep=%+v ok=%t; want unalerted", outcome, ep, ok)
		}
	}

	// Poll 2: kA retries with the same FirstUnhealthyAt.
	now = t0.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
	if len(dec.Candidates) != 1 || !dec.Candidates[0].FirstUnhealthyAt.Equal(t0) {
		t.Fatalf("poll 2 retry candidates = %+v; want kA with original FirstUnhealthyAt %v", dec.Candidates, t0)
	}

	// Accepted marks LastAlertAt; a second Accepted call is idempotent.
	acceptedAt := now
	if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err != nil {
		t.Fatalf("RecordOutcome(accepted) error: %v", err)
	}
	now = now.Add(time.Minute)
	if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err != nil {
		t.Fatalf("second RecordOutcome(accepted) error: %v", err)
	}
	if ep, _ := d.Episode(kA); !ep.LastAlertAt.Equal(acceptedAt) {
		t.Errorf("second accepted overwrote LastAlertAt to %v; want %v", ep.LastAlertAt, acceptedAt)
	}

	// Accepted on a missing key does not create a zombie entry.
	if err := d.RecordOutcome(cccTestKey("c1", "missing"), t0, cccOutcomeAccepted); err != nil {
		t.Fatalf("RecordOutcome(missing) error: %v", err)
	}
	if d.Len() != 1 {
		t.Errorf("len=%d after missing RecordOutcome; want 1", d.Len())
	}

	// No repeat reminder while kA stays stuck (even 48h later).
	for _, delta := range []time.Duration{5 * time.Minute, 4 * time.Hour, 24 * time.Hour, 48 * time.Hour} {
		now = t0.Add(delta)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
		if len(dec.Candidates) != 0 || len(dec.SuppressedCooldown) != 0 {
			t.Fatalf("at +%s while still stuck: dec=%+v; want no repeat alert", delta, dec)
		}
	}

	// Back-off seam: kB is backed off and must not consume a 2/poll slot when
	// kB, kC, and kD fire together.
	kD := cccTestKey("c1", "class-d")
	backedOff[kB] = true
	now = now.Add(5 * time.Minute)
	pts := append(cccSustainedPoints(kB, now), cccSustainedPoints(kC, now)...)
	pts = append(pts, cccSustainedPoints(kD, now)...)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
	if !reflect.DeepEqual(dec.SuppressedBackoff, []cccEpisodeKey{kB}) {
		t.Errorf("SuppressedBackoff = %v; want [%v]", dec.SuppressedBackoff, kB)
	}
	cands := mustCandidates(t, dec, 2)
	if cands[0].Key != kC || cands[1].Key != kD {
		t.Fatalf("Candidates = %+v; want [kC, kD]", cands)
	}
	if ep, _ := d.Episode(kB); !ep.LastAlertAt.IsZero() {
		t.Errorf("backed-off kB was marked alerted: %+v", ep)
	}
	_ = d.RecordOutcome(kC, cands[0].FirstUnhealthyAt, cccOutcomeAccepted)
	_ = d.RecordOutcome(kD, cands[1].FirstUnhealthyAt, cccOutcomeAccepted)

	// Once back-off lifts, a concurrent acceptance while IsBackedOff runs
	// unlocked causes the candidate to be skipped on re-check.
	delete(backedOff, kB)
	acceptInCallback = &kB
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kB, now)}})
	acceptInCallback = nil
	if len(dec.Candidates) != 0 {
		t.Errorf("candidate accepted during unlocked IsBackedOff was still emitted: %+v", dec.Candidates)
	}

	// Stale RecordOutcome for an earlier episode's FirstUnhealthyAt is ignored
	// when a newer episode is active.
	kE := cccTestKey("c1", "class-e")
	now = now.Add(5 * time.Minute)
	firstEpAt := now
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kE, now)}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kE, now)}})
	if err := d.RecordOutcome(kE, firstEpAt, cccOutcomeAccepted); err != nil {
		t.Fatalf("stale RecordOutcome error: %v", err)
	}
	if ep, ok := d.Episode(kE); !ok || !ep.LastAlertAt.IsZero() {
		t.Errorf("stale RecordOutcome stamped newer episode: ep=%+v ok=%t", ep, ok)
	}
}

func TestCCCDetectorClearReadStatusesAndPersistence(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	cOther := cccTestCluster("c-other")
	key := cccTestKey("c1", "gpu-l4")
	persistPath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))
	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)

	// Open and accept.
	openAt := now
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if err := d.RecordOutcome(key, openAt, cccOutcomeAccepted); err != nil {
		t.Fatal(err)
	}

	// Steady-state sustained poll on an already-alerted episode with no cooldown
	// and no cursor change does not rewrite disk.
	infoBefore, err := os.Stat(persistPath)
	if err != nil {
		t.Fatal(err)
	}
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	infoAfter, err := os.Stat(persistPath)
	if err != nil {
		t.Fatal(err)
	}
	if !os.SameFile(infoBefore, infoAfter) {
		t.Errorf("steady-state sustained poll unnecessarily rewrote %s", persistPath)
	}

	// PendingShort when HealthyTicks is already 0 does not rewrite disk.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: key, EndTime: now, Value: 1}}}})
	infoPending, err := os.Stat(persistPath)
	if err != nil {
		t.Fatal(err)
	}
	if !os.SameFile(infoAfter, infoPending) {
		t.Errorf("PendingShort with HealthyTicks==0 unnecessarily rewrote %s", persistPath)
	}

	// 1 healthy poll (explicit zero): stays active.
	now = now.Add(5 * time.Minute)
	dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
	if len(dec.Cleared) != 0 {
		t.Fatalf("cleared after 1 healthy poll: %v", dec.Cleared)
	}
	if ep, _ := d.Episode(key); ep.HealthyTicks != 1 || !ep.active() {
		t.Fatalf("after 1 healthy poll: ep=%+v; want active healthyTicks=1", ep)
	}

	// Stale samples (4m01s old, newest=0 and newest=3) neither clear nor reset HealthyTicks.
	for _, val := range []int64{0, 3} {
		now = now.Add(5 * time.Minute)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{
			{Key: key, EndTime: now.Add(-4*time.Minute - time.Second), Value: val},
		}}})
		if len(dec.Cleared) != 0 || len(dec.Candidates) != 0 {
			t.Fatalf("stale point (val=%d) changed state: %+v", val, dec)
		}
		if ep, _ := d.Episode(key); ep.HealthyTicks != 1 {
			t.Fatalf("stale point (val=%d) changed HealthyTicks to %d; want 1", val, ep.HealthyTicks)
		}
	}
	// Exact 15m00s-old point is inside window and therefore stale (does not clear).
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{
		{Key: key, EndTime: now.Add(-15 * time.Minute), Value: 0},
	}}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 1 {
		t.Fatalf("15m00s point changed HealthyTicks to %d; want 1", ep.HealthyTicks)
	}

	// Truncated, failed, held, unknown, omitted, and conflicting (complete+held) reads never tick.
	kNew := cccTestKey("c1", "should-not-open")
	for _, status := range []cccReadStatus{cccReadTruncated, cccReadFailed, cccReadHeld, cccReadStatus(99)} {
		now = now.Add(5 * time.Minute)
		dec = mustEvaluate(t, d, []cccPollBatch{{
			Clusters: []cccClusterKey{c1},
			Status:   status,
			Points:   append(cccHealthyPoints(key, now), cccSustainedPoints(kNew, now)...),
		}})
		if len(dec.Cleared) != 0 || len(dec.Candidates) != 0 {
			t.Fatalf("status %v produced %+v; want empty", status, dec)
		}
		if ep, _ := d.Episode(key); ep.HealthyTicks != 1 {
			t.Fatalf("status %v changed HealthyTicks to %d; want 1", status, ep.HealthyTicks)
		}
		if _, exists := d.Episode(kNew); exists {
			t.Fatalf("status %v opened episode %v", status, kNew)
		}
	}
	// Complete + held for the same cluster fails closed.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{
		{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)},
		{Clusters: []cccClusterKey{c1}, Status: cccReadHeld},
	})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 1 {
		t.Fatalf("complete+held changed HealthyTicks to %d; want 1", ep.HealthyTicks)
	}
	// A stray point for a complete cluster inside a truncated batch for a
	// different cluster is ignored (only cccReadComplete batches contribute points).
	cStray := cccTestCluster("c-stray")
	kStray := cccTestKey("c-stray", "gpu-l4")
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{
		{Clusters: []cccClusterKey{cStray}, Status: cccReadComplete},
		{Clusters: []cccClusterKey{cOther}, Status: cccReadTruncated, Points: cccSustainedPoints(kStray, now)},
	})
	if len(dec.Candidates) != 0 {
		t.Fatalf("stray point from truncated batch fired: %+v", dec.Candidates)
	}
	// Omitted cluster is untouched.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{cOther}, Status: cccReadComplete}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 1 {
		t.Fatalf("omitted cluster changed HealthyTicks to %d; want 1", ep.HealthyTicks)
	}

	// Healthy -> PendingShort (unable > 0) resets HealthyTicks to 0; a subsequent
	// healthy poll moves it to 1 without clearing.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: key, EndTime: now, Value: 1}}}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 0 {
		t.Fatalf("PendingShort did not reset HealthyTicks: %+v", ep)
	}
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
	if len(dec.Cleared) != 0 {
		t.Fatalf("healthy after PendingShort reset unexpectedly cleared: %v", dec.Cleared)
	}

	// Healthy -> Sustained resets HealthyTicks to 0.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 0 {
		t.Fatalf("Sustained did not reset HealthyTicks: %+v", ep)
	}

	// Absent series with empty-entity point counts as tick 1 (and persists to disk);
	// absent with sibling class present counts as tick 2 -> clears and persists.
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(cccTestKey("c1", ""), now)}})
	if len(dec.Cleared) != 0 {
		t.Fatalf("cleared after 1 absent (empty-entity only) tick: %v", dec.Cleared)
	}
	reloadedTick1 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	if ep, ok := reloadedTick1.Episode(key); !ok || ep.HealthyTicks != 1 {
		t.Fatalf("absent tick 1 not persisted: ep=%+v ok=%t", ep, ok)
	}

	now = now.Add(5 * time.Minute)
	clearAt := now
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: cccTestKey("c1", "sibling"), EndTime: now, Value: 1}}}})
	if !reflect.DeepEqual(dec.Cleared, []cccEpisodeKey{key}) {
		t.Fatalf("cleared on tick 2 = %v; want [%v]", dec.Cleared, key)
	}
	wantCooldown := clearAt.Add(4 * time.Hour)
	ep, ok := d.Episode(key)
	if !ok || ep.active() || !ep.LastAlertAt.IsZero() || ep.HealthyTicks != 0 || !ep.CooldownUntil.Equal(wantCooldown) {
		t.Fatalf("after clear: ep=%+v ok=%t; want cooldown-only until %v", ep, ok, wantCooldown)
	}
	reloadedClear := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	if rep, ok := reloadedClear.Episode(key); !ok || rep.active() || !rep.CooldownUntil.Equal(wantCooldown) {
		t.Fatalf("absent clear not persisted: ep=%+v ok=%t", rep, ok)
	}

	// Two consecutive absent polls after clearing (including point outside 15m)
	// must not re-clear or extend cooldown.
	for i := range 2 {
		now = now.Add(5 * time.Minute)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: key, EndTime: now.Add(-15*time.Minute - time.Second), Value: 1}}}})
		if len(dec.Cleared) != 0 {
			t.Errorf("post-clear absent poll %d re-cleared: %v", i, dec.Cleared)
		}
		if ep, _ := d.Episode(key); !ep.CooldownUntil.Equal(wantCooldown) {
			t.Errorf("post-clear absent poll %d extended cooldown to %v; want %v", i, ep.CooldownUntil, wantCooldown)
		}
	}

	// Two consecutive explicit-zero healthy polls after clearing must not
	// re-clear or extend cooldown.
	for i := range 2 {
		now = now.Add(5 * time.Minute)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
		if len(dec.Cleared) != 0 {
			t.Errorf("post-clear healthy poll %d re-cleared: %v", i, dec.Cleared)
		}
		if ep, _ := d.Episode(key); !ep.CooldownUntil.Equal(wantCooldown) {
			t.Errorf("post-clear healthy poll %d extended cooldown to %v; want %v", i, ep.CooldownUntil, wantCooldown)
		}
	}

	// Accepted on a cleared (cooldown-only) entry is a no-op (even with zero
	// firstUnhealthyAt, matching the cleared entry's zero timestamp).
	for _, ts := range []time.Time{openAt, {}} {
		if err := d.RecordOutcome(key, ts, cccOutcomeAccepted); err != nil {
			t.Fatalf("RecordOutcome(%v) on cooldown-only entry: %v", ts, err)
		}
		if ep, _ := d.Episode(key); !ep.LastAlertAt.IsZero() {
			t.Errorf("RecordOutcome(%v) stamped LastAlertAt on cooldown-only entry: %+v", ts, ep)
		}
	}
}

func TestCCCDetectorCooldownOnlyOnAlertedAndRestart(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	key := cccTestKey("c1", "gpu-l4")
	persistPath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))

	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)

	// Unalerted episode clearing starts NO cooldown and deletes the entry.
	kUnalerted := cccTestKey("c1", "never-alerted")
	dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kUnalerted, now)}})
	cands := mustCandidates(t, dec, 1)
	_ = d.RecordOutcome(kUnalerted, cands[0].FirstUnhealthyAt, cccOutcomeRetryLater)
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kUnalerted, now)}})
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kUnalerted, now)}})
	if !reflect.DeepEqual(dec.Cleared, []cccEpisodeKey{kUnalerted}) {
		t.Fatalf("unalerted episode did not clear: %+v", dec)
	}
	if ep, ok := d.Episode(kUnalerted); ok {
		t.Fatalf("unalerted cleared episode left entry behind: %+v", ep)
	}
	// Re-sticking immediately fires without a 4h blackout.
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kUnalerted, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kUnalerted {
		t.Fatalf("re-stick after unalerted clear suppressed: %+v", dec)
	}
	// Clear kUnalerted again (also unalerted) so it stays out of the way.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})

	// Alerted episode clears into a 4h cooldown.
	now = now.Add(5 * time.Minute)
	openAt := now
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	_ = d.RecordOutcome(key, openAt, cccOutcomeAccepted)
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
	now = now.Add(5 * time.Minute)
	clearAt := now
	origCooldown := clearAt.Add(4 * time.Hour)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})

	// Unalerted flaps inside cooldown do NOT extend origCooldown.
	for flap := range 3 {
		now = clearAt.Add(time.Duration(flap+1) * time.Hour)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
		if len(dec.Candidates) != 0 || !reflect.DeepEqual(dec.SuppressedCooldown, []cccEpisodeKey{key}) {
			t.Fatalf("flap %d: expected cooldown suppression, got %+v", flap, dec)
		}
		now = now.Add(5 * time.Minute)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
		now = now.Add(5 * time.Minute)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
		ep, ok := d.Episode(key)
		if !ok || ep.active() || !ep.CooldownUntil.Equal(origCooldown) {
			t.Fatalf("flap %d changed cooldown: ep=%+v ok=%t; want %v", flap, ep, ok, origCooldown)
		}
	}

	// Restart: cooldown survives.
	d2 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)

	// Re-stuck at 3h59m and 3h59m59s: suppressed.
	restuckAt := clearAt.Add(3*time.Hour + 59*time.Minute)
	now = restuckAt
	dec = mustEvaluate(t, d2, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if len(dec.Candidates) != 0 || !reflect.DeepEqual(dec.SuppressedCooldown, []cccEpisodeKey{key}) {
		t.Fatalf("at 3h59m: dec=%+v; want suppressed cooldown", dec)
	}
	now = clearAt.Add(4*time.Hour - time.Second)
	dec = mustEvaluate(t, d2, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if len(dec.Candidates) != 0 || !reflect.DeepEqual(dec.SuppressedCooldown, []cccEpisodeKey{key}) {
		t.Fatalf("at 3h59m59s: dec=%+v; want suppressed cooldown", dec)
	}

	// Restart while re-stuck inside cooldown: both FirstUnhealthyAt and CooldownUntil survive.
	d3 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	now = origCooldown
	dec = mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != key || !dec.Candidates[0].FirstUnhealthyAt.Equal(restuckAt) {
		t.Fatalf("at 4h00m (still stuck): dec=%+v; want candidate with FirstUnhealthyAt=%v", dec, restuckAt)
	}
	if ep, _ := d3.Episode(key); !ep.CooldownUntil.IsZero() {
		t.Errorf("CooldownUntil not cleared at 4h00m: %+v", ep)
	}

	// Cooldown-only entry pruned cleanly at 4h00m and persisted to disk.
	k2 := cccTestKey("c1", "gpu-h100")
	open2 := now
	mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(k2, now)}})
	_ = d3.RecordOutcome(k2, open2, cccOutcomeAccepted)
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = now.Add(5 * time.Minute)
	clear2 := now
	mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = clear2.Add(4 * time.Hour)
	mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	if _, ok := d3.Episode(k2); ok {
		t.Errorf("cooldown-only entry not pruned at 4h00m")
	}
	// Reload with a clock before expiry to verify the expiry-only prune hit disk.
	beforeExpiry := clear2.Add(4*time.Hour - time.Second)
	dAfterPrune := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &beforeExpiry)
	if _, ok := dAfterPrune.Episode(k2); ok {
		t.Errorf("pruned cooldown-only entry reappeared after reload (prune did not persist)")
	}

	now = clear2.Add(4*time.Hour + time.Minute)
	dec = mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(k2, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != k2 {
		t.Errorf("at 4h01m fresh re-stick: dec=%+v; want candidate k2", dec)
	}

	// Memory-only detector writes nothing and does not remember cooldown across instances.
	mem := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	openMem := now
	mustEvaluate(t, mem, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	_ = mem.RecordOutcome(key, openMem, cccOutcomeAccepted)
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, mem, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, mem, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}})
	mem2 := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	dec = mustEvaluate(t, mem2, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if len(dec.Candidates) != 1 {
		t.Errorf("fresh memory-only detector suppressed candidate: %+v", dec)
	}
}

func TestCCCDetectorSelectionCapCursorFairnessAndDeferredStale(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "a")
	kB := cccTestKey("c1", "b")
	kC := cccTestKey("c1", "c")
	persistPath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))

	// Direct sortAndRotateCCCCandidates checks: unsorted tied slice sorts by key,
	// and cursor rotates only the tie group matching cursorAt.
	t0 := now
	t1 := now.Add(5 * time.Minute)
	t2 := now.Add(10 * time.Minute)
	unsorted := []cccAlertCandidate{
		{Key: kC, FirstUnhealthyAt: t0},
		{Key: kA, FirstUnhealthyAt: t0},
		{Key: kB, FirstUnhealthyAt: t0},
	}
	sortAndRotateCCCCandidates(unsorted, nil, time.Time{})
	if unsorted[0].Key != kA || unsorted[1].Key != kB || unsorted[2].Key != kC {
		t.Fatalf("unsorted tie sort = %v; want [a, b, c]", unsorted)
	}
	for _, groupTime := range []time.Time{t0, t2} {
		pair := []cccAlertCandidate{
			{Key: kA, FirstUnhealthyAt: groupTime},
			{Key: kC, FirstUnhealthyAt: groupTime},
		}
		sortAndRotateCCCCandidates(pair, &kB, t1)
		if pair[0].Key != kA || pair[1].Key != kC {
			t.Fatalf("group at %v rotated by cursor at %v: %v; want [a, c]", groupTime, t1, pair)
		}
	}
	mixed := []cccAlertCandidate{
		{Key: kA, FirstUnhealthyAt: t0},
		{Key: kB, FirstUnhealthyAt: t1},
		{Key: kC, FirstUnhealthyAt: t1},
	}
	sortAndRotateCCCCandidates(mixed, &kB, t1)
	if mixed[0].Key != kA || mixed[1].Key != kC || mixed[2].Key != kB {
		t.Fatalf("mixed group rotation = %v; want [a, c, b]", mixed)
	}

	// 2 tied candidates rotate with MaxAlertsPerPoll=1.
	dTwo := newTestCCCDetector(t, cccDetectorConfig{MaxAlertsPerPoll: 1}, &now)
	twoPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	dec := mustEvaluate(t, dTwo, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: twoPts}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kA {
		t.Fatalf("2-candidate poll 1 = %+v; want [a]", dec.Candidates)
	}
	now = now.Add(5 * time.Minute)
	twoPts = append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	dec = mustEvaluate(t, dTwo, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: twoPts}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kB {
		t.Fatalf("2-candidate poll 2 = %+v; want [b]", dec.Candidates)
	}

	// Single persistently retried candidate does not rewrite disk when cursor is unchanged.
	singlePath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))
	dSingle := newTestCCCDetector(t, cccDetectorConfig{PersistPath: singlePath}, &now)
	dec = mustEvaluate(t, dSingle, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
	singleCands := mustCandidates(t, dec, 1)
	_ = dSingle.RecordOutcome(kA, singleCands[0].FirstUnhealthyAt, cccOutcomeRetryLater)
	stat1, err := os.Stat(singlePath)
	if err != nil {
		t.Fatal(err)
	}
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, dSingle, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
	stat2, err := os.Stat(singlePath)
	if err != nil {
		t.Fatal(err)
	}
	if !os.SameFile(stat1, stat2) {
		t.Errorf("unchanged single-candidate cursor unnecessarily rewrote %s", singlePath)
	}

	// 1, 2, 3 candidates per poll (default cap 2).
	for _, n := range []int{1, 2, 3} {
		d := newTestCCCDetector(t, cccDetectorConfig{}, &now)
		var pts []cccPoint
		for i := range n {
			pts = append(pts, cccSustainedPoints(cccTestKey("c1", fmt.Sprintf("k-%d", i)), now)...)
		}
		dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
		wantSel := min(n, maxCCCAlertsPerPoll)
		wantDef := n - wantSel
		if len(dec.Candidates) != wantSel || len(dec.DeferredCap) != wantDef {
			t.Errorf("n=%d: selected=%d deferred=%d; want %d/%d", n, len(dec.Candidates), len(dec.DeferredCap), wantSel, wantDef)
		}
	}

	// Oldest FirstUnhealthyAt first (never starved when 2+ newer classes arrive every poll).
	oldBacked := true
	dStarve := newTestCCCDetector(t, cccDetectorConfig{
		IsBackedOff: func(k cccEpisodeKey, _ time.Time) bool { return oldBacked && k == kA },
	}, &now)
	oldAt := now
	pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	pts = append(pts, cccSustainedPoints(kC, now)...)
	dec = mustEvaluate(t, dStarve, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
	if len(dec.Candidates) != 2 || dec.Candidates[0].Key != kB || dec.Candidates[1].Key != kC {
		t.Fatalf("starvation poll 1 = %+v; want [b, c]", dec.Candidates)
	}
	_ = dStarve.RecordOutcome(kB, oldAt, cccOutcomeAccepted)
	_ = dStarve.RecordOutcome(kC, oldAt, cccOutcomeAccepted)

	// Lift backoff on kA; feed 2 brand-new stuck classes every poll for 5 polls.
	// kA (oldest FirstUnhealthyAt) must be selected on the very next poll (and
	// stays first while RetryLater) instead of being starved behind cursor=(c, oldAt).
	oldBacked = false
	for poll := range 5 {
		now = now.Add(5 * time.Minute)
		n1 := cccTestKey("c1", fmt.Sprintf("new-%d-1", poll))
		n2 := cccTestKey("c1", fmt.Sprintf("new-%d-2", poll))
		pollPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(n1, now)...)
		pollPts = append(pollPts, cccSustainedPoints(n2, now)...)
		dec = mustEvaluate(t, dStarve, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pollPts}})
		if len(dec.Candidates) != 2 || dec.Candidates[0].Key != kA {
			t.Fatalf("starvation poll %d: got %+v; want kA selected first", poll+2, dec.Candidates)
		}
		if poll == 4 {
			_ = dStarve.RecordOutcome(kA, oldAt, cccOutcomeAccepted)
		}
	}

	// Rotating cursor fairness across 4 polls (including restart persistence,
	// wrap-around, and 2 newer classes arriving every poll behind the tied group).
	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	tieAt := now
	wantPairs := [][2]cccEpisodeKey{
		{kA, kB},
		{kC, kA},
		{kB, kC},
		{kA, kB},
	}
	for pollIdx, want := range wantPairs {
		if pollIdx == 2 {
			d = newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
		}
		allPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		allPts = append(allPts, cccSustainedPoints(kC, now)...)
		if pollIdx > 0 {
			allPts = append(allPts, cccSustainedPoints(cccTestKey("c1", fmt.Sprintf("z-new-%d-1", pollIdx)), now)...)
			allPts = append(allPts, cccSustainedPoints(cccTestKey("c1", fmt.Sprintf("z-new-%d-2", pollIdx)), now)...)
		}
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: allPts}})
		cands := mustCandidates(t, dec, 2)
		if cands[0].Key != want[0] || cands[1].Key != want[1] {
			t.Fatalf("poll %d: got %+v; want [%v, %v]", pollIdx, cands, want[0], want[1])
		}
		_ = d.RecordOutcome(cands[0].Key, tieAt, cccOutcomeRetryLater)
		_ = d.RecordOutcome(cands[1].Key, tieAt, cccOutcomeRetryLater)
		now = now.Add(5 * time.Minute)
	}

	// Deferred candidate whose Pod clears before next poll:
	// stale at 4m01s -> does NOT fire; fresh at 4m00s -> fires.
	dDef := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	allPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	allPts = append(allPts, cccSustainedPoints(kC, now)...)
	dec = mustEvaluate(t, dDef, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: allPts}})
	defCands := mustCandidates(t, dec, 2)
	_ = dDef.RecordOutcome(defCands[0].Key, defCands[0].FirstUnhealthyAt, cccOutcomeAccepted)
	_ = dDef.RecordOutcome(defCands[1].Key, defCands[1].FirstUnhealthyAt, cccOutcomeAccepted)
	if !reflect.DeepEqual(dec.DeferredCap, []cccEpisodeKey{kC}) {
		t.Fatalf("DeferredCap = %v; want [c]", dec.DeferredCap)
	}

	now = now.Add(5 * time.Minute)
	stalePts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	stalePts = append(stalePts, cccSustainedPoints(kC, now.Add(-4*time.Minute-time.Second))...)
	dec = mustEvaluate(t, dDef, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: stalePts}})
	if len(dec.Candidates) != 0 {
		t.Fatalf("deferred candidate stale at 4m01s fired: %+v", dec.Candidates)
	}

	now = now.Add(5 * time.Minute)
	freshPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	freshPts = append(freshPts, cccSustainedPoints(kC, now.Add(-4*time.Minute))...)
	dec = mustEvaluate(t, dDef, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: freshPts}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kC {
		t.Fatalf("deferred candidate fresh at 4m00s = %+v; want [c]", dec.Candidates)
	}
}

func TestCCCDetectorEpisodeCap4096AndEvictionOrder(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	c2 := cccTestCluster("c2")
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)

	makeBatch := func(cluster cccClusterKey, start, count int) cccPollBatch {
		pts := make([]cccPoint, 0, count*cccFireWindowBuckets)
		for i := start; i < start+count; i++ {
			pts = append(pts, cccSustainedPoints(cccTestKey(cluster.Cluster, fmt.Sprintf("cls-%04d", i)), now)...)
		}
		return cccPollBatch{Clusters: []cccClusterKey{cluster}, Status: cccReadComplete, Points: pts}
	}

	cCap0 := cccTestCluster("cap-0")
	cCap1 := cccTestCluster("cap-1")
	cCap2 := cccTestCluster("cap-2")
	// 4095 (cap - 1).
	mustEvaluate(t, d, []cccPollBatch{makeBatch(cCap0, 0, 4095)})
	if got := d.Len(); got != 4095 {
		t.Fatalf("at 4095: len=%d; want 4095", got)
	}
	// 4096 (cap): none evicted.
	mustEvaluate(t, d, []cccPollBatch{makeBatch(cCap1, 4095, 1)})
	if got := d.Len(); got != 4096 {
		t.Fatalf("at 4096: len=%d; want 4096", got)
	}
	if _, ok := d.Episode(cccTestKey(cCap0.Cluster, "cls-0000")); !ok {
		t.Fatalf("at 4096: cls-0000 was evicted early")
	}
	// 4097 (cap + 1, unalerted): deterministic eviction of cls-0000.
	mustEvaluate(t, d, []cccPollBatch{makeBatch(cCap2, 4096, 1)})
	if got := d.Len(); got != 4096 {
		t.Fatalf("at 4097: len=%d; want 4096", got)
	}
	if _, ok := d.Episode(cccTestKey(cCap0.Cluster, "cls-0000")); ok {
		t.Errorf("at 4097: cls-0000 survived eviction")
	}
	if _, ok := d.Episode(cccTestKey(cCap2.Cluster, "cls-4096")); !ok {
		t.Errorf("at 4097: cls-4096 missing")
	}

	// Same-poll eviction of an unalerted newcomer (3 new at MaxEpisodes=2) does
	// not panic when building candidates.
	samePoll := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
	k1 := cccTestKey("c1", "a")
	k2 := cccTestKey("c1", "b")
	k3 := cccTestKey("c1", "c")
	pts3 := append(cccSustainedPoints(k1, now), cccSustainedPoints(k2, now)...)
	pts3 = append(pts3, cccSustainedPoints(k3, now)...)
	dec := mustEvaluate(t, samePoll, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts3}})
	if samePoll.Len() != 2 || len(dec.Candidates) != 2 {
		t.Fatalf("same-poll 3 unalerted at cap=2: len=%d candidates=%+v; want 2/2", samePoll.Len(), dec.Candidates)
	}

	// Existing alerted episode is NEVER evicted before healthy/absent clears of
	// a later-sorting key, and never re-inserted as a duplicate alert.
	t.Run("clears-before-insert-no-dup-alert", func(t *testing.T) {
		det := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
		kA := cccTestKey("c1", "a-new")
		kB := cccTestKey("c1", "b-stuck-alerted")
		kZ := cccTestKey("c1", "z-recovering-alerted")
		det.episodes[kB] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}
		det.episodes[kZ] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute), LastAlertAt: now.Add(-19 * time.Minute), HealthyTicks: 1}

		pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		pts = append(pts, cccHealthyPoints(kZ, now)...)
		dec := mustEvaluate(t, det, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
		if epB, ok := det.Episode(kB); !ok || epB.LastAlertAt.IsZero() {
			t.Fatalf("b-stuck-alerted lost alerted state: ep=%+v ok=%t", epB, ok)
		}
		if _, ok := det.Episode(kA); !ok {
			t.Fatalf("a-new was not inserted after z-recovering-alerted cleared")
		}
		if _, ok := det.Episode(kZ); ok {
			t.Fatalf("z-recovering-alerted (now cooldown-only) survived eviction")
		}
		if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kA {
			t.Fatalf("candidates = %+v; want only [a-new]", dec.Candidates)
		}
		if len(dec.DroppedCap) != 0 {
			t.Fatalf("unexpected DroppedCap = %v", dec.DroppedCap)
		}
	})

	// When the store is full of active alerted episodes (stuck or recovering),
	// newcomers are dropped and surfaced in DroppedCap instead of evicting any
	// alerted episode (zero duplicate alerts across polls).
	t.Run("full-of-alerted-drops-newcomer", func(t *testing.T) {
		det := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
		k0 := cccTestKey("c1", "cls-0")
		k1 := cccTestKey("c1", "cls-1")
		kNew := cccTestKey("c1", "a-newcomer")
		det.episodes[k0] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}
		det.episodes[k1] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute), LastAlertAt: now.Add(-19 * time.Minute), HealthyTicks: 1}

		pts := append(cccSustainedPoints(kNew, now), cccSustainedPoints(k0, now)...)
		// Send a stale sample for cls-1 so both cls-0 (active alerted, tier 4)
		// and cls-1 (recovering alerted, tier 3) stay active and protected.
		pts = append(pts, cccPoint{Key: k1, EndTime: now.Add(-5 * time.Minute), Value: 0})
		for poll := range 2 {
			dec := mustEvaluate(t, det, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
			if len(dec.Candidates) != 0 {
				t.Fatalf("poll %d: duplicate candidate emitted: %+v", poll, dec.Candidates)
			}
			if !reflect.DeepEqual(dec.DroppedCap, []cccEpisodeKey{kNew}) {
				t.Fatalf("poll %d: DroppedCap = %v; want [%v]", poll, dec.DroppedCap, kNew)
			}
			if ep0, ok := det.Episode(k0); !ok || ep0.LastAlertAt.IsZero() {
				t.Fatalf("poll %d: cls-0 lost alerted state: %+v", poll, ep0)
			}
			if ep1, ok := det.Episode(k1); !ok || ep1.LastAlertAt.IsZero() {
				t.Fatalf("poll %d: cls-1 (recovering alerted) lost alerted state: %+v", poll, ep1)
			}
		}
	})

	// Absent unalerted episode clearing frees its slot for a newcomer in Phase 3.
	t.Run("absent-unalerted-clear-frees-slot", func(t *testing.T) {
		det := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
		kAlert := cccTestKey("c1", "b-alert")
		kUnalert := cccTestKey("c1", "z-unalert")
		kNew := cccTestKey("c1", "a-new")
		det.episodes[kAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}
		det.episodes[kUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute), HealthyTicks: 1}
		pts := append(cccSustainedPoints(kNew, now), cccSustainedPoints(kAlert, now)...)
		dec := mustEvaluate(t, det, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
		if _, ok := det.Episode(kUnalert); ok {
			t.Errorf("z-unalert should have cleared and been deleted")
		}
		if _, ok := det.Episode(kNew); !ok {
			t.Errorf("a-new should have been admitted")
		}
		if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kNew {
			t.Errorf("candidates = %+v; want [a-new]", dec.Candidates)
		}
	})

	// 5-tier eviction order at MaxEpisodes = 5:
	// cooldown-only (0) < recovering unalerted (1) < active unalerted (2)
	// < recovering alerted (3, protected) < active alerted (4, protected).
	small := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 5}, &now)
	kCoolEarly := cccTestKey("c1", "z-cool-early")
	kRecUnalert := cccTestKey("c1", "z-rec-unalert")
	kUnalert := cccTestKey("c1", "z-unalert")
	kRecAlert := cccTestKey("c1", "a-rec-alert")
	kAlert := cccTestKey("c1", "a-alert")
	small.episodes[kCoolEarly] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	small.episodes[kRecUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute), HealthyTicks: 1}
	small.episodes[kUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute)}
	small.episodes[kRecAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-25 * time.Minute), LastAlertAt: now.Add(-24 * time.Minute), HealthyTicks: 1}
	small.episodes[kAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}

	// Updating existing entries at full cap preserves every single key.
	keepPts := append(cccSustainedPoints(kCoolEarly, now), cccSustainedPoints(kRecUnalert, now)...)
	keepPts = append(keepPts, cccSustainedPoints(kUnalert, now)...)
	keepPts = append(keepPts, cccSustainedPoints(kRecAlert, now)...)
	keepPts = append(keepPts, cccSustainedPoints(kAlert, now)...)
	mustEvaluate(t, small, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: keepPts}})
	if small.Len() != 5 {
		t.Fatalf("updating existing entries at cap changed len to %d; want 5", small.Len())
	}
	for _, k := range []cccEpisodeKey{kCoolEarly, kRecUnalert, kUnalert, kRecAlert, kAlert} {
		if _, ok := small.Episode(k); !ok {
			t.Errorf("existing key %v lost during in-place update at cap", k)
		}
	}

	// Reset exact 5-tier layout and add newcomers on separate clusters.
	small = newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 5}, &now)
	small.episodes[kCoolEarly] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	small.episodes[kRecUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute), HealthyTicks: 1}
	small.episodes[kUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute)}
	small.episodes[kRecAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-25 * time.Minute), LastAlertAt: now.Add(-24 * time.Minute), HealthyTicks: 1}
	small.episodes[kAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}

	wantEvicted := []cccEpisodeKey{kCoolEarly, kRecUnalert, kUnalert}
	for i, victim := range wantEvicted {
		cNew := cccTestCluster(fmt.Sprintf("c-new-%d", i))
		added := cccTestKey(cNew.Cluster, "added")
		mustEvaluate(t, small, []cccPollBatch{{Clusters: []cccClusterKey{cNew}, Status: cccReadComplete, Points: cccSustainedPoints(added, now)}})
		if _, ok := small.Episode(victim); ok {
			t.Errorf("step %d: expected %v evicted, still present", i, victim)
		}
		if _, ok := small.Episode(kRecAlert); !ok {
			t.Errorf("step %d: recovering alerted entry was evicted", i)
		}
		if _, ok := small.Episode(kAlert); !ok {
			t.Errorf("step %d: active alerted entry was evicted", i)
		}
	}

	// Expired cooldown is pruned before any live entry is evicted.
	pruneTest := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
	kExpired := cccTestKey("c1", "expired")
	kLive := cccTestKey("c1", "live")
	pruneTest.episodes[kExpired] = &cccEpisode{CooldownUntil: now} // now >= CooldownUntil -> expired
	pruneTest.episodes[kLive] = &cccEpisode{FirstUnhealthyAt: now.Add(-time.Hour), LastAlertAt: now.Add(-time.Hour)}
	kFresh := cccTestKey("c2", "fresh")
	mustEvaluate(t, pruneTest, []cccPollBatch{{Clusters: []cccClusterKey{c2}, Status: cccReadComplete, Points: cccSustainedPoints(kFresh, now)}})
	if _, ok := pruneTest.Episode(kLive); !ok {
		t.Errorf("live entry evicted instead of pruning expired cooldown")
	}
	if _, ok := pruneTest.Episode(kExpired); ok {
		t.Errorf("expired cooldown survived prune")
	}

	// Within cooldown-only tier, earliest CooldownUntil is evicted first; equal times tie-break by key.
	tie := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 2}, &now)
	kLater := cccTestKey("c1", "a-later")
	kSooner := cccTestKey("c1", "z-sooner")
	tie.episodes[kLater] = &cccEpisode{CooldownUntil: now.Add(2 * time.Hour)}
	tie.episodes[kSooner] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	mustEvaluate(t, tie, []cccPollBatch{{Clusters: []cccClusterKey{c2}, Status: cccReadComplete, Points: cccSustainedPoints(kFresh, now)}})
	if _, ok := tie.Episode(kSooner); ok {
		t.Errorf("sooner cooldown survived ahead of later cooldown")
	}

	// compareCCCEpisodeKey orders across project, location, cluster, entityName.
	ordered := []cccEpisodeKey{
		{Project: "a", Location: "z", Cluster: "z", EntityName: "z"},
		{Project: "b", Location: "a", Cluster: "z", EntityName: "z"},
		{Project: "b", Location: "b", Cluster: "a", EntityName: "z"},
		{Project: "b", Location: "b", Cluster: "b", EntityName: "a"},
		{Project: "b", Location: "b", Cluster: "b", EntityName: "b"},
	}
	for i := 0; i < len(ordered)-1; i++ {
		if compareCCCEpisodeKey(ordered[i], ordered[i+1]) >= 0 {
			t.Errorf("compareCCCEpisodeKey(%v, %v) >= 0; want < 0", ordered[i], ordered[i+1])
		}
		if compareCCCEpisodeKey(ordered[i+1], ordered[i]) <= 0 {
			t.Errorf("compareCCCEpisodeKey(%v, %v) <= 0; want > 0", ordered[i+1], ordered[i])
		}
	}
}

func TestCCCDetectorStateFileVersionsAndAtomicity(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()

	assertNoTmpFiles := func(t *testing.T, path string) {
		t.Helper()
		matches, err := filepath.Glob(filepath.Join(filepath.Dir(path), cccEpisodesTmpPattern))
		if err != nil {
			t.Fatalf("glob tmp files: %v", err)
		}
		if len(matches) != 0 {
			t.Errorf("leftover temp files: %v", matches)
		}
	}

	assertRewrittenEmpty := func(t *testing.T, path string) {
		t.Helper()
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read rewritten file %s: %v", path, err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatalf("stat %s: %v", path, err)
		}
		// Compare against literal 0o600 to verify the persisted file mode directly.
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Errorf("file mode = %o; want 600", perm)
		}
		assertNoTmpFiles(t, path)
		for _, forbidden := range []string{"utcDay", "utcDayCount", "alertSeq"} {
			if strings.Contains(string(raw), forbidden) {
				t.Errorf("state file contains dropped field %q:\n%s", forbidden, raw)
			}
		}
		var snap cccStateSnapshot
		if err := json.Unmarshal(raw, &snap); err != nil {
			t.Fatalf("unmarshal rewritten file: %v\n%s", err, raw)
		}
		if snap.SchemaVersion != cccSchemaVersion {
			t.Errorf("rewritten schemaVersion = %d; want %d", snap.SchemaVersion, cccSchemaVersion)
		}
		if snap.Episodes == nil || len(snap.Episodes) != 0 {
			t.Errorf("rewritten episodes = %#v; want empty non-nil slice", snap.Episodes)
		}
	}

	// Missing file starts empty and is written in version 1.
	t.Run("missing", func(t *testing.T) {
		p := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if d.Len() != 0 {
			t.Fatalf("len=%d; want 0", d.Len())
		}
		assertRewrittenEmpty(t, p)
	})

	// Pre-existing loose-mode .tmp file does not loosen ccc-episodes.json's mode.
	t.Run("preexisting-loose-tmp-ignored", func(t *testing.T) {
		dir := t.TempDir()
		p := filepath.Join(dir, cccEpisodesFilename)
		if err := os.WriteFile(p+".tmp", []byte("stale"), 0o644); err != nil {
			t.Fatal(err)
		}
		_ = newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		info, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Errorf("file mode = %o; want 600", perm)
		}
		assertNoTmpFiles(t, p)
	})

	// Non-ErrNotExist read error starts empty WITHOUT rewriting the file.
	t.Run("non-notexist-read-error-does-not-rewrite", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("root bypasses 0000 permissions")
		}
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		sentinel := []byte("do-not-overwrite-unreadable")
		if err := os.WriteFile(p, sentinel, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(p, 0o000); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(p, 0o600) })

		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if d.Len() != 0 {
			t.Fatalf("len=%d; want 0", d.Len())
		}
		if err := os.Chmod(p, 0o600); err != nil {
			t.Fatal(err)
		}
		got, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != string(sentinel) {
			t.Errorf("unreadable file was overwritten: got %q; want %q", got, sentinel)
		}
	})

	// Unknown versions (0, -1, 2, 99) start empty and rewrite.
	for _, ver := range []int{0, -1, 2, 99} {
		t.Run(fmt.Sprintf("unknown-version-%d", ver), func(t *testing.T) {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			seed := fmt.Sprintf(`{"schemaVersion":%d,"episodes":[{"key":{"project":"p","location":"l","cluster":"c","entityName":"e"},"episode":{"firstUnhealthyAt":"2026-01-01T00:00:00Z"}}]}`, ver)
			if err := os.WriteFile(p, []byte(seed), 0o600); err != nil {
				t.Fatal(err)
			}
			d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			if d.Len() != 0 {
				t.Fatalf("version %d: len=%d; want 0", ver, d.Len())
			}
			assertRewrittenEmpty(t, p)
		})
	}

	// Corrupt payloads start empty and rewrite.
	for _, payload := range []string{"{bad json", "[]", "null", `{"schemaVersion":1} trailing`} {
		t.Run("corrupt-"+payload, func(t *testing.T) {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			if err := os.WriteFile(p, []byte(payload), 0o600); err != nil {
				t.Fatal(err)
			}
			d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			if d.Len() != 0 {
				t.Fatalf("corrupt %q: len=%d; want 0", payload, d.Len())
			}
			assertRewrittenEmpty(t, p)
		})
	}

	// Valid version 1 file: sanitizes invalid/empty items, clamps negative ticks,
	// strips active fields from cooldown-only entries, normalizes all timestamps
	// to UTC, prunes expired cooldowns via cfg.Now before capping, ignores
	// invalid cursor, and trims by tier even when cooldown-only sorts after
	// active alerted entries.
	t.Run("current-version-sanitizes-prunes-and-caps", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		content := fmt.Sprintf(`{
  "schemaVersion": 1,
  "cursorKey": {"project": "p", "location": "", "cluster": "c", "entityName": "e"},
  "cursorAt": "2026-12-22T12:00:00+02:00",
  "episodes": [
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": ""}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z"}},
    {"key": {"project": "", "location": "l", "cluster": "c", "entityName": "no-proj"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z"}},
    {"key": {"project": "p", "location": "l", "cluster": "", "entityName": "no-cluster"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "empty"}, "episode": {}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "expired-cool"}, "episode": {"cooldownUntil": %q}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "a-alerted"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00+02:00", "lastAlertAt": "2026-12-22T12:05:00+02:00"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "b-neg"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z", "healthyTicks": -3}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "z-cool"}, "episode": {"lastAlertAt": "2026-12-22T11:00:00Z", "healthyTicks": 2, "cooldownUntil": "2026-12-22T16:00:00+02:00"}}
  ]
}`, now.Format(time.RFC3339))
		if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p, MaxEpisodes: 2}, &now)
		if d.cursorKey != nil {
			t.Errorf("invalid cursorKey was kept: %+v", d.cursorKey)
		}
		if d.Len() != 2 {
			t.Fatalf("len=%d; want 2 (capped)", d.Len())
		}
		// z-cool (tier 0, sorts AFTER a-alerted and b-neg) and expired-cool must be dropped;
		// a-alerted and b-neg survive.
		if _, ok := d.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "z-cool"}); ok {
			t.Errorf("later-sorting cooldown-only entry survived cap=2 over active entries")
		}
		if ep, ok := d.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "b-neg"}); !ok || ep.HealthyTicks != 0 {
			t.Errorf("b-neg entry = (%+v, %t); want healthyTicks=0", ep, ok)
		}
		alerted, ok := d.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "a-alerted"})
		if !ok || alerted.FirstUnhealthyAt.Location() != time.UTC || alerted.LastAlertAt.Location() != time.UTC {
			t.Errorf("a-alerted = (%+v, %t); want UTC timestamps", alerted, ok)
		}

		// Without capping, assert exact count (3 valid live entries) so invalid,
		// empty, and expired-cooldown items were all dropped.
		dAll := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p, MaxEpisodes: 10}, &now)
		if dAll.Len() != 3 {
			t.Fatalf("dAll len=%d; want 3", dAll.Len())
		}
		for _, dropped := range []cccEpisodeKey{
			{Project: "p", Location: "l", Cluster: "c", EntityName: ""},
			{Project: "", Location: "l", Cluster: "c", EntityName: "no-proj"},
			{Project: "p", Location: "l", Cluster: "", EntityName: "no-cluster"},
			{Project: "p", Location: "l", Cluster: "c", EntityName: "empty"},
			{Project: "p", Location: "l", Cluster: "c", EntityName: "expired-cool"},
		} {
			if _, ok := dAll.Episode(dropped); ok {
				t.Errorf("sanitized entry %+v was kept", dropped)
			}
		}
		cool, ok := dAll.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "z-cool"})
		if !ok || !cool.LastAlertAt.IsZero() || cool.HealthyTicks != 0 || cool.CooldownUntil.Location() != time.UTC {
			t.Errorf("z-cool entry = (%+v, %t); want stripped and UTC", cool, ok)
		}
	})

	// Valid cursor normalizes cursorAt to UTC; duplicate keys at MaxEpisodes=2
	// collapse without evicting the second distinct key; recovering alerted is
	// trimmed before active alerted when snapshot exceeds cap.
	t.Run("restore-cursor-utc-dups-and-alerted-tiers", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		content := `{
  "schemaVersion": 1,
  "cursorKey": {"project": "p", "location": "l", "cluster": "c", "entityName": "a"},
  "cursorAt": "2026-12-22T12:00:00+02:00",
  "episodes": [
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "a"}, "episode": {"firstUnhealthyAt": "2026-12-22T10:00:00Z", "lastAlertAt": "2026-12-22T10:01:00Z"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "a"}, "episode": {"firstUnhealthyAt": "2026-12-22T10:00:00Z", "lastAlertAt": "2026-12-22T10:02:00Z"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "b"}, "episode": {"firstUnhealthyAt": "2026-12-22T11:00:00Z", "lastAlertAt": "2026-12-22T11:01:00Z", "healthyTicks": 1}}
  ]
}`
		if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		d2 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p, MaxEpisodes: 2}, &now)
		if d2.cursorKey == nil || d2.cursorAt.Location() != time.UTC {
			t.Fatalf("cursor = (%+v, %v); want valid UTC", d2.cursorKey, d2.cursorAt)
		}
		if d2.Len() != 2 {
			t.Fatalf("duplicate keys at cap=2: len=%d; want 2", d2.Len())
		}
		// Even though a is older and has a lower key, b is recovering alerted
		// (tier 3) while a is active alerted (tier 4), so b must be trimmed first.
		d1 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p, MaxEpisodes: 1}, &now)
		if _, ok := d1.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "a"}); !ok {
			t.Errorf("active alerted a was evicted ahead of recovering alerted b")
		}
	})

	// Invalid cursor keys with empty project or cluster are ignored.
	for _, cursorJSON := range []string{
		`{"project": "", "location": "l", "cluster": "c", "entityName": "e"}`,
		`{"project": "p", "location": "l", "cluster": "", "entityName": "e"}`,
	} {
		t.Run("invalid-cursor-"+cursorJSON, func(t *testing.T) {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			if err := os.WriteFile(p, []byte(`{"schemaVersion":1,"cursorKey":`+cursorJSON+`,"episodes":[]}`), 0o600); err != nil {
				t.Fatal(err)
			}
			d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			if d.cursorKey != nil {
				t.Errorf("invalid cursor %s was kept: %+v", cursorJSON, d.cursorKey)
			}
		})
	}

	// Persist error when parent directory does not exist returns error but keeps state in memory.
	t.Run("persist-write-error", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), "no-such-dir", cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		c1 := cccTestCluster("c1")
		k := cccTestKey("c1", "gpu-l4")
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(k, now)}}); err == nil {
			t.Fatalf("expected persist error for missing parent dir, got nil")
		}
		if d.Len() != 1 {
			t.Errorf("in-memory state lost after persist error: len=%d; want 1", d.Len())
		}
	})

	// Rename failure cleans up the temp file.
	t.Run("persist-rename-error-cleans-tmp", func(t *testing.T) {
		dirPath := filepath.Join(t.TempDir(), cccEpisodesFilename)
		if err := os.Mkdir(dirPath, 0o700); err != nil {
			t.Fatal(err)
		}
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: dirPath}, &now)
		if err := d.Persist(); err == nil {
			t.Fatalf("expected rename error onto directory, got nil")
		}
		assertNoTmpFiles(t, dirPath)
	})
}

func assertCCCDiskMatchesMemory(t *testing.T, d *cccDetector, path string, now time.Time) {
	t.Helper()
	d.mu.Lock()
	stateGen := d.stateGen
	persistedGen := d.persistedGen
	wantEpisodes := make(map[cccEpisodeKey]cccEpisode, len(d.episodes))
	for k, ep := range d.episodes {
		wantEpisodes[k] = *ep
	}
	var wantCursor *cccEpisodeKey
	if d.cursorKey != nil {
		k := *d.cursorKey
		wantCursor = &k
	}
	wantCursorAt := d.cursorAt
	d.mu.Unlock()

	if stateGen != persistedGen {
		t.Fatalf("stateGen=%d != persistedGen=%d after concurrent operations", stateGen, persistedGen)
	}
	reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: path}, &now)
	if reloaded.Len() != len(wantEpisodes) {
		t.Fatalf("reloaded len=%d; want %d", reloaded.Len(), len(wantEpisodes))
	}
	for k, wantEp := range wantEpisodes {
		gotEp, ok := reloaded.Episode(k)
		if !ok || !gotEp.FirstUnhealthyAt.Equal(wantEp.FirstUnhealthyAt) ||
			!gotEp.LastAlertAt.Equal(wantEp.LastAlertAt) ||
			gotEp.HealthyTicks != wantEp.HealthyTicks ||
			!gotEp.CooldownUntil.Equal(wantEp.CooldownUntil) {
			t.Fatalf("reloaded episode %v = (%+v, %t); want %+v", k, gotEp, ok, wantEp)
		}
	}
	if (reloaded.cursorKey == nil) != (wantCursor == nil) ||
		(wantCursor != nil && *reloaded.cursorKey != *wantCursor) ||
		!reloaded.cursorAt.Equal(wantCursorAt) {
		t.Fatalf("reloaded cursor = (%+v, %v); want (%+v, %v)", reloaded.cursorKey, reloaded.cursorAt, wantCursor, wantCursorAt)
	}
}

func TestCCCPersistSerializesAndSnapshotsUnderPersistMu(t *testing.T) {
	p := filepath.Join(t.TempDir(), cccEpisodesFilename)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "a")
	kB := cccTestKey("c1", "b")
	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
	pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})

	// Hold persistMu while a concurrent RecordOutcome(kA) stamps kA and queues
	// on Persist(); mutate kB under d.mu before releasing persistMu. Because
	// Persist snapshots inside persistMu, the disk snapshot must include both
	// kA and kB.
	d.persistMu.Lock()
	done := make(chan error, 1)
	go func() {
		done <- d.RecordOutcome(kA, now, cccOutcomeAccepted)
	}()
	deadline := time.Now().Add(30 * time.Second)
	for {
		if ep, ok := d.Episode(kA); ok && !ep.LastAlertAt.IsZero() {
			break
		}
		if time.Now().After(deadline) {
			d.persistMu.Unlock()
			t.Fatal("timed out waiting for RecordOutcome(kA) to stamp LastAlertAt")
		}
		time.Sleep(time.Millisecond)
	}
	time.Sleep(25 * time.Millisecond)

	alertB := now.Add(time.Second)
	d.mu.Lock()
	d.episodes[kB].LastAlertAt = alertB
	d.stateGen++
	d.mu.Unlock()
	d.persistMu.Unlock()

	if err := <-done; err != nil {
		t.Fatalf("RecordOutcome(kA) error: %v", err)
	}
	reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
	if epA, ok := reloaded.Episode(kA); !ok || epA.LastAlertAt.IsZero() {
		t.Fatalf("reloaded kA = (%+v, %t); want LastAlertAt persisted", epA, ok)
	}
	if epB, ok := reloaded.Episode(kB); !ok || !epB.LastAlertAt.Equal(alertB) {
		t.Fatalf("reloaded kB = (%+v, %t); want LastAlertAt=%v persisted", epB, ok, alertB)
	}
}

func TestCCCDetectorConcurrentAccess(t *testing.T) {
	t.Run("plain", func(t *testing.T) {
		p := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))
		now := time.Unix(1_700_000_000, 0).UTC()
		var clockMu sync.Mutex
		d := newCCCDetector(cccDetectorConfig{
			PersistPath: p,
			Now: func() time.Time {
				clockMu.Lock()
				defer clockMu.Unlock()
				return now
			},
		})
		var wg sync.WaitGroup
		errCh := make(chan error, 128)
		for g := range 4 {
			wg.Add(1)
			go func(id int) {
				defer wg.Done()
				c := cccTestCluster(fmt.Sprintf("c-%d", id))
				key := cccTestKey(c.Cluster, "cls")
				for range 10 {
					clockMu.Lock()
					ts := now
					clockMu.Unlock()
					dec, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c}, Status: cccReadComplete, Points: cccSustainedPoints(key, ts)}})
					if err != nil {
						errCh <- err
						return
					}
					for _, cand := range dec.Candidates {
						if err := d.RecordOutcome(cand.Key, cand.FirstUnhealthyAt, cccOutcomeAccepted); err != nil {
							errCh <- err
							return
						}
					}
					_ = d.Len()
					_, _ = d.Episode(key)
				}
			}(g)
		}
		wg.Wait()
		close(errCh)
		for err := range errCh {
			t.Fatalf("concurrent error: %v", err)
		}
		if d.Len() != 4 {
			t.Errorf("len=%d after concurrent updates; want 4", d.Len())
		}
		assertCCCDiskMatchesMemory(t, d, p, now)
	})

	// Overlapping in-flight Persist and a concurrent Evaluate whose IsBackedOff
	// callback suppresses selection: persistedGen must record only the
	// snapshot's captured gen, never the newer d.stateGen, so the backed-off
	// Evaluate still persists its newly inserted episode.
	t.Run("backed-off-overlap-persists-every-gen", func(t *testing.T) {
		now := time.Unix(1_700_000_000, 0).UTC()
		for round := range 40 {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			cA := cccTestCluster("c-a")
			cB := cccTestCluster("c-b")
			kA := cccTestKey("c-a", fmt.Sprintf("cls-a-%d", round))
			kB := cccTestKey("c-b", fmt.Sprintf("cls-b-%d", round))

			var stopA atomic.Bool
			aDone := make(chan struct{})
			aStarted := make(chan struct{})
			var d *cccDetector
			d = newCCCDetector(cccDetectorConfig{
				PersistPath: p,
				Now:         func() time.Time { return now },
				IsBackedOff: func(k cccEpisodeKey, _ time.Time) bool {
					if k == kB {
						// Stop writer A from starting any new Persist after kB
						// was inserted and wait for its already-in-flight
						// Persist to complete before Evaluate checks dirty gen.
						stopA.Store(true)
						<-aDone
						return true
					}
					return false
				},
			})
			mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{cA}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})

			errCh := make(chan error, 1)
			go func() {
				defer close(aDone)
				close(aStarted)
				for !stopA.Load() {
					if err := d.Persist(); err != nil {
						errCh <- err
						return
					}
				}
			}()
			<-aStarted
			// Yield briefly so writer A enters Persist's disk I/O window before kB mutates stateGen.
			time.Sleep(time.Duration(round%4) * 100 * time.Microsecond)

			_, evalErr := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{cB}, Status: cccReadComplete, Points: cccSustainedPoints(kB, now)}})
			stopA.Store(true)
			<-aDone
			if evalErr != nil {
				t.Fatalf("round %d Evaluate(kB): %v", round, evalErr)
			}
			close(errCh)
			for err := range errCh {
				t.Fatalf("round %d concurrent Persist error: %v", round, err)
			}
			assertCCCDiskMatchesMemory(t, d, p, now)
		}
	})
}

func TestCCCDetectorOrderingPersistenceAndBackoffEdges(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "a")
	kB := cccTestKey("c1", "b")
	kC := cccTestKey("c1", "c")

	// Strictly older key sorting alphabetically AFTER newer keys wins.
	t.Run("oldest-first-beats-key-order", func(t *testing.T) {
		kZ := cccTestKey("c1", "z-oldest")
		d := newTestCCCDetector(t, cccDetectorConfig{}, &now)
		d.episodes[kZ] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute)}
		pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		pts = append(pts, cccSustainedPoints(kZ, now)...)
		dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
		if len(dec.Candidates) != 2 || dec.Candidates[0].Key != kZ || dec.Candidates[1].Key != kA {
			t.Fatalf("got %+v; want [z-oldest, a]", dec.Candidates)
		}
	})

	// Cursor-only state change persists immediately (with and without IsBackedOff).
	for _, withBackoff := range []bool{false, true} {
		t.Run(fmt.Sprintf("cursor-only-persists-backoff-%t", withBackoff), func(t *testing.T) {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			cfg := cccDetectorConfig{PersistPath: p}
			if withBackoff {
				cfg.IsBackedOff = func(cccEpisodeKey, time.Time) bool { return false }
			}
			d := newTestCCCDetector(t, cfg, &now)
			for _, k := range []cccEpisodeKey{kA, kB, kC} {
				d.episodes[k] = &cccEpisode{FirstUnhealthyAt: now}
			}
			if err := d.Persist(); err != nil {
				t.Fatal(err)
			}
			pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
			pts = append(pts, cccSustainedPoints(kC, now)...)
			mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
			reloaded := newTestCCCDetector(t, cfg, &now)
			if reloaded.cursorKey == nil || *reloaded.cursorKey != kB {
				t.Fatalf("cursorKey after reload = %+v; want %v", reloaded.cursorKey, kB)
			}
		})
	}

	// Updating only cursorAt (same cursorKey) marks state changed and persists.
	t.Run("cursorAt-only-update-persists", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		t0 := now.Add(-10 * time.Minute)
		t1 := now.Add(-5 * time.Minute)
		kCopy := kA
		d.cursorKey = &kCopy
		d.cursorAt = t0
		d.episodes[kA] = &cccEpisode{FirstUnhealthyAt: t1}
		if err := d.Persist(); err != nil {
			t.Fatal(err)
		}
		before, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
		after, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if os.SameFile(before, after) {
			t.Fatalf("cursorAt-only update did not rewrite %s", p)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if !reloaded.cursorAt.Equal(t1) {
			t.Fatalf("reloaded cursorAt = %v; want %v", reloaded.cursorAt, t1)
		}
	})

	// Explicit-zero healthy tick and clear persist immediately without extra writes.
	t.Run("explicit-zero-healthy-persists-immediately", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		clockNow := now
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &clockNow)
		d.episodes[kA] = &cccEpisode{FirstUnhealthyAt: clockNow.Add(-time.Hour), LastAlertAt: clockNow.Add(-59 * time.Minute)}
		if err := d.Persist(); err != nil {
			t.Fatal(err)
		}
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kA, clockNow)}})
		r1 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &clockNow)
		if ep, ok := r1.Episode(kA); !ok || ep.HealthyTicks != 1 {
			t.Fatalf("after healthy tick 1 reload: ep=%+v ok=%t; want ticks=1", ep, ok)
		}
		clockNow = clockNow.Add(5 * time.Minute)
		mustEvaluate(t, r1, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kA, clockNow)}})
		r2 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &clockNow)
		wantCooldown := clockNow.Add(cccRecoveryCooldown)
		if ep, ok := r2.Episode(kA); !ok || ep.active() || !ep.CooldownUntil.Equal(wantCooldown) {
			t.Fatalf("after healthy clear reload: ep=%+v ok=%t; want cooldown-only until %v", ep, ok, wantCooldown)
		}
	})

	// HealthyTicks reset on Sustained and PendingShort persists immediately.
	for _, tc := range []struct {
		name string
		pts  []cccPoint
	}{
		{name: "sustained-reset-persists", pts: cccSustainedPoints(kA, now)},
		{name: "pending-short-reset-persists", pts: []cccPoint{{Key: kA, EndTime: now, Value: 1}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := filepath.Join(t.TempDir(), cccEpisodesFilename)
			d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			d.episodes[kA] = &cccEpisode{FirstUnhealthyAt: now.Add(-time.Hour), LastAlertAt: now.Add(-59 * time.Minute), HealthyTicks: 1}
			if err := d.Persist(); err != nil {
				t.Fatal(err)
			}
			mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: tc.pts}})
			reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			if ep, ok := reloaded.Episode(kA); !ok || ep.HealthyTicks != 0 {
				t.Fatalf("after %s reload: ep=%+v ok=%t; want ticks=0", tc.name, ep, ok)
			}
		})
	}

	// Phase 3 insert persists even when IsBackedOff suppresses selection (no cursor change).
	t.Run("phase3-insert-persists-when-backed-off", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{
			PersistPath: p,
			IsBackedOff: func(cccEpisodeKey, time.Time) bool { return true },
		}, &now)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if ep, ok := reloaded.Episode(kA); !ok || !ep.active() {
			t.Fatalf("backed-off Phase 3 insert not persisted: ep=%+v ok=%t", ep, ok)
		}
	})

	// Remaining IsBackedOff post-unlock re-check clauses.
	for _, tc := range []struct {
		name   string
		mutate func(d *cccDetector, k cccEpisodeKey)
	}{
		{name: "deleted", mutate: func(d *cccDetector, k cccEpisodeKey) { delete(d.episodes, k) }},
		{name: "deactivated", mutate: func(d *cccDetector, k cccEpisodeKey) { d.episodes[k].FirstUnhealthyAt = time.Time{} }},
		{name: "cooldown-set", mutate: func(d *cccDetector, k cccEpisodeKey) { d.episodes[k].CooldownUntil = now.Add(time.Hour) }},
		{name: "replaced-episode", mutate: func(d *cccDetector, k cccEpisodeKey) { d.episodes[k].FirstUnhealthyAt = now.Add(-time.Minute) }},
	} {
		t.Run("backoff-recheck-"+tc.name, func(t *testing.T) {
			var d *cccDetector
			d = newTestCCCDetector(t, cccDetectorConfig{
				IsBackedOff: func(k cccEpisodeKey, _ time.Time) bool {
					d.mu.Lock()
					tc.mutate(d, k)
					d.mu.Unlock()
					return false
				},
			}, &now)
			dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
			if len(dec.Candidates) != 0 {
				t.Fatalf("candidate emitted after concurrent %s: %+v", tc.name, dec.Candidates)
			}
		})
	}

	// Restore preserves last entry among interleaved duplicate keys (SortStableFunc).
	t.Run("restore-stable-on-many-duplicates", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		items := make([]cccStateSnapshotItem, 0, 24)
		for i := range 24 {
			k := kA
			if i%2 == 1 {
				k = kB
			}
			items = append(items, cccStateSnapshotItem{
				Key:     k,
				Episode: cccEpisode{FirstUnhealthyAt: now.Add(-time.Hour), LastAlertAt: now.Add(time.Duration(i) * time.Second)},
			})
		}
		raw, err := json.Marshal(cccStateSnapshot{SchemaVersion: cccSchemaVersion, Episodes: items})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, raw, 0o600); err != nil {
			t.Fatal(err)
		}
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if epA, _ := d.Episode(kA); !epA.LastAlertAt.Equal(now.Add(22 * time.Second)) {
			t.Errorf("kA LastAlertAt = %v; want +22s", epA.LastAlertAt)
		}
		if epB, _ := d.Episode(kB); !epB.LastAlertAt.Equal(now.Add(23 * time.Second)) {
			t.Errorf("kB LastAlertAt = %v; want +23s", epB.LastAlertAt)
		}
	})
}

func TestCCCPersistRecoveryAfterTransientFailure(t *testing.T) {
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "a")
	kB := cccTestKey("c1", "b")

	breakDir := func(t *testing.T, sub, backup string) {
		t.Helper()
		if err := os.Rename(sub, backup); err != nil {
			t.Fatalf("break persist dir: %v", err)
		}
	}
	restoreDir := func(t *testing.T, sub, backup string) {
		t.Helper()
		if err := os.Rename(backup, sub); err != nil {
			t.Fatalf("restore persist dir: %v", err)
		}
	}

	// (a) Poll 1 inserts sustained A and Persist fails; Poll 2 (unchanged A)
	// still retries Persist (error while broken, then succeeds once fixed and
	// preserves original FirstUnhealthyAt; steady-state Poll 4 does not rewrite).
	t.Run("evaluate-unchanged-retries-after-insert-failure", func(t *testing.T) {
		base := t.TempDir()
		sub := filepath.Join(base, "state")
		backup := filepath.Join(base, "state.bak")
		if err := os.MkdirAll(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		p := filepath.Join(sub, cccEpisodesFilename)
		now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
		t0 := now
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)

		breakDir(t, sub, backup)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}}); err == nil {
			t.Fatal("poll 1: expected persist error while dir missing")
		}
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}}); err == nil {
			t.Fatal("poll 2 (unchanged): expected persist retry error while dir still missing")
		}

		restoreDir(t, sub, backup)
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}}); err != nil {
			t.Fatalf("poll 3 (unchanged after restore): unexpected error: %v", err)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if ep, ok := reloaded.Episode(kA); !ok || !ep.FirstUnhealthyAt.Equal(t0) {
			t.Fatalf("reloaded episode = (%+v, %t); want FirstUnhealthyAt=%v", ep, ok, t0)
		}

		statBefore, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}}); err != nil {
			t.Fatalf("poll 4 (clean unchanged): %v", err)
		}
		statAfter, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if !os.SameFile(statBefore, statAfter) {
			t.Fatalf("clean unchanged poll 4 unnecessarily rewrote %s", p)
		}
	})

	// (b) RecordOutcome(Accepted) stamps LastAlertAt in memory while Persist
	// fails: both retrying RecordOutcome(Accepted) AND an unchanged steady-state
	// Evaluate poll retry Persist and durably write LastAlertAt once fixed.
	for _, recoveryPath := range []string{"retry-record-outcome", "retry-via-evaluate"} {
		t.Run("record-outcome-failure-"+recoveryPath, func(t *testing.T) {
			base := t.TempDir()
			sub := filepath.Join(base, "state")
			backup := filepath.Join(base, "state.bak")
			if err := os.MkdirAll(sub, 0o700); err != nil {
				t.Fatal(err)
			}
			p := filepath.Join(sub, cccEpisodesFilename)
			now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
			t0 := now
			d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})

			breakDir(t, sub, backup)
			alertAt := now.Add(time.Minute)
			now = alertAt
			if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err == nil {
				t.Fatal("first RecordOutcome(Accepted): expected persist error")
			}
			if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err == nil {
				t.Fatal("second RecordOutcome(Accepted) while broken: expected persist retry error, got nil")
			}

			restoreDir(t, sub, backup)
			if recoveryPath == "retry-record-outcome" {
				if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err != nil {
					t.Fatalf("retry RecordOutcome(Accepted) after restore: %v", err)
				}
			} else {
				now = now.Add(5 * time.Minute)
				if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}}); err != nil {
					t.Fatalf("steady-state Evaluate after restore: %v", err)
				}
			}

			reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
			if ep, ok := reloaded.Episode(kA); !ok || !ep.LastAlertAt.Equal(alertAt) {
				t.Fatalf("reloaded episode = (%+v, %t); want LastAlertAt=%v", ep, ok, alertAt)
			}

			// Clean idempotent RecordOutcome after recovery must not rewrite disk.
			statBefore, err := os.Stat(p)
			if err != nil {
				t.Fatal(err)
			}
			if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err != nil {
				t.Fatalf("clean idempotent RecordOutcome: %v", err)
			}
			statAfter, err := os.Stat(p)
			if err != nil {
				t.Fatal(err)
			}
			if !os.SameFile(statBefore, statAfter) {
				t.Fatalf("clean idempotent RecordOutcome unnecessarily rewrote %s", p)
			}
		})
	}

	// (c) Alerted episode clears and sets 4h CooldownUntil while Persist fails;
	// a later unchanged healthy poll still retries Persist and writes CooldownUntil.
	t.Run("cooldown-clear-failure-retried-on-unchanged-poll", func(t *testing.T) {
		base := t.TempDir()
		sub := filepath.Join(base, "state")
		backup := filepath.Join(base, "state.bak")
		if err := os.MkdirAll(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		p := filepath.Join(sub, cccEpisodesFilename)
		now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
		t0 := now
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
		if err := d.RecordOutcome(kA, t0, cccOutcomeAccepted); err != nil {
			t.Fatal(err)
		}
		now = now.Add(5 * time.Minute)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kA, now)}})

		breakDir(t, sub, backup)
		now = now.Add(5 * time.Minute)
		clearAt := now
		dec, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(kA, now)}})
		if err == nil {
			t.Fatal("clear poll: expected persist error while dir missing")
		}
		if !reflect.DeepEqual(dec.Cleared, []cccEpisodeKey{kA}) {
			t.Fatalf("Cleared = %v; want [%v]", dec.Cleared, kA)
		}

		// Next healthy poll has no state changes on cooldown-only kA, yet must still retry Persist.
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}}); err == nil {
			t.Fatal("post-clear unchanged poll while broken: expected persist error")
		}

		restoreDir(t, sub, backup)
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}}); err != nil {
			t.Fatalf("post-clear unchanged poll after restore: %v", err)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		wantCooldown := clearAt.Add(cccRecoveryCooldown)
		if ep, ok := reloaded.Episode(kA); !ok || ep.active() || !ep.CooldownUntil.Equal(wantCooldown) {
			t.Fatalf("reloaded cooldown episode = (%+v, %t); want CooldownUntil=%v", ep, ok, wantCooldown)
		}

		statBefore, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		now = now.Add(5 * time.Minute)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete}}); err != nil {
			t.Fatalf("clean unchanged post-cooldown poll: %v", err)
		}
		statAfter, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if !os.SameFile(statBefore, statAfter) {
			t.Fatalf("clean unchanged post-cooldown poll unnecessarily rewrote %s", p)
		}
	})

	// (d) Backed-off poll with zero eligible candidates still retries a prior dirty Persist,
	// and a cursor-only update under IsBackedOff persists cleanly.
	t.Run("backed-off-branch-persistence", func(t *testing.T) {
		base := t.TempDir()
		sub := filepath.Join(base, "state")
		backup := filepath.Join(base, "state.bak")
		if err := os.MkdirAll(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		p := filepath.Join(sub, cccEpisodesFilename)
		now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
		backedOff := true
		d := newTestCCCDetector(t, cccDetectorConfig{
			PersistPath:      p,
			MaxAlertsPerPoll: 1,
			IsBackedOff:      func(cccEpisodeKey, time.Time) bool { return backedOff },
		}, &now)

		breakDir(t, sub, backup)
		pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}}); err == nil {
			t.Fatal("backed-off poll 1: expected persist error")
		}
		restoreDir(t, sub, backup)
		now = now.Add(5 * time.Minute)
		pts = append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}}); err != nil {
			t.Fatalf("backed-off poll 2 after restore: %v", err)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if _, ok := reloaded.Episode(kA); !ok {
			t.Fatal("backed-off poll 2 did not persist previously dirty episode")
		}

		// Now flip IsBackedOff to false while kA and kB are already persisted:
		// cursor advances from nil -> kA with no episode change and must persist.
		backedOff = false
		now = now.Add(5 * time.Minute)
		pts = append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		if _, err := d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}}); err != nil {
			t.Fatalf("cursor-only poll under IsBackedOff: %v", err)
		}
		reloaded2 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if reloaded2.cursorKey == nil || *reloaded2.cursorKey != kA {
			t.Fatalf("reloaded cursorKey = %+v; want %v", reloaded2.cursorKey, kA)
		}
	})

	// (e) Failed startup rewriteEmpty on corrupt JSON leaves stateGen dirty so
	// the next Evaluate poll rewrites v1 empty state once the dir is writable.
	t.Run("startup-corrupt-rewrite-failure-retried-on-next-poll", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("chmod 0500 does not block root")
		}
		sub := filepath.Join(t.TempDir(), "ro")
		if err := os.MkdirAll(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		p := filepath.Join(sub, cccEpisodesFilename)
		if err := os.WriteFile(p, []byte("{corrupt"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(sub, 0o500); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(sub, 0o700) })

		now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)

		if _, err := d.Evaluate(nil); err == nil {
			t.Fatal("expected persist error retrying failed startup rewrite")
		}
		if err := os.Chmod(sub, 0o700); err != nil {
			t.Fatal(err)
		}
		if _, err := d.Evaluate(nil); err != nil {
			t.Fatalf("unchanged poll after chmod 0700: %v", err)
		}
		raw, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		var snap cccStateSnapshot
		if err := json.Unmarshal(raw, &snap); err != nil || snap.SchemaVersion != cccSchemaVersion {
			t.Fatalf("rewritten file invalid: err=%v snap=%+v raw=%s", err, snap, raw)
		}
	})
}

func TestCCCDetectorDropActiveMatching(t *testing.T) {
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	c1 := cccTestCluster("c1")
	c2 := cccTestCluster("c2")
	kA := cccTestKey("c1", "cls-a")
	kB := cccTestKey("c1", "cls-b")
	kOther := cccTestKey("c2", "cls-a")

	t.Run("drops-active-alerted-without-clear-or-cooldown-and-persists", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)

		// Open and mark kA alerted (simulating live alerting) alongside unalerted kB and kOther.
		pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		dec := mustEvaluate(t, d, []cccPollBatch{
			{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts},
			{Clusters: []cccClusterKey{c2}, Status: cccReadComplete, Points: cccSustainedPoints(kOther, now)},
		})
		if len(dec.Candidates) != 2 {
			t.Fatalf("seed candidates = %+v, want 2", dec.Candidates)
		}
		if err := d.RecordOutcome(kA, now, cccOutcomeAccepted); err != nil {
			t.Fatalf("RecordOutcome(kA): %v", err)
		}

		// Drop only kA on c1.
		dropped := d.DropActiveMatching(func(key cccEpisodeKey) bool {
			return key == kA
		})
		if dropped != 1 {
			t.Fatalf("DropActiveMatching = %d, want 1", dropped)
		}
		if ep, ok := d.Episode(kA); ok {
			t.Fatalf("kA should be removed without cooldown, got %+v", ep)
		}
		if ep, ok := d.Episode(kB); !ok || !ep.active() {
			t.Fatalf("unmatched kB should remain active, got ok=%v ep=%+v", ok, ep)
		}
		if ep, ok := d.Episode(kOther); !ok || !ep.active() {
			t.Fatalf("unmatched kOther should remain active, got ok=%v ep=%+v", ok, ep)
		}

		// Subsequent Evaluate emits NO Cleared for kA and persists the drop to disk.
		now = now.Add(5 * time.Minute)
		dec2 := mustEvaluate(t, d, []cccPollBatch{
			{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kB, now)},
			{Clusters: []cccClusterKey{c2}, Status: cccReadComplete, Points: cccSustainedPoints(kOther, now)},
		})
		if len(dec2.Cleared) != 0 {
			t.Fatalf("Evaluate after DropActiveMatching emitted Cleared = %+v, want empty", dec2.Cleared)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if ep, ok := reloaded.Episode(kA); ok {
			t.Fatalf("reloaded kA still present after drop persist: %+v", ep)
		}

		// Because no 4h cooldown was started on kA, a later sustained poll
		// immediately re-opens and selects kA without SuppressedCooldown.
		now = now.Add(5 * time.Minute)
		dec3 := mustEvaluate(t, d, []cccPollBatch{
			{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)},
		})
		if len(dec3.SuppressedCooldown) != 0 {
			t.Fatalf("kA unexpectedly suppressed by cooldown: %+v", dec3.SuppressedCooldown)
		}
		foundA := false
		for _, c := range dec3.Candidates {
			if c.Key == kA {
				foundA = true
			}
		}
		if !foundA {
			t.Fatalf("kA not re-selected after drop (got candidates %+v)", dec3.Candidates)
		}
	})

	t.Run("preserves-existing-cooldown-and-ignores-inactive-or-nil-match", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		coolUntil := now.Add(2 * time.Hour)
		d.episodes[kA] = &cccEpisode{
			FirstUnhealthyAt: now.Add(-10 * time.Minute),
			LastAlertAt:      now.Add(-5 * time.Minute),
			HealthyTicks:     1,
			CooldownUntil:    coolUntil,
		}
		d.episodes[kB] = &cccEpisode{CooldownUntil: coolUntil}
		if err := d.Persist(); err != nil {
			t.Fatal(err)
		}
		beforeStat, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}

		// nil matcher and non-matching / cooldown-only matcher return 0 and do not dirty state.
		if got := d.DropActiveMatching(nil); got != 0 {
			t.Fatalf("nil matcher dropped %d, want 0", got)
		}
		if got := d.DropActiveMatching(func(key cccEpisodeKey) bool { return key == kB }); got != 0 {
			t.Fatalf("cooldown-only matcher dropped %d, want 0", got)
		}
		mustEvaluate(t, d, nil)
		afterNoopStat, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if !os.SameFile(beforeStat, afterNoopStat) {
			t.Fatalf("no-op DropActiveMatching + Evaluate(nil) unexpectedly rewrote state file")
		}

		// Dropping active kA with pre-existing cooldown clears active fields but keeps CooldownUntil.
		if got := d.DropActiveMatching(func(key cccEpisodeKey) bool { return key == kA }); got != 1 {
			t.Fatalf("DropActiveMatching(kA) = %d, want 1", got)
		}
		ep, ok := d.Episode(kA)
		if !ok || ep.active() || !ep.LastAlertAt.IsZero() || !ep.CooldownUntil.Equal(coolUntil) || ep.HealthyTicks != 0 {
			t.Fatalf("kA after drop = ok:%v %+v, want inactive with cleared LastAlertAt/HealthyTicks and CooldownUntil=%v", ok, ep, coolUntil)
		}
		mustEvaluate(t, d, nil)
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		rep, ok := reloaded.Episode(kA)
		if !ok || rep.active() || !rep.CooldownUntil.Equal(coolUntil) {
			t.Fatalf("reloaded kA = ok:%v %+v, want inactive with CooldownUntil=%v", ok, rep, coolUntil)
		}
	})

	t.Run("failed-persist-after-drop-retries-on-next-evaluate", func(t *testing.T) {
		stateDir := filepath.Join(t.TempDir(), "state")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		p := filepath.Join(stateDir, cccEpisodesFilename)
		d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})

		// Break persistence, drop kA, and confirm Evaluate returns error while memory is dropped.
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		if got := d.DropActiveMatching(func(key cccEpisodeKey) bool { return key == kA }); got != 1 {
			t.Fatalf("DropActiveMatching = %d, want 1", got)
		}
		if _, err := d.Evaluate(nil); err == nil {
			t.Fatal("expected Persist error after DropActiveMatching")
		}

		// Restore persistence; next Evaluate(nil) retries Persist and writes empty episodes.
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		if _, err := d.Evaluate(nil); err != nil {
			t.Fatalf("recovery Evaluate(nil): %v", err)
		}
		reloaded := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p}, &now)
		if ep, ok := reloaded.Episode(kA); ok {
			t.Fatalf("kA still present on disk after recovery persist: %+v", ep)
		}
	})
}

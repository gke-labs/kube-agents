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
	d := newCCCDetector(cfg)
	d.now = func() time.Time { return *now }
	return d
}

func mustEvaluate(t *testing.T, d *cccDetector, batches []cccPollBatch) cccPollDecision {
	t.Helper()
	dec, err := d.Evaluate(batches)
	if err != nil {
		t.Fatalf("Evaluate() unexpected error: %v", err)
	}
	return dec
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
		age       time.Duration
		newestVal int64
		wantState cccSeriesState
		wantRec   bool
	}{
		{name: "3m59s stuck is fresh", age: 3*time.Minute + 59*time.Second, newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "4m00s stuck is fresh", age: 4 * time.Minute, newestVal: 1, wantState: cccSeriesSustained, wantRec: true},
		{name: "4m01s stuck is stale", age: 4*time.Minute + time.Second, newestVal: 1, wantState: cccSeriesStale, wantRec: false},
		{name: "4m00s healthy is fresh", age: 4 * time.Minute, newestVal: 0, wantState: cccSeriesHealthy, wantRec: true},
		{name: "4m01s healthy is stale", age: 4*time.Minute + time.Second, newestVal: 0, wantState: cccSeriesStale, wantRec: false},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			newestEnd := now.Add(-tc.age)
			bucket := newestEnd.Truncate(time.Minute)
			buckets := make(map[time.Time]int64, 6)
			buckets[bucket] = tc.newestVal
			for step := 1; step < 6; step++ {
				buckets[bucket.Add(-time.Duration(step)*time.Minute)] = 1
			}
			obs := evaluateCCCBuckets(buckets, newestEnd, now)
			if obs.State != tc.wantState {
				t.Errorf("age %s: state=%v; want %v", tc.age, obs.State, tc.wantState)
			}
			cand := cccAlertCandidate{NewestEnd: newestEnd}
			if got := cand.IsRecent(now); got != tc.wantRec {
				t.Errorf("age %s: IsRecent=%t; want %t", tc.age, got, tc.wantRec)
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

func TestCCCBucketPoints(t *testing.T) {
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
		// Outside [now - 15m, now].
		{Key: key, EndTime: now.Add(-15*time.Minute - time.Second), Value: 9},
		{Key: key, EndTime: now.Add(time.Second), Value: 9},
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

func TestCCCDetectorCombinesCompleteBatchesForSameCluster(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	key := cccTestKey("c1", "gpu-l4")
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	pts := cccSustainedPoints(key, now)

	dec := mustEvaluate(t, d, []cccPollBatch{
		{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts[:3]},
		{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts[3:]},
	})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != key {
		t.Fatalf("split complete batches candidates = %+v; want [%v]", dec.Candidates, key)
	}
}

func TestCCCDetectorOncePerIncidentAndOutcomes(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	t0 := now
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "class-a")
	kB := cccTestKey("c1", "class-b")
	kC := cccTestKey("c1", "class-c")

	backedOff := map[cccEpisodeKey]bool{}
	d := newTestCCCDetector(t, cccDetectorConfig{
		IsBackedOff: func(k cccEpisodeKey, _ time.Time) bool { return backedOff[k] },
	}, &now)

	// Poll 1: kA fires.
	dec := mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kA, now)}})
	if len(dec.Candidates) != 1 || !dec.Candidates[0].FirstUnhealthyAt.Equal(t0) {
		t.Fatalf("poll 1 candidates = %+v; want kA at %v", dec.Candidates, t0)
	}

	// Non-accepted outcomes do not mark the episode alerted.
	for _, outcome := range []cccAlertOutcome{cccOutcomeUnknown, cccOutcomeRetryLater, cccOutcomeRefused} {
		if err := d.RecordOutcome(kA, outcome); err != nil {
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
	if err := d.RecordOutcome(kA, cccOutcomeAccepted); err != nil {
		t.Fatalf("RecordOutcome(accepted) error: %v", err)
	}
	now = now.Add(time.Minute)
	if err := d.RecordOutcome(kA, cccOutcomeAccepted); err != nil {
		t.Fatalf("second RecordOutcome(accepted) error: %v", err)
	}
	if ep, _ := d.Episode(kA); !ep.LastAlertAt.Equal(acceptedAt) {
		t.Errorf("second accepted overwrote LastAlertAt to %v; want %v", ep.LastAlertAt, acceptedAt)
	}

	// Accepted on a missing key does not create a zombie entry.
	if err := d.RecordOutcome(cccTestKey("c1", "missing"), cccOutcomeAccepted); err != nil {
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
	if len(dec.Candidates) != 2 || dec.Candidates[0].Key != kC || dec.Candidates[1].Key != kD {
		t.Errorf("Candidates = %+v; want [kC, kD]", dec.Candidates)
	}
	if ep, _ := d.Episode(kB); !ep.LastAlertAt.IsZero() {
		t.Errorf("backed-off kB was marked alerted: %+v", ep)
	}
	_ = d.RecordOutcome(kC, cccOutcomeAccepted)
	_ = d.RecordOutcome(kD, cccOutcomeAccepted)

	// Once back-off lifts, kB fires.
	delete(backedOff, kB)
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(kB, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != kB {
		t.Errorf("after backoff lifted: Candidates = %+v; want [kB]", dec.Candidates)
	}
}

func TestCCCDetectorClearAndReadStatuses(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	cOther := cccTestCluster("c-other")
	key := cccTestKey("c1", "gpu-l4")
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)

	// Open and accept.
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	_ = d.RecordOutcome(key, cccOutcomeAccepted)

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

	// Truncated, failed, held, omitted, and conflicting (complete+held) reads never tick.
	kNew := cccTestKey("c1", "should-not-open")
	for _, status := range []cccReadStatus{cccReadTruncated, cccReadFailed, cccReadHeld} {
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

	// Healthy -> PendingShort (unable > 0) resets HealthyTicks to 0.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: key, EndTime: now, Value: 1}}}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 0 {
		t.Fatalf("PendingShort did not reset HealthyTicks: %+v", ep)
	}

	// Healthy -> Sustained resets HealthyTicks to 0.
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if ep, _ := d.Episode(key); ep.HealthyTicks != 0 {
		t.Fatalf("Sustained did not reset HealthyTicks: %+v", ep)
	}

	// Absent series with empty-entity point counts as tick 1; absent with sibling
	// class present counts as tick 2 -> clears!
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(cccTestKey("c1", ""), now)}})
	if len(dec.Cleared) != 0 {
		t.Fatalf("cleared after 1 absent (empty-entity only) tick: %v", dec.Cleared)
	}
	now = now.Add(5 * time.Minute)
	clearAt := now
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: cccTestKey("c1", "sibling"), EndTime: now, Value: 1}}}})
	if !reflect.DeepEqual(dec.Cleared, []cccEpisodeKey{key}) {
		t.Fatalf("cleared on tick 2 = %v; want [%v]", dec.Cleared, key)
	}
	ep, ok := d.Episode(key)
	if !ok || ep.active() || !ep.LastAlertAt.IsZero() || ep.HealthyTicks != 0 || !ep.CooldownUntil.Equal(clearAt.Add(4*time.Hour)) {
		t.Fatalf("after clear: ep=%+v ok=%t; want cooldown-only until %v", ep, ok, clearAt.Add(4*time.Hour))
	}

	// 3rd healthy poll (point outside 15m window -> absent) does not re-clear or extend cooldown.
	now = now.Add(5 * time.Minute)
	dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: []cccPoint{{Key: key, EndTime: now.Add(-15*time.Minute - time.Second), Value: 1}}}})
	if len(dec.Cleared) != 0 {
		t.Errorf("3rd healthy poll re-cleared: %v", dec.Cleared)
	}
	if ep, _ := d.Episode(key); !ep.CooldownUntil.Equal(clearAt.Add(4 * time.Hour)) {
		t.Errorf("3rd healthy poll extended cooldown to %v; want %v", ep.CooldownUntil, clearAt.Add(4*time.Hour))
	}

	// Accepted on a cleared (cooldown-only) entry is a no-op.
	if err := d.RecordOutcome(key, cccOutcomeAccepted); err != nil {
		t.Fatalf("RecordOutcome on cooldown-only entry: %v", err)
	}
	if ep, _ := d.Episode(key); !ep.LastAlertAt.IsZero() {
		t.Errorf("RecordOutcome stamped LastAlertAt on cooldown-only entry: %+v", ep)
	}
}

func TestCCCDetectorCooldownBoundariesAndRestart(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	key := cccTestKey("c1", "gpu-l4")
	persistPath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))

	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	_ = d.RecordOutcome(key, cccOutcomeAccepted)
	now = now.Add(5 * time.Minute)
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})
	now = now.Add(5 * time.Minute)
	clearAt := now
	mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccHealthyPoints(key, now)}})

	// Restart: cooldown survives.
	d2 := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)

	// Re-stuck at 3h59m and 3h59m59s: suppressed (even if IsBackedOff is also false).
	restuckAt := clearAt.Add(3*time.Hour + 59*time.Minute)
	now = restuckAt
	dec := mustEvaluate(t, d2, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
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
	now = clearAt.Add(4 * time.Hour)
	dec = mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != key || !dec.Candidates[0].FirstUnhealthyAt.Equal(restuckAt) {
		t.Fatalf("at 4h00m (still stuck): dec=%+v; want candidate with FirstUnhealthyAt=%v", dec, restuckAt)
	}
	if ep, _ := d3.Episode(key); !ep.CooldownUntil.IsZero() {
		t.Errorf("CooldownUntil not cleared at 4h00m: %+v", ep)
	}

	// Cooldown-only entry pruned cleanly at 4h00m / 4h01m and fresh re-stick fires.
	k2 := cccTestKey("c1", "gpu-h100")
	mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(k2, now)}})
	_ = d3.RecordOutcome(k2, cccOutcomeAccepted)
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
	now = clear2.Add(4*time.Hour + time.Minute)
	dec = mustEvaluate(t, d3, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(k2, now)}})
	if len(dec.Candidates) != 1 || dec.Candidates[0].Key != k2 {
		t.Errorf("at 4h01m fresh re-stick: dec=%+v; want candidate k2", dec)
	}

	// Memory-only detector writes nothing and does not remember cooldown across instances.
	mem := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	mustEvaluate(t, mem, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: cccSustainedPoints(key, now)}})
	_ = mem.RecordOutcome(key, cccOutcomeAccepted)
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

func TestCCCDetectorSelectionCapCursorAndDeferredStale(t *testing.T) {
	now := time.Unix(1_700_000_000, 0).UTC()
	c1 := cccTestCluster("c1")
	kA := cccTestKey("c1", "a")
	kB := cccTestKey("c1", "b")
	kC := cccTestKey("c1", "c")
	persistPath := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))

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

	// Oldest FirstUnhealthyAt first (before any cursor is set).
	kOld := cccTestKey("c1", "z-oldest")
	now = now.Add(5 * time.Minute)
	dOrder := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	dOrder.episodes[kOld] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute)}
	pts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	pts = append(pts, cccSustainedPoints(kOld, now)...)
	dec := mustEvaluate(t, dOrder, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}})
	if len(dec.Candidates) != 2 || dec.Candidates[0].Key != kOld || dec.Candidates[1].Key != kA {
		t.Fatalf("oldest-first selection = %+v; want [z-oldest, a]", dec.Candidates)
	}

	// Rotating cursor fairness across 4 polls (including restart persistence and wrap-around).
	d := newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
	wantPairs := [][2]cccEpisodeKey{
		{kA, kB},
		{kC, kA},
		{kB, kC},
		{kA, kB},
	}
	for pollIdx, want := range wantPairs {
		if pollIdx == 2 {
			// Reload from disk to confirm cursor persists across restart.
			d = newTestCCCDetector(t, cccDetectorConfig{PersistPath: persistPath}, &now)
		}
		allPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
		allPts = append(allPts, cccSustainedPoints(kC, now)...)
		dec = mustEvaluate(t, d, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: allPts}})
		if len(dec.Candidates) != 2 || dec.Candidates[0].Key != want[0] || dec.Candidates[1].Key != want[1] {
			t.Fatalf("poll %d: got [%v, %v]; want [%v, %v]", pollIdx, dec.Candidates[0].Key, dec.Candidates[1].Key, want[0], want[1])
		}
		// Neither accepted -> all remain eligible.
		_ = d.RecordOutcome(dec.Candidates[0].Key, cccOutcomeRetryLater)
		_ = d.RecordOutcome(dec.Candidates[1].Key, cccOutcomeRetryLater)
		now = now.Add(5 * time.Minute)
	}

	// Deferred candidate whose Pod clears before next poll:
	// stale at 4m01s -> does NOT fire; fresh at 4m00s -> fires.
	dDef := newTestCCCDetector(t, cccDetectorConfig{}, &now)
	allPts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	allPts = append(allPts, cccSustainedPoints(kC, now)...)
	dec = mustEvaluate(t, dDef, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: allPts}})
	_ = dDef.RecordOutcome(dec.Candidates[0].Key, cccOutcomeAccepted)
	_ = dDef.RecordOutcome(dec.Candidates[1].Key, cccOutcomeAccepted)
	if !reflect.DeepEqual(dec.DeferredCap, []cccEpisodeKey{kC}) {
		t.Fatalf("DeferredCap = %v; want [c]", dec.DeferredCap)
	}

	// Poll 2: kC's last sample is 4m01s old -> stale, does not fire.
	now = now.Add(5 * time.Minute)
	stalePts := append(cccSustainedPoints(kA, now), cccSustainedPoints(kB, now)...)
	stalePts = append(stalePts, cccSustainedPoints(kC, now.Add(-4*time.Minute-time.Second))...)
	dec = mustEvaluate(t, dDef, []cccPollBatch{{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: stalePts}})
	if len(dec.Candidates) != 0 {
		t.Fatalf("deferred candidate stale at 4m01s fired: %+v", dec.Candidates)
	}

	// Poll 3: if kC's newest sample is 4m00s old and still 5/6 stuck -> fires.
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
	d := newTestCCCDetector(t, cccDetectorConfig{}, &now)

	makeBatch := func(start, count int) cccPollBatch {
		pts := make([]cccPoint, 0, count*cccFireWindowBuckets)
		for i := start; i < start+count; i++ {
			pts = append(pts, cccSustainedPoints(cccTestKey("c1", fmt.Sprintf("cls-%04d", i)), now)...)
		}
		return cccPollBatch{Clusters: []cccClusterKey{c1}, Status: cccReadComplete, Points: pts}
	}

	// 4095 (cap - 1).
	mustEvaluate(t, d, []cccPollBatch{makeBatch(0, 4095)})
	if got := d.Len(); got != 4095 {
		t.Fatalf("at 4095: len=%d; want 4095", got)
	}
	// 4096 (cap): none evicted.
	mustEvaluate(t, d, []cccPollBatch{makeBatch(4095, 1)})
	if got := d.Len(); got != 4096 {
		t.Fatalf("at 4096: len=%d; want 4096", got)
	}
	if _, ok := d.Episode(cccTestKey("c1", "cls-0000")); !ok {
		t.Fatalf("at 4096: cls-0000 was evicted early")
	}
	// 4097 (cap + 1): deterministic eviction of cls-0000.
	mustEvaluate(t, d, []cccPollBatch{makeBatch(4096, 1)})
	if got := d.Len(); got != 4096 {
		t.Fatalf("at 4097: len=%d; want 4096", got)
	}
	if _, ok := d.Episode(cccTestKey("c1", "cls-0000")); ok {
		t.Errorf("at 4097: cls-0000 survived eviction")
	}
	if _, ok := d.Episode(cccTestKey("c1", "cls-4096")); !ok {
		t.Errorf("at 4097: cls-4096 missing")
	}

	// Eviction priority order at MaxEpisodes = 4:
	// cooldown-only (tier 0) < recovering (tier 1) < active unalerted (tier 2) < active alerted (tier 3).
	small := newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 4}, &now)
	kCoolEarly := cccTestKey("c1", "z-cool-early")
	kRec := cccTestKey("c1", "z-rec")
	kUnalert := cccTestKey("c1", "z-unalert")
	kAlert := cccTestKey("c1", "a-alert")
	small.episodes[kCoolEarly] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	small.episodes[kRec] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute), LastAlertAt: now.Add(-9 * time.Minute), HealthyTicks: 1}
	small.episodes[kUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute)}
	small.episodes[kAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}

	// Re-sticking an existing cooldown-only entry at full cap must NOT evict anything.
	small.episodes[cccTestKey("c1", "z-cool-early")] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	mustEvaluate(t, small, []cccPollBatch{{
		Clusters: []cccClusterKey{c1},
		Status:   cccReadComplete,
		Points:   append(cccSustainedPoints(kCoolEarly, now), cccSustainedPoints(kUnalert, now)...),
	}})
	if small.Len() != 4 {
		t.Fatalf("updating existing entry at cap changed len to %d; want 4", small.Len())
	}

	// Reset exact 4-tier layout and evict one by one (without touching c1's existing entries,
	// by adding new episodes on c2).
	c2 := cccTestCluster("c2")
	small = newTestCCCDetector(t, cccDetectorConfig{MaxEpisodes: 4}, &now)
	small.episodes[kCoolEarly] = &cccEpisode{CooldownUntil: now.Add(time.Hour)}
	small.episodes[kRec] = &cccEpisode{FirstUnhealthyAt: now.Add(-10 * time.Minute), LastAlertAt: now.Add(-9 * time.Minute), HealthyTicks: 1}
	small.episodes[kUnalert] = &cccEpisode{FirstUnhealthyAt: now.Add(-20 * time.Minute)}
	small.episodes[kAlert] = &cccEpisode{FirstUnhealthyAt: now.Add(-30 * time.Minute), LastAlertAt: now.Add(-29 * time.Minute)}

	wantEvicted := []cccEpisodeKey{kCoolEarly, kRec, kUnalert}
	for i, victim := range wantEvicted {
		cNew := cccTestCluster(fmt.Sprintf("c-new-%d", i))
		added := cccTestKey(cNew.Cluster, "added")
		mustEvaluate(t, small, []cccPollBatch{{Clusters: []cccClusterKey{cNew}, Status: cccReadComplete, Points: cccSustainedPoints(added, now)}})
		if _, ok := small.Episode(victim); ok {
			t.Errorf("step %d: expected %v evicted, still present", i, victim)
		}
		if _, ok := small.Episode(kAlert); !ok {
			t.Errorf("step %d: active alerted entry was evicted early", i)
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
		if perm := info.Mode().Perm(); perm != cccEpisodesFileMode {
			t.Errorf("file mode = %o; want %o", perm, cccEpisodesFileMode)
		}
		if _, err := os.Stat(path + cccEpisodesTmpSuffix); !os.IsNotExist(err) {
			t.Errorf("leftover temp file at %s", path+cccEpisodesTmpSuffix)
		}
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
	// strips stale active fields from cooldown-only entries, ignores invalid cursor,
	// and enforces MaxEpisodes on restore.
	t.Run("current-version-sanitizes-and-caps", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), cccEpisodesFilename)
		content := `{
  "schemaVersion": 1,
  "cursorKey": {"project": "p", "location": "", "cluster": "c", "entityName": "e"},
  "cursorAt": "2026-12-22T12:00:00Z",
  "episodes": [
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": ""}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "empty"}, "episode": {}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "cool"}, "episode": {"lastAlertAt": "2026-12-22T11:00:00Z", "healthyTicks": 2, "cooldownUntil": "2026-12-22T16:00:00+02:00"}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "neg"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z", "healthyTicks": -3}},
    {"key": {"project": "p", "location": "l", "cluster": "c", "entityName": "alerted"}, "episode": {"firstUnhealthyAt": "2026-12-22T12:00:00Z", "lastAlertAt": "2026-12-22T12:05:00Z"}}
  ]
}`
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
		// cool (tier 0) was evicted; neg and alerted survive.
		if _, ok := d.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "cool"}); ok {
			t.Errorf("cooldown-only entry survived cap=2 over active entries")
		}
		if ep, ok := d.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "neg"}); !ok || ep.HealthyTicks != 0 {
			t.Errorf("neg entry = (%+v, %t); want healthyTicks=0", ep, ok)
		}
		// Without capping, verify cooldown-only stripping and UTC normalization.
		dAll := newTestCCCDetector(t, cccDetectorConfig{PersistPath: p, MaxEpisodes: 10}, &now)
		cool, ok := dAll.Episode(cccEpisodeKey{Project: "p", Location: "l", Cluster: "c", EntityName: "cool"})
		if !ok || !cool.LastAlertAt.IsZero() || cool.HealthyTicks != 0 || cool.CooldownUntil.Location() != time.UTC {
			t.Errorf("cool entry = (%+v, %t); want stripped and UTC", cool, ok)
		}
	})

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
		if _, err := os.Stat(dirPath + cccEpisodesTmpSuffix); !os.IsNotExist(err) {
			t.Errorf("leftover temp file after rename error")
		}
	})
}

func TestCCCDetectorConcurrentAccess(t *testing.T) {
	p := cccEpisodesPersistPath(filepath.Join(t.TempDir(), "dedup.json"))
	now := time.Unix(1_700_000_000, 0).UTC()
	var clockMu sync.Mutex
	d := newCCCDetector(cccDetectorConfig{PersistPath: p})
	d.now = func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return now
	}
	var wg sync.WaitGroup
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
				_, _ = d.Evaluate([]cccPollBatch{{Clusters: []cccClusterKey{c}, Status: cccReadComplete, Points: cccSustainedPoints(key, ts)}})
				_ = d.RecordOutcome(key, cccOutcomeAccepted)
				_ = d.Len()
				_, _ = d.Episode(key)
				_ = d.Persist()
			}
		}(g)
	}
	wg.Wait()
	if d.Len() != 4 {
		t.Errorf("len=%d after concurrent updates; want 4", d.Len())
	}
}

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
	"context"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

// The FailedScheduling gate's log lines are one per pod per decision, not one
// per sighting: the scheduler bumps the Event's count on every retry of every
// Pending pod, and on a fleet with many Pending pods a line per bump is tens
// of lines a second, which is what pushed the node's logging agent over its
// memory limit. The gate counters on events_filtered_total carry the
// per-sighting count; the log carries the transitions.

// fsLogFilter is a filter with the autoscaler reasons allowed (so the
// FailedScheduling gate runs its full path) and a settable clock.
func fsLogFilter(minCount int, now *time.Time) *filter {
	f := newFilter(newFilterConfig(scaleUpReasons, nil, nil, filterThresholds{
		failedSchedulingMinCount: minCount,
	}))
	f.now = func() time.Time { return *now }
	return f
}

// fsSighting is one sighting of a Pending pod's FailedScheduling, fresh at
// now, named after its UID so the log lines tell pods apart, with a span too
// short for the span gate.
func fsSighting(now time.Time, cluster, uid string, count int) TriageEvent {
	ev := failedSchedulingEvent(uid, count, now)
	ev.Cluster, ev.Name, ev.FirstSeen = cluster, uid, now.Add(-time.Second)
	return ev
}

// countLines counts the log lines carrying substr; each substring below
// occurs at most once per line.
func countLines(buf *lockedBuffer, substr string) int {
	return strings.Count(buf.String(), substr)
}

func TestFailedSchedulingGateLogsOncePerPodWhileTheDecisionHolds(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	for count := 1; count <= 50; count++ {
		if gate := f.Decide(fsSighting(now, "c1", "pod-a", count)); gate != gateFailedSchedulingMinCount {
			t.Fatalf("sighting %d: gate = %q; want %q", count, gate, gateFailedSchedulingMinCount)
		}
	}
	if got := countLines(buf, "held FailedScheduling pod=default/pod-a"); got != 1 {
		t.Errorf("50 sightings on one decision logged %d lines; want 1\n%s", got, buf.String())
	}
}

func TestFailedSchedulingGateLogsAgainWhenTheDecisionChanges(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(3, &now)
	for count := 1; count <= 2; count++ {
		f.Decide(fsSighting(now, "c1", "pod-a", count))
	}
	for count := 3; count <= 6; count++ {
		if gate := f.Decide(fsSighting(now, "c1", "pod-a", count)); gate != gateFailedSchedulingMinSpan {
			t.Fatalf("sighting %d: gate = %q; want %q", count, gate, gateFailedSchedulingMinSpan)
		}
	}
	if got := countLines(buf, "no autoscaler verdict on record)"); got != 2 {
		t.Errorf("two decisions logged %d lines; want 2 (one per decision)\n%s", got, buf.String())
	}
	if got := countLines(buf, "count=1 < 3"); got != 1 {
		t.Errorf("the count hold logged %d lines; want 1\n%s", got, buf.String())
	}
	if got := countLines(buf, "lasted 1s <"); got != 1 {
		t.Errorf("the span hold logged %d lines; want 1\n%s", got, buf.String())
	}
}

func TestFailedSchedulingGateLogsAgainAfterTheRepeatInterval(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	f.Decide(fsSighting(now, "c1", "pod-a", 1))
	// Still inside the interval: silent.
	now = now.Add(14 * time.Minute)
	f.Decide(fsSighting(now, "c1", "pod-a", 2))
	if got := countLines(buf, "held FailedScheduling pod=default/pod-a"); got != 1 {
		t.Fatalf("a sighting inside the repeat interval logged; %d lines, want 1\n%s", got, buf.String())
	}
	// Past it: the hold is reported again, so a pod held for an hour is in
	// the log every quarter of it rather than once at the start.
	now = now.Add(time.Minute + time.Second)
	f.Decide(fsSighting(now, "c1", "pod-a", 3))
	if got := countLines(buf, "held FailedScheduling pod=default/pod-a"); got != 2 {
		t.Errorf("a sighting past the repeat interval logged %d lines in total; want 2\n%s", got, buf.String())
	}
}

func TestFailedSchedulingGateLogsEachPodAndClusterOnItsOwn(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	for i := 0; i < 10; i++ {
		f.Decide(fsSighting(now, "c1", "pod-a", i+1))
		f.Decide(fsSighting(now, "c1", "pod-b", i+1))
		// The same UID on another cluster is another pod.
		f.Decide(fsSighting(now, "c2", "pod-a", i+1))
	}
	if got := countLines(buf, "held FailedScheduling pod=default/pod-a"); got != 2 {
		t.Errorf("pod-a on two clusters logged %d lines; want 2\n%s", got, buf.String())
	}
	if got := countLines(buf, "held FailedScheduling pod=default/pod-b"); got != 1 {
		t.Errorf("pod-b logged %d lines; want 1\n%s", got, buf.String())
	}
}

// One filter serves every cluster's delivery goroutine, so the memo behind
// the log lines is written from many goroutines at once.
func TestFailedSchedulingGateIsSafeForConcurrentDispatchers(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(1000, &now)
	const goroutines, sightings = 8, 200
	var wg sync.WaitGroup
	for g := 0; g < goroutines; g++ {
		wg.Add(1)
		go func(g int) {
			defer wg.Done()
			uid := fmt.Sprintf("pod-%d", g)
			for count := 1; count <= sightings; count++ {
				f.Decide(fsSighting(now, "c1", uid, count))
			}
		}(g)
	}
	wg.Wait()
	if got := countLines(buf, "held FailedScheduling pod=default/pod-"); got != goroutines {
		t.Errorf("%d pods × %d sightings logged %d lines; want %d\n%s", goroutines, sightings, got, goroutines, buf.String()[:min(2000, len(buf.String()))])
	}
}

// A full memo keeps what it holds. A pod it has no room for is logged on
// every sighting, as every pod was before this memo existed, and nothing it
// already remembers is displaced to make room: evicting live entries under a
// working set larger than the cap would re-log every pod on every sighting
// and scan the whole memo under the fleet-wide lock each time.
func TestFailedSchedulingGateLogMemoKeepsWhatItHoldsWhenFull(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	f.Decide(fsSighting(now, "c1", "first", 1))
	for i := 1; i < maxFailedSchedulingLogEntries; i++ {
		f.Decide(fsSighting(now, "c1", fmt.Sprintf("pod-%d", i), 1))
	}
	if got := f.fsLogged.len(); got != maxFailedSchedulingLogEntries {
		t.Fatalf("memo holds %d entries after filling it; want %d", got, maxFailedSchedulingLogEntries)
	}
	// Over the cap: the new pod's first decision is still logged, on every
	// sighting, and the memo neither grows nor gives anything up for it.
	for count := 1; count <= 3; count++ {
		f.Decide(fsSighting(now, "c1", "overflow", count))
	}
	if got := countLines(buf, "pod=default/overflow"); got != 3 {
		t.Errorf("a pod over the cap logged %d lines in 3 sightings; want 3 (logged, not remembered)", got)
	}
	if got := f.fsLogged.len(); got != maxFailedSchedulingLogEntries {
		t.Errorf("memo holds %d entries after an over-cap pod; want %d", got, maxFailedSchedulingLogEntries)
	}
	f.Decide(fsSighting(now, "c1", "first", 2))
	if got := countLines(buf, "pod=default/first"); got != 1 {
		t.Errorf("the first pod logged %d lines; want 1 (its entry was not displaced by the overflow)", got)
	}
}

// Expired entries are swept out of a full memo at most once per
// failedSchedulingLogSweepEvery, so an over-cap fleet costs one scan a minute
// rather than one per sighting, and room comes back once the entries age out.
func TestFailedSchedulingGateLogMemoSweepsExpiredEntriesWhenFull(t *testing.T) {
	captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	for i := 0; i < maxFailedSchedulingLogEntries; i++ {
		f.Decide(fsSighting(now, "c1", fmt.Sprintf("pod-%d", i), 1))
	}
	// Just inside the entries' life: the sweep runs, frees nothing, and the
	// pod is logged without being remembered.
	now = now.Add(failedSchedulingLogEvery - time.Second)
	f.Decide(fsSighting(now, "c1", "early", 1))
	if got := f.fsLogged.len(); got != maxFailedSchedulingLogEntries {
		t.Fatalf("memo holds %d entries after a sweep that should free nothing; want %d", got, maxFailedSchedulingLogEntries)
	}
	// Two seconds later every entry has expired, but the last sweep was
	// under a minute ago: no second scan, still no room.
	now = now.Add(2 * time.Second)
	f.Decide(fsSighting(now, "c1", "soon", 1))
	if got := f.fsLogged.len(); got != maxFailedSchedulingLogEntries {
		t.Errorf("memo holds %d entries inside the sweep interval; want %d (no sweep yet)", got, maxFailedSchedulingLogEntries)
	}
	// Once the interval has passed the sweep reclaims every expired entry
	// and the next pod is remembered again.
	now = now.Add(failedSchedulingLogSweepEvery)
	f.Decide(fsSighting(now, "c1", "later", 1))
	if got := f.fsLogged.len(); got != 1 {
		t.Errorf("memo holds %d entries after the sweep; want 1 (only the pod just logged)", got)
	}
}

// A GKE cluster name is unique only within its project and location, and a
// fleet can watch two clusters named alike, so the memo keys on the triple.
func TestFailedSchedulingGateLogsSameNamedClustersApart(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	a := fsSighting(now, "prod", "pod-a", 1)
	a.Project, a.Location = "team-one", "us-central1"
	b := fsSighting(now, "prod", "pod-a", 1)
	b.Project, b.Location = "team-two", "europe-west1"
	for i := 0; i < 5; i++ {
		f.Decide(a)
		f.Decide(b)
	}
	if got := countLines(buf, "held FailedScheduling pod=default/pod-a"); got != 2 {
		t.Errorf("one pod UID on two same-named clusters logged %d lines; want 2", got)
	}
}

// An Event with no involvedObject UID or namespace names no one pod, so it is
// not memoised: every such sighting is logged, as the scale-up memo refuses
// the same key rather than file two pods under it.
func TestFailedSchedulingGateDoesNotMemoiseAnEventWithoutAPodKey(t *testing.T) {
	buf := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	f := fsLogFilter(100, &now)
	noUID := fsSighting(now, "c1", "", 1)
	noUID.Name = "handmade"
	for i := 0; i < 3; i++ {
		f.Decide(noUID)
	}
	noNS := fsSighting(now, "c1", "pod-x", 1)
	noNS.Namespace = ""
	for i := 0; i < 3; i++ {
		f.Decide(noNS)
	}
	if got := countLines(buf, "pod=default/handmade"); got != 3 {
		t.Errorf("3 sightings of an event with no UID logged %d lines; want 3", got)
	}
	if got := countLines(buf, "pod=/pod-x"); got != 3 {
		t.Errorf("3 sightings of an event with no namespace logged %d lines; want 3", got)
	}
	if got := f.fsLogged.len(); got != 0 {
		t.Errorf("memo holds %d entries for events with no pod key; want 0", got)
	}
}

func newDispatchLogTestDispatcher(t *testing.T, sharedFilter *filter, m *metrics, now func() time.Time) (*dispatcher, *int) {
	t.Helper()
	disp, _, injectCount, _ := newCountingDispatcher(t, filterThresholds{})
	dc, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("newDedupCache: %v", err)
	}
	dc.now = now
	disp.filter = sharedFilter
	disp.dedup = dc
	disp.metrics = m
	disp.scaleUps = newScaleUpMemo(24*time.Hour, 0)
	disp.scaleUps.now = now
	disp.settles = newSettleMemo(0, 24*time.Hour)
	disp.now = now
	return disp, injectCount
}

func TestDispatchLogSlotWindowMonotonicAndStepBack(t *testing.T) {
	epochs := []struct {
		name  string
		start time.Time
	}{
		{name: "unix epoch zero", start: time.Unix(0, 0)},
		{name: "negative unix epoch crossing zero", start: time.Unix(-10, 0)},
		{name: "production epoch", start: time.Unix(1_700_000_000, 0)},
		{name: "monotonic time.Now", start: time.Now()},
	}
	for _, tc := range epochs {
		t.Run(tc.name, func(t *testing.T) {
			var slot dispatchLogSlot
			// First emission opens the summary window with 0 suppressed.
			if got := slot.takeSuppressed(tc.start); got != 0 {
				t.Fatalf("first takeSuppressed = %d; want 0", got)
			}
			// Preserve Go's monotonic reading when present on the input time.
			if strings.Contains(tc.start.String(), " m=") && !strings.Contains(slot.last.String(), " m=") {
				t.Fatalf("slot.last dropped monotonic reading: start=%q last=%q", tc.start.String(), slot.last.String())
			}

			const burst = 25
			for i := 0; i < burst; i++ {
				at := tc.start.Add(time.Duration(i) * time.Second)
				slot.recordSuppressed(at)
			}
			// One nanosecond before window expiry keeps accumulating without draining.
			justBefore := tc.start.Add(dispatchLogThrottleEvery - time.Nanosecond)
			if got := slot.takeSuppressed(justBefore); got != 0 {
				t.Fatalf("just before window expiry: takeSuppressed = %d; want 0", got)
			}
			slot.recordSuppressed(justBefore)

			// At exact window expiry the slot drains the exact suppressed count.
			reopen := tc.start.Add(dispatchLogThrottleEvery)
			wantSuppressed := int64(burst + 1)
			if got := slot.takeSuppressed(reopen); got != wantSuppressed {
				t.Fatalf("at window expiry: takeSuppressed = %d; want %d", got, wantSuppressed)
			}
			// Counter is reset: next quiet window reports 0 suppressed.
			if got := slot.takeSuppressed(reopen.Add(dispatchLogThrottleEvery)); got != 0 {
				t.Fatalf("second quiet window: takeSuppressed = %d; want 0", got)
			}
		})
	}

	t.Run("wall clock +24h then -24h step-back recovers within one window", func(t *testing.T) {
		var slot dispatchLogSlot
		t0 := time.Unix(1_700_000_000, 0)
		// Open window at t0, jump +24h and emit, then step wall clock back -24h to t0.
		if got := slot.takeSuppressed(t0); got != 0 {
			t.Fatalf("t0 takeSuppressed = %d; want 0", got)
		}
		tJump := t0.Add(24 * time.Hour)
		if got := slot.takeSuppressed(tJump); got != 0 {
			t.Fatalf("tJump takeSuppressed = %d; want 0", got)
		}
		// Wall clock steps back -24h; repeats recorded after step-back re-anchor
		// to t0 instead of staying silent for 24h + 15m.
		slot.recordSuppressed(t0)
		slot.recordSuppressed(t0.Add(time.Minute))
		if got := slot.takeSuppressed(t0.Add(dispatchLogThrottleEvery - time.Second)); got != 0 {
			t.Fatalf("before one window after step-back: takeSuppressed = %d; want 0", got)
		}
		if got := slot.takeSuppressed(t0.Add(dispatchLogThrottleEvery)); got != 2 {
			t.Fatalf("one window after step-back: takeSuppressed = %d; want 2", got)
		}
	})
}

func TestDispatchLogSlotConcurrentSuppressedNeverLosesCounts(t *testing.T) {
	var slot dispatchLogSlot
	t0 := time.Unix(1_700_000_000, 0)
	slot.takeSuppressed(t0)

	const goroutines, perGoroutine = 16, 100
	const totalSuppressed = goroutines * perGoroutine

	start := make(chan struct{})
	var wg sync.WaitGroup
	for g := 0; g < goroutines; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			for i := 0; i < perGoroutine; i++ {
				slot.recordSuppressed(t0.Add(time.Second))
			}
		}()
	}
	close(start)
	wg.Wait()

	// Concurrent drains at window expiry: exactly one goroutine receives the
	// full suppressed count and none double-report it.
	t1 := t0.Add(dispatchLogThrottleEvery)
	var drained atomic.Int64
	var winners atomic.Int64
	start2 := make(chan struct{})
	for g := 0; g < goroutines; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start2
			if n := slot.takeSuppressed(t1); n > 0 {
				winners.Add(1)
				drained.Add(n)
			}
		}()
	}
	close(start2)
	wg.Wait()

	if winners.Load() != 1 {
		t.Fatalf("window expiry drained %d times; want 1", winners.Load())
	}
	if drained.Load() != totalSuppressed {
		t.Fatalf("drained suppressed = %d; want %d", drained.Load(), totalSuppressed)
	}
}

func TestDispatcherQuietClusterLogsFullLifecycleDuringNoisyClusterBurst(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	clock := func() time.Time { return now }

	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
	}
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	sharedFilter := newFilter(newFilterConfig(reasons, nil, nil, th))
	sharedFilter.now = clock
	m := newMetrics()

	noisy, _ := newDispatchLogTestDispatcher(t, sharedFilter, m, clock)
	quiet, quietInjects := newDispatchLogTestDispatcher(t, sharedFilter, m, clock)
	ctx := context.Background()

	// Noisy cluster c1 actively bursts repeats across all throttled categories.
	for i := 0; i < 10; i++ {
		evSettle := settleBackoff(now, 30*time.Second, 3+i)
		evSettle.Cluster = "noisy-c1"
		evSettle.Key.UID = "noisy-settle-pod"
		evSettle.Name = "noisy-settle-pod"
		noisy.Dispatch(ctx, evSettle)

		evScale := autoscalerEvent("noisy-scale-pod", reasonTriggeredScaleUp, now)
		evScale.Cluster = "noisy-c1"
		evScale.Name = "noisy-scale-pod"
		noisy.Dispatch(ctx, evScale)

		noisy.Dispatch(ctx, fsSighting(now, "noisy-c1", "noisy-fs-pod", 1+i))

		evOpen := settleBackoff(now, 3*time.Minute, 4+i)
		evOpen.Cluster = "noisy-c1"
		evOpen.Key.UID = "noisy-dedup-pod"
		evOpen.Name = "noisy-dedup-pod"
		noisy.Dispatch(ctx, evOpen)
	}

	// Quiet cluster c2 has a pod that is held, settles, fires, and is deduped
	// right in the middle of noisy-c1's burst window. All 4 lines must log.
	now = now.Add(5 * time.Second)
	quietHold := settleBackoff(now, 30*time.Second, 3)
	quietHold.Cluster = "quiet-c2"
	quietHold.Key.UID = "quiet-pod"
	quietHold.Name = "quiet-pod"
	quiet.Dispatch(ctx, quietHold)

	quietSettle := settleBackoff(now, 3*time.Minute, 4)
	quietSettle.Cluster = "quiet-c2"
	quietSettle.Key.UID = "quiet-pod"
	quietSettle.Name = "quiet-pod"
	quiet.Dispatch(ctx, quietSettle)

	quietDedup := settleBackoff(now, 3*time.Minute, 5)
	quietDedup.Cluster = "quiet-c2"
	quietDedup.Key.UID = "quiet-pod"
	quietDedup.Name = "quiet-pod"
	quiet.Dispatch(ctx, quietDedup)

	if *quietInjects != 1 {
		t.Fatalf("quiet cluster injectCount = %d; want 1", *quietInjects)
	}
	out := logs.String()
	wantQuietLines := []string{
		"held BackOff pod=default/quiet-pod (count=3, lasted 30s of the 2m0s settle period); not forwarded yet",
		"settled BackOff pod=default/quiet-pod (count=4, lasted 3m0s); forwarding",
		"fire BackOff pod=default/quiet-pod",
		"dedup BackOff pod=default/quiet-pod (count=2, window active)",
	}
	for _, want := range wantQuietLines {
		if !strings.Contains(out, want) {
			t.Errorf("quiet cluster missing lifecycle line %q in:\n%s", want, out)
		}
	}
	// None of quiet-c2's first-decision lines may carry noisy-c1's suppressed counts.
	for _, line := range strings.Split(out, "\n") {
		if strings.Contains(line, "quiet-pod") && strings.Contains(line, "[") {
			t.Errorf("quiet cluster line unexpectedly carried suppression suffix: %s", line)
		}
	}

	// Suppress 2 more dedup repeats on quiet-c2, then advance past the repeat
	// window and verify each cluster's summary names its own cluster and count.
	for i := 0; i < 2; i++ {
		dup := settleBackoff(now, 3*time.Minute, 6+i)
		dup.Cluster = "quiet-c2"
		dup.Key.UID = "quiet-pod"
		dup.Name = "quiet-pod"
		quiet.Dispatch(ctx, dup)
	}

	now = now.Add(dispatchLogThrottleEvery + time.Second)
	noisyAgain := settleBackoff(now, 3*time.Minute, 20)
	noisyAgain.Cluster = "noisy-c1"
	noisyAgain.Key.UID = "noisy-dedup-pod"
	noisyAgain.Name = "noisy-dedup-pod"
	noisy.Dispatch(ctx, noisyAgain)

	quietAgain := settleBackoff(now, 3*time.Minute, 20)
	quietAgain.Cluster = "quiet-c2"
	quietAgain.Key.UID = "quiet-pod"
	quietAgain.Name = "quiet-pod"
	quiet.Dispatch(ctx, quietAgain)

	afterOut := logs.String()
	// noisy-c1 had 1 open + 1 logged dedup + 8 suppressed dedup repeats.
	if !strings.Contains(afterOut, "dedup BackOff pod=default/noisy-dedup-pod (count=11, window active) [cluster=noisy-c1 suppressed=8]") {
		t.Errorf("missing noisy-c1 cluster-attributed dedup summary in:\n%s", afterOut)
	}
	if !strings.Contains(afterOut, "dedup BackOff pod=default/quiet-pod (count=5, window active) [cluster=quiet-c2 suppressed=2]") {
		t.Errorf("missing quiet-c2 cluster-attributed dedup summary in:\n%s", afterOut)
	}
}

func TestDispatcherForwardedAlertExplanationsNeverThrottled(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	clock := func() time.Time { return now }

	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
	}
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	sharedFilter := newFilter(newFilterConfig(reasons, nil, nil, th))
	sharedFilter.now = clock
	m := newMetrics()
	disp, _ := newDispatchLogTestDispatcher(t, sharedFilter, m, clock)
	ctx := context.Background()

	// 1. Every settled ...; forwarding line must log unconditionally (never
	// throttled and never counted into settle-hold suppressed repeats).
	for i := 0; i < 5; i++ {
		uid := fmt.Sprintf("release-pod-%d", i)
		hold := settleBackoff(now, 30*time.Second, 3)
		hold.Cluster = "c1"
		hold.Key.UID = uid
		hold.Name = uid
		disp.Dispatch(ctx, hold)

		rel := settleBackoff(now, 3*time.Minute, 4)
		rel.Cluster = "c1"
		rel.Key.UID = uid
		rel.Name = uid
		disp.Dispatch(ctx, rel)
	}
	if got := countLines(logs, "settled BackOff pod=default/release-pod-"); got != 5 {
		t.Errorf("5 settle releases logged %d lines; want 5\n%s", got, logs.String())
	}

	// 2. FailedScheduling pass lines (declined scale-up) must never be throttled
	// and must never be counted into FailedScheduling held suppression counts.
	disp.Dispatch(ctx, fsSighting(now, "c1", "held-pod", 1))
	disp.Dispatch(ctx, fsSighting(now.Add(time.Second), "c1", "held-pod", 2)) // 1 suppressed hold

	markAt := now
	disp.scaleUps.Record("default", "declined-pod-a", scaleUpDeclined, markAt)
	disp.scaleUps.Record("default", "declined-pod-b", scaleUpDeclined, markAt)
	for i := 0; i < 3; i++ {
		evA := fsSighting(now.Add(10*time.Second), "c1", "declined-pod-a", 1+i)
		disp.Dispatch(ctx, evA)
	}
	evB := fsSighting(now.Add(10*time.Second), "c1", "declined-pod-b", 1)
	disp.Dispatch(ctx, evB)

	if got := countLines(logs, "pass FailedScheduling pod=default/declined-pod-"); got != 4 {
		t.Errorf("4 declined FailedScheduling pass events logged %d lines; want 4\n%s", got, logs.String())
	}

	// Advance past window and confirm held-pod reports ONLY the 1 suppressed hold
	// (the 4 pass lines were never mixed into the held suppression counter).
	now = now.Add(dispatchLogThrottleEvery + time.Second)
	disp.Dispatch(ctx, fsSighting(now, "c1", "held-pod", 3))
	out := logs.String()
	wantHeld := "held FailedScheduling pod=default/held-pod (count=3 < 5, no autoscaler verdict on record) [cluster=c1 suppressed=1]"
	if !strings.Contains(out, wantHeld) {
		t.Errorf("expected %q (excluding pass lines from suppressed count) in:\n%s", wantHeld, out)
	}
	for _, line := range strings.Split(out, "\n") {
		if (strings.Contains(line, "settled BackOff") || strings.Contains(line, "pass FailedScheduling")) && strings.Contains(line, "suppressed=") {
			t.Errorf("forwarded-alert explanation line unexpectedly carried suppressed suffix: %s", line)
		}
	}
}

func TestDispatcherStateTransitionsOnSamePodAlwaysLog(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	clock := func() time.Time { return now }

	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 3,
		failedSchedulingMinSpan:  2 * time.Minute,
		scaleUpHold:              5 * time.Minute,
	}
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	sharedFilter := newFilter(newFilterConfig(reasons, nil, nil, th))
	sharedFilter.now = clock
	m := newMetrics()
	disp, _ := newDispatchLogTestDispatcher(t, sharedFilter, m, clock)
	ctx := context.Background()

	// 1. ScaleUpMark: TriggeredScaleUp repeats suppress, then NotTriggerScaleUp
	// on the same pod logs immediately as a verdict state transition.
	for i := 0; i < 4; i++ {
		ev := autoscalerEvent("pod-mark", reasonTriggeredScaleUp, now.Add(time.Duration(i)*time.Second))
		ev.Cluster = "c1"
		ev.Name = "pod-mark"
		disp.Dispatch(ctx, ev)
	}
	decline := autoscalerEvent("pod-mark", reasonNotTriggerScaleUp, now.Add(10*time.Second))
	decline.Cluster = "c1"
	decline.Name = "pod-mark"
	disp.Dispatch(ctx, decline)
	if got := countLines(logs, "recorded TriggeredScaleUp pod=default/pod-mark"); got != 1 {
		t.Errorf("4 TriggeredScaleUp repeats logged %d lines; want 1", got)
	}
	if got := countLines(logs, "recorded NotTriggerScaleUp pod=default/pod-mark"); got != 1 {
		t.Errorf("NotTriggerScaleUp state transition logged %d lines; want 1", got)
	}

	// 2. FailedScheduling on one pod: MinCount -> repeats suppressed -> MinSpan ->
	// ScaleUpHold -> Declined pass -> Stale: every transition logs immediately.
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-fs", 1))
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-fs", 2)) // suppressed repeat
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-fs", 3)) // MinSpan transition
	disp.scaleUps.Record("default", "pod-fs", scaleUpTriggered, now)
	disp.Dispatch(ctx, fsSighting(now.Add(time.Second), "c1", "pod-fs", 3)) // ScaleUpHold transition
	disp.scaleUps.Record("default", "pod-fs", scaleUpDeclined, now.Add(2*time.Second))
	disp.Dispatch(ctx, fsSighting(now.Add(5*time.Second), "c1", "pod-fs", 3)) // pass (unthrottled, clears hold)
	staleEv := fsSighting(now.Add(-20*time.Minute), "c1", "pod-fs", 3)
	disp.Dispatch(ctx, staleEv) // Stale transition

	out := logs.String()
	for _, want := range []string{
		"held FailedScheduling pod=default/pod-fs (count=1 < 3",
		"held FailedScheduling pod=default/pod-fs (count=3, lasted 1s <",
		"held FailedScheduling pod=default/pod-fs (count=3): cluster-autoscaler first triggered a scale-up",
		"pass FailedScheduling pod=default/pod-fs (count=3): cluster-autoscaler declined to scale up",
		"held FailedScheduling pod=default/pod-fs (count=3): last sighting 20m0s ago, the pod is no longer pending",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("missing FailedScheduling state transition %q in:\n%s", want, out)
		}
	}

	// 3. SettleHold -> settled (forwarding) -> new SettleHold on same pod logs
	// again as a state transition.
	hold1 := settleBackoff(now, 30*time.Second, 3)
	hold1.Cluster, hold1.Key.UID, hold1.Name = "c1", "pod-settle", "pod-settle"
	disp.Dispatch(ctx, hold1)
	hold1Repeat := settleBackoff(now, 45*time.Second, 4)
	hold1Repeat.Cluster, hold1Repeat.Key.UID, hold1Repeat.Name = "c1", "pod-settle", "pod-settle"
	disp.Dispatch(ctx, hold1Repeat)
	rel := settleBackoff(now, 3*time.Minute, 5)
	rel.Cluster, rel.Key.UID, rel.Name = "c1", "pod-settle", "pod-settle"
	disp.Dispatch(ctx, rel)
	hold2 := settleBackoff(now.Add(time.Minute), 30*time.Second, 3)
	hold2.Cluster, hold2.Key.UID, hold2.Name = "c1", "pod-settle", "pod-settle"
	disp.Dispatch(ctx, hold2)

	if got := countLines(logs, "held BackOff pod=default/pod-settle"); got != 2 {
		t.Errorf("re-held pod after settle release logged %d hold lines; want 2\n%s", got, logs.String())
	}

	// 4. Wall-clock +24h / -24h step-back on non-monotonic timestamps must not
	// leave the pod memo or cluster summary silent for 24 hours.
	tStep := now.Add(24 * time.Hour)
	now = tStep
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-step", 1))
	now = tStep.Add(-24 * time.Hour)
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-step", 1))
	disp.Dispatch(ctx, fsSighting(now.Add(time.Minute), "c1", "pod-step", 2))
	now = now.Add(dispatchLogThrottleEvery + time.Second)
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-step", 2))
	wantStep := "held FailedScheduling pod=default/pod-step (count=2 < 3, no autoscaler verdict on record) [cluster=c1 suppressed=1]"
	if !strings.Contains(logs.String(), wantStep) {
		t.Errorf("wall-clock step-back failed to resume within one window; want %q in:\n%s", wantStep, logs.String())
	}
}

func TestDispatcherThrottlesRepeatsAndKeepsMetrics(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	clock := func() time.Time { return now }

	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
	}
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	sharedFilter := newFilter(newFilterConfig(reasons, nil, nil, th))
	sharedFilter.now = clock
	m := newMetrics()
	disp, injectCount := newDispatchLogTestDispatcher(t, sharedFilter, m, clock)
	ctx := context.Background()

	// 1. SettleHold repeats on the same pod: 1 logged, 9 suppressed, 10 counted.
	for i := 0; i < 10; i++ {
		ev := settleBackoff(now, 30*time.Second, 3+i)
		ev.Cluster = "c1"
		ev.Key.UID = "settle-pod"
		ev.Name = "settle-pod"
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "held BackOff pod=default/settle-pod"); got != 1 {
		t.Errorf("10 identical settle holds logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateSettle))); got != 10 {
		t.Errorf("events_filtered_total{gate=settle} = %v; want 10", got)
	}

	// 2. ScaleUpMark repeats on the same pod: 1 logged, 9 suppressed, 10 counted.
	for i := 0; i < 10; i++ {
		ev := autoscalerEvent("scale-pod", reasonTriggeredScaleUp, now)
		ev.Cluster = "c1"
		ev.Name = "scale-pod"
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "recorded TriggeredScaleUp pod=default/scale-pod"); got != 1 {
		t.Errorf("10 identical scale-up marks logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateScaleUpMark))); got != 10 {
		t.Errorf("events_filtered_total{gate=scaleup_mark} = %v; want 10", got)
	}

	// 3. FailedScheduling hold repeats on the same pod: 1 logged, 9 suppressed, 10 counted.
	for i := 0; i < 10; i++ {
		disp.Dispatch(ctx, fsSighting(now, "c1", "fs-pod", 1))
	}
	if got := countLines(logs, "held FailedScheduling pod=default/fs-pod"); got != 1 {
		t.Errorf("10 identical FailedScheduling holds logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateFailedSchedulingMinCount))); got != 10 {
		t.Errorf("events_filtered_total{gate=failedscheduling_min_count} = %v; want 10", got)
	}

	// 4. Open incident and trigger 6 dedup suppressions on a pod: 1 logged,
	// 5 suppressed, all 6 counted on k8s_event_watcher_events_deduped_total.
	openEv := settleBackoff(now, 3*time.Minute, 4)
	openEv.Cluster = "c1"
	openEv.Key.UID = "dedup-pod"
	openEv.Name = "dedup-pod"
	disp.Dispatch(ctx, openEv)
	if *injectCount != 1 {
		t.Fatalf("injectCount = %d; want 1", *injectCount)
	}
	for i := 0; i < 6; i++ {
		dup := settleBackoff(now, 3*time.Minute, 5+i)
		dup.Cluster = "c1"
		dup.Key.UID = "dedup-pod"
		dup.Name = "dedup-pod"
		disp.Dispatch(ctx, dup)
	}
	if got := countLines(logs, "dedup BackOff pod=default/dedup-pod"); got != 1 {
		t.Errorf("6 identical dedup suppressions logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsDedupSuppress.WithLabelValues("c1", "", "", "BackOff", "default")); got != 6 {
		t.Errorf("k8s_event_watcher_events_deduped_total = %v; want 6", got)
	}

	// Advance past the repeat window and verify every category emits a
	// cluster-attributed [cluster=c1 suppressed=N] summary line.
	now = now.Add(dispatchLogThrottleEvery + time.Second)

	evSettleAfter := settleBackoff(now, 30*time.Second, 3)
	evSettleAfter.Cluster, evSettleAfter.Key.UID, evSettleAfter.Name = "c1", "settle-pod", "settle-pod"
	disp.Dispatch(ctx, evSettleAfter)

	evScaleAfter := autoscalerEvent("scale-pod", reasonTriggeredScaleUp, now)
	evScaleAfter.Cluster, evScaleAfter.Name = "c1", "scale-pod"
	disp.Dispatch(ctx, evScaleAfter)

	disp.Dispatch(ctx, fsSighting(now, "c1", "fs-pod", 1))

	evDedupAfter := settleBackoff(now, 3*time.Minute, 12)
	evDedupAfter.Cluster, evDedupAfter.Key.UID, evDedupAfter.Name = "c1", "dedup-pod", "dedup-pod"
	disp.Dispatch(ctx, evDedupAfter)

	out := logs.String()
	wantSnippets := []string{
		"held BackOff pod=default/settle-pod (count=3, lasted 30s of the 2m0s settle period); not forwarded yet [cluster=c1 suppressed=9]",
		"recorded TriggeredScaleUp pod=default/scale-pod as scale-up triggered (pod triggered scale-up); not forwarded [cluster=c1 suppressed=9]",
		"held FailedScheduling pod=default/fs-pod (count=1 < 5, no autoscaler verdict on record) [cluster=c1 suppressed=9]",
		"dedup BackOff pod=default/dedup-pod (count=8, window active) [cluster=c1 suppressed=5]",
	}
	for _, want := range wantSnippets {
		if !strings.Contains(out, want) {
			t.Errorf("missing expected cluster-attributed summary %q in:\n%s", want, out)
		}
	}
}

func TestDispatcherFailedSchedulingTwoLineFallbackAndPlainAccepted(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	th := filterThresholds{
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
		scaleUpHold:              5 * time.Minute,
	}
	disp, m, _ := newScaleUpDispatcher(t, th, &now)
	disp.now = func() time.Time { return now }
	ctx := context.Background()

	// A plain-accepted FailedScheduling on an idle cluster must NOT claim any
	// throttle slot or allocate an entry in fsLogged.
	plainAccepted := failedSchedulingEvent("pod-accepted-idle", 5, now)
	plainAccepted.Cluster = "c1"
	plainAccepted.Name = "pod-accepted-idle"
	plainAccepted.FirstSeen = now.Add(-3 * time.Minute)
	disp.Dispatch(ctx, plainAccepted)
	if got := disp.filter.fsLogged.len(); got != 0 {
		t.Fatalf("plain-accepted FailedScheduling populated fsLogged with %d entries; want 0", got)
	}

	// First hold logs cleanly; 2 repeats suppress; keyless events always log.
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-same", 1))
	disp.Dispatch(ctx, fsSighting(now.Add(time.Second), "c1", "pod-same", 2))
	disp.Dispatch(ctx, fsSighting(now.Add(2*time.Second), "c1", "pod-same", 3))
	noUID := fsSighting(now.Add(3*time.Second), "c1", "", 1)
	noUID.Name = "keyless-uid"
	disp.Dispatch(ctx, noUID)
	noNS := fsSighting(now.Add(4*time.Second), "c1", "keyless-ns", 1)
	noNS.Namespace = ""
	disp.Dispatch(ctx, noNS)

	if got := countLines(logs, "held FailedScheduling pod=default/pod-same"); got != 1 {
		t.Fatalf("3 pod-same holds logged %d lines; want 1\n%s", got, logs.String())
	}
	if got := countLines(logs, "pod=default/keyless-uid"); got != 1 {
		t.Fatalf("keyless-uid hold logged %d lines; want 1", got)
	}
	if got := countLines(logs, "pod=/keyless-ns"); got != 1 {
		t.Fatalf("keyless-ns hold logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateFailedSchedulingMinCount))); got != 5 {
		t.Fatalf("events_filtered_total{gate=failedscheduling_min_count} = %v; want 5", got)
	}

	// Reopen past the repeat window using the SAME pod with a decline stamped
	// in the sighting's own second, which notes two lines (the pre-decline
	// fallback, then the count backstop). Line 0 must carry
	// [cluster=c1 suppressed=2] and line 1 must not duplicate it.
	now = now.Add(dispatchLogThrottleEvery + time.Second)
	disp.scaleUps.Record("default", "pod-same", scaleUpDeclined, now)
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-same", 2))

	out := logs.String()
	wantLine0 := "the scheduler has not retried since, falling back to the count backstop [cluster=c1 suppressed=2]"
	wantLine1 := "held FailedScheduling pod=default/pod-same (count=2 < 5, no autoscaler verdict on record)"
	if !strings.Contains(out, wantLine0) {
		t.Errorf("missing line 0 with cluster-attributed suppressed suffix %q in:\n%s", wantLine0, out)
	}
	if !strings.Contains(out, wantLine1) {
		t.Errorf("missing line 1 %q in:\n%s", wantLine1, out)
	}
	if strings.Contains(out, wantLine1+" [") {
		t.Errorf("line 1 duplicated suppressed suffix in:\n%s", out)
	}
}

// TestDispatcherRetryLoopPassLogsFromTheFirstAttempt: the line a pod gets when
// it passes the scale-up hold names the first attempt, not the latest retry,
// says the count and span backstops were bypassed, and is logged as a pass
// (unthrottled) with no count-backstop line after it.
func TestDispatcherRetryLoopPassLogsFromTheFirstAttempt(t *testing.T) {
	logs := captureLog(t)
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-loop", reasonTriggeredScaleUp, t0))
	now = t0.Add(10*time.Minute - time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-loop", reasonTriggeredScaleUp, now))
	now = t0.Add(10 * time.Minute)
	disp.Dispatch(ctx, fsSighting(now, "test-cluster", "pod-loop", 1))
	now = t0.Add(defaultScaleUpHold)
	disp.Dispatch(ctx, autoscalerEvent("pod-loop", reasonTriggeredScaleUp, now))
	now = now.Add(time.Second)
	disp.Dispatch(ctx, fsSighting(now, "test-cluster", "pod-loop", 1))

	// Also verify a replayed pass line where sighting lags now reports both
	// durations distinctly against FirstAt.
	replayNow := t0.Add(20 * time.Minute)
	now = replayNow
	disp.Dispatch(ctx, autoscalerEvent("pod-replay", reasonTriggeredScaleUp, t0))
	disp.Dispatch(ctx, autoscalerEvent("pod-replay", reasonTriggeredScaleUp, t0.Add(15*time.Minute)))
	disp.Dispatch(ctx, fsSighting(t0.Add(defaultScaleUpHold+time.Second), "test-cluster", "pod-replay", 1))

	if *injectCount != 2 {
		t.Fatalf("fired %d injects; want 2", *injectCount)
	}
	out := logs.String()
	wantHeld := "held FailedScheduling pod=default/pod-loop (count=1): cluster-autoscaler first triggered a scale-up 10m0s ago, 10m0s before this sighting, holding up to 15m0s"
	if !strings.Contains(out, wantHeld) {
		t.Errorf("missing hold line %q in:\n%s", wantHeld, out)
	}
	want := "pass FailedScheduling pod=default/pod-loop (count=1): cluster-autoscaler first triggered a scale-up 15m1s ago, 15m1s before this sighting, past the 15m0s hold; bypassing the count and span backstops"
	if !strings.Contains(out, want) {
		t.Errorf("missing pass line %q in:\n%s", want, out)
	}
	wantReplay := "pass FailedScheduling pod=default/pod-replay (count=1): cluster-autoscaler first triggered a scale-up 20m0s ago, 15m1s before this sighting, past the 15m0s hold; bypassing the count and span backstops"
	if !strings.Contains(out, wantReplay) {
		t.Errorf("missing replay pass line %q in:\n%s", wantReplay, out)
	}
	if strings.Contains(out, "held FailedScheduling pod=default/pod-loop (count=1 <") {
		t.Errorf("a pass past the hold also logged a count-backstop hold:\n%s", out)
	}
}

func TestDispatcherConcurrentMultiClusterBurst(t *testing.T) {
	logs := captureLog(t)
	var clockNs atomic.Int64
	t0 := time.Unix(1_700_000_000, 0)
	clockNs.Store(t0.UnixNano())
	clock := func() time.Time { return time.Unix(0, clockNs.Load()) }

	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
	}
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	sharedFilter := newFilter(newFilterConfig(reasons, nil, nil, th))
	sharedFilter.now = clock
	m := newMetrics()

	const clusters, podsPerCluster, repeatsPerPod = 8, 5, 10
	dispatchers := make([]*dispatcher, clusters)
	for c := 0; c < clusters; c++ {
		dc, err := newDedupCache(24*time.Hour, "")
		if err != nil {
			t.Fatalf("newDedupCache: %v", err)
		}
		dc.now = clock
		su := newScaleUpMemo(24*time.Hour, 0)
		su.now = clock
		dispatchers[c] = &dispatcher{
			filter:      sharedFilter,
			dedup:       dc,
			pullClasses: newPullClassMemo(0, 0),
			scaleUps:    su,
			settles:     newSettleMemo(0, 24*time.Hour),
			metrics:     m,
			mode:        "per-incident",
			dryRun:      true,
			now:         clock,
		}
	}

	ctx := context.Background()
	start := make(chan struct{})
	var wg sync.WaitGroup
	for c := 0; c < clusters; c++ {
		wg.Add(1)
		go func(c int) {
			defer wg.Done()
			<-start
			cname := fmt.Sprintf("c-%d", c)
			d := dispatchers[c]
			for p := 0; p < podsPerCluster; p++ {
				for r := 0; r < repeatsPerPod; r++ {
					d.Dispatch(ctx, fsSighting(t0, cname, fmt.Sprintf("fs-%d-%d", c, p), 1))
					settleEv := settleBackoff(t0, 30*time.Second, 3)
					settleEv.Cluster = cname
					settleEv.Key.UID = fmt.Sprintf("settle-%d-%d", c, p)
					settleEv.Name = settleEv.Key.UID
					d.Dispatch(ctx, settleEv)
					markEv := autoscalerEvent(fmt.Sprintf("mark-%d-%d", c, p), reasonTriggeredScaleUp, t0)
					markEv.Cluster = cname
					markEv.Name = markEv.Key.UID
					d.Dispatch(ctx, markEv)
				}
			}
		}(c)
	}
	close(start)
	wg.Wait()

	// Every distinct pod across every cluster logged its first decision once.
	wantFirst := clusters * podsPerCluster
	if got := countLines(logs, "held FailedScheduling"); got != wantFirst {
		t.Errorf("concurrent FailedScheduling burst logged %d lines; want %d", got, wantFirst)
	}
	if got := countLines(logs, "held BackOff"); got != wantFirst {
		t.Errorf("concurrent SettleHold burst logged %d lines; want %d", got, wantFirst)
	}
	if got := countLines(logs, "recorded TriggeredScaleUp"); got != wantFirst {
		t.Errorf("concurrent ScaleUpMark burst logged %d lines; want %d", got, wantFirst)
	}

	// Reopen past the repeat window and verify every cluster emits its own
	// exact per-cluster suppressed repeat count: podsPerCluster * (repeatsPerPod - 1).
	t1 := t0.Add(dispatchLogThrottleEvery + time.Second)
	clockNs.Store(t1.UnixNano())
	for c := 0; c < clusters; c++ {
		cname := fmt.Sprintf("c-%d", c)
		dispatchers[c].Dispatch(ctx, fsSighting(t1, cname, fmt.Sprintf("fs-%d-0", c), 1))
		reopenSettle := settleBackoff(t1, 30*time.Second, 3)
		reopenSettle.Cluster = cname
		reopenSettle.Key.UID = fmt.Sprintf("settle-%d-0", c)
		reopenSettle.Name = reopenSettle.Key.UID
		dispatchers[c].Dispatch(ctx, reopenSettle)
		reopenMark := autoscalerEvent(fmt.Sprintf("mark-%d-0", c), reasonTriggeredScaleUp, t1)
		reopenMark.Cluster = cname
		reopenMark.Name = reopenMark.Key.UID
		dispatchers[c].Dispatch(ctx, reopenMark)
	}

	wantPerClusterSup := podsPerCluster * (repeatsPerPod - 1)
	out := logs.String()
	for c := 0; c < clusters; c++ {
		want := fmt.Sprintf("[cluster=c-%d suppressed=%d]", c, wantPerClusterSup)
		if got := strings.Count(out, want); got != 3 {
			t.Errorf("cluster c-%d: expected 3 reopen summaries with %q, got %d", c, want, got)
		}
	}
}

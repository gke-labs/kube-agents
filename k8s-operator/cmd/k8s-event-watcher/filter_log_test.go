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

func TestDispatchLogSlotRateLimitsAndReportsSuppressed(t *testing.T) {
	epochs := []struct {
		name  string
		start time.Time
	}{
		{name: "unix epoch zero", start: time.Unix(0, 0)},
		{name: "negative unix epoch crossing zero", start: time.Unix(-10, 0)},
		{name: "production epoch", start: time.Unix(1_700_000_000, 0)},
	}
	for _, tc := range epochs {
		t.Run(tc.name, func(t *testing.T) {
			var slot dispatchLogSlot
			if slot.isThrottled(tc.start) {
				t.Fatal("fresh slot reported throttled before first emission")
			}
			allowed, suppressed := slot.allow(tc.start)
			if !allowed || suppressed != 0 {
				t.Fatalf("first allow = (%t, %d); want (true, 0)", allowed, suppressed)
			}
			if !slot.isThrottled(tc.start) {
				t.Fatal("slot reported not throttled immediately after emission")
			}
			// Backward clock skew stays throttled and increments suppressed.
			if allowed, suppressed := slot.allow(tc.start.Add(-time.Minute)); allowed || suppressed != 0 {
				t.Fatalf("backward clock allow = (%t, %d); want (false, 0)", allowed, suppressed)
			}
			// Burst inside the window is suppressed.
			const burst = 25
			for i := 0; i < burst; i++ {
				at := tc.start.Add(time.Duration(i) * time.Second)
				if !slot.isThrottled(at) {
					t.Fatalf("burst %d: isThrottled = false; want true", i)
				}
				if allowed, suppressed := slot.allow(at); allowed || suppressed != 0 {
					t.Fatalf("burst %d: allow = (%t, %d); want (false, 0)", i, allowed, suppressed)
				}
			}
			// One nanosecond before window expiry is still throttled.
			justBefore := tc.start.Add(dispatchLogThrottleEvery - time.Nanosecond)
			if !slot.isThrottled(justBefore) {
				t.Fatal("just before window expiry: isThrottled = false; want true")
			}
			if allowed, suppressed := slot.allow(justBefore); allowed || suppressed != 0 {
				t.Fatalf("just before window expiry: allow = (%t, %d); want (false, 0)", allowed, suppressed)
			}
			// At exact window expiry the slot reopens with the exact suppressed count.
			reopen := tc.start.Add(dispatchLogThrottleEvery)
			if slot.isThrottled(reopen) {
				t.Fatal("at window expiry: isThrottled = true; want false")
			}
			wantSuppressed := int64(burst + 2) // 1 backward + burst + 1 justBefore
			if allowed, suppressed := slot.allow(reopen); !allowed || suppressed != wantSuppressed {
				t.Fatalf("reopen allow = (%t, %d); want (true, %d)", allowed, suppressed, wantSuppressed)
			}
			// Counter is reset: next quiet window reports 0 suppressed.
			if allowed, suppressed := slot.allow(reopen.Add(dispatchLogThrottleEvery)); !allowed || suppressed != 0 {
				t.Fatalf("second quiet window allow = (%t, %d); want (true, 0)", allowed, suppressed)
			}
		})
	}
}

func TestDispatchLogSlotKindsThrottleIndependently(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	f := newFilter(newFilterConfig(scaleUpReasons, nil, nil, filterThresholds{}))
	kinds := []dispatchLogKind{
		dispatchLogSettleHold,
		dispatchLogScaleUpMark,
		dispatchLogSettleRelease,
		dispatchLogDedupSuppress,
		dispatchLogFailedScheduling,
	}
	// First call for every kind emits immediately at the same timestamp.
	for _, kind := range kinds {
		if allowed, suppressed := f.allowDispatchLog(kind, now); !allowed || suppressed != 0 {
			t.Fatalf("kind %d first allow = (%t, %d); want (true, 0)", kind, allowed, suppressed)
		}
	}
	// Burst one kind without affecting the other slots' suppressed counts.
	for i := 0; i < 10; i++ {
		if allowed, _ := f.allowDispatchLog(dispatchLogFailedScheduling, now.Add(time.Second)); allowed {
			t.Fatalf("burst %d on FailedScheduling unexpectedly allowed", i)
		}
	}
	later := now.Add(dispatchLogThrottleEvery)
	for _, kind := range kinds {
		allowed, suppressed := f.allowDispatchLog(kind, later)
		wantSuppressed := int64(0)
		if kind == dispatchLogFailedScheduling {
			wantSuppressed = 10
		}
		if !allowed || suppressed != wantSuppressed {
			t.Errorf("kind %d reopen allow = (%t, %d); want (true, %d)", kind, allowed, suppressed, wantSuppressed)
		}
	}
}

func TestDispatchLogSlotConcurrentBurstNeverLosesSuppressedOrDoubleEmits(t *testing.T) {
	var slot dispatchLogSlot
	t0 := time.Unix(1_700_000_000, 0)
	const goroutines, perGoroutine = 16, 100
	const callsPerWindow = goroutines * perGoroutine

	runWindow := func(at time.Time) (allowedCount int64, reportedSuppressed int64) {
		var allowed atomic.Int64
		var suppressed atomic.Int64
		start := make(chan struct{})
		var wg sync.WaitGroup
		for g := 0; g < goroutines; g++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				for i := 0; i < perGoroutine; i++ {
					if ok, sup := slot.allow(at); ok {
						allowed.Add(1)
						suppressed.Add(sup)
					}
				}
			}()
		}
		close(start)
		wg.Wait()
		return allowed.Load(), suppressed.Load()
	}

	allowed1, sup1 := runWindow(t0)
	if allowed1 != 1 {
		t.Fatalf("window 1 emitted %d times; want 1", allowed1)
	}
	if sup1 != 0 {
		t.Fatalf("window 1 first emission reported suppressed=%d; want 0", sup1)
	}
	if got := slot.suppressed.Load(); got != callsPerWindow-1 {
		t.Fatalf("window 1 stored suppressed=%d; want %d", got, callsPerWindow-1)
	}

	t1 := t0.Add(dispatchLogThrottleEvery)
	allowed2, sup2 := runWindow(t1)
	if allowed2 != 1 {
		t.Fatalf("window 2 emitted %d times; want 1", allowed2)
	}

	// Drain remaining suppressed counts on a quiet reopen.
	ok3, sup3 := slot.allow(t1.Add(dispatchLogThrottleEvery))
	if !ok3 {
		t.Fatal("window 3 reopen was not allowed")
	}
	wantTotalSuppressed := int64(2*callsPerWindow - 2)
	if got := sup1 + sup2 + sup3; got != wantTotalSuppressed {
		t.Fatalf("total reported suppressed = %d (w1=%d, w2=%d, w3=%d); want %d", got, sup1, sup2, sup3, wantTotalSuppressed)
	}
	if rem := slot.suppressed.Load(); rem != 0 {
		t.Fatalf("residual suppressed after drain = %d; want 0", rem)
	}
}

func TestDispatcherThrottlesBurstLogsAndKeepsMetrics(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	th := filterThresholds{
		backoffMinCount:          1,
		settle:                   2 * time.Minute,
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
	}
	disp, m, injectCount, _ := newCountingDispatcher(t, th)
	reasons := append([]string{"BackOff"}, scaleUpReasons...)
	disp.filter = newFilter(newFilterConfig(reasons, nil, nil, th))
	disp.filter.now = func() time.Time { return now }
	disp.now = func() time.Time { return now }
	disp.dedup.now = func() time.Time { return now }
	disp.settles = newSettleMemo(0, 24*time.Hour)
	disp.scaleUps = newScaleUpMemo(24*time.Hour, 0)
	disp.scaleUps.now = func() time.Time { return now }
	ctx := context.Background()

	// 1. SettleHold burst across 10 distinct pods.
	for i := 0; i < 10; i++ {
		ev := settleBackoff(now, 30*time.Second, 3)
		ev.Cluster = "c1"
		ev.Key.UID = fmt.Sprintf("settle-pod-%d", i)
		ev.Name = ev.Key.UID
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "held BackOff pod=default/settle-pod-"); got != 1 {
		t.Errorf("10 settle holds logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateSettle))); got != 10 {
		t.Errorf("events_filtered_total{gate=settle} = %v; want 10", got)
	}

	// 2. ScaleUpMark burst across 10 distinct pods (independent slot).
	for i := 0; i < 10; i++ {
		ev := autoscalerEvent(fmt.Sprintf("scale-pod-%d", i), reasonTriggeredScaleUp, now)
		ev.Cluster = "c1"
		ev.Name = ev.Key.UID
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "recorded TriggeredScaleUp pod=default/scale-pod-"); got != 1 {
		t.Errorf("10 scale-up marks logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateScaleUpMark))); got != 10 {
		t.Errorf("events_filtered_total{gate=scaleup_mark} = %v; want 10", got)
	}
	for i := 0; i < 10; i++ {
		if got := disp.scaleUps.Lookup("default", fmt.Sprintf("scale-pod-%d", i)).Verdict; got != scaleUpTriggered {
			t.Fatalf("scale-pod-%d verdict = %q; want %q", i, got, scaleUpTriggered)
		}
	}

	// 3. FailedScheduling hold burst across 10 distinct pods on two clusters
	// sharing one filter (mirroring multi-cluster fleet dispatchers).
	disp2 := &dispatcher{
		filter:      disp.filter,
		dedup:       disp.dedup,
		pullClasses: newPullClassMemo(0, 0),
		scaleUps:    newScaleUpMemo(24*time.Hour, 0),
		settles:     newSettleMemo(0, 24*time.Hour),
		injector:    disp.injector,
		metrics:     m,
		mode:        "per-incident",
		now:         func() time.Time { return now },
	}
	for i := 0; i < 5; i++ {
		disp.Dispatch(ctx, fsSighting(now, "c1", fmt.Sprintf("fs-pod-%d", i), 1))
		disp2.Dispatch(ctx, fsSighting(now, "c2", fmt.Sprintf("fs-pod-%d", i), 1))
	}
	// Plain accepted FailedScheduling during throttled window must not inflate suppressed.
	acceptedFS := failedSchedulingEvent("fs-accepted", 5, now)
	acceptedFS.Cluster = "c1"
	acceptedFS.Name = "fs-accepted"
	acceptedFS.FirstSeen = now.Add(-3 * time.Minute)
	disp.Dispatch(ctx, acceptedFS)
	if got := countLines(logs, "held FailedScheduling pod=default/fs-pod-"); got != 1 {
		t.Errorf("10 FailedScheduling holds across 2 clusters logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateFailedSchedulingMinCount))); got != 5 {
		t.Errorf("c1 events_filtered_total{gate=failedscheduling_min_count} = %v; want 5", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c2", "", "", string(gateFailedSchedulingMinCount))); got != 5 {
		t.Errorf("c2 events_filtered_total{gate=failedscheduling_min_count} = %v; want 5", got)
	}

	// 4. SettleRelease burst across 5 held pods (independent slot).
	for i := 0; i < 5; i++ {
		ev := settleBackoff(now, 3*time.Minute, 4)
		ev.Cluster = "c1"
		ev.Key.UID = fmt.Sprintf("settle-pod-%d", i)
		ev.Name = ev.Key.UID
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "settled BackOff pod=default/settle-pod-"); got != 1 {
		t.Errorf("5 settle releases logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.settleOutcomes.WithLabelValues("c1", "", "", "CrashLoopBackOff", settleOutcomeForwarded)); got != 5 {
		t.Errorf("settle_outcomes_total{outcome=forwarded} = %v; want 5", got)
	}
	if *injectCount != 6 { // 1 acceptedFS + 5 released settle pods
		t.Errorf("injectCount = %d; want 6", *injectCount)
	}

	// 5. DedupSuppress burst on an already-open incident (independent slot).
	for i := 0; i < 6; i++ {
		ev := settleBackoff(now, 3*time.Minute, 5+i)
		ev.Cluster = "c1"
		ev.Key.UID = "settle-pod-0"
		ev.Name = "settle-pod-0"
		disp.Dispatch(ctx, ev)
	}
	if got := countLines(logs, "dedup BackOff pod=default/settle-pod-0"); got != 1 {
		t.Errorf("6 dedup suppressions logged %d lines; want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsDedupSuppress.WithLabelValues("c1", "", "", "BackOff", "default")); got != 6 {
		t.Errorf("events_dedup_suppressed_total = %v; want 6", got)
	}

	// Advance clock to the exact throttle boundary and verify each slot emits
	// once with the exact [suppressed=N] count and resets.
	now = now.Add(dispatchLogThrottleEvery)
	disp.dedup, _ = newDedupCache(24*time.Hour, "")
	disp.dedup.now = func() time.Time { return now }

	evSettle := settleBackoff(now, 30*time.Second, 3)
	evSettle.Cluster = "c1"
	evSettle.Key.UID = "settle-pod-after"
	evSettle.Name = "settle-pod-after"
	disp.Dispatch(ctx, evSettle)

	evScale := autoscalerEvent("scale-pod-after", reasonTriggeredScaleUp, now)
	evScale.Cluster = "c1"
	evScale.Name = "scale-pod-after"
	disp.Dispatch(ctx, evScale)

	disp.Dispatch(ctx, fsSighting(now, "c1", "fs-pod-after", 1))

	evRelease := settleBackoff(now, 3*time.Minute, 4)
	evRelease.Cluster = "c1"
	evRelease.Key.UID = "settle-pod-5"
	evRelease.Name = "settle-pod-5"
	disp.Dispatch(ctx, evRelease)

	// Trigger one dedup duplicate after window reopen on settle-pod-5 (just opened above).
	evDedup := settleBackoff(now, 3*time.Minute, 5)
	evDedup.Cluster = "c1"
	evDedup.Key.UID = "settle-pod-5"
	evDedup.Name = "settle-pod-5"
	disp.Dispatch(ctx, evDedup)

	out := logs.String()
	wantSnippets := []string{
		"held BackOff pod=default/settle-pod-after (count=3, lasted 30s of the 2m0s settle period); not forwarded yet [suppressed=9]",
		"recorded TriggeredScaleUp pod=default/scale-pod-after as scale-up triggered (pod triggered scale-up); not forwarded [suppressed=9]",
		"held FailedScheduling pod=default/fs-pod-after (count=1 < 5, no autoscaler verdict on record) [suppressed=9]",
		"settled BackOff pod=default/settle-pod-5 (count=4, lasted 3m0s); forwarding [suppressed=4]",
		"dedup BackOff pod=default/settle-pod-5 (count=2, window active) [suppressed=5]",
	}
	for _, want := range wantSnippets {
		if !strings.Contains(out, want) {
			t.Errorf("missing expected throttled reopen log %q in:\n%s", want, out)
		}
	}
}

func TestDispatcherFailedSchedulingTwoLineFallbackAndBoundaryReopen(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	th := filterThresholds{
		failedSchedulingMinCount: 5,
		failedSchedulingMinSpan:  2 * time.Minute,
		scaleUpHold:              5 * time.Minute,
	}
	disp, m, _ := newScaleUpDispatcher(t, th, &now)
	ctx := context.Background()

	// A plain-accepted FailedScheduling on an idle slot notes zero lines and
	// must NOT claim the throttle window, so the first held event that follows
	// still emits immediately with no suppressed suffix.
	plainAccepted := failedSchedulingEvent("pod-accepted-idle", 5, now)
	plainAccepted.Cluster = "c1"
	plainAccepted.Name = "pod-accepted-idle"
	plainAccepted.FirstSeen = now.Add(-3 * time.Minute)
	disp.Dispatch(ctx, plainAccepted)
	if disp.filter.dispatchLogs[dispatchLogFailedScheduling].isThrottled(now) {
		t.Fatal("plain-accepted FailedScheduling claimed the throttle slot on an idle window")
	}

	// Open the FailedScheduling slot with pod-same.
	disp.Dispatch(ctx, fsSighting(now, "c1", "pod-same", 1))
	if strings.Contains(logs.String(), "[suppressed=") {
		t.Fatalf("first held FailedScheduling after idle accepted event carried suppressed suffix:\n%s", logs.String())
	}
	// Suppress 2 same-pod repeats + 2 keyless events (empty UID and empty Namespace).
	disp.Dispatch(ctx, fsSighting(now.Add(time.Second), "c1", "pod-same", 2))
	disp.Dispatch(ctx, fsSighting(now.Add(2*time.Second), "c1", "pod-same", 3))
	noUID := fsSighting(now.Add(3*time.Second), "c1", "", 1)
	noUID.Name = "keyless-uid"
	disp.Dispatch(ctx, noUID)
	noNS := fsSighting(now.Add(4*time.Second), "c1", "keyless-ns", 1)
	noNS.Namespace = ""
	disp.Dispatch(ctx, noNS)

	if got := countLines(logs, "held FailedScheduling"); got != 1 {
		t.Fatalf("5 FailedScheduling holds logged %d lines; want 1\n%s", got, logs.String())
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("c1", "", "", string(gateFailedSchedulingMinCount))); got != 5 {
		t.Fatalf("events_filtered_total{gate=failedscheduling_min_count} = %v; want 5", got)
	}

	// Reopen at exact boundary using the SAME pod with an expired scale-up hold
	// that notes two lines (past-hold fallback + count backstop). Line 0 must
	// carry [suppressed=4] and line 1 must emit without duplicating the suffix.
	markAt := now.Add(time.Minute)
	disp.scaleUps.Record("default", "pod-same", scaleUpTriggered, markAt)
	now = now.Add(dispatchLogThrottleEvery)
	fallbackEv := fsSighting(now, "c1", "pod-same", 2)
	disp.Dispatch(ctx, fallbackEv)

	out := logs.String()
	wantLine0 := "past the 5m0s hold; falling back to the count backstop [suppressed=4]"
	wantLine1 := "held FailedScheduling pod=default/pod-same (count=2 < 5, no autoscaler verdict on record)"
	if !strings.Contains(out, wantLine0) {
		t.Errorf("missing line 0 with suppressed suffix %q in:\n%s", wantLine0, out)
	}
	if !strings.Contains(out, wantLine1) {
		t.Errorf("missing line 1 %q in:\n%s", wantLine1, out)
	}
	if strings.Contains(out, wantLine1+" [suppressed=") {
		t.Errorf("line 1 duplicated [suppressed=N] suffix in:\n%s", out)
	}
}

func TestDispatcherConcurrentMultiClusterBurstUnderRace(t *testing.T) {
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

	const clusters, perCluster = 8, 50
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
			for i := 0; i < perCluster; i++ {
				d.Dispatch(ctx, fsSighting(t0, cname, fmt.Sprintf("fs-%d-%d", c, i), 1))
				settleEv := settleBackoff(t0, 30*time.Second, 3)
				settleEv.Cluster = cname
				settleEv.Key.UID = fmt.Sprintf("settle-%d-%d", c, i)
				settleEv.Name = settleEv.Key.UID
				d.Dispatch(ctx, settleEv)
				markEv := autoscalerEvent(fmt.Sprintf("mark-%d-%d", c, i), reasonTriggeredScaleUp, t0)
				markEv.Cluster = cname
				markEv.Name = markEv.Key.UID
				d.Dispatch(ctx, markEv)
			}
		}(c)
	}
	close(start)
	wg.Wait()

	if got := countLines(logs, "held FailedScheduling"); got != 1 {
		t.Errorf("concurrent FailedScheduling burst logged %d lines; want 1", got)
	}
	if got := countLines(logs, "held BackOff"); got != 1 {
		t.Errorf("concurrent SettleHold burst logged %d lines; want 1", got)
	}
	if got := countLines(logs, "recorded TriggeredScaleUp"); got != 1 {
		t.Errorf("concurrent ScaleUpMark burst logged %d lines; want 1", got)
	}

	// Reopen window and verify exact suppressed counts match (clusters*perCluster - 1).
	t1 := t0.Add(dispatchLogThrottleEvery)
	clockNs.Store(t1.UnixNano())
	dispatchers[0].Dispatch(ctx, fsSighting(t1, "c-0", "fs-reopen", 1))
	reopenSettle := settleBackoff(t1, 30*time.Second, 3)
	reopenSettle.Cluster = "c-0"
	reopenSettle.Key.UID = "settle-reopen"
	reopenSettle.Name = "settle-reopen"
	dispatchers[0].Dispatch(ctx, reopenSettle)
	reopenMark := autoscalerEvent("mark-reopen", reasonTriggeredScaleUp, t1)
	reopenMark.Cluster = "c-0"
	reopenMark.Name = "mark-reopen"
	dispatchers[0].Dispatch(ctx, reopenMark)

	wantSup := fmt.Sprintf("[suppressed=%d]", clusters*perCluster-1)
	out := logs.String()
	if got := strings.Count(out, wantSup); got != 3 {
		t.Errorf("expected 3 reopen lines with %s, got %d in:\n%s", wantSup, got, out)
	}
}

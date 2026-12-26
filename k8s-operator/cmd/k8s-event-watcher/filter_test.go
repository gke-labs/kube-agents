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
	"testing"
	"time"
)

func TestFilterDecide(t *testing.T) {
	tests := []struct {
		name       string
		reasons    []string
		allowedNS  []string
		excludedNS []string
		minCount   int
		backoffMin int
		pullMin    int
		event      TriageEvent
		wantGate   filterGate
	}{
		{
			name:     "default config accepts standard reasons",
			event:    TriageEvent{Key: EventKey{Reason: "CrashLoopBackOff"}, Namespace: "default"},
			wantGate: gateAccepted,
		},
		{
			name:     "filters out unlisted reasons",
			event:    TriageEvent{Key: EventKey{Reason: "SomeRandomReason"}, Namespace: "default"},
			wantGate: gateReason,
		},
		{
			// A Config Connector resource that cannot apply records only this
			// event; the default list carries it so the event path hears it.
			name:     "default config accepts a Config Connector reconcile failure",
			event:    TriageEvent{Key: EventKey{Reason: "UpdateFailed"}, Namespace: "config-control", Count: 1},
			wantGate: gateAccepted,
		},
		{
			name:     "default config does not accept a Config Connector normal state",
			event:    TriageEvent{Key: EventKey{Reason: "UpToDate"}, Namespace: "config-control"},
			wantGate: gateReason,
		},
		{
			name:       "filters out excluded namespace",
			excludedNS: []string{"kube-system"},
			event:      TriageEvent{Key: EventKey{Reason: "CrashLoopBackOff"}, Namespace: "kube-system"},
			wantGate:   gateNamespaceExcluded,
		},
		{
			name:      "accepts allowed namespace if listed",
			allowedNS: []string{"prod"},
			event:     TriageEvent{Key: EventKey{Reason: "CrashLoopBackOff"}, Namespace: "prod"},
			wantGate:  gateAccepted,
		},
		{
			name:      "rejects non-allowed namespace if allowed list is non-empty",
			allowedNS: []string{"prod"},
			event:     TriageEvent{Key: EventKey{Reason: "CrashLoopBackOff"}, Namespace: "staging"},
			wantGate:  gateNamespaceNotAllowed,
		},
		{
			name:     "unhealthy event below min count is rejected",
			minCount: 3,
			event:    TriageEvent{Key: EventKey{Reason: "Unhealthy"}, Namespace: "default", Count: 2},
			wantGate: gateUnhealthyMinCount,
		},
		{
			name:     "unhealthy event at or above min count is accepted",
			minCount: 3,
			event:    TriageEvent{Key: EventKey{Reason: "Unhealthy"}, Namespace: "default", Count: 3},
			wantGate: gateAccepted,
		},

		// Crash-loop leading-edge debounce. kubelet's repeating crash-loop signal
		// arrives as Reason=BackOff, so the gate has to match the canonical family
		// rather than the wire reason — and must leave the image-pull half of that
		// same wire reason alone.
		{
			name:       "transient crash-loop backoff below min count is held",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container app in pod api-7d9f",
				Count:     1,
			},
			wantGate: gateBackoffMinCount,
		},
		{
			name:       "sustained crash-loop backoff at min count fires",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container app in pod api-7d9f",
				Count:     3,
			},
			wantGate: gateAccepted,
		},
		{
			name:       "wire reason CrashLoopBackOff is gated too",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "CrashLoopBackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container",
				Count:     2,
			},
			wantGate: gateBackoffMinCount,
		},
		{
			name:       "image-pull backoff is exempt from the crash-loop gate",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   `Back-off pulling image "example.com/app:nope"`,
				Count:     1,
			},
			wantGate: gateAccepted,
		},
		{
			name:       "ImagePullBackOff is exempt from the crash-loop gate",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Count:     1,
			},
			wantGate: gateAccepted,
		},
		{
			name:       "backoff-min-count of 1 restores firing on the first event",
			backoffMin: 1,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container",
				Count:     1,
			},
			wantGate: gateAccepted,
		},
		{
			name:       "crash-loop event with no Event.Count fails open",
			backoffMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container",
				Count:     0,
			},
			wantGate: gateAccepted,
		},

		// Image-pull transient debounce. Keyed on the class the dispatcher
		// resolved, not on the message: the back-off event carries no cause.
		{
			name:    "retryable pull failure below min count is held",
			pullMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Message:   `Back-off pulling image "us-docker.pkg.dev/p/r/app:v1"`,
				Count:     1,
				PullClass: pullClassRetryable,
			},
			wantGate: gateImagePullTransient,
		},
		{
			name:    "retryable pull failure at min count fires",
			pullMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Message:   `Back-off pulling image "us-docker.pkg.dev/p/r/app:v1"`,
				Count:     3,
				PullClass: pullClassRetryable,
			},
			wantGate: gateAccepted,
		},
		{
			name:    "terminal pull failure fires on the first event",
			pullMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Message:   `Back-off pulling image "us-docker.pkg.dev/p/r/app:nope"`,
				Count:     1,
				PullClass: pullClassTerminal,
			},
			wantGate: gateAccepted,
		},
		{
			name:    "unclassified pull failure fires on the first event",
			pullMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Message:   `Back-off pulling image "us-docker.pkg.dev/p/r/app:v1"`,
				Count:     1,
			},
			wantGate: gateAccepted,
		},
		{
			name:    "retryable pull failure with no Event.Count fails open",
			pullMin: 3,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Count:     0,
				PullClass: pullClassRetryable,
			},
			wantGate: gateAccepted,
		},
		{
			name:    "imagepull-transient-min-count of 1 restores firing on the first event",
			pullMin: 1,
			event: TriageEvent{
				Key:       EventKey{Reason: "ImagePullBackOff"},
				Namespace: "default",
				Count:     1,
				PullClass: pullClassRetryable,
			},
			wantGate: gateAccepted,
		},
		{
			// A retryable class must not leak the pull gate onto an unrelated
			// family: only the pull gate reads PullClass, and only pull events
			// ever have it set.
			name:       "crash-loop gate wins over the pull gate for a crash loop",
			backoffMin: 3,
			pullMin:    3,
			event: TriageEvent{
				Key:       EventKey{Reason: "BackOff"},
				Namespace: "default",
				Message:   "Back-off restarting failed container",
				Count:     1,
				PullClass: pullClassRetryable,
			},
			wantGate: gateBackoffMinCount,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			cfg := newFilterConfig(tc.reasons, tc.allowedNS, tc.excludedNS, filterThresholds{
				unhealthyMinCount:          tc.minCount,
				backoffMinCount:            tc.backoffMin,
				imagePullTransientMinCount: tc.pullMin,
			})
			f := newFilter(cfg)
			if gate := f.Decide(tc.event); gate != tc.wantGate {
				t.Errorf("Decide(%+v) = %q; want %q", tc.event, gate, tc.wantGate)
			}
		})
	}
}

// TestFilterDecideFailedScheduling walks the gate that keeps FailedScheduling
// from opening a card per routine scale-up. The clock is pinned so the hold
// and the staleness check age against known values.
func TestFilterDecideFailedScheduling(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	// Stamped as the informer stamps every event, with a span that already
	// meets the minimum, so a case reaches the span check only when it sets
	// one of its own (lasting).
	fs := func(count int, mark scaleUpMark) TriageEvent {
		return TriageEvent{
			Key:       EventKey{UID: "pod-1", Reason: "FailedScheduling"},
			Namespace: "default",
			Name:      "api",
			Message:   "0/3 nodes are available: 3 Insufficient cpu.",
			FirstSeen: now.Add(-defaultFailedSchedulingMinSpan),
			LastSeen:  now,
			Count:     count,
			ScaleUp:   mark,
		}
	}
	triggered := func(age time.Duration) scaleUpMark {
		return scaleUpMark{Verdict: scaleUpTriggered, At: now.Add(-age)}
	}
	// A pod cluster-autoscaler has kept retrying: its first TriggeredScaleUp
	// firstAge ago and its latest lastAge ago, as the memo returns it.
	retried := func(firstAge, lastAge time.Duration) scaleUpMark {
		return scaleUpMark{Verdict: scaleUpTriggered, At: now.Add(-lastAge), FirstAt: now.Add(-firstAge)}
	}
	declined := func(age time.Duration) scaleUpMark {
		return scaleUpMark{Verdict: scaleUpDeclined, At: now.Add(-age)}
	}
	stale := fs(9, scaleUpMark{})
	stale.LastSeen = now.Add(-failedSchedulingStaleAfter - time.Second)
	untimed := fs(2, scaleUpMark{})
	untimed.LastSeen = time.Time{}
	unstamped := fs(5, scaleUpMark{})
	unstamped.FirstSeen, unstamped.LastSeen = time.Time{}, time.Time{}
	staleButDeclined := fs(9, declined(time.Minute))
	staleButDeclined.LastSeen = now.Add(-failedSchedulingStaleAfter - time.Second)
	untimedWithMark := func(mark scaleUpMark) TriageEvent {
		ev := fs(1, mark)
		ev.LastSeen = time.Time{}
		return ev
	}
	// Moves the sighting and keeps its span.
	sightedAt := func(ev TriageEvent, at time.Time) TriageEvent {
		ev.FirstSeen = at.Add(-ev.LastSeen.Sub(ev.FirstSeen))
		ev.LastSeen = at
		return ev
	}
	// What an Autopilot cluster with no user workloads emits for GKE's own
	// system pods: kube-scheduler's no-nodes text on a cluster discovery
	// described as Autopilot, and whatever NAP has said about the pod —
	// nothing, on a real one. The reporter is set to "default-scheduler"
	// because that is what twelve of the fifteen pending system pods on a
	// measured zero-node Autopilot cluster report, the kube-system addons
	// being pinned to it; the gate must not depend on the other one.
	autopilot := func(count int, mark scaleUpMark) TriageEvent {
		ev := fs(count, mark)
		ev.Namespace = "kube-system"
		ev.Name = "kube-dns-5dd46df686-p68z4"
		ev.Reporter = "default-scheduler"
		ev.Message = noNodesAvailableMessage
		ev.Autopilot = true
		return ev
	}
	onStandard := func(ev TriageEvent) TriageEvent {
		ev.Autopilot = false
		return ev
	}
	reportedBy := func(ev TriageEvent, reporter string) TriageEvent {
		ev.Reporter = reporter
		return ev
	}
	saying := func(ev TriageEvent, message string) TriageEvent {
		ev.Message = message
		return ev
	}
	lasting := func(ev TriageEvent, span time.Duration) TriageEvent {
		ev.FirstSeen = ev.LastSeen.Add(-span)
		return ev
	}
	// A pod evicted by a node scale-down, as seen live: the drain records no
	// autoscaler verdict, and the scheduler's retries on each cluster change
	// took the event to count five three seconds after its first attempt.
	scaleDown := func(count int, span time.Duration) TriageEvent {
		ev := saying(fs(count, scaleUpMark{}), "0/3 nodes are available: 1 Insufficient memory, 1 node(s) had untolerated taint(s), 1 node(s) were unschedulable.")
		return lasting(ev, span)
	}

	tests := []struct {
		name        string
		minCount    int
		minSpan     time.Duration
		hold        time.Duration
		disableHold bool
		event       TriageEvent
		wantGate    filterGate
	}{
		// The count backstop, with no autoscaler verdict on record.
		{name: "count 1 is held", event: fs(1, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},
		{name: "count 2 is held", event: fs(2, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},
		{name: "count 3 is held", event: fs(3, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},
		{name: "count 4 is held", event: fs(4, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},
		{name: "count 5 fires", event: fs(5, scaleUpMark{}), wantGate: gateAccepted},
		{name: "count 0 fails open", event: fs(0, scaleUpMark{}), wantGate: gateAccepted},
		{name: "threshold 1 with the span off fires on the first event", minCount: 1, minSpan: -1, event: lasting(fs(1, scaleUpMark{}), 0), wantGate: gateAccepted},
		{name: "threshold 1 alone holds the first event on its span", minCount: 1, event: lasting(fs(1, scaleUpMark{}), 0), wantGate: gateFailedSchedulingMinSpan},
		{name: "an explicit threshold is honoured", minCount: 8, event: fs(7, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},

		// Past the count, the sightings must span --failedscheduling-min-span.
		{name: "a scale-down burst past the count is held on its span", event: scaleDown(5, 3*time.Second), wantGate: gateFailedSchedulingMinSpan},
		{name: "a span just short of the minimum is held", event: scaleDown(50, defaultFailedSchedulingMinSpan-time.Second), wantGate: gateFailedSchedulingMinSpan},
		{name: "a span at the minimum fires", event: scaleDown(5, defaultFailedSchedulingMinSpan), wantGate: gateAccepted},
		{name: "a pod still pending at the next flush fires", event: scaleDown(6, 5*time.Minute), wantGate: gateAccepted},
		{name: "the count is checked before the span", event: scaleDown(4, 10*time.Minute), wantGate: gateFailedSchedulingMinCount},
		{name: "an explicit span is honoured", minSpan: 5 * time.Minute, event: scaleDown(5, 4*time.Minute), wantGate: gateFailedSchedulingMinSpan},
		{name: "the span off restores the count alone", minSpan: -1, event: scaleDown(5, 3*time.Second), wantGate: gateAccepted},
		{name: "missing stamps fail open", event: unstamped, wantGate: gateAccepted},
		{name: "a decline passes a short span", event: lasting(fs(1, declined(time.Second)), 3*time.Second), wantGate: gateAccepted},
		{name: "a live scale-up holds a short span on its own terms", event: lasting(fs(5, triggered(time.Minute)), 3*time.Second), wantGate: gateScaleUpHold},
		{name: "a scale-up past the hold passes a short span", event: lasting(fs(5, triggered(defaultScaleUpHold+time.Second)), 3*time.Second), wantGate: gateAccepted},
		{name: "a stale short span is held as stale", event: lasting(sightedAt(fs(5, scaleUpMark{}), now.Add(-failedSchedulingStaleAfter-time.Second)), 3*time.Second), wantGate: gateFailedSchedulingStale},

		// A live TriggeredScaleUp holds regardless of count; past the hold
		// the event passes at any count and any span.
		{name: "triggered mark holds count 5", event: fs(5, triggered(time.Minute)), wantGate: gateScaleUpHold},
		{name: "triggered mark holds count 50", event: fs(50, triggered(14*time.Minute)), wantGate: gateScaleUpHold},
		{name: "triggered mark 14m59s old still holds", event: fs(5, triggered(defaultScaleUpHold-time.Second)), wantGate: gateScaleUpHold},
		{name: "triggered mark at the hold boundary still holds", event: fs(5, triggered(defaultScaleUpHold)), wantGate: gateScaleUpHold},
		{name: "a scale-up past the hold fires at the count", event: fs(5, triggered(defaultScaleUpHold+time.Second)), wantGate: gateAccepted},
		{name: "a scale-up past the hold fires below the count", event: fs(2, triggered(defaultScaleUpHold+time.Second)), wantGate: gateAccepted},
		{name: "a scale-up past the hold fires an uncounted event", event: fs(0, triggered(defaultScaleUpHold+time.Second)), wantGate: gateAccepted},
		{name: "a shorter hold expires sooner", hold: time.Minute, event: fs(5, triggered(2*time.Minute)), wantGate: gateAccepted},

		// The hold runs from the pod's first TriggeredScaleUp, not its latest:
		// a pod the autoscaler keeps retrying is held for the hold and then
		// fires, with the latest retry seconds old, at count 1 (the
		// scheduler's message changed and started a new object) and on a
		// span of seconds.
		{name: "a retry loop 14m59s from its first attempt is held", event: lasting(fs(1, retried(defaultScaleUpHold-time.Second, 10*time.Second)), 3*time.Second), wantGate: gateScaleUpHold},
		{name: "a retry loop 15m00s from its first attempt is held", event: lasting(fs(1, retried(defaultScaleUpHold, 10*time.Second)), 3*time.Second), wantGate: gateScaleUpHold},
		{name: "a retry loop 15m01s from its first attempt fires at count 1 on a short span", event: lasting(fs(1, retried(defaultScaleUpHold+time.Second, 10*time.Second)), 3*time.Second), wantGate: gateAccepted},
		{name: "a retry loop past the hold fires past the count on a short span", event: lasting(fs(5, retried(defaultScaleUpHold+time.Second, 10*time.Second)), 3*time.Second), wantGate: gateAccepted},
		{name: "a retry loop past the hold fires below the count on a full span", event: fs(2, retried(defaultScaleUpHold+time.Second, 10*time.Second)), wantGate: gateAccepted},
		{name: "a retry loop an hour long fires", event: fs(50, retried(time.Hour, time.Second)), wantGate: gateAccepted},
		{name: "a shorter hold counts from the first attempt too: before it", hold: time.Minute, event: fs(1, retried(time.Minute-time.Second, time.Second)), wantGate: gateScaleUpHold},
		{name: "a shorter hold counts from the first attempt too: at it", hold: time.Minute, event: fs(1, retried(time.Minute, time.Second)), wantGate: gateScaleUpHold},
		{name: "a shorter hold counts from the first attempt too: past it", hold: time.Minute, event: fs(1, retried(time.Minute+time.Second, time.Second)), wantGate: gateAccepted},
		// The 30-minute series refresh of an events.k8s.io/v1 recorder (GKE
		// Standard): the scheduler's first attempt at minute 0 and the next
		// sighting at minute 30, at series count 2, with the autoscaler
		// retrying every minute in between. It fires at the refresh.
		{name: "a retry loop at the standard series refresh fires", event: lasting(fs(2, retried(30*time.Minute, time.Minute)), 30*time.Minute), wantGate: gateAccepted},
		// The staleness check still runs first: a retry loop does not make an
		// event the scheduler stopped re-emitting current.
		{name: "a stale event in a retry loop is held as stale", event: sightedAt(fs(9, retried(time.Hour, time.Minute)), now.Add(-failedSchedulingStaleAfter-time.Second)), wantGate: gateFailedSchedulingStale},
		// A replay is aged against its sighting: an event sighted within the
		// hold of the first attempt is held however long the loop ran after.
		{name: "a replayed event sighted 14m59s after the first attempt is held", event: sightedAt(fs(9, retried(25*time.Minute, time.Minute)), now.Add(-10*time.Minute-time.Second)), wantGate: gateScaleUpHold},
		{name: "a replayed event sighted 15m00s after the first attempt is held", event: sightedAt(fs(9, retried(25*time.Minute, time.Minute)), now.Add(-10*time.Minute)), wantGate: gateScaleUpHold},
		{name: "a replayed event sighted 15m01s after the first attempt passes", event: sightedAt(fs(1, retried(25*time.Minute, time.Minute)), now.Add(-10*time.Minute+time.Second)), wantGate: gateAccepted},
		// An untimed FailedScheduling (LastSeen zero) is aged against now from FirstAt.
		{name: "an untimed event in a retry loop 14m59s after the first attempt is held", event: untimedWithMark(retried(defaultScaleUpHold-time.Second, time.Second)), wantGate: gateScaleUpHold},
		{name: "an untimed event in a retry loop 15m00s after the first attempt is held", event: untimedWithMark(retried(defaultScaleUpHold, time.Second)), wantGate: gateScaleUpHold},
		{name: "an untimed event in a retry loop 15m01s after the first attempt passes", event: untimedWithMark(retried(defaultScaleUpHold+time.Second, time.Second)), wantGate: gateAccepted},

		// The mark is aged against the event's own sighting, not the clock.
		// After a restart the informer replays a scheduled pod's last
		// FailedScheduling with its sighting fixed at the end of the
		// scale-up; judged by the clock the mark has expired while the
		// sighting is not yet stale, and the count would fire.
		{name: "replayed event sighted inside the hold is held after the mark has aged past it", event: sightedAt(fs(5, triggered(defaultScaleUpHold+time.Second)), now.Add(-14*time.Minute)), wantGate: gateScaleUpHold},
		{name: "replayed event sighted just inside the hold is held however old the mark", event: sightedAt(fs(50, triggered(defaultScaleUpHold+14*time.Minute)), now.Add(-14*time.Minute)), wantGate: gateScaleUpHold},
		{name: "replayed event sighted past the hold passes", event: sightedAt(fs(5, triggered(defaultScaleUpHold+time.Minute)), now.Add(-30*time.Second)), wantGate: gateAccepted},
		{name: "replayed event sighted past the hold passes below the count", event: sightedAt(fs(1, triggered(defaultScaleUpHold+time.Minute)), now.Add(-30*time.Second)), wantGate: gateAccepted},
		{name: "event sighted before its mark is held", event: sightedAt(fs(5, triggered(time.Minute)), now.Add(-2*time.Minute)), wantGate: gateScaleUpHold},

		// NotTriggerScaleUp short-circuits the count.
		{name: "declined mark passes count 1", event: fs(1, declined(time.Second)), wantGate: gateAccepted},
		{name: "declined mark passes count 0", event: fs(0, declined(time.Second)), wantGate: gateAccepted},
		{name: "declined mark passes however old", event: fs(1, declined(23*time.Hour)), wantGate: gateAccepted},
		{name: "declined mark passes an untimed event", event: untimedWithMark(declined(time.Minute)), wantGate: gateAccepted},

		// The verdict qualifies only a sighting made later than it. After a
		// restart the informer replays the object the scheduler last bumped
		// before the autoscaler ruled; for a pod placed or deleted before the
		// next retry it is the only one, and passing it on the decline would
		// open a card for a pod that is no longer pending. The core/v1
		// recorder stamps to the second and a fast autoscaler declines in the
		// second of the attempt that drew it, so an equal timestamp is that
		// attempt, not a retry.
		{name: "event sighted before its decline falls through to the count and is held", event: sightedAt(fs(1, declined(time.Minute)), now.Add(-2*time.Minute)), wantGate: gateFailedSchedulingMinCount},
		{name: "event sighted before its decline falls through to the count and fires", event: sightedAt(fs(5, declined(time.Minute)), now.Add(-2*time.Minute)), wantGate: gateAccepted},
		{name: "event sighted in the second of its decline is the attempt that drew it and is held", event: sightedAt(fs(1, declined(2*time.Minute)), now.Add(-2*time.Minute)), wantGate: gateFailedSchedulingMinCount},
		{name: "event sighted a second after its decline passes", event: sightedAt(fs(1, declined(2*time.Minute)), now.Add(-2*time.Minute+time.Second)), wantGate: gateAccepted},
		// An events.k8s.io/v1 sighting carries microseconds; the autoscaler's
		// core/v1 stamp is whole seconds. Both are read to the second, so a
		// sighting 400ms into the decline's second is still that attempt.
		{name: "microsecond sighting in the second of its decline is the attempt that drew it and is held", event: sightedAt(fs(1, declined(2*time.Minute)), now.Add(-2*time.Minute+400*time.Millisecond)), wantGate: gateFailedSchedulingMinCount},
		{name: "microsecond sighting in the second after its decline passes", event: sightedAt(fs(1, declined(2*time.Minute)), now.Add(-2*time.Minute+time.Second+400*time.Millisecond)), wantGate: gateAccepted},
		{name: "microsecond sighting before a decline read as now, in its second, is held", event: sightedAt(fs(1, declined(2*time.Minute-700*time.Millisecond)), now.Add(-2*time.Minute+400*time.Millisecond)), wantGate: gateFailedSchedulingMinCount},

		// An event the scheduler stopped re-emitting describes a pod that is
		// no longer pending, whatever the count or the marks say.
		{name: "stale event is held at any count", event: stale, wantGate: gateFailedSchedulingStale},
		{name: "stale event is held despite a decline", event: staleButDeclined, wantGate: gateFailedSchedulingStale},
		{name: "unknown timestamp is not stale", event: untimed, wantGate: gateFailedSchedulingMinCount},

		// An Autopilot cluster scaled to zero nodes. The scheduler retries
		// GKE's own system pods forever, so the count backstop is what the
		// hold has to beat: held at any count, including one past the
		// threshold and one high enough that the cards on staging opened.
		{name: "autopilot scale-to-zero is held past the count backstop", event: autopilot(50, scaleUpMark{}), wantGate: gateAutopilotScaleToZero},
		{name: "autopilot scale-to-zero is held at the count backstop", event: autopilot(5, scaleUpMark{}), wantGate: gateAutopilotScaleToZero},
		{name: "autopilot scale-to-zero is held below the count backstop", event: autopilot(1, scaleUpMark{}), wantGate: gateAutopilotScaleToZero},
		{name: "autopilot scale-to-zero is held on an uncounted event", event: autopilot(0, scaleUpMark{}), wantGate: gateAutopilotScaleToZero},
		{name: "autopilot scale-to-zero is held before the span check", event: lasting(autopilot(50, scaleUpMark{}), 3*time.Second), wantGate: gateAutopilotScaleToZero},
		{name: "surrounding whitespace does not defeat the message match", event: saying(autopilot(50, scaleUpMark{}), " "+noNodesAvailableMessage+"\n"), wantGate: gateAutopilotScaleToZero},

		// All three conditions are required. Zero nodes on Standard is a fault
		// and still fires; a pod that does not fit the nodes there are carries
		// a fit error, not the no-nodes text.
		{name: "a standard cluster with no nodes still fires", event: onStandard(autopilot(50, scaleUpMark{})), wantGate: gateAccepted},
		{name: "a fit error on an autopilot cluster still fires", event: saying(autopilot(50, scaleUpMark{}), "0/3 nodes are available: 3 Insufficient cpu."), wantGate: gateAccepted},
		{name: "a message that merely quotes the no-nodes text still fires", event: saying(autopilot(50, scaleUpMark{}), "scheduler said \"no nodes available to schedule pods\" earlier"), wantGate: gateAccepted},

		// The reporter decides nothing here, which is the correction to the
		// first cut: on Autopilot the kube-system addons are pinned to
		// "default-scheduler" and only the pods outside it report the
		// Autopilot scheduler, so keying on the reporter held three of the
		// fifteen pods measured on a real cluster and passed the rest.
		{name: "the autopilot scheduler's own pods are held", event: reportedBy(autopilot(50, scaleUpMark{}), "gke.io/optimize-utilization-scheduler"), wantGate: gateAutopilotScaleToZero},
		{name: "an unreported no-nodes event on autopilot is held", event: reportedBy(autopilot(50, scaleUpMark{}), ""), wantGate: gateAutopilotScaleToZero},
		{name: "the autopilot scheduler on a standard cluster still fires", event: reportedBy(onStandard(autopilot(50, scaleUpMark{})), "gke.io/optimize-utilization-scheduler"), wantGate: gateAccepted},

		// The autoscaler's verdicts outrank the hold, because a verdict means
		// NAP is managing the pod: the hold reaches only pods it has ignored.
		{name: "a decline passes an autopilot no-nodes event", event: autopilot(1, declined(time.Minute)), wantGate: gateAccepted},
		{name: "a live scale-up holds an autopilot no-nodes event on its own terms", event: autopilot(50, triggered(time.Minute)), wantGate: gateScaleUpHold},
		{name: "a scale-up past the hold passes an autopilot no-nodes event", event: autopilot(50, triggered(defaultScaleUpHold+time.Second)), wantGate: gateAccepted},
		{name: "a scale-up past the hold passes an autopilot no-nodes event below the count", event: autopilot(1, triggered(defaultScaleUpHold+time.Second)), wantGate: gateAccepted},
		{name: "a retry loop before the hold holds an autopilot no-nodes event from its first attempt", event: autopilot(50, retried(defaultScaleUpHold-time.Second, time.Second)), wantGate: gateScaleUpHold},
		{name: "a retry loop at the hold holds an autopilot no-nodes event from its first attempt", event: autopilot(50, retried(defaultScaleUpHold, time.Second)), wantGate: gateScaleUpHold},
		{name: "a retry loop past the hold passes an autopilot no-nodes event", event: autopilot(50, retried(defaultScaleUpHold+time.Second, time.Second)), wantGate: gateAccepted},

		// The staleness check runs first, so a replayed event from a cluster
		// that has since scaled up is held as stale rather than as autopilot.
		{name: "a stale autopilot event is held as stale", event: sightedAt(autopilot(50, scaleUpMark{}), now.Add(-failedSchedulingStaleAfter-time.Second)), wantGate: gateFailedSchedulingStale},

		// The opt-out restores the count backstop and nothing else.
		{name: "the opt-out fires an autopilot event past the backstop", disableHold: true, event: autopilot(50, scaleUpMark{}), wantGate: gateAccepted},
		{name: "the opt-out still holds an autopilot event below the backstop", disableHold: true, event: autopilot(1, scaleUpMark{}), wantGate: gateFailedSchedulingMinCount},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			// scaleUpReasons, not nil: the Autopilot hold switches itself off
			// unless both autoscaler reasons are on the allow-list, because
			// only then can "no verdict on record" mean the autoscaler was
			// silent rather than unheard. nil here falls back to
			// defaultReasons, which carries neither, and every autopilot case
			// below would be exercising the disabled path by accident.
			f := newFilter(newFilterConfig(scaleUpReasons, nil, nil, filterThresholds{
				failedSchedulingMinCount:        tc.minCount,
				failedSchedulingMinSpan:         tc.minSpan,
				scaleUpHold:                     tc.hold,
				disableAutopilotScaleToZeroHold: tc.disableHold,
			}))
			f.now = func() time.Time { return now }
			if gate := f.Decide(tc.event); gate != tc.wantGate {
				t.Errorf("Decide(count=%d, mark=%+v, lastSeen=%v) = %q; want %q", tc.event.Count, tc.event.ScaleUp, tc.event.LastSeen, gate, tc.wantGate)
			}
		})
	}
}

// TestAutopilotHoldNeedsTheAutoscalerReasons pins that the hold switches itself
// off unless the watcher can actually hear a cluster-autoscaler verdict.
//
// The hold reads "no verdict on record" as "the autoscaler is ignoring this
// pod", and a verdict only reaches the memo through an event whose reason is
// allowed — RecordScaleUpMark admits one only when Decide returns
// gateScaleUpMark, and Decide stops a disallowed reason at gateReason first.
// With the marks off the list every Autopilot no-nodes event looks unruled,
// including a pod the autoscaler declined, and the hold has no count or
// deadline to release it. defaultReasons carries neither mark, so the binary's
// own default --reason is one of the configurations this covers.
func TestAutopilotHoldNeedsTheAutoscalerReasons(t *testing.T) {
	// A pod NAP has actually declined, on an Autopilot cluster with no nodes:
	// the case that must still open a card however the reasons are configured.
	declined := TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: reasonFailedScheduling},
		Namespace: "team-a",
		Name:      "api",
		Message:   noNodesAvailableMessage,
		Autopilot: true,
		Count:     50,
		LastSeen:  time.Unix(1_700_000_000, 0),
	}

	for _, tc := range []struct {
		name     string
		reasons  []string
		wantHold bool
	}{
		{name: "both marks allowed", reasons: scaleUpReasons, wantHold: true},
		{name: "no marks allowed", reasons: []string{reasonFailedScheduling}, wantHold: false},
		{name: "only the trigger allowed", reasons: []string{reasonFailedScheduling, reasonTriggeredScaleUp}, wantHold: false},
		{name: "only the decline allowed", reasons: []string{reasonFailedScheduling, reasonNotTriggerScaleUp}, wantHold: false},
		{name: "the shipped defaults carry neither", reasons: nil, wantHold: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := newFilterConfig(tc.reasons, nil, nil, filterThresholds{})
			if cfg.autopilotScaleToZeroHold != tc.wantHold {
				t.Fatalf("autopilotScaleToZeroHold = %t; want %t", cfg.autopilotScaleToZeroHold, tc.wantHold)
			}

			// The consequence, not just the flag: with the hold off, the
			// declined pod reaches the count backstop and fires, which is
			// what it did before this gate existed.
			f := newFilter(cfg)
			f.now = func() time.Time { return declined.LastSeen }
			gate := f.Decide(declined)
			want := gateAutopilotScaleToZero
			if !tc.wantHold {
				want = gateAccepted
			}
			if gate != want {
				t.Errorf("Decide(declined-looking pod) = %q; want %q", gate, want)
			}
		})
	}
}

// TestFilterDecideScaleUpMarks pins how the two autoscaler reasons move through
// the gates: admitted by --reason they stop at gateScaleUpMark, so they are
// counted and recorded but never forwarded; left off it, or in an excluded
// namespace, they stop earlier and the dispatcher records nothing.
func TestFilterDecideScaleUpMarks(t *testing.T) {
	mark := func(reason, ns string) TriageEvent {
		return TriageEvent{Key: EventKey{UID: "pod-1", Reason: reason}, Namespace: ns, Type: "Normal", Count: 1, Reporter: scaleUpReporter}
	}
	reportedBy := func(ev TriageEvent, reporter string) TriageEvent {
		ev.Reporter = reporter
		return ev
	}
	tests := []struct {
		name       string
		reasons    []string
		excludedNS []string
		event      TriageEvent
		wantGate   filterGate
	}{
		{name: "TriggeredScaleUp on the list is a mark", reasons: []string{"FailedScheduling", "TriggeredScaleUp", "NotTriggerScaleUp"}, event: mark("TriggeredScaleUp", "default"), wantGate: gateScaleUpMark},
		{name: "NotTriggerScaleUp on the list is a mark", reasons: []string{"FailedScheduling", "TriggeredScaleUp", "NotTriggerScaleUp"}, event: mark("NotTriggerScaleUp", "default"), wantGate: gateScaleUpMark},
		{name: "TriggeredScaleUp off the list is dropped by reason", reasons: []string{"FailedScheduling"}, event: mark("TriggeredScaleUp", "default"), wantGate: gateReason},
		{name: "a mark from an excluded namespace stops at the namespace gate", reasons: []string{"FailedScheduling", "NotTriggerScaleUp"}, excludedNS: []string{"kube-system"}, event: mark("NotTriggerScaleUp", "kube-system"), wantGate: gateNamespaceExcluded},
		{name: "the default list carries neither mark", event: mark("NotTriggerScaleUp", "default"), wantGate: gateReason},
		// The reason alone is not a verdict: a mark that names another reporter,
		// or none, is dropped before the dispatcher records anything.
		{name: "a TriggeredScaleUp from another reporter is not a mark", reasons: scaleUpReasons, event: reportedBy(mark("TriggeredScaleUp", "default"), "my-operator"), wantGate: gateScaleUpMarkReporter},
		{name: "a NotTriggerScaleUp with no reporter is not a mark", reasons: scaleUpReasons, event: reportedBy(mark("NotTriggerScaleUp", "default"), ""), wantGate: gateScaleUpMarkReporter},
		{name: "the reporter check comes after the namespace gates", reasons: scaleUpReasons, excludedNS: []string{"kube-system"}, event: reportedBy(mark("TriggeredScaleUp", "kube-system"), "my-operator"), wantGate: gateNamespaceExcluded},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			f := newFilter(newFilterConfig(tc.reasons, nil, tc.excludedNS, filterThresholds{}))
			if gate := f.Decide(tc.event); gate != tc.wantGate {
				t.Errorf("Decide(%+v) = %q; want %q", tc.event, gate, tc.wantGate)
			}
		})
	}
}

// TestDefaultReasonsCarryEveryConfigConnectorFailure: the shipped default
// list carries each reconcile-failure reason Config Connector's monitoring
// guide lists, and none of its normal states.
func TestDefaultReasonsCarryEveryConfigConnectorFailure(t *testing.T) {
	defaults := stringSet(defaultReasons)
	for _, reason := range []string{"UpdateFailed", "DeleteFailed", "DependencyNotReady", "DependencyNotFound", "DependencyInvalid", "ManagementConflict", "Unmanaged", "PreActuationTransformFailed", "PostActuationTransformFailed"} {
		if _, ok := defaults[reason]; !ok {
			t.Errorf("defaultReasons lacks Config Connector's %s", reason)
		}
	}
	for _, reason := range []string{"Updating", "UpToDate", "Deleting", "Deleted"} {
		if _, ok := defaults[reason]; ok {
			t.Errorf("defaultReasons carries Config Connector's normal state %s", reason)
		}
	}
}

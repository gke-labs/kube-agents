/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"fmt"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The capability bucket's age (gke-labs/kube-agents#8910).
//
// Every turn and task that needs a capability mints an entry in the `cap`
// bucket, and nothing deletes one: a KV delete is a marker that stays, and
// the bucket denies the API delete. Without an age the bucket fills, and a
// full bucket refuses every new mint. So entries age out, after the longest
// any of them can still be resolved:
//
//   - a chat or session turn: the gateway's task deadline (30 minutes by
//     default), or a reused session pod's lifetime (4 hours); both are under
//     the 7-day floor, a2aCapBucketMinAge;
//   - a profile task: the time its submission may wait to be dispatched,
//     which is the profile's queue timeout, or the submit stream's retention
//     if that is shorter, plus the install's task deadline cap, which every
//     profile task's deadline is clamped to (resolveProfileMaxTaskDeadline).
//
// The bound is the longest of those plus an hour, and never below the floor.
// It only rises on the live bucket: the provision Job raises the bucket's age
// to it and never lowers it, since lowering an age drops entries at once.

// a2aCapBucketAgeMargin is what the bound adds to the longest use.
const a2aCapBucketAgeMargin = time.Hour

// a2aCapBucketAge is the capability bucket's age bound for agent and its
// bound profiles, and the profile whose queue timeout drove it past the floor
// ("" when the floor holds). A profile's queue timeout is clamped to the
// submit stream's effective retention (dispatchSubmitRetentionSeconds, at
// most a year), since no submission waits longer than the stream keeps it, so
// the bound is at most that retention plus the task deadline cap and the
// margin. A profile author who raises a queue timeout raises the bound, which
// costs only the bucket's bytes.
func a2aCapBucketAge(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (time.Duration, string) {
	retention := time.Duration(dispatchSubmitRetentionSeconds(agent)) * time.Second
	deadline := resolveProfileMaxTaskDeadline(agent)
	bound, driver := a2aCapBucketMinAge, ""
	for i := range profiles {
		wait := min(time.Duration(profiles[i].QueueTimeout())*time.Second, retention)
		if use := wait + deadline + a2aCapBucketAgeMargin; use > bound {
			bound, driver = use, profiles[i].Name
		}
	}
	return bound, driver
}

// a2aCapBucketAgeFor is a2aCapBucketAge over agent's bound profiles, listed
// as the bus reconcile lists them, for the places that name the provision
// Job outside that pass. The same inputs give the same age, and so the same
// Job name.
func (r *PlatformAgentReconciler) a2aCapBucketAgeFor(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (time.Duration, string, error) {
	var profiles []agentv1alpha1.AgentProfile
	if !r.agentProfilesUnreadable {
		var err error
		if profiles, err = boundAgentProfiles(ctx, r.Client, agent, r.tiersUnreadable); err != nil {
			return 0, "", err
		}
	}
	age, driver := a2aCapBucketAge(agent, profiles)
	return age, driver, nil
}

// The cap bucket's fill, read by the bus-stream poller from the exporter's
// reading of each server (jetstream_stream_total_bytes and
// jetstream_stream_limit_bytes for KV_cap) and written as
// A2ACapBucketHasRoom. The bucket refuses a write when full rather than
// evicting, so a full bucket refuses every new mint, and the gateway every
// turn and task that needs one. The condition says so before that, from
// a2aCapBucketNearFullPercent, with what to do; it does not touch Ready or
// Degraded, since a bucket near full still serves.
const (
	capBucketConditionType = "A2ACapBucketHasRoom"
	// capBucketReasonRoom: the bucket holds under
	// a2aCapBucketNearFullPercent of its max_bytes, or has none.
	capBucketReasonRoom = "Room"
	// capBucketReasonNearFull: it holds a2aCapBucketNearFullPercent or more.
	capBucketReasonNearFull = "NearFull"
	// a2aCapBucketNearFullPercent is the fill the condition turns False at.
	a2aCapBucketNearFullPercent = 80
)

// pollCapBucketFill writes A2ACapBucketHasRoom from a poll's readings. With
// no server reporting both the bucket's bytes and its max_bytes it writes
// nothing, and a condition from an earlier poll stands.
func (p *BusStreamPoller) pollCapBucketFill(ctx context.Context, agent *agentv1alpha1.PlatformAgent, readings []busServerReading) error {
	held, limit, ok := capBucketFill(readings)
	if !ok {
		return nil
	}
	age, driver, err := p.r.a2aCapBucketAgeFor(ctx, agent)
	if err != nil {
		return err
	}
	return p.setCondition(ctx, agent, capBucketCondition(held, limit, age, driver))
}

// capBucketFill is the fullest reading of the cap bucket among servers that
// report both its bytes and its max_bytes (a replica behind the leader holds
// less, never more), with that server's max_bytes.
func capBucketFill(readings []busServerReading) (held, limit int64, ok bool) {
	for _, r := range readings {
		if r.capHeldRead && r.capLimitRead && (!ok || r.capHeld > held) {
			held, limit, ok = r.capHeld, r.capLimit, true
		}
	}
	return held, limit, ok
}

// capBucketCondition is A2ACapBucketHasRoom for a bucket holding held of
// limit bytes (limit 0 or less is none) whose entries age out after age,
// driven past the floor by the profile driver ("" at the floor).
func capBucketCondition(held, limit int64, age time.Duration, driver string) metav1.Condition {
	ages := fmt.Sprintf("Entries age out after %s, the 7-day floor.", capAgeText(age))
	if driver != "" {
		ages = fmt.Sprintf("Entries age out after %s, past the 7-day floor for AgentProfile %s's queue timeout; a longer age keeps more entries, which costs only the bucket's bytes.", capAgeText(age), driver)
	}
	// The fill is given in whole tens of percent, not bytes: the message is
	// compared on every poll, and exact bytes would patch the status (and
	// so reconcile the agent) on almost every one.
	if limit <= 0 {
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionTrue, Reason: capBucketReasonRoom,
			Message: fmt.Sprintf("The cap bucket has no byte limit. %s", ages)}
	}
	percent := held * 100 / limit
	limitMiB := limit >> 20
	if percent < a2aCapBucketNearFullPercent {
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionTrue, Reason: capBucketReasonRoom,
			Message: fmt.Sprintf("The cap bucket holds under %d%% of its %d MiB. %s", percent/10*10+10, limitMiB, ages)}
	}
	return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonNearFull,
		Message: fmt.Sprintf("The cap bucket holds %d%% or more of its %d MiB. At 100%% it refuses new capability entries, and the gateway refuses every new turn and task that needs one. %s To make room sooner, raise its byte limit (nats stream edit KV_%s --max-bytes=<bytes>), or wait for older entries to expire.",
			min(percent/10*10, 100), limitMiB, ages, a2aCapBucket)}
}

// capAgeText is an age in days, with any remainder after them.
func capAgeText(age time.Duration) string {
	const day = 24 * time.Hour
	days, rest := age/day, age%day
	switch {
	case rest == 0:
		return fmt.Sprintf("%dd", days)
	case days == 0:
		return rest.String()
	default:
		return fmt.Sprintf("%dd %s", days, rest)
	}
}

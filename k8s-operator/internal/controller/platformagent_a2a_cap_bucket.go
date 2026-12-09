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
	"strings"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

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
// The provision Job creates the bucket with it. No principal on the bus may
// edit an existing bucket: an update grant on KV_cap permits any change to
// its config, and none is trusted with that. So an existing bucket with no
// age, or one short of the bound, is reported (A2ACapBucketHealthy) with the
// edit an admin runs.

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

// The cap bucket's health, written by the bus-stream poller as
// A2ACapBucketHealthy. Its fill comes from the exporter's reading of each
// server (jetstream_stream_total_bytes and jetstream_stream_limit_bytes for
// KV_cap), and its live age from the bus's monitor port (a2aBusStreamState),
// both already read for other checks. The bucket refuses a write when full
// rather than evicting, so a full bucket refuses every new mint, and the
// gateway every turn and task that needs one. The condition says so before
// that, from a2aCapBucketNearFullPercent, and says when the bucket has no age
// (so it fills) or one short of the bound (so an entry can expire in use),
// each with what to do. It does not touch Ready or Degraded, since such a
// bucket still serves.
const (
	capBucketConditionType = "A2ACapBucketHealthy"
	// capBucketReasonHealthy: the bucket holds under
	// a2aCapBucketNearFullPercent of its max_bytes (or has none) and its age
	// is at least the bound.
	capBucketReasonHealthy = "Healthy"
	// capBucketReasonNearFull: it holds a2aCapBucketNearFullPercent or more.
	capBucketReasonNearFull = "NearFull"
	// capBucketReasonAgeShort: it has no max age, or one under the bound.
	capBucketReasonAgeShort = "MaxAgeBelowBound"
	// a2aCapBucketNearFullPercent is the fill the condition turns False at.
	a2aCapBucketNearFullPercent = 80
)

// pollCapBucketFill writes A2ACapBucketHealthy from a poll's readings and the
// bucket's live age. With no server reporting both the bucket's bytes and its
// max_bytes it writes nothing, and a condition from an earlier poll stands. A
// live age that can't be read leaves the age out of the verdict.
func (p *BusStreamPoller) pollCapBucketFill(ctx context.Context, agent *agentv1alpha1.PlatformAgent, readings []busServerReading) error {
	held, limit, ok := capBucketFill(readings)
	if !ok {
		return nil
	}
	age, driver, err := p.r.a2aCapBucketAgeFor(ctx, agent)
	if err != nil {
		return err
	}
	live, liveKnown := time.Duration(0), false
	if streams, err := p.r.a2aBusStreamState(ctx, agent); err != nil {
		logf.FromContext(ctx).V(1).Info("could not read the A2A cap bucket's max age", "agent", agent.Name, "error", err.Error())
	} else if s, found := streams["KV_"+a2aCapBucket]; found {
		live, liveKnown = s.MaxAge, true
	}
	return p.setCondition(ctx, agent, capBucketCondition(capBucketState{held: held, limit: limit, bound: age, driver: driver, live: live, liveKnown: liveKnown}))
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

// capBucketState is what A2ACapBucketHealthy is judged from: held of limit
// bytes (limit 0 or less is none), the bound and the profile that drove it
// past the floor ("" at the floor), and the live max age when liveKnown (0
// is none).
type capBucketState struct {
	held, limit int64
	bound       time.Duration
	driver      string
	live        time.Duration
	liveKnown   bool
}

// capBucketCondition is A2ACapBucketHealthy for st. A bucket near full is
// named first, since that is the nearer outage; a short age is added to its
// message.
func capBucketCondition(st capBucketState) metav1.Condition {
	bound := fmt.Sprintf("Its entries should age out after %s, the 7-day floor.", capAgeText(st.bound))
	if st.driver != "" {
		bound = fmt.Sprintf("Its entries should age out after %s, past the 7-day floor for AgentProfile %s's queue timeout; a longer age keeps more entries, which costs only the bucket's bytes.", capAgeText(st.bound), st.driver)
	}
	edit := fmt.Sprintf("nats stream edit KV_%s --max-age=%ds", a2aCapBucket, int64(st.bound/time.Second))
	short := ""
	switch {
	case st.liveKnown && st.live == 0:
		short = fmt.Sprintf("It has no max age, so nothing ever leaves it and it fills. %s An admin sets it with %s.", bound, edit)
	case st.liveKnown && st.live < st.bound:
		short = fmt.Sprintf("Its max age is %s, so an entry can expire while its task still needs it. %s An admin raises it with %s.", capAgeText(st.live), bound, edit)
	}
	// The fill is given in whole tens of percent, not bytes: the message is
	// compared on every poll, and exact bytes would patch the status (and
	// so reconcile the agent) on almost every one.
	fill, near := "The cap bucket has no byte limit.", false
	if st.limit > 0 {
		percent := st.held * 100 / st.limit
		if percent >= a2aCapBucketNearFullPercent {
			near = true
			fill = fmt.Sprintf("The cap bucket holds %d%% or more of its %d MiB. At 100%% it refuses new capability entries, and the gateway refuses every new turn and task that needs one. To make room sooner, raise its byte limit (nats stream edit KV_%s --max-bytes=<bytes>), or wait for older entries to expire.",
				min(percent/10*10, 100), st.limit>>20, a2aCapBucket)
		} else {
			fill = fmt.Sprintf("The cap bucket holds under %d%% of its %d MiB.", percent/10*10+10, st.limit>>20)
		}
	}
	switch {
	case near:
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonNearFull, Message: strings.TrimSpace(fill + " " + short)}
	case short != "":
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonAgeShort, Message: fill + " " + short}
	}
	if !st.liveKnown {
		bound += " Its live max age could not be read."
	}
	return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionTrue, Reason: capBucketReasonHealthy, Message: fill + " " + bound}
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

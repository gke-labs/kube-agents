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
	"slices"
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
// The provision Job creates the bucket with it, and edits no existing bucket.
// When the bus poll reads an existing bucket's age under it, the operator
// raises the age with a one-shot Job (platformagent_a2a_cap_raise.go), and
// nothing lowers it.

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
// A2ACapBucketHealthy from the exporter's reading of each server
// (jetstream_stream_total_bytes and jetstream_stream_limit_bytes for KV_cap),
// already read for the stream check, and from the bucket's own max_age off
// the bus's stream report. The bucket refuses a write when full
// rather than evicting, so a full bucket refuses every new mint, and the
// gateway every turn and task that needs one. The condition says so before
// that, from a2aCapBucketNearFullPercent. It does not touch Ready or
// Degraded, since a bucket near full still serves.
const (
	capBucketConditionType = "A2ACapBucketHealthy"
	// capBucketReasonHealthy: the bucket holds under
	// a2aCapBucketNearFullPercent of its max_bytes, or has none.
	capBucketReasonHealthy = "Healthy"
	// capBucketReasonNearFull: it holds a2aCapBucketNearFullPercent or more.
	capBucketReasonNearFull = "NearFull"
	// capBucketReasonUnprovisionedRoute: the bucket sources, mirrors,
	// republishes or rewrites the subjects it stores, or another stream
	// republishes into its subjects or mirrors or sources from it. The
	// provision Job gives no stream any of these, and the capability
	// verifier refuses every entry they put in the bucket (and every read
	// while the bucket itself has one), so the condition says which.
	capBucketReasonUnprovisionedRoute = "UnprovisionedRoute"
	// capBucketReasonSettingDrift: the bucket has lost one of the fixed
	// settings the provision Job gives it and the capability verifier checks
	// (capBucketSettingDrift). The verifier refuses every capability
	// meanwhile and reports not ready; this names the setting on the CR.
	capBucketReasonSettingDrift = "SettingDrift"

	// capBucketDiscardNew is the discard policy the provision Job gives the
	// cap bucket, as the stream report writes it.
	capBucketDiscardNew = "new"

	// capBucketSubjects is the cap bucket's one subject filter.
	capBucketSubjects = "$KV." + a2aCapBucket + ".>"
	// capBucketRouteTextMax caps each route's text in the message.
	capBucketRouteTextMax = 120
	// a2aCapBucketNearFullPercent is the fill the condition turns False at.
	a2aCapBucketNearFullPercent = 80
)

// pollCapBucketFill writes A2ACapBucketHealthy from a poll's readings and
// the bucket's own max_age. With no server reporting both the bucket's bytes
// and its max_bytes, or no max_age read off the bus, it writes nothing, and a
// condition from an earlier poll stands.
//
// The max_age comes from the bus's stream report (/jsz), not from the bound.
// The two differ for a while and can stay apart: a bucket created before the
// bound existed has none until the raise Job sets it, a bound that rises or a
// raise that failed leaves it under the bound until a later run, and a bound that falls leaves
// the bucket at the longer age, since nothing lowers it.
func (p *BusStreamPoller) pollCapBucketFill(ctx context.Context, agent *agentv1alpha1.PlatformAgent, readings []busServerReading, view *capBucketView) error {
	held, limit, ok := capBucketFill(readings)
	if !ok {
		return nil
	}
	streams, err := view.streamState(ctx, p.r, agent)
	if err != nil {
		logf.FromContext(ctx).V(1).Info("could not read the cap bucket's max_age from the bus's stream report; A2ACapBucketHealthy stands until a later poll", "agent", agent.Name, "error", err.Error())
		return nil
	}
	bucket, listed := streams["KV_"+a2aCapBucket]
	if !listed {
		return nil
	}
	bound, driver, err := view.ageBound(ctx, p.r, agent)
	if err != nil {
		return err
	}
	if routes := capBucketRoutes(streams); len(routes) != 0 {
		return p.setCondition(ctx, agent, capBucketRouteCondition(routes, capBucketAges(bucket.MaxAge, bound, driver)))
	}
	if bucket.SettingsUnread {
		// Settings unknown: a Healthy or NearFull here would overwrite a
		// SettingDrift the bucket may still have.
		logf.FromContext(ctx).V(1).Info("could not read the cap bucket's settings from the bus's stream report; A2ACapBucketHealthy stands until a later poll", "agent", agent.Name)
		return nil
	}
	if drift := capBucketSettingDrift(bucket, capBucketRenderedMaxBytes(agent)); len(drift) != 0 {
		return p.setCondition(ctx, agent, capBucketSettingDriftCondition(drift, capBucketAges(bucket.MaxAge, bound, driver)))
	}
	return p.setCondition(ctx, agent, capBucketCondition(held, limit, bucket.MaxAge, bound, driver))
}

// pollCapBucketAge opens a raise run (platformagent_a2a_cap_raise.go) when
// the bus's stream report gives the bucket no max age or a shorter one than
// the bound. It reads the monitor port, not the metrics exporter, so an
// install without the exporter gets the raise too. Best effort: a read or
// write that fails waits for the next poll.
func (p *BusStreamPoller) pollCapBucketAge(ctx context.Context, agent *agentv1alpha1.PlatformAgent, view *capBucketView) {
	log := logf.FromContext(ctx)
	streams, err := view.streamState(ctx, p.r, agent)
	if err != nil {
		log.V(1).Info("could not read the cap bucket's max_age from the bus's stream report; no raise this poll", "agent", agent.Name, "error", err.Error())
		return
	}
	bucket, listed := streams["KV_"+a2aCapBucket]
	if !listed {
		return
	}
	bound, _, err := view.ageBound(ctx, p.r, agent)
	if err != nil || bucket.MaxAge >= bound {
		return
	}
	if err := p.r.openCapRaise(ctx, agent, bound, p.now()); err != nil {
		log.Error(err, "could not open the cap bucket's age raise; the next poll tries again", "agent", agent.Name)
	}
}

// capBucketView is one poll's reading of the bus's stream report and of the
// bucket's age bound, read on first use and shared by the age raise and the
// fill check, so a poll makes one /jsz request and one AgentProfile list.
type capBucketView struct {
	streamsRead, boundRead bool
	streams                map[string]a2aBusStream
	streamsErr             error
	bound                  time.Duration
	driver                 string
	boundErr               error
}

func (v *capBucketView) streamState(ctx context.Context, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
	if !v.streamsRead {
		v.streams, v.streamsErr = r.a2aBusStreamState(ctx, agent)
		v.streamsRead = true
	}
	return v.streams, v.streamsErr
}

func (v *capBucketView) ageBound(ctx context.Context, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) (time.Duration, string, error) {
	if !v.boundRead {
		v.bound, v.driver, v.boundErr = r.a2aCapBucketAgeFor(ctx, agent)
		v.boundRead = true
	}
	return v.bound, v.driver, v.boundErr
}

// capBucketRoutes describes each route into or out of the cap bucket the
// bus's stream report shows, in a stable order: the bucket's own sources,
// mirror, subject transform and republish, then each other stream whose
// republish destination overlaps the bucket's subjects or that mirrors or
// sources from the bucket.
func capBucketRoutes(streams map[string]a2aBusStream) []string {
	capStream := "KV_" + a2aCapBucket
	var routes []string
	if b, ok := streams[capStream]; ok {
		if b.Sources != 0 {
			routes = append(routes, fmt.Sprintf("%s sources from %d other stream(s)", capStream, b.Sources))
		}
		if b.Mirror {
			routes = append(routes, capStream+" mirrors another stream")
		}
		if b.SubjectTransform {
			routes = append(routes, capStream+" rewrites the subjects it stores")
		}
		if b.RePublishDest != "" {
			routes = append(routes, fmt.Sprintf("%s republishes onto %q", capStream, capBucketRouteText(b.RePublishDest)))
		}
	}
	names := make([]string, 0, len(streams))
	for name := range streams {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		if name == capStream {
			continue
		}
		dest := streams[name].RePublishDest
		if dest != "" && subjectsOverlap(dest, capBucketSubjects) {
			routes = append(routes, fmt.Sprintf("stream %q republishes onto %q", capBucketRouteText(name), capBucketRouteText(dest)))
		}
		if slices.Contains(streams[name].Origins, capStream) {
			routes = append(routes, fmt.Sprintf("stream %q copies %s", capBucketRouteText(name), capStream))
		}
	}
	return routes
}

// capBucketRouteText is s cut to capBucketRouteTextMax bytes, so a long
// stream name or subject can't grow the condition without bound.
func capBucketRouteText(s string) string {
	if len(s) <= capBucketRouteTextMax {
		return s
	}
	return s[:capBucketRouteTextMax] + "..."
}

// subjectsOverlap reports whether some subject matches both NATS subject
// patterns a and b ("*" one token, ">" one or more trailing tokens).
func subjectsOverlap(a, b string) bool {
	at, bt := strings.Split(a, "."), strings.Split(b, ".")
	for i := 0; ; i++ {
		if i == len(at) || i == len(bt) {
			return len(at) == len(bt)
		}
		x, y := at[i], bt[i]
		if x == ">" || y == ">" {
			return true
		}
		if x != "*" && y != "*" && x != y {
			return false
		}
	}
}

// capBucketRouteCondition is A2ACapBucketHealthy while the bucket has a route
// the provision Job does not give it. It takes precedence over the fill: the
// verifier refuses capabilities meanwhile, which matters more than room.
func capBucketRouteCondition(routes []string, ages string) metav1.Condition {
	return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonUnprovisionedRoute,
		Message: fmt.Sprintf("The cap bucket has a route the provision Job does not give it: %s. "+
			"The capability verifier refuses every entry such a route puts in the bucket, and refuses every capability while the bucket's own config has such a route. "+
			"A stream that copies the bucket answers some of its reads, and the verifier refuses each of those. "+
			"Remove the route from the named stream's config. %s", strings.Join(routes, "; "), ages)}
}

// capBucketSettingDrift names each fixed setting the cap bucket's config no
// longer holds, by the capability verifier's names and in its order
// (capBucketDrift in a2a/cmd/verifier/capbucket.go, which
// TestTheCapBucketSettingsAreTheVerifiers holds this to): deletes denied,
// new entries refused rather than old ones dropped when full, the bucket's
// one subject, one value per key, a byte limit not below the render's, and
// not sealed. The verifier's other settings (a subject transform, republish,
// sources, a mirror) are routes, which capBucketRoutes names. Nil when the
// server reported no config: nothing to judge.
func capBucketSettingDrift(b a2aBusStream, minBytes int64) []string {
	c := b.Settings
	if c == nil {
		return nil
	}
	var drift []string
	if !c.DenyDelete {
		drift = append(drift, "deny_delete")
	}
	if c.Discard != capBucketDiscardNew {
		drift = append(drift, "discard")
	}
	if len(c.Subjects) != 1 || c.Subjects[0] != capBucketSubjects {
		drift = append(drift, "subjects")
	}
	if c.MaxMsgsPerSubject != 1 {
		drift = append(drift, "max_msgs_per_subject")
	}
	if c.MaxBytes != -1 && c.MaxBytes < minBytes {
		drift = append(drift, "max_bytes")
	}
	if c.Sealed {
		drift = append(drift, "sealed")
	}
	return drift
}

// capBucketRenderedMaxBytes is the byte limit the provision Job creates the
// cap bucket with, from the policy table held to the script.
func capBucketRenderedMaxBytes(agent *agentv1alpha1.PlatformAgent) int64 {
	for _, p := range a2aStreamPolicies(agent, 1) {
		if p.Name == "KV_"+a2aCapBucket {
			return p.MaxBytes
		}
	}
	return 0
}

// capBucketSettingDriftCondition is A2ACapBucketHealthy while the bucket has
// lost a fixed setting. It comes after a route (which the verifier also
// refuses over, and which can put entries in the bucket) and before the
// fill.
//
// A sealed stream can't be unsealed, so setting the others back leaves the
// bucket refused: the message then names a new bucket as the way out.
func capBucketSettingDriftCondition(drift []string, ages string) metav1.Condition {
	fix := fmt.Sprintf("Set them back on the KV_%s stream.", a2aCapBucket)
	if slices.Contains(drift, "sealed") {
		fix = fmt.Sprintf("A sealed stream can't be unsealed, so setting the others back won't clear this: delete the KV_%s stream and let provisioning recreate the bucket. "+
			"That drops every live capability, so in-flight tasks fail their next check.", a2aCapBucket)
	}
	return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonSettingDrift,
		Message: fmt.Sprintf("The cap bucket's config has lost settings the provision Job gives it: %s. "+
			"The capability verifier refuses every capability while it has, and reports not ready. "+
			"%s %s", strings.Join(drift, ", "), fix, ages)}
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

// capBucketCondition is A2ACapBucketHealthy for a bucket holding held of
// limit bytes (limit 0 or less is none) whose entries age out after age (0
// or less is never), with bound the operator's bound for that age, driven
// past the floor by the profile driver ("" at the floor).
func capBucketCondition(held, limit int64, age, bound time.Duration, driver string) metav1.Condition {
	ages := capBucketAges(age, bound, driver)
	// The fill is given in whole tens of percent, not bytes: the message is
	// compared on every poll, and exact bytes would patch the status (and
	// so reconcile the agent) on almost every one.
	if limit <= 0 {
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionTrue, Reason: capBucketReasonHealthy,
			Message: "The cap bucket has no byte limit. " + ages}
	}
	percent := held * 100 / limit
	if percent < a2aCapBucketNearFullPercent {
		return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionTrue, Reason: capBucketReasonHealthy,
			Message: fmt.Sprintf("The cap bucket holds under %d%% of its %d MiB. %s", percent/10*10+10, limit>>20, ages)}
	}
	room := fmt.Sprintf("To make room sooner, raise its byte limit (nats stream edit KV_%s --max-bytes=<bytes>), or wait for older entries to expire.", a2aCapBucket)
	if age <= 0 {
		room = fmt.Sprintf("No entry expires while it has no max age, so to make room, raise its byte limit (nats stream edit KV_%s --max-bytes=<bytes>).", a2aCapBucket)
	}
	return metav1.Condition{Type: capBucketConditionType, Status: metav1.ConditionFalse, Reason: capBucketReasonNearFull,
		Message: fmt.Sprintf("The cap bucket holds %d%% or more of its %d MiB. At 100%% it refuses new capability entries, and the gateway refuses every new turn and task that needs one. %s %s",
			min(percent/10*10, 100), limit>>20, ages, room)}
}

// capBucketAges is the condition's sentence on age: the bucket's own, and the
// operator's bound where the two differ.
func capBucketAges(age, bound time.Duration, driver string) string {
	boundText := fmt.Sprintf("%s, the 7-day floor", capAgeText(bound))
	if driver != "" {
		boundText = fmt.Sprintf("%s, past the 7-day floor for AgentProfile %s's queue timeout", capAgeText(bound), driver)
	}
	switch {
	case age <= 0:
		return fmt.Sprintf("Its entries never age out: the bucket has no max age yet. The operator raises it to its bound, %s, with a one-shot Job.", boundText)
	case age == bound && driver == "":
		return fmt.Sprintf("New entries age out after %s.", boundText)
	case age == bound:
		return fmt.Sprintf("New entries age out after %s; a longer age keeps more entries, which costs only the bucket's bytes.", boundText)
	default:
		return fmt.Sprintf("New entries age out after %s, the bucket's max age. The operator's bound for its age is %s: the operator raises a shorter age to it with a one-shot Job, and nothing lowers a longer one.", capAgeText(age), boundText)
	}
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

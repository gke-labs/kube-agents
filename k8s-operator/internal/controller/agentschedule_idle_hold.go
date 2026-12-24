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
	"math"
	"strings"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The idle hold (#10784): a port of profile-cron-tick's idle policy
// (agents/chat/scripts/cron_idle_policy.py) to the AgentSchedule reconciler,
// so an install nobody talks to keeps holding its model runs once Hermes cron
// is gone. The same signal, stages, defaults and opt-out env names:
//
//   - the signal is status.usage.lastHumanActiveTime on the PlatformAgent,
//     which the operator moves only on an inbound chat message; with it
//     absent, the PlatformAgent's creation time while no chat message was ever
//     counted, and unknown (nothing held) once one was;
//   - throttle, from CRON_IDLE_THROTTLE_DAYS idle days (default 7): a slot
//     within that many days of the schedule's last run doesn't run, so it runs
//     at most once a window;
//   - hibernate, from CRON_IDLE_HIBERNATE_DAYS idle days (default 14): no slot
//     runs until a person writes;
//   - CRON_IDLE_THROTTLE_DAYS=0 in spec.deployment.env turns both off, and a
//     value that isn't a whole number of days, or is negative, is the default.
//
// It holds schedules that prompt a model and that Hermes would have held: a
// built-in row, a migrated job, and a schedule a person created through chat
// (creator-stamped), which the same chat action made a Hermes job of. A
// script or a canary (which only stores) runs, and so does a schedule made
// directly from a manifest with no creator. It's checked at each slot, so a
// person writing releases the next one.
const (
	idleThrottleDaysEnv     = "CRON_IDLE_THROTTLE_DAYS"
	idleHibernateDaysEnv    = "CRON_IDLE_HIBERNATE_DAYS"
	idleDefaultThrottleDays = 7
	idleDefaultHibernate    = 14

	idleStageThrottle  = "throttle"
	idleStageHibernate = "hibernate"

	// idleDay is the length of one of the settings' days.
	idleDay = 24 * time.Hour

	// idleDaysBase is the radix of the base-10 integer settings, matching
	// Python's int(raw.strip()) in cron_idle_policy.py.
	idleDaysBase = 10
)

// idleSpan is days as a duration, saturating at the longest one: a setting
// of more days than a time.Duration holds (about 106,751) would otherwise
// wrap negative or short and hold an install someone just used. The Hermes
// policy compares days as floats, so such a setting there never fires; the
// saturated span never does either.
func idleSpan(days int) time.Duration {
	if int64(days) > int64(math.MaxInt64/idleDay) {
		return math.MaxInt64
	}
	return time.Duration(days) * idleDay
}

// parseIdleDays parses a non-negative ASCII base-10 integer matching the
// spellings Python's int() accepts for decimal config values: surrounding
// whitespace is trimmed via strings.TrimSpace, an optional leading sign is
// accepted, and '_' separators are allowed only between ASCII digits (no
// 0x/0o prefixes). A valid non-negative value past math.MaxInt saturates to
// math.MaxInt so idleSpan caps it instead of falling back to the default;
// negative and malformed values return ok == false.
func parseIdleDays(raw string) (int, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return 0, false
	}
	neg := false
	switch s[0] {
	case '+':
		s = s[1:]
	case '-':
		neg = true
		s = s[1:]
	}
	if s == "" {
		return 0, false
	}
	val := 0
	overflow := false
	prevDigit := false
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c == '_' {
			if !prevDigit {
				return 0, false
			}
			prevDigit = false
			continue
		}
		if c < '0' || c > '9' {
			return 0, false
		}
		prevDigit = true
		d := int(c - '0')
		if !overflow {
			if val > (math.MaxInt-d)/idleDaysBase {
				overflow = true
			} else {
				val = val*idleDaysBase + d
			}
		}
	}
	if !prevDigit {
		return 0, false
	}
	if neg {
		if !overflow && val == 0 {
			return 0, true
		}
		return 0, false
	}
	if overflow {
		return math.MaxInt, true
	}
	return val, true
}

// idleDays reads one of the hold's settings from spec.deployment.env as the
// Hermes policy reads it from its environment.
func idleDays(agent *agentv1alpha1.PlatformAgent, name string, def int) int {
	if agent == nil || agent.Spec.Deployment == nil {
		return def
	}
	// The last entry of the name wins, as it does in the container's
	// environment, where the Hermes policy reads it; one set from a source is
	// not copied there, so it's the default on both sides.
	value, found := "", false
	for _, e := range agent.Spec.Deployment.Env {
		if e.Name == name && e.ValueFrom == nil {
			value, found = e.Value, true
		}
	}
	if !found {
		return def
	}
	v, ok := parseIdleDays(value)
	if !ok {
		return def
	}
	return v
}

// idleSince is when a person last wrote to the install, or false when that
// can't be said: the policy's signal.
func idleSince(agent *agentv1alpha1.PlatformAgent) (time.Time, bool) {
	if agent == nil {
		return time.Time{}, false
	}
	if t := agent.Status.Usage.LastHumanActiveTime; t != nil {
		return t.Time, true
	}
	if agent.Status.Usage.ChatMessagesInboundTotal > 0 {
		return time.Time{}, false // a message was counted and the field hasn't caught up
	}
	if agent.CreationTimestamp.IsZero() {
		return time.Time{}, false
	}
	return agent.CreationTimestamp.Time, true
}

// idleHeldSchedule is whether sched is one the hold applies to: built-in (not a
// canary), migrated, or creator-stamped, prompting a model.
func idleHeldSchedule(sched *agentv1alpha1.AgentSchedule) bool {
	if strings.TrimSpace(sched.Spec.Prompt) == "" || sched.Spec.Script != "" {
		return false
	}
	switch {
	case sched.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin:
		return !strings.HasSuffix(sched.Name, builtinCanarySuffix) && sched.Spec.Parameters[builtinDryRunParameter] != "true"
	case migratedSchedule(sched):
		return true
	case hasUserScheduleCreator(sched):
		// A schedule a person created through chat: the same action made a
		// Hermes cron job that the tick held.
		return true
	}
	return false
}

// idleHold is the stage that holds sched's slot at now, or "" when it runs.
func idleHold(sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, now time.Time) string {
	if !idleHeldSchedule(sched) {
		return ""
	}
	throttle := idleDays(agent, idleThrottleDaysEnv, idleDefaultThrottleDays)
	hibernate := idleDays(agent, idleHibernateDaysEnv, idleDefaultHibernate)
	if throttle == 0 {
		return ""
	}
	since, ok := idleSince(agent)
	if !ok || now.Before(since) {
		return ""
	}
	idle := now.Sub(since)
	switch {
	case hibernate > 0 && idle >= idleSpan(hibernate):
		return idleStageHibernate
	case idle >= idleSpan(throttle):
		last := sched.Status.LastScheduleTime
		if last == nil || now.Sub(last.Time) >= idleSpan(throttle) {
			return "" // never ran, or a window has passed since it did: it runs
		}
		return idleStageThrottle
	}
	return ""
}

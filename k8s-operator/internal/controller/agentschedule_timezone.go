package controller

import (
	"errors"
	"fmt"
	"time"

	"github.com/robfig/cron/v3"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// errLocalTimeZone is spec.timeZone "Local": it would be the operator pod's
// zone, which nobody chose.
var errLocalTimeZone = errors.New(`"Local" is the operator pod's own zone; name an IANA time zone such as Europe/Paris`)

// errUnknownTimeZone is a spec.timeZone the operator's time zone database
// doesn't hold: the schedule reads Accepted=False UnknownTimeZone.
var errUnknownTimeZone = errors.New("not a time zone this operator's time zone database holds")

// parseAgentScheduleIn reads expr in the IANA time zone tz (spec.timeZone).
// No zone, or UTC or one of its aliases spelled out, is parseAgentSchedule's
// UTC read exactly. Local is refused (errLocalTimeZone).
func parseAgentScheduleIn(expr, tz string) (cron.Schedule, error) {
	wall, err := parseAgentSchedule(expr)
	if err != nil || scheduleZone(tz) == "" {
		return wall, err
	}
	if tz == "Local" {
		return nil, errLocalTimeZone
	}
	loc, err := time.LoadLocation(tz)
	if err != nil {
		return nil, fmt.Errorf("time zone %q: %w", tz, errUnknownTimeZone)
	}
	return zonedSchedule{wall: wall, loc: loc}, nil
}

// zonedWalkBack is how far before its argument's local time Next starts
// walking, beyond the size of any offset change around it: past the longest
// DST change any zone makes (two hours, as Antarctica/Troll's), so a slot a
// gap moved forward to after the argument is found. A larger change, as
// Samoa's day across the date line in 2011, widens the walk by its size.
const zonedWalkBack = 3 * time.Hour

// zonedWalkMax bounds the slots one Next walks: a schedule every minute
// walks under 600 of them.
const zonedWalkMax = 10000

// zonedSchedule reads a cron expression on loc's wall clock, as Hermes'
// scheduler did (cron/jobs.py compute_next_run): every local time the
// expression matches fires once. A local time a DST change repeats fires at
// its first occurrence. A local time a DST change skips fires as far past
// the gap as it was into it (02:30 on a day 02:00 becomes 03:00 fires at
// 03:30), and a slot that lands on another's instant is the same fire. wall
// is the expression parsed in UTC, standing in for the wall clock.
type zonedSchedule struct {
	wall cron.Schedule
	loc  *time.Location
}

// Next is the earliest fire strictly after t. A DST gap moves a slot later
// than slots after it on the wall clock, so it walks the wall clock from
// zonedWalkBack before t's local time and keeps the earliest instant after
// t, until the walk is past that instant's own wall time by as much again.
func (z zonedSchedule) Next(t time.Time) time.Time {
	back := zonedWalkBack
	if shift := time.Duration(offsetAt(t.Add(26*time.Hour), z.loc)-offsetAt(t.Add(-26*time.Hour), z.loc)) * time.Second; shift > 0 {
		back += shift
	} else {
		back -= shift
	}
	cur := wallClock(t.In(z.loc)).Add(-back)
	var best, bestWall time.Time
	for range zonedWalkMax {
		w := z.wall.Next(cur)
		if w.IsZero() || (!best.IsZero() && w.After(bestWall.Add(2*back))) {
			break
		}
		if at := z.instant(w); at.After(t) && (best.IsZero() || at.Before(best)) {
			best, bestWall = at, w
		}
		cur = w
	}
	if best.IsZero() {
		return best
	}
	return best.In(t.Location())
}

// instant is the moment wall clock w (a UTC time standing in for loc's
// local time) happens in loc: its first occurrence when a DST change repeats
// it, and, when a change skips it, the local time it names read at the
// offset before the change, which is as far past the gap as it was into it.
// The offsets either side are read a day away, since no zone changes twice
// within two days.
func (z zonedSchedule) instant(w time.Time) time.Time {
	before := offsetAt(w.Add(-26*time.Hour), z.loc)
	after := offsetAt(w.Add(26*time.Hour), z.loc)
	var at time.Time
	for _, off := range []int{before, after} {
		c := w.Add(-time.Duration(off) * time.Second)
		if wallClock(c.In(z.loc)).Equal(w) && (at.IsZero() || c.Before(at)) {
			at = c
		}
	}
	if at.IsZero() {
		at = w.Add(-time.Duration(before) * time.Second)
	}
	return at
}

// wallClock is t's local date and time as the same reading in UTC.
func wallClock(t time.Time) time.Time {
	y, mo, d := t.Date()
	h, mi, s := t.Clock()
	return time.Date(y, mo, d, h, mi, s, t.Nanosecond(), time.UTC)
}

// offsetAt is loc's UTC offset in seconds at instant t.
func offsetAt(t time.Time, loc *time.Location) int {
	_, off := t.In(loc).Zone()
	return off
}

// utcAliases are the IANA names for UTC itself, read as no zone.
var utcAliases = map[string]bool{
	"UTC": true, "Etc/UTC": true, "UCT": true, "Etc/UCT": true,
	"Zulu": true, "Etc/Zulu": true, "Universal": true, "Etc/Universal": true,
}

// scheduleZone is spec.timeZone as the next slot was computed in: UTC, or
// one of its aliases, spelled out is the same as unset.
func scheduleZone(tz string) string {
	if utcAliases[tz] {
		return ""
	}
	return tz
}

// syncNextSlot moves status.nextScheduleTime to s's next slot after now when
// it was computed from another expression or zone (an edit, a re-time
// through the PlatformAgent's overrides), rather than waiting out the old
// one's, and records the expression and zone it is now computed from. Keyed
// on those, not the generation, so an edit to anything else (the prompt,
// say) keeps a due slot, and an edit made while not accepted still takes
// effect once it is.
func syncNextSlot(sched *agentv1alpha1.AgentSchedule, s cron.Schedule, now time.Time) {
	if sched.Status.NextScheduleTime != nil && nextSlotFromAnotherSchedule(sched) {
		sched.Status.NextScheduleTime = ptrTime(s.Next(now))
	}
	sched.Status.Schedule = sched.Spec.Schedule
	sched.Status.TimeZone = scheduleZone(sched.Spec.TimeZone)
}

// nextSlotFromAnotherSchedule is whether status.nextScheduleTime was computed
// from another expression or zone than the spec's: a new cron expression or
// time zone (an edit, a re-time through the PlatformAgent's overrides) moves
// the next slot to the new one's, from now, rather than waiting out the
// old one's.
func nextSlotFromAnotherSchedule(sched *agentv1alpha1.AgentSchedule) bool {
	return sched.Status.Schedule != sched.Spec.Schedule ||
		scheduleZone(sched.Status.TimeZone) != scheduleZone(sched.Spec.TimeZone)
}

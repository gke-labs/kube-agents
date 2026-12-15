package controller

import (
	"errors"
	"time"
)

// MaxUserSchedules and UserScheduleMinInterval are the reconciler's limits
// on user schedules (maxUserSchedules, userScheduleMinInterval), for the
// one-time import of hand-made Hermes cron jobs (internal/cronmigrate),
// which must not create a schedule the reconciler would refuse.
const (
	MaxUserSchedules        = maxUserSchedules
	UserScheduleMinInterval = userScheduleMinInterval
)

// ErrScheduleNeverFires is a schedule that matches no date (30 February,
// say): the reconciler never admits one (userScheduleAdmissible).
var ErrScheduleNeverFires = errors.New("it matches no date, so it would never fire")

// UserScheduleInterval reads expr as the reconciler reads a schedule
// (parseAgentSchedule) and returns its shortest gap between fire times
// (shortestFireInterval), the parse error, or ErrScheduleNeverFires.
func UserScheduleInterval(expr string) (time.Duration, error) {
	s, err := parseAgentSchedule(expr)
	if err != nil {
		return 0, err
	}
	if s.Next(time.Now()).IsZero() {
		return 0, ErrScheduleNeverFires
	}
	return shortestFireInterval(expr, s), nil
}

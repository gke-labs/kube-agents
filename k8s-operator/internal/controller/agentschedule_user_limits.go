package controller

import "time"

// MaxUserSchedules and UserScheduleMinInterval are the reconciler's limits
// on user schedules (maxUserSchedules, userScheduleMinInterval), for the
// one-time import of hand-made Hermes cron jobs (internal/cronmigrate),
// which must not create a schedule the reconciler would refuse.
const (
	MaxUserSchedules        = maxUserSchedules
	UserScheduleMinInterval = userScheduleMinInterval
)

// UserScheduleInterval reads expr as the reconciler reads a schedule
// (parseAgentSchedule) and returns its shortest gap between fire times
// (shortestFireInterval), or the parse error.
func UserScheduleInterval(expr string) (time.Duration, error) {
	s, err := parseAgentSchedule(expr)
	if err != nil {
		return 0, err
	}
	return shortestFireInterval(expr, s), nil
}

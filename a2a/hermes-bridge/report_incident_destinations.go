package hermesbridge

import (
	"sort"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The incident route's second source of served channels
// (report_incident.go): the schedule destinations table
// (lib.ReadScheduleDestinations), which names the channels a built-in
// schedule's reports post to instead of the home channel. A thread in a
// channel the table names for the request's platform is kept as a
// home-channel thread is. The table is the operator's, mounted read-only in
// this container, and is read on every request that names a channel other
// than a home channel, so an entry takes effect when the kubelet refreshes
// the mount and needs no restart. The request's own channel is only ever
// compared with the table's values: it adds nothing to them.
const (
	// DefaultIncidentDestinationsFile is the table where the operator
	// mounts it in the bridge's container (agentScheduleDestinationsDir and
	// scheduleDestinationsKey in the operator's
	// platformagent_schedule_destinations.go). The daemon reads this path
	// and takes none from the environment, so an AgentPlugin's env cannot
	// point the bridge at another file.
	DefaultIncidentDestinationsFile = "/etc/kube-agents/schedule-destinations/" + lib.ScheduleDestinationsFileName
)

// incidentDestinationShapes is, per platform the incident route has a case
// for, the table key its destinations sit under and the shape check a
// value passes, the home channel's. Teams has no entry: the route keeps no
// Teams incident.
var incidentDestinationShapes = map[string]struct {
	key   string
	valid func(string) bool
}{
	lib.NotifyPlatformSlack: {lib.ScheduleDestinationKeySlack, lib.SlackIsHomeChannelID},
	lib.NotifyPlatformGchat: {lib.ScheduleDestinationKeyGchat, lib.GchatIsSpaceName},
}

// incidentDestinationChat reports whether the schedule destinations table
// names chatID for platform, under any schedule. A table that is missing or
// does not parse names nothing, and a value that fails its platform's shape
// check is absent; both are logged.
func (b *Bridge) incidentDestinationChat(platform, chatID string) bool {
	shape, served := incidentDestinationShapes[platform]
	if !served || b.cfg.IncidentDestinationsFile == "" {
		return false
	}
	table, err := lib.ReadScheduleDestinations(b.cfg.IncidentDestinationsFile)
	if err != nil {
		b.cfg.Logger.Warn("schedule destinations table not read; only a home channel's thread keeps a report",
			"file", b.cfg.IncidentDestinationsFile, "err", err)
		return false
	}
	schedules := make([]string, 0, len(table))
	for schedule := range table {
		schedules = append(schedules, schedule)
	}
	sort.Strings(schedules)
	named := false
	for _, schedule := range schedules {
		channel, has := table[schedule][shape.key]
		if !has {
			continue
		}
		if !shape.valid(channel) {
			b.cfg.Logger.Warn("schedule destination ignored: not the shape of a home channel on its platform",
				"file", b.cfg.IncidentDestinationsFile, "schedule", schedule, "platform", shape.key, "channel", channel)
			continue
		}
		if channel == chatID {
			named = true
		}
	}
	return named
}

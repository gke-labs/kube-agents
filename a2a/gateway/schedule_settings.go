package gateway

import (
	"encoding/json"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// scheduleSettingsParts is the scheduleSettings part a script run of rec's
// schedule carries, the run itself and every script child minted from it
// (#10787): always the root row's, which rec's key names (one record per
// schedule, trigger:<source>/<namespace>/<name>), never anything a parent's
// message held. None when rec isn't a schedule's, the watch hasn't synced, the
// row is gone, isn't a built-in, has no settings, has a settings field that
// isn't an object, has no known section that reads, or has settings that pass
// the part's bound: the script then fails visibly on the missing settings,
// never reading them as empty. A known section that doesn't read is left out
// alone and logged by name, the others carried. A part over the bound is
// omitted, never cut, and only its size is logged.
func (g *Gateway) scheduleSettingsParts(rec *SessionRecord, taskID, correlationID string) []lib.Part {
	// Only a schedule's own record in the install's namespace: an event run's
	// record, or one keyed to another namespace, names no row.
	prefix := triggerConversationKey(lib.TriggerSourceSchedule, lib.ScheduleRef{Namespace: g.cfg.Namespace})
	if rec == nil || g.cfg.Namespace == "" || !strings.HasPrefix(rec.Key, prefix) || g.schedules == nil || !g.schedules.synced() {
		return nil
	}
	name := strings.TrimPrefix(rec.Key, prefix)
	if name == "" || strings.Contains(name, "/") {
		return nil
	}
	sched, ok := g.schedules.get(name)
	if !ok || !sched.Builtin {
		return nil
	}
	if sched.SettingsUnreadable {
		g.log.Warn("the schedule's settings don't read; its run carries none", lib.LogKeyTask, taskID, correlationAttr(correlationID), "schedule", name)
		return nil
	}
	for _, section := range sched.SettingsDropped {
		g.log.Warn("a section of the schedule's settings doesn't read; its run carries the others", lib.LogKeyTask, taskID, correlationAttr(correlationID), "schedule", name, "section", section)
	}
	if sched.Settings == nil {
		return nil
	}
	part, err := lib.ScheduleSettingsPart(lib.ScheduleSettings{V: lib.ScheduleSettingsVersion, Settings: *sched.Settings})
	if err != nil {
		g.log.Warn("the schedule's settings were omitted: past the part's bound", lib.LogKeyTask, taskID, correlationAttr(correlationID), "schedule", name, "bytes", scheduleSettingsSize(*sched.Settings))
		return nil
	}
	return []lib.Part{part}
}

// scheduleSettingsSize is the encoded size of sections, for a log line that
// names no value.
func scheduleSettingsSize(sections lib.ScheduleSettingsSections) int {
	raw, err := json.Marshal(lib.ScheduleSettings{V: lib.ScheduleSettingsVersion, Settings: sections})
	if err != nil {
		return 0
	}
	return len(raw)
}

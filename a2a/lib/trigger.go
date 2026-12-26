package lib

import (
	"fmt"
	"strings"
)

// TriggerOriginBuiltin is an origin an unattended trigger may name (#4685): a
// schedule or collector the operator ships. TriggerOriginUser is a
// submission's origin alone: a user's schedule runs at its creator's tier and
// binds no trigger (#5624). TriggerOriginMigrated is the other origin a
// trigger may name.
const TriggerOriginBuiltin = "builtin"

// TriggerOriginMigrated is a migrated schedule's run (#9880): an AgentSchedule
// the operator imported from a Hermes cron job, which names no creator. Its run
// is minted as a built-in's is, a trigger at the unattended tier with no run
// claims, so the rule that a scheduled run (the scheduledRun claim) is never
// unattended holds. Its trigger is schedule/<name> only, and binds no report
// stream and no script. Which schedules may submit it is the gateway's to
// check (both operator-only provenance marks, Accepted, and the provenance
// policy in place).
const TriggerOriginMigrated = "migrated"

// TriggerOriginUser is a user schedule's submission (#5624, Track 7): its
// run goes at its creator's tier and binds no trigger to its grant, so it is
// a submission's origin only (ValidateTriggerSubmit), never a trigger's.
const TriggerOriginUser = "user"

// triggerScheduleSource is the source whose triggers name a schedule, and the
// only one that may bind a report stream.
const triggerScheduleSource = "schedule"

// ValidateTrigger is the check every holder of an unattended trigger shares:
// the capability grant that binds it, the authority block that claims it, and
// the task credential that carries it to the broker. name is <source> or
// <source>/<name>, each a single subject token; origin is builtin or migrated;
// stream is empty or the schedule's own name, so a trigger can bind no report
// stream but its own: a stream is allowed only on schedule/<stream>. A
// migrated trigger is schedule/<name>, with no stream and no script.
func ValidateTrigger(name, origin, stream, script string) error {
	source, rest, hasRest := strings.Cut(name, "/")
	if !ValidSubjectToken(source) || (hasRest && !ValidSubjectToken(rest)) {
		return fmt.Errorf("trigger name %q is not <source> or <source>/<name> of dot-free DNS-1123 labels", name)
	}
	switch origin {
	case TriggerOriginBuiltin:
	case TriggerOriginMigrated:
		if source != triggerScheduleSource || !hasRest {
			return fmt.Errorf("a %q trigger is %s/<name>, not %q", origin, triggerScheduleSource, name)
		}
		if stream != "" || script != "" {
			return fmt.Errorf("a %q trigger binds no report stream and no script", origin)
		}
	default:
		return fmt.Errorf("trigger origin %q is not %q or %q", origin, TriggerOriginBuiltin, TriggerOriginMigrated)
	}
	if stream != "" && (source != triggerScheduleSource || rest != stream) {
		return fmt.Errorf("trigger stream %q is not the trigger's own schedule name (%s/<stream>)", stream, triggerScheduleSource)
	}
	// script names a profile script for a built-in schedule's run (#5622):
	// a DNS-1123 label, never a path, and only on one schedule's trigger,
	// schedule/<name>, as with stream: never a bare schedule.
	if script != "" && !ValidSubjectToken(script) {
		return fmt.Errorf("trigger script %q is not a DNS-1123 label", script)
	}
	if script != "" && (source != triggerScheduleSource || !hasRest) {
		return fmt.Errorf("trigger script %q is on a %q trigger; only a %s/<name> trigger names one", script, source, triggerScheduleSource)
	}
	return nil
}

// ValidateChildScript is the child-script claim's own shape (#8282): the name
// of one script in the child profile's spec.scripts, a DNS-1123 label and never
// a path, as a trigger's script is. Every holder shares it: the grant that binds
// it, the authority block that claims it, and the task credential that carries
// it to the worker. An empty name is refused here; a holder with no claim
// spells that by leaving the field out.
func ValidateChildScript(script string) error {
	if !ValidSubjectToken(script) {
		return fmt.Errorf("child script %q is not a DNS-1123 label", script)
	}
	return nil
}

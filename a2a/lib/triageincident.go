package lib

// IncidentSourceTriage is the incident source of a triage run's report that
// the gateway posted into the alert's thread (a thread delivery naming it).
// The gateway stores and relays a report under it only for a completed run
// whose report offers options (ActionableReport), and only for a trigger on
// TriageIncidentTriggers, the standard of a source an apply acts on. It is
// not on IncidentApplySources yet, so an apply under it is refused until it
// is added there with its eval case and a producer.
const IncidentSourceTriage = "a2a-triage"

// The triage report kinds (the triage persona's `report` parameter): one per
// trigger, fixed by the binary that submits it.
const (
	TriageReportEvent = "event"
	TriageReportDrift = "drift"
	TriageReportStall = "stall"
)

// triageIncidentTrigger is one trigger whose run may be kept under
// IncidentSourceTriage: its <source>/<kind> name and the report kind it
// asks for.
type triageIncidentTrigger struct {
	name, report string
}

// triageIncidentTriggers are the triggers a thread delivery may name
// IncidentSourceTriage for: the event watcher's, the drift detector's, and
// the stall watch's. The stall watch's entry is held for the gateway's
// stall-watch submitter (source triage), whose publisher is not yet wired to
// a run's end; with
// watcherSubmit on, the operator admits triage/stall-watch in
// A2A_TRIGGER_EVENT_KINDS but renders only event-watcher and drift-detector
// into A2A_TRIGGER_THREAD_SOURCES today, so the pair passes only once triage
// is on A2A_TRIGGER_THREAD_SOURCES. Keyed on the
// whole <source>/<kind> pair, so another kind on one of these sources, or
// one of these kinds on another source, is not on it. The one place an
// entry is added.
var triageIncidentTriggers = []triageIncidentTrigger{
	{"event-watcher/k8s-event", TriageReportEvent},
	{"drift-detector/gitops-drift", TriageReportDrift},
	{"triage/stall-watch", TriageReportStall},
}

// TriageIncidentTrigger reports whether a run of trigger, a <source>/<kind>
// trigger name, may be kept under IncidentSourceTriage.
func TriageIncidentTrigger(trigger string) bool {
	_, ok := TriageReportOf(trigger)
	return ok
}

// TriageReportOf is the report kind trigger's triage run asks for, and
// whether trigger is on the list at all.
func TriageReportOf(trigger string) (string, bool) {
	for _, t := range triageIncidentTriggers {
		if t.name == trigger {
			return t.report, true
		}
	}
	return "", false
}

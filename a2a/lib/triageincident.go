package lib

// IncidentSourceTriage is the incident source of a triage run's report that
// the gateway posted into the alert's thread (a thread delivery naming it).
// It is on IncidentApplySources, so the gateway stores and relays a report
// under it only for a completed run whose report offers options
// (ActionableReport), and only for a trigger TriageIncidentTrigger admits.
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
// stall-watch submitter (source triage), which is not in the tree yet; the
// operator renders only event-watcher and drift-detector into
// A2A_TRIGGER_THREAD_SOURCES and A2A_TRIGGER_EVENT_KINDS today, so the pair
// passes only once triage is on A2A_TRIGGER_THREAD_SOURCES. Keyed on the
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

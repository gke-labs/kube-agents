package lib

import "testing"

// TestTriageIncidentTriggers is the list of triggers a report may be kept
// under a2a-triage for, row by row: each pair on it with the report kind it
// asks for, as its wire value, and the near misses that are not. A pair is admitted whole, so
// the stall watch's kind on another source, or its source with another kind,
// or "stall-watch" as a source, is refused.
func TestTriageIncidentTriggers(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		trigger string
		report  string // "" when the trigger is not on the list
	}{
		{"event-watcher/k8s-event", "event"},
		{"drift-detector/gitops-drift", "drift"},
		{"triage/stall-watch", "stall"},
		{"stall-watch/stall", ""},
		{"stall-watch/stall-watch", ""},
		{"stall-watch", ""},
		{"triage/k8s-event", ""},
		{"event-watcher/stall-watch", ""},
		{"triage", ""},
		{"event-watcher/gitops-drift", ""},
		{"event-watcher/ccc-stockout", ""},
		{"schedule/compliance-audit", ""},
		{"alert-webhook/alertmanager", ""},
		{"", ""},
	} {
		got, ok := TriageReportOf(c.trigger)
		if ok != (c.report != "") || got != c.report {
			t.Errorf("TriageReportOf(%q) = %q, %v; want %q, %v", c.trigger, got, ok, c.report, c.report != "")
		}
		if TriageIncidentTrigger(c.trigger) != (c.report != "") {
			t.Errorf("TriageIncidentTrigger(%q) = %v", c.trigger, !(c.report != ""))
		}
	}
}

// TestAnOlderListActsOnNoTriageRow: a bridge from before a2a-triage, whose
// apply list is the kanban notifier's alone, acts on no a2a-triage report,
// whatever it offers. So a rollback past this change fails closed.
func TestAnOlderListActsOnNoTriageRow(t *testing.T) {
	const offers = "## What to do\n- **Option A (Raise the limit):** edit it.\n"
	if !IncidentOffersFix(IncidentSourceTriage, offers) {
		t.Fatal("the current list does not act on an a2a-triage report that offers options")
	}
	saved := incidentApplySources
	t.Cleanup(func() { incidentApplySources = saved })
	incidentApplySources = []string{IncidentSourceKanbanTriage}
	if IncidentOffersFix(IncidentSourceTriage, offers) {
		t.Fatal("a list without a2a-triage acted on an a2a-triage report")
	}
}

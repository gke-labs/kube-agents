package lib

import "testing"

// The alert runs' incident source is the gateway's alone: a thread delivery
// that names it is refused, as one that names the scheduled reports' is, and
// a keep of the gateway may name it. Each other word reads the same in both
// checks.
func TestTheAlertRunsIncidentSourceIsTheGatewaysAlone(t *testing.T) {
	t.Parallel()
	if !incidentSourcePattern.MatchString(IncidentSourceAlert) {
		t.Fatalf("%q does not have the form of a gateway incident source", IncidentSourceAlert)
	}
	for _, c := range []struct {
		source           string
		delivery, keeper bool
	}{
		{IncidentSourceAlert, false, true},
		{IncidentSourceSchedule, false, false},
		{ScheduleDeliveryThreadSource, true, true},
		{"a2a-triage", true, true},
		{"a2a-alert-2", true, true},
		{"kanban", false, false},
		{"a2a-Alert", false, false},
		{"", false, false},
	} {
		if got := ValidIncidentSource(c.source); got != c.delivery {
			t.Errorf("ValidIncidentSource(%q) = %v, want %v", c.source, got, c.delivery)
		}
		if got := ValidKeptIncidentSource(c.source); got != c.keeper {
			t.Errorf("ValidKeptIncidentSource(%q) = %v, want %v", c.source, got, c.keeper)
		}
	}
}

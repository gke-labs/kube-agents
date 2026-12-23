package lib

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The list holds the kanban notifier's triage source alone, and a copy of it
// does not reach the list. A value off it reads as none. Catches: a source
// added without a test; a caller that grows the list through the copy.
func TestCardReportSourcesHoldTheKanbanTriageSourceAlone(t *testing.T) {
	t.Parallel()
	if got := CardReportSources(); !reflect.DeepEqual(got, []string{"kanban-triage"}) || IncidentSourceKanbanTriage != "kanban-triage" {
		t.Fatalf("CardReportSources = %q, IncidentSourceKanbanTriage = %q, want [kanban-triage]", got, IncidentSourceKanbanTriage)
	}
	copied := CardReportSources()
	copied[0] = "other"
	if CardReportSources()[0] != IncidentSourceKanbanTriage {
		t.Fatal("writing the copy changed the list")
	}
	if got := CardReportSource(IncidentSourceKanbanTriage); got != IncidentSourceKanbanTriage {
		t.Errorf("CardReportSource(kanban-triage) = %q", got)
	}
	for _, off := range []string{"", "Kanban-Triage", "kanban-triage ", "kanban", IncidentSourceAlert, IncidentSourceSchedule, "a2a-trigger"} {
		if got := CardReportSource(off); got != "" {
			t.Errorf("CardReportSource(%q) = %q, want none", off, got)
		}
	}
}

// A card's report goes out on the part under cardSource and is read back
// from it, with Source naming it. A card source off the list, or beside an
// incident source, is written and read as none and the report stands; the
// incident source field still refuses kanban-triage as before.
// Catches: a card source the part refuses (the turn would lose its report);
// a value off the list that reaches the reader; the source put under
// incidentSource, which a reader from before this field refuses.
func TestPushedReportCarriesACardSource(t *testing.T) {
	t.Parallel()
	want := PushedReport{TaskID: "task-root", Text: "## What to do\n- Option A: roll back", CardSource: IncidentSourceKanbanTriage}
	part, err := PushedReportPart(want)
	if err != nil {
		t.Fatalf("PushedReportPart refused a card source: %v", err)
	}
	if !strings.Contains(string(part.Data), `"cardSource":"kanban-triage"`) || strings.Contains(string(part.Data), "incidentSource") {
		t.Errorf("the part = %s, want the card source under cardSource alone", part.Data)
	}
	got, ok, err := PushedReportOf([]Part{part})
	if err != nil || !ok || got != want || got.Source() != IncidentSourceKanbanTriage {
		t.Fatalf("PushedReportOf = %+v %v %v, want %+v", got, ok, err, want)
	}
	if got := (PushedReport{IncidentSource: IncidentSourceAlert, CardSource: IncidentSourceKanbanTriage}).Source(); got != IncidentSourceAlert {
		t.Errorf("Source with both set = %q, want the incident source", got)
	}

	for name, r := range map[string]PushedReport{
		"off the list":         {Text: "report", CardSource: "kanban-other"},
		"beside an alert mark": {Text: "report", IncidentSource: IncidentSourceAlert, CardSource: IncidentSourceKanbanTriage},
	} {
		wantRead := PushedReport{Text: r.Text, IncidentSource: r.IncidentSource}
		written, err := PushedReportPart(r)
		if err != nil {
			t.Errorf("%s: PushedReportPart = %v, want the report written with no card source", name, err)
		} else if read, _, err := PushedReportOf([]Part{written}); err != nil || read != wantRead {
			t.Errorf("%s: written part read back = %+v %v, want %+v", name, read, err, wantRead)
		}
		raw, _ := json.Marshal(map[string]PushedReport{"pushedReport": r})
		if read, ok, err := PushedReportOf([]Part{{Kind: "data", Data: raw}}); err != nil || !ok || read != wantRead {
			t.Errorf("%s: PushedReportOf = %+v %v %v, want %+v", name, read, ok, err, wantRead)
		}
	}
	if _, err := PushedReportPart(PushedReport{Text: "report", IncidentSource: IncidentSourceKanbanTriage}); err == nil {
		t.Error("PushedReportPart accepted kanban-triage as an incident source")
	}
}

// pushedReportBeforeCardSource, reportRecordBeforeCardSource and
// notifyRequestBeforeSource are the three shapes as a reader from before
// this change decodes them.
type pushedReportBeforeCardSource struct {
	TaskID         string `json:"taskId,omitempty"`
	Text           string `json:"text"`
	IncidentSource string `json:"incidentSource,omitempty"`
}

type reportRecordBeforeCardSource struct {
	Text           string `json:"text"`
	IncidentSource string `json:"incident_source,omitempty"`
}

type notifyRequestBeforeSource struct {
	Text         string `json:"text"`
	Conversation string `json:"conversation,omitempty"`
	Report       bool   `json:"report,omitempty"`
}

// Each new field decodes cleanly, and is dropped, by a reader from before it
// (encoding/json ignores a key the struct does not have): a card's report on
// the part and on the stored row reads with no incident source, which such a
// reader's validation takes, and a notify request reads as a report with no
// source. Catches: the card source moved under a key an older reader
// validates.
func TestAReaderFromBeforeTheFieldsReadsACardReportWithNoSource(t *testing.T) {
	t.Parallel()
	part, err := PushedReportPart(PushedReport{Text: "report", CardSource: IncidentSourceKanbanTriage})
	if err != nil {
		t.Fatal(err)
	}
	var wrapped map[string]pushedReportBeforeCardSource
	if err := json.Unmarshal(part.Data, &wrapped); err != nil || wrapped["pushedReport"] != (pushedReportBeforeCardSource{Text: "report"}) {
		t.Errorf("the part as an older reader decodes it = %+v %v", wrapped, err)
	}
	row, _ := json.Marshal(ReportRecord{Text: "report", Source: ReportSourceRelay, PostedAt: time.Unix(0, 0).UTC(), CardSource: IncidentSourceKanbanTriage})
	var oldRow reportRecordBeforeCardSource
	if err := json.Unmarshal(row, &oldRow); err != nil || oldRow != (reportRecordBeforeCardSource{Text: "report"}) {
		t.Errorf("the row as an older reader decodes it = %+v %v", oldRow, err)
	}
	var back ReportRecord
	if err := json.Unmarshal(row, &back); err != nil || back.CardSource != IncidentSourceKanbanTriage || back.IncidentSource != "" {
		t.Errorf("the row read back = %+v %v, want card_source kept apart from incident_source", back, err)
	}
	body, _ := json.Marshal(NotifyRequest{Text: "report", Conversation: "slack:C/1.2", ContextID: "ctx", Report: true, Source: IncidentSourceKanbanTriage})
	if !strings.Contains(string(body), `"source":"kanban-triage"`) {
		t.Errorf("the request = %s, want the source under source", body)
	}
	var oldReq notifyRequestBeforeSource
	if err := json.Unmarshal(body, &oldReq); err != nil || oldReq != (notifyRequestBeforeSource{Text: "report", Conversation: "slack:C/1.2", Report: true}) {
		t.Errorf("the request as an older gateway decodes it = %+v %v", oldReq, err)
	}
}

// The current reader takes a part carrying cardSource as a newer gateway
// writes it: kanban-triage is read as the card source, and a value off the
// list (a source a later gateway lists), or one beside an incidentSource, is
// read as none, never as an error that drops the report.
// Catches: a reader that refuses the part (the turn would lose its report).
func TestTheCurrentReaderTakesAPartCarryingACardSource(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct {
		data string
		want PushedReport
	}{
		"listed": {`{"pushedReport":{"text":"report","cardSource":"kanban-triage"}}`,
			PushedReport{Text: "report", CardSource: IncidentSourceKanbanTriage}},
		"off the list": {`{"pushedReport":{"taskId":"task-root","text":"report","cardSource":"kanban-later"}}`,
			PushedReport{TaskID: "task-root", Text: "report"}},
		"not a source's shape": {`{"pushedReport":{"text":"report","cardSource":"Kanban Triage/../x"}}`,
			PushedReport{Text: "report"}},
		"beside an incident source": {`{"pushedReport":{"text":"report","incidentSource":"a2a-alert","cardSource":"kanban-triage"}}`,
			PushedReport{Text: "report", IncidentSource: IncidentSourceAlert}},
	} {
		got, found, err := PushedReportOf([]Part{{Kind: "data", Data: json.RawMessage(tc.data)}})
		if err != nil || !found || got != tc.want {
			t.Errorf("%s: PushedReportOf = %+v %v %v, want %+v", name, got, found, err, tc.want)
		}
		var raw map[string]PushedReport
		if err := json.Unmarshal([]byte(tc.data), &raw); err != nil {
			t.Fatal(err)
		}
		if err := validatePushedReport(raw["pushedReport"]); err != nil {
			t.Errorf("%s: validatePushedReport = %v, want the part taken", name, err)
		}
	}
}

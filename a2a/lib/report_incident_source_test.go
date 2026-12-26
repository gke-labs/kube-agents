package lib

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The incident source of an alert run goes out on the part under
// incidentSource and is read back from it; a report with none writes no such
// key, and a part from a gateway from before the field reads with none.
// Catches: a key that the reader does not take; a part with no mark that
// grows a key; an older part that fails to decode.
func TestPushedReportIncidentSourceRoundTrip(t *testing.T) {
	t.Parallel()
	want := PushedReport{Text: "disk pressure on np-quartz-7", IncidentSource: IncidentSourceAlert}
	part, err := PushedReportPart(want)
	if err != nil {
		t.Fatal(err)
	}
	if string(part.Data) != `{"pushedReport":{"text":"disk pressure on np-quartz-7","incidentSource":"a2a-alert"}}` {
		t.Errorf("the part = %s, want the incident source under incidentSource", part.Data)
	}
	got, ok, err := PushedReportOf([]Part{part})
	if err != nil || !ok || got != want {
		t.Errorf("PushedReportOf = %+v %v %v, want %+v", got, ok, err, want)
	}
	plain, _ := PushedReportPart(PushedReport{Text: "a scheduled report"})
	if strings.Contains(string(plain.Data), "incidentSource") {
		t.Errorf("a report with no incident source carries the key: %s", plain.Data)
	}
	older := Part{Kind: "data", Data: json.RawMessage(`{"pushedReport":{"taskId":"task-root","text":"from an older gateway"}}`)}
	old, ok, err := PushedReportOf([]Part{older})
	if err != nil || !ok || old != (PushedReport{TaskID: "task-root", Text: "from an older gateway"}) {
		t.Errorf("an older part = %+v %v %v, want it read with no incident source", old, ok, err)
	}
}

// The incident source on a part is one that a keep of the gateway may name
// (ValidKeptIncidentSource): the alert runs' own or a thread delivery's.
// Each other word is refused on the way out, and is an error on the way in,
// so the reader goes on as though the turn carried no report.
func TestPushedReportRefusesAnIncidentSourceThatIsNotTheGateways(t *testing.T) {
	t.Parallel()
	for _, source := range []string{IncidentSourceAlert, "a2a-trigger"} {
		if _, err := PushedReportPart(PushedReport{Text: "report", IncidentSource: source}); err != nil {
			t.Errorf("%q: PushedReportPart refused a source of the gateway: %v", source, err)
		}
	}
	for name, source := range map[string]string{
		"the scheduled reports' own": IncidentSourceSchedule,
		"no a2a- in front":           "alert",
		"a sender's text":            "alert-webhook/pagerduty",
		"upper case":                 "A2A-ALERT",
		"too long":                   "a2a-" + strings.Repeat("x", 29),
	} {
		r := PushedReport{Text: "report", IncidentSource: source}
		if _, err := PushedReportPart(r); err == nil {
			t.Errorf("%s: PushedReportPart accepted %q", name, source)
		}
		raw, _ := json.Marshal(map[string]PushedReport{"pushedReport": r})
		if _, ok, err := PushedReportOf([]Part{{Kind: "data", Data: raw}}); !ok || err == nil {
			t.Errorf("%s: PushedReportOf = ok %v err %v, want found and refused", name, ok, err)
		}
	}
}

// The incident source is stored on a report row under incident_source and
// read back from it; a row with none writes no such key, and a row written
// before the field existed decodes with none and each other field whole. It
// is a field of its own: source stays the writer of the row. Catches: a key
// that another version of the gateway does not read; a mark that lands in
// the writer's field; an older row that fails to decode.
func TestReportRecordIncidentSource(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 12, 17, 10, 4, 5, 0, time.UTC)
	with := ReportRecord{Text: "t", Source: ReportSourceRelay, PostedAt: at, Conversation: "slack:C/1.2", ChatID: "C", ThreadID: "1.2", MessageID: "1.3", IncidentSource: IncidentSourceAlert}
	raw, err := json.Marshal(with)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"incident_source":"a2a-alert"`) || !strings.Contains(string(raw), `"source":"relay"`) {
		t.Errorf("row = %s, want incident_source a2a-alert beside source relay", raw)
	}
	var back ReportRecord
	if err := json.Unmarshal(raw, &back); err != nil || !reflect.DeepEqual(back, with) {
		t.Errorf("read back = %+v %v, want %+v", back, err, with)
	}
	without := with
	without.IncidentSource = ""
	if raw, _ := json.Marshal(without); strings.Contains(string(raw), "incident_source") {
		t.Errorf("a row with no incident source carries the key: %s", raw)
	}
	older := `{"text":"t","source":"relay","posted_at":"2026-12-17T10:04:05Z","conversation":"slack:C/1.2","root":"","chat_id":"C","thread_id":"1.2","message_id":"1.3"}`
	var old ReportRecord
	if err := json.Unmarshal([]byte(older), &old); err != nil || !reflect.DeepEqual(old, without) {
		t.Errorf("an older row = %+v %v, want %+v", old, err, without)
	}
}

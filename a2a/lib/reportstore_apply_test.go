package lib

import (
	"encoding/json"
	"testing"
	"time"
)

// applyRow is a relay row in thread (C, 1.1) posted at at, under source as
// its card source ("" for none).
func applyRow(text, source string, at time.Time) ReportRecord {
	return ReportRecord{
		Text: text, Source: ReportSourceRelay, PostedAt: at, Conversation: "slack:C/1.1",
		ChatID: "C", ThreadID: "1.1", MessageID: "m-" + text, CardSource: source,
	}
}

// replaceRow writes next over stored as PutReport does, stored nil for no
// row.
func replaceRow(stored *ReportRecord, next ReportRecord) *ReportRecord {
	out := next.WithApply(stored, next.PostedAt.Add(-14*24*time.Hour))
	return &out
}

// The first apply-list report kept in a thread is its apply report, and a
// later one, though stored and newest, is not; a report off the list is
// never marked, and the first list report after one is.
func TestTheFirstApplyListReportInAThreadIsItsApplyReport(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	if !IncidentApplySource(listed) || IncidentApplySource("") || IncidentApplySource(IncidentSourceAlert) {
		t.Fatalf("membership: %v", IncidentApplySources())
	}

	row := replaceRow(nil, applyRow("first", listed, at))
	row = replaceRow(row, applyRow("second", listed, at.Add(time.Minute)))
	if row.Text != "second" {
		t.Fatalf("the newest report is not the row's: %q", row.Text)
	}
	if row.ApplyReport == nil || row.ApplyReport.Text != "first" || row.ApplyReport.MessageID != "m-first" || row.ApplyReport.Source() != listed {
		t.Fatalf("apply report = %+v, want the first", row.ApplyReport)
	}

	off := replaceRow(nil, applyRow("alert", "", at))
	off.IncidentSource = IncidentSourceAlert
	off = replaceRow(off, *off)
	if off.ApplyReport != nil {
		t.Fatalf("a report off the list was marked: %+v", off.ApplyReport)
	}
	off = replaceRow(off, applyRow("plain", "", at.Add(time.Minute)))
	if off.ApplyReport != nil {
		t.Fatalf("a report with no source was marked: %+v", off.ApplyReport)
	}
	off = replaceRow(off, applyRow("triage", listed, at.Add(2*time.Minute)))
	if off.ApplyReport == nil || off.ApplyReport.Text != "triage" {
		t.Fatalf("the first list report after others = %+v, want marked", off.ApplyReport)
	}
	if again := replaceRow(off, applyRow("plain-2", "", at.Add(3*time.Minute))); again.ApplyReport == nil || again.ApplyReport.Text != "triage" {
		t.Fatalf("a later report dropped the mark: %+v", again.ApplyReport)
	}

	// An apply source as the incident source counts as it does as the card
	// source.
	byIncident := applyRow("incident", "", at)
	byIncident.IncidentSource = listed
	if got := replaceRow(nil, byIncident); got.ApplyReport == nil {
		t.Fatal("an apply source as incident source was not marked")
	}
	// A writer's own ApplyReport is never taken.
	forged := applyRow("forged", "", at)
	forged.ApplyReport = &ApplyReport{Text: "forged"}
	forged.ApplyRecord = &ApplyRecord{Option: "A", At: at}
	if got := replaceRow(nil, forged); got.ApplyReport != nil || got.ApplyRecord != nil {
		t.Fatalf("a writer's own apply fields were kept: %+v %+v", got.ApplyReport, got.ApplyRecord)
	}
}

// The apply report and its record expire reportRetention after the apply
// report was posted, whatever later reports keep the row alive; after that
// the next list report is the thread's apply report.
func TestAnApplyReportAndItsRecordExpireTogether(t *testing.T) {
	t.Parallel()
	retention := 14 * 24 * time.Hour
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	row := replaceRow(nil, applyRow("first", listed, at))
	row.ApplyRecord = &ApplyRecord{Option: "A", At: at.Add(time.Hour)}
	if report, rec := row.LiveApply(at.Add(time.Second).Add(-retention)); report == nil || rec == nil {
		t.Fatalf("live apply within retention = %+v %+v", report, rec)
	}
	if report, rec := row.LiveApply(at.Add(time.Second)); report != nil || rec != nil {
		t.Fatalf("live apply past retention = %+v %+v, want none", report, rec)
	}
	later := replaceRow(row, applyRow("later", listed, at.Add(retention+time.Second)))
	if later.ApplyReport == nil || later.ApplyReport.Text != "later" || later.ApplyRecord != nil {
		t.Fatalf("after expiry = %+v %+v, want the later report and no record", later.ApplyReport, later.ApplyRecord)
	}
	var none *ReportRecord
	if report, rec := none.LiveApply(at); report != nil || rec != nil {
		t.Fatal("no row reads as an apply")
	}
}

// A row as a gateway from before the apply fields wrote it decodes as no
// apply report, and a row with them decodes in the old shape with the rest
// as it was.
func TestApplyFieldsAreOptionalBothWays(t *testing.T) {
	t.Parallel()
	old := []byte(`{"text":"old","source":"relay","posted_at":"2026-12-01T09:00:00Z","conversation":"slack:C/1.1","root":"","chat_id":"C","thread_id":"1.1","message_id":"m1","card_source":"kanban-triage","epoch":3}`)
	var rec ReportRecord
	if err := json.Unmarshal(old, &rec); err != nil {
		t.Fatal(err)
	}
	if rec.Text != "old" || rec.CardSource != "kanban-triage" || rec.ApplyReport != nil || rec.ApplyRecord != nil {
		t.Fatalf("old row = %+v", rec)
	}
	if report, applied := rec.LiveApply(time.Time{}); report != nil || applied != nil {
		t.Fatal("an old row reads as an apply report")
	}
	// A row with neither field encodes as it did.
	if raw, _ := json.Marshal(rec); string(raw) != string(old) {
		t.Fatalf("re-encoded old row:\n%s\nwant\n%s", raw, old)
	}

	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	fresh := replaceRow(nil, applyRow("new", IncidentApplySources()[0], at))
	fresh.ApplyRecord = &ApplyRecord{Option: "B", At: at, SessionTaskID: "task-1", CorrelationID: "corr-1"}
	raw, err := json.Marshal(fresh)
	if err != nil {
		t.Fatal(err)
	}
	// The record as the gateway before the fields declared it.
	var before struct {
		Text           string    `json:"text"`
		Source         string    `json:"source"`
		PostedAt       time.Time `json:"posted_at"`
		Conversation   string    `json:"conversation"`
		Root           string    `json:"root"`
		ChatID         string    `json:"chat_id"`
		ThreadID       string    `json:"thread_id"`
		MessageID      string    `json:"message_id,omitempty"`
		IncidentSource string    `json:"incident_source,omitempty"`
		CardSource     string    `json:"card_source,omitempty"`
		Epoch          uint64    `json:"epoch,omitempty"`
	}
	if err := json.Unmarshal(raw, &before); err != nil {
		t.Fatalf("old decoder on a new row: %v", err)
	}
	if before.Text != "new" || before.CardSource != fresh.CardSource || !before.PostedAt.Equal(at) || before.MessageID != "m-new" {
		t.Fatalf("old decoder read %+v", before)
	}
	var back ReportRecord
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}
	if back.ApplyReport == nil || *back.ApplyReport != *fresh.ApplyReport || back.ApplyRecord == nil || *back.ApplyRecord != *fresh.ApplyRecord {
		t.Fatalf("round trip = %+v %+v", back.ApplyReport, back.ApplyRecord)
	}
}

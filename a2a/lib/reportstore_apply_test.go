package lib

import (
	"encoding/json"
	"strings"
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

// markOf is r's apply report as a reader gets it (LiveApply), with no
// retention horizon.
func markOf(r *ReportRecord) *ApplyReport {
	mark, _ := r.LiveApply(time.Time{})
	return mark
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
	if mark := markOf(off); mark == nil || mark.Text != "triage" {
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
	supplied := applyRow("supplied", "", at)
	supplied.ApplyReport = &ApplyReport{Text: "supplied"}
	supplied.ApplyRecord = &ApplyRecord{Option: "A", At: at}
	if got := replaceRow(nil, supplied); got.ApplyReport != nil || got.ApplyRecord != nil {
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
	if mark := markOf(later); mark == nil || mark.Text != "later" || later.ApplyRecord != nil {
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

// A stored row that lacks ApplyV, as a gateway from before the apply fields
// writes it, closes the thread for apply: the next row is closed with no
// apply report though its report is on the list, the closed state is
// carried, and LiveApply reads no apply state on either. No row at all is a
// new thread, marked as usual.
func TestARowWithoutTheApplyStampClosesTheThread(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	old := applyRow("old", listed, at)
	// Even apply fields on a row without the stamp are not believed.
	old.ApplyReport = applyReportOf(&old)
	if report, rec := old.LiveApply(at); report != nil || rec != nil {
		t.Fatal("a row without the stamp reads as an apply")
	}
	row := replaceRow(&old, applyRow("new", listed, at.Add(time.Minute)))
	if row.ApplyV != ReportApplyVersion || !row.ApplyClosed || row.ApplyReport != nil || row.ApplyRecord != nil {
		t.Fatalf("over an old row = %+v, want stamped and closed", row)
	}
	row = replaceRow(row, applyRow("newer", listed, at.Add(2*time.Minute)))
	if !row.ApplyClosed || row.ApplyReport != nil {
		t.Fatalf("the closed state was not carried: %+v", row)
	}
	row.ApplyReport = applyReportOf(row)
	if report, _ := row.LiveApply(at); report != nil {
		t.Fatal("a closed row reads as an apply")
	}
	if fresh := replaceRow(nil, applyRow("fresh", listed, at)); fresh.ApplyClosed || fresh.ApplyReport == nil || fresh.ApplyV != ReportApplyVersion {
		t.Fatalf("a new thread = %+v, want marked", fresh)
	}
}

// The record lives exactly as long as its apply report, whatever its own
// At; KeepLiveApply drops both once the apply report is past; Names ties a
// record to the apply report it was made against.
func TestAnApplyRecordLivesAsLongAsItsMark(t *testing.T) {
	t.Parallel()
	retention := 14 * 24 * time.Hour
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	row := replaceRow(nil, applyRow("first", IncidentApplySources()[0], at))
	row.ApplyRecord = &ApplyRecord{Option: "A", At: at.Add(-60 * 24 * time.Hour), ReportMessageID: "m-first", ReportPostedAt: at}
	if _, rec := row.LiveApply(at.Add(-retention)); rec == nil {
		t.Fatal("a backdated record expired before its mark")
	}
	if !row.ApplyReport.Names(row.ApplyRecord) {
		t.Fatal("the record does not name its mark")
	}
	other := *row.ApplyRecord
	other.ReportPostedAt = at.Add(time.Second)
	if row.ApplyReport.Names(&other) {
		t.Fatal("a record naming another posting time names the mark")
	}
	other = *row.ApplyRecord
	other.ReportMessageID = "m-other"
	if row.ApplyReport.Names(&other) {
		t.Fatal("a record naming another message names the mark")
	}
	live := *row
	live.KeepLiveApply(at.Add(-retention))
	if live.ApplyReport == nil || live.ApplyRecord == nil {
		t.Fatal("KeepLiveApply dropped live apply state")
	}
	past := *row
	past.KeepLiveApply(at.Add(time.Second))
	if past.ApplyReport != nil || past.ApplyRecord != nil || past.Text != "first" {
		t.Fatalf("KeepLiveApply past retention = %+v", past)
	}
}

// Only a row at its conversation's thread address takes an apply report: a
// console row (key, key#root) never does, nor a row whose address is not
// its conversation's thread.
func TestOnlyAThreadRowIsMarked(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	console := applyRow("console", listed, at)
	console.Conversation, console.ChatID, console.ThreadID = "console:abc", "console:abc", "console:abc"+ReportReplyTaskSep+"task-1"
	off := applyRow("off", listed, at)
	off.ThreadID = "2.2"
	for _, rec := range []ReportRecord{console, off} {
		if got := replaceRow(nil, rec); got.ApplyReport != nil || got.ApplyV != ReportApplyVersion {
			t.Fatalf("%s = %+v, want stamped and unmarked", rec.Text, got)
		}
	}
}

// The apply report of a row's own report is stored without its text, so a
// single listed report's row is about the size of the same row without the
// apply fields; LiveApply reads the text from the row, and a later report
// carries the earlier mark with its text.
func TestAnApplyReportOfTheRowsOwnReportIsStoredOnce(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	first := applyRow("first", listed, at)
	first.Text = strings.Repeat("t", 4096)
	row := replaceRow(nil, first)
	if row.ApplyReport == nil || row.ApplyReport.Text != "" || row.ApplyReport.MessageID != "m-first" {
		t.Fatalf("stored apply report = %+v, want the mark's identity alone", row.ApplyReport)
	}
	if mark := markOf(row); mark == nil || mark.Text != first.Text || mark.Source() != listed {
		t.Fatalf("live apply report = %+v, want the row's report", mark)
	}
	raw, err := json.Marshal(row)
	if err != nil {
		t.Fatal(err)
	}
	plain := first
	upstream, err := json.Marshal(plain)
	if err != nil {
		t.Fatal(err)
	}
	if extra := len(raw) - len(upstream); extra > 300 {
		t.Fatalf("a single listed report's row is %d bytes over the row without apply fields (%d), want a few hundred at most", extra, len(upstream))
	}

	later := replaceRow(row, applyRow("later", listed, at.Add(time.Minute)))
	if later.ApplyReport == nil || later.ApplyReport.Text != first.Text {
		t.Fatalf("carried apply report = %+v, want its own text", later.ApplyReport)
	}
	// The same message and time with another text keeps the mark's own.
	edited := applyRow("first", listed, at)
	edited.Text = "edited"
	if got := replaceRow(row, edited); got.ApplyReport == nil || got.ApplyReport.Text != first.Text {
		t.Fatalf("an edit over the mark's report = %+v, want the mark's text", got.ApplyReport)
	}
}

// Slim keeps a row's apply state and drops its report: the thread's next
// listed report is not marked and the record stays; HoldsApplyState says
// which rows the store's bounds keep that way.
func TestASlimRowKeepsTheApplyStateAlone(t *testing.T) {
	t.Parallel()
	retention := 14 * 24 * time.Hour
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	listed := IncidentApplySources()[0]
	row := replaceRow(nil, applyRow("first", listed, at))
	row = replaceRow(row, applyRow("second", "", at.Add(time.Minute)))
	row.ApplyRecord = &ApplyRecord{Option: "A", At: at, ReportMessageID: "m-first", ReportPostedAt: at}
	horizon := at.Add(time.Hour).Add(-retention)
	if !row.HoldsApplyState(horizon) {
		t.Fatal("a marked row does not hold apply state")
	}
	slim := row.Slim()
	if !slim.NoReport || slim.Text != "" || slim.MessageID != "" || slim.CardSource != "" || !slim.PostedAt.Equal(row.PostedAt) || slim.ChatID != "C" || slim.ThreadID != "1.1" || slim.Source != row.Source {
		t.Fatalf("slim row = %+v", slim)
	}
	if slim.ApplyReport == nil || slim.ApplyReport.Text != "" || slim.ApplyReport.MessageID != "m-first" || slim.ApplyRecord == nil || *slim.ApplyRecord != *row.ApplyRecord {
		t.Fatalf("slim apply state = %+v %+v", slim.ApplyReport, slim.ApplyRecord)
	}
	if !slim.HoldsApplyState(horizon) {
		t.Fatal("a slim row does not hold apply state")
	}
	next := replaceRow(&slim, applyRow("third", listed, at.Add(2*time.Minute)))
	if next.NoReport || next.Text != "third" || next.ApplyReport == nil || next.ApplyReport.MessageID != "m-first" || next.ApplyRecord == nil {
		t.Fatalf("a report over a slim row = %+v, want the report and the kept mark and record", next)
	}

	closed := *row
	closed.ApplyReport, closed.ApplyRecord, closed.ApplyClosed = nil, nil, true
	if s := closed.Slim(); !s.HoldsApplyState(at.Add(10*retention)) || !s.ApplyClosed {
		t.Fatalf("a closed slim row = %+v, want closed and held", s)
	}
	if row.HoldsApplyState(at.Add(time.Second)) {
		t.Fatal("an expired mark holds apply state")
	}
	unstamped := *row
	unstamped.ApplyV = 0
	if unstamped.HoldsApplyState(horizon) {
		t.Fatal("a row without the stamp holds apply state")
	}
	console := closed
	console.Conversation, console.ChatID, console.ThreadID = "console:abc", "console:abc", "console:abc"+ReportReplyTaskSep+"task-1"
	if console.HoldsApplyState(horizon) {
		t.Fatal("a closed console row holds apply state")
	}
}

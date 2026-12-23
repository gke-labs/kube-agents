package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// applyRelayRow is a relay row at addr posted at at, its report kept under
// source as its card source ("" for none).
func applyRelayRow(addr lib.ReportAddress, text, source string, at time.Time) *lib.ReportRecord {
	return &lib.ReportRecord{
		Text: text, Source: lib.ReportSourceRelay, PostedAt: at, Conversation: "slack:" + addr.ChatID + "/" + addr.ThreadID,
		ChatID: addr.ChatID, ThreadID: addr.ThreadID, MessageID: "m-" + text, CardSource: source,
	}
}

// Through the registry: the first apply-list report a thread's row takes is
// its apply report and a second is stored but not marked; a report off the
// list is never marked, the first list report after it is; each thread has
// its own; the apply record round-trips and the first one stands.
func TestPutReportKeepsTheFirstApplyListReportPerThread(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	one := lib.ReportAddress{ChatID: "C1", ThreadID: "1.1"}
	two := lib.ReportAddress{ChatID: "C1", ThreadID: "2.2"}

	for i, rec := range []*lib.ReportRecord{
		applyRelayRow(one, "first", listed, at),
		applyRelayRow(one, "second", listed, at.Add(time.Minute)),
		applyRelayRow(two, "alert", "", at),
		applyRelayRow(two, "plain", "", at.Add(time.Minute)),
	} {
		if i == 2 {
			rec.IncidentSource = lib.IncidentSourceAlert
		}
		if err := reg.PutReport(ctx, rec); err != nil {
			t.Fatal(err)
		}
	}
	now := at.Add(time.Hour)
	if row, _ := reg.GetReport(ctx, one); row == nil || row.Text != "second" {
		t.Fatalf("thread one's newest = %+v, want second", row)
	}
	if got, err := reg.ApplyReport(ctx, one, now); err != nil || got == nil || got.Text != "first" {
		t.Fatalf("thread one's apply report = %+v %v, want first", got, err)
	}
	if got, err := reg.ApplyReport(ctx, two, now); err != nil || got != nil {
		t.Fatalf("thread two, off the list = %+v %v, want none", got, err)
	}
	if err := reg.PutApplyRecord(ctx, two, lib.ApplyRecord{Option: "A", At: now}); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("apply with no apply report = %v, want errNoApplyReport", err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(two, "triage", listed, at.Add(2*time.Minute))); err != nil {
		t.Fatal(err)
	}
	if got, _ := reg.ApplyReport(ctx, two, now); got == nil || got.Text != "triage" {
		t.Fatalf("thread two's first list report = %+v, want marked", got)
	}
	if got, _ := reg.ApplyReport(ctx, one, now); got == nil || got.Text != "first" {
		t.Fatalf("thread two's write moved thread one's mark: %+v", got)
	}

	want := lib.ApplyRecord{Option: "B", At: now, SessionTaskID: "task-9", CorrelationID: "corr-9", ReportMessageID: "m-first", ReportPostedAt: at}
	if got, err := reg.GetApplyRecord(ctx, one, now); err != nil || got != nil {
		t.Fatalf("apply record before one = %+v %v", got, err)
	}
	if err := reg.PutApplyRecord(ctx, one, want); err != nil {
		t.Fatal(err)
	}
	if got, err := reg.GetApplyRecord(ctx, one, now); err != nil || got == nil || *got != want {
		t.Fatalf("apply record = %+v %v, want %+v", got, err, want)
	}
	if got, _ := reg.GetApplyRecord(ctx, two, now); got != nil {
		t.Fatalf("thread two got thread one's record: %+v", got)
	}
	if err := reg.PutApplyRecord(ctx, one, lib.ApplyRecord{Option: "C", At: now, ReportMessageID: "m-first", ReportPostedAt: at}); !errors.Is(err, errApplyRecorded) {
		t.Fatalf("a second apply = %v, want errApplyRecorded", err)
	}
	// A later report keeps both, and its text is the row's.
	if err := reg.PutReport(ctx, applyRelayRow(one, "third", listed, at.Add(2*time.Minute))); err != nil {
		t.Fatal(err)
	}
	if row, ok := readReportRow(t, reportKV(t, r), one.Key()); !ok || row.Text != "third" || row.ApplyReport == nil || row.ApplyReport.Text != "first" || row.ApplyRecord == nil || *row.ApplyRecord != want {
		t.Fatalf("after a later report = %+v", row)
	}
}

// The apply report and its record expire reportRetention after the apply
// report's posting: reads past it see neither, an apply then is refused,
// and the prune deletes the row with both once its newest report is past.
func TestAnApplyReportAndItsRecordExpireWithRetention(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C5", ThreadID: "5.5"}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "triage", listed, at)); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: at.Add(time.Hour), ReportMessageID: "m-triage", ReportPostedAt: at}); err != nil {
		t.Fatal(err)
	}
	within, past := at.Add(reportRetention-time.Second), at.Add(reportRetention+time.Second)
	if got, _ := reg.ApplyReport(ctx, addr, within); got == nil {
		t.Fatal("apply report within retention is gone")
	}
	if got, _ := reg.GetApplyRecord(ctx, addr, within); got == nil {
		t.Fatal("apply record within retention is gone")
	}
	if got, _ := reg.ApplyReport(ctx, addr, past); got != nil {
		t.Fatalf("apply report past retention = %+v", got)
	}
	if got, _ := reg.GetApplyRecord(ctx, addr, past); got != nil {
		t.Fatalf("apply record past retention = %+v", got)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "B", At: past}); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("an apply past retention = %v, want errNoApplyReport", err)
	}
	if n, err := reg.PruneReports(ctx, past); err != nil || n != 1 {
		t.Fatalf("prune = %d %v, want the row", n, err)
	}
	if _, ok := readReportRow(t, kv, addr.Key()); ok {
		t.Fatal("the row outlived the prune")
	}
	if got, _ := reg.ApplyReport(ctx, addr, at); got != nil {
		t.Fatal("the apply report outlived its row")
	}
	if got, _ := reg.GetApplyRecord(ctx, addr, at); got != nil {
		t.Fatal("the apply record outlived its row")
	}
}

// A row as a gateway from before the apply fields wrote it, in its literal
// bytes, holds no apply report, so an apply is refused; a later report by a
// new gateway is marked only when it is on the list.
func TestAnOldGatewaysRowHoldsNoApplyReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	addr := lib.ReportAddress{ChatID: "C6", ThreadID: "6.6"}
	old := `{"text":"triage from an old gateway","source":"relay","posted_at":"2026-12-01T09:00:00Z","conversation":"slack:C6/6.6","root":"","chat_id":"C6","thread_id":"6.6","message_id":"m1","card_source":"kanban-triage"}`
	if _, err := kv.Put(ctx, addr.Key(), []byte(old)); err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	if row, err := reg.GetReport(ctx, addr); err != nil || row == nil || row.CardSource != "kanban-triage" {
		t.Fatalf("old row = %+v %v", row, err)
	}
	if got, err := reg.ApplyReport(ctx, addr, now); err != nil || got != nil {
		t.Fatalf("old row's apply report = %+v %v, want none", got, err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: now}); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("an apply on an old row = %v, want errNoApplyReport", err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "plain", "", now)); err != nil {
		t.Fatal(err)
	}
	if got, _ := reg.ApplyReport(ctx, addr, now); got != nil {
		t.Fatalf("a report off the list over an old row was marked: %+v", got)
	}
}

// A row at a thread's key that names another address is read as no row by
// a write there: its apply report and apply record are not carried to the
// thread, and an apply there is refused.
func TestAnotherThreadsRowAtTheKeyCarriesNoApplyState(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C8", ThreadID: "8.8"}
	other := applyRelayRow(lib.ReportAddress{ChatID: "elsewhere", ThreadID: "y"}, "foreign triage", listed, at)
	other.ApplyV = lib.ReportApplyVersion
	other.ApplyReport = &lib.ApplyReport{Text: "foreign triage", PostedAt: at, MessageID: "m-foreign triage", CardSource: listed}
	other.ApplyRecord = &lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-foreign triage", ReportPostedAt: at}
	raw, err := json.Marshal(other)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(ctx, addr.Key(), raw); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "B", At: at}); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("an apply over another thread's row = %v, want errNoApplyReport", err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "plain", "", at.Add(time.Minute))); err != nil {
		t.Fatal(err)
	}
	row, ok := readReportRow(t, kv, addr.Key())
	if !ok || row.ChatID != "C8" || row.Text != "plain" {
		t.Fatalf("row = %+v, want this thread's report", row)
	}
	if row.ApplyReport != nil || row.ApplyRecord != nil {
		t.Fatalf("another thread's apply state was carried over: %+v %+v", row.ApplyReport, row.ApplyRecord)
	}
}

// An address the registry refuses (lib.ReportAddress.Valid) is neither
// written nor read, and the relay keeps such a report in memory alone.
func TestAReportAddressWithANULIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	a := lib.ReportAddress{ChatID: "a\x00b", ThreadID: "c"}
	b := lib.ReportAddress{ChatID: "a", ThreadID: "b\x00c"}
	if a.Valid() || b.Valid() || !(lib.ReportAddress{ChatID: "C", ThreadID: "1.1"}).Valid() {
		t.Fatal("the premise: each is an address the registry refuses (lib.ReportAddress.Valid)")
	}
	if err := reg.PutReport(ctx, applyRelayRow(a, "triage", listed, at)); !errors.Is(err, errReportAddress) {
		t.Fatalf("a write at a NUL address = %v, want errReportAddress", err)
	}
	if row, err := reg.GetReport(ctx, b); err != nil || row != nil {
		t.Fatalf("a read at a NUL address = %+v %v, want none", row, err)
	}
	for _, addr := range []lib.ReportAddress{a, b} {
		if _, err := reportKV(t, r).Get(ctx, addr.Key()); !errors.Is(err, jetstream.ErrKeyNotFound) {
			t.Fatalf("a refused address's row was written: %v", err)
		}
	}
	if err := reg.PutApplyRecord(ctx, b, lib.ApplyRecord{Option: "A", At: at}); !errors.Is(err, errReportAddress) {
		t.Fatalf("an apply at a NUL address = %v, want errReportAddress", err)
	}
	if _, ok := reportWriteAddress("console:a\x00b", "task-1"); ok {
		t.Fatal("the relay would store a report at a NUL address")
	}
	if _, ok := reportWriteAddress("console:ab", "task-1"); !ok {
		t.Fatal("a console report has no write address")
	}
}

// oldGatewayRow is a row at addr in the literal bytes a gateway from before
// the apply fields writes: no apply_v, apply_report, apply_record or
// apply_closed.
func oldGatewayRow(addr lib.ReportAddress, text string, at time.Time) []byte {
	return []byte(fmt.Sprintf(`{"text":%q,"source":"relay","posted_at":%q,"conversation":"slack:%s/%s","root":"","chat_id":%q,"thread_id":%q,"message_id":"m-%s","card_source":%q}`,
		text, at.Format(time.RFC3339Nano), addr.ChatID, addr.ThreadID, addr.ChatID, addr.ThreadID, text, lib.IncidentApplySources()[0]))
}

// wantClosed fails t unless the row at addr is closed for apply: stamped,
// closed, with no apply report or record, none read through the registry,
// and an apply naming named refused.
func wantClosed(t *testing.T, r *rig, addr lib.ReportAddress, named lib.ApplyRecord) {
	t.Helper()
	ctx := context.Background()
	row, ok := readReportRow(t, reportKV(t, r), addr.Key())
	if !ok || row.ApplyV != lib.ReportApplyVersion || !row.ApplyClosed || row.ApplyReport != nil || row.ApplyRecord != nil {
		t.Fatalf("row = %+v, want stamped and closed for apply", row)
	}
	if got, err := r.g.reg.ApplyReport(ctx, addr, named.At); err != nil || got != nil {
		t.Fatalf("apply report on a closed row = %+v %v", got, err)
	}
	if err := r.g.reg.PutApplyRecord(ctx, addr, named); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("an apply on a closed row = %v, want errNoApplyReport", err)
	}
}

// A thread whose row a gateway from before the apply fields wrote is closed
// for apply: a later list report by a new gateway is stored but not marked,
// the closed state is carried by every later write, and an apply is
// refused. A thread with no row is marked as usual.
func TestAnOldFormatRowClosesTheThreadForApply(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C10", ThreadID: "10.1"}
	if _, err := kv.Put(ctx, addr.Key(), oldGatewayRow(addr, "old", at)); err != nil {
		t.Fatal(err)
	}
	for i, text := range []string{"new-1", "new-2"} {
		posted := at.Add(time.Duration(i+1) * time.Minute)
		if err := reg.PutReport(ctx, applyRelayRow(addr, text, listed, posted)); err != nil {
			t.Fatal(err)
		}
		if row, _ := readReportRow(t, kv, addr.Key()); row.Text != text {
			t.Fatalf("the newest report is not stored: %+v", row)
		}
		wantClosed(t, r, addr, lib.ApplyRecord{Option: "A", At: posted, ReportMessageID: "m-" + text, ReportPostedAt: posted})
	}

	fresh := lib.ReportAddress{ChatID: "C10", ThreadID: "10.2"}
	if err := reg.PutReport(ctx, applyRelayRow(fresh, "fresh", listed, at)); err != nil {
		t.Fatal(err)
	}
	row, _ := readReportRow(t, kv, fresh.Key())
	if mark, _ := row.LiveApply(time.Time{}); row.ApplyV != lib.ReportApplyVersion || row.ApplyClosed || mark == nil || mark.Text != "fresh" {
		t.Fatalf("a fresh thread's row = %+v, want marked", row)
	}
	if err := reg.PutApplyRecord(ctx, fresh, lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-fresh", ReportPostedAt: at}); err != nil {
		t.Fatalf("an apply on a fresh thread: %v", err)
	}
}

// A rollback or an older replica rewriting a marked row drops the apply
// fields; the next write by a new gateway closes the thread for apply, so
// neither a later report is marked nor a second apply recorded.
func TestARewriteByAnOldGatewayClosesTheThreadForApply(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C11", ThreadID: "11.1"}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "first", listed, at)); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-first", ReportPostedAt: at}); err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(ctx, addr.Key(), oldGatewayRow(addr, "old", at.Add(time.Minute))); err != nil {
		t.Fatal(err)
	}
	later := at.Add(2 * time.Minute)
	if err := reg.PutReport(ctx, applyRelayRow(addr, "later", listed, later)); err != nil {
		t.Fatal(err)
	}
	wantClosed(t, r, addr, lib.ApplyRecord{Option: "B", At: later, ReportMessageID: "m-later", ReportPostedAt: later})
	wantClosed(t, r, addr, lib.ApplyRecord{Option: "B", At: later, ReportMessageID: "m-first", ReportPostedAt: at})
}

// An apply record with no time is refused; one dated before its apply
// report still blocks a second apply for as long as the mark lives, since
// the record's own time does not bound its life.
func TestAnApplyRecordsTimeDoesNotBoundIt(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C12", ThreadID: "12.1"}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "triage", listed, at)); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", ReportMessageID: "m-triage", ReportPostedAt: at}); !errors.Is(err, errApplyAt) {
		t.Fatalf("an apply with no time = %v, want errApplyAt", err)
	}
	back := at.Add(-30 * 24 * time.Hour)
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: back, ReportMessageID: "m-triage", ReportPostedAt: at}); err != nil {
		t.Fatalf("a backdated apply: %v", err)
	}
	within := at.Add(reportRetention - time.Second)
	if got, _ := reg.GetApplyRecord(ctx, addr, within); got == nil || got.Option != "A" {
		t.Fatalf("a backdated record while its mark lives = %+v, want it", got)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "B", At: within, ReportMessageID: "m-triage", ReportPostedAt: at}); !errors.Is(err, errApplyRecorded) {
		t.Fatalf("a second apply after a backdated one = %v, want errApplyRecorded", err)
	}
}

// An apply names the apply report it was made against: one made against a
// mark that has since expired and been replaced is refused, and the new
// mark stays appliable.
func TestAnApplyNamingAnotherMarkIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C13", ThreadID: "13.1"}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "A", listed, at)); err != nil {
		t.Fatal(err)
	}
	markA, err := reg.ApplyReport(ctx, addr, at.Add(time.Hour))
	if err != nil || markA == nil {
		t.Fatalf("mark A = %+v %v", markA, err)
	}
	atB := at.Add(reportRetention + time.Minute)
	if err := reg.PutReport(ctx, applyRelayRow(addr, "B", listed, atB)); err != nil {
		t.Fatal(err)
	}
	if got, _ := reg.ApplyReport(ctx, addr, atB); got == nil || got.Text != "B" {
		t.Fatalf("after A expired the mark = %+v, want B", got)
	}
	now := atB.Add(time.Minute)
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: now, ReportMessageID: markA.MessageID, ReportPostedAt: markA.PostedAt}); !errors.Is(err, errApplyReportChanged) {
		t.Fatalf("an apply naming A = %v, want errApplyReportChanged", err)
	}
	if got, _ := reg.GetApplyRecord(ctx, addr, now); got != nil {
		t.Fatalf("a refused apply was recorded: %+v", got)
	}
	want := lib.ApplyRecord{Option: "B", At: now, ReportMessageID: "m-B", ReportPostedAt: atB}
	if err := reg.PutApplyRecord(ctx, addr, want); err != nil {
		t.Fatalf("an apply naming B: %v", err)
	}
	if got, _ := reg.GetApplyRecord(ctx, addr, now); got == nil || *got != want {
		t.Fatalf("B's record = %+v, want %+v", got, want)
	}
}

// GetReport returns a row's apply report and record only while they are
// live, so no reader sees expired apply state; the row's report stays.
func TestGetReportDropsExpiredApplyState(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	now := time.Now().UTC().Truncate(time.Second)
	for _, tc := range []struct {
		name string
		at   time.Time
		live bool
	}{
		{"expired", now.Add(-reportRetention - time.Hour), false},
		{"live", now.Add(-time.Hour), true},
	} {
		addr := lib.ReportAddress{ChatID: "C14", ThreadID: tc.name}
		if err := reg.PutReport(ctx, applyRelayRow(addr, tc.name, listed, tc.at)); err != nil {
			t.Fatal(err)
		}
		if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: tc.at, ReportMessageID: "m-" + tc.name, ReportPostedAt: tc.at}); err != nil {
			t.Fatal(err)
		}
		if raw, _ := readReportRow(t, reportKV(t, r), addr.Key()); raw.ApplyReport == nil || raw.ApplyRecord == nil {
			t.Fatalf("%s: the premise: the stored row holds both, got %+v", tc.name, raw)
		}
		row, err := reg.GetReport(ctx, addr)
		if err != nil || row == nil || row.Text != tc.name {
			t.Fatalf("%s: row = %+v %v", tc.name, row, err)
		}
		if got := row.ApplyReport != nil && row.ApplyRecord != nil; got != tc.live {
			t.Fatalf("%s: apply state read = %+v %+v, want live %v", tc.name, row.ApplyReport, row.ApplyRecord, tc.live)
		}
		if !tc.live && (row.ApplyReport != nil || row.ApplyRecord != nil) {
			t.Fatalf("%s: expired apply state read: %+v %+v", tc.name, row.ApplyReport, row.ApplyRecord)
		}
	}
}

// A console report's row (key, key#root) never takes an apply report, nor
// does a row stored at an address that is not its conversation's thread.
func TestOnlyAThreadRowTakesAnApplyReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	console, ok := reportWriteAddress("console:abc", "task-1")
	if !ok || console.ThreadID != "console:abc#task-1" {
		t.Fatalf("console write address = %+v %v", console, ok)
	}
	rec := applyRelayRow(console, "console", listed, at)
	rec.Conversation = "console:abc"
	off := applyRelayRow(lib.ReportAddress{ChatID: "C15", ThreadID: "other"}, "off", listed, at)
	off.Conversation = "slack:C15/15.1"
	for _, rec := range []*lib.ReportRecord{rec, off} {
		addr := lib.ReportAddress{ChatID: rec.ChatID, ThreadID: rec.ThreadID}
		if err := reg.PutReport(ctx, rec); err != nil {
			t.Fatal(err)
		}
		row, ok := readReportRow(t, kv, addr.Key())
		if !ok || row.Text != rec.Text || row.ApplyV != lib.ReportApplyVersion || row.ApplyReport != nil {
			t.Fatalf("%s row = %+v, want stored, stamped and unmarked", rec.Text, row)
		}
		if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-" + rec.Text, ReportPostedAt: at}); !errors.Is(err, errNoApplyReport) {
			t.Fatalf("%s: an apply = %v, want errNoApplyReport", rec.Text, err)
		}
	}
}

// readBarrier is for n racing writers: each calls hook() once for its own
// registry's afterCheck. Each writer's first attempt waits there until all
// n have read the row and decided their write, so every first attempt reads
// the same revision and all but one must retry on a re-read.
func readBarrier(t *testing.T, n int) (hook func() func()) {
	var arrived sync.WaitGroup
	arrived.Add(n)
	all := make(chan struct{})
	go func() {
		arrived.Wait()
		close(all)
	}()
	return func() func() {
		var once sync.Once
		return func() {
			once.Do(func() {
				arrived.Done()
				select {
				case <-all:
				case <-time.After(10 * time.Second):
					t.Error("barrier: not every writer read the row")
				}
			})
		}
	}
}

// race runs each of writes at once, each on its own registry (as gateways
// sharing the bucket), all first attempts reading the same revision, and
// returns their errors in order.
func race(t *testing.T, r *rig, writes ...func(*Registry) error) []error {
	t.Helper()
	hook := readBarrier(t, len(writes))
	errs := make([]error, len(writes))
	var wg sync.WaitGroup
	for i, write := range writes {
		reg := NewRegistry(r.client)
		reg.afterCheck = hook()
		wg.Add(1)
		go func() {
			defer wg.Done()
			errs[i] = write(reg)
		}()
	}
	wg.Wait()
	return errs
}

// Writers racing on one thread, each with an apply-list report, leave
// exactly one apply report: each write that lands after the first re-reads
// the row and carries the first's mark rather than its own.
func TestRacingWritersLeaveExactlyOneApplyReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	const writers, rounds = 8, 20
	for round := 0; round < rounds; round++ {
		addr := lib.ReportAddress{ChatID: "C7", ThreadID: fmt.Sprintf("7.%d", round)}
		var writes []func(*Registry) error
		for i := 0; i < writers; i++ {
			// The same posting time, so no write is dropped as older.
			rec := applyRelayRow(addr, fmt.Sprintf("w%d", i), listed, at)
			writes = append(writes, func(reg *Registry) error { return reg.PutReport(ctx, rec) })
		}
		won := 0
		for _, err := range race(t, r, writes...) {
			// fencedWriteAttempts bounds the retries; a writer past it lost.
			if err == nil {
				won++
			}
		}
		// Every first attempt read no row, so one created it and the rest
		// re-read: at least two land.
		if won < 2 {
			t.Fatalf("round %d: %d of %d writers stored, want two or more", round, won, writers)
		}
		row, ok := readReportRow(t, kv, addr.Key())
		if !ok || row.ApplyReport == nil || row.ApplyReport.Text == "" || row.ApplyReport.Text[0] != 'w' {
			t.Fatalf("round %d: row = %+v, want a writer's apply report", round, row)
		}
		if row.Text == row.ApplyReport.Text {
			t.Fatalf("round %d: %d writers stored, and the apply report moved to the newest, %q", round, won, row.Text)
		}
		first := row.ApplyReport.Text
		if err := r.g.reg.PutReport(ctx, applyRelayRow(addr, "after", listed, at.Add(time.Minute))); err != nil {
			t.Fatal(err)
		}
		if got, _ := r.g.reg.ApplyReport(ctx, addr, at); got == nil || got.Text != first {
			t.Fatalf("round %d: apply report after the race = %+v, want %q", round, got, first)
		}
	}
}

// Applies racing on one thread's mark record exactly one: one wins, the
// rest are refused as already recorded, and the record is the winner's and
// names the mark.
func TestRacingAppliesRecordExactlyOne(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	const appliers, rounds = 6, 10
	for round := 0; round < rounds; round++ {
		addr := lib.ReportAddress{ChatID: "C16", ThreadID: fmt.Sprintf("16.%d", round)}
		if err := r.g.reg.PutReport(ctx, applyRelayRow(addr, "triage", listed, at)); err != nil {
			t.Fatal(err)
		}
		var writes []func(*Registry) error
		for i := 0; i < appliers; i++ {
			apply := lib.ApplyRecord{Option: fmt.Sprintf("O%d", i), At: at.Add(time.Minute), ReportMessageID: "m-triage", ReportPostedAt: at}
			writes = append(writes, func(reg *Registry) error { return reg.PutApplyRecord(ctx, addr, apply) })
		}
		winner := -1
		for i, err := range race(t, r, writes...) {
			switch {
			case err == nil && winner >= 0:
				t.Fatalf("round %d: appliers %d and %d both recorded", round, winner, i)
			case err == nil:
				winner = i
			case !errors.Is(err, errApplyRecorded):
				t.Fatalf("round %d: applier %d = %v, want errApplyRecorded", round, i, err)
			}
		}
		if winner < 0 {
			t.Fatalf("round %d: no apply recorded", round)
		}
		row, _ := readReportRow(t, kv, addr.Key())
		if row.ApplyRecord == nil || row.ApplyRecord.Option != fmt.Sprintf("O%d", winner) || !row.ApplyReport.Names(row.ApplyRecord) {
			t.Fatalf("round %d: record = %+v, want applier %d's naming the mark", round, row.ApplyRecord, winner)
		}
	}
}

// An apply racing a later report on the thread: both land, on whichever
// order, and the row holds the later report, the first mark, and the one
// record naming that mark.
func TestAnApplyRacingAReportBothLand(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	const rounds = 20
	for round := 0; round < rounds; round++ {
		addr := lib.ReportAddress{ChatID: "C17", ThreadID: fmt.Sprintf("17.%d", round)}
		if err := r.g.reg.PutReport(ctx, applyRelayRow(addr, "first", listed, at)); err != nil {
			t.Fatal(err)
		}
		apply := lib.ApplyRecord{Option: "A", At: at.Add(time.Minute), ReportMessageID: "m-first", ReportPostedAt: at}
		later := applyRelayRow(addr, "later", listed, at.Add(time.Minute))
		errs := race(t, r,
			func(reg *Registry) error { return reg.PutApplyRecord(ctx, addr, apply) },
			func(reg *Registry) error { return reg.PutReport(ctx, later) },
		)
		if errs[0] != nil || errs[1] != nil {
			t.Fatalf("round %d: apply %v, report %v, want both to land", round, errs[0], errs[1])
		}
		row, _ := readReportRow(t, kv, addr.Key())
		if row.Text != "later" || row.ApplyReport == nil || row.ApplyReport.Text != "first" || row.ApplyRecord == nil || *row.ApplyRecord != apply || !row.ApplyReport.Names(row.ApplyRecord) {
			t.Fatalf("round %d: row = %+v, want the later report, the first mark and its record", round, row)
		}
	}
}

// A read at an address with a NUL returns none even when a row naming that
// very address is stored at its key.
func TestGetReportRefusesANULAddressOverAStoredRow(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	b := lib.ReportAddress{ChatID: "a", ThreadID: "b\x00c"}
	seedReportRow(t, kv, *applyRelayRow(b, "seeded", "", at))
	if _, ok := readReportRow(t, kv, b.Key()); !ok {
		t.Fatal("the premise: a row is stored at the key")
	}
	if row, err := r.g.reg.GetReport(ctx, b); err != nil || row != nil {
		t.Fatalf("a read at a NUL address = %+v %v, want none", row, err)
	}
}

// floodReportRows seeds rows at chat, each lib.PushedReportTextCap of text,
// posted from at on a second apart, enough that the byte bound evicts the
// rows older than at.
func floodReportRows(t *testing.T, kv jetstream.KeyValue, chat string, at time.Time) []string {
	t.Helper()
	text := strings.Repeat("x", lib.PushedReportTextCap)
	var keys []string
	for i := 0; i < reportStoreBytesMax/lib.PushedReportTextCap+3; i++ {
		keys = append(keys, seedReportRow(t, kv, lib.ReportRecord{Text: text, Source: lib.ReportSourceRelay, PostedAt: at.Add(time.Duration(i) * time.Second), ChatID: chat, ThreadID: fmt.Sprint(i)}))
	}
	return keys
}

// The bounds do not delete a thread's apply state: a marked and applied
// thread and a closed one, the oldest rows, are kept as rows with no report
// when the byte bound evicts, while a row with no apply state is deleted as
// before. The applied thread's next list report is not marked and a second
// apply is refused; the closed thread stays closed.
func TestCapEvictionKeepsAThreadsApplyState(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	applied := lib.ReportAddress{ChatID: "C20", ThreadID: "20.1"}
	closed := lib.ReportAddress{ChatID: "C20", ThreadID: "20.2"}
	plain := lib.ReportAddress{ChatID: "C20", ThreadID: "20.3"}
	big := applyRelayRow(applied, "triage", listed, at)
	big.Text = strings.Repeat("t", lib.PushedReportTextCap)
	if err := reg.PutReport(ctx, big); err != nil {
		t.Fatal(err)
	}
	first := lib.ApplyRecord{Option: "A", At: at.Add(time.Minute), ReportMessageID: "m-triage", ReportPostedAt: at}
	if err := reg.PutApplyRecord(ctx, applied, first); err != nil {
		t.Fatal(err)
	}
	// A later report, so the row holds two full texts: its own and the
	// apply report's.
	second := applyRelayRow(applied, "second", "", at.Add(30*time.Second))
	second.Text = strings.Repeat("s", lib.PushedReportTextCap)
	if err := reg.PutReport(ctx, second); err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(ctx, closed.Key(), oldGatewayRow(closed, "old", at)); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(closed, "closed", listed, at.Add(time.Second))); err != nil {
		t.Fatal(err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(plain, "plain", "", at.Add(2*time.Second))); err != nil {
		t.Fatal(err)
	}
	flood := floodReportRows(t, kv, "F20", at.Add(time.Hour))

	now := at.Add(2 * time.Hour)
	if _, err := reg.PruneReports(ctx, now); err != nil {
		t.Fatal(err)
	}
	if _, ok := readReportRow(t, kv, plain.Key()); ok {
		t.Fatal("a row with no apply state outlived the bound")
	}
	if _, ok := readReportRow(t, kv, flood[0]); ok {
		t.Fatal("the oldest full row outlived the bound")
	}
	row, ok := readReportRow(t, kv, applied.Key())
	if !ok || !row.NoReport || row.Text != "" || row.ApplyRecord == nil || *row.ApplyRecord != first || row.ApplyReport == nil || row.ApplyReport.MessageID != "m-triage" {
		t.Fatalf("the applied thread's row after the bound = %+v %v, want its apply state alone", row, ok)
	}
	if got, err := reg.GetReport(ctx, applied); err != nil || got != nil {
		t.Fatalf("the applied thread's report after the bound = %+v %v, want none", got, err)
	}
	if entry, err := kv.Get(ctx, applied.Key()); err != nil || len(entry.Value()) > 1024 {
		t.Fatalf("the applied thread's kept row is not small: %v", err)
	}
	if row, ok := readReportRow(t, kv, closed.Key()); !ok || !row.NoReport || !row.ApplyClosed {
		t.Fatalf("the closed thread's row after the bound = %+v %v, want closed", row, ok)
	}
	total := 0
	lister, err := kv.ListKeysFiltered(ctx, lib.ReportKeysFilter)
	if err != nil {
		t.Fatal(err)
	}
	for key := range lister.Keys() {
		entry, err := kv.Get(ctx, key)
		if err != nil {
			t.Fatal(err)
		}
		total += len(entry.Value())
	}
	if total > reportStoreBytesMax {
		t.Fatalf("rows hold %d bytes after the prune, over %d", total, reportStoreBytesMax)
	}
	// The kept rows count by their new size: the pass deletes no more full
	// rows than the bound needs.
	if total <= reportStoreBytesMax-lib.PushedReportTextCap-1024 {
		t.Fatalf("rows hold %d bytes after the prune, more than one full row under %d", total, reportStoreBytesMax)
	}

	next := now.Add(time.Minute)
	if err := reg.PutReport(ctx, applyRelayRow(applied, "next", listed, next)); err != nil {
		t.Fatal(err)
	}
	row, _ = readReportRow(t, kv, applied.Key())
	if row.Text != "next" || row.NoReport || row.ApplyReport == nil || row.ApplyReport.MessageID != "m-triage" || row.ApplyRecord == nil {
		t.Fatalf("the next report's row = %+v, want it stored under the kept mark and record", row)
	}
	if err := reg.PutApplyRecord(ctx, applied, lib.ApplyRecord{Option: "B", At: next, ReportMessageID: "m-next", ReportPostedAt: next}); !errors.Is(err, errApplyReportChanged) {
		t.Fatalf("an apply naming the next report = %v, want errApplyReportChanged", err)
	}
	if err := reg.PutApplyRecord(ctx, applied, lib.ApplyRecord{Option: "B", At: next, ReportMessageID: "m-triage", ReportPostedAt: at}); !errors.Is(err, errApplyRecorded) {
		t.Fatalf("a second apply = %v, want errApplyRecorded", err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(closed, "after", listed, next)); err != nil {
		t.Fatal(err)
	}
	wantClosed(t, r, closed, lib.ApplyRecord{Option: "A", At: next, ReportMessageID: "m-after", ReportPostedAt: next})

	// A second pass leaves the kept rows as they are.
	if _, err := reg.PruneReports(ctx, next); err != nil {
		t.Fatal(err)
	}
	if row, ok := readReportRow(t, kv, applied.Key()); !ok || row.Text != "next" {
		t.Fatalf("the applied thread's row after a second pass = %+v %v", row, ok)
	}
}

// slimRowAt is a marked and applied relay row at addr posted at at, kept
// for its apply state alone (lib.ReportRecord.Slim).
func slimRowAt(addr lib.ReportAddress, at time.Time) lib.ReportRecord {
	full := applyRelayRow(addr, "triage", lib.IncidentApplySources()[0], at).WithApply(nil, at.Add(-reportRetention))
	full.ApplyRecord = &lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-triage", ReportPostedAt: at}
	return full.Slim()
}

// A row kept for its apply state alone has no report to relay: a turn in
// its thread finds none, as with no row, while a full row beside it relays.
func TestASlimRowRelaysNothing(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	kv := reportKV(t, r)
	at := time.Now().UTC().Add(-time.Hour)
	slim := lib.ReportAddress{ChatID: "C21", ThreadID: "21.1"}
	full := lib.ReportAddress{ChatID: "C21", ThreadID: "21.2"}
	seedReportRow(t, kv, slimRowAt(slim, at))
	seedReportRow(t, kv, *applyRelayRow(full, "full", "", at))
	if got, _, ok := r.g.relayedReport(&SessionRecord{Key: "slack:C21/21.1"}, "", false, ""); ok {
		t.Fatalf("a slim row relayed %+v", got)
	}
	if got, _, ok := r.g.relayedReport(&SessionRecord{Key: "slack:C21/21.2"}, "", false, ""); !ok || got.Text != "full" {
		t.Fatalf("a full row relayed %+v %v, want its report", got, ok)
	}
	if got, err := r.g.reg.GetReport(context.Background(), slim); err != nil || got != nil {
		t.Fatalf("GetReport on a slim row = %+v %v, want none", got, err)
	}
	if got, err := r.g.reg.GetApplyRecord(context.Background(), slim, at); err != nil || got == nil {
		t.Fatalf("the slim row's apply record = %+v %v, want it", got, err)
	}
}

// A row kept for its apply state alone is deleted reportRetention after its
// newest report, as every row is.
func TestASlimRowExpiresWithRetention(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	key := seedReportRow(t, kv, slimRowAt(lib.ReportAddress{ChatID: "C22", ThreadID: "22.1"}, at))
	if n, err := r.g.reg.PruneReports(ctx, at.Add(reportRetention-time.Second)); err != nil || n != 0 {
		t.Fatalf("prune within retention = %d %v, want none", n, err)
	}
	if n, err := r.g.reg.PruneReports(ctx, at.Add(reportRetention+time.Second)); err != nil || n != 1 {
		t.Fatalf("prune past retention = %d %v, want the slim row", n, err)
	}
	if _, ok := readReportRow(t, kv, key); ok {
		t.Fatal("the slim row outlived its retention")
	}
}

// A stored row that does not parse closes the thread for apply: a list
// report written over it is stored but not marked, and an apply is
// refused. A read of the row is an error, as before.
func TestAnUnreadableRowClosesTheThreadForApply(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C23", ThreadID: "23.1"}
	if _, err := kv.Put(ctx, addr.Key(), []byte("not json")); err != nil {
		t.Fatal(err)
	}
	if _, err := reg.GetReport(ctx, addr); !errors.Is(err, errRecordUndecodable) {
		t.Fatalf("a read of the row = %v, want errRecordUndecodable", err)
	}
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: at}); !errors.Is(err, errNoApplyReport) {
		t.Fatalf("an apply over the row = %v, want errNoApplyReport", err)
	}
	if err := reg.PutReport(ctx, applyRelayRow(addr, "triage", lib.IncidentApplySources()[0], at)); err != nil {
		t.Fatal(err)
	}
	if row, _ := readReportRow(t, kv, addr.Key()); row.Text != "triage" {
		t.Fatalf("the report was not stored: %+v", row)
	}
	wantClosed(t, r, addr, lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-triage", ReportPostedAt: at})
}

// A closed row's apply fields are not read, though it carries them: no
// apply report or record through GetReport, ApplyReport or GetApplyRecord.
func TestAClosedRowReadsNoApplyState(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	kv := reportKV(t, r)
	at := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	addr := lib.ReportAddress{ChatID: "C24", ThreadID: "24.1"}
	row := applyRelayRow(addr, "triage", lib.IncidentApplySources()[0], at)
	row.ApplyV, row.ApplyClosed = lib.ReportApplyVersion, true
	row.ApplyReport = &lib.ApplyReport{Text: "triage", PostedAt: at, MessageID: "m-triage"}
	row.ApplyRecord = &lib.ApplyRecord{Option: "A", At: at, ReportMessageID: "m-triage", ReportPostedAt: at}
	seedReportRow(t, kv, *row)
	got, err := reg.GetReport(ctx, addr)
	if err != nil || got == nil || got.Text != "triage" || got.ApplyReport != nil || got.ApplyRecord != nil {
		t.Fatalf("GetReport on a closed row = %+v %v, want the report and no apply state", got, err)
	}
	if mark, err := reg.ApplyReport(ctx, addr, at); err != nil || mark != nil {
		t.Fatalf("ApplyReport on a closed row = %+v %v", mark, err)
	}
	if rec, err := reg.GetApplyRecord(ctx, addr, at); err != nil || rec != nil {
		t.Fatalf("GetApplyRecord on a closed row = %+v %v", rec, err)
	}
}

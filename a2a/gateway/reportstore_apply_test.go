package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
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

	want := lib.ApplyRecord{Option: "B", At: now, SessionTaskID: "task-9", CorrelationID: "corr-9"}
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
	if err := reg.PutApplyRecord(ctx, one, lib.ApplyRecord{Option: "C", At: now}); !errors.Is(err, errApplyRecorded) {
		t.Fatalf("a second apply = %v, want errApplyRecorded", err)
	}
	// A later report keeps both, and its text is the row's.
	if err := reg.PutReport(ctx, applyRelayRow(one, "third", listed, at.Add(2*time.Minute))); err != nil {
		t.Fatal(err)
	}
	if row, _ := reg.GetReport(ctx, one); row == nil || row.Text != "third" || row.ApplyReport.Text != "first" || row.ApplyRecord == nil || *row.ApplyRecord != want {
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
	if err := reg.PutApplyRecord(ctx, addr, lib.ApplyRecord{Option: "A", At: at.Add(time.Hour)}); err != nil {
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

// Writers racing on one thread, each with an apply-list report, leave
// exactly one apply report, one of theirs, and it does not move afterward.
func TestRacingWritersLeaveExactlyOneApplyReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	addr := lib.ReportAddress{ChatID: "C7", ThreadID: "7.7"}
	const writers = 8
	// Each writer its own registry, as gateways sharing the bucket.
	var wg sync.WaitGroup
	start := make(chan struct{})
	errs := make(chan error, writers)
	for i := 0; i < writers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			reg := NewRegistry(r.client)
			<-start
			// The same posting time, so no write is dropped as older.
			errs <- reg.PutReport(ctx, applyRelayRow(addr, fmt.Sprintf("w%d", i), listed, at))
		}(i)
	}
	close(start)
	wg.Wait()
	close(errs)
	won := 0
	for err := range errs {
		// fencedWriteAttempts bounds the retries; a writer past it lost,
		// and its report is not the row's.
		if err == nil {
			won++
		}
	}
	t.Logf("%d of %d writers stored", won, writers)
	if won == 0 {
		t.Fatal("no writer stored its report")
	}
	row, err := r.g.reg.GetReport(ctx, addr)
	if err != nil || row == nil || row.ApplyReport == nil {
		t.Fatalf("row = %+v %v, want an apply report", row, err)
	}
	first := row.ApplyReport.Text
	if first == "" || first[0] != 'w' {
		t.Fatalf("apply report %q is none of the writers'", first)
	}
	// Each writer wrote once, so with two or more stored the row's newest
	// is a later writer's than the first, and the mark stayed on the first.
	if won >= 2 && row.Text == first {
		t.Fatalf("%d writers stored, and the apply report moved to the newest, %q", won, first)
	}
	// Each write after the first carried the first's mark: a further report
	// keeps it.
	if err := r.g.reg.PutReport(ctx, applyRelayRow(addr, "after", listed, at.Add(time.Minute))); err != nil {
		t.Fatal(err)
	}
	if got, _ := r.g.reg.ApplyReport(ctx, addr, at); got == nil || got.Text != first {
		t.Fatalf("apply report after the race = %+v, want %q", got, first)
	}
}

// A row at a thread's key that names another address (a hash collision) is
// read as no row by a write there: its apply report and apply record are
// not carried to the thread, and an apply there is refused.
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
	other.ApplyReport = &lib.ApplyReport{Text: "foreign triage", PostedAt: at, CardSource: listed}
	other.ApplyRecord = &lib.ApplyRecord{Option: "A", At: at}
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

// Addresses that join to the same bytes around a NUL share a row key, so
// the registry refuses to write or read one, and the relay keeps such a
// report in memory alone.
func TestAReportAddressWithANULIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := r.g.reg
	listed := lib.IncidentApplySources()[0]
	at := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	a := lib.ReportAddress{ChatID: "a\x00b", ThreadID: "c"}
	b := lib.ReportAddress{ChatID: "a", ThreadID: "b\x00c"}
	if a.Key() != b.Key() {
		t.Fatal("the premise: NUL-joined addresses share a key")
	}
	if a.Valid() || b.Valid() || !(lib.ReportAddress{ChatID: "C", ThreadID: "1.1"}).Valid() {
		t.Fatal("Valid")
	}
	if err := reg.PutReport(ctx, applyRelayRow(a, "triage", listed, at)); !errors.Is(err, errReportAddress) {
		t.Fatalf("a write at a NUL address = %v, want errReportAddress", err)
	}
	if row, err := reg.GetReport(ctx, b); err != nil || row != nil {
		t.Fatalf("a read at a NUL address = %+v %v, want none", row, err)
	}
	if _, err := reportKV(t, r).Get(ctx, a.Key()); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("the shared key was written: %v", err)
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

package gateway

import (
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The report of a click is read from memory alone, and a click with no mark
// reads no stored row at all. A new process has the thread's stored row and
// no report kept as a message, so a click there carries none and reads no
// row, in the report read (relayedReport) and in the check of a click held
// to its thread's newest report (heldClickRefusal), which passes a click
// with no mark through unread; the next typed turn carries the stored row
// once, and that row, read back, is kept under no message, so a later click
// is not under it either. Catches: a stored row read as the report of a
// click; a bucket read for a click with no mark.
func TestAClickReadsNoStoredReport(t *testing.T) {
	store := &fakeReports{}
	clock := time.Date(2026, 12, 9, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	const thread = "slack:C8/2100.1"
	first := &Gateway{reports: pushedReports{durable: store, now: tick}}
	first.reports.put(thread, "task-x", "m-first", "the first report")
	first.reports.put(thread, "task-y", "m-second", "the second report")

	restarted := &Gateway{reports: pushedReports{durable: store, now: tick}}
	rec := &SessionRecord{Key: thread}
	for _, clicked := range []string{"m-first", "m-second"} {
		if got, n, ok := restarted.relayedReport(rec, "", true, clicked); ok || n != 0 {
			t.Fatalf("a click on %s in a new process: %+v %d %v, want none", clicked, got, n, ok)
		}
		click := InboundMessage{Conversation: thread, Text: clickTestReply, Click: true, Clicked: clicked}
		if line := restarted.heldClickRefusal(rec, click); line != "" {
			t.Fatalf("a click with no mark on %s was refused with %q, want it passed through", clicked, line)
		}
	}
	if n := store.reads.Load(); n != 0 {
		t.Fatalf("the clicks read the bucket %d times, want 0", n)
	}
	got, seq, ok := restarted.relayedReport(rec, "", false, "")
	if !ok || got != (lib.PushedReport{Text: "the second report"}) || seq == 0 {
		t.Fatalf("the typed turn after the clicks: %+v %d %v, want the thread's stored report", got, seq, ok)
	}
	if got, n, ok := restarted.relayedReport(rec, "", true, "m-second"); ok || n != 0 {
		t.Fatalf("a click after the row was read back: %+v %d %v, want none", got, n, ok)
	}
}

// On the session-pod route a click is under the report kept as the clicked
// message and no other, as on the platform route, and it forgets nothing,
// as every turn there. A click on a message with no kept report carries
// none, not the thread's newest.
func TestAClickOnASessionRoutedThreadIsUnderItsMessagesReport(t *testing.T) {
	store := &fakeReports{}
	clock := time.Date(2026, 12, 9, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	const thread = "slack:C8/2100.2"
	session := &SessionRecord{Key: thread, SessionRouted: true}
	g.reports.put(thread, "task-x", "m-first", "the first report")
	g.reports.put(thread, "task-y", "m-second", "the second report")

	for i := 1; i <= 2; i++ {
		got, n, ok := g.relayedReport(session, "", true, "m-first")
		if !ok || got != (lib.PushedReport{Text: "the first report"}) || n != 0 {
			t.Fatalf("click %d on the first message: %+v %d %v, want its report and the number 0", i, got, n, ok)
		}
	}
	if got, n, ok := g.relayedReport(session, "", true, "m-other"); ok || n != 0 {
		t.Fatalf("a click on a message with no kept report: %+v %d %v, want none", got, n, ok)
	}
	if got, _, ok := g.relayedReport(session, "", false, ""); !ok || got != (lib.PushedReport{Text: "the second report"}) {
		t.Fatalf("a typed turn after the clicks: %+v %v, want the thread's newest", got, ok)
	}
	if n := store.reads.Load(); n != 0 {
		t.Fatalf("the turns read the bucket %d times, want 0", n)
	}
}

// A click that forgets an older report does not hide the thread's newer
// stored row: when the bounds then drop the thread from memory, the next
// typed turn still reads the newer report from the bucket.
func TestAClickThatForgetsAnOlderReportLeavesTheNewerStoredRow(t *testing.T) {
	store := &fakeReports{}
	clock := time.Date(2026, 12, 9, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	const thread = "slack:C8/2100.4"
	rec := &SessionRecord{Key: thread}
	g.reports.put(thread, "task-x", "m-first", "the first report")
	g.reports.put(thread, "task-y", "m-second", "the second report")

	_, seq, ok := g.relayedReport(rec, "", true, "m-first")
	if !ok || seq == 0 {
		t.Fatalf("the click: %d %v, want the first report's number", seq, ok)
	}
	g.reports.forgetThrough(thread, seq)
	// The bounds drop the thread from memory; an eviction notes nothing.
	g.reports.mu.Lock()
	g.reports.forgetOldest()
	g.reports.mu.Unlock()
	if got, _, ok := g.relayedReport(rec, "", false, ""); !ok || got != (lib.PushedReport{Text: "the second report"}) {
		t.Fatalf("the typed turn after the eviction: %+v %v, want the newer stored report", got, ok)
	}
}

// With a bucket, a click on the platform route still forgets the clicked
// report and the older ones and leaves a newer one for the next typed turn.
func TestAClickWithABucketForgetsThroughTheClickedReport(t *testing.T) {
	store := &fakeReports{}
	clock := time.Date(2026, 12, 9, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	const thread = "slack:C8/2100.3"
	rec := &SessionRecord{Key: thread}
	g.reports.put(thread, "task-x", "m-first", "the first report")
	g.reports.put(thread, "task-y", "m-second", "the second report")

	got, seq, ok := g.relayedReport(rec, "", true, "m-first")
	if !ok || got != (lib.PushedReport{Text: "the first report"}) || seq == 0 {
		t.Fatalf("the click: %+v %d %v, want the first report and its number", got, seq, ok)
	}
	g.reports.forgetThrough(thread, seq)
	if got, n, ok := g.relayedReport(rec, "", true, "m-first"); ok || n != 0 {
		t.Fatalf("a second click on the first message: %+v %d %v, want none", got, n, ok)
	}
	got, seq, ok = g.relayedReport(rec, "", false, "")
	if !ok || got != (lib.PushedReport{Text: "the second report"}) {
		t.Fatalf("the typed turn after the click: %+v %v, want the second report", got, ok)
	}
	g.reports.forgetThrough(thread, seq)
	if got, _, ok := g.relayedReport(rec, "", false, ""); ok {
		t.Fatalf("a turn after both were carried: %+v, want none (the stored row is consumed)", got)
	}
	if got, n, ok := g.relayedReport(rec, "", true, "m-second"); ok || n != 0 {
		t.Fatalf("a click after both were carried: %+v %d %v, want none", got, n, ok)
	}
}

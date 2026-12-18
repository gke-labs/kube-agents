package gateway

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// pruneKV is a session-state bucket whose reads a test can intercept:
// onGet sees each read that found a row and returns what the reader gets.
type pruneKV struct {
	jetstream.KeyValue
	onGet func(key string, entry jetstream.KeyValueEntry) (jetstream.KeyValueEntry, error)
}

func (k *pruneKV) Get(ctx context.Context, key string) (jetstream.KeyValueEntry, error) {
	entry, err := k.KeyValue.Get(ctx, key)
	if err != nil || k.onGet == nil {
		return entry, err
	}
	return k.onGet(key, entry)
}

// The gateway runs a prune pass soon after it starts, not one full
// interval later, so a gateway that restarts more often than the interval
// still prunes.
func TestAPrunePassRunsSoonAfterTheGatewayStarts(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	logger := slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
	startRigOn(t, startServer(t).ClientURL(), nil, logger, func(g *Gateway) { g.reportPruneFirst = 50 * time.Millisecond })
	waitFor(t, "a prune pass after the start", func() bool {
		return strings.Contains(logs.String(), `"msg":"report prune: pass done"`)
	})
}

// A row whose read fails is skipped, and the pass goes on to the rest; the
// pass still reports the failure.
func TestAPruneSkipsARowItCannotReadAndGoesOn(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	now := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	aged := now.Add(-reportRetention - time.Hour)
	// Listed in the order written: the unreadable row comes first.
	bad := seedReportRow(t, kv, lib.ReportRecord{Text: "unreadable", Source: lib.ReportSourceRelay, PostedAt: aged, ChatID: "U", ThreadID: "1"})
	good := seedReportRow(t, kv, lib.ReportRecord{Text: "aged", Source: lib.ReportSourceRelay, PostedAt: aged, ChatID: "U", ThreadID: "2"})
	readErr := errors.New("a read that keeps failing")
	failing := &pruneKV{KeyValue: kv, onGet: func(key string, entry jetstream.KeyValueEntry) (jetstream.KeyValueEntry, error) {
		if key == bad {
			return nil, readErr
		}
		return entry, nil
	}}
	n, err := r.g.reg.pruneReportsIn(ctx, failing, now)
	if n != 1 || !errors.Is(err, readErr) {
		t.Fatalf("prune = %d %v, want the readable aged row deleted and the failed read reported", n, err)
	}
	if _, ok := readReportRow(t, kv, good); ok {
		t.Fatal("the pass stopped at the unreadable row: the aged row after it survived")
	}
	if _, ok := readReportRow(t, kv, bad); !ok {
		t.Fatal("the unreadable row was deleted unread")
	}
}

// A row rewritten between the pass's read and its delete is left, and not
// counted as deleted, at term 0 and above it.
func TestAPruneCountsOnlyTheRowsItDeleted(t *testing.T) {
	t.Parallel()
	for _, termed := range []bool{false, true} {
		t.Run(fmt.Sprintf("termed=%v", termed), func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			ctx := context.Background()
			kv := reportKV(t, r)
			reg := NewRegistry(r.client)
			if termed {
				if _, err := reg.BeginTerm(ctx); err != nil {
					t.Fatal(err)
				}
			}
			now := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
			key := seedReportRow(t, kv, lib.ReportRecord{Text: "aged", Source: lib.ReportSourceRelay, PostedAt: now.Add(-reportRetention - time.Hour), ChatID: "W", ThreadID: "1"})
			rewritten := false
			racing := &pruneKV{KeyValue: kv, onGet: func(k string, entry jetstream.KeyValueEntry) (jetstream.KeyValueEntry, error) {
				if k == key && !rewritten {
					rewritten = true
					seedReportRow(t, kv, lib.ReportRecord{Text: "rewritten", Source: lib.ReportSourceRelay, PostedAt: now, ChatID: "W", ThreadID: "1"})
				}
				return entry, nil
			}}
			n, err := reg.pruneReportsIn(ctx, racing, now)
			if err != nil || n != 0 {
				t.Fatalf("prune = %d %v, want 0 deleted: the row moved after the read", n, err)
			}
			if rec, ok := readReportRow(t, kv, key); !ok || rec.Text != "rewritten" {
				t.Fatalf("row = %+v %v, want the rewrite kept", rec, ok)
			}
		})
	}
}

// listerGoroutines counts goroutines inside the bucket's key lister, from a
// dump of every goroutine grown until it fits: a truncated dump would
// undercount.
func listerGoroutines() int {
	buf := make([]byte, 1<<22)
	for {
		n := runtime.Stack(buf, true)
		if n < len(buf) {
			return strings.Count(string(buf[:n]), "jetstream.(*kvs).ListKeysFiltered.func")
		}
		buf = make([]byte, 2*len(buf))
	}
}

// A pass lists at most reportPruneListMax keys, and leaves no key lister
// behind when it stops listing early. Not parallel: it counts goroutines
// across the process.
func TestAPrunePassListsAtMostItsBoundAndLeavesNoListerBehind(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	now := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	// Past the bound by more than the lister's channel holds.
	rows := reportPruneListMax + 300
	for i := 0; i < rows; i++ {
		seedReportRow(t, kv, lib.ReportRecord{Text: "r", Source: lib.ReportSourceRelay, PostedAt: now.Add(time.Duration(i) * time.Millisecond), ChatID: "L", ThreadID: fmt.Sprint(i)})
	}
	n, err := r.g.reg.PruneReports(ctx, now.Add(time.Hour))
	if want := reportPruneListMax - reportStoreRowsMax; err != nil || n != want {
		t.Fatalf("prune = %d %v, want %d: the oldest past the row bound among the %d listed", n, err, want, reportPruneListMax)
	}
	if !pollUntil(func() bool { return listerGoroutines() == 0 }) {
		t.Fatalf("%d key lister goroutines left after the pass", listerGoroutines())
	}
}

// A stored row past the retention is not read back, by the thread's newest
// or by its root, though no prune has deleted it yet.
func TestAStoredRowPastRetentionIsNotReadBack(t *testing.T) {
	clock := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	const thread = "slack:C9/9.9"
	addr := lib.ReportAddresses(thread, "", "")[0]
	store := &fakeReports{rows: map[string]lib.ReportRecord{
		addr.Key(): {Text: "expired", Source: lib.ReportSourceRelay, Root: "task-old", PostedAt: clock.Add(-reportRetention - time.Minute), ChatID: addr.ChatID, ThreadID: addr.ThreadID},
	}}
	p := &pushedReports{durable: store, now: func() time.Time { return clock }}
	if text, _, ok := p.latestOrStored(thread); ok {
		t.Fatalf("latestOrStored = %q, want nothing past the retention", text)
	}
	if text, ok := p.byRootOrStored(thread, "task-old"); ok {
		t.Fatalf("byRootOrStored = %q, want nothing past the retention", text)
	}
}

// A bucket read that fails is not cached as a miss: the next turn reads the
// bucket again and finds the row.
func TestAFailedBucketReadIsNotCachedAsAMiss(t *testing.T) {
	clock := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	const thread = "slack:C10/10.1"
	addr := lib.ReportAddresses(thread, "", "")[0]
	store := &fakeReports{fail: errors.New("the bucket is unreachable")}
	p := &pushedReports{durable: store, now: func() time.Time { return clock }}
	if _, _, ok := p.latestOrStored(thread); ok {
		t.Fatal("a failed read found a report")
	}
	store.fail = nil
	store.rows = map[string]lib.ReportRecord{
		addr.Key(): {Text: "back", Source: lib.ReportSourceRelay, PostedAt: clock.Add(-time.Hour), ChatID: addr.ChatID, ThreadID: addr.ThreadID},
	}
	if text, _, ok := p.latestOrStored(thread); !ok || text.text != "back" {
		t.Fatalf("after the bucket came back = %q %v, want the row: the failed read was cached as a miss", text, ok)
	}
}

// A message steered into a session-routed thread's running task keeps the
// thread's report: every opening turn there carries it.
func TestASteerIntoASessionRoutedThreadKeepsItsReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C11/1800.1"
	rec := seedFixedRouteTask(t, r, thread, time.Minute)
	rec.SessionRouted = true
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	r.g.reports.put(thread, "", "", "card report: np-quartz-7 is at 92%")
	busyTurn(r, thread, "slack", "apply option B")
	waitFor(t, "the steer on the bus", func() bool {
		for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
			if e.TaskID == rec.ActiveTask.TaskID {
				return true
			}
		}
		return false
	})
	if _, _, ok := r.g.reports.latest(thread); !ok {
		t.Fatal("the steer forgot a session-routed thread's report")
	}
}

// A report read back from the bucket logs the read at Info, with the key,
// the row's posting time and its size, and never its text; a cache hit
// after it logs nothing more.
func TestAReportReadFromTheBucketIsLoggedAtInfo(t *testing.T) {
	clock := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	const thread = "slack:C12/12.1"
	const text = "card report: np-quartz-7 is at 92%"
	addr := lib.ReportAddresses(thread, "", "")[0]
	posted := clock.Add(-time.Hour)
	store := &fakeReports{rows: map[string]lib.ReportRecord{
		addr.Key(): {Text: text, Source: lib.ReportSourceRelay, PostedAt: posted, ChatID: addr.ChatID, ThreadID: addr.ThreadID},
	}}
	logs := &syncBuffer{}
	p := &pushedReports{durable: store, now: func() time.Time { return clock },
		log: slog.New(slog.NewJSONHandler(logs, nil))}
	if got, ok := p.byRootOrStored(thread, ""); !ok || got != text {
		t.Fatalf("byRootOrStored = %q %v, want the stored row", got, ok)
	}
	recs := logRecords(t, logs, "pushed report read from the bucket")
	if len(recs) != 1 {
		t.Fatalf("%d bucket-read lines, want 1; log:\n%s", len(recs), logs.String())
	}
	rec := recs[0]
	if rec["level"] != "INFO" || rec["key"] != addr.Key() || rec["conversation"] != thread ||
		rec["bytes"] != float64(len(text)) || rec["postedAt"] != posted.Format(time.RFC3339Nano) {
		t.Fatalf("bucket-read line = %v", rec)
	}
	if strings.Contains(logs.String(), "np-quartz-7") {
		t.Fatalf("the log carries the report's text:\n%s", logs.String())
	}
	if _, ok := p.byRootOrStored(thread, ""); !ok {
		t.Fatal("the second read found nothing")
	}
	if n := len(logRecords(t, logs, "pushed report read from the bucket")); n != 1 {
		t.Fatalf("a cache hit logged a bucket read: %d lines", n)
	}
}

// A row the bucket returns but the read then drops (past the retention, or
// one the caller doesn't want) is not logged as read: the line names a report
// a turn carries.
func TestARejectedBucketRowIsNotLoggedAsRead(t *testing.T) {
	clock := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	const thread = "slack:C13/13.1"
	addr := lib.ReportAddresses(thread, "", "")[0]
	store := &fakeReports{rows: map[string]lib.ReportRecord{
		addr.Key(): {Text: "expired", Source: lib.ReportSourceRelay, PostedAt: clock.Add(-reportRetention - time.Minute), ChatID: addr.ChatID, ThreadID: addr.ThreadID},
	}}
	logs := &syncBuffer{}
	p := &pushedReports{durable: store, now: func() time.Time { return clock },
		log: slog.New(slog.NewJSONHandler(logs, nil))}
	if _, ok := p.byRootOrStored(thread, ""); ok {
		t.Fatal("an expired row was read back")
	}
	if n := len(logRecords(t, logs, "pushed report read from the bucket")); n != 0 {
		t.Fatalf("an expired row logged %d bucket-read lines, want 0", n)
	}
}

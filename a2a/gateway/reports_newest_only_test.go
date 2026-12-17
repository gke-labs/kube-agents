package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// standingThread is a thread with a stored address, and standingDM a thread
// in a Slack DM, which has none: its reports stay in memory alone.
const (
	standingThread = "slack:C8/2200.1"
	standingDM     = "slack:dm/D8/2200.1"
)

// tickClock is a clock that moves one second on each read.
func tickClock() func() time.Time {
	clock := time.Date(2026, 12, 16, 9, 0, 0, 0, time.UTC)
	return func() time.Time { clock = clock.Add(time.Second); return clock }
}

// The write of the new field: the row of a report names the message that
// the report was posted as, in a thread and for a console report, and a
// report kept with no message writes a row that names none. Catches: a row
// write that drops the id of the post, which leaves each marked click after
// a restart with the line of a card tied to no report.
func TestTheStoredRowNamesThePostOfItsReport(t *testing.T) {
	store := &fakeReports{}
	p := &pushedReports{durable: store, now: tickClock()}
	p.put(standingThread, "task-a", "m-1", "the first report")
	if rec := store.rows[lib.ReportKey("C8", "2200.1")]; rec.MessageID != "m-1" || rec.Text != "the first report" {
		t.Fatalf("thread row = %+v, want it to name the post m-1", rec)
	}
	p.put(standingThread, "task-b", "m-2", "the second report")
	if rec := store.rows[lib.ReportKey("C8", "2200.1")]; rec.MessageID != "m-2" || rec.Text != "the second report" {
		t.Fatalf("thread row after a newer report = %+v, want it to name the post m-2", rec)
	}
	p.put("console:tab", "task-r", "m-console", "the console report")
	if rec := store.rows[lib.ReportKey("console:tab", "console:tab#task-r")]; rec.MessageID != "m-console" {
		t.Fatalf("console row = %+v, want it to name the post m-console", rec)
	}
	p.put("slack:C8/2200.9", "", "", "a report kept with no message")
	if rec := store.rows[lib.ReportKey("C8", "2200.9")]; rec.MessageID != "" || rec.Text == "" {
		t.Fatalf("row of a report kept with no message = %+v, want a row that names none", rec)
	}
}

// The read back of the new field, through the real bucket: a row that the
// relay wrote comes back with the id of its post, also on a gateway that
// started after the write, and a row with no such field (written before the
// field existed) comes back with none and with each other field whole.
// Catches: a field that the stored JSON does not carry or that the read
// drops; an older row that no longer decodes.
func TestAReportRowKeepsTheIDOfItsPostInTheBucket(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerCap(t, "platform", 0, nil)
	ctx := context.Background()
	r.g.reports.put(standingThread, "task-a", "m-1", "the first report")
	addr, _ := lib.ReportThreadAddress(standingThread)
	got, err := r.g.reg.GetReport(ctx, addr)
	if err != nil || got == nil || got.MessageID != "m-1" || got.Text != "the first report" || got.Root != "task-a" {
		t.Fatalf("the row read back = %+v %v, want the report with its post m-1", got, err)
	}

	older := []byte(`{"text":"an older report","source":"relay","posted_at":"2026-12-10T09:00:00Z","conversation":"slack:C8/2200.5","root":"task-o","chat_id":"C8","thread_id":"2200.5"}`)
	if _, err := reportKV(t, r).Put(ctx, lib.ReportKey("C8", "2200.5"), older); err != nil {
		t.Fatal(err)
	}
	got, err = r.g.reg.GetReport(ctx, lib.ReportAddress{ChatID: "C8", ThreadID: "2200.5"})
	if err != nil || got == nil || got.MessageID != "" || got.Text != "an older report" || got.Root != "task-o" || got.Source != lib.ReportSourceRelay {
		t.Fatalf("an older row read back = %+v %v, want it whole, with no post", got, err)
	}

	r2, _ := restartRig(t, r)
	got, err = r2.g.reg.GetReport(ctx, addr)
	if err != nil || got == nil || got.MessageID != "m-1" {
		t.Fatalf("the row read by the restarted gateway = %+v %v, want its post m-1", got, err)
	}
}

// Where the report of a clicked message stands, for each state of the two
// stores: memory first, and the stored row only when memory holds no report
// as the clicked message. Catches, by case: a rule that reads the newest of
// memory as the clicked one; a row read ahead of memory, which calls a card
// older when its row write failed; a row trusted over a later report that
// memory holds; a click tied to a row that names no post, to a row past its
// life, or to a failed read.
func TestWhereTheReportOfAClickedMessageStands(t *testing.T) {
	failed := errors.New("the bucket is down")
	// restarted is a new process over the same rows.
	restarted := func(store *fakeReports, now func() time.Time) *pushedReports {
		return &pushedReports{durable: store, now: now}
	}
	for name, tc := range map[string]struct {
		setup   func(t *testing.T) *pushedReports
		thread  string
		clicked string
		want    reportStanding
	}{
		"memory: the clicked message is the newest post": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				return p
			},
			clicked: "m-2", want: standingNewest,
		},
		"memory: a newer report was kept after the clicked one": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				return p
			},
			clicked: "m-1", want: standingOlder,
		},
		"memory: an edit put a later report on the clicked message": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-1", "first, edited")
				return p
			},
			clicked: "m-1", want: standingNewest,
		},
		"memory with no bucket decides alone": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				return p
			},
			clicked: "m-1", want: standingOlder,
		},
		"memory holds the card whose row write failed, and an earlier row names another post": {
			setup: func(*testing.T) *pushedReports {
				store := &fakeReports{}
				p := &pushedReports{durable: store, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				store.fail = failed
				p.put(standingThread, "", "m-2", "second")
				return p
			},
			clicked: "m-2", want: standingNewest,
		},
		"the row names the clicked post, and memory holds a later report whose row write failed": {
			setup: func(t *testing.T) *pushedReports {
				store := &fakeReports{}
				p := &pushedReports{durable: store, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				_, seq, ok := p.byMessage(standingThread, "m-1")
				if !ok {
					t.Fatal("the first report is not kept")
				}
				p.forgetThrough(standingThread, seq)
				store.fail = failed
				p.put(standingThread, "", "m-2", "second")
				store.fail = nil
				return p
			},
			clicked: "m-1", want: standingOlder,
		},
		"after a restart the row names the clicked post": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				return restarted(store, now)
			},
			clicked: "m-2", want: standingNewest,
		},
		"after a restart the row names a newer post": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				return restarted(store, now)
			},
			clicked: "m-1", want: standingOlder,
		},
		"the forget after a turn leaves the row to decide": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.forget(standingThread)
				return p
			},
			clicked: "m-1", want: standingNewest,
		},
		"a row read back by a typed turn is kept under no message, and the row decides: the newest": {
			setup: func(t *testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				again := restarted(store, now)
				if text, _, ok := again.latestOrStored(standingThread); !ok || text != "second" {
					t.Fatalf("the row read back = %q %v, want the second report", text, ok)
				}
				return again
			},
			clicked: "m-2", want: standingNewest,
		},
		"a row read back by a typed turn is kept under no message, and the row decides: an older one": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				again := restarted(store, now)
				again.latestOrStored(standingThread)
				return again
			},
			clicked: "m-1", want: standingOlder,
		},
		"no report kept and no row": {
			setup:   func(*testing.T) *pushedReports { return &pushedReports{durable: &fakeReports{}, now: tickClock()} },
			clicked: "m-1", want: standingUntied,
		},
		"no report kept and no bucket": {
			setup:   func(*testing.T) *pushedReports { return &pushedReports{now: tickClock()} },
			clicked: "m-1", want: standingUntied,
		},
		"after a restart the row names no post": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "", "kept with no message")
				return restarted(store, now)
			},
			clicked: "m-1", want: standingUntied,
		},
		"after a restart the read of the row fails": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				store.fail = failed
				return restarted(store, now)
			},
			clicked: "m-1", want: standingUntied,
		},
		"after a restart the row is past its life": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				return restarted(store, func() time.Time { return now().Add(reportRetention) })
			},
			clicked: "m-1", want: standingUntied,
		},
		"a click that names no message": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "", "kept with no message")
				return p
			},
			clicked: "", want: standingUntied,
		},
		"a thread with no stored address: memory decides": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingDM, "", "m-1", "first")
				p.put(standingDM, "", "m-2", "second")
				return p
			},
			thread: standingDM, clicked: "m-1", want: standingOlder,
		},
		"a thread with no stored address, after a restart": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingDM, "", "m-1", "first")
				return restarted(store, now)
			},
			thread: standingDM, clicked: "m-1", want: standingUntied,
		},
	} {
		t.Run(name, func(t *testing.T) {
			thread := tc.thread
			if thread == "" {
				thread = standingThread
			}
			if got := tc.setup(t).clickedStanding(thread, tc.clicked); got != tc.want {
				t.Fatalf("clickedStanding = %d, want %d", got, tc.want)
			}
		})
	}
}

// The check of a held click reads the bucket only when memory holds no
// report as the clicked message, keeps nothing in memory from the read, and
// leaves the thread's report for the next typed turn. Catches: a bucket read
// on each marked click; a check that keeps the row in memory, or that marks
// it as carried, and so changes what the next typed turn carries.
func TestTheCheckOfAHeldClickReadsTheRowOnlyWhenMemoryHasNoReportForIt(t *testing.T) {
	store, now := &fakeReports{}, tickClock()
	first := &Gateway{reports: pushedReports{durable: store, now: now}}
	first.reports.put(standingThread, "task-x", "m-first", "the first report")
	first.reports.put(standingThread, "task-y", "m-second", "the second report")
	rec := &SessionRecord{Key: standingThread}
	held := func(clicked string) InboundMessage {
		return InboundMessage{Conversation: standingThread, Text: clickTestReply, Click: true, Clicked: clicked, NewestOnly: true}
	}
	if line := first.heldClickRefusal(rec, held("m-first")); line != noticeOptionClickNewerReport {
		t.Fatalf("a marked click on the older card = %q, want the line of a newer report", line)
	}
	if line := first.heldClickRefusal(rec, held("m-second")); line != "" {
		t.Fatalf("a marked click on the newest card = %q, want it passed", line)
	}
	if n := store.reads.Load(); n != 0 {
		t.Fatalf("memory held both reports and the bucket was read %d times, want 0", n)
	}

	restarted := &Gateway{reports: pushedReports{durable: store, now: now}}
	if line := restarted.heldClickRefusal(rec, held("m-first")); line != noticeOptionClickNewerReport {
		t.Fatalf("after a restart, a marked click on the older card = %q, want the line of a newer report", line)
	}
	if line := restarted.heldClickRefusal(rec, held("m-second")); line != "" {
		t.Fatalf("after a restart, a marked click on the newest card = %q, want it passed", line)
	}
	if line := restarted.heldClickRefusal(rec, held("m-unknown")); line != noticeOptionClickNewerReport {
		t.Fatalf("after a restart, a marked click on a post that the row does not name = %q, want the line of a newer report", line)
	}
	if n := store.reads.Load(); n == 0 {
		t.Fatal("after a restart the marked clicks read no row; the row decides there")
	}
	if _, _, ok := restarted.reports.latest(standingThread); ok {
		t.Fatal("the check kept a report in memory")
	}
	got, seq, ok := restarted.relayedReport(rec, "", false, "")
	if !ok || got != (lib.PushedReport{Text: "the second report"}) || seq == 0 {
		t.Fatalf("the typed turn after the checks: %+v %d %v, want the thread's stored report", got, seq, ok)
	}
}

// The row's JSON carries the id of the post under message_id, and a report
// kept with no message writes no such key, as a row written before the
// field existed has none. Catches: a renamed key, which a gateway of another
// version would not read.
func TestTheStoredRowsJSONKeyOfThePost(t *testing.T) {
	store := &fakeReports{}
	p := &pushedReports{durable: store, now: tickClock()}
	p.put(standingThread, "", "m-1", "first")
	raw, err := json.Marshal(store.rows[lib.ReportKey("C8", "2200.1")])
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]any
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	if fields["message_id"] != "m-1" {
		t.Fatalf("row JSON = %s, want message_id m-1", raw)
	}
}

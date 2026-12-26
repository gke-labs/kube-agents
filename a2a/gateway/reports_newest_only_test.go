package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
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
		"memory: an edit put a later report on an older message, with a post between: that message is the newest": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				p.put(standingThread, "", "m-1", "first, edited")
				return p
			},
			clicked: "m-1", want: standingNewest,
		},
		"memory: an edit put a later report on an older message, with a post between: the post between is older": {
			setup: func(*testing.T) *pushedReports {
				p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				p.put(standingThread, "", "m-1", "first, edited")
				return p
			},
			clicked: "m-2", want: standingOlder,
		},
		"the row: an edit put a later report on an older message, and a restart: that message is the newest": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				p.put(standingThread, "", "m-1", "first, edited")
				return restarted(store, now)
			},
			clicked: "m-1", want: standingNewest,
		},
		"the row: an edit put a later report on an older message, and a restart: the post between is older": {
			setup: func(*testing.T) *pushedReports {
				store, now := &fakeReports{}, tickClock()
				p := &pushedReports{durable: store, now: now}
				p.put(standingThread, "", "m-1", "first")
				p.put(standingThread, "", "m-2", "second")
				p.put(standingThread, "", "m-1", "first, edited")
				return restarted(store, now)
			},
			clicked: "m-2", want: standingOlder,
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
				if text, _, ok := again.latestOrStored(standingThread); !ok || text.text != "second" {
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
// version would not read; an empty id written as a key, which makes a row
// with no post differ from an older row.
func TestTheStoredRowsJSONKeyOfThePost(t *testing.T) {
	store := &fakeReports{}
	p := &pushedReports{durable: store, now: tickClock()}
	fieldsOf := func(key string) map[string]any {
		t.Helper()
		raw, err := json.Marshal(store.rows[key])
		if err != nil {
			t.Fatal(err)
		}
		var fields map[string]any
		if err := json.Unmarshal(raw, &fields); err != nil {
			t.Fatal(err)
		}
		return fields
	}
	p.put(standingThread, "", "m-1", "first")
	if fields := fieldsOf(lib.ReportKey("C8", "2200.1")); fields["message_id"] != "m-1" {
		t.Fatalf("row JSON = %v, want message_id m-1", fields)
	}
	p.put("slack:C8/2200.9", "", "", "a report kept with no message")
	fields := fieldsOf(lib.ReportKey("C8", "2200.9"))
	if _, has := fields["message_id"]; has || fields["text"] != "a report kept with no message" {
		t.Fatalf("row JSON of a report kept with no message = %v, want the row with no message_id key", fields)
	}
}

// A later report whose row write failed still makes the older card an older
// one after the memory forgot it. Report A is stored as m-1. Report B is
// kept as m-2, and its row write fails, so the thread's row still names m-1.
// Then the memory forgets the thread: after a typed turn (forgetThrough),
// after a steer (forget), or by the bounds. A marked click on m-1 must not
// stand as the newest: this process kept a later report for the thread. A
// click on m-2 stands as an older one too, because the row names m-1: that
// is the known limit of a failed row write, and it refuses a click rather
// than starts one. Catches: a rule that trusts the row alone once the memory
// is empty, which lets the click on the older card start its turn against
// the thread's newest report.
func TestALaterReportWhoseRowWriteFailedKeepsTheOlderCardOlderAfterAForget(t *testing.T) {
	failed := errors.New("the bucket is down")
	for name, forget := range map[string]func(t *testing.T, p *pushedReports){
		"the forget after a typed turn": func(t *testing.T, p *pushedReports) {
			_, seq, ok := p.latest(standingThread)
			if !ok {
				t.Fatal("no report is kept")
			}
			p.forgetThrough(standingThread, seq)
		},
		"the forget after a steer": func(_ *testing.T, p *pushedReports) { p.forget(standingThread) },
		"the bounds": func(_ *testing.T, p *pushedReports) {
			p.mu.Lock()
			defer p.mu.Unlock()
			p.forgetOldest()
		},
	} {
		t.Run(name, func(t *testing.T) {
			store := &fakeReports{}
			p := &pushedReports{durable: store, now: tickClock()}
			p.put(standingThread, "", "m-1", "report A")
			store.fail = failed
			p.put(standingThread, "", "m-2", "report B")
			store.fail = nil
			if rec := store.rows[lib.ReportKey("C8", "2200.1")]; rec.MessageID != "m-1" {
				t.Fatalf("the row names %q, want m-1: the write of report B failed", rec.MessageID)
			}
			forget(t, p)
			if _, _, ok := p.latest(standingThread); ok {
				t.Fatal("the memory still holds a report; the test wants it forgotten")
			}
			if got := p.clickedStanding(standingThread, "m-1"); got != standingOlder {
				t.Fatalf("a click on the older card stands as %d, want %d (an older one)", got, standingOlder)
			}
			if got := p.clickedStanding(standingThread, "m-2"); got != standingOlder {
				t.Fatalf("a click on the card whose row write failed stands as %d, want %d (the known limit)", got, standingOlder)
			}
		})
	}
}

// putHookReports is a fakeReports whose next PutReport runs beforePut ahead
// of the write: a read that lands between a put's cache drop and its row.
type putHookReports struct {
	fakeReports
	beforePut func()
}

func (f *putHookReports) PutReport(ctx context.Context, rec *lib.ReportRecord) error {
	if hook := f.beforePut; hook != nil {
		f.beforePut = nil
		hook()
	}
	return f.fakeReports.PutReport(ctx, rec)
}

// A check of a marked click that reads the bucket while a row write is in
// flight must not leave its answer in the cache past that write. With a row
// of an earlier report in the bucket, the read caches that row; with no row
// yet, it caches the miss. Once the write has landed and the memory has
// forgotten the thread, a click on the card of the written report must
// stand as the newest. Catches: a cache drop only ahead of the row write,
// which leaves the older row cached for a minute (the click on the newest
// card gets the line of a newer report) or the miss for ten minutes (the
// click gets the line of a card that can no longer be acted on).
func TestARowReadDuringARowWriteIsNotCachedPastTheWrite(t *testing.T) {
	dropMemory := func(p *pushedReports) {
		p.mu.Lock()
		defer p.mu.Unlock()
		p.forgetLocked(standingThread)
	}
	t.Run("the row of an earlier report is read during the write", func(t *testing.T) {
		store := &putHookReports{}
		p := &pushedReports{durable: store, now: tickClock()}
		p.put(standingThread, "", "m-1", "first")
		dropMemory(p)
		store.beforePut = func() {
			// The memory holds the second report by now, and no report as
			// m-1: the check reads the bucket, which still has the first row.
			if got := p.clickedStanding(standingThread, "m-1"); got != standingOlder {
				t.Errorf("during the write, a click on the first card stands as %d, want %d", got, standingOlder)
			}
		}
		p.put(standingThread, "", "m-2", "second")
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-2"); got != standingNewest {
			t.Fatalf("after the write, a click on the second card stands as %d, want %d (the newest)", got, standingNewest)
		}
	})
	t.Run("no row is there yet during the write", func(t *testing.T) {
		store := &putHookReports{}
		p := &pushedReports{durable: store, now: tickClock()}
		store.beforePut = func() {
			if got := p.clickedStanding(standingThread, "m-0"); got != standingUntied {
				t.Errorf("during the first write, a click on an unknown card stands as %d, want %d", got, standingUntied)
			}
		}
		p.put(standingThread, "", "m-1", "first")
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-1"); got != standingNewest {
			t.Fatalf("after the write, a click on the first card stands as %d, want %d (the newest)", got, standingNewest)
		}
	})
}

// The note of the newest kept report stands for a report that was posted. A
// report that was kept ahead of its post and rolled back when the post
// failed (keepMemory's rollback) leaves the note as it was before, so the
// card of the report that is the newest in fact still stands as the newest
// once memory has forgotten it. A rollback of an earlier keep does not take
// back the note of a later report. Catches: a note left by a report that
// never posted, which calls the newest card an older one until the process
// ends.
func TestARolledBackReportLeavesNoNoteOfANewerReport(t *testing.T) {
	dropMemory := func(p *pushedReports) {
		p.mu.Lock()
		defer p.mu.Unlock()
		p.forgetLocked(standingThread)
	}
	t.Run("a rolled back report after a posted one", func(t *testing.T) {
		p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
		p.put(standingThread, "", "m-1", "first")
		_, rollback := p.keepMemory(standingThread, "", "m-2", "never posted")
		rollback()
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-1"); got != standingNewest {
			t.Fatalf("a click on the one posted card stands as %d, want %d (the newest)", got, standingNewest)
		}
	})
	t.Run("a rolled back report with no report before it", func(t *testing.T) {
		p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
		_, rollback := p.keepMemory(standingThread, "", "m-0", "never posted")
		rollback()
		if len(p.newestKept) != 0 || len(p.newestKeptOrder) != 0 {
			t.Fatalf("the note after the rollback = %v %v, want none", p.newestKept, p.newestKeptOrder)
		}
	})
	t.Run("a rollback of an earlier keep, after a later report", func(t *testing.T) {
		store := &fakeReports{}
		p := &pushedReports{durable: store, now: tickClock()}
		p.put(standingThread, "", "m-1", "first")
		_, rollback := p.keepMemory(standingThread, "", "m-2", "never posted")
		store.fail = errors.New("the bucket is down")
		p.put(standingThread, "", "m-3", "third, its row write fails")
		store.fail = nil
		rollback()
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-1"); got != standingOlder {
			t.Fatalf("a click on the first card stands as %d, want %d: the third report is later", got, standingOlder)
		}
	})
}

// The notes of the newest kept report are bounded as the notes of the
// forgotten reports are: past the bound, the thread noted least recently
// loses its note, and a thread noted again moves to the end. The keys of
// the test stand for the row keys of threads. Catches: a note for each
// thread that ever got a report, with no bound.
func TestTheNotesOfTheNewestKeptReportAreBounded(t *testing.T) {
	p := &pushedReports{now: tickClock()}
	at := time.Date(2026, 12, 16, 9, 0, 0, 0, time.UTC)
	name := func(i int) string { return "slack:C8/" + strconv.Itoa(i) + ".1" }
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range pushedReportsNewestKeptMax {
		p.noteNewestKeptLocked(name(i), at)
	}
	p.noteNewestKeptLocked(name(0), at.Add(time.Second))
	p.noteNewestKeptLocked("slack:C8/one-more.1", at)
	if n := len(p.newestKept); n != pushedReportsNewestKeptMax || len(p.newestKeptOrder) != n {
		t.Fatalf("%d notes and %d in the order, want %d each", n, len(p.newestKeptOrder), pushedReportsNewestKeptMax)
	}
	if _, kept := p.newestKept[name(0)]; !kept {
		t.Fatal("the conversation noted again lost its note; it was the one noted most recently but one")
	}
	if _, kept := p.newestKept[name(1)]; kept {
		t.Fatal("the conversation noted least recently kept its note past the bound")
	}
	// An earlier time does not replace a later note.
	p.noteNewestKeptLocked(name(0), at)
	if got := p.newestKept[name(0)]; !got.Equal(at.Add(time.Second)) {
		t.Fatalf("the note after an earlier time = %v, want the later one", got)
	}
}

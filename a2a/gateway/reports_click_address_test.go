package gateway

import (
	"context"
	"errors"
	"strconv"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// dmHomeThreadKeys is the two conversation keys of ONE Google Chat thread
// when the home is a DM space, each from the function that makes it: the
// key that a report of a home post is kept under (homeThreadConversation),
// and the key of a click on a button of that post (the click reader, with
// the captured click of a DM space). The two differ, and both have the one
// stored address of the thread.
func dmHomeThreadKeys(t *testing.T) (kept, clicked string) {
	t.Helper()
	ev := gchatFixtureEvent(t, "legacy-dm-button-click.json", nil)
	a := newTestGchatAdapterWithRelay(t, newFakeChatRelay(t))
	msg, reason := a.classify(ev)
	if reason != "" {
		t.Fatalf("the click of the DM space was dropped: %s", reason)
	}
	clicked = msg.Conversation
	kept = (&Notifier{backend: lib.NotifyPlatformGchat}).homeThreadConversation(ev.Space.Name, ev.Message.Thread.Name)
	if kept == "" || clicked == "" {
		t.Fatalf("the keys are %q and %q, want two keys", kept, clicked)
	}
	return kept, clicked
}

// The two keys of one Google Chat thread in a DM home differ, and the
// thread has one stored address under both. Catches: a change of one of the
// two key forms, which would make the tests below prove nothing.
func TestAGchatThreadOfADMHomeHasTwoKeysAndOneAddress(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	if kept == clicked {
		t.Fatalf("the report key and the click key are both %q; the tests below want the two forms", kept)
	}
	if kept != "gchat:spaces/rj0PRyAAAAE/threads/SiNPVaUGVPc" || clicked != "gchat:dm/spaces/rj0PRyAAAAE/threads/SiNPVaUGVPc" {
		t.Fatalf("the keys are %q and %q, want the group form and the DM form of the thread", kept, clicked)
	}
	keptAt, ok1 := lib.ReportThreadAddress(kept)
	clickedAt, ok2 := lib.ReportThreadAddress(clicked)
	if !ok1 || !ok2 || keptAt != clickedAt {
		t.Fatalf("the addresses are %+v %v and %+v %v, want one address", keptAt, ok1, clickedAt, ok2)
	}
}

// A report is kept under the group form of a thread's key, and the marked
// click comes under the DM form of the same thread. The memory decides, as
// for a click under the report's own key: the card of the newest report
// stands as the newest, and an older card as an older one, also where the
// thread's row cannot say so (a row write that failed, an install with no
// bucket). Catches: a check that looks the memory up by the click's own key
// alone, which misses each report of such a thread: the click on the older
// card then passes on the word of an earlier row, and the click on the
// newest card is refused.
func TestAClickUnderTheOtherKeyOfItsThreadIsDecidedByTheMemory(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	failed := errors.New("the bucket is down")
	for name, tc := range map[string]struct {
		setup func() *pushedReports
	}{
		"the row of each report is written": {setup: func() *pushedReports {
			p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
			p.put(kept, "", "m-1", "report A")
			p.put(kept, "", "m-2", "report B")
			return p
		}},
		"the row write of the second report failed": {setup: func() *pushedReports {
			store := &fakeReports{}
			p := &pushedReports{durable: store, now: tickClock()}
			p.put(kept, "", "m-1", "report A")
			store.fail = failed
			p.put(kept, "", "m-2", "report B")
			store.fail = nil
			return p
		}},
		"the install has no bucket": {setup: func() *pushedReports {
			p := &pushedReports{now: tickClock()}
			p.put(kept, "", "m-1", "report A")
			p.put(kept, "", "m-2", "report B")
			return p
		}},
	} {
		t.Run(name, func(t *testing.T) {
			p := tc.setup()
			for _, key := range []string{kept, clicked} {
				if got := p.clickedStanding(key, "m-2"); got != standingNewest {
					t.Errorf("under %s, a click on the newest card stands as %d, want %d (the newest)", key, got, standingNewest)
				}
				if got := p.clickedStanding(key, "m-1"); got != standingOlder {
					t.Errorf("under %s, a click on the older card stands as %d, want %d (an older one)", key, got, standingOlder)
				}
			}
		})
	}
}

// The failed row write with a forget, in both key forms: report A is stored
// as m-1, report B is kept as m-2 with a row write that fails, and the
// memory forgets the thread. The note of the newest kept report is the
// thread's, whatever key the report was kept under and whatever key the
// click comes under: the click on m-1 stands as an older one under each
// key. Catches: a note that is kept under one key form and read under the
// other, so that the click on the older card of such a thread passes.
func TestTheNoteOfTheNewestKeptReportIsTheThreadsUnderEachKey(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	failed := errors.New("the bucket is down")
	// first and second are the keys that report A and report B are kept
	// under, and click the key of the click.
	for name, keys := range map[string]struct{ first, second, click string }{
		"kept under the group form, clicked under the DM form":   {kept, kept, clicked},
		"kept under the DM form, clicked under the group form":   {clicked, clicked, kept},
		"kept and clicked under the group form, as before":       {kept, kept, kept},
		"kept and clicked under the DM form, as before":          {clicked, clicked, clicked},
		"the second report kept under the other form of the key": {kept, clicked, kept},
	} {
		t.Run(name, func(t *testing.T) {
			store := &fakeReports{}
			p := &pushedReports{durable: store, now: tickClock()}
			p.put(keys.first, "", "m-1", "report A")
			store.fail = failed
			p.put(keys.second, "", "m-2", "report B")
			store.fail = nil
			p.forget(keys.first)
			p.forget(keys.second)
			if got := p.clickedStanding(keys.click, "m-1"); got != standingOlder {
				t.Fatalf("a click on the older card stands as %d, want %d (an older one)", got, standingOlder)
			}
		})
	}
}

// The limit that stays, and that is from before the check existed: the
// report that the turn of a click carries is read under the click's own key
// (byMessage). For a thread with two key forms, a click under the other form
// passes the check on the word of the memory and then carries no report from
// the gateway; a click under the report's own key carries it. Catches: a
// change of the report read of a click, which this check must not make.
func TestTheReportOfAClickIsStillReadUnderTheClicksOwnKey(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	g := &Gateway{reports: pushedReports{durable: &fakeReports{}, now: tickClock()}}
	g.reports.put(kept, "", "m-1", "report A")
	if got := g.reports.clickedStanding(clicked, "m-1"); got != standingNewest {
		t.Fatalf("the click under the other key stands as %d, want %d (the newest)", got, standingNewest)
	}
	if got, n, ok := g.relayedReport(&SessionRecord{Key: clicked}, "", true, "m-1"); ok || n != 0 {
		t.Fatalf("the click under the other key carries %+v %d %v, want no report, as before the check", got, n, ok)
	}
	if got, _, ok := g.relayedReport(&SessionRecord{Key: kept}, "", true, "m-1"); !ok || got != (lib.PushedReport{Text: "report A"}) {
		t.Fatalf("the click under the report's own key carries %+v %v, want the report", got, ok)
	}
}

// heldReadReports is a fakeReports whose next GetReport takes its answer,
// says so on reading, and returns only once release is closed: a row read
// that is in flight while a row write starts and ends.
type heldReadReports struct {
	fakeReports
	hold    bool
	reading chan struct{}
	release chan struct{}
}

func (f *heldReadReports) GetReport(ctx context.Context, addr lib.ReportAddress) (*lib.ReportRecord, error) {
	rec, err := f.fakeReports.GetReport(ctx, addr)
	if f.hold {
		f.hold = false
		close(f.reading)
		<-f.release
	}
	return rec, err
}

// A row read that is in flight across a row write does not leave its answer
// in the cache. The read takes the state of before the write (the row of an
// earlier report, or no row), the write and its two cache drops run to their
// end, and only then the read returns. Its caller gets the answer of that
// read. Once the memory has forgotten the thread, a click on the card of the
// written report must stand as the newest. Catches: a read that caches what
// it read with no look at a write that ran in between, which leaves the
// older row cached for a minute (the click on the newest card gets the line
// of a newer report) or the miss for ten minutes (the click gets the line of
// a card that can no longer be acted on).
func TestARowReadInFlightAcrossARowWriteIsNotCached(t *testing.T) {
	dropMemory := func(p *pushedReports) {
		p.mu.Lock()
		defer p.mu.Unlock()
		p.forgetLocked(standingThread)
	}
	// heldRead starts a check of clicked whose row read is held, and returns
	// once that read has taken its answer; finish lets it return and gives
	// the standing that the check answered.
	heldRead := func(store *heldReadReports, p *pushedReports, clicked string) (finish func() reportStanding) {
		store.hold, store.reading, store.release = true, make(chan struct{}), make(chan struct{})
		answer := make(chan reportStanding, 1)
		go func() { answer <- p.clickedStanding(standingThread, clicked) }()
		<-store.reading
		return func() reportStanding {
			close(store.release)
			return <-answer
		}
	}
	t.Run("the read took the row of an earlier report", func(t *testing.T) {
		store := &heldReadReports{}
		p := &pushedReports{durable: store, now: tickClock()}
		p.put(standingThread, "", "m-1", "first")
		dropMemory(p)
		finish := heldRead(store, p, "m-1")
		p.put(standingThread, "", "m-2", "second")
		if got := finish(); got != standingNewest {
			t.Fatalf("the read of before the write answered %d, want %d: the row that it read names the clicked card", got, standingNewest)
		}
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-2"); got != standingNewest {
			t.Fatalf("after the write, a click on the second card stands as %d, want %d (the newest)", got, standingNewest)
		}
	})
	t.Run("the read took no row", func(t *testing.T) {
		store := &heldReadReports{}
		p := &pushedReports{durable: store, now: tickClock()}
		finish := heldRead(store, p, "m-0")
		p.put(standingThread, "", "m-1", "first")
		if got := finish(); got != standingUntied {
			t.Fatalf("the read of before the write answered %d, want %d: it read no row", got, standingUntied)
		}
		dropMemory(p)
		if got := p.clickedStanding(standingThread, "m-1"); got != standingNewest {
			t.Fatalf("after the write, a click on the first card stands as %d, want %d (the newest)", got, standingNewest)
		}
	})
	t.Run("with no write, a read is cached as before", func(t *testing.T) {
		store := &fakeReports{}
		first := &pushedReports{durable: store, now: tickClock()}
		first.put(standingThread, "", "m-1", "first")
		p := &pushedReports{durable: store, now: tickClock()}
		for range 3 {
			if got := p.clickedStanding(standingThread, "m-1"); got != standingNewest {
				t.Fatalf("a click on the first card stands as %d, want %d (the newest)", got, standingNewest)
			}
			if got := p.clickedStanding("slack:C8/2200.77", "m-1"); got != standingUntied {
				t.Fatalf("a click in a thread with no row stands as %d, want %d", got, standingUntied)
			}
		}
		if n := store.reads.Load(); n != 2 {
			t.Fatalf("the bucket was read %d times, want 2: one read for the row and one for the miss, each cached", n)
		}
	})
}

// The numbers of row writes are bounded, and the bound hides no write. Past
// the bound the key written least recently loses its number and reads as the
// floor, which is the highest number dropped. A read that took the number of
// a key before a write of that key sees another number after it, also when
// the bound dropped the key in between, so it caches nothing. Catches: a
// number for each row that was ever written, with no bound; a dropped key
// that reads as it did before its write, which lets a read in flight cache
// the state of before.
func TestTheNumbersOfRowWritesAreBoundedAndHideNoWrite(t *testing.T) {
	p := &pushedReports{now: tickClock()}
	const key = "report.the-row-of-the-read"
	before := p.rowWrite(key)
	p.mu.Lock()
	p.bumpRowWriteLocked(key)
	written := p.rowWriteLocked(key)
	for i := range reportRowWritesMax {
		p.bumpRowWriteLocked("report.another-row-" + strconv.Itoa(i))
	}
	_, numbered := p.rowWrites[key]
	n, floor, after := len(p.rowWrites), p.rowWriteFloor, p.rowWriteLocked(key)
	p.mu.Unlock()
	if n != reportRowWritesMax || len(p.rowWriteOrder) != n {
		t.Fatalf("%d numbers and %d in the order, want %d each", n, len(p.rowWriteOrder), reportRowWritesMax)
	}
	if numbered || floor != written || after != floor {
		t.Fatalf("the key written first: numbered=%v, the floor is %d and the key reads %d, want it dropped and read as its own number %d", numbered, floor, after, written)
	}
	if after == before {
		t.Fatalf("the key reads %d after its write and the drop, as before the write: a read in flight would cache", after)
	}
	p.noteMiss(key, before)
	p.noteHit(key, &lib.ReportRecord{Text: "the row of before"}, before)
	if _, miss := p.misses[key]; miss || len(p.hits) != 0 {
		t.Fatalf("a read of before the write was cached: misses %v, hits %d", p.misses, len(p.hits))
	}
	if unwritten := p.rowWrite("report.a-row-never-written"); unwritten != floor {
		t.Fatalf("a key with no number reads %d, want the floor %d", unwritten, floor)
	}
	p.mu.Lock()
	p.bumpRowWriteLocked(key)
	again := p.rowWriteLocked(key)
	p.mu.Unlock()
	if again <= floor {
		t.Fatalf("a later write of the dropped key has the number %d, want one above the floor %d", again, floor)
	}
}

// The note of the newest kept report is under the key of the thread's row,
// one note for the two conversation keys of a thread, and a conversation
// with no thread address gets none. Catches: a note under the conversation
// key, which a click under the other key of the thread does not find; a note
// for a conversation whose row the check never reads.
func TestTheNoteOfTheNewestKeptReportIsUnderTheRowKeyOfTheThread(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
	p.put(kept, "", "m-1", "report A")
	p.put(clicked, "", "m-2", "report B")
	addr, _ := lib.ReportThreadAddress(kept)
	if _, noted := p.newestKept[addr.Key()]; !noted || len(p.newestKept) != 1 {
		t.Fatalf("the notes are %v, want one note under the row key %s", p.newestKept, addr.Key())
	}
	p.put(standingDM, "", "m-3", "a report in a thread of a Slack DM")
	p.put("console:tab", "task-r", "m-4", "a console report")
	p.put("gchat:space/spaces/A", "", "m-5", "a report in a whole space")
	if len(p.newestKept) != 1 {
		t.Fatalf("the notes are %v, want no note for a conversation with no thread address", p.newestKept)
	}
}

// A typed turn under the other key of the thread reads the thread's row back
// and keeps it under that key, with a new number and no message, until the
// turn is on the bus (latestOrStored). That copy is no later report: the
// card of the newest report still stands as the newest under each key, and
// an older card as an older one, with each row written and with a row write
// that failed. Catches: a check that takes the newest number in memory for
// the newest report of the thread, which refuses the click on the newest
// card with the line of a newer report while the copy is kept.
func TestARowReadBackUnderTheOtherKeyOfTheThreadIsNoLaterReport(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	failed := errors.New("the bucket is down")
	for name, failSecond := range map[string]bool{
		"the row of each report is written":         false,
		"the row write of the second report failed": true,
	} {
		t.Run(name, func(t *testing.T) {
			store := &fakeReports{}
			p := &pushedReports{durable: store, now: tickClock()}
			p.put(kept, "", "m-1", "report A")
			if failSecond {
				store.fail = failed
			}
			p.put(kept, "", "m-2", "report B")
			store.fail = nil
			if _, _, ok := p.latestOrStored(clicked); !ok {
				t.Fatal("the typed turn under the other key read no row back")
			}
			for _, key := range []string{kept, clicked} {
				if got := p.clickedStanding(key, "m-2"); got != standingNewest {
					t.Errorf("under %s, a click on the newest card stands as %d, want %d (the newest)", key, got, standingNewest)
				}
				if got := p.clickedStanding(key, "m-1"); got != standingOlder {
					t.Errorf("under %s, a click on the older card stands as %d, want %d (an older one)", key, got, standingOlder)
				}
			}
		})
	}
}

// A forget drops the reports of one key alone. Report A is kept under one
// key of the thread and report B, later, under the other key; then the
// memory forgets the key of report B (the forget after a typed turn, and the
// forget of a steer). The memory still holds report A and no later report,
// but the note of the newest kept report has the time of report B: the card
// of report A stands as an older one under each key, with the row of report
// B written and with a row write that failed. Catches: a check that calls
// the clicked report the newest when the memory holds no later report, which
// starts the turn of the older card after a forget of the other key.
func TestAForgetOfOneKeyAloneKeepsTheOlderCardOlder(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	failed := errors.New("the bucket is down")
	forgets := map[string]func(p *pushedReports, key string, seq uint64){
		"the forget after a typed turn": func(p *pushedReports, key string, seq uint64) { p.forgetThrough(key, seq) },
		"the forget of a steer":         func(p *pushedReports, key string, _ uint64) { p.forget(key) },
	}
	for name, forget := range forgets {
		for _, failSecond := range []bool{false, true} {
			for _, keys := range []struct{ first, second string }{{kept, clicked}, {clicked, kept}} {
				t.Run(name+", a failed row write "+strconv.FormatBool(failSecond)+", report B under "+keys.second, func(t *testing.T) {
					store := &fakeReports{}
					p := &pushedReports{durable: store, now: tickClock()}
					p.put(keys.first, "", "m-1", "report A")
					if failSecond {
						store.fail = failed
					}
					p.put(keys.second, "", "m-2", "report B")
					store.fail = nil
					_, seq, ok := p.latest(keys.second)
					if !ok {
						t.Fatal("report B is not kept")
					}
					forget(p, keys.second, seq)
					for _, key := range []string{kept, clicked} {
						if got := p.clickedStanding(key, "m-1"); got != standingOlder {
							t.Errorf("under %s, a click on the older card stands as %d, want %d (an older one)", key, got, standingOlder)
						}
					}
				})
			}
		}
	}
}

// A report that is kept with no message under the other key of the thread,
// after the clicked report, is a later report: the clicked card stands as an
// older one under each key. Catches: a check that counts no report with no
// message of another key, which lets the click on the older card pass.
func TestALaterReportWithNoMessageUnderTheOtherKeyMakesTheCardOlder(t *testing.T) {
	kept, clicked := dmHomeThreadKeys(t)
	p := &pushedReports{durable: &fakeReports{}, now: tickClock()}
	p.put(kept, "", "m-1", "report A")
	p.put(clicked, "", "", "report B, kept with no message")
	for _, key := range []string{kept, clicked} {
		if got := p.clickedStanding(key, "m-1"); got != standingOlder {
			t.Errorf("under %s, a click on the older card stands as %d, want %d (an older one)", key, got, standingOlder)
		}
	}
}

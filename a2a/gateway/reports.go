package gateway

import (
	"context"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The reports the notify route posted into console conversations and
// into chat threads, kept so a reply under one carries the report to the
// executor (lib.PushedReportPart). A console conversation holds many
// chains, so its reports are kept under the root of the task each reported
// on and a reply names the one it is under, as often as it likes; a chat
// thread (a thread-keyed conversation, lib.ThreadKeyedConversation) names
// no task, so its reports are kept under the key alone and the next human
// turn that opens in the thread carries the newest, after which the gateway
// forgets the thread's reports (startTaskWith, once the submission is on
// the bus; steerTask, when a message joins the thread's running task
// instead): the executor's session keeps what it was shown, and a later
// turn is as likely to be about the next report, or the alert the thread
// hangs under, as about this one; the executor's own lookup may still serve
// it, as before this relay (a2a/docs/hermes-bridge.md). A click on a button
// is not such a turn: it names the message it was made on, so the turn it
// opens in a thread is under the report posted as that message, or under
// none the gateway kept, whatever the thread's newest is (relayedReport).
//
// Process memory is the first read, as notifyUpdates is, and bounded. Each
// report is also written to the session-state bucket (reportstore.go), so
// it outlives the process: a thread's newest report, at the thread's
// address (lib.ReportThreadAddress), and a console report under
// (conversation, conversation#root). A read memory has nothing for falls
// back to the bucket (latestOrStored, byRootOrStored), which is how a reply
// after a restart or a failover still carries its report; a row is kept for
// reportRetention, the session-kv incident row's life.
//
// A thread keeps its newest report in the bucket after the next turn
// carried it; what stops a later turn in the same process from carrying it
// again is memory's note of what it forgot (consumed): a row posted no later
// than the newest report this process forgot for the thread is not read
// back. A new process has no such note, so the first turn in a thread after
// a restart carries the thread's newest report once, as the bridge's own
// lookup serves it to every reply there. A Slack DM thread has no thread
// address, so its reports stay in memory alone, as before. The report of a
// click in a chat thread is read from memory alone (byMessage): a stored row
// is never the report that such a click carries. A stored row names the
// message of its post (lib.ReportRecord.MessageID), and that id is read for
// one question alone: whether a click on a choice marked
// chatmsg.Choice.NewestOnly was made on the post of the thread's newest
// report (clickedStanding), memory first and the row when memory holds no
// report as the clicked message. A click of the inject door names a root
// (replyTo) and is read as a turn that names a task.
//
// A thread on the session-pod route (SessionRecord.SessionRouted) is the
// exception to the once: every opening typed turn there carries the
// thread's newest report kept within reportRetention (current), memory
// first and then the bucket, and neither the turn nor a steer forgets it,
// which is what the hermes-bridge does for every reply on the platform
// route (attachPushedReport, from the thread's incident row). A session pod
// keeps its own context across turns and frames a report it was already
// shown only once (a2a/worker-adapter), so a warm pod is not shown it
// twice and a fresh incarnation is shown it again. A row read for such a
// thread is cached for reportHitTTL (hits), so a turn does not pay a bucket
// read each time; put drops the cached row at every address it writes.
//
// Any bucket error is logged and the turn or the post goes on with memory
// alone: the relay is a help, not a condition. The one exception is the
// check of a marked click (clickedStanding): with no report kept as the
// clicked message, a failed read of the row ties the click to no report, and
// the click is refused.
const (
	// pushedReportsPerConversation bounds the reports kept per
	// conversation, the oldest forgotten first: a turn files a handful of
	// cards at most.
	pushedReportsPerConversation = 8
	// pushedReportsConversationsMax bounds the conversations kept, the one
	// least recently posted a report to forgotten first (notifyUpdates'
	// bound).
	pushedReportsConversationsMax = notifyUpdateConversationsMax
	// pushedReportsBytesMax bounds the text kept in all, the same
	// conversations forgotten first: the per-conversation bounds alone
	// allow 1024 × 8 × 64 KiB.
	pushedReportsBytesMax = 32 << 20
	// pushedReportCutNote ends a report cut to lib.PushedReportTextCap.
	pushedReportCutNote = "\n\n(cut here: the report was longer than the relay keeps)"
)

// pushedReportsConsumedMax bounds the conversations whose forgotten
// reports memory notes (consumed), the one noted least recently dropped
// first: a thread whose note is dropped may carry its newest stored report
// once more.
const pushedReportsConsumedMax = 4 * pushedReportsConversationsMax

// pushedReportsNewestKeptMax bounds the threads whose newest kept report
// memory notes (newestKept), the one noted least recently dropped first, as
// pushedReportsConsumedMax bounds consumed: a thread whose note is dropped
// is decided by its stored row alone once memory has forgotten its reports
// (clickedStanding).
const pushedReportsNewestKeptMax = pushedReportsConsumedMax

// reportRowWritesMax bounds the row keys whose last write memory numbers
// (rowWrites), the one written least recently dropped first (the cached
// misses' bound). A dropped key reads as the highest number dropped
// (rowWriteFloor), so the bound never hides a write from a read in flight.
const reportRowWritesMax = reportMissesMax

const (
	// reportMissTTL is how long a bucket read that found no row at an
	// address stands before the address is read again, so a thread that
	// never had a report doesn't pay a bucket read on every turn. On the
	// session route only the active gateway writes report rows today, and
	// put drops the cached miss for every address it writes, so a miss can
	// go stale only through another writer; the TTL bounds how long such a
	// writer's row (a scheduled-report source, say) goes unread.
	reportMissTTL = 10 * time.Minute
	// reportMissesMax bounds the cached misses, the oldest dropped first
	// (notifyUpdates' conversation bound).
	reportMissesMax = pushedReportsConversationsMax
	// reportHitTTL is how long a row a bucket read found stands before the
	// address is read again: short, so another writer's newer row (or the
	// prune's delete) is seen within a minute, and long enough that a
	// session-routed thread's every-turn attach (current) reads the bucket
	// at most once a minute. put drops the cached row for every address it
	// writes, so this gateway's own newer report is seen at once.
	reportHitTTL = time.Minute
	// reportHitsMax bounds the cached rows, the oldest dropped first. Each
	// holds up to two texts of lib.PushedReportTextCap (the newest report's
	// and its thread's apply report's), so the bound is smaller than the
	// misses': 256 × 128 KiB is 32 MiB at the worst.
	reportHitsMax = 256
)

// pushedReports is the cache: per conversation, its last reports in order,
// each with the root of the task it reported on, the id of the message it
// was posted as, and the incident source of the run that posted it.
type pushedReports struct {
	mu             sync.Mutex
	byConversation map[string][]pushedReport
	order          []string
	bytes          int
	// seq numbers every report kept, in order of keeping, so a caller can
	// forget what it read (forgetThrough) by the newest report's number and
	// not by a count, which an eviction at the per-conversation cap would
	// shift onto a report kept since the read.
	seq uint64
	// consumed is, per conversation this process forgot reports for
	// (forgetThrough, forget), the posting time of the newest it forgot: a
	// stored row posted no later is not read back. consumedOrder bounds it
	// (pushedReportsConsumedMax). An eviction by the bounds notes nothing,
	// so a report the bounds forgot is still read from the bucket.
	consumed      map[string]time.Time
	consumedOrder []string
	// newestKept is, per thread, the posting time of the newest report this
	// process kept for it (keepMemory). The key is the key of the thread's
	// stored row (threadRowKey), not the conversation key: a thread can have
	// two conversation keys (a Google Chat thread of a home that is a DM
	// space is kept under one and clicked under the other), and its row has
	// one address for both. A conversation with no thread address gets no
	// note: the check reads no row for it. No forget drops the note
	// (forgetThrough, forget, the bounds), so a report whose row write failed
	// still counts as a later report once memory has forgotten it: a stored
	// row posted before that time is not the thread's newest report
	// (clickedStanding). newestKeptOrder bounds it
	// (pushedReportsNewestKeptMax). It is read for the check of a marked
	// click alone, reads no store, and a restart loses it.
	newestKept      map[string]time.Time
	newestKeptOrder []string
	// misses is, per row key a bucket read found empty, when the miss was
	// seen: the key is not read again until reportMissTTL has passed or
	// put writes there. missOrder bounds it (reportMissesMax).
	misses    map[string]time.Time
	missOrder []string
	// hits is, per row key a bucket read found a row at, the row and when
	// it was read: the key is not read again until reportHitTTL has passed
	// or put writes there. hitOrder bounds it (reportHitsMax).
	hits     map[string]reportHit
	hitOrder []string
	// rowWrites is, per row key, the number of the last start or end of a
	// write of that row by this process (keepMemory's store), from one
	// counter (rowWriteSeq). A bucket read notes the number of its key before
	// it reads and caches its answer only when the number is still the same
	// (stored): a read in flight while a write starts or ends took a state
	// that the cache must not keep. rowWriteOrder bounds it
	// (reportRowWritesMax), and rowWriteFloor is the highest number the bound
	// dropped, which a key with no entry reads as.
	rowWrites     map[string]uint64
	rowWriteOrder []string
	rowWriteSeq   uint64
	rowWriteFloor uint64

	// durable is the bucket side (gatewayReports); nil keeps reports in
	// memory alone. log logs its failures; nil is slog.Default.
	durable reportBackend
	log     *slog.Logger
	// now is the clock a report's posting time is read from; nil is
	// time.Now (tests).
	now func() time.Time
}

// reportBackend stores and reads report rows (Registry.PutReport and
// GetReport).
type reportBackend interface {
	PutReport(ctx context.Context, rec *lib.ReportRecord) error
	GetReport(ctx context.Context, addr lib.ReportAddress) (*lib.ReportRecord, error)
}

// reportHit is a row a bucket read found, cached (pushedReports.hits).
type reportHit struct {
	rec    lib.ReportRecord
	readAt time.Time
}

type pushedReport struct {
	root, message, text string
	// incidentSource is the incident source of the run that posted the
	// report (lib.PushedReport.IncidentSource), for the post of an alert
	// route's run or a plant that the plant route marked as one;
	// lib.IncidentSourceTriage for a triage thread delivery that passed the
	// gate (triageIncidentRefusal); or the card
	// relay's source for a kanban card's report (lib.CardReportSource,
	// lib.PushedReport.CardSource); "" for each other report.
	incidentSource string
	seq            uint64
	postedAt       time.Time
}

// keptReport is a kept report as a read hands it to a turn: its text, and
// the incident source of the run that posted it, read in the same step as
// the text so that a report never goes out without the mark it was kept
// with.
type keptReport struct {
	text           string
	incidentSource string
}

// kept is r as a read hands it to a turn.
func (r pushedReport) kept() keptReport {
	return keptReport{text: r.text, incidentSource: r.incidentSource}
}

// pushed is k as the part a turn carries, on taskID's behalf ("" for a
// thread's report): a card relay's source goes out as CardSource, any
// other as IncidentSource (reportSources).
func (k keptReport) pushed(taskID string) lib.PushedReport {
	incident, card := reportSources(k.incidentSource)
	return lib.PushedReport{TaskID: taskID, Text: k.text, IncidentSource: incident, CardSource: card}
}

// reportSources splits the source a report is kept with into the incident
// source and the card source that its row and its part carry: a source on
// lib.CardReportSources is the card source, any other the incident source.
func reportSources(source string) (incident, card string) {
	if card := lib.CardReportSource(source); card != "" {
		return "", card
	}
	return source, ""
}

// keptSource is the source a report read back from rec is kept with: the
// row's incident source, else its card source when that is on
// lib.CardReportSources (one off the list reads as none).
func keptSource(rec *lib.ReportRecord) string {
	if rec.IncidentSource != "" {
		return rec.IncidentSource
	}
	return lib.CardReportSource(rec.CardSource)
}

// reportStanding is where the report posted as a clicked message stands
// among the reports of its conversation (clickedStanding).
type reportStanding int

const (
	// standingUntied: the click is tied to no report. The zero value, so a
	// read that decides nothing lets no click through.
	standingUntied reportStanding = iota
	// standingOlder: a newer report is in the conversation.
	standingOlder
	// standingNewest: the clicked message is the post of the newest report.
	standingNewest
)

func (p *pushedReports) logger() *slog.Logger {
	if p.log != nil {
		return p.log
	}
	return slog.Default()
}

func (p *pushedReports) clock() time.Time {
	if p.now != nil {
		return p.now()
	}
	return time.Now()
}

// reportWriteAddress is the row a report posted into conversation on
// root's behalf is stored at: a chat thread's address, whatever the root,
// since a thread's reply names no task and is under the thread's newest
// report; else, for a report on a task, (conversation, conversation#root),
// what lib.ReportAddresses reads first for a reply naming that root. A
// whole conversation, a Slack DM thread, a report on no task outside a
// thread and an address with a NUL (lib.ReportAddress.Valid) have none and
// stay in memory alone.
func reportWriteAddress(conversation, root string) (lib.ReportAddress, bool) {
	key := strings.TrimSpace(conversation)
	var addr lib.ReportAddress
	switch {
	case lib.ThreadKeyedConversation(key):
		thread, ok := lib.ReportThreadAddress(key)
		if !ok {
			return lib.ReportAddress{}, false
		}
		addr = thread
	case key == "" || root == "" || lib.WholeConversationKey(key):
		return lib.ReportAddress{}, false
	default:
		addr = lib.ReportAddress{ChatID: key, ThreadID: key + lib.ReportReplyTaskSep + root}
	}
	// An address the registry refuses (lib.ReportAddress.Valid) stays in
	// memory alone.
	return addr, addr.Valid()
}

// put keeps text as a report posted into conversation as message on root's
// behalf, cut to the cap, forgets what the bounds no longer hold, and stores
// the report in the bucket when there is one. The stored row names message
// (lib.ReportRecord.MessageID). The report is kept with no incident source
// (putAs).
func (p *pushedReports) put(conversation, root, message, text string) {
	p.putAs(conversation, root, message, text, "")
}

// putAs is put with the incident source of the run that posted the report
// (lib.PushedReport.IncidentSource), or the card relay's source of a kanban
// card's report, kept in memory and on the stored row (reportSources).
func (p *pushedReports) putAs(conversation, root, message, text, incidentSource string) {
	if store, _ := p.keepMemoryAs(conversation, root, message, text, incidentSource); store != nil {
		store()
	}
}

// keepMemory records text in memory as a report posted into conversation as
// message on root's behalf, cut to the cap, and returns the durable bucket
// write when one is owed (nil otherwise) along with a rollback closure that
// undoes the memory write if the post itself fails to go out. The notify route
// can thus record the report before emitting a frame or answering the
// requester, roll it back if emitting the frame fails, and write the bucket
// after answering. The stored row names message. The report is kept with no
// incident source (keepMemoryAs).
func (p *pushedReports) keepMemory(conversation, root, message, text string) (store, rollback func()) {
	return p.keepMemoryAs(conversation, root, message, text, "")
}

// keepMemoryAs is keepMemory with the incident source of the run that posted
// the report, or the card relay's source of a kanban card's report, kept in
// memory and on the stored row (lib.ReportRecord.IncidentSource or
// CardSource, reportSources).
func (p *pushedReports) keepMemoryAs(conversation, root, message, text, incidentSource string) (store, rollback func()) {
	if len(text) > lib.PushedReportTextCap {
		// truncateRunes appends its one-rune mark, so the budget leaves room
		// for it as well as the note.
		text = truncateRunes(text, lib.PushedReportTextCap-len(pushedReportCutNote)-utf8.UTFMax) + pushedReportCutNote
	}
	postedAt := p.clock()
	p.mu.Lock()
	var evicted *pushedReport
	if posts := p.byConversation[conversation]; len(posts) >= pushedReportsPerConversation {
		first := posts[0]
		evicted = &first
	}
	seq := p.keepLocked(conversation, root, message, text, incidentSource, postedAt)
	// The note of the thread's newest kept report, under the key of the
	// thread's row; a conversation with no thread address gets none.
	thread, threaded := threadRowKey(conversation)
	var noted time.Time
	var hadNote bool
	if threaded {
		noted, hadNote = p.newestKept[thread]
		p.noteNewestKeptLocked(thread, postedAt)
	}
	durable := p.durable != nil
	p.mu.Unlock()
	rollback = func() {
		p.unkeepMemory(conversation, seq, evicted)
		if threaded {
			p.unnoteNewestKept(thread, postedAt, noted, hadNote)
		}
	}
	if !durable {
		return nil, rollback
	}
	addr, ok := reportWriteAddress(conversation, root)
	if !ok {
		return nil, rollback
	}
	store = func() {
		// The write is numbered at its start and at its end, and the cached
		// miss and hit are dropped at both: a read that was in flight across
		// either moment took a state that it must not cache, and sees the
		// number change (stored); a read that cached its answer between the
		// two moments loses it at the second drop.
		p.mu.Lock()
		p.bumpRowWriteLocked(addr.Key())
		p.dropMissLocked(addr.Key())
		p.dropHitLocked(addr.Key())
		p.mu.Unlock()
		ctx, cancel := context.WithTimeout(context.Background(), reportRowTimeout)
		defer cancel()
		incident, card := reportSources(incidentSource)
		err := p.durable.PutReport(ctx, &lib.ReportRecord{
			Text: text, Source: lib.ReportSourceRelay, PostedAt: postedAt,
			Conversation: strings.TrimSpace(conversation), Root: root,
			ChatID: addr.ChatID, ThreadID: addr.ThreadID, MessageID: message,
			IncidentSource: incident, CardSource: card,
		})
		if err != nil {
			p.logger().Warn("pushed report not stored; it is kept in memory alone and a restart forgets it",
				"conversation", conversation, "root", root, "key", addr.Key(), "err", err)
		}
		p.mu.Lock()
		p.bumpRowWriteLocked(addr.Key())
		p.dropMissLocked(addr.Key())
		p.dropHitLocked(addr.Key())
		p.mu.Unlock()
	}
	return store, rollback
}

// storePlanted writes a report the inject door's plant route planted on
// conversation, under root, to the bucket at the conversation's thread
// address (lib.ReportThreadAddress), as written by
// lib.ReportSourceInjectPlant and with source split as a kept report's is
// (reportSources). Only putInjectReport writes it, so an address outside
// the door is refused there. Memory is left alone: the next turn that opens
// in the thread reads the row from the bucket, as a turn after a restart
// does. The cached miss and hit of the row are dropped around the write, as
// a relayed report's store drops them.
func (p *pushedReports) storePlanted(conversation, root, text, source string) error {
	conversation = strings.TrimSpace(conversation)
	// A key with no thread address leaves addr empty, which putInjectReport
	// refuses with every other address outside the door.
	addr, _ := lib.ReportThreadAddress(conversation)
	if p.durable == nil {
		return errReportNoStore
	}
	incident, card := reportSources(source)
	rec := &lib.ReportRecord{
		Text: text, Source: lib.ReportSourceInjectPlant, PostedAt: p.clock(),
		Conversation: conversation, Root: root, ChatID: addr.ChatID, ThreadID: addr.ThreadID,
		IncidentSource: incident, CardSource: card,
	}
	drop := func() {
		p.mu.Lock()
		p.bumpRowWriteLocked(addr.Key())
		p.dropMissLocked(addr.Key())
		p.dropHitLocked(addr.Key())
		p.mu.Unlock()
	}
	drop()
	defer drop()
	ctx, cancel := context.WithTimeout(context.Background(), reportRowTimeout)
	defer cancel()
	return putInjectReport(ctx, p.durable, rec)
}

// threadRowKey is the key of the stored row of conversation's thread
// (lib.ReportThreadAddress), which every conversation key of that thread
// shares; false for a conversation with no thread address (a whole
// conversation, a Slack DM thread, a console conversation).
func threadRowKey(conversation string) (string, bool) {
	addr, ok := lib.ReportThreadAddress(conversation)
	if !ok {
		return "", false
	}
	return addr.Key(), true
}

// bumpRowWriteLocked numbers a start or an end of a write of the row at key
// (rowWrites), and drops the numbers the bound no longer holds, the oldest
// first, raising the floor to each dropped number. Under p.mu.
func (p *pushedReports) bumpRowWriteLocked(key string) {
	if p.rowWrites == nil {
		p.rowWrites = map[string]uint64{}
	}
	if _, known := p.rowWrites[key]; known {
		p.rowWriteOrder = moveToEnd(p.rowWriteOrder, key)
	} else {
		p.rowWriteOrder = append(p.rowWriteOrder, key)
	}
	p.rowWriteSeq++
	p.rowWrites[key] = p.rowWriteSeq
	for len(p.rowWriteOrder) > reportRowWritesMax {
		oldest := p.rowWriteOrder[0]
		if n := p.rowWrites[oldest]; n > p.rowWriteFloor {
			p.rowWriteFloor = n
		}
		delete(p.rowWrites, oldest)
		p.rowWriteOrder = p.rowWriteOrder[1:]
	}
}

// rowWriteLocked is the number of the last start or end of a write of the
// row at key, or the floor for a key with no number: a later write of that
// key gets a number above both. Under p.mu.
func (p *pushedReports) rowWriteLocked(key string) uint64 {
	if n, ok := p.rowWrites[key]; ok {
		return n
	}
	return p.rowWriteFloor
}

// noteNewestKeptLocked notes postedAt as the posting time of the newest
// report this process kept for the thread whose row key is thread
// (threadRowKey), unless a later one is noted. Under p.mu.
func (p *pushedReports) noteNewestKeptLocked(thread string, postedAt time.Time) {
	if p.newestKept == nil {
		p.newestKept = map[string]time.Time{}
	}
	prev, known := p.newestKept[thread]
	if known && prev.After(postedAt) {
		postedAt = prev
	}
	p.newestKept[thread] = postedAt
	if known {
		p.newestKeptOrder = moveToEnd(p.newestKeptOrder, thread)
	} else {
		p.newestKeptOrder = append(p.newestKeptOrder, thread)
	}
	for len(p.newestKeptOrder) > pushedReportsNewestKeptMax {
		delete(p.newestKept, p.newestKeptOrder[0])
		p.newestKeptOrder = p.newestKeptOrder[1:]
	}
}

// unnoteNewestKept takes back the note of a report posted at postedAt whose
// post failed to go out (keepMemory's rollback), for the thread whose row key
// is thread: the note that stood before the keep stands again (prev, or none
// when had is false). A note that a later report has replaced since stays.
func (p *pushedReports) unnoteNewestKept(thread string, postedAt, prev time.Time, had bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if noted, ok := p.newestKept[thread]; !ok || !noted.Equal(postedAt) {
		return
	}
	if had {
		p.newestKept[thread] = prev
		return
	}
	delete(p.newestKept, thread)
	p.newestKeptOrder = slices.DeleteFunc(p.newestKeptOrder, func(c string) bool { return c == thread })
}

// unkeepMemory removes the report numbered seq from conversation's in-memory
// cache after a post that pre-recorded it failed to go out, restoring evicted
// when the append shifted the oldest report off at the per-conversation cap.
func (p *pushedReports) unkeepMemory(conversation string, seq uint64, evicted *pushedReport) {
	p.mu.Lock()
	defer p.mu.Unlock()
	posts := p.byConversation[conversation]
	idx := -1
	for i := len(posts) - 1; i >= 0; i-- {
		if posts[i].seq == seq {
			idx = i
			break
		}
	}
	if idx < 0 {
		return
	}
	p.bytes -= len(posts[idx].text)
	posts = slices.Delete(posts, idx, idx+1)
	if evicted != nil && len(posts) < pushedReportsPerConversation && (len(posts) == 0 || evicted.seq < posts[0].seq) {
		posts = append([]pushedReport{*evicted}, posts...)
		p.bytes += len(evicted.text)
	}
	if len(posts) == 0 {
		p.forgetLocked(conversation)
		return
	}
	p.byConversation[conversation] = posts
}

// keepLocked appends a report to conversation's and forgets what the bounds
// no longer hold, returning the report's number. message is the id of the
// message the report was posted as; "" for a row read back from the bucket,
// which is kept under none. incidentSource is the incident source of the run
// that posted the report, "" for most. Under p.mu.
func (p *pushedReports) keepLocked(conversation, root, message, text, incidentSource string, postedAt time.Time) uint64 {
	if p.byConversation == nil {
		p.byConversation = map[string][]pushedReport{}
	}
	posts, known := p.byConversation[conversation]
	p.seq++
	posts = append(posts, pushedReport{root: root, message: message, text: text, incidentSource: incidentSource, seq: p.seq, postedAt: postedAt})
	p.bytes += len(text)
	if len(posts) > pushedReportsPerConversation {
		p.bytes -= len(posts[0].text)
		posts = posts[1:]
	}
	p.byConversation[conversation] = posts
	if known {
		p.order = moveToEnd(p.order, conversation)
	} else {
		p.order = append(p.order, conversation)
	}
	for len(p.order) > 1 && (len(p.order) > pushedReportsConversationsMax || p.bytes > pushedReportsBytesMax) {
		p.forgetOldest()
	}
	return p.seq
}

// forgetOldest drops the conversation least recently posted a report to.
// Under p.mu.
func (p *pushedReports) forgetOldest() {
	p.forgetLocked(p.order[0])
}

// latest is the newest report kept for conversation, whatever task it was
// on (what the next human turn that opens in a chat thread is under), and
// that report's number, for forgetThrough once that turn is on the bus.
func (p *pushedReports) latest(conversation string) (keptReport, uint64, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	posts := p.byConversation[conversation]
	if len(posts) == 0 {
		return keptReport{}, 0, false
	}
	newest := posts[len(posts)-1]
	return newest.kept(), newest.seq, true
}

// latestOrStored is latest, and when memory has nothing for conversation,
// the thread's stored row (lib.ReportAddresses with no task), unless this
// process already forgot a report posted as late (consumed). A row read
// back is kept in memory as the conversation's report, numbered like any
// other, so forgetThrough forgets it once the turn is on the bus. It is kept
// with the incident source that its row names.
func (p *pushedReports) latestOrStored(conversation string) (keptReport, uint64, bool) {
	if report, seq, ok := p.latest(conversation); ok || p.durable == nil {
		return report, seq, ok
	}
	rec, ok := p.stored(conversation, "", func(*lib.ReportRecord) bool { return true }, true)
	if !ok {
		return keptReport{}, 0, false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if posts := p.byConversation[conversation]; len(posts) > 0 {
		// A report kept while the row was read is newer: memory's stands.
		newest := posts[len(posts)-1]
		return newest.kept(), newest.seq, true
	}
	seq := p.keepLocked(conversation, rec.Root, "", rec.Text, keptSource(rec), rec.PostedAt)
	return keptReport{text: rec.Text, incidentSource: keptSource(rec)}, seq, true
}

// byMessage is the report kept for conversation that was posted as message
// (the newest, when an edit put a later report on the same message), and
// that report's number, for forgetThrough: what a click on a button of that
// message is under. An empty message names none. Memory alone is read: the
// bucket is not read for the report of a click, and a row read back is kept
// under no message.
func (p *pushedReports) byMessage(conversation, message string) (keptReport, uint64, bool) {
	if message == "" {
		return keptReport{}, 0, false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	posts := p.byConversation[conversation]
	for i := len(posts) - 1; i >= 0; i-- {
		if posts[i].message == message {
			return posts[i].kept(), posts[i].seq, true
		}
	}
	return keptReport{}, 0, false
}

// clickedStanding is where the report posted as message stands among the
// reports of conversation: what decides a click on a choice marked
// chatmsg.Choice.NewestOnly (Gateway.heldClickRefusal). It reads no report
// text and keeps no report in memory; a row that it reads from the bucket is
// cached as each row that stored reads (hits, misses).
//
// The check goes by the thread, as the stored row does, not by the
// conversation key alone. A thread can have two conversation keys with one
// stored address (lib.ReportThreadAddress: a Google Chat thread of a home
// that is a DM space is kept under the space form and clicked under the DM
// form), so the reports of memory that count are those of every
// conversation key with the address of conversation's thread, and the note
// of the newest kept report is the thread's (threadRowKey). A conversation
// with no thread address has its own reports alone and no note. The report
// that the turn of a click carries is not read here: byMessage reads it
// under the click's own key, as before this check.
//
// Memory is read first. A report kept as message is the click's: it is the
// newest when no report was kept for the thread after it, and older
// otherwise. The thread's row that a typed turn read back under another key
// of the thread is no report kept after it (latestOrStored keeps the row
// under no message, with its own posting time, until that turn is on the
// bus). A report kept after it under another key of the thread, which a
// forget of that key alone has dropped, still counts through the note of the
// newest kept report. Memory's word stands without a read of the bucket, as in
// latestOrStored, so a card whose row write failed is not called older on
// the word of an earlier row that names another message.
//
// With no report kept as message (a restart, the forget after a turn, the
// bounds), the thread's stored row decides, read whatever this process
// forgot for the thread: a row is a thread's newest report, so a row that
// names message makes the click the newest's, and a row that names another
// message makes it older. One case overrules a row that names message: this
// process kept a report for the thread that was posted after the row (one
// whose row write failed). Memory may still hold that report, and when it
// has forgotten it, the note of the newest kept report (newestKept) still
// has its time; either makes the click older. The card of that later report
// is then called older too, since the row names another message: a failed
// row write refuses a click, it starts none. No row within reportRetention,
// a row that names no message (written before the field existed, or kept
// with none), a read that failed and an empty message tie the click to no
// report.
//
// A restart loses the note with the rest of memory. After a restart, a
// later report whose row write failed is known to no store that this check
// reads, and the row alone decides.
func (p *pushedReports) clickedStanding(conversation, message string) reportStanding {
	if message == "" {
		return standingUntied
	}
	addr, threaded := lib.ReportThreadAddress(conversation)
	p.mu.Lock()
	// kept is the reports that count for the thread, by conversation key:
	// those of the click's own key, then those of each other key with the
	// thread's address. The scan reads each key in memory, which
	// pushedReportsConversationsMax bounds; an index by address would have to
	// follow each keep and each forget.
	kept := [][]pushedReport{p.byConversation[conversation]}
	if threaded {
		for key, posts := range p.byConversation {
			if key == conversation {
				continue
			}
			if other, ok := lib.ReportThreadAddress(key); ok && other == addr {
				kept = append(kept, posts)
			}
		}
	}
	// clicked is the newest report kept as message, under the index in kept
	// of its key (-1 with none), and newestKept the posting time of the
	// newest report kept at all.
	var clicked pushedReport
	under := -1
	var newestKept time.Time
	for i, posts := range kept {
		for _, post := range posts {
			if post.postedAt.After(newestKept) {
				newestKept = post.postedAt
			}
			if post.message == message && post.seq > clicked.seq {
				clicked, under = post, i
			}
		}
	}
	if under >= 0 {
		later := false
		for i, posts := range kept {
			for _, post := range posts {
				if post.seq <= clicked.seq {
					continue
				}
				// A report with no message under another key, posted no
				// later than the clicked report, is the thread's row read
				// back: a typed turn under that key keeps it with a new
				// number until the turn is on the bus (latestOrStored). It
				// is a copy of the clicked report or of an earlier one, and
				// no later report.
				if i != under && post.message == "" && !post.postedAt.After(clicked.postedAt) {
					continue
				}
				later = true
			}
		}
		// A forget drops the reports of one key alone, so memory can hold
		// the clicked report and no longer a later report of another key of
		// the thread. The note of the thread's newest kept report still has
		// the time of that report: a note later than each report in memory
		// is a later report.
		if !later && threaded && p.newestKept[addr.Key()].After(newestKept) {
			later = true
		}
		p.mu.Unlock()
		if later {
			return standingOlder
		}
		return standingNewest
	}
	// The newest report this process kept for the thread: the note, or
	// memory's newest where the note is gone (its bound) or older (a row read
	// back is kept, and not noted).
	if threaded {
		if noted := p.newestKept[addr.Key()]; noted.After(newestKept) {
			newestKept = noted
		}
	}
	p.mu.Unlock()
	if p.durable == nil {
		return standingUntied
	}
	rec, ok := p.stored(conversation, "", func(*lib.ReportRecord) bool { return true }, false)
	if !ok || rec.MessageID == "" {
		return standingUntied
	}
	if rec.MessageID != message || newestKept.After(rec.PostedAt) {
		return standingOlder
	}
	return standingNewest
}

// current is the newest report kept for a session-routed thread posted
// within reportRetention: memory's, else the thread's stored row, read
// whatever this process forgot for the thread (a thread that was on the
// platform route before may have a consumed note). Nothing is forgotten and
// nothing read back is kept in memory, so every turn reads it again; the
// bucket read is cached (hits).
func (p *pushedReports) current(conversation string) (keptReport, bool) {
	horizon := p.clock().Add(-reportRetention)
	p.mu.Lock()
	posts := p.byConversation[conversation]
	if len(posts) > 0 {
		newest := posts[len(posts)-1]
		p.mu.Unlock()
		// A newer row than memory's newest can only be another writer's,
		// which a session-routed thread doesn't have today; memory stands,
		// as it does in latestOrStored.
		if !newest.postedAt.After(horizon) {
			return keptReport{}, false
		}
		return newest.kept(), true
	}
	p.mu.Unlock()
	if p.durable == nil {
		return keptReport{}, false
	}
	rec, ok := p.stored(conversation, "", func(rec *lib.ReportRecord) bool { return rec.PostedAt.After(horizon) }, false)
	if !ok {
		return keptReport{}, false
	}
	return keptReport{text: rec.Text, incidentSource: keptSource(rec)}, true
}

// stored is the first row at lib.ReportAddresses(conversation, "", root)
// that want accepts and, when honorConsumed is set, that was posted after
// the newest report this process forgot for conversation. A row read within
// reportHitTTL, or a miss within reportMissTTL, is answered from the cache.
// A failed read is logged and read as none, and not cached. A read that was
// in flight while this process started or ended a write of the row is
// answered and not cached (rowWrites). A row posted
// more than reportRetention ago is read as none, though no prune has
// deleted it yet. A row read from the bucket, not the cache, and kept is
// logged at Info with its key, posting time and size, never its text.
func (p *pushedReports) stored(conversation, root string, want func(*lib.ReportRecord) bool, honorConsumed bool) (*lib.ReportRecord, bool) {
	addrs := lib.ReportAddresses(conversation, "", root)
	if len(addrs) == 0 {
		return nil, false
	}
	p.mu.Lock()
	through, consumed := p.consumed[conversation]
	p.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), reportRowTimeout)
	defer cancel()
	consumed = consumed && honorConsumed
	for _, addr := range addrs {
		key := addr.Key()
		fromBucket := false
		rec, cached := p.hitCached(key)
		if !cached {
			if p.missCached(key) {
				continue
			}
			// The number of the row's last write, taken before the read: the
			// answer is cached only when no write of this row started or
			// ended while the read was in flight (noteMiss, noteHit). The
			// answer of this read goes to its caller either way.
			written := p.rowWrite(key)
			var err error
			rec, err = p.durable.GetReport(ctx, addr)
			if err != nil {
				// The text is for each caller. For the check of a marked click
				// (clickedStanding) no turn runs: a click that this read was
				// to decide is refused.
				p.logger().Warn("stored pushed report not read; the turn runs on what memory holds",
					"conversation", conversation, "root", root, "key", key, "err", err)
				return nil, false
			}
			if rec == nil {
				p.noteMiss(key, written)
				continue
			}
			p.noteHit(key, rec, written)
			fromBucket = true
		}
		if !rec.PostedAt.After(p.clock().Add(-reportRetention)) || !want(rec) || (consumed && !rec.PostedAt.After(through)) {
			continue
		}
		if fromBucket {
			// The sign on the gateway that a row came from the bucket rather
			// than memory, logged once the read keeps the row; never the
			// text. For a turn's read it says that the turn's report came from
			// the bucket. The check of a marked click (clickedStanding) logs
			// it too, and no turn carries that row.
			p.logger().Info("pushed report read from the bucket",
				"conversation", conversation, "root", root, "key", key,
				"postedAt", rec.PostedAt, "bytes", len(rec.Text))
		}
		return rec, true
	}
	return nil, false
}

// missCached reports whether a read of key found no row within the last
// reportMissTTL, dropping a miss that has expired.
func (p *pushedReports) missCached(key string) bool {
	now := p.clock()
	p.mu.Lock()
	defer p.mu.Unlock()
	seen, ok := p.misses[key]
	if !ok {
		return false
	}
	if now.Sub(seen) < reportMissTTL {
		return true
	}
	p.dropMissLocked(key)
	return false
}

// rowWrite is rowWriteLocked for a caller that does not hold p.mu.
func (p *pushedReports) rowWrite(key string) uint64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.rowWriteLocked(key)
}

// noteMiss caches a read of key that found no row, unless a write of the
// row started or ended since the read took written as the row's number
// (rowWrite): such a read may have missed a row that is there now.
func (p *pushedReports) noteMiss(key string, written uint64) {
	now := p.clock()
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.rowWriteLocked(key) != written {
		return
	}
	if p.misses == nil {
		p.misses = map[string]time.Time{}
	}
	if _, known := p.misses[key]; known {
		p.missOrder = moveToEnd(p.missOrder, key)
	} else {
		p.missOrder = append(p.missOrder, key)
	}
	p.misses[key] = now
	for len(p.missOrder) > reportMissesMax {
		delete(p.misses, p.missOrder[0])
		p.missOrder = p.missOrder[1:]
	}
}

// dropMissLocked forgets a cached miss for key. Under p.mu.
func (p *pushedReports) dropMissLocked(key string) {
	if _, ok := p.misses[key]; !ok {
		return
	}
	delete(p.misses, key)
	p.missOrder = slices.DeleteFunc(p.missOrder, func(k string) bool { return k == key })
}

// hitCached is the row a read of key found within the last reportHitTTL,
// a copy, dropping a cached row that has expired.
func (p *pushedReports) hitCached(key string) (*lib.ReportRecord, bool) {
	now := p.clock()
	p.mu.Lock()
	defer p.mu.Unlock()
	hit, ok := p.hits[key]
	if !ok {
		return nil, false
	}
	if now.Sub(hit.readAt) < reportHitTTL {
		rec := hit.rec
		return &rec, true
	}
	p.dropHitLocked(key)
	return nil, false
}

// noteHit caches the row a read of key found, unless a write of the row
// started or ended since the read took written as the row's number
// (rowWrite): such a read may have found the row of before the write.
func (p *pushedReports) noteHit(key string, rec *lib.ReportRecord, written uint64) {
	now := p.clock()
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.rowWriteLocked(key) != written {
		return
	}
	if p.hits == nil {
		p.hits = map[string]reportHit{}
	}
	if _, known := p.hits[key]; known {
		p.hitOrder = moveToEnd(p.hitOrder, key)
	} else {
		p.hitOrder = append(p.hitOrder, key)
	}
	p.hits[key] = reportHit{rec: *rec, readAt: now}
	for len(p.hitOrder) > reportHitsMax {
		delete(p.hits, p.hitOrder[0])
		p.hitOrder = p.hitOrder[1:]
	}
}

// dropHitLocked forgets a cached row for key. Under p.mu.
func (p *pushedReports) dropHitLocked(key string) {
	if _, ok := p.hits[key]; !ok {
		return
	}
	delete(p.hits, key)
	p.hitOrder = slices.DeleteFunc(p.hitOrder, func(k string) bool { return k == key })
}

// noteConsumedLocked notes that this process forgot conversation's reports
// posted up to through. Under p.mu.
func (p *pushedReports) noteConsumedLocked(conversation string, through time.Time) {
	if p.consumed == nil {
		p.consumed = map[string]time.Time{}
	}
	prev, known := p.consumed[conversation]
	if known && prev.After(through) {
		through = prev
	}
	p.consumed[conversation] = through
	if known {
		p.consumedOrder = moveToEnd(p.consumedOrder, conversation)
	} else {
		p.consumedOrder = append(p.consumedOrder, conversation)
	}
	for len(p.consumedOrder) > pushedReportsConsumedMax {
		delete(p.consumed, p.consumedOrder[0])
		p.consumedOrder = p.consumedOrder[1:]
	}
}

// forgetThrough drops the reports kept for conversation up to and including
// the one numbered seq: the ones a turn read (latest, byMessage), once that
// turn is on the bus. A report kept since the read has a higher number and stays for
// the next turn, whether or not the cap evicted older reports in between.
// The newest posting time dropped is noted (consumed), so the bucket's copy
// of what was dropped is not read back.
func (p *pushedReports) forgetThrough(conversation string, seq uint64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	// Reports are kept in order of number (appended in order, evicted from
	// the front), so the first one numbered past seq starts what stays.
	posts := p.byConversation[conversation]
	first := len(posts)
	for i, post := range posts {
		if post.seq > seq {
			first = i
			break
		}
	}
	if first > 0 {
		through := posts[0].postedAt
		for _, post := range posts[:first] {
			if post.postedAt.After(through) {
				through = post.postedAt
			}
		}
		p.noteConsumedLocked(conversation, through)
	}
	if first == len(posts) {
		p.forgetLocked(conversation)
		return
	}
	for _, post := range posts[:first] {
		p.bytes -= len(post.text)
	}
	p.byConversation[conversation] = posts[first:]
}

// forget drops every report kept for conversation: a chat thread's, once a
// message was steered into the thread's running task. Every report posted
// so far is noted as forgotten (consumed), the ones only the bucket holds
// too.
func (p *pushedReports) forget(conversation string) {
	now := p.clock()
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, post := range p.byConversation[conversation] {
		if post.postedAt.After(now) {
			now = post.postedAt
		}
	}
	p.noteConsumedLocked(conversation, now)
	p.forgetLocked(conversation)
}

// forgetLocked drops conversation's reports from memory. Under p.mu.
func (p *pushedReports) forgetLocked(conversation string) {
	for _, post := range p.byConversation[conversation] {
		p.bytes -= len(post.text)
	}
	delete(p.byConversation, conversation)
	p.order = slices.DeleteFunc(p.order, func(c string) bool { return c == conversation })
}

// byRoot is the text of the newest report kept for conversation on root's
// behalf (keptByRoot).
func (p *pushedReports) byRoot(conversation, root string) (string, bool) {
	report, ok := p.keptByRoot(conversation, root)
	return report.text, ok
}

// keptByRoot is the newest report kept for conversation on root's behalf,
// with the source it was kept with, read in the same step as its text.
func (p *pushedReports) keptByRoot(conversation, root string) (keptReport, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	posts := p.byConversation[conversation]
	for i := len(posts) - 1; i >= 0; i-- {
		if posts[i].root == root {
			return posts[i].kept(), true
		}
	}
	return keptReport{}, false
}

// byRootOrStored is the text of keptByRootOrStored's report.
func (p *pushedReports) byRootOrStored(conversation, root string) (string, bool) {
	report, ok := p.keptByRootOrStored(conversation, root)
	return report.text, ok
}

// keptByRootOrStored is keptByRoot, and when memory has nothing on root, the first
// stored row on root at lib.ReportAddresses(conversation, "", root): the
// console row (conversation, conversation#root), then the thread's own row
// when conversation is a thread and its newest report was on root. Nothing
// is kept in memory from the read; a console reply may name the same root
// again, and reads it again. The report is read with the source it was
// kept with, as latestOrStored reads a thread's.
func (p *pushedReports) keptByRootOrStored(conversation, root string) (keptReport, bool) {
	if report, ok := p.keptByRoot(conversation, root); ok || p.durable == nil {
		return report, ok
	}
	rec, ok := p.stored(conversation, root, func(rec *lib.ReportRecord) bool { return rec.Root == root }, true)
	if !ok {
		return keptReport{}, false
	}
	return keptReport{text: rec.Text, incidentSource: keptSource(rec)}, true
}

// relayedReport is the kept report a human turn on rec's conversation is
// under, when there is one. A turn that names a task (replyTo: the console
// and MCP doors, and the inject door, also for its click on a planted
// report) is under the report on that task, read as the root of its
// chain (observedAs), which is what a console report is kept under. A turn
// in a chat thread names no task: it is under the newest report kept for
// the thread's key, and the number returned is that report's, through
// which the caller forgets the thread's reports once the turn is on the bus
// (forgetThrough), so the turn after it is not under a report it was not
// about while one kept during the publish stays. A turn naming no task
// anywhere else (a console turn with no reply, a whole-space or DM key)
// carries none; the number is 0 for every turn but a thread's. Memory is
// read first, and the bucket for what it lacks (latestOrStored,
// byRootOrStored): by the chain's root for a turn naming a task, the root a
// console report is stored under.
//
// A click in a chat thread (click, with clicked the id of the message it
// was made on) is under the report kept as that message and no other, so
// that the letter of its reply ("apply Option B") is read against the
// report of the clicked message. Memory alone is read for it (byMessage):
// the bucket is not read for the report of a click, on either route (a
// click on a choice marked chatmsg.Choice.NewestOnly is first held to the
// thread's newest report, which can read the thread's row: routeTurn,
// clickedStanding). The number returned is the clicked report's, so the forget
// once the click is on the bus drops that report and the older ones, and a
// newer one stays; on the session-pod route the number is 0, as for every
// turn there. With no report kept as that message (an alert's triage, which
// the route does not keep; one forgotten, or lost to a restart) the click
// carries none, the thread's kept reports stay for the next typed turn, and
// on the platform route the executor's own lookup reads the report stored
// for the thread: the alert's triage, in an alert's thread (a session pod
// has no lookup). An incident option's click that finds a task running
// opens no turn: it is refused (routeTurn). So is one whose turn would run
// on a session pod with no report kept as its message
// (unreportedOptionClick): that turn would carry the option reply alone.
//
// A report goes out with the source that it was kept with, read in the
// same step as its text, from memory or from the stored row: the alert
// runs' own for the post of an alert route's run
// (lib.PushedReport.IncidentSource), and the card relay's for a kanban
// card's report, in a chat thread or on a console task
// (lib.PushedReport.CardSource, keptReport.pushed). A console report has no
// incident source: the post of a run is kept under a thread's key with no
// root. A plant has none,
// unless the plant route marked it as the post of an alert route's run
// (plantReportRequest.AlertRun): it then goes out with the alert runs'
// source. A durable plant (plantReportRequest.Durable) goes out with the
// source it was planted with (plantReportRequest.Source), from memory to a
// turn naming its root and from its stored row to a turn that opens in its
// inject thread.
//
// A thread on the session-pod route (rec.SessionRouted) is under its newest
// report within reportRetention on every typed turn (current), and the
// number is 0, so the turn forgets nothing: the pod frames a report once
// per context.
func (g *Gateway) relayedReport(rec *SessionRecord, replyTo string, click bool, clicked string) (lib.PushedReport, uint64, bool) {
	if replyTo == "" {
		if !lib.ThreadKeyedConversation(rec.Key) {
			return lib.PushedReport{}, 0, false
		}
		if click {
			report, seq, ok := g.reports.byMessage(rec.Key, clicked)
			if rec.SessionRouted {
				seq = 0
			}
			return report.pushed(""), seq, ok
		}
		if rec.SessionRouted {
			report, ok := g.reports.current(rec.Key)
			return report.pushed(""), 0, ok
		}
		report, seq, ok := g.reports.latestOrStored(rec.Key)
		return report.pushed(""), seq, ok
	}
	root, _ := rec.observedAs(replyTo)
	// A planted root is read from the plant route's own cache alone, so a
	// report the notify route kept under a planted-shaped root is never
	// attached as one. That cache stays in memory. A plant the route was
	// asked to make durable is also stored, but at its inject thread's
	// address alone (storePlanted), which a turn naming no root reads; a
	// turn naming its root reads it here, never from the store.
	if strings.HasPrefix(root, plantRootPrefix) {
		report, ok := g.planted.keptByRoot(rec.Key, root)
		return report.pushed(root), 0, ok
	}
	report, ok := g.reports.keptByRootOrStored(rec.Key, root)
	return report.pushed(root), 0, ok
}

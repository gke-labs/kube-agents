package mcp

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The frames a console conversation is posted that are not about the turn
// being sent: a card's reports (kind "notify", a2a/gateway/notify.go), which
// can come minutes after the turn that filed the card ended. The gateway
// publishes them whether or not anyone listens, so this server listens to
// every conversation it knows and keeps them, per conversation and bounded,
// for send_message to gather and poll_events to read. A delegation chain's
// terminal result (kind "result", under the chain's root task) is posted
// there too, and kept, within bounds of its own, for poll_events: a streamed
// turn that settles before its delegated chain answers (a child queued at
// the dispatcher) points its caller there for the answer. The gateway posts
// a result at the end of every console turn, not only a delegated chain's,
// so a result is kept only for a root whose answer this server has not
// returned: once a turn hands its answer back (MarkAnswered), any result
// kept for its root is removed and a later one is not kept. Results of
// pending settles, and of non-streamed waits that ran out, stay, and
// ordinary turns neither repeat their answers on poll_events nor push a
// pending answer out of the cap. Live only: a frame published before the
// server heard of the conversation, or before a restart, is lost.
const (
	frameKindNotify = "notify"
	frameKindResult = "result"
	// frameKindRefused and frameKindNotice end a turn that gets no result
	// frame (gateway #9982): a refusal's notice, and the end of a turn the
	// gateway handled without a task, which carries no text. Either one's
	// text is a notice about the turn (noticeText).
	frameKindRefused = "refused"
	frameKindNotice  = "notice"

	// maxEventsPerConversation and maxEventBytesPerConversation bound one
	// conversation's buffer; past either the oldest frames are dropped, and
	// counted.
	maxEventsPerConversation     = 256
	maxEventBytesPerConversation = 1 << 20
	// maxEventTextRunes caps one frame's text before it is kept: the gateway
	// caps what it sends, but the buffer does not take its word for it.
	maxEventTextRunes = 16 * 1024
	// maxResultsPerConversation bounds the chain results one conversation
	// keeps; past it the oldest result goes, and is counted. Results also
	// count toward the conversation's frame and byte bounds above.
	maxResultsPerConversation = 8
	// resultRetention is how long a chain result is kept after it was
	// heard; an older one is no longer returned, and is removed uncounted.
	resultRetention = eventRetention
	// maxAnsweredRoots bounds the roots whose answer was returned
	// (MarkAnswered), across every conversation; past it the oldest mark
	// goes. answeredRetention is how long a mark is kept: as long as a
	// result would be.
	maxAnsweredRoots  = 4096
	answeredRetention = resultRetention
	// maxEventIDBytes bounds a frame's message id, and maxEventStateBytes its
	// state; a frame whose id is past it is refused, a state past it unset.
	maxEventIDBytes    = 256
	maxEventStateBytes = 32
	// eventRetention is how long a conversation no name holds keeps its
	// listener and buffer after it was last used or last posted to.
	eventRetention = time.Hour
	// maxEventConversations bounds the conversations listened to, one
	// subscription each: as many as the alias table holds.
	maxEventConversations = maxConversations

	textShortened = "\n…(shortened)"
)

// maxEventBytesTotal bounds every conversation's buffers together: past it
// the oldest frames across all of them, by cursor, are dropped, and counted
// in their conversation's log. The per-conversation bounds alone would let
// every listener fill its own. A variable so tests can make it small.
var maxEventBytesTotal = 32 << 20

// coreSubscriber is what Events subscribes through: lib.Client's core
// subscriptions, which survive a connection rebuild and run their handler on
// their own goroutine, so a listener is always drained.
type coreSubscriber interface {
	SubscribeCore(subject string, handler nats.MsgHandler) (lib.Subscription, error)
}

// EventFrame is one buffered frame, under the cursor it was last written at.
type EventFrame struct {
	ConsoleOutFrame
	Cursor uint64
	// Edited is a frame that an edit wrote: it replaced the frame first
	// heard, or it came for one this server never heard.
	Edited bool
	// heard is when a chain result was kept, which resultRetention counts
	// from; unset on a report, which does not expire.
	heard time.Time
}

// EventPage is a conversation's buffered frames newer than a cursor.
type EventPage struct {
	Frames []EventFrame
	// Cursor is the latest cursor across every conversation; reading since
	// it returns only what comes after.
	Cursor uint64
	// Dropped counts the conversation's frames dropped for a bound, and
	// DroppedNewest is the newest cursor among them: a reader whose since
	// is below it missed one.
	Dropped       uint64
	DroppedNewest uint64
	Rejected      uint64
	// ResultsDropped counts the conversation's chain results dropped for
	// maxResultsPerConversation, and ResultsDroppedNewest is the newest
	// cursor among them.
	ResultsDropped       uint64
	ResultsDroppedNewest uint64
}

// Events holds every known conversation's listener and buffer. Its cursor is
// one count across all of them, so a cursor read on a conversation stays
// meaningful when that conversation's listener goes and comes back.
type Events struct {
	client coreSubscriber
	mu     sync.Mutex
	logs   map[string]*eventLog
	cursor uint64
	// bytes is what every log's frames hold together.
	bytes int
	// now is the clock retention is measured by; tests set it.
	now func() time.Time
	// answered holds the roots whose answer a turn returned, by task id
	// (task ids are unique across conversations), and when.
	answered map[string]time.Time
	// statusSeq orders status-line writes and plain notices across every
	// log, apart from cursor, which counts the page's frames alone.
	statusSeq uint64
	// statusBytes is what every log's lines and notices hold together.
	statusBytes int
}

// eventLog is one conversation's listener and buffer. frames is in arrival
// order: an edit keeps its frame's place and takes a new cursor.
type eventLog struct {
	token string
	sub   lib.Subscription
	// ready is closed once the subscription is live, or failed with err.
	ready chan struct{}
	err   error
	// named is a conversation the alias table holds, which keeps its
	// listener whatever its age.
	named bool
	// pins counts the turns gathering from this log; a pinned log is never
	// swept, unnamed away or evicted.
	pins           int
	frames         []EventFrame
	bytes          int
	dropped        uint64
	droppedNewest  uint64
	rejected       uint64
	resultsDropped uint64
	// resultsDroppedNewest is the newest cursor among resultsDropped.
	resultsDroppedNewest uint64
	// active is the last use or the last frame, which retention counts from.
	active time.Time
	// changed is closed, and replaced, on every frame kept.
	changed chan struct{}
	// lines are the conversation's task status lines, as the gateway last
	// wrote each (statusLine); notices are its plain notices, the latest
	// maxLateNotices (lateNotice). Neither is a frame of the page: they are
	// read by task (taskStatus), and go with the log.
	lines   []statusLine
	notices []lateNotice
	// statusBytes is what lines and notices hold (statusSize).
	statusBytes int
}

// maxChildLineDepth bounds how far below a turn's task descendants walks: a
// child is depth 1, its child depth 2. The gateway's own delegation depth
// defaults to 3; this leaves room for an install that raises it, and the
// conversation's line cap bounds the walk besides.
const maxChildLineDepth = 8

// The bounds on what a conversation keeps of its status lines and notices
// (#9081): a line or notice past maxStatusTextRunes is cut, and past the
// count the least recently written notice goes, and for lines the order
// keepLineLocked gives (a line moved past waiting, then a delegated child's,
// then any; among child lines, one that another names as its parent, and
// the children of a kept child line, are passed over while another child's
// line can go). Across every conversation they hold at most
// maxStatusBytesTotal; past it lines and notices across every log go to
// make room, in the count bound's order (makeStatusRoomLocked), so one
// conversation's lines never keep another's out (#9386).
const (
	maxStatusLines     = 32
	maxLateNotices     = 16
	maxStatusTextRunes = 512
)

// taskIDPrefix opens every task id (lib.NewTaskID): a notice without it names
// no task.
const taskIDPrefix = "task-"

// maxStatusBytesTotal is a var so a test can lower it.
var maxStatusBytesTotal = 4 << 20

// statusLine is one task's status line in a conversation: the gateway's
// profile-task line, learned from its first frame (a notice naming the task
// and its addressee, the shape only the gateway's status-line post has, as
// noticedTask reads it) and then rewritten by each edit of that message id.
// edited is a line an edit has rewritten since; seq orders writes across the
// log (Events.statusSeq).
type statusLine struct {
	messageID, taskID, addressee, text string
	edited                             bool
	// child is a line whose first frame named no turn (no InReplyTo): a
	// delegated child's (#9238). A full log drops a child's line before a
	// turn's own, once the log holds no line an edit moved past waiting.
	child bool
	// parent is the task a child's first frame names as the one that
	// delegated it (ParentTaskID, #9395), "" when it names none: a turn's
	// own line, or a line from a gateway that predates the field.
	parent string
	seq    uint64
}

// lateNotice is one plain notice heard on the conversation, with its seq.
type lateNotice struct {
	text string
	seq  uint64
}

// NewEvents returns an empty set of listeners on client.
func NewEvents(client coreSubscriber) *Events {
	return &Events{client: client, logs: map[string]*eventLog{}, now: time.Now, answered: map[string]time.Time{}}
}

// MarkAnswered records that a turn returned root's answer to its client:
// any result kept for root is removed, uncounted, and a result for it heard
// later is not kept. The marks are bounded (maxAnsweredRoots, the oldest
// going) and expire after answeredRetention.
func (e *Events) MarkAnswered(root string) {
	if e == nil || !lib.ValidSubjectToken(root) {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	now := e.now()
	for id, at := range e.answered {
		if now.Sub(at) > answeredRetention {
			delete(e.answered, id)
		}
	}
	if _, ok := e.answered[root]; !ok && len(e.answered) >= maxAnsweredRoots {
		oldest := ""
		for id, at := range e.answered {
			if oldest == "" || at.Before(e.answered[oldest]) {
				oldest = id
			}
		}
		delete(e.answered, oldest)
	}
	e.answered[root] = now
	for _, l := range e.logs {
		for i := 0; i < len(l.frames); {
			if b := l.frames[i]; b.Kind == frameKindResult && b.TaskID == root {
				e.bytes -= l.remove(i)
				continue
			}
			i++
		}
	}
}

// answeredLocked reports whether root's answer was returned within
// answeredRetention.
func (e *Events) answeredLocked(root string) bool {
	at, ok := e.answered[root]
	return ok && e.now().Sub(at) <= answeredRetention
}

// Watch listens to the conversation's frames, if it does not already, and
// marks it used; named says the alias table holds it. It reports whether the
// server was already listening. Once it returns, every frame published after
// is heard.
func (e *Events) Watch(token string, named bool) (bool, error) {
	heard, _, err := e.watch(token, named, false)
	return heard, err
}

// Pin is Watch for a turn that gathers from the conversation: until unpin is
// called, its listener and buffer stay, whatever drops its name or fills the
// set of listeners.
func (e *Events) Pin(token string) (unpin func(), err error) {
	_, unpin, err = e.watch(token, false, true)
	return unpin, err
}

func (e *Events) watch(token string, named, pin bool) (bool, func(), error) {
	if e == nil {
		return false, func() {}, nil
	}
	if !lib.ValidSubjectToken(token) {
		return false, nil, fmt.Errorf("%q is not a conversation token", token)
	}
	e.mu.Lock()
	if l, ok := e.logs[token]; ok {
		l.named = l.named || named
		l.active = e.now()
		unpin := e.pinLocked(l, pin)
		e.mu.Unlock()
		<-l.ready
		if l.err != nil {
			unpin()
		}
		return true, unpin, l.err
	}
	stale, err := e.sweepLocked()
	if err != nil {
		e.mu.Unlock()
		stopAll(stale)
		return false, nil, err
	}
	l := &eventLog{token: token, ready: make(chan struct{}), named: named, active: e.now(), changed: make(chan struct{})}
	unpin := e.pinLocked(l, pin)
	e.logs[token] = l
	e.mu.Unlock()
	stopAll(stale)

	// Subscribed outside the lock: the subscribe waits on the server, and
	// every listener's handler takes the lock.
	sub, err := e.client.SubscribeCore(fmt.Sprintf(consoleOutSubject, token), func(m *nats.Msg) { e.receive(l, m.Data) })
	e.mu.Lock()
	current := e.logs[token] == l
	switch {
	case err != nil:
		l.err = err
		if current {
			e.removeLocked(l)
		}
	case !current:
		// Dropped while it subscribed: its frames would go nowhere.
		l.err = fmt.Errorf("the listener for conversation %s was dropped while it subscribed; try again", token)
	default:
		l.sub = sub
	}
	err = l.err
	close(l.ready)
	e.mu.Unlock()
	if sub != nil && !current {
		sub.Stop()
	}
	if err != nil {
		return false, nil, err
	}
	return false, unpin, nil
}

// pinLocked pins l when pin is set, and returns what unpins it, once.
func (e *Events) pinLocked(l *eventLog, pin bool) func() {
	if !pin {
		return func() {}
	}
	l.pins++
	var once sync.Once
	return func() {
		once.Do(func() {
			e.mu.Lock()
			l.pins--
			l.active = e.now()
			e.mu.Unlock()
		})
	}
}

// Unname records that the alias table no longer holds the conversation. Its
// listener goes now if nothing is buffered and no turn is gathering from it,
// else once retention passes.
func (e *Events) Unname(token string) {
	if e == nil || token == "" {
		return
	}
	e.mu.Lock()
	l, ok := e.logs[token]
	var stale []lib.Subscription
	if ok {
		l.named = false
		l.active = e.now()
		if len(l.frames) == 0 && l.pins == 0 {
			stale = e.removeLocked(l)
		}
	}
	e.mu.Unlock()
	stopAll(stale)
}

// sweepLocked drops the listeners retention has passed, then, while the set
// is full, the least recently active, one no name holds first, so that one
// more fits. A pinned listener is never dropped; a full set of them is an
// error. It returns the subscriptions to stop once the lock is released.
func (e *Events) sweepLocked() ([]lib.Subscription, error) {
	var stale []lib.Subscription
	now := e.now()
	for _, l := range e.logs {
		if !l.named && l.pins == 0 && now.Sub(l.active) > eventRetention {
			stale = append(stale, e.removeLocked(l)...)
		}
	}
	for len(e.logs) >= maxEventConversations {
		var oldest *eventLog
		for _, l := range e.logs {
			if l.pins > 0 {
				continue
			}
			if oldest == nil || (oldest.named && !l.named) ||
				(oldest.named == l.named && l.active.Before(oldest.active)) {
				oldest = l
			}
		}
		if oldest == nil {
			return stale, fmt.Errorf("all %d conversation listeners are in use by running turns; try again when one ends", len(e.logs))
		}
		stale = append(stale, e.removeLocked(oldest)...)
	}
	return stale, nil
}

// removeLocked drops l and its frames. A listener still subscribing is
// stopped by Watch.
func (e *Events) removeLocked(l *eventLog) []lib.Subscription {
	delete(e.logs, l.token)
	e.bytes -= l.bytes
	e.statusBytes -= l.statusBytes
	// A poll waiting on this log wakes and reads afresh, rather than waiting
	// out its wait on a log no longer listened to.
	close(l.changed)
	l.changed = make(chan struct{})
	if l.sub == nil {
		return nil
	}
	sub := l.sub
	l.sub = nil
	return []lib.Subscription{sub}
}

func stopAll(subs []lib.Subscription) {
	for _, s := range subs {
		s.Stop()
	}
}

// receive keeps one frame heard for l, if it is a report or a chain's result.
func (e *Events) receive(l *eventLog, data []byte) {
	f, keep, valid := parseEventFrame(data)
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.logs[l.token] != l {
		return
	}
	switch {
	case !valid:
		l.rejected++
	case keep:
		e.addLocked(l, f)
		l.active = e.now()
	case f.Kind == "":
		e.noteNoticeLocked(l, f)
	}
}

// noteNoticeLocked keeps what a notice about a turn says for its task
// (#9081). Every frame here came on the conversation's own .out subject,
// which only the gateway publishes to. A status line is learned only from
// its first frame: a notice naming a task and its addressee, as the
// gateway's console adapter posts a profile task's line. After that, an edit
// of that message id rewrites it. An edit of a message id no line was
// learned from is ignored, so no other frame can write a task's line, and a
// repeat of a line's first frame changes nothing. Any other plain notice is
// kept as heard, for a reader that asks by task id (taskStatus).
func (e *Events) noteNoticeLocked(l *eventLog, f ConsoleOutFrame) {
	text := capRunes(strings.ToValidUTF8(f.Text, "\uFFFD"), maxStatusTextRunes)
	if f.MessageID == "" || len(f.MessageID) > maxEventIDBytes || !utf8.ValidString(f.MessageID) {
		return
	}
	at := slices.IndexFunc(l.lines, func(sl statusLine) bool { return sl.messageID == f.MessageID })
	switch {
	case f.Edit && at >= 0:
		// Rewritten, and moved last: the least recently written line is the
		// one a full log drops. A rewrite alone past the total is not kept, and the
		// line keeps its last text, so its later edits still find it. A
		// rewrite that fits makes room as a new line does (keepLineLocked).
		sl := l.lines[at]
		if statusSize(sl)-len(sl.text)+len(text) > maxStatusBytesTotal {
			return
		}
		e.dropLineLocked(l, at)
		e.statusSeq++
		sl.text, sl.edited, sl.seq = text, true, e.statusSeq
		e.keepLineLocked(l, sl)
	case f.Edit, at >= 0:
	case lib.ValidSubjectToken(f.TaskID) && lib.ValidSubjectToken(f.Addressee):
		e.statusSeq++
		parent := ""
		if f.InReplyTo == "" && lib.ValidSubjectToken(f.ParentTaskID) {
			parent = f.ParentTaskID
		}
		e.keepLineLocked(l, statusLine{messageID: f.MessageID, taskID: f.TaskID, addressee: f.Addressee, text: text,
			child: f.InReplyTo == "", parent: parent, seq: e.statusSeq})
	case !strings.Contains(text, taskIDPrefix):
		// A notice that names no task can't be read by task id
		// (taskStatus), so it isn't kept: a turn's "⏳ submitted…" and the
		// like would only push out the ones that do.
	default:
		n := lateNotice{text: text}
		if len(n.text) > maxStatusBytesTotal {
			return
		}
		e.statusSeq++
		n.seq = e.statusSeq
		l.notices = append(l.notices, n)
		l.statusBytes += len(n.text)
		e.statusBytes += len(n.text)
		for len(l.notices) > maxLateNotices {
			e.dropNoticeLocked(l, 0)
		}
		e.makeStatusRoomLocked()
	}
}

// keepLineLocked appends sl to l's lines, within the bounds: past
// maxStatusLines one line other than sl goes, the least recently written of
// the first kind present: a line an edit moved past waiting that isn't a
// child's line some kept line names as its parent; a child's line no kept
// line names as its parent, whose own parent isn't a kept child's line; a
// child's line no kept line names as its parent; any child's line; any
// line. Past maxStatusBytesTotal after that, older writes go to make room
// (makeStatusRoomLocked); sl alone past it isn't kept.
func (e *Events) keepLineLocked(l *eventLog, sl statusLine) {
	size := statusSize(sl)
	if size > maxStatusBytesTotal {
		return
	}
	l.lines = append(l.lines, sl)
	l.statusBytes += size
	e.statusBytes += size
	for len(l.lines) > maxStatusLines {
		// What a step or a get shows of a line is its waiting text, so the
		// least recently written line an edit has moved past waiting
		// (working or done) goes first, unless it's a child's line another
		// kept line names as its parent. Then the least recently written
		// child's line no kept line names as its parent, so delegated
		// children's lines never push out a turn's own, first among those
		// whose parent isn't a kept child's line; then any child's line;
		// then the least recently written line. sl itself, the
		// last, is never the one: a new line in a full log would otherwise
		// go as it arrives. A line no edit has rewritten yet isn't settled:
		// its waiting edit may be coming, and an edit to a dropped line is
		// ignored.
		older := l.lines[:len(l.lines)-1]
		// A child's line that another kept line names as its parent (a
		// working child that delegated, #9395) is passed over while another
		// candidate of the same kind remains: dropping it would leave its
		// child's line orphaned, out of the turn's walk. A turn's own line
		// isn't: the walk starts from the turn's task id, not its line, and a
		// working line is never shown (#9762).
		isParent := func(sl statusLine) bool {
			return sl.child && slices.ContainsFunc(l.lines, func(c statusLine) bool { return c.parent == sl.taskID })
		}
		// Every child's parent line is passed over above, kept for its child,
		// so that child is passed over too while another child's line can go:
		// dropping it would keep the parent for nothing (#9771).
		underKeptParent := func(sl statusLine) bool {
			return sl.parent != "" && slices.ContainsFunc(l.lines, func(p statusLine) bool { return p.child && p.taskID == sl.parent })
		}
		at := slices.IndexFunc(older, func(sl statusLine) bool { return sl.edited && !waitingLine(sl.text) && !isParent(sl) })
		if at < 0 {
			at = slices.IndexFunc(older, func(sl statusLine) bool { return sl.child && !isParent(sl) && !underKeptParent(sl) })
		}
		if at < 0 {
			at = slices.IndexFunc(older, func(sl statusLine) bool { return sl.child && !isParent(sl) })
		}
		if at < 0 {
			at = slices.IndexFunc(older, func(sl statusLine) bool { return sl.child })
		}
		if at < 0 {
			at = 0
		}
		e.dropLineLocked(l, at)
	}
	e.makeStatusRoomLocked()
}

// Who the total takes first (makeStatusRoomLocked), in the count bound's
// order: a line an edit moved past waiting, then any line or notice, then any
// line at all; a child's line another kept line in its log names as its
// parent is passed over in the first two.
const (
	evictSettled = iota
	evictAny
	evictParents
)

// makeStatusRoomLocked drops lines and notices across every log until the
// status bytes are within maxStatusBytesTotal, the least recently written of
// the first kind present (evictSettled, evictAny, evictParents), so one
// conversation's lines never keep another's out. Like the count bound it
// takes a settled line before a waiting one, whose edits may be coming, and
// passes over a parent child's line (#9395), which would leave its child out
// of the turn's walk. It runs after a log's own count bound, so a log at its
// cap frees its own entry first. The newest write never goes, as sl never
// does in the count bound: each caller refuses a write past the total alone.
func (e *Events) makeStatusRoomLocked() {
	for e.statusBytes > maxStatusBytesTotal {
		if !e.dropOldestStatusLocked(evictSettled) && !e.dropOldestStatusLocked(evictAny) &&
			!e.dropOldestStatusLocked(evictParents) {
			// Nothing left to drop: the count is off, so don't loop on it.
			return
		}
	}
}

// dropOldestStatusLocked drops the lowest statusSeq line or notice of kind
// across every log and reports whether it dropped one.
func (e *Events) dropOldestStatusLocked(kind int) bool {
	var oldest *eventLog
	lineAt, noticeAt := -1, -1
	var low uint64
	for _, l := range e.logs {
		for i, sl := range l.lines {
			if sl.seq == e.statusSeq || (oldest != nil && sl.seq >= low) {
				continue
			}
			if kind == evictSettled && (!sl.edited || waitingLine(sl.text)) {
				continue
			}
			if kind != evictParents && sl.child && slices.ContainsFunc(l.lines, func(c statusLine) bool { return c.parent == sl.taskID }) {
				continue
			}
			oldest, lineAt, noticeAt, low = l, i, -1, sl.seq
		}
		if kind == evictSettled {
			continue
		}
		for i, n := range l.notices {
			if n.seq != e.statusSeq && (oldest == nil || n.seq < low) {
				oldest, lineAt, noticeAt, low = l, -1, i, n.seq
			}
		}
	}
	switch {
	case lineAt >= 0:
		e.dropLineLocked(oldest, lineAt)
	case noticeAt >= 0:
		e.dropNoticeLocked(oldest, noticeAt)
	default:
		return false
	}
	return true
}

// dropNoticeLocked removes l's notice at i.
func (e *Events) dropNoticeLocked(l *eventLog, i int) {
	size := len(l.notices[i].text)
	l.statusBytes -= size
	e.statusBytes -= size
	l.notices = slices.Delete(l.notices, i, i+1)
}

// dropLineLocked removes l's line at i.
func (e *Events) dropLineLocked(l *eventLog, i int) {
	size := statusSize(l.lines[i])
	l.statusBytes -= size
	e.statusBytes -= size
	l.lines = slices.Delete(l.lines, i, i+1)
}

// statusSize is what a status line holds.
func statusSize(sl statusLine) int {
	return len(sl.messageID) + len(sl.taskID) + len(sl.addressee) + len(sl.text) + len(sl.parent)
}

// taskStatusAnywhere is taskStatus from whichever log holds taskID's status
// line: a task id is unique across conversations, and a caller reading a task
// by id may not know its conversation. Only a log with a line for the task
// answers, so another conversation's notices never come with it.
func (e *Events) taskStatusAnywhere(taskID string) (line string, lineSeq uint64, notices []lateNotice) {
	token := e.lineToken(taskID)
	if token == "" {
		return "", 0, nil
	}
	return e.taskStatus(token, taskID)
}

// StatusCursor is the newest status-line or notice write's seq
// (statusSeq): a write after it has a higher seq.
func (e *Events) StatusCursor() uint64 {
	if e == nil {
		return 0
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.statusSeq
}

// childLine is one delegated task found below a turn's task: its id, the
// profile it runs on, and how far below the root it is.
type childLine struct {
	taskID, addressee string
	depth             int
}

// descendants are the tasks conversation token's log knows to be delegated
// below roots (a turn's task and the tasks it follows), nearest first, each
// from a line whose first frame named its parent (ParentTaskID, #9395): the
// roots' children, then theirs, to maxChildLineDepth. Only lines in the same
// conversation are walked, and only from the roots down, so another turn's
// children never appear. A task seen once, a root included, isn't walked
// again, so a cycle in what frames claimed ends the walk.
func (e *Events) descendants(token string, roots ...string) []childLine {
	if e == nil {
		return nil
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	l := e.logs[token]
	if l == nil {
		return nil
	}
	var out []childLine
	seen := map[string]bool{}
	var frontier []string
	for _, r := range roots {
		if r != "" && !seen[r] {
			seen[r] = true
			frontier = append(frontier, r)
		}
	}
	for depth := 1; depth <= maxChildLineDepth && len(frontier) > 0; depth++ {
		var next []string
		for _, parent := range frontier {
			for _, sl := range l.lines {
				if sl.parent != parent || seen[sl.taskID] {
					continue
				}
				seen[sl.taskID] = true
				out = append(out, childLine{taskID: sl.taskID, addressee: sl.addressee, depth: depth})
				next = append(next, sl.taskID)
			}
		}
		frontier = next
	}
	return out
}

// lineToken is the conversation whose log holds taskID's status line, or ""
// when no log does.
func (e *Events) lineToken(taskID string) string {
	if taskID == "" {
		return ""
	}
	return e.findToken(func(sl statusLine) bool { return sl.taskID == taskID })
}

// treeToken is the conversation a walk below taskID reads: the one holding
// taskID's own line, or, for a task with none (a turn to the session or
// platform agent posts no line that names its task), the one holding a line
// that names taskID as its parent.
func (e *Events) treeToken(taskID string) string {
	if taskID == "" {
		return ""
	}
	if t := e.lineToken(taskID); t != "" {
		return t
	}
	return e.findToken(func(sl statusLine) bool { return sl.parent == taskID })
}

// findToken is the conversation whose log holds a line match accepts, or ""
// when none does.
func (e *Events) findToken(match func(statusLine) bool) string {
	if e == nil {
		return ""
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	for t, l := range e.logs {
		if slices.ContainsFunc(l.lines, match) {
			return t
		}
	}
	return ""
}

// taskStatus is what conversation token's log holds for taskID: its status
// line as an edit last wrote it ("" when no edit has rewritten it, or no
// line is known), that write's seq, and the plain notices whose text names
// the task, oldest first. A conversation with no log holds nothing.
func (e *Events) taskStatus(token, taskID string) (line string, lineSeq uint64, notices []lateNotice) {
	if e == nil || taskID == "" {
		return "", 0, nil
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	l := e.logs[token]
	if l == nil {
		return "", 0, nil
	}
	for _, sl := range l.lines {
		if sl.taskID == taskID && sl.edited {
			line, lineSeq = sl.text, sl.seq
		}
	}
	for _, n := range l.notices {
		if strings.Contains(n.text, taskID) {
			notices = append(notices, n)
		}
	}
	return line, lineSeq, notices
}

// parseEventFrame reads a frame off .out. keep is a report or a chain's
// result, shaped to be kept: text capped and valid UTF-8, ids that are not a
// task id's shape unset. valid is false for a frame no gateway sends: not
// JSON, a report without a usable message id, or a result whose task id is
// not a task id. A notice about a turn is valid and not kept.
func parseEventFrame(data []byte) (f ConsoleOutFrame, keep, valid bool) {
	if json.Unmarshal(data, &f) != nil {
		return f, false, false
	}
	switch f.Kind {
	case frameKindNotify:
		if f.MessageID == "" || len(f.MessageID) > maxEventIDBytes || !utf8.ValidString(f.MessageID) {
			return f, false, false
		}
	case frameKindResult:
		// The root's task id is what the result is read by: its taskId,
		// or, from a gateway that predates that field, its r-<task> message
		// id (resultIDTask). A result is never an edit, and its message id
		// is only shown.
		if !lib.ValidSubjectToken(f.TaskID) {
			id, ok := resultIDTask(f.MessageID)
			if !ok {
				return f, false, false
			}
			f.TaskID = id
		}
		if len(f.MessageID) > maxEventIDBytes || !utf8.ValidString(f.MessageID) {
			f.MessageID = ""
		}
		f.Edit, f.InReplyTo = false, ""
	default:
		return f, false, true
	}
	for _, id := range []*string{&f.TaskID, &f.ReplyTo, &f.Addressee} {
		if !lib.ValidSubjectToken(*id) {
			*id = ""
		}
	}
	if len(f.State) > maxEventStateBytes || !lib.ValidSubjectToken(f.State) {
		f.State = ""
	}
	f.Text = capRunes(strings.ToValidUTF8(f.Text, "�"), maxEventTextRunes)
	return f, true, true
}

func capRunes(s string, n int) string {
	if utf8.RuneCountInString(s) <= n {
		return s
	}
	return string([]rune(s)[:n]) + textShortened
}

func frameSize(f ConsoleOutFrame) int {
	return len(f.MessageID) + len(f.Text) + len(f.Kind) + len(f.State) + len(f.Addressee) + len(f.TaskID) + len(f.ReplyTo)
}

// addLocked buffers f in l under the next cursor, then holds every buffer
// within the total bound by dropping the oldest frames across all of them,
// never the one just written. Pinned logs are not spared: the total bound is
// the server's memory.
func (e *Events) addLocked(l *eventLog, f ConsoleOutFrame) {
	e.expireLocked(l)
	before := l.bytes
	var heard time.Time
	if f.Kind == frameKindResult {
		if e.answeredLocked(f.TaskID) {
			return
		}
		heard = e.now()
	}
	if !l.addHeard(f, e.cursor+1, heard) {
		return
	}
	e.cursor++
	e.bytes += l.bytes - before
	for e.bytes > maxEventBytesTotal {
		var from *eventLog
		at := -1
		for _, o := range e.logs {
			for i, b := range o.frames {
				if b.Cursor != e.cursor && (from == nil || b.Cursor < from.frames[at].Cursor) {
					from, at = o, i
				}
			}
		}
		if from == nil {
			return
		}
		e.bytes -= from.drop(at)
	}
}

// add buffers f under cursor: an edit replaces the frame with its message id
// in place, anything else appends. A frame that is not an edit, for a message
// an edit already wrote, is older than what is kept and is not. Then the
// oldest frames go until the buffer is within its bounds, never the one just
// written. It reports whether f was kept.
func (l *eventLog) add(f ConsoleOutFrame, cursor uint64) bool {
	return l.addHeard(f, cursor, time.Time{})
}

// addHeard is add, with heard the time a chain result was kept at. A result
// past maxResultsPerConversation drops the oldest result, never a report.
func (l *eventLog) addHeard(f ConsoleOutFrame, cursor uint64, heard time.Time) bool {
	// Only a report is ever an edit, and only of a report: a result never
	// matches, nor is matched, by message id.
	at := slices.IndexFunc(l.frames, func(b EventFrame) bool {
		return f.Kind == frameKindNotify && b.Kind == frameKindNotify && b.MessageID == f.MessageID
	})
	if !f.Edit && at >= 0 && l.frames[at].Edited {
		return false
	}
	if !f.Edit {
		at = -1
	}
	if at >= 0 {
		l.bytes += frameSize(f) - frameSize(l.frames[at].ConsoleOutFrame)
		l.frames[at] = EventFrame{ConsoleOutFrame: f, Cursor: cursor, Edited: true}
	} else {
		l.frames = append(l.frames, EventFrame{ConsoleOutFrame: f, Cursor: cursor, Edited: f.Edit, heard: heard})
		l.bytes += frameSize(f)
		at = len(l.frames) - 1
	}
	if f.Kind == frameKindResult {
		for l.results() > maxResultsPerConversation {
			i := -1
			for j, b := range l.frames {
				if j != at && b.Kind == frameKindResult && (i < 0 || b.Cursor < l.frames[i].Cursor) {
					i = j
				}
			}
			if i < 0 {
				break
			}
			l.resultsDroppedNewest = max(l.resultsDroppedNewest, l.frames[i].Cursor)
			l.remove(i)
			l.resultsDropped++
			if i < at {
				at--
			}
		}
	}
	// Past a bound, the frame with the oldest cursor goes, not the first
	// in place: an edit keeps its place but takes a new cursor. The frame
	// just written stays.
	for len(l.frames) > maxEventsPerConversation || l.bytes > maxEventBytesPerConversation {
		i := -1
		for j := range l.frames {
			if j != at && (i < 0 || l.frames[j].Cursor < l.frames[i].Cursor) {
				i = j
			}
		}
		if i < 0 {
			break
		}
		l.drop(i)
		if i < at {
			at--
		}
	}
	close(l.changed)
	l.changed = make(chan struct{})
	return true
}

// drop removes frame i for a bound, counts it, and returns its size.
func (l *eventLog) drop(i int) int {
	f := l.frames[i]
	n := l.remove(i)
	l.dropped++
	l.droppedNewest = max(l.droppedNewest, f.Cursor)
	return n
}

// remove removes frame i, uncounted, and returns its size.
func (l *eventLog) remove(i int) int {
	n := frameSize(l.frames[i].ConsoleOutFrame)
	l.bytes -= n
	l.frames = slices.Delete(l.frames, i, i+1)
	return n
}

// results counts the chain results l keeps.
func (l *eventLog) results() int {
	n := 0
	for _, b := range l.frames {
		if b.Kind == frameKindResult {
			n++
		}
	}
	return n
}

// expireLocked removes l's chain results older than resultRetention,
// uncounted: they aged out rather than being pushed out.
func (e *Events) expireLocked(l *eventLog) {
	now := e.now()
	for i := 0; i < len(l.frames); {
		if b := l.frames[i]; b.Kind == frameKindResult && now.Sub(b.heard) > resultRetention {
			e.bytes -= l.remove(i)
			continue
		}
		i++
	}
}

// snapshot is the conversation's buffer in arrival order, the latest cursor,
// the conversation's counters, and a channel closed on its next frame. A
// conversation not listened to has no frames or counters, and a nil channel.
func (e *Events) snapshot(token string) (EventPage, <-chan struct{}) {
	if e == nil {
		return EventPage{}, nil
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	l, ok := e.logs[token]
	if !ok {
		return EventPage{Cursor: e.cursor}, nil
	}
	e.expireLocked(l)
	return EventPage{Frames: slices.Clone(l.frames), Cursor: e.cursor, Dropped: l.dropped, DroppedNewest: l.droppedNewest,
		Rejected: l.rejected, ResultsDropped: l.resultsDropped, ResultsDroppedNewest: l.resultsDroppedNewest}, l.changed
}

// Cursor is the latest cursor across every conversation: 0 before the first
// frame this server kept.
func (e *Events) Cursor() uint64 {
	if e == nil {
		return 0
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.cursor
}

// Since returns the conversation's frames newer than since, in cursor order,
// waiting up to wait for one when there are none yet.
func (e *Events) Since(ctx context.Context, token string, since uint64, wait time.Duration) EventPage {
	var timeout <-chan time.Time
	if wait > 0 {
		t := time.NewTimer(wait)
		defer t.Stop()
		timeout = t.C
	}
	for {
		p, changed := e.snapshot(token)
		p.Frames = slices.DeleteFunc(p.Frames, func(f EventFrame) bool { return f.Cursor <= since })
		if len(p.Frames) > 0 || timeout == nil || changed == nil {
			slices.SortFunc(p.Frames, func(a, b EventFrame) int { return cmp.Compare(a.Cursor, b.Cursor) })
			return p
		}
		select {
		case <-changed:
		case <-timeout:
			timeout = nil
		case <-ctx.Done():
			timeout = nil
		}
	}
}

// inertBlock renders text written by a model or an agent so it reads as
// text and nothing else: in a fence longer than any backtick run it holds,
// without control characters (bar newlines and tabs) or invisible format
// characters, which could hide or reorder what the caller is shown.
func inertBlock(text string) string {
	text = strings.Map(func(r rune) rune {
		switch {
		case r == '\n' || r == '\t':
			return r
		case unicode.IsControl(r), unicode.Is(unicode.Cf, r):
			return -1
		}
		return r
	}, text)
	run, longest := 0, 0
	for _, r := range text {
		if r == '`' {
			run++
			longest = max(longest, run)
		} else {
			run = 0
		}
	}
	fence := strings.Repeat("`", max(minFenceLen, longest+1))
	return fence + fenceText + "\n" + strings.TrimRight(text, "\n") + "\n" + fence + "\n"
}

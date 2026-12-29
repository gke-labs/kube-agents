package gateway

import (
	"context"
	"fmt"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/nats-io/nats.go/jetstream"
)

// The waiting notice (#7015): a delegated child that hasn't started has its
// own status line edited, in place, to say it's waiting for a worker, rather
// than the line sitting at "submitted" until the first-event grace runs out.
// It matches the busy notice's shape (busy.go) and the session-cap notice,
// "⏳ **word** — reason", but says "waiting", not "queued": the dispatcher's
// admission isn't first-in-first-out, a slow start reads the same, and the
// count is this gateway's children only, which the notice says. No time
// promise: the child's limit is the first-event grace, not a cap wait.
//
// No plumbing (.agents/rules/chat_ux.md): the profile is named as the agent
// the person asked for, not as an id, and "sent through me" says whose
// requests are counted without naming the gateway.
//
// It says only what the gateway knows: the request hasn't started. It
// doesn't claim why (busy workers, a cold start and a dispatcher that's down
// all read the same from here) and promises no start.
const (
	waitingNoticeNone = "⏳ **waiting** — the %s agent hasn't started on this yet"
	waitingNoticeOne  = "⏳ **waiting** — the %s agent hasn't started on this yet; 1 other request sent through me is waiting for it too"
	waitingNoticeMany = "⏳ **waiting** — the %s agent hasn't started on this yet; %d other requests sent through me are waiting for it too"

	// stillWaitingNotice closes a waiting line when the first-event grace
	// runs out (noticeNoFirstEvent): one plain line, in place of the ⏳, that
	// says the request didn't start and what to do instead, which is what the
	// grace notice says for a line with no waiting notice.
	stillWaitingNotice = "⚠️ **didn't start** — the %s agent didn't start on this in %s; ask again to start a new request"
)

// graceWords renders the first-event grace for the closing line: whole
// minutes as words ("10 minutes"), anything else as Go prints it.
func graceWords(d time.Duration) string {
	switch {
	case d == time.Minute:
		return "1 minute"
	case d > 0 && d%time.Minute == 0:
		return fmt.Sprintf("%d minutes", int(d/time.Minute))
	case d == time.Second:
		return "1 second"
	default:
		// Not whole minutes: in seconds, as words, never Go's 1m30s.
		return fmt.Sprintf("%d seconds", int(d.Round(time.Second)/time.Second))
	}
}

// waitingNoticeAfter is how long a delegated child may go without a first
// event before its line says it's waiting. Long enough that a child a free
// worker picks up never flashes the notice; the reap scan's interval
// (reapInterval) is the notice's real latency on top of it.
const waitingNoticeAfter = 30 * time.Second

// waitingNotice renders the notice for a child of profile with others
// waiting beside it.
func waitingNotice(profile string, others int) string {
	switch {
	case others <= 0:
		return fmt.Sprintf(waitingNoticeNone, profile)
	case others == 1:
		return fmt.Sprintf(waitingNoticeOne, profile)
	default:
		return fmt.Sprintf(waitingNoticeMany, profile, others)
	}
}

// waitingChild is rec's active task when it is a delegated profile child
// whose line may carry the waiting notice: its ref (for the profile and
// tier), and true. Only a child (role child, with a tier: a profile task),
// with a status line to edit, whose parent turn came in on a chat backend
// (busyNoticeBackend: the inject and A2A doors read the line as data), and
// that hasn't been told the grace ran out.
func waitingChild(rec *SessionRecord) (TaskRef, bool) {
	active := rec.ActiveTask
	if active == nil || active.Detached || active.LineClosed || active.StatusMsgID == "" ||
		!active.NoFirstEventNoticeAt.IsZero() {
		return TaskRef{}, false
	}
	ref, ok := rec.TaskRefFor(active.TaskID)
	if !ok || ref.Role != taskRoleChild || ref.Tier == "" || ref.ParentTaskID == "" {
		return TaskRef{}, false
	}
	parent, ok := rec.TaskRefFor(ref.ParentTaskID)
	if !ok || parent.Requester == nil || !busyNoticeBackend(parent.Requester.Backend) {
		return TaskRef{}, false
	}
	return ref, true
}

// lineStillWaiting reports whether taskID's line is still at submitted, by
// the relay's render state (lineStillSubmitted). It reads relayState.state,
// which the relay writes under the conversation's session lock, so callers
// hold that lock. Callers have just read the task's stream empty, so a task
// with no render state is one a restart dropped it for, and still at
// submitted: its state is created as the relay creates it (relayFor), so
// the notice and the close at the grace survive a gateway restart.
func (g *Gateway) lineStillWaiting(taskID string) (*relayState, bool) {
	rs := g.relayFor(taskID)
	return rs, lineStillSubmitted(rs)
}

// childCountable reports whether a child entry may still be waiting by its
// age: inside its grace (FirstEventGrace, or batchChildGrace for a fan-out
// child the dispatcher may hold queued) from its submission. Past it, an
// empty stream is a child that never started and was released, or one whose
// events have aged out of the stream, not one waiting; an entry with no
// submission time has no age to judge. It is checked before the stream is
// read, so old history costs no read.
func (g *Gateway) childCountable(rec *SessionRecord, ref TaskRef, now time.Time) bool {
	if ref.StartedAt.IsZero() {
		return false
	}
	grace := g.cfg.FirstEventGrace
	if rec.fanOutChild(ref) {
		grace = g.batchChildGrace(ref)
	}
	return now.Sub(ref.StartedAt) <= grace
}

// childNotStarted reports whether a child's event stream is still empty,
// read with direct gets and no consumer (probeTask), so it holds across a
// restart and reads no other task's relay state.
func (g *Gateway) childNotStarted(ctx context.Context, rec *SessionRecord, stream jetstream.Stream, ref TaskRef) bool {
	probe, err := g.probeTask(ctx, stream, ref.Addressee, ref.ID)
	return err == nil && probe.empty
}

// waitingChildren counts this gateway's delegated children for addressee at
// tier that haven't started: every child task on a session record, a single
// child or a batch's, not cancelled or ended, inside its grace
// (childCountable), whose stream is still empty.
// One count per (addressee, tier) per reap pass (waitingPass), however many
// waiting children ask. A count that fails returns the error.
func (g *Gateway) waitingChildren(ctx context.Context, addressee, tier string) (int, error) {
	key := addressee + "\x00" + tier
	g.mu.Lock()
	if n, ok := g.waitingPass[key]; ok {
		g.mu.Unlock()
		return n, nil
	}
	g.mu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, busyCountTimeout)
	defer cancel()
	stream, err := g.tasksStream(ctx)
	if err != nil {
		return 0, err
	}
	n := 0
	now := time.Now()
	err = g.reg.eachSessionRecord(ctx, func(rec *SessionRecord) {
		for _, ref := range rec.Tasks {
			if ref.Role != taskRoleChild || ref.Addressee != addressee || ref.Tier != tier ||
				ref.Canceled || ref.TerminalObserved || ref.BatchEnd != nil || !g.childCountable(rec, ref, now) {
				continue
			}
			if g.childNotStarted(ctx, rec, stream, ref) {
				n++
			}
		}
	})
	if err != nil {
		return 0, err
	}
	g.mu.Lock()
	if g.waitingPass != nil {
		g.waitingPass[key] = n
	}
	g.mu.Unlock()
	return n, nil
}

// noticeChildWaiting shows, or refreshes, the waiting notice on rec's active
// child (#7015). It runs in the reap scan beside noticeNoFirstEvent. It
// writes nothing to the task's stream, so the first-event grace, the heal,
// the reap notice and the busy count read the task exactly as before.
//
// The edit is made under the conversation's session lock, the lock every
// relay batch takes before it renders, and only while the line is still at
// submitted, so it never lands over a working or terminal edit. Once it
// lands, relayState.busyShown keeps the relay's own submitted render from
// replacing it, and the child's first working or terminal edit replaces it
// as it replaces the placeholder. The count is refreshed on each pass and
// the line edited only when it changes.
func (g *Gateway) noticeChildWaiting(ctx context.Context, rec *SessionRecord) {
	ref, ok := waitingChild(rec)
	if !ok {
		return
	}
	active := rec.ActiveTask
	// From waitingNoticeAfter to the grace: past the grace the line is the
	// grace's to close (closeWaitingLine), or, past its ceiling, left alone.
	if age := time.Since(active.SubmittedAt); active.SubmittedAt.IsZero() || age < waitingNoticeAfter || age > g.cfg.FirstEventGrace {
		return
	}
	stream, err := g.tasksStream(ctx)
	if err != nil || !g.childNotStarted(ctx, rec, stream, ref) {
		return
	}
	waiting, err := g.waitingChildren(ctx, ref.Addressee, ref.Tier)
	if err != nil {
		g.log.Warn("waiting notice: count failed; the line is left as it is",
			"conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return
	}
	others := max(waiting-1, 0) // this child is one of them
	l := g.lockSession(rec.Key)
	l.Lock()
	defer l.Unlock()
	fresh, err := g.reg.Get(ctx, rec.Key)
	if err != nil || fresh == nil || fresh.ActiveTask == nil || fresh.ActiveTask.TaskID != active.TaskID {
		return
	}
	if _, ok := waitingChild(fresh); !ok {
		return
	}
	cur := fresh.ActiveTask
	if !cur.ProfileFullAt.IsZero() {
		// The at-limit notice is on the line and says more (#8830): one
		// notice per task.
		return
	}
	rs, still := g.lineStillWaiting(cur.TaskID)
	if !still {
		return
	}
	// The dispatcher's hold notice already says the child is queued and why
	// (applyHoldNotice, #4362); the waiting notice says only that it hasn't
	// started, so it would replace the cause with less. The line is left as
	// it is, but recorded as a waiting line, so the grace still closes it in
	// place (closeWaitingLine reads the record) rather than leaving its ⏳ and
	// posting the never-started notice beside it.
	if rs.holdNoticeShown {
		if cur.WaitingNoticeAt.IsZero() {
			cur.WaitingNoticeAt = time.Now().UTC()
			if err := g.reg.Put(ctx, fresh); err != nil {
				g.log.Error("waiting notice: record write failed", "conversation", fresh.Key, lib.LogKeyTask, cur.TaskID, correlationAttr(cur.CorrelationID), "err", err)
			}
		}
		return
	}
	// The line names the agent, so the delegation note the relay appends
	// (LineNote, "(delegated to …)") would only repeat it; the relay's next
	// render past submitted puts the note back.
	line := waitingNotice(ref.Addressee, others)
	if !cur.WaitingNoticeAt.IsZero() && cur.WaitingNoticeOthers == others && rs.lastLine == line {
		return
	}
	// The record first: a line edited with no record of it would be left
	// with its ⏳ at the grace (closeWaitingLine reads the record). A record
	// written with an edit that then fails is closed at the grace as usual.
	if cur.WaitingNoticeAt.IsZero() {
		cur.WaitingNoticeAt = time.Now().UTC()
	}
	cur.WaitingNoticeOthers = others
	if err := g.reg.Put(ctx, fresh); err != nil {
		g.log.Error("waiting notice: record write failed", "conversation", fresh.Key, lib.LogKeyTask, cur.TaskID, correlationAttr(cur.CorrelationID), "err", err)
		return
	}
	if !g.editLine(fresh.Key, cur.StatusMsgID, line, cur.TaskID) {
		return
	}
	rs.lastLine = line
	rs.busyShown = true
	g.log.Info("waiting notice shown on a delegated child's line",
		"conversation", fresh.Key, lib.LogKeyTask, cur.TaskID, correlationAttr(cur.CorrelationID), lib.LogKeyProfile, ref.Addressee, lib.LogKeyTier, ref.Tier, "others", others)
}

// closeWaitingLine closes a waiting child's line when the first-event grace
// has run out, in place of the grace notice's separate post: the ⏳ goes, and
// the line says the request didn't start and what the next message does. It
// reports whether it did; false (no waiting notice shown, the line moved on,
// or the edit failed) leaves the caller to post the grace notice as before.
// The caller holds the session lock.
func (g *Gateway) closeWaitingLine(rec *SessionRecord) bool {
	active := rec.ActiveTask
	if active == nil || (active.WaitingNoticeAt.IsZero() && active.ProfileFullAt.IsZero()) ||
		active.StatusMsgID == "" || active.Detached || active.LineClosed {
		return false
	}
	ref, ok := rec.TaskRefFor(active.TaskID)
	if !ok {
		return false
	}
	rs, still := g.lineStillWaiting(active.TaskID)
	if !still {
		return false
	}
	line := fmt.Sprintf(stillWaitingNotice, ref.Addressee, graceWords(g.cfg.FirstEventGrace))
	if !g.editLine(rec.Key, active.StatusMsgID, line, active.TaskID) {
		return false
	}
	rs.lastLine = line
	rs.busyShown = true
	return true
}

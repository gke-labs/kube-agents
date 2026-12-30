package gateway

import (
	"context"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A console client that gives up waiting on a turn (#10021). The web console
// stops waiting after its own deadline and releases the tab's one-turn claim,
// but the gateway's task runs on, and the person's next message would be
// steered into it rather than start a turn of its own. Two paths close that:
// the client sends a cancel frame naming the turn it gave up on
// (ConsoleInFrame.Cancel), and, in case that frame is lost, the turn frame
// carries the client's deadline (ConsoleInFrame.Deadline), recorded on the
// chain the turn starts (TaskRef.ClientDeadline), and the gateway cancels the
// chain itself once it passes. Either is the typed stop's cancel of the
// running task (cancelTask), with nothing a typed stop does beyond it: no
// card stop, no other task, and no withdrawal of the person's proposals.

const (
	// consoleTurnCancelMissNotice answers a cancel frame whose turn isn't
	// the one running (it ended, it handed its ask to cards, or a newer turn
	// is running): nothing was stopped.
	consoleTurnCancelMissNotice = "that message's task had already ended, so nothing was stopped"
	// consoleTurnCancelParkedNotice answers a cancel that took a turn out of
	// the session cap's line before it started.
	consoleTurnCancelParkedNotice = "🛑 that message was still waiting for a free session, and won't run"
)

// consoleDeadlineGrace is how long past a turn's client deadline the gateway
// waits before it cancels the chain itself: room for the client's own cancel
// frame, which says more, to arrive first. A variable so a test can shorten
// it.
var consoleDeadlineGrace = 10 * time.Second

// runningConsoleChain reports whether rec's running task belongs to the
// chain whose root's ask is the console frame askID.
func runningConsoleChain(rec *SessionRecord, askID string) (TaskRef, bool) {
	active := rec.ActiveTask
	if active == nil || askID == "" {
		return TaskRef{}, false
	}
	ref, ok := rec.TaskRefFor(active.TaskID)
	if !ok {
		return TaskRef{}, false
	}
	root, ok := rec.TaskRefFor(ref.rootID())
	if !ok || root.AskMessageID != askID {
		return TaskRef{}, false
	}
	return root, true
}

// resolveConsoleCancel reads a cancel frame (InboundMessage.ConsoleCancelTurn)
// against rec, under the conversation's lock, after the owner check. It
// reports one of: the named turn is the running chain's ask, and msg is made
// a cancel of the running task, which then takes the typed stop's cancel
// (cancelTask) and, naming a task, no card stop (cardStopWanted); the named
// turn was parked at the session cap and has been taken out of the line
// (handled); or neither, and nothing is stopped (miss).
func (g *Gateway) resolveConsoleCancel(rec *SessionRecord, msg *InboundMessage) (handled, miss bool) {
	target := msg.ConsoleCancelTurn
	if _, ok := runningConsoleChain(rec, target); ok {
		msg.TaskID = rec.ActiveTask.TaskID
		return false, false
	}
	if g.cancelParkedConsoleTurn(rec.Key, target) {
		return true, false
	}
	return false, true
}

// cancelParkedConsoleTurn takes the console frame askID out of the session
// cap's line, if it is there, and reports whether it was. A parked turn has
// started no task, so there is nothing to cancel on the bus: it is the waiter
// itself, which leaves the line as routeParked's stop takes it (its
// follow-ups go with it, as at a stop, since they would steer the task it
// would have started), or one waiter's follow-up, which alone is dropped.
// Each dropped frame's turn is ended (endHeldConsoleTurns).
func (g *Gateway) cancelParkedConsoleTurn(key, askID string) bool {
	if g.spawner == nil || askID == "" {
		return false
	}
	g.capMu.Lock()
	w, _ := g.capWaiterLocked(key)
	if w == nil {
		g.capMu.Unlock()
		return false
	}
	if w.msg.MessageID == askID {
		g.dequeueLocked(w)
		g.noteCapEndedRetryLocked(w)
		g.capMu.Unlock()
		g.log.Info("session cap: queued console turn cancelled by its client", "conversation", key)
		g.closeStoppedWaiter(w, consoleTurnCancelParkedNotice)
		return true
	}
	for i, f := range w.followUps {
		if f.MessageID != askID {
			continue
		}
		w.followUps = append(w.followUps[:i:i], w.followUps[i+1:]...)
		g.capMu.Unlock()
		g.log.Info("session cap: queued console follow-up cancelled by its client", "conversation", key)
		g.post(key, consoleTurnCancelParkedNotice)
		g.endHeldConsoleTurns(f)
		return true
	}
	g.capMu.Unlock()
	return false
}

// armConsoleDeadline starts the timer that cancels the chain the console
// frame askID started once its client deadline passes (plus
// consoleDeadlineGrace). The timer holds the turn's authority, which the
// cancel carries; a restart loses it, and the conversation's next turn
// cancels the chain instead (expireConsoleDeadline).
func (g *Gateway) armConsoleDeadline(conversation, askID string, deadline time.Time, authority Authority) {
	if askID == "" || deadline.IsZero() {
		return
	}
	t := time.AfterFunc(time.Until(deadline)+consoleDeadlineGrace, func() {
		g.consoleDeadlinePassed(conversation, askID, authority)
	})
	key := consoleDeadlineKey(conversation, askID)
	g.mu.Lock()
	if old := g.consoleDeadlineTimers[key]; old != nil {
		old.Stop()
	}
	g.consoleDeadlineTimers[key] = t
	g.mu.Unlock()
}

// consoleDeadlineKey is a console turn's key in consoleDeadlineTimers: its
// conversation and its frame id, which the client chooses, so one
// conversation's frame can't reuse another's id and stop its timer.
func consoleDeadlineKey(conversation, askID string) string {
	return conversation + "\x00" + askID
}

// consoleDeadlinePassed runs when a console turn's client deadline has
// passed: under the conversation's lock, as every writer of the record runs.
// It cancels whatever chain is running then if that chain's own root carries
// a client deadline that has passed (cancelPastConsoleDeadline), and nothing
// otherwise: askID only names the timer. A newer chain is left alone until
// its own deadline passes, and a chain with none (not a console turn's, or
// one from a client that sent none) is never cancelled here.
func (g *Gateway) consoleDeadlinePassed(conversation, askID string, authority Authority) {
	g.mu.Lock()
	delete(g.consoleDeadlineTimers, consoleDeadlineKey(conversation, askID))
	g.mu.Unlock()
	if g.runCtx == nil || g.runCtx.Err() != nil {
		return
	}
	l := g.lockSession(conversation)
	l.Lock()
	defer l.Unlock()
	ctx, cancel := context.WithTimeout(g.runCtx, turnTimeout)
	defer cancel()
	var rec *SessionRecord
	if err := withRetry(ctx, kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, conversation)
		return e
	}); err != nil {
		g.log.Error("console turn deadline: session record unavailable", "conversation", conversation, "err", err)
		return
	}
	if rec == nil || !g.cancelPastConsoleDeadline(ctx, rec, authority) {
		return
	}
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		g.log.Error("session record write failed", "conversation", conversation, "err", err)
	}
}

// expireConsoleDeadline is the next turn's half of the deadline: a chain
// whose client deadline has passed is cancelled before the turn is routed,
// so the turn is never steered into it. It covers a timer a restart lost, and
// a timer still waiting on this conversation's lock, which then finds the
// chain cancelled and does nothing.
func (g *Gateway) expireConsoleDeadline(ctx context.Context, rec *SessionRecord, authority Authority) {
	if g.cancelPastConsoleDeadline(ctx, rec, authority) {
		// Written here as well as at the end of the turn: a turn that
		// returns before its write would cancel the chain again on the next.
		if err := g.reg.Put(ctx, rec); err != nil {
			g.log.Error("session record write failed", "conversation", rec.Key, "err", err)
		}
	}
}

// cancelPastConsoleDeadline cancels rec's running task when its chain's root
// carries a client deadline that has passed, and reports whether it sent the
// cancel. A task already cancelled (Detached) is left alone.
func (g *Gateway) cancelPastConsoleDeadline(ctx context.Context, rec *SessionRecord, authority Authority) bool {
	active := rec.ActiveTask
	if active == nil || active.Detached {
		return false
	}
	ref, ok := rec.TaskRefFor(active.TaskID)
	if !ok {
		return false
	}
	root, ok := rec.TaskRefFor(ref.rootID())
	if !ok || root.ClientDeadline == nil || time.Now().Before(root.ClientDeadline.Add(consoleDeadlineGrace)) {
		return false
	}
	g.log.Info("console turn: its client's deadline passed; cancelling its chain", "conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID))
	return g.cancelTask(ctx, rec, authority)
}

// stopWithdrawsProposals reports whether a stop withdraws the stopper's own
// changes still waiting for a confirm (voidProposals). A typed stop does; a
// console client's cancel of one turn it gave up on is about that turn alone
// and withdraws nothing (#10021).
func stopWithdrawsProposals(msg InboundMessage, stopping bool) bool {
	return stopping && msg.ConsoleCancelTurn == ""
}

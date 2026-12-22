package gateway

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The at-limit notice (#8830): a task addressed to an AgentProfile that is
// already running as many tasks of its kind as the profile takes at once
// (its spec.concurrency, lib.AgentCard.Concurrency) has its status line
// edited, at submit, to say so. The limit is per kind, top-level tasks and
// delegated children each, across tiers: the operator gives each (tier,
// kind) its own durable capped at the concurrency, and the dispatcher's
// reserve counts the profile's holdings of one kind against it. Past that
// many, JetStream holds the submission on its durable, or the reserve holds
// it, and a submission JetStream holds never reaches the dispatcher, so its
// own hold notice can't say it: the task waits with its line at "submitted"
// until a slot frees.
//
// The count is this gateway's, and complete: the gateway is the one writer
// of profile submissions (chat and console turns, delegated children,
// triggers and the schedules it republishes), and only the elected replica
// runs. Every profile task is on a session record (TaskRef with a tier),
// which is what the count reads, the way the busy count reads its records
// (fixedRouteBacklog). No new NATS permission: the records and the TASKS
// direct gets are the gateway's own reads.
//
// Plain words (.agents/rules/chat_ux.md): the profile is named as the agent
// the person asked for, and the limit is the one number the count supports.
// The count includes requests waiting as well as running ones, so the line
// says the agent "has" that many, not that it is working on them. No place
// in a line and no promise of a start: admission isn't first in, first out,
// and a line still queued at the first-event grace is closed there as
// "didn't start" (closeWaitingLine), which a promise would contradict.
const profileFullNoticeText = "⏳ **queued** — the %s agent already has as many requests as it takes at once (%d)"

// profileFullNotice renders the notice for profile at its limit.
func profileFullNotice(profile string, limit int) string {
	return fmt.Sprintf(profileFullNoticeText, profile, limit)
}

// profileFullReadCap bounds the TASKS reads one check makes. A check that
// would need more gives no notice: the notice is informational, and a slow
// one is worse than none.
const profileFullReadCap = 32

// errProfileFullReadCap is a check that ran out of reads before it could
// tell whether the profile is at its limit.
var errProfileFullReadCap = errors.New("profile count: read cap reached")

// queueProfileFullCheck starts the at-limit check for taskID, just
// submitted on rec, off the submit path: the turn has already returned when
// the count runs. It starts nothing for a task that isn't a profile task
// whose line the room watches (profileFullCandidate), or for a profile whose
// card names no concurrency (an operator that predates the field).
func (g *Gateway) queueProfileFullCheck(rec *SessionRecord, taskID string) {
	ref, ok := profileFullCandidate(rec, taskID)
	if !ok {
		return
	}
	card, ok := g.profiles.lookup(ref.Addressee)
	if !ok || card.Concurrency < 1 {
		return
	}
	key, profile, limit, child := rec.Key, ref.Addressee, card.Concurrency, ref.Role == taskRoleChild
	go g.noticeProfileFull(key, taskID, ref.CorrelationID, profile, child, limit)
}

// profileFullCandidate is taskID's ref when the at-limit notice may go on
// its line: a profile task (a tier) that holds the conversation's line, not
// a child of a batch (whose line the room isn't watching), asked from a chat
// backend or the console (busyNoticeBackend: the inject and A2A doors read
// the line as data). A delegated child is judged by its parent's requester,
// as the waiting notice judges it (waitingChild).
func profileFullCandidate(rec *SessionRecord, taskID string) (TaskRef, bool) {
	active := rec.ActiveTask
	if active == nil || active.TaskID != taskID || active.StatusMsgID == "" || active.Detached || active.LineClosed {
		return TaskRef{}, false
	}
	ref, ok := rec.TaskRefFor(taskID)
	if !ok || ref.Tier == "" || ref.Addressee == "" || rec.fanOutChild(ref) {
		return TaskRef{}, false
	}
	asker := ref
	if ref.Role == taskRoleChild {
		parent, ok := rec.TaskRefFor(ref.ParentTaskID)
		if !ok {
			return TaskRef{}, false
		}
		asker = parent
	}
	if asker.Requester == nil || !busyNoticeBackend(asker.Requester.Backend) {
		return TaskRef{}, false
	}
	return ref, true
}

// noticeProfileFull counts profile's other outstanding tasks of the same
// kind (child, or top-level) and, when they are at limit, puts the at-limit notice on taskID's line. The count runs
// without the conversation's lock; the edit takes it, rereads the record,
// and is made only while the task still holds the line and the line is
// still at submitted, so it never lands over a working or terminal edit.
// Once it lands, relayState.busyShown keeps the relay's own submitted render
// from replacing it, and the task's first working or terminal edit replaces
// it as it replaces the placeholder. The mark on the record (ProfileFullAt)
// is what keeps the waiting notice off the line (noticeChildWaiting): one
// notice per task. A count that fails, or runs out of reads, shows nothing.
func (g *Gateway) noticeProfileFull(key, taskID, correlationID, profile string, child bool, limit int) {
	if g.profileFullDone != nil {
		defer g.profileFullDone(taskID)
	}
	if g.beforeProfileFullCount != nil {
		g.beforeProfileFullCount(taskID)
	}
	ctx, cancel := context.WithTimeout(g.runCtx, busyCountTimeout)
	defer cancel()
	n, err := g.profileOutstanding(ctx, profile, taskID, child, limit)
	if err != nil {
		g.log.Info("at-limit count gave no answer; no notice for this task",
			"conversation", key, lib.LogKeyTask, taskID, correlationAttr(correlationID), lib.LogKeyProfile, profile, "err", err)
		return
	}
	if n < limit {
		return
	}
	// The record writes and the edit get a deadline of their own: the
	// count may have spent most of its own.
	ctx, wcancel := context.WithTimeout(g.runCtx, busyCountTimeout)
	defer wcancel()
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()
	fresh, err := g.reg.Get(ctx, key)
	if err != nil || fresh == nil {
		return
	}
	if _, ok := profileFullCandidate(fresh, taskID); !ok {
		return
	}
	cur := fresh.ActiveTask
	g.mu.Lock()
	rs := g.relays[taskID]
	g.mu.Unlock()
	if !lineStillSubmitted(rs) || rs.holdNoticeShown {
		// Past submitted, or the dispatcher's hold notice is already on the
		// line, which says why in its own words: one notice per task. A hold
		// notice that arrives after this one replaces it (applyHoldNotice).
		return
	}
	// The line names the agent, so the delegation note the relay appends
	// ("(delegated to …)") would only repeat it, as the waiting notice
	// leaves it out; the relay's next render past submitted puts it back.
	line := profileFullNotice(profile, limit)
	// The record first, as the waiting notice writes it: a line edited with
	// no record of it would be overwritten by the waiting notice.
	cur.ProfileFullAt = time.Now().UTC()
	if err := g.reg.Put(ctx, fresh); err != nil {
		g.log.Error("at-limit notice: record write failed", "conversation", key, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return
	}
	if !g.editLine(key, cur.StatusMsgID, line, taskID) {
		// The line still shows what it showed before, so the mark comes off:
		// left on, it would keep the waiting notice off a line that never
		// got this one.
		// On a deadline of its own too: an edit that failed by timing out
		// may have spent the one above.
		cctx, ccancel := context.WithTimeout(g.runCtx, busyCountTimeout)
		defer ccancel()
		cur.ProfileFullAt = time.Time{}
		if err := g.reg.Put(cctx, fresh); err != nil {
			// A conflict here is a newer write, which keeps the mark: the
			// line is left as it was before this fix, with no notice.
			g.log.Warn("at-limit notice: record write failed after the edit failed", "conversation", key, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		}
		return
	}
	rs.lastLine = line
	rs.busyShown = true
	g.log.Info("at-limit notice shown on the status line",
		"conversation", key, lib.LogKeyTask, taskID, correlationAttr(correlationID), lib.LogKeyProfile, profile, "limit", limit)
}

// profileOutstanding counts profile's tasks of one kind (child, or
// top-level) that are submitted and not ended, leaving out exclude (the task
// just submitted), and stops counting at limit: the check only asks whether
// that kind is full. Entries the record already marks ended (canceled,
// terminal observed, a batch end) are skipped unread. The rest are read
// newest first, since an outstanding task is among a profile's latest and a
// week of history behind them has mostly ended, from the stream
// (busyTasksStream.readTask): one whose newest event is a terminal has
// ended, and one with nothing on it past FirstEventGrace never started (or
// its events aged out); inside the grace an empty stream is a task waiting
// ahead, and counts. More than profileFullReadCap reads before the answer is
// errProfileFullReadCap.
func (g *Gateway) profileOutstanding(ctx context.Context, profile, exclude string, child bool, limit int) (int, error) {
	var cands []TaskRef
	err := g.reg.eachSessionRecord(ctx, func(rec *SessionRecord) {
		for _, ref := range rec.Tasks {
			if ref.ID == exclude || ref.Addressee != profile || ref.Tier == "" ||
				(ref.Role == taskRoleChild) != child ||
				ref.Canceled || ref.TerminalObserved || ref.BatchEnd != nil {
				continue
			}
			cands = append(cands, ref)
		}
	})
	if err != nil {
		return 0, err
	}
	slices.SortFunc(cands, func(a, b TaskRef) int { return b.StartedAt.Compare(a.StartedAt) })
	now := time.Now()
	tasks := &busyTasksStream{g: g}
	n := 0
	for i, ref := range cands {
		if n >= limit {
			break
		}
		if i >= profileFullReadCap {
			return 0, errProfileFullReadCap
		}
		empty, final, err := tasks.readTask(ctx, profile, ref.ID)
		if err != nil {
			return 0, err
		}
		if final || (empty && (ref.StartedAt.IsZero() || now.Sub(ref.StartedAt) > g.cfg.FirstEventGrace)) {
			continue
		}
		n++
	}
	return n, nil
}

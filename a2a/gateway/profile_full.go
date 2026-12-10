package gateway

import (
	"context"
	"errors"
	"fmt"
	"time"
)

// The at-limit notice (#8830): a task addressed to an AgentProfile that is
// already running as many tasks as it takes at once (its spec.concurrency,
// lib.AgentCard.Concurrency) has its status line edited, at submit, to say
// so. Past that many, JetStream holds the submission on the profile's
// durable (MaxAckPending is the profile's concurrency), or the dispatcher's
// profile-wide reserve holds it, so the dispatcher's own hold notice can't
// say it: the task waits with its line at "submitted" until a slot frees.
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
// No place in a line and no time promise: admission isn't first in, first
// out, and the count includes the running tasks.
const (
	profileFullNoticeOne  = "⏳ **queued** — the %s agent is already working on a request, the most it takes at once; this one starts when that one finishes"
	profileFullNoticeMany = "⏳ **queued** — the %s agent is already working on %d requests, the most it takes at once; this one starts when one of them finishes"
)

// profileFullNotice renders the notice for profile at its limit.
func profileFullNotice(profile string, limit int) string {
	if limit == 1 {
		return fmt.Sprintf(profileFullNoticeOne, profile)
	}
	return fmt.Sprintf(profileFullNoticeMany, profile, limit)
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
	key, profile, limit := rec.Key, ref.Addressee, card.Concurrency
	go g.noticeProfileFull(key, taskID, profile, limit)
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

// noticeProfileFull counts profile's other outstanding tasks and, when they
// are at limit, puts the at-limit notice on taskID's line. The count runs
// without the conversation's lock; the edit takes it, rereads the record,
// and is made only while the task still holds the line and the line is
// still at submitted, so it never lands over a working or terminal edit.
// Once it lands, relayState.busyShown keeps the relay's own submitted render
// from replacing it, and the task's first working or terminal edit replaces
// it as it replaces the placeholder. The mark on the record (ProfileFullAt)
// is what keeps the waiting notice off the line (noticeChildWaiting): one
// notice per task. A count that fails, or runs out of reads, shows nothing.
func (g *Gateway) noticeProfileFull(key, taskID, profile string, limit int) {
	if g.profileFullDone != nil {
		defer g.profileFullDone(taskID)
	}
	if g.beforeProfileFullCount != nil {
		g.beforeProfileFullCount(taskID)
	}
	ctx, cancel := context.WithTimeout(context.Background(), busyCountTimeout)
	defer cancel()
	n, err := g.profileOutstanding(ctx, profile, taskID, limit)
	if err != nil {
		g.log.Info("at-limit count gave no answer; no notice for this task",
			"conversation", key, "taskId", taskID, "profile", profile, "err", err)
		return
	}
	if n < limit {
		return
	}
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
	line := withLineNote(profileFullNotice(profile, limit), cur.LineNote)
	// The record first, as the waiting notice writes it: a line edited with
	// no record of it would be overwritten by the waiting notice.
	cur.ProfileFullAt = time.Now().UTC()
	if err := g.reg.Put(ctx, fresh); err != nil {
		g.log.Error("at-limit notice: record write failed", "conversation", key, "err", err)
		return
	}
	if !g.editLine(key, cur.StatusMsgID, line, taskID) {
		return
	}
	rs.lastLine = line
	rs.busyShown = true
	g.log.Info("at-limit notice shown on the status line",
		"conversation", key, "taskId", taskID, "profile", profile, "limit", limit)
}

// profileOutstanding counts profile's tasks that are submitted and not
// ended, leaving out exclude (the task just submitted), and stops counting
// at limit: the check only asks whether the profile is full. A task is read
// from the stream (busyTasksStream.readTask) to tell: one whose newest event
// is a terminal has ended, and one with nothing on it past FirstEventGrace
// never started (or its events aged out); inside the grace an empty stream
// is a task waiting ahead, and counts. Entries the record already marks
// ended (canceled, terminal observed, a batch end) are skipped unread.
// More than profileFullReadCap reads is errProfileFullReadCap.
func (g *Gateway) profileOutstanding(ctx context.Context, profile, exclude string, limit int) (int, error) {
	now := time.Now()
	tasks := &busyTasksStream{g: g}
	n, reads := 0, 0
	var readErr error
	err := g.reg.eachSessionRecord(ctx, func(rec *SessionRecord) {
		for _, ref := range rec.Tasks {
			if n >= limit || readErr != nil {
				return
			}
			if ref.ID == exclude || ref.Addressee != profile || ref.Tier == "" ||
				ref.Canceled || ref.TerminalObserved || ref.BatchEnd != nil {
				continue
			}
			if reads >= profileFullReadCap {
				readErr = errProfileFullReadCap
				return
			}
			reads++
			empty, final, err := tasks.readTask(ctx, profile, ref.ID)
			if err != nil {
				readErr = err
				return
			}
			if final {
				continue
			}
			if empty && (ref.StartedAt.IsZero() || now.Sub(ref.StartedAt) > g.cfg.FirstEventGrace) {
				continue
			}
			n++
		}
	})
	if err != nil {
		return 0, err
	}
	if readErr != nil && n < limit {
		return 0, readErr
	}
	return n, nil
}

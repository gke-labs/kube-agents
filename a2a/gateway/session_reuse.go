package gateway

import (
	"context"
	"slices"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// noticeSessionPaused is posted in a conversation whose idle pod the
	// cap evicted to make room for another. Nothing it said is lost: the
	// stream has every turn, and the pod its next message starts reads them
	// in the primer.
	noticeSessionPaused = "⏸️ this session was paused to make room for another conversation; your next message here starts it fresh with the conversation so far"
	// noteTaskOverdue is the supervisor's terminal for a task its reused
	// pod did not finish inside the task deadline plus the pod grace.
	noteTaskOverdue = "the session worker did not finish this task within its deadline; declared failed by its supervisor, and the worker was retired"
)

// reuseLivePod reports whether the conversation's next task can go to the pod
// it already has, and when it can, points the record back at that pod's
// session. That is the whole of the reuse: the bus session name stays, so the
// capability is minted for the same delegate, the author set carries on
// (currentSessionAuthors resets only when BusSession moves), and
// ensureSessionPod finds PodName set and spawns nothing. The live pod's
// adapter takes the task off its own subjects (workeradapter.runSessionLoop).
//
// It takes the pod only when all of these hold, and otherwise the caller
// spawns as before, cold, with the primer:
//   - reuse is on (Config.SessionReuse), so switching it off stops reuse at
//     once, for pods already running too;
//   - the pod was spawned to serve more than one task (PodReuse, and the
//     pod's own annotation in Reusable), so a pod from an older gateway or
//     with reuse switched off is never handed a second task;
//   - nothing holds the conversation: an ActiveTask here is a stopped task
//     still finishing (a running one would have been a steer), and its pod
//     is retired as before rather than handed a task behind it;
//   - the API says the pod is running, its worker has not exited, it is not
//     being deleted, and it has room left for a whole task. A failed read is
//     a no: spawning fresh is always safe, and routing to a pod nothing
//     vouched for is the one way to lose a turn.
func (g *Gateway) reuseLivePod(ctx context.Context, rec *SessionRecord, wantClusterView bool) bool {
	if !g.livePodReusable(ctx, rec, wantClusterView) {
		return false
	}
	g.pointAtLivePod(rec)
	return true
}

// pointAtLivePod points the record back at its live pod's session, the
// reuse reuseLivePod describes.
func (g *Gateway) pointAtLivePod(rec *SessionRecord) {
	rec.Addressee = rec.BusSession
	g.log.Info("routing the turn to the live session pod", "conversation", rec.Key, "pod", rec.PodName)
}

// livePodReusable is reuseLivePod's answer without the reuse: whether the
// conversation's live pod can take its next task with wantClusterView. It
// changes nothing.
func (g *Gateway) livePodReusable(ctx context.Context, rec *SessionRecord, wantClusterView bool) bool {
	if g.spawner == nil || !g.cfg.SessionReuse || !rec.PodReuse || rec.PodName == "" || rec.BusSession == "" ||
		rec.PodName != rec.BusSession || rec.ActiveTask != nil {
		return false
	}
	if !g.sessionPodClusterViewFits(rec, wantClusterView) {
		return false
	}
	ok, err := g.spawner.Reusable(ctx, rec.PodName, wantClusterView)
	if err != nil {
		g.log.Warn("session pod liveness read failed; starting a fresh pod", "conversation", rec.Key, "pod", rec.PodName, "err", err)
		return false
	}
	if !ok {
		return false
	}
	if !rec.PodClaimedAt.IsZero() && time.Now().Add(g.cfg.TaskDeadline+2*podDeadlineGrace).After(rec.PodClaimedAt.Add(podLifetime(g.cfg, true))) {
		// A pod claimed from the warm pool lives longer than a fresh spawn
		// by the time it waited (warmPodLifetime), so its reuse window is
		// counted from the claim: it ends when a pod spawned at the claim
		// would have stopped taking turns, and the next turn starts fresh.
		return false
	}
	return true
}

// nextIncarnation readies the record for a new task on the session route: the
// live pod when it can take it (reuseLivePod), a fresh incarnation otherwise
// (freshIncarnation, which holds the cap and retires the old pod). gate,
// when set, is the person's turn: the live pod is reused only when its cluster
// view and tier fit (livePodReusable, podFits), and the turn may be refused,
// given whether it is bound for a fresh pod, before anything changes
// (refused). False means the turn was refused and a post has said so.
func (g *Gateway) nextIncarnation(ctx context.Context, rec *SessionRecord, gate *sessionTurnGate) bool {
	wantLiveView, wantFreshView := false, false
	if gate != nil {
		wantLiveView = gate.clusterView(false)
		wantFreshView = gate.clusterView(true)
	}
	reuseView := g.liveReuseClusterView(rec, wantLiveView, wantFreshView)
	reuse := g.livePodReusable(ctx, rec, reuseView) && (gate == nil || gate.podFits(reuseView))
	targetView := wantFreshView
	if reuse {
		targetView = reuseView
	}
	if gate != nil && gate.refused(!reuse, targetView) {
		return false
	}
	if reuse {
		g.pointAtLivePod(rec)
		return true
	}
	return g.freshIncarnation(ctx, rec, wantFreshView)
}

// evictIdleSessions frees up to n slots at the session cap by retiring the
// session pods that have been idle longest: live pods whose conversations
// have no task at all, oldest last user message first. It reports how many
// went, and hands each evicted conversation's notice to notify, which the
// caller posts once it has finished. pods is the caller's list of live
// session pods.
//
// Idle is read off each conversation's own record, under that
// conversation's lock, and re-checked there, because the lock is what orders
// a reap or an eviction against a turn: a pod whose conversation is running
// anything (a task, a stopped task finishing, a delegated child its wake
// will need) is never a candidate. The lock is only tried, never waited on:
// the caller holds its own conversation's lock, so waiting could deadlock
// against a conversation evicting in the other direction, and a conversation
// whose lock is held is busy anyway.
//
// The evicted conversation is told in one line. Its next message finds no
// pod and spawns cold with the primer, as after a reap.
func (g *Gateway) evictIdleSessions(ctx context.Context, requester *SessionRecord, pods []sessionPod, n int, notify func(key, text string)) int {
	type candidate struct {
		pod       sessionPod
		idleSince time.Time
	}
	var candidates []candidate
	for _, p := range pods {
		if p.SessionKey == "" || p.SessionKey == requester.Key {
			continue
		}
		rec, err := g.reg.Get(ctx, p.SessionKey)
		switch {
		case err != nil:
			continue
		case rec == nil || rec.PodName != p.PodName:
			// Untracked: its conversation no longer names it (a retirement
			// whose delete failed), so nothing will route to it or reap it,
			// and a reused pod idles until its lifetime ends. It goes first.
			candidates = append(candidates, candidate{p, time.Time{}})
		case rec.ActiveTask == nil:
			candidates = append(candidates, candidate{p, rec.idleSince()})
		}
	}
	slices.SortFunc(candidates, func(a, b candidate) int { return a.idleSince.Compare(b.idleSince) })
	evicted := 0
	for _, c := range candidates {
		if evicted >= n {
			break
		}
		if g.evictSession(ctx, c.pod, notify) {
			evicted++
		}
	}
	return evicted
}

// evictSession retires one idle conversation's pod under that conversation's
// lock, if the lock is free and the conversation is still idle on its fresh
// record.
func (g *Gateway) evictSession(ctx context.Context, p sessionPod, notify func(key, text string)) bool {
	l := g.lockSession(p.SessionKey)
	if !l.TryLock() {
		return false
	}
	rec, err := g.reg.Get(ctx, p.SessionKey)
	if err != nil {
		l.Unlock()
		return false
	}
	if rec == nil || rec.PodName != p.PodName {
		// Untracked (deleteIfUntracked says why that is safe to judge
		// here); it takes the lock itself.
		l.Unlock()
		return g.deleteIfUntracked(ctx, p)
	}
	defer l.Unlock()
	if rec.ActiveTask != nil {
		return false
	}
	if err := g.spawner.Delete(ctx, p.PodName); err != nil {
		g.log.Error("session cap: eviction delete failed", "conversation", rec.Key, "pod", p.PodName, "err", err)
		return false
	}
	rec.PodName = ""
	if err := g.reg.Put(ctx, rec); err != nil {
		// The pod is gone either way; a record still naming it is what
		// reuseLivePod's liveness read exists for.
		g.log.Error("session cap: eviction record write failed", "conversation", rec.Key, "err", err)
	}
	g.log.Info("session cap: evicted the longest-idle session pod", "conversation", rec.Key, "pod", p.PodName,
		"idleSince", rec.idleSince())
	notify(rec.Key, noticeSessionPaused)
	return true
}

// taskOverdue reports a running task on a reused pod past the bound a
// one-task pod's activeDeadlineSeconds used to give it: the task deadline
// plus the pod grace, from its submission. That is the whole check for a
// later turn, which a live adapter takes within milliseconds. A pod's first
// task may have waited on scheduling and the image pull, which the old bound
// did not count (it ran from the pod's start), so retireOverdue also asks
// for the bound from the pod's start (startedOverdue). The adapter's own
// deadline fires well before this, so reaching it means the adapter is
// wedged, or its terminal never reached the gateway; a reused pod's own
// deadline is hours away and would not save the conversation.
//
// Never without a spawner (A2A_SPAWN_SESSIONS dropped after an armed run
// spawned the pod): the supervisor's terminal is only safe when the pod is
// deleted right after it, since a wedged adapter that wakes would publish a
// second final, and nothing here can delete the pod. The record is left as
// it is: reuseLivePod refuses every pod without a spawner anyway, and a
// spawner armed again finds the task overdue and retires it then.
func (g *Gateway) taskOverdue(rec *SessionRecord, now time.Time) bool {
	active := rec.ActiveTask
	return g.spawner != nil && rec.PodReuse && rec.PodName != "" && rec.PodName == rec.BusSession &&
		active != nil && !active.Detached && !active.SubmittedAt.IsZero() &&
		rec.AddresseeFor(active.TaskID) == rec.BusSession &&
		now.Sub(active.SubmittedAt) >= g.cfg.TaskDeadline+podDeadlineGrace
}

// retireOverdue closes an overdue task as its supervisor and retires the pod
// that held it, under the conversation's lock and on the fresh record. The
// order is the deletion rule's: the terminal goes on the task's `…supervisor`
// subject first, and a terminal that cannot be ruled out (the stream not
// answering) or published keeps the pod for the next pass. A task already
// final on the stream is the relay's to deliver, and is left to it.
func (g *Gateway) retireOverdue(ctx context.Context, key string) {
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()
	rec, err := g.reg.Get(ctx, key)
	if err != nil || rec == nil || !g.taskOverdue(rec, time.Now()) {
		return
	}
	active := rec.ActiveTask
	started, err := g.spawner.PodStarted(ctx, rec.PodName)
	if err != nil {
		g.log.Error("overdue check: pod read failed; retrying next pass", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "pod", rec.PodName, "err", err)
		return
	}
	if !g.startedOverdue(active.SubmittedAt, started, time.Now()) {
		return
	}
	task, err := g.client.TasksGet(ctx, rec.BusSession, active.TaskID)
	if err == nil && task.Final {
		return
	}
	if err != nil && !isTaskNotFound(err) {
		g.log.Error("overdue check: replay failed; retrying next pass", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return
	}
	if err := g.publishSupervisorTerminal(ctx, rec.BusSession, active.TaskID, rec.ContextID, active.CorrelationID,
		lib.StateFailed, noteTaskOverdue); err != nil {
		g.log.Error("overdue check: supervisor terminal failed; keeping the pod", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return
	}
	// Unmarked whatever the delete does: the adapter is wedged, and a pod
	// that outlives this (a failed delete) must not be handed the next turn
	// once the relay releases the task. That turn retires it and spawns
	// fresh instead (reuseLivePod). A gateway that stops between the publish
	// and this write is covered by the relay and the heal, which unmark a
	// reused pod whenever they release its task on a supervisor's terminal
	// (unmarkOnSupervisorTerminal), in the same write that releases it.
	rec.PodReuse = false
	if err := g.spawner.Delete(ctx, rec.PodName); err != nil {
		// The terminal is out, so the relay releases the task, and the pod,
		// still on the record, goes at the idle TTL like any idle pod, or
		// at the next turn.
		g.log.Error("overdue check: pod delete failed; unmarked for reuse, the reap retires it once idle", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "pod", rec.PodName, "err", err)
	} else {
		g.log.Warn("overdue check: closed a wedged task and retired its pod", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "pod", rec.PodName,
			"age", time.Since(active.SubmittedAt).Round(time.Second))
		rec.PodName = ""
		g.kickCapQueue()
	}
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("overdue check: record write failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key, "err", err)
	}
}

// startedOverdue is the overdue bound counted from the pod's start when the
// pod started after the task was submitted: the first task of a pod whose
// scheduling, node scale-up or image pull came out of the submission's
// clock. A later turn's pod started long before its submission, and a pod
// with no start time (gone, or never scheduled) leaves the submission's
// clock as the only one; neither changes the answer taskOverdue gave.
func (g *Gateway) startedOverdue(submitted, started, now time.Time) bool {
	if !started.After(submitted) {
		return true
	}
	return now.Sub(started) >= g.cfg.TaskDeadline+podDeadlineGrace
}

// unmarkOnSupervisorTerminal stops a reused pod being handed another task once
// a supervisor's terminal has released a task it held. Every such terminal is
// the gateway's word that the pod failed the task: it died (the sweep), never
// came up (a failed spawn), wedged (retireOverdue), or is being retired after
// a stop. Called where the relay and the heal release the task, so the record
// write that frees the conversation also unmarks the pod, and no turn can see
// it free and still reusable.
func unmarkOnSupervisorTerminal(rec *SessionRecord, taskID string, source TerminalSource) {
	if source == TerminalFromSupervisor && rec.PodReuse && rec.PodName == rec.BusSession &&
		rec.AddresseeFor(taskID) == rec.BusSession {
		rec.PodReuse = false
	}
}

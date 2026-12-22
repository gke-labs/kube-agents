package dispatch

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"slices"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// A task whose credential-proxy credential carries a write permit has that
// credential's end published on lib.TaskCredentialEndSubject when the task
// ends (endJob), and the broker's revocation process refuses the credential
// from then on, though it has not expired. The dispatcher also publishes a
// heartbeat on the same subject (taskEndHeartbeatLoop), naming its pod and
// its process start, so a restart reads as a new term.

// processStart is this process's start: the term of its heartbeat.
var processStart = time.Now()

// taskEndHeartbeatFallbackSource names a dispatcher with neither a pod name
// nor a host name.
const taskEndHeartbeatFallbackSource = "dispatcher"

// taskCredentialEnd is a credential whose end is due: its jti and expiry.
type taskCredentialEnd struct {
	jti string
	exp time.Time
}

// taskEnds is the ends whose publish failed, kept for the heartbeat loop to
// try again. While any is kept, no heartbeat is published.
type taskEnds struct {
	mu      sync.Mutex
	pending []taskCredentialEnd
}

func (p *taskEnds) add(e taskCredentialEnd) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.pending = append(p.pending, e)
}

func (p *taskEnds) take() []taskCredentialEnd {
	p.mu.Lock()
	defer p.mu.Unlock()
	out := p.pending
	p.pending = nil
	return out
}

func (p *taskEnds) len() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.pending)
}

// sendTaskEnd publishes a task credential's end on the bus, and returns once
// the server has it (lib.Client.PublishTaskCredentialEnd).
func (d *Dispatcher) sendTaskEnd(jti string, exp time.Time) error {
	if d.publishTaskEnd != nil {
		return d.publishTaskEnd(jti, exp)
	}
	return d.bus.PublishTaskCredentialEnd(jti, exp)
}

// sendTaskEndHeartbeat publishes the heartbeat on the bus, and returns once
// the server has it.
func (d *Dispatcher) sendTaskEndHeartbeat(source string, term uint64, now time.Time) error {
	if d.publishTaskEndHeartbeat != nil {
		return d.publishTaskEndHeartbeat(source, term, now)
	}
	return d.bus.PublishTaskCredentialEndHeartbeat(source, term, now)
}

// carriesAnyPermit reports whether a credential's permits name any permit:
// every permit, today's and any later one, has its end published.
func carriesAnyPermit(permits []taskcred.Permit) bool {
	return len(permits) > 0
}

// noteProxyCredential records the credential-proxy credential just minted
// for h, as read back: its jti, and its end when it carries a permit. A
// re-mint (the next pod tried) replaces both.
func (h *holding) noteProxyCredential(back taskcred.Claims) {
	h.proxyJTI = back.ID
	h.proxyEnd = nil
	if carriesAnyPermit(back.Permits) {
		h.proxyEnd = &taskCredentialEnd{jti: back.ID, exp: back.Expires}
	}
}

// publishTaskCredentialEnd publishes the end of h's credential-proxy
// credential when it carries a permit, at most once per holding. A
// credential already past its expiry and the skew needs no end. A publish
// that fails is kept and tried again by the heartbeat loop, which publishes
// no heartbeat until it lands.
func (d *Dispatcher) publishTaskCredentialEnd(log *slog.Logger, h *holding) {
	end := h.proxyEnd
	if end == nil {
		return
	}
	h.proxyEnd = nil
	if end.exp.Add(taskcred.Skew).Before(d.now()) {
		return
	}
	if err := d.sendTaskEnd(end.jti, end.exp); err != nil {
		d.taskEnds.add(*end)
		log.Error("task credential end not published; kept to try again", lib.LogKeyJTI, end.jti, "err", err)
		return
	}
	log.Info("task credential end published", lib.LogKeyJTI, end.jti)
}

// retryTaskEnds tries each kept end again, dropping those past their expiry
// and the skew, and reports whether none is left.
func (d *Dispatcher) retryTaskEnds() bool {
	ends := d.taskEnds.take()
	if len(ends) == 0 {
		return true
	}
	now := d.now()
	var failed []taskCredentialEnd
	for _, e := range ends {
		if e.exp.Add(taskcred.Skew).Before(now) {
			continue
		}
		if err := d.sendTaskEnd(e.jti, e.exp); err != nil {
			failed = append(failed, e)
			continue
		}
		d.log.Info("task credential end published on a retry", lib.LogKeyJTI, e.jti)
	}
	for _, e := range failed {
		d.taskEnds.add(e)
	}
	return len(failed) == 0
}

// taskEndHeartbeatSource is the heartbeat's source: the configured pod
// name, else the host name (a pod's, by default), else a fixed name.
func (d *Dispatcher) taskEndHeartbeatSource() string {
	if d.cfg.PodName != "" {
		return d.cfg.PodName
	}
	if h, err := os.Hostname(); err == nil && h != "" {
		return h
	}
	return taskEndHeartbeatFallbackSource
}

// taskEndHeartbeatLoop publishes the heartbeat at once and then every
// interval until ctx ends, first trying again any end whose publish failed:
// while one is left, the heartbeat is withheld. A publish that fails is
// logged when the failures start and when they stop. On the way out the
// kept ends are tried once more.
func (d *Dispatcher) taskEndHeartbeatLoop(ctx context.Context) {
	every := d.taskEndHeartbeatEvery
	if every <= 0 {
		every = lib.SessionTurnEndHeartbeatInterval
	}
	source := d.taskEndHeartbeatSource()
	t := time.NewTicker(every)
	defer t.Stop()
	failing := false
	for {
		var err error
		if !d.retryTaskEnds() {
			err = errTaskEndsPending
		} else {
			// The send time, taken before the publish, is what the silence
			// is measured from (noteBeat): the revocation process measures
			// from each heartbeat's arrival, which a slow confirm can put
			// before this side's confirmed time.
			sent := d.now()
			err = d.sendTaskEndHeartbeat(source, d.taskEndTerm, sent)
			if err == nil {
				d.noteBeat(sent, d.now())
			}
		}
		switch {
		case err != nil && !failing:
			failing = true
			d.log.Warn("task credential end heartbeat not published; the broker refuses task credentials while it hears none", "err", err)
		case err == nil && failing:
			failing = false
			d.log.Info("task credential end heartbeat published again")
		}
		select {
		case <-ctx.Done():
			if !d.retryTaskEnds() {
				d.log.Error("task credential ends not published before stopping", "count", d.taskEnds.len())
			}
			return
		case <-t.C:
		}
	}
}

var errTaskEndsPending = errors.New("task credential ends are waiting to be published")

// waitPermitHold is why a submission held by permitHeld is shown waiting.
const waitPermitHold = "permit-hold"

// permitHoldMargin is the hold beyond taskcred.Skew. The revocation process
// sets its mark on its own clock when a new term's (or a resumed) heartbeat
// arrives, and refuses an iat before the mark plus the skew. The margin
// covers iat's whole seconds (rounded down), the heartbeat's delivery after
// the server confirms it, and a few seconds of the broker's clock running
// ahead of this one. A larger offset is refused by the broker, not passed,
// and shows as task credentials refused after the hold.
// It also takes the silence the dispatcher reads as a gap below the
// revocation process's (permitSilenceBound), for the delivery delays.
const permitHoldMargin = 5 * time.Second

// permitHoldAfterFirstBeat is how long after the hold's anchor (this term's
// first confirmed heartbeat, or the first after a silence longer than
// permitSilenceBound) a permit-carrying credential may be minted.
const permitHoldAfterFirstBeat = taskcred.Skew + permitHoldMargin

// permitHoldWarnAfter is how long permit tasks may wait with no confirmed
// heartbeat at all before each refusal to offer them is logged at Warn, and
// permitHoldWarnEvery how often, at most.
const (
	permitHoldWarnAfter = time.Minute
	permitHoldWarnEvery = time.Minute
)

// permitSilenceBound is the heartbeat silence, between send times, past
// which the dispatcher takes the revocation process to have gapped: its
// lib.SessionTurnEndHeartbeatStale less permitHoldMargin. The revocation
// process measures the silence between arrivals, and each arrival lags its
// send by a delivery delay that varies; measured between sends, against the
// bound less the margin, the silence here is a gap whenever it is one there
// while the delays of two heartbeats differ by less than the margin.
const permitSilenceBound = lib.SessionTurnEndHeartbeatStale - permitHoldMargin

// noteBeat records a heartbeat sent at sent (before its publish) and
// confirmed by the server at confirmed. The first one, and the first after a
// silence between sends longer than permitSilenceBound (the revocation
// process takes either as a gap and moves its mark), anchors the hold again,
// at the confirmed time: the mark is at the heartbeat's arrival, which is no
// earlier than its send, and permitHoldMargin covers its delivery after the
// confirm.
func (d *Dispatcher) noteBeat(sent, confirmed time.Time) {
	d.beatMu.Lock()
	defer d.beatMu.Unlock()
	last := d.lastBeat.Swap(sent.UnixNano())
	if last == 0 || sent.Sub(time.Unix(0, last)) > permitSilenceBound {
		d.firstBeat.Store(confirmed.UnixNano())
	}
}

// permitHeld reports whether a task whose credential would carry a permit
// waits before it is offered: from this process's start, and again after a
// heartbeat silence, until permitHoldAfterFirstBeat past the anchor
// (noteBeat), so the credential's iat clears the revocation process's mark.
// It also waits while the silence lasts: once the last confirmed heartbeat
// was sent longer than permitSilenceBound ago, the revocation process may
// take the silence as a gap and refuse a credential minted in it for its
// life, so nothing is minted until a heartbeat anchors the hold again.
// Without a signing key nothing is minted and nothing waits; a task with no
// permit never waits.
func (d *Dispatcher) permitHeld(permit bool, now time.Time) bool {
	if !permit || d.mint == nil {
		return false
	}
	d.beatMu.Lock()
	first, last := d.firstBeat.Load(), d.lastBeat.Load()
	d.beatMu.Unlock()
	if first == 0 {
		return true
	}
	if now.Sub(time.Unix(0, last)) > permitSilenceBound {
		return true
	}
	hold := d.permitHold
	if hold == 0 {
		hold = permitHoldAfterFirstBeat
	}
	return now.Before(time.Unix(0, first).Add(hold))
}

// errPermitHeld is a permit-carrying credential permitHeld held after
// admission: at the offer, or at the mint itself (#I-790).
var errPermitHeld = errors.New("the task's permit-carrying credential is held: the task-end heartbeat is silent, or resumed within the hold")

// mintsPermit reports whether h's credential-proxy credential is minted with
// a permit: a permit task on a Job of its own (taskCredentials gives a pool
// pod none).
func mintsPermit(h *holding) bool {
	return h.onJob && carriesPermit(h.changeRequested, h.cluster)
}

// notePermitHeld remembers a permit task held now, forgets those held
// longer ago than a few retry delays, and, while no heartbeat has been
// confirmed for permitHoldWarnAfter since Run started, logs the held tasks
// at Warn, at most every permitHoldWarnEvery.
func (d *Dispatcher) notePermitHeld(taskID string, now time.Time) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.permitHeldTasks == nil {
		d.permitHeldTasks = map[string]time.Time{}
	}
	d.permitHeldTasks[taskID] = now
	forget := time.Duration(waitingForgetAfter) * d.cfg.RetryDelay
	for id, at := range d.permitHeldTasks {
		if now.Sub(at) > forget {
			delete(d.permitHeldTasks, id)
		}
	}
	if d.firstBeat.Load() != 0 || now.Sub(d.started) < permitHoldWarnAfter ||
		(!d.permitHeldWarned.IsZero() && now.Sub(d.permitHeldWarned) < permitHoldWarnEvery) {
		return
	}
	d.permitHeldWarned = now
	ids := make([]string, 0, len(d.permitHeldTasks))
	for id := range d.permitHeldTasks {
		ids = append(ids, id)
	}
	slices.Sort(ids)
	d.log.Warn("permit-carrying tasks are held: waiting for the first confirmed task-end heartbeat since "+d.started.UTC().Format(time.RFC3339),
		"tasks", ids, "since", d.started)
}

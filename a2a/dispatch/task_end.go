package dispatch

import (
	"context"
	"errors"
	"log/slog"
	"os"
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
			err = d.sendTaskEndHeartbeat(source, d.taskEndTerm, d.now())
			if err == nil {
				d.firstBeat.CompareAndSwap(0, d.now().UnixNano())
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

// permitHoldAfterFirstBeat is how long after this term's first heartbeat
// reached the server a permit-carrying credential may be minted:
// taskcred.Skew, the bar the revocation process holds a credential's iat to
// past the mark a new term sets, and a second more, since iat is whole
// seconds and the mark is set when the heartbeat arrives, after the server
// confirms it.
const permitHoldAfterFirstBeat = taskcred.Skew + time.Second

// permitHeld reports whether a task whose credential would carry a permit
// waits before it is offered: from this process's start until
// permitHoldAfterFirstBeat past its first heartbeat, so the credential's iat
// clears the revocation process's mark for this term. Without a signing key
// nothing is minted and nothing waits; a task with no permit never waits.
func (d *Dispatcher) permitHeld(permit bool, now time.Time) bool {
	if !permit || d.mint == nil {
		return false
	}
	first := d.firstBeat.Load()
	if first == 0 {
		return true
	}
	hold := d.permitHold
	if hold == 0 {
		hold = permitHoldAfterFirstBeat
	}
	return now.Before(time.Unix(0, first).Add(hold))
}

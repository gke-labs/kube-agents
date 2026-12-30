package dispatch

import (
	"sort"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// waitingForgetAfter is how many retry delays a waiting entry outlives its
// last redelivery before the health line forgets it (the task was settled
// some other way, or its durable is gone).
const waitingForgetAfter = 3

// Health is the dispatcher's state at one moment, as the health line logs
// it.
type Health struct {
	// Running is every task a worker accepted (its lease is written), by
	// profile.
	Running map[string]int
	// Offering is every task out on offer to a pod that has not accepted
	// yet, by profile. A submission re-offered after no worker took it is
	// also in Waiting and NoWorker meanwhile.
	Offering map[string]int
	// Waiting is the submissions waiting, over a cap or for a free worker,
	// by durable.
	Waiting map[string]int
	// NoWorker is the part of Waiting that no free worker took (the pool
	// had no free pod, or none accepted), by durable.
	NoWorker map[string]int
	// Breaker is the part of Waiting a breaker holds, open or half open,
	// by durable, and HandOffFailed the part whose hand-off errored (a
	// lease that couldn't be written, or an unattended task's Job that
	// couldn't be launched or read), retried each delay.
	Breaker       map[string]int
	HandOffFailed map[string]int
	// PermitHeld is the part of Waiting held at this dispatcher's start, or
	// after a silence of its task-end heartbeat, until a permit-carrying
	// credential minted now would clear the revocation process's mark
	// (permitHeld), by durable.
	PermitHeld map[string]int
	// OldestWait is the longest a waiting submission has been queued, by
	// durable.
	OldestWait map[string]time.Duration
	// Stalled are the durables with a submission waiting longer than
	// StallAfter and no admission from them in that time: what a
	// cross-chain admission cycle looks like until the deadlines end it, or
	// a pool with no ready worker (every wait in NoWorker).
	Stalled []string
	// DroppedAnswers counts worker answers for tasks they don't hold that
	// were dropped over a pod's budget, since start.
	DroppedAnswers int64
	// SupervisorGiveUps counts profile tasks settled without a terminal on a
	// latched install (#5301): the six-token terminal refused by the server's
	// permissions for DroppedTerminalGiveUp (a grant that never reached this
	// connection). Each is logged at Error as ReasonTerminalUnpublished.
	SupervisorGiveUps int64
	// OpenBreakers are the (profile, tier) pairs, as profile/tier, whose
	// breaker is open, holding every new submission queued, and
	// HalfOpenBreakers those past the cooldown, trying one task at a time
	// and holding the rest (breaker.go).
	OpenBreakers     []string
	HalfOpenBreakers []string
	// StopStream is why the dispatcher can't read the stop stream, or ""
	// (stop.go): while it is set, a stop counts only if heard live.
	StopStream string
	// JobAdmission is the latest refusal of a Job by the dispatcher Job
	// admission policy for a task still queued, or "" (job.go).
	JobAdmission string
}

func (d *Dispatcher) noteWaiting(hk holdKey, queued time.Time, why string) {
	now := d.now()
	if queued.IsZero() {
		queued = now
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	w, ok := d.waiting[hk]
	if !ok {
		w = waiting{durable: lib.ProfileDurableName(hk.profile, hk.tier, hk.kind), queued: queued}
	}
	w.lastSeen, w.why = now, why
	d.waiting[hk] = w
}

// Slot holders by kind and side, as overCapReport names them (#8864).
const (
	holdingInteractive      = "interactive"
	holdingUnattended       = "unattended"
	holdingChildInteractive = "child of an interactive chain"
	holdingChildUnattended  = "child of an unattended chain"
	holdingScriptShare      = "script-share run"
)

// overCapReport is, for the over-cap stalled durables, the cap each one's
// oldest waiting submission was last refused by (reserve's names: profile
// concurrency, the script share, install ceiling, or the free slots reserved
// for other kinds),
// and the tasks holding slots, counted by kind and side.
func (d *Dispatcher) overCapReport(durables []string) (map[string]string, map[string]int) {
	stalled := make(map[string]bool, len(durables))
	for _, durable := range durables {
		stalled[durable] = true
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	caps := map[string]string{}
	oldest := map[string]time.Time{}
	for _, w := range d.waiting {
		if !stalled[w.durable] || w.why == "" || w.why == ReasonNoWorker || w.why == waitHandOffFailed || w.why == waitBreaker || w.why == waitPermitHold {
			continue
		}
		if at, seen := oldest[w.durable]; !seen || w.queued.Before(at) {
			oldest[w.durable], caps[w.durable] = w.queued, w.why
		}
	}
	held := map[string]int{}
	for _, h := range d.active {
		switch {
		case h.inScriptShare:
			held[holdingScriptShare]++
		case h.kind == lib.SubmitKindChild && h.unattendedChain:
			held[holdingChildUnattended]++
		case h.kind == lib.SubmitKindChild:
			held[holdingChildInteractive]++
		case h.unattended:
			held[holdingUnattended]++
		default:
			held[holdingInteractive]++
		}
	}
	return caps, held
}

// offeringWaiting is a reserved submission's waiting entry as its offer
// round starts. Waiting over a cap ends there: the slot is taken. Waiting
// for a worker doesn't, nor waiting on a hand-off that keeps failing: until a
// pod accepts, the submission still waits, and the health line keeps saying
// so through the round.
func (d *Dispatcher) offeringWaiting(hk holdKey) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if w, ok := d.waiting[hk]; ok && w.why != ReasonNoWorker && w.why != waitHandOffFailed {
		delete(d.waiting, hk)
	}
}

func (d *Dispatcher) clearWaiting(hk holdKey) {
	d.mu.Lock()
	defer d.mu.Unlock()
	delete(d.waiting, hk)
	delete(d.jobRefusals, hk)
	delete(d.heldNoticed, hk)
}

// Health reports the current state.
func (d *Dispatcher) Health() Health {
	now := d.now()
	d.mu.Lock()
	defer d.mu.Unlock()
	h := Health{Running: map[string]int{}, Offering: map[string]int{}, Waiting: map[string]int{}, NoWorker: map[string]int{}, Breaker: map[string]int{}, HandOffFailed: map[string]int{}, PermitHeld: map[string]int{},
		OldestWait: map[string]time.Duration{}, DroppedAnswers: d.droppedAnswers.Load(), SupervisorGiveUps: d.supervisorGiveUps.Load()}
	// offering is the tasks out on offer: a waiting entry for one is not
	// forgotten while its offer round runs, however long the accept
	// timeouts make it.
	offering := map[holdKey]bool{}
	for _, a := range d.active {
		if a.confirmed {
			h.Running[a.profile]++
			continue
		}
		h.Offering[a.profile]++
		offering[a.key()] = true
	}
	forget := time.Duration(waitingForgetAfter) * d.cfg.RetryDelay
	for hk, w := range d.waiting {
		if now.Sub(w.lastSeen) > forget && !offering[hk] {
			delete(d.waiting, hk)
			continue
		}
		h.Waiting[w.durable]++
		switch w.why {
		case ReasonNoWorker:
			h.NoWorker[w.durable]++
		case waitBreaker:
			h.Breaker[w.durable]++
		case waitHandOffFailed:
			h.HandOffFailed[w.durable]++
		case waitPermitHold:
			h.PermitHeld[w.durable]++
		}
		if age := now.Sub(w.queued); age > h.OldestWait[w.durable] {
			h.OldestWait[w.durable] = age
		}
	}
	// A hold notice's mark goes with its task: one neither waiting (its
	// entry just forgotten, or cleared) nor held here has left the queue.
	for hk := range d.heldNoticed {
		if _, waiting := d.waiting[hk]; !waiting && d.active[hk] == nil {
			delete(d.heldNoticed, hk)
		}
	}
	for durable, oldest := range h.OldestWait {
		if oldest > d.cfg.StallAfter && now.Sub(d.lastAdmit[durable]) > d.cfg.StallAfter {
			h.Stalled = append(h.Stalled, durable)
		}
	}
	sort.Strings(h.Stalled)
	h.OpenBreakers, h.HalfOpenBreakers = d.breakers.open(now)
	h.StopStream = d.stopStreamReport()
	h.JobAdmission = d.jobAdmissionLocked(offering)
	return h
}

func (d *Dispatcher) logHealth() {
	h := d.Health()
	d.log.Info("dispatcher health", "running", h.Running, "offering", h.Offering, "waiting", h.Waiting, "noWorker", h.NoWorker, "permitHeld", h.PermitHeld,
		"oldestWait", h.OldestWait, "droppedAnswers", h.DroppedAnswers, "supervisorGiveUps", h.SupervisorGiveUps)
	if h.JobAdmission != "" {
		d.log.Warn(jobRefusedHint, "err", h.JobAdmission)
	}
	if h.StopStream != "" {
		d.log.Warn("the stop stream can't be read; a stop counts only if heard live", "err", h.StopStream)
	}
	var overCap, noWorker, held, failing, permit []string
	for _, durable := range h.Stalled {
		switch h.Waiting[durable] {
		case h.NoWorker[durable]:
			noWorker = append(noWorker, durable)
		case h.Breaker[durable]:
			held = append(held, durable)
		case h.HandOffFailed[durable]:
			failing = append(failing, durable)
		case h.PermitHeld[durable]:
			permit = append(permit, durable)
		default:
			overCap = append(overCap, durable)
		}
	}
	if len(overCap) > 0 {
		// Which cap holds each, and what holds the slots: the operator reads
		// whether one chain is holding them while it works, or something is
		// stuck. Nothing here detects a cycle, so the line doesn't claim one.
		caps, holders := d.overCapReport(overCap)
		d.log.Warn("admission stalled: submissions waiting over a cap with no admission; they wait until the tasks holding the slots end, at the latest at their parents' deadlines",
			"durables", overCap, "caps", caps, "holding", holders, "stallAfter", d.cfg.StallAfter)
	}
	if len(noWorker) > 0 {
		d.log.Warn("admission stalled: no ready worker took a submission; check the pool's pods",
			"durables", noWorker, "stallAfter", d.cfg.StallAfter)
	}
	if len(failing) > 0 {
		d.log.Warn("admission stalled: every waiting submission's hand-off keeps failing (the lease can't be written, or an unattended task's Job can't be launched or read); check the bus and the lease bucket, or the Job (quota, RBAC, admission policy)",
			"durables", failing, "stallAfter", d.cfg.StallAfter)
	}
	if len(permit) > 0 {
		d.log.Warn("admission stalled: every waiting submission carries a permit and waits for a confirmed task-end heartbeat",
			"durables", permit, "stallAfter", d.cfg.StallAfter)
	}
	if len(held) > 0 {
		d.log.Warn("admission stalled: a breaker holds every waiting submission", "durables", held, "stallAfter", d.cfg.StallAfter)
	}
	if len(h.OpenBreakers) > 0 || len(h.HalfOpenBreakers) > 0 {
		d.log.Warn("breakers holding new submissions queued where tasks kept losing their workers",
			"open", h.OpenBreakers, "halfOpen", h.HalfOpenBreakers)
	}
}

// Ready reports whether the dispatcher is serving: Run holds its accept and
// lease subscriptions, and every durable the current config derives is bound.
// When it isn't, the string says what is missing. A durable the operator
// hasn't created yet, or one the grants don't cover, keeps it unready, so a
// config the dispatcher can't fully serve shows on the pod and not only in
// the log.
func (d *Dispatcher) Ready() (bool, string) {
	if !d.running.Load() {
		return false, "not serving yet"
	}
	cfg := d.src.Config()
	d.mu.Lock()
	defer d.mu.Unlock()
	var unbound []string
	for _, p := range cfg.Profiles {
		for _, dur := range p.DerivedDurables() {
			if d.subs[dur.Name] == nil {
				unbound = append(unbound, dur.Name)
			}
		}
	}
	if len(unbound) > 0 {
		sort.Strings(unbound)
		return false, "durables not bound yet: " + strings.Join(unbound, ", ")
	}
	return true, ""
}

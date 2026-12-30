package dispatch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	// The dispatcher's wildcard subscriptions on every worker's answers:
	// a2a.dispatch.<profile>.<tier>.<pod>.accept|lease.
	acceptWildcard = "a2a.dispatch.*.*.*.accept"
	leaseWildcard  = "a2a.dispatch.*.*.*.lease"
	// answerTokens is the token count of an accept or lease subject.
	answerTokens = 6
	// logKeyKind is the log key of a task's submission kind. The other
	// keys of a task line are lib's (lib.LogKeyTask and its siblings).
	logKeyKind = "kind"

	// ticksPerRenewal is how often a hold checks its lease and deadline,
	// per renewal interval.
	ticksPerRenewal = 4
	// minTick floors that check interval.
	minTick = 10 * time.Millisecond
	// kvOpTimeout bounds one lease-bucket operation.
	kvOpTimeout = 5 * time.Second
	// renewalBuffer is how many renewals a hold may have unread.
	renewalBuffer = 16
	// settleRetry paces retries of a terminal publish or an ack that
	// failed: the task's outcome is decided, only its delivery is owed.
	settleRetry = 500 * time.Millisecond
	// ackConfirmWindow bounds the retries of an ack the server hasn't
	// confirmed; past it the tombstone already written answers the
	// redelivery.
	ackConfirmWindow = time.Minute
	// shutdownWait bounds Run's wait for handlers to return on shutdown.
	shutdownWait = 10 * time.Second
	// The abandon reasons.
	abandonDeadline     = "deadline exceeded"
	abandonWithdrawn    = "offer withdrawn: the accept came after the dispatcher stopped waiting"
	abandonTimedOut     = "offer withdrawn: no accept within the accept window"
	abandonLeaseExpired = "lease expired: the dispatcher heard no renewal in time"
	// abandonTierEnded is the abandon reason sent a worker whose task's tier
	// an administrator ended the drain of (#5850).
	abandonTierEnded    = "the tier's drain was ended by an administrator"
	abandonStopping     = "offer withdrawn: the dispatcher is stopping"
	abandonUnrecorded   = "offer withdrawn: the dispatcher could not record the lease"
	abandonNoCredential = "offer withdrawn: the dispatcher could not mint the task's credentials"
	// abandonPermitHeld is the abandon reason sent a pod whose accepted
	// offer's write permit permitHeld held at the mint.
	abandonPermitHeld = "offer withdrawn: the task's write credential is held while the dispatcher's task-end heartbeat is silent or has just resumed"

	// Answers a worker sends for a task this dispatcher doesn't hold for it
	// (an accept no offer waits on, a renewal for a task not confirmed to
	// that pod) cost a KV read, an abandon or a log line each, and the pod
	// picks the task id. A pod runs one task at a time, so a legitimate one
	// sends a few such answers at most (a late accept, the renewals between
	// a restart and its submission's redelivery); each pod gets
	// unknownAnswersPerWindow per unknownAnswerWindow and the rest are
	// dropped and counted. Its warnings are logged at most once per
	// unknownAnswerLogEvery.
	unknownAnswerWindow     = time.Second
	unknownAnswersPerWindow = 4
	unknownAnswerLogEvery   = 10 * time.Second
	// orphanLookups caps the concurrent lease-bucket lookups for renewals
	// of tasks not held here, across all pods.
	orphanLookups = 8
	// verifiedFor is how long an admission's verifier permit is reused for
	// the same submission's retries over a cap: long enough to spare the
	// verifier a call per retry delay, short enough that a revoked grant
	// stops admitting soon.
	verifiedFor = time.Minute
	// reportAfterStop is how long a refusal already recorded keeps trying
	// to publish its terminal after the dispatcher starts stopping (inside
	// shutdownWait).
	reportAfterStop = 5 * time.Second
	// tombstoneMargin is how long past the submit stream's retention a
	// tombstone is kept: a replay can come no later than the retention, and
	// the margin covers a clock or a stream's age check running late.
	tombstoneMargin = time.Hour
)

// errWatchEnded is a lease-bucket watch that closed before its initial
// values were all read.
var errWatchEnded = errors.New("the lease watch ended before its initial values")

// The kinds a profile's submissions come in; one durable per tier each.
var submitKinds = []string{lib.SubmitKindTop, lib.SubmitKindChild}

// holdKey names one held submission. A task id is unique only within its
// (profile, tier, kind) durable, so in-flight state is keyed by all four.
type holdKey struct{ profile, tier, kind, taskID string }

// holding is one task this dispatcher holds: offered to a pod, running on
// it, or re-adopted after a restart. It is counted against the caps from
// the moment it is reserved until it is settled.
type holding struct {
	profile, tier, kind, taskID string
	// spanParent is the span context of the delivery that took the task (its
	// handle's, or its adoption's), which the task's own span is recorded
	// under once it settles (recordTaskSpan): the first delivery's span, or,
	// for a later delivery, which starts none, the gateway's submit span, or
	// none at all when the envelope had no traceparent.
	spanParent trace.SpanContext
	// proxyJTI is the id of the credential-proxy credential its confirm
	// carried, the task credential the broker records under jti, for the
	// task's span; empty without a signing key.
	proxyJTI string
	// proxyEnd is that credential's end, when it carries a write permit
	// (noteProxyCredential): published once the task ends
	// (publishTaskCredentialEnd), then cleared. Nil for a task re-adopted
	// after a restart, whose credential this process did not mint.
	proxyEnd   *taskCredentialEnd
	unattended bool
	// unattendedChain is a child below an unattended trigger's run: its
	// requester is the trigger's (capability.TriggerRequesterBackend), which
	// the gateway copies down the whole chain. reserve keeps it off the
	// interactive reserve (#8864). A child re-adopted after a restart counts
	// as one too, its submission not being read again: unknown keeps off the
	// slots people need.
	unattendedChain bool
	// inScriptShare is a top-level script run reserve placed in the script
	// share (#9351): it counts against its profile's concurrency and the
	// share, never the ceiling. A task re-adopted after a restart is placed
	// there again when its lease record says it was (LeaseRecord.ScriptShare)
	// and the config still has a share; otherwise it counts on the ceiling.
	inScriptShare bool
	// onJob is a task run on a Job of its own (job.go), whose Job endJob
	// deletes; a pool task has none.
	onJob bool
	// permitJob is a permit-carrying task's own Job at a tier whose runner
	// is its warm pool (#5646). That tier's breaker guards the pool, so this
	// task never waits on it, is never its probe, and its end or lost worker
	// never opens or closes it.
	permitJob bool
	// lease and renew are what the task was offered (or, re-adopted, what
	// its record shows): a config change never moves them.
	lease, renew time.Duration
	// cluster is the cluster admission checked the task against, nil when
	// it names none: the target of its credential-proxy token (#3889).
	cluster *taskcred.Target
	// changeRequested is the submission's ChangeRequested: whether its
	// credential-proxy token carries the vcs:proposal-create permit (#3993).
	changeRequested bool
	// trigger is the trigger the verifier found equal to the grant's, nil
	// when the submission names none: its credential-proxy token carries it
	// (#4685), and a built-in trigger with no cluster at the unattended tier
	// is what makes that token a report credential (#5619).
	trigger *taskcred.Trigger
	// claims are the run claims the verifier compared with the grant's
	// (#4685, Track 7), none when it didn't or the submission named none:
	// its credential-proxy token carries them, beside the trigger.
	claims runClaims
	// childScript is the child script (#8282) the verifier compared with the
	// grant's, "" for none: only a cluster task's credential-proxy token
	// carries it.
	childScript string
	// script is the helper script the task runs, resolved at admission from
	// the profile's spec.scripts (#5622), nil for a model task. The confirm
	// carries it.
	script *lib.DispatchScript
	// repositoryReads is the profile's spec.repositoryReads (#8290) as
	// admission read it: with it, a read-tier task naming no cluster and no
	// trigger is minted a repository-read credential (repoReadTask).
	repositoryReads bool

	// Guarded by Dispatcher.mu. pod is set from the offer on, so a pod
	// with an offer out is busy before anything is written; confirmed is
	// set once the lease record is written and the confirm sent, and only
	// then are the pod's renewals this task's. settled says the task's
	// outcome was acked, for a second delivery waiting on done.
	pod       string
	confirmed bool
	settled   bool
	// probe is the epoch of the half-open breaker this task was reserved
	// under, as the one task tried at a time, or 0 (breaker.go).
	probe int
	// correlation is the submission's correlationId: the user interaction
	// it serves, which its children carry too (breaker.go's probe family).
	correlation string
	// stopRequested is a stop record for the task (stop.go); stopc, made
	// when hold starts, wakes hold for it.
	stopRequested bool
	stopc         chan struct{}
	// tierEnded is an administrator ending the drain of this task's tier
	// (syncEndingTiers, #5850): the hold ends the task at once, and so does
	// runJob for a task whose Job is still starting (#6134).
	tierEnded bool
	// end is the end label of the terminal the dispatcher decided for the
	// task (publishTerminalRetry), set whether the terminal landed or was
	// given up on, and "" when the dispatcher decided none (a final
	// renewal): settle counts it. The goroutine that holds the task writes
	// it and settles it.
	end string
	// workerState is the state the worker's final renewal named, "" when it
	// named none: counted under its own label and read by nothing else.
	workerState lib.TaskState

	renewals chan renewal
	done     chan struct{}
	// finalQueued keeps a flood of final renewals to one waiting goroutine.
	finalQueued atomic.Bool
}

func (h *holding) key() holdKey { return holdKey{h.profile, h.tier, h.kind, h.taskID} }

// answerBudget is one pod's allowance of answers for tasks it doesn't hold.
type answerBudget struct {
	window  time.Time
	n       int
	lastLog time.Time
	dropped int
}

// releasedFinal is a final renewal heard while no hold had its task: when,
// and the state it named (LeaseRenewal.State), for the re-adoption that
// settles it.
type releasedFinal struct {
	at    time.Time
	state lib.TaskState
}

// renewal is a renewal from the pod the subject names, with the state a
// final one carries (LeaseRenewal.State), "" when it names none.
type renewal struct {
	pod   string
	final bool
	state lib.TaskState
}

type offerKey struct{ profile, tier, pod, taskID string }

// bindBackoff is when a durable's bind is next tried, and the delay after.
type bindBackoff struct {
	next  time.Time
	delay time.Duration
}

// waiting is a submission over a cap, remembered for the health line.
type waiting struct {
	durable  string
	queued   time.Time
	lastSeen time.Time
	why      string
}

// Dispatcher is the profile dispatcher. New builds it; Run runs it.
type Dispatcher struct {
	cfg      Config
	bus      *lib.Client
	src      Source
	pool     Pool
	verifier Verifier
	log      *slog.Logger
	now      func() time.Time
	// onSend, set (tests only), sees each dispatch message just before it is
	// published, in the order the dispatcher sends them.
	onSend func(subject string, msg lib.DispatchMessage)
	// mint signs one task credential with the task-signing key, and
	// taskKeys is that key's public half, which the dispatcher reads back
	// each credential it mints with. mint is nil with no key: confirms then
	// carry no credentials. taskMaxLifetime caps their expiry.
	mint            func(taskcred.Claims, taskcred.UnattendedMode) (string, error)
	taskKeys        []string
	taskMaxLifetime time.Duration

	mu      sync.Mutex
	started time.Time
	active  map[holdKey]*holding
	offers  map[offerKey]chan lib.DispatchAccept
	waiting map[holdKey]waiting
	// heldNoticed is the held submissions whose hold notice is on their
	// task (sayHeld): one per hold, kept in memory, so a restart may say it
	// once more. Health prunes it of tasks neither waiting nor held.
	heldNoticed map[holdKey]bool
	lastAdmit   map[string]time.Time
	// released is the lease keys of tasks whose final renewal came while no
	// hold here had them, by when and the state the renewal named: settled,
	// not failed, when the submission comes back, with that state counted.
	released map[string]releasedFinal
	// verified is the verifier's last permit for a waiting submission:
	// when, and for which ref and target.
	verified map[holdKey]permit
	// answers is each pod's budget of answers for tasks it doesn't hold,
	// by <profile>.<tier>.<pod>.
	answers map[string]*answerBudget
	// orphanBusy is the lease keys with a lookup in flight (".final"
	// appended for a final renewal's), and orphanSem bounds how many run.
	orphanBusy map[string]bool
	orphanSem  chan struct{}
	subs       map[string]lib.HeldSubscription
	binding    map[string]bool
	draining   []lib.HeldSubscription
	// granted is the durables, and grantedProfiles the profiles (their
	// `.supervisor` publish), the current connection's grants cover: the callout
	// fixes a principal's grants per connection, from the config the
	// operator rendered when it connected. A config listing a durable or a
	// profile outside them needs a reconnect first.
	granted         map[string]bool
	grantedProfiles map[string]bool
	// bindRetry paces the retries of durables that failed to bind.
	bindRetry map[string]bindBackoff
	// regrants is each connection's regrant state: one slot for the single
	// connection, or one per bucket connection (UseBuckets, #5381), so a
	// profile change reconnects only its own bucket and a bucket's cooldown
	// holds back no other.
	regrants   []*regrantSlot
	reconnects atomic.Int64
	// buckets are the bucket connections, indexed by lib.DispatcherBucket,
	// when the callout splits the dispatcher's grants (#5381); nil when
	// every grant rides bus.
	buckets []*lib.Client
	// bg is Run's background work (a regrant, a sweep), waited for on the
	// way out.
	bg sync.WaitGroup
	// droppedAnswers counts answers dropped over a pod's budget.
	droppedAnswers atomic.Int64
	// supervisorGiveUps counts profile tasks settled without a terminal on a
	// latched install (terminalGivenUp, #5301).
	supervisorGiveUps atomic.Int64
	// metrics counts and times each task end for the metrics listener
	// (metrics.go).
	metrics *Metrics
	// refusals hears the server refusing a terminal publish for the
	// connection's permissions, the one failure terminalGivenUp's bound
	// counts.
	refusals publishRefusals
	// publishAck, set (tests only), stands in for lib.Client.PublishAck on
	// the terminal's publishes.
	publishAck func(ctx context.Context, c *lib.Client, subject string, env *lib.Envelope) (uint64, bool, error)
	// running is set while Run holds its answer subscriptions.
	running atomic.Bool
	// breakers hold back a (profile, tier) whose tasks keep losing their
	// workers (breaker.go), and jobs runs unattended tasks (job.go).
	breakers *breakers
	jobs     JobRunner
	// stopSubs is the live subscription to each profile's stop subject, and
	// stopped the stops heard live, by profile/task (stop.go).
	stopSubs map[string]lib.Subscription
	stopped  map[string]time.Time
	// stopStreamErr is why each connection slot's last read of the stop
	// stream failed (no entry once one succeeds), and stopReadRetry when
	// each slot may read it again (stop.go): per slot, so one bucket's
	// failed read holds back no other bucket's catch-up, and one bucket's
	// good read clears no other bucket's failure.
	stopStreamErr map[int]string
	stopReadRetry map[int]time.Time
	// jobRefusals is each queued task's last refusal of its Job by the
	// admission policy (job.go): none once a Job is admitted, and a task's
	// goes once it no longer waits (#8159).
	jobRefusals map[holdKey]jobRefusal

	// taskEnds is the task credential ends whose publish failed
	// (task_end.go). publishTaskEnd and publishTaskEndHeartbeat, set (tests
	// only), stand in for bus's publishes on lib.TaskCredentialEndSubject;
	// taskEndHeartbeatEvery paces the heartbeat (zero is
	// lib.SessionTurnEndHeartbeatInterval), and taskEndTerm is its term,
	// the process start in Unix nanoseconds.
	taskEnds                taskEnds
	publishTaskEnd          func(jti string, exp time.Time) error
	publishTaskEndHeartbeat func(source string, term uint64, now time.Time) error
	taskEndHeartbeatEvery   time.Duration
	taskEndTerm             uint64
	// firstBeat is when this term's first heartbeat reached the server, or
	// the first after a silence (noteBeat)
	// (Unix nanoseconds, 0 before), and permitHold how long after it a
	// permit-carrying task waits (permitHeld; zero is
	// permitHoldAfterFirstBeat; tests shorten it).
	firstBeat  atomic.Int64
	permitHold time.Duration
	// lastBeat is when the latest confirmed heartbeat was sent, taken
	// before its publish, for noteBeat's silence. It keeps its monotonic
	// reading, so the silence is not moved by a wall-clock step; guarded by
	// beatMu. permitHeldTasks are the permit tasks held lately, by task id,
	// and permitHeldWarned when they were last logged at Warn
	// (notePermitHeld); guarded by mu.
	lastBeat time.Time
	// beatMu guards lastBeat, and makes noteBeat's update of lastBeat and
	// firstBeat, and permitHeld's read of both, one step each: a reader
	// between the two stores, as a silence ends, would see the silence over
	// and the old anchor, and let a permit task through the revocation
	// process's new mark.
	beatMu           sync.Mutex
	permitHeldTasks  map[string]time.Time
	permitHeldWarned time.Time
}

// regrantSlot is one connection's regrant state.
type regrantSlot struct {
	// notBefore holds off another round of reconnects after one that left
	// a durable unbindable.
	notBefore time.Time
	// regranting is set while a regrant runs, off the Run loop.
	regranting atomic.Bool
	// reconnects counts the reconnects config changes cost this connection.
	reconnects atomic.Int64
}

// UseBuckets moves every per-profile subject (the durables, the stop
// subscriptions and reads, the supervisor terminal) onto bucket connections,
// one per lib.DispatcherBucket, which the callout grants per bucket (#5381).
// bus keeps the rest. Call it before Run, with exactly lib.DispatcherBuckets
// connected clients in bucket order.
func (d *Dispatcher) UseBuckets(clients []*lib.Client) error {
	if d.running.Load() {
		return errors.New("dispatch: UseBuckets after Run")
	}
	if len(clients) != lib.DispatcherBuckets {
		return fmt.Errorf("dispatch: %d bucket connections, want %d", len(clients), lib.DispatcherBuckets)
	}
	for i, c := range clients {
		if c == nil {
			return fmt.Errorf("dispatch: bucket connection %d is nil", i)
		}
	}
	d.buckets = clients
	d.regrants = make([]*regrantSlot, len(clients))
	for i := range d.regrants {
		d.regrants[i] = &regrantSlot{}
	}
	return nil
}

// slotOf is the connection slot a profile's grants ride on.
func (d *Dispatcher) slotOf(profile string) int {
	if d.buckets == nil {
		return 0
	}
	return lib.DispatcherBucket(profile)
}

// busFor is the connection a profile's per-profile subjects go over.
func (d *Dispatcher) busFor(profile string) *lib.Client {
	if d.buckets == nil {
		return d.bus
	}
	return d.buckets[lib.DispatcherBucket(profile)]
}

// busForSlot is the connection in slot i.
func (d *Dispatcher) busForSlot(i int) *lib.Client {
	if d.buckets == nil {
		return d.bus
	}
	return d.buckets[i]
}

// New builds a dispatcher on bus. src is the install config, pool the
// workers it may offer to, verifier the profile.run check (a nil one refuses
// every submission).
func New(cfg Config, bus *lib.Client, src Source, pool Pool, verifier Verifier, log *slog.Logger) (*Dispatcher, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	if bus == nil || src == nil || pool == nil {
		return nil, errors.New("dispatch.New: bus, source and pool are required")
	}
	if log == nil {
		log = slog.Default()
	}
	var mint func(taskcred.Claims, taskcred.UnattendedMode) (string, error)
	var taskKeys []string
	if key := cfg.TaskSigningKey; key != nil {
		pub, err := key.PublicKey()
		if err != nil {
			return nil, fmt.Errorf("dispatch.New: the task-signing key: %w", err)
		}
		mint = func(c taskcred.Claims, unattended taskcred.UnattendedMode) (string, error) {
			return taskcred.MintWith(key, c, unattended)
		}
		taskKeys = []string{pub}
	}
	maxLifetime := cfg.TaskCredentialMaxLifetime
	if maxLifetime == 0 {
		maxLifetime = authcallout.DefaultTaskCredentialMaxLifetime
	}
	return &Dispatcher{
		cfg: cfg, bus: bus, src: src, pool: pool, verifier: verifier, log: log, now: time.Now,
		mint: mint, taskKeys: taskKeys, taskMaxLifetime: maxLifetime,
		taskEndTerm: uint64(processStart.UnixNano()),
		metrics:     NewMetrics(),
		active:      map[holdKey]*holding{},
		offers:      map[offerKey]chan lib.DispatchAccept{},
		waiting:     map[holdKey]waiting{},
		heldNoticed: map[holdKey]bool{},
		lastAdmit:   map[string]time.Time{},
		released:    map[string]releasedFinal{},
		verified:    map[holdKey]permit{},
		answers:     map[string]*answerBudget{},
		orphanBusy:  map[string]bool{},
		orphanSem:   make(chan struct{}, orphanLookups),
		subs:        map[string]lib.HeldSubscription{},
		binding:     map[string]bool{},
		granted:     map[string]bool{},

		grantedProfiles: map[string]bool{},
		regrants:        []*regrantSlot{{}},
		bindRetry:       map[string]bindBackoff{},
		breakers:        newBreakers(),
		stopSubs:        map[string]lib.Subscription{},
		stopped:         map[string]time.Time{},
	}, nil
}

// Run binds the durables and the answer subjects, then serves until ctx
// ends. On the way out it stops every hold without settling it: each held
// submission goes back to the stream at once, its lease record kept, for
// the next instance to re-adopt.
func (d *Dispatcher) Run(ctx context.Context) error {
	d.mu.Lock()
	d.started = d.now()
	// The connection was made against the config as it stands now.
	for _, p := range d.src.Config().Profiles {
		d.grantedProfiles[p.Name] = true
		for _, dur := range p.DerivedDurables() {
			d.granted[dur.Name] = true
		}
	}
	d.mu.Unlock()
	acceptSub, err := d.bus.SubscribeCore(acceptWildcard, d.onAccept)
	if err != nil {
		return fmt.Errorf("subscribe %s: %w", acceptWildcard, err)
	}
	defer acceptSub.Stop()
	leaseSub, err := d.bus.SubscribeCore(leaseWildcard, d.onRenewal)
	if err != nil {
		return fmt.Errorf("subscribe %s: %w", leaseWildcard, err)
	}
	defer leaseSub.Stop()
	d.running.Store(true)
	defer d.running.Store(false)
	if d.mint != nil {
		// The heartbeat outlives the holds: it stops after shutdown has
		// waited for them, so an end a stopping hold could not publish is
		// tried again first.
		hbCtx, hbStop := context.WithCancel(context.WithoutCancel(ctx))
		hbDone := make(chan struct{})
		go func() {
			defer close(hbDone)
			d.taskEndHeartbeatLoop(hbCtx)
		}()
		defer func() {
			hbStop()
			<-hbDone
		}()
	}

	d.syncBindings(ctx)
	d.syncStops()
	d.syncEndingTiers()
	defer d.stopAllStops()
	refresh := time.NewTicker(d.cfg.RefreshInterval)
	defer refresh.Stop()
	health := time.NewTicker(d.cfg.HealthInterval)
	defer health.Stop()
	sweep := time.NewTicker(d.cfg.SweepInterval)
	defer sweep.Stop()
	var sweeping, rechecking atomic.Bool
	for {
		select {
		case <-ctx.Done():
			d.shutdown()
			return nil
		case <-refresh.C:
			d.syncBindings(ctx)
			d.syncStops()
			d.syncEndingTiers()
			// The stream reads run off the loop, one pass at a time.
			if rechecking.CompareAndSwap(false, true) {
				d.bg.Add(1)
				go func() {
					defer d.bg.Done()
					defer rechecking.Store(false)
					d.recheckStops(ctx)
				}()
			}
		case <-health.C:
			d.logHealth()
		case <-sweep.C:
			d.prune()
			// The sweep's bucket reads run off the loop, one at a time.
			if sweeping.CompareAndSwap(false, true) {
				d.bg.Add(1)
				go func() {
					defer d.bg.Done()
					defer sweeping.Store(false)
					d.sweep(ctx)
				}()
			}
		}
	}
}

func (d *Dispatcher) shutdown() {
	d.mu.Lock()
	subs := append([]lib.HeldSubscription(nil), d.draining...)
	for _, s := range d.subs {
		subs = append(subs, s)
	}
	d.mu.Unlock()
	for _, s := range subs {
		s.Stop()
	}
	wctx, cancel := context.WithTimeout(context.Background(), shutdownWait)
	defer cancel()
	for _, s := range subs {
		if err := s.Wait(wctx); err != nil {
			d.log.Warn("dispatcher shutdown: a hold did not return in time", "err", err)
		}
	}
	bgDone := make(chan struct{})
	go func() { d.bg.Wait(); close(bgDone) }()
	select {
	case <-bgDone:
	case <-wctx.Done():
		d.log.Warn("dispatcher shutdown: a regrant or sweep did not return in time")
	}
}

// syncBindings brings the bound durables in line with the config. A
// durable the config adds outside the current connection's grants first
// costs a reconnect (regrant), since grants are fixed per connection; the
// regrant runs off the Run loop, so its backoff never holds up the other
// durables' binds or the health line. Every
// granted durable not bound yet is bound on its own goroutine (a durable
// the operator hasn't created yet retries for the lib's bind window, and
// must not hold up the rest). A bound durable the config no longer lists
// has its intake stopped, with no reconnect: a profile absent from the
// config has no durables to read, and tasks already held from it run to
// their end.
func (d *Dispatcher) syncBindings(ctx context.Context) {
	cfg := d.src.Config()
	want := map[string]string{} // durable name -> profile
	durables := map[string]lib.DispatchDurable{}
	// What each connection slot lacks a grant for: one slot, or one per
	// bucket, so only the buckets whose profiles changed reconnect.
	added := map[int][]string{}
	addedProfiles := map[int][]string{}
	d.mu.Lock()
	for _, p := range cfg.Profiles {
		slot := d.slotOf(p.Name)
		if !d.grantedProfiles[p.Name] {
			addedProfiles[slot] = append(addedProfiles[slot], p.Name)
		}
		for _, dur := range p.DerivedDurables() {
			want[dur.Name], durables[dur.Name] = p.Name, dur
			if !d.granted[dur.Name] {
				added[slot] = append(added[slot], dur.Name)
			}
		}
	}
	now := d.now()
	var start []int
	for slot, rs := range d.regrants {
		if (len(added[slot]) > 0 || len(addedProfiles[slot]) > 0) && !now.Before(rs.notBefore) {
			start = append(start, slot)
		}
	}
	d.mu.Unlock()
	// The counter's series exist at zero for each durable the config lists
	// (metrics.go, seed). want and durables are this call's own, and the
	// registry has its own lock, so this runs off d.mu.
	for name, dur := range durables {
		d.metrics.seed(want[name], dur.Tier, dur.Kind)
	}
	for _, slot := range start {
		rs := d.regrants[slot]
		if !rs.regranting.CompareAndSwap(false, true) {
			continue
		}
		d.bg.Add(1)
		go func(slot int, durs, profiles []string) {
			defer d.bg.Done()
			defer rs.regranting.Store(false)
			d.regrant(ctx, slot, want, durables, durs, profiles)
		}(slot, added[slot], addedProfiles[slot])
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	for name := range d.grantedProfiles {
		if _, ok := profileOf(cfg, name); !ok {
			delete(d.grantedProfiles, name)
		}
	}
	for name := range d.granted {
		if want[name] == "" {
			delete(d.granted, name)
		}
	}
	now = d.now()
	for name, profile := range want {
		if !d.granted[name] || d.subs[name] != nil || d.binding[name] || now.Before(d.bindRetry[name].next) {
			continue
		}
		d.binding[name] = true
		go d.bind(ctx, profile, durables[name])
	}
	for name, sub := range d.subs {
		if want[name] == "" {
			sub.StopIntake()
			d.draining = append(d.draining, sub)
			delete(d.subs, name)
			d.log.Info("unbound a durable the config no longer lists", "durable", name)
		}
	}
}

// regrant reconnects so the bus connection carries grants for the durables
// and profiles the config added, then binds the durables. A bind still refused (the callout's
// watch lagging the config; not a missing durable or one whose stored config
// the held bind refuses) gets another reconnect, with backoff, up to
// RegrantAttempts; then it is logged as an error and left for the next
// refresh. Held work is untouched throughout (lib.Client.Reconnect).
func (d *Dispatcher) regrant(ctx context.Context, slot int, want map[string]string, durables map[string]lib.DispatchDurable, added, addedProfiles []string) {
	rs := d.regrants[slot]
	backoff := d.cfg.RegrantBackoff
	pending := added
	for attempt := 1; attempt <= d.cfg.RegrantAttempts; attempt++ {
		if attempt > 1 && !sleepCtx(ctx, backoff) {
			return
		}
		if attempt > 1 {
			backoff *= 2
		}
		rctx, cancel := context.WithTimeout(ctx, d.cfg.ReconnectTimeout)
		err := d.busForSlot(slot).Reconnect(rctx)
		cancel()
		d.reconnects.Add(1)
		rs.reconnects.Add(1)
		if err != nil {
			d.log.Warn("reconnect for new durables' grants", "connection", d.slotName(slot), "attempt", attempt, "err", err)
			continue
		}
		// A profile's `.supervisor` grant can't be probed without publishing;
		// the reconnect is what carries it.
		d.mu.Lock()
		for _, p := range addedProfiles {
			d.grantedProfiles[p] = true
		}
		d.mu.Unlock()
		var refused []string
		for _, name := range pending {
			err := d.bindNow(ctx, want[name], durables[name])
			switch {
			case err == nil:
			case errors.Is(err, jetstream.ErrConsumerNotFound), errors.Is(err, lib.ErrHeldBindRefused):
				// The bus answered, so the grant is there: the durable
				// just isn't yet, or its stored config is refused (the
				// server's record, which no reconnect changes). The bind
				// retries pick it up, with backoff, as bind's would. A
				// bind BindAttemptTimeout cut short mid-look-up still
				// lands here when an earlier attempt in the window was
				// answered: the lib returns that answer with the deadline.
				d.noteBindFailure(name, err)
			default:
				refused = append(refused, name)
				d.log.Warn("bind refused after a reconnect; the grants may lag the config", "durable", name, "attempt", attempt, "err", err)
			}
		}
		d.mu.Lock()
		for _, name := range pending {
			if !slices.Contains(refused, name) {
				d.granted[name] = true
			}
		}
		d.mu.Unlock()
		if len(refused) == 0 {
			d.log.Info("reconnected for new durables and profiles", "connection", d.slotName(slot), "durables", added, "profiles", addedProfiles, "attempts", attempt)
			return
		}
		pending = refused
	}
	d.mu.Lock()
	rs.notBefore = d.now().Add(d.cfg.RegrantCooldown)
	d.mu.Unlock()
	d.log.Error("durables still not bindable after reconnecting; trying again after the cooldown",
		"durables", pending, "attempts", d.cfg.RegrantAttempts, "cooldown", d.cfg.RegrantCooldown)
}

// noteBindFailure backs a durable's next bind off, doubling to the max.
// Callers don't hold d.mu.
func (d *Dispatcher) noteBindFailure(name string, err error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	b := d.bindRetry[name]
	b.delay = min(max(2*b.delay, d.cfg.BindRetryBase), d.cfg.BindRetryMax)
	b.next = d.now().Add(b.delay)
	d.bindRetry[name] = b
	if errors.Is(err, jetstream.ErrConsumerNotFound) {
		d.log.Info("durable not created yet; retrying", "durable", name, "in", b.delay)
	} else {
		d.log.Warn("durable bind failed; retrying", "durable", name, "in", b.delay, "err", err)
	}
}

// bindNow binds one durable within BindAttemptTimeout.
func (d *Dispatcher) bindNow(ctx context.Context, profile string, dur lib.DispatchDurable) error {
	bctx, cancel := context.WithTimeout(ctx, d.cfg.BindAttemptTimeout)
	defer cancel()
	sub, err := d.subscribe(bctx, profile, dur)
	if err != nil {
		return err
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if old := d.subs[dur.Name]; old != nil {
		old.StopIntake()
		d.draining = append(d.draining, old)
	}
	d.subs[dur.Name] = sub
	delete(d.bindRetry, dur.Name)
	return nil
}

func (d *Dispatcher) subscribe(ctx context.Context, profile string, dur lib.DispatchDurable) (lib.HeldSubscription, error) {
	return d.busFor(profile).SubscribeHeld(ctx, lib.SubscribeConfig{
		Stream:    d.cfg.Stream,
		Durable:   dur.Name,
		Subject:   lib.ProfileDurableFilter(profile, dur.Tier, dur.Kind),
		Session:   profile,
		Agreement: &lib.AgreementPolicy{Submitter: d.cfg.Submitter},
	}, d.handle)
}

// Reconnects counts the reconnects config changes have cost.
func (d *Dispatcher) Reconnects() int64 { return d.reconnects.Load() }

// BucketReconnects is the reconnects config changes cost bucket b's
// connection; 0 for a dispatcher with no buckets or a bucket out of range.
func (d *Dispatcher) BucketReconnects(b int) int64 {
	if d.buckets == nil || b < 0 || b >= len(d.regrants) {
		return 0
	}
	return d.regrants[b].reconnects.Load()
}

// slotName names a connection slot in logs.
func (d *Dispatcher) slotName(slot int) string {
	if d.buckets == nil {
		return "single"
	}
	return lib.DispatcherBucketCredential(slot)
}

func (d *Dispatcher) bind(ctx context.Context, profile string, dur lib.DispatchDurable) {
	name := dur.Name
	bctx, cancel := context.WithTimeout(ctx, d.cfg.BindAttemptTimeout)
	sub, err := d.subscribe(bctx, profile, dur)
	cancel()
	if err != nil {
		d.noteBindFailure(name, err)
		d.mu.Lock()
		delete(d.binding, name)
		d.mu.Unlock()
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	delete(d.binding, name)
	delete(d.bindRetry, name)
	if ctx.Err() != nil || d.subs[name] != nil {
		// Stopping, or a regrant bound it meanwhile: two bindings would
		// both take deliveries.
		sub.Stop()
		return
	}
	d.subs[name] = sub
	d.log.Info("bound a profile durable", "durable", name)
}

// handle is one held submission, from delivery to settlement.
func (d *Dispatcher) handle(ctx context.Context, del lib.Delivery) {
	profile, tier, kind, taskID, ok := lib.ParseSubmitSubject(del.Subject())
	if !ok {
		d.log.Error("a held delivery off a non-submission subject", "subject", del.Subject())
		_ = del.Term()
		return
	}
	// One logger for the task: each of its lines carries the task keys
	// (docs/designs/profile-pod-telemetry.md, "The task keys"), so no line
	// below passes one of them again. The trigger's keys join at admission.
	log := d.log.With(lib.LogKeyProfile, profile, lib.LogKeyTier, tier, logKeyKind, kind, lib.LogKeyTask, taskID,
		lib.LogKeyCorrelationID, del.Envelope().CorrelationID)
	hk := holdKey{profile, tier, kind, taskID}
	ctx, span := startDeliverySpan(ctx, del, profile, tier, kind, taskID)
	defer span.End()

	// A second delivery of a task this process still holds (the first
	// holder's heartbeats were lost for longer than AckWait): the first
	// holder decides the outcome, and this delivery follows it.
	if h := d.holder(hk); h != nil {
		d.followHolder(ctx, log, del, h)
		return
	}

	snap := d.src.Config()
	prof, ok := profileOf(snap, profile)
	if !ok {
		// A durable for a profile the config doesn't know yet (or any
		// more): the config lags the operator, so the task stays held. A
		// Job an earlier pass launched for it, never confirmed, goes (as at
		// a drain); a started task's Job stays until the task ends.
		log.Warn("no config for this profile; the submission stays queued")
		d.dropUnconfirmedJob(ctx, log, hk)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}

	// Started already? A lease record means the task was confirmed to a
	// worker, so it is never offered again: re-adopted or failed.
	rec, key, found, err := d.findLease(ctx, log, profile, tier, taskID)
	if err != nil {
		// Unknown is not "never started": offering it could run it twice.
		log.Warn("could not read the task's lease; the submission stays queued", "err", err)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}
	if found && rec.Finished() {
		// A durable re-created over the stream (DeliverAll) replays
		// submissions long since settled: the task is over, its terminal
		// written by its worker or by this dispatcher. Ack it and do
		// nothing else: no offer, no adoption, no second terminal.
		log.Info("a replay of a finished task; skipped", "key", key, "finishedAt", rec.FinishedAt)
		d.ackSyncRetry(ctx, del)
		return
	}
	if found {
		d.adopt(ctx, log, del, snap, prof, hk, rec, key)
		return
	}
	if prof.Draining() {
		// Draining (#5074): listed so its held tasks' terminals still land,
		// but nothing new is dispatched for it. Its durable goes at the next
		// refresh; until then a new delivery, or a redelivered one from its
		// backlog, stays queued as an unknown profile's does. No lease record,
		// so never started: a Job an earlier pass launched for it goes, or
		// its pod would wait for an offer until its deadline, outside every
		// cap.
		log.Info("the profile is draining; the submission stays queued")
		d.dropUnstartedJob(ctx, log, hk)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}

	now := d.now()
	adm, ref, err := d.admit(ctx, log, del, snap, prof, hk, now)
	if errors.Is(err, errStopped) {
		d.dropUnstartedJob(ctx, log, hk)
		d.stopQueued(ctx, log, del, hk)
		return
	}
	if errors.Is(err, ErrVerifierUnreachable) {
		// No verdict: the submission stays queued and is asked about
		// again, until a verdict or its queue timeout ends it.
		log.Warn("the verifier could not be reached; the submission stays queued", "err", err)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}
	if errors.Is(err, errHeldBack) {
		d.noteWaiting(hk, del.Received(), waitBreaker)
		log.Debug("held back at admission; the submission stays queued", "reason", waitBreaker)
		d.sayHeld(ctx, log, del, hk, waitBreaker)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}
	if err != nil {
		return // stopping: the lib gives the delivery back
	}
	if adm.trigger != nil {
		log = log.With(lib.LogKeyTrigger, adm.trigger.Name, lib.LogKeyTriggerOrigin, adm.trigger.Origin)
	}
	if ref != nil {
		log.Info("submission refused at admission", "reason", ref.reason, "detail", ref.detail)
		d.clearWaiting(hk)
		d.dropUnstartedJob(ctx, log, hk)
		d.reject(ctx, log, del, hk, ref)
		return
	}

	// A task whose credential would carry a permit waits out the start of
	// this dispatcher's term (permitHeld), as a held-back one does: queued,
	// asked about again after the retry delay.
	if d.permitHeld(carriesPermit(adm.changeRequested, adm.cluster), d.now()) {
		d.notePermitHeld(taskID, d.now())
		d.noteWaiting(hk, del.Received(), waitPermitHold)
		log.Debug("held at this dispatcher's start; the submission stays queued", "reason", waitPermitHold)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}

	// The probe's own child was admitted as part of the probe's attempt, not
	// as a probe: it is never stamped as one, so its end can't close the
	// breaker while the probe runs.
	family := d.probesChild(prof.Name, tier, kind, del.Envelope().CorrelationID)
	h, why := d.reserve(snap, prof, tier, kind, taskID, d.ownJobOffPool(prof, tier, adm.changeRequested, adm.cluster, adm.childScript), unattendedChainChild(kind, del.Envelope()), takesScriptShare(kind, adm.script), chainDepth(del.Envelope()))
	if h != nil {
		// A stop heard since admission read the stream (onStop marks only
		// the holdings it finds, and this one is new): mark it, so the
		// hand-off sends no offer.
		d.mu.Lock()
		if _, heard := d.stopped[h.profile+"/"+h.taskID]; heard {
			h.stopRequested = true
		}
		h.correlation = del.Envelope().CorrelationID
		h.spanParent = trace.SpanContextFromContext(ctx)
		if family {
			h.probe = 0
		}
		d.mu.Unlock()
	}
	if h == nil {
		if why == capHeld {
			if h := d.holder(hk); h != nil {
				d.followHolder(ctx, log, del, h)
				return
			}
		}
		d.noteWaiting(hk, del.Received(), why)
		log.Debug("over a cap; the submission stays queued", "cap", why)
		d.sayHeld(ctx, log, del, hk, why)
		_ = del.Nak(d.cfg.RetryDelay)
		return
	}
	d.offeringWaiting(hk)
	h.cluster, h.changeRequested = adm.cluster, adm.changeRequested
	h.trigger, h.claims, h.childScript = adm.trigger, adm.claims, adm.childScript
	h.script = adm.script
	h.repositoryReads = prof.RepositoryReads

	// Job mode needs the profile's Job template; without it (the chart
	// didn't install the Job admission policy) the task goes to the (profile,
	// tier)'s pool. The operator builds pools for the read tier only, so an
	// unattended task with no pool pod was refused at admission (noRunner).
	// A permit-carrying task runs only in its own one-pod Job, at any tier
	// and of any kind (#5646): admission refused one with no Job runner for
	// its tier (change-needs-job), and the mint gives a pool pod no permit.
	// So does a script child (#8282): admission refused one with no Job
	// runner for its tier.
	if (h.unattended || carriesPermit(h.changeRequested, h.cluster) || h.childScript != "") && d.jobRunner(prof, h.tier) {
		h.onJob = true
		var ended bool
		rec, key, ended, err = d.runJob(ctx, log, del, snap, prof, h)
		if ended {
			// The Job path ended the task itself (no worker, or its tier
			// ended while the Job started): it no
			// longer waits.
			d.clearWaiting(hk)
			return
		}
	} else {
		// A submission is replaced under the same subject (admission reads
		// changeRequested from each delivery), so an earlier pass may have
		// launched a Job for this task while it carried a permit. That Job
		// goes before the task is offered to a pool pod, or its pod would wait
		// for an offer until its deadline, outside every cap. Attempted under
		// Job mode (the config carries jobLabels) whatever the profile's
		// template says now; without it the dispatcher has no Jobs Role.
		if len(snap.JobLabels) > 0 {
			d.dropUnstartedJob(ctx, log, hk)
		}
		rec, key, err = d.handOff(ctx, log, del, snap, prof, h)
	}
	if errors.Is(err, errStopped) {
		// Stopped while being handed out: ended as one stopped in the
		// queue is, since no worker ever started it.
		d.stopQueued(ctx, log, del, hk)
		d.release(h, ctx.Err() == nil)
		return
	}
	if errors.Is(err, errPermitHeld) {
		// Held at the offer or the mint (offerTo, taskCredentials): the
		// heartbeat went silent, or resumed and re-anchored the hold, after
		// admission. Requeued as one held at admission is, the wait noted
		// before the holding goes; on a Job, the next pass finds the task's
		// Job (or, where its pod accepted and was told to drop the task, a
		// new one) and offers it again.
		d.notePermitHeld(taskID, d.now())
		d.noteWaiting(hk, del.Received(), waitPermitHold)
		log.Warn("permit-carrying credential held after admission; the submission stays queued", "reason", waitPermitHold, "err", err)
		d.release(h, false)
		if ctx.Err() == nil {
			_ = del.Nak(d.cfg.RetryDelay)
		}
		return
	}
	if err == nil && key != "" {
		d.clearWaiting(hk)
	}
	if err != nil || key == "" {
		// The wait is noted before the holding goes: while it is held, Health
		// keeps the waiting entry as one on offer, so a Health in between
		// never sees the submission neither offered nor waiting.
		if err != nil {
			d.noteWaiting(hk, del.Received(), waitHandOffFailed)
			log.Warn("hand-off failed; the submission stays queued", "err", err)
		} else {
			d.noteWaiting(hk, del.Received(), ReasonNoWorker)
			log.Info("no worker took the task; the submission stays queued")
		}
		// Said while the holding is still this delivery's, so a redelivery
		// can't dispatch or end the task between the release and the notice.
		d.sayHeld(ctx, log, del, hk, handOffWait(err))
		d.release(h, false)
		if ctx.Err() == nil {
			_ = del.Nak(d.cfg.RetryDelay)
		}
		return
	}
	d.mu.Lock()
	d.lastAdmit[lib.ProfileDurableName(profile, tier, kind)] = d.now()
	d.mu.Unlock()
	d.hold(ctx, log, del, h, rec, key, time.Time{})
	d.endJob(ctx, log, h)
}

// holder is the holding for a submission, if this process has one.
func (d *Dispatcher) holder(hk holdKey) *holding {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.active[hk]
}

// followHolder settles a second delivery of a task the way its first holder
// does: acked once the first holder has settled the task, given back if the
// first holder let it go unsettled (whichever delivery comes next decides
// then).
func (d *Dispatcher) followHolder(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding) {
	log.Warn("redelivered while still held here; following the first holder")
	select {
	case <-h.done:
	case <-ctx.Done():
		return
	}
	d.mu.Lock()
	settled := h.settled
	d.mu.Unlock()
	if settled {
		d.ackRetry(ctx, del)
		return
	}
	_ = del.Nak(d.cfg.RetryDelay)
}

// reject writes a refusal's tombstone (under ProfileLeaseRefusedPod: no pod
// ever held it), then publishes its terminal and terminates the submission,
// so it is never redelivered, nor run or refused again if a re-created
// durable replays it (a grant given since would otherwise run a task once
// refused). The tombstone comes first: a refusal reported but not recorded
// could run after all, on the next instance's fresh admission, once its
// cause cleared. A tombstone that can't be written leaves the delivery to
// come back and be decided afresh, with nothing reported. Once it is
// written the refusal stands, so its terminal is owed even to a stop, for up
// to reportAfterStop; one still unpublished then (or lost to a crash) stays
// unpublished, since the redelivery finds the tombstone and is acked as a
// replay. A repeat terminal after a lost ack, whose id is drawn again after
// a failed send, can be a second identical final status, which readers fold
// past.
func (d *Dispatcher) reject(ctx context.Context, log *slog.Logger, del lib.Delivery, hk holdKey, ref *refusal) {
	d.endUnstarted(ctx, log, del, hk, lib.StateRejected, ref)
}

// endUnstarted ends a submission no worker ever held, as reject describes:
// tombstoned under the refused-pod key first, then a terminal in state
// (rejected for an admission refusal, canceled for a stop), then terminated.
func (d *Dispatcher) endUnstarted(ctx context.Context, log *slog.Logger, del lib.Delivery, hk holdKey, state lib.TaskState, ref *refusal) {
	key := lib.ProfileLeaseKey(hk.profile, hk.tier, lib.ProfileLeaseRefusedPod, hk.taskID)
	if !d.entomb(ctx, log, key, lib.LeaseRecord{TaskID: hk.taskID, Pod: lib.ProfileLeaseRefusedPod, Kind: hk.kind}) {
		return
	}
	// The tombstone decides the end, as settle's does: counted here, before
	// the terminal's retries, which a stop can cut short. No worker held it,
	// so it has no duration.
	end := endOf(state, ref.reason)
	d.metrics.taskEnded(hk.profile, hk.tier, hk.kind, end, 0, false)
	endOnSpan(ctx, hk, end)
	pctx, cancel := context.WithCancel(context.WithoutCancel(ctx))
	defer cancel()
	// A stop leaves the terminal reportAfterStop more to land.
	defer context.AfterFunc(ctx, func() { time.AfterFunc(reportAfterStop, cancel) })()
	var refused terminalRefusal
	for {
		err := d.publishTerminal(pctx, &refused, hk, del.Envelope(), state, ref.reason, ref.detail)
		if err == nil {
			break
		}
		if d.terminalGivenUp(log, &refused, err, state, ref.reason) {
			break
		}
		log.Warn("publish the rejection terminal; retrying", "err", err)
		if !sleepCtx(pctx, settleRetry) {
			log.Error("a recorded refusal's terminal was not published before the stop", "err", err)
			return
		}
	}
	for del.Term() != nil {
		if !sleepCtx(ctx, settleRetry) {
			return
		}
	}
}

// unattendedChainChild says a child submission is below an unattended
// trigger's run (#8864): its authority block's requester is the trigger's,
// which the gateway copies from parent to child down the whole chain. A
// block that doesn't say, or doesn't parse (refused at admission anyway),
// reads as an interactive chain's: a gateway has always written the
// requester, so that is a person's.
func unattendedChainChild(kind string, env *lib.Envelope) bool {
	if kind != lib.SubmitKindChild || env == nil {
		return false
	}
	backend, err := capability.RequesterBackendFromAuthority(env.Authority)
	return err == nil && backend == capability.TriggerRequesterBackend
}

// takesScriptShare says a submission is a top-level script run (#9351): a
// trigger naming a profile script, which runs no model. Only these may take
// the script share; a script child (#8282) is placed as a child.
func takesScriptShare(kind string, script *lib.DispatchScript) bool {
	return kind == lib.SubmitKindTop && script != nil
}

// adoptedInScriptShare says a task re-adopted after a restart goes back into
// the script share (#9351): its record says it held a slot there, it is a
// top-level task, and the config still has a share. Anything else counts on
// the ceiling, as a record from an older dispatcher does.
func adoptedInScriptShare(rec lib.LeaseRecord, kind string, snap lib.DispatchConfig) bool {
	return rec.ScriptShare && kind == lib.SubmitKindTop && snap.ScriptReserve > 0
}

// chainDepth is a child submission's delegation depth (#9355), as the
// gateway stamped it from its own record of the chain: 1 for a top-level
// task's child, 2 for a grandchild. A submission without one (an older
// gateway's) reads as 1.
func chainDepth(env *lib.Envelope) int {
	if env == nil {
		return 1
	}
	return capability.DepthFromAuthority(env.Authority)
}

// capHeld is reserve's answer for a submission this process already holds.
const capHeld = "already held here"

// reserve takes a slot for the task if every cap allows it, or names the
// cap that doesn't. The counts are this process's live holdings, read under
// the lock, so caps follow the config from one decision to the next.
//
// The caps:
//   - the profile's concurrency, for its top-level tasks and, as its own
//     cap, for its children;
//   - the install ceiling C, every kind counted, split into three disjoint
//     shares: the child reserve, the interactive reserve, and the shared
//     rest (at least one slot whenever C is; the config's Validate holds
//     the reserves to C-1 together). A child fills the child reserve first;
//     past it, a child of an interactive chain (a person's turn, at any
//     depth) takes the interactive reserve and then the shared slots, and a
//     child of an unattended trigger's run (unattendedChain) only the shared
//     slots (#8864). Of those, a depth-1 child never takes the last free
//     one, which stays for a top-level run; a grandchild or deeper (depth,
//     as the gateway stamped it) may (#9355). An interactive top-level task
//     takes the interactive reserve first, then the shared slots;
//     unattended top-level work only the shared slots. So parents never
//     hold the slots their children need, and a trigger's run, its children
//     included, never holds the slots people need. Counting the reserves,
//     an unattended chain's children are placed in the child reserve
//     first, since they have no other reserve to fall back on;
//   - the script share (#9351), outside the ceiling: while the config's
//     ScriptReserve is above 0, a top-level script run (scriptRun: a
//     trigger naming a profile script, no model) takes only the script
//     share and waits when it is full, never taking a ceiling slot, and
//     no other task takes it. A script child (#8282) is a child and placed
//     as one. With no script share, a script run is unattended top-level
//     work, as before.
//
// The reserves come resolved in the config. A task over a cap is never
// failed for it: it stays queued. A submission already held here (a second
// delivery that raced the first past handle's check) is refused as capHeld,
// never given a second holding.
func (d *Dispatcher) reserve(snap lib.DispatchConfig, prof lib.DispatchProfile, tier, kind, taskID string, permitJob, unattendedChain, scriptRun bool, depth int) (*holding, string) {
	unattended := d.cfg.unattendedFor(prof, tier)
	shared := snap.Ceiling - snap.ChildReserve - snap.InteractiveReserve

	d.mu.Lock()
	defer d.mu.Unlock()
	hk := holdKey{prof.Name, tier, kind, taskID}
	if d.active[hk] != nil {
		return nil, capHeld
	}
	var total, unattendedChildren, interactiveChildren, interactiveTop, unattendedTop, profKind, scriptUsed int
	for _, h := range d.active {
		if h.profile == prof.Name && h.kind == kind {
			profKind++
		}
		if h.inScriptShare {
			scriptUsed++
			continue
		}
		total++
		switch {
		case h.kind == lib.SubmitKindChild && h.unattendedChain:
			unattendedChildren++
		case h.kind == lib.SubmitKindChild:
			interactiveChildren++
		case h.unattended:
			unattendedTop++
		default:
			interactiveTop++
		}
	}
	inScriptShare := scriptRun && snap.ScriptReserve > 0
	// The child reserve takes an unattended chain's children first, then an
	// interactive chain's; what overflows it goes to the interactive reserve
	// (an interactive chain's) or the shared slots.
	unattendedInChild := min(unattendedChildren, snap.ChildReserve)
	interactiveInChild := min(interactiveChildren, snap.ChildReserve-unattendedInChild)
	interactiveDemand := interactiveTop + interactiveChildren - interactiveInChild
	sharedUsed := (unattendedChildren - unattendedInChild) + max(0, interactiveDemand-snap.InteractiveReserve) + unattendedTop
	childReserveFree := unattendedChildren+interactiveChildren < snap.ChildReserve
	interactiveReserveFree := interactiveDemand < snap.InteractiveReserve
	var fits bool
	switch {
	case kind == lib.SubmitKindChild && unattendedChain:
		// Past the child reserve, a depth-1 child never takes the last
		// free shared slot: that one stays for a top-level run, so no
		// scheduled fan-out, nor several together, can hold every shared
		// slot (#9355). A grandchild may: its parent, a depth-1 child, is
		// waiting on it, and holding it back could wedge the chain. That
		// helps only while the last slot is free: a second top-level run
		// can take it first, and two fanned-out chains can then wait on
		// each other until the queue timeout, as before #9355.
		fits = childReserveFree || sharedUsed < shared-1 || (depth >= 2 && sharedUsed < shared)
	case kind == lib.SubmitKindChild:
		fits = childReserveFree || interactiveReserveFree || sharedUsed < shared
	case unattended:
		fits = sharedUsed < shared
	default:
		fits = interactiveReserveFree || sharedUsed < shared
	}
	switch {
	case profKind >= prof.Concurrency:
		return nil, "profile concurrency"
	case inScriptShare && scriptUsed >= snap.ScriptReserve:
		return nil, "the script share"
	case inScriptShare:
	case total >= snap.Ceiling:
		return nil, "install ceiling"
	case !fits:
		return nil, "the free slots are reserved for other kinds"
	}
	h := &holding{profile: prof.Name, tier: tier, kind: kind, taskID: taskID, unattended: unattended,
		unattendedChain: kind == lib.SubmitKindChild && unattendedChain, inScriptShare: inScriptShare,
		permitJob: permitJob, renewals: make(chan renewal, renewalBuffer), done: make(chan struct{})}
	if !permitJob {
		h.probe = d.breakers.probeEpoch(prof.Name, tier, d.now())
	}
	d.active[hk] = h
	return h, ""
}

// release frees a holding's slot. settled says the task's submission was
// acked, which a second delivery waiting on the holding follows.
func (d *Dispatcher) release(h *holding, settled bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	hk := h.key()
	if d.active[hk] == h {
		delete(d.active, hk)
		if settled {
			delete(d.verified, hk)
		}
		h.settled = settled
		close(h.done)
	}
}

// handOff offers the task to each free pod of its pool in turn until one
// accepts, then confirms it to that pod. Nothing is written while an offer
// is out: the holding's pod marks the pod busy in memory, and a dispatcher
// that restarts mid-offer finds no record and dispatches the task afresh
// (the pod it had offered it to never hears a confirm, so never starts).
//
// Only the pod the live offer is with is confirmed. An offer that times out
// is abandoned on its pod before the task is offered to anyone else, and any
// accept that comes after (onAccept) is answered with an abandon too, so a
// lost or late accept never leaves two workers running the task. On an
// accept the task's credentials are minted (with a key; a failed mint
// withdraws the offer), the lease record is written, which starts the lease
// clock, and then the confirm is sent: a record whose confirm is lost costs the task (no
// renewal comes, and it fails lease-expired), never a second run. An empty
// key with a nil error means no pod took the task.
func (d *Dispatcher) handOff(ctx context.Context, log *slog.Logger, del lib.Delivery, snap lib.DispatchConfig,
	prof lib.DispatchProfile, h *holding) (lib.LeaseRecord, string, error) {
	envelope, err := json.Marshal(del.Envelope())
	if err != nil {
		return lib.LeaseRecord{}, "", err
	}
	// The intervals this task is offered with, kept for its life.
	h.lease, h.renew = seconds(snap.LeaseSeconds), seconds(snap.RenewSeconds)
	acceptTimeout := seconds(snap.AcceptTimeoutSeconds)
	pods := d.pool.Pods(h.profile, h.tier)
	// A pod holding a live lease in the bucket is busy even if this process
	// doesn't hold its task yet (a restart's redeliveries come up to an
	// AckWait later): each worker runs one task at a time.
	tried, err := d.leasedPods(ctx, h.profile, h.tier, seconds(snap.RestartGraceSeconds))
	if err != nil {
		return lib.LeaseRecord{}, "", fmt.Errorf("read which pods hold leases: %w", err)
	}
	for {
		d.mu.Lock()
		pod := d.freePodLocked(pods, h.profile, h.tier, tried)
		var ch chan lib.DispatchAccept
		if pod != "" {
			ch = d.registerOfferLocked(h, pod)
		}
		d.mu.Unlock()
		if pod == "" {
			return lib.LeaseRecord{}, "", nil
		}
		tried[pod] = true
		rec, key, taken, err := d.offerTo(ctx, log, envelope, snap, prof, h, pod, ch, acceptTimeout)
		if err != nil {
			return lib.LeaseRecord{}, "", err
		}
		switch taken {
		case offerTaken:
			return rec, key, nil
		case offerStopped:
			return lib.LeaseRecord{}, "", errStopped
		case offerPermitHeld, offerPermitHeldAccepted:
			// Only a Job's pod is minted a permit, so a pool never sees
			// this; were it to, the task waits as held, as on a Job.
			return lib.LeaseRecord{}, "", errPermitHeld
		}
	}
}

// offerOutcome is how one offer to one pod ended.
type offerOutcome int

const (
	// offerNotTaken: declined, unanswered in time, not sent, or accepted
	// with credentials that could not be minted; the pod is freed and was
	// told to drop the task where there was reason to.
	offerNotTaken offerOutcome = iota
	// offerTaken: accepted, the lease recorded and the confirm sent.
	offerTaken
	// offerUnsent: the offer never reached the bus, or was never sent to a
	// pod with no UID for its credentials to name; the pod is free.
	offerUnsent
	// offerStopped: the task was stopped (contract addendum 9) before the
	// confirm. The offer, if sent, is abandoned on the pod, nothing is
	// recorded, and the task is not offered to anyone else.
	offerStopped
	// offerPermitHeld: the task's credential would carry a permit and
	// permitHeld held it just before the offer, so none was sent; the pod
	// is free and still waiting for one.
	offerPermitHeld
	// offerPermitHeldAccepted: the pod accepted, and permitHeld held the
	// permit at the mint. Nothing was minted or written, and the pod was
	// told to drop the task; a Job's pod ends on that (it runs one task).
	offerPermitHeldAccepted
)

// registerOfferLocked marks pod as h's offer target (busy in memory) and
// returns the channel its accept arrives on. d.mu must be held.
func (d *Dispatcher) registerOfferLocked(h *holding, pod string) chan lib.DispatchAccept {
	h.pod = pod
	ch := make(chan lib.DispatchAccept, 1)
	d.offers[offerKey{h.profile, h.tier, pod, h.taskID}] = ch
	return ch
}

// offerTo offers h's task to pod, whose offer registerOfferLocked made, and
// waits up to acceptTimeout for its answer: offer, accept, then the lease
// record and the confirm, or an abandon (contract addendum 5). The pool's
// hand-off tries pods in turn with it; a Job offers its own pod once.
func (d *Dispatcher) offerTo(ctx context.Context, log *slog.Logger, envelope []byte, snap lib.DispatchConfig,
	prof lib.DispatchProfile, h *holding, pod string, ch chan lib.DispatchAccept, acceptTimeout time.Duration) (lib.LeaseRecord, string, offerOutcome, error) {
	ok := offerKey{h.profile, h.tier, pod, h.taskID}
	subject := lib.DispatchSubject(h.profile, h.tier, pod)
	// giveUp withdraws the offer, abandons it on the pod when there is
	// a reason to, and only then frees the pod for another offer.
	giveUp := func(reason string) {
		d.mu.Lock()
		delete(d.offers, ok)
		d.mu.Unlock()
		if reason != "" {
			_ = d.send(subject, lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: h.taskID, Reason: reason})
		}
		d.mu.Lock()
		h.pod = ""
		d.mu.Unlock()
	}

	stopped := func() bool {
		d.mu.Lock()
		defer d.mu.Unlock()
		return h.stopRequested
	}
	if stopped() {
		giveUp("")
		return lib.LeaseRecord{}, "", offerStopped, nil
	}
	// The pod's UID as the pool sees it at the offer, which its task
	// credentials name (#3889). With a key and no UID they can't be
	// minted, so the pod isn't offered the task at all: offered, it
	// would accept and then never be confirmed, and the task would fail.
	var uid string
	// A credential that would carry a permit is held here too, not only at
	// admission (handle): a Job takes a while to start, and a heartbeat
	// silence that began, or a resumption that re-anchored the hold, while
	// it did would put the credential's iat in the window the revocation
	// process refuses for life. Unsent, the offer leaves the Job's pod
	// waiting, and the next pass offers it again. taskCredentials checks
	// once more at the mint itself.
	if mintsPermit(h) && d.permitHeld(true, d.now()) {
		giveUp("")
		return lib.LeaseRecord{}, "", offerPermitHeld, nil
	}
	if d.mint != nil {
		if uid = d.pool.PodUID(h.profile, h.tier, pod); uid == "" {
			giveUp("")
			log.Warn("the pool has no UID for the pod, so no task credentials can name it; not offering it the task", "pod", pod)
			return lib.LeaseRecord{}, "", offerUnsent, nil
		}
	}
	deadline := d.now().Add(seconds(prof.ActiveDeadlineSeconds))
	msg := lib.DispatchMessage{Type: lib.DispatchOffer, TaskID: h.taskID, Kind: h.kind, Envelope: envelope,
		Deadline: deadline, LeaseSeconds: snap.LeaseSeconds, RenewSeconds: snap.RenewSeconds,
		AcceptSeconds: snap.AcceptTimeoutSeconds}
	if err := d.send(subject, msg); err != nil {
		giveUp("")
		log.Warn("offer not sent", "pod", pod, "err", err)
		return lib.LeaseRecord{}, "", offerUnsent, nil
	}
	timer := time.NewTimer(acceptTimeout)
	var acc lib.DispatchAccept
	var answered bool
	select {
	case acc = <-ch:
		answered = true
	case <-timer.C:
	case <-ctx.Done():
		// Stopping mid-offer: nothing was written, so the next
		// instance dispatches the task afresh; this pod is told to
		// drop it (and drops it anyway, never confirmed).
		timer.Stop()
		giveUp(abandonStopping)
		return lib.LeaseRecord{}, "", offerNotTaken, ctx.Err()
	}
	timer.Stop()
	switch {
	case answered && acc.Accepted && stopped():
		// A stop that came while the offer was out: the pod is told to
		// drop it, never confirmed, so no worker starts a stopped task.
		log.Info("stopped before the confirm; abandoning the offer on that pod", "pod", pod)
		giveUp(abandonStopped)
		return lib.LeaseRecord{}, "", offerStopped, nil
	case answered && acc.Accepted:
		// The task's credentials are minted here and only here: for
		// the one pod that accepted, before anything is recorded. With
		// a key, a confirm never goes out without them, and one that
		// can't be minted (the pod's UID changed, or the signer failed)
		// is an offer withdrawn, as a declined one is: nothing is
		// written, and the next pod is tried.
		confirm := lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: h.taskID, Script: h.script}
		if d.mint != nil {
			var err error
			confirm.TaskCredential, confirm.ProxyToken, err = d.taskCredentials(log, h, pod, uid, deadline)
			if errors.Is(err, errPermitHeld) {
				// The hold came on between the offer and the accept: the
				// pod is told to drop the task, never confirmed, and the
				// caller requeues it as held, not failed.
				giveUp(abandonPermitHeld)
				return lib.LeaseRecord{}, "", offerPermitHeldAccepted, nil
			}
			if err != nil {
				log.Warn("task credentials not minted; withdrawing the offer", "pod", pod, "err", err)
				giveUp(abandonNoCredential)
				return lib.LeaseRecord{}, "", offerNotTaken, nil
			}
		}
		now := d.now()
		key := lib.ProfileLeaseKey(h.profile, h.tier, pod, h.taskID)
		rec := lib.LeaseRecord{TaskID: h.taskID, Pod: pod, Kind: h.kind,
			ConfirmedAt: now, RenewedAt: now, ExpiresAt: now.Add(h.lease),
			Deadline: deadline, LeaseSeconds: snap.LeaseSeconds, RenewSeconds: snap.RenewSeconds,
			OnJob: h.onJob, ScriptShare: h.inScriptShare}
		if err := d.putLease(ctx, key, rec); err != nil {
			// Unrecorded, the task can't be confirmed: a restart
			// would not know it had started.
			giveUp(abandonUnrecorded)
			return lib.LeaseRecord{}, "", offerNotTaken, fmt.Errorf("record the lease before the confirm: %w", err)
		}
		d.mu.Lock()
		delete(d.offers, ok)
		h.confirmed = true
		d.mu.Unlock()
		if err := d.send(subject, confirm); err != nil {
			// The lease is running; with no confirm the worker never
			// starts, no renewal comes, and the task fails
			// lease-expired. It is never offered again.
			log.Warn("confirm not sent; the task fails when its lease runs out", "pod", pod, "err", err)
			return rec, key, offerTaken, nil
		}
		// Logged here, where the confirm is known to have gone out:
		// the caller holds the lease on every path that recorded one,
		// sent or not, and can't tell them apart.
		log.Info("task confirmed to a worker", "pod", pod)
		return rec, key, offerTaken, nil
	case answered:
		log.Info("offer declined", "pod", pod, "reason", acc.Reason)
		giveUp("")
	default:
		log.Info("offer not accepted in time; abandoning it on that pod", "pod", pod, "timeout", acceptTimeout)
		giveUp(abandonTimedOut)
	}
	return lib.LeaseRecord{}, "", offerNotTaken, nil
}

// taskCredentials mints the task credential (audience nats) and, when the
// task names a cluster, the credential-proxy token for the pod being
// confirmed (#3889). A task that names no cluster gets a credential-proxy
// token only as a report credential (#5619): at an unattended-mode tier
// (h.unattended, Config.unattendedFor) with a checked built-in trigger
// (admission refuses a migrated one with no cluster), and then with no
// target, which the broker holds to the
// audit-report routes; as a repository-read credential (#8290,
// repoReadTask): at the read tier, for a profile that set
// spec.repositoryReads, with no target and never a permit, which the broker
// holds to the version-control read verbs; or as a claims-only credential (#5624, claimsOnlyTurn):
// a top-level turn whose checked claims are interactive, carrying the
// requester and interactive and nothing else. Any other checked trigger or
// run claims on a task with no cluster are logged as dropped, and nothing is
// minted for them. Both name the task,
// its profile and tier, the pod and the UID it had at the offer; a pod whose UID has changed since (deleted
// and re-created under its name) is not the pod that accepted, and gets
// nothing. Both expire at the offer's deadline plus the callout's clock-skew
// allowance, capped at the max lifetime from now so the callout never
// refuses one as too long-lived. The proxy token carries the
// vcs:proposal-create permit when the submission asked for a change and the
// task runs on a Job of its own (#5646), and no permits claim at all
// otherwise (#3993); the bus credential never carries one. Each is read back with the key's public
// half before it is used, and only its jti is logged, never the token.
func (d *Dispatcher) taskCredentials(log *slog.Logger, h *holding, pod, uid string, deadline time.Time) (natsToken, proxyToken string, err error) {
	if now := d.pool.PodUID(h.profile, h.tier, pod); now != uid {
		return "", "", fmt.Errorf("the pod's UID changed since the offer (%q, now %q)", uid, now)
	}
	now := d.now()
	// The hold's last check, at the mint's own now: a permit credential
	// minted while permitHeld holds would be refused for its life.
	if mintsPermit(h) && d.permitHeld(true, now) {
		return "", "", errPermitHeld
	}
	expires := deadline.Add(authcallout.TaskCredentialSkew)
	if limit := now.Add(d.taskMaxLifetime); expires.After(limit) {
		expires = limit
	}
	base := taskcred.Claims{Task: h.taskID, Profile: h.profile, Tier: h.tier, Pod: pod, PodUID: uid, Expires: expires}
	// taskcred's tier rules (the report credential, and every shape kept off
	// an unattended-mode tier) read the mode the dispatcher resolved for this
	// task: Config.unattendedFor at its tier, h.unattended. Every credential
	// here names h.tier, so that is the only tier asked about.
	mode := func(tier string) bool { return tier == h.tier && h.unattended }
	natsToken, _, err = d.mintOne(log, base, taskcred.AudienceNATS, nil, nil, runClaims{}, mode, now)
	if err != nil {
		return "", "", err
	}
	if repoReadTask(h) {
		// A repository-read credential (#8290): a read-tier task of a
		// profile that opted in, naming no cluster and no trigger. No
		// target and never a permit; the broker admits it on the
		// version-control read verbs alone. It carries the requester, when
		// the verifier checked one, and no other run claim: taskcred refuses
		// interactive or a scheduled run beside repo_read, so a person's
		// turn of an opted-in profile gets this, not a claims-only one.
		rc := runClaims{requester: h.claims.requester}
		if dropped := (runClaims{interactive: h.claims.interactive, scheduledRun: h.claims.scheduledRun}); dropped.any() {
			log.Warn("run claims dropped: a repository-read credential carries only the requester", "claims", dropped.names(), "pod", pod)
		}
		rr := base
		rr.RepoRead = true
		proxyToken, err = d.mintProxy(log, h, rr, nil, nil, rc, mode, now)
		if err != nil {
			return "", "", err
		}
	} else if claimsOnlyTurn(h) {
		// A claims-only credential (#5624, Track 7): a person's own top-level
		// turn naming no cluster, whose checked claims say it is interactive.
		// It carries the requester and interactive and nothing else, so a
		// later step (a schedule tool) can read interactive from the turn
		// itself. The broker grants it nothing: it admits the holder as a pod
		// with no task. Only those two claims go on it, never a scheduled run.
		rc := runClaims{requester: h.claims.requester, interactive: true}
		if h.claims.scheduledRun != nil {
			// Can't happen today (interactive with a scheduled run fails
			// the grant's own validation), but say so if it ever does.
			log.Warn("run claims dropped: a claims-only credential carries only the requester and interactive, so none carries the scheduled run", "claims", runClaims{scheduledRun: h.claims.scheduledRun}.names(), "pod", pod)
		}
		proxyToken, err = d.mintProxy(log, h, base, nil, nil, rc, mode, now)
		if err != nil {
			return "", "", err
		}
	} else if h.cluster != nil {
		proxy := base
		// The permit goes only on a Job's pod, the task's alone. A pool
		// pod runs the next task too, so a permit task that reached one
		// (admission refuses it) is minted no permit, and its writes are
		// refused.
		if carriesPermit(h.changeRequested, h.cluster) {
			if h.onJob {
				proxy.Permits = []taskcred.Permit{taskcred.PermitVCSProposalCreate}
			} else {
				log.Error("a task with a confirmed change reached a pool pod; minting no write permit")
			}
		}
		// So does the child script: admission puts a script child on a Job.
		if h.childScript != "" {
			if h.onJob {
				proxy.ChildScript = h.childScript
			} else {
				log.Error("a script child reached a pool pod; minting no child script")
			}
		}
		proxyToken, err = d.mintProxy(log, h, proxy, h.cluster, h.trigger, h.claims, mode, now)
		if err != nil {
			return "", "", err
		}
	} else if h.trigger != nil && h.trigger.Origin == taskcred.TriggerOriginBuiltin && h.unattended {
		// A report credential (#5619): an unattended task a built-in trigger
		// started (admission refuses a migrated one with no cluster, #9880),
		// naming no cluster, so there is nothing to confine it to. The
		// broker takes it on the audit-report routes alone. The tier is the
		// literal one taskcred and the broker require, not any
		// unattended-mode tier: the gateway refuses a trigger run at a Tier
		// resource of that mode that names no cluster (#9769).
		proxyToken, err = d.mintProxy(log, h, base, nil, h.trigger, h.claims, mode, now)
		if err != nil {
			return "", "", err
		}
	} else if h.trigger != nil {
		// Admission checked the trigger, but a grant binds one only at an
		// unattended-mode tier, and admission refuses a migrated trigger that
		// names no cluster (#9880), so this shouldn't happen. Said, not
		// silent, and nothing is minted: a credential with no target confines
		// nothing.
		log.Warn("trigger dropped: the task names no cluster and is not a built-in trigger at an unattended-mode tier, so no credential-proxy token carries it", "pod", pod)
	}
	if proxyToken == "" && h.claims.any() {
		// Only the credential-proxy token carries the run claims, and this
		// task gets none. Named by field, never by value: a requester's
		// subject is a person's pseudonym.
		log.Warn("run claims dropped: no credential-proxy token is minted for the task, so none carries them", "claims", h.claims.names(), "pod", pod)
	}
	return natsToken, proxyToken, nil
}

// repoReadTask reports whether h gets a repository-read credential-proxy
// token (#8290, taskcred.Claims.RepoReadOnly): its profile set
// spec.repositoryReads, and the task runs at the built-in read tier
// (capability.TierRead, never in unattended mode), naming no cluster and no
// trigger. A child qualifies as a top-level task does: the profile's opt-in
// is what grants it, and the credential is the task's own. A child below any
// trigger's run (unattendedChain: a built-in schedule's, an event's, or a
// user schedule's, whose authority names the trigger as requester too)
// doesn't: it runs at read, but for a run with nobody watching, and a
// built-in schedule reaches the repository reads only through the broker's
// schedule table (REPORT_VCS_READ_SCHEDULES), on the report credential of the
// run it lists. Otherwise any scheduled run could reach them by delegating
// to a profile that lists unattended. A user schedule's own run carries no
// trigger and runs at its creator's tier, so at read it qualifies as its
// creator's own turn would. It is
// checked before claimsOnlyTurn, which an opted-in profile's interactive turn
// would otherwise take.
func repoReadTask(h *holding) bool {
	return h.repositoryReads && h.tier == string(capability.TierRead) && !h.unattended &&
		!h.unattendedChain && h.cluster == nil && h.trigger == nil
}

// claimsOnlyTurn reports whether h gets a claims-only credential-proxy
// token (#5624, taskcred.Claims.ClaimsOnly): a top-level task, never a child,
// naming no cluster and no trigger, at a tier not in unattended mode
// (h.unattended, the mode the report credential reads), whose
// verifier-checked run claims (h.claims is empty unless the verifier answered
// RunClaimsChecked) name a requester and say interactive. A requester alone
// is not enough: it never implies interactive, and nothing reads it here.
// Admission already refuses an interactive child; the kind is checked again
// so a child never holds one even if that check moved.
func claimsOnlyTurn(h *holding) bool {
	return h.kind == lib.SubmitKindTop && h.cluster == nil && h.trigger == nil &&
		!h.unattended && h.claims.requester != nil && h.claims.interactive
}

// mintProxy mints h's credential-proxy credential (mintOne) and records it
// on h (noteProxyCredential).
func (d *Dispatcher) mintProxy(log *slog.Logger, h *holding, c taskcred.Claims, target *taskcred.Target, trigger *taskcred.Trigger, rc runClaims, mode taskcred.UnattendedMode, now time.Time) (string, error) {
	token, back, err := d.mintVerified(log, c, taskcred.AudienceCredentialProxy, target, trigger, rc, mode, now)
	if err != nil {
		return "", err
	}
	h.noteProxyCredential(back)
	return token, nil
}

// mintOne mints one credential for aud, reads it back and logs its jti.
// rc goes on the credential as its run claims; taskcred takes them on
// AudienceCredentialProxy alone, so every other audience is minted with none.
func (d *Dispatcher) mintOne(log *slog.Logger, c taskcred.Claims, aud taskcred.Audience, target *taskcred.Target, trigger *taskcred.Trigger, rc runClaims, mode taskcred.UnattendedMode, now time.Time) (token, id string, err error) {
	token, back, err := d.mintVerified(log, c, aud, target, trigger, rc, mode, now)
	return token, back.ID, err
}

// mintVerified is mintOne, returning the credential as read back.
func (d *Dispatcher) mintVerified(log *slog.Logger, c taskcred.Claims, aud taskcred.Audience, target *taskcred.Target, trigger *taskcred.Trigger, rc runClaims, mode taskcred.UnattendedMode, now time.Time) (string, taskcred.Claims, error) {
	c.Audience = aud
	if target != nil {
		t := *target
		c.Target = &t
	}
	if trigger != nil {
		t := *trigger
		c.Trigger = &t
	}
	if rc.requester != nil {
		r := *rc.requester
		c.Requester = &r
	}
	c.Interactive = rc.interactive
	if rc.scheduledRun != nil {
		sr := *rc.scheduledRun
		c.ScheduledRun = &sr
	}
	token, err := d.mint(c, mode)
	if err != nil {
		return "", taskcred.Claims{}, fmt.Errorf("mint the %s credential: %w", aud, err)
	}
	back, err := taskcred.VerifyWith(token, d.taskKeys, aud, now, d.taskMaxLifetime, authcallout.TaskCredentialSkew, mode)
	if err != nil {
		return "", taskcred.Claims{}, fmt.Errorf("the %s credential just minted does not verify: %w", aud, err)
	}
	log.Info("task credential minted", "pod", c.Pod, "audience", string(aud), lib.LogKeyJTI, back.ID, "expires", back.Expires, "permits", back.Permits)
	return token, back, nil
}

// freePodLocked is a pod of the (profile, tier) pool that holds no task
// here (an outstanding offer counts) and hasn't been tried for this one.
// Callers hold d.mu.
func (d *Dispatcher) freePodLocked(pods []string, profile, tier string, tried map[string]bool) string {
	busy := map[string]bool{}
	for _, h := range d.active {
		if h.profile == profile && h.tier == tier && h.pod != "" {
			busy[h.pod] = true
		}
	}
	for _, pod := range pods {
		if !busy[pod] && !tried[pod] {
			return pod
		}
	}
	return ""
}

// adopt takes back a task a lease record shows was confirmed: after a
// restart, or after an earlier holder here gave it up without settling it.
// It is never offered again. It is failed lease-expired only once its
// record has expired and the restart grace, counted from this dispatcher's
// start, has passed without a renewal. Its deadline and intervals are the
// ones its offer carried, read from the record.
func (d *Dispatcher) adopt(ctx context.Context, log *slog.Logger, del lib.Delivery, snap lib.DispatchConfig, prof lib.DispatchProfile,
	hk holdKey, rec lib.LeaseRecord, key string) {
	pod := keyPod(key)
	lease := recordLease(rec, seconds(snap.LeaseSeconds))
	renew := seconds(rec.RenewSeconds)
	if renew <= 0 {
		renew = min(seconds(snap.RenewSeconds), lease/3)
	}
	h := &holding{profile: hk.profile, tier: hk.tier, kind: hk.kind, taskID: hk.taskID, unattended: d.cfg.unattendedFor(prof, hk.tier),
		spanParent:  trace.SpanContextFromContext(ctx),
		correlation: del.Envelope().CorrelationID,
		// Its submission isn't read again here, so its chain is unknown: a
		// child counts as an unattended chain's (#8864), keeping off the
		// interactive reserve until it ends.
		unattendedChain: hk.kind == lib.SubmitKindChild,
		// The record says it held the script share (#9351): it counts there
		// again while the config still has one, and on the ceiling
		// otherwise.
		inScriptShare: adoptedInScriptShare(rec, hk.kind, snap),
		// The record says (#5646); one from an older dispatcher doesn't, and
		// its task ran on a Job only at an unattended tier. A delete of a Job
		// never made is no error.
		onJob: d.jobs != nil && (rec.OnJob || d.cfg.jobPossible(prof, hk.tier)),
		// A Job at a tier that isn't unattended is a permit-carrying task's
		// alone, which stays clear of the pool's breaker as it did before
		// the restart.
		permitJob: rec.OnJob && !d.cfg.unattendedFor(prof, hk.tier),
		lease:     lease, renew: renew, pod: pod, confirmed: true,
		renewals: make(chan renewal, renewalBuffer), done: make(chan struct{})}
	d.mu.Lock()
	if first := d.active[hk]; first != nil {
		d.mu.Unlock()
		d.followHolder(ctx, log, del, first)
		return
	}
	d.active[hk] = h
	final, released := d.released[key]
	delete(d.released, key)
	// The state the worker named, heard before this holding existed.
	h.workerState = final.state
	graceUntil := d.started.Add(seconds(snap.RestartGraceSeconds))
	d.mu.Unlock()
	if released {
		log.Info("re-adopted a task its worker had already finished; settling it", "pod", pod)
		d.settle(ctx, log, del, h, key, rec)
		d.endJob(ctx, log, h)
		return
	}
	if rec.Deadline.IsZero() {
		// A record with no offer terms (an unreadable one decodes as written
		// at its entry's write, decodeLease): the profile's current limit
		// from the confirm, or from the renewal for a record that names no
		// confirm. Every running record decodeLease returns has a renewal,
		// so the limit always counts from a time the record gives.
		started := rec.ConfirmedAt
		if started.IsZero() {
			started = rec.RenewedAt
		}
		rec.Deadline = started.Add(seconds(prof.ActiveDeadlineSeconds))
	}
	log.Info("re-adopted a started task", "pod", pod, "expiresAt", rec.ExpiresAt, "graceUntil", graceUntil)
	if d.stopRequested(ctx, log, hk.profile, hk.taskID) {
		d.mu.Lock()
		h.stopRequested = true
		d.mu.Unlock()
	}
	d.hold(ctx, log, del, h, rec, key, graceUntil)
	d.endJob(ctx, log, h)
}

// hold keeps a running task's submission held (the lib sends the in-progress
// acks) until the task ends: a final renewal settles it, an expired lease or
// a passed deadline fails it and tells the worker to abandon it. Neither ever
// runs it again. graceUntil, set on re-adoption, keeps an expired record from
// failing the task before then.
func (d *Dispatcher) hold(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding, rec lib.LeaseRecord,
	key string, graceUntil time.Time) {
	tick := time.NewTicker(max(h.renew/ticksPerRenewal, minTick))
	defer tick.Stop()
	subject := lib.DispatchSubject(h.profile, h.tier, rec.Pod)
	// A stop gives the executor a grace to end the task itself (stop.go).
	var stopAt time.Time
	d.mu.Lock()
	h.stopc = make(chan struct{}, 1)
	if h.stopRequested {
		stopAt = stopDeadline(d.src.Config(), d.now())
	}
	ended := h.tierEnded
	d.mu.Unlock()
	if ended { // marked before the hold began, or a re-adopted task
		d.endTierHeld(ctx, log, del, h, key, rec)
		return
	}
	for {
		select {
		case <-h.stopc:
			if d.tierEndedOn(h) {
				d.endTierHeld(ctx, log, del, h, key, rec)
				return
			}
			if stopAt.IsZero() {
				stopAt = stopDeadline(d.src.Config(), d.now())
				log.Info("stop requested; the executor has a grace to end the task", "until", stopAt)
			}
		case <-ctx.Done():
			// Stopping: no settlement; the record stays for the next
			// instance and the lib gives the submission back.
			return
		case r := <-h.renewals:
			if r.pod != rec.Pod {
				continue
			}
			if r.final {
				log.Info("task finished", "pod", rec.Pod, "workerState", r.state)
				h.workerState = r.state
				if !d.stopRequestedOn(h) && !h.permitJob {
					d.breakers.finished(h.profile, h.tier, h.probe)
				}
				d.settle(ctx, log, del, h, key, rec)
				return
			}
			now := d.now()
			rec.RenewedAt, rec.ExpiresAt = now, now.Add(h.lease)
			graceUntil = time.Time{}
			if err := d.putLease(ctx, key, rec); err != nil {
				log.Warn("record a renewal", "err", err)
			}
		case <-tick.C:
			now := d.now()
			switch {
			case !stopAt.IsZero() && now.After(stopAt):
				// The grace usually ends before the lease would (30s
				// against 90s), so a worker that went silent on the stop is
				// counted here: silent for a renewal and a tick is a worker
				// lost, and a stop must not hide one.
				if !h.permitJob && !now.Before(graceUntil) && now.Sub(rec.RenewedAt) > h.renew+max(h.renew/ticksPerRenewal, minTick) {
					d.breakers.expired(d.src.Config(), h.profile, h.tier, now)
				}
				d.stopHeld(ctx, log, del, h, key, rec)
				return
			case now.After(rec.Deadline):
				log.Warn("task passed its deadline; failing it", "pod", rec.Pod, "deadline", rec.Deadline)
				_ = d.send(subject, lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: h.taskID, Reason: abandonDeadline})
				// Its worker renewed to the end, so it was no worker loss: the
				// probe of this opening closes the breaker as on a finish. A
				// stopped task never closes it.
				if !d.stopRequestedOn(h) && !h.permitJob {
					d.breakers.finished(h.profile, h.tier, h.probe)
				}
				d.fail(ctx, log, del, h, key, rec, ReasonDeadlineExceeded,
					fmt.Sprintf("ran past the profile's %s limit", deadlineLimit(rec)))
				return
			case now.Before(graceUntil):
			case rec.Expired(now, 0):
				log.Warn("task's lease expired; failing it", "pod", rec.Pod, "renewedAt", rec.RenewedAt)
				// A worker that is alive but unheard must not go on with a
				// task that has failed.
				_ = d.send(subject, lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: h.taskID, Reason: abandonLeaseExpired})
				// Counted even for a stopped task: a worker lost is a worker
				// lost, and a stop must not hide one (stopping each poisoned
				// task would keep the breaker shut). Only closing is denied
				// a stopped task. A permit Job at a pool's tier is not the
				// pool's worker, so it isn't counted on the pool's breaker.
				if !h.permitJob {
					d.breakers.expired(d.src.Config(), h.profile, h.tier, now)
				}
				d.fail(ctx, log, del, h, key, rec, ReasonLeaseExpired,
					fmt.Sprintf("worker %s stopped renewing at %s", rec.Pod, rec.RenewedAt.UTC().Format(time.RFC3339)))
				return
			}
		}
	}
}

// recordLease is the lease the task was offered: the record's own, else its
// expiry less its last renewal; fallback when the record can't say.
func recordLease(rec lib.LeaseRecord, fallback time.Duration) time.Duration {
	if rec.LeaseSeconds > 0 {
		return seconds(rec.LeaseSeconds)
	}
	if span := rec.ExpiresAt.Sub(rec.RenewedAt); span > 0 {
		return span
	}
	return fallback
}

func deadlineLimit(rec lib.LeaseRecord) time.Duration {
	start := rec.ConfirmedAt
	if start.IsZero() {
		start = rec.RenewedAt
	}
	return rec.Deadline.Sub(start).Round(time.Second)
}

// fail publishes a terminal failure and settles the task. If the terminal
// can't be published before shutdown the task isn't settled: it comes back
// to the next instance, whose record says started, and is failed there.
func (d *Dispatcher) fail(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding, key string, rec lib.LeaseRecord, reason, detail string) {
	d.failAs(ctx, log, del, h, key, rec, lib.StateFailed, reason, detail)
}

// failAs ends a held task with a terminal in state (failed, or canceled for
// a stop), then settles it: tombstoned, acked, released.
func (d *Dispatcher) failAs(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding, key string, rec lib.LeaseRecord, state lib.TaskState, reason, detail string) {
	if d.publishTerminalRetry(ctx, log, del, h, state, reason, detail) {
		d.settle(ctx, log, del, h, key, rec)
	}
}

// publishTerminalRetry publishes a held task's terminal until it lands or
// ctx ends, and says whether the task may be settled: it landed, its profile
// has been gone from the install config for DroppedTerminalGiveUp, or, on a
// latched install, the server has refused the terminal for DroppedTerminalGiveUp
// (terminalGivenUp). A dropped profile's .supervisor grant goes at the next
// reconnect, so its terminal could be refused for good; it is given up on,
// logged as an error, and the task settled anyway, rather than hold its slot
// until a restart. That check comes first, so a dropped profile keeps its own
// log line on a latched install too, and not terminalGivenUp's
// terminal-unpublished. On an unlatched install a profile still listed is
// retried for as long as it takes, as before the six-token form.
func (d *Dispatcher) publishTerminalRetry(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding, state lib.TaskState, reason, detail string) bool {
	var droppedAt time.Time
	var refused terminalRefusal
	for {
		// Each attempt is bounded on its own: a refused publish is never
		// acked, and the caller's context may have no deadline at all.
		actx, cancel := context.WithTimeout(ctx, kvOpTimeout)
		err := d.publishTerminal(actx, &refused, h.key(), del.Envelope(), state, reason, detail)
		cancel()
		if err == nil {
			h.end = endOf(state, reason)
			return true
		}
		_, listed := profileOf(d.src.Config(), h.profile)
		switch {
		case listed:
			droppedAt = time.Time{}
		case droppedAt.IsZero():
			droppedAt = d.now()
		case d.now().Sub(droppedAt) >= d.cfg.DroppedTerminalGiveUp:
			log.Error("gave up on the terminal of a task whose profile left the install config; settling it without one",
				"state", state, "reason", reason, "after", d.cfg.DroppedTerminalGiveUp, "err", err)
			h.end = endOf(state, reason)
			return true
		}
		// A dropped profile's refusals are its own bound's, above.
		if !listed {
			refused.since = time.Time{}
		} else if d.terminalGivenUp(log, &refused, err, state, reason) {
			h.end = endOf(state, reason)
			return true
		}
		log.Warn("publish the failure terminal; retrying", "err", err)
		if !sleepCtx(ctx, settleRetry) {
			return false
		}
	}
}

// terminalRefusal is one terminal's retry state across its attempts: the
// start of its run of permission refusals, for terminalGivenUp's bound, and
// the terminal's envelope id (drawTerminalID), drawn on the
// first attempt and again after any attempt that fails (publishTerminal).
type terminalRefusal struct {
	since time.Time
	id    string
}

// terminalGivenUp decides, after a failed terminal publish, whether to stop
// retrying and settle the task without a terminal (#5301). Only a latched
// install (the dispatch config's six-token profileSupervisorForm) gives up:
// there the five-token form is no profile task's terminal past the readers'
// cutoff, so there is nothing to fall back to, and a refusal that outlasts
// DroppedTerminalGiveUp (a grant that never reached the connection) would
// otherwise hold the task's slot until a restart. Only a permission refusal
// counts (errSupervisorPublishRefused: the server refused the six-token
// publish while the attempt ran): the bound starts at the first and runs
// while every failed attempt is one. Any other failure (a disconnect, no
// responders, a timeout with no refusal, a JetStream API error) resets it, so
// a NATS or TASKS outage of any length is retried and the terminal lands
// after it. An unlatched install keeps retrying, as it always has. A
// duplicate ack is never a failure: the terminal's id is random per retry
// loop (drawTerminalID), so a duplicate is that loop's own send.
//
// Giving up is loud: the Error log names ReasonTerminalUnpublished, and the
// health line counts it (supervisorGiveUps). The requester sees no terminal;
// the gateway ends a task with no events as never started, and holds one with
// executor events until the user's stop.
func (d *Dispatcher) terminalGivenUp(log *slog.Logger, r *terminalRefusal, err error, state lib.TaskState, reason string) bool {
	if d.src.Config().ProfileSupervisorForm != lib.ProfileSupervisorFormProfile || !errors.Is(err, errSupervisorPublishRefused) {
		r.since = time.Time{}
		return false
	}
	now := d.now()
	if r.since.IsZero() {
		r.since = now
		return false
	}
	if now.Sub(r.since) < d.cfg.DroppedTerminalGiveUp {
		return false
	}
	d.giveUpTerminal(log, state, reason, d.cfg.DroppedTerminalGiveUp, err)
	return true
}

// giveUpTerminal records a task settled without its terminal: counted and
// logged at Error under ReasonTerminalUnpublished, on an alert line
// (terminalUnpublishedAlert) that names the profile, tier and task (the
// caller's logger carries them). The give-up has no other carrier: the
// refused six-token publish is the channel that would have told the gateway,
// so the requester sees no end until a stop (#6884).
func (d *Dispatcher) giveUpTerminal(log *slog.Logger, state lib.TaskState, reason string, after time.Duration, err error) {
	d.supervisorGiveUps.Add(1)
	log.Error(terminalUnpublishedAlert+": gave up on a profile task's terminal on the six-token supervisor subject; settling it without one, and the requester sees no end until a stop",
		"settle", ReasonTerminalUnpublished, "state", state, "reason", reason, "after", after, "err", err)
}

// terminalUnpublishedAlert starts the give-up's log line, the fixed prefix a
// log-based alert matches (the repo's ALERT-line convention, as
// chat_delivery_watch's): on GKE, resource.type="k8s_container"
// resource.labels.container_name="dispatcher"
// jsonPayload.msg:"ALERT dispatcher_terminal_unpublished". It means a
// profile's six-token supervisor grant never reached the dispatcher's
// connection for DroppedTerminalGiveUp: an install fault.
const terminalUnpublishedAlert = "ALERT dispatcher_terminal_unpublished"

// settle ends a task whose outcome is decided (its final renewal came, or
// its failure terminal is written): it turns the lease record into a
// tombstone, frees the slot, then acks the submission and waits for the
// server to confirm the ack. The tombstone comes first, so the submission is
// never without a record: one that comes back before the ack lands (a lost
// ack, a crash, a durable the operator deleted with the task still held) or
// long after (a durable re-created with DeliverAll replays the stream's
// retention) finds the tombstone and is acked as a replay, never offered
// again or failed a second time. So the slot is freed once the tombstone is
// written, whether or not the ack ever lands. A fire-and-forget ack can be
// lost, so the ack is confirmed, for up to ackConfirmWindow. The sweep
// deletes the tombstone once no replay can come.
func (d *Dispatcher) settle(ctx context.Context, log *slog.Logger, del lib.Delivery, h *holding, key string, rec lib.LeaseRecord) {
	if !d.entomb(ctx, log, key, rec) {
		return
	}
	d.countSettled(h, rec)
	d.release(h, true)
	if !d.ackSyncRetry(ctx, del) && ctx.Err() == nil {
		log.Warn("the settled submission's ack was not confirmed; its tombstone answers a redelivery", "key", key)
	}
}

// entomb writes rec under key as a tombstone, finished now, until the write
// lands or ctx ends. Every outcome the dispatcher sees or writes (a final
// renewal, a failure, a refusal) is one: the task is over.
func (d *Dispatcher) entomb(ctx context.Context, log *slog.Logger, key string, rec lib.LeaseRecord) bool {
	rec.FinishedAt = d.now()
	if err := rec.Validate(); err != nil {
		// Not a write that can ever land: the outcome is decided all the
		// same, so the task settles without its replay guard rather than
		// hold its slot for good.
		log.Error("a tombstone that can't be written; settling without it", "key", key, "err", err)
		return true
	}
	for {
		err := d.putLease(ctx, key, rec)
		if err == nil {
			return true
		}
		log.Warn("write the task's tombstone; retrying", "key", key, "err", err)
		if !sleepCtx(ctx, settleRetry) {
			return false
		}
	}
}

// ackSyncRetry acks del until the server confirms it, for up to
// ackConfirmWindow (a durable deleted under a held delivery never answers).
// A repeat ack of a message already acked is confirmed too, so a retry after
// a lost reply ends.
func (d *Dispatcher) ackSyncRetry(ctx context.Context, del lib.Delivery) bool {
	ctx, cancel := context.WithTimeout(ctx, ackConfirmWindow)
	defer cancel()
	for {
		actx, cancel := context.WithTimeout(ctx, kvOpTimeout)
		err := del.AckSync(actx)
		cancel()
		if err == nil {
			return true
		}
		if !sleepCtx(ctx, settleRetry) {
			return false
		}
	}
}

func (d *Dispatcher) ackRetry(ctx context.Context, del lib.Delivery) bool {
	for del.Ack() != nil {
		if !sleepCtx(ctx, settleRetry) {
			return false
		}
	}
	return true
}

// heldOnLocked is the holding for a task in (profile, tier) confirmed to
// pod, of either kind, or nil. Callers hold d.mu.
func (d *Dispatcher) heldOnLocked(profile, tier, pod, taskID string) *holding {
	for _, kind := range submitKinds {
		if h := d.active[holdKey{profile, tier, kind, taskID}]; h != nil && h.pod == pod && h.confirmed {
			return h
		}
	}
	return nil
}

// heldAnywhereLocked reports whether a task in (profile, tier) is held here
// at all. Callers hold d.mu.
func (d *Dispatcher) heldAnywhereLocked(profile, tier, taskID string) bool {
	for _, kind := range submitKinds {
		if d.active[holdKey{profile, tier, kind, taskID}] != nil {
			return true
		}
	}
	return false
}

// allowUnknown spends one of a pod's answers for tasks it doesn't hold, and
// says whether to log about it. An answer over the budget is dropped and
// counted.
func (d *Dispatcher) allowUnknown(profile, tier, pod string) (allowed, logIt bool) {
	now := d.now()
	id := profile + "." + tier + "." + pod
	d.mu.Lock()
	defer d.mu.Unlock()
	b := d.answers[id]
	if b == nil {
		b = &answerBudget{}
		d.answers[id] = b
	}
	if now.Sub(b.window) >= unknownAnswerWindow {
		b.window, b.n = now, 0
	}
	if b.n >= unknownAnswersPerWindow {
		b.dropped++
		d.droppedAnswers.Add(1)
		return false, false
	}
	b.n++
	if now.Sub(b.lastLog) >= unknownAnswerLogEvery {
		b.lastLog = now
		return true, true
	}
	return true, false
}

// onAccept routes a worker's accept to the offer waiting on it. The pod is
// the subject's token, never a payload field, so an accept on one pod's
// subject never answers another pod's offer. Any other accept (a late one
// for an offer that timed out, one for a task never offered to this pod) is
// answered with an abandon, so the worker never runs a task it was not
// confirmed; a repeat of an accept already confirmed is ignored. Those
// answers are held to the pod's budget.
func (d *Dispatcher) onAccept(msg *nats.Msg) {
	profile, tier, pod, ok := answerSubject(msg.Subject, "accept")
	if !ok {
		return
	}
	var acc lib.DispatchAccept
	if err := json.Unmarshal(msg.Data, &acc); err != nil || acc.Validate() != nil {
		if allowed, logIt := d.allowUnknown(profile, tier, pod); allowed && logIt {
			d.log.Warn("ignored a malformed accept", "subject", msg.Subject)
		}
		return
	}
	d.mu.Lock()
	ch := d.offers[offerKey{profile, tier, pod, acc.TaskID}]
	repeat := ch == nil && d.heldOnLocked(profile, tier, pod, acc.TaskID) != nil
	d.mu.Unlock()
	if ch != nil {
		select {
		case ch <- acc:
		default:
		}
		return
	}
	if repeat || !acc.Accepted {
		return // already confirmed, or a decline that needs nothing
	}
	allowed, logIt := d.allowUnknown(profile, tier, pod)
	if !allowed {
		return
	}
	if logIt {
		d.log.Warn("abandoning an accept no live offer waits on", "subject", msg.Subject, lib.LogKeyTask, acc.TaskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
	}
	_ = d.send(lib.DispatchSubject(profile, tier, pod),
		lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: acc.TaskID, Reason: abandonWithdrawn})
}

// onRenewal routes a renewal to the hold for that task, if this dispatcher
// confirmed the task to the pod the subject names. A renewal for a task held
// here otherwise is ignored. One for a task not held here at all (a
// restart's redeliveries arrive up to an AckWait later) refreshes the record
// only if the bucket shows the task on that same pod. Everything but a held
// task's own renewals is held to the pod's budget.
func (d *Dispatcher) onRenewal(msg *nats.Msg) {
	profile, tier, pod, ok := answerSubject(msg.Subject, "lease")
	if !ok {
		return
	}
	var r lib.LeaseRenewal
	if err := json.Unmarshal(msg.Data, &r); err != nil || r.Validate() != nil {
		if allowed, logIt := d.allowUnknown(profile, tier, pod); allowed && logIt {
			d.log.Warn("ignored a malformed renewal", "subject", msg.Subject)
		}
		return
	}
	// The state is the worker's text: bounded to its label here, once, so
	// what the log, the holding and the released map carry is never more
	// than a word (workerStateOf).
	r.State = workerStateOf(r.State)
	d.mu.Lock()
	h := d.heldOnLocked(profile, tier, pod, r.TaskID)
	elsewhere := h == nil && d.heldAnywhereLocked(profile, tier, r.TaskID)
	d.mu.Unlock()
	if h != nil {
		deliverRenewal(h, renewal{pod: pod, final: r.Final, state: r.State})
		return
	}
	allowed, logIt := d.allowUnknown(profile, tier, pod)
	if !allowed {
		return
	}
	if elsewhere {
		if logIt {
			d.log.Warn("ignored a renewal for a task not confirmed to this pod", "subject", msg.Subject, lib.LogKeyTask, r.TaskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
		}
		return
	}
	key := lib.ProfileLeaseKey(profile, tier, pod, r.TaskID)
	// A plain renewal with one already being looked up is redundant; a
	// final one never is.
	busyKey := key
	if r.Final {
		busyKey += ".final"
	}
	d.mu.Lock()
	skip := d.orphanBusy[busyKey]
	if !skip {
		select {
		case d.orphanSem <- struct{}{}:
			d.orphanBusy[busyKey] = true
		default:
			skip = true // every lookup slot is taken: drop it
			d.droppedAnswers.Add(1)
		}
	}
	d.mu.Unlock()
	if skip {
		return
	}
	go func() {
		defer func() {
			d.mu.Lock()
			delete(d.orphanBusy, busyKey)
			d.mu.Unlock()
			<-d.orphanSem
		}()
		d.renewOrphan(profile, tier, pod, key, r, logIt)
	}()
}

// deliverRenewal hands a renewal to its hold. A full buffer drops a plain
// renewal (the next one renews); a final one must land, by one goroutine per
// hold at most.
func deliverRenewal(h *holding, rn renewal) {
	select {
	case h.renewals <- rn:
	default:
		if rn.final && h.finalQueued.CompareAndSwap(false, true) {
			go func() {
				select {
				case h.renewals <- rn:
				case <-h.done:
				}
			}()
		}
	}
}

// renewOrphan handles a renewal for a task not held here: refreshed (by
// compare-and-set, so a record deleted meanwhile stays deleted) when the
// bucket holds it under this pod's key, ignored otherwise. A final one is
// remembered, so the task is settled, not failed, when its submission comes
// back, unless a hold took the task during the lookup (adopt registers it
// and reads released under one lock): then the final is that hold's. A
// tombstone is never renewed: its task is over.
func (d *Dispatcher) renewOrphan(profile, tier, pod, key string, r lib.LeaseRenewal, logIt bool) {
	log := d.log.With(lib.LogKeyTask, r.TaskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
	ctx, cancel := context.WithTimeout(context.Background(), kvOpTimeout)
	defer cancel()
	kv, err := d.bus.KV(ctx, lib.ProfileLeaseBucket)
	if err != nil {
		if logIt {
			log.Warn("renewal for a task not held here: lease bucket unavailable", "key", key, "err", err)
		}
		return
	}
	entry, err := kv.Get(ctx, key)
	if err != nil {
		if logIt {
			log.Warn("ignored a renewal for a task not confirmed to this pod", "key", key, "err", err)
		}
		return
	}
	rec, readable := d.decodeLease(key, entry.Value(), entry.Created())
	if rec.Finished() {
		// The task is over: a tombstone is never renewed back to life.
		if logIt {
			log.Warn("ignored a renewal for a finished task", "key", key, "final", r.Final)
		}
		return
	}
	if r.Final {
		d.mu.Lock()
		h := d.heldOnLocked(profile, tier, pod, r.TaskID)
		if h == nil {
			d.released[key] = releasedFinal{at: d.now(), state: r.State}
		}
		d.mu.Unlock()
		if h != nil {
			deliverRenewal(h, renewal{pod: pod, final: true, state: r.State})
		}
		return
	}
	if !readable {
		// The renewal is the task's sign of life, from the pod its key
		// names: the record is written back readable (the dispatcher is the
		// bucket's one writer, by compare-and-set as for any refresh), or a
		// re-adoption after the restart grace would fail a live task.
		log.Warn("renewal for a task not held here rewrites its unreadable record", "key", key)
	}
	now := d.now()
	rec.RenewedAt, rec.ExpiresAt = now, now.Add(recordLease(rec, seconds(d.src.Config().LeaseSeconds)))
	data, err := json.Marshal(rec)
	if err != nil {
		return
	}
	if _, err := kv.Update(ctx, key, data, entry.Revision()); err != nil {
		log.Debug("renewal for a task not held here: record moved meanwhile", "key", key, "err", err)
	}
}

// prune drops the in-memory state nothing will read again: finals heard
// for tasks whose submission never came back, verifier permits past their
// use, idle answer budgets, and unbound durables whose last hold returned.
func (d *Dispatcher) prune() {
	now := d.now()
	d.mu.Lock()
	for key, rel := range d.released {
		if now.Sub(rel.at) > d.cfg.SweepAfter {
			delete(d.released, key)
		}
	}
	for hk, p := range d.verified {
		if now.Sub(p.at) > verifiedFor {
			delete(d.verified, hk)
		}
	}
	for id, b := range d.answers {
		if now.Sub(b.window) > unknownAnswerLogEvery {
			delete(d.answers, id)
		}
	}
	draining := d.draining
	d.draining = nil
	d.mu.Unlock()
	// An unbound durable with no hold left running is done with. Wait on a
	// context already done answers at once.
	done, cancel := context.WithCancel(context.Background())
	cancel()
	var keep []lib.HeldSubscription
	for _, s := range draining {
		if s.Wait(done) == nil {
			s.Stop()
			continue
		}
		keep = append(keep, s)
	}
	d.mu.Lock()
	d.draining = append(d.draining, keep...)
	d.mu.Unlock()
}

// sweep deletes lease records nothing will read again, by revision, so a
// record written meanwhile stays:
//   - a tombstone once it is older than the submit stream's retention plus
//     tombstoneMargin: no replay of its submission can come any more;
//   - a running lease expired for longer than SweepAfter, held by no hold
//     here, in a (profile, tier) whose durables are all bound (so a
//     submission still on the stream would have come back and been
//     re-adopted long since). An unreadable record is one written when its
//     entry was (decodeLease), so it waits the same.
//
// It reads the bucket in one pass, under one kvOpTimeout; a pass cut short
// is logged, and the next sweep reads everything again.
func (d *Dispatcher) sweep(ctx context.Context) {
	kctx, cancel := context.WithTimeout(ctx, kvOpTimeout)
	defer cancel()
	kv, err := d.bus.KV(kctx, lib.ProfileLeaseBucket)
	if err != nil {
		d.log.Warn("lease sweep: bucket unavailable", "err", err)
		return
	}
	cfg := d.src.Config()
	now := d.now()
	read := 0
	err = watchLeases(kctx, kv, ">", func(entry jetstream.KeyValueEntry) {
		read++
		k := entry.Key()
		t := strings.Split(k, ".")
		if len(t) != 4 {
			return
		}
		profile, tier, taskID := t[0], t[1], t[3]
		d.mu.Lock()
		held := d.heldAnywhereLocked(profile, tier, taskID)
		bound := d.tierBoundLocked(cfg, profile, tier)
		d.mu.Unlock()
		if held {
			return
		}
		rec, _ := d.decodeLease(k, entry.Value(), entry.Created())
		if rec.Finished() {
			// Bound or not: the stream drops the submission at its age
			// limit either way.
			if keepUntil := rec.FinishedAt.Add(submitRetention(cfg) + tombstoneMargin); now.Before(keepUntil) {
				return
			}
			if err := kv.Delete(kctx, k, jetstream.LastRevision(entry.Revision())); err != nil {
				d.log.Debug("lease sweep: tombstone moved meanwhile", "key", k, "err", err, lib.LogKeyTask, taskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
				return
			}
			d.log.Info("swept a tombstone past the submit stream's retention", "key", k, "finishedAt", rec.FinishedAt, lib.LogKeyTask, taskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
			return
		}
		if !bound || !rec.Expired(now, d.cfg.SweepAfter) {
			return
		}
		if err := kv.Delete(kctx, k, jetstream.LastRevision(entry.Revision())); err != nil {
			d.log.Debug("lease sweep: record moved meanwhile", "key", k, "err", err, lib.LogKeyTask, taskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
			return
		}
		d.log.Info("swept a lease record nothing holds", "key", k, "expiresAt", rec.ExpiresAt, lib.LogKeyTask, taskID, lib.LogKeyProfile, profile, lib.LogKeyTier, tier)
	})
	if err != nil {
		// The next sweep starts over; say so, rather than leave the rest
		// unread without a word.
		d.log.Warn("lease sweep cut short; the next sweep reads the rest", "read", read, "err", err)
	}
}

// watchLeases calls fn with each record in the lease bucket under filter, in
// one pass (a watch's initial values, never one round trip each), and
// returns once they are all in, or with the error that cut the pass short.
func watchLeases(ctx context.Context, kv jetstream.KeyValue, filter string, fn func(jetstream.KeyValueEntry)) error {
	w, err := kv.WatchFiltered(ctx, []string{filter}, jetstream.IgnoreDeletes())
	if err != nil {
		return err
	}
	defer func() { _ = w.Stop() }()
	for {
		select {
		case entry, open := <-w.Updates():
			if !open {
				// The watch ended before its initial values did.
				return errors.Join(errWatchEnded, ctx.Err())
			}
			if entry == nil {
				// The initial values are all in.
				return nil
			}
			fn(entry)
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// submitRetention is how long the submit stream keeps a submission, which
// a tombstone must outlive: the max age the operator renders in the install
// config, the longer of the constant it creates the stream with and the
// live stream's own when its provision Job reports a longer one (#4948). It
// is never less than lib.ProfileSubmitRetention, so a config can't take a
// tombstone below the compiled 72h. A config with no value (an older
// operator) gets the fixed value.
func submitRetention(cfg lib.DispatchConfig) time.Duration {
	return max(time.Duration(cfg.SubmitRetentionSeconds)*time.Second, lib.ProfileSubmitRetention)
}

// tierBoundLocked reports whether every durable of a (profile, tier) the
// config derives is bound. Callers hold d.mu.
func (d *Dispatcher) tierBoundLocked(cfg lib.DispatchConfig, profile, tier string) bool {
	prof, ok := profileOf(cfg, profile)
	if !ok {
		return false
	}
	n := 0
	for _, dur := range prof.DerivedDurables() {
		if dur.Tier != tier {
			continue
		}
		if d.subs[dur.Name] == nil {
			return false
		}
		n++
	}
	return n > 0
}

// answerSubject splits a2a.dispatch.<profile>.<tier>.<pod>.<class>.
func answerSubject(subject, class string) (profile, tier, pod string, ok bool) {
	t := strings.Split(subject, ".")
	if len(t) != answerTokens || t[len(t)-1] != class {
		return "", "", "", false
	}
	return t[2], t[3], t[4], true
}

// decodeLease is how every reader sees a PROFILE_LEASES value. A record
// that doesn't decode, or decodes as neither a tombstone nor a running
// record with a renewal and an expiry (not this dispatcher's shape), has
// one meaning everywhere: a started task that is not over, whose last sign
// of life is the entry's own write. So it has the times a record written
// then would have: confirmed and renewed at
// written, expiring a configured lease later, with no offer terms. readable
// is false for it, for the logs. Corruption and an incompatible change to
// lib.LeaseRecord are the only ways to reach it.
func (d *Dispatcher) decodeLease(key string, value []byte, written time.Time) (rec lib.LeaseRecord, readable bool) {
	if json.Unmarshal(value, &rec) == nil && (rec.Finished() || !rec.RenewedAt.IsZero() && !rec.ExpiresAt.IsZero()) {
		return rec, true
	}
	lease := seconds(d.src.Config().LeaseSeconds)
	return lib.LeaseRecord{TaskID: keyTask(key), Pod: keyPod(key),
		ConfirmedAt: written, RenewedAt: written, ExpiresAt: written.Add(lease)}, false
}

// keyTask is the task token of a lease key, <profile>.<tier>.<pod>.<task>.
func keyTask(key string) string {
	t := strings.Split(key, ".")
	if len(t) != strings.Count(lib.ProfileLeaseKey("p", "t", "x", "k"), ".")+1 {
		return ""
	}
	return t[3]
}

// keyPod is the pod token of a lease key, <profile>.<tier>.<pod>.<task>:
// the key, which only the dispatcher writes, is the pod's identity, not
// the record's Pod field.
func keyPod(key string) string {
	t := strings.Split(key, ".")
	if len(t) != strings.Count(lib.ProfileLeaseKey("p", "t", "x", "k"), ".")+1 {
		return ""
	}
	return t[2]
}

func (d *Dispatcher) send(subject string, msg lib.DispatchMessage) error {
	if err := msg.Validate(); err != nil {
		return err
	}
	data, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	nc := d.bus.Conn()
	if nc == nil {
		return errors.New("not connected")
	}
	if d.onSend != nil {
		d.onSend(subject, msg)
	}
	return nc.Publish(subject, data)
}

// findLease looks the task up by ProfileLeaseKeyFilter. With more than one
// record a tombstone wins (the task is over, whatever else the bucket
// holds), else the latest renewed. log is the task's logger.
func (d *Dispatcher) findLease(ctx context.Context, log *slog.Logger, profile, tier, taskID string) (lib.LeaseRecord, string, bool, error) {
	kctx, cancel := context.WithTimeout(ctx, kvOpTimeout)
	defer cancel()
	kv, err := d.bus.KV(kctx, lib.ProfileLeaseBucket)
	if err != nil {
		return lib.LeaseRecord{}, "", false, err
	}
	lister, err := kv.ListKeysFiltered(kctx, lib.ProfileLeaseKeyFilter(profile, tier, taskID))
	if err != nil {
		return lib.LeaseRecord{}, "", false, err
	}
	var keys []string
	for k := range lister.Keys() {
		keys = append(keys, k)
	}
	if kctx.Err() != nil {
		return lib.LeaseRecord{}, "", false, kctx.Err()
	}
	sort.Strings(keys)
	var best lib.LeaseRecord
	var bestKey string
	for _, k := range keys {
		entry, err := kv.Get(kctx, k)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			return lib.LeaseRecord{}, "", false, err
		}
		rec, readable := d.decodeLease(k, entry.Value(), entry.Created())
		if !readable {
			log.Warn("unreadable lease record; treating the task as started at its write", "key", k, "written", entry.Created())
		}
		if bestKey == "" || (rec.Finished() && !best.Finished()) ||
			(rec.Finished() == best.Finished() && rec.RenewedAt.After(best.RenewedAt)) {
			best, bestKey = rec, k
		}
	}
	if bestKey == "" {
		return lib.LeaseRecord{}, "", false, nil
	}
	best.TaskID = taskID
	best.Pod = keyPod(bestKey)
	return best, bestKey, true, nil
}

// leasedPods is the pods that hold a live lease record in a (profile,
// tier): one not expired, given grace. A record past that is no worker's
// current task (its worker died, or it is garbage the sweep has yet to
// remove), so it doesn't keep its pod from new work; nor does a tombstone,
// which Expired always reports expired. Every hand-off asks, and the bucket
// keeps every finished task's tombstone for the submit stream's retention,
// so the records are read in one pass (a watch's initial values), never one
// round trip each.
func (d *Dispatcher) leasedPods(ctx context.Context, profile, tier string, grace time.Duration) (map[string]bool, error) {
	kctx, cancel := context.WithTimeout(ctx, kvOpTimeout)
	defer cancel()
	kv, err := d.bus.KV(kctx, lib.ProfileLeaseBucket)
	if err != nil {
		return nil, err
	}
	now := d.now()
	pods := map[string]bool{}
	err = watchLeases(kctx, kv, lib.ProfileLeaseKeyFilter(profile, tier, "*"), func(entry jetstream.KeyValueEntry) {
		pod := keyPod(entry.Key())
		if pod == "" || pods[pod] {
			return
		}
		if rec, _ := d.decodeLease(entry.Key(), entry.Value(), entry.Created()); rec.Expired(now, grace) {
			return
		}
		pods[pod] = true
	})
	if err != nil {
		return nil, err
	}
	return pods, nil
}

func (d *Dispatcher) putLease(ctx context.Context, key string, rec lib.LeaseRecord) error {
	if err := rec.Validate(); err != nil {
		return err
	}
	kctx, cancel := context.WithTimeout(ctx, kvOpTimeout)
	defer cancel()
	data, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	kv, err := d.bus.KV(kctx, lib.ProfileLeaseBucket)
	if err != nil {
		return err
	}
	_, err = kv.Put(kctx, key, data)
	return err
}

func sleepCtx(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-ctx.Done():
		return false
	}
}

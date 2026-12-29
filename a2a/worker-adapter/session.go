package workeradapter

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// watchRecreateAttempts and watchRecreateBackoff bound the watcher's
// recovery when its consumer cannot be created or keeps failing on a bus it
// can reach, sized like the in consumer's. A failure while the bus can't be
// reached at all spends none of it: the watcher waits for the connection to
// come back, however long that takes (nextTask, gke-labs#7090). Past them the
// process exits: the pod reaches a terminal phase, the gateway's sweep closes
// any task routed to it, and the next turn spawns a fresh pod. An idle pod
// that cannot see its own subjects is worse than none. Variables so tests can
// scale them.
var (
	watchRecreateAttempts = 12
	watchRecreateBackoff  = 5 * time.Second
)

const (
	// watchPoll is how long one idle pull on the task watcher waits before
	// asking again. A pending pull keeps the consumer active, so it is the
	// gap between pulls, not this, that the five-second inactivity
	// threshold measures; the value only paces how often an idle pod asks.
	watchPoll = 30 * time.Second
	// maxPendingBehindSubmission is how many messages may wait behind a new
	// task's first message for the watcher to take it as the submission
	// (take). An eviction by the per-subject cap leaves at least the cap less
	// one behind it, so the check holds on any TASKS whose cap is above this
	// plus one: the render's is 4096, and an older stream has none. The
	// gateway publishes one message per chat message, so nothing a person or
	// a wake's follow-ups do stacks this many behind a submission in the
	// seconds the watcher may lag.
	maxPendingBehindSubmission = 32
	// warmStatusReadHeaderTimeout bounds a request's headers on the warm
	// status endpoint.
	warmStatusReadHeaderTimeout = 5 * time.Second
	// warmStatusNetwork is the network warm status listeners bind when
	// WarmStatusListener is nil.
	warmStatusNetwork = "tcp"
)

// errWatcherConnRenewed marks an idle pull canceled because the raw bus
// connection disconnected or reconnected, so nextTask recreates the consumer
// at w.next without waiting out the heartbeat timeout or watchRecreateBackoff.
var errWatcherConnRenewed = errors.New("the bus connection reconnected while the watcher was waiting")

// runSessionLoop is a reused session pod's life after its first task: wait for
// the conversation's next task on the pod's own subjects, run it, report its
// terminal, and wait again, until SIGTERM.
//
// Each task runs exactly as the first did (execute), with two differences
// that are the point of keeping the pod: the harness resumes the session the
// previous run left (--resume), so the model has the whole conversation
// without a primer, and nothing here pays a pod start.
//
// The loop ends, and the process with it, on:
//   - SIGTERM while idle: nothing is owed to anyone, so nothing is published
//     and the Result is zero (exit 0). This is the gateway's reap, its cap
//     eviction, or a node drain.
//   - SIGTERM mid-task: that task's eviction terminal, as in a one-task pod.
//   - a task that ended without its terminal on the bus, or before the
//     adapter could tell: the pod must reach a terminal phase so the
//     gateway's sweep closes the task, rather than sit live with it open.
//   - a harness run that reported no session: a next turn run without one
//     would have neither the conversation nor the primer, and a resumed run
//     that failed before saying may have failed on the session it was
//     given. Exiting hands the next turn to a cold start, which has the
//     primer. The one exception is a resumed turn stopped before the
//     harness's init line: the previous session is still there, so the loop
//     keeps it and goes on.
//   - a turn refused before its harness ran, for a reason in the pod's own
//     state (turnOutcome.podBroken): every later turn here would be refused
//     the same way, and a cold start has a clean pod.
func runSessionLoop(ctx context.Context, cfg Config, b *busConns, firstTask string, firstSeq uint64, first turnOutcome) (Result, error) {
	w := &taskWatcher{
		nc:      b.nc,
		js:      b.js,
		log:     cfg.Logger,
		stem:    cfg.consumerStem(),
		addr:    cfg.Addressee(),
		next:    firstSeq + 1,
		handled: map[string]bool{firstTask: true},
	}
	return sessionLoop(ctx, cfg, b, w, first)
}

// runWarm is a warm pod's life (Config.Warm): no task named at start, so it
// opens the task watcher on its own `…in` subjects reading only what is
// published from then on (DeliverNewPolicy), reports itself ready once the
// watcher's consumer exists (WarmStatusAddr, read by the pod's readiness
// probe), and runs the first task that arrives exactly as a reused pod runs
// its next turn: the same execute, so the same capability check before any
// harness starts. From there it is a reused session pod (sessionLoop).
//
// Reading only new messages misses nothing it is owed: the gateway claims
// only a Ready pod, and the pod is Ready only once the consumer exists, so a
// claimed conversation's first task is published after the consumer's start.
// What it keeps out is whatever TASKS still holds under the same name: a
// minted name can repeat one an earlier pod had within the stream's
// retention, and that pod's unfinished task must never run here. (The
// gateway's pool also never mints a name TASKS holds; this is the pod's own
// half.) The consumer is the one the callout grants every session pod
// (`<pod>-origin`, filtered `a2a.tasks.<pod>.*.in`).
//
// The wait is bounded by WarmIdle. A pod nobody claimed in that time exits
// with nothing to publish (exit 0): the gateway's pool has replaced it
// already, and under a gateway that predates warm pods (a rollback) it is
// what frees the slot, since that gateway's sweep deletes a terminal pod
// with no task annotations.
func runWarm(ctx context.Context, cfg Config, b *busConns) (Result, error) {
	log := cfg.Logger
	w := &taskWatcher{
		nc:      b.nc,
		js:      b.js,
		log:     log,
		stem:    cfg.consumerStem(),
		addr:    cfg.Addressee(),
		fromNew: true,
		handled: map[string]bool{},
		onLive:  func() { serveWarmStatus(ctx, cfg) },
	}
	waitCtx, cancelWait := ctx, context.CancelFunc(func() {})
	if cfg.WarmIdle > 0 {
		waitCtx, cancelWait = context.WithTimeout(ctx, cfg.WarmIdle)
	}
	origin, seq, err := w.nextTask(waitCtx)
	cancelWait()
	if err != nil {
		if ctx.Err() != nil {
			log.Info("SIGTERM while warm and unclaimed; exiting with nothing to publish")
			return Result{}, nil
		}
		if waitCtx.Err() != nil {
			log.Info("no conversation claimed this warm pod in time; exiting with nothing to publish", "waited", cfg.WarmIdle)
			return Result{}, nil
		}
		return Result{}, fmt.Errorf("waiting for the first task: %w", err)
	}
	turn := cfg
	turn.TaskID = origin.TaskID
	turn.Logger = withEnvelopeKeys(withTaskKey(log, origin.TaskID), origin)
	turn.Logger.Info("first task taken by a warm pod", "seq", seq)
	out := newTaskAdapter(turn, b).execute(ctx, origin, seq, turnPlan{primer: cfg.Primer})
	out.task = origin.TaskID
	return sessionLoop(ctx, cfg, b, w, out)
}

// serveWarmStatus starts the warm pod's status endpoint: 200 on
// lib.SessionWarmReadyPath, from now until ctx ends, whatever the pod does
// after its claim. A listen failure is logged and leaves the pod unready, so
// the gateway never claims it and its pool replaces it: a pod that is never
// handed a task is the safe failure.
func serveWarmStatus(ctx context.Context, cfg Config) {
	ln := cfg.WarmStatusListener
	if ln == nil {
		if cfg.WarmStatusAddr == "" {
			return
		}
		var err error
		ln, err = net.Listen(warmStatusNetwork, cfg.WarmStatusAddr)
		if err != nil {
			cfg.Logger.Error("could not serve this warm pod's status; it will not be claimed", "addr", cfg.WarmStatusAddr, "err", err)
			return
		}
	}
	mux := http.NewServeMux()
	mux.HandleFunc(lib.SessionWarmReadyPath, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: warmStatusReadHeaderTimeout}
	go func() { _ = srv.Serve(ln) }()
	go func() {
		<-ctx.Done()
		_ = srv.Close()
	}()
	cfg.Logger.Info("warm pod ready: its task watcher is live", "addr", ln.Addr().String())
}

// sessionLoop is runSessionLoop's body over a watcher already positioned,
// from the outcome of the task the pod has just run.
func sessionLoop(ctx context.Context, cfg Config, b *busConns, w *taskWatcher, first turnOutcome) (Result, error) {
	log := cfg.Logger
	primer, resume := cfg.Primer, ""
	// framed is the pushed reports framed into the harness session the
	// next run resumes. It lives as long as that session does: the loop
	// ends whenever the session is lost, and the next pod starts empty.
	framed := &framedReports{}
	out := first
	for {
		if out.launched {
			switch {
			case out.harnessSession != "" && keepsOnlyCompletedTurns(cfg.driver()) && (out.res.State != lib.StateCompleted || !out.harnessResult) && !out.turnCommitted:
				// This driver's conversation keeps a turn only when it
				// completes, so a task none of whose turns completed added
				// nothing: the loop stays where it was. Before any turn has
				// completed that means the next run starts fresh with the
				// primer; after one, it resumes the same conversation. A
				// task that ended completed with no result the harness
				// wrote (a turn that delegated is ended before its result)
				// added nothing either (#8584). A task whose earlier turn
				// completed on a process a later one replaced
				// (turnCommitted) added that turn, and resumes below.
				log.Warn("no turn of the task was kept, and this harness keeps only completed turns; the next run starts from the conversation as it was",
					lib.LogKeyTask, out.lastTask(cfg), "resume", resume != "", "state", out.res.State)
			case out.harnessSession != "":
				// The primer went into a harness session that said it
				// exists, so every later run resumes it instead. So did
				// the report the run framed, if any: but a harness that
				// keeps only completed turns kept it only if one of the
				// task's turns wrote a result. A turn the adapter ended
				// first (a delegation ends the turn and the task completes)
				// left nothing, so the next reply under the report frames
				// it again.
				resume, primer = out.harnessSession, ""
				if out.harnessResult || !keepsOnlyCompletedTurns(cfg.driver()) {
					framed.add(out.reportFramed)
				}
			case resume != "" && out.res.State == lib.StateCanceled:
				log.Warn("the turn was stopped before the harness reported its session; keeping the one it was resuming",
					lib.LogKeyTask, out.lastTask(cfg), "session", resume)
			default:
				log.Warn("the harness reported no session to resume; exiting so the next turn starts cold with the conversation so far",
					lib.LogKeyTask, out.lastTask(cfg))
				return out.res, out.err
			}
		}
		if out.podBroken {
			log.Warn("the turn was refused before its harness ran; exiting so the next turn starts on a fresh pod",
				lib.LogKeyTask, out.lastTask(cfg))
			return out.res, out.err
		}
		if out.err != nil || out.res.Evicted || ctx.Err() != nil {
			return out.res, out.err
		}
		origin, seq, err := w.nextTask(ctx)
		if err != nil {
			if ctx.Err() != nil {
				log.Info("SIGTERM while idle; exiting with nothing to publish")
				return Result{}, nil
			}
			return Result{}, fmt.Errorf("waiting for the next task: %w", err)
		}
		// A new logger for each task, from the pod's: no key of the task
		// before stays on it.
		turn := cfg
		turn.TaskID = origin.TaskID
		turn.Logger = withEnvelopeKeys(withTaskKey(log, origin.TaskID), origin)
		turn.Logger.Info("next task taken from the session's own subjects", "seq", seq,
			"resume", resume != "")
		out = newTaskAdapter(turn, b).execute(ctx, origin, seq,
			turnPlan{primer: primer, resume: resume, framed: framed})
		out.task = origin.TaskID
	}
}

// lastTask names the task an outcome belongs to, for a log line.
func (o turnOutcome) lastTask(cfg Config) string {
	if o.task != "" {
		return o.task
	}
	return cfg.TaskID
}

// taskWatcher finds the next task addressed to this session. It reads every
// `…in` subject of the session from one position onward, through the one
// consumer name the callout grants for it with exactly this filter
// (authcallout/session.go: CREATE on `<pod>-origin` filtered
// `a2a.tasks.<pod>.*.in`), so it reaches nothing the first task's origin
// fetch could not. A new task is the first kind:message on a task id this pod
// has not run; everything else on those subjects is a steer, follow-up or
// cancel for a task that has already ended, and is passed over.
type taskWatcher struct {
	nc   *nats.Conn
	js   jetstream.JetStream
	log  *slog.Logger
	stem string
	addr string
	// next is the stream sequence the next read starts at: one past the
	// last message looked at, so a recreated consumer neither repeats nor
	// skips anything.
	next uint64
	// fromNew makes the first consumer read only messages published after
	// it exists (a warm pod, runWarm); its start is then taken as next, so a
	// recreated consumer resumes there rather than skipping what came since.
	fromNew bool
	handled map[string]bool
	// onLive, when set, runs once, the first time the watcher's consumer
	// exists (a warm pod's readiness).
	onLive func()
	// boundReconnects is w.nc's reconnect count when the current consumer
	// was created, so read notices a connection renewal while idle.
	boundReconnects uint64
}

// nextTask blocks until a new task's submission arrives, or ctx ends.
func (w *taskWatcher) nextTask(ctx context.Context) (*lib.Envelope, uint64, error) {
	filter := lib.TaskInSubject(w.addr, "*")
	nc := w.nc
	if nc == nil {
		nc = w.js.Conn()
	}
	failures := 0
	for {
		if err := waitForBus(ctx, nc); err != nil {
			return nil, 0, fmt.Errorf("task watcher on %s: %w", filter, err)
		}
		reconnects := nc.Stats().Reconnects
		var healthy bool
		cons, err := w.consumer(ctx, filter)
		if err == nil {
			if w.onLive != nil {
				w.onLive()
				w.onLive = nil
			}
			if failures > 0 {
				// The pair to the Warn below, so a live run shows the
				// recovery and not only the loss.
				w.log.Info("task watcher recreated its consumer", "filter", filter, "resumeSeq", w.next)
			}
			var env *lib.Envelope
			var seq uint64
			env, seq, healthy, err = w.read(ctx, cons)
			if err == nil {
				return env, seq, nil
			}
			if errors.Is(err, errSubmissionUnproven) {
				// Not the consumer's fault, and a new consumer would read
				// the same thing.
				return nil, 0, err
			}
			if healthy {
				failures = 0
			}
		}
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		if errors.Is(err, jetstream.ErrServerShutdown) && shutdownIsOwnServer(cons, nc) {
			// The server said it is going down; the connection drops a
			// moment later. Wait for that, so the next attempt waits for
			// the bus to come back rather than meeting it mid-shutdown. A
			// drop since the attempt began already counts: a read returns
			// at a reconnect (errWatcherConnRenewed), so the attempt's
			// count is current. A notice from another server drops nothing
			// here; the next attempt recreates the consumer on a server
			// still up.
			waitForDrop(ctx, nc, reconnects)
		}
		if nc.IsClosed() {
			return nil, 0, fmt.Errorf("task watcher on %s: %w", filter, errBusClosed)
		}
		if nc.Status() != nats.CONNECTED || nc.Stats().Reconnects != reconnects {
			// The bus went away under this attempt: an outage, not a bus
			// that answers and refuses, so it spends none of the budget
			// (gke-labs#7090). The next attempt waits for the connection
			// to come back, however long that takes; while the bus is
			// down the pod's activeDeadlineSeconds still bounds it, and
			// once it's back the gateway's idle reap does.
			// A connection already back is a renewal, a grant expiry
			// among them, which happens to every reused pod; only a bus
			// still away is worth a warning.
			if nc.Status() == nats.CONNECTED {
				w.log.Info("task watcher's bus connection was renewed; recreating its consumer", "filter", filter, "resumeSeq", w.next, "err", err)
			} else {
				w.log.Warn("task watcher lost the bus; waiting for it to come back", "filter", filter, "resumeSeq", w.next, "err", err)
			}
			continue
		}
		failures++
		if failures >= watchRecreateAttempts {
			return nil, 0, fmt.Errorf("task watcher on %s failed %d times in a row: %w", filter, failures, err)
		}
		w.log.Warn("task watcher lost its consumer; recreating", "filter", filter, "resumeSeq", w.next, "err", err)
		if healthy {
			continue
		}
		select {
		case <-ctx.Done():
			return nil, 0, ctx.Err()
		case <-time.After(watchRecreateBackoff):
		}
	}
}

// consumer (re)creates the watcher's consumer at w.next. The name is the
// origin role's, which the first task's fetch already used with another
// filter and start, and a consumer's deliver policy cannot be updated in
// place, so the old one is deleted first; not finding it is the usual case.
func (w *taskWatcher) consumer(ctx context.Context, filter string) (jetstream.Consumer, error) {
	name := lib.SessionConsumerName(w.stem, lib.SessionConsumerOrigin)
	_ = deleteConsumer(ctx, w.nc, w.js, name)
	if w.fromNew {
		cons, reconnects, err := createConsumer(ctx, w.nc, w.js, sessionConsumerConfig(name, filter, jetstream.ConsumerConfig{
			DeliverPolicy: jetstream.DeliverNewPolicy,
		}))
		if err != nil {
			return nil, err
		}
		// A new-only consumer starts one past the stream's last sequence
		// and reports that as delivered, so the next read is from there.
		w.next = cons.CachedInfo().Delivered.Stream + 1
		w.fromNew = false
		w.boundReconnects = reconnects
		return cons, nil
	}
	cons, reconnects, err := createConsumer(ctx, w.nc, w.js, sessionConsumerConfig(name, filter, jetstream.ConsumerConfig{
		DeliverPolicy: jetstream.DeliverByStartSequencePolicy,
		OptStartSeq:   w.next,
	}))
	if err != nil {
		return nil, err
	}
	w.boundReconnects = reconnects
	return cons, nil
}

// connChanged reports whether w.nc has disconnected or reconnected since
// the current consumer was created.
func (w *taskWatcher) connChanged() bool {
	if w.nc == nil {
		return false
	}
	return !w.nc.IsConnected() || w.nc.Stats().Reconnects != w.boundReconnects
}

// read pulls from the consumer until a new task arrives. healthy reports
// whether at least one pull completed or the consumer was interrupted by a
// reconnect after creation, which separates a consumer that worked and then
// was lost (a reconnect, a server restart) from one that never worked.
func (w *taskWatcher) read(ctx context.Context, cons jetstream.Consumer) (*lib.Envelope, uint64, bool, error) {
	healthy := false
	for {
		if w.connChanged() {
			return nil, 0, true, errWatcherConnRenewed
		}
		batch, err := cons.Fetch(1, jetstream.FetchMaxWait(watchPoll))
		if err != nil {
			return nil, 0, healthy, err
		}
		pullCtx, cancelPull := context.WithCancel(ctx)
		watched := make(chan struct{})
		if w.nc != nil {
			go func() {
				defer close(watched)
				if awaitBus(pullCtx, w.connChanged) == nil {
					cancelPull()
				}
			}()
		} else {
			close(watched)
		}
		msgs := batch.Messages()
		for msgs != nil {
			select {
			case <-pullCtx.Done():
				cancelPull()
				<-watched
				if ctx.Err() != nil {
					return nil, 0, healthy, ctx.Err()
				}
				return nil, 0, true, errWatcherConnRenewed
			case msg, ok := <-msgs:
				if !ok {
					msgs = nil
					continue
				}
				env, seq, isTask, err := w.take(msg)
				if err != nil {
					cancelPull()
					<-watched
					return nil, 0, true, err
				}
				if isTask {
					cancelPull()
					<-watched
					return env, seq, true, nil
				}
			}
		}
		cancelPull()
		<-watched
		if w.connChanged() {
			return nil, 0, true, errWatcherConnRenewed
		}
		// An expired pull is the idle case, not a failure.
		if berr := batch.Error(); berr != nil && !errors.Is(berr, nats.ErrTimeout) && !errors.Is(berr, jetstream.ErrNoMessages) {
			return nil, 0, healthy, berr
		}
		healthy = true
	}
}

// errSubmissionUnproven is the watcher refusing a new task whose first message
// it cannot show is the submission (take says how it tells).
var errSubmissionUnproven = errors.New("cannot show the first message of a new task is its submission")

// take decides whether one message is a new task's submission, advancing the
// watcher's position either way. An error is a new task it refuses to run.
//
// The submission is the first message on its task's `…in` subject, and the
// gateway publishes nothing else there until it has published it. The
// watcher reads this session's subjects in stream order from a position
// before that submission, so the first message it sees for a task it has not
// run is the submission, unless TASKS evicted it: the per-subject cap
// (max_msgs_per_subject, discard old) drops a subject's oldest message, and
// the oldest surviving steer then comes first. A steer is kind:message on the
// same subject with the same task id, and nothing in the envelope tells it
// from a submission (fetchOriginAtSeq says the same of the first task), so
// the check is on how many messages wait behind it. An eviction leaves the
// subject full, every message on it behind the one delivered, so NumPending
// is at least the cap less one; fewer than maxPendingBehindSubmission pending
// means nothing was evicted on any cap above it. NumPending counts every
// subject the watcher reads, not only this task's, which can only make it
// refuse more. The refusal ends the pod: the gateway's sweep closes the task
// and the next turn starts a fresh pod with the conversation so far.
func (w *taskWatcher) take(msg jetstream.Msg) (*lib.Envelope, uint64, bool, error) {
	md, err := msg.Metadata()
	if err != nil {
		return nil, 0, false, w.unreadable(msg.Subject(), "a message with no metadata", err)
	}
	seq := md.Sequence.Stream
	if seq >= w.next {
		w.next = seq + 1
	}
	env, err := lib.ParseEnvelope(msg.Data())
	if err != nil {
		return nil, 0, false, w.unreadable(msg.Subject(), "an unparseable envelope", err)
	}
	if env.Kind != lib.KindMessage || w.handled[env.TaskID] {
		return nil, 0, false, nil
	}
	// The task id has to be the one its subject names, or the task would
	// run under one id and read its steers and cancel from another. Only
	// the gateway can publish here, so this is a protocol error, surfaced
	// and skipped, like a to/addressee mismatch.
	if msg.Subject() != lib.TaskInSubject(w.addr, env.TaskID) {
		w.subjectLog(msg.Subject()).Error("task watcher skipping a submission whose task id disagrees with its subject",
			"subject", msg.Subject(), logKeyOtherTask, env.TaskID)
		return nil, 0, false, nil
	}
	if env.To != nil && env.To.Session != w.addr {
		// The envelope's task id is the subject's here.
		withEnvelopeKeys(w.subjectLog(msg.Subject()), env).Error("task watcher skipping a to/addressee mismatch", "subject", msg.Subject(), "to", env.To.Session)
		return nil, 0, false, nil
	}
	w.handled[env.TaskID] = true
	if md.NumPending >= maxPendingBehindSubmission {
		return nil, 0, false, fmt.Errorf("task %s at %s sequence %d has %d message(s) behind it, so TASKS may have evicted its submission and this may be a steer (max_msgs_per_subject with discard=old); refusing to run it, and ending this pod so the next turn starts fresh: %w",
			env.TaskID, msg.Subject(), seq, md.NumPending, errSubmissionUnproven)
	}
	return env, seq, true, nil
}

// subjectLog is the watcher's logger with the id of the task that subject
// names, for a line about one message on that subject. The watcher holds no
// envelope that it can trust there, so the logger has no key of one. A
// subject that names no task gives the watcher's own logger.
func (w *taskWatcher) subjectLog(subject string) *slog.Logger {
	if _, taskID, _, ok := lib.ParseTaskSubject(subject); ok {
		return withTaskKey(w.log, taskID)
	}
	return w.log
}

// unreadable decides a message take cannot read. On a task this pod has run
// it is a late steer or cancel, skipped. Otherwise it may be a new task's
// submission, and the next message on its subject could be a steer that
// nothing would tell from one, so the task id (from the subject) is refused,
// as on NumPending: the pod ends and the next turn starts fresh.
func (w *taskWatcher) unreadable(subject, what string, cause error) error {
	_, taskID, _, ok := lib.ParseTaskSubject(subject)
	if ok && w.handled[taskID] {
		w.subjectLog(subject).Error("task watcher skipping "+what+" for a task it has run", "subject", subject, "err", cause)
		return nil
	}
	if ok {
		w.handled[taskID] = true
	}
	return fmt.Errorf("the first message for task %q at %s is %s (%v), so what follows it may be a steer; refusing it, and ending this pod so the next turn starts fresh: %w",
		taskID, subject, what, cause, errSubmissionUnproven)
}

// delegateOffForTask reports whether a task runs without the delegate tool,
// from its own submission rather than from how the pod was started: a reused
// pod runs human turns and wakes alike, and the tool has to follow the turn.
//
// The gateway sets `via` on the two tasks it mints for a delegation
// (gateway/delegation.go): the delegated child, which runs on its own
// `delegate:` pod, and the wake, which reports back to the session that
// delegated. In a reused session pod the one that arrives is the wake. A
// via means no tool unless it also carries `delegate: true`, which the
// gateway sets only on a wake it let delegate again (gateway wakeMayDelegate,
// #6861): a session wake under the depth bound with no card report still to
// come. Without that, a wake that reads an interim answer as a reason to ask
// again loops to the depth bound with nothing answered (#2819). The child,
// and an older gateway's wake, carry no `delegate` and run without the tool.
// Only the gateway can publish a submission, so the signal is the gateway's.
//
// No authority block at all is an older gateway's or a hand-run task's, and
// is no wake. One that does not parse, or a via that isn't an object, is
// treated as a wake without the grant: the tool is the thing to withhold
// when the submission cannot be read.
func delegateOffForTask(origin *lib.Envelope) bool {
	if len(origin.Authority) == 0 {
		return false
	}
	var block struct {
		Via json.RawMessage `json:"via"`
	}
	if err := json.Unmarshal(origin.Authority, &block); err != nil {
		return true
	}
	if len(block.Via) == 0 || string(block.Via) == "null" {
		return false
	}
	var via struct {
		Delegate bool `json:"delegate"`
	}
	if err := json.Unmarshal(block.Via, &via); err != nil {
		return true
	}
	return !via.Delegate
}

// completedTurnsOnly is implemented by a driver whose conversation keeps a
// turn only when the turn completes (core-agent: the adapter holds its
// history and commits a turn's events at its result). For such a driver a
// harness session id says nothing was kept until a turn completes, so the
// session loop doesn't drop the primer or switch to resuming before then.
type completedTurnsOnly interface {
	KeepsOnlyCompletedTurns()
}

func keepsOnlyCompletedTurns(d Driver) bool {
	_, ok := d.(completedTurnsOnly)
	return ok
}

// framedReportsMax bounds the pushed reports a session pod remembers having
// framed into its harness session, the oldest forgotten first. A thread
// carries one report at a time and a new one replaces it, so a handful is
// plenty; a forgotten one is framed once more, which costs a repeat, not a
// loss.
const framedReportsMax = 16

// framedReports is the set of pushed reports (framedReportKey) framed into
// one harness session, in the order they were framed. Only the session
// loop's goroutine touches it, between runs and in the run it hands it to.
type framedReports struct {
	keys []string
}

// framedReportKey names a pushed report for framedReports: the hex SHA-256
// of its text, or of its task and text joined by a NUL when it names a task,
// so the same text under another task is framed again.
func framedReportKey(r lib.PushedReport) string {
	in := r.Text
	if r.TaskID != "" {
		in = r.TaskID + "\x00" + r.Text
	}
	sum := sha256.Sum256([]byte(in))
	return hex.EncodeToString(sum[:])
}

// latest reports whether key is the report framed into the session last.
// A reply under an earlier report, after another was framed, carries no
// marker of which report it answers, so only the latest goes unframed.
func (f *framedReports) latest(key string) bool {
	return f != nil && key != "" && len(f.keys) > 0 && f.keys[len(f.keys)-1] == key
}

// add notes key as the report framed into the session last, forgetting the
// oldest past framedReportsMax. An empty key is nothing framed.
func (f *framedReports) add(key string) {
	if f == nil || key == "" {
		return
	}
	f.keys = slices.DeleteFunc(f.keys, func(k string) bool { return k == key })
	f.keys = append(f.keys, key)
	if len(f.keys) > framedReportsMax {
		f.keys = f.keys[len(f.keys)-framedReportsMax:]
	}
}

// errBusClosed is the task watcher's end when the pod's raw bus connection
// has closed for good: nats.go will not reconnect it.
var errBusClosed = errors.New("the pod's bus connection is closed and will not reconnect")

// busWaitPoll is how often waitForBus looks at the connection.
const busWaitPoll = 250 * time.Millisecond

// shutdownDropWait bounds how long waitForDrop waits for a server that said
// it is shutting down to drop the connection. A variable so a test can tell
// a wait that runs to the bound from a slow recovery.
var shutdownDropWait = 10 * time.Second

// dropPoll is how often waitForDrop looks at the connection.
const dropPoll = 10 * time.Millisecond

// shutdownIsOwnServer reports whether a shutdown notice read from cons came
// from the server nc is connected to. The server that sends it is the one
// holding the consumer (nats-server signals pending pulls on its one-replica
// consumers as it shuts down), and the watcher's consumer has one replica,
// so its leader is that server for as long as the consumer lives. Without
// cluster information, a bus of one server, the notice is from nc's server.
func shutdownIsOwnServer(cons jetstream.Consumer, nc *nats.Conn) bool {
	if cons == nil {
		return true
	}
	info := cons.CachedInfo()
	if info == nil || info.Cluster == nil || info.Cluster.Leader == "" || info.Config.Replicas > 1 {
		// No cluster information, or a consumer the server signals on no
		// shutdown of its own: wait, as on a bus of one server.
		return true
	}
	return info.Cluster.Leader == nc.ConnectedServerName()
}

// waitForDrop returns once nc is no longer the connected one it was at
// reconnects (it dropped, or dropped and came back), after shutdownDropWait,
// or once ctx ends.
func waitForDrop(ctx context.Context, nc *nats.Conn, reconnects uint64) {
	deadline := time.Now().Add(shutdownDropWait)
	for nc.Status() == nats.CONNECTED && nc.Stats().Reconnects == reconnects && time.Now().Before(deadline) {
		select {
		case <-ctx.Done():
			return
		case <-time.After(dropPoll):
		}
	}
}

// waitForBus returns once nc is connected, errBusClosed once it has closed,
// or ctx's error once ctx ends.
func waitForBus(ctx context.Context, nc *nats.Conn) error {
	for {
		switch nc.Status() {
		case nats.CONNECTED:
			return nil
		case nats.CLOSED:
			return errBusClosed
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(busWaitPoll):
		}
	}
}

package lib

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// TaskSubjectsOf is every task subject of one addressee, all tasks and all
// classes: the filter that answers whether anything was published to it
// within TASKS' retention.
func TaskSubjectsOf(addressee string) string {
	return fmt.Sprintf("a2a.tasks.%s.>", addressee)
}

// TaskInSubject is where a requester publishes message and cancel envelopes
// for a task. The addressee token — the executor's profile or session name,
// added in 0.4 — is the authorization seam: it is what makes connection-time
// grants expressible on the task plane.
func TaskInSubject(addressee, taskID string) string {
	return fmt.Sprintf("a2a.tasks.%s.%s.in", addressee, taskID)
}

// TaskEventsSubject is where the executor publishes status and artifact
// updates for a task. The executor and nobody else: since the supervisor
// split, a supervisor's synthesized terminal goes on TaskSupervisorSubject,
// so this subject's writer set is the addressee's own principal and its
// identity is subject-derived.
func TaskEventsSubject(addressee, taskID string) string {
	return fmt.Sprintf("a2a.tasks.%s.%s.%s", addressee, taskID, TaskClassEvents)
}

// TaskSupervisorSubject is where a task's supervisor - the gateway for the
// chat sessions it spawned, the dispatcher's janitor for profile-addressed
// tasks once it exists - publishes the terminal it synthesizes for an executor
// that died, or that it is tearing down on a requester's cancel. Its own token,
// so that both it and `…events` are single-writer: before the split the two
// shared `…events`, and a hostile executor could publish a terminal carrying
// the supervisor's `from` that replay could not tell from the real thing. The
// token is the same count as `events`, so every `a2a.tasks.*.*.<class>`
// pattern and the TASKS stream filter behave identically and the pair share
// one stream sequence. tasks/get folds both in that order, subject to the
// profile cutoff (AcceptsSupervisorEvent).
func TaskSupervisorSubject(addressee, taskID string) string {
	return fmt.Sprintf("a2a.tasks.%s.%s.%s", addressee, taskID, TaskClassSupervisor)
}

// TaskProfileSupervisorToken marks the profile form of a supervisor subject:
// a2a.tasks.p.{profile}.{taskId}.supervisor (gke-labs/kube-agents#5301). Six
// tokens, so the gateway's five-token grant on a2a.tasks.*.*.supervisor can
// never match a profile task's supervisor subject, which the dispatcher alone
// writes, and the subject stays on TASKS (a2a.tasks.>) beside the task's
// events, in one stream order for tasks/get. The token count is what keeps the
// two forms apart (a five-token subject whose addressee is "p" still parses as
// five tokens); task ids are single subject tokens everywhere they enter.
const TaskProfileSupervisorToken = "p"

// ProfileSupervisorSubject is a profile task's supervisor subject in its
// profile form (#5301). Readers accept it beside TaskSupervisorSubject; the
// dispatcher publishes a terminal here when its dispatch config's
// ProfileSupervisorForm is ProfileSupervisorFormProfile
// (DispatchConfig.SupervisorSubjectFor).
func ProfileSupervisorSubject(profile, taskID string) string {
	return fmt.Sprintf("a2a.tasks.%s.%s.%s.%s", TaskProfileSupervisorToken, profile, taskID, TaskClassSupervisor)
}

// IsTaskSupervisorSubject reports whether subject is the task's supervisor
// subject in either form.
func IsTaskSupervisorSubject(subject, addressee, taskID string) bool {
	return subject == TaskSupervisorSubject(addressee, taskID) || subject == ProfileSupervisorSubject(addressee, taskID)
}

// TaskSubmitSubject is where a new task for a profile is submitted (added
// 10/22, #3660; moved off TASKS 10/28): a2a.submit.{profile}.{tier}.{kind}.{taskId},
// on its own stream, ProfileSubmitStream. The tier and kind tokens exist only
// to route a submission to the operator's durable for that (profile, tier,
// kind), whose dispatcher holds the task for its life. The stream is its own
// so that only the operator can make a consumer on it: every principal that
// can create consumers on TASKS (the bridge, the gateway, the published web
// credentials) would otherwise be able to pull a profile's submissions or
// rewrite its durable. Follow-ups and cancels for the task stay on
// TaskInSubject, and its events on TaskEventsSubject and
// TaskSupervisorSubject, so no follow-up reaches the durable. Chat sessions
// and the platform agent keep taking new tasks on TaskInSubject.
func TaskSubmitSubject(profile, tier, kind, taskID string) string {
	return fmt.Sprintf("%s%s.%s.%s.%s", SubmitSubjectPrefix, profile, tier, kind, taskID)
}

// SubmitSubjectPrefix starts every submission subject, and ProfileSubmitStream
// is the stream that holds them (a2a.submit.>, provisioned by the operator).
const (
	SubmitSubjectPrefix = "a2a.submit."
	ProfileSubmitStream = "PROFILE_SUBMITS"
)

// The task-subject classes: the last token of a2a.tasks.{addressee}.{taskId}.
const (
	TaskClassIn         = "in"
	TaskClassEvents     = "events"
	TaskClassSupervisor = "supervisor"
)

// The kind token of a submission subject: a task a client asked for, or one
// another task started.
const (
	SubmitKindTop   = "top"
	SubmitKindChild = "child"
)

// agentsPrefix is the directory plane: a2a.agents.{profile}.
const agentsPrefix = "a2a.agents."

// AgentSubject carries a profile's agent-card, published by the profile's
// owner when the profile is created (not by workers), and the agent-closed
// tombstone on profile deletion. Chat sessions publish no card.
func AgentSubject(profile string) string {
	return agentsPrefix + profile
}

// ParseTaskSubject splits a task subject into its addressee, taskId, and
// class (TaskClassIn, TaskClassEvents or TaskClassSupervisor). It reads the
// profile supervisor form (ProfileSupervisorSubject) too, whose addressee is
// the profile. ok is false for any other subject shape.
func ParseTaskSubject(subject string) (addressee, taskID, class string, ok bool) {
	rest, found := strings.CutPrefix(subject, "a2a.tasks.")
	if !found {
		return "", "", "", false
	}
	parts := strings.Split(rest, ".")
	if len(parts) == 4 && parts[0] == TaskProfileSupervisorToken && parts[3] == TaskClassSupervisor {
		if parts[1] == "" || parts[2] == "" {
			return "", "", "", false
		}
		return parts[1], parts[2], TaskClassSupervisor, true
	}
	if len(parts) != 3 || parts[0] == "" || parts[1] == "" {
		return "", "", "", false
	}
	switch parts[2] {
	case TaskClassIn, TaskClassEvents, TaskClassSupervisor:
		return parts[0], parts[1], parts[2], true
	}
	return "", "", "", false
}

// ParseSubmitSubject splits a submission subject into its profile, tier, kind
// (SubmitKindTop or SubmitKindChild) and taskId. ok is false for any other
// subject shape.
func ParseSubmitSubject(subject string) (profile, tier, kind, taskID string, ok bool) {
	rest, found := strings.CutPrefix(subject, SubmitSubjectPrefix)
	if !found {
		return "", "", "", "", false
	}
	parts := strings.Split(rest, ".")
	if len(parts) != 4 || parts[0] == "" || parts[1] == "" || parts[3] == "" {
		return "", "", "", "", false
	}
	switch parts[2] {
	case SubmitKindTop, SubmitKindChild:
		return parts[0], parts[1], parts[2], parts[3], true
	}
	return "", "", "", "", false
}

// DialTimeout bounds one connection attempt's TCP and auth handshake;
// reconnect pacing is the jittered backoff below, not this. nats.go puts
// the whole handshake under it, first connect and every reconnect alike,
// and under the auth callout the handshake holds the server's TokenReview
// round trip, so the library's number rather than nats.go's two-second
// default. Exported for a caller that opens a raw nats.Conn beside its
// Client under the callout (the worker adapter's dialBus is one): the two
// are one principal, and a reconnect at the grant's expiry must be able to
// re-authenticate on both.
const DialTimeout = 10 * time.Second

// NR-6 backoff shape: full jitter over an exponential ceiling. Dev defaults;
// a restart must spread the herd, not synchronize it.
const (
	backoffBase = 200 * time.Millisecond
	backoffCap  = 5 * time.Second
)

// subscribeBindWindow bounds how long the FIRST bind of a durable retries
// before the error reaches the caller; see durableSub.startWithRetry. A first
// bind that waits for its stream (SubscribeConfig.WaitForStream) logs at most
// once per streamWaitLogInterval, and warns once per streamWaitWarnEvery that
// it is still waiting. Variables so a test can shorten them.
var (
	subscribeBindWindow   = 45 * time.Second
	streamWaitLogInterval = 30 * time.Second
	streamWaitWarnEvery   = 10 * time.Minute
	// bindBackoff spaces the first bind's attempts; a test may fix it.
	bindBackoff = fullJitterBackoff
	// reconnectPoll paces Reconnect's wait for the rebuild to complete, and
	// how often a rebuild waiting between dials or re-subscribe attempts
	// checks for Close.
	reconnectPoll = 20 * time.Millisecond
	// afterBind, when set, runs between a first-bind attempt succeeding and
	// startWithRetry checking that it landed on the current connection, so a
	// test can replace the connection in that window. Nil outside tests.
	afterBind func()
	// afterRebuildDial, when set, runs after a rebuild's dial connects and
	// before it re-subscribes, so a test can end the new connection there.
	// Nil outside tests.
	afterRebuildDial func(nc *nats.Conn)
	// beforeBindAttempt, when set, runs before each first-bind attempt with
	// its number, so a test can end the caller's context on a chosen attempt.
	// Nil outside tests.
	beforeBindAttempt func(attempt int)
)

// fullJitterBackoff returns a delay drawn uniformly from [0, min(cap,
// base*2^(attempt-1))) - AWS-style full jitter (NR-6).
func fullJitterBackoff(attempt int) time.Duration {
	return jitterBackoff(attempt, backoffCap)
}

// jitterBackoff is fullJitterBackoff with the cap given.
func jitterBackoff(attempt int, limit time.Duration) time.Duration {
	if attempt < 1 {
		attempt = 1
	}
	ceil := limit
	if attempt-1 < 30 {
		if d := backoffBase << (attempt - 1); d < limit {
			ceil = d
		}
	}
	return rand.N(ceil) // #nosec G404 -- backoff jitter, not a secret
}

// refusedBackoffCap caps a rebuild's redial delay once the server has
// refused the connection's credential for refusedBackoffAfter (#8752). Each
// refused dial is a request to the auth callout, so a refusal that lasts is
// redialed less often.
const refusedBackoffCap = 30 * time.Second

// refusedBackoffAfter is how long a rebuild's dials must have been refused
// in a row before refusedBackoffCap applies (refusalTimer). Until then the
// delay is the usual one, so a refusal shorter than this, such as an auth
// callout restarting, recovers exactly as fast as before.
const refusedBackoffAfter = 25 * time.Second

// redialDelay is the delay before a rebuild's next dial, after attempt failed
// dials ending in err, whose dials have been refused in a row for refusedFor
// (refusalTimer): the refused cap when the server refused the credential and
// has been refusing for refusedBackoffAfter, the usual delay otherwise.
func redialDelay(attempt int, err error, refusedFor time.Duration) time.Duration {
	if errors.Is(err, nats.ErrAuthorization) && refusedFor >= refusedBackoffAfter {
		return jitterBackoff(attempt, refusedBackoffCap)
	}
	return fullJitterBackoff(attempt)
}

// rebuildRedialDelay is the delay rebuild uses; a test may record it.
var rebuildRedialDelay = redialDelay

// refusalTimer times how long a rebuild's dials have been refused in a row.
// Any other failure, or a dial that connects, ends the run, so a later
// refusal is timed from its own first dial.
type refusalTimer struct{ since time.Time }

// observe records a dial that failed with err at now, and returns how long
// the dials have been refused in a row: zero unless err is a refusal.
func (r *refusalTimer) observe(err error, now time.Time) time.Duration {
	if !errors.Is(err, nats.ErrAuthorization) {
		r.since = time.Time{}
		return 0
	}
	if r.since.IsZero() {
		r.since = now
	}
	return now.Sub(r.since)
}

// reset ends the run after a dial that connects.
func (r *refusalTimer) reset() { r.since = time.Time{} }

// ReconnectDelay is the library's jittered reconnect delay option (NR-6). A
// caller that opens a raw nats.Conn beside its Client uses RawRedial, which
// gives the same delay until the server refuses the connection for a while.
func ReconnectDelay(o *nats.Options) error {
	return nats.CustomReconnectDelay(func(attempts int) time.Duration {
		return fullJitterBackoff(attempts)
	})(o)
}

// RawRedial is the reconnect delay for a raw nats.Conn a caller opens beside
// its Client, on the curve the Client's rebuild redials on (#8752): the
// jittered delay ReconnectDelay gives, until the server has refused the
// connection's credential for refusedBackoffAfter, then capped at
// refusedBackoffCap. nats.go tells a reconnect delay only the attempt
// count, so the failures reach it through the reconnect error callback.
//
// Use one per connection: pass Options to nats.Connect, and call Reconnected
// from the connection's reconnect handler. It matters only on a connection
// that keeps reconnecting after a refusal (nats.IgnoreAuthErrorAbort); nats.go
// otherwise closes one on its second. nats.go asks for a delay once per pass
// over its server pool, and any failure that isn't a refusal ends the run, so
// a pool where one server refuses and another can't be dialed keeps today's
// delay. The error callback is queued before the delay is asked for and runs
// on nats.go's callback goroutine, so a run crossing refusedBackoffAfter can
// take the longer cap one pass late.
type RawRedial struct {
	mu         sync.Mutex
	timer      refusalTimer
	last       error
	refusedFor time.Duration
	delays     int
	holds      int
	now        func() time.Time
	// delayFn is what the connection's reconnect delay calls; a test may
	// wrap it, before the connection is opened.
	delayFn func(attempts int) time.Duration
}

// NewRawRedial returns a RawRedial with no failure seen.
func NewRawRedial() *RawRedial {
	r := &RawRedial{now: time.Now}
	r.delayFn = r.delay
	return r
}

// Options sets the connection's reconnect delay and its reconnect error
// handler. A later nats.ReconnectErrHandler replaces the handler, and the
// longer cap with it.
func (r *RawRedial) Options() []nats.Option {
	return []nats.Option{
		nats.CustomReconnectDelay(func(attempts int) time.Duration { return r.delayFn(attempts) }),
		nats.ReconnectErrHandler(r.failed),
	}
}

// Hold keeps the connection on today's delay, whatever its refusals, until
// the returned release is called; release is safe to call more than once.
// A caller holds it while a reconnect delayed to the longer cap would cost
// more than the attempts it saves: a profile worker holding a task, whose
// lease lapses after a gap in renewals as long as the lease, on its pod
// connection until the task is released and on the task's own connection
// while the task runs. A nil RawRedial holds nothing.
func (r *RawRedial) Hold() (release func()) {
	if r == nil {
		return func() {}
	}
	r.mu.Lock()
	r.holds++
	r.mu.Unlock()
	var once sync.Once
	return func() {
		once.Do(func() {
			r.mu.Lock()
			r.holds--
			r.mu.Unlock()
		})
	}
}

// Held is how many holds are in force.
func (r *RawRedial) Held() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.holds
}

// Reconnected ends a run of refusals.
func (r *RawRedial) Reconnected() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.timer.reset()
	r.last, r.refusedFor = nil, 0
}

// RefusedFor is how long the connection's reconnects have been refused in a
// row, as of the last failed attempt: zero after a reconnect or any other
// failure.
func (r *RawRedial) RefusedFor() time.Duration {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.refusedFor
}

// LastFailure is the error of the last failed reconnect attempt since the
// connection last reconnected; nil when there is none.
func (r *RawRedial) LastFailure() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.last
}

// Delays is how many reconnect delays the connection has asked for.
func (r *RawRedial) Delays() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.delays
}

// failed records a reconnect attempt that failed with err.
func (r *RawRedial) failed(_ *nats.Conn, err error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.last = err
	r.refusedFor = r.timer.observe(err, r.now())
}

// delay is the delay before reconnect attempt attempts.
func (r *RawRedial) delay(attempts int) time.Duration {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.delays++
	if r.holds > 0 {
		return fullJitterBackoff(attempts)
	}
	return redialDelay(attempts, r.last, r.refusedFor)
}

// msgIDHeaderOverhead is the wire cost of the Nats-Msg-Id header beyond the
// id itself: "NATS/1.0\r\n" + "Nats-Msg-Id: " + "\r\n\r\n".
var msgIDHeaderOverhead = len("NATS/1.0\r\n") + len(nats.MsgIdHdr) + len(": ") + len("\r\n\r\n")

// Client is the a2a-jetstream client: validated publish, durable subscribe
// with dedup, and the NR resilience contract on top of nats.go.
type Client struct {
	url  string
	opts clientOptions
	log  *slog.Logger

	mu sync.RWMutex
	nc *nats.Conn
	// asyncErrHooks are told every async connection error (OnAsyncError),
	// under mu.
	asyncErrHooks map[int]func(error)
	asyncErrNext  int
	js            jetstream.JetStream
	subs          []*durableSub
	cores         []*coreSub
	closing       atomic.Bool

	// rebuildMu serializes terminal-close rebuilds so a flapping server can
	// never leave a stale rebuild storing a dead connection last.
	rebuildMu sync.Mutex
	// resubscribeBackoff spaces a rebuild's re-subscribe retries; a test may
	// set it on its own Client before calling resubscribe or resubscribeCore
	// so it never races with background rebuilds of other tests. Nil uses
	// fullJitterBackoff.
	resubscribeBackoff func(int) time.Duration

	// rebuilds counts terminal-close recoveries (NR-2); exposed for tests and
	// health.
	rebuilds atomic.Int64
	// reconnecting marks a close Reconnect asked for, so the close is logged
	// as the deliberate step it is.
	reconnecting atomic.Bool
	// protocolViolations counts surfaced-and-dropped protocol errors (poison
	// envelopes, envelope-subject disagreements, post-final events). Advisory
	// disagreements count here too: they are the one protocol error this
	// client sees and does not refuse.
	protocolViolations atomic.Int64
	// profileSupervisorDrops counts the five-token supervisor messages reads
	// refused as a profile task's terminal (AcceptSupervisorEvent).
	profileSupervisorDrops atomic.Int64
}

// ProtocolViolations reports how many protocol errors this client has
// surfaced and dropped - the assertion-10 metric.
func (c *Client) ProtocolViolations() int64 {
	return c.protocolViolations.Load()
}

// ClientOption configures Connect.
type ClientOption func(*clientOptions)

type clientOptions struct {
	name   string
	logger *slog.Logger
	// loggerOfTask is WithTaskLogger's: logger is the logger of a task.
	loggerOfTask bool
	natsOpts     []nats.Option
	// firstDialOpts apply to Connect's dial alone, never to a rebuild
	// (WithFirstDialNATSOptions).
	firstDialOpts []nats.Option
	agreement     AgreementPolicy
	// profileSupervisorCutoff is WithProfileSupervisorCutoff's, zero when
	// unlatched.
	profileSupervisorCutoff time.Time
	// profileNames is WithProfileNames's, nil when none was given.
	profileNames *ProfileNames
	// err is set by an option that was handed something it cannot use, and
	// surfaced by Connect before any dial. Options have no return value, and
	// a misconfigured credential that fell through to the server would come
	// back as an Authorization Violation — the one error in this system that
	// names nothing about its cause.
	err error
}

// WithName names the connection for server-side observability.
func WithName(name string) ClientOption {
	return func(o *clientOptions) { o.name = name }
}

// WithLogger routes the connection-event log lines NR-3 requires.
func WithLogger(l *slog.Logger) ClientOption {
	return func(o *clientOptions) { o.logger, o.loggerOfTask = l, false }
}

// WithAgreementPolicy sets the envelope-subject agreement policy this client
// applies at delivery (see CheckSubjectAgreement). A supervisor passes its own
// session name so the `…supervisor` writer check is exact rather than the
// negative form.
func WithAgreementPolicy(p AgreementPolicy) ClientOption {
	return func(o *clientOptions) { o.agreement = p }
}

// WithNATSOptions appends raw nats.go options. Connection callbacks are owned
// by the library and cannot be overridden. The reconnect delay is the
// library's too (NR-6): an option that sets nats.go's ReconnectWait or
// ReconnectJitter, which that delay would silently override, is refused at
// Connect (refuseReconnectTiming).
func WithNATSOptions(opts ...nats.Option) ClientOption {
	return func(o *clientOptions) { o.natsOpts = append(o.natsOpts, opts...) }
}

// refuseReconnectTiming is a nats.go option dial applies after the caller's
// options and before its own reconnect delay. The CustomReconnectDelay dial
// always sets (NR-6) makes nats.go ignore ReconnectWait and ReconnectJitter,
// so a caller's option that set them would be accepted and never used. The
// dial fails instead, naming them. A value equal to nats.go's default can't
// be told apart from no option, which is harmless: it asks for nothing
// different.
func refuseReconnectTiming(o *nats.Options) error {
	def := nats.GetDefaultOptions()
	if o.ReconnectWait != def.ReconnectWait || o.ReconnectJitter != def.ReconnectJitter || o.ReconnectJitterTLS != def.ReconnectJitterTLS {
		return errors.New("nats.ReconnectWait and nats.ReconnectJitter have no effect on an a2a client; the library sets the reconnect delay (NR-6)")
	}
	return nil
}

// WithFirstDialNATSOptions adds nats.go options to Connect's first dial
// only. A rebuild (the ClosedHandler recovery, Reconnect) dials without
// them. For nats.RetryOnFailedConnect above all: on the first dial it lets
// Connect return a connection that keeps trying in the background, but on a
// rebuild it would make a failed dial look like success and skip the
// rebuild's own backoff.
func WithFirstDialNATSOptions(opts ...nats.Option) ClientOption {
	return func(o *clientOptions) { o.firstDialOpts = append(o.firstDialOpts, opts...) }
}

// Connect dials NATS and establishes JetStream. All four connection callbacks
// — disconnected, reconnected, closed, error — are registered here and logged
// with the server error that triggered them (NR-3).
func Connect(ctx context.Context, url string, opts ...ClientOption) (*Client, error) {
	c := &Client{url: url}
	for _, opt := range opts {
		opt(&c.opts)
	}
	if c.opts.err != nil {
		return nil, c.opts.err
	}
	c.log = c.opts.logger
	if c.log == nil {
		c.log = slog.Default()
	}
	nc, js, err := c.dial(c.opts.firstDialOpts...)
	if err != nil {
		return nil, err
	}
	// Under the lock: the connection's closed handler reads c.nc, and it
	// can run as soon as the dial returns.
	c.mu.Lock()
	c.nc, c.js = nc, js
	c.mu.Unlock()
	return c, nil
}

// dial builds a fresh connection with the callback set. It never touches
// existing connection objects, so the rebuild path (NR-2) can call it against
// a dead predecessor.
func (c *Client) dial(extra ...nats.Option) (*nats.Conn, jetstream.JetStream, error) {
	// Order matters: overridable defaults, then the caller's options, then the
	// four connection callbacks — last, so nothing can displace them (NR-3).
	opts := []nats.Option{
		nats.Name(c.opts.name),
		nats.MaxReconnects(-1),
		nats.Timeout(DialTimeout),
	}
	opts = append(opts, TLSOptions()...)
	opts = append(opts, c.opts.natsOpts...)
	opts = append(opts, extra...)
	opts = append(opts,
		// NR-6: jittered backoff on every reconnection attempt, library-owned
		// like the callbacks below. A caller's reconnect timing is refused
		// first, since this delay would silently override it.
		refuseReconnectTiming,
		ReconnectDelay,
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			// Transient (NR-1): nats.go reconnects; tear nothing down.
			if c.closing.Load() {
				return
			}
			c.log.Warn("nats disconnected", "err", err)
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			c.log.Info("nats reconnected", "url", nc.ConnectedUrl())
		}),
		nats.ErrorHandler(func(_ *nats.Conn, sub *nats.Subscription, err error) {
			subject := ""
			if sub != nil {
				subject = sub.Subject
			}
			c.log.Error("nats async error", "err", err, "subject", subject)
			c.mu.RLock()
			hooks := make([]func(error), 0, len(c.asyncErrHooks))
			for _, h := range c.asyncErrHooks {
				hooks = append(hooks, h)
			}
			c.mu.RUnlock()
			for _, h := range hooks {
				h(err)
			}
		}),
		nats.ClosedHandler(func(nc *nats.Conn) {
			if c.closing.Load() {
				c.log.Info("nats connection closed", "reason", "client shutdown")
				return
			}
			if c.reconnecting.Load() {
				c.log.Info("nats connection closed", "reason", "reconnect for fresh grants")
			} else {
				// Terminal (NR-1): the connection will never come back on its own.
				c.log.Error("nats connection closed", "err", nc.LastError())
			}
			// Only the client's current connection triggers a rebuild; an
			// abandoned connection dying late must not schedule another one.
			c.mu.RLock()
			current := c.nc == nc
			c.mu.RUnlock()
			if current {
				go c.rebuild()
			}
		}),
	)
	nc, err := nats.Connect(c.url, opts...)
	if err != nil {
		return nil, nil, fmt.Errorf("nats connect: %w", err)
	}
	js, err := jetstream.New(nc)
	if err != nil {
		nc.Close()
		return nil, nil, fmt.Errorf("jetstream: %w", err)
	}
	return nc, js, nil
}

// rebuild is the terminal-close path (NR-2): construct a fresh client
// connection, re-establish JetStream, and re-subscribe every durable from its
// spec. Nothing is retried against objects bound to the dead connection.
// Rebuilds are serialized, and a rebuild does not declare success until every
// durable is re-subscribed and the new connection is still alive — a
// connection that is up while its consumers are dead is the motivating
// incident, not a recovery.
func (c *Client) rebuild() {
	c.rebuildMu.Lock()
	defer c.rebuildMu.Unlock()
	c.log.Warn("nats terminal close: rebuilding connection")
	dialAttempt := 0
	var refused refusalTimer
	for {
		if c.closing.Load() {
			return
		}
		nc, js, err := c.dial()
		if err != nil {
			// dialAttempt runs for the whole rebuild, as before; the
			// refusal timer only while the dials are refused in a row.
			dialAttempt++
			c.log.Error("nats rebuild dial failed; retrying", "err", err)
			refusedFor := refused.observe(err, time.Now())
			c.sleepUnlessClosing(rebuildRedialDelay(dialAttempt, err, refusedFor))
			continue
		}
		refused.reset()
		c.mu.Lock()
		if c.closing.Load() {
			// Close won the race; do not leak the fresh connection.
			c.mu.Unlock()
			nc.Close()
			return
		}
		c.nc, c.js = nc, js
		subs := append([]*durableSub(nil), c.subs...)
		cores := append([]*coreSub(nil), c.cores...)
		c.mu.Unlock()
		if afterRebuildDial != nil {
			afterRebuildDial(nc)
		}

		// Core subscriptions first: they need no JetStream, so they are not
		// held behind a durable whose stream is still recovering.
		if c.resubscribeCore(cores, nc) && c.resubscribe(subs, js, nc) {
			c.reconnecting.Store(false)
			c.rebuilds.Add(1)
			c.log.Info("nats rebuild complete")
			return
		}
		if c.closing.Load() {
			return
		}
		// The new connection died or its ClosedHandler fired mid-rebuild;
		// that handler saw itself as current and could not schedule (this
		// rebuild holds the lock), so go around and dial again.
		c.log.Warn("nats rebuild connection died mid-rebuild; dialing again")
	}
}

func (c *Client) resubscribeDelay(attempt int) time.Duration {
	if c.resubscribeBackoff != nil {
		return c.resubscribeBackoff(attempt)
	}
	return fullJitterBackoff(attempt)
}

// sleepUnlessClosing waits d, or less if Close is called meanwhile, so a
// rebuild waiting between dials or re-subscribe attempts doesn't outlive its
// client by more than reconnectPoll.
func (c *Client) sleepUnlessClosing(d time.Duration) {
	end := time.Now().Add(d)
	for !c.closing.Load() {
		left := time.Until(end)
		if left <= 0 {
			return
		}
		time.Sleep(min(left, reconnectPoll))
	}
}

// resubscribe re-establishes every durable on js, retrying failures — after a
// server restart JetStream stream recovery can lag connection acceptance, and
// abandoning a durable then would leave the process up, TCP green, and the
// consumer silently deaf. Returns false if nc dies or Close is called before
// every durable is re-subscribed.
func (c *Client) resubscribe(subs []*durableSub, js jetstream.JetStream, nc *nats.Conn) bool {
	pending := subs
	attempt := 0
	for len(pending) > 0 {
		if c.closing.Load() {
			return false
		}
		if nc.IsClosed() {
			return false
		}
		var failed []*durableSub
		for _, s := range pending {
			if s.stopped.Load() {
				continue
			}
			// A durable whose first bind has not returned is its own
			// startWithRetry's to bind: that loop reads the new connection
			// on its next attempt. Binding it here too would retry a
			// stream that does not exist yet for as long as a
			// WaitForStream wait lasts, holding the rebuild open the whole
			// time.
			if !s.bound.Load() {
				continue
			}
			if err := s.start(context.Background(), js); err != nil {
				c.log.Error("nats rebuild re-subscribe failed; will retry", "durable", s.cfg.Durable, "err", err)
				failed = append(failed, s)
			} else {
				c.log.Info("nats rebuild re-subscribed", "durable", s.cfg.Durable)
			}
		}
		if len(failed) == 0 {
			break
		}
		pending = failed
		attempt++
		c.sleepUnlessClosing(c.resubscribeDelay(attempt))
	}
	return !nc.IsClosed()
}

// currentJS is the client's JetStream context as it stands, which a rebuild
// replaces.
func (c *Client) currentJS() jetstream.JetStream {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.js
}

// Reconnect replaces the client's connection with a fresh dial and
// re-subscribes every durable and core subscription on it: the path a
// terminal close takes (rebuild), asked for on purpose. It is for a
// principal whose connect-time grants changed, since the auth callout fixes
// grants per connection and only a new connection carries new ones. The old
// connection is drained first, so deliveries it already holds reach their
// handlers. Held deliveries are untouched: their acks and in-progress acks
// follow the client's current connection, so none is given back, and one
// whose disposition fails in the gap is retried by its handler. It returns
// once the rebuild completes, or with ctx's error (the rebuild carries on).
func (c *Client) Reconnect(ctx context.Context) error {
	c.mu.RLock()
	nc := c.nc
	c.mu.RUnlock()
	if nc == nil || c.closing.Load() {
		return errors.New("Reconnect: not connected")
	}
	before := c.rebuilds.Load()
	c.reconnecting.Store(true)
	if err := nc.Drain(); err != nil {
		nc.Close()
	}
	for c.rebuilds.Load() == before {
		select {
		case <-ctx.Done():
			return fmt.Errorf("Reconnect: the rebuild had not completed: %w", ctx.Err())
		case <-time.After(reconnectPoll):
		}
	}
	return nil
}

// Close shuts the client down deliberately; no rebuild follows.
func (c *Client) Close() {
	c.closing.Store(true)
	// A deferred-mode subscription gives its deliveries back on the
	// connection, which takes the client's read lock, so it stops before
	// the write lock below.
	c.mu.RLock()
	subs := append([]*durableSub(nil), c.subs...)
	c.mu.RUnlock()
	for _, s := range subs {
		if s.deferred != nil {
			s.stopDeferred()
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, s := range c.subs {
		if s.deferred != nil {
			continue
		}
		s.stopLocal()
	}
	c.subs = nil
	if c.nc != nil {
		c.nc.Close()
	}
}

// conn returns the current connection pair under the read lock, so callers
// never race a rebuild.
func (c *Client) conn() (*nats.Conn, jetstream.JetStream) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.nc, c.js
}

// Publish validates env, enforces the server's max message size client-side
// (assertion 8 — the alternative is a silent drop at the server), and
// publishes to subject with the envelopeId as the JetStream dedup id. opts
// are as for PublishAck: with none, one attempt.
func (c *Client) Publish(ctx context.Context, subject string, env *Envelope, opts ...PublishOption) error {
	_, err := c.PublishSeq(ctx, subject, env, opts...)
	return err
}

// PublishSeq is Publish returning the stream sequence the server assigned.
//
// Only a caller that has to name the message later needs it — the gateway
// telling a session pod which message on `…in` is the submission it was
// spawned for, where the alternative is a scan the per-subject cap can
// silently answer with a steer. A duplicate publish (same envelopeId inside
// the dedup window) returns the ORIGINAL message's sequence with no second
// copy stored, so a retried submission names the same message rather than a
// sequence that does not exist. opts are as for PublishAck.
func (c *Client) PublishSeq(ctx context.Context, subject string, env *Envelope, opts ...PublishOption) (uint64, error) {
	seq, _, err := c.PublishAck(ctx, subject, env, opts...)
	return seq, err
}

// PublishAck is PublishSeq also reporting whether the server took the
// message as a duplicate: an envelopeId already stored inside the stream's
// duplicate window, on any subject, so nothing was stored for this publish
// and the sequence is the earlier message's. A duplicate is the caller's own
// write landing only when no other writer could have stored a message under
// that id first: the dispatcher's terminal draws its id at random, on both
// forms, for that reason (#6883).
//
// Without options PublishAck is one attempt. With WithResend, a
// publish whose ack is lost is sent again under the same envelopeId
// (publishResending): once per renewed connection, or after a short pause
// when the stream answers that the first copy is still being replicated. No
// responders is returned at once unless the caller also passes
// ResendOnNoResponders. The stream stores one copy and acks a resend as a
// duplicate, so after a resend a duplicate can be this call's own earlier
// attempt landing. WithResend has a precondition the caller checks (see its
// doc): nobody who sees the subject before storage may publish into the
// stream (#6883).
//
// A resending publish is bounded by the caller's deadline or
// publishResendLimit (60s), whichever is sooner, and that bound includes any
// wait for a connection: a publish with no caller deadline can wait up to
// 60s for one, where a single attempt failed after about 5s. Each attempt of
// such a publish gets jetstream's 5s default. An attempt begins
// only on a connected connection, so nothing is put in the reconnect buffer
// on purpose; a connection that drops between that check and the write can
// still take one copy into it, as a single publish always could.
func (c *Client) PublishAck(ctx context.Context, subject string, env *Envelope, opts ...PublishOption) (uint64, bool, error) {
	var o publishOptions
	for _, opt := range opts {
		opt(&o)
	}
	if err := env.ValidateEmit(); err != nil {
		return 0, false, err
	}
	// Task-subject tokens must be dot-free DNS-1123 labels - dots change the
	// token count under every wildcard filter.
	if strings.HasPrefix(subject, SubmitSubjectPrefix) {
		profile, tier, _, taskID, ok := ParseSubmitSubject(subject)
		if !ok {
			return 0, false, &ProtocolError{Msg: fmt.Sprintf("malformed submission subject %q: want a2a.submit.<profile>.<tier>.<top|child>.<taskId>", subject)}
		}
		if !validDNS1123Label(profile) || !validDNS1123Label(tier) || !validDNS1123Label(taskID) {
			return 0, false, &ProtocolError{Msg: fmt.Sprintf("malformed submission subject %q: profile, tier and taskId must be dot-free DNS-1123 labels", subject)}
		}
	}
	if strings.HasPrefix(subject, "a2a.tasks.") {
		if addressee, taskID, _, ok := ParseTaskSubject(subject); !ok || !validDNS1123Label(addressee) || !validDNS1123Label(taskID) {
			return 0, false, &ProtocolError{Msg: fmt.Sprintf("malformed task subject %q: addressee and taskId must be dot-free DNS-1123 labels", subject)}
		}
	}
	// The envelope must agree with the subject it is published on - kind,
	// taskId, `to` on `…in`, and the writer the subject implies - refused at
	// the source for the same reason a consumer refuses it at delivery: one
	// event published onto another task's subject would fold into the wrong
	// task's history, and a supervisor's `from` on an executor's subject is
	// the forgery the subject split exists to make visible. The one advisory
	// check (the `…events` writer class, until the split is a retention
	// window old) is counted here rather than refused.
	if err := CheckSubjectAgreement(subject, env, c.opts.agreement); err != nil {
		if !IsAdvisoryDisagreement(err) {
			return 0, false, &ProtocolError{Msg: err.Error()}
		}
		c.protocolViolations.Add(1)
		c.log.Warn("a2a publish disagrees with its subject (advisory)", c.taskAttr(env.TaskID), c.correlationAttr(env.CorrelationID), "subject", subject, "err", err)
	}
	// The topic plane has the same shape of rule: dot-free tokens, and the
	// artifact's name is the topic the subject names (assertion 16).
	if strings.HasPrefix(subject, topicPrefix) {
		if err := checkTopicPublish(subject, env); err != nil {
			return 0, false, err
		}
	}
	// The directory plane too: one dot-free profile token, carrying only the
	// two kinds the spec puts there - agent-card on create, the agent-closed
	// tombstone on delete. The token grammar is library-enforced on every
	// plane, not left to the caller.
	if profile, ok := strings.CutPrefix(subject, agentsPrefix); ok {
		if !validDNS1123Label(profile) {
			return 0, false, &ProtocolError{Msg: fmt.Sprintf("malformed agent subject %q: profile must be a dot-free DNS-1123 label", subject)}
		}
		if env.Kind != KindAgentCard && env.Kind != KindAgentClosed {
			return 0, false, &ProtocolError{Msg: fmt.Sprintf("kind %q on agent subject %q: the directory carries agent-card and agent-closed only", env.Kind, subject)}
		}
	}
	data, err := json.Marshal(env)
	if err != nil {
		return 0, false, fmt.Errorf("marshal envelope: %w", err)
	}
	nc, _ := c.conn()
	if nc == nil {
		return 0, false, fmt.Errorf("publish %s: %w", subject, nats.ErrConnectionClosed)
	}
	// The server counts headers against max message size, so the gate must
	// too, or an envelope inside the header-width window would pass here and
	// fail inside nats.go with a non-A2A error.
	wire := len(data) + msgIDHeaderOverhead + len(env.EnvelopeID)
	if max := nc.MaxPayload(); int64(wire) > max {
		return 0, false, &A2AError{
			Code:    CodeInvalidParams,
			Message: fmt.Sprintf("envelope is %d bytes on the wire; bus max message size is %d", wire, max),
		}
	}
	ack, err := c.publishResending(ctx, subject, o, func(ctx context.Context, js jetstream.JetStream) (*jetstream.PubAck, error) {
		return js.Publish(ctx, subject, data, jetstream.WithMsgID(env.EnvelopeID))
	})
	if err != nil {
		return 0, false, err
	}
	return ack.Sequence, ack.Duplicate, nil
}

// SubscribeConfig describes a durable subscription.
type SubscribeConfig struct {
	Stream string
	// Subject is the consumer's filter. Exactly one of Subject and Subjects
	// is set. A single subject rides the CONSUMER.CREATE request subject,
	// which is what lets a connect-time grant pin it; several move the filter
	// into the request body, which only a principal holding the unscoped
	// consumer-create grant can send - the gateway's relay reads
	// `…events` and `…supervisor` together that way.
	Subject  string
	Subjects []string
	Durable  string
	// Session is this consumer's own session name; envelopes addressed to
	// another session are ignored per assertion 4.
	Session string
	// Agreement overrides the client's envelope-subject agreement policy for
	// this consumer. nil uses the client's.
	Agreement *AgreementPolicy
	// MaxAckPending caps the durable's unacknowledged deliveries; zero
	// leaves the server's default (1000). A deferred-mode subscriber holds
	// each delivery until it settles it, so the cap bounds how much it can
	// hold before the server stops delivering to every holder.
	MaxAckPending int
	// WaitForStream makes the first bind wait, however long, for a stream
	// that does not exist yet, instead of failing once the bind window
	// closes. Only a missing stream waits: every other error keeps the
	// window, so a consumer config the server will never accept still fails
	// the process. For a process that cannot serve until the stream exists
	// and that someone else provisions (the gateway's relay, which the
	// provision Job's TASKS stream can trail by more than the window while a
	// three-server bus forms). The wait is logged; see startWithRetry.
	WaitForStream bool
	// AcceptFilterSets are further filter sets a Precreated durable may
	// carry and still be bound, while the operator moves it from one set to
	// another (gke-labs/kube-agents#5301: the gateway's relay gains the profile
	// supervisor form). The subscriber reads whatever the durable delivers.
	AcceptFilterSets [][]string
	// Precreated binds to a durable the operator created and never creates
	// or updates one (#4173): the subscriber needs no consumer-create grant
	// for it, and holds none on its name. Until the operator has made it, the
	// bind waits as WaitForStream waits for the stream.
	Precreated bool
}

// ErrPrecreatedBindRefused is a Precreated bind refused because the durable
// under the name is not the one this subscriber reads: retrying cannot
// change it, so the bind fails at once.
var ErrPrecreatedBindRefused = errors.New("pre-created durable refused")

// checkPrecreated refuses a pre-created durable whose stored config is not
// the one this subscriber would have created: its filters, explicit acks,
// pull delivery, the MaxAckPending cap when one is set, and no inactivity
// threshold, which would have the server delete a durable this subscriber
// never re-creates. The provision Job brings a durable an older reader made
// to these settings, so one that still differs was made some other way, and
// would otherwise be bound as found and read with the wrong filter.
func (cfg SubscribeConfig) checkPrecreated(got jetstream.ConsumerConfig) error {
	want := cfg.filterSubjects()
	have := got.FilterSubjects
	if got.FilterSubject != "" {
		have = []string{got.FilterSubject}
	}
	refuse := func(why string) error {
		return fmt.Errorf("%w: %s on %s %s", ErrPrecreatedBindRefused, cfg.Durable, cfg.Stream, why)
	}
	sameSet := func(a, b []string) bool {
		return slices.Equal(slices.Sorted(slices.Values(a)), slices.Sorted(slices.Values(b)))
	}
	accepted := sameSet(have, want)
	for _, alt := range cfg.AcceptFilterSets {
		accepted = accepted || sameSet(have, alt)
	}
	switch {
	case !accepted:
		return refuse(fmt.Sprintf("filters %q, not %q", have, want))
	case got.AckPolicy != jetstream.AckExplicitPolicy:
		return refuse(fmt.Sprintf("acks %s, not explicit", got.AckPolicy))
	case got.DeliverSubject != "":
		return refuse("is a push consumer")
	case got.DeliverPolicy != jetstream.DeliverAllPolicy || got.OptStartSeq != 0 || got.OptStartTime != nil:
		return refuse(fmt.Sprintf("starts at %s, not the start of the stream", got.DeliverPolicy))
	case got.HeadersOnly:
		return refuse("delivers headers only")
	case got.ReplayPolicy != jetstream.ReplayInstantPolicy:
		return refuse(fmt.Sprintf("replays %s, not instantly", got.ReplayPolicy))
	case got.MaxDeliver > 0:
		return refuse(fmt.Sprintf("stops redelivering after %d attempts", got.MaxDeliver))
	case cfg.MaxAckPending > 0 && got.MaxAckPending != cfg.MaxAckPending:
		return refuse(fmt.Sprintf("caps unacked deliveries at %d, not %d", got.MaxAckPending, cfg.MaxAckPending))
	case got.InactiveThreshold > 0:
		return refuse(fmt.Sprintf("is deleted after %s inactive, and this subscriber never re-creates it", got.InactiveThreshold))
	}
	return nil
}

// filterSubjects is the consumer's filter set, however it was spelled.
func (cfg SubscribeConfig) filterSubjects() []string {
	if cfg.Subject != "" {
		return []string{cfg.Subject}
	}
	return cfg.Subjects
}

// Subscription is a live durable subscription.
type Subscription interface {
	Stop()
}

// SubscribeDurable creates or binds the durable consumer and delivers each
// envelope to handler at most once per envelopeId (assertion 5). The
// subscription survives connection rebuilds: its spec, not its JetStream
// objects, is what the client retains.
func (c *Client) SubscribeDurable(ctx context.Context, cfg SubscribeConfig, handler func(*Envelope)) (Subscription, error) {
	return c.SubscribeDurableAttributed(ctx, cfg, func(_ string, env *Envelope) { handler(env) })
}

// SubscribeDurableAttributed is SubscribeDurable with the subject each
// envelope arrived on handed to the handler beside it. The envelope carries
// no subject of its own, and on a consumer whose filter spans more than one
// subject class the class is the fact a handler may need: a terminal off a
// task's `…supervisor` subject is the supervisor's word where the same
// envelope off `…events` is the executor's (CheckSubjectAgreement has
// already held the envelope to the subject by the time the handler sees it).
func (c *Client) SubscribeDurableAttributed(ctx context.Context, cfg SubscribeConfig, handler func(subject string, env *Envelope)) (Subscription, error) {
	return c.subscribe(ctx, cfg, func(s *durableSub) { s.handler = handler })
}

// subscribe validates cfg, registers a durableSub that set has finished
// configuring (the auto-ack handler, or the held mode), and binds it.
func (c *Client) subscribe(ctx context.Context, cfg SubscribeConfig, set func(*durableSub)) (Subscription, error) {
	switch {
	case cfg.Stream == "":
		return nil, fmt.Errorf("SubscribeConfig.Stream is required")
	case cfg.Subject == "" && len(cfg.Subjects) == 0:
		return nil, fmt.Errorf("SubscribeConfig.Subject or Subjects is required")
	case cfg.Subject != "" && len(cfg.Subjects) > 0:
		return nil, fmt.Errorf("SubscribeConfig.Subject and Subjects are exclusive")
	case cfg.Durable == "":
		return nil, fmt.Errorf("SubscribeConfig.Durable is required")
	case cfg.Session == "":
		// Without a session name the to-filter (assertion 4) cannot run, and
		// silently delivering other sessions' envelopes is non-conforming.
		return nil, fmt.Errorf("SubscribeConfig.Session is required")
	}
	s := &durableSub{c: c, cfg: cfg}
	set(s)
	if s.held == nil && s.deferred == nil {
		// The held and deferred modes skip the envelopeId dedup (see deliver).
		s.seen = newDedupSet(dedupWindow)
	}
	// Register before starting so a rebuild racing this call cannot snapshot
	// c.subs without it and leave its consumer bound to a dead connection.
	c.mu.Lock()
	c.subs = append(c.subs, s)
	js := c.js
	c.mu.Unlock()
	if err := s.startWithRetry(ctx, js); err != nil {
		s.Stop()
		return nil, err
	}
	return s, nil
}

// startWithRetry is the first bind's version of what resubscribe does for
// every later one. A nats-server that has just restarted accepts client
// connections before it has finished recovering a stream's consumers - it
// logs "Server is ready" ahead of "Recovering N consumers for stream" - and a
// bind landing in that window can be answered against state the server has
// not caught up to. Observed live: a gateway rolled alongside its server
// exited at Run four milliseconds after connecting, ten seconds into the
// server's restart, reporting that its two-filter relay consumer was
// unsupported; the same bind succeeded unchanged thirty seconds later, and
// the same single-to-multi filter update succeeds every time against that
// server once it is settled.
//
// Bounded, unlike the rebuild path's retry: there the process is already up
// and serving and giving up would leave it silently deaf, while here a
// consumer config the server will never accept must still fail the process
// rather than hang it. Every attempt is logged, so the delay is never silent
// (except a WaitForStream wait, below, which logs on an interval instead).
//
// One error is not retried at all: a held bind refused on the durable's
// stored config (ErrHeldBindRefused). That verdict was read from the
// consumer the server already holds, so a retry reads the same one, and
// spending the window on it would only delay the refusal; it is also never
// recorded as the last answer below. A missing durable keeps the window.
//
// With cfg.WaitForStream, a missing stream does not count against the
// window, and neither does a lost connection (connectionLost, or the
// connection not connected when the attempt failed), across which nats.go
// reconnects or the client rebuilds: the bind retries until the stream
// appears or ctx ends, and the window restarts from the first attempt that
// finds it. Either wait logs its first attempt, again when what it waits for
// changes, and then at most once per streamWaitLogInterval, and warns once
// per streamWaitWarnEvery, so a wait that never ends is loud, not silent; the
// caller reports itself not ready meanwhile (Connected tells it which).
//
// Until it returns, this loop is the durable's only binder: a rebuild skips a
// durable that is not yet bound (resubscribe). So each attempt reads the
// client's current JetStream context, and a bind counts only if it landed on
// the connection that is still current, checked under the lock a rebuild
// swaps the connection and snapshots the durables under. A bind on a
// connection a rebuild has just replaced is tried again on the new one;
// otherwise the durable would read bound, be skipped, and consume from a
// dead connection.
//
// When the loop stops because ctx ended, the error names the last verdict
// the server gave as well, if the attempt it ended on got none: a caller
// whose deadline fires during a look-up, after an earlier attempt was
// answered with ErrConsumerNotFound, gets an error errors.Is finds both the
// deadline and the missing durable in, rather than the bare deadline, which
// reads as if the bus never answered (the dispatcher's regrant tells a
// missing durable from a missing grant by exactly that). An attempt that
// ended on the server's own verdict returns it as before, and a bind that
// was never answered returns the context's error alone.
func (s *durableSub) startWithRetry(ctx context.Context, js jetstream.JetStream) error {
	deadline := time.Now().Add(subscribeBindWindow)
	var waitStart, lastLog time.Time
	var lastWaitingFor string
	warned := 0
	// lastAnswer is the most recent error the server answered an attempt
	// with: neither the context's own nor a lost connection.
	var lastAnswer error
	for attempt := 1; ; attempt++ {
		if beforeBindAttempt != nil {
			beforeBindAttempt(attempt)
		}
		err := s.start(ctx, js)
		if err == nil {
			if afterBind != nil {
				afterBind()
			}
			s.c.mu.RLock()
			current := s.c.js
			if current == js {
				s.bound.Store(true)
			}
			s.c.mu.RUnlock()
			if current != js {
				js = current
				continue
			}
			if attempt > 1 {
				s.c.log.Info("durable bound after retry", "durable", s.cfg.Durable, "attempts", attempt)
			}
			return nil
		}
		if errors.Is(err, ErrHeldBindRefused) || errors.Is(err, ErrPrecreatedBindRefused) {
			return err
		}
		if serverAnswered(err) {
			lastAnswer = err
		}
		// What a WaitForStream bind is waiting for, if anything: the stream,
		// or the connection. Whether the stream exists is unknown while the
		// connection is down, so an outage does not count against the window
		// either. The state is read as well as the error: a connection that
		// reconnects forever (Connect's MaxReconnects(-1)) never closes, and
		// an attempt on it fails on jetstream's own API timeout, a
		// context.DeadlineExceeded no error check can tell apart.
		waitingFor := ""
		if (s.cfg.WaitForStream || s.cfg.Precreated) && ctx.Err() == nil && !s.c.closing.Load() && !s.stopped.Load() {
			switch {
			case errors.Is(err, jetstream.ErrStreamNotFound):
				waitingFor = "stream"
			case s.cfg.Precreated && errors.Is(err, jetstream.ErrConsumerNotFound):
				waitingFor = "consumer"
			case connectionLost(err) || !s.c.Connected():
				waitingFor = "connection"
			}
		}
		if waitingFor != "" {
			now := time.Now()
			if waitStart.IsZero() {
				waitStart = now
			}
			deadline = now.Add(subscribeBindWindow)
			waited := now.Sub(waitStart)
			switch {
			case waited >= time.Duration(warned+1)*streamWaitWarnEvery:
				warned++
				lastLog = now
				if waitingFor == "stream" {
					s.c.log.Warn("still waiting for the stream; nothing has created it",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt)
				} else if waitingFor == "consumer" {
					s.c.log.Warn("still waiting for the durable; the operator creates it",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt)
				} else {
					s.c.log.Warn("still waiting for the bus connection to return",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt, "err", err)
				}
			case lastLog.IsZero() || now.Sub(lastLog) >= streamWaitLogInterval || waitingFor != lastWaitingFor:
				lastLog = now
				if waitingFor == "stream" {
					s.c.log.Info("waiting for the stream to be created",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt)
				} else if waitingFor == "consumer" {
					s.c.log.Info("waiting for the operator to create the durable",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt)
				} else {
					s.c.log.Info("waiting for the bus connection to return",
						"stream", s.cfg.Stream, "durable", s.cfg.Durable, "waited", waited.Round(time.Second).String(), "attempt", attempt, "err", err)
				}
			}
			lastWaitingFor = waitingFor
			select {
			case <-ctx.Done():
				return bindEndedWith(err, lastAnswer)
			case <-time.After(bindBackoff(attempt)):
			}
			js = s.c.currentJS()
			continue
		}
		if ctx.Err() != nil {
			return bindEndedWith(err, lastAnswer)
		}
		if s.c.closing.Load() || s.stopped.Load() || time.Now().After(deadline) {
			return err
		}
		s.c.log.Warn("durable bind failed; retrying",
			"durable", s.cfg.Durable, "attempt", attempt, "err", err)
		select {
		case <-ctx.Done():
			return bindEndedWith(err, lastAnswer)
		case <-time.After(bindBackoff(attempt)):
		}
		js = s.c.currentJS()
	}
}

// serverAnswered is whether err is a verdict a server gave on a bind
// attempt, rather than the caller's context ending or the attempt never
// reaching a server that could answer (connectionLost).
func serverAnswered(err error) bool {
	return err != nil && !errors.Is(err, context.Canceled) && !errors.Is(err, context.DeadlineExceeded) && !connectionLost(err)
}

// bindEndedWith is the error a first bind returns when the caller's context
// ended on attempt err: err itself when the server answered that attempt or
// no attempt was ever answered, otherwise err wrapped with lastAnswer so
// errors.Is finds both the context's error and the server's last verdict.
func bindEndedWith(err, lastAnswer error) error {
	if lastAnswer == nil || serverAnswered(err) {
		return err
	}
	return fmt.Errorf("%w (the last attempt the server answered: %w)", err, lastAnswer)
}

// Connected is whether the client's current connection is connected, rather
// than reconnecting, closed or being rebuilt. A caller reporting readiness
// reads it to tell a bus outage from a wait on its own streams.
func (c *Client) Connected() bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.nc != nil && c.nc.IsConnected()
}

// connectionLost is whether err says the attempt never reached a server
// that could answer: the connection is closed, reconnecting or gone, or the
// request found no responder or timed out.
func connectionLost(err error) bool {
	return errors.Is(err, nats.ErrConnectionClosed) || errors.Is(err, nats.ErrConnectionReconnecting) ||
		errors.Is(err, nats.ErrDisconnected) || errors.Is(err, nats.ErrNoResponders) || errors.Is(err, nats.ErrTimeout)
}

type durableSub struct {
	c       *Client
	cfg     SubscribeConfig
	handler func(subject string, env *Envelope)
	seen    *dedupSet
	stopped atomic.Bool
	// bound is set once the first bind has landed on the current connection
	// (startWithRetry); a rebuild re-binds only bound durables.
	bound atomic.Bool
	// held is the held-delivery mode (held.go); nil for auto-ack.
	held *heldState
	// deferred is the deferred-ack mode (deferred.go); nil for the others.
	deferred *deferredState

	mu sync.Mutex
	cc jetstream.ConsumeContext
}

// start creates or updates the durable consumer on js and begins consuming.
// Called at subscribe time and again by rebuild with a fresh js; it holds no
// reference to any prior connection's objects.
func (s *durableSub) start(ctx context.Context, js jetstream.JetStream) error {
	if s.held != nil {
		// Held mode binds and never creates (held.go).
		cons, err := s.held.bind(ctx, js, s.cfg)
		if err != nil {
			return err
		}
		return s.consume(cons)
	}
	if s.cfg.Precreated {
		cons, err := js.Consumer(ctx, s.cfg.Stream, s.cfg.Durable)
		if err != nil {
			return fmt.Errorf("consumer %s on %s: %w", s.cfg.Durable, s.cfg.Stream, err)
		}
		if err := s.cfg.checkPrecreated(cons.CachedInfo().Config); err != nil {
			return err
		}
		if s.deferred != nil {
			s.deferred.bound(cons)
		}
		return s.consume(cons)
	}
	consCfg := jetstream.ConsumerConfig{
		Durable:       s.cfg.Durable,
		AckPolicy:     jetstream.AckExplicitPolicy,
		MaxAckPending: s.cfg.MaxAckPending,
	}
	if filters := s.cfg.filterSubjects(); len(filters) == 1 {
		consCfg.FilterSubject = filters[0]
	} else {
		consCfg.FilterSubjects = filters
	}
	cons, err := js.CreateOrUpdateConsumer(ctx, s.cfg.Stream, consCfg)
	if err != nil {
		return fmt.Errorf("consumer %s on %s: %w", s.cfg.Durable, s.cfg.Stream, err)
	}
	if s.deferred != nil {
		s.deferred.bound(cons)
	}
	return s.consume(cons)
}

// consume starts delivery from cons, displacing any earlier consume context.
func (s *durableSub) consume(cons jetstream.Consumer) error {
	cc, err := cons.Consume(s.deliver)
	if err != nil {
		return fmt.Errorf("consume %s: %w", s.cfg.Durable, err)
	}
	s.mu.Lock()
	old := s.cc
	s.cc = cc
	stopped := s.stopped.Load()
	s.mu.Unlock()
	if stopped {
		// A Stop landed while this (re)bind was in flight: it saw the old
		// context, so this one is nobody's to stop but ours. A held one
		// drains, as Stop does, so what this context already pulled is given
		// back rather than dropped (#4849).
		if s.held != nil {
			s.drainOrStop(cc)
		} else {
			cc.Stop()
		}
	}
	if old != nil {
		// Usually already dead with its connection; stopping is a no-op then,
		// and prevents double delivery if a start ever displaces a live one.
		old.Stop()
	}
	return nil
}

func (s *durableSub) deliver(msg jetstream.Msg) {
	env, err := ParseEnvelope(msg.Data())
	if err != nil {
		// Poison messages are surfaced and terminated, not redelivered forever.
		s.c.protocolViolations.Add(1)
		s.c.log.Error("a2a envelope rejected", "subject", msg.Subject(), "err", err)
		_ = msg.Term()
		return
	}
	// Envelope-subject agreement (assertion 4's to/addressee clause, and the
	// kind, taskId and writer-class checks that make the subject's identity
	// decision-grade): a disagreement is a protocol error - surfaced and
	// terminated like any poison, never passed through to the application.
	// The advisory writer check is counted and the envelope still delivered.
	policy := s.c.opts.agreement
	if s.cfg.Agreement != nil {
		policy = *s.cfg.Agreement
	}
	if err := CheckSubjectAgreement(msg.Subject(), env, policy); err != nil {
		s.c.protocolViolations.Add(1)
		if !IsAdvisoryDisagreement(err) {
			s.c.log.Error("a2a envelope rejected", "subject", msg.Subject(), "err", err)
			_ = msg.Term()
			return
		}
		s.c.log.Warn("a2a envelope disagrees with its subject (advisory)", s.c.taskAttr(env.TaskID), "subject", msg.Subject(), "err", err)
	}
	// Assertion 4: a wildcard consumer ignores envelopes addressed elsewhere.
	if env.To != nil && env.To.Session != s.cfg.Session {
		_ = msg.Ack()
		return
	}
	if s.held != nil {
		// Held mode: the handler disposes of the delivery itself, and a
		// redelivery is expected, so the envelopeId dedup does not apply.
		s.held.dispatch(msg, env)
		return
	}
	if s.deferred != nil {
		// Deferred mode: the same, but in order on this goroutine.
		s.deferred.dispatch(msg, env)
		return
	}
	// Assertion 5: at most once per envelopeId across redeliveries.
	if !s.seen.add(env.EnvelopeID) {
		_ = msg.Ack()
		return
	}
	s.handler(msg.Subject(), env)
	_ = msg.Ack()
}

// Stop ends the subscription and removes it from the rebuild registry (a
// held one once its drain is done).
func (s *durableSub) Stop() {
	if s.held != nil {
		// Held mode cancels its handlers only once the drain is done: a
		// give-back sent while the consumer is still subscribed can come
		// straight back to it and be dropped, leaving the task to wait out
		// AckWait (#4849). Stop itself doesn't wait (callers hold their own
		// locks); it stays registered meanwhile, so Close can still cancel.
		s.drainIntake()
		go func() {
			s.awaitDrain(time.After(heldDrainTimeout))
			s.held.cancel()
			s.unregister()
		}()
		return
	}
	s.stopLocal()
	s.unregister()
}

func (s *durableSub) unregister() {
	s.c.mu.Lock()
	defer s.c.mu.Unlock()
	for i, sub := range s.c.subs {
		if sub == s {
			s.c.subs = append(s.c.subs[:i], s.c.subs[i+1:]...)
			break
		}
	}
}

// stopLocal stops intake and, in the held mode, cancels running handlers. It
// never waits for a handler: Close calls it under the client lock, and a
// handler may be the caller.
func (s *durableSub) stopLocal() {
	if s.deferred != nil {
		s.stopDeferred()
		return
	}
	s.stopIntake()
	if s.held != nil {
		s.held.cancel()
	}
}

// stopDeferred stops a deferred-mode subscription without leaving a delivery
// to wait out AckWait: intake closes first, so whatever arrives from here on
// is given back as it is dispatched, then the consume context drains (the
// deliveries already buffered or in flight to the client are dispatched,
// and so given back, rather than dropped unanswered), and finally every
// delivery still unsettled is given back.
func (s *durableSub) stopDeferred() {
	s.stopped.Store(true)
	s.deferred.close()
	s.mu.Lock()
	cc := s.cc
	s.mu.Unlock()
	if cc != nil {
		cc.Drain()
		select {
		case <-cc.Closed():
		case <-time.After(deferredDrainTimeout):
		}
	}
	s.deferred.giveBack()
}

// drainIntake stops a held subscription's intake the way stopDeferred does
// a deferred one's, without waiting: intake closes first, so whatever
// arrives from here on is given back as it is dispatched, then the consume
// context drains, so the deliveries already buffered or in flight are
// dispatched (and given back) rather than dropped. A rebind in flight drains
// its own context once it sees the stop (consume).
func (s *durableSub) drainIntake() {
	s.stopped.Store(true)
	s.held.stopIntake()
	s.mu.Lock()
	cc := s.cc
	s.mu.Unlock()
	if cc != nil {
		s.drainOrStop(cc)
	}
}

// drainOrStop drains a held consume context while the connection is up. While
// it's reconnecting, the drain's unsubscribe can't go out, and the client
// subscribes the draining inbox again on reconnect and later drops it without
// an unsubscribe, so the server would go on sending to it. A plain stop
// removes the subscription at once instead, and the reconnect leaves it out.
// A disconnect between the check and the drain's cleanup still leaves a small
// window.
func (s *durableSub) drainOrStop(cc jetstream.ConsumeContext) {
	if nc, _ := s.c.conn(); nc != nil && nc.Status() == nats.CONNECTED {
		cc.Drain()
		return
	}
	cc.Stop()
}

// awaitDrain returns once the current consume context has drained, and the
// server has its unsubscribe, or when timeout fires. A rebind can swap the
// context meanwhile, so it follows whichever is current. A connection
// already gone never finishes a drain; the timeout covers that.
func (s *durableSub) awaitDrain(timeout <-chan time.Time) {
	s.mu.Lock()
	cc := s.cc
	s.mu.Unlock()
	for cc != nil {
		select {
		case <-cc.Closed():
		case <-timeout:
			return
		}
		s.mu.Lock()
		cur := s.cc
		s.mu.Unlock()
		if cur == cc {
			return
		}
		cc = cur
		s.drainOrStop(cc) // consume does too; a second call is a no-op
	}
}

// stopIntake stops taking deliveries.
func (s *durableSub) stopIntake() {
	s.stopped.Store(true)
	if s.held != nil {
		s.held.stopIntake()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.cc != nil {
		s.cc.Stop()
	}
}

// OnAsyncError registers f to be told every async error on the client's
// connection, a permissions violation among them: the server refuses a
// subscription after the SUB is flushed, so SubscribeCore returns nil and only
// this hears the refusal. f runs on nats.go's callback goroutine and must not
// block. The returned func unregisters it.
func (c *Client) OnAsyncError(f func(error)) (remove func()) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.asyncErrHooks == nil {
		c.asyncErrHooks = map[int]func(error){}
	}
	id := c.asyncErrNext
	c.asyncErrNext++
	c.asyncErrHooks[id] = f
	return func() {
		c.mu.Lock()
		delete(c.asyncErrHooks, id)
		c.mu.Unlock()
	}
}

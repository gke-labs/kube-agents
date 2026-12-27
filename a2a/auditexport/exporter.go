package auditexport

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/rand/v2"
	"os"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// DefaultBatchSize caps how many messages JetStream buffers per pull
	// request on the audit durable.
	DefaultBatchSize = 64

	// DefaultPullExpiry bounds a single pull request on the server before the
	// client re-issues it.
	DefaultPullExpiry = 10 * time.Second

	// MinPullExpiry is the floor nats.go/jetstream enforces on PullExpiry.
	MinPullExpiry = time.Second

	// DefaultPullHeartbeat paces server idle heartbeats during an open pull
	// request so a dead or restarted server is detected promptly even when the
	// stream is idle. MinPullHeartbeat and MaxPullHeartbeat match
	// nats.go/jetstream's valid range.
	DefaultPullHeartbeat = 2 * time.Second
	MinPullHeartbeat     = 500 * time.Millisecond
	MaxPullHeartbeat     = 30 * time.Second

	// DefaultAckWait is the durable's server-side ack deadline before an
	// unacknowledged delivery is redelivered.
	DefaultAckWait = 30 * time.Second

	// DefaultMaxAckPending bounds in-flight unacknowledged deliveries on the
	// audit durable.
	DefaultMaxAckPending = 256

	// DefaultAckTimeout bounds each DoubleAck round trip to the JetStream
	// server after an audit record has been written and flushed.
	DefaultAckTimeout = 5 * time.Second

	// DefaultDrainTimeout bounds how long shutdown waits when draining and
	// naking messages buffered inside the local pull iterator.
	DefaultDrainTimeout = 2 * time.Second

	// DefaultRetryBackoffInitial and DefaultRetryBackoffMax bound the full
	// jitter backoff between bind or write retries.
	DefaultRetryBackoffInitial = 200 * time.Millisecond
	DefaultRetryBackoffMax     = 10 * time.Second

	// pullHeartbeatDivisor derives a safe heartbeat (< PullExpiry/2) when a
	// caller sets a short PullExpiry without an explicit PullHeartbeat.
	pullHeartbeatDivisor = 3

	// minHeartbeatExpiryFactor enforces JetStream's requirement that
	// 2*PullHeartbeat < PullExpiry.
	minHeartbeatExpiryFactor = 2

	// backoffMaxShift caps the exponential shift in jitterBackoff to avoid
	// signed duration overflow.
	backoffMaxShift = 30

	// drainStepTimeout bounds each Next call while naking locally buffered
	// messages during Drain.
	drainStepTimeout = 50 * time.Millisecond

	// newlineByte terminates each JSONL record written in a single Write call.
	newlineByte = '\n'
)

// JetStreamSource supplies the current JetStream context. *lib.Client
// satisfies this interface directly; calling JetStream on each bind picks up a
// rebuilt connection after a terminal close (NR-2).
type JetStreamSource interface {
	JetStream() jetstream.JetStream
}

// Flusher is optionally implemented by buffered writers (such as
// *bufio.Writer). When Config.Writer implements Flusher, Flush is called after
// writing each record and must succeed before the message is acknowledged.
type Flusher interface {
	Flush() error
}

// Config configures a TASKS audit JSONL exporter.
type Config struct {
	// Stream is the JetStream stream to consume. Defaults to DefaultStream.
	Stream string
	// FilterSubject filters subjects on Stream. Defaults to DefaultFilterSubject.
	FilterSubject string
	// Durable is the JetStream durable pull consumer name. Defaults to
	// DefaultDurable ("audit"). Must be a dot-free DNS-1123 label.
	Durable string
	// Writer receives one compact JSONL line per exported message. Defaults to
	// os.Stdout.
	Writer io.Writer
	// Logger receives operational logs (startup, rebinds, write/ack errors).
	// Never writes to Writer. Defaults to slog.Default().
	Logger *slog.Logger
	// BatchSize is the PullMaxMessages size. Defaults to DefaultBatchSize.
	BatchSize int
	// PullExpiry bounds each server pull request. Defaults to DefaultPullExpiry.
	PullExpiry time.Duration
	// PullHeartbeat paces server idle heartbeats. Defaults to
	// min(DefaultPullHeartbeat, PullExpiry/3).
	PullHeartbeat time.Duration
	// AckWait sets the durable consumer's AckWait. Defaults to DefaultAckWait.
	AckWait time.Duration
	// MaxAckPending caps unacknowledged deliveries on the durable. Defaults to
	// DefaultMaxAckPending.
	MaxAckPending int
	// AckTimeout bounds each DoubleAck call. Defaults to DefaultAckTimeout.
	AckTimeout time.Duration
	// DrainTimeout bounds local buffer drain-and-nak on stop or write retry.
	// Defaults to DefaultDrainTimeout.
	DrainTimeout time.Duration
	// RetryBackoffInitial and RetryBackoffMax bound jittered retry sleeps.
	RetryBackoffInitial time.Duration
	RetryBackoffMax     time.Duration
	// Clock supplies exported_at timestamps. Defaults to time.Now.
	Clock func() time.Time
}

// Stats reports cumulative runtime counters for observability and tests.
type Stats struct {
	Exported     uint64
	ParseErrors  uint64
	WriteErrors  uint64
	AckErrors    uint64
	Rebinds      uint64
	LastSequence uint64
}

// Exporter consumes a JetStream task stream via a durable pull consumer and
// writes one structured JSONL audit record per message before acknowledging.
type Exporter struct {
	source JetStreamSource
	cfg    Config

	readyOnce sync.Once
	readyCh   chan struct{}

	exported     atomic.Uint64
	parseErrors  atomic.Uint64
	writeErrors  atomic.Uint64
	ackErrors    atomic.Uint64
	rebinds      atomic.Uint64
	lastSequence atomic.Uint64
}

// New validates cfg and constructs an Exporter bound to source.
func New(source JetStreamSource, cfg Config) (*Exporter, error) {
	if source == nil {
		return nil, errors.New("auditexport: JetStreamSource is required")
	}
	resolved, err := cfg.resolve()
	if err != nil {
		return nil, err
	}
	return &Exporter{
		source:  source,
		cfg:     resolved,
		readyCh: make(chan struct{}),
	}, nil
}

func (c Config) resolve() (Config, error) {
	if c.Stream == "" {
		c.Stream = DefaultStream
	}
	if c.FilterSubject == "" {
		c.FilterSubject = DefaultFilterSubject
	}
	if c.Durable == "" {
		c.Durable = DefaultDurable
	}
	if !lib.ValidSubjectToken(c.Durable) {
		return Config{}, fmt.Errorf("auditexport: durable %q must be a dot-free DNS-1123 label", c.Durable)
	}
	if c.Writer == nil {
		c.Writer = os.Stdout
	}
	if c.Logger == nil {
		c.Logger = slog.Default()
	}
	if c.BatchSize == 0 {
		c.BatchSize = DefaultBatchSize
	}
	if c.BatchSize < 1 {
		return Config{}, fmt.Errorf("auditexport: BatchSize %d must be >= 1", c.BatchSize)
	}
	if c.PullExpiry == 0 {
		c.PullExpiry = DefaultPullExpiry
	}
	if c.PullExpiry < MinPullExpiry {
		return Config{}, fmt.Errorf("auditexport: PullExpiry %s must be at least %s", c.PullExpiry, MinPullExpiry)
	}
	if c.PullHeartbeat == 0 {
		c.PullHeartbeat = min(DefaultPullHeartbeat, max(MinPullHeartbeat, c.PullExpiry/pullHeartbeatDivisor))
		c.PullHeartbeat = min(c.PullHeartbeat, c.PullExpiry/minHeartbeatExpiryFactor)
	}
	if c.PullHeartbeat < MinPullHeartbeat || c.PullHeartbeat > MaxPullHeartbeat {
		return Config{}, fmt.Errorf("auditexport: PullHeartbeat %s must be within [%s, %s]", c.PullHeartbeat, MinPullHeartbeat, MaxPullHeartbeat)
	}
	if c.PullHeartbeat*minHeartbeatExpiryFactor > c.PullExpiry {
		return Config{}, fmt.Errorf("auditexport: PullHeartbeat %s must be at most half of PullExpiry %s", c.PullHeartbeat, c.PullExpiry)
	}
	if c.AckWait == 0 {
		c.AckWait = DefaultAckWait
	}
	if c.AckWait <= 0 {
		return Config{}, fmt.Errorf("auditexport: AckWait %s must be positive", c.AckWait)
	}
	if c.MaxAckPending == 0 {
		c.MaxAckPending = DefaultMaxAckPending
	}
	if c.MaxAckPending < 1 {
		return Config{}, fmt.Errorf("auditexport: MaxAckPending %d must be >= 1", c.MaxAckPending)
	}
	if c.AckTimeout == 0 {
		c.AckTimeout = DefaultAckTimeout
	}
	if c.AckTimeout <= 0 {
		return Config{}, fmt.Errorf("auditexport: AckTimeout %s must be positive", c.AckTimeout)
	}
	if c.DrainTimeout == 0 {
		c.DrainTimeout = DefaultDrainTimeout
	}
	if c.DrainTimeout <= 0 {
		return Config{}, fmt.Errorf("auditexport: DrainTimeout %s must be positive", c.DrainTimeout)
	}
	if c.RetryBackoffInitial == 0 {
		c.RetryBackoffInitial = DefaultRetryBackoffInitial
	}
	if c.RetryBackoffInitial <= 0 {
		return Config{}, fmt.Errorf("auditexport: RetryBackoffInitial %s must be positive", c.RetryBackoffInitial)
	}
	if c.RetryBackoffMax == 0 {
		c.RetryBackoffMax = max(DefaultRetryBackoffMax, c.RetryBackoffInitial)
	}
	if c.RetryBackoffMax < c.RetryBackoffInitial {
		return Config{}, fmt.Errorf("auditexport: RetryBackoffMax %s must be >= RetryBackoffInitial %s", c.RetryBackoffMax, c.RetryBackoffInitial)
	}
	if c.Clock == nil {
		c.Clock = time.Now
	}
	return c, nil
}

// Ready returns a channel closed the first time the exporter binds its durable
// consumer and begins pulling messages.
func (e *Exporter) Ready() <-chan struct{} {
	return e.readyCh
}

// Stats returns a snapshot of the exporter's runtime counters.
func (e *Exporter) Stats() Stats {
	return Stats{
		Exported:     e.exported.Load(),
		ParseErrors:  e.parseErrors.Load(),
		WriteErrors:  e.writeErrors.Load(),
		AckErrors:    e.ackErrors.Load(),
		Rebinds:      e.rebinds.Load(),
		LastSequence: e.lastSequence.Load(),
	}
}

// Run consumes messages from the configured JetStream stream until ctx is
// canceled. Transient bus, stream-not-found, and writer failures are logged to
// Logger and retried with jittered backoff; messages are acknowledged only
// after the formatted JSONL line is written and flushed to Writer.
func (e *Exporter) Run(ctx context.Context) error {
	e.cfg.Logger.Info("tasks audit exporter starting",
		"stream", e.cfg.Stream,
		"durable", e.cfg.Durable,
		"filter", e.cfg.FilterSubject)
	defer func() {
		e.cfg.Logger.Info("tasks audit exporter stopped",
			"stream", e.cfg.Stream,
			"durable", e.cfg.Durable,
			"exported", e.exported.Load(),
			"lastSequence", e.lastSequence.Load())
	}()

	attempt := 0
	for {
		if ctx.Err() != nil {
			return nil
		}
		exportedBefore := e.exported.Load()
		err := e.runOnce(ctx)
		if ctx.Err() != nil {
			return nil
		}
		if errors.Is(err, jetstream.ErrInvalidOption) {
			return err
		}
		if e.exported.Load() > exportedBefore {
			attempt = 0
		}
		attempt++
		wait := e.jitterBackoff(attempt)
		e.cfg.Logger.Warn("tasks audit exporter retrying after error",
			"stream", e.cfg.Stream,
			"durable", e.cfg.Durable,
			"attempt", attempt,
			"retryIn", wait.String(),
			"err", err)
		if !sleepContext(ctx, wait) {
			return nil
		}
	}
}

func (e *Exporter) runOnce(ctx context.Context) error {
	js := e.source.JetStream()
	if js == nil {
		return errors.New("jetstream handle is not ready")
	}

	consCfg := jetstream.ConsumerConfig{
		Durable:       e.cfg.Durable,
		FilterSubject: e.cfg.FilterSubject,
		DeliverPolicy: jetstream.DeliverAllPolicy,
		AckPolicy:     jetstream.AckExplicitPolicy,
		ReplayPolicy:  jetstream.ReplayInstantPolicy,
		AckWait:       e.cfg.AckWait,
		MaxAckPending: e.cfg.MaxAckPending,
	}
	cons, err := js.CreateOrUpdateConsumer(ctx, e.cfg.Stream, consCfg)
	if err != nil {
		return fmt.Errorf("bind durable %s on %s: %w", e.cfg.Durable, e.cfg.Stream, err)
	}

	iter, err := cons.Messages(
		jetstream.PullMaxMessages(e.cfg.BatchSize),
		jetstream.PullExpiry(e.cfg.PullExpiry),
		jetstream.PullHeartbeat(e.cfg.PullHeartbeat),
		jetstream.WithMessagesErrOnMissingHeartbeat(true),
	)
	if err != nil {
		return fmt.Errorf("open pull iterator %s on %s: %w", e.cfg.Durable, e.cfg.Stream, err)
	}
	defer e.drainAndNak(iter)

	e.rebinds.Add(1)
	e.readyOnce.Do(func() { close(e.readyCh) })

	for {
		msg, err := iter.Next(jetstream.NextContext(ctx))
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return fmt.Errorf("pull next from %s/%s: %w", e.cfg.Stream, e.cfg.Durable, err)
		}
		if ctx.Err() != nil {
			_ = msg.Nak()
			return nil
		}
		if err := e.exportMessage(msg); err != nil {
			return err
		}
	}
}

func (e *Exporter) exportMessage(msg jetstream.Msg) error {
	var seq, delivered uint64
	var storedAt time.Time
	if md, err := msg.Metadata(); err == nil && md != nil {
		seq = md.Sequence.Stream
		delivered = md.NumDelivered
		storedAt = md.Timestamp
	}

	rec := BuildRecord(e.cfg.Stream, msg.Subject(), seq, storedAt, delivered, msg.Data(), e.cfg.Clock())
	if rec.ParseError != "" || rec.AuthorityError != "" {
		e.parseErrors.Add(1)
	}

	encoded, err := json.Marshal(rec)
	if err != nil {
		_ = msg.Nak()
		e.writeErrors.Add(1)
		return fmt.Errorf("marshal audit record seq %d: %w", seq, err)
	}
	line := append(encoded, newlineByte)

	if err := writeAndFlush(e.cfg.Writer, line); err != nil {
		// Never acknowledge an unexported or unflushed record; Nak immediately
		// so JetStream redelivers once the writer recovers.
		_ = msg.Nak()
		e.writeErrors.Add(1)
		return fmt.Errorf("write audit record seq %d: %w", seq, err)
	}

	// Use an independent bounded context for DoubleAck so an already-flushed
	// record is still acknowledged cleanly if the caller cancels ctx mid-ack.
	ackCtx, cancel := context.WithTimeout(context.Background(), e.cfg.AckTimeout)
	err = msg.DoubleAck(ackCtx)
	cancel()
	if err != nil {
		e.ackErrors.Add(1)
		return fmt.Errorf("ack audit record seq %d: %w", seq, err)
	}

	e.exported.Add(1)
	e.lastSequence.Store(seq)
	return nil
}

func writeAndFlush(w io.Writer, line []byte) error {
	n, err := w.Write(line)
	if err != nil {
		return err
	}
	if n != len(line) {
		return io.ErrShortWrite
	}
	if f, ok := w.(Flusher); ok {
		if err := f.Flush(); err != nil {
			return err
		}
	}
	return nil
}

// drainAndNak closes upstream pull intake and immediately Naks any messages
// already buffered locally so a restarted exporter receives them without
// waiting for AckWait to expire.
func (e *Exporter) drainAndNak(iter jetstream.MessagesContext) {
	iter.Drain()
	deadline := time.Now().Add(e.cfg.DrainTimeout)
	for time.Now().Before(deadline) {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			break
		}
		step := min(remaining, drainStepTimeout)
		msg, err := iter.Next(jetstream.NextMaxWait(step))
		if err != nil {
			break
		}
		_ = msg.Nak()
	}
	iter.Stop()
}

func (e *Exporter) jitterBackoff(attempt int) time.Duration {
	if attempt < 1 {
		attempt = 1
	}
	ceil := e.cfg.RetryBackoffMax
	shift := min(attempt-1, backoffMaxShift)
	if d := e.cfg.RetryBackoffInitial << shift; d > 0 && d < ceil {
		ceil = d
	}
	if ceil <= 1 {
		return ceil
	}
	return rand.N(ceil) // #nosec G404 -- retry backoff jitter, not a credential
}

func sleepContext(ctx context.Context, d time.Duration) bool {
	if d <= 0 {
		return ctx.Err() == nil
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}

package lib

import (
	"context"
	"errors"
	"fmt"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

const (
	// publishConnPoll paces the reads of the client's connection while a
	// publish waits for its ack or for a connection to send on. A read is a
	// counter and a status under the connection's lock; the value only
	// decides how soon after a reconnect the publish leaves.
	publishConnPoll = 20 * time.Millisecond

	// publishResendPause is the wait before the same message is sent again
	// to a stream that answered without an ack: the first copy is still
	// being replicated, or the stream has no leader to answer. Replication
	// takes milliseconds and an election about a second; the value keeps
	// the resends of one publish to ten a second while either lasts.
	publishResendPause = 100 * time.Millisecond

	// jsErrCodeDuplicateInProcess is the JetStream API error a replicated
	// stream answers a publish with when a message of the same id is
	// proposed and not yet committed: "duplicate message id is in process",
	// nats-server's JSStreamDuplicateMessageConflict. nats.go names no
	// constant for it; TestTheDuplicateInProcessCodeIsTheServers holds this
	// one to the server's.
	jsErrCodeDuplicateInProcess jetstream.ErrorCode = 10158
)

// publishAttemptTimeout bounds one attempt of a publish whose caller set no
// deadline: jetstream's own default for such a request, so an attempt the
// stream never answers fails as soon as it did before the resend, and a
// refused publish (which no reply follows) is not held for the whole limit.
// An attempt that times out on a connection that was not renewed returns
// its error; one whose connection was renewed meanwhile is sent again.
const publishAttemptTimeout = 5 * time.Second

// PublishOption changes how PublishAck treats a publish that is not acked.
type PublishOption func(*publishOptions)

type publishOptions struct {
	resend               bool
	resendOnNoResponders bool
}

// WithResend makes PublishAck send a publish whose ack is lost again under
// the same message id (publishResending), so the stream stores it once.
// Without it, PublishAck makes one attempt and returns its result.
//
// Precondition, for the caller to check before passing it: no principal
// that can observe the subject before the message is stored (a core
// subscription on it; JetStream consumers deliver stored messages only) may
// also publish into the same stream, apart from writers the stream already
// trusts with its ids (the gateway on TASKS, for one). The stream's duplicate window is keyed on the
// message id alone, whatever the subject, so such a principal could store a
// message under the id of a send that failed unstored, and the resend would
// be acked as a duplicate of it and lost (#6883). Re-check the precondition
// when a principal gains a core subscription on the subject or a publish
// grant into the stream.
//
// While the bus is down, a resending publish waits for a connection up to its
// caller's deadline or publishResendLimit (60s): a caller with no deadline of
// its own can be held that long, where a single attempt failed after about
// 5s. Give such a caller its own deadline if that is too long for it.
func WithResend() PublishOption {
	return func(o *publishOptions) { o.resend = true }
}

// ResendOnNoResponders, with WithResend, makes PublishAck send again, after
// publishResendPause, a publish that no stream answered, until one does or
// the limit ends: for a caller that would rather wait out a replicated
// stream's leader election than fail, as the worker adapter's task events
// do (gke-labs#7969). Without it, no responders is returned at once: it is
// also what a stream that is not provisioned looks like, and most callers
// report that as the bus failing.
func ResendOnNoResponders() PublishOption {
	return func(o *publishOptions) { o.resendOnNoResponders = true }
}

// publishResendLimit bounds a whole publish, its resends included, whatever
// the caller's context allows: every stream the bus provisions has a
// two-minute duplicate window, and a resend after it would be stored a
// second time. A variable so tests can shorten it.
var publishResendLimit = 60 * time.Second

// errAckLostToRenewal is what an attempt ended with when the connection it
// was sent on dropped and came back before the ack: the cause a limit-end
// error names in place of the attempt's own cancel.
var errAckLostToRenewal = errors.New("the connection dropped and came back before the ack")

// errClientClosing ends a publish that is waiting for a connection when the
// client is shut down: no connection is coming back.
var errClientClosing = errors.New("the client is shutting down")

// awaitPublishable waits for ready to report true, ending at once with
// errClientClosing when the client is shut down.
func (c *Client) awaitPublishable(ctx context.Context, ready func() bool) error {
	if err := awaitConn(ctx, func() bool { return c.closing.Load() || ready() }); err != nil {
		return err
	}
	if c.closing.Load() {
		return errClientClosing
	}
	return nil
}

// connMark is the client's connection as one publish attempt found it: the
// handle, which a rebuild or Reconnect replaces, and how many times nats.go
// had reconnected it.
type connMark struct {
	nc         *nats.Conn
	reconnects uint64
}

// markConn reads the client's current connection.
func (c *Client) markConn() connMark {
	nc, _ := c.conn()
	if nc == nil {
		return connMark{}
	}
	return connMark{nc: nc, reconnects: nc.Stats().Reconnects}
}

// renewedSince is whether the client now holds a connected connection that
// is not the one m marks: a new handle, or the same one reconnected since. A
// request written to the marked connection before it dropped is not
// answered on this one: nats.go sends subscriptions again after a reconnect,
// never a request already written. A request it took into its reconnect
// buffer is different: that one is flushed on reconnect and answered, which
// is why an attempt begins only on a connected connection (publishResending).
func (c *Client) renewedSince(m connMark) bool {
	nc, _ := c.conn()
	if nc == nil || !nc.IsConnected() {
		return false
	}
	return nc != m.nc || nc.Stats().Reconnects != m.reconnects
}

// awaitConn waits for ready to report true, or returns ctx's error.
func awaitConn(ctx context.Context, ready func() bool) error {
	if ready() {
		return nil
	}
	tick := time.NewTicker(publishConnPoll)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-tick.C:
			if ready() {
				return nil
			}
		}
	}
}

// publishAttemptFunc is one JetStream publish on js under ctx. Every call a
// publishResending makes carries the same message id.
type publishAttemptFunc func(ctx context.Context, js jetstream.JetStream) (*jetstream.PubAck, error)

// publishResending runs publish until the stream acks it, sending the same
// message again when its ack is lost (gke-labs#8493, as gke-labs#6284 found
// for the worker adapter):
//
//   - only on a connected connection, the first attempt included, and never
//     on a timer while disconnected, so attempts stay out of nats.go's
//     reconnect buffer, which every publisher on the connection shares,
//     except for one whose connection drops between the check and the write;
//   - once per renewed connection after an ack is lost;
//   - with the same message id every time, so the stream keeps one copy and
//     acks a resend as a duplicate;
//   - after publishResendPause when the stream answers that the first copy
//     is still being replicated (jsErrCodeDuplicateInProcess), or, with
//     ResendOnNoResponders, that nothing answered for it (a stream with no
//     leader), until it acks;
//   - through the client's current connection on each attempt, so a
//     connection that closed and was rebuilt is retried on its successor.
//
// The whole of it, waits for a connection included, runs inside
// publishResendLimit or the caller's deadline, whichever is sooner, and each
// attempt of a caller with no deadline inside publishAttemptTimeout. A
// connection that never comes back within it ends the publish with an error
// naming the limit, and no attempt was made for the reconnect buffer to hold.
// (A connection that drops between the connected check and an attempt's
// write can take that one copy into the buffer, as a single publish could.) A duplicate ack after a resend is this
// call's own earlier attempt landing.
func (c *Client) publishResending(ctx context.Context, subject string, opts publishOptions, publish publishAttemptFunc) (*jetstream.PubAck, error) {
	if !opts.resend {
		_, js := c.conn()
		if js == nil {
			return nil, fmt.Errorf("publish %s: %w", subject, nats.ErrConnectionClosed)
		}
		ack, err := publish(ctx, js)
		if err != nil {
			return nil, fmt.Errorf("publish %s: %w", subject, err)
		}
		return ack, nil
	}
	_, callerDeadline := ctx.Deadline()
	ctx, cancel := context.WithTimeout(ctx, publishResendLimit)
	defer cancel()
	attemptTimeout := time.Duration(0)
	if !callerDeadline {
		attemptTimeout = publishAttemptTimeout
	}
	var last error
	for attempt := 1; ; attempt++ {
		if err := c.awaitPublishable(ctx, c.Connected); err != nil {
			if errors.Is(err, errClientClosing) {
				if last != nil {
					return nil, fmt.Errorf("%w (%w)", last, err)
				}
				return nil, fmt.Errorf("publish %s: %w", subject, err)
			}
			return nil, c.limitEnded(subject, last, err)
		}
		if last != nil && ctx.Err() != nil {
			return nil, c.limitEnded(subject, last, ctx.Err())
		}
		mark := c.markConn()
		ack, superseded, err := c.publishAttempt(ctx, mark, attemptTimeout, publish)
		switch {
		case err == nil:
			return ack, nil
		case superseded:
			last = fmt.Errorf("publish %s: %w", subject, errAckLostToRenewal)
		case failedOnTheConnection(err), unackedByTheStream(err, opts.resendOnNoResponders):
			last = fmt.Errorf("publish %s: %w", subject, err)
		default:
			return nil, fmt.Errorf("publish %s: %w", subject, err)
		}
		if ctx.Err() != nil {
			return nil, c.limitEnded(subject, last, ctx.Err())
		}
		c.log.Info("publish was not acked; the same message is sent again",
			"subject", subject, "attempt", attempt, "err", last)
		switch {
		case superseded:
			// The connection is renewed already: send now.
		case failedOnTheConnection(err):
			if werr := c.awaitPublishable(ctx, func() bool { return c.renewedSince(mark) }); werr != nil {
				if errors.Is(werr, errClientClosing) {
					return nil, fmt.Errorf("%w (%w)", last, werr)
				}
				return nil, c.limitEnded(subject, last, werr)
			}
		default:
			pause := time.NewTimer(publishResendPause)
			select {
			case <-ctx.Done():
			case <-pause.C:
			}
			pause.Stop()
		}
	}
}

// limitEnded is the error of a publish whose limit or caller deadline ended
// (ctxErr) between attempts: last, what the last attempt met, with ctxErr,
// or, when no attempt was made, that there was no connection to make one on.
func (c *Client) limitEnded(subject string, last, ctxErr error) error {
	if errors.Is(ctxErr, context.Canceled) {
		if last == nil {
			return fmt.Errorf("publish %s: canceled while waiting for a connection: %w", subject, ctxErr)
		}
		return fmt.Errorf("%w (canceled before the stream acked a resend: %w)", last, ctxErr)
	}
	if last == nil {
		return fmt.Errorf("publish %s: no connection to publish on within the publish limit (%s, or the caller's deadline if sooner): %w", subject, publishResendLimit, ctxErr)
	}
	return fmt.Errorf("%w (the publish limit ended before the stream acked a resend: %w)", last, ctxErr)
}

// publishAttempt is one publish under ctx, given up as soon as the
// connection it began on (mark) has been renewed. superseded says the
// attempt ended that way and the message is to be sent again now.
func (c *Client) publishAttempt(ctx context.Context, mark connMark, timeout time.Duration, publish publishAttemptFunc) (ack *jetstream.PubAck, superseded bool, err error) {
	_, js := c.conn()
	if js == nil {
		return nil, false, nats.ErrConnectionClosed
	}
	attemptCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	if timeout > 0 {
		var cancelTimeout context.CancelFunc
		attemptCtx, cancelTimeout = context.WithTimeout(attemptCtx, timeout)
		defer cancelTimeout()
	}
	var renewed atomic.Bool
	watched := make(chan struct{})
	go func() {
		defer close(watched)
		if awaitConn(attemptCtx, func() bool { return c.renewedSince(mark) }) == nil {
			renewed.Store(true)
			cancel()
		}
	}()
	ack, err = publish(attemptCtx, js)
	cancel()
	<-watched
	return ack, err != nil && renewed.Load(), err
}

// failedOnTheConnection is whether err says the publish failed on the
// connection and not on its content: the connection closed under it (the
// client rebuilds one unless it is shutting down), or the publish was
// refused by a full reconnect buffer and never left. Either is sent again
// once the client holds a renewed connection.
func failedOnTheConnection(err error) bool {
	return errors.Is(err, nats.ErrConnectionClosed) || errors.Is(err, nats.ErrReconnectBufExceeded)
}

// unackedByTheStream is whether err is an answer that leaves the message to
// be sent again after a pause: the stream holds a copy of this message id
// that is not committed yet, or, when noResponders is set, no stream
// answered, as when a replicated stream has no leader.
func unackedByTheStream(err error, noResponders bool) bool {
	if errors.Is(err, jetstream.ErrNoStreamResponse) {
		return noResponders
	}
	var api *jetstream.APIError
	return errors.As(err, &api) && api.ErrorCode == jsErrCodeDuplicateInProcess
}

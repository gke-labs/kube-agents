package workeradapter

import (
	"context"
	"errors"
	"fmt"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// resendConnPoll paces the reads of the lib client's connection while a
	// publish waits for its ack or for a connection to send on. A read is a
	// counter and a status under the connection's lock; the value only
	// decides how soon after a reconnect the publish leaves.
	resendConnPoll = 20 * time.Millisecond

	// resendPause is the wait before the same envelope is sent again to a
	// stream that answered without an ack: the first copy is still being
	// replicated, or the stream has no leader to answer. Replication takes
	// milliseconds and an election about a second; the value keeps the
	// resends of one publish to ten a second while either lasts.
	resendPause = 100 * time.Millisecond

	// jsErrCodeDuplicateInProcess is the JetStream API error a replicated
	// stream answers a publish with when a message of the same id is
	// proposed and not yet committed: "duplicate message id is in process",
	// nats-server's JSStreamDuplicateMessageConflict. nats.go names no
	// constant for it; TestTheDuplicateInProcessCodeIsTheServers holds this
	// one to the server's.
	jsErrCodeDuplicateInProcess jetstream.ErrorCode = 10158
)

// errAckLostToRenewal is what an attempt ended with when the connection it
// was sent on dropped and came back before the ack: the cause a budget-end
// error names in place of the attempt's own cancel.
var errAckLostToRenewal = errors.New("the connection dropped and came back before the ack")

// busConnMark is the lib client's connection as one publish attempt found
// it: the handle, which a rebuild or Client.Reconnect replaces, and how many
// times nats.go had reconnected it.
type busConnMark struct {
	nc         *nats.Conn
	reconnects uint64
}

// markBusConn reads the lib client's current connection.
func (a *adapter) markBusConn() busConnMark {
	nc := a.c.Conn()
	if nc == nil {
		return busConnMark{}
	}
	return busConnMark{nc: nc, reconnects: nc.Stats().Reconnects}
}

// busRenewedSince is whether the lib client now holds a connected connection
// that is not the one m marks: a new handle, or the same one reconnected
// since. A request written to the marked connection before it dropped is not
// answered on this one: nats.go sends subscriptions again after a reconnect,
// never a request already written. A request it took into its reconnect
// buffer is different: that one is flushed on reconnect and answered, which
// is why an attempt begins only on a connected connection (publishAcked).
func (a *adapter) busRenewedSince(m busConnMark) bool {
	nc := a.c.Conn()
	if nc == nil || !nc.IsConnected() {
		return false
	}
	return nc != m.nc || nc.Stats().Reconnects != m.reconnects
}

// awaitBus waits for ready to report true, or returns ctx's error.
func awaitBus(ctx context.Context, ready func() bool) error {
	if ready() {
		return nil
	}
	tick := time.NewTicker(resendConnPoll)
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

// publishAcked publishes env on subject and waits for the stream's ack, for
// the publishes a task cannot lose to a dropped ack: its status transitions
// (submitted, working, and the terminal event) and its result chunks. An ack
// lost to a dropped connection is not waited for: the stream
// may hold the message, but the reply went to a connection that is gone
// (gke-labs#6284). The same envelope is sent again instead:
//
//   - only on a connected connection, the first attempt included, and never
//     on a timer while disconnected, so no attempt adds a copy to nats.go's
//     reconnect buffer, which every publisher on the connection shares, and
//     no buffered copy is doubled by a resend when the buffer is flushed;
//   - once per renewed connection after an ack is lost;
//   - with env's envelopeId as the JetStream message id every time, so the
//     stream keeps one copy and acks a resend as a duplicate, which is
//     success here;
//   - after resendPause when the stream answers that the first copy is still
//     being replicated (jsErrCodeDuplicateInProcess) or that nothing
//     answered for it (a stream with no leader), until it acks;
//   - through the lib client's current connection on each attempt, so a
//     connection that closed and was rebuilt is retried on its successor.
//
// The whole of it runs inside terminalPublishTimeout, whatever ctx allows:
// the streams' duplicate window is two minutes, and a resend after it would
// be stored a second time.
func (a *adapter) publishAcked(ctx context.Context, subject string, env *lib.Envelope) error {
	ctx, cancel := context.WithTimeout(ctx, terminalPublishTimeout)
	defer cancel()
	var last error
	for attempt := 1; ; attempt++ {
		if err := awaitBus(ctx, a.c.Connected); err != nil {
			return budgetEnded(subject, last, err)
		}
		if last != nil && ctx.Err() != nil {
			return budgetEnded(subject, last, ctx.Err())
		}
		mark := a.markBusConn()
		superseded, err := a.publishAttempt(ctx, mark, subject, env)
		switch {
		case err == nil:
			return nil
		case superseded:
			last = fmt.Errorf("publish %s: %w", subject, errAckLostToRenewal)
		case failedOnTheConnection(err), unackedByTheStream(err):
			last = err
		default:
			return err
		}
		if ctx.Err() != nil {
			return budgetEnded(subject, last, ctx.Err())
		}
		a.log.Info("publish was not acked; the same envelope is sent again",
			"task", a.taskID, "subject", subject, "envelope", env.EnvelopeID, "attempt", attempt, "err", last)
		switch {
		case superseded:
			// The connection is renewed already: send now.
		case failedOnTheConnection(err):
			if werr := awaitBus(ctx, func() bool { return a.busRenewedSince(mark) }); werr != nil {
				return budgetEnded(subject, last, werr)
			}
		default:
			pause := time.NewTimer(resendPause)
			select {
			case <-ctx.Done():
			case <-pause.C:
			}
			pause.Stop()
		}
	}
}

// budgetEnded is the error of a publish whose budget ended (ctxErr) between
// attempts: last, what the last attempt met, with ctxErr, or, when no
// attempt was made, that there was no connection to make one on.
func budgetEnded(subject string, last, ctxErr error) error {
	if last == nil {
		return fmt.Errorf("publish %s: no connection to publish on: %w", subject, ctxErr)
	}
	return fmt.Errorf("%w (the budget ended before the stream acked a resend: %w)", last, ctxErr)
}

// publishAttempt is one publish of env under ctx, given up as soon as the
// connection it began on (mark) has been renewed. superseded says the
// attempt ended that way and the envelope is to be sent again now.
func (a *adapter) publishAttempt(ctx context.Context, mark busConnMark, subject string, env *lib.Envelope) (superseded bool, err error) {
	attemptCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	var renewed atomic.Bool
	watched := make(chan struct{})
	go func() {
		defer close(watched)
		if awaitBus(attemptCtx, func() bool { return a.busRenewedSince(mark) }) == nil {
			renewed.Store(true)
			cancel()
		}
	}()
	_, _, err = a.c.PublishAck(attemptCtx, subject, env)
	cancel()
	<-watched
	return err != nil && renewed.Load(), err
}

// failedOnTheConnection is whether err says the publish failed on the
// connection and not on its content: the connection closed under it (the
// lib client rebuilds one unless it is shutting down), or the publish was
// refused by a full reconnect buffer and never left. Either is sent again
// once the client holds a renewed connection.
func failedOnTheConnection(err error) bool {
	return errors.Is(err, nats.ErrConnectionClosed) || errors.Is(err, nats.ErrReconnectBufExceeded)
}

// unackedByTheStream is whether err is an answer that leaves the envelope
// to be sent again after a pause: the stream holds a copy of this message
// id that is not committed yet, or no stream answered, as when a replicated
// stream has no leader.
func unackedByTheStream(err error) bool {
	if errors.Is(err, jetstream.ErrNoStreamResponse) {
		return true
	}
	var api *jetstream.APIError
	return errors.As(err, &api) && api.ErrorCode == jsErrCodeDuplicateInProcess
}

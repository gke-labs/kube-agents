package workeradapter

import (
	"context"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// resendConnPoll paces the reads of the bus connection's state while
// something waits for it: a connection to come back (awaitBus) or the task
// watcher's connection to settle. A read is a counter and a status under the
// connection's lock; the value only decides how soon after a reconnect the
// waiter moves.
const resendConnPoll = 20 * time.Millisecond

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
// (submitted, working, and the terminal event) and its result chunks. lib's
// PublishAck sends the same envelope again when an ack is lost to a dropped
// connection (WithResend; gke-labs#6284, gke-labs#8493); a duplicate ack after a resend
// is this publish landing, which is success here. It also waits out a
// stream that answers nothing, as a replicated stream does while it elects a
// leader (ResendOnNoResponders), rather than lose a status transition.
//
// The whole of it runs inside terminalPublishTimeout, whatever ctx allows.
func (a *adapter) publishAcked(ctx context.Context, subject string, env *lib.Envelope) error {
	ctx, cancel := context.WithTimeout(ctx, terminalPublishTimeout)
	defer cancel()
	_, _, err := a.c.PublishAck(ctx, subject, env, lib.WithResend(), lib.ResendOnNoResponders())
	return err
}

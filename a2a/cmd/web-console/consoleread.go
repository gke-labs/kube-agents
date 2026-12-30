package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// consoleReadTimeout bounds one ask on the A2A gateway's console read route
// (#9344): the route answers from the gateway's records, so silence this
// long is a gateway that isn't answering, or one older than the op.
const consoleReadTimeout = 10 * time.Second

// errConsoleReadSilent is an ask the read route never answered.
var errConsoleReadSilent = errors.New("the A2A gateway did not answer the console read; it may be older than this console, or not running")

// consoleReadRefusal is an answer the route gave with a code instead of a
// result: the token was refused or unchecked, the conversation isn't the
// asker's, the ask was malformed, or the gateway couldn't read its records.
type consoleReadRefusal struct {
	Code    lib.ConsoleReadCode
	Message string
}

func (e *consoleReadRefusal) Error() string {
	if e.Message != "" {
		return fmt.Sprintf("the A2A gateway refused the console read (%s): %s", e.Code, e.Message)
	}
	return fmt.Sprintf("the A2A gateway refused the console read (%s)", e.Code)
}

// read sends one ask on the console read route, a2a.console.read.<op>, and
// returns the route's answer. The reply comes on a fresh
// a2a.console.reply.<32 hex> subject, the one namespace the route answers
// on and the web console's bus identity reads (lib.ValidConsoleReadReplySubject),
// never the client's default inbox. An answer with a code is a
// *consoleReadRefusal; no answer within timeout (consoleReadTimeout when
// zero) is errConsoleReadSilent, and a bus that is down, or a door with no
// connection at all, is errConsoleDoorDown.
func (d *consoleDoor) read(ctx context.Context, op string, ask lib.ConsoleReadAsk, timeout time.Duration) (lib.ConsoleReadAnswer, error) {
	var answer lib.ConsoleReadAnswer
	if d.nc == nil || !d.nc.IsConnected() {
		return answer, errConsoleDoorDown
	}
	if timeout <= 0 {
		timeout = consoleReadTimeout
	}
	token, err := randomHex(16)
	if err != nil {
		return answer, err
	}
	reply := lib.ConsoleTurnReplySubject(token)
	if !lib.ValidConsoleReadReplySubject(reply) {
		return answer, fmt.Errorf("console read: reply subject %q is not one the route answers on", reply)
	}
	body, err := json.Marshal(ask)
	if err != nil {
		return answer, err
	}
	sub, err := d.nc.SubscribeSync(reply)
	if err != nil {
		return answer, fmt.Errorf("console read: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	// The subscription reaches the server before the ask does, so the
	// answer has somewhere to land.
	if err := d.nc.FlushTimeout(consoleDoorFlushTimeout); err != nil {
		return answer, fmt.Errorf("console read: %w", err)
	}
	if err := d.nc.PublishMsg(&nats.Msg{Subject: lib.ConsoleReadPrefix + op, Reply: reply, Data: body}); err != nil {
		return answer, fmt.Errorf("console read: %w", err)
	}
	waitCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	m, err := sub.NextMsgWithContext(waitCtx)
	if err != nil {
		if ctx.Err() != nil {
			return answer, ctx.Err()
		}
		// Only a wait that ran out, or a bus with no route subscribed (the
		// server's no-responders status), is the gateway's silence; a closed
		// connection or a bad subscription is the door's own failure.
		if !errors.Is(err, context.DeadlineExceeded) && !errors.Is(err, nats.ErrNoResponders) {
			return answer, fmt.Errorf("console read: %w", err)
		}
		return answer, errConsoleReadSilent
	}
	// Decoded leniently on purpose: a newer gateway may add answer fields
	// (a paging cursor, #10223), which this console then ignores.
	if err := json.Unmarshal(m.Data, &answer); err != nil {
		return lib.ConsoleReadAnswer{}, fmt.Errorf("console read: malformed answer: %w", err)
	}
	if answer.Code != "" {
		return answer, &consoleReadRefusal{Code: answer.Code, Message: answer.Message}
	}
	return answer, nil
}

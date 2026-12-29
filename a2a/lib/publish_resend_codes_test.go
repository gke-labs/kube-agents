package lib

import (
	"context"
	"errors"
	"fmt"
	"testing"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// nats.go names no constant for the server's "duplicate message id is in
// process" error, so lib declares the number; this holds it to the
// server's own identifier at the version the module builds against.
func TestTheDuplicateInProcessCodeIsTheServers(t *testing.T) {
	t.Parallel()
	if got, want := uint16(jsErrCodeDuplicateInProcess), uint16(server.JSStreamDuplicateMessageConflict); got != want {
		t.Fatalf("jsErrCodeDuplicateInProcess = %d, the server's JSStreamDuplicateMessageConflict is %d", got, want)
	}
}

// Which publish errors are sent again, and by which rule. A full reconnect
// buffer is classified here and not driven through a publish: an attempt
// begins only on a connected connection, so the buffer refuses one only when
// the connection drops between that check and the write.
func TestWhichPublishErrorsAreSentAgain(t *testing.T) {
	t.Parallel()
	wrapped := func(err error) error { return fmt.Errorf("publish a2a.tasks.x.y.events: %w", err) }
	api := func(code jetstream.ErrorCode) error {
		return wrapped(fmt.Errorf("nats: %w", &jetstream.APIError{Code: 409, ErrorCode: code}))
	}
	cases := []struct {
		name                  string
		err                   error
		onConnection, unacked bool
		// unackedOptIn is unackedByTheStream under ResendOnNoResponders.
		unackedOptIn bool
	}{
		{"connection closed", wrapped(nats.ErrConnectionClosed), true, false, false},
		{"reconnect buffer full", wrapped(nats.ErrReconnectBufExceeded), true, false, false},
		{"duplicate in process", api(jsErrCodeDuplicateInProcess), false, true, true},
		{"no stream response", wrapped(jetstream.ErrNoStreamResponse), false, false, true},
		{"stream not found", api(jetstream.JSErrCodeStreamNotFound), false, false, false},
		{"message too large", api(jetstream.JSErrCodeStreamMessageExceedsMaximum), false, false, false},
		{"deadline", wrapped(context.DeadlineExceeded), false, false, false},
		{"anything else", wrapped(errors.New("refused")), false, false, false},
	}
	for _, tc := range cases {
		if got := failedOnTheConnection(tc.err); got != tc.onConnection {
			t.Errorf("%s: failedOnTheConnection = %v, want %v", tc.name, got, tc.onConnection)
		}
		if got := unackedByTheStream(tc.err, false); got != tc.unacked {
			t.Errorf("%s: unackedByTheStream = %v, want %v", tc.name, got, tc.unacked)
		}
		if got := unackedByTheStream(tc.err, true); got != tc.unackedOptIn {
			t.Errorf("%s: unackedByTheStream under ResendOnNoResponders = %v, want %v", tc.name, got, tc.unackedOptIn)
		}
	}
}

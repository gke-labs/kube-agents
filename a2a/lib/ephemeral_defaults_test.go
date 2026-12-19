package lib

import (
	"context"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// The production retry budget, pinned (#8660). The real-binary test of the
// #7104 shape (TestAnEphemeralCreateWithAPeerDownReturnsWithinItsWait) runs a
// larger budget of its own so that it can't flake, so it would stay green if
// these defaults were weakened. On nats-server 2.11.17, with one of three
// servers lost abruptly, these defaults already leave about 1 to 2 percent of
// creates failing inside a 10s caller deadline (measured on #7104). A change
// here changes that exposure for every caller that takes the defaults (the
// MCP server's task and directory reads among them): re-measure it, and
// change this test with the reason, in the same pull request.
func TestEphemeralCreateDefaultsArePinned(t *testing.T) {
	t.Parallel()
	if EphemeralCreateMaxAttempts != 3 {
		t.Errorf("EphemeralCreateMaxAttempts = %d, want 3", EphemeralCreateMaxAttempts)
	}
	if EphemeralCreateAttemptTimeout != 10*time.Second {
		t.Errorf("EphemeralCreateAttemptTimeout = %s, want 10s", EphemeralCreateAttemptTimeout)
	}
	if EphemeralCreateMinAttempt != time.Second {
		t.Errorf("EphemeralCreateMinAttempt = %s, want 1s", EphemeralCreateMinAttempt)
	}
}

// deadlineCreator records the deadline of the one attempt it is given, and
// fails it at once with a dropped connection, which CreateEphemeralConsumer
// returns without a retry.
type deadlineCreator struct {
	budget time.Duration
	capped bool
}

func (d *deadlineCreator) CreateConsumer(ctx context.Context, _ jetstream.ConsumerConfig) (jetstream.Consumer, error) {
	dl, ok := ctx.Deadline()
	d.capped = ok
	d.budget = time.Until(dl)
	return nil, nats.ErrConnectionClosed
}

// Zero options take the pinned defaults: a first attempt gets 10s when the
// caller's deadline leaves room, and an even share of the caller's deadline
// across three attempts when it doesn't.
func TestZeroOptionsTakeTheProductionBudget(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name     string
		deadline time.Duration // zero: no caller deadline
		lo, hi   time.Duration
	}{
		{"no caller deadline", 0, 9 * time.Second, 10 * time.Second},
		{"a deadline with room for three full attempts", 60 * time.Second, 9 * time.Second, 10 * time.Second},
		// The MCP server's task reads: 10s split three ways.
		{"a 10s deadline", 10 * time.Second, 3 * time.Second, 3400 * time.Millisecond},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			if tc.deadline > 0 {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, tc.deadline)
				defer cancel()
			}
			d := &deadlineCreator{}
			if _, _, err := CreateEphemeralConsumer(ctx, d, jetstream.ConsumerConfig{}, EphemeralCreateOptions{}); err == nil {
				t.Fatal("a dropped connection returned no error")
			}
			if !d.capped {
				t.Fatal("the attempt had no deadline")
			}
			if d.budget < tc.lo || d.budget > tc.hi {
				t.Fatalf("first attempt's budget = %s, want between %s and %s", d.budget.Round(time.Millisecond), tc.lo, tc.hi)
			}
		})
	}
}

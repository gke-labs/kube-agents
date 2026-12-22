package lib

import (
	"log/slog"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

const (
	resubscribeTestBackoff  = 5 * time.Second
	resubscribeWaitHold     = 50 * time.Millisecond
	resubscribeReachLimit   = 5 * time.Second
	resubscribeWakeLimit    = time.Second
	resubscribeCleanupLimit = 10 * time.Second
)

// assertResubscribeWakesOnClose runs fn with a fixed 5s resubscribe backoff,
// waits until fn enters that backoff and stays parked, calls c.Close, and
// asserts fn returns false well under 1s without retrying again.
//
// Callers must not call t.Parallel: assertResubscribeWakesOnClose mutates the
// package-level resubscribeBackoff hook and guards it with swapsPackageStateEnv.
func assertResubscribeWakesOnClose(t *testing.T, name string, c *Client, fn func() bool) {
	t.Helper()
	t.Setenv(swapsPackageStateEnv, "1")
	waiting := make(chan struct{}, 1)
	var attempts atomic.Int32
	was := resubscribeBackoff
	resubscribeBackoff = func(int) time.Duration {
		attempts.Add(1)
		select {
		case waiting <- struct{}{}:
		default:
		}
		return resubscribeTestBackoff
	}
	t.Cleanup(func() { resubscribeBackoff = was })

	done := make(chan struct{})
	var ok atomic.Bool
	go func() {
		defer close(done)
		ok.Store(fn())
	}()
	// Registered after the resubscribeBackoff restore so LIFO cleanup waits for
	// the goroutine to exit before restoring the package-level hook.
	t.Cleanup(func() {
		c.Close()
		select {
		case <-done:
		case <-time.After(resubscribeCleanupLimit):
		}
	})

	select {
	case <-waiting:
	case <-time.After(resubscribeReachLimit):
		t.Fatalf("%s did not reach resubscribe backoff within %v", name, resubscribeReachLimit)
	}
	// Confirm fn stays parked inside the backoff wait before Close runs.
	select {
	case <-done:
		t.Fatalf("%s returned early (%v) before Close", name, ok.Load())
	case <-time.After(resubscribeWaitHold):
	}

	start := time.Now()
	c.Close()
	select {
	case <-done:
	case <-time.After(resubscribeWakeLimit):
		t.Fatalf("%s stayed blocked for %v after Close (backoff %v)", name, time.Since(start), resubscribeTestBackoff)
	}
	elapsed := time.Since(start)
	if ok.Load() {
		t.Fatalf("%s returned true after Close, want false", name)
	}
	if got := attempts.Load(); got != 1 {
		t.Fatalf("%s requested backoff %d times, want 1", name, got)
	}
	if got := c.rebuilds.Load(); got != 0 {
		t.Fatalf("rebuilds = %d after Close, want 0", got)
	}
	t.Logf("%s returned false %v after Close", name, elapsed)
}

func TestResubscribeEndsOnClose(t *testing.T) {
	s := startServer(t)
	c, err := Connect(testCtx(t), clientURL(s), WithName("resubscribe-close"), WithLogger(slog.New(slog.DiscardHandler)))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	sub := &durableSub{
		c: c,
		cfg: SubscribeConfig{
			Stream:  "MISSING",
			Subject: TaskInSubject("chatops", "task-resub-close"),
			Durable: "resub-close",
			Session: "chatops",
		},
	}
	sub.bound.Store(true)
	nc, js := c.conn()
	assertResubscribeWakesOnClose(t, "resubscribe", c, func() bool {
		return c.resubscribe([]*durableSub{sub}, js, nc)
	})
}

func TestResubscribeCoreEndsOnClose(t *testing.T) {
	s := runJetStreamServer(t, -1, t.TempDir(), func(o *natsserver.Options) { o.JetStream = false })
	c, err := Connect(testCtx(t), clientURL(s), WithName("resubscribe-core-close"), WithLogger(slog.New(slog.DiscardHandler)))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	sub := &coreSub{c: c, subject: "bad subject", handler: func(*nats.Msg) {}}
	nc, _ := c.conn()
	assertResubscribeWakesOnClose(t, "resubscribeCore", c, func() bool {
		return c.resubscribeCore([]*coreSub{sub}, nc)
	})
}

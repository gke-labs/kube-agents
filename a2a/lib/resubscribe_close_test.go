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
	resubscribeTestBackoff  = time.Hour
	resubscribeWaitHold     = 50 * time.Millisecond
	resubscribeReachLimit   = 30 * time.Second
	resubscribeWakeLimit    = 30 * time.Second
	resubscribeCleanupLimit = 30 * time.Second

	rebuildCloseClientName = "rebuild-close"
	rebuildCloseStream     = "MISSING"
	rebuildCloseSession    = "chatops"
	rebuildCloseTaskID     = "task-rebuild-close"
	rebuildCloseDurable    = "rebuild-close"
)

// assertResubscribeWakesOnClose runs fn with a 1h resubscribe backoff, waits
// until fn enters that backoff and stays parked, calls c.Close, and asserts
// fn wakes and returns false well before the backoff expires without retrying
// again.
func assertResubscribeWakesOnClose(t *testing.T, name string, c *Client, fn func() bool) {
	t.Helper()
	waiting := make(chan struct{}, 1)
	var attempts atomic.Int32
	c.resubscribeBackoff = func(int) time.Duration {
		attempts.Add(1)
		select {
		case waiting <- struct{}{}:
		default:
		}
		return resubscribeTestBackoff
	}

	done := make(chan struct{})
	var ok atomic.Bool
	go func() {
		defer close(done)
		ok.Store(fn())
	}()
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
	t.Parallel()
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
	t.Parallel()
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

func TestRebuildSuppressesMidRebuildWarningOnClose(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	capture := &logCapture{}
	c, err := Connect(testCtx(t), clientURL(s), WithName(rebuildCloseClientName), WithLogger(slog.New(capture)))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	sub := &durableSub{
		c: c,
		cfg: SubscribeConfig{
			Stream:  rebuildCloseStream,
			Subject: TaskInSubject(rebuildCloseSession, rebuildCloseTaskID),
			Durable: rebuildCloseDurable,
			Session: rebuildCloseSession,
		},
	}
	sub.bound.Store(true)

	waiting := make(chan struct{}, 1)
	var attempts atomic.Int32
	c.resubscribeBackoff = func(int) time.Duration {
		attempts.Add(1)
		select {
		case waiting <- struct{}{}:
		default:
		}
		return resubscribeTestBackoff
	}

	c.mu.Lock()
	oldNC := c.nc
	c.nc = nil
	c.subs = append(c.subs, sub)
	c.mu.Unlock()
	oldNC.Close()

	done := make(chan struct{})
	go func() {
		defer close(done)
		c.rebuild()
	}()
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
		t.Fatalf("rebuild did not reach resubscribe backoff within %v", resubscribeReachLimit)
	}

	start := time.Now()
	c.Close()
	select {
	case <-done:
	case <-time.After(resubscribeWakeLimit):
		t.Fatalf("rebuild stayed blocked for %v after Close (backoff %v)", time.Since(start), resubscribeTestBackoff)
	}
	if !capture.contains("nats terminal close: rebuilding connection") {
		t.Fatalf("expected rebuild start warning in captured logs, got:\n%s", capture.String())
	}
	if capture.contains("mid-rebuild") || capture.contains("dialing again") {
		t.Fatalf("rebuild logged mid-rebuild warning on clean Close:\n%s", capture.String())
	}
	if got := attempts.Load(); got != 1 {
		t.Fatalf("rebuild requested backoff %d times, want 1", got)
	}
	if got := c.rebuilds.Load(); got != 0 {
		t.Fatalf("rebuilds = %d after Close, want 0", got)
	}
}

package lib

import (
	"errors"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

// #8752, the raw half: a nats.Conn a caller opens beside its Client redials
// on the same curve as the Client's rebuild. Its delays are today's until
// the bus has refused the credential for refusedBackoffAfter, then capped at
// refusedBackoffCap; any other failure, or a reconnect, ends the run.

// rawClock is a settable clock for a RawRedial.
type rawClock struct{ t time.Time }

func (c *rawClock) now() time.Time { return c.t }

func newTestRawRedial() (*RawRedial, *rawClock) {
	clk := &rawClock{t: time.Unix(1_000_000, 0)}
	r := NewRawRedial()
	r.now = clk.now
	return r, clk
}

// maxDelay is the largest of n delays at attempt 20, failing on any
// outside [0, limit).
func maxDelay(t *testing.T, r *RawRedial, n int, limit time.Duration) time.Duration {
	t.Helper()
	var hi time.Duration
	for i := 0; i < n; i++ {
		d := r.delay(20)
		if d < 0 || d >= limit {
			t.Fatalf("delay(20) = %v, outside [0, %v)", d, limit)
		}
		hi = max(hi, d)
	}
	return hi
}

func TestARawRefusalThatLastsBacksOffToTheLongerCap(t *testing.T) {
	t.Parallel()
	r, clk := newTestRawRedial()
	r.failed(nil, nats.ErrAuthorization)
	clk.t = clk.t.Add(refusedBackoffAfter)
	r.failed(nil, nats.ErrAuthorization)
	if hi := maxDelay(t, r, 2000, refusedBackoffCap); hi < backoffCap {
		t.Errorf("after %v refused, no delay of 2000 reached the usual %v cap (max %v); the longer cap is not in effect",
			refusedBackoffAfter, backoffCap, hi)
	}
}

func TestARawRefusalShorterThanTheThresholdKeepsTodaysDelay(t *testing.T) {
	t.Parallel()
	r, clk := newTestRawRedial()
	r.failed(nil, nats.ErrAuthorization)
	clk.t = clk.t.Add(refusedBackoffAfter - time.Millisecond)
	r.failed(nil, nats.ErrAuthorization)
	maxDelay(t, r, 2000, backoffCap)
}

// A failure that isn't a refusal ends the run, so a refusal after it is
// timed from its own first failure; and so does a reconnect.
func TestARawRefusalRunIsEndedByAnotherFailureOrAReconnect(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		name string
		end  func(*RawRedial)
	}{
		{"another failure", func(r *RawRedial) { r.failed(nil, errors.New("connection refused")) }},
		{"a reconnect", func(r *RawRedial) { r.Reconnected() }},
	} {
		t.Run(c.name, func(t *testing.T) {
			r, clk := newTestRawRedial()
			r.failed(nil, nats.ErrAuthorization)
			clk.t = clk.t.Add(time.Hour)
			c.end(r)
			r.failed(nil, nats.ErrAuthorization)
			maxDelay(t, r, 2000, backoffCap)
		})
	}
}

// With no failure seen, the delay is the library's ReconnectDelay curve.
func TestARawRedialWithNoFailureIsTodaysDelay(t *testing.T) {
	t.Parallel()
	r, _ := newTestRawRedial()
	for attempt := 1; attempt <= 30; attempt++ {
		ceil := min(backoffBase<<min(attempt-1, 29), backoffCap)
		for i := 0; i < 200; i++ {
			if d := r.delay(attempt); d < 0 || d >= ceil {
				t.Fatalf("delay(%d) = %v, outside [0, %v)", attempt, d, ceil)
			}
		}
	}
}

// End to end: a raw connection with RawRedial's options, refused by the
// server it reconnects to, reports each refusal to RawRedial and asks it
// for each delay, and a reconnect ends the run.
func TestARawConnectionFeedsItsRefusalsToTheRedial(t *testing.T) {
	// Serial: it frees a port and binds it again, and a parallel test could take the port between.
	const good = "the-token-the-pod-holds"
	port := freePort(t)
	start := func(token string) *natsserver.Server {
		s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true, Authorization: token})
		if err != nil {
			t.Fatalf("nats server: %v", err)
		}
		go s.Start()
		if !s.ReadyForConnections(5 * time.Second) {
			t.Fatal("nats server did not come up")
		}
		return s
	}
	srv := start(good)

	r := NewRawRedial()
	var mu sync.Mutex
	var delays int
	inner := r.delayFn
	r.delayFn = func(attempts int) time.Duration {
		mu.Lock()
		delays++
		mu.Unlock()
		inner(attempts)
		return 10 * time.Millisecond
	}
	reconnected := make(chan struct{}, 1)
	opts := append(r.Options(), nats.Token(good), nats.MaxReconnects(-1), nats.IgnoreAuthErrorAbort(),
		nats.ReconnectHandler(func(*nats.Conn) {
			r.Reconnected()
			select {
			case reconnected <- struct{}{}:
			default:
			}
		}))
	nc, err := nats.Connect(srv.ClientURL(), opts...)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	t.Cleanup(nc.Close)

	srv.Shutdown()
	other := start("a-token-the-pod-does-not-have")
	waitFor(t, 10*time.Second, "the refusals to reach RawRedial", func() bool {
		r.mu.Lock()
		defer r.mu.Unlock()
		return errors.Is(r.last, nats.ErrAuthorization) && r.refusedFor > 0
	})
	other.Shutdown()
	back := start(good)
	t.Cleanup(back.Shutdown)
	select {
	case <-reconnected:
	case <-time.After(10 * time.Second):
		t.Fatal("the connection never came back")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.refusedFor != 0 || r.last != nil {
		t.Errorf("after the reconnect: refused for %v, last %v; the run did not end", r.refusedFor, r.last)
	}
	mu.Lock()
	defer mu.Unlock()
	if delays == 0 {
		t.Error("the connection never asked RawRedial for a delay")
	}
}

// A held RawRedial keeps today's delay through a lasting refusal, and
// backs off again once every hold is released; a release twice counts once.
func TestAHeldRawRedialKeepsTodaysDelay(t *testing.T) {
	t.Parallel()
	r, clk := newTestRawRedial()
	r.failed(nil, nats.ErrAuthorization)
	clk.t = clk.t.Add(time.Hour)
	r.failed(nil, nats.ErrAuthorization)
	first, second := r.Hold(), r.Hold()
	maxDelay(t, r, 2000, backoffCap)
	first()
	first()
	if r.Held() != 1 {
		t.Fatalf("after one release, twice: %d holds, want 1", r.Held())
	}
	maxDelay(t, r, 2000, backoffCap)
	second()
	if hi := maxDelay(t, r, 2000, refusedBackoffCap); hi < backoffCap {
		t.Errorf("with every hold released, no delay of 2000 reached %v (max %v)", backoffCap, hi)
	}
	var none *RawRedial
	none.Hold()()
}

// The connection waits the delay RawRedial gives: with a one-second delay,
// a server back at once is reconnected to no sooner than that.
func TestARawConnectionWaitsTheDelayTheRedialGives(t *testing.T) {
	// Serial: it frees a port and binds it again, and a parallel test could take the port between.
	port := freePort(t)
	start := func() *natsserver.Server {
		s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true})
		if err != nil {
			t.Fatalf("nats server: %v", err)
		}
		go s.Start()
		if !s.ReadyForConnections(5 * time.Second) {
			t.Fatal("nats server did not come up")
		}
		return s
	}
	srv := start()
	const wait = time.Second
	r := NewRawRedial()
	r.delayFn = func(int) time.Duration { return wait }
	var mu sync.Mutex
	var lost, back time.Time
	reconnected := make(chan struct{}, 1)
	opts := append(r.Options(), nats.MaxReconnects(-1),
		nats.DisconnectErrHandler(func(*nats.Conn, error) { mu.Lock(); lost = time.Now(); mu.Unlock() }),
		nats.ReconnectHandler(func(*nats.Conn) {
			mu.Lock()
			back = time.Now()
			mu.Unlock()
			select {
			case reconnected <- struct{}{}:
			default:
			}
		}))
	nc, err := nats.Connect(srv.ClientURL(), opts...)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	t.Cleanup(nc.Close)
	srv.Shutdown()
	again := start()
	t.Cleanup(again.Shutdown)
	select {
	case <-reconnected:
	case <-time.After(10 * time.Second):
		t.Fatal("the connection never came back")
	}
	mu.Lock()
	defer mu.Unlock()
	if gap := back.Sub(lost); gap < wait-100*time.Millisecond {
		t.Errorf("reconnected %v after the loss, with the server back at once; want no sooner than the redial's %v", gap, wait)
	}
}

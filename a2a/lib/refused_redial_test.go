package lib

import (
	"errors"
	"fmt"
	"net"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

// #8752: once the bus has refused a connection's credential for
// refusedBackoffAfter (25s), the rebuild's redials back off to a 30-second
// cap instead of 5, so a refused pod sends the auth callout fewer requests.
// Before that the delay is today's, so a short refusal recovers as fast as
// before.

// asDialed wraps err the way dial does.
func asDialed(err error) error { return fmt.Errorf("nats connect: %w", err) }

// overShortCap counts, of n refused redial delays at attempt 20, those at or
// over the usual cap, failing on any outside [0, limit).
func overShortCap(t *testing.T, n int, refusedFor, limit time.Duration) int {
	t.Helper()
	refused := asDialed(nats.ErrAuthorization)
	over := 0
	for i := 0; i < n; i++ {
		d := redialDelay(20, refused, refusedFor)
		if d < 0 || d >= limit {
			t.Fatalf("redialDelay(20, refused, %v) = %v, outside [0, %v)", refusedFor, d, limit)
		}
		if d >= backoffCap {
			over++
		}
	}
	return over
}

func TestARefusalThatLastsBacksOffToTheLongerCap(t *testing.T) {
	t.Parallel()
	if refusedBackoffCap != 30*time.Second {
		t.Fatalf("refusedBackoffCap = %v; #8752 and NR-6 give 30s", refusedBackoffCap)
	}
	for _, refusedFor := range []time.Duration{refusedBackoffAfter, refusedBackoffAfter + time.Second, time.Hour} {
		// Uniform over [0, 30s): P(a sample under 5s) = 1/6, so 256
		// samples all under it would be (1/6)^256.
		if overShortCap(t, 256, refusedFor, refusedBackoffCap) == 0 {
			t.Errorf("refused for %v: 256 redial delays at attempt 20 all stayed under %v; the refused cap is %v", refusedFor, backoffCap, refusedBackoffCap)
		}
	}
	for i := 0; i < 32; i++ {
		if d := redialDelay(200, asDialed(nats.ErrAuthorization), time.Hour); d < 0 || d >= refusedBackoffCap {
			t.Fatalf("redialDelay(200, refused, 1h) = %v, outside [0, %v)", d, refusedBackoffCap)
		}
	}
}

func TestARefusalShorterThanTheThresholdKeepsTodaysDelay(t *testing.T) {
	t.Parallel()
	if refusedBackoffAfter != 25*time.Second {
		t.Fatalf("refusedBackoffAfter = %v; the boundary cases below are for 25s", refusedBackoffAfter)
	}
	for _, refusedFor := range []time.Duration{0, time.Second, 24 * time.Second, refusedBackoffAfter - time.Millisecond} {
		overShortCap(t, 256, refusedFor, backoffCap)
	}
}

func TestAnyOtherRedialFailureKeepsTheShorterCap(t *testing.T) {
	t.Parallel()
	for _, err := range []error{
		asDialed(nats.ErrNoServers),
		asDialed(&net.OpError{Op: "dial", Net: "tcp", Err: errors.New("connection refused")}),
		asDialed(nats.ErrTimeout),
		asDialed(nats.ErrAuthExpired),
		errors.New("jetstream: something else"),
		nil,
	} {
		for i := 0; i < 256; i++ {
			if d := redialDelay(20, err, time.Hour); d < 0 || d >= backoffCap {
				t.Fatalf("redialDelay(20, %v, 1h) = %v, outside [0, %v)", err, d, backoffCap)
			}
		}
	}
}

func TestTheLongerCapLeavesTheEarlyRedialCurveAsItWas(t *testing.T) {
	t.Parallel()
	refused := asDialed(nats.ErrAuthorization)
	for attempt := 1; backoffBase<<(attempt-1) < backoffCap; attempt++ {
		ceil := backoffBase << (attempt - 1)
		for i := 0; i < 128; i++ {
			if d := redialDelay(attempt, refused, time.Hour); d < 0 || d >= ceil {
				t.Fatalf("redialDelay(%d, refused, 1h) = %v, outside today's [0, %v)", attempt, d, ceil)
			}
		}
	}
}

func TestARefusalIsTimedOnlyWhileItLastsUnbroken(t *testing.T) {
	t.Parallel()
	refused := asDialed(nats.ErrAuthorization)
	t0 := time.Now()
	var r refusalTimer
	for i, step := range []struct {
		at   time.Duration
		err  error
		want time.Duration
	}{
		{0, refused, 0},
		{10 * time.Second, refused, 10 * time.Second},
		{20 * time.Second, asDialed(nats.ErrNoServers), 0},
		{140 * time.Second, refused, 0},
		{150 * time.Second, refused, 10 * time.Second},
	} {
		if got := r.observe(step.err, t0.Add(step.at)); got != step.want {
			t.Errorf("step %d (%v, %v): refused for %v, want %v", i, step.at, step.err, got, step.want)
		}
	}
	r.reset()
	if got := r.observe(refused, t0.Add(160*time.Second)); got != 0 {
		t.Errorf("first refusal after a connect: refused for %v, want 0", got)
	}
}

// closeAndAwaitRebuild closes c and waits for any rebuild to return, so the
// rebuild has stopped reading rebuildRedialDelay before a cleanup restores it.
func closeAndAwaitRebuild(t *testing.T, c *Client) {
	t.Helper()
	c.Close()
	deadline := time.Now().Add(2 * time.Second)
	for !c.rebuildMu.TryLock() {
		if time.Now().After(deadline) {
			t.Fatal("the rebuild was still running 2s after Close, waiting out its redial delay")
		}
		time.Sleep(10 * time.Millisecond)
	}
	c.rebuildMu.Unlock()
}

// redial is one call the rebuild made to its delay.
type redial struct {
	attempt    int
	refused    bool
	refusedFor time.Duration
}

// recordRedials replaces the rebuild's delay with a short fixed one and
// records each call, for the test that runs.
func recordRedials(t *testing.T) (snapshot func() []redial, reset func()) {
	t.Helper()
	t.Setenv(swapsPackageStateEnv, "1")
	var mu sync.Mutex
	var got []redial
	was := rebuildRedialDelay
	rebuildRedialDelay = func(attempt int, err error, refusedFor time.Duration) time.Duration {
		mu.Lock()
		got = append(got, redial{attempt, errors.Is(err, nats.ErrAuthorization), refusedFor})
		mu.Unlock()
		return 20 * time.Millisecond
	}
	t.Cleanup(func() { rebuildRedialDelay = was })
	snapshot = func() []redial {
		mu.Lock()
		defer mu.Unlock()
		return append([]redial(nil), got...)
	}
	reset = func() {
		mu.Lock()
		got = nil
		mu.Unlock()
	}
	return snapshot, reset
}

func authServerOpts(password string) *natsserver.Options {
	return &natsserver.Options{Host: "127.0.0.1", Port: -1, NoSigs: true, Users: []*natsserver.User{{Username: "pod", Password: password}}}
}

// A real server's refusal reaches the rebuild as nats.ErrAuthorization, and
// the attempt count and the refusal's timing start again on every rebuild,
// so a connect that completes one resets both.
func TestARebuildRefusedByTheServerCountsFromOneAfterEachConnect(t *testing.T) {
	snapshot, reset := recordRedials(t)
	opts := authServerOpts("right")
	s, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatal("server not ready")
	}
	t.Cleanup(s.Shutdown)
	url := fmt.Sprintf("nats://pod:right@%s", s.Addr().String())
	c, err := Connect(testCtx(t), url, WithName("refused-redial"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	t.Cleanup(func() { closeAndAwaitRebuild(t, c) })

	reload := func(password string) {
		t.Helper()
		o := authServerOpts(password)
		o.Port = serverPort(s)
		if err := s.ReloadOptions(o); err != nil {
			t.Fatalf("reload: %v", err)
		}
	}
	awaitRedials := func(n int) []redial {
		t.Helper()
		deadline := time.Now().Add(15 * time.Second)
		for time.Now().Before(deadline) {
			if got := snapshot(); len(got) >= n {
				return got
			}
			time.Sleep(10 * time.Millisecond)
		}
		t.Fatalf("the rebuild redialed %d times within 15s, want at least %d", len(snapshot()), n)
		return nil
	}
	checkRun := func(got []redial) {
		t.Helper()
		for i, r := range got {
			if !r.refused {
				t.Errorf("redial %d: the server's refusal did not reach the delay as nats.ErrAuthorization", i+1)
			}
			if r.attempt != i+1 {
				t.Errorf("redial %d counted as attempt %d, want %d (all: %v)", i+1, r.attempt, i+1, got)
			}
			if i > 0 && r.refusedFor < got[i-1].refusedFor {
				t.Errorf("redial %d: refused for %v, less than the redial before (all: %v)", i+1, r.refusedFor, got)
			}
		}
		// Timed from this rebuild's first refused dial: its first redial
		// is at zero, not carried over from an earlier refusal, and the
		// time grows over the run, so the rebuild hands the timer its
		// refusals.
		if len(got) > 0 && got[0].refusedFor != 0 {
			t.Errorf("first redial of a rebuild: refused for %v, want 0 (all: %v)", got[0].refusedFor, got)
		}
		if len(got) > 1 && got[len(got)-1].refusedFor <= 0 {
			t.Errorf("last redial of a refused run: refused for %v, want more than 0 (all: %v)", got[len(got)-1].refusedFor, got)
		}
	}

	reload("changed")
	checkRun(awaitRedials(3))

	before := c.rebuilds.Load()
	reload("right")
	deadline := time.Now().Add(15 * time.Second)
	for c.rebuilds.Load() == before {
		if time.Now().After(deadline) {
			t.Fatal("the rebuild did not complete once the server admitted the credential again")
		}
		time.Sleep(10 * time.Millisecond)
	}

	reset()
	reload("changed")
	checkRun(awaitRedials(2))
}

// A rebuild waiting out a long redial delay ends soon after Close, rather
// than outliving its client by up to the refused cap.
func TestARebuildWaitingBetweenRefusedDialsEndsOnClose(t *testing.T) {
	t.Setenv(swapsPackageStateEnv, "1")
	waiting := make(chan struct{}, 1)
	was := rebuildRedialDelay
	rebuildRedialDelay = func(int, error, time.Duration) time.Duration {
		select {
		case waiting <- struct{}{}:
		default:
		}
		return time.Hour
	}
	t.Cleanup(func() { rebuildRedialDelay = was })
	s, err := natsserver.NewServer(authServerOpts("right"))
	if err != nil {
		t.Fatalf("server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatal("server not ready")
	}
	t.Cleanup(s.Shutdown)
	c, err := Connect(testCtx(t), fmt.Sprintf("nats://pod:right@%s", s.Addr().String()), WithName("refused-close"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	o := authServerOpts("changed")
	o.Port = serverPort(s)
	if err := s.ReloadOptions(o); err != nil {
		t.Fatalf("reload: %v", err)
	}
	select {
	case <-waiting:
	case <-time.After(15 * time.Second):
		t.Fatal("the rebuild never reached a redial delay")
	}
	closeAndAwaitRebuild(t, c)
}

// A dial that connects ends the run of refusals even when its connection
// dies before the rebuild completes: the next refusal is timed from zero,
// while the attempt count carries on across the rebuild.
func TestARefusalAfterAConnectionThatDiedMidRebuildIsTimedFromZero(t *testing.T) {
	t.Setenv(swapsPackageStateEnv, "1")
	snapshot, _ := recordRedials(t)
	s, err := natsserver.NewServer(authServerOpts("right"))
	if err != nil {
		t.Fatalf("server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatal("server not ready")
	}
	t.Cleanup(s.Shutdown)
	reload := func(password string) {
		t.Helper()
		o := authServerOpts(password)
		o.Port = serverPort(s)
		if err := s.ReloadOptions(o); err != nil {
			t.Errorf("reload: %v", err)
		}
	}
	c, err := Connect(testCtx(t), fmt.Sprintf("nats://pod:right@%s", s.Addr().String()), WithName("refused-midrebuild"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	t.Cleanup(func() { closeAndAwaitRebuild(t, c) })

	// The first dial the rebuild gets through is refused again before it
	// re-subscribes, and its connection closes.
	var once sync.Once
	died := make(chan int, 1)
	afterRebuildDial = func(nc *nats.Conn) {
		once.Do(func() {
			reload("changed")
			deadline := time.Now().Add(10 * time.Second)
			for !nc.IsClosed() && time.Now().Before(deadline) {
				time.Sleep(10 * time.Millisecond)
			}
			died <- len(snapshot())
		})
	}
	t.Cleanup(func() { afterRebuildDial = nil })

	reload("changed")
	deadline := time.Now().Add(15 * time.Second)
	for len(snapshot()) < 3 {
		if time.Now().After(deadline) {
			t.Fatalf("the rebuild redialed %d times within 15s, want 3", len(snapshot()))
		}
		time.Sleep(10 * time.Millisecond)
	}
	reload("right")
	var before int
	select {
	case before = <-died:
	case <-time.After(15 * time.Second):
		t.Fatal("the rebuild never connected once the server admitted the credential again")
	}
	deadline = time.Now().Add(15 * time.Second)
	for len(snapshot()) <= before {
		if time.Now().After(deadline) {
			t.Fatal("the rebuild did not redial after its new connection died")
		}
		time.Sleep(10 * time.Millisecond)
	}
	got := snapshot()
	first, after := got[before-1], got[before]
	if first.refusedFor <= 0 {
		t.Errorf("last redial before the connect: refused for %v, want more than 0 (all: %v)", first.refusedFor, got)
	}
	if !after.refused || after.refusedFor != 0 {
		t.Errorf("first redial after the connection died: refused=%v for %v, want a refusal timed from 0 (all: %v)", after.refused, after.refusedFor, got)
	}
	if after.attempt != first.attempt+1 {
		t.Errorf("first redial after the connection died counted as attempt %d, want %d: the count spans the rebuild (all: %v)", after.attempt, first.attempt+1, got)
	}
}

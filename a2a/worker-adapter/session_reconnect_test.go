package workeradapter

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// restartableBus is startServer's bus on a fixed port and store, so a test
// can take it down for as long as it likes and bring it back with its
// streams, its buckets and the verifier's subscription, the way a bus
// restart or a network outage looks to a pod.
type restartableBus struct {
	t    *testing.T
	opts server.Options
	s    *server.Server
	url  string
	// releaseHold closes the port-holding listener and waits for its accept
	// goroutine to exit so the port is free before start binds it (see stop).
	releaseHold func()
}

// freePort is a client port the system says is free, rather than one from
// testPort, whose range every test process of this package counts up from
// alike.
func freePort(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

func startRestartableBus(t *testing.T) *restartableBus {
	t.Helper()
	b := &restartableBus{t: t, opts: server.Options{
		Host:      "127.0.0.1",
		Port:      freePort(t),
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	}}
	b.url = fmt.Sprintf("nats://127.0.0.1:%d", b.opts.Port)
	b.start()
	provisionBus(t, b.url, true)
	return b
}

func (b *restartableBus) start() {
	b.t.Helper()
	if b.releaseHold != nil {
		b.releaseHold()
		b.releaseHold = nil
	}
	o := b.opts
	s, err := server.NewServer(&o)
	if err != nil {
		b.t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		b.t.Fatal("nats server not ready")
	}
	b.t.Cleanup(s.Shutdown)
	b.s = s
}

// stop shuts the server down and holds its port until start: a listener that
// closes every connection as it accepts it, which a client sees as a bus that
// isn't there, the way it sees a refused dial. Leaving the port unbound for
// the outage would let another test process take it.
func (b *restartableBus) stop() {
	b.t.Helper()
	b.s.Shutdown()
	b.s.WaitForShutdown()
	l, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", b.opts.Port))
	if err != nil {
		b.t.Fatalf("hold port %d while the bus is down: %v", b.opts.Port, err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			_ = c.Close()
		}
	}()
	var once sync.Once
	release := func() {
		once.Do(func() {
			_ = l.Close()
			<-done
		})
	}
	b.releaseHold = release
	b.t.Cleanup(release)
}

// fastRawReconnects makes the raw connection retry every few milliseconds,
// so nats.go's default budget of sixty attempts is spent in well under a
// second. It replaces the raw connection's reconnect delay (lib.RawRedial), a
// custom delay, which nats.go uses in place of ReconnectWait.
func fastRawReconnects(t *testing.T) {
	t.Helper()
	rawConnTestOptions = []nats.Option{nats.CustomReconnectDelay(func(int) time.Duration { return 5 * time.Millisecond })}
	t.Cleanup(func() { rawConnTestOptions = nil })
}

// scaleWatcher sets the watcher's recovery budget for one test.
func scaleWatcher(t *testing.T, attempts int, backoff time.Duration) {
	t.Helper()
	oldAttempts, oldBackoff := watchRecreateAttempts, watchRecreateBackoff
	watchRecreateAttempts, watchRecreateBackoff = attempts, backoff
	t.Cleanup(func() { watchRecreateAttempts, watchRecreateBackoff = oldAttempts, oldBackoff })
}

// outlastsDefaultReconnects is how long the tests keep the bus down under
// fastRawReconnects: many times what sixty attempts take there.
const outlastsDefaultReconnects = 2 * time.Second

// waitStatus waits for nc to reach want, failing the test after within.
func waitStatus(t *testing.T, nc *nats.Conn, want nats.Status, within time.Duration) {
	t.Helper()
	deadline := time.Now().Add(within)
	for nc.Status() != want {
		if time.Now().After(deadline) {
			t.Fatalf("raw connection is %s after %s, want %s", nc.Status(), within, want)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// A pod's raw connection carries its task watcher, so it has to ride out a
// bus outage as long as the pod's library connection does (#7090). A
// session pod's kept nats.go's default of sixty attempts, about two minutes,
// until #8721 gave every pod's unlimited reconnects; a profile executor's
// always had them. This keeps both.
func TestEveryPodsRawConnectionOutlivesNATSDefaultReconnects(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  func(url string) Config
	}{
		{"session pod", func(url string) Config { return adapterConfig(url, "task-raw", "sess-raw", nil) }},
		{"profile executor", func(url string) Config {
			return Config{NATSURL: url, Profile: "p", PodName: "p-1", ProfileExecutor: true}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastRawReconnects(t)
			b := startRestartableBus(t)
			cfg := tc.cfg(b.url)
			cfg.applyDefaults()
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			conns, closeBus, err := dialBus(ctx, cfg)
			if err != nil {
				t.Fatalf("dialBus: %v", err)
			}
			defer closeBus()

			b.stop()
			deadline := time.Now().Add(outlastsDefaultReconnects)
			for time.Now().Before(deadline) && !conns.nc.IsClosed() {
				time.Sleep(10 * time.Millisecond)
			}
			if conns.nc.IsClosed() {
				t.Fatalf("the raw connection closed during the outage (its reconnect budget is %d attempts)", conns.nc.Opts.MaxReconnect)
			}
			b.start()
			waitStatus(t, conns.nc, nats.CONNECTED, 10*time.Second)
		})
	}
}

// An idle reused session pod waits out a bus outage longer than its task
// watcher's recovery budget and takes the conversation's next task once the
// bus is back. The budget is for a bus that answers and refuses; a failure
// while the bus can't be reached at all spends none of it (#7090). The test
// scales the budget down to one attempt, so before this any failure during
// the outage ended the pod.
func TestAnIdleSessionPodTakesTheNextTaskAfterAnOutageLongerThanItsWatcherBudget(t *testing.T) {
	fastRawReconnects(t)
	scaleWatcher(t, 1, 10*time.Millisecond)
	b := startRestartableBus(t)
	c := testClient(t, b.url)
	const session = "chat-otter-r7t8"
	dir := t.TempDir()
	submit(t, c, session, "task-o-1", "first")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var logs lockedLog
	cfg := reuseConfig(b.url, "task-o-1", session, recordingStub(t, dir, ""))
	cfg.Logger = slog.New(slog.NewTextHandler(&logs, nil))
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-o-1", lib.StateCompleted)
	waitWatcherConsumer(t, b.url, session)

	b.stop()
	select {
	case out := <-done:
		t.Fatalf("the pod ended during the outage: %v\n%s", out.err, logs.String())
	case <-time.After(outlastsDefaultReconnects):
	}
	b.start()

	submit(t, c, session, "task-o-2", "second")
	waitState(t, c, session, "task-o-2", lib.StateCompleted)
	if got := resumedSession(t, dir, 2); got == "" {
		t.Fatalf("the second turn did not resume the first turn's harness session:\n%s", logs.String())
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
	if !strings.Contains(logs.String(), "the bus connection dropped") {
		t.Errorf("no log line for the raw connection's drop:\n%s", logs.String())
	}
	if !strings.Contains(logs.String(), "the bus connection is back") {
		t.Errorf("no log line for the raw connection's return:\n%s", logs.String())
	}
}

// waitWatcherConsumer waits for a reused pod's task watcher to have its
// consumer, so that an outage starts with the watcher reading.
func waitWatcherConsumer(t *testing.T, url, session string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	name := lib.SessionConsumerName(session, lib.SessionConsumerOrigin)
	deadline := time.Now().Add(waitDeadline)
	for {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		_, err := js.Consumer(ctx, lib.TasksStream, name)
		cancel()
		if err == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the watcher's consumer %s never appeared: %v", name, err)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// A raw connection that nats.go has closed for good never comes back, so the
// watcher ends at once, naming it, rather than spending its budget on a
// connection that can't recover. The pod then exits as it does when the
// budget runs out.
func TestTheWatcherEndsAtOnceWhenItsConnectionIsClosed(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	nc.Close()
	w := &taskWatcher{
		js: js, nc: nc, log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		stem: "chat-heron-c1d2", addr: "chat-heron-c1d2", handled: map[string]bool{},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	start := time.Now()
	_, _, err = w.nextTask(ctx)
	if !errors.Is(err, errBusClosed) {
		t.Fatalf("nextTask on a closed connection = %v, want errBusClosed", err)
	}
	if took := time.Since(start); took > 2*time.Second {
		t.Fatalf("nextTask took %s to see a closed connection", took)
	}
}

// startAuthBus starts a plain server on port that admits only user with
// password, and stops it when t ends.
func startAuthBus(t *testing.T, port int, user, password string) *server.Server {
	t.Helper()
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true,
		Users: []*server.User{{Username: user, Password: password}},
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	return s
}

// A bus that comes back refusing the pod for a while, as one does when it
// restarts ahead of the auth callout that admits its clients, doesn't close
// the raw connection: nats.go's default closes it on the second identical
// authentication error, which ended the pod in the middle of an ordinary bus
// restart. The library connection rebuilds itself after such a close; the
// raw connection now keeps trying instead.
func TestTheRawConnectionOutlastsABusThatRefusesItForAWhile(t *testing.T) {
	fastRawReconnects(t)
	port := freePort(t)
	s := startAuthBus(t, port, "pod", "right")
	cfg := adapterConfig(fmt.Sprintf("nats://127.0.0.1:%d", port), "task-auth", "sess-auth", nil)
	cfg.NATSUser, cfg.NATSPassword = "pod", "right"
	cfg.applyDefaults()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	conns, closeBus, err := dialBus(ctx, cfg)
	if err != nil {
		t.Fatalf("dialBus: %v", err)
	}
	defer closeBus()

	s.Shutdown()
	s.WaitForShutdown()
	s = startAuthBus(t, port, "pod", "not-yet")
	deadline := time.Now().Add(outlastsDefaultReconnects)
	for time.Now().Before(deadline) && !conns.nc.IsClosed() {
		time.Sleep(10 * time.Millisecond)
	}
	if conns.nc.IsClosed() {
		t.Fatalf("the raw connection closed while the bus refused it: %v", conns.nc.LastError())
	}
	s.Shutdown()
	s.WaitForShutdown()
	startAuthBus(t, port, "pod", "right")
	waitStatus(t, conns.nc, nats.CONNECTED, 10*time.Second)
}

// While the bus refuses the raw connection, its refusals reach the
// connection's reconnect delay (lib.RawRedial), which backs off to a longer
// cap once they have lasted (#8752), the connection waits the delays it
// gives, and the reconnect ends the run. It runs on the real delay, whose
// first attempts are a fraction of a second apart.
func TestTheRawConnectionsRefusalsReachItsReconnectDelay(t *testing.T) {
	var redial *lib.RawRedial
	old := newRawRedial
	newRawRedial = func() *lib.RawRedial { redial = old(); return redial }
	t.Cleanup(func() { newRawRedial = old })

	port := freePort(t)
	s := startAuthBus(t, port, "pod", "right")
	cfg := adapterConfig(fmt.Sprintf("nats://127.0.0.1:%d", port), "task-auth-delay", "sess-auth-delay", nil)
	cfg.NATSUser, cfg.NATSPassword = "pod", "right"
	cfg.applyDefaults()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	conns, closeBus, err := dialBus(ctx, cfg)
	if err != nil {
		t.Fatalf("dialBus: %v", err)
	}
	defer closeBus()
	if redial == nil {
		t.Fatal("the raw connection made no lib.RawRedial")
	}

	s.Shutdown()
	s.WaitForShutdown()
	s = startAuthBus(t, port, "pod", "not-yet")
	deadline := time.Now().Add(10 * time.Second)
	for redial.RefusedFor() == 0 {
		if time.Now().After(deadline) {
			t.Fatal("the bus refused the raw connection and its reconnect delay never heard")
		}
		time.Sleep(10 * time.Millisecond)
	}
	s.Shutdown()
	s.WaitForShutdown()
	startAuthBus(t, port, "pod", "right")
	waitStatus(t, conns.nc, nats.CONNECTED, 10*time.Second)
	deadline = time.Now().Add(5 * time.Second)
	for redial.LastFailure() != nil || redial.RefusedFor() != 0 {
		if time.Now().After(deadline) {
			t.Fatalf("after the reconnect: last failure %v, refused for %v; the run did not end",
				redial.LastFailure(), redial.RefusedFor())
		}
		time.Sleep(10 * time.Millisecond)
	}
	if redial.Delays() == 0 {
		t.Error("the raw connection reconnected without asking its RawRedial for a delay")
	}
}

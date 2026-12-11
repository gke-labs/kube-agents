package workeradapter

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// workerConnNamePrefix is the start of the name dialBusWith gives both
// connections of a pair. The test bus asks its check about a connect with
// such a name only; the tests' own clients have other names, or none.
const workerConnNamePrefix = "worker-adapter-"

// busConnect is one CONNECT of a worker connection, as the test bus saw it.
type busConnect struct {
	// key is the nkey field, "" when the connect presents none.
	key string
	// signed says whether the sig field is the server's nonce signed with key.
	signed bool
	// token says whether the connect carries a bus token.
	token bool
	// task says whether the connect carries a task credential, which only the
	// connections of a task pair do.
	task bool
	// admitted is the test's answer.
	admitted bool
}

// connectCheck is the test bus's authentication: it records each worker
// connect and asks admit whether the bus admits it. It stands where the auth
// callout stands in a deployment.
type connectCheck struct {
	mu    sync.Mutex
	admit func(busConnect) bool
	seen  []busConnect
}

func (k *connectCheck) Check(c server.ClientAuthentication) bool {
	o := c.GetOpts()
	if !strings.HasPrefix(o.Name, workerConnNamePrefix) {
		return true
	}
	rec := busConnect{key: o.Nkey, token: o.Token != "", task: o.Password != ""}
	if o.Nkey != "" {
		if sig, err := base64.RawURLEncoding.DecodeString(o.Sig); err == nil {
			if kp, err := nkeys.FromPublicKey(o.Nkey); err == nil {
				rec.signed = kp.Verify(c.GetNonce(), sig) == nil
			}
		}
	}
	k.mu.Lock()
	defer k.mu.Unlock()
	rec.admitted = k.admit(rec)
	k.seen = append(k.seen, rec)
	return rec.admitted
}

func (k *connectCheck) connects() []busConnect {
	k.mu.Lock()
	defer k.mu.Unlock()
	return append([]busConnect(nil), k.seen...)
}

// startCheckedBus is a restartable bus, provisioned as startServer's, that
// sends a nonce to each client and admits a worker connection only when
// check does.
func startCheckedBus(t *testing.T, check *connectCheck) *restartableBus {
	t.Helper()
	b := &restartableBus{t: t, opts: server.Options{
		Host:                       "127.0.0.1",
		Port:                       freePort(t),
		JetStream:                  true,
		StoreDir:                   t.TempDir(),
		NoLog:                      true,
		NoSigs:                     true,
		AlwaysEnableNonce:          true,
		CustomClientAuthentication: check,
	}}
	b.url = fmt.Sprintf("nats://127.0.0.1:%d", b.opts.Port)
	b.start()
	provisionBus(t, b.url, true)
	return b
}

func newBusKey(t *testing.T) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatal(err)
	}
	public, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	return kp, public
}

// scaleBusRefusalBound sets busRefusalBound for one test.
func scaleBusRefusalBound(t *testing.T, bound time.Duration) {
	t.Helper()
	old := busRefusalBound
	busRefusalBound = bound
	t.Cleanup(func() { busRefusalBound = old })
}

func quietLogger() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// runKeyWorker runs a profile worker until ctx ends or it ends itself, and
// returns where its result arrives and its readiness address, once /readyz
// says it is listening. A worker that ends before that fails the test with
// the worker's error. Each ask of /readyz has its own bound: until the worker
// serves the listener, which is after its first connect, an ask gets no
// answer.
func runKeyWorker(t *testing.T, ctx context.Context, cfg Config) (<-chan error, string) {
	t.Helper()
	ln, addr := readyListener(t)
	done := make(chan error, 1)
	go func() {
		done <- RunProfileWorker(ctx, cfg, ProfileWorkerConfig{Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second})
	}()
	client := &http.Client{Timeout: time.Second}
	deadline := time.Now().Add(waitDeadline)
	for time.Now().Before(deadline) {
		select {
		case err := <-done:
			t.Fatalf("the worker ended before it was ready: %v", err)
		default:
		}
		if resp, err := client.Get("http://" + addr + "/readyz"); err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return done, addr
			}
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatal("the worker never became ready")
	return done, addr
}

// A profile worker with a key presents it on each of its four connections:
// the library client and the raw connection of the pod's pair, and of the
// task's pair. The bus here admits a worker connection only with the worker's
// key and the nonce signed with it, so a connection without them would not
// open, and the task would not run.
func TestAProfileWorkerWithAKeyPresentsItOnEachOfItsConnections(t *testing.T) {
	kp, public := newBusKey(t)
	check := &connectCheck{admit: func(c busConnect) bool { return c.key == public && c.signed }}
	bus := startCheckedBus(t, check)
	d := newFakeDispatcher(t, bus.url)
	harness := stub(t, `
echo '{"type":"init","session":"pw-key","model":"m"}'
read first || exit 1
echo '{"type":"result","text":"ran"}'
`)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, harness)
	cfg.BusKey = kp
	runKeyWorker(t, ctx, cfg)

	const task = "task-pw-key"
	d.offerAccepted(task, profileSubmission(t, task, "anything", nil), 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	if _, final := drainLeases(d, task, 20*time.Second); !final {
		t.Fatal("no final renewal: the task did not run to its end")
	}
	waitState(t, testClient(t, bus.url), pwProfile, task, lib.StateCompleted)

	var pod, taskPair int
	for i, c := range check.connects() {
		if c.key != public || !c.signed || !c.token || !c.admitted {
			t.Errorf("connect %d = %+v, want the worker's key, the nonce signed with it, and the bus token", i, c)
		}
		if c.task {
			taskPair++
		} else {
			pod++
		}
	}
	if pod < 2 || taskPair < 2 {
		t.Errorf("the bus saw %d pod connects and %d task connects, want 2 of each at least (the library client and the raw connection of each pair)", pod, taskPair)
	}
}

// A config with no key presents none: a session pod's pair, and the pod's
// pair and a task's pair of a profile executor that was given no key, connect
// with their credential alone, and have no refusal watch.
func TestAConfigWithNoKeyPresentsNoneOnItsConnections(t *testing.T) {
	check := &connectCheck{admit: func(busConnect) bool { return true }}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	session := adapterConfig(bus.url, "task-no-key", "sess-no-key", nil)
	session.applyDefaults()
	profile := profileWorkerConfig(t, bus.url, nil)
	profile.TaskID = "task-no-key"
	profile.applyDefaults()

	dials := []struct {
		name string
		dial func() (*busConns, func(), error)
	}{
		{"session pod", func() (*busConns, func(), error) { return dialBus(ctx, session) }},
		{"profile pod", func() (*busConns, func(), error) { return dialBus(ctx, profile) }},
		{"profile task", func() (*busConns, func(), error) { return dialTaskBus(ctx, profile, "task-credential-for-tests") }},
	}
	for _, d := range dials {
		conns, closeBus, err := d.dial()
		if err != nil {
			t.Fatalf("%s: dial: %v", d.name, err)
		}
		if conns.refused != nil {
			t.Errorf("%s: a pair with no key has a refusal watch", d.name)
		}
		closeBus()
	}
	seen := check.connects()
	if want := 2 * len(dials); len(seen) != want {
		t.Fatalf("the bus saw %d worker connects, want %d", len(seen), want)
	}
	for i, c := range seen {
		if c.key != "" {
			t.Errorf("connect %d = %+v, want no key", i, c)
		}
	}
}

// errTestRefusal and errTestNoNonce are the two errors a first connect is
// tried again for, wrapped as dialBus wraps them.
var (
	errTestRefusal = fmt.Errorf("connect (lib): %w", fmt.Errorf("nats connect: %w", nats.ErrAuthorization))
	errTestNoNonce = fmt.Errorf("connect (lib): %w", fmt.Errorf("nats connect: %w", nats.ErrNkeysNotSupported))
)

// scriptedDial answers each first-connect try from results, in order, and the
// last of them from then on. A nil result is a connect that succeeds.
type scriptedDial struct {
	results []error
	calls   int
	// onCall, when set, runs at the start of each try.
	onCall func(call int)
}

func (s *scriptedDial) dial(context.Context, Config) (*busConns, func(), error) {
	s.calls++
	if s.onCall != nil {
		s.onCall(s.calls)
	}
	err := s.results[min(s.calls, len(s.results))-1]
	if err != nil {
		return nil, nil, fmt.Errorf("try %d: %w", s.calls, err)
	}
	return &busConns{}, func() {}, nil
}

// The first-connect wait of a worker with a key: it connects again after a
// refusal and after a server that sent no nonce, and returns the connection
// of the first try that succeeds. Another error returns at once. A worker
// with no key does not wait at all.
func TestTheFirstConnectWait(t *testing.T) {
	kp, _ := newBusKey(t)
	errOther := errors.New("dial tcp 127.0.0.1:4222: connect: connection refused")
	const (
		// The wait is far longer than these tries take, so the number of
		// tries is the script's and not the clock's.
		wait  = time.Minute
		pause = time.Millisecond
	)
	for _, tc := range []struct {
		name      string
		key       nkeys.KeyPair
		results   []error
		wantCalls int
		wantErr   error
	}{
		{"a refusal, then admitted", kp, []error{errTestRefusal, nil}, 2, nil},
		{"no nonce, then admitted", kp, []error{errTestNoNonce, nil}, 2, nil},
		{"refusals and no nonce, then admitted", kp, []error{errTestNoNonce, errTestRefusal, errTestRefusal, nil}, 4, nil},
		{"admitted at once", kp, []error{nil}, 1, nil},
		{"another error returns at once", kp, []error{errOther, nil}, 1, errOther},
		{"another error after a refusal returns at once", kp, []error{errTestRefusal, errOther, nil}, 2, errOther},
		{"no key: a refusal returns at once", nil, []error{errTestRefusal, nil}, 1, nats.ErrAuthorization},
		{"no key: no nonce returns at once", nil, []error{errTestNoNonce, nil}, 1, nats.ErrNkeysNotSupported},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := Config{BusKey: tc.key, Logger: quietLogger()}
			s := &scriptedDial{results: tc.results}
			b, closeBus, err := firstConnect(context.Background(), cfg, s.dial, wait, pause)
			if s.calls != tc.wantCalls {
				t.Errorf("%d tries, want %d", s.calls, tc.wantCalls)
			}
			if tc.wantErr == nil {
				if err != nil || b == nil || closeBus == nil {
					t.Fatalf("firstConnect = %v, %v, want a connection", b, err)
				}
				return
			}
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("firstConnect error = %v, want %v", err, tc.wantErr)
			}
		})
	}
}

// When the bus admits no try within the wait, the worker gets the last try's
// error, and no try starts after the wait is over.
func TestTheFirstConnectWaitReturnsTheLastErrorAfterItsBound(t *testing.T) {
	kp, _ := newBusKey(t)
	const (
		wait  = 200 * time.Millisecond
		pause = 10 * time.Millisecond
	)
	// A far backstop: a wait with no bound ends here, and the test fails.
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	s := &scriptedDial{results: []error{errTestRefusal}}
	_, _, err := firstConnect(ctx, Config{BusKey: kp, Logger: quietLogger()}, s.dial, wait, pause)
	if ctx.Err() != nil {
		t.Fatalf("the wait did not end by its bound of %s; it made %d tries", wait, s.calls)
	}
	if !errors.Is(err, nats.ErrAuthorization) {
		t.Fatalf("firstConnect error = %v, want the refusal", err)
	}
	if want := fmt.Sprintf("try %d:", s.calls); !strings.HasPrefix(err.Error(), want) {
		t.Errorf("firstConnect error = %q, want the last try's (%q)", err, want)
	}
	if s.calls < 2 {
		t.Errorf("%d tries within the wait, want more than one", s.calls)
	}
	// Each later try comes one pause or more after the try before it, and
	// none starts when a pause would end after the wait. So the count of
	// later tries has a limit that no load changes; a clock read here would
	// depend on how late a timer fires.
	if most := int(wait / pause); s.calls-1 > most {
		t.Errorf("%d tries after the first, want at most %d (the wait of %s in pauses of %s)", s.calls-1, most, wait, pause)
	}
}

// A context that ends during the pause ends the wait with the last error,
// and no further try.
func TestTheFirstConnectWaitEndsWithItsContext(t *testing.T) {
	kp, _ := newBusKey(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s := &scriptedDial{results: []error{errTestRefusal}}
	s.onCall = func(int) { cancel() }
	// A pause and a wait that the test does not sit out: a far backstop ends
	// it when the wait goes on after its context.
	done := make(chan error, 1)
	go func() {
		_, _, err := firstConnect(ctx, Config{BusKey: kp, Logger: quietLogger()}, s.dial, time.Hour, 10*time.Minute)
		done <- err
	}()
	select {
	case err := <-done:
		if !errors.Is(err, nats.ErrAuthorization) {
			t.Fatalf("firstConnect error = %v, want the refusal", err)
		}
	case <-time.After(waitDeadline):
		t.Fatal("the wait went on after its context ended")
	}
	if s.calls != 1 {
		t.Errorf("%d tries after the context ended, want 1", s.calls)
	}
}

// The errors the wait tries again for are the ones a real bus gives a
// connect with a key: a refusal from a server that does not admit it, and
// nats.go's own error for a server that sends no nonce. A port with no
// server is neither.
func TestTheFirstConnectWaitTriesAgainForWhatARealBusAnswers(t *testing.T) {
	kp, _ := newBusKey(t)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	dial := func(url string) error {
		cfg := profileWorkerConfig(t, url, nil)
		cfg.BusKey = kp
		cfg.Logger = quietLogger()
		cfg.applyDefaults()
		conns, closeBus, err := dialBus(ctx, cfg)
		if err == nil {
			closeBus()
			t.Fatalf("dialBus to %s connected (%v), want an error", url, conns.nc.ConnectedUrl())
		}
		return err
	}

	refusing := startCheckedBus(t, &connectCheck{admit: func(busConnect) bool { return false }})
	if err := dial(refusing.url); !errors.Is(err, nats.ErrAuthorization) || !retriesFirstConnect(err) {
		t.Errorf("a refused connect = %v, want an authorization error that is tried again", err)
	}

	// A server with a user and no nkey user sends no nonce.
	noNoncePort := freePort(t)
	startAuthBus(t, noNoncePort, "pod", "right")
	if err := dial(fmt.Sprintf("nats://127.0.0.1:%d", noNoncePort)); !errors.Is(err, nats.ErrNkeysNotSupported) || !retriesFirstConnect(err) {
		t.Errorf("a connect to a server with no nonce = %v, want nats.ErrNkeysNotSupported, which is tried again", err)
	}

	if err := dial(fmt.Sprintf("nats://127.0.0.1:%d", freePort(t))); retriesFirstConnect(err) {
		t.Errorf("a connect to a port with no server = %v, which must not be tried again", err)
	}
}

// A profile worker with a key that the bus refuses at its first connect
// connects again and starts, where a worker with no wait would have ended.
func TestAProfileWorkerWithAKeyConnectsAgainAfterARefusedFirstConnect(t *testing.T) {
	kp, public := newBusKey(t)
	var connects atomic.Int64
	// The bus refuses the worker's first connect, as it does a connect that
	// comes before the pod status shows the container as running.
	check := &connectCheck{admit: func(c busConnect) bool {
		return connects.Add(1) > 1 && c.key == public && c.signed
	}}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, nil)
	cfg.BusKey = kp
	cfg.Logger = quietLogger()
	runKeyWorker(t, ctx, cfg)

	seen := check.connects()
	if len(seen) < 3 || seen[0].admitted {
		t.Fatalf("connects %+v, want a refused first connect and then the pod's pair", seen)
	}
}

// The bus goes on refusing the reconnects of a worker with a key: the worker
// ends with an error once the refusals have lasted longer than the bound, so
// the kubelet starts a new container.
func TestAWorkerWithAKeyEndsWhenTheBusGoesOnRefusingItsReconnects(t *testing.T) {
	const bound = 300 * time.Millisecond
	scaleBusRefusalBound(t, bound)
	fastRawReconnects(t)
	kp, public := newBusKey(t)
	var refusing atomic.Bool
	check := &connectCheck{admit: func(c busConnect) bool {
		return !refusing.Load() && c.key == public && c.signed
	}}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, nil)
	cfg.BusKey = kp
	cfg.Logger = quietLogger()
	done, _ := runKeyWorker(t, ctx, cfg)

	// A restart drops the worker's connections, and the bus that comes back
	// refuses each reconnect.
	refusing.Store(true)
	restarted := time.Now()
	bus.stop()
	bus.start()
	select {
	case err := <-done:
		if !errors.Is(err, errBusRefusedTooLong) {
			t.Fatalf("the worker ended with %v, want errBusRefusedTooLong", err)
		}
		if took := time.Since(restarted); took <= bound {
			t.Errorf("the worker ended %s after the bus began to refuse it, before the bound of %s", took, bound)
		}
	case <-time.After(waitDeadline):
		t.Fatalf("the worker is still up %s after the bus began to refuse it (the bound is %s)", waitDeadline, bound)
	}
}

// A refusal that ends with a reconnect is over: the bus refuses a worker with
// a key for a short time, admits it again, and refuses it for a short time
// again more than the bound later. The two are not one refusal longer than
// the bound, and the worker stays up.
func TestARefusalThatEndsWithAReconnectIsNotCountedLater(t *testing.T) {
	// Far above the time one short refusal takes here, which is a few
	// reconnects, five milliseconds apart.
	const bound = 2 * time.Second
	scaleBusRefusalBound(t, bound)
	fastRawReconnects(t)
	kp, public := newBusKey(t)
	var refusing atomic.Bool
	check := &connectCheck{admit: func(c busConnect) bool {
		return !refusing.Load() && c.key == public && c.signed
	}}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, nil)
	cfg.BusKey = kp
	cfg.Logger = quietLogger()
	done, addr := runKeyWorker(t, ctx, cfg)

	refused := func() int {
		n := 0
		for _, c := range check.connects() {
			if !c.admitted {
				n++
			}
		}
		return n
	}
	// refuseForAShortTime restarts the bus so that it refuses the worker's
	// reconnects, and admits them again once it has refused several.
	refuseForAShortTime := func() {
		t.Helper()
		const several = 6
		before := refused()
		refusing.Store(true)
		bus.stop()
		bus.start()
		deadline := time.Now().Add(waitDeadline)
		for refused()-before < several {
			select {
			case err := <-done:
				t.Fatalf("the worker ended during a short refusal: %v", err)
			default:
			}
			if time.Now().After(deadline) {
				t.Fatalf("the bus refused %d reconnects, want %d", refused()-before, several)
			}
			time.Sleep(time.Millisecond)
		}
		refusing.Store(false)
		// Ready again: the pod's raw connection is back.
		waitReady(t, addr)
	}

	refuseForAShortTime()
	time.Sleep(bound + bound/4)
	refuseForAShortTime()
	select {
	case err := <-done:
		t.Fatalf("the worker ended after two short refusals with a reconnect between them: %v", err)
	default:
	}
}

// A plain outage, with no refusal, does not end a worker with a key, however
// long it is against the bound: the worker reconnects when the bus is back.
func TestAPlainOutageDoesNotEndAWorkerWithAKey(t *testing.T) {
	const bound = 200 * time.Millisecond
	scaleBusRefusalBound(t, bound)
	fastRawReconnects(t)
	kp, public := newBusKey(t)
	check := &connectCheck{admit: func(c busConnect) bool { return c.key == public && c.signed }}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, nil)
	cfg.BusKey = kp
	cfg.Logger = quietLogger()
	done, addr := runKeyWorker(t, ctx, cfg)
	before := len(check.connects())

	bus.stop()
	select {
	case err := <-done:
		t.Fatalf("the worker ended during a plain outage: %v", err)
	case <-time.After(10 * bound):
	}
	bus.start()
	// Ready again: the pod's raw connection is back.
	waitReady(t, addr)
	// Both connections of the pair come back, and each signs the new
	// server's nonce with the same key: the bus admits each reconnect, and
	// refuses none.
	deadline := time.Now().Add(waitDeadline)
	for len(check.connects())-before < 2 {
		if time.Now().After(deadline) {
			t.Fatalf("the bus saw %d reconnects after the outage, want the pair's 2", len(check.connects())-before)
		}
		time.Sleep(10 * time.Millisecond)
	}
	for i, c := range check.connects() {
		if !c.admitted || c.key != public || !c.signed {
			t.Errorf("connect %d = %+v, want the worker's key and the nonce signed with it at each connect and reconnect", i, c)
		}
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("the worker ended with %v after the outage, want nil at its context's end", err)
		}
	case <-time.After(waitDeadline):
		t.Fatal("the worker did not end with its context")
	}
}

// A worker with no key is as before: the bus refuses its reconnects for many
// times the bound, and the worker stays up.
func TestAWorkerWithNoKeyStaysUpWhileTheBusRefusesIt(t *testing.T) {
	const bound = 200 * time.Millisecond
	scaleBusRefusalBound(t, bound)
	fastRawReconnects(t)
	var refusing atomic.Bool
	check := &connectCheck{admit: func(busConnect) bool { return !refusing.Load() }}
	bus := startCheckedBus(t, check)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, bus.url, nil)
	cfg.Logger = quietLogger()
	done, _ := runKeyWorker(t, ctx, cfg)

	refusing.Store(true)
	before := len(check.connects())
	bus.stop()
	bus.start()
	select {
	case err := <-done:
		t.Fatalf("a worker with no key ended while the bus refused it: %v", err)
	case <-time.After(10 * bound):
	}
	if refused := len(check.connects()) - before; refused < 2 {
		t.Fatalf("the bus refused %d reconnects in the window, want several: the test did not exercise a refusal", refused)
	}
}

// The watch's own rule, by the clock it is given: the time runs from the
// first refusal after the connection was last up, only a refusal later than
// the bound closes it, a reconnect that succeeds starts it again, and a
// failed reconnect of another kind neither starts nor ends it.
func TestTheRefusalWatch(t *testing.T) {
	const bound = time.Minute
	t0 := time.Unix(1_700_000_000, 0)
	refusal := fmt.Errorf("reconnect: %w", nats.ErrAuthorization)
	outage := errors.New("dial tcp: i/o timeout")
	type step struct {
		at  time.Duration
		err error // nil is a reconnect that succeeded
	}
	for _, tc := range []struct {
		name  string
		steps []step
		over  bool
	}{
		{"refusals for longer than the bound", []step{{0, refusal}, {30 * time.Second, refusal}, {61 * time.Second, refusal}}, true},
		{"refusals up to the bound", []step{{0, refusal}, {30 * time.Second, refusal}, {bound, refusal}}, false},
		{"an outage alone, however long", []step{{0, outage}, {time.Hour, outage}, {2 * time.Hour, outage}}, false},
		{"an outage after one refusal, however long", []step{{0, refusal}, {time.Second, outage}, {time.Hour, outage}}, false},
		{"addresses with no server between the refusals", []step{{0, refusal}, {20 * time.Second, outage}, {40 * time.Second, refusal}, {50 * time.Second, outage}, {61 * time.Second, refusal}}, true},
		{"a reconnect between two refusals", []step{{0, refusal}, {30 * time.Second, nil}, {61 * time.Second, refusal}}, false},
		{"refusals for longer than the bound after a reconnect", []step{{0, refusal}, {30 * time.Second, nil}, {40 * time.Second, refusal}, {101 * time.Second, refusal}}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newRefusalWatch(bound)
			for _, s := range tc.steps {
				if s.err == nil {
					w.reconnected()
					continue
				}
				w.reconnectFailed(s.err, t0.Add(s.at))
			}
			over := false
			select {
			case <-w.refused():
				over = true
			default:
			}
			if over != tc.over {
				t.Errorf("the watch reported a refusal longer than the bound = %v, want %v", over, tc.over)
			}
		})
	}

	// The watch of a connection with no key: nothing to record, and a
	// channel that never closes.
	var none *refusalWatch
	none.reconnectFailed(refusal, t0)
	none.reconnected()
	if none.refused() != nil {
		t.Error("a nil watch has a channel")
	}
}

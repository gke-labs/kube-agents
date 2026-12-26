package workeradapter

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// pinWithin bounds each wait in this file for something the watcher does on
// its own. Reaching it is a failure, never a pass.
const pinWithin = 20 * time.Second

// Log lines the watcher writes, as the tests look for them.
const (
	renewedLine     = "task watcher's bus connection was renewed; recreating its consumer"
	lostBusLine     = "task watcher lost the bus; waiting for it to come back"
	lostConsumerLog = "task watcher lost its consumer; recreating"
)

type watcherResult struct {
	env *lib.Envelope
	err error
}

// startNextTask runs w.nextTask in the background and hands back its result.
func startNextTask(ctx context.Context, w *taskWatcher) <-chan watcherResult {
	done := make(chan watcherResult, 1)
	go func() {
		env, _, err := w.nextTask(ctx)
		done <- watcherResult{env, err}
	}()
	return done
}

// awaitTask fails the test unless done yields task taskID within pinWithin.
func awaitTask(t *testing.T, done <-chan watcherResult, taskID string, logs *lockedLog) {
	t.Helper()
	select {
	case res := <-done:
		if res.err != nil {
			t.Fatalf("nextTask returned %v\n%s", res.err, logs.String())
		}
		if res.env == nil || res.env.TaskID != taskID {
			t.Fatalf("nextTask returned %+v, want task %s", res.env, taskID)
		}
	case <-time.After(pinWithin):
		t.Fatalf("no task %s within %s\n%s", taskID, pinWithin, logs.String())
	}
}

// rawWatcherConn is a raw connection as the pod's is for the watcher: it
// reconnects without limit, every few milliseconds.
func rawWatcherConn(t *testing.T, url string) (*nats.Conn, jetstream.JetStream) {
	t.Helper()
	nc, err := nats.Connect(url, nats.MaxReconnects(-1),
		nats.CustomReconnectDelay(func(int) time.Duration { return 5 * time.Millisecond }))
	if err != nil {
		t.Fatalf("raw connect: %v", err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	return nc, js
}

// logLines returns the lines of logs that contain msg.
func logLines(logs *lockedLog, msg string) []string {
	var out []string
	for _, line := range strings.Split(logs.String(), "\n") {
		if strings.Contains(line, msg) {
			out = append(out, line)
		}
	}
	return out
}

// renewedRig is a watcher whose first attempt's connection is renewed after
// the attempt began and before its consumer was created: the proxy drops the
// raw connection on the attempt's consumer delete, and nats.go reconnects at
// once. The consumer is then bound to the new connection, so read sees no
// change, and only the attempt's own reconnect count, taken before the drop,
// says the connection was renewed under it.
type renewedRig struct {
	nc     *nats.Conn
	direct jetstream.JetStream
	name   string
	logs   *lockedLog
	done   <-chan watcherResult
}

func startRenewedRig(t *testing.T, beforeStart func(direct *nats.Conn, name string)) *renewedRig {
	t.Helper()
	busURL := startBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	proxy.DropOnceOn = []byte("$JS.API.CONSUMER.DELETE.")
	nc, js := rawWatcherConn(t, proxyURL)
	directNC, err := nats.Connect(busURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(directNC.Close)
	direct, err := jetstream.New(directNC)
	if err != nil {
		t.Fatal(err)
	}
	const session = "chat-plover-p1n2"
	name := lib.SessionConsumerName(session, lib.SessionConsumerOrigin)
	if beforeStart != nil {
		beforeStart(directNC, name)
	}
	logs := &lockedLog{}
	w := &taskWatcher{
		nc: nc, js: js, log: slog.New(slog.NewTextHandler(logs, nil)),
		stem: session, addr: session, next: 1, handled: map[string]bool{},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	done := startNextTask(ctx, w)
	awaitResend(t, "the watcher's pull to be waiting on a consumer made after the drop", func() bool {
		if proxy.DroppedOnce.Load() != 1 || nc.Stats().Reconnects == 0 {
			return false
		}
		cctx, ccancel := context.WithTimeout(ctx, time.Second)
		defer ccancel()
		cons, err := direct.Consumer(cctx, lib.TasksStream, name)
		return err == nil && cons.CachedInfo().NumWaiting > 0
	})
	return &renewedRig{nc: nc, direct: direct, name: name, logs: logs, done: done}
}

// The watcher waits for the bus before each attempt, so the attempt's
// reconnect count is the connection that came back, not the one that was
// away. A consumer lost after that, with the bus up and answering, is a real
// failure: it is logged as one and spends the recovery budget, which is what
// ends a pod whose bus keeps refusing it. Without the wait, an attempt
// started during an outage would read every later loss as part of that
// outage and never spend the budget at all.
func TestAConsumerLostAfterTheBusComesBackCountsAgainstTheWatchersBudget(t *testing.T) {
	scaleWatcher(t, watchRecreateAttempts, 10*time.Millisecond)
	busURL := startBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	nc, js := rawWatcherConn(t, proxyURL)
	directNC, err := nats.Connect(busURL)
	if err != nil {
		t.Fatal(err)
	}
	defer directNC.Close()
	direct, err := jetstream.New(directNC)
	if err != nil {
		t.Fatal(err)
	}
	const session = "chat-dunlin-d3e4"
	name := lib.SessionConsumerName(session, lib.SessionConsumerOrigin)

	proxy.Shut.Store(true)
	proxy.DropAll()
	waitStatus(t, nc, nats.RECONNECTING, 10*time.Second)
	var logs lockedLog
	w := &taskWatcher{
		nc: nc, js: js, log: slog.New(slog.NewTextHandler(&logs, nil)),
		stem: session, addr: session, next: 1, handled: map[string]bool{},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	done := startNextTask(ctx, w)
	// Long enough for the watcher's first attempt to have begun during the
	// outage; the bus is down for all of it.
	time.Sleep(300 * time.Millisecond)
	proxy.Shut.Store(false)
	waitStatus(t, nc, nats.CONNECTED, 10*time.Second)

	awaitResend(t, "the watcher's pull to be waiting on its consumer", func() bool {
		cctx, ccancel := context.WithTimeout(ctx, time.Second)
		defer ccancel()
		cons, err := direct.Consumer(cctx, lib.TasksStream, name)
		return err == nil && cons.CachedInfo().NumWaiting > 0
	})
	if err := direct.DeleteConsumer(ctx, lib.TasksStream, name); err != nil {
		t.Fatalf("delete the watcher's consumer: %v", err)
	}
	awaitResend(t, "the watcher to say what it made of the lost consumer", func() bool {
		return len(logLines(&logs, lostConsumerLog)) > 0 || len(logLines(&logs, renewedLine)) > 0
	})
	if len(logLines(&logs, lostConsumerLog)) == 0 {
		t.Fatalf("a consumer lost with the bus up was taken for a renewal, so it spent none of the budget:\n%s", logs.String())
	}

	publishMessage(ctx, t, direct, lib.TaskInSubject(session, "t1"), "after the loss")
	awaitTask(t, done, "t1", &logs)
}

// A connection renewed while an attempt runs is an outage, whatever the
// connection's state by the time the attempt fails: a grant expiry renews
// every reused pod's connection, and if the renewal is already over when the
// watcher looks, only the moved reconnect count shows it. Counted as a
// failure instead, routine renewals would add up to the budget and end the
// pod. The test sets the budget to one failure.
func TestAConnectionRenewedDuringAnAttemptSpendsNoneOfTheWatchersBudget(t *testing.T) {
	scaleWatcher(t, 1, time.Minute)
	rig := startRenewedRig(t, nil)
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	if err := rig.direct.DeleteConsumer(ctx, lib.TasksStream, rig.name); err != nil {
		t.Fatalf("delete the watcher's consumer: %v", err)
	}
	publishMessage(ctx, t, rig.direct, lib.TaskInSubject("chat-plover-p1n2", "t1"), "after the renewal")
	awaitTask(t, rig.done, "t1", rig.logs)
}

// A renewal that is already over is routine, and happens to every reused pod
// at each grant expiry, so the watcher says so at Info. A Warn there would
// turn every healthy long-lived pod's log into a stream of warnings and hide
// the bus that really is away.
func TestARenewedConnectionIsLoggedAtInfoNotAsAWarning(t *testing.T) {
	rig := startRenewedRig(t, nil)
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	if err := rig.direct.DeleteConsumer(ctx, lib.TasksStream, rig.name); err != nil {
		t.Fatalf("delete the watcher's consumer: %v", err)
	}
	publishMessage(ctx, t, rig.direct, lib.TaskInSubject("chat-plover-p1n2", "t1"), "after the renewal")
	awaitTask(t, rig.done, "t1", rig.logs)
	lines := logLines(rig.logs, renewedLine)
	if len(lines) == 0 {
		t.Fatalf("no log line for the renewed connection:\n%s", rig.logs.String())
	}
	for _, line := range lines {
		if !strings.Contains(line, "level=INFO") {
			t.Errorf("the renewed connection was logged at another level than Info: %s", line)
		}
	}
	if lost := logLines(rig.logs, lostBusLine); len(lost) > 0 {
		t.Errorf("a connection already back was logged as a lost bus: %s", lost[0])
	}
}

// After its own server's shutdown notice, the watcher waits for the
// connection to drop from where the attempt began. A drop that happened
// earlier in the attempt, and is over, already counts, so the watcher goes on
// at once. Measured from the moment of the notice instead, it would wait for
// a second drop that may never come, up to shutdownDropWait, with the pod
// deaf to its next task all that time. The test raises shutdownDropWait to a
// minute and sends the notice itself, as the server would, on the watcher's
// pending pull, so no real drop follows it.
func TestAShutdownNoticeAfterARenewalInTheSameAttemptDoesNotWaitForAnotherDrop(t *testing.T) {
	old := shutdownDropWait
	shutdownDropWait = time.Minute
	t.Cleanup(func() { shutdownDropWait = old })
	pulls := make(chan *nats.Msg, 64)
	rig := startRenewedRig(t, func(direct *nats.Conn, name string) {
		sub, err := direct.ChanSubscribe(fmt.Sprintf("$JS.API.CONSUMER.MSG.NEXT.%s.%s", lib.TasksStream, name), pulls)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = sub.Unsubscribe() })
		if err := direct.Flush(); err != nil {
			t.Fatal(err)
		}
	})
	// The last pull request seen is the one pending: every consumer, and so
	// every pull, came after the drop.
	var pull *nats.Msg
	for drained := false; !drained; {
		select {
		case m := <-pulls:
			pull = m
		default:
			drained = true
		}
	}
	if pull == nil || pull.Reply == "" {
		t.Fatalf("saw no pull request from the watcher (%+v)", pull)
	}
	notice := nats.NewMsg(pull.Reply)
	notice.Header.Set("Status", "409")
	notice.Header.Set("Description", "Server Shutdown")
	directNC := rig.direct.Conn()
	if err := directNC.PublishMsg(notice); err != nil {
		t.Fatalf("send the shutdown notice: %v", err)
	}
	if err := directNC.Flush(); err != nil {
		t.Fatal(err)
	}
	// A watcher waiting for a second drop stays silent here until
	// shutdownDropWait runs out.
	awaitResend(t, "the watcher to go on from the shutdown notice without waiting for another drop", func() bool {
		for _, line := range logLines(rig.logs, renewedLine) {
			if strings.Contains(line, "server shutdown") {
				return true
			}
		}
		return false
	})

	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	publishMessage(ctx, t, rig.direct, lib.TaskInSubject("chat-plover-p1n2", "t1"), "after the notice")
	awaitTask(t, rig.done, "t1", rig.logs)
}

// Waiting for the bus ends when the pod's context does, so a pod told to stop
// during an outage stops, rather than waiting for a bus that may not come
// back before the kubelet kills it.
func TestWaitingForTheBusEndsWithItsContext(t *testing.T) {
	busURL := startBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	nc, _ := rawWatcherConn(t, proxyURL)
	proxy.Shut.Store(true)
	proxy.DropAll()
	waitStatus(t, nc, nats.RECONNECTING, 10*time.Second)

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- waitForBus(ctx, nc) }()
	select {
	case err := <-done:
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("waitForBus at the end of its context = %v, want context.DeadlineExceeded", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("waitForBus was still waiting for the bus %s after its context ended", 5*time.Second)
	}
}

// Waiting for a dropped connection ends when the pod's context does, so a pod
// told to stop just after a shutdown notice stops at once, rather than
// waiting out shutdownDropWait for a drop that hasn't come. The test raises
// shutdownDropWait to a minute and keeps the connection up.
func TestWaitingForADropEndsWithItsContext(t *testing.T) {
	old := shutdownDropWait
	shutdownDropWait = time.Minute
	t.Cleanup(func() { shutdownDropWait = old })
	nc, _ := rawWatcherConn(t, startBus(t))

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		waitForDrop(ctx, nc, nc.Stats().Reconnects)
	}()
	select {
	case <-done:
		if nc.Status() != nats.CONNECTED {
			t.Fatalf("the connection is %s; the test needs it up", nc.Status())
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("waitForDrop was still waiting %s after its context ended", 5*time.Second)
	}
}

// The watcher watches the pod's raw connection, the one its consumer
// operations are bound to, even when its JetStream handle is on another
// connection. Watching the other one, it would not see the raw connection
// close for good: it would spin through its recovery budget against a
// connection that can never come back and end the pod with the wrong reason.
func TestTheWatcherWatchesItsRawConnectionRatherThanItsJetStreamsConnection(t *testing.T) {
	url := startServer(t)
	raw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	raw.Close()
	live, js := rawWatcherConn(t, url)
	w := &taskWatcher{
		nc: raw, js: js, log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		stem: "chat-snipe-s5t6", addr: "chat-snipe-s5t6", next: 1, handled: map[string]bool{},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_, _, err = w.nextTask(ctx)
	if !errors.Is(err, errBusClosed) {
		t.Fatalf("nextTask with its raw connection closed and its JetStream connection %s = %v, want errBusClosed", live.Status(), err)
	}
}

// A watcher made with no raw connection of its own watches its JetStream
// handle's connection instead, so it still sees that connection close.
func TestAWatcherWithoutARawConnectionWatchesItsJetStreamsConnection(t *testing.T) {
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
		js: js, log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		stem: "chat-stilt-s7t8", addr: "chat-stilt-s7t8", next: 1, handled: map[string]bool{},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	defer func() {
		if r := recover(); r != nil {
			t.Fatalf("nextTask with no raw connection panicked: %v", r)
		}
	}()
	_, _, err = w.nextTask(ctx)
	if !errors.Is(err, errBusClosed) {
		t.Fatalf("nextTask on a closed JetStream connection and no raw connection = %v, want errBusClosed", err)
	}
}

// The pod closing its own raw connection, as it does on every exit, is not a
// lost bus, and is not logged at Error as one. The connection's last error
// survives until a reconnect clears it, so a permission refusal earlier in
// the pod's life is still there at the close; the test makes one, and checks
// it is still there, so the Error line would follow but for the pod's own
// close being told apart.
func TestThePodsOwnCloseOfItsRawConnectionIsNotLoggedAsALoss(t *testing.T) {
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		Users: []*server.User{{Username: "pod", Password: "pw", Permissions: &server.Permissions{
			Publish: &server.SubjectPermission{Deny: []string{"forbidden.>"}},
		}}},
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)

	var logs lockedLog
	cfg := adapterConfig(s.ClientURL(), "task-close", "sess-close", nil)
	cfg.NATSUser, cfg.NATSPassword = "pod", "pw"
	cfg.Logger = slog.New(slog.NewTextHandler(&logs, nil))
	cfg.applyDefaults()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	conns, closeBus, err := dialBus(ctx, cfg)
	if err != nil {
		t.Fatalf("dialBus: %v", err)
	}
	closed := false
	t.Cleanup(func() {
		if !closed {
			closeBus()
		}
	})
	if err := conns.nc.Publish("forbidden.x", nil); err != nil {
		t.Fatal(err)
	}
	_ = conns.nc.Flush()
	awaitResend(t, "the raw connection to hold the permission refusal as its last error", func() bool {
		return conns.nc.LastError() != nil
	})

	closeBus()
	closed = true
	if conns.nc.LastError() == nil {
		t.Fatal("the raw connection's last error was cleared at the close; the test no longer shows anything")
	}
	const closedLine = "the bus connection closed and will not reconnect"
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if lines := logLines(&logs, closedLine); len(lines) > 0 {
			t.Fatalf("the pod's own close was logged as a lost bus: %s", lines[0])
		}
		time.Sleep(20 * time.Millisecond)
	}
}

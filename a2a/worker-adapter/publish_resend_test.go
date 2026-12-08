package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// resendWithin is how soon a publish that had to be sent again has to
// return. The resend leaves as soon as the client is connected again, a few
// hundred milliseconds on a loaded runner; the unfixed publish waits out
// terminalPublishTimeout. Half the budget tells the two apart with room for
// a slow reconnect.
const resendWithin = terminalPublishTimeout / 2

// resendTestWait bounds each wait a test makes for something the bus or the
// adapter does on its own: a disconnect noticed, a server started, a stream
// created. Reaching it is a failure, never a pass.
const resendTestWait = 20 * time.Second

// replicatedBusSize is the bus a default install runs: three servers, and
// streams of three replicas. replicatedBusStarts is how many times a
// cluster is started before the test gives up on finding free route ports.
const (
	replicatedBusSize   = 3
	replicatedBusStarts = 3
)

// streamCreateAttempt bounds one call that creates TASKS; a replicated bus
// answers none until it has elected a meta leader.
const streamCreateAttempt = 2 * time.Second

// inProcessTries is how many times the replicated-stream test puts an
// uncommitted twin ahead of a publish before it gives up on the stream
// answering that the twin is in process.
const inProcessTries = 10

// taskPublish opens every publish to a task subject as the client writes it:
// "PUB a2a.tasks." matches the HPUB a JetStream publish with a message id is.
var taskPublish = []byte("PUB a2a.tasks.")

// streamAck is in every publish ack TASKS sends: the ack names its stream.
var streamAck = []byte(`"stream":"` + lib.TasksStream + `"`)

// ackLatency is how long a proxy with slowAcks holds a publish ack: several
// reads of the connection's state by a waiting publish (resendConnPoll), so
// a publish that would be sent again on a renewed connection is, before its
// ack arrives.
const ackLatency = 5 * resendConnPoll

// busProxy sits between the adapter and the bus, counts the task publishes
// the adapter sends, and on request loses one publish's ack, puts an
// uncommitted twin ahead of a publish, or refuses connections.
type busProxy struct {
	t        *testing.T
	ln       net.Listener
	upstream string

	// loseAt, when not zero, is which task publish, counted from the first
	// one through the proxy, loses its ack: the publish is forwarded,
	// everything the server sends on that connection from then on is held
	// back, and once the server's ack has come back (so the stream holds
	// the message) cut runs and the connection is dropped, as an expired
	// grant drops it. The stream stored the message and the publisher never
	// hears so: gke-labs#6284.
	loseAt atomic.Int64
	// cut, when set, runs before the connection the ack was lost on is
	// dropped.
	cut func()
	// twinNext makes the proxy write a copy of the next task publish, under
	// another reply subject, directly ahead of it: on a replicated stream
	// the copy is proposed and not yet committed when the publish itself
	// arrives, as when a publish taken into the reconnect buffer is flushed
	// and a resend follows it at once.
	twinNext atomic.Bool
	// shut makes the proxy close every connection it accepts at once.
	shut atomic.Bool
	// slowAcks makes the proxy hold each publish ack back for ackLatency
	// before it forwards it: a bus that takes a while to answer.
	slowAcks atomic.Bool
	// dropOnceOn, when set, makes the proxy drop the client connection the
	// first time a client chunk contains these bytes, holding back the
	// server's reply on that connection.
	dropOnceOn  []byte
	droppedOnce atomic.Int64

	// pubs counts the task publishes clients sent, lost the acks lost,
	// twinned the twins written, and noResponders the 503 answers the
	// server sent back.
	pubs, lost, twinned, noResponders atomic.Int64

	mu    sync.Mutex
	conns []net.Conn
}

// startBusProxy starts the proxy in front of the server at busURL and
// returns it with the URL the adapter dials.
func startBusProxy(t *testing.T, busURL string) (*busProxy, string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("proxy listen: %v", err)
	}
	p := &busProxy{t: t, ln: ln, upstream: strings.TrimPrefix(busURL, "nats://")}
	t.Cleanup(func() {
		ln.Close()
		p.dropAll()
	})
	go p.accept()
	return p, "nats://" + ln.Addr().String()
}

// dropAll closes every connection through the proxy.
func (p *busProxy) dropAll() {
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, c := range p.conns {
		c.Close()
	}
	p.conns = nil
}

func (p *busProxy) accept() {
	for {
		cl, err := p.ln.Accept()
		if err != nil {
			return
		}
		if p.shut.Load() {
			cl.Close()
			continue
		}
		up, err := net.Dial("tcp", p.upstream)
		if err != nil {
			cl.Close()
			continue
		}
		p.mu.Lock()
		p.conns = append(p.conns, cl, up)
		p.mu.Unlock()
		go p.pipe(cl, up)
	}
}

// pipe forwards one client connection both ways until either side ends.
func (p *busProxy) pipe(cl, up net.Conn) {
	var holding atomic.Bool
	acked := make(chan struct{})
	go func() { // server -> client
		var ackOnce sync.Once
		buf := make([]byte, 64<<10)
		for {
			n, err := up.Read(buf)
			if n > 0 {
				if holding.Load() {
					// The publish ack names its stream; nothing else the
					// server sends this connection after the publish does.
					if bytes.Contains(buf[:n], streamAck) {
						ackOnce.Do(func() { close(acked) })
					}
				} else {
					p.noResponders.Add(int64(bytes.Count(buf[:n], []byte("NATS/1.0 503"))))
					if p.slowAcks.Load() && bytes.Contains(buf[:n], streamAck) {
						time.Sleep(ackLatency)
					}
					cl.Write(buf[:n])
				}
			}
			if err != nil {
				cl.Close()
				return
			}
		}
	}()
	buf := make([]byte, 64<<10)
	for { // client -> server
		n, err := cl.Read(buf)
		if n > 0 {
			chunk := buf[:n]
			if k := int64(bytes.Count(chunk, taskPublish)); k > 0 {
				after := p.pubs.Add(k)
				if p.twinNext.CompareAndSwap(true, false) {
					chunk = p.withTwin(chunk)
				}
				if at := p.loseAt.Load(); at > after-k && at <= after {
					holding.Store(true)
					go func() {
						select {
						case <-acked:
						case <-time.After(resendTestWait):
							p.t.Error("proxy: the server never acked the publish it was sent")
						}
						p.lost.Add(1)
						if p.cut != nil {
							p.cut()
						}
						cl.Close()
						up.Close()
					}()
				}
			}
			up.Write(chunk)
			if len(p.dropOnceOn) > 0 && bytes.Contains(chunk, p.dropOnceOn) && p.droppedOnce.CompareAndSwap(0, 1) {
				holding.Store(true)
				cl.Close()
				up.Close()
				return
			}
		}
		if err != nil {
			up.Close()
			return
		}
	}
}

// withTwin returns chunk with a copy of its first task publish written
// directly ahead of that publish. The copy differs in the last byte of its
// reply subject alone, so it carries the same message id and its answer
// reaches no request.
func (p *busProxy) withTwin(chunk []byte) []byte {
	start := bytes.Index(chunk, taskPublish)
	if start > 0 && chunk[start-1] == 'H' {
		start--
	}
	lineEnd := bytes.Index(chunk[start:], []byte("\r\n"))
	if lineEnd < 0 {
		p.t.Error("proxy: the publish's control line is not whole in one read")
		return chunk
	}
	// HPUB <subject> <reply> <header bytes> <total bytes>
	fields := strings.Fields(string(chunk[start : start+lineEnd]))
	if len(fields) != 5 {
		p.t.Errorf("proxy: publish control line %q, want HPUB with a reply subject", chunk[start:start+lineEnd])
		return chunk
	}
	total, err := strconv.Atoi(fields[4])
	end := start + lineEnd + len("\r\n") + total + len("\r\n")
	if err != nil || end > len(chunk) {
		p.t.Errorf("proxy: the publish (%s bytes) is not whole in one read of %d", fields[4], len(chunk))
		return chunk
	}
	twin := bytes.Clone(chunk[start:end])
	last := len("HPUB ") + len(fields[1]) + len(" ") + len(fields[2]) - 1
	if twin[last] == 'A' {
		twin[last] = 'B'
	} else {
		twin[last] = 'A'
	}
	p.twinned.Add(1)
	out := make([]byte, 0, len(chunk)+len(twin))
	out = append(out, chunk[:start]...)
	out = append(out, twin...)
	return append(out, chunk[start:]...)
}

// startBareBus starts one JetStream server with no stream on it and returns
// its URL.
func startBareBus(t *testing.T) string {
	t.Helper()
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(resendTestWait) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(func() {
		s.Shutdown()
		s.WaitForShutdown()
	})
	return s.ClientURL()
}

// startBus is startBareBus with the TASKS stream on it.
func startBus(t *testing.T) string {
	t.Helper()
	busURL := startBareBus(t)
	createTasksStream(t, busURL, 1)
	return busURL
}

// createTasksStream creates TASKS with replicas, retrying until the bus has
// a leader to create it.
func createTasksStream(t *testing.T, busURL string, replicas int) {
	t.Helper()
	nc, err := nats.Connect(busURL)
	if err != nil {
		t.Fatalf("provision connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("provision jetstream: %v", err)
	}
	// CreateOrUpdate and a deadline per call: a call made before the bus has
	// a meta leader gets no answer, and one that timed out may have created
	// the stream.
	awaitResend(t, fmt.Sprintf("TASKS with %d replicas", replicas), func() bool {
		ctx, cancel := context.WithTimeout(context.Background(), streamCreateAttempt)
		defer cancel()
		_, err := js.CreateOrUpdateStream(ctx, jetstream.StreamConfig{
			Name:      lib.TasksStream,
			Subjects:  []string{"a2a.tasks.>"},
			Retention: jetstream.LimitsPolicy,
			MaxAge:    72 * time.Hour,
			Replicas:  replicas,
		})
		return err == nil
	})
}

// startReplicatedBus starts the bus a default install runs, three routed
// JetStream servers with TASKS on three replicas, and returns the URL of
// one of them.
func startReplicatedBus(t *testing.T) string {
	t.Helper()
	for attempt := 1; ; attempt++ {
		servers, ok := tryStartReplicatedBus(t)
		if ok {
			busURL := servers[0].ClientURL()
			createTasksStream(t, busURL, replicatedBusSize)
			return busURL
		}
		for _, s := range servers {
			s.Shutdown()
			s.WaitForShutdown()
		}
		if attempt == replicatedBusStarts {
			t.Fatalf("each of %d clusters had a server that was not ready or not routed", replicatedBusStarts)
		}
	}
}

// tryStartReplicatedBus starts one cluster; ok is false when a server lost
// its route port to another socket and the cluster has to start again.
func tryStartReplicatedBus(t *testing.T) (servers []*server.Server, ok bool) {
	t.Helper()
	ports := make([]int, replicatedBusSize)
	var routes []*url.URL
	for i := range ports {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("pick a route port: %v", err)
		}
		ports[i] = ln.Addr().(*net.TCPAddr).Port
		ln.Close()
		routes = append(routes, &url.URL{Scheme: "nats-route", Host: fmt.Sprintf("127.0.0.1:%d", ports[i])})
	}
	for i := range ports {
		opts := &server.Options{
			ServerName: fmt.Sprintf("n%d", i), Host: "127.0.0.1", Port: -1,
			JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
			// NoAdvertise keeps the other servers' URLs from the client, so
			// every reconnect goes through the proxy it first dialed.
			Cluster: server.ClusterOpts{Name: "resend", Host: "127.0.0.1", Port: ports[i], NoAdvertise: true},
			Routes:  routes,
		}
		// One route per peer, so NumRoutes counts peers.
		opts.Cluster.PoolSize = -1
		s, err := server.NewServer(opts)
		if err != nil {
			t.Fatalf("new server: %v", err)
		}
		go s.Start()
		t.Cleanup(func() {
			s.Shutdown()
			s.WaitForShutdown()
		})
		servers = append(servers, s)
	}
	for _, s := range servers {
		if !s.ReadyForConnections(resendTestWait) {
			return servers, false
		}
	}
	// Routed, and with a JetStream meta leader: a stream create sent before
	// there is one gets no answer and waits out its deadline.
	led := func() bool {
		leader := false
		for _, s := range servers {
			if s.NumRoutes() < replicatedBusSize-1 {
				return false
			}
			leader = leader || s.JetStreamIsLeader()
		}
		return leader
	}
	ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
	defer cancel()
	return servers, awaitBus(ctx, led) == nil
}

// resendAdapter is a task's adapter on a bus reached through proxyURL, bound
// to a submission as execute binds it, with nothing published yet. Each of
// configure changes the adapter's Config before it dials.
func resendAdapter(t *testing.T, proxyURL, session, taskID string, configure ...func(*Config)) *adapter {
	t.Helper()
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: "go"}}, MessageID: "msg-" + taskID,
		TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatalf("marshal message: %v", err)
	}
	origin, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-"+taskID, "corr-"+taskID,
		payload, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	cfg := adapterConfig(proxyURL, taskID, session, nil)
	for _, c := range configure {
		c(&cfg)
	}
	cfg.applyDefaults()
	ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
	defer cancel()
	b, closeBus, err := dialBus(ctx, cfg)
	if err != nil {
		t.Fatalf("dial bus through the proxy: %v", err)
	}
	t.Cleanup(closeBus)
	a := newTaskAdapter(cfg, b)
	a.taskID, a.contextID, a.correlationID = origin.TaskID, origin.ContextID, origin.CorrelationID
	if a.exec, err = a.c.NewTaskExecution(origin, a.from, cfg.Addressee()); err != nil {
		t.Fatalf("task execution: %v", err)
	}
	return a
}

// awaitResend fails the test unless ready comes true within resendTestWait.
func awaitResend(t *testing.T, what string, ready func() bool) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
	defer cancel()
	if err := awaitBus(ctx, ready); err != nil {
		t.Fatalf("waiting for %s: %v", what, err)
	}
}

// disconnect shuts the proxy and drops the adapter's connections, and
// returns once the lib client has seen its connection go.
func disconnect(t *testing.T, p *busProxy, a *adapter) {
	t.Helper()
	p.shut.Store(true)
	p.dropAll()
	awaitResend(t, "the client to see its connection drop", func() bool { return !a.c.Connected() })
}

// storedFinals is how many terminal status-updates the stream holds for the
// task; storedStatuses is its non-final status-updates; storedResults is its
// result artifact-updates, in stream order.
func storedFinals(t *testing.T, busURL, session, taskID string) int {
	t.Helper()
	finals := 0
	for _, env := range replayEvents(t, busURL, session, taskID) {
		if env.Kind == lib.KindStatusUpdate && statusOf(t, env).Final {
			finals++
		}
	}
	return finals
}

func storedStatuses(t *testing.T, busURL, session, taskID string, state lib.TaskState) int {
	t.Helper()
	count := 0
	for _, env := range replayEvents(t, busURL, session, taskID) {
		if env.Kind == lib.KindStatusUpdate {
			if s := statusOf(t, env); !s.Final && s.Status.State == state {
				count++
			}
		}
	}
	return count
}

func storedResults(t *testing.T, busURL, session, taskID string) []lib.ArtifactUpdate {
	t.Helper()
	var results []lib.ArtifactUpdate
	for _, env := range replayEvents(t, busURL, session, taskID) {
		if env.Kind != lib.KindArtifactUpdate {
			continue
		}
		var u lib.ArtifactUpdate
		if err := json.Unmarshal(env.Payload, &u); err != nil {
			t.Fatalf("artifact payload: %v", err)
		}
		if u.Artifact.Name == lib.ArtifactResult {
			results = append(results, u)
		}
	}
	return results
}

// timed runs publish and reports its error and how long it took.
func timed(publish func() error) (time.Duration, error) {
	start := time.Now()
	err := publish()
	return time.Since(start).Round(time.Millisecond), err
}

// A terminal or a result whose ack is lost to a dropped connection is sent
// again on the reconnected one and succeeds, well inside the budget, with
// one copy on the stream: the resend carries the same message id.
func TestAPublishWhoseAckIsLostIsSentAgainAndStoredOnce(t *testing.T) {
	cases := []struct {
		name    string
		publish func(a *adapter) error
		// finals, results, and statusState/statuses are what the stream holds after.
		finals, results int
		statusState     lib.TaskState
		statuses        int
	}{
		{
			name:    "bare terminal",
			publish: func(a *adapter) error { return a.finalize(lib.StateCompleted, "", "") },
			finals:  1,
		},
		{
			name:    "terminal with a reason",
			publish: func(a *adapter) error { return a.finalize(lib.StateFailed, "reason: test", "") },
			finals:  1,
		},
		{
			// completeWith publishes the result first, so the lost ack is
			// the result's.
			name:    "result",
			publish: func(a *adapter) error { _, err := a.completeWith("the answer"); return err },
			finals:  1, results: 1,
		},
		{
			name:        "submitted status",
			publish:     func(a *adapter) error { return a.publishStatusAcked(context.Background(), lib.StateSubmitted) },
			statusState: lib.StateSubmitted,
			statuses:    1,
		},
		{
			name:        "working status",
			publish:     func(a *adapter) error { return a.publishStatusAcked(context.Background(), lib.StateWorking) },
			statusState: lib.StateWorking,
			statuses:    1,
		},
		{
			name: "script turn",
			publish: func(a *adapter) error {
				payload, err := json.Marshal(lib.Message{
					Role: "user", Parts: []lib.Part{{Kind: "text", Text: "go"}}, MessageID: "msg-" + a.taskID,
					TaskID: a.taskID, ContextID: a.contextID,
				})
				if err != nil {
					return err
				}
				origin, err := lib.NewMessageEnvelope(gatewayParty, a.taskID, a.contextID, a.correlationID,
					payload, lib.WithTo(lib.Party{Session: a.cfg.Addressee()}))
				if err != nil {
					return err
				}
				// originSeq 0 begins consumeIn at stream sequence 1 without
				// publishing the submission through the proxy first, so the
				// first task publish through the proxy is runScript's working
				// status.
				out := a.runScript(context.Background(), origin, 0, &scriptRun{
					name: "ok", path: "/bin/sh", env: []string{"PATH=/usr/bin:/bin"}, timeout: 10 * time.Second,
				})
				return out.err
			},
			finals: 1, results: 1, statusState: lib.StateWorking, statuses: 1,
		},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			busURL := startBus(t)
			proxy, proxyURL := startBusProxy(t, busURL)
			session, taskID := "resend-otter", "task-resend-"+string(rune('a'+i))
			a := resendAdapter(t, proxyURL, session, taskID)
			before := a.c.Conn().Stats().Reconnects

			proxy.loseAt.Store(1)
			took, err := timed(func() error { return tc.publish(a) })

			if got := proxy.lost.Load(); got != 1 {
				t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
			}
			if err != nil {
				t.Fatalf("publish returned %v after %s although the stream stored the event", err, took)
			}
			if took >= resendWithin {
				t.Fatalf("publish took %s, want under %s", took, resendWithin)
			}
			if after := a.c.Conn().Stats().Reconnects; after == before {
				t.Fatalf("the client never reconnected (%d reconnects): the ack was not lost to a disconnect", after)
			}
			if got := storedFinals(t, busURL, session, taskID); got != tc.finals {
				t.Fatalf("the stream holds %d terminal events, want exactly %d", got, tc.finals)
			}
			if got := len(storedResults(t, busURL, session, taskID)); got != tc.results {
				t.Fatalf("the stream holds %d result chunks, want exactly %d", got, tc.results)
			}
			if tc.statusState != "" {
				if got := storedStatuses(t, busURL, session, taskID, tc.statusState); got != tc.statuses {
					t.Fatalf("the stream holds %d %s status events, want exactly %d", got, tc.statusState, tc.statuses)
				}
			}
		})
	}
}

// A connection that closes for good with the terminal's ack pending is
// rebuilt by the lib client, and the terminal is sent again on the new
// connection: each attempt takes the client's current handle, and a closed
// connection is a reason to resend, not to fail.
func TestATerminalWhoseConnectionClosesIsSentAgainOnTheRebuiltOne(t *testing.T) {
	busURL := startBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	session, taskID := "resend-heron", "task-resend-closed"
	a := resendAdapter(t, proxyURL, session, taskID)
	first := a.c.Conn()
	// A terminal close, as nats.go makes one when it gives up on a
	// connection: the pending request fails with nats.ErrConnectionClosed.
	proxy.cut = first.Close

	proxy.loseAt.Store(1)
	took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

	if got := proxy.lost.Load(); got != 1 {
		t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
	}
	if err != nil {
		t.Fatalf("terminal publish returned %v after %s although the stream stored the event", err, took)
	}
	if took >= resendWithin {
		t.Fatalf("terminal publish took %s, want under %s", took, resendWithin)
	}
	if !first.IsClosed() || a.c.Conn() == first {
		t.Fatalf("the first connection closed=%v and is still the client's=%v: want it closed and replaced",
			first.IsClosed(), a.c.Conn() == first)
	}
	if got := storedFinals(t, busURL, session, taskID); got != 1 {
		t.Fatalf("the stream holds %d terminal events, want exactly 1", got)
	}
}

// On the replicated bus a default install runs, a resend is still one
// stored event and a success: when the first copy is committed, the resend
// is acked as a duplicate; when the first copy is still being replicated,
// the stream answers "duplicate message id is in process" and the same
// envelope is sent again until it acks.
func TestAResendOnAReplicatedStreamIsStoredOnce(t *testing.T) {
	busURL := startReplicatedBus(t)
	session := "resend-stork"

	t.Run("the ack is lost after the first copy is committed", func(t *testing.T) {
		proxy, proxyURL := startBusProxy(t, busURL)
		taskID := "task-resend-r3-lost"
		a := resendAdapter(t, proxyURL, session, taskID)

		proxy.loseAt.Store(1)
		took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

		if got := proxy.lost.Load(); got != 1 {
			t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
		}
		if err != nil {
			t.Fatalf("terminal publish returned %v after %s although the stream stored the event", err, took)
		}
		if took >= resendWithin {
			t.Fatalf("terminal publish took %s, want under %s", took, resendWithin)
		}
		if got := storedFinals(t, busURL, session, taskID); got != 1 {
			t.Fatalf("the stream holds %d terminal events, want exactly 1", got)
		}
	})

	t.Run("the first copy is still being replicated", func(t *testing.T) {
		// The twin is in process only until a second replica has it, which
		// on a loaded host can be before the server reads the publish
		// behind it. Such a try proves nothing about the in-process answer,
		// so the case is tried again on a new task until the stream gives
		// that answer.
		for try := 1; try <= inProcessTries; try++ {
			proxy, proxyURL := startBusProxy(t, busURL)
			taskID := fmt.Sprintf("task-resend-r3-inflight-%d", try)
			a := resendAdapter(t, proxyURL, session, taskID)

			proxy.twinNext.Store(true)
			took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

			if got := proxy.twinned.Load(); got != 1 {
				t.Fatalf("the proxy wrote %d twins, want 1: the publish never crossed it", got)
			}
			if err != nil {
				t.Fatalf("terminal publish returned %v after %s although the stream stored the event", err, took)
			}
			if took >= resendWithin {
				t.Fatalf("terminal publish took %s, want under %s", took, resendWithin)
			}
			if got := storedFinals(t, busURL, session, taskID); got != 1 {
				t.Fatalf("the stream holds %d terminal events, want exactly 1", got)
			}
			// The adapter's own publishes: two or more when the stream
			// refused the first as in process and acked a later one.
			if proxy.pubs.Load() >= 2 {
				return
			}
		}
		t.Fatalf("the stream acked the publish behind the twin in each of %d tries: the first copy was never in process", inProcessTries)
	})

	t.Run("the publish begins while the client is disconnected", func(t *testing.T) {
		publishBegunWhileDisconnected(t, busURL, session, "task-resend-r3-buffered")
	})
}

// A terminal begun while the client is disconnected waits for the
// connection and is published once. Taken into nats.go's reconnect buffer
// it would be flushed on reconnect, and a resend on the renewed connection
// would put a second copy behind it.
func TestAPublishBegunWhileDisconnectedIsSentOnce(t *testing.T) {
	publishBegunWhileDisconnected(t, startBus(t), "resend-crane", "task-resend-buffered")
}

// publishBegunWhileDisconnected begins a terminal on a disconnected client,
// lets the client reconnect, and fails unless the terminal succeeded with
// one publish and one stored event.
func publishBegunWhileDisconnected(t *testing.T, busURL, session, taskID string) {
	t.Helper()
	proxy, proxyURL := startBusProxy(t, busURL)
	begun := make(chan struct{})
	a := resendAdapter(t, proxyURL, session, taskID, func(cfg *Config) {
		cfg.panicSeam = func(point, _ string) {
			if point == seamFinalize {
				close(begun)
			}
		}
	})
	disconnect(t, proxy, a)
	// A slow ack, so that a publish taken into the reconnect buffer and
	// flushed is still unanswered when the renewed connection is noticed:
	// the case in which a resend would double it.
	proxy.slowAcks.Store(true)

	type outcome struct {
		err  error
		took time.Duration
	}
	done := make(chan outcome, 1)
	go func() {
		took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })
		done <- outcome{err, took}
	}()
	<-begun
	proxy.shut.Store(false)
	out := <-done

	if out.err != nil {
		t.Fatalf("terminal publish returned %v after %s", out.err, out.took)
	}
	if out.took >= resendWithin {
		t.Fatalf("terminal publish took %s, want under %s", out.took, resendWithin)
	}
	if got := proxy.pubs.Load(); got != 1 {
		t.Fatalf("the adapter published %d times, want exactly 1", got)
	}
	if got := storedFinals(t, busURL, session, taskID); got != 1 {
		t.Fatalf("the stream holds %d terminal events, want exactly 1", got)
	}
}

// A result of several chunks that loses the ack of a middle chunk sends that
// chunk again and carries on: the stream holds each chunk once, in order.
// The chunks go through publishArtifactPartsAcked, the call publishResult
// makes for each, and not through publishResult: a result of three real
// chunks is over half a megabyte, and its scrub alone takes the race
// detector some twenty seconds.
func TestAResultThatLosesAMiddleChunksAckKeepsItsChunksInOrder(t *testing.T) {
	busURL := startBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	session, taskID := "resend-egret", "task-resend-chunks"
	a := resendAdapter(t, proxyURL, session, taskID)
	chunks := []string{"first chunk, ", "second chunk, ", "third chunk"}

	proxy.loseAt.Store(2)
	ctx, cancel := context.WithTimeout(context.Background(), terminalPublishTimeout)
	defer cancel()
	took, err := timed(func() error {
		for i, chunk := range chunks {
			if err := a.publishArtifactPartsAcked(ctx, lib.ArtifactResult, []lib.Part{{Kind: "text", Text: chunk}},
				i > 0, i == len(chunks)-1); err != nil {
				return fmt.Errorf("chunk %d: %w", i, err)
			}
		}
		return nil
	})

	if got := proxy.lost.Load(); got != 1 {
		t.Fatalf("the proxy lost %d acks, want 1: the second chunk never crossed it", got)
	}
	if err != nil {
		t.Fatalf("the result's chunks returned %v after %s", err, took)
	}
	if took >= resendWithin {
		t.Fatalf("the result's chunks took %s, want under %s", took, resendWithin)
	}
	stored := storedResults(t, busURL, session, taskID)
	if len(stored) != len(chunks) {
		t.Fatalf("the stream holds %d result chunks, want exactly %d", len(stored), len(chunks))
	}
	for i, c := range stored {
		if c.Append != (i > 0) || c.LastChunk != (i == len(chunks)-1) {
			t.Fatalf("chunk %d has append=%v lastChunk=%v: the chunks are out of order", i, c.Append, c.LastChunk)
		}
		if len(c.Artifact.Parts) != 1 || c.Artifact.Parts[0].Text != chunks[i] {
			t.Fatalf("chunk %d holds %+v, want the text %q", i, c.Artifact.Parts, chunks[i])
		}
	}
}

// A publish no stream answers is sent again after a pause, inside the
// budget, until one does. The stream that is not there yet stands in for a
// replicated stream with no leader: both leave the publish with no
// responder, and nats.go gives up on it after two retries of its own.
func TestAPublishNoStreamAnswersIsSentAgainUntilOneDoes(t *testing.T) {
	busURL := startBareBus(t)
	proxy, proxyURL := startBusProxy(t, busURL)
	session, taskID := "resend-ibis", "task-resend-leaderless"
	a := resendAdapter(t, proxyURL, session, taskID)

	done := make(chan error, 1)
	start := time.Now()
	go func() { done <- a.finalize(lib.StateCompleted, "", "") }()
	// One attempt is the publish and nats.go's two retries of it: after the
	// third no-responders answer the attempt has failed.
	answered := func() bool { return proxy.noResponders.Load() >= 3 }
	ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
	defer cancel()
	if err := awaitBus(ctx, answered); err != nil {
		t.Fatalf("waiting for the bus to answer that no stream took the publish: %v", err)
	}
	createTasksStream(t, busURL, 1)
	err := <-done
	took := time.Since(start).Round(time.Millisecond)

	if err != nil {
		t.Fatalf("terminal publish returned %v after %s, want it sent again once the stream answered", err, took)
	}
	if took >= resendWithin {
		t.Fatalf("terminal publish took %s, want under %s", took, resendWithin)
	}
	if got := storedFinals(t, busURL, session, taskID); got != 1 {
		t.Fatalf("the stream holds %d terminal events, want exactly 1", got)
	}
}

// recordHook is a slog handler that calls hook with each record's message.
type recordHook struct {
	slog.Handler
	hook func(msg string)
}

func (h recordHook) Handle(ctx context.Context, r slog.Record) error {
	h.hook(r.Message)
	return h.Handler.Handle(ctx, r)
}

// What a publish returns when its budget ends: the context's error, with
// what the last attempt met.
func TestAPublishWhoseBudgetEndsSaysWhatItMet(t *testing.T) {
	terminal := func(t *testing.T, a *adapter) (string, *lib.Envelope) {
		t.Helper()
		env, err := a.exec.StatusEnvelope(lib.StateCompleted, true)
		if err != nil {
			t.Fatalf("terminal envelope: %v", err)
		}
		return lib.TaskEventsSubject(a.cfg.Addressee(), a.taskID), env
	}

	t.Run("no connection to publish on", func(t *testing.T) {
		busURL := startBus(t)
		proxy, proxyURL := startBusProxy(t, busURL)
		a := resendAdapter(t, proxyURL, "resend-rail", "task-resend-offline")
		subject, env := terminal(t, a)
		disconnect(t, proxy, a)

		ctx, cancel := context.WithTimeout(context.Background(), 10*resendConnPoll)
		defer cancel()
		err := a.publishAcked(ctx, subject, env)

		if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "no connection to publish on") {
			t.Fatalf("publish returned %v, want the deadline and that there was no connection to publish on", err)
		}
		if got := proxy.pubs.Load(); got != 0 {
			t.Fatalf("the adapter published %d times while disconnected, want 0", got)
		}
	})

	// endAtTheFirstResend makes an adapter's logger end the budget when the
	// adapter says a publish was not acked. The publish's own goroutine
	// writes that line, after the attempt has returned and before it waits
	// or sends again, so the budget ends between two attempts and at no
	// other point.
	endAtTheFirstResend := func(end context.CancelFunc) func(*Config) {
		return func(cfg *Config) {
			cfg.Logger = slog.New(recordHook{slog.Default().Handler(), func(msg string) {
				if strings.HasPrefix(msg, "publish was not acked") {
					end()
				}
			}})
		}
	}

	t.Run("the ack is lost to a renewed connection and the budget ends before the resend", func(t *testing.T) {
		busURL := startBus(t)
		proxy, proxyURL := startBusProxy(t, busURL)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a := resendAdapter(t, proxyURL, "resend-rail", "task-resend-late", endAtTheFirstResend(cancel))
		subject, env := terminal(t, a)

		proxy.loseAt.Store(1)
		took, err := timed(func() error { return a.publishAcked(ctx, subject, env) })

		if got := proxy.lost.Load(); got != 1 {
			t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
		}
		if !errors.Is(err, errAckLostToRenewal) || !errors.Is(err, context.Canceled) {
			t.Fatalf("publish returned %v after %s, want the ack lost to a renewed connection and the budget's end", err, took)
		}
		if want := "publish " + subject + ": " + errAckLostToRenewal.Error() + " (the budget ended before the stream acked a resend: context canceled)"; err.Error() != want {
			t.Fatalf("publish returned %q, want %q", err, want)
		}
		if got := proxy.pubs.Load(); got != 1 {
			t.Fatalf("the adapter published %d times, want 1: the budget ended before the resend", got)
		}
	})

	t.Run("the connection closes and no connection comes back", func(t *testing.T) {
		busURL := startBus(t)
		proxy, proxyURL := startBusProxy(t, busURL)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a := resendAdapter(t, proxyURL, "resend-rail", "task-resend-closed-gone", endAtTheFirstResend(cancel))
		subject, env := terminal(t, a)
		first := a.c.Conn()
		// Shut first, so the lib client's rebuild finds no bus to dial.
		proxy.cut = func() {
			proxy.shut.Store(true)
			first.Close()
		}

		proxy.loseAt.Store(1)
		took, err := timed(func() error { return a.publishAcked(ctx, subject, env) })

		if got := proxy.lost.Load(); got != 1 {
			t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
		}
		if !errors.Is(err, nats.ErrConnectionClosed) || !errors.Is(err, context.Canceled) {
			t.Fatalf("publish returned %v after %s, want the closed connection and the budget's end", err, took)
		}
		if !strings.Contains(err.Error(), "the budget ended before the stream acked a resend") {
			t.Fatalf("publish returned %q, want it to say the budget ended before a resend was acked", err)
		}
		if took >= resendWithin {
			t.Fatalf("publish took %s, want under %s", took, resendWithin)
		}
	})
}

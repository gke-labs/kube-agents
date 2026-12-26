package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/busproxy"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// resendWithin is how soon a publish that had to be sent again has to
// return. The resend leaves as soon as the client is connected again, a few
// hundred milliseconds on a loaded runner; the unfixed publish waits out
// terminalPublishTimeout. Half the budget tells the two apart with room for
// a slow reconnect.
const resendWithin = terminalPublishTimeout / 2

// resendTestWait bounds each wait a test makes for something the bus or the
// adapter does on its own. Reaching it is a failure, never a pass.
const resendTestWait = busproxy.Wait

// ackLostToRenewal is what lib says an attempt met when its connection
// dropped and came back before the ack.
const ackLostToRenewal = "the connection dropped and came back before the ack"

// inProcessTries is how many times the replicated-stream test puts an
// uncommitted twin ahead of a publish before it gives up on the stream
// answering that the twin is in process.
const inProcessTries = 10

// ackLatency is how long a proxy with SlowAcks holds a publish ack: several
// reads of the connection's state by a waiting publish (resendConnPoll), so
// a publish that would be sent again on a renewed connection is, before its
// ack arrives.
const ackLatency = 5 * resendConnPoll

// replicatedReplayPublishes is how many acked terminal publishes the
// replicated-stream replay regression test checks back-to-back, placing
// single-replica ordered consumers across all three servers in the cluster.
const (
	replicatedReplayPublishes      = 25
	replicatedReplaySession        = "resend-pelican"
	replicatedReplayTaskPrefix     = "task-resend-r3-replay-"
	replicatedReplayNoRespTask     = "task-resend-r3-replay-503"
	replicatedReplayLaggingTask    = "task-resend-r3-replay-lag"
	replicatedReplayCancelTask     = "task-resend-r3-replay-cancel"
	replicatedReplayLaggingCommits = 2
	replicatedReplayConsumerPoll   = time.Second
	tasksConsumerPullPrefix        = "$JS.API.CONSUMER.MSG.NEXT.TASKS."
	missTasksStreamInfoSubject     = "$JS.API.STREAM.INFO.TASKS"
	missTasksSubjectPrefix         = "a2a.tasks."
	missTasksProbeSubject          = "a2a.tasks.probe.miss"
	missProbeWildcard              = "probe.>"
	missProbePrefix                = "probe.miss."
	missProbeSubject               = "probe.miss.target"
	missFillerOnlySubject          = "______"
	missProbeOtherSubject          = "probe.other.payload"
	missProbeReply                 = "ok"
	missProbeHeader                = "X-Probe"
	missProbePUBPrefix             = "PUB "
	missProbeHPUBPrefix            = "HPUB "
)

// The bus and proxy come from internal/busproxy, shared with the lib tests.
type busProxy = busproxy.Proxy

func startBusProxy(t *testing.T, busURL string) (*busProxy, string) {
	t.Helper()
	p, proxyURL := busproxy.Start(t, busURL)
	p.AckLatency = ackLatency
	return p, proxyURL
}

func startBareBus(t *testing.T) string { t.Helper(); return busproxy.StartBareBus(t) }
func startBus(t *testing.T) string     { t.Helper(); return busproxy.StartBus(t) }
func startReplicatedBus(t *testing.T) string {
	t.Helper()
	return busproxy.StartReplicatedBus(t)
}
func createTasksStream(t *testing.T, busURL string, replicas int) {
	t.Helper()
	busproxy.CreateTasksStream(t, busURL, replicas)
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
	p.Shut.Store(true)
	p.DropAll()
	awaitResend(t, "the client to see its connection drop", func() bool { return !a.c.Connected() })
}

// storedFinals is how many terminal status-updates the stream holds for the
// task; storedStatuses is its non-final status-updates; storedResults is its
// result artifact-updates, in stream order.
func storedFinals(t *testing.T, busURL, session, taskID string) int {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), replayTimeout)
	defer cancel()
	finals, err := tryStoredFinals(ctx, busURL, session, taskID)
	if err != nil {
		t.Fatal(err)
	}
	return finals
}

func tryStoredFinals(ctx context.Context, busURL, session, taskID string) (int, error) {
	events, err := tryReplayEvents(ctx, busURL, session, taskID)
	if err != nil {
		return 0, err
	}
	finals := 0
	for _, env := range events {
		if env.Kind != lib.KindStatusUpdate {
			continue
		}
		var s lib.StatusUpdate
		if err := json.Unmarshal(env.Payload, &s); err != nil {
			return 0, fmt.Errorf("status payload: %w", err)
		}
		if s.Final {
			finals++
		}
	}
	return finals, nil
}

type storedFinalsResult struct {
	finals int
	err    error
}

// startLaggingStoredFinals pins replayStreamHorizonHook for taskID's subject
// and runs tryStoredFinals in a background goroutine under a cancellable child
// of parent. The returned stop function cancels that context, waits for the
// goroutine to exit, and clears replayStreamHorizonHook without racing.
func startLaggingStoredFinals(t *testing.T, parent context.Context, busURL, session, taskID string, want int, horizon uint64) (func(), <-chan storedFinalsResult) {
	t.Helper()
	subject := lib.TaskEventsSubject(session, taskID)
	replayStreamHorizonHook = func(gotSubject string) (int, uint64, bool) {
		if gotSubject == subject {
			return want, horizon, true
		}
		return 0, 0, false
	}
	replayCtx, cancel := context.WithTimeout(parent, replayTimeout)
	done := make(chan storedFinalsResult, 1)
	exited := make(chan struct{})
	go func() {
		defer close(exited)
		finals, err := tryStoredFinals(replayCtx, busURL, session, taskID)
		done <- storedFinalsResult{finals: finals, err: err}
	}()
	var once sync.Once
	stop := func() {
		once.Do(func() {
			cancel()
			<-exited
			replayStreamHorizonHook = nil
		})
	}
	t.Cleanup(stop)
	return stop, done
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

			proxy.LoseAt.Store(1)
			took, err := timed(func() error { return tc.publish(a) })

			if got := proxy.Lost.Load(); got != 1 {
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
	proxy.Cut = first.Close

	proxy.LoseAt.Store(1)
	took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

	if got := proxy.Lost.Load(); got != 1 {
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

		proxy.LoseAt.Store(1)
		took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

		if got := proxy.Lost.Load(); got != 1 {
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

			proxy.TwinNext.Store(true)
			took, err := timed(func() error { return a.finalize(lib.StateCompleted, "", "") })

			if got := proxy.Twinned.Load(); got != 1 {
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
			if proxy.Pubs.Load() >= 2 {
				return
			}
		}
		t.Fatalf("the stream acked the publish behind the twin in each of %d tries: the first copy was never in process", inProcessTries)
	})

	t.Run("the publish begins while the client is disconnected", func(t *testing.T) {
		publishBegunWhileDisconnected(t, busURL, session, "task-resend-r3-buffered")
	})
}

// Immediately after an acked terminal publish on the three-replica TASKS
// stream, storedFinals sees the committed event even when replayEvents's
// one-replica ordered consumer crosses routes, meets a transient 503 No
// Responders on its first pull, or lands on a replica still behind the
// leader's committed horizon.
func TestReplayEventsReadsCommittedEventsOnAReplicatedStream(t *testing.T) {
	servers := busproxy.StartReplicatedBusServers(t)
	// Dial a server that is not the TASKS stream leader, so STREAM.INFO and
	// remote-placed ordered consumers cross cluster routes.
	busURL := servers[0].ClientURL()
	for _, s := range servers {
		if ga := s.GlobalAccount(); ga != nil && !ga.JetStreamIsStreamLeader(lib.TasksStream) {
			busURL = s.ClientURL()
			break
		}
	}

	t.Run("back-to-back acked terminals read from a follower server", func(t *testing.T) {
		for i := 1; i <= replicatedReplayPublishes; i++ {
			taskID := replicatedReplayTaskPrefix + strconv.Itoa(i)
			a := resendAdapter(t, busURL, replicatedReplaySession, taskID)
			if err := a.finalize(lib.StateCompleted, "", ""); err != nil {
				t.Fatalf("publish %d: terminal publish returned %v", i, err)
			}
			if got := storedFinals(t, busURL, replicatedReplaySession, taskID); got != 1 {
				t.Fatalf("publish %d: the stream holds %d terminal events right after publish ack, want 1", i, got)
			}
		}
	})

	t.Run("the first consumer pull hits a cross-route 503 No Responders", func(t *testing.T) {
		a := resendAdapter(t, busURL, replicatedReplaySession, replicatedReplayNoRespTask)
		if err := a.finalize(lib.StateCompleted, "", ""); err != nil {
			t.Fatalf("terminal publish returned %v", err)
		}
		proxy, proxyURL := startBusProxy(t, busURL)
		proxy.MissOnceOn = []byte(tasksConsumerPullPrefix)

		got := storedFinals(t, proxyURL, replicatedReplaySession, replicatedReplayNoRespTask)
		if proxy.MissedOnce.Load() != 1 || proxy.NoResponders.Load() < 1 {
			t.Fatalf("missed=%d noResponders=%d, want the first MSG.NEXT pull answered with 503",
				proxy.MissedOnce.Load(), proxy.NoResponders.Load())
		}
		if got != 1 {
			t.Fatalf("the stream holds %d terminal events after recovering from 503, want 1", got)
		}

		directNC, err := nats.Connect(busURL)
		if err != nil {
			t.Fatalf("direct connect: %v", err)
		}
		defer directNC.Close()
		directJS, err := jetstream.New(directNC)
		if err != nil {
			t.Fatalf("direct jetstream: %v", err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
		defer cancel()
		stream, err := directJS.Stream(ctx, lib.TasksStream)
		if err != nil {
			t.Fatalf("direct stream: %v", err)
		}

		for _, tc := range []struct {
			pattern         string
			subject         string
			subSubject      string
			withHeader      bool
			wantReplySubstr string
			checkStreamMsgs bool
		}{
			{pattern: missProbePrefix, subject: missProbeSubject, subSubject: missProbeWildcard},
			{pattern: missProbeSubject, subject: missProbeSubject, subSubject: missProbeWildcard},
			{pattern: missProbePUBPrefix + missProbePrefix, subject: missProbeSubject, subSubject: missProbeWildcard},
			{pattern: missProbePUBPrefix + missProbePrefix, subject: missProbeSubject, subSubject: missProbeWildcard, withHeader: true},
			{pattern: missProbeHPUBPrefix + missProbePrefix, subject: missProbeSubject, subSubject: missProbeWildcard, withHeader: true},
			{pattern: missFillerOnlySubject, subject: missFillerOnlySubject, subSubject: missFillerOnlySubject},
			{pattern: missTasksStreamInfoSubject, subject: missTasksStreamInfoSubject, wantReplySubstr: lib.TasksStream},
			{pattern: missProbePUBPrefix + missTasksSubjectPrefix, subject: missTasksProbeSubject, withHeader: true, wantReplySubstr: lib.TasksStream, checkStreamMsgs: true},
		} {
			func() {
				p, pURL := startBusProxy(t, busURL)
				p.MissOnceOn = []byte(tc.pattern)
				nc, err := nats.Connect(pURL)
				if err != nil {
					t.Fatalf("pattern %q connect: %v", tc.pattern, err)
				}
				defer nc.Close()
				if tc.subSubject != "" {
					sub, err := nc.Subscribe(tc.subSubject, func(m *nats.Msg) {
						_ = m.Respond([]byte(missProbeReply))
					})
					if err != nil {
						t.Fatalf("pattern %q subscribe: %v", tc.pattern, err)
					}
					defer func() { _ = sub.Unsubscribe() }()
				}
				if err := nc.Publish(missProbeOtherSubject, []byte(missProbePUBPrefix+tc.subject)); err != nil {
					t.Fatalf("pattern %q payload publish: %v", tc.pattern, err)
				}
				if err := nc.FlushTimeout(resendTestWait); err != nil {
					t.Fatalf("pattern %q flush: %v", tc.pattern, err)
				}
				if p.MissedOnce.Load() != 0 {
					t.Fatalf("pattern %q: non-publish SUB or payload consumed MissedOnce", tc.pattern)
				}
				var beforeMsgs uint64
				if tc.checkStreamMsgs {
					info, err := stream.Info(ctx)
					if err != nil {
						t.Fatalf("pattern %q stream info before miss: %v", tc.pattern, err)
					}
					beforeMsgs = info.State.Msgs
				}
				sendProbe := func() (*nats.Msg, error) {
					if tc.withHeader {
						msg := nats.NewMsg(tc.subject)
						msg.Header.Set(missProbeHeader, missProbeReply)
						return nc.RequestMsg(msg, resendTestWait)
					}
					return nc.Request(tc.subject, nil, resendTestWait)
				}
				if _, err := sendProbe(); !errors.Is(err, nats.ErrNoResponders) {
					t.Fatalf("pattern %q (hpub=%v) first request: got %v, want %v", tc.pattern, tc.withHeader, err, nats.ErrNoResponders)
				}
				if p.MissedOnce.Load() != 1 {
					t.Fatalf("pattern %q (hpub=%v): MissedOnce=%d after first request, want 1", tc.pattern, tc.withHeader, p.MissedOnce.Load())
				}
				if tc.checkStreamMsgs {
					info, err := stream.Info(ctx)
					if err != nil {
						t.Fatalf("pattern %q stream info after miss: %v", tc.pattern, err)
					}
					if info.State.Msgs != beforeMsgs {
						t.Fatalf("pattern %q stored %d stream messages on missed publish, want %d", tc.pattern, info.State.Msgs, beforeMsgs)
					}
				}
				reply, err := sendProbe()
				if err != nil {
					t.Fatalf("pattern %q (hpub=%v) second request: %v", tc.pattern, tc.withHeader, err)
				}
				if tc.wantReplySubstr != "" {
					if !strings.Contains(string(reply.Data), tc.wantReplySubstr) {
						t.Fatalf("pattern %q (hpub=%v) second request reply=%q, want substring %q", tc.pattern, tc.withHeader, string(reply.Data), tc.wantReplySubstr)
					}
				} else if string(reply.Data) != missProbeReply {
					t.Fatalf("pattern %q (hpub=%v) second request reply=%q, want %q", tc.pattern, tc.withHeader, string(reply.Data), missProbeReply)
				}
				if tc.checkStreamMsgs {
					if err := stream.Purge(ctx, jetstream.WithPurgeSubject(tc.subject)); err != nil {
						t.Fatalf("pattern %q purge probe subject: %v", tc.pattern, err)
					}
				}
			}()
		}
	})

	t.Run("the consumer replica lags behind the leader horizon when the pull starts", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), resendTestWait)
		defer cancel()

		nc, err := nats.Connect(busURL)
		if err != nil {
			t.Fatalf("connect: %v", err)
		}
		defer nc.Close()
		js, err := jetstream.New(nc)
		if err != nil {
			t.Fatalf("jetstream: %v", err)
		}
		stream, err := js.Stream(ctx, lib.TasksStream)
		if err != nil {
			t.Fatalf("stream: %v", err)
		}

		// Cancelling a parked replay before the terminal lands must join the
		// goroutine cleanly before clearing replayStreamHorizonHook, without
		// calling t.Fatalf off the subtest goroutine.
		cancelAdapter := resendAdapter(t, busURL, replicatedReplaySession, replicatedReplayCancelTask)
		if err := cancelAdapter.publishStatusAcked(ctx, lib.StateSubmitted); err != nil {
			t.Fatalf("cancel-case submitted publish returned %v", err)
		}
		cancelBefore, err := stream.Info(ctx)
		if err != nil {
			t.Fatalf("cancel-case stream info: %v", err)
		}
		cancelSubject := lib.TaskEventsSubject(replicatedReplaySession, replicatedReplayCancelTask)
		stopCanceled, canceledDone := startLaggingStoredFinals(
			t, ctx, busURL, replicatedReplaySession, replicatedReplayCancelTask,
			replicatedReplayLaggingCommits, cancelBefore.State.LastSeq+1,
		)
		defer stopCanceled()
		awaitConsumerDeliveredFirst(t, ctx, stream, cancelSubject)
		stopCanceled()
		if res := <-canceledDone; !errors.Is(res.err, context.Canceled) {
			t.Fatalf("canceled replay returned (%d, %v), want context.Canceled", res.finals, res.err)
		}

		a := resendAdapter(t, busURL, replicatedReplaySession, replicatedReplayLaggingTask)
		if err := a.publishStatusAcked(ctx, lib.StateSubmitted); err != nil {
			t.Fatalf("submitted publish returned %v", err)
		}
		beforeInfo, err := stream.Info(ctx)
		if err != nil {
			t.Fatalf("stream info: %v", err)
		}
		subject := lib.TaskEventsSubject(replicatedReplaySession, replicatedReplayLaggingTask)
		// Leader horizon already includes both submitted and the impending
		// terminal (LastSeq+1), while the replica holds only submitted so far.
		stop, done := startLaggingStoredFinals(
			t, ctx, busURL, replicatedReplaySession, replicatedReplayLaggingTask,
			replicatedReplayLaggingCommits, beforeInfo.State.LastSeq+1,
		)
		defer stop()

		// Wait until replayEvents's ordered consumer has delivered the single
		// submitted event currently on the replica (NumPending == 0 there) and
		// remains blocked waiting for the second committed event.
		awaitConsumerDeliveredFirst(t, ctx, stream, subject)
		select {
		case res := <-done:
			if res.err != nil {
				t.Fatalf("storedFinals failed before the lagging replica applied the terminal event: %v", res.err)
			}
			t.Fatalf("storedFinals returned %d before the lagging replica applied the terminal event", res.finals)
		default:
		}

		if err := a.finalize(lib.StateCompleted, "", ""); err != nil {
			t.Fatalf("terminal publish returned %v", err)
		}

		select {
		case res := <-done:
			if res.err != nil {
				t.Fatalf("storedFinals failed after the replica caught up: %v", res.err)
			}
			if res.finals != 1 {
				t.Fatalf("storedFinals returned %d after the replica caught up, want 1", res.finals)
			}
		case <-ctx.Done():
			t.Fatal("storedFinals did not finish after the lagging replica applied the terminal event")
		}
	})
}

func awaitConsumerDeliveredFirst(t *testing.T, ctx context.Context, stream jetstream.Stream, subject string) {
	t.Helper()
	awaitResend(t, "the ordered consumer to deliver the first event and wait for the second", func() bool {
		cctx, ccancel := context.WithTimeout(ctx, replicatedReplayConsumerPoll)
		defer ccancel()
		matched := false
		for info := range stream.ListConsumers(cctx).Info() {
			if info.Config.FilterSubject == subject && info.Delivered.Stream >= 1 {
				matched = true
			}
		}
		return matched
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
	proxy.SlowAcks.Store(true)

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
	proxy.Shut.Store(false)
	out := <-done

	if out.err != nil {
		t.Fatalf("terminal publish returned %v after %s", out.err, out.took)
	}
	if out.took >= resendWithin {
		t.Fatalf("terminal publish took %s, want under %s", out.took, resendWithin)
	}
	if got := proxy.Pubs.Load(); got != 1 {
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

	proxy.LoseAt.Store(2)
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

	if got := proxy.Lost.Load(); got != 1 {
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
	answered := func() bool { return proxy.NoResponders.Load() >= 3 }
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
		if got := proxy.Pubs.Load(); got != 0 {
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

		proxy.LoseAt.Store(1)
		took, err := timed(func() error { return a.publishAcked(ctx, subject, env) })

		if got := proxy.Lost.Load(); got != 1 {
			t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
		}
		if !strings.Contains(err.Error(), ackLostToRenewal) || !errors.Is(err, context.Canceled) {
			t.Fatalf("publish returned %v after %s, want the ack lost to a renewed connection and the budget's end", err, took)
		}
		if want := "publish " + subject + ": " + ackLostToRenewal + " (canceled before the stream acked a resend: context canceled)"; err.Error() != want {
			t.Fatalf("publish returned %q, want %q", err, want)
		}
		if got := proxy.Pubs.Load(); got != 1 {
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
		proxy.Cut = func() {
			proxy.Shut.Store(true)
			first.Close()
		}

		proxy.LoseAt.Store(1)
		took, err := timed(func() error { return a.publishAcked(ctx, subject, env) })

		if got := proxy.Lost.Load(); got != 1 {
			t.Fatalf("the proxy lost %d acks, want 1: the publish never crossed it", got)
		}
		if !errors.Is(err, nats.ErrConnectionClosed) || !errors.Is(err, context.Canceled) {
			t.Fatalf("publish returned %v after %s, want the closed connection and the budget's end", err, took)
		}
		if !strings.Contains(err.Error(), "canceled before the stream acked a resend") {
			t.Fatalf("publish returned %q, want it to say the budget ended before a resend was acked", err)
		}
		if took >= resendWithin {
			t.Fatalf("publish took %s, want under %s", took, resendWithin)
		}
	})
}

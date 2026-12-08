package authcallout

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

const (
	// reuseGrantTTL is the grant lifetime the reconnect test runs under, and
	// reuseIdleSpan how long its pod sits idle: long enough to cross the
	// expiry twice, jitter included.
	reuseGrantTTL = 3 * time.Second
	reuseIdleSpan = 8 * time.Second
	// reuseMinReauths is the pod's two connections, each re-authenticating
	// at least once inside reuseIdleSpan.
	reuseMinReauths = 2
	// reuseAttempts bounds how many turns the reconnect test sends looking
	// for one that completes. Under a three-second grant every party in the
	// fixture (the verifier and the gateway too) reconnects every few
	// seconds, so a turn whose capability check lands in one of those
	// reconnects could be rejected as "the verifier could not be reached".
	// The capability client now asks again for its reach window
	// (capability.DefaultReachWindow), which rides out one such reconnect;
	// the attempts and the gap below predate it and stay as margin. That is
	// the fixture's churn, not the pod's: what the test needs from every
	// turn is that the pod took it. So it does not show that a turn landing
	// inside the pod's own reconnect is never rejected; that is for the live
	// run past the real hour.
	reuseAttempts = 5
	// reuseRetryGap spaces those turns past one reconnect of the fixture's
	// verifier. Its connection takes nats.go's default reconnect wait before
	// it is back, and the pod takes a turn within milliseconds of the
	// submission, so turns sent back to back all land inside the same gap and
	// are all rejected (seen under -race: five rejections in 150ms, every one
	// inside one verifier outage). A gap longer than the wait puts each turn
	// in a different part of the verifier's connect cycle.
	reuseRetryGap = nats.DefaultReconnectWait + time.Second
	// reuseRunTimeout bounds each whole test.
	reuseRunTimeout = 120 * time.Second
	// verifierUnreachable is the rejection reason a capability check gives
	// when no verifier answered.
	verifierUnreachable = "the verifier could not be reached"
)

// podLeftItsLoop is in each line the adapter logs when it ends a reused
// session by itself, with no SIGTERM.
const podLeftItsLoop = "exiting so the next turn starts"

// waitFinalReadWithin bounds one read of waitFinal's poll. Short, so a request
// whose reply was lost in a reconnect costs little of the wait's deadline.
const waitFinalReadWithin = 3 * time.Second

// reusedPod runs the real adapter as a reused session pod under podA's
// session grants and returns its log and a stop that sends a SIGTERM after
// the last turn and checks the clean exit.
func reusedPod(t *testing.T, ctx context.Context, h *harness, firstTask string, firstSeq uint64) (*safeBuffer, func()) {
	t.Helper()
	logs := &safeBuffer{}
	runCtx, stop := context.WithCancel(ctx)
	type outcome struct {
		res workeradapter.Result
		err error
	}
	done := make(chan outcome, 1)
	go func() {
		res, err := workeradapter.Run(runCtx, workeradapter.Config{
			Driver:       stubCoreAgentDriver(),
			NATSURL:      h.url,
			BusTokenFile: tokenFile(t, tokenPodA),
			PodName:      podA,
			TaskID:       firstTask,
			Profile:      "chat",
			Session:      podA,
			Scope:        adapterScope,
			OriginSeq:    firstSeq,
			SessionReuse: true,
			HarnessCommand: harnessStub(t, `
echo '{"type":"init","session":"sess-reuse","model":"m"}'
read first || exit 1
echo '{"type":"result","text":"answered"}'
`),
			HarnessEnv:   os.Environ(),
			TaskDeadline: 30 * time.Second,
			KillGrace:    time.Second,
			Logger:       slog.New(slog.NewTextHandler(logs, nil)),
		})
		done <- outcome{res, err}
	}()
	return logs, func() {
		t.Helper()
		stop()
		select {
		case out := <-done:
			// The caller stops the pod once it has read the last turn's
			// final off the bus, which the adapter publishes before it goes
			// back to waiting. A SIGTERM in that gap ends the session loop
			// with the finished turn's Result, not the idle zero one: the
			// same clean exit, with the turn's terminal already published.
			idle := out.res == workeradapter.Result{}
			afterItsTurn := out.res == workeradapter.Result{State: lib.StateCompleted}
			if out.err != nil || (!idle && !afterItsTurn) {
				t.Errorf("SIGTERM after the last turn: %+v err=%v, want a zero Result or the completed turn's", out.res, out.err)
			}
			// A pod that left its session loop unasked returns the completed
			// turn's Result too, and says so in its log.
			if strings.Contains(logs.String(), podLeftItsLoop) {
				t.Errorf("the pod left its session loop by itself:\n%s", logs.String())
			}
		case <-time.After(30 * time.Second):
			t.Fatal("the adapter did not exit on SIGTERM after the last turn")
		}
	}
}

// A reused session pod takes its second task under exactly the grants it was
// minted at connect: the watcher it waits on is the origin consumer name with
// the `a2a.tasks.<pod>.*.in` filter the grant pins, and nothing about a
// second task asks for more. The server answers a refused CREATE with
// silence, so a watcher outside its grant shows up here as a second task that
// never completes; the log line the adapter writes on a permission violation
// is asserted absent too.
func TestAReusedSessionPodTakesItsNextTaskUnderItsOwnGrants(t *testing.T) {
	h := startHarness(t, sessionMap, sessionTokens())
	ctx, cancel := context.WithTimeout(context.Background(), reuseRunTimeout)
	defer cancel()
	provisionTasksStream(t, h)
	provisionCapBucket(t, h)
	startCapabilityVerifier(t, ctx, h)

	ref1 := mintAs(t, h, "task-reuse-1", podA, adapterScope)
	seq1 := submitAs(t, h, podA, "task-reuse-1", "first turn", &ref1)
	logs, stop := reusedPod(t, ctx, h, "task-reuse-1", seq1)

	if st, why := waitFinal(t, h, podA, "task-reuse-1"); st != lib.StateCompleted {
		t.Fatalf("task-reuse-1 ended %s: %s", st, why)
	}
	ref2 := mintAs(t, h, "task-reuse-2", podA, adapterScope)
	submitAs(t, h, podA, "task-reuse-2", "second turn", &ref2)
	if st, why := waitFinal(t, h, podA, "task-reuse-2"); st != lib.StateCompleted {
		t.Fatalf("task-reuse-2 ended %s: %s", st, why)
	}
	stop()
	if strings.Contains(logs.String(), "the bus refused this session") {
		t.Errorf("the bus refused something the reused pod asked for:\n%s", logs.String())
	}
}

// A long-lived pod outlives the JWT its connections were issued: the server
// closes each at the grant TTL (an hour less jitter in an install) and the
// client re-authenticates with the pod's token, re-read from its file. The
// grant TTL is cut to seconds and the pod left idle past it twice; it must
// still take the next turn, and run one through.
func TestAReusedSessionPodTakesTurnsAcrossItsGrantExpiry(t *testing.T) {
	var reviews atomic.Int64
	// The re-authentications are counted as the TokenReviews they cause,
	// and the validator would otherwise answer a second presentation of
	// the pod's token inside 30s from memory, uncounted.
	h := startHarness(t, sessionMap, sessionTokens(), withGrantTTL(reuseGrantTTL), withoutReviewCache(),
		watchingTokenReviews(func(token string) func() {
			if token == tokenPodA {
				reviews.Add(1)
			}
			return func() {}
		}))
	ctx, cancel := context.WithTimeout(context.Background(), reuseRunTimeout)
	defer cancel()
	provisionTasksStream(t, h)
	provisionCapBucket(t, h)
	startCapabilityVerifier(t, ctx, h)
	gateway := gatewayConn(t, h)

	ref1 := mintAsOn(t, gateway, "task-expiry-1", podA, adapterScope)
	seq1 := submitAsOn(t, gateway, podA, "task-expiry-1", "first turn", &ref1)
	logs, stop := reusedPod(t, ctx, h, "task-expiry-1", seq1)
	if os.Getenv("DEBUG_REUSE") != "" {
		defer func() { t.Log(logs.String()) }()
	}
	waitFinalOn(t, gateway, podA, "task-expiry-1")

	before := reviews.Load()
	time.Sleep(reuseIdleSpan)
	// Each re-authentication is one TokenReview of the pod's own token, which
	// no other party in the fixture presents. The pod's two connections
	// crossing the expiry at least once each is what makes this test about
	// reconnecting rather than about a connection that happened to last.
	if got := reviews.Load() - before; got < reuseMinReauths {
		t.Fatalf("%d re-authentications while idle past the grant TTL, want at least %d: the reconnect never happened", got, reuseMinReauths)
	}

	completed := false
	for i := 2; i <= reuseAttempts+1 && !completed; i++ {
		task := fmt.Sprintf("task-expiry-%d", i)
		ref := mintAsOn(t, gateway, task, podA, adapterScope)
		submitAsOn(t, gateway, podA, task, "a turn after the expiry", &ref)
		st, why := waitFinalOn(t, gateway, podA, task)
		switch {
		case st == lib.StateCompleted:
			completed = true
		case st == lib.StateRejected && strings.Contains(why, verifierUnreachable):
			t.Logf("%s rejected during a fixture reconnect; sending another in %s", task, reuseRetryGap)
			time.Sleep(reuseRetryGap)
		default:
			t.Fatalf("%s ended %s: %s", task, st, why)
		}
	}
	if !completed {
		t.Fatalf("no turn completed in %d attempts after the grant expiry", reuseAttempts)
	}
	stop()
	if strings.Contains(logs.String(), "the bus refused this session") {
		t.Errorf("the bus refused something the reused pod asked for:\n%s", logs.String())
	}
}

// waitFinal polls the task's events, as the gateway, until a final is among
// them, and returns its state and status text.
//
// Every poll of one call reads over one gateway connection. A connection per poll, each
// kept until the test ends, is up to five more a second, and under the
// reconnect test's seconds-long grant every one of them re-authenticates
// every few seconds for the rest of the test, in the same callout queue as
// the pod. On a loaded host a new connect then outlasts its own grant or the
// callout's budget, and the test ends on the reader instead of on the pod
// (gke-labs#6284). That connection reconnects at its
// grant's expiry too, and a read that lands there loses its reply. Such a
// read fails, or comes back empty with no error, so either is read again
// rather than fatal: the reader is the observer here, and the deadline below
// is what fails a pod that never answers.
func waitFinal(t *testing.T, h *harness, addressee, taskID string) (lib.TaskState, string) {
	t.Helper()
	return waitFinalOn(t, gatewayConn(t, h), addressee, taskID)
}

func waitFinalOn(t *testing.T, gateway *nats.Conn, addressee, taskID string) (lib.TaskState, string) {
	t.Helper()
	var readErr error
	failedReads := 0
	deadline := time.Now().Add(60 * time.Second)
	for time.Now().Before(deadline) {
		events, err := readEventsOn(t, gateway, addressee, taskID, waitFinalReadWithin)
		if err != nil {
			readErr = err
			failedReads++
		}
		for _, e := range events {
			if e.Kind != lib.KindStatusUpdate {
				continue
			}
			var s lib.StatusUpdate
			if err := json.Unmarshal(e.Payload, &s); err != nil || !s.Final {
				continue
			}
			why := ""
			if s.Status.Message != nil && len(s.Status.Message.Parts) > 0 {
				why = s.Status.Message.Parts[0].Text
			}
			return s.Status.State, why
		}
		time.Sleep(200 * time.Millisecond)
	}
	t.Fatalf("%s never reached a final under the session's grants (%d reads of its events returned an error, the last: %v)", taskID, failedReads, readErr)
	return "", ""
}

// mintAsOn mints a task capability over a shared gateway connection, retrying
// under a fresh key if a publish loses its ack across the grant expiry.
func mintAsOn(t *testing.T, gateway *nats.Conn, taskID, delegate string, scope capability.Scope) capability.Ref {
	t.Helper()
	js, err := jetstream.New(gateway)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	minter := capability.NewMinter(js)
	var lastErr error
	for attempt := 1; attempt <= reuseAttempts; attempt++ {
		reqID := taskID
		if attempt > 1 {
			reqID = fmt.Sprintf("%s-%d", taskID, attempt)
		}
		ctx, cancel := context.WithTimeout(context.Background(), waitFinalReadWithin)
		ref, err := minter.Mint(ctx, reqID, capability.Entry{
			Tier:     capability.TierDeveloperTeam,
			Scope:    scope,
			Delegate: delegate,
		})
		cancel()
		if err == nil {
			return ref
		}
		lastErr = err
		time.Sleep(200 * time.Millisecond)
	}
	t.Fatalf("minting the task capability as the gateway: %v", lastErr)
	return capability.Ref{}
}

// submitAsOn publishes a task submission over a shared gateway connection
// with its envelopeId as the JetStream message id, retrying if the publish
// loses its ack across the grant expiry.
func submitAsOn(t *testing.T, gateway *nats.Conn, addressee, taskID, text string, ref *capability.Ref) uint64 {
	t.Helper()
	correlationID := "corr-" + taskID
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: text}},
		MessageID: "msg-" + correlationID, TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	opts := []lib.EnvelopeOption{lib.WithTo(lib.Party{Session: addressee})}
	if ref != nil {
		authority, err := json.Marshal(map[string]any{
			"grants": map[string]any{"capability": *ref},
		})
		if err != nil {
			t.Fatalf("authority block: %v", err)
		}
		opts = append(opts, lib.WithAuthority(authority))
	}
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "gateway", AgentType: "a2a-gateway"},
		taskID, "ctx-"+taskID, correlationID, payload, opts...)
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	raw, err := json.Marshal(env)
	if err != nil {
		t.Fatalf("marshal envelope: %v", err)
	}
	js, err := jetstream.New(gateway)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	subject := lib.TaskInSubject(addressee, taskID)
	var lastErr error
	for attempt := 1; attempt <= reuseAttempts; attempt++ {
		ctx, cancel := context.WithTimeout(context.Background(), waitFinalReadWithin)
		ack, err := js.Publish(ctx, subject, raw, jetstream.WithMsgID(env.EnvelopeID))
		cancel()
		if err == nil {
			if ack.Sequence == 0 {
				t.Fatalf("the server acked %s on %s with sequence 0", correlationID, subject)
			}
			return ack.Sequence
		}
		lastErr = err
		time.Sleep(200 * time.Millisecond)
	}
	t.Fatalf("publishing %s on %s: %v", correlationID, subject, lastErr)
	return 0
}

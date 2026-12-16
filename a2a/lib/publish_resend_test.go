package lib_test

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/busproxy"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The publish resend inside PublishAck under WithResend (gke-labs#8493),
// tested through a proxy that loses acks: any lib publisher can opt in, not
// the worker adapter alone (gke-labs#6284). The worker adapter's own tests cover the replicated
// stream, the reconnect buffer and result chunk order through it.

// resendGateway is the writer of the submissions these tests publish.
var resendGateway = lib.Party{Session: "gateway", AgentType: "a2a-gateway"}

// resendClient dials proxyURL with reconnects a few milliseconds apart, so a
// renewed connection comes back inside a test's patience.
func resendClient(t *testing.T, proxyURL string) *lib.Client {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), busproxy.Wait)
	defer cancel()
	c, err := lib.Connect(ctx, proxyURL, lib.WithNATSOptions(
		nats.CustomReconnectDelay(func(int) time.Duration { return 5 * time.Millisecond }),
	))
	if err != nil {
		t.Fatalf("connect through the proxy: %v", err)
	}
	t.Cleanup(c.Close)
	return c
}

// submission is a message to session on its task's `…in`, as the gateway
// publishes one.
func submission(t *testing.T, session, taskID string) (string, *lib.Envelope) {
	t.Helper()
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: "go"}}, MessageID: "msg-" + taskID,
		TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatalf("marshal message: %v", err)
	}
	env, err := lib.NewMessageEnvelope(resendGateway, taskID, "ctx-"+taskID, "corr-"+taskID,
		payload, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	return lib.TaskInSubject(session, taskID), env
}

// storedOn is how many messages stream holds on subject, and the sequence of
// the newest message in the stream.
func storedOn(t *testing.T, busURL, stream, subject string) (count, lastSeq uint64) {
	t.Helper()
	nc, err := nats.Connect(busURL)
	if err != nil {
		t.Fatalf("connect to read the stream: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), busproxy.Wait)
	defer cancel()
	s, err := js.Stream(ctx, stream)
	if err != nil {
		t.Fatalf("stream %s: %v", stream, err)
	}
	info, err := s.Info(ctx, jetstream.WithSubjectFilter(subject))
	if err != nil {
		t.Fatalf("stream %s info: %v", stream, err)
	}
	return info.State.Subjects[subject], info.State.LastSeq
}

// drop shuts the proxy and drops c's connection, and returns once c has seen
// it go.
func drop(t *testing.T, p *busproxy.Proxy, c *lib.Client) {
	t.Helper()
	p.Shut.Store(true)
	p.DropAll()
	busproxy.Await(t, "the client to see its connection drop", func() bool { return !c.Connected() })
}

// A publish whose ack is lost to a dropped connection is sent again on the
// reconnected one with the same message id: the call succeeds, reports the
// resend's duplicate ack, and the stream holds one copy.
func TestAPublishWhoseAckIsLostIsSentAgainAndStoredOnce(t *testing.T) {
	t.Parallel()
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-otter", "task-resend-lost")

	proxy.LoseAt.Store(1)
	ctx, cancel := context.WithTimeout(context.Background(), busproxy.Wait)
	defer cancel()
	seq, dup, err := c.PublishAck(ctx, subject, env, lib.WithResend())

	if err != nil {
		t.Fatalf("publish returned %v, want the resend acked", err)
	}
	if got := proxy.Lost.Load(); got != 1 {
		t.Fatalf("the proxy lost %d acks, want 1", got)
	}
	if got := proxy.Pubs.Load(); got != 2 {
		t.Fatalf("the client published %d times, want 2: the lost one and its resend", got)
	}
	if !dup {
		t.Fatal("the resend's ack is not a duplicate: the resend did not carry the first copy's message id")
	}
	if count, last := storedOn(t, busURL, lib.TasksStream, subject); count != 1 || seq != last {
		t.Fatalf("the stream holds %d copies (last sequence %d) and the publish named %d, want 1 copy at the named sequence", count, last, seq)
	}
}

// A connection that never comes back within the publish limit ends the
// publish with an error naming the limit, after no attempt, and leaves
// nothing in the reconnect buffer: when the bus does come back, nothing of
// this publish arrives.
func TestAPublishWhoseConnectionNeverReturnsEndsNamingTheLimitWithNothingBuffered(t *testing.T) {
	const limit = 300 * time.Millisecond
	lib.SetPublishResendLimit(t, limit)
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-lynx", "task-resend-gone")
	drop(t, proxy, c)

	start := time.Now()
	_, _, err := c.PublishAck(context.Background(), subject, env, lib.WithResend())
	took := time.Since(start)

	if n, berr := c.Conn().Buffered(); berr != nil || n != 0 {
		t.Errorf("the reconnect buffer holds %d bytes (%v), want 0", n, berr)
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("publish returned %v after %s, want the limit's deadline", err, took)
	} else if want := "no connection to publish on within the publish limit (" + limit.String(); !strings.Contains(err.Error(), want) {
		t.Errorf("publish returned %q, want it to name the limit: %q", err, want)
	}
	if took < limit || took > limit+busproxy.Wait/4 {
		t.Errorf("publish took %s, want about the %s limit", took, limit)
	}

	proxy.Shut.Store(false)
	busproxy.Await(t, "the client to reconnect", c.Connected)
	// A flush round-trips the connection: anything buffered was written
	// before the server answers it.
	if err := c.Conn().Flush(); err != nil {
		t.Fatalf("flush: %v", err)
	}
	if got := proxy.Pubs.Load(); got != 0 {
		t.Errorf("the client published %d times, want 0", got)
	}
	if count, _ := storedOn(t, busURL, lib.TasksStream, subject); count != 0 {
		t.Errorf("the stream holds %d copies after the bus came back, want 0", count)
	}
}

// A publish waiting for a connection on a client that is shut down ends at
// once, saying so, rather than waiting out the limit.
func TestAPublishOnAClientShutDownEndsAtOnce(t *testing.T) {
	t.Parallel()
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-wren", "task-resend-shutdown")
	drop(t, proxy, c)

	done := make(chan error, 1)
	go func() {
		_, _, err := c.PublishAck(context.Background(), subject, env, lib.WithResend())
		done <- err
	}()
	time.Sleep(5 * lib.PublishConnPoll) // the publish is waiting for a connection
	select {
	case err := <-done:
		t.Fatalf("publish returned %v before the client shut down, want it waiting for a connection", err)
	default:
	}
	c.Close()

	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "the client is shutting down") {
			t.Fatalf("publish returned %v, want that the client is shutting down", err)
		}
	case <-time.After(busproxy.Wait):
		t.Fatal("the publish was still waiting after the client shut down")
	}
}

// A dispatch stop whose ack is lost is sent again with the id it was first
// sent with, and the stream stores it once.
func TestADispatchStopWhoseAckIsLostIsStoredOnce(t *testing.T) {
	t.Parallel()
	busURL := busproxy.StartBareBus(t)
	createDispatchStops(t, busURL)
	proxy, proxyURL := busproxy.StartWatching(t, busURL, lib.DispatchStopPrefix, lib.DispatchStopStream)
	c := resendClient(t, proxyURL)

	proxy.LoseAt.Store(1)
	ctx, cancel := context.WithTimeout(context.Background(), busproxy.Wait)
	defer cancel()
	if err := c.PublishDispatchStop(ctx, "resend-profile", "task-resend-stop"); err != nil {
		t.Fatalf("dispatch stop returned %v, want the resend acked", err)
	}
	if got := proxy.Lost.Load(); got != 1 {
		t.Fatalf("the proxy lost %d acks, want 1", got)
	}
	if got := proxy.Pubs.Load(); got != 2 {
		t.Fatalf("the client published %d times, want 2: the lost one and its resend", got)
	}
	// One record per subject is kept, so a second copy would replace the
	// first rather than add to it: the last sequence says how many were
	// stored.
	subject := lib.DispatchStopSubject("resend-profile", "task-resend-stop")
	if count, last := storedOn(t, busURL, lib.DispatchStopStream, subject); count != 1 || last != 1 {
		t.Fatalf("the stream holds %d records, last sequence %d, want 1 record stored once", count, last)
	}
}

// createDispatchStops creates the stop stream as the operator provisions it:
// one record per subject.
func createDispatchStops(t *testing.T, busURL string) {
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
	ctx, cancel := context.WithTimeout(context.Background(), busproxy.Wait)
	defer cancel()
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{
		Name:              lib.DispatchStopStream,
		Subjects:          []string{lib.DispatchStopPrefix + ">"},
		Retention:         jetstream.LimitsPolicy,
		MaxMsgsPerSubject: 1,
		MaxAge:            24 * time.Hour,
		Duplicates:        2 * time.Minute,
	}); err != nil {
		t.Fatalf("create %s: %v", lib.DispatchStopStream, err)
	}
}

// A publish no stream answers returns at once, as before the resend, even
// under WithResend: it is also what a stream that is not provisioned looks
// like, and callers report that as the bus failing. Only a caller that also
// passes ResendOnNoResponders waits for a stream to answer.
func TestAPublishNoStreamAnswersReturnsAtOnceUnlessTheCallerAsks(t *testing.T) {
	// Serial: it asserts an upper bound on elapsed time, which parallel load can stretch.
	busURL := busproxy.StartBareBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-tapir", "task-resend-nostream")

	// One jetstream publish (no options), which itself tries again on no
	// responders a couple of times a quarter second apart: the baseline.
	if _, _, err := c.PublishAck(context.Background(), subject, env); !errors.Is(err, jetstream.ErrNoStreamResponse) {
		t.Fatalf("publish without resend returned %v, want no stream response", err)
	}
	once := proxy.Pubs.Load()

	start := time.Now()
	_, _, err := c.PublishAck(context.Background(), subject, env, lib.WithResend())
	took := time.Since(start)

	if !errors.Is(err, jetstream.ErrNoStreamResponse) {
		t.Fatalf("publish returned %v, want no stream response", err)
	}
	if took > 2*time.Second {
		t.Fatalf("publish took %s, want it back as soon as one jetstream publish", took)
	}
	if got := proxy.Pubs.Load() - once; got != once {
		t.Fatalf("the client published %d times, want %d, as one jetstream publish does", got, once)
	}

	before := proxy.Pubs.Load()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_, _, err = c.PublishAck(ctx, subject, env, lib.WithResend(), lib.ResendOnNoResponders())
	if !errors.Is(err, jetstream.ErrNoStreamResponse) || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("publish under ResendOnNoResponders returned %v, want no stream response until the deadline", err)
	}
	if got := proxy.Pubs.Load() - before; got <= once {
		t.Fatalf("the opted-in publish sent %d times, want more than one jetstream publish (%d)", got, once)
	}
}

// Without WithResend a publish is one attempt, as before: a publish whose ack
// is lost fails, and its id is not sent again.
func TestAPublishWithoutWithResendIsOneAttempt(t *testing.T) {
	t.Parallel()
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-newt", "task-resend-once")

	proxy.LoseAt.Store(1)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, _, err := c.PublishAck(ctx, subject, env)

	if err == nil {
		t.Fatal("publish succeeded, want the lost ack's error")
	}
	if got := proxy.Lost.Load(); got != 1 {
		t.Fatalf("the proxy lost %d acks, want 1", got)
	}
	busproxy.Await(t, "the client to reconnect", c.Connected)
	if got := proxy.Pubs.Load(); got != 1 {
		t.Fatalf("the client published %d times, want 1", got)
	}
}

// An attempt of a publish with no deadline that the stream never answers, on
// a connection that stays up, ends after jetstream's default request timeout
// as it did before the resend, not after the whole publish limit.
func TestAnUnansweredPublishWithNoDeadlineEndsAtTheAttemptTimeout(t *testing.T) {
	// Serial: it asserts an upper bound on elapsed time, which parallel load can stretch.
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-ibis", "task-resend-unanswered")

	proxy.SwallowAcks.Store(true)
	start := time.Now()
	_, _, err := c.PublishAck(context.Background(), subject, env, lib.WithResend())
	took := time.Since(start)

	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("publish returned %v after %s, want the attempt's deadline", err, took)
	}
	if took < 4*time.Second || took > 15*time.Second {
		t.Fatalf("publish took %s, want about 5s", took)
	}
	if got := proxy.Pubs.Load(); got != 1 {
		t.Fatalf("the client published %d times, want 1", got)
	}
}

// A caller that cancels a publish waiting for a connection gets an error that
// says it was canceled, not that a limit ran out.
func TestAPublishCanceledWhileWaitingSaysSo(t *testing.T) {
	t.Parallel()
	busURL := busproxy.StartBus(t)
	proxy, proxyURL := busproxy.Start(t, busURL)
	c := resendClient(t, proxyURL)
	subject, env := submission(t, "resend-mole", "task-resend-canceled")
	drop(t, proxy, c)

	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(5*lib.PublishConnPoll, cancel)
	_, _, err := c.PublishAck(ctx, subject, env, lib.WithResend())

	if !errors.Is(err, context.Canceled) || !strings.Contains(err.Error(), "canceled while waiting for a connection") {
		t.Fatalf("publish returned %v, want that it was canceled while waiting for a connection", err)
	}
	if got := proxy.Pubs.Load(); got != 0 {
		t.Fatalf("the client published %d times, want 0", got)
	}
}

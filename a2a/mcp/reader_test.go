package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	tasksPullNextSubject = "$JS.API.CONSUMER.MSG.NEXT." + lib.TasksStream + ".>"
	allPullNextSubject   = "$JS.API.CONSUMER.MSG.NEXT.>"
	inboxSubject         = "_INBOX.>"

	natsStatusHeader            = "Status"
	natsStatusDescriptionHeader = "Description"
	natsStatusConflict          = "409"
	natsExceedsMaxBytesDesc     = "Exceeds MaxBytes"

	pullMaxBytesField = "max_bytes"
)

// A drain whose messages go away under it (here a purge after the first
// fetch) reports the read as stalled, not the stream as holding only what it
// read.
func TestAStalledDrainIsAnError(t *testing.T) {
	t.Parallel()
	url, js := testBus(t)
	ctx := context.Background()
	const n = drainFetchBatch + 44
	for i := 0; i < n; i++ {
		if _, err := js.Publish(ctx, "a2a.tasks.platform.task-drain.in", []byte("{}")); err != nil {
			t.Fatal(err)
		}
	}
	admin, err := js.Stream(ctx, lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	b := dial(t, url)
	s, err := b.client.JetStream().Stream(ctx, lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	var once sync.Once
	read, err := b.drainConsumer(ctx, s, jetstream.ConsumerConfig{
		FilterSubject: "a2a.tasks.platform.task-drain.in",
		DeliverPolicy: jetstream.DeliverAllPolicy,
	}, maxTaskEvents, func(jetstream.Msg) {
		once.Do(func() {
			if err := admin.Purge(ctx); err != nil {
				t.Error(err)
			}
		})
	})
	if err == nil || !strings.Contains(err.Error(), "before a fetch came back empty") {
		t.Fatalf("read %d of %d with err %v; want the stalled read reported", read, n, err)
	}
	if read >= n {
		t.Fatalf("read all %d despite the purge; the test did not stall the drain", read)
	}
}

// bigBus is testBus with every stream's byte cap raised, for reads of
// messages near the bus's 1 MiB limit.
func bigBus(t *testing.T) (string, jetstream.JetStream) {
	t.Helper()
	url, js := testBus(t)
	ctx := context.Background()
	for _, name := range []string{lib.TasksStream, streamDirectory} {
		s, err := js.Stream(ctx, name)
		if err != nil {
			t.Fatal(err)
		}
		cfg := s.CachedInfo().Config
		cfg.MaxBytes = 64 << 20
		if _, err := js.UpdateStream(ctx, cfg); err != nil {
			t.Fatal(err)
		}
	}
	return url, js
}

// readerTestBus is a server with max_payload raised to maxPayload and one
// unrestricted user, for a message the operator's bus would refuse.
func readerTestBus(t *testing.T, maxPayload int32) (string, jetstream.JetStream) {
	t.Helper()
	opts := &natsserver.Options{Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true, MaxPayload: maxPayload}
	opts.Users = []*natsserver.User{{Username: testUser, Password: testPass}}
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server did not start")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo(testUser, testPass))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.CreateStream(context.Background(), jetstream.StreamConfig{Name: lib.TasksStream, Subjects: []string{"a2a.tasks.>"}, MaxBytes: 64 << 20}); err != nil {
		t.Fatal(err)
	}
	return srv.ClientURL(), js
}

func drainTasks(t *testing.T, b *NATSBus, subject string) (int, error) {
	t.Helper()
	ctx := context.Background()
	s, err := b.client.JetStream().Stream(ctx, lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	return b.drainConsumer(ctx, s, jetstream.ConsumerConfig{
		FilterSubject: subject,
		DeliverPolicy: jetstream.DeliverAllPolicy,
	}, maxTaskEvents, func(jetstream.Msg) {})
}

// publishN publishes n copies of payload on subject.
func publishN(t *testing.T, js jetstream.JetStream, subject string, payload []byte, n int) {
	t.Helper()
	for i := 0; i < n; i++ {
		if _, err := js.Publish(context.Background(), subject, payload); err != nil {
			t.Fatal(err)
		}
	}
}

// A drain of large messages stops at its byte budget, with the messages that
// fit it read, rather than reading all of them into the pod.
func TestADrainStopsAtItsByteBudget(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	const subject = "a2a.tasks.platform.task-big.in"
	payload := make([]byte, 700<<10)
	fit := readMaxBytes / (len(payload) + len(subject))
	publishN(t, js, subject, payload, fit+2)
	read, err := drainTasks(t, dial(t, url), subject)
	if !errors.Is(err, ErrReadByteBudget) || !strings.Contains(err.Error(), "before the byte budget") {
		t.Fatalf("read %d with err %v; want the byte budget reported", read, err)
	}
	if read != fit {
		t.Fatalf("read %d messages under a %d-byte budget; want %d", read, readMaxBytes, fit)
	}
}

// A task read stops at the byte budget rather than folding every event into
// the pod; its event count bound alone would let 4096 large events through.
func TestATaskReadStopsAtItsByteBudget(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	ref := TaskRef{Addressee: fakeAddressee, TaskID: "task-big"}
	publishN(t, js, lib.TaskEventsSubject(ref.Addressee, ref.TaskID), make([]byte, 700<<10), 8)
	_, err := dial(t, url).ReadTask(context.Background(), ref)
	if !errors.Is(err, ErrReadByteBudget) || !strings.Contains(err.Error(), "before the byte budget") {
		t.Fatalf("err %v; want the byte budget reported", err)
	}
}

// A DIRECTORY read stops at the byte budget, keeping the cards read before
// it and saying it stopped, rather than reading the whole stream.
func TestADirectoryReadStopsAtItsByteBudget(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	desc := strings.Repeat("x", 700<<10)
	const n = 8
	for i := 0; i < n; i++ {
		publishCard(t, js, fmt.Sprintf("agent-%d", i), map[string]any{"name": "A", "description": desc})
	}
	cards, err := dial(t, url).agentCards(context.Background())
	if !errors.Is(err, ErrReadByteBudget) || !strings.Contains(err.Error(), "before the byte budget") {
		t.Fatalf("read %d cards with err %v; want the byte budget reported", len(cards), err)
	}
	if len(cards) == 0 || len(cards) >= n {
		t.Fatalf("kept %d of %d cards; want those read before the budget", len(cards), n)
	}
}

// subjectWatch records messages routed to subject on a channel subscription
// flushed both on setup and before draining, so the server holds interest
// before the read under test starts and every message routed during it is
// queued on ch before drain inspects it. ChanSubscribe avoids NextMsg's
// conversion of empty-payload 503 replies into ErrNoResponders while still
// queuing messages synchronously on nc's socket reader ahead of Flush's PONG.
type subjectWatch struct {
	nc  *nats.Conn
	sub *nats.Subscription
	ch  chan *nats.Msg
}

func watchSubject(t *testing.T, nc *nats.Conn, subject string) *subjectWatch {
	t.Helper()
	ch := make(chan *nats.Msg, nc.Opts.SubChanLen)
	sub, err := nc.ChanSubscribe(subject, ch)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return &subjectWatch{nc: nc, sub: sub, ch: ch}
}

func (w *subjectWatch) drain(t *testing.T) []*nats.Msg {
	t.Helper()
	if err := w.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	dropped, err := w.sub.Dropped()
	if err != nil {
		t.Fatal(err)
	}
	if dropped != 0 {
		t.Fatalf("subscription on %q dropped %d messages", w.sub.Subject, dropped)
	}
	var msgs []*nats.Msg
	for {
		select {
		case m := <-w.ch:
			msgs = append(msgs, m)
		default:
			return msgs
		}
	}
}

// Every pull a read sends carries the per-pull byte cap, and the server
// applies it: it ends a pull at the cap with a 409 that nothing but a pull's
// max_bytes produces, though the pull asked for more messages than it got.
func TestTheServerCapsEveryPull(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	const subject = "a2a.tasks.platform.task-cap.in"
	// Six of 300 KiB: under the read's budget, under its batch, over one
	// pull's cap, so only the server's cap can split them.
	const n = 6
	publishN(t, js, subject, make([]byte, 300<<10), n)
	nc := js.Conn()
	pullWatch := watchSubject(t, nc, tasksPullNextSubject)
	inboxWatch := watchSubject(t, nc, inboxSubject)
	read, err := drainTasks(t, dial(t, url), subject)
	if err != nil || read != n {
		t.Fatalf("read %d with err %v; want all %d", read, err, n)
	}
	var pulls []map[string]any
	for _, m := range pullWatch.drain(t) {
		var req map[string]any
		if err := json.Unmarshal(m.Data, &req); err != nil {
			t.Fatalf("pull request %q is not a JSON object: %v", m.Data, err)
		}
		pulls = append(pulls, req)
	}
	capped := 0
	for _, m := range inboxWatch.drain(t) {
		if m.Header.Get(natsStatusHeader) == natsStatusConflict && strings.Contains(m.Header.Get(natsStatusDescriptionHeader), natsExceedsMaxBytesDesc) {
			capped++
		}
	}
	if len(pulls) == 0 {
		t.Fatal("saw no pull requests")
	}
	for _, p := range pulls {
		if mb, _ := p[pullMaxBytesField].(float64); int(mb) != pullMaxBytes {
			t.Errorf("pull %v; want max_bytes %d", p, pullMaxBytes)
		}
	}
	if capped == 0 {
		t.Errorf("no pull ended at its byte cap over %d pulls; the server did not apply one", len(pulls))
	}
}

// A message over the per-pull cap, on a bus that accepts one, is never sent
// into the pod: the server refuses it, and the read stops at the first
// refusal with a clear error, not hung on, not pulled for again and again,
// and not reported as done.
func TestADrainStopsAtAMessageOverThePullCap(t *testing.T) {
	// Serial: it asserts an upper bound on elapsed time, which parallel load can stretch.
	url, js := readerTestBus(t, 8<<20)
	ctx := context.Background()
	const subject = "a2a.tasks.platform.task-huge.in"
	for _, data := range [][]byte{[]byte("{}"), make([]byte, pullMaxBytes+1), []byte("{}")} {
		if _, err := js.Publish(ctx, subject, data); err != nil {
			t.Fatal(err)
		}
	}
	pullWatch := watchSubject(t, js.Conn(), allPullNextSubject)
	start := time.Now()
	read, err := drainTasks(t, dial(t, url), subject)
	took := time.Since(start)
	pulls := len(pullWatch.drain(t))
	t.Logf("stopped after %s and %d pull requests", took, pulls)
	if !errors.Is(err, ErrReadByteBudget) || !strings.Contains(err.Error(), "pull cap") {
		t.Fatalf("read %d with err %v; want the over-cap message reported", read, err)
	}
	if read != 1 {
		t.Fatalf("read %d; want the one message before the over-cap one", read)
	}
	// The first pull the server refuses ends the read: no storm of pulls
	// against the shared bus, and no wait for the stall timer.
	if pulls == 0 {
		t.Fatal("saw no pull requests")
	}
	if pulls > 3 {
		t.Errorf("sent %d pull requests; want the read to stop on the first refused one", pulls)
	}
	if took > time.Second {
		t.Errorf("took %s to stop; want it at the first refused pull", took)
	}
}

// A task watch sizes each pull from what is pending then, not when the watch
// began: a watch opened on a task with no events yet reads a burst of later
// ones in a few pulls, not one pull per event.
//
// The server counts a consumer's pending messages apart from the publish
// that stores them, so a read that starts right after the publishes can see
// a count that has not caught up, and size its pulls from it. Under load that
// count lagged the stored events, and the watch sent up to 15 pulls. The test
// waits for the consumer to count all n before it reads.
func TestATaskWatchSizesEachPullFromWhatIsPending(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	pullWatch := watchSubject(t, js.Conn(), tasksPullNextSubject)
	ref := TaskRef{Addressee: fakeAddressee, TaskID: "task-later"}
	w, err := dial(t, url).watchTask(context.Background(), ref)
	if err != nil {
		t.Fatal(err)
	}
	defer w.close()
	const n = 50
	publishN(t, js, lib.TaskEventsSubject(ref.Addressee, ref.TaskID), []byte("{}"), n)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	waitConsumerPending(t, ctx, js, n)
	for w.seen < n && ctx.Err() == nil {
		if err := w.next(ctx); err != nil {
			t.Fatal(err)
		}
	}
	if w.seen != n {
		t.Fatalf("read %d of %d events", w.seen, n)
	}
	got := len(pullWatch.drain(t))
	if got == 0 {
		t.Fatal("saw no pull requests")
	}
	if got > 5 {
		t.Errorf("sent %d pulls for %d events; want each pull sized from what is pending", got, n)
	}
}

// waitConsumerPending waits until the TASKS stream's one consumer counts n
// messages pending, and fails the test if it does not.
func waitConsumerPending(t *testing.T, ctx context.Context, js jetstream.JetStream, n uint64) {
	t.Helper()
	if err := consumerPending(ctx, js, n); err != nil {
		t.Fatal(err)
	}
}

// consumerPending is waitConsumerPending's wait. A watch's consumer with no
// pull outstanding is reaped after taskConsumerIdle, and from then on no count
// can arrive, so a listing with no consumer, or one that fails, ends the wait
// with that cause rather than running out the context.
func consumerPending(ctx context.Context, js jetstream.JetStream, n uint64) error {
	s, err := js.Stream(ctx, lib.TasksStream)
	if err != nil {
		return err
	}
	for {
		names := s.ConsumerNames(ctx)
		found := 0
		for name := range names.Name() {
			found++
			c, err := s.Consumer(ctx, name)
			if err != nil {
				continue
			}
			info, err := c.Info(ctx)
			if err == nil && info.NumPending == n {
				return nil
			}
		}
		if err := names.Err(); err != nil {
			return fmt.Errorf("listing the %s consumers: %w", lib.TasksStream, err)
		}
		if found == 0 {
			return fmt.Errorf("the watch's consumer on %s is gone, reaped after %s with no pull outstanding, before it counted %d messages pending",
				lib.TasksStream, taskConsumerIdle, n)
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("the consumer never counted %d messages pending: %w", n, ctx.Err())
		case <-time.After(10 * time.Millisecond):
		}
	}
}

// A consumer reaped before it counts names the reap, not a count that never
// came.
func TestConsumerPendingNamesAReapedConsumer(t *testing.T) {
	t.Parallel()
	_, js := testBus(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err := consumerPending(ctx, js, 1)
	if err == nil || !strings.Contains(err.Error(), "reaped after") {
		t.Fatalf("err = %v, want the reap named", err)
	}
	if ctx.Err() != nil {
		t.Fatal("the wait ran out its context instead of ending on the empty listing")
	}
}

// batchCompletedOnce is a pull subscription whose first fetch ends on the
// server's "409 Batch Completed" with nothing delivered, as #4097's flake
// does, and whose next fetch brings a message.
type batchCompletedOnce struct{ fetches int }

func (f *batchCompletedOnce) Fetch(int, ...nats.PullOpt) ([]*nats.Msg, error) {
	f.fetches++
	if f.fetches == 1 {
		return nil, errors.New("nats: Batch Completed")
	}
	return []*nats.Msg{{Subject: "a2a.tasks.x", Data: []byte("{}")}}, nil
}
func (*batchCompletedOnce) Unsubscribe() error { return nil }

// A pull that ends on "409 Batch Completed" with nothing delivered is the end
// of a pull, not a failed read: the reader asks again within its wait rather
// than failing the read (#4097).
func TestABatchCompletedPullIsNotAFailedRead(t *testing.T) {
	t.Parallel()
	src := &batchCompletedOnce{}
	r := &budgetReader{sub: src, batch: 4, budget: readMaxBytes, pending: 4}
	msg, err := r.next(time.Second)
	if err != nil {
		t.Fatalf("read failed on a Batch Completed pull: %v", err)
	}
	if msg == nil || src.fetches != 2 {
		t.Fatalf("got %v after %d fetches; want the next pull's message", msg, src.fetches)
	}
}

// Against a real server: a reader that pulls one message at a time fills
// each pull's count with bytes to spare, so every pull ends with a "409
// Batch Completed" trailer, and now and then the next pull reads it first.
// On main this failed most runs under -race; every read must succeed (#4097).
func TestManyOneMessagePullsNeverFailOnALateTrailer(t *testing.T) {
	t.Parallel()
	url, js := bigBus(t)
	b := dial(t, url)
	ctx := context.Background()
	const subject = "a2a.tasks.platform.task-trailer.in"
	const n = 2000
	publishN(t, js, subject, []byte("{}"), n)
	s, err := b.client.JetStream().Stream(ctx, lib.TasksStream)
	if err != nil {
		t.Fatal(err)
	}
	cons, err := s.CreateConsumer(ctx, jetstream.ConsumerConfig{FilterSubject: subject, AckPolicy: jetstream.AckNonePolicy, MemoryStorage: true})
	if err != nil {
		t.Fatal(err)
	}
	r, err := b.newBudgetReader(cons, 1, readMaxBytes)
	if err != nil {
		t.Fatal(err)
	}
	defer r.stop()
	for i := 0; i < n; i++ {
		if _, err := r.next(time.Second); err != nil {
			t.Fatalf("read %d of %d: %v", i, n, err)
		}
	}
}

// staleNoMessages is a pull subscription whose fetch reads a 404 the server
// sent to an earlier pull's no_wait request.
type staleNoMessages struct{}

func (staleNoMessages) Fetch(int, ...nats.PullOpt) ([]*nats.Msg, error) {
	return nil, errors.New("nats: no messages")
}
func (staleNoMessages) Unsubscribe() error { return nil }

// A stale "no messages" is an empty pull, as a timeout is, not a failed read.
func TestAStaleNoMessagesIsAnEmptyPull(t *testing.T) {
	t.Parallel()
	r := &budgetReader{sub: staleNoMessages{}, batch: 1, budget: readMaxBytes}
	if _, err := r.next(time.Second); !errors.Is(err, nats.ErrTimeout) {
		t.Fatalf("got %v; want nats.ErrTimeout", err)
	}
}

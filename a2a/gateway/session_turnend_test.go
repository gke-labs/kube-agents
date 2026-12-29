package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session turn's end (lib.SessionTurnEnd): when a turn whose submission
// carried a session turn credential reaches a terminal state, the gateway
// publishes the credential's jti and expiry on lib.SessionTurnEndSubject, so
// the broker refuses it from then on.

// turnEnds subscribes to the turn-end subject on the rig's server and
// collects what arrives: the turn ends, the heartbeats, and every message
// that is not a heartbeat (raw).
type turnEnds struct {
	mu    sync.Mutex
	recs  []lib.SessionTurnEnd
	beats []lib.SessionTurnEndHeartbeat
	raw   [][]byte
}

func watchTurnEnds(t *testing.T, url string, opts ...nats.Option) *turnEnds {
	t.Helper()
	nc, err := nats.Connect(url, opts...)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	w := &turnEnds{}
	if _, err := nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) {
		w.mu.Lock()
		defer w.mu.Unlock()
		rec, err := lib.ParseSessionTurnEndRecord(m.Data)
		if err == nil && rec.Heartbeat != nil {
			w.beats = append(w.beats, *rec.Heartbeat)
			return
		}
		w.raw = append(w.raw, m.Data)
		if err == nil {
			w.recs = append(w.recs, *rec.End)
		}
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return w
}

func (w *turnEnds) all() ([]lib.SessionTurnEnd, int) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]lib.SessionTurnEnd(nil), w.recs...), len(w.raw)
}

// heartbeats is the heartbeats heard so far.
func (w *turnEnds) heartbeats() []lib.SessionTurnEndHeartbeat {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]lib.SessionTurnEndHeartbeat(nil), w.beats...)
}

// heartbeatsFrom counts the heartbeats heard from source.
func (w *turnEnds) heartbeatsFrom(source string) int {
	n := 0
	for _, b := range w.heartbeats() {
		if b.Source == source {
			n++
		}
	}
	return n
}

// submission is the turn's submission envelope on the bus.
func (c *credRig) submission(t *testing.T, addressee, taskID string) *lib.Envelope {
	t.Helper()
	for _, e := range streamEnvelopes(t, c.url, lib.TaskInSubject(addressee, taskID)) {
		if e.env.Kind == lib.KindMessage {
			return e.env
		}
	}
	t.Fatalf("no submission for %s", taskID)
	return nil
}

// A credentialed turn that ends, completed or failed, publishes its
// credential's jti and expiry once, and its entry no longer carries the
// credential once it has.
func TestSessionTurnEnd_ACredentialedTurnsEndIsPublished(t *testing.T) {
	t.Parallel()
	for _, state := range []lib.TaskState{lib.StateCompleted, lib.StateFailed} {
		t.Run(string(state), func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, nil)
			ends := watchTurnEnds(t, c.url)
			pod := "chat-otter-0001"
			rec := c.liveSessionRecord(t, "discord:g1/t-end-"+string(state), pod)
			taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
			_, claims := c.verifySession(t, parts, c.pub)

			got, _ := c.g.reg.Get(context.Background(), rec.Key)
			if ref, ok := got.TaskRefFor(taskID); !ok || ref.SessionCredential == nil ||
				ref.SessionCredential.ID != claims.ID || ref.SessionCredential.Expires != claims.Expires.Unix() {
				t.Fatalf("the turn's entry %+v does not carry its credential's jti %s and exp %d", ref.SessionCredential, claims.ID, claims.Expires.Unix())
			}
			if recs, n := ends.all(); n != 0 {
				t.Fatalf("a turn end %+v was published before the turn ended", recs)
			}

			exec := c.execFor(t, c.submission(t, pod, taskID), pod)
			if err := exec.PublishStatus(context.Background(), state, true); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "the turn end", func() bool {
				_, n := ends.all()
				return n > 0
			})
			recs, n := ends.all()
			if n != 1 || len(recs) != 1 || recs[0].JTI != claims.ID || recs[0].Exp != claims.Expires.Unix() {
				t.Fatalf("turn ends %+v (%d raw), want one for jti %s exp %d", recs, n, claims.ID, claims.Expires.Unix())
			}
			waitFor(t, "the entry's credential cleared", func() bool {
				got, err := c.g.reg.Get(context.Background(), rec.Key)
				if err != nil {
					return false
				}
				ref, ok := got.TaskRefFor(taskID)
				return ok && ref.SessionCredential == nil
			})
		})
	}
}

// A turn that carried no credential publishes nothing when it ends.
func TestSessionTurnEnd_AnUncredentialedTurnPublishesNothing(t *testing.T) {
	t.Parallel()
	// No seed, so the gateway mints nothing for the turn.
	c := startCredRig(t, func(cfg *Config) { cfg.SessionSigningSeedFile = "" })
	ends := watchTurnEnds(t, c.url)
	pod := "chat-otter-0002"
	rec := c.liveSessionRecord(t, "discord:g1/t-end-none", pod)
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	if hasSessionCredential(t, parts) {
		t.Fatal("the turn carries a credential with no seed")
	}
	exec := c.execFor(t, c.submission(t, pod, taskID), pod)
	if err := exec.PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the terminal line", terminalEdited(c.rig, lib.StateCompleted))
	// The terminal is handled; give a publish that should not exist a
	// moment to arrive.
	time.Sleep(200 * time.Millisecond)
	if recs, n := ends.all(); n != 0 {
		t.Fatalf("an uncredentialed turn published %+v", recs)
	}
}

// The record on the wire is exactly the two fields.
func TestSessionTurnEnd_TheRecordIsTheJTIAndTheExpiry(t *testing.T) {
	t.Parallel()
	body, err := json.Marshal(lib.SessionTurnEnd{JTI: "ABC", Exp: 1700000000})
	if err != nil {
		t.Fatal(err)
	}
	if string(body) != `{"jti":"ABC","exp":1700000000}` {
		t.Fatalf("record %s", body)
	}
	for _, bad := range []string{`{"jti":"","exp":1}`, `{"jti":"a","exp":0}`, `not json`} {
		if _, err := lib.ParseSessionTurnEnd([]byte(bad)); err == nil {
			t.Errorf("%s parsed", bad)
		}
	}
}

// An entry trimHistory drops while it still holds an unpublished credential
// publishes that credential's end; a dropped entry without one, and a held
// one that was not dropped, publish nothing.
func TestSessionTurnEnd_ATrimmedCredentialedEntryIsPublished(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	ends := watchTurnEnds(t, c.url)
	exp := time.Now().Add(time.Hour).Unix()
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "dropped-held", SessionCredential: &SessionCredentialRef{ID: "jti-dropped", Expires: exp}},
		{ID: "dropped-none"},
		{ID: "kept-held", SessionCredential: &SessionCredentialRef{ID: "jti-kept", Expires: exp}},
	}}
	held := sessionCredentialsHeld(rec)
	if len(held) != 2 {
		t.Fatalf("held %+v, want the two credentialed entries", held)
	}
	if failed := c.g.publishTrimmedSessionTurnEnds(held, nil, []string{"dropped-held", "dropped-none"}, time.Now()); failed != nil {
		t.Fatalf("failed %v", failed)
	}
	waitFor(t, "the trimmed turn end", func() bool {
		_, n := ends.all()
		return n > 0
	})
	time.Sleep(200 * time.Millisecond)
	recs, n := ends.all()
	if n != 1 || len(recs) != 1 || recs[0].JTI != "jti-dropped" || recs[0].Exp != exp {
		t.Fatalf("turn ends %+v (%d raw), want one for jti-dropped", recs, n)
	}
}

// A record with no credentialed entry holds nothing.
func TestSessionTurnEnd_NoCredentialHeldIsNil(t *testing.T) {
	t.Parallel()
	if held := sessionCredentialsHeld(&SessionRecord{Tasks: []TaskRef{{ID: "a"}}}); held != nil {
		t.Fatalf("held %+v, want nil", held)
	}
}

// disconnectedGateway is a gateway whose bus client has lost its server, and
// a watcher on a live server it cannot reach.
func disconnectedGateway(t *testing.T) *Gateway {
	t.Helper()
	srv := startServer(t)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := connectClientTest(ctx, srv.ClientURL(), lib.WithName("gateway-disconnected"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	srv.Shutdown()
	srv.WaitForShutdown()
	waitFor(t, "the client to see the server go", func() bool {
		return client.PublishSessionTurnEnd("probe", time.Now().Add(time.Hour)) != nil
	})
	return &Gateway{client: client, cfg: &Config{}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
}

// With the bus unreachable the publish fails rather than buffering, and the
// entry keeps its mark, so a later path to the end publishes it.
func TestSessionTurnEnd_ADisconnectedPublishKeepsTheMark(t *testing.T) {
	t.Parallel()
	g := disconnectedGateway(t)
	exp := time.Now().Add(time.Hour).Unix()
	rec := &SessionRecord{Tasks: []TaskRef{{ID: "t1", SessionCredential: &SessionCredentialRef{ID: "jti-1", Expires: exp}}}}
	g.publishSessionTurnEnd(rec, "t1")
	if rec.Tasks[0].SessionCredential == nil {
		t.Fatal("the mark was cleared though nothing reached the server")
	}
}

// A trimmed entry whose end fails to publish is put back in its place with
// its mark, and is not reported dropped; one whose credential has expired
// leaves without a publish.
func TestSessionTurnEnd_ATrimmedEntryWhosePublishFailsIsKept(t *testing.T) {
	t.Parallel()
	g := disconnectedGateway(t)
	now := time.Now()
	live := now.Add(time.Hour).Unix()
	expired := now.Add(-time.Hour).Unix()
	untrimmed := []TaskRef{
		{ID: "a", SessionCredential: &SessionCredentialRef{ID: "jti-a", Expires: live}},
		{ID: "b"},
		{ID: "c", SessionCredential: &SessionCredentialRef{ID: "jti-c", Expires: expired}},
		{ID: "d"},
	}
	rec := &SessionRecord{Tasks: append([]TaskRef(nil), untrimmed[3:]...)}
	held := sessionCredentialsHeld(&SessionRecord{Tasks: untrimmed})
	dropped := []string{"a", "b", "c"}
	failed := g.publishTrimmedSessionTurnEnds(held, nil, dropped, now)
	if len(failed) != 1 || !failed["a"] {
		t.Fatalf("failed %v, want only a", failed)
	}
	stay := rec.keepUnpublished(untrimmed, dropped, failed)
	if !slices.Equal(stay, []string{"b", "c"}) {
		t.Fatalf("still dropped %v, want b and c", stay)
	}
	if len(rec.Tasks) != 2 || rec.Tasks[0].ID != "a" || rec.Tasks[0].SessionCredential == nil || rec.Tasks[1].ID != "d" {
		t.Fatalf("tasks %+v, want a (with its mark) then d", rec.Tasks)
	}
}

// refusedGateway is a gateway whose bus user may not publish on
// lib.SessionTurnEndSubject, its log, and a watcher on that subject.
func refusedGateway(t *testing.T) (*Gateway, *lockedBuffer, *turnEnds) {
	t.Helper()
	srv, err := natsserver.NewServer(&natsserver.Options{
		Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
		Users: []*natsserver.User{
			{Username: "gateway", Password: "gw", Permissions: &natsserver.Permissions{
				Publish: &natsserver.SubjectPermission{Deny: []string{lib.SessionTurnEndSubject}},
			}},
			{Username: "watcher", Password: "w"},
		},
	})
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(serverReadyTimeout) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := connectClientTest(ctx, srv.ClientURL(), lib.WithName("gateway-refused"),
		lib.WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))), lib.WithNATSOptions(nats.UserInfo("gateway", "gw")))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	logs := &lockedBuffer{}
	g := &Gateway{client: client, cfg: &Config{PodName: "gateway-7"}, log: slog.New(slog.NewTextHandler(logs, nil))}
	return g, logs, watchTurnEnds(t, srv.ClientURL(), nats.UserInfo("watcher", "w"))
}

// A turn end the bus refuses keeps its mark and is logged as not published,
// so a later path to the end publishes it.
func TestSessionTurnEnd_ARefusedPublishKeepsTheMark(t *testing.T) {
	t.Parallel()
	g, logs, w := refusedGateway(t)
	exp := time.Now().Add(time.Hour).Unix()
	rec := &SessionRecord{Tasks: []TaskRef{{ID: "t1", SessionCredential: &SessionCredentialRef{ID: "jti-1", Expires: exp}}}}
	g.publishSessionTurnEnd(rec, "t1")
	if rec.Tasks[0].SessionCredential == nil {
		t.Fatal("the mark was cleared though the bus refused the publish")
	}
	out := logs.String()
	if !strings.Contains(out, "session turn end not published") || !strings.Contains(out, "the bus refused the publish on "+lib.SessionTurnEndSubject) {
		t.Fatalf("the refusal was not logged: %s", out)
	}
	if strings.Contains(out, `msg="session turn end published"`) {
		t.Fatalf("a refused publish was logged as published: %s", out)
	}
	if recs, raw := w.all(); len(recs) != 0 || raw != 0 {
		t.Fatalf("heard %d turn ends, %d records", len(recs), raw)
	}
}

// The heartbeat loop warns, once, when the bus refuses its heartbeats.
func TestSessionTurnEnd_TheHeartbeatLoopWarnsWhenTheBusRefuses(t *testing.T) {
	t.Parallel()
	g, logs, w := refusedGateway(t)
	g.heartbeatEvery = 20 * time.Millisecond
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		g.sessionTurnEndHeartbeatLoop(ctx)
	}()
	const warning = "session turn end heartbeat not published"
	waitFor(t, "the heartbeat warning", func() bool { return strings.Contains(logs.String(), warning) })
	time.Sleep(5 * g.heartbeatEvery)
	stop()
	<-done
	out := logs.String()
	if n := strings.Count(out, warning); n != 1 {
		t.Fatalf("%d heartbeat warnings, want 1: %s", n, out)
	}
	if !strings.Contains(out, "the bus refused the publish on "+lib.SessionTurnEndSubject) {
		t.Fatalf("the warning does not name the refusal: %s", out)
	}
	if n := len(w.heartbeats()); n != 0 {
		t.Fatalf("heard %d refused heartbeats", n)
	}
}

// The heartbeat loop publishes at once and then on its interval, naming
// this replica and its term, and stops when its context ends.
func TestSessionTurnEnd_TheHeartbeatLoopPublishesOnTheIntervalAndStops(t *testing.T) {
	t.Parallel()
	srv := startServer(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	client, err := connectClientTest(ctx, srv.ClientURL(), lib.WithName("gateway-heartbeat"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	w := watchTurnEnds(t, srv.ClientURL())
	g := &Gateway{client: client, cfg: &Config{PodName: "gateway-7", SessionSigningSeedFile: "/seed"},
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), heartbeatEvery: 50 * time.Millisecond}
	if !g.heartbeatsSessionTurnEnds() {
		t.Fatal("a gateway with the seed configured does not heartbeat")
	}
	loopCtx, stop := context.WithCancel(ctx)
	done := make(chan struct{})
	start := time.Now()
	go func() {
		defer close(done)
		g.sessionTurnEndHeartbeatLoop(loopCtx)
	}()
	waitFor(t, "five heartbeats", func() bool { return len(w.heartbeats()) >= 5 })
	if elapsed := time.Since(start); elapsed < 4*g.heartbeatEvery {
		t.Fatalf("five heartbeats in %s, faster than the %s interval", elapsed, g.heartbeatEvery)
	}
	for _, b := range w.heartbeats() {
		if b.Source != "gateway-7" || b.Term != 0 || b.At <= 0 {
			t.Fatalf("heartbeat %+v", b)
		}
	}
	stop()
	<-done
	n := len(w.heartbeats())
	time.Sleep(5 * g.heartbeatEvery)
	if after := len(w.heartbeats()); after > n+1 {
		t.Fatalf("%d heartbeats after the loop stopped", after-n)
	}
	if _, raw := w.all(); raw != 0 {
		t.Fatalf("%d non-heartbeat records", raw)
	}

	off := &Gateway{client: client, cfg: &Config{}}
	if off.heartbeatsSessionTurnEnds() {
		t.Fatal("a gateway with no seed heartbeats")
	}
}

// Under the election only the leader heartbeats: the standby publishes
// none; a leader that loses its lease stops; the replica that takes over
// heartbeats under its own name and a new term.
func TestSessionTurnEnd_OnlyTheLeaderHeartbeats(t *testing.T) {
	t.Parallel()
	base, _ := startRigWithSpawnerCap(t, targetPlatform, 0, func(c *Config) { c.SessionSigningSeedFile = "/seed" })
	base.stop()
	<-base.ran
	w := watchTurnEnds(t, base.url)
	cs := fake.NewClientset()
	failing := failRenewalsOf(cs, "pod-a")

	a := electedRig(t, base)
	a.g.cfg.PodName, a.g.heartbeatEvery = "pod-a", 50*time.Millisecond
	aDone := elect(t, cs, a, "pod-a")
	waitFor(t, "pod-a's term", func() bool { return a.g.reg.Epoch() == 1 })
	waitFor(t, "pod-a's heartbeats", func() bool { return w.heartbeatsFrom("pod-a") >= 3 })

	b := electedRig(t, base)
	b.g.cfg.PodName, b.g.heartbeatEvery = "pod-b", 50*time.Millisecond
	bDone := elect(t, cs, b, "pod-b")
	time.Sleep(2 * testLeaseDuration)
	if n := w.heartbeatsFrom("pod-b"); n != 0 {
		t.Fatalf("the standby published %d heartbeats", n)
	}
	for _, hb := range w.heartbeats() {
		if hb.Source == "pod-a" && hb.Term != 1 {
			t.Fatalf("pod-a's heartbeat %+v, want term 1", hb)
		}
	}

	failing.Store(true)
	if err := receive(t, aDone, 20*time.Second, "pod-a's Run to return"); !errors.Is(err, ErrLeadershipLost) {
		t.Fatalf("pod-a after losing the lease: %v", err)
	}
	time.Sleep(200 * time.Millisecond) // a heartbeat already sent reaches the watcher
	stoppedAt := w.heartbeatsFrom("pod-a")
	waitFor(t, "pod-b's term", func() bool { return b.g.reg.Epoch() == 2 })
	waitFor(t, "pod-b's heartbeats", func() bool { return w.heartbeatsFrom("pod-b") >= 3 })
	if n := w.heartbeatsFrom("pod-a"); n != stoppedAt {
		t.Fatalf("pod-a published %d heartbeats after losing the lease", n-stoppedAt)
	}
	for _, hb := range w.heartbeats() {
		if hb.Source == "pod-b" && hb.Term != 2 {
			t.Fatalf("pod-b's heartbeat %+v, want term 2", hb)
		}
	}
	b.stop()
	if err := receive(t, bDone, 20*time.Second, "pod-b's Run to return"); err != nil {
		t.Fatalf("pod-b after SIGTERM: %v", err)
	}
}

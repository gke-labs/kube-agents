package busmigrate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// threeServerBusAtR1 starts a three-server cluster and seeds TASKS at one
// replica with its worker consumer, as a restore into three servers leaves it
// before the raise.
func threeServerBusAtR1(t *testing.T) (*nats.Conn, func()) {
	nc, _, stop := threeServerBusAtR1With(t)
	return nc, stop
}

// threeServerBusAtR1With is threeServerBusAtR1 that also hands back a server
// the test may stop (the one the client is not connected to).
func threeServerBusAtR1With(t *testing.T) (*nats.Conn, func(), func()) {
	t.Helper()
	base := t.TempDir()
	s0 := startServer(t, "a2a-nats-0", filepath.Join(base, "0"), 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	waitMetaFormed(t, s0, s1, s2)
	seedBus(t, s0.ClientURL(), 1)
	nc, err := nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	stopped := false
	stopS2 := func() { shutdown(s2); stopped = true }
	return nc, stopS2, func() {
		nc.Close()
		if !stopped {
			shutdown(s2)
		}
		shutdown(s1, s0)
	}
}

// Raised to three replicas, the stream settles: replicas current and its
// durable up on its leader at three replicas. Before the raise, the restored
// consumers are waited for and the ephemeral among them left out.
func TestARaisedStreamSettlesWithItsDurable(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	nc, stop := threeServerBusAtR1(t)
	defer stop()
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	js, _ := nc.JetStream()
	if _, err := js.AddConsumer("TASKS", &nats.ConsumerConfig{AckPolicy: nats.AckExplicitPolicy, InactiveThreshold: time.Hour}); err != nil {
		t.Fatal(err)
	}
	info, err := streamInfo(ctx, nc, "TASKS")
	if err != nil {
		t.Fatal(err)
	}
	durables, err := AssignedDurables(ctx, nc, "TASKS", 2, info.Config, 3)
	if err != nil || len(durables) != 1 || durables[0] != (DurableSpec{Name: "worker", Replicas: 3, AckFloorStream: 2, DeliveredStream: 2}) {
		t.Fatalf("AssignedDurables = %v, %v; want the worker at three with progress 2/2, the ephemeral left out", durables, err)
	}
	if err := RaiseReplicas(ctx, nc, "TASKS", 3); err != nil {
		t.Fatal(err)
	}
	took, err := WaitRestored(ctx, nc, "TASKS", 3, info.State.LastSeq, durables)
	if err != nil {
		t.Fatalf("WaitRestored = %v, want settled", err)
	}
	t.Logf("restore-window: TASKS settled after %s", took.Round(time.Millisecond))
	if ci, err := js.ConsumerInfo("TASKS", "worker"); err != nil || ci.Cluster == nil || len(ci.Cluster.Replicas) != 2 {
		t.Errorf("worker after a settled wait: %+v, %v; want it at three replicas", ci, err)
	}
}

// The restore's final answer counts the consumers it brought back.
func TestTheRestoreCountsTheConsumersItBroughtBack(t *testing.T) {
	t.Parallel()
	meta, data := snapshotTasks(t)
	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err := nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	n, err := RestoreVerifiedCounting(context.Background(), nc, meta.Config, meta.State, meta.TakenAt, opener(data), Digest(data), policyOf(meta.Config))
	if err != nil || n != 1 {
		t.Fatalf("RestoreVerifiedCounting = %d, %v; want the worker counted", n, err)
	}
}

// After a raise, a consumer follows the stream unless it has its own count
// on a limits-retained stream: nats-server's remap rule.
func TestExpectedConsumerReplicas(t *testing.T) {
	t.Parallel()
	limits, work := nats.StreamConfig{Retention: nats.LimitsPolicy}, nats.StreamConfig{Retention: nats.WorkQueuePolicy}
	for _, tc := range []struct {
		own    int
		stream nats.StreamConfig
		want   int
	}{{0, limits, 3}, {1, limits, 1}, {0, work, 3}, {1, work, 3}} {
		if got := ExpectedConsumerReplicas(nats.ConsumerConfig{Durable: "d", Replicas: tc.own}, tc.stream, 3); got != tc.want {
			t.Errorf("own %d on %v: %d, want %d", tc.own, tc.stream.Retention, got, tc.want)
		}
	}
}

// startFakeBus starts a plain embedded NATS server (in every test mode) for
// stubbing raw JetStream API subjects and returns a connected client.
func startFakeBus(t *testing.T) *nats.Conn {
	t.Helper()
	s, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, NoSigs: true, NoLog: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("server not ready")
	}
	t.Cleanup(func() { shutdown(bustest.Embedded{Server: s}) })
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	return nc
}

// fakeJetStream answers the settle wait's three reads on a plain server, so
// a test can hold the shape #6174 saw: the stream settled at three replicas,
// the durable still listed by the cluster, and its info "not found".
func fakeJetStream(t *testing.T, listed []string, worker string) *nats.Conn {
	t.Helper()
	nc := startFakeBus(t)
	answer := func(subject string, v any) {
		b, _ := json.Marshal(v)
		if _, err := nc.Subscribe(subject, func(m *nats.Msg) { _ = m.Respond(b) }); err != nil {
			t.Fatal(err)
		}
	}
	current := []map[string]any{{"name": "a2a-nats-1", "current": true}, {"name": "a2a-nats-2", "current": true}}
	answer("$JS.API.STREAM.INFO.TASKS", map[string]any{
		"config":  map[string]any{"name": "TASKS", "num_replicas": 3},
		"cluster": map[string]any{"leader": "a2a-nats-0", "replicas": current},
		"state":   map[string]any{"consumer_count": 1, "last_seq": 5},
	})
	answer("$JS.API.CONSUMER.NAMES.TASKS", map[string]any{"total": len(listed), "consumers": listed})
	// worker: "up", "no-leader" (placed, no leader elected yet), "r1" (up
	// at one replica, before the raise's remap), "lagging" (a replica not
	// current), or "not-found".
	if worker != "not-found" {
		leader, replicas := "a2a-nats-0", any(current)
		switch worker {
		case "no-leader":
			leader = ""
		case "r1":
			replicas = []map[string]any{}
		case "lagging":
			replicas = []map[string]any{{"name": "a2a-nats-1", "current": true}, {"name": "a2a-nats-2", "current": false}}
		}
		answer("$JS.API.CONSUMER.INFO.TASKS.worker", map[string]any{
			"name": "worker", "config": map[string]any{"durable_name": "worker"},
			"cluster": map[string]any{"leader": leader, "replicas": replicas},
		})
	} else {
		answer("$JS.API.CONSUMER.INFO.TASKS.worker", map[string]any{"error": map[string]any{"code": 404, "err_code": jsConsumerNotFound, "description": "consumer not found"}})
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return nc
}

// A durable the stream still lists, but whose leader answers "not found",
// keeps the wait going though the stream itself has settled and counts its
// consumer: the #6174 window.
// One answering with no leader yet, at one replica, or with a replica
// behind keeps it going too.
func TestADurableNotYetOnItsLeaderKeepsWaiting(t *testing.T) {
	t.Parallel()
	for worker, want := range map[string]string{
		"not-found": "consumer worker not found on its leader",
		"no-leader": "consumer worker has no leader",
		"r1":        "consumer worker has 0 of 2 followers",
		"lagging":   "consumer worker has a replica not current",
	} {
		t.Run(worker, func(t *testing.T) {
			t.Parallel()
			nc := fakeJetStream(t, []string{"worker"}, worker)
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			_, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{Name: "worker", Replicas: 3}})
			cancel()
			if err == nil || !strings.Contains(err.Error(), want) {
				t.Errorf("%s: WaitRestored = %v, want a timeout naming %q", worker, err, want)
			}
		})
	}
}

// The same durable answering from its leader with its replicas current
// settles; one the stream no longer lists was deleted (only an ephemeral can
// be, under the freeze) and is not waited for.
func TestADurableUpOrDeletedSettles(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name   string
		listed []string
		worker string
	}{{"up", []string{"worker"}, "up"}, {"deleted", nil, "not-found"}} {
		nc := fakeJetStream(t, tc.listed, tc.worker)
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		if _, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{Name: "worker", Replicas: 3}}); err != nil {
			t.Errorf("%s: WaitRestored = %v, want settled", tc.name, err)
		}
		cancel()
	}
}

// A stream left at one replica never settles as three.
func TestAStreamNotRaisedNeverSettles(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	nc, stop := threeServerBusAtR1(t)
	defer stop()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{Name: "worker", Replicas: 3}})
	if err == nil || !strings.Contains(err.Error(), "config reads 1 replicas") {
		t.Fatalf("WaitRestored on an R1 stream = %v, want a timeout naming the replicas", err)
	}
}

// A follower that is no longer current keeps the wait going, even with the
// config at three replicas and the durable up.
func TestAFollowerNotCurrentKeepsWaiting(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	nc, stopS2, stop := threeServerBusAtR1With(t)
	defer stop()
	ctx := context.Background()
	if err := RaiseReplicas(ctx, nc, "TASKS", 3); err != nil {
		t.Fatal(err)
	}
	wctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	if _, err := WaitRestored(wctx, nc, "TASKS", 3, 5, []DurableSpec{{Name: "worker", Replicas: 3}}); err != nil {
		t.Fatalf("precondition: settled before the stop: %v", err)
	}
	stopS2()
	// Wait until the leader reports a follower not current.
	for deadline := time.Now().Add(45 * time.Second); ; time.Sleep(500 * time.Millisecond) {
		info, err := streamInfo(ctx, nc, "TASKS")
		if err == nil && info.Cluster != nil && !allCurrent(info.Cluster.Replicas) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the leader never reported the stopped follower as not current in 45s")
		}
	}
	short, cancel2 := context.WithTimeout(ctx, 2*time.Second)
	defer cancel2()
	_, err := WaitRestored(short, nc, "TASKS", 3, 5, []DurableSpec{{Name: "worker", Replicas: 3}})
	if err == nil || !strings.Contains(err.Error(), "not current") {
		t.Fatalf("WaitRestored with a follower down = %v, want a timeout naming a follower not current", err)
	}
}

// Before the raise, the wait holds until the stream lists as many
// consumers as the restore brought back: the server assigns them after the
// restore answers.
func TestTheRaiseWaitsForTheRestoredConsumersAssignments(t *testing.T) {
	t.Parallel()
	limits := nats.StreamConfig{Retention: nats.LimitsPolicy}
	nc := fakeJetStream(t, nil, "not-found")
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if _, err := AssignedDurables(ctx, nc, "TASKS", 1, limits, 3); err == nil || !strings.Contains(err.Error(), "0 of 1 restored consumers assigned") {
		t.Fatalf("AssignedDurables with nothing listed = %v, want a timeout naming 0 of 1", err)
	}
	nc = fakeJetStream(t, []string{"worker"}, "up")
	d, err := AssignedDurables(context.Background(), nc, "TASKS", 1, limits, 3)
	if err != nil || len(d) != 1 || d[0] != (DurableSpec{Name: "worker", Replicas: 3}) {
		t.Fatalf("AssignedDurables with the worker listed = %v, %v", d, err)
	}
}

// listInTurn makes AssignedDurables' consumer list answer each of lists in
// turn, then the last one forever.
func listInTurn(t *testing.T, lists ...[]string) {
	t.Helper()
	old := listAssigned
	t.Cleanup(func() { listAssigned = old })
	i := 0
	listAssigned = func(context.Context, *nats.Conn, string) ([]string, error) {
		l := lists[min(i, len(lists)-1)]
		i++
		return l, nil
	}
}

// A restored ephemeral listed and then deleted (idle) while the durable's
// assignment still lags still counts: every name ever listed does, since
// under the freeze only the server deletes consumers.
func TestAConsumerListedThenDeletedStillCountsAsRestored(t *testing.T) {
	// Serial: listInTurn swaps package-level listAssigned.
	nc := fakeJetStream(t, []string{"worker"}, "up")
	listInTurn(t, []string{"eph"}, nil, []string{"worker"})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	d, err := AssignedDurables(ctx, nc, "TASKS", 2, nats.StreamConfig{Retention: nats.LimitsPolicy}, 3)
	if err != nil || len(d) != 1 || d[0] != (DurableSpec{Name: "worker", Replicas: 3}) {
		t.Fatalf("AssignedDurables = %v, %v; want the worker, the deleted ephemeral counted", d, err)
	}
}

// Every listed consumer must answer before the raise: one listed but not
// answering yet holds it, so its expected replicas are known.
func TestAListedConsumerThatDoesNotAnswerHoldsTheRaise(t *testing.T) {
	t.Parallel()
	nc := fakeJetStream(t, []string{"worker"}, "not-found")
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if d, err := AssignedDurables(ctx, nc, "TASKS", 1, nats.StreamConfig{Retention: nats.LimitsPolicy}, 3); err == nil || !strings.Contains(err.Error(), "consumer worker:") {
		t.Fatalf("AssignedDurables with the worker not answering = %v, %v; want a timeout naming it", d, err)
	}
}

// RaiseReplicas retries across transient streamInfo and updateStream failures
// or timeouts, completes without a duplicate update when an earlier timed-out
// update already raised the replica count on the server, and returns the last
// error captured before restoreRaiseTimeout expires.
func TestRaiseReplicasRetriesTransientTimeouts(t *testing.T) {
	// Serial: swaps package-level restoreSettlePoll and restoreRaiseTimeout.
	oldPoll := restoreSettlePoll
	restoreSettlePoll = 10 * time.Millisecond
	t.Cleanup(func() { restoreSettlePoll = oldPoll })

	t.Run("retries failed calls and detects timed-out update that already applied", func(t *testing.T) {
		nc := startFakeBus(t)
		var mu sync.Mutex
		replicas := 1
		infoCalls := 0
		updateCalls := 0

		errResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 503, "err_code": 10008, "description": "meta leader unavailable"},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			mu.Lock()
			infoCalls++
			call := infoCalls
			rep := replicas
			mu.Unlock()
			if call == 1 {
				_ = m.Respond(errResp)
				return
			}
			b, _ := json.Marshal(map[string]any{
				"config": map[string]any{"name": "TASKS", "num_replicas": rep},
			})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.TASKS", func(m *nats.Msg) {
			var cfg nats.StreamConfig
			_ = json.Unmarshal(m.Data, &cfg)
			mu.Lock()
			updateCalls++
			call := updateCalls
			if call == 2 {
				replicas = cfg.Replicas
			}
			mu.Unlock()
			if call == 1 {
				_ = m.Respond(errResp)
				return
			}
			// Second update applies on the server, but its reply is withheld
			// past apiTimeout so the client sees context.DeadlineExceeded
			// and discovers on the next STREAM.INFO that num_replicas is 3.
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		if err := RaiseReplicas(context.Background(), nc, "TASKS", 3); err != nil {
			t.Fatalf("RaiseReplicas = %v, want nil after retry and applied update", err)
		}
		mu.Lock()
		gotInfo, gotUpdate, gotReplicas := infoCalls, updateCalls, replicas
		mu.Unlock()
		if gotReplicas != 3 || gotInfo != 4 || gotUpdate != 2 {
			t.Fatalf("replicas=%d infoCalls=%d updateCalls=%d, want replicas=3 infoCalls=4 updateCalls=2", gotReplicas, gotInfo, gotUpdate)
		}
	})

	t.Run("succeeds when a retried updateStream answers after an initial failure", func(t *testing.T) {
		nc := startFakeBus(t)
		var mu sync.Mutex
		updateCalls := 0
		infoResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 1},
		})
		errResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 500, "err_code": 10008, "description": "temporary placement failure"},
		})
		okResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 3},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			_ = m.Respond(infoResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.TASKS", func(m *nats.Msg) {
			mu.Lock()
			updateCalls++
			call := updateCalls
			mu.Unlock()
			if call == 1 {
				_ = m.Respond(errResp)
				return
			}
			_ = m.Respond(okResp)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		if err := RaiseReplicas(context.Background(), nc, "TASKS", 3); err != nil {
			t.Fatalf("RaiseReplicas = %v, want nil on second update", err)
		}
		mu.Lock()
		gotUpdate := updateCalls
		mu.Unlock()
		if gotUpdate != 2 {
			t.Fatalf("updateCalls = %d, want 2", gotUpdate)
		}
	})

	t.Run("UnpinFromServer delegates to RaiseReplicas and retries transient errors", func(t *testing.T) {
		nc := startFakeBus(t)
		var mu sync.Mutex
		updateCalls := 0
		infoResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 1},
		})
		alreadyResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "KV_cap", "num_replicas": 3},
		})
		errResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 503, "err_code": 10008, "description": "temporary placement failure"},
		})
		okResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 3},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			_ = m.Respond(infoResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.KV_cap", func(m *nats.Msg) {
			_ = m.Respond(alreadyResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.>", func(m *nats.Msg) {
			mu.Lock()
			updateCalls++
			call := updateCalls
			mu.Unlock()
			if call == 1 {
				_ = m.Respond(errResp)
				return
			}
			_ = m.Respond(okResp)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		if err := UnpinFromServer(context.Background(), nc, []string{"TASKS", "KV_cap"}, 3); err != nil {
			t.Fatalf("UnpinFromServer = %v, want nil", err)
		}
		mu.Lock()
		gotUpdate := updateCalls
		mu.Unlock()
		if gotUpdate != 2 {
			t.Fatalf("updateCalls = %d, want 2 (TASKS retried once, KV_cap skipped as already R3)", gotUpdate)
		}
	})

	t.Run("returns the last error captured before restoreRaiseTimeout expires", func(t *testing.T) {
		oldTimeout := restoreRaiseTimeout
		restoreRaiseTimeout = 80 * time.Millisecond
		t.Cleanup(func() { restoreRaiseTimeout = oldTimeout })

		nc := startFakeBus(t)
		var mu sync.Mutex
		updateCalls := 0
		infoResp, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 1},
		})
		errResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 503, "err_code": 10008, "description": "no meta quorum"},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			_ = m.Respond(infoResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.TASKS", func(m *nats.Msg) {
			mu.Lock()
			updateCalls++
			call := updateCalls
			mu.Unlock()
			if call == 1 {
				_ = m.Respond(errResp)
				return
			}
			// Withhold subsequent replies until restoreRaiseTimeout expires;
			// the earlier API error must be preserved over the deadline error.
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		err := RaiseReplicas(context.Background(), nc, "TASKS", 3)
		if err == nil || !strings.Contains(err.Error(), "no meta quorum") {
			t.Fatalf("RaiseReplicas = %v, want error containing %q", err, "no meta quorum")
		}
	})

	t.Run("returns context deadline exceeded when every request times out", func(t *testing.T) {
		oldTimeout := restoreRaiseTimeout
		restoreRaiseTimeout = 60 * time.Millisecond
		t.Cleanup(func() { restoreRaiseTimeout = oldTimeout })

		nc := startFakeBus(t)
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(*nats.Msg) {
			// Withhold all replies past restoreRaiseTimeout.
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		err := RaiseReplicas(context.Background(), nc, "TASKS", 3)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("RaiseReplicas = %v, want context.DeadlineExceeded", err)
		}
	})
}

// When an empty peer wins leadership during a replica raise and reports
// LastSeq < lastSeq, WaitRestored returns ErrLostRestoredState immediately
// without waiting for lagging followers or polling consumers. A stream trimmed
// to zero messages keeps LastSeq and settles normally, while an intact leader
// with a lagging follower keeps waiting and reports leader, sequence, and
// follower diagnostics on timeout.
func TestWaitRestoredReturnsErrLostRestoredStateOnWipedLeader(t *testing.T) {
	// Serial: swaps package-level restoreSettlePoll and asserts 1s wall-clock bounds.
	oldPoll := restoreSettlePoll
	restoreSettlePoll = 10 * time.Millisecond
	t.Cleanup(func() { restoreSettlePoll = oldPoll })

	t.Run("returns ErrLostRestoredState immediately when elected leader is below lastSeq even with lagging follower", func(t *testing.T) {
		nc := startFakeBus(t)
		var mu sync.Mutex
		infoCalls := 0
		consumerCalls := 0

		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			mu.Lock()
			infoCalls++
			mu.Unlock()
			b, _ := json.Marshal(map[string]any{
				"config": map[string]any{"name": "TASKS", "num_replicas": 3},
				"cluster": map[string]any{
					"leader": "a2a-nats-1",
					"replicas": []map[string]any{
						{"name": "a2a-nats-0", "current": true},
						{"name": "a2a-nats-2", "current": false, "offline": false, "lag": 5},
					},
				},
				"state": map[string]any{"messages": 0, "last_seq": 0, "consumer_count": 1},
			})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
			mu.Lock()
			consumerCalls++
			mu.Unlock()
			b, _ := json.Marshal(map[string]any{
				"error": map[string]any{"code": 404, "err_code": jsConsumerNotFound, "description": "consumer not found"},
			})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		took, err := WaitRestored(ctx, nc, "TASKS", 3, 20, []DurableSpec{{Name: "worker", Replicas: 3}})
		if !errors.Is(err, ErrLostRestoredState) {
			t.Fatalf("WaitRestored = %v, want ErrLostRestoredState", err)
		}
		if took >= time.Second {
			t.Errorf("WaitRestored took %s, want immediate return on wiped leader", took)
		}
		mu.Lock()
		gotInfo, gotConsumer := infoCalls, consumerCalls
		mu.Unlock()
		if gotInfo != 1 {
			t.Errorf("STREAM.INFO calls = %d, want 1 (immediate ErrLostRestoredState without waiting for follower)", gotInfo)
		}
		if gotConsumer != 0 {
			t.Errorf("CONSUMER.INFO calls = %d, want 0 when stream lost restored state", gotConsumer)
		}
	})

	t.Run("settles when trimmed to zero messages with LastSeq preserved", func(t *testing.T) {
		nc := startFakeBus(t)
		b, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 3},
			"cluster": map[string]any{
				"leader": "a2a-nats-0",
				"replicas": []map[string]any{
					{"name": "a2a-nats-1", "current": true},
					{"name": "a2a-nats-2", "current": true},
				},
			},
			"state": map[string]any{"messages": 0, "first_seq": 21, "last_seq": 20},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) { _ = m.Respond(b) }); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if _, err := WaitRestored(ctx, nc, "TASKS", 3, 20, nil); err != nil {
			t.Fatalf("WaitRestored on trimmed stream = %v, want nil", err)
		}
	})

	t.Run("keeps waiting on intact leader with lagging follower and reports follower details", func(t *testing.T) {
		nc := startFakeBus(t)
		b, _ := json.Marshal(map[string]any{
			"config": map[string]any{"name": "TASKS", "num_replicas": 3},
			"cluster": map[string]any{
				"leader": "a2a-nats-0",
				"replicas": []map[string]any{
					{"name": "a2a-nats-1", "current": true},
					{"name": "a2a-nats-2", "current": false, "offline": true, "lag": 7},
				},
			},
			"state": map[string]any{"messages": 20, "last_seq": 20, "consumer_count": 1},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) { _ = m.Respond(b) }); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
		defer cancel()
		_, err := WaitRestored(ctx, nc, "TASKS", 3, 20, nil)
		if err == nil || errors.Is(err, ErrLostRestoredState) {
			t.Fatalf("WaitRestored on intact leader with lagging follower = %v, want non-ErrLostRestoredState timeout", err)
		}
		for _, want := range []string{
			"a follower is not current",
			"leader=a2a-nats-0",
			"last_seq=20 want>=20",
			"a2a-nats-2(offline=true,lag=7)",
		} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("WaitRestored timeout %q missing %q", err.Error(), want)
			}
		}
		if strings.Contains(err.Error(), "a2a-nats-1") {
			t.Errorf("WaitRestored timeout %q should not list current follower a2a-nats-1", err.Error())
		}
	})

	t.Run("returns ErrLostRestoredState immediately when raised durable leader loses ack floor or delivered progress even with lagging follower", func(t *testing.T) {
		for _, tc := range []struct {
			name       string
			ackFloor   uint64
			delivered  uint64
			wantAck    uint64
			wantDeliv  uint64
			wantSubstr string
		}{
			{
				name:       "wiped both ack floor and delivered",
				ackFloor:   0,
				delivered:  0,
				wantAck:    2,
				wantDeliv:  2,
				wantSubstr: "consumer worker ack_floor.stream=0 (want>=2) delivered.stream=0 (want>=2)",
			},
			{
				name:       "wiped ack floor only",
				ackFloor:   1,
				delivered:  2,
				wantAck:    2,
				wantDeliv:  2,
				wantSubstr: "consumer worker ack_floor.stream=1 (want>=2)",
			},
			{
				name:       "wiped delivered only",
				ackFloor:   2,
				delivered:  1,
				wantAck:    2,
				wantDeliv:  2,
				wantSubstr: "delivered.stream=1 (want>=2)",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				nc := startFakeBus(t)
				var mu sync.Mutex
				consumerCalls := 0
				currentPeers := []map[string]any{
					{"name": "a2a-nats-1", "current": true},
					{"name": "a2a-nats-2", "current": true},
				}
				laggingPeers := []map[string]any{
					{"name": "a2a-nats-1", "current": true},
					{"name": "a2a-nats-2", "current": false, "offline": false, "lag": 2},
				}
				streamResp, _ := json.Marshal(map[string]any{
					"config":  map[string]any{"name": "TASKS", "num_replicas": 3},
					"cluster": map[string]any{"leader": "a2a-nats-0", "replicas": currentPeers},
					"state":   map[string]any{"messages": 5, "last_seq": 5, "consumer_count": 1},
				})
				if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
					_ = m.Respond(streamResp)
				}); err != nil {
					t.Fatal(err)
				}
				consumerResp, _ := json.Marshal(map[string]any{
					"name":      "worker",
					"config":    map[string]any{"durable_name": "worker"},
					"ack_floor": map[string]any{"stream_seq": tc.ackFloor},
					"delivered": map[string]any{"stream_seq": tc.delivered},
					"cluster":   map[string]any{"leader": "a2a-nats-1", "replicas": laggingPeers},
				})
				if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
					mu.Lock()
					consumerCalls++
					mu.Unlock()
					_ = m.Respond(consumerResp)
				}); err != nil {
					t.Fatal(err)
				}
				if err := nc.Flush(); err != nil {
					t.Fatal(err)
				}

				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				took, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{
					Name:            "worker",
					Replicas:        3,
					AckFloorStream:  tc.wantAck,
					DeliveredStream: tc.wantDeliv,
				}})
				if !errors.Is(err, ErrLostRestoredState) {
					t.Fatalf("WaitRestored = %v, want ErrLostRestoredState", err)
				}
				if !strings.Contains(err.Error(), tc.wantSubstr) {
					t.Errorf("WaitRestored error %q missing %q", err.Error(), tc.wantSubstr)
				}
				if took >= time.Second {
					t.Errorf("WaitRestored took %s, want immediate return on wiped durable leader", took)
				}
				mu.Lock()
				gotCalls := consumerCalls
				mu.Unlock()
				if gotCalls != 1 {
					t.Errorf("CONSUMER.INFO calls = %d, want 1 (immediate ErrLostRestoredState without waiting for lagging follower)", gotCalls)
				}
			})
		}
	})

	t.Run("does not trigger ErrLostRestoredState before durable is remapped to expected replicas", func(t *testing.T) {
		nc := startFakeBus(t)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var mu sync.Mutex
		consumerCalls := 0
		currentPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": true},
		}
		streamResp, _ := json.Marshal(map[string]any{
			"config":  map[string]any{"name": "TASKS", "num_replicas": 3},
			"cluster": map[string]any{"leader": "a2a-nats-0", "replicas": currentPeers},
			"state":   map[string]any{"messages": 5, "last_seq": 5, "consumer_count": 1},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			_ = m.Respond(streamResp)
		}); err != nil {
			t.Fatal(err)
		}
		consumerResp, _ := json.Marshal(map[string]any{
			"name":      "worker",
			"config":    map[string]any{"durable_name": "worker"},
			"ack_floor": map[string]any{"stream_seq": 0},
			"delivered": map[string]any{"stream_seq": 0},
			"cluster":   map[string]any{"leader": "a2a-nats-0", "replicas": []map[string]any{}},
		})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
			_ = m.Respond(consumerResp)
			mu.Lock()
			consumerCalls++
			calls := consumerCalls
			mu.Unlock()
			if calls >= 2 {
				cancel()
			}
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		_, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{
			Name:            "worker",
			Replicas:        3,
			AckFloorStream:  2,
			DeliveredStream: 2,
		}})
		if err == nil || errors.Is(err, ErrLostRestoredState) || !strings.Contains(err.Error(), "consumer worker has 0 of 2 followers") {
			t.Fatalf("WaitRestored before consumer remap = %v, want non-ErrLostRestoredState timeout naming 0 of 2 followers", err)
		}
	})

	t.Run("returns ErrLostRestoredState immediately when raised durable leader loses progress while stream follower is lagging", func(t *testing.T) {
		nc := startFakeBus(t)
		var mu sync.Mutex
		streamCalls := 0
		consumerCalls := 0
		laggingPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": false, "offline": false, "lag": 4},
		}
		streamResp, _ := json.Marshal(map[string]any{
			"config":  map[string]any{"name": "TASKS", "num_replicas": 3},
			"cluster": map[string]any{"leader": "a2a-nats-0", "replicas": laggingPeers},
			"state":   map[string]any{"messages": 5, "last_seq": 5, "consumer_count": 1},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			mu.Lock()
			streamCalls++
			mu.Unlock()
			_ = m.Respond(streamResp)
		}); err != nil {
			t.Fatal(err)
		}
		consumerResp, _ := json.Marshal(map[string]any{
			"name":      "worker",
			"config":    map[string]any{"durable_name": "worker"},
			"ack_floor": map[string]any{"stream_seq": 0},
			"delivered": map[string]any{"stream_seq": 0},
			"cluster":   map[string]any{"leader": "a2a-nats-1", "replicas": laggingPeers},
		})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
			mu.Lock()
			consumerCalls++
			mu.Unlock()
			_ = m.Respond(consumerResp)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		took, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{
			Name:            "worker",
			Replicas:        3,
			AckFloorStream:  2,
			DeliveredStream: 2,
		}})
		if !errors.Is(err, ErrLostRestoredState) || !strings.Contains(err.Error(), "consumer worker") {
			t.Fatalf("WaitRestored with lagging stream follower and wiped durable = %v, want ErrLostRestoredState naming consumer worker", err)
		}
		if took >= time.Second {
			t.Errorf("WaitRestored took %s, want immediate return without waiting for stream follower", took)
		}
		mu.Lock()
		gotStream, gotConsumer := streamCalls, consumerCalls
		mu.Unlock()
		if gotStream != 1 || gotConsumer != 1 {
			t.Errorf("STREAM.INFO=%d CONSUMER.INFO=%d, want 1 and 1", gotStream, gotConsumer)
		}
	})

	t.Run("skips CONSUMER.NAMES while stream follower is lagging and durable answers not found", func(t *testing.T) {
		nc := startFakeBus(t)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var mu sync.Mutex
		consumerInfoCalls := 0
		consumerNamesCalls := 0
		laggingPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": false, "offline": false, "lag": 4},
		}
		streamResp, _ := json.Marshal(map[string]any{
			"config":  map[string]any{"name": "TASKS", "num_replicas": 3},
			"cluster": map[string]any{"leader": "a2a-nats-0", "replicas": laggingPeers},
			"state":   map[string]any{"messages": 5, "last_seq": 5, "consumer_count": 1},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			_ = m.Respond(streamResp)
		}); err != nil {
			t.Fatal(err)
		}
		notFoundResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 404, "err_code": jsConsumerNotFound, "description": "consumer not found"},
		})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
			_ = m.Respond(notFoundResp)
			mu.Lock()
			consumerInfoCalls++
			calls := consumerInfoCalls
			mu.Unlock()
			if calls >= 2 {
				cancel()
			}
		}); err != nil {
			t.Fatal(err)
		}
		namesResp, _ := json.Marshal(map[string]any{"total": 1, "consumers": []string{"worker"}})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.NAMES.TASKS", func(m *nats.Msg) {
			mu.Lock()
			consumerNamesCalls++
			mu.Unlock()
			_ = m.Respond(namesResp)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		_, err := WaitRestored(ctx, nc, "TASKS", 3, 5, []DurableSpec{{
			Name:            "worker",
			Replicas:        3,
			AckFloorStream:  2,
			DeliveredStream: 2,
		}})
		if err == nil || errors.Is(err, ErrLostRestoredState) || !strings.Contains(err.Error(), "a follower is not current") {
			t.Fatalf("WaitRestored = %v, want non-ErrLostRestoredState timeout naming a follower is not current", err)
		}
		mu.Lock()
		gotInfo, gotNames := consumerInfoCalls, consumerNamesCalls
		mu.Unlock()
		if gotInfo < 2 {
			t.Errorf("CONSUMER.INFO calls = %d, want >= 2", gotInfo)
		}
		if gotNames != 0 {
			t.Errorf("CONSUMER.NAMES calls = %d, want 0 while stream followers lag", gotNames)
		}
	})
}

// AssignedDurables records each durable's pre-raise ack floor and delivered
// stream sequence from ConsumerInfo so WaitRestored can detect a wiped leader.
func TestAssignedDurablesRecordsPreRaiseProgress(t *testing.T) {
	t.Parallel()
	nc := startFakeBus(t)
	namesResp, _ := json.Marshal(map[string]any{"total": 1, "consumers": []string{"worker"}})
	if _, err := nc.Subscribe("$JS.API.CONSUMER.NAMES.TASKS", func(m *nats.Msg) {
		_ = m.Respond(namesResp)
	}); err != nil {
		t.Fatal(err)
	}
	infoResp, _ := json.Marshal(map[string]any{
		"name":      "worker",
		"config":    map[string]any{"durable_name": "worker"},
		"ack_floor": map[string]any{"stream_seq": 2},
		"delivered": map[string]any{"stream_seq": 4},
	})
	if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
		_ = m.Respond(infoResp)
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}

	d, err := AssignedDurables(context.Background(), nc, "TASKS", 1, nats.StreamConfig{Retention: nats.LimitsPolicy}, 3)
	if err != nil {
		t.Fatalf("AssignedDurables = %v, want nil", err)
	}
	want := DurableSpec{Name: "worker", Replicas: 3, AckFloorStream: 2, DeliveredStream: 4}
	if len(d) != 1 || d[0] != want {
		t.Fatalf("AssignedDurables = %+v, want [%+v]", d, want)
	}
}

// When WaitRestored returns ErrLostRestoredState, restoreAllDirected deletes
// the wiped stream and re-runs its R1 restore, AssignedDurables wait, and
// RaiseReplicas without duplicating drift warnings, stopping with
// ErrLostRestoredState once restoreRetries attempts are exhausted.
func TestRestoreAllDirectedRetriesLostRestoredStateUpToRestoreRetries(t *testing.T) {
	// Serial: swaps package-level restoreSettlePoll, restoreLog, restoreSettleTimeout, restoreDeleteTimeout, abandonedRestoreWait, and verifyRestored, and asserts 1s wall-clock bounds.
	oldPoll := restoreSettlePoll
	restoreSettlePoll = 5 * time.Millisecond
	t.Cleanup(func() { restoreSettlePoll = oldPoll })

	var sink bytes.Buffer
	oldLog := restoreLog
	restoreLog = &sink
	t.Cleanup(func() { restoreLog = oldLog })

	meta, data := snapshotTasks(t)
	policy := policyOf(meta.Config)
	dir, run := stageTasks(t, meta, data, policy)

	type fakeOpts struct {
		wipeRaises           int
		wipeConsumerRaises   int
		failDeletes          int
		failTerminalDelete   int
		leaderlessInfos      int
		leaderlessConsumers  int
		laggingFollower      bool
		laggingWhileWiped    bool
		laggingConsumerWiped bool
		retryRestoreLag      time.Duration
	}

	runAgainstFakeCluster := func(t *testing.T, ctx context.Context, opts fakeOpts) ([]string, time.Duration, error, int, int, int, bool) {
		t.Helper()
		nc := startFakeBus(t)

		var mu sync.Mutex
		exists := false
		var curCfg nats.StreamConfig
		var curMsgs, curLastSeq uint64
		var curAckFloor, curDelivered uint64
		restores, raises, deletes, terminalDeletes, raisedInfos, raisedConsumerInfos := 0, 0, 0, 0, 0, 0

		notFoundResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 404, "err_code": jsStreamNotFound, "description": "stream not found"},
		})
		inUseResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 400, "err_code": jsRestoreNameInUse, "description": "stream name already in use"},
		})
		deleteErrResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 503, "err_code": 10008, "description": "meta leader unavailable"},
		})
		chunkSubject := "$JS.SNAPSHOT.RESTORE.TASKS.1"
		restoreStartResp, _ := json.Marshal(map[string]any{"deliver_subject": chunkSubject})
		restoreFinResp, _ := json.Marshal(map[string]any{"state": map[string]any{"consumer_count": 1}})
		currentPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": true},
		}
		laggingPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": false, "offline": false, "lag": 4},
		}

		var pendingCfg nats.StreamConfig
		if _, err := nc.Subscribe("$JS.API.STREAM.RESTORE.TASKS", func(m *nats.Msg) {
			var req struct {
				Config nats.StreamConfig `json:"config"`
			}
			_ = json.Unmarshal(m.Data, &req)
			mu.Lock()
			if exists {
				mu.Unlock()
				_ = m.Respond(inUseResp)
				return
			}
			restores++
			call := restores
			pendingCfg = req.Config
			mu.Unlock()
			if call > 1 && opts.retryRestoreLag > 0 {
				time.Sleep(opts.retryRestoreLag)
			}
			_ = m.Respond(restoreStartResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe(chunkSubject, func(m *nats.Msg) {
			if len(m.Data) > 0 {
				_ = m.Respond(nil)
				return
			}
			mu.Lock()
			exists = true
			curCfg = pendingCfg
			curMsgs = meta.State.Msgs
			curLastSeq = meta.State.LastSeq
			curAckFloor = 2
			curDelivered = 2
			mu.Unlock()
			_ = m.Respond(restoreFinResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.TASKS", func(m *nats.Msg) {
			mu.Lock()
			present := exists
			cfg := curCfg
			msgs, lastSeq := curMsgs, curLastSeq
			ackFloor, delivered := curAckFloor, curDelivered
			raisedCall := 0
			if present && cfg.Replicas > 1 {
				raisedInfos++
				raisedCall = raisedInfos
			}
			mu.Unlock()
			if !present {
				_ = m.Respond(notFoundResp)
				return
			}
			resp := map[string]any{
				"config": cfg,
				"state":  map[string]any{"messages": msgs, "last_seq": lastSeq, "consumer_count": 1},
			}
			if cfg.Replicas > 1 {
				peers := currentPeers
				if opts.laggingFollower || (opts.laggingWhileWiped && (lastSeq < meta.State.LastSeq || ackFloor < 2 || delivered < 2)) {
					peers = laggingPeers
				}
				leader := "a2a-nats-0"
				if raisedCall <= opts.leaderlessInfos {
					leader = ""
				}
				resp["cluster"] = map[string]any{"leader": leader, "replicas": peers}
			}
			b, _ := json.Marshal(resp)
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.TASKS", func(m *nats.Msg) {
			var cfg nats.StreamConfig
			_ = json.Unmarshal(m.Data, &cfg)
			mu.Lock()
			raises++
			curCfg = cfg
			if raises <= opts.wipeRaises {
				curMsgs = 0
				curLastSeq = 0
			}
			if raises <= opts.wipeConsumerRaises {
				curAckFloor = 0
				curDelivered = 0
			}
			mu.Unlock()
			b, _ := json.Marshal(map[string]any{"config": cfg})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.DELETE.TASKS", func(m *nats.Msg) {
			mu.Lock()
			deletes++
			if raises >= restoreRetries {
				terminalDeletes++
			}
			if deletes <= opts.failDeletes || (raises >= restoreRetries && terminalDeletes <= opts.failTerminalDelete) {
				mu.Unlock()
				_ = m.Respond(deleteErrResp)
				return
			}
			wasPresent := exists
			exists = false
			mu.Unlock()
			if !wasPresent {
				_ = m.Respond(notFoundResp)
				return
			}
			b, _ := json.Marshal(map[string]any{"success": true})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		namesResp, _ := json.Marshal(map[string]any{"total": 1, "consumers": []string{"worker"}})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.NAMES.TASKS", func(m *nats.Msg) {
			_ = m.Respond(namesResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.CONSUMER.INFO.TASKS.worker", func(m *nats.Msg) {
			mu.Lock()
			present := exists
			rep := curCfg.Replicas
			ackFloor, delivered := curAckFloor, curDelivered
			raisedCall := 0
			if present && rep > 1 {
				raisedConsumerInfos++
				raisedCall = raisedConsumerInfos
			}
			mu.Unlock()
			if !present {
				_ = m.Respond(notFoundResp)
				return
			}
			resp := map[string]any{
				"name":      "worker",
				"config":    map[string]any{"durable_name": "worker"},
				"ack_floor": map[string]any{"stream_seq": ackFloor},
				"delivered": map[string]any{"stream_seq": delivered},
			}
			if rep > 1 {
				leader := "a2a-nats-0"
				if raisedCall <= opts.leaderlessConsumers {
					leader = ""
				}
				peers := currentPeers
				if opts.laggingConsumerWiped && (ackFloor < 2 || delivered < 2) {
					peers = laggingPeers
				}
				resp["cluster"] = map[string]any{"leader": leader, "replicas": peers}
			}
			b, _ := json.Marshal(resp)
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		warnings, settled, rerr := restoreAllDirected(ctx, nc, []string{"TASKS"}, dir, run, 3, true)
		mu.Lock()
		gotRestores, gotRaises, gotDeletes, stillPresent := restores, raises, deletes, exists
		mu.Unlock()
		return warnings, settled, rerr, gotRestores, gotRaises, gotDeletes, stillPresent
	}

	t.Run("recovers after wiped raises without duplicating warnings", func(t *testing.T) {
		baseWarnings, _, err, _, _, _, _ := runAgainstFakeCluster(t, context.Background(), fakeOpts{})
		if err != nil {
			t.Fatalf("clean baseline restoreAllDirected = %v", err)
		}
		if len(baseWarnings) == 0 {
			t.Fatal("expected non-empty drift warnings on seedBus TASKS to test warning deduplication")
		}

		warnings, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{wipeRaises: 2})
		if err != nil {
			t.Fatalf("restoreAllDirected after 2 wiped raises = %v, want nil", err)
		}
		if !present || restores != 3 || raises != 3 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=3 raises=3 deletes=2", present, restores, raises, deletes)
		}
		if len(warnings) != len(baseWarnings) {
			t.Errorf("warnings = %v (%d), want %v (%d) without duplicates", warnings, len(warnings), baseWarnings, len(baseWarnings))
		}
	})

	t.Run("stops at restoreRetries, deletes wiped stream, and returns ErrLostRestoredState", func(t *testing.T) {
		_, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{wipeRaises: restoreRetries + 5})
		if !errors.Is(err, ErrLostRestoredState) {
			t.Fatalf("restoreAllDirected with every raise wiped = %v, want ErrLostRestoredState", err)
		}
		if settled != 0 {
			t.Errorf("settled = %s on failed restore, want 0", settled)
		}
		if present || restores != restoreRetries || raises != restoreRetries || deletes != restoreRetries {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=%d raises=%d deletes=%d",
				present, restores, raises, deletes, restoreRetries, restoreRetries, restoreRetries)
		}
	})

	t.Run("re-restore runs under ctx and is excluded from SettleSeconds and restoreSettleTimeout", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = time.Second
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, settled, err, restores, raises, _, _ := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:      1,
			retryRestoreLag: 1200 * time.Millisecond,
		})
		if err != nil {
			t.Fatalf("restoreAllDirected with slow re-restore = %v, want nil (re-restore runs under ctx, not restoreSettleTimeout)", err)
		}
		if restores != 2 || raises != 2 {
			t.Errorf("restores=%d raises=%d, want 2 and 2", restores, raises)
		}
		if settled >= restoreSettleTimeout {
			t.Errorf("settled = %s, want < %s (excluding 1200ms re-restore lag)", settled, restoreSettleTimeout)
		}
	})

	t.Run("retries transient delete errors without wasting attempts or arming abandonedRestoreWait", func(t *testing.T) {
		checks := recordRestoredChecks(t)
		_, _, err, restores, raises, deletes, _ := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:  restoreRetries - 1,
			failDeletes: 2,
		})
		if err != nil {
			t.Fatalf("restoreAllDirected after %d wiped raises and 2 transient delete errors = %v, want nil on attempt %d", restoreRetries-1, err, restoreRetries)
		}
		if restores != restoreRetries || raises != restoreRetries || deletes != restoreRetries+1 {
			t.Errorf("restores=%d raises=%d deletes=%d, want restores=%d raises=%d deletes=%d",
				restores, raises, deletes, restoreRetries, restoreRetries, restoreRetries+1)
		}
		if len(*checks) != 1 || !(*checks)[0].until.IsZero() {
			t.Errorf("post-restore checks %+v, want zero abandonedUntil (transient delete failure opened no restore)", *checks)
		}
	})

	t.Run("surfaces persistent delete error when restoreDeleteTimeout expires", func(t *testing.T) {
		oldDeleteTimeout := restoreDeleteTimeout
		restoreDeleteTimeout = 500 * time.Millisecond
		t.Cleanup(func() { restoreDeleteTimeout = oldDeleteTimeout })

		_, _, err, restores, _, _, _ := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:  1,
			failDeletes: 1000,
		})
		if err == nil || !strings.Contains(err.Error(), "deleting wiped stream") || !strings.Contains(err.Error(), "10008") {
			t.Fatalf("restoreAllDirected on persistent delete failure = %v, want deleting wiped stream naming 10008", err)
		}
		if restores != 1 {
			t.Errorf("restores = %d, want 1 (must not start a doomed re-restore when delete failed)", restores)
		}
	})

	t.Run("retries transient delete errors on terminal attempt when restoreRetries is exhausted", func(t *testing.T) {
		_, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:         restoreRetries + 5,
			failTerminalDelete: 2,
		})
		if !errors.Is(err, ErrLostRestoredState) {
			t.Fatalf("restoreAllDirected with terminal transient delete errors = %v, want ErrLostRestoredState", err)
		}
		if settled != 0 {
			t.Errorf("settled = %s on failed restore, want 0", settled)
		}
		if present || restores != restoreRetries || raises != restoreRetries || deletes != restoreRetries+2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=%d raises=%d deletes=%d",
				present, restores, raises, deletes, restoreRetries, restoreRetries, restoreRetries+2)
		}
	})

	t.Run("surfaces persistent terminal delete error while preserving ErrLostRestoredState", func(t *testing.T) {
		oldDeleteTimeout := restoreDeleteTimeout
		restoreDeleteTimeout = 500 * time.Millisecond
		t.Cleanup(func() { restoreDeleteTimeout = oldDeleteTimeout })

		_, _, err, restores, raises, _, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:         restoreRetries + 5,
			failTerminalDelete: 1000,
		})
		if !errors.Is(err, ErrLostRestoredState) || !strings.Contains(err.Error(), "deleting wiped stream failed") || !strings.Contains(err.Error(), "10008") {
			t.Fatalf("restoreAllDirected on persistent terminal delete failure = %v, want ErrLostRestoredState and deleting wiped stream failed naming 10008", err)
		}
		if !present || restores != restoreRetries || raises != restoreRetries {
			t.Errorf("present=%v restores=%d raises=%d, want present=true restores=%d raises=%d",
				present, restores, raises, restoreRetries, restoreRetries)
		}
	})

	t.Run("retries wiped stream immediately even when a follower is not current", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 5 * time.Second
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:        1,
			laggingWhileWiped: true,
			failDeletes:       1,
		})
		if err != nil {
			t.Fatalf("restoreAllDirected on wiped leader with lagging follower = %v, want immediate delete-and-retry recovery", err)
		}
		if settled >= time.Second {
			t.Errorf("settled = %s, want immediate retry without waiting out settle timeout", settled)
		}
		if !present || restores != 2 || raises != 2 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=2 raises=2 deletes=2",
				present, restores, raises, deletes)
		}
	})

	t.Run("deletes wiped stream via STREAM.INFO probe when settle budget was already exhausted", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 0
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:  1,
			failDeletes: 1,
		})
		if err == nil || !strings.Contains(err.Error(), "not at R3 with its consumers") {
			t.Fatalf("restoreAllDirected with zero settle budget = %v, want settle timeout error", err)
		}
		if present || restores != 1 || raises != 1 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=1 raises=1 deletes=2",
				present, restores, raises, deletes)
		}
	})

	t.Run("polls across leaderless STREAM.INFO answers before deleting wiped stream on settle timeout", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 0
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeRaises:      1,
			leaderlessInfos: 4,
			failDeletes:     1,
		})
		if err == nil || !strings.Contains(err.Error(), "not at R3 with its consumers") {
			t.Fatalf("restoreAllDirected with leaderless post-raise polls = %v, want settle timeout error", err)
		}
		if present || restores != 1 || raises != 1 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=1 raises=1 deletes=2",
				present, restores, raises, deletes)
		}
	})

	t.Run("polls across leaderless STREAM.INFO answers and keeps intact stream once leader is elected", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 0
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			leaderlessInfos: 4,
		})
		if err == nil || !strings.Contains(err.Error(), "not at R3 with its consumers") {
			t.Fatalf("restoreAllDirected on intact stream after leaderless polls = %v, want settle timeout error", err)
		}
		if !present || restores != 1 || raises != 1 || deletes != 0 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=1 raises=1 deletes=0",
				present, restores, raises, deletes)
		}
	})

	t.Run("keeps intact stream on settle timeout when leader retained snapshot sequence", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 250 * time.Millisecond
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			laggingFollower: true,
		})
		if err == nil || errors.Is(err, ErrLostRestoredState) {
			t.Fatalf("restoreAllDirected on intact settle timeout = %v, want non-ErrLostRestoredState settle timeout error", err)
		}
		for _, want := range []string{
			"not at R3 with its consumers",
			"a follower is not current",
			"leader=a2a-nats-0",
			"a2a-nats-2(offline=false,lag=4)",
		} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("restoreAllDirected on intact settle timeout %q missing %q", err.Error(), want)
			}
		}
		if !present || restores != 1 || raises != 1 || deletes != 0 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=1 raises=1 deletes=0",
				present, restores, raises, deletes)
		}
	})

	t.Run("recovers after wiped durable consumer raises without duplicating warnings", func(t *testing.T) {
		baseWarnings, _, err, _, _, _, _ := runAgainstFakeCluster(t, context.Background(), fakeOpts{})
		if err != nil {
			t.Fatalf("clean baseline restoreAllDirected = %v", err)
		}
		warnings, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeConsumerRaises:   2,
			laggingConsumerWiped: true,
		})
		if err != nil {
			t.Fatalf("restoreAllDirected after 2 consumer-wiped raises = %v, want nil", err)
		}
		if settled >= time.Second {
			t.Errorf("settled = %s, want immediate retry on consumer-wiped leader", settled)
		}
		if !present || restores != 3 || raises != 3 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=3 raises=3 deletes=2", present, restores, raises, deletes)
		}
		if len(warnings) != len(baseWarnings) {
			t.Errorf("warnings = %v (%d), want %v (%d) without duplicates", warnings, len(warnings), baseWarnings, len(baseWarnings))
		}
	})

	t.Run("stops at restoreRetries and deletes stream when durable consumer is wiped on every raise", func(t *testing.T) {
		_, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeConsumerRaises: restoreRetries + 5,
		})
		if !errors.Is(err, ErrLostRestoredState) || !strings.Contains(err.Error(), "consumer worker") {
			t.Fatalf("restoreAllDirected with every consumer raise wiped = %v, want ErrLostRestoredState naming consumer worker", err)
		}
		if settled != 0 {
			t.Errorf("settled = %s on failed restore, want 0", settled)
		}
		if present || restores != restoreRetries || raises != restoreRetries || deletes != restoreRetries {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=%d raises=%d deletes=%d",
				present, restores, raises, deletes, restoreRetries, restoreRetries, restoreRetries)
		}
	})

	t.Run("deletes consumer-wiped stream on settle timeout after polling consumer leader", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 0
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, _, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeConsumerRaises:  1,
			leaderlessConsumers: 3,
			failDeletes:         1,
		})
		if err == nil || !strings.Contains(err.Error(), "not at R3 with its consumers") {
			t.Fatalf("restoreAllDirected with zero settle budget and wiped consumer = %v, want settle timeout error", err)
		}
		if present || restores != 1 || raises != 1 || deletes != 2 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=false restores=1 raises=1 deletes=2",
				present, restores, raises, deletes)
		}
	})

	t.Run("retries consumer-wiped stream immediately even when a stream follower is not current", func(t *testing.T) {
		oldSettleTimeout := restoreSettleTimeout
		restoreSettleTimeout = 5 * time.Second
		t.Cleanup(func() { restoreSettleTimeout = oldSettleTimeout })

		_, settled, err, restores, raises, deletes, present := runAgainstFakeCluster(t, context.Background(), fakeOpts{
			wipeConsumerRaises: 1,
			laggingWhileWiped:  true,
		})
		if err != nil {
			t.Fatalf("restoreAllDirected with lagging stream follower and wiped consumer = %v, want immediate delete-and-retry recovery", err)
		}
		if settled >= time.Second {
			t.Errorf("settled = %s, want immediate retry without waiting out settle timeout", settled)
		}
		if !present || restores != 2 || raises != 2 || deletes != 1 {
			t.Errorf("present=%v restores=%d raises=%d deletes=%d, want present=true restores=2 raises=2 deletes=1",
				present, restores, raises, deletes)
		}
	})

	t.Run("keeps PROFILE_SUBMITS off the bus until earlier index streams settle", func(t *testing.T) {
		multiDir := t.TempDir()
		names := []string{"KV_PROFILE_LEASES", "PROFILE_SUBMITS"}
		var policies []StreamPolicy
		for _, name := range names {
			m := *meta
			m.Config.Name = name
			m.Config.Subjects = []string{"a2a." + strings.ToLower(name) + ".>"}
			sdir := filepath.Join(multiDir, name)
			if err := os.MkdirAll(sdir, 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(sdir, SnapshotDataFile), data, 0o600); err != nil {
				t.Fatal(err)
			}
			mb, err := json.Marshal(m)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(sdir, SnapshotMetaFile), mb, 0o600); err != nil {
				t.Fatal(err)
			}
			policies = append(policies, policyOf(m.Config))
		}
		multiDigests, err := HashStaged(multiDir, names)
		if err != nil {
			t.Fatal(err)
		}
		multiRun := RunFile{Digests: multiDigests, Policies: policies}

		nc := startFakeBus(t)
		var mu sync.Mutex
		submitsRestored := 0
		leasesExists := false
		var leasesCfg nats.StreamConfig
		notFoundResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 404, "err_code": jsStreamNotFound, "description": "stream not found"},
		})
		currentPeers := []map[string]any{
			{"name": "a2a-nats-1", "current": true},
			{"name": "a2a-nats-2", "current": true},
		}
		chunkSubject := "$JS.SNAPSHOT.RESTORE.KV_PROFILE_LEASES.1"
		restoreStartResp, _ := json.Marshal(map[string]any{"deliver_subject": chunkSubject})
		restoreFinResp, _ := json.Marshal(map[string]any{"state": map[string]any{"consumer_count": 0}})

		if _, err := nc.Subscribe("$JS.API.STREAM.RESTORE.KV_PROFILE_LEASES", func(m *nats.Msg) {
			var req struct {
				Config nats.StreamConfig `json:"config"`
			}
			_ = json.Unmarshal(m.Data, &req)
			mu.Lock()
			leasesCfg = req.Config
			mu.Unlock()
			_ = m.Respond(restoreStartResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe(chunkSubject, func(m *nats.Msg) {
			if len(m.Data) > 0 {
				_ = m.Respond(nil)
				return
			}
			mu.Lock()
			leasesExists = true
			mu.Unlock()
			_ = m.Respond(restoreFinResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.KV_PROFILE_LEASES", func(m *nats.Msg) {
			mu.Lock()
			present := leasesExists
			cfg := leasesCfg
			mu.Unlock()
			if !present {
				_ = m.Respond(notFoundResp)
				return
			}
			resp := map[string]any{
				"config": cfg,
				"state":  map[string]any{"messages": 0, "last_seq": 0},
			}
			if cfg.Replicas == 1 {
				resp["state"] = map[string]any{"messages": meta.State.Msgs, "last_seq": meta.State.LastSeq}
			} else {
				resp["cluster"] = map[string]any{"leader": "a2a-nats-0", "replicas": currentPeers}
			}
			b, _ := json.Marshal(resp)
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.UPDATE.KV_PROFILE_LEASES", func(m *nats.Msg) {
			var cfg nats.StreamConfig
			_ = json.Unmarshal(m.Data, &cfg)
			mu.Lock()
			leasesCfg = cfg
			mu.Unlock()
			b, _ := json.Marshal(map[string]any{"config": cfg})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.DELETE.KV_PROFILE_LEASES", func(m *nats.Msg) {
			mu.Lock()
			leasesExists = false
			mu.Unlock()
			b, _ := json.Marshal(map[string]any{"success": true})
			_ = m.Respond(b)
		}); err != nil {
			t.Fatal(err)
		}
		namesResp, _ := json.Marshal(map[string]any{"total": 0, "consumers": []string{}})
		if _, err := nc.Subscribe("$JS.API.CONSUMER.NAMES.KV_PROFILE_LEASES", func(m *nats.Msg) {
			_ = m.Respond(namesResp)
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.RESTORE.PROFILE_SUBMITS", func(m *nats.Msg) {
			mu.Lock()
			submitsRestored++
			mu.Unlock()
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("$JS.API.STREAM.INFO.PROFILE_SUBMITS", func(m *nats.Msg) {
			_ = m.Respond(notFoundResp)
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		_, _, rerr := restoreAllDirected(context.Background(), nc, names, multiDir, multiRun, 3, true)
		if !errors.Is(rerr, ErrLostRestoredState) {
			t.Fatalf("restoreAllDirected with failing index stream = %v, want ErrLostRestoredState", rerr)
		}
		mu.Lock()
		gotSubmits, gotLeases := submitsRestored, leasesExists
		mu.Unlock()
		if gotSubmits != 0 {
			t.Errorf("PROFILE_SUBMITS RESTORE calls = %d, want 0 when KV_PROFILE_LEASES never settled (#6287)", gotSubmits)
		}
		if gotLeases {
			t.Error("wiped KV_PROFILE_LEASES remained on the bus after exhausting restoreRetries")
		}
	})
}

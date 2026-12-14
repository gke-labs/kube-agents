package lib

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

// #7104 on a real cluster: with one of three servers down, an ephemeral
// consumer create on the R3 TASKS stream can be placed on the offline peer,
// and that create gets no answer until the peer returns. Measured on real
// binaries, every nats-server before 2.14.8 does this often, the 2.11.17 and
// 2.12.15 upgrade hops included (2.11.17 was the pin until #8444): about a
// third of first attempts. 2.14.8 and later (nats-server#8643) mostly fix it:
// on the 2.14.10 pin about one first attempt in 450 still timed out, with the
// cause not identified (#7104). The embedded server has shown none.
// CreateEphemeralConsumer bounds each attempt and retries, and each retry is
// a new placement, so every create still returns well inside its caller's
// wait. That is what this test holds, on whichever server bustest
// runs.
//
// The attempts here are shorter and far more numerous than the defaults, so
// the test can't flake on a create that keeps landing on the offline peer.
// On 2.11.17 and 2.12.15 about a third of first attempts land there, the odds
// of the next landing there too are no better, and one create in 120 timed
// out five times running. With the retry taken away (MaxAttempts 1) the test
// goes red on those versions; it has stayed green on 2.14.10 and embedded,
// where a first attempt rarely or never times out.
const (
	// placementCreates is how many creates the test makes with a peer down.
	// With no retry, a run passes by chance about once in three thousand.
	placementCreates = 20
	// placementAttempt and placementAttempts bound each create: fifteen
	// attempts of 1s, ample for a create on loopback. Even if two attempts in
	// five hung, all fifteen would hang about once in a million creates.
	placementAttempt  = time.Second
	placementAttempts = 15
	// placementWait is each create's own deadline, the caller's wait. It
	// holds fifteen attempts and the jittered backoff between them, about
	// 40s on average when every attempt hangs.
	placementWait = 60 * time.Second
	// placementSettle is how long the cluster gets after a surviving meta
	// leader is ready before the first create, as in the measurement.
	placementSettle = 5 * time.Second
	// placementFormTimeout bounds the cluster forming, a surviving meta leader
	// being ready after the stop, and the R3 stream's first create.
	placementFormTimeout = 60 * time.Second
	// placementPollInterval is how often the cluster and meta-leader readiness
	// checks poll the servers.
	placementPollInterval = 200 * time.Millisecond
)

func TestAnEphemeralCreateWithAPeerDownReturnsWithinItsWait(t *testing.T) {
	t.Parallel()
	servers := startBusCluster(t)
	nc, err := nats.Connect(servers[0].ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	stream := createR3Tasks(t, js)

	// Stop a stream peer that isn't the client's server. When that peer was
	// the meta leader, nats-server's 4s-9s election timeout can outlast a
	// bare 5s sleep and leave the surviving servers mid-election when
	// creates begin; wait for a surviving server to lead first, then give
	// it the settle window to mark the stopped peer non-current.
	servers[2].Kill()
	waitForMetaLeader(t, servers[:2])
	time.Sleep(placementSettle)

	opts := EphemeralCreateOptions{
		AttemptTimeout: placementAttempt,
		MaxAttempts:    placementAttempts,
		Logger:         slog.New(slog.NewTextHandler(io.Discard, nil)),
		Stream:         TasksStream,
	}
	for i := range placementCreates {
		ctx, cancel := context.WithTimeout(context.Background(), placementWait)
		start := time.Now()
		cons, release, err := CreateEphemeralConsumer(ctx, stream, jetstream.ConsumerConfig{
			FilterSubject:     fmt.Sprintf("a2a.tasks.t%d.>", i),
			DeliverPolicy:     jetstream.DeliverAllPolicy,
			AckPolicy:         jetstream.AckNonePolicy,
			MemoryStorage:     true,
			InactiveThreshold: 10 * time.Second,
		}, opts)
		cancel()
		if err != nil {
			t.Fatalf("create %d of %d, with one of three servers down: %v after %s", i+1, placementCreates, err, time.Since(start).Round(time.Millisecond))
		}
		if cons == nil {
			t.Fatalf("create %d returned no consumer", i+1)
		}
		if release != nil {
			release(true)
		}
	}
}

// startBusCluster starts three JetStream servers routed to each other through
// bustest, embedded or from the binary it names, and waits until all three
// are clustered under one meta leader.
func startBusCluster(t *testing.T) []bustest.Server {
	t.Helper()
	ports := bustest.FreePorts(t, 3)
	var routes []string
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	base := t.TempDir()
	var servers []bustest.Server
	for i, p := range ports {
		servers = append(servers, bustest.Start(t, bustest.Options{
			Name: fmt.Sprintf("n%d", i), StoreDir: filepath.Join(base, strconv.Itoa(i)),
			// Each test's own cluster name: a route that reaches another
			// run's server is refused instead of merging the two.
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: p, Routes: routes,
		}))
	}
	deadline := time.Now().Add(placementFormTimeout)
	for {
		clustered, leaders := 0, 0
		for _, s := range servers {
			if s.JetStreamIsClustered() {
				clustered++
			}
			if s.JetStreamIsLeader() {
				leaders++
			}
		}
		if clustered == len(servers) && leaders == 1 {
			return servers
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s: %d of %d clustered, %d meta leaders", placementFormTimeout, clustered, len(servers), leaders)
		}
		time.Sleep(placementPollInterval)
	}
}

// waitForMetaLeader waits until one of the given servers reports itself the
// JetStream meta leader.
func waitForMetaLeader(t *testing.T, servers []bustest.Server) {
	t.Helper()
	deadline := time.Now().Add(placementFormTimeout)
	for {
		for _, s := range servers {
			if s.JetStreamIsLeader() {
				return
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s: none of %d surviving servers is meta leader", placementFormTimeout, len(servers))
		}
		time.Sleep(placementPollInterval)
	}
}

// createR3Tasks creates TASKS with three replicas, retrying while the new
// cluster's meta layer settles.
func createR3Tasks(t *testing.T, js jetstream.JetStream) jetstream.Stream {
	t.Helper()
	deadline := time.Now().Add(placementFormTimeout)
	for {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		s, err := js.CreateStream(ctx, jetstream.StreamConfig{Name: TasksStream, Subjects: []string{"a2a.tasks.>"}, Replicas: 3})
		cancel()
		if err == nil {
			return s
		}
		if time.Now().After(deadline) {
			t.Fatalf("an R3 TASKS stream on the formed cluster: %v", err)
		}
		time.Sleep(time.Second)
	}
}

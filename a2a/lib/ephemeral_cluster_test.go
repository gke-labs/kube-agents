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
// binaries, every nats-server before 2.14.8 does this to a fifth to two-fifths
// of creates, the 2.11.17 pin included; 2.14.8 and later (nats-server#8643),
// and the embedded server, never do. CreateEphemeralConsumer bounds each
// attempt and retries, and each retry is a new placement, so every create
// still returns well inside its caller's wait. That is what this test holds,
// on whichever server bustest runs.
//
// The attempts here are shorter and more numerous than the defaults, so that a
// create that keeps landing on the offline peer is vanishingly rare at the
// measured rate, and the test can't flake on it. With the retry taken away
// (MaxAttempts 1) it goes red on the pin; it stays green on 2.14.10 and
// embedded, where no create is placed on the offline peer.
const (
	// placementCreates is how many creates the test makes with a peer down.
	// At the measured rate of one in five, a run with no retry passes by
	// chance about once in a hundred.
	placementCreates = 20
	// placementAttempt and placementAttempts bound each create: six attempts
	// of 2s, inside placementWait.
	placementAttempt  = 2 * time.Second
	placementAttempts = 6
	// placementWait is each create's own deadline, the caller's wait.
	placementWait = 15 * time.Second
	// placementSettle is how long the cluster gets after the stop before the
	// first create, as in the measurement.
	placementSettle = 5 * time.Second
	// placementFormTimeout bounds the cluster forming and the R3 stream's
	// first create.
	placementFormTimeout = 60 * time.Second
)

func TestAnEphemeralCreateWithAPeerDownReturnsWithinItsWait(t *testing.T) {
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

	// Stop a stream peer that isn't the client's server, and let the
	// cluster notice.
	servers[2].Kill()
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
		time.Sleep(200 * time.Millisecond)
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

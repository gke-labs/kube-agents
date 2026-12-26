package lib

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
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

	// busLoopbackHost, busRouteURLPrefix, busClusterNamePrefix, and
	// busServerNameFmt configure the local three-node bustest cluster.
	busLoopbackHost      = "127.0.0.1"
	busRouteURLPrefix    = "nats://127.0.0.1:"
	busClusterNamePrefix = "bus-"
	busServerNameFmt     = "n%d"

	// busConfFileName and busConfFileMode write the per-server nats.conf for
	// bustest.StartProcess; busRoutePoolDisabled sets pool_size: -1 to keep a
	// single route per peer as the rendered production nats.conf does.
	busConfFileName      = "nats.conf"
	busConfFileMode      = 0o600
	busRoutePoolDisabled = -1

	// busAddressInUse matches the nats-server startup error when a reserved
	// route port is taken before the child process binds it.
	busAddressInUse = "address already in use"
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

// busPortPicker reserves n distinct loopback route ports for one cluster
// startup attempt.
type busPortPicker func(testing.TB, int) []int

// startBusCluster starts three JetStream servers routed to each other through
// bustest, embedded or from the binary it names, with one route per peer
// (pool_size: -1), and waits until all three list both peers, run clustered
// JetStream under one meta leader, and settle to one route connection per peer.
func startBusCluster(t *testing.T) []bustest.Server {
	t.Helper()
	return startBusClusterOn(t, bustest.FreePorts)
}

// startBusClusterOn is startBusCluster taking each attempt's route ports from
// pick, retrying up to clusterStartAttempts times when another socket claims a
// route port before its server binds it.
func startBusClusterOn(t *testing.T, pick busPortPicker) []bustest.Server {
	t.Helper()
	bin := bustest.Binary(t)
	var servers []bustest.Server
	for attempt := 1; ; attempt++ {
		var unrouted string
		servers, unrouted = tryStartBusCluster(t, bin, pick)
		if unrouted == "" {
			break
		}
		if attempt == clusterStartAttempts {
			t.Fatalf("each of %d clusters had a server that never bound its route port (last: %s)", clusterStartAttempts, unrouted)
		}
		t.Logf("nats-server %s never bound its route port; starting the cluster again on fresh ports", unrouted)
	}
	deadline := time.Now().Add(placementFormTimeout)
	for {
		routed, settled, clustered, leaders := 0, 0, 0, 0
		for _, s := range servers {
			if peers, err := busRoutePeers(s); err == nil && hasAllClusterPeers(s.Name(), peers, servers) {
				routed++
			}
			if s.NumRoutes() == clusterSize-1 {
				settled++
			}
			if s.JetStreamIsClustered() {
				clustered++
			}
			if s.JetStreamIsLeader() {
				leaders++
			}
		}
		if routed == len(servers) && settled == len(servers) && clustered == len(servers) && leaders == 1 {
			return servers
		}
		if time.Now().After(deadline) {
			for _, s := range servers {
				peers, err := busRoutePeers(s)
				t.Logf("server %s: peers=%v (err=%v), numRoutes=%d, clustered=%v, leader=%v",
					s.Name(), peers, err, s.NumRoutes(), s.JetStreamIsClustered(), s.JetStreamIsLeader())
			}
			t.Fatalf("after %s: %d of %d routed, %d settled, %d clustered, %d meta leaders",
				placementFormTimeout, routed, len(servers), settled, clustered, leaders)
		}
		time.Sleep(placementPollInterval)
	}
}

// tryStartBusCluster starts one clusterSize-server cluster attempt, shutting
// down any already-started peers and naming the server that lost its route
// port when a route bind collides.
func tryStartBusCluster(t *testing.T, bin string, pick busPortPicker) ([]bustest.Server, string) {
	t.Helper()
	ports := pick(t, clusterSize)
	if len(ports) != clusterSize {
		t.Fatalf("picked %d route ports, want %d", len(ports), clusterSize)
	}
	routes := make([]string, 0, len(ports))
	for _, p := range ports {
		routes = append(routes, busRouteURLPrefix+strconv.Itoa(p))
	}
	base := t.TempDir()
	// Each test attempt's own cluster name: a route that reaches another run's
	// server is refused instead of merging the two.
	clusterName := busClusterNamePrefix + strconv.Itoa(ports[0])
	servers := make([]bustest.Server, 0, len(ports))
	for i, p := range ports {
		name := fmt.Sprintf(busServerNameFmt, i)
		s, portTaken := tryStartBusServer(t, bin, name, filepath.Join(base, strconv.Itoa(i)), clusterName, p, routes)
		if portTaken {
			for _, started := range servers {
				started.Shutdown()
			}
			return nil, name
		}
		servers = append(servers, s)
	}
	return servers, ""
}

// tryStartBusServer starts one clustered JetStream server with pool_size: -1,
// either as a child process of bin or embedded, and reports whether its route
// port was taken before bind.
func tryStartBusServer(t *testing.T, bin, name, storeDir, clusterName string, clusterPort int, routes []string) (bustest.Server, bool) {
	t.Helper()
	if bin != "" {
		conf := writeBusClusterConf(t, name, storeDir, clusterName, clusterPort, routes)
		p, err := bustest.StartProcess(t, bin, conf, serverReadyTimeout)
		if err != nil {
			if isBusAddressInUse(err) {
				return nil, true
			}
			t.Fatalf("%s: %v", name, err)
		}
		if p.ClusterPort() == 0 {
			p.Shutdown()
			return nil, true
		}
		return p, false
	}
	so := &natsserver.Options{
		ServerName: name,
		Host:       busLoopbackHost,
		Port:       -1,
		JetStream:  true,
		StoreDir:   storeDir,
		NoSigs:     true,
		NoLog:      true,
		Cluster: natsserver.ClusterOpts{
			Name:     clusterName,
			Host:     busLoopbackHost,
			Port:     clusterPort,
			PoolSize: busRoutePoolDisabled,
		},
		Routes: natsserver.RoutesFromStr(strings.Join(routes, ",")),
	}
	s, err := natsserver.NewServer(so)
	if err != nil {
		t.Fatalf("NewServer %s: %v", name, err)
	}
	go s.Start()
	e := bustest.Embedded{Server: s}
	if s.ReadyForConnections(serverReadyTimeout) && e.ClusterPort() != 0 {
		t.Cleanup(e.Shutdown)
		return e, false
	}
	clientAddr := s.Addr()
	routePort := e.ClusterPort()
	e.Shutdown()
	if clientAddr != nil && routePort == 0 {
		return nil, true
	}
	t.Fatalf("nats-server %s not ready: client listener %v, route port %d", name, clientAddr, routePort)
	return nil, false
}

// isBusAddressInUse reports whether err is a child-process startup exit caused
// by another listener holding the server's configured route port.
func isBusAddressInUse(err error) bool {
	return errors.Is(err, bustest.ErrExited) && strings.Contains(strings.ToLower(err.Error()), busAddressInUse)
}

// writeBusClusterConf renders a child-process nats.conf matching bustest's
// cluster options plus pool_size: -1.
func writeBusClusterConf(t *testing.T, name, storeDir, clusterName string, clusterPort int, routes []string) string {
	t.Helper()
	var b strings.Builder
	fmt.Fprintf(&b, "server_name: %q\nhost: %q\nport: -1\n", name, busLoopbackHost)
	fmt.Fprintf(&b, "jetstream {\n  store_dir: %q\n}\n", storeDir)
	fmt.Fprintf(&b, "cluster {\n  name: %q\n  host: %q\n  port: %d\n  pool_size: %d\n  routes: [\n",
		clusterName, busLoopbackHost, clusterPort, busRoutePoolDisabled)
	for _, r := range routes {
		fmt.Fprintf(&b, "    %q\n", r)
	}
	b.WriteString("  ]\n}\n")
	path := filepath.Join(t.TempDir(), busConfFileName)
	if err := os.WriteFile(path, []byte(b.String()), busConfFileMode); err != nil {
		t.Fatalf("write %s config: %v", name, err)
	}
	return path
}

// busRoutePeers returns the distinct peer server names listed in s.Routez().
func busRoutePeers(s bustest.Server) ([]string, error) {
	rz, err := s.Routez()
	if err != nil {
		return nil, err
	}
	var peers []string
	for _, r := range rz.Routes {
		if r.RemoteName != "" && r.RemoteName != s.Name() && !slices.Contains(peers, r.RemoteName) {
			peers = append(peers, r.RemoteName)
		}
	}
	slices.Sort(peers)
	return peers, nil
}

// hasAllClusterPeers reports whether peers lists every member of servers
// other than self.
func hasAllClusterPeers(self string, peers []string, servers []bustest.Server) bool {
	if len(peers) != len(servers)-1 {
		return false
	}
	for _, other := range servers {
		if other.Name() == self {
			continue
		}
		if !slices.Contains(peers, other.Name()) {
			return false
		}
	}
	return true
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

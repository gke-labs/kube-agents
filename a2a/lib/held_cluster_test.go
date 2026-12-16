package lib

// A held stop on a three-node JetStream cluster (#4849): the holders connect
// to servers other than the consumer's leader, so the stop's unsubscribe and
// the handler's give-back both cross a route before they reach it. This one
// passes on the lib before #4849's fix too: the race shows on one server,
// the shape installs run today. It guards that the drain-first stop keeps
// working where production is headed. Its cluster comes from bustest, so the
// version workflow runs it on the shipped nats-server and each upgrade hop.

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

// clusterSize is the cluster an install runs (R3).
const clusterSize = 3

// clusterStartAttempts is how many clusters startCluster and startBusCluster
// start, each on fresh route ports, before a server that never binds its route
// port fails the test.
const clusterStartAttempts = 3

// serverReadyTimeout is how long tryStartCluster and tryStartBusServer wait
// for each server to listen.
const serverReadyTimeout = 10 * time.Second

// clusterRouteTimeout is how long tryStartCluster waits for every server in
// the cluster to connect its route mesh to the other clusterSize-1 peers.
const clusterRouteTimeout = 10 * time.Second

// clusterTestTimeout bounds the full cross-route hand-back test across R3
// stream/consumer Raft setup and all delivery rounds on external binaries.
const clusterTestTimeout = 3 * time.Minute

// clusterMetaWaitTimeout is the setup budget for JetStream R3 stream creation,
// durable consumer leader election, and follower cross-route pull readiness.
const clusterMetaWaitTimeout = 60 * time.Second

// clusterStreamAttemptTimeout bounds a single R3 stream, consumer, or
// follower pull-readiness RPC while waiting for Raft and route convergence
// under load.
const clusterStreamAttemptTimeout = 5 * time.Second

// clusterHandBackRounds is how many cross-route SubscribeHeld/Stop hand-offs
// the test runs across the follower nodes.
const clusterHandBackRounds = 50

// clusterHandBackWait bounds how long a round waits for cross-route
// redelivery or subscription drain after Stop (one quarter of the 1-minute
// AckWait that detects a failed give-back).
const clusterHandBackWait = 15 * time.Second

// clusterTasksSubjects and clusterTasksMaxAge match the TASKS stream
// configuration used by held-delivery tests.
const (
	clusterTasksSubjects = "a2a.tasks.>"
	clusterTasksMaxAge   = 72 * time.Hour
)

// clusterProfile, clusterTaskID, clusterConsumerAckWait, and the requester/task
// identifiers configure the durable consumer and test message for the
// cross-route hand-back test.
const (
	clusterProfile               = "cluster"
	clusterTaskID                = "task-cluster"
	clusterConsumerAckWait       = time.Minute
	clusterRequesterName         = "requester"
	clusterHolderNamePrefix      = "holder-"
	clusterRequesterSession      = "chatops"
	clusterTaskContextPrefix     = "ctx-"
	clusterTaskCorrelationPrefix = "corr-"
)

// clusterConsumerNextSubjectFmt, clusterPullNoWaitPayload,
// clusterPullStatusHeader, and clusterPullNoMsgsStatus probe follower-to-leader
// pull readiness before round 0 submits the task.
const (
	clusterConsumerNextSubjectFmt = "$JS.API.CONSUMER.MSG.NEXT.%s.%s"
	clusterPullNoWaitPayload      = `{"batch":1,"no_wait":true}`
	clusterPullStatusHeader       = "Status"
	clusterPullNoMsgsStatus       = "404"
)

// Loopback listener and fake-process constants for the route-port collision
// retry tests.
const (
	clusterLoopbackNet       = "tcp"
	clusterLoopbackAnyPort   = "127.0.0.1:0"
	clusterRetryMinAttempts  = 2
	clusterFakeBinaryName    = "nats-server"
	clusterFakeBinaryVersion = "2.14.10"
	clusterFakeBinaryMode    = 0o700
	clusterFakePidFileName   = "n0.pid"
	clusterFakeFirstName     = "n0"
	clusterFakeSecondName    = "n1"
)

func freePort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()
	return ln.Addr().(*net.TCPAddr).Port
}

// startCluster runs clusterSize JetStream servers routed to each other.
// freePort releases each route port before its server binds it, so another
// socket can take the port in between. That server then listens for clients
// but not for routes and never becomes ready (#5056). A cluster with such a
// server is shut down and started again on fresh ports.
func startCluster(t *testing.T) []*natsserver.Server {
	t.Helper()
	return startClusterOn(t, freePort)
}

// startClusterOn is startCluster with the route ports taken from pick, so a
// test can hand it a port that another socket holds.
func startClusterOn(t *testing.T, pick func(*testing.T) int) []*natsserver.Server {
	t.Helper()
	for attempt := 1; ; attempt++ {
		servers, unrouted := tryStartCluster(t, pick)
		if unrouted == nil {
			return servers
		}
		for _, s := range servers {
			s.Shutdown()
			s.WaitForShutdown()
		}
		if attempt == clusterStartAttempts {
			t.Fatalf("each of %d clusters had a server that never bound its route port (last: %s)", clusterStartAttempts, unrouted.Name())
		}
		t.Logf("nats-server %s never bound its route port; starting the cluster again on fresh ports", unrouted.Name())
	}
}

// tryStartCluster starts one cluster, and returns with it the server that
// listens for clients but not for routes, or nil when every server is ready.
func tryStartCluster(t *testing.T, pick func(*testing.T) int) ([]*natsserver.Server, *natsserver.Server) {
	t.Helper()
	ports := make([]int, clusterSize)
	for i := range ports {
		ports[i] = pick(t)
	}
	var routes []*url.URL
	for _, p := range ports {
		routes = append(routes, &url.URL{Scheme: "nats-route", Host: fmt.Sprintf("127.0.0.1:%d", p)})
	}
	servers := make([]*natsserver.Server, clusterSize)
	for i := range servers {
		i := i
		opts := &natsserver.Options{
			ServerName: fmt.Sprintf("n%d", i), Host: "127.0.0.1", Port: -1,
			JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
			Cluster: natsserver.ClusterOpts{Name: "held", Host: "127.0.0.1", Port: ports[i]},
			Routes:  routes,
		}
		opts.Cluster.PoolSize = -1
		s, err := natsserver.NewServer(opts)
		if err != nil {
			t.Fatalf("NewServer: %v", err)
		}
		go s.Start()
		t.Cleanup(func() {
			s.Shutdown()
			s.WaitForShutdown()
		})
		servers[i] = s
	}
	for _, s := range servers {
		if s.ReadyForConnections(serverReadyTimeout) {
			continue
		}
		// A server binds its route port right after its client port, so one
		// that listens only for clients lost its route port.
		client, route := s.Addr(), s.ClusterAddr()
		if client != nil && route == nil {
			return servers, s
		}
		t.Fatalf("nats-server %s not ready: client listener %v, route listener %v", s.Name(), client, route)
	}
	waitFor(t, clusterRouteTimeout, "cluster routes", func() bool {
		for _, s := range servers {
			if s.NumRoutes() != clusterSize-1 {
				return false
			}
		}
		return true
	})
	return servers, nil
}

// TestStartClusterStartsAgainWhenARoutePortIsTaken pins the #5056 retry and
// the nats-server behaviour it rests on: a server whose route port another
// socket holds still listens for clients, tryStartCluster names it, and
// startCluster starts the cluster again on fresh ports. If a nats-server
// upgrade stops binding the client listener first, this test fails rather
// than the flake coming back under another message.
func TestStartClusterStartsAgainWhenARoutePortIsTaken(t *testing.T) {
	held, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer held.Close()
	heldPort := held.Addr().(*net.TCPAddr).Port
	picks := 0
	pick := func(t *testing.T) int {
		picks++
		if picks == 1 {
			return heldPort
		}
		return freePort(t)
	}
	servers := startClusterOn(t, pick)
	if picks < 2*clusterSize {
		t.Fatalf("picked %d route ports, want at least %d: the cluster with the held port was not started again", picks, 2*clusterSize)
	}
	for _, s := range servers {
		if s.ClusterAddr() == nil {
			t.Fatalf("nats-server %s has no route listener", s.Name())
		}
	}
}

// TestStartBusClusterStartsAgainWhenARoutePortIsTaken verifies that
// startBusClusterOn shuts down a partial cluster and retries on fresh ports
// when a route port is held in whichever server mode bustest selects (embedded
// by default, real nats-server binary when A2A_BUS_NATS_SERVER_BIN is set),
// and also covers the child-process "address already in use" path directly
// during embedded unit-test runs.
func TestStartBusClusterStartsAgainWhenARoutePortIsTaken(t *testing.T) {
	held, err := net.Listen(clusterLoopbackNet, clusterLoopbackAnyPort)
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer held.Close()
	heldPort := held.Addr().(*net.TCPAddr).Port

	attempts := 0
	pick := func(tb testing.TB, n int) []int {
		tb.Helper()
		attempts++
		ports := bustest.FreePorts(tb, n)
		if attempts == 1 {
			ports[n-1] = heldPort
		}
		return ports
	}
	servers := startBusClusterOn(t, pick)
	if attempts < clusterRetryMinAttempts {
		t.Fatalf("picked %d port sets, want at least %d: the cluster with the held port was not started again", attempts, clusterRetryMinAttempts)
	}
	for _, s := range servers {
		if got := s.ClusterPort(); got == 0 || got == heldPort {
			t.Fatalf("nats-server %s route port = %d, want bound on a port other than held port %d", s.Name(), got, heldPort)
		}
		if got := s.NumRoutes(); got != clusterSize-1 {
			t.Fatalf("nats-server %s holds %d routes, want %d", s.Name(), got, clusterSize-1)
		}
	}

	if bustest.Binary(t) == "" {
		monitor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprintf(w, `{"server_name":%q}`, clusterFakeFirstName)
		}))
		t.Cleanup(monitor.Close)
		dir := t.TempDir()
		pidFile := filepath.Join(dir, clusterFakePidFileName)
		fakeBin := filepath.Join(dir, clusterFakeBinaryName)
		script := fmt.Sprintf(`#!/usr/bin/env bash
if [ "$1" = --version ]; then echo 'nats-server: v%s'; exit 0; fi
conf="$2"
if grep -q '  port: %d$' "$conf"; then
  echo 'Error listening on router port: listen tcp 127.0.0.1:%d: bind: address already in use'
  exit 1
fi
pdir=$(sed -n 's/^ports_file_dir: "\(.*\)"$/\1/p' "$conf")
cport=$(sed -n 's/^  port: \([0-9]*\)$/\1/p' "$conf")
echo $$ > %q
printf '{"nats":["nats://127.0.0.1:1"],"monitoring":[%q],"cluster":["nats://127.0.0.1:'"$cport"'"]}' > "$pdir/x_$$.ports"
exec sleep 300
`, clusterFakeBinaryVersion, heldPort, heldPort, pidFile, monitor.URL)
		if err := os.WriteFile(fakeBin, []byte(script), clusterFakeBinaryMode); err != nil {
			t.Fatalf("write fake nats-server: %v", err)
		}
		gotServers, unrouted := tryStartBusCluster(t, fakeBin, func(tb testing.TB, n int) []int {
			tb.Helper()
			ports := bustest.FreePorts(tb, n)
			ports[1] = heldPort
			return ports
		})
		if gotServers != nil || unrouted != clusterFakeSecondName {
			t.Fatalf("tryStartBusCluster with held port on %s = (%v, %q), want (nil, %q)", clusterFakeSecondName, gotServers, unrouted, clusterFakeSecondName)
		}
		rawPid, err := os.ReadFile(pidFile)
		if err != nil {
			t.Fatalf("expected %s to have started before %s failed: %v", clusterFakeFirstName, clusterFakeSecondName, err)
		}
		n0Pid, err := strconv.Atoi(strings.TrimSpace(string(rawPid)))
		if err != nil {
			t.Fatalf("parse %s pid %q: %v", clusterFakeFirstName, string(rawPid), err)
		}
		if syscall.Kill(n0Pid, 0) == nil {
			t.Fatalf("%s (pid %d) is still running after partial cluster startup failed", clusterFakeFirstName, n0Pid)
		}
	}
}

func TestHeldStopHandsBackAtOnceAcrossAClusterRoute(t *testing.T) {
	servers := startBusCluster(t)
	ctx, cancel := context.WithTimeout(context.Background(), clusterTestTimeout)
	t.Cleanup(cancel)
	setupCtx, cancelSetup := context.WithTimeout(ctx, clusterMetaWaitTimeout)
	defer cancelSetup()
	setupDeadline := time.Now().Add(clusterMetaWaitTimeout)

	admin, err := nats.Connect(servers[0].ClientURL())
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer admin.Close()
	js, err := jetstream.New(admin)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	waitFor(t, time.Until(setupDeadline), "a JetStream meta leader", func() bool {
		sctx, scancel := context.WithTimeout(setupCtx, clusterStreamAttemptTimeout)
		_, err := js.CreateOrUpdateStream(sctx, jetstream.StreamConfig{
			Name: TasksStream, Subjects: []string{clusterTasksSubjects}, Retention: jetstream.LimitsPolicy,
			MaxAge: clusterTasksMaxAge, Replicas: clusterSize,
		})
		scancel()
		return err == nil
	})
	req, err := Connect(ctx, servers[0].ClientURL(), WithName(clusterRequesterName))
	if err != nil {
		t.Fatalf("Connect requester: %v", err)
	}
	t.Cleanup(req.Close)
	h := &heldHarness{t: t, ctx: ctx, req: req, profile: clusterProfile, url: servers[0].ClientURL()}
	var ci *jetstream.ConsumerInfo
	waitFor(t, time.Until(setupDeadline), "a consumer leader", func() bool {
		c := h.cfg()
		ectx, ecancel := context.WithTimeout(setupCtx, clusterStreamAttemptTimeout)
		err := req.EnsureHeldConsumer(ectx, HeldConsumerConfig{
			Stream: c.Stream, Durable: c.Durable, FilterSubject: c.Subject,
			MaxAckPending: 1, AckWait: clusterConsumerAckWait,
		})
		ecancel()
		if err != nil {
			return false
		}
		lctx, lcancel := context.WithTimeout(setupCtx, clusterStreamAttemptTimeout)
		cons, err := js.Consumer(lctx, TasksStream, c.Durable)
		lcancel()
		if err != nil {
			return false
		}
		ictx, icancel := context.WithTimeout(setupCtx, clusterStreamAttemptTimeout)
		info, err := cons.Info(ictx)
		icancel()
		if err != nil || info.Cluster == nil || info.Cluster.Leader == "" {
			return false
		}
		for _, s := range servers {
			if s.Name() == info.Cluster.Leader {
				ci = info
				return true
			}
		}
		return false
	})
	// Both holders on followers, so neither talks to the leader directly.
	var holders []*Client
	for _, s := range servers {
		if s.Name() == ci.Cluster.Leader {
			continue
		}
		c, err := Connect(ctx, s.ClientURL(), WithName(clusterHolderNamePrefix+s.Name()))
		if err != nil {
			t.Fatalf("Connect holder: %v", err)
		}
		t.Cleanup(c.Close)
		holders = append(holders, c)
	}
	if len(holders) != clusterSize-1 {
		t.Fatalf("leader %q not among the servers", ci.Cluster.Leader)
	}
	pullSubject := fmt.Sprintf(clusterConsumerNextSubjectFmt, h.cfg().Stream, h.cfg().Durable)
	for _, holder := range holders {
		waitFor(t, time.Until(setupDeadline), "follower cross-route consumer pull readiness", func() bool {
			nc, _ := holder.conn()
			if nc == nil {
				return false
			}
			pctx, pcancel := context.WithTimeout(setupCtx, clusterStreamAttemptTimeout)
			msg, err := nc.RequestWithContext(pctx, pullSubject, []byte(clusterPullNoWaitPayload))
			pcancel()
			return err == nil && msg != nil && msg.Header.Get(clusterPullStatusHeader) == clusterPullNoMsgsStatus
		})
	}
	cancelSetup()

	env, err := NewMessageEnvelope(
		Party{Session: clusterRequesterSession},
		clusterTaskID,
		clusterTaskContextPrefix+clusterTaskID,
		clusterTaskCorrelationPrefix+clusterTaskID,
		validMessagePayload(),
		WithTo(Party{Session: h.profile}),
	)
	if err != nil {
		t.Fatalf("build submission: %v", err)
	}
	if err := req.Publish(ctx, TaskInSubject(h.profile, clusterTaskID), env, WithResend(), ResendOnNoResponders()); err != nil {
		t.Fatalf("publish submission: %v", err)
	}
	for round := 0; round < clusterHandBackRounds; round++ {
		held := make(chan struct{}, 1)
		sub, err := holders[round%2].SubscribeHeld(ctx, h.cfg(), func(ctx context.Context, d Delivery) {
			select {
			case held <- struct{}{}:
			default:
			}
			<-ctx.Done()
		})
		if err != nil {
			t.Fatalf("round %d: SubscribeHeld: %v", round, err)
		}
		select {
		case <-held:
		case <-time.After(clusterHandBackWait):
			sub.Stop()
			t.Fatalf("round %d: the task wasn't handed back within %s of the last holder's stop (AckWait is %s)", round, clusterHandBackWait, clusterConsumerAckWait)
		}
		sub.Stop()
		wctx, cancel := context.WithTimeout(ctx, clusterHandBackWait)
		err = sub.Wait(wctx)
		cancel()
		if err != nil {
			t.Fatalf("round %d: Wait after Stop: %v", round, err)
		}
	}
}

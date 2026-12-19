package controller

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

const (
	// realServerRequiredEnv, set by the bus version workflow, turns the skip
	// below into a failure: that job is the only place this test runs (#8614).
	realServerRequiredEnv = "A2A_BUS_REAL_SERVER_REQUIRED"
	// realBusStreamCreateTimeout bounds creating the R3 TASKS stream once the
	// JetStream meta group has formed.
	realBusStreamCreateTimeout = 60 * time.Second
	// realBusStreamCreateAttemptTimeout bounds a single CreateStream attempt.
	realBusStreamCreateAttemptTimeout = 5 * time.Second
	// realBusGateConvergeTimeout bounds waiting for the version gate to observe
	// all stream replicas current after stream creation.
	realBusGateConvergeTimeout = 30 * time.Second
	// realBusPollInterval is the pause between retries during cluster formation,
	// stream creation, and gate convergence.
	realBusPollInterval = 250 * time.Millisecond
)

// The walk's gate against three real nats-servers of the binary
// A2A_BUS_NATS_SERVER_BIN names (#8445). The rig's other tests feed the gate
// decoded answers; this one gives it each server's own /varz and /jsz, read
// with the decoders the operator uses, so a field a version renames or moves
// fails here rather than on a cluster. The reads are the operator's own
// decoders and HTTP client at each server's own monitoring listener, where
// production goes by pod IP on the monitor port; the version read keeps the
// operator's ordinal fence and its server-name check. Not covered: the pod
// lookups and URL building, and the production config's named account (the
// servers here keep their streams in the global account).
func TestTheGateReadsARealServerAtItsVersion(t *testing.T) {
	bin := bustest.Binary(t)
	if bin == "" {
		if os.Getenv(realServerRequiredEnv) != "" {
			t.Fatalf("%s is set but %s is unset: this test has no embedded form, so it would skip", realServerRequiredEnv, bustest.BinEnv)
		}
		t.Skipf("%s is unset: the gate's real-server read needs a nats-server binary (hack/nats-server-bin.sh fetches the pinned one)", bustest.BinEnv)
	}
	// bustest.Binary has held the binary to this version, so the hop the gate
	// is held to doesn't come from the /varz it is reading.
	version, ok := parseA2ABusServerVersion(os.Getenv(bustest.VersionEnv))
	if !ok {
		t.Fatalf("%s=%q is not a server version", bustest.VersionEnv, os.Getenv(bustest.VersionEnv))
	}
	rig := newBusWalkRig(t, 3, version.String())

	ports := bustest.FreePorts(t, 3)
	routes := make([]string, 0, len(ports))
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	monitor := map[string]string{}
	var servers []*bustest.Process
	for i, port := range ports {
		name := "test-agent-a2a-nats-" + strconv.Itoa(i)
		s := bustest.Start(t, bustest.Options{
			Name: name, StoreDir: t.TempDir(),
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: port, Routes: routes,
		})
		p, ok := s.(*bustest.Process)
		if !ok {
			t.Fatalf("%s started embedded with %s set", name, bustest.BinEnv)
		}
		monitor[name] = p.MonitorURL()
		servers = append(servers, p)
	}

	r := rig.poller.r
	r.busVarz = func(ctx context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		return a2aBusReadVarzAt(ctx, monitor[pod.Name]+a2aBusVarzPath, pod.Name)
	}
	r.busServerViews = func(ctx context.Context, _ *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) ([]a2aBusServerView, error) {
		var views []a2aBusServerView
		for i := 0; i < int(*sts.Spec.Replicas); i++ {
			name := sts.Name + "-" + strconv.Itoa(i)
			resp, err := realBusGet(ctx, monitor[name]+a2aBusJszPath)
			if err != nil {
				views = append(views, a2aBusServerView{Pod: name, Err: err})
				continue
			}
			views = append(views, decodeA2ABusServerView(name, resp))
			_ = resp.Body.Close()
		}
		return views, nil
	}
	// The last decode of each server's streams, kept so the test can check
	// that the stream half of the gate judged a real replica group: the gate
	// passes a server that reports no streams at all, so without this a
	// renamed /jsz stream field would pass here too.
	var streamsMu sync.Mutex
	decoded := map[string]map[string]a2aBusStreamCluster{}
	r.busServerStreams = func(ctx context.Context, _ *agentv1alpha1.PlatformAgent, pod string) (map[string]a2aBusStreamCluster, error) {
		resp, err := realBusGet(ctx, monitor[pod]+a2aBusJszPath+a2aBusJszStreamsQuery)
		if err != nil {
			return nil, err
		}
		defer func() { _ = resp.Body.Close() }()
		streams, err := decodeA2ABusServerStreams(resp.Body)
		streamsMu.Lock()
		decoded[pod] = streams
		streamsMu.Unlock()
		return streams, err
	}

	// Wait for the three servers to peer and elect a JetStream meta leader
	// before creating the stream; election retries can take up to
	// a2aClusterFormDeadline on a loaded runner and must not eat into
	// CreateStream's own timeout.
	formDeadline := time.Now().Add(a2aClusterFormDeadline)
	for {
		peered := 0
		clustered := 0
		leaders := 0
		for _, s := range servers {
			if realBusPeerCount(s) >= len(servers)-1 {
				peered++
			}
			if s.JetStreamIsClustered() {
				clustered++
			}
			if s.JetStreamIsLeader() {
				leaders++
			}
		}
		if peered == len(servers) && clustered == len(servers) && leaders == 1 {
			break
		}
		if time.Now().After(formDeadline) {
			for _, s := range servers {
				t.Logf("%s: peers %d (routes %d), meta leader %v, clustered %v\n%s", s.Name(), realBusPeerCount(s), s.NumRoutes(), s.JetStreamIsLeader(), s.JetStreamIsClustered(), s.LogTail())
			}
			t.Fatalf("the three servers did not form a JetStream cluster with one meta leader within %s (peered=%d, clustered=%d, leaders=%d)", a2aClusterFormDeadline, peered, clustered, leaders)
		}
		time.Sleep(realBusPollInterval)
	}

	// One replicated stream, so the per-stream read has a replica group to
	// judge.
	nc, err := nats.Connect(servers[0].ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	createCtx, createCancel := context.WithTimeout(context.Background(), realBusStreamCreateTimeout)
	defer createCancel()
	for {
		attempt, done := context.WithTimeout(createCtx, realBusStreamCreateAttemptTimeout)
		_, err := js.CreateStream(attempt, jetstream.StreamConfig{Name: "TASKS", Subjects: []string{"tasks.>"}, Replicas: 3})
		done()
		if err == nil {
			break
		}
		if createCtx.Err() != nil {
			for _, s := range servers {
				t.Logf("%s: peers %d (routes %d), meta leader %v, clustered %v\n%s", s.Name(), realBusPeerCount(s), s.NumRoutes(), s.JetStreamIsLeader(), s.JetStreamIsClustered(), s.LogTail())
			}
			t.Fatalf("creating an R3 stream on the three servers: %v", err)
		}
		time.Sleep(realBusPollInterval)
	}

	// The gate is one read, and a just-formed cluster can take a moment to
	// show every replica current; the walk's dwell absorbs that, so here
	// only the last read before the deadline is held against it.
	gateCtx, gateCancel := context.WithTimeout(context.Background(), realBusGateConvergeTimeout)
	defer gateCancel()
	var g a2aBusGateResult
	for g = rig.gate(version.String()); !g.Pass && gateCtx.Err() == nil; g = rig.gate(version.String()) {
		time.Sleep(realBusPollInterval)
	}
	if !g.Pass || !g.Settled || g.Failed != "" {
		t.Fatalf("gate at the binary's own version %s = %+v, want a pass", version, g)
	}
	// The pass has to rest on the stream: its leader's report, as decoded,
	// names all three servers, each current. The key is account/stream, and
	// decodeA2ABusServerStreams keys every account's streams the same way, so
	// "$G/TASKS" here stands for the production account's streams.
	streamsMu.Lock()
	var leaderView *a2aBusStreamCluster
	for pod, streams := range decoded {
		if c, ok := streams["$G/TASKS"]; ok && c.Leader == pod {
			leaderView = &c
		}
	}
	streamsMu.Unlock()
	if leaderView == nil {
		t.Fatalf("no server's decoded /jsz streams named itself leader of TASKS (decoded %v): the stream half of the gate judged nothing", decoded)
	}
	current := map[string]bool{}
	for _, m := range leaderView.Members {
		if m.Current {
			current[m.Name] = true
		}
	}
	for name := range monitor {
		if !current[name] {
			t.Fatalf("TASKS's leader %s reports members %+v: want %s among them, current", leaderView.Leader, leaderView.Members, name)
		}
	}

	next := version
	next.Patch++
	g = rig.gate(next.String())
	want := fmt.Sprintf("reports NATS server %s, not %s", version, next)
	if g.Pass || !strings.Contains(g.Failed, want) || !strings.Contains(g.Failed, "test-agent-a2a-nats-") {
		t.Fatalf("gate at %s = %+v, want a failure naming a server and %q", next, g, want)
	}
}

// realBusGet is the operator's monitor read (a2aBusJszClient, its timeout
// and size cap) at a URL the test names. It mirrors the HTTP half of
// readA2ABusServerView and readA2ABusServerStreams, the /jsz counterparts of
// a2aBusReadVarzAt: the no-proxy, no-redirect client, a2aBusVarzTimeout and
// a2aBusJszMaxBytes. Those reads build their own pod-IP URL, so the test
// can't call them; keep this in step if they change.
func realBusGet(ctx context.Context, url string) (*http.Response, error) {
	ctx, cancel := context.WithTimeout(ctx, a2aBusVarzTimeout)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		cancel()
		return nil, err
	}
	resp, err := a2aBusJszClient.Do(req)
	if err != nil {
		cancel()
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		_ = resp.Body.Close()
		cancel()
		return nil, fmt.Errorf("%s answered %s", url, resp.Status)
	}
	resp.Body = cancelOnClose{io.LimitReader(resp.Body, a2aBusJszMaxBytes), resp.Body, cancel}
	return resp, nil
}

type cancelOnClose struct {
	io.Reader
	body   io.Closer
	cancel context.CancelFunc
}

func (c cancelOnClose) Close() error {
	defer c.cancel()
	return c.body.Close()
}

type routezReader interface {
	Routez() (*natsserver.Routez, error)
}

// realBusPeerCount returns the number of distinct peer server names reported
// by s's /routez, or 0 if /routez cannot be read yet. NumRoutes counts pooled
// route connections rather than distinct peers.
func realBusPeerCount(s routezReader) int {
	rz, err := s.Routez()
	if err != nil || rz == nil {
		return 0
	}
	seen := make(map[string]struct{}, len(rz.Routes))
	for _, r := range rz.Routes {
		if r.RemoteName != "" {
			seen[r.RemoteName] = struct{}{}
		}
	}
	return len(seen)
}

type fakeRoutezReader struct {
	rz  *natsserver.Routez
	err error
}

func (f fakeRoutezReader) Routez() (*natsserver.Routez, error) {
	return f.rz, f.err
}

func TestRealBusPeerCount(t *testing.T) {
	cases := []struct {
		name string
		src  routezReader
		want int
	}{
		{
			name: "pooled connections to one peer count as one peer",
			src: fakeRoutezReader{rz: &natsserver.Routez{
				NumRoutes: 3,
				Routes: []*natsserver.RouteInfo{
					{RemoteName: "test-agent-a2a-nats-1"},
					{RemoteName: "test-agent-a2a-nats-1"},
					{RemoteName: "test-agent-a2a-nats-1"},
				},
			}},
			want: 1,
		},
		{
			name: "distinct peers with pooled routes and unnamed entry",
			src: fakeRoutezReader{rz: &natsserver.Routez{
				NumRoutes: 5,
				Routes: []*natsserver.RouteInfo{
					{RemoteName: "test-agent-a2a-nats-1"},
					{RemoteName: "test-agent-a2a-nats-1"},
					{RemoteName: "test-agent-a2a-nats-2"},
					{RemoteName: "test-agent-a2a-nats-2"},
					{RemoteName: ""},
				},
			}},
			want: 2,
		},
		{
			name: "routez error returns zero so caller retries",
			src:  fakeRoutezReader{err: errors.New("connection refused")},
			want: 0,
		},
		{
			name: "nil routez returns zero",
			src:  fakeRoutezReader{},
			want: 0,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := realBusPeerCount(tc.src); got != tc.want {
				t.Fatalf("realBusPeerCount() = %d, want %d", got, tc.want)
			}
		})
	}
}

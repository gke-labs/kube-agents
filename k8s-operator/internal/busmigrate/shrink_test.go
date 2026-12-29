package busmigrate

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// The tests name a cluster server's route port by slot, 16251 to 16253, and
// each test gets free ports of its own for the three slots: two runs of this
// package at once (or any other servers on the host) used to meet on the
// fixed ports and refuse to start, or route to each other.
const firstSlot, slots = 16251, 3

var (
	busPortsMu sync.Mutex
	busPorts   = map[testing.TB][]int{}
)

// clusterOf returns this test's cluster name, its route port for slot and
// the routes to all three slots. The name is the test's own (from its first
// port), so a route that reaches another run's server, which took a port in
// the moment between FreePorts and the bind, is refused for its cluster name
// instead of merging the two clusters.
func clusterOf(t *testing.T, slot int) (string, int, []string) {
	t.Helper()
	if slot < firstSlot || slot >= firstSlot+slots {
		t.Fatalf("cluster slot %d, want %d to %d", slot, firstSlot, firstSlot+slots-1)
	}
	busPortsMu.Lock()
	ports, ok := busPorts[t]
	if !ok {
		ports = bustest.FreePorts(t, slots)
		busPorts[t] = ports
		t.Cleanup(func() {
			busPortsMu.Lock()
			delete(busPorts, t)
			busPortsMu.Unlock()
		})
	}
	busPortsMu.Unlock()
	routes := make([]string, 0, slots)
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	return "bus-" + strconv.Itoa(ports[0]), ports[slot-firstSlot], routes
}

// startServer starts one bus server through bustest: embedded, or the binary
// A2A_BUS_NATS_SERVER_BIN names (#8350). A non-zero clusterPort is a slot
// (16251 to 16253) in the test's three-server cluster.
func startServer(t *testing.T, name, dir string, clusterPort int) bustest.Server {
	t.Helper()
	o := bustest.Options{Name: name, StoreDir: dir}
	if clusterPort != 0 {
		o.ClusterName, o.ClusterPort, o.Routes = clusterOf(t, clusterPort)
	}
	return bustest.Start(t, o)
}

// metaFormTimeout is how long a test cluster gets to form its meta group.
const metaFormTimeout = 30 * time.Second

// waitMetaFormed waits until the servers are one JetStream meta group: every
// server names the same leader, and the leader lists each other server as a
// current, online peer. A JetStream account answer is not enough: it needs
// only a quorum, two of three, and a raise to three replicas made while the
// third has not joined is refused (no suitable peers, peer offline). On a
// timeout it logs each server's view and log tail.
func waitMetaFormed(t *testing.T, servers ...bustest.Server) {
	t.Helper()
	deadline := time.Now().Add(metaFormTimeout)
	for {
		why := metaNotFormed(servers)
		if why == "" {
			return
		}
		if time.Now().After(deadline) {
			logServers(t, servers...)
			t.Fatalf("the servers did not form one JetStream meta group within %s: %s", metaFormTimeout, why)
		}
		time.Sleep(250 * time.Millisecond)
	}
}

// metaNotFormed says why the servers are not one meta group, "" when they are.
func metaNotFormed(servers []bustest.Server) string {
	leaderName := ""
	var leader *server.MetaClusterInfo
	for _, s := range servers {
		m := s.MetaCluster()
		switch {
		case m == nil:
			return s.Name() + " reports no meta group"
		case m.Leader == "":
			return s.Name() + " names no meta leader"
		case leaderName == "":
			leaderName = m.Leader
		case m.Leader != leaderName:
			return fmt.Sprintf("%s names %s the meta leader, another server names %s", s.Name(), m.Leader, leaderName)
		}
		if s.Name() == m.Leader {
			leader = m
		}
	}
	if leader == nil {
		return "the meta leader " + leaderName + " is not one of the servers"
	}
	for _, s := range servers {
		if s.Name() == leaderName {
			continue
		}
		i := slices.IndexFunc(leader.Replicas, func(p *server.PeerInfo) bool { return p != nil && p.Name == s.Name() })
		if i < 0 {
			return "the meta leader does not list " + s.Name()
		}
		if p := leader.Replicas[i]; !p.Current || p.Offline {
			return fmt.Sprintf("the meta leader lists %s current %v, offline %v", s.Name(), p.Current, p.Offline)
		}
	}
	return ""
}

// logServers logs each server's view of the meta group and its log tail, so
// a failure that turns on a peer can be read from the test output.
func logServers(t *testing.T, servers ...bustest.Server) {
	t.Helper()
	for _, s := range servers {
		m := s.MetaCluster()
		if m == nil {
			t.Logf("%s: no meta group view\n%s", s.Name(), s.LogTail())
			continue
		}
		peers := make([]string, 0, len(m.Replicas))
		for _, p := range m.Replicas {
			if p != nil {
				peers = append(peers, fmt.Sprintf("%s current=%v offline=%v lag=%d active=%s", p.Name, p.Current, p.Offline, p.Lag, p.Active))
			}
		}
		t.Logf("%s: meta leader %q, cluster size %d, peers %v\n%s", s.Name(), m.Leader, m.Size, peers, s.LogTail())
	}
}

func shutdown(ss ...bustest.Server) {
	for _, s := range ss {
		s.Shutdown()
	}
}

// seedBus creates a work stream and a KV bucket at the given replica count,
// the shapes the provision Job makes, with messages, a durable consumer
// partway through, and a key at revision 3.
//
// Each step retries on its own while a three-server cluster forms, and
// every step is safe to repeat: the creates are no-ops with an unchanged
// config, publishes carry a message ID the stream's duplicate window drops,
// and the ack and put steps check how far they got before acting. A retry
// can't over-fill the seed (#8245). The key is read from the stream leader,
// not by direct get, which a follower may answer before it applies a put.
// The seed is checked exactly at the end, and the check is retried too.
func seedBus(t *testing.T, url string, replicas int) {
	t.Helper()
	seedBusCountingRetries(t, url, replicas)
}

// seedBusCountingRetries is seedBus, returning how many times a step failed
// and was retried.
func seedBusCountingRetries(t *testing.T, url string, replicas int) int {
	t.Helper()
	retries := 0
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	retry := func(step string, f func() error) {
		t.Helper()
		var err error
		for i := 0; i < 30; i++ {
			if err = f(); err == nil {
				return
			}
			retries++
			time.Sleep(time.Second)
		}
		t.Fatalf("seeding the bus: %s: %v", step, err)
	}

	retry("create TASKS", func() error {
		_, err := js.AddStream(&nats.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}, Replicas: replicas,
			AllowDirect: true, MaxBytes: 1 << 30, Discard: nats.DiscardOld, Duplicates: 2 * time.Minute})
		return err
	})
	for j := 0; j < 5; j++ {
		retry(fmt.Sprintf("publish %d", j), func() error {
			_, err := js.Publish("a2a.tasks.x", []byte(fmt.Sprint(j)), nats.MsgId(fmt.Sprintf("seed-%d", j)))
			return err
		})
	}
	retry("create worker", func() error {
		_, err := js.AddConsumer("TASKS", &nats.ConsumerConfig{Durable: "worker", AckPolicy: nats.AckExplicitPolicy})
		return err
	})
	var sub *nats.Subscription
	retry("bind worker", func() error {
		s, err := js.PullSubscribe("a2a.tasks.>", "worker", nats.Bind("TASKS", "worker"))
		sub = s
		return err
	})
	defer sub.Unsubscribe()
	// unacked holds messages fetched but not yet acked. An ack that failed is
	// retried on the same message: fetching again would hand out the next
	// ones, and the floor would skip past 2 once the first are redelivered.
	var unacked []*nats.Msg
	ackAll := func() error {
		for len(unacked) > 0 {
			if err := unacked[0].AckSync(); err != nil {
				return err
			}
			unacked = unacked[1:]
		}
		return nil
	}
	retry("ack two", func() error {
		if err := ackAll(); err != nil {
			return err
		}
		ci, err := js.ConsumerInfo("TASKS", "worker")
		if err != nil {
			return err
		}
		if ci.AckFloor.Stream >= 2 {
			return nil
		}
		if ci.Delivered.Stream >= 2 {
			// Delivered, but the messages never reached us; a fetch now
			// would take seq 3. Wait for the server's state to move.
			return fmt.Errorf("worker delivered to seq %d, acked to %d", ci.Delivered.Stream, ci.AckFloor.Stream)
		}
		msgs, err := sub.Fetch(int(2-ci.Delivered.Stream), nats.MaxWait(5*time.Second))
		unacked = append(unacked, msgs...)
		if err != nil {
			return err
		}
		if err := ackAll(); err != nil {
			return err
		}
		if ci, err = js.ConsumerInfo("TASKS", "worker"); err != nil {
			return err
		}
		if ci.AckFloor.Stream < 2 {
			return fmt.Errorf("worker acked to %d after the fetch, want 2", ci.AckFloor.Stream)
		}
		return nil
	})
	var kv nats.KeyValue
	retry("create cap", func() error {
		b, err := js.CreateKeyValue(&nats.KeyValueConfig{Bucket: "cap", Replicas: replicas, History: 1, MaxBytes: 1 << 28})
		kv = b
		return err
	})
	// lastK reads cap/k from the KV stream's leader: revision 0 when unset.
	lastK := func() (uint64, string, error) {
		m, err := js.GetLastMsg("KV_cap", "$KV.cap.k")
		if errors.Is(err, nats.ErrMsgNotFound) {
			return 0, "", nil
		}
		if err != nil {
			return 0, "", err
		}
		return m.Sequence, string(m.Data), nil
	}
	for rev, v := range []string{"1", "2", "3"} {
		retry("put k="+v, func() error {
			got, _, err := lastK()
			if err != nil {
				return err
			}
			if got >= uint64(rev+1) {
				return nil
			}
			_, err = kv.Put("k", []byte(v))
			return err
		})
	}

	retry("check the seed", func() error {
		si, err := js.StreamInfo("TASKS")
		if err != nil {
			return err
		}
		ci, err := js.ConsumerInfo("TASKS", "worker")
		if err != nil {
			return err
		}
		rev, val, err := lastK()
		if err != nil {
			return err
		}
		if si.State.Msgs != 5 || si.State.LastSeq != 5 || ci.AckFloor.Stream != 2 || ci.NumPending != 3 || val != "3" || rev != 3 {
			return fmt.Errorf("TASKS %d msgs to seq %d (want 5 to 5), worker ack floor %d with %d pending (want 2, 3), cap/k %q at revision %d (want \"3\" at 3)",
				si.State.Msgs, si.State.LastSeq, ci.AckFloor.Stream, ci.NumPending, val, rev)
		}
		return nil
	})
	return retries
}

// A seed on a one-server bus has nothing to wait for, so no step retries: a
// step that reports itself unfinished on success costs every caller a retry's
// sleep, and on the last attempt fails the seed.
func TestASeedOnOneServerNeedsNoRetry(t *testing.T) {
	t.Parallel()
	s := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(s)
	if n := seedBusCountingRetries(t, s.ClientURL(), 1); n != 0 {
		t.Errorf("seeding one server retried %d times, want 0", n)
	}
}

func streamConfigs(t *testing.T, url string, names ...string) map[string]nats.StreamConfig {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	out := map[string]nats.StreamConfig{}
	for _, n := range names {
		info, err := streamInfo(context.Background(), nc, n)
		if err != nil {
			t.Fatal(err)
		}
		out[n] = info.Config
	}
	return out
}

// Three to one, end to end on embedded servers: after PinToServer every
// stream is R1 on server 0 with nothing else in its config changed, and
// server 0 restarted alone keeps every message at its sequence, the KV key
// at its revision and the consumer at its ack floor.
func TestThreeToOneKeepsTheBus(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	ctx := context.Background()
	base := t.TempDir()
	d0 := filepath.Join(base, "0")
	s0 := startServer(t, "a2a-nats-0", d0, 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	seedBus(t, s0.ClientURL(), 3)
	streams := []string{"TASKS", "KV_cap"}
	before := streamConfigs(t, s0.ClientURL(), streams...)

	nc, err := nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	if err := PinToServer(ctx, nc, "a2a-nats-0", streams, 500*time.Millisecond); err != nil {
		t.Fatal(err)
	}
	// Idempotent: a run that failed part way runs again cleanly.
	if err := PinToServer(ctx, nc, "a2a-nats-0", streams, 500*time.Millisecond); err != nil {
		t.Fatalf("second run: %v", err)
	}
	nc.Close()
	after := streamConfigs(t, s0.ClientURL(), streams...)
	for _, n := range streams {
		b, a := before[n], after[n]
		if a.Replicas != 1 {
			t.Errorf("%s replicas %d after the pin, want 1", n, a.Replicas)
		}
		b.Replicas, a.Replicas = 1, 1
		if !reflect.DeepEqual(b, a) {
			t.Errorf("%s config changed beyond the replica count:\nbefore %+v\nafter  %+v", n, b, a)
		}
	}

	shutdown(s2, s1, s0)
	alone := startServer(t, "a2a-nats-0", d0, 0)
	defer shutdown(alone)
	nc, err = nats.Connect(alone.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	si, err := js.StreamInfo("TASKS")
	if err != nil {
		t.Fatalf("TASKS on server 0 alone: %v", err)
	}
	if si.State.Msgs != 5 || si.State.FirstSeq != 1 || si.State.LastSeq != 5 {
		t.Errorf("TASKS on server 0 alone: %d msgs, sequences %d-%d; want 5, 1-5", si.State.Msgs, si.State.FirstSeq, si.State.LastSeq)
	}
	ci, err := js.ConsumerInfo("TASKS", "worker")
	if err != nil || ci.AckFloor.Stream != 2 || ci.NumPending != 3 {
		t.Errorf("worker on server 0 alone: %+v, err %v; want ack floor 2 and 3 pending", ci, err)
	}
	kv, err := js.KeyValue("cap")
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.Get("k")
	if err != nil || string(e.Value()) != "3" || e.Revision() != 3 {
		t.Errorf("cap/k on server 0 alone: %v, err %v; want 3 at revision 3", e, err)
	}
}

// A three-to-one run that fails before the bus shrinks is undone: streams the
// run pinned to R1 go back to R3 with three peers, the data intact.
func TestAFailedThreeToOneRunIsUndone(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	ctx := context.Background()
	base := t.TempDir()
	s0 := startServer(t, "a2a-nats-0", filepath.Join(base, "0"), 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	defer shutdown(s2, s1, s0)
	seedBus(t, s0.ClientURL(), 3)
	nc, err := nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	// The run got as far as pinning TASKS, then failed.
	if err := PinToServer(ctx, nc, "a2a-nats-0", []string{"TASKS"}, 500*time.Millisecond); err != nil {
		t.Fatal(err)
	}
	if err := UnpinFromServer(ctx, nc, []string{"TASKS", "KV_cap"}, 3); err != nil {
		t.Fatal(err)
	}
	for i := 0; ; i++ {
		info, err := streamInfo(ctx, nc, "TASKS")
		if err == nil && info.Config.Replicas == 3 && info.Cluster != nil && len(info.Cluster.Replicas) == 2 && info.State.Msgs == 5 {
			break
		}
		if i > 30 {
			t.Fatalf("TASKS after the undo: %+v, err %v; want R3 with two followers and 5 msgs", info, err)
		}
		time.Sleep(500 * time.Millisecond)
	}
}

// metaView is a server whose only answers are its name and meta group view.
type metaView struct {
	bustest.Server
	name string
	meta *server.MetaClusterInfo
}

func (v metaView) Name() string                         { return v.name }
func (v metaView) MetaCluster() *server.MetaClusterInfo { return v.meta }

// The wait passes only on one meta group with every server current in it; a
// quorum short of a server, the state js.AccountInfo answers in, is not it.
func TestMetaNotFormedHoldsUntilEveryServerIsCurrentUnderOneLeader(t *testing.T) {
	peer := func(name string, current, offline bool) *server.PeerInfo {
		return &server.PeerInfo{Name: name, Current: current, Offline: offline}
	}
	led := func(leader string, peers ...*server.PeerInfo) *server.MetaClusterInfo {
		return &server.MetaClusterInfo{Leader: leader, Size: 3, Replicas: peers}
	}
	follower := led("n0")
	for _, c := range []struct {
		name    string
		servers []bustest.Server
		want    string
	}{
		{"formed", []bustest.Server{metaView{name: "n0", meta: led("n0", peer("n1", true, false), peer("n2", true, false))}, metaView{name: "n1", meta: follower}, metaView{name: "n2", meta: follower}}, ""},
		{"the third server is offline to the leader", []bustest.Server{metaView{name: "n0", meta: led("n0", peer("n1", true, false), peer("n2", false, true))}, metaView{name: "n1", meta: follower}, metaView{name: "n2", meta: follower}}, "the meta leader lists n2 current false, offline true"},
		{"the leader does not list the third", []bustest.Server{metaView{name: "n0", meta: led("n0", peer("n1", true, false))}, metaView{name: "n1", meta: follower}, metaView{name: "n2", meta: follower}}, "the meta leader does not list n2"},
		{"a server names no leader", []bustest.Server{metaView{name: "n0", meta: led("n0", peer("n1", true, false), peer("n2", true, false))}, metaView{name: "n1", meta: follower}, metaView{name: "n2", meta: led("")}}, "n2 names no meta leader"},
		{"servers name different leaders", []bustest.Server{metaView{name: "n0", meta: led("n0")}, metaView{name: "n1", meta: led("n1")}, metaView{name: "n2", meta: follower}}, "n1 names n1 the meta leader, another server names n0"},
		{"a server reports no meta group", []bustest.Server{metaView{name: "n0", meta: led("n0")}, metaView{name: "n1"}, metaView{name: "n2", meta: follower}}, "n1 reports no meta group"},
		{"the leader is none of the servers", []bustest.Server{metaView{name: "n0", meta: led("x")}, metaView{name: "n1", meta: led("x")}, metaView{name: "n2", meta: led("x")}}, "the meta leader x is not one of the servers"},
	} {
		if got := metaNotFormed(c.servers); got != c.want {
			t.Errorf("%s: %q, want %q", c.name, got, c.want)
		}
	}
}

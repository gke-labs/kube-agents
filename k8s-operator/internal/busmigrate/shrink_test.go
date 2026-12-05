package busmigrate

import (
	"context"
	"fmt"
	"path/filepath"
	"reflect"
	"strconv"
	"sync"
	"testing"
	"time"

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

func shutdown(ss ...bustest.Server) {
	for _, s := range ss {
		s.Shutdown()
	}
}

// seedBus creates a work stream and a KV bucket at R3, the shapes the
// provision Job makes, with messages, a durable consumer partway through,
// and a key at revision 3.
func seedBus(t *testing.T, url string, replicas int) {
	t.Helper()
	var last error
	for i := 0; i < 30; i++ {
		last = func() error {
			nc, err := nats.Connect(url)
			if err != nil {
				return err
			}
			defer nc.Close()
			js, _ := nc.JetStream()
			if _, err := js.AddStream(&nats.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}, Replicas: replicas,
				AllowDirect: true, MaxBytes: 1 << 30, Discard: nats.DiscardOld, Duplicates: 2 * time.Minute}); err != nil {
				return err
			}
			for j := 0; j < 5; j++ {
				if _, err := js.Publish("a2a.tasks.x", []byte(fmt.Sprint(j))); err != nil {
					return err
				}
			}
			if _, err := js.AddConsumer("TASKS", &nats.ConsumerConfig{Durable: "worker", AckPolicy: nats.AckExplicitPolicy}); err != nil {
				return err
			}
			sub, err := js.PullSubscribe("a2a.tasks.>", "worker", nats.Bind("TASKS", "worker"))
			if err != nil {
				return err
			}
			msgs, err := sub.Fetch(2, nats.MaxWait(5*time.Second))
			if err != nil {
				return err
			}
			for _, m := range msgs {
				m.AckSync()
			}
			kv, err := js.CreateKeyValue(&nats.KeyValueConfig{Bucket: "cap", Replicas: replicas, History: 1, MaxBytes: 1 << 28})
			if err != nil {
				return err
			}
			for _, v := range []string{"1", "2", "3"} {
				if _, err := kv.Put("k", []byte(v)); err != nil {
					return err
				}
			}
			return nil
		}()
		if last == nil {
			return
		}
		time.Sleep(time.Second)
	}
	t.Fatalf("seeding the bus: %v", last)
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

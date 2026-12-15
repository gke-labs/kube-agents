package controller

import (
	"fmt"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// a2aMaxConsumersEditableFrom is the first nats-server version that takes a
// max_consumers change on a stream that exists; earlier ones refuse it.
var a2aMaxConsumersEditableFrom = a2aBusServerVersion{Major: 2, Minor: 12}

// checkTasksMaxConsumersEdit creates TASKS at max_consumers 64 with the given
// replicas and moves it to 332, asserting the outcome the server's version
// predicts.
func checkTasksMaxConsumersEdit(t *testing.T, url string, replicas int) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	version, ok := parseA2ABusServerVersion(nc.ConnectedServerVersion())
	if !ok {
		t.Fatalf("server version %q doesn't parse", nc.ConnectedServerVersion())
	}
	cfg := &nats.StreamConfig{Name: a2aTasksStream, Subjects: []string{"tasks.>"}, MaxConsumers: 64, Replicas: replicas}
	deadline := time.Now().Add(30 * time.Second)
	for {
		if _, err = js.AddStream(cfg); err == nil || time.Now().After(deadline) {
			break
		}
		time.Sleep(500 * time.Millisecond)
	}
	if err != nil {
		t.Fatal(err)
	}
	cfg.MaxConsumers = 332
	info, err := js.UpdateStream(cfg)
	if !version.Less(a2aMaxConsumersEditableFrom) {
		if err != nil || info.Config.MaxConsumers != 332 {
			t.Fatalf("server %s, R%d: update to max_consumers 332: err %v, info %+v; want it taken", version, replicas, err, info)
		}
		return
	}
	if err == nil || !strings.Contains(err.Error(), "can not change MaxConsumers") {
		t.Fatalf("server %s, R%d: update to max_consumers 332: err %v; want \"stream configuration update can not change MaxConsumers\"", version, replicas, err)
	}
}

// The provision script's TASKS width refusal (#9237) says which servers refuse
// a max_consumers change on a stream that exists and which take it. This pins
// both on whichever server the environment runs: the embedded one here, and
// each shipped binary (pin and hops) in the version workflow.
func TestAMaxConsumersChangeOnAnExistingStreamFollowsTheServerVersion(t *testing.T) {
	s := bustest.Start(t, bustest.Options{Name: "n0", StoreDir: filepath.Join(t.TempDir(), "0")})
	checkTasksMaxConsumersEdit(t, s.ClientURL(), 1)
}

// The same on a three-server cluster with TASKS at R3, as the bus runs it.
func TestAMaxConsumersChangeOnAnR3StreamFollowsTheServerVersion(t *testing.T) {
	ports := bustest.FreePorts(t, 3)
	var routes []string
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	base := t.TempDir()
	var first bustest.Server
	for i, p := range ports {
		s := bustest.Start(t, bustest.Options{Name: fmt.Sprintf("n%d", i), StoreDir: filepath.Join(base, strconv.Itoa(i)),
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: p, Routes: routes})
		if i == 0 {
			first = s
		}
	}
	checkTasksMaxConsumersEdit(t, first.ClientURL(), 3)
}

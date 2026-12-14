package bustest

import (
	"fmt"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// maxConsumersEditable reports whether a server of this version takes a
// max_consumers change on a stream that exists: 2.12 and later do, earlier
// ones refuse it.
func maxConsumersEditable(t *testing.T, version string) bool {
	t.Helper()
	parts := strings.SplitN(strings.TrimPrefix(version, "v"), ".", 3)
	if len(parts) < 2 {
		t.Fatalf("server version %q", version)
	}
	major, err1 := strconv.Atoi(parts[0])
	minor, err2 := strconv.Atoi(parts[1])
	if err1 != nil || err2 != nil {
		t.Fatalf("server version %q", version)
	}
	return major > 2 || (major == 2 && minor >= 12)
}

// checkMaxConsumersEdit creates TASKS at max_consumers 64 with the given
// replicas and moves it to 332, asserting the outcome the server's version
// predicts.
func checkMaxConsumersEdit(t *testing.T, url string, replicas int) {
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
	cfg := &nats.StreamConfig{Name: "TASKS", Subjects: []string{"tasks.>"}, MaxConsumers: 64, Replicas: replicas}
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
	if maxConsumersEditable(t, nc.ConnectedServerVersion()) {
		if err != nil || info.Config.MaxConsumers != 332 {
			t.Fatalf("server %s, R%d: update to max_consumers 332: err %v, info %+v; want it taken", nc.ConnectedServerVersion(), replicas, err, info)
		}
		return
	}
	if err == nil || !strings.Contains(err.Error(), "can not change MaxConsumers") {
		t.Fatalf("server %s, R%d: update to max_consumers 332: err %v; want \"stream configuration update can not change MaxConsumers\"", nc.ConnectedServerVersion(), replicas, err)
	}
}

// The provision script's TASKS width message (#9237) says which servers
// refuse a max_consumers change on a stream that exists and which take it in
// place. This pins both on whichever server the environment runs: the
// embedded one here, and each shipped binary (pin and hops) in the version
// workflow.
func TestAMaxConsumersChangeOnAnExistingStreamFollowsTheServerVersion(t *testing.T) {
	s := Start(t, Options{Name: "n0", StoreDir: filepath.Join(t.TempDir(), "0")})
	checkMaxConsumersEdit(t, s.ClientURL(), 1)
}

// The same on a three-server cluster with TASKS at R3, as the bus runs it.
func TestAMaxConsumersChangeOnAnR3StreamFollowsTheServerVersion(t *testing.T) {
	ports := FreePorts(t, 3)
	var routes []string
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	base := t.TempDir()
	var first Server
	for i, p := range ports {
		s := Start(t, Options{Name: fmt.Sprintf("n%d", i), StoreDir: filepath.Join(base, strconv.Itoa(i)),
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: p, Routes: routes})
		if i == 0 {
			first = s
		}
	}
	checkMaxConsumersEdit(t, first.ClientURL(), 3)
}

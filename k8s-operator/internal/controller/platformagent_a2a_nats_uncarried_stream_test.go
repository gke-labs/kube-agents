package controller

import (
	"encoding/json"
	goerrors "errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// uncarriedStreamDeadline bounds each wait in the test below: the cluster
// electing a meta leader and a stream leader, and every replica catching up.
const uncarriedStreamDeadline = 60 * time.Second

// A provisioned stream that a three-to-one run didn't carry (an operator
// rolled back below the release that added it doesn't pin it to server 0)
// is left on server 0's store at three replicas. On the one-server bus
// the stale-meta step removes the cluster metadata and server 0 starts
// standalone. Every server line in use refuses such a stream ("replicas > 1
// not supported in non-clustered mode"), so it reads as missing, to
// STREAM.INFO and to /jsz, which is what the bus-stream poll reads through
// the exporter. The provision script's info-then-add at one replica then
// adopts the stored stream with its data (gke-labs/kube-agents#9221). A
// server that drops the data, or that loads the stream as it stands (so
// the add is never reached), fails here. Run on the pin and each hop by the
// bus version workflow, and embedded everywhere else.
func TestAStreamAThreeToOneRunDidNotCarryComesBackWithItsData(t *testing.T) {
	agent := a2aTestAgent()
	ports := bustest.FreePorts(t, 3)
	routes := make([]string, 0, len(ports))
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	stores := make([]string, len(ports))
	servers := make([]bustest.Server, len(ports))
	for i, port := range ports {
		stores[i] = t.TempDir()
		servers[i] = bustest.Start(t, bustest.Options{
			Name: "test-agent-a2a-nats-" + strconv.Itoa(i), StoreDir: stores[i],
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: port, Routes: routes,
		})
	}

	// Every provisioned stream at three replicas, as the provision script
	// creates them (a2aStreamPolicies is held to its lines), each with one
	// message of its own.
	policies := a2aStreamPolicies(agent, 3)
	want := map[string]string{}
	js := uncarriedJetStream(t, servers[0].ClientURL())
	for _, p := range policies {
		cfg := uncarriedStreamConfig(p)
		uncarriedRetry(t, "create "+p.Name, func() error { _, err := js.AddStream(&cfg); return err })
		subject, body := uncarriedSubject(p), "entry of "+p.Name
		uncarriedRetry(t, "publish to "+p.Name, func() error { _, err := js.Publish(subject, []byte(body), nats.MsgId(p.Name)); return err })
		want[p.Name] = body
	}
	// Server 0 is the one the one-server bus keeps, so its copy must be
	// complete before the stop, not just a quorum's: every replica current,
	// and server 0's own store (its /jsz, not the leader's view of its raft
	// log) holding the entry.
	for _, p := range policies {
		uncarriedRetry(t, "every replica of "+p.Name+" current", func() error {
			si, err := js.StreamInfo(p.Name)
			if err != nil {
				return err
			}
			if si.Cluster == nil || len(si.Cluster.Replicas) != 2 {
				return fmt.Errorf("cluster %+v", si.Cluster)
			}
			for _, r := range si.Cluster.Replicas {
				if !r.Current || r.Lag != 0 {
					return fmt.Errorf("replica %s current %v lag %d", r.Name, r.Current, r.Lag)
				}
			}
			return nil
		})
	}
	uncarriedRetry(t, "server 0's own store holding every entry", func() error {
		msgs := uncarriedJszMsgs(t, servers[0])
		for _, p := range policies {
			if msgs[p.Name] != 1 {
				return fmt.Errorf("%s holds %d messages on server 0", p.Name, msgs[p.Name])
			}
		}
		return nil
	})
	for _, s := range servers {
		s.Shutdown()
	}

	// The one-server bus's init step, the shipped script, on server 0. The
	// servers here run without a configured system account, so its metadata
	// is under the default one.
	cmd := exec.Command("sh", "-c", a2aNATSStaleMetaScript, a2aNATSStaleMetaContainer, stores[0], natsserver.DEFAULT_SYSTEM_ACCOUNT, "test-agent-a2a-nats-0") // #nosec G204 -- the shipped script with the test's own store
	cmd.Env = append(cmd.Environ(), "POD_NAME=test-agent-a2a-nats-0")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("stale-meta step: %v: %s", err, out)
	}
	if !strings.Contains(string(out), "removing ") {
		t.Fatalf("the stale-meta step removed nothing, so the start below isn't the one-server bus's: %s", out)
	}
	if _, err := os.Stat(filepath.Join(stores[0], "jetstream", natsserver.DEFAULT_SYSTEM_ACCOUNT, "_js_")); !goerrors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the cluster metadata is still on server 0's store after the stale-meta step: %v", err)
	}

	standalone := bustest.Start(t, bustest.Options{Name: "test-agent-a2a-nats-0", StoreDir: stores[0]})
	if standalone.JetStreamIsClustered() {
		t.Fatal("server 0 restarted clustered")
	}
	js = uncarriedJetStream(t, standalone.ClientURL())
	listed := uncarriedJszStreams(t, standalone)
	for _, p := range policies {
		if _, err := js.StreamInfo(p.Name); !goerrors.Is(err, nats.ErrStreamNotFound) {
			t.Errorf("%s: STREAM.INFO on the standalone server answered %v, want not found (the R3 stream refused)", p.Name, err)
		}
		if listed[p.Name] {
			t.Errorf("%s: /jsz lists the refused stream", p.Name)
		}
	}
	if t.Failed() {
		uncarriedLogTail(t, standalone)
		t.FailNow()
	}

	// The provision script's info-then-add, at one replica.
	for _, p := range a2aStreamPolicies(agent, 1) {
		if _, err := js.StreamInfo(p.Name); !goerrors.Is(err, nats.ErrStreamNotFound) {
			t.Fatalf("%s: info before the add: %v", p.Name, err)
		}
		cfg := uncarriedStreamConfig(p)
		if _, err := js.AddStream(&cfg); err != nil {
			t.Fatalf("%s: add at one replica over the stored stream: %v", p.Name, err)
		}
	}
	listed = uncarriedJszStreams(t, standalone)
	for _, p := range policies {
		si, err := js.StreamInfo(p.Name)
		if err != nil {
			t.Errorf("%s: after the add: %v", p.Name, err)
			continue
		}
		if si.Config.Replicas != 1 || si.State.Msgs != 1 {
			t.Errorf("%s: after the add, replicas %d with %d messages; want 1 with its 1 message back", p.Name, si.Config.Replicas, si.State.Msgs)
		}
		if m, err := js.GetLastMsg(p.Name, uncarriedSubject(p)); err != nil {
			t.Errorf("%s: its entry: %v", p.Name, err)
		} else if string(m.Data) != want[p.Name] {
			t.Errorf("%s: entry %q, want %q", p.Name, m.Data, want[p.Name])
		}
		if !listed[p.Name] {
			t.Errorf("%s: /jsz doesn't list the stream after the add", p.Name)
		}
	}
	if t.Failed() {
		uncarriedLogTail(t, standalone)
	}
}

// uncarriedMaxBytes caps each stream's max_bytes in the test. At the
// policies' own sizes the 16 streams reserve about 13 GiB on every server,
// which a runner's temporary filesystem may not have free; the cap changes
// nothing about the refusal or the adoption.
const uncarriedMaxBytes = 8 << 20

// uncarriedStreamConfig is the stream a policy describes, with max_bytes
// capped at uncarriedMaxBytes.
func uncarriedStreamConfig(p busmigrate.StreamPolicy) nats.StreamConfig {
	return nats.StreamConfig{
		Name: p.Name, Subjects: p.Subjects, Retention: p.Retention, Storage: p.Storage,
		MaxBytes: min(p.MaxBytes, uncarriedMaxBytes), MaxAge: p.MaxAge, Discard: p.Discard, MaxMsgsPerSubject: p.MaxMsgsPerSubject,
		AllowRollup: p.AllowRollup, DenyDelete: p.DenyDelete, DenyPurge: p.DenyPurge, AllowDirect: p.AllowDirect,
		Replicas: p.Replicas, MaxConsumers: p.MaxConsumers,
	}
}

// uncarriedSubject is one literal subject a policy's stream captures: its
// first, with wildcard tokens filled in.
func uncarriedSubject(p busmigrate.StreamPolicy) string {
	tokens := strings.Split(p.Subjects[0], ".")
	for i, tok := range tokens {
		if tok == "*" || tok == ">" {
			tokens[i] = "probe"
		}
	}
	return strings.Join(tokens, ".")
}

func uncarriedJetStream(t *testing.T, url string) nats.JetStreamContext {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream(nats.MaxWait(5 * time.Second))
	if err != nil {
		t.Fatal(err)
	}
	return js
}

// uncarriedRetry runs f until it succeeds or the deadline passes: a fresh
// cluster answers "no meta leader" or "no stream leader" for a while.
func uncarriedRetry(t *testing.T, step string, f func() error) {
	t.Helper()
	deadline := time.Now().Add(uncarriedStreamDeadline)
	for {
		err := f()
		if err == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s: %v", step, err)
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// uncarriedExporterJsz is the /jsz read the bus's exporter makes at -jsz=all
// (prometheus-nats-exporter v0.20.3, collector/jsz.go Collect). It writes one
// jetstream_stream_total_bytes series for each stream in each account's
// details of that answer, and the bus-stream check calls a provisioned
// stream missing when no such series names it (busStreamsVerdictFor). A
// stream this read doesn't list therefore reads as missing to that check,
// which TestTheScheduleProposalsBucketIsCountedAndProvisionedOnUpgrade
// follows to the provision Job's re-run.
const uncarriedExporterJsz = "/jsz?consumers=true&config=true&raft=true"

// uncarriedJszStreams is the set of stream names the server's /jsz lists,
// over every account, read as the exporter reads it.
func uncarriedJszStreams(t *testing.T, s bustest.Server) map[string]bool {
	t.Helper()
	names := map[string]bool{}
	for name := range uncarriedJszMsgs(t, s) {
		names[name] = true
	}
	return names
}

// uncarriedJszMsgs is each stream the server's /jsz lists, over every
// account, with the message count in that server's own store, read as the
// exporter reads it (uncarriedExporterJsz; the embedded server's options are
// the same query's).
func uncarriedJszMsgs(t *testing.T, s bustest.Server) map[string]uint64 {
	t.Helper()
	var info *natsserver.JSInfo
	switch srv := s.(type) {
	case bustest.Embedded:
		var err error
		if info, err = srv.Jsz(&natsserver.JSzOptions{Consumer: true, Config: true, RaftGroups: true}); err != nil {
			t.Fatal(err)
		}
	case *bustest.Process:
		resp, err := http.Get(srv.MonitorURL() + uncarriedExporterJsz) // #nosec G107 -- the test server's own loopback monitor
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		info = &natsserver.JSInfo{}
		if err := json.NewDecoder(resp.Body).Decode(info); err != nil {
			t.Fatal(err)
		}
	default:
		t.Fatalf("unknown server kind %T", s)
	}
	msgs := map[string]uint64{}
	for _, a := range info.AccountDetails {
		for _, sd := range a.Streams {
			msgs[sd.Name] = sd.State.Msgs
		}
	}
	return msgs
}

// uncarriedLogTail logs a child server's log tail on a failure; the refusal
// line ("replicas > 1 not supported") is there, worded by version.
func uncarriedLogTail(t *testing.T, s bustest.Server) {
	t.Helper()
	if p, ok := s.(*bustest.Process); ok {
		t.Logf("server log tail:\n%s", p.LogTail())
	}
}

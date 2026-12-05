package bustest

import (
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// Three servers form a JetStream cluster through Start, in whichever mode
// the environment picks: the same check, embedded or on the real binary,
// that the Server methods agree across the two.
func TestStartFormsAClusterWithOneMetaLeader(t *testing.T) {
	ports := FreePorts(t, 3)
	var routes []string
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	base := t.TempDir()
	var servers []Server
	for i, p := range ports {
		servers = append(servers, Start(t, Options{
			Name: fmt.Sprintf("n%d", i), StoreDir: filepath.Join(base, strconv.Itoa(i)),
			ClusterName: "bus", ClusterPort: p, Routes: routes,
		}))
	}
	deadline := time.Now().Add(60 * time.Second)
	for {
		leaders, clustered := 0, 0
		for _, s := range servers {
			if s.JetStreamIsClustered() {
				clustered++
			}
			if s.JetStreamIsLeader() {
				leaders++
			}
		}
		if clustered == 3 && leaders == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("after 60s: %d of 3 clustered, %d meta leaders", clustered, leaders)
		}
		time.Sleep(200 * time.Millisecond)
	}
	for i, s := range servers {
		if s.Name() != fmt.Sprintf("n%d", i) {
			t.Errorf("server %d is named %q", i, s.Name())
		}
		rz, err := s.Routez()
		if err != nil {
			t.Fatal(err)
		}
		if s.NumRoutes() < 2 || len(rz.Routes) < 2 {
			t.Errorf("%s holds %d routes (%d listed), want at least one per peer", s.Name(), s.NumRoutes(), len(rz.Routes))
		}
	}
	nc, err := nats.Connect(servers[1].ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	var last error
	for range 30 {
		if _, last = js.AddStream(&nats.StreamConfig{Name: "S", Subjects: []string{"s.>"}, Replicas: 3}); last == nil {
			break
		}
		time.Sleep(time.Second)
	}
	if last != nil {
		t.Fatalf("an R3 stream on the formed cluster: %v", last)
	}
}

func TestTheEnvironmentIsSetTogetherOrNotAtAll(t *testing.T) {
	if bin, err := resolveBinary("", ""); bin != "" || err != nil {
		t.Errorf("nothing set: %q, %v; want embedded", bin, err)
	}
	for _, c := range [][2]string{{"/bin/true", ""}, {"", "2.10.29"}} {
		if _, err := resolveBinary(c[0], c[1]); err == nil || !strings.Contains(err.Error(), "together") {
			t.Errorf("%q: %v, want the half-set environment named", c, err)
		}
	}
}

// fakeServer writes a script standing in for nats-server: it answers
// --version with version, and otherwise runs body with $conf set to its
// config file.
func fakeServer(t *testing.T, version, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "nats-server")
	script := "#!/usr/bin/env bash\nif [ \"$1\" = --version ]; then echo 'nats-server: v" + version + "'; exit 0; fi\nconf=\"$2\"\n" + body + "\n"
	if err := os.WriteFile(path, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestABinaryReportingAnotherVersionIsRefused(t *testing.T) {
	bin := fakeServer(t, "2.12.15", "exit 1")
	if _, err := resolveBinary(bin, "2.10.29"); err == nil || !strings.Contains(err.Error(), "reports nats-server 2.12.15, want 2.10.29") {
		t.Fatalf("got %v, want a version mismatch", err)
	}
	if got, err := resolveBinary(bin, "v2.12.15"); err != nil || got != bin {
		t.Fatalf("the matching version: %q, %v", got, err)
	}
}

// listen is a fake server body: it writes the ports file the real one
// writes, naming monitor as its monitoring endpoint, starts a child that
// records its pid, and waits.
func listen(monitor, trap string) string {
	return `dir=$(sed -n 's/^ports_file_dir: "\(.*\)"$/\1/p' "$conf")
` + trap + `
sleep 300 & echo $! > "$dir/../child"
printf '{"nats":["nats://127.0.0.1:1"],"monitoring":["` + monitor + `"]}' > "$dir/x_$$.ports"
wait`
}

func alive(pid int) bool { return syscall.Kill(pid, 0) == nil }

func readPid(t *testing.T, path string) int {
	t.Helper()
	for range 100 {
		if b, err := os.ReadFile(path); err == nil && len(strings.TrimSpace(string(b))) > 0 {
			pid, err := strconv.Atoi(strings.TrimSpace(string(b)))
			if err != nil {
				t.Fatal(err)
			}
			return pid
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("no pid in %s", path)
	return 0
}

func monitorNamed(t *testing.T, name string) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, `{"server_name":%q}`, name)
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

func writeConf(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "in.conf")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// Shutdown takes the whole process group: the server and anything it
// started. A server that ignores SIGINT is killed after the grace.
func TestShutdownStopsTheWholeProcessGroup(t *testing.T) {
	stopGrace = 300 * time.Millisecond
	t.Cleanup(func() { stopGrace = 10 * time.Second })
	for name, trap := range map[string]string{"graceful": "", "ignores SIGINT": "trap '' INT"} {
		t.Run(name, func(t *testing.T) {
			bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), trap))
			p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if p.Name() != "fake-0" || p.ClientURL() != "nats://127.0.0.1:1" {
				t.Errorf("name %q, client URL %q", p.Name(), p.ClientURL())
			}
			child := readPid(t, filepath.Join(filepath.Dir(p.logPath), "child"))
			p.Shutdown()
			if alive(p.Pid()) {
				t.Error("the server outlived Shutdown")
			}
			deadline := time.Now().Add(2 * time.Second)
			for alive(child) && time.Now().Before(deadline) {
				time.Sleep(20 * time.Millisecond)
			}
			if alive(child) {
				_ = syscall.Kill(child, syscall.SIGKILL)
				t.Error("the server's child outlived Shutdown")
			}
			p.Shutdown() // twice is fine
		})
	}
}

// A test that ends without calling Shutdown still leaves nothing running:
// the cleanup StartProcess registers stops the group.
func TestTheGroupIsStoppedWhenTheTestEnds(t *testing.T) {
	var pid, child int
	t.Run("inner", func(t *testing.T) {
		bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), ""))
		p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		pid, child = p.Pid(), readPid(t, filepath.Join(filepath.Dir(p.logPath), "child"))
	})
	time.Sleep(100 * time.Millisecond)
	if alive(pid) || alive(child) {
		t.Fatalf("after the test: server alive %v, child alive %v", alive(pid), alive(child))
	}
}

func TestAServerThatExitsBeforeItListensIsReportedWithItsLog(t *testing.T) {
	bin := fakeServer(t, "2.10.29", `echo "[FTL] Can't start JetStream: boom"; exit 1`)
	_, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
	if !errors.Is(err, ErrExited) || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("got %v, want ErrExited carrying the log", err)
	}
}

func TestAConfigSettingTheMonitoringPortIsRefused(t *testing.T) {
	for _, key := range []string{"http: 8222", "  http_port = 8222", "ports_file_dir: /x"} {
		bin := fakeServer(t, "2.10.29", "exit 1")
		_, err := StartProcess(t, bin, writeConf(t, "port: 4222\n"+key+"\n"), time.Second)
		if err == nil || !strings.Contains(err.Error(), "adds the monitoring port") {
			t.Errorf("%q: %v, want it refused", key, err)
		}
	}
}

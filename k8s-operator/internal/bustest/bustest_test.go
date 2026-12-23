package bustest

import (
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

const (
	// leaseExclusionChecks is how many sibling subtests TestFreePortsLeaseExclusion
	// runs while a port is leased, dropping the false-pass probability without lease
	// tracking from 1/4 to 2^-20.
	leaseExclusionChecks = 20
	// holdPortReleaseIterations is the number of hold/release/rebind cycles run
	// by TestHoldPortReleasesSocketBeforeReturn to exercise listener-close
	// synchronization against concurrent child fork/exec.
	holdPortReleaseIterations = 200
	holdPortForkers           = 4
	holdPortDialTimeout       = 5 * time.Second
	trueBinaryName            = "true"
	noTestsFlag               = "-test.run=^$"
	// probeTransientHoldDelay is how long TestProbePortFreeRetriesTransientEADDRINUSE
	// holds a port before releasing it so probePortFree and listenRetry observe
	// at least one EADDRINUSE retry.
	probeTransientHoldDelay = 25 * time.Millisecond
	// probeRetryTestBudget is the generous deadline given to transient-retry
	// subtests so they only fail on a genuine hang.
	probeRetryTestBudget = 10 * time.Second
	// probeBoundTimeout is the short timeout for verifying probePortFree returns
	// EADDRINUSE when a port remains bound.
	probeBoundTimeout = 25 * time.Millisecond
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
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: p, Routes: routes,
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

func TestARestartedServerKeepsItsAddressAndItsStreams(t *testing.T) {
	o := Options{Name: "r", StoreDir: t.TempDir()}
	first := Start(t, o)
	nc, err := nats.Connect(first.ClientURL(), nats.MaxReconnects(-1), nats.ReconnectWait(100*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	if _, err := js.AddStream(&nats.StreamConfig{Name: "S", Subjects: []string{"s.>"}, Storage: nats.FileStorage}); err != nil {
		t.Fatal(err)
	}
	for i := range 3 {
		if _, err := js.Publish("s.x", []byte(strconv.Itoa(i))); err != nil {
			t.Fatal(err)
		}
	}
	firstPid := 0
	if p, ok := first.(*Process); ok {
		firstPid = p.Pid()
	}
	second := Restart(t, o, first)
	if second.ClientURL() != first.ClientURL() {
		t.Fatalf("restarted at %s, was %s", second.ClientURL(), first.ClientURL())
	}
	if p, ok := second.(*Process); ok {
		if p.Pid() == firstPid {
			t.Fatalf("the restarted server is the same process %d", firstPid)
		}
		select {
		case <-first.(*Process).Exited():
		default:
			t.Fatal("the first process is still running after the restart")
		}
	}
	// The same connection, reconnected: what a2a's clients do across a roll.
	deadline := time.Now().Add(10 * time.Second)
	for !nc.IsConnected() {
		if time.Now().After(deadline) {
			t.Fatal("the client did not reconnect to the restarted server within 10s")
		}
		time.Sleep(50 * time.Millisecond)
	}
	var info *nats.StreamInfo
	for range 50 {
		if info, err = js.StreamInfo("S"); err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("stream S after the restart: %v", err)
	}
	if info.State.Msgs != 3 {
		t.Fatalf("stream S holds %d messages after the restart, want 3", info.State.Msgs)
	}
}

// With the environment naming a binary, the server a test reaches is that
// binary at that version: the client's own view of the server, not this
// package's, so a Start that quietly fell back to the embedded server fails
// here (#8660). The version workflow runs this in each module's step; with
// the environment unset there is nothing to check.
func TestTheNamedBinaryIsTheServerTheTestsReach(t *testing.T) {
	// A leading v is accepted, as resolveBinary accepts it; the server's own
	// INFO carries none.
	want := strings.TrimPrefix(os.Getenv(VersionEnv), "v")
	if Binary(t) == "" {
		t.Skip("no binary named; the tests run embedded")
	}
	s := Start(t, Options{Name: "v", StoreDir: t.TempDir()})
	// The type guards a future fallback; the version is what tells a real
	// binary from the embedded server today, as long as the two differ.
	if _, ok := s.(*Process); !ok {
		t.Fatalf("%s names a binary, but Start returned a %T", BinEnv, s)
	}
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	if got := nc.ConnectedServerVersion(); got != want {
		t.Fatalf("the server the client reached reports %q, want %q (%s)", got, want, VersionEnv)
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
// writes, naming monitor as its monitoring endpoint, optionally starts a
// child that records its pid, and waits.
func listen(monitor, trap string, child bool) string {
	ports := `printf '{"nats":["nats://127.0.0.1:1"],"monitoring":["` + monitor + `"]}' > "$dir/x_$$.ports"`
	body := `dir=$(sed -n 's/^ports_file_dir: "\(.*\)"$/\1/p' "$conf")
` + trap + `
`
	if !child {
		// No child: the server process itself waits, and SIGINT ends it.
		return body + ports + "\nexec sleep 300"
	}
	return body + `sleep 300 & echo $! > "$dir/../child"
` + ports + "\nwait"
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

// countKills records the SIGKILLs Shutdown sends for the rest of the test.
func countKills(t *testing.T) *int {
	t.Helper()
	kills := 0
	signalGroup = func(pgid int, sig syscall.Signal) error {
		if sig == syscall.SIGKILL {
			kills++
		}
		return syscall.Kill(pgid, sig)
	}
	t.Cleanup(func() { signalGroup = syscall.Kill })
	return &kills
}

// Kill is one SIGKILL to the group and no SIGINT: the abrupt stop a crashed
// or drained node gives its peers. A second Kill, or a Shutdown after it,
// signals nothing more.
func TestKillSendsOneSIGKILLAndNoGracefulStop(t *testing.T) {
	var sigs []syscall.Signal
	signalGroup = func(pgid int, sig syscall.Signal) error {
		sigs = append(sigs, sig)
		return syscall.Kill(pgid, sig)
	}
	t.Cleanup(func() { signalGroup = syscall.Kill })
	bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), "", false))
	p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	p.Kill()
	if alive(p.Pid()) {
		t.Error("the server outlived Kill")
	}
	p.Kill()
	p.Shutdown()
	if len(sigs) != 1 || sigs[0] != syscall.SIGKILL {
		t.Errorf("signals sent: %v, want one SIGKILL", sigs)
	}
}

// A server that stops on SIGINT is sent no kill: once it is reaped its group
// id may belong to an unrelated process.
func TestAGracefulStopSendsNoKill(t *testing.T) {
	kills := countKills(t)
	bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), "", false))
	p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if p.Name() != "fake-0" || p.ClientURL() != "nats://127.0.0.1:1" {
		t.Errorf("name %q, client URL %q", p.Name(), p.ClientURL())
	}
	p.Shutdown()
	if alive(p.Pid()) {
		t.Error("the server outlived Shutdown")
	}
	if *kills != 0 {
		t.Errorf("%d SIGKILLs after a graceful stop, want none", *kills)
	}
	p.Shutdown() // twice is fine
}

// A server that ignores SIGINT is killed after the grace, with its whole
// process group: anything it started goes too.
func TestAServerIgnoringSIGINTIsKilledWithItsGroup(t *testing.T) {
	stopGrace = 300 * time.Millisecond
	t.Cleanup(func() { stopGrace = 10 * time.Second })
	kills := countKills(t)
	bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), "trap '' INT", true))
	p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	child := readPid(t, filepath.Join(filepath.Dir(p.logPath), "child"))
	p.Shutdown()
	if alive(p.Pid()) {
		t.Error("the server outlived Shutdown")
	}
	waitGone(t, child)
	if *kills != 1 {
		t.Errorf("%d SIGKILLs, want 1", *kills)
	}
}

func waitGone(t *testing.T, pid int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for alive(pid) && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if alive(pid) {
		_ = syscall.Kill(pid, syscall.SIGKILL)
		t.Errorf("process %d outlived Shutdown", pid)
	}
}

// A test that ends without calling Shutdown still leaves nothing running:
// the cleanup StartProcess registers stops the group.
func TestTheGroupIsStoppedWhenTheTestEnds(t *testing.T) {
	stopGrace = 300 * time.Millisecond
	t.Cleanup(func() { stopGrace = 10 * time.Second })
	var pid, child int
	t.Run("inner", func(t *testing.T) {
		bin := fakeServer(t, "2.10.29", listen(monitorNamed(t, "fake-0"), "trap '' INT", true))
		p, err := StartProcess(t, bin, writeConf(t, "server_name: x\n"), 5*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		pid, child = p.Pid(), readPid(t, filepath.Join(filepath.Dir(p.logPath), "child"))
	})
	if alive(pid) {
		t.Error("the server outlived its test")
	}
	waitGone(t, child)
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

func TestParseFreePortRange(t *testing.T) {
	cases := []struct {
		name     string
		raw      string
		wantLow  int
		wantHigh int
	}{
		{name: "standard Linux", raw: "32768\t60999\n", wantLow: 20000, wantHigh: 32768},
		{name: "lowered ephemeral start", raw: "16000 65535\n", wantLow: 10000, wantHigh: 16000},
		{name: "exact minimum span", raw: "11024 65535\n", wantLow: 10000, wantHigh: 11024},
		{name: "below minimum span", raw: "11023 65535\n", wantLow: 20000, wantHigh: 32768},
		{name: "too low", raw: "1024 65535\n", wantLow: 20000, wantHigh: 32768},
		{name: "above default", raw: "49152 65535\n", wantLow: 20000, wantHigh: 32768},
		{name: "empty", raw: "", wantLow: 20000, wantHigh: 32768},
		{name: "malformed", raw: "not a range", wantLow: 20000, wantHigh: 32768},
		{name: "single field", raw: "16000\n", wantLow: 20000, wantHigh: 32768},
		{name: "extra field", raw: "16000 65535 99999\n", wantLow: 20000, wantHigh: 32768},
		{name: "inverted", raw: "65535 16000\n", wantLow: 20000, wantHigh: 32768},
		{name: "out of range high", raw: "16000 70000\n", wantLow: 20000, wantHigh: 32768},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotLow, gotHigh := parseFreePortRange(tc.raw)
			if gotLow != tc.wantLow || gotHigh != tc.wantHigh {
				t.Errorf("parseFreePortRange(%q) = [%d, %d), want [%d, %d)", tc.raw, gotLow, gotHigh, tc.wantLow, tc.wantHigh)
			}
		})
	}
}

func TestFreePortsLeaseExclusion(t *testing.T) {
	origLow, origHigh := freePortRange()
	span := origHigh - origLow - 1
	if span <= 0 {
		t.Fatalf("free port range [%d, %d) too small for a contiguous pair", origLow, origHigh)
	}
	start := rand.IntN(span) // #nosec G404 -- a test port scan offset, not a secret
	base := 0
	for i := range span {
		p := origLow + (start+i)%span
		l1, err := net.Listen(tcpNetwork, net.JoinHostPort(loopbackHost, strconv.Itoa(p)))
		if err != nil {
			continue
		}
		l2, err := net.Listen(tcpNetwork, net.JoinHostPort(loopbackHost, strconv.Itoa(p+1)))
		if err != nil {
			_ = l1.Close()
			continue
		}
		_ = l1.Close()
		_ = l2.Close()
		base = p
		break
	}
	if base == 0 {
		t.Fatalf("no contiguous pair of free ports in [%d, %d)", origLow, origHigh)
	}

	freePortRangeLow, freePortRangeHigh = base, base+2
	t.Cleanup(func() {
		freePortRangeLow, freePortRangeHigh = origLow, origHigh
	})

	t.Run("holder", func(t *testing.T) {
		first := FreePorts(t, 1)[0]
		wantOther := base
		if first == base {
			wantOther = base + 1
		}
		// Repeat while holder still leases first: without lease tracking, each
		// pick over [base, base+2) is uniform, so leaseExclusionChecks runs
		// drop the false-pass chance to 2^-20 while also verifying each sibling
		// releases wantOther on cleanup.
		for i := range leaseExclusionChecks {
			t.Run(fmt.Sprintf("sibling_%d", i), func(t *testing.T) {
				got := FreePorts(t, 1)[0]
				if got != wantOther {
					t.Fatalf("FreePorts handed out port %d while %d was leased (want %d)", got, first, wantOther)
				}
			})
		}
	})

	// After holder's cleanup ran, both ports are free again.
	t.Run("after_holder_cleanup", func(t *testing.T) {
		both := FreePorts(t, 2)
		if (both[0] != base || both[1] != base+1) && (both[0] != base+1 || both[1] != base) {
			t.Fatalf("FreePorts(2) = %v after holder cleanup, want {%d, %d}", both, base, base+1)
		}
	})
}

// Serial: frees and immediately rebinds a loopback port while sibling
// goroutines fork/exec child processes, reproducing the descriptor-inheritance
// EADDRINUSE race seen when parallel tests start nats-server subprocesses.
func TestHoldPortReleasesSocketBeforeReturn(t *testing.T) {
	bin, err := exec.LookPath(trueBinaryName)
	var args []string
	if err != nil {
		bin = os.Args[0]
		args = []string{noTestsFlag}
	}

	var stop atomic.Bool
	var wg sync.WaitGroup
	for range holdPortForkers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for !stop.Load() {
				cmd := exec.Command(bin, args...) // #nosec G204 -- test helper: true binary or test self-exec
				cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
				if err := startChild(cmd); err != nil {
					return
				}
				_ = cmd.Wait()
			}
		}()
	}
	defer func() {
		stop.Store(true)
		wg.Wait()
	}()

	port := FreePorts(t, 1)[0]
	addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
	for i := range holdPortReleaseIterations {
		release := HoldPort(t, port)
		// Dial once and wait for the held listener to close the connection so
		// the accept goroutine is running when release closes the listener.
		c, err := net.DialTimeout(tcpNetwork, addr, holdPortDialTimeout)
		if err != nil {
			t.Fatalf("iteration %d: dial held port %s: %v", i, addr, err)
		}
		_ = c.SetReadDeadline(time.Now().Add(holdPortDialTimeout))
		if _, err := io.Copy(io.Discard, c); err != nil {
			_ = c.Close()
			t.Fatalf("iteration %d: read held port %s: %v", i, addr, err)
		}
		_ = c.Close()

		release()
		l, err := net.Listen(tcpNetwork, addr)
		if err != nil {
			t.Fatalf("iteration %d: listen %s immediately after release: %v", i, addr, err)
		}
		closeListeners(l)
	}
}

// Serial: probes and rebinds a loopback port while a holder closes it
// asynchronously, verifying that probePortFree and listenRetry tolerate
// transient EADDRINUSE and fail when a port stays bound past the budget.
func TestProbePortFreeRetriesTransientEADDRINUSE(t *testing.T) {
	t.Run("probe_succeeds_when_port_freed", func(t *testing.T) {
		port := FreePorts(t, 1)[0]
		addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
		holder, err := net.Listen(tcpNetwork, addr)
		if err != nil {
			t.Fatalf("hold %s: %v", addr, err)
		}
		go func() {
			time.Sleep(probeTransientHoldDelay)
			_ = holder.Close()
		}()
		if err := probePortFree(addr, probeRetryTestBudget); err != nil {
			t.Fatalf("probePortFree(%s) failed after holder closed: %v", addr, err)
		}
	})

	t.Run("probe_fails_when_port_stays_bound", func(t *testing.T) {
		port := FreePorts(t, 1)[0]
		addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
		holder, err := net.Listen(tcpNetwork, addr)
		if err != nil {
			t.Fatalf("hold %s: %v", addr, err)
		}
		defer func() { _ = holder.Close() }()
		err = probePortFree(addr, probeBoundTimeout)
		if !errors.Is(err, syscall.EADDRINUSE) {
			t.Fatalf("probePortFree(%s) while held = %v, want EADDRINUSE", addr, err)
		}
	})

	t.Run("listenRetry_succeeds_when_port_freed", func(t *testing.T) {
		port := FreePorts(t, 1)[0]
		addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
		holder, err := net.Listen(tcpNetwork, addr)
		if err != nil {
			t.Fatalf("hold %s: %v", addr, err)
		}
		go func() {
			time.Sleep(probeTransientHoldDelay)
			_ = holder.Close()
		}()
		l, err := listenRetry(addr, probeRetryTestBudget)
		if err != nil {
			t.Fatalf("listenRetry(%s) failed after holder closed: %v", addr, err)
		}
		closeListeners(l)
	})
}

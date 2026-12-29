// Package bustest starts nats-servers for the bus tests, either embedded (the
// nats-server module this Go module links, the default) or as child processes
// of a real binary, so the same tests can run against the version the
// operator ships and each upgrade hop (#8350).
//
// The operator and a2a modules each keep a copy, at internal/bustest, since
// neither imports the other. The copies hold the same files, which match line
// for line apart from the package line; tests/test_bustest_copies_match.py
// fails when one changes without the other (#8505).
//
// The binary is chosen by the environment:
//
//	A2A_BUS_NATS_SERVER_BIN      path of the nats-server to run
//	                             (hack/nats-server-bin.sh prints one)
//	A2A_BUS_NATS_SERVER_VERSION  the version that binary must report, such as
//	                             2.10.29
//
// With neither set, every server is embedded and nothing here changes how a
// test runs. Setting one without the other fails the test, and so does a
// binary that reports another version: a stale cache or a wrong path must
// not quietly test a different server.
package bustest

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
)

const (
	// BinEnv names the nats-server binary to run instead of the embedded one.
	BinEnv = "A2A_BUS_NATS_SERVER_BIN"
	// VersionEnv is the version BinEnv's binary must report.
	VersionEnv = "A2A_BUS_NATS_SERVER_VERSION"

	logTail = 4096

	// ephemeralPortRangePath is Linux's sysctl file listing the kernel's
	// local ephemeral port range as "<low> <high>".
	ephemeralPortRangePath = "/proc/sys/net/ipv4/ip_local_port_range"
	// ipLocalPortRangeFields is the expected number of whitespace-separated
	// fields in ephemeralPortRangePath.
	ipLocalPortRangeFields = 2
	// maxTCPPort is the highest valid TCP port number.
	maxTCPPort = 65535
	// defaultFreePortLow and defaultFreePortHigh are the fallback [low, high)
	// range FreePorts picks from: above well-known and most registered service
	// ports, below Linux's default ephemeral range.
	defaultFreePortLow  = 20000
	defaultFreePortHigh = 32768
	// minFreePortLow is the lowest port FreePorts will use when the host's
	// ephemeral range starts below defaultFreePortHigh.
	minFreePortLow = 10000
	// minFreePortSpan is the smallest sub-ephemeral span accepted before
	// falling back to [defaultFreePortLow, defaultFreePortHigh).
	minFreePortSpan = 1024
	// maxFreePortTries is the retry cap per FreePorts call.
	maxFreePortTries = 1000
	// tcpNetwork and loopbackHost are the network and address FreePorts probes.
	tcpNetwork   = "tcp"
	loopbackHost = "127.0.0.1"
	// rebindWait is how long listenRetry and probePortFree retry net.Listen on
	// EADDRINUSE while a forked child finishes closing an inherited O_CLOEXEC
	// listener descriptor (on Linux, do_close_on_exec defers __fput via
	// task_work after the exec status pipe wakes the parent).
	rebindWait = 2 * time.Second
	// rebindPoll is the sleep between EADDRINUSE retries in listenRetry and
	// probePortFree.
	rebindPoll = 5 * time.Millisecond
)

// stopGrace is how long a child gets to exit on SIGINT (its graceful
// shutdown, as the embedded Shutdown is) before its group is killed. A
// variable so the package's own test can shorten it.
var stopGrace = 10 * time.Second

var (
	freePortRangeOnce sync.Once
	freePortRangeLow  int
	freePortRangeHigh int

	leasedPortsMu sync.Mutex
	leasedPorts   = map[int]struct{}{}

	// startProcessMu serializes StartProcess's cmd.Start against closeListeners
	// so a listener closed in the parent is not rebound while a child forked by
	// StartProcess still holds its O_CLOEXEC descriptor before execve completes.
	startProcessMu sync.RWMutex
)

// Server is one running nats-server. The embedded and the child-process
// kinds answer the same questions; a child answers through its monitoring
// endpoint.
type Server interface {
	Name() string
	// ClientURL is the URL a client connects to.
	ClientURL() string
	// ClusterPort is the port the route listener bound, 0 if none.
	ClusterPort() int
	// Routez is the server's /routez.
	Routez() (*server.Routez, error)
	// NumRoutes counts route connections, as server.Server.NumRoutes does.
	NumRoutes() int
	// JetStreamIsClustered and JetStreamIsLeader report the JetStream meta
	// group as the embedded server's methods of those names do.
	JetStreamIsClustered() bool
	JetStreamIsLeader() bool
	// MetaCluster is the server's view of the JetStream meta group, as its
	// /jsz reports it (only the leader's peer currency and lag are
	// authoritative); nil when it runs no clustered JetStream or can't be
	// read.
	MetaCluster() *server.MetaClusterInfo
	// LogTail is the end of the server's log, for a failing test to show; an
	// embedded server logs nowhere of its own and says so.
	LogTail() string
	// Shutdown stops the server and waits for it. It is safe to call twice.
	Shutdown()
	// Kill stops the server abruptly, as a crash or a lost node does, and
	// waits for it: a child process gets SIGKILL with no graceful stop, so its
	// peers learn of it only by missing it. An embedded server can't be
	// killed apart from the test, so Kill shuts it down. Safe to call twice,
	// and after Shutdown.
	Kill()
}

// Binary returns the nats-server binary the tests run, or "" for embedded
// servers. It fails t when the environment is half set or the binary reports
// another version than VersionEnv's.
func Binary(t testing.TB) string {
	t.Helper()
	bin, err := resolveBinary(os.Getenv(BinEnv), os.Getenv(VersionEnv))
	if err != nil {
		t.Fatal(err)
	}
	return bin
}

func resolveBinary(bin, want string) (string, error) {
	if bin == "" && want == "" {
		return "", nil
	}
	if bin == "" || want == "" {
		return "", fmt.Errorf("%s and %s are set together or not at all (%s=%q, %s=%q)", BinEnv, VersionEnv, BinEnv, bin, VersionEnv, want)
	}
	got, err := binaryVersion(bin)
	if err != nil {
		return "", fmt.Errorf("%s: %v", BinEnv, err)
	}
	if got != strings.TrimPrefix(want, "v") {
		return "", fmt.Errorf("%s=%s reports nats-server %s, want %s (%s)", BinEnv, bin, got, want, VersionEnv)
	}
	return bin, nil
}

var (
	versionsMu sync.Mutex
	versions   = map[string]string{}
	versionRe  = regexp.MustCompile(`^nats-server: v([0-9]+\.[0-9]+\.[0-9]+\S*)\s*$`)
	logOnce    sync.Once
	ownKeysRe  = regexp.MustCompile(`(?m)^[ \t]*(http|https|http_port|https_port|monitor_port|http_host|ports_file_dir)[ \t]*[:=]`)
)

// binaryVersion runs bin --version once per binary per process.
func binaryVersion(bin string) (string, error) {
	versionsMu.Lock()
	defer versionsMu.Unlock()
	if v, ok := versions[bin]; ok {
		return v, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, bin, "--version").CombinedOutput() // #nosec G204 G702 -- test helper: the binary the developer or CI job names in A2A_BUS_NATS_SERVER_BIN
	if err != nil {
		return "", fmt.Errorf("%s --version: %v: %s", bin, err, bytes.TrimSpace(out))
	}
	m := versionRe.FindStringSubmatch(strings.TrimSpace(string(out)))
	if m == nil {
		return "", fmt.Errorf("%s --version printed %q, not \"nats-server: vX.Y.Z\"", bin, bytes.TrimSpace(out))
	}
	versions[bin] = m[1]
	return m[1], nil
}

// parseFreePortRange parses the contents of /proc/sys/net/ipv4/ip_local_port_range
// (two whitespace-separated integers: low high) and returns the [low, high) port
// range FreePorts should pick from. When the kernel's ephemeral range starts
// below defaultFreePortHigh and leaves at least minFreePortSpan ports above
// minFreePortLow, it returns [minFreePortLow, ephemeralLow); otherwise it falls
// back to [defaultFreePortLow, defaultFreePortHigh).
func parseFreePortRange(raw string) (int, int) {
	fields := strings.Fields(raw)
	if len(fields) != ipLocalPortRangeFields {
		return defaultFreePortLow, defaultFreePortHigh
	}
	ephemeralLow, err := strconv.Atoi(fields[0])
	if err != nil {
		return defaultFreePortLow, defaultFreePortHigh
	}
	ephemeralHigh, err := strconv.Atoi(fields[1])
	if err != nil || ephemeralLow <= 0 || ephemeralHigh < ephemeralLow || ephemeralHigh > maxTCPPort {
		return defaultFreePortLow, defaultFreePortHigh
	}
	if ephemeralLow < defaultFreePortHigh && ephemeralLow-minFreePortLow >= minFreePortSpan {
		return minFreePortLow, ephemeralLow
	}
	return defaultFreePortLow, defaultFreePortHigh
}

func freePortRange() (int, int) {
	freePortRangeOnce.Do(func() {
		raw, err := os.ReadFile(ephemeralPortRangePath)
		if err != nil {
			freePortRangeLow, freePortRangeHigh = defaultFreePortLow, defaultFreePortHigh
			return
		}
		freePortRangeLow, freePortRangeHigh = parseFreePortRange(string(raw))
	})
	return freePortRangeLow, freePortRangeHigh
}

// FreePorts reserves n distinct loopback ports and releases them for servers
// to bind. They are picked below the host's ephemeral range (read once from
// /proc/sys/net/ipv4/ip_local_port_range, falling back to [20000, 32768)), so
// an outgoing connection can't take one as its source port in between. Leased
// ports are tracked in-process until t ends so parallel tests in the same
// binary do not pick the same port while one server is stopped for a restart.
func FreePorts(t testing.TB, n int) []int {
	t.Helper()
	low, high := freePortRange()
	ports := make([]int, 0, n)
	leased := make([]int, 0, n)
	held := make([]net.Listener, 0, n)
	t.Cleanup(func() {
		leasedPortsMu.Lock()
		for _, p := range leased {
			delete(leasedPorts, p)
		}
		leasedPortsMu.Unlock()
	})
	defer func() {
		closeListeners(held...)
	}()
	for tries := 0; len(ports) < n; tries++ {
		if tries > maxFreePortTries {
			t.Fatalf("no free loopback port in [%d, %d) after %d tries", low, high, tries)
		}
		port := low + rand.IntN(high-low) // #nosec G404 -- a test port pick, not a secret
		leasedPortsMu.Lock()
		if _, taken := leasedPorts[port]; taken {
			leasedPortsMu.Unlock()
			continue
		}
		leasedPorts[port] = struct{}{}
		leasedPortsMu.Unlock()

		l, err := net.Listen(tcpNetwork, net.JoinHostPort(loopbackHost, strconv.Itoa(port)))
		if err != nil {
			leasedPortsMu.Lock()
			delete(leasedPorts, port)
			leasedPortsMu.Unlock()
			continue
		}
		held = append(held, l)
		ports = append(ports, port)
		leased = append(leased, port)
	}
	return ports
}

// Options is the part of a server's configuration the bus tests set. A test
// that needs anything else uses the embedded server directly.
type Options struct {
	Name     string
	StoreDir string
	// ClusterName, ClusterPort and Routes form a cluster; a zero ClusterPort
	// runs a standalone server.
	ClusterName string
	ClusterPort int
	Routes      []string
	// Port is the client port; zero picks one at random. Restart sets it, so
	// clients reconnect to the server they knew.
	Port int
	// Ready is how long the server gets to accept clients (10s if zero).
	Ready time.Duration
}

// Start starts a server with JetStream on 127.0.0.1, embedded or from the
// binary as Binary decides, and stops it when t ends. The embedded server is
// configured exactly as the bus tests configured theirs before this package
// existed (no signal handlers, no log).
func Start(t testing.TB, o Options) Server {
	t.Helper()
	ready := o.Ready
	if ready == 0 {
		ready = 10 * time.Second
	}
	if bin := Binary(t); bin != "" {
		conf, err := o.config(t)
		if err != nil {
			t.Fatal(err)
		}
		p, err := StartProcess(t, bin, conf, ready)
		if err != nil {
			t.Fatalf("%s: %v", o.Name, err)
		}
		return p
	}
	so := &server.Options{ServerName: o.Name, Host: "127.0.0.1", Port: o.clientPort(), JetStream: true, StoreDir: o.StoreDir, NoSigs: true, NoLog: true}
	if o.ClusterPort != 0 {
		so.Cluster = server.ClusterOpts{Name: o.ClusterName, Host: "127.0.0.1", Port: o.ClusterPort}
		so.Routes = server.RoutesFromStr(strings.Join(o.Routes, ","))
	}
	s, err := server.NewServer(so)
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(ready) {
		s.Shutdown()
		if o.ClusterPort != 0 {
			// The route port came from FreePorts: another listener can take it
			// in the moment before the bind, and the server then never listens
			// for routes.
			t.Fatalf("%s not ready (its route port %d may have been taken since it was picked)", o.Name, o.ClusterPort)
		}
		t.Fatalf("%s not ready", o.Name)
	}
	e := Embedded{s}
	t.Cleanup(e.Shutdown)
	return e
}

// clientPort is Port, or -1 (a random port) when it is zero.
func (o Options) clientPort() int {
	if o.Port == 0 {
		return -1
	}
	return o.Port
}

// Restart stops s and starts it again from o on s's client port, so a client
// that knew it reconnects to the same address. With the same StoreDir it
// comes back with its JetStream state. A child process comes back as a new
// process in a new process group; s's group is killed only if s was still
// running after its grace, as Shutdown always does.
func Restart(t testing.TB, o Options, s Server) Server {
	t.Helper()
	u, err := url.Parse(s.ClientURL())
	if err != nil {
		t.Fatalf("%s: client URL %q: %v", o.Name, s.ClientURL(), err)
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil {
		t.Fatalf("%s: client URL %q has no port: %v", o.Name, s.ClientURL(), err)
	}
	s.Shutdown()
	// Another listener can take the port while the server is down; say so
	// here, rather than leave a failed bind to read as the server's fault.
	// Retry on EADDRINUSE up to rebindWait to tolerate the brief window where a
	// forked child's deferred __fput is still releasing an inherited copy of
	// the stopped server's or HoldPort's listener.
	addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
	if err := probePortFree(addr, rebindWait); err != nil {
		t.Fatalf("%s: client port %d was taken while the server was down, so it can't restart there: %v", o.Name, port, err)
	}
	o.Port = port
	return Start(t, o)
}

// config writes Options as a nats.conf for a child process.
func (o Options) config(t testing.TB) (string, error) {
	var b strings.Builder
	fmt.Fprintf(&b, "server_name: %q\nhost: \"127.0.0.1\"\nport: %d\n", o.Name, o.clientPort())
	fmt.Fprintf(&b, "jetstream {\n  store_dir: %q\n}\n", o.StoreDir)
	if o.ClusterPort != 0 {
		fmt.Fprintf(&b, "cluster {\n  name: %q\n  host: \"127.0.0.1\"\n  port: %d\n  routes: [\n", o.ClusterName, o.ClusterPort)
		for _, r := range o.Routes {
			fmt.Fprintf(&b, "    %q\n", r)
		}
		b.WriteString("  ]\n}\n")
	}
	path := filepath.Join(t.TempDir(), "nats.conf")
	return path, os.WriteFile(path, []byte(b.String()), 0o600)
}

// Embedded is an in-process server.
type Embedded struct{ *server.Server }

// ClientURL is the embedded server's own.
func (e Embedded) ClientURL() string { return e.Server.ClientURL() }

// ClusterPort is the embedded route listener's port, 0 if none is bound.
func (e Embedded) ClusterPort() int {
	if a := e.Server.ClusterAddr(); a != nil {
		return a.Port
	}
	return 0
}

// Routez is the embedded server's Routez with no options.
func (e Embedded) Routez() (*server.Routez, error) { return e.Server.Routez(nil) }

// MetaCluster is the embedded server's /jsz meta group.
func (e Embedded) MetaCluster() *server.MetaClusterInfo {
	jsz, err := e.Server.Jsz(&server.JSzOptions{})
	if err != nil || jsz == nil {
		return nil
	}
	return jsz.Meta
}

// LogTail says an embedded server keeps no log of its own.
func (e Embedded) LogTail() string { return "(embedded server: no log of its own)" }

// Kill is Shutdown for an embedded server.
func (e Embedded) Kill() { e.Shutdown() }

// Shutdown stops the server and waits for it.
func (e Embedded) Shutdown() {
	e.Server.Shutdown()
	e.Server.WaitForShutdown()
}

// Process is a nats-server running as a child process in its own process
// group, so stopping it stops anything it started too.
type Process struct {
	name       string
	cmd        *exec.Cmd
	exited     chan struct{}
	logPath    string
	clientURL  string
	monitorURL string
	clusterURL string
	stopOnce   sync.Once
}

// ports is the JSON nats-server writes into ports_file_dir once it listens.
type ports struct {
	Nats       []string `json:"nats"`
	Monitoring []string `json:"monitoring"`
	Cluster    []string `json:"cluster"`
}

// ErrExited is wrapped by StartProcess when the server exits before it is
// ready; the error carries the tail of its log.
var ErrExited = errors.New("nats-server exited before it was ready")

// StartProcess runs bin with the nats.conf at conf, adding a random
// monitoring port on 127.0.0.1 and a ports file, and waits up to ready for it
// to listen. The server's name is read from its /varz. Its process group is
// killed when t ends, whatever the outcome, so a failed test leaves no
// server behind. A test binary that is itself killed (a -timeout panic, a
// Ctrl-C) runs no cleanups, and its servers keep running in their own groups
// until killed by hand; CI's runner is discarded after the job. The log is
// kept in a file whose tail an error carries.
func StartProcess(t testing.TB, bin, conf string, ready time.Duration) (*Process, error) {
	t.Helper()
	logOnce.Do(func() {
		v, _ := binaryVersion(bin)
		t.Logf("bus tests run nats-server %s from %s", v, bin)
	})
	dir := t.TempDir()
	portsDir := filepath.Join(dir, "ports")
	if err := os.Mkdir(portsDir, 0o700); err != nil {
		return nil, err
	}
	original, err := os.ReadFile(conf) // #nosec G304 -- the calling test's config file
	if err != nil {
		return nil, err
	}
	// The monitoring listener and the ports file are this package's: a
	// config that sets either would race the keys added here (nats-server
	// reads the parsed keys in no fixed order).
	if m := ownKeysRe.Find(original); m != nil {
		return nil, fmt.Errorf("%s sets %q; StartProcess adds the monitoring port and ports file itself", conf, bytes.TrimSpace(m))
	}
	// http_host is not a key 2.10 knows; "host:port" in http is.
	extra := fmt.Sprintf("\nhttp: \"127.0.0.1:-1\"\nports_file_dir: %q\n", portsDir)
	confPath := filepath.Join(dir, "nats.conf")
	if err := os.WriteFile(confPath, append(original, extra...), 0o600); err != nil { // #nosec G703 -- test helper: a file in the test's own temp dir
		return nil, err
	}
	p := &Process{logPath: filepath.Join(dir, "nats-server.log"), exited: make(chan struct{})}
	logFile, err := os.Create(p.logPath)
	if err != nil {
		return nil, err
	}
	p.cmd = exec.Command(bin, "-c", confPath) // #nosec G204 -- test helper: the version-checked binary and the test's own config
	p.cmd.Stdout, p.cmd.Stderr = logFile, logFile
	p.cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := startChild(p.cmd); err != nil {
		_ = logFile.Close()
		return nil, err
	}
	go func() {
		_ = p.cmd.Wait()
		_ = logFile.Close()
		close(p.exited)
	}()
	t.Cleanup(p.Shutdown)

	deadline := time.Now().Add(ready)
	for {
		select {
		case <-p.exited:
			return nil, fmt.Errorf("%w (%s): %s", ErrExited, p.cmd.ProcessState, p.LogTail())
		default:
		}
		if pp, ok := readPorts(portsDir); ok && len(pp.Nats) > 0 && len(pp.Monitoring) > 0 {
			p.clientURL, p.monitorURL = pp.Nats[0], pp.Monitoring[0]
			if len(pp.Cluster) > 0 {
				p.clusterURL = pp.Cluster[0]
			}
			break
		}
		if time.Now().After(deadline) {
			p.Shutdown()
			return nil, fmt.Errorf("nats-server not listening after %s: %s", ready, p.LogTail())
		}
		time.Sleep(20 * time.Millisecond)
	}
	var varz struct {
		Name string `json:"server_name"`
	}
	if err := p.get("/varz", &varz); err != nil {
		p.Shutdown()
		return nil, err
	}
	p.name = varz.Name
	return p, nil
}

func readPorts(dir string) (ports, bool) {
	matches, _ := filepath.Glob(filepath.Join(dir, "*.ports"))
	if len(matches) != 1 {
		return ports{}, false
	}
	data, err := os.ReadFile(matches[0])
	if err != nil {
		return ports{}, false
	}
	var pp ports
	if json.Unmarshal(data, &pp) != nil {
		return ports{}, false // written but not finished
	}
	return pp, true
}

// Name is the server's configured name.
func (p *Process) Name() string { return p.name }

// ClientURL is the first client URL the server listed.
func (p *Process) ClientURL() string { return p.clientURL }

// ClusterPort is the port of the first route URL the server listed, 0 if
// it listed none.
func (p *Process) ClusterPort() int {
	u, err := url.Parse(p.clusterURL)
	if err != nil || p.clusterURL == "" {
		return 0
	}
	port, _ := strconv.Atoi(u.Port())
	return port
}

// MonitorURL is the child's monitoring endpoint, http://127.0.0.1:<port>,
// for a test that reads it as the operator reads a server's.
func (p *Process) MonitorURL() string { return p.monitorURL }

// Pid is the child's process id (and its process group's).
func (p *Process) Pid() int { return p.cmd.Process.Pid }

// Exited is closed once the process has exited.
func (p *Process) Exited() <-chan struct{} { return p.exited }

// Routez reads /routez.
func (p *Process) Routez() (*server.Routez, error) {
	var rz server.Routez
	if err := p.get("/routez", &rz); err != nil {
		return nil, err
	}
	return &rz, nil
}

// NumRoutes is /routez's route connection count, or -1 if it can't be read.
func (p *Process) NumRoutes() int {
	rz, err := p.Routez()
	if err != nil {
		return -1
	}
	return rz.NumRoutes
}

// MetaCluster reads /jsz's meta group; nil when the server runs no clustered
// JetStream (or can't be read).
func (p *Process) MetaCluster() *server.MetaClusterInfo {
	var jsz server.JSInfo
	if p.get("/jsz", &jsz) != nil {
		return nil
	}
	return jsz.Meta
}

// JetStreamIsClustered reports whether /jsz shows a JetStream meta group.
func (p *Process) JetStreamIsClustered() bool { return p.MetaCluster() != nil }

// JetStreamIsLeader reports whether /jsz names this server the meta leader.
func (p *Process) JetStreamIsLeader() bool {
	m := p.MetaCluster()
	return m != nil && m.Leader != "" && m.Leader == p.name
}

func (p *Process) get(path string, into any) error {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.monitorURL+path, nil)
	if err != nil {
		return err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("%s%s: %s", p.monitorURL, path, resp.Status)
	}
	return json.NewDecoder(resp.Body).Decode(into)
}

// Shutdown sends the process group SIGINT, the server's graceful shutdown,
// and waits for the server to exit. Only a server still running after
// stopGrace gets its group killed: its group id is still this test's then,
// since the server hasn't been reaped. A server that exited is never sent a
// kill, because once it is reaped the kernel can give its id to an unrelated
// process group on a shared host. nats-server starts no children, so nothing
// of a gracefully stopped server is left in the group.
func (p *Process) Shutdown() {
	p.stopOnce.Do(func() {
		pgid := -p.cmd.Process.Pid
		select {
		case <-p.exited:
			return
		default:
		}
		_ = signalGroup(pgid, syscall.SIGINT)
		select {
		case <-p.exited:
		case <-time.After(stopGrace):
			_ = signalGroup(pgid, syscall.SIGKILL)
			<-p.exited
		}
	})
}

// Kill sends the process group SIGKILL, with no graceful stop, and waits for
// the server to exit. As with Shutdown, a server that has already exited is
// never signalled.
func (p *Process) Kill() {
	p.stopOnce.Do(func() {
		select {
		case <-p.exited:
			return
		default:
		}
		_ = signalGroup(-p.cmd.Process.Pid, syscall.SIGKILL)
		<-p.exited
	})
}

// signalGroup signals a process group; the package's test counts the kills.
var signalGroup = syscall.Kill

// LogTail is the end of the server's log.
func (p *Process) LogTail() string {
	f, err := os.Open(p.logPath)
	if err != nil {
		return err.Error()
	}
	defer f.Close()
	if st, err := f.Stat(); err == nil && st.Size() > logTail {
		_, _ = f.Seek(-logTail, io.SeekEnd)
	}
	var lines []string
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		lines = append(lines, sc.Text())
	}
	return strings.Join(lines, "\n")
}

// startChild runs cmd.Start under startProcessMu so closeListeners can wait for
// any in-flight child fork/exec to finish execve and drop inherited O_CLOEXEC
// listener descriptors.
func startChild(cmd *exec.Cmd) error {
	startProcessMu.Lock()
	defer startProcessMu.Unlock()
	return cmd.Start()
}

// listenRetry binds tcpNetwork on addr, retrying on EADDRINUSE up to wait so a
// caller rebinding a recently closed port tolerates the brief Linux window in
// which a forked child's execve has woken the parent but its deferred __fput
// has not finished releasing an inherited O_CLOEXEC copy of the listener.
func listenRetry(addr string, wait time.Duration) (net.Listener, error) {
	deadline := time.Now().Add(wait)
	for {
		l, err := net.Listen(tcpNetwork, addr)
		if err == nil || !errors.Is(err, syscall.EADDRINUSE) || !time.Now().Before(deadline) {
			return l, err
		}
		time.Sleep(rebindPoll)
	}
}

// probePortFree verifies addr can be bound and immediately closes the probe
// listener while holding startProcessMu.RLock so no StartProcess child can
// inherit the probe descriptor. Retries on EADDRINUSE up to wait so callers
// wait out any child's deferred __fput on a previously closed listener.
func probePortFree(addr string, wait time.Duration) error {
	deadline := time.Now().Add(wait)
	for {
		startProcessMu.RLock()
		l, err := net.Listen(tcpNetwork, addr)
		if err == nil {
			_ = l.Close()
			startProcessMu.RUnlock()
			return nil
		}
		startProcessMu.RUnlock()
		if !errors.Is(err, syscall.EADDRINUSE) || !time.Now().Before(deadline) {
			return err
		}
		time.Sleep(rebindPoll)
	}
}

// closeListeners closes every listener in ls and waits until each port is
// bindable again (probing under startProcessMu.RLock so the probe itself is not
// inherited by StartProcess).
//
// On Linux, draining syscall.ForkLock and startProcessMu after l.Close() is not
// sufficient on its own: do_close_on_exec defers __fput via LIFO task_work, so
// the child's exec status pipe can close and wake cmd.Start() before the child's
// __fput finishes releasing an inherited O_CLOEXEC listener socket. Probing
// each address with probePortFree waits out that window before the caller
// rebinds the port.
func closeListeners(ls ...net.Listener) {
	addrs := make([]string, 0, len(ls))
	for _, l := range ls {
		if l == nil {
			continue
		}
		if addr := l.Addr(); addr != nil {
			addrs = append(addrs, addr.String())
		}
		_ = l.Close()
	}
	syscall.ForkLock.RLock()
	syscall.ForkLock.RUnlock()
	startProcessMu.RLock()
	startProcessMu.RUnlock()
	for _, addr := range addrs {
		_ = probePortFree(addr, rebindWait)
	}
}

// HoldPort binds a stopped server's loopback TCP port and holds it until
// release, closing every connection it accepts so reconnecting clients see a
// failed handshake instead of another parallel test process taking the port.
//
// Call release right before starting the replacement server on the port; it
// closes the listener, waits until the port is bindable again (tolerating any
// concurrent child fork/exec still finishing deferred O_CLOEXEC teardown), and
// waits for the accept goroutine to exit. It is also registered as a t.Cleanup
// and is safe to call more than once.
func HoldPort(t testing.TB, port int) (release func()) {
	t.Helper()
	addr := net.JoinHostPort(loopbackHost, strconv.Itoa(port))
	l, err := listenRetry(addr, rebindWait)
	if err != nil {
		t.Fatalf("hold port %d while the server is down: %v", port, err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			_ = c.Close()
		}
	}()
	var once sync.Once
	release = func() {
		once.Do(func() {
			closeListeners(l)
			<-done
		})
	}
	t.Cleanup(release)
	return release
}

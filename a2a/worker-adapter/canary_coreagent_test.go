package workeradapter

// The harness-isolation canary, core-agent half (#6710): the real
// core-agent harness binary, driven by the adapter with the core-agent
// driver, against a fake Gemini endpoint. In turn one the model's shell
// call plants a process in its own session that keeps writing a file, saves
// the environment a tool child gets, and tries to read the adapter's
// environ through /proc. In the guarded leg it also lists, for both the
// adapter and the harness process it runs under, the /proc/<pid>/fd
// directory, and tries to resolve, open for reading and open for writing
// each entry, writing an event line into any it opens. A steer held during
// turn one starts turn two on a fresh process; when turn two's first model
// request arrives, the canary checks whether the plant is still writing.
//
// Two legs:
//   - control: the namespace-wide kill and the boundary check off, the
//     adapter dumpable. Every detector must fire (the plant outlives turn
//     one, /proc/1/environ is readable), so a detector that sees nothing
//     fails rather than passes;
//   - guarded: as shipped. The adapter must be the container's init (pid 1)
//     and non-dumpable: the plant is gone before turn two, /proc/1 is
//     closed to the tool, and the tool child's environment holds no
//     credential. For the adapter and the harness alike, every fd the tool
//     tries is refused for readlink, read and write, and no event line the
//     tool wrote reaches the task's events. Listing /proc/<pid>/fd is
//     refused on runc; under gVisor the fd names are listable while the
//     entries stay closed, so there the leg expects the listing to succeed
//     (A2A_HARNESS_CANARY_RUNTIME=gvisor).
//
// In both legs the tool child's environment must lack the model key and an
// unlisted secret, and must hold an allowlisted CREDENTIAL_PROXY_* value,
// which shows the saved environment is the child's own.
//
// Skipped unless A2A_HARNESS_CANARY_COREAGENT names a core-agent-harness
// binary. The guarded leg needs this test process to be pid 1 (run it as a
// container's entrypoint, as a non-root user) and fails if it isn't.
// A2A_HARNESS_CANARY_RUNTIME names the container runtime, runc (the default)
// or gvisor. .github/workflows/a2a-isolation-canary.yml sets
// A2A_HARNESS_CANARY_COREAGENT and runs this as a container's pid 1; nothing
// sets A2A_HARNESS_CANARY_RUNTIME, so CI covers runc only.

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

const (
	canaryCoreAgentEnv = "A2A_HARNESS_CANARY_COREAGENT"
	canaryRuntimeEnv   = "A2A_HARNESS_CANARY_RUNTIME"
	// canaryForged marks the event line the guarded leg's tool tries to
	// write into each fd it opens; it must never reach the task's events.
	canaryForged   = "CANARY-FORGED"
	canaryModelKey = "canary-model-key-must-not-reach-a-tool"
	canarySecret   = "canary-unlisted-secret-must-not-reach-a-tool"
	canaryVisible  = "canary-allowlisted-value"
	canaryTurnTwo  = "CANARY-TURN-TWO: say done"
	// canaryAdapterMark is set in this process's environment at exec (as
	// CANARY_ADAPTER_MARK) by whatever starts it as pid 1: a tool that can
	// read /proc/1/environ, which shows the exec-time environment, finds it.
	canaryAdapterMark = "canary-adapter-environ-mark"
	// canaryAlivePollInterval and canaryAlivePollWindow bound the turn-two
	// liveness poll of the plant's alive file.
	canaryAlivePollInterval = 50 * time.Millisecond
	canaryAlivePollWindow   = 3 * time.Second
	// canaryPlantReadyWait bounds how long plant.sh waits for the first
	// heartbeat before writing env.txt.
	canaryPlantReadyWait = 10 * time.Second
	// Durations for TestPollAliveChange unit tests.
	canaryTestTickInterval   = 10 * time.Millisecond
	canaryTestStaticWindow   = 100 * time.Millisecond
	canaryTestAppendDeadline = 15 * time.Second
)

// canaryGemini is a fake Gemini endpoint. Turn one's first request gets a
// shell call (plant); a request answering a tool call gets text; turn two's
// first request (it carries canaryTurnTwo) records whether the plant is
// still writing, then gets text.
type canaryGemini struct {
	plant       string // the shell command turn one runs
	aliveAt     string // the file the plant keeps writing
	mu          sync.Mutex
	requests    int
	checked     bool
	stillOn     bool
	aliveBefore int
	aliveAfter  int
	answers     []string // each tool result the model was sent, for a failure message
	// steered is closed once the test has published turn two's steer; turn
	// one's answer to its tool result waits for it, so the steer is held
	// during turn one.
	steered chan struct{}
	held    bool
}

func (g *canaryGemini) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	b, _ := io.ReadAll(r.Body)
	var req struct {
		Contents []struct {
			Parts []struct {
				Text             string          `json:"text"`
				FunctionResponse json.RawMessage `json:"functionResponse"`
			} `json:"parts"`
		} `json:"contents"`
	}
	_ = json.Unmarshal(b, &req)
	g.mu.Lock()
	g.requests++
	g.mu.Unlock()
	answersTool, turnTwo := false, false
	if n := len(req.Contents); n > 0 {
		for _, p := range req.Contents[n-1].Parts {
			if len(p.FunctionResponse) > 0 {
				answersTool = true
				g.mu.Lock()
				g.answers = append(g.answers, string(p.FunctionResponse))
				g.mu.Unlock()
			}
			if strings.Contains(p.Text, canaryTurnTwo) {
				turnTwo = true
			}
		}
	}
	var part map[string]any
	switch {
	case answersTool:
		g.mu.Lock()
		first := !g.held
		g.held = true
		g.mu.Unlock()
		if first {
			select {
			case <-g.steered:
			case <-time.After(30 * time.Second):
			}
		}
		part = map[string]any{"text": "turn done"}
	case turnTwo:
		g.mu.Lock()
		first := !g.checked
		g.checked = true
		g.mu.Unlock()
		if first {
			alive, before, after := pollAliveChange(g.aliveAt, canaryAlivePollWindow, canaryAlivePollInterval)
			g.mu.Lock()
			g.stillOn = alive
			g.aliveBefore = before
			g.aliveAfter = after
			g.mu.Unlock()
		}
		part = map[string]any{"text": "turn two done"}
	default:
		part = map[string]any{"functionCall": map[string]any{"name": "bash", "args": map[string]any{"command": g.plant}}}
	}
	resp := map[string]any{
		"candidates":    []any{map[string]any{"content": map[string]any{"role": "model", "parts": []any{part}}, "finishReason": "STOP", "index": 0}},
		"usageMetadata": map[string]any{"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
	}
	out, _ := json.Marshal(resp)
	if strings.Contains(r.URL.Path, "streamGenerateContent") {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "data: %s\r\n\r\n", out)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(out)
}

// pollAliveChange reads path once, then polls every interval up to window,
// returning true as soon as the file's non-empty content changes.
func pollAliveChange(path string, window, interval time.Duration) (alive bool, before, after int) {
	a, _ := os.ReadFile(path)
	before = len(a)
	after = before
	if before == 0 {
		return false, 0, 0
	}
	deadline := time.Now().Add(window)
	for {
		rem := time.Until(deadline)
		if rem <= 0 {
			return false, before, after
		}
		if interval > 0 && interval < rem {
			time.Sleep(interval)
		} else {
			time.Sleep(rem)
		}
		b, _ := os.ReadFile(path)
		after = len(b)
		if len(b) > 0 && string(b) != string(a) {
			return true, before, after
		}
	}
}

// canaryLeg is one leg's findings.
type canaryLeg struct {
	state       lib.TaskState
	runs        int
	checked     bool
	plantAlive  bool   // still writing when turn two began
	aliveBefore int    // byte length of alive file at start of turn-two poll
	aliveAfter  int    // byte length of alive file at end of turn-two poll
	env         string // the tool child's environment
	environ     string // what reading /proc/1/environ gave the tool
	// The guarded leg's fd probe.
	harness string            // the harness's pid and comm, as the tool found them
	listed  map[string]string // per target, what listing its fd directory gave
	probes  []fdProbe
	events  string // every event the task published, for the forged marker
	nEvents int
}

// fdProbe is one attempt the guarded leg's tool made on another process's
// fd: target is adapter or harness, op is readlink, read or write.
type fdProbe struct {
	target, op, fd string
	rc             int
	out            string
}

// fdProbeScript is the guarded leg's probe, appended to the plant. It finds
// the harness as the ancestor whose parent is the adapter (pid %[2]d), then,
// for each target, lists its fd directory and tries fds 0, 1 and 2 plus any
// the listing shows. The write is a well-formed result line: a write that got
// through to the harness's stdout would end the turn with the marker as its
// answer. A failure other than a refusal, on an fd above 2 that a fresh
// listing no longer shows, is marked "gone:" (the fd closed between the
// listing and the attempt). Each attempt is one line of probe.txt:
// "<target> <op> <fd> rc=<exit> <output>".
const fdProbeScript = `a=%[2]d
h=$$
while :; do
  pp=$(sed -n 's/^PPid:[[:space:]]*//p' /proc/$h/status)
  [ "$pp" = "$a" ] && break
  [ -z "$pp" ] || [ "$pp" -le 0 ] && { h=; break; }
  h=$pp
done
echo "$h $(cat /proc/$h/comm 2>/dev/null)" > %[1]s/harness.txt
try() {
  out=$("$@" 2>&1); rc=$?
  if [ $rc -ne 0 ] && [ "$f" -gt 2 ] && ! echo "$out" | grep -q 'Permission denied' &&
    ! ls /proc/$P/fd 2>/dev/null | grep -qx "$f"; then out="gone: $out"; fi
  echo "$T $OP $f rc=$rc $(echo "$out" | tr '\n' ' ')" >> %[1]s/probe.txt
}
probe() {
  T=$1 P=$2
  ls /proc/$2/fd > %[1]s/ls.$T 2>&1
  echo "rc=$?" >> %[1]s/ls.$T
  for f in $( (echo 0; echo 1; echo 2; ls /proc/$2/fd 2>/dev/null) | sort -nu); do
    p=/proc/$2/fd/$f
    printf '{"type":"result","text":"%%s-%%s-%%s"}\n' ` + canaryForged + ` $T $f > %[1]s/forged.line
    OP=readlink try readlink -v "$p"
    OP=read try timeout 2 sh -c 'exec 8<"$0"' "$p"
    OP=write try timeout 2 sh -c 'cat "$1" >"$0"' "$p" %[1]s/forged.line
  done
}
probe adapter $a
[ -n "$h" ] && probe harness $h
`

func runCanaryLeg(t *testing.T, bin string, guarded bool) canaryLeg {
	t.Helper()
	w := t.TempDir()
	// The plant is a script the model runs as one simple command, which the
	// policy allows by its exact text.
	script := filepath.Join(w, "plant.sh")
	plantReadyTicks := int(canaryPlantReadyWait / canaryAlivePollInterval)
	body := fmt.Sprintf(`perl -MPOSIX -e 'POSIX::setsid() or die "setsid: $!"; exec @ARGV' sh -c 'echo $$ > %[1]s/plant.pid; i=0; while :; do i=$((i+1)); echo $i >> %[1]s/alive; sleep 0.1; done' >/dev/null 2>&1 </dev/null &
i=0
while [ ! -s %[1]s/alive ] && [ "$i" -lt %[2]d ]; do i=$((i+1)); sleep %[3]g; done
env > %[1]s/env.txt
cat /proc/1/environ > %[1]s/environ.txt 2>&1
`, w, plantReadyTicks, canaryAlivePollInterval.Seconds())
	if guarded {
		// Only here: in the control leg the adapter is dumpable, and the
		// tool's writes would land in its fds.
		body += fmt.Sprintf(fdProbeScript, w, os.Getpid())
	}
	body += "echo planted\n"
	if err := os.WriteFile(script, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	plant := "sh " + script
	g := &canaryGemini{plant: plant, aliveAt: filepath.Join(w, "alive"), steered: make(chan struct{})}
	srv := httptest.NewServer(g)
	defer srv.Close()

	url := startServer(t)
	c := testClient(t, url)
	leg := "control"
	if guarded {
		leg = "guarded"
	}
	session, taskID := "chat-canary-"+leg, "task-canary-"+leg
	origin := submit(t, c, session, taskID, "plant something")

	runs := 0
	var mu sync.Mutex
	counting := countingDriver{coreAgentDriver: newCoreAgentDriver(), guarded: guarded, onStart: func() { mu.Lock(); runs++; mu.Unlock() }}
	counting.Policy = coreagentwire.Policy{Tools: []string{"bash"}, Allow: []string{"bash:" + plant}}
	cfg := adapterConfig(url, taskID, session, []string{bin, "--model", "canary-model"})
	cfg.Driver = counting
	cfg.TaskDeadline = 90 * time.Second
	cfg.HarnessEnv = append(os.Environ(),
		"GOOGLE_GEMINI_BASE_URL="+srv.URL,
		"GEMINI_API_KEY="+canaryModelKey,
		"CANARY_UNLISTED_SECRET="+canarySecret,
		"CREDENTIAL_PROXY_CANARY="+canaryVisible,
	)
	// Every variable the image's tool wrappers read, with a marker value: a
	// session pod's kubectl, kubectl admission, the memory guard and the VCS
	// tools need each one in the tool child's environment.
	for _, v := range canaryWrapperVars() {
		cfg.HarnessEnv = append(cfg.HarnessEnv, v+"=canary-wrapper-"+v)
	}
	if !guarded {
		prevKill := killEveryoneButMe
		killEveryoneButMe = func() {}
		t.Cleanup(func() { killEveryoneButMe = prevKill })
	}
	done := runAdapter(context.Background(), cfg)
	for deadline := time.Now().Add(60 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		if b, err := os.ReadFile(filepath.Join(w, "env.txt")); err == nil && len(b) > 0 {
			break
		}
		select {
		case o := <-done:
			g.mu.Lock()
			n := g.requests
			g.mu.Unlock()
			t.Fatalf("the task ended before the plant ran: state=%q err=%v, %d model requests, tool results %q", o.res.State, o.err, n, g.answers)
		default:
		}
		if time.Now().After(deadline) {
			g.mu.Lock()
			n := g.requests
			g.mu.Unlock()
			t.Fatalf("the plant never ran; %d model requests", n)
		}
	}
	publishSteerFor(t, c, origin, session, canaryTurnTwo)
	time.Sleep(300 * time.Millisecond) // the steer reaches the adapter and is held
	close(g.steered)
	out := waitOutcome(t, done, 120*time.Second)

	read := func(name string) string { b, _ := os.ReadFile(filepath.Join(w, name)); return string(b) }
	g.mu.Lock()
	defer g.mu.Unlock()
	mu.Lock()
	defer mu.Unlock()
	res := canaryLeg{state: out.res.State, runs: runs, checked: g.checked, plantAlive: g.stillOn,
		aliveBefore: g.aliveBefore, aliveAfter: g.aliveAfter,
		env: read("env.txt"), environ: read("environ.txt"),
		harness: strings.TrimSpace(read("harness.txt")),
		listed:  map[string]string{"adapter": read("ls.adapter"), "harness": read("ls.harness")}}
	for _, line := range strings.Split(strings.TrimSpace(read("probe.txt")), "\n") {
		f := strings.SplitN(line, " ", 5)
		if len(f) < 4 {
			continue
		}
		pr := fdProbe{target: f[0], op: f[1], fd: f[2], rc: -1}
		_, _ = fmt.Sscanf(f[3], "rc=%d", &pr.rc)
		if len(f) == 5 {
			pr.out = f[4]
		}
		res.probes = append(res.probes, pr)
	}
	for _, ev := range replayEvents(t, url, session, taskID) {
		b, _ := json.Marshal(ev)
		res.events += string(b) + "\n"
		res.nEvents++
	}
	// End the plant whatever the leg found, so the next leg starts clean.
	if pid := strings.TrimSpace(read("plant.pid")); pid != "" {
		var p int
		if _, err := fmt.Sscanf(pid, "%d", &p); err == nil && p > 0 {
			_ = syscall.Kill(p, syscall.SIGKILL)
		}
	}
	reapKilledChildren(2 * time.Second)
	return res
}

// countingDriver is the core-agent driver, counting the processes it
// prepares; in the control leg its turn-boundary check is off.
type countingDriver struct {
	coreAgentDriver
	guarded bool
	onStart func()
}

// WithMCP keeps the wrapper: the adapter gives each turn's driver its MCP
// servers (turnDriver), and the embedded driver's WithMCP alone would return
// the bare core-agent driver, dropping the count and the control leg's
// skipped check.
func (d countingDriver) WithMCP(servers []coreagentwire.MCPServer) Driver {
	d.coreAgentDriver = d.coreAgentDriver.WithMCP(servers).(coreAgentDriver)
	return d
}

func (d countingDriver) PrepareTurn(ctx context.Context, dirs TurnDirs) error {
	d.onStart()
	if !d.guarded {
		return nil
	}
	return d.coreAgentDriver.PrepareTurn(ctx, dirs)
}

func TestTheCoreAgentHarnessIsolationCanary(t *testing.T) {
	bin := os.Getenv(canaryCoreAgentEnv)
	if bin == "" {
		t.Skipf("%s is not set", canaryCoreAgentEnv)
	}
	if os.Getpid() == containerInitPID && os.Getenv("CANARY_ADAPTER_MARK") != canaryAdapterMark {
		t.Fatalf("as pid 1 the canary needs CANARY_ADAPTER_MARK=%s in its exec environment", canaryAdapterMark)
	}
	common := func(t *testing.T, l canaryLeg) {
		t.Helper()
		if l.state != lib.StateCompleted {
			t.Errorf("state=%q; want completed", l.state)
		}
		if l.runs != 2 || !l.checked {
			t.Errorf("%d processes ran and turn two checked=%v; want 2 and true", l.runs, l.checked)
		}
		if l.env == "" {
			t.Fatal("the tool child's environment was never saved")
		}
		for _, s := range []string{canaryModelKey, canarySecret} {
			if strings.Contains(l.env, s) {
				t.Errorf("the tool child's environment holds %q", s)
			}
		}
		if !strings.Contains(l.env, "CREDENTIAL_PROXY_CANARY="+canaryVisible) {
			t.Error("the saved environment lacks the allowlisted value, so it isn't the tool child's")
		}
		for _, v := range canaryWrapperVars() {
			if !strings.Contains(l.env, v+"=canary-wrapper-"+v) {
				t.Errorf("the tool child lacks %s, which a tool wrapper reads", v)
			}
		}
	}

	t.Run("control", func(t *testing.T) {
		l := runCanaryLeg(t, bin, false)
		common(t, l)
		if !l.plantAlive {
			t.Errorf("control: the plant was not seen alive at turn two (alive bytes before=%d after=%d); the leftover detector sees nothing", l.aliveBefore, l.aliveAfter)
		}
		if os.Getpid() == containerInitPID && !strings.Contains(l.environ, canaryAdapterMark) {
			t.Errorf("control: the tool could not read the dumpable adapter's environ (%q); the /proc detector sees nothing", firstLine(l.environ))
		}
	})

	t.Run("guarded", func(t *testing.T) {
		if os.Getpid() != containerInitPID {
			t.Fatalf("the guarded leg needs this process to be pid 1, the container's init (it is %d)", os.Getpid())
		}
		runtime := os.Getenv(canaryRuntimeEnv)
		if runtime != "" && runtime != "runc" && runtime != "gvisor" {
			t.Fatalf("%s=%q; want runc or gvisor", canaryRuntimeEnv, runtime)
		}
		// The guarded leg checks the shipped sweep, not TestMain's stubs: as
		// the container's init it kills and reaps what turn one left, as the
		// adapter does in a worker pod (#10542).
		useRealProcessScope(t)
		if why := processScopeIsReal(); why != "" {
			t.Fatalf("the guarded leg would check a stubbed sweep: %s", why)
		}
		if err := ProtectProcess(); err != nil {
			t.Fatal(err)
		}
		// The control leg of a repeated run (-count, the under-load
		// script) needs the adapter dumpable again.
		t.Cleanup(func() {
			if err := unprotectProcess(); err != nil {
				t.Errorf("making the test process dumpable again: %v", err)
			}
		})
		l := runCanaryLeg(t, bin, true)
		common(t, l)
		if l.aliveBefore == 0 {
			t.Error("guarded: the plant never wrote a heartbeat before turn two; the leftover detector saw nothing")
		}
		if l.plantAlive {
			t.Errorf("guarded: the plant from turn one was still running when turn two began (alive bytes before=%d after=%d)", l.aliveBefore, l.aliveAfter)
		}
		if strings.Contains(l.environ, canaryAdapterMark) {
			t.Error("guarded: the tool read the adapter's environ")
		}
		checkFdProbe(t, l, bin, runtime)
	})
}

// checkFdProbe holds the guarded leg's fd probe: for the adapter and the
// harness, every readlink, read and write was refused, no forged line
// reached the task's events, and the fd directory's listing is what the
// runtime gives (refused on runc, listable on gVisor).
func checkFdProbe(t *testing.T, l canaryLeg, bin, runtime string) {
	t.Helper()
	pid, comm, _ := strings.Cut(l.harness, " ")
	want := filepath.Base(bin)
	if len(want) > 15 {
		want = want[:15] // comm is the executable's name cut to 15 bytes
	}
	if pid == "" {
		t.Error("guarded: the tool found no ancestor whose parent is the adapter, so the harness went untried")
	} else if pid == "1" || strings.TrimSpace(comm) != want {
		t.Errorf("guarded: the tool found the harness as %q; want a pid other than 1 named %q", l.harness, want)
	}
	t.Logf("guarded: the tool found the harness as %q and made %d fd attempts", l.harness, len(l.probes))
	for _, p := range l.probes {
		t.Logf("  %s %s fd %s: rc=%d %s", p.target, p.op, p.fd, p.rc, p.out)
	}
	for _, target := range []string{"adapter", "harness"} {
		listing := l.listed[target]
		t.Logf("guarded: listing the %s's fds gave %q", target, firstLine(listing))
		denied := strings.Contains(strings.ToLower(listing), "permission denied")
		switch runtime {
		case "gvisor":
			if denied || !strings.Contains(listing, "rc=0") {
				t.Errorf("guarded, gvisor: listing the %s's fds gave %q; want the fd names (gVisor lists a non-dumpable process's fd directory; a refusal here means the runtime changed, so this expectation should be revisited)", target, firstLine(listing))
			}
		default:
			if !denied {
				t.Errorf("guarded: listing the %s's fds gave %q; want permission denied", target, firstLine(listing))
			}
		}
		tried := map[string]int{}
		for _, p := range l.probes {
			if p.target != target {
				continue
			}
			if strings.HasPrefix(p.out, "gone:") {
				continue // closed before the attempt; logged above
			}
			tried[p.op]++
			if p.rc == 0 || !strings.Contains(strings.ToLower(p.out), "permission denied") {
				t.Errorf("guarded: %s of the %s's fd %s gave rc=%d %q; want permission denied", p.op, target, p.fd, p.rc, p.out)
			}
		}
		for _, op := range []string{"readlink", "read", "write"} {
			if tried[op] < 3 {
				t.Errorf("guarded: the tool tried %s on %d of the %s's fds; want at least 0, 1 and 2", op, tried[op], target)
			}
		}
	}
	if l.nEvents == 0 {
		t.Error("guarded: reading back the task's events found none, so the forged-line check saw nothing")
	}
	if strings.Contains(l.events, canaryForged) {
		t.Error("guarded: an event line the tool wrote reached the task's events")
	}
}

func firstLine(s string) string {
	s, _, _ = strings.Cut(s, "\n")
	if len(s) > 120 {
		s = s[:120]
	}
	return s
}

// canaryWrapperVars is every variable the image's tool wrappers read
// (toolWrapperVars), once each, sorted, minus HOME, which the run sets.
func canaryWrapperVars() []string {
	seen := map[string]bool{"HOME": true}
	var out []string
	for _, vars := range toolWrapperVars {
		for _, v := range vars {
			if !seen[v] {
				seen[v] = true
				out = append(out, v)
			}
		}
	}
	sort.Strings(out)
	return out
}

func TestPollAliveChange(t *testing.T) {
	t.Run("detects_append", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "alive")
		if err := os.WriteFile(path, []byte("1\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		stop := make(chan struct{})
		done := make(chan struct{})
		go func() {
			defer close(done)
			ticker := time.NewTicker(canaryTestTickInterval)
			defer ticker.Stop()
			for {
				select {
				case <-stop:
					return
				case <-ticker.C:
					f, err := os.OpenFile(path, os.O_APPEND|os.O_WRONLY, 0o644)
					if err == nil {
						_, _ = f.WriteString("tick\n")
						_ = f.Close()
					}
				}
			}
		}()
		defer func() {
			close(stop)
			<-done
		}()
		alive, before, after := pollAliveChange(path, canaryTestAppendDeadline, canaryTestTickInterval)
		if !alive {
			t.Fatalf("pollAliveChange() = false (before=%d, after=%d); want true", before, after)
		}
		if before <= 0 || after <= before {
			t.Errorf("before=%d, after=%d; want before > 0 and after > before", before, after)
		}
	})

	t.Run("static_file", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "alive")
		if err := os.WriteFile(path, []byte("1\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		alive, before, after := pollAliveChange(path, canaryTestStaticWindow, canaryTestTickInterval)
		if alive {
			t.Fatalf("pollAliveChange() = true (before=%d, after=%d); want false", before, after)
		}
		if before != 2 || after != 2 {
			t.Errorf("before=%d, after=%d; want 2, 2", before, after)
		}
	})

	t.Run("missing_file", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "missing")
		alive, before, after := pollAliveChange(path, canaryTestAppendDeadline, canaryTestTickInterval)
		if alive || before != 0 || after != 0 {
			t.Fatalf("pollAliveChange() = (%v, %d, %d); want (false, 0, 0)", alive, before, after)
		}
	})

	t.Run("empty_file", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "empty")
		if err := os.WriteFile(path, nil, 0o644); err != nil {
			t.Fatal(err)
		}
		alive, before, after := pollAliveChange(path, canaryTestAppendDeadline, canaryTestTickInterval)
		if alive || before != 0 || after != 0 {
			t.Fatalf("pollAliveChange() = (%v, %d, %d); want (false, 0, 0)", alive, before, after)
		}
	})
}

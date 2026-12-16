package main

import (
	"bytes"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// startLineBackstop bounds the wait for a line that the proxy writes after
// its handler returns. It is a backstop for a hang, far above the time a
// call takes.
const startLineBackstop = 60 * time.Second

// lockedLog is a log that the proxy's goroutines write while the test reads.
type lockedLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *lockedLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *lockedLog) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}

// linesOf is the JSON lines of log with the message msg. It fails the test
// for a line of log that holds the task key more than one time.
func linesOf(t *testing.T, log, msg string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(log), "\n") {
		if line == "" {
			continue
		}
		if n := strings.Count(line, `"`+lib.LogKeyTask+`":`); n > 1 {
			t.Errorf("a line has the task key %d times: %s", n, line)
		}
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("not a JSON line: %q", line)
		}
		if rec["msg"] == msg {
			out = append(out, rec)
		}
	}
	return out
}

// In a pod that starts with a task, the lines that configFromEnv writes
// carry that task's id (the run reaches one of them, "harness selected";
// TestTheLinesOfMainOnThePodsLoggerAreAClosedList holds the other sites).
// The Config's logger is the pod's and has no task key: each task's logger
// is made from it and adds the key itself.
func TestTheLinesOfMainBeforeRunCarryTheTaskThatThePodStartedWith(t *testing.T) {
	useTestHarness(t)
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvClusterView, lib.EnvPrimerFile} {
		t.Setenv(key, "")
	}
	const (
		task     = "task-start-keys"
		selected = "harness selected"
		podLine  = "a line of the pod"
	)
	t.Setenv(envTaskID, task)
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	var logged bytes.Buffer
	cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(&logged, nil)))
	if !ok {
		t.Fatalf("configFromEnv refused the minimal env: %s", logged.String())
	}
	lines := linesOf(t, logged.String(), selected)
	if len(lines) != 1 || lines[0][lib.LogKeyTask] != task {
		t.Errorf("the lines %q are %v, want one with the task %s:\n%s", selected, lines, task, logged.String())
	}
	// Each line that configFromEnv wrote is a start line of the task.
	for _, line := range strings.Split(strings.TrimSpace(logged.String()), "\n") {
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil || rec[lib.LogKeyTask] != task {
			t.Errorf("a line of configFromEnv has the task %v, want %s: %s", rec[lib.LogKeyTask], task, line)
		}
	}

	cfg.Logger.Info(podLine)
	lines = linesOf(t, logged.String(), podLine)
	if len(lines) != 1 {
		t.Fatalf("the Config's logger wrote %d lines, want 1:\n%s", len(lines), logged.String())
	}
	if _, has := lines[0][lib.LogKeyTask]; has {
		t.Errorf("the Config's logger has a task key, so a task's logger would carry it two times: %v", lines[0])
	}

	// A pod that starts with no task (a profile worker, a warm session pod)
	// gets the pod's logger itself.
	pod := slog.New(slog.NewJSONHandler(io.Discard, nil))
	if startLogger(pod, "") != pod {
		t.Error("startLogger made a new logger for a pod that starts with no task")
	}
}

// run and configFromEnv have two loggers in hand: log, the pod's, and the
// start logger, which carries the id of the task that the pod started with.
// A line that they write themselves belongs on the start logger. The lines
// that they write themselves on the pod's logger are a closed list, by
// function and message: a new line of run or of configFromEnv on log fails
// this test. The test does not read the lines that a helper writes on a
// logger that they pass to it; of those loggers it holds one, the logger that
// run gives the model gateway proxy.
func TestTheLinesOfMainOnThePodsLoggerAreAClosedList(t *testing.T) {
	want := []string{
		// The run of a session pod failed: the line passes the id that the
		// pod started with itself (the closed list of the adapter's source
		// test has it).
		"run: adapter run failed",
		// A profile worker starts with no task.
		"run: profile worker failed",
	}
	file, err := parser.ParseFile(token.NewFileSet(), "main.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]bool{}
	seen := map[string]bool{}
	// The loggers that run gives the model gateway proxy (withProxyLogger).
	var proxyLoggers []string
	for _, decl := range file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || (fn.Name.Name != "run" && fn.Name.Name != "configFromEnv") {
			continue
		}
		seen[fn.Name.Name] = true
		ast.Inspect(fn, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			if name, ok := call.Fun.(*ast.Ident); ok && name.Name == "withProxyLogger" && fn.Name.Name == "run" {
				logger := "an argument that is no name"
				if len(call.Args) == 2 {
					if arg, ok := call.Args[1].(*ast.Ident); ok {
						logger = arg.Name
					}
				}
				proxyLoggers = append(proxyLoggers, logger)
			}
			sel, ok := call.Fun.(*ast.SelectorExpr)
			if !ok || !slices.Contains([]string{"Debug", "Info", "Warn", "Error", "Log"}, sel.Sel.Name) {
				return true
			}
			if recv, ok := sel.X.(*ast.Ident); !ok || recv.Name != "log" {
				return true
			}
			msg := "a message that is no string literal"
			if len(call.Args) > 0 {
				if lit, ok := call.Args[0].(*ast.BasicLit); ok && lit.Kind == token.STRING {
					msg, _ = strconv.Unquote(lit.Value)
				}
			}
			got[fn.Name.Name+": "+msg] = true
			return true
		})
	}
	if !seen["run"] || !seen["configFromEnv"] {
		t.Fatalf("main.go has the functions %v, want run and configFromEnv", seen)
	}
	if lines := slices.Sorted(maps.Keys(got)); !slices.Equal(lines, want) {
		t.Errorf("the lines of run and configFromEnv on the pod's logger:\n got %q\nwant %q", lines, want)
	}
	// The model gateway proxy lives as long as the pod, so run gives it the
	// pod's logger and not the start logger: with the start logger, a model
	// call that starts while no task runs, the proxy's stop line and the
	// lines of its HTTP server would carry the id that the pod started with.
	if !slices.Equal(proxyLoggers, []string{"log"}) {
		t.Errorf("run gives the model gateway proxy the loggers %q, want one, the pod's (log)", proxyLoggers)
	}
}

// The gateway proxy lives as long as the pod, and it gets the pod's logger
// in each kind of pod: a model call writes on the logger of the task that
// runs when it starts (workeradapter.GatewayProxy.BeginTask), and the
// adapter names that logger for each task through Config.GatewayProxy. So
// with no task begun the line of a model call has no task key, also in a pod
// that started with a task, and the line of a call under a task has the key
// of that task. The start line of main about the proxy carries the id that
// the pod started with.
func TestTheGatewayProxyGetsThePodsLoggerAndTheConfigGetsTheProxy(t *testing.T) {
	const (
		task      = "task-proxy-keys"
		modelCall = "gateway proxy: model call"
		startLine = "the harness's model calls go through the loopback gateway proxy"
	)
	up := httptest.NewServer(&recordingGateway{})
	t.Cleanup(up.Close)
	getenv := func(k string) string {
		if k == modelBaseURLEnv {
			return up.URL
		}
		return ""
	}
	var logged lockedLog
	pod := slog.New(slog.NewJSONHandler(&logged, nil))
	start := startLogger(pod, task)
	cfg := workeradapter.Config{Driver: workeradapter.NewCoreAgentDriver(coreagentwire.Policy{}, nil)}
	// As run does: the proxy's logger is the pod's, and the start line is on
	// the start logger.
	closer, err := applyHarnessGateway(&cfg, getenv, withProxyLogger(workeradapter.StartGatewayProxy, pod), start)
	if err != nil {
		t.Fatal(err)
	}
	proxy, ok := closer.(*workeradapter.GatewayProxy)
	if !ok {
		t.Fatalf("the closer is %T, want the proxy", closer)
	}
	t.Cleanup(func() { _ = proxy.Close() })
	if cfg.GatewayProxy != proxy {
		t.Fatalf("the Config has the proxy %p, want the one that was started, %p", cfg.GatewayProxy, proxy)
	}
	if got := envValue(cfg.HarnessEnv, coreAgentGatewayURLEnv); got != proxy.URL {
		t.Fatalf("%s=%q, want the proxy's URL %q", coreAgentGatewayURLEnv, got, proxy.URL)
	}
	// callAndWait makes one model call and waits for its line, the nth of
	// the log: the proxy writes it when its handler returns, after the
	// client has read the end.
	callAndWait := func(n int) map[string]any {
		t.Helper()
		resp, err := http.Post(proxy.URL+"/v1beta/models/gemini-default:streamGenerateContent?alt=sse", "application/json", strings.NewReader(`{"contents":[]}`))
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("the model call through the proxy: status %d, want 200", resp.StatusCode)
		}
		deadline := time.Now().Add(startLineBackstop)
		for len(linesOf(t, logged.String(), modelCall)) < n {
			if time.Now().After(deadline) {
				t.Fatalf("no line %d with %q:\n%s", n, modelCall, logged.String())
			}
			time.Sleep(20 * time.Millisecond)
		}
		calls := linesOf(t, logged.String(), modelCall)
		if len(calls) != n {
			t.Fatalf("%d lines %q, want %d:\n%s", len(calls), modelCall, n, logged.String())
		}
		return calls[n-1]
	}
	if line := callAndWait(1); line[lib.LogKeyTask] != nil {
		t.Errorf("the model call line with no task begun has the task %v: %v", line[lib.LogKeyTask], line)
	}
	// Under a task the line has the key of that task: the call writes on the
	// task's logger, not on the proxy's own.
	end := cfg.GatewayProxy.BeginTask(pod.With(lib.LogKeyTask, task))
	line := callAndWait(2)
	end()
	if line[lib.LogKeyTask] != task {
		t.Errorf("the model call line under a task has the task %v, want %s: %v", line[lib.LogKeyTask], task, line)
	}
	starts := linesOf(t, logged.String(), startLine)
	if len(starts) != 1 || starts[0][lib.LogKeyTask] != task {
		t.Errorf("the lines %q are %v, want one with the task %s", startLine, starts, task)
	}
}

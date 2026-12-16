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
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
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
// on the pod's logger are a closed list, by function and message: a new line
// of run or of configFromEnv on log fails this test.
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
}

// The gateway proxy lives as long as the pod. In a pod that takes one task
// and no second one, its line for a model call carries the id of the task
// that the pod started with. In a pod with session reuse the line has no
// task key: the proxy holds no id of the running task. In both, the start
// line of main about the proxy carries the id.
func TestTheGatewayProxysLinesCarryTheTaskOnlyInAPodOfOneTask(t *testing.T) {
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
	for _, tc := range []struct {
		name  string
		reuse bool
	}{{"a pod of one task", false}, {"a pod with session reuse", true}} {
		t.Run(tc.name, func(t *testing.T) {
			var logged lockedLog
			pod := slog.New(slog.NewJSONHandler(&logged, nil))
			start := startLogger(pod, task)
			env, closer, err := startHarnessGateway(persona.CoreAgent, nil, getenv,
				withProxyLogger(workeradapter.StartGatewayProxy, proxyLogger(pod, start, tc.reuse)), start)
			if err != nil {
				t.Fatal(err)
			}
			proxy := closer.(*workeradapter.GatewayProxy)
			t.Cleanup(func() { _ = proxy.Close() })
			if got := envValue(env, coreAgentGatewayURLEnv); got != proxy.URL {
				t.Fatalf("%s=%q, want the proxy's URL %q", coreAgentGatewayURLEnv, got, proxy.URL)
			}
			resp, err := http.Post(proxy.URL+"/v1beta/models/gemini-default:streamGenerateContent?alt=sse", "application/json", strings.NewReader(`{"contents":[]}`))
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("the model call through the proxy: status %d, want 200", resp.StatusCode)
			}
			// The proxy writes the call's line when its handler returns,
			// after the client has read the end.
			deadline := time.Now().Add(startLineBackstop)
			for len(linesOf(t, logged.String(), modelCall)) == 0 {
				if time.Now().After(deadline) {
					t.Fatalf("no line %q:\n%s", modelCall, logged.String())
				}
				time.Sleep(20 * time.Millisecond)
			}
			calls := linesOf(t, logged.String(), modelCall)
			if len(calls) != 1 {
				t.Fatalf("%d lines %q, want 1:\n%s", len(calls), modelCall, logged.String())
			}
			got, has := calls[0][lib.LogKeyTask]
			switch {
			case !tc.reuse && got != task:
				t.Errorf("the model call line has the task %v, want %s: %v", got, task, calls[0])
			case tc.reuse && has:
				t.Errorf("the model call line of a pod with session reuse has the task %v: %v", got, calls[0])
			}
			starts := linesOf(t, logged.String(), startLine)
			if len(starts) != 1 || starts[0][lib.LogKeyTask] != task {
				t.Errorf("the lines %q are %v, want one with the task %s", startLine, starts, task)
			}
		})
	}
}

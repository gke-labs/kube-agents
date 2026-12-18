package workeradapter

import (
	"context"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"log/slog"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// The model gateway proxy lives as long as the pod, on the pod's logger. A
// model call writes its lines on the logger of the task that runs when the
// call starts (GatewayProxy.BeginTask, which execute calls for each task),
// so the lines carry the task keys in each kind of pod
// (docs/designs/profile-pod-telemetry.md, "The task keys").

// The three lines of the proxy for one model call.
const (
	proxyModelCallMsg  = "gateway proxy: model call"
	proxyCallFailedMsg = "gateway proxy: the call to the gateway failed"
	proxyIdleCutMsg    = "gateway proxy: the model's answer sent nothing for too long; breaking the connection"
)

// proxyTestIdle is the idle bound of a proxy whose test waits for the cut.
const proxyTestIdle = 300 * time.Millisecond

// wholeAnswer is a stand-in gateway that sends one whole answer.
var wholeAnswer = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
	_, _ = io.ReadAll(r.Body)
	w.Header().Set("Content-Type", "text/event-stream")
	_, _ = io.WriteString(w, sseChunk+sseFinish)
})

// podProxy is a gateway proxy on the logger pod, in front of gateway, with
// the idle bound idle (0: the default).
func podProxy(t *testing.T, pod *slog.Logger, gateway string, idle time.Duration) *GatewayProxy {
	t.Helper()
	p, err := StartGatewayProxyWith(gateway, pod, GatewayProxyOptions{StreamIdle: idle})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	return p
}

// podProxyFor is podProxy in front of a stand-in gateway that answers with h.
func podProxyFor(t *testing.T, pod *slog.Logger, h http.Handler, idle time.Duration) *GatewayProxy {
	t.Helper()
	up := httptest.NewServer(h)
	t.Cleanup(up.Close)
	return podProxy(t, pod, up.URL, idle)
}

// jsonPodLogger is a pod's logger that writes JSON lines to sink.
func jsonPodLogger(sink *syncBuffer) *slog.Logger {
	return slog.New(slog.NewJSONHandler(sink, &slog.HandlerOptions{Level: slog.LevelDebug}))
}

// taskLoggerOf is the logger of task as the adapter makes it from the pod's:
// the task id, and the correlationId of its envelope.
func taskLoggerOf(pod *slog.Logger, task string) *slog.Logger {
	return withEnvelopeKeys(withTaskKey(pod, task), &lib.Envelope{CorrelationID: "corr-" + task})
}

// modelPath is the path of a generation call for model. Each call of a test
// names its own model, so its lines are found by their path.
func modelPath(model string) string {
	return gatewayProxyPathPrefix + model + ":streamGenerateContent"
}

// modelCall makes one generation call for model through the proxy and reads
// the answer to its end. The error is the read's: a call that the proxy cut
// gives one.
func modelCall(proxy *GatewayProxy, model string) error {
	resp, err := http.Post(proxy.URL+modelPath(model), "application/json", strings.NewReader("{}"))
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	_, err = io.ReadAll(resp.Body)
	return err
}

// proxyLine waits for the one line with the message msg about the call for
// model, and returns its keys. lineKeys fails the test for a key that the
// line holds two times.
func proxyLine(t *testing.T, sink *syncBuffer, msg, model string) map[string]any {
	t.Helper()
	deadline := time.Now().Add(logBackstop)
	for {
		var found []string
		for _, line := range jsonLogLines(sink.String()) {
			if strings.Contains(line, modelPath(model)) && strings.Contains(line, `"msg":"`+msg+`"`) {
				found = append(found, line)
			}
		}
		switch {
		case len(found) == 1:
			return lineKeys(t, found[0])
		case len(found) > 1:
			t.Fatalf("%d lines %q for the model %s, want 1:\n%s", len(found), msg, model, strings.Join(found, "\n"))
		case time.Now().After(deadline):
			t.Fatalf("no line %q for the model %s:\n%s", msg, model, sink.String())
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// wantTaskKeys fails the test unless line has the task id and the
// correlationId of task.
func wantTaskKeys(t *testing.T, line map[string]any, task string) {
	t.Helper()
	if line[lib.LogKeyTask] != task || line[lib.LogKeyCorrelationID] != "corr-"+task {
		t.Errorf("the line %q has the task %v and the correlationId %v, want %s and corr-%s: %v",
			line["msg"], line[lib.LogKeyTask], line[lib.LogKeyCorrelationID], task, task, line)
	}
}

// wantNoTaskKeys fails the test when line has a key of a task.
func wantNoTaskKeys(t *testing.T, line map[string]any) {
	t.Helper()
	for _, key := range []string{lib.LogKeyTask, lib.LogKeyCorrelationID, lib.LogKeyTrigger, lib.LogKeyTriggerOrigin} {
		if _, has := line[key]; has {
			t.Errorf("the line %q of no task has the key %s: %v", line["msg"], key, line)
		}
	}
}

// Each line of a model call carries the keys of the task that runs: the
// line of the call, the line of a call that failed (also of a token count
// call), the line of an answer that sent nothing for too long, and the line
// that the HTTP library writes for a read of the answer that failed.
func TestTheLinesOfAModelCallCarryTheKeysOfTheTaskThatRuns(t *testing.T) {
	const task = "task-proxy-lines"
	t.Run("the call", func(t *testing.T) {
		var sink syncBuffer
		pod := jsonPodLogger(&sink)
		proxy := podProxyFor(t, pod, wholeAnswer, 0)
		defer proxy.BeginTask(taskLoggerOf(pod, task))()
		if err := modelCall(proxy, "m-call"); err != nil {
			t.Fatal(err)
		}
		wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-call"), task)
	})
	t.Run("a call that failed", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		dead := "http://" + ln.Addr().String()
		_ = ln.Close()
		var sink syncBuffer
		pod := jsonPodLogger(&sink)
		proxy := podProxy(t, pod, dead, 0)
		defer proxy.BeginTask(taskLoggerOf(pod, task))()
		if err := modelCall(proxy, "m-failed"); err != nil {
			t.Fatal(err)
		}
		wantTaskKeys(t, proxyLine(t, &sink, proxyCallFailedMsg, "m-failed"), task)
		wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-failed"), task)
	})
	t.Run("an answer that sent nothing for too long", func(t *testing.T) {
		var sink syncBuffer
		pod := jsonPodLogger(&sink)
		proxy := podProxyFor(t, pod, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, sseChunk)
			w.(http.Flusher).Flush()
			<-r.Context().Done()
		}), proxyTestIdle)
		defer proxy.BeginTask(taskLoggerOf(pod, task))()
		if err := modelCall(proxy, "m-idle"); err == nil {
			t.Fatal("the stalled answer read to a clean end; want the connection broken")
		}
		wantTaskKeys(t, proxyLine(t, &sink, proxyIdleCutMsg, "m-idle"), task)
		wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-idle"), task)
	})
	// A token count call writes no timing line, and it takes the call's
	// logger in the same way: the line of its failure has the keys.
	t.Run("a token count call that failed", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		dead := "http://" + ln.Addr().String()
		_ = ln.Close()
		var sink syncBuffer
		pod := jsonPodLogger(&sink)
		proxy := podProxy(t, pod, dead, 0)
		defer proxy.BeginTask(taskLoggerOf(pod, task))()
		countPath := gatewayProxyPathPrefix + "m-count:countTokens"
		resp, err := http.Post(proxy.URL+countPath, "application/json", strings.NewReader("{}"))
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		line := proxyLibraryLine(t, &sink, `"msg":"`+proxyCallFailedMsg+`"`)
		if line["path"] != countPath {
			t.Fatalf("the line of the failed call has the path %v, want %s", line["path"], countPath)
		}
		wantTaskKeys(t, line, task)
	})
	// The HTTP library writes a line of its own when the read of an answer
	// fails, here an answer that ends with no finish. Its error log is the
	// call's, so the line has the keys too.
	t.Run("the library's line of a read that failed", func(t *testing.T) {
		var sink syncBuffer
		pod := jsonPodLogger(&sink)
		proxy := podProxyFor(t, pod, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, sseChunk)
		}), 0)
		defer proxy.BeginTask(taskLoggerOf(pod, task))()
		if err := modelCall(proxy, "m-cut"); err == nil {
			t.Fatal("the answer with no finish read to a clean end; want the connection broken")
		}
		wantTaskKeys(t, proxyLibraryLine(t, &sink, proxyLibraryReadErrorMark), task)
		wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-cut"), task)
	})
}

// proxyLibraryReadErrorMark is in the line that the HTTP library's reverse
// proxy writes when the read of an answer fails.
const proxyLibraryReadErrorMark = "ReverseProxy read error during body copy"

// proxyLibraryLine waits for the one line of the log that holds mark, and
// returns its keys.
func proxyLibraryLine(t *testing.T, sink *syncBuffer, mark string) map[string]any {
	t.Helper()
	deadline := time.Now().Add(logBackstop)
	for {
		var found []string
		for _, line := range jsonLogLines(sink.String()) {
			if strings.Contains(line, mark) {
				found = append(found, line)
			}
		}
		switch {
		case len(found) == 1:
			return lineKeys(t, found[0])
		case len(found) > 1:
			t.Fatalf("%d lines with %q, want 1:\n%s", len(found), mark, strings.Join(found, "\n"))
		case time.Now().After(deadline):
			t.Fatalf("no line with %q:\n%s", mark, sink.String())
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// A model call keeps the logger of the task that ran when it started. A call
// that starts in one task and ends in the next one, by the end of its answer
// or by the idle bound, carries the keys of the first task on each line.
func TestAModelCallKeepsTheLoggerOfTheTaskThatRanWhenItStarted(t *testing.T) {
	const first, second = "task-proxy-a", "task-proxy-b"
	for _, tc := range []struct {
		name string
		idle time.Duration
		cut  bool
	}{
		{"the answer ends in the next task", 0, false},
		{"the idle bound cuts it in the next task", proxyTestIdle, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			arrived, release := make(chan struct{}), make(chan struct{})
			var once sync.Once
			t.Cleanup(func() { once.Do(func() { close(release) }) })
			var sink syncBuffer
			pod := jsonPodLogger(&sink)
			proxy := podProxyFor(t, pod, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, sseChunk)
				w.(http.Flusher).Flush()
				close(arrived)
				select {
				case <-release:
					_, _ = io.WriteString(w, sseFinish)
				case <-r.Context().Done():
				}
			}), tc.idle)
			endFirst := proxy.BeginTask(taskLoggerOf(pod, first))
			read := make(chan error, 1)
			go func() { read <- modelCall(proxy, "m-across") }()
			select {
			case <-arrived:
			case <-time.After(logBackstop):
				t.Fatal("the call did not reach the gateway")
			}
			// The first task ends and the second begins while the call is open.
			endFirst()
			defer proxy.BeginTask(taskLoggerOf(pod, second))()
			if !tc.cut {
				once.Do(func() { close(release) })
			}
			select {
			case err := <-read:
				if tc.cut == (err == nil) {
					t.Fatalf("the read of the answer ended with %v; cut by the idle bound: %v", err, tc.cut)
				}
			case <-time.After(logBackstop):
				t.Fatal("the call did not end")
			}
			if tc.cut {
				wantTaskKeys(t, proxyLine(t, &sink, proxyIdleCutMsg, "m-across"), first)
			}
			wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-across"), first)
		})
	}
}

// A model call that starts while no task runs has no key of a task: before
// the first task, and after the end of a task.
func TestAModelCallWithNoTaskHasNoTaskKey(t *testing.T) {
	var sink syncBuffer
	pod := jsonPodLogger(&sink)
	proxy := podProxyFor(t, pod, wholeAnswer, 0)
	if err := modelCall(proxy, "m-before"); err != nil {
		t.Fatal(err)
	}
	wantNoTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-before"))
	proxy.BeginTask(taskLoggerOf(pod, "task-proxy-ended"))()
	if err := modelCall(proxy, "m-after"); err != nil {
		t.Fatal(err)
	}
	wantNoTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-after"))
}

// The end of a task clears only its own logger: when the end of one task
// comes after the start of the next one, the calls keep the logger of the
// next one. A proxy that is nil (a harness with none) and a nil logger do
// nothing.
func TestTheLateEndOfATaskLeavesTheLoggerOfTheNextTask(t *testing.T) {
	const first, second = "task-proxy-late", "task-proxy-next"
	var sink syncBuffer
	pod := jsonPodLogger(&sink)
	proxy := podProxyFor(t, pod, wholeAnswer, 0)
	endFirst := proxy.BeginTask(taskLoggerOf(pod, first))
	endSecond := proxy.BeginTask(taskLoggerOf(pod, second))
	endFirst()
	// No logger and no proxy: the logger of the second task stays. A proxy
	// that was made with no start takes a task and does not fail.
	proxy.BeginTask(nil)()
	var none *GatewayProxy
	none.BeginTask(taskLoggerOf(pod, first))()
	(&GatewayProxy{}).BeginTask(taskLoggerOf(pod, first))()
	if err := modelCall(proxy, "m-next"); err != nil {
		t.Fatal(err)
	}
	wantTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-next"), second)
	endSecond()
	endFirst()
	if err := modelCall(proxy, "m-none"); err != nil {
		t.Fatal(err)
	}
	wantNoTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-none"))
}

// Model calls and task changes at the same time (run with -race): each call
// writes one line, and the line has the keys of one task, both from the same
// task, or no key of a task.
func TestModelCallsAndTaskChangesInParallel(t *testing.T) {
	const callers, callsEach = 4, 10
	var sink syncBuffer
	pod := jsonPodLogger(&sink)
	proxy := podProxyFor(t, pod, wholeAnswer, 0)
	stop := make(chan struct{})
	changed := make(chan struct{})
	go func() {
		defer close(changed)
		for n := 0; ; n++ {
			select {
			case <-stop:
				return
			default:
			}
			end := proxy.BeginTask(taskLoggerOf(pod, fmt.Sprintf("task-proxy-%d", n%3)))
			time.Sleep(time.Millisecond)
			end()
		}
	}()
	var wg sync.WaitGroup
	for c := range callers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for n := range callsEach {
				if err := modelCall(proxy, fmt.Sprintf("m-%d-%d", c, n)); err != nil {
					t.Errorf("call %d of caller %d: %v", n, c, err)
				}
			}
		}()
	}
	wg.Wait()
	close(stop)
	<-changed
	for c := range callers {
		for n := range callsEach {
			line := proxyLine(t, &sink, proxyModelCallMsg, fmt.Sprintf("m-%d-%d", c, n))
			if task, has := line[lib.LogKeyTask].(string); has {
				wantTaskKeys(t, line, task)
			} else {
				wantNoTaskKeys(t, line)
			}
		}
	}
}

// The proxy writes on two loggers: its own, which is the pod's, and the
// logger of a model call (callLogger, callLog). The lines on its own logger
// are a closed list: the stop line, and the lines of the HTTP server, which
// has one error log for each connection and no call of a task in hand. They
// carry no key of a task, also in a pod of one task. The lines on a call's
// logger are the three lines of a model call, and the lines of the HTTP
// library's reverse proxy, whose error log is made for each call. A new
// line of the proxy for a model call belongs on the call's logger; a line
// that cannot be there is added here with its reason.
func TestTheLinesOfTheProxyOnThePodsLoggerAreAClosedList(t *testing.T) {
	// The sinks of the HTTP library, by the logger that they write on: the
	// error log of the server on the proxy's own, and the error log of the
	// reverse proxy on the logger of a call.
	wantSinks := map[string]int{"log": 1, "callLog": 1}
	wantPod := []string{"gateway proxy stopped"}
	wantCall := []string{proxyModelCallMsg, proxyCallFailedMsg, proxyIdleCutMsg}
	slices.Sort(wantCall)
	var pod, call []string
	sinks := map[string]int{}
	for _, name := range []string{"gatewayproxy.go", "gatewayproxy_idle.go", "gatewayproxy_answercheck.go"} {
		fset := token.NewFileSet()
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(file, func(n ast.Node) bool {
			c, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			sel, ok := c.Fun.(*ast.SelectorExpr)
			if !ok {
				return true
			}
			if pkg, ok := sel.X.(*ast.Ident); ok && pkg.Name == "slog" && sel.Sel.Name == "NewLogLogger" {
				// The logger of `slog.NewLogLogger(<logger>.Handler(), ...)`.
				logger := "a logger that this test does not know"
				if len(c.Args) > 0 {
					if handler, ok := c.Args[0].(*ast.CallExpr); ok {
						if method, ok := handler.Fun.(*ast.SelectorExpr); ok && method.Sel.Name == "Handler" {
							if recv, ok := method.X.(*ast.Ident); ok {
								logger = recv.Name
							}
						}
					}
				}
				sinks[logger]++
				return true
			}
			// A log call has a message; `err.Error()` has no argument, and
			// `http.Error` writes an answer.
			if !slices.Contains([]string{"Debug", "Info", "Warn", "Error", "Log"}, sel.Sel.Name) || len(c.Args) == 0 {
				return true
			}
			if pkg, ok := sel.X.(*ast.Ident); ok && pkg.Name == "http" {
				return true
			}
			msg := "a message that is no string literal"
			if lit, ok := c.Args[0].(*ast.BasicLit); ok && lit.Kind == token.STRING {
				msg, _ = strconv.Unquote(lit.Value)
			}
			switch recv := sel.X.(type) {
			case *ast.Ident:
				switch recv.Name {
				case "log":
					pod = append(pod, msg)
					return true
				case "callLog":
					call = append(call, msg)
					return true
				}
			case *ast.CallExpr:
				if fn, ok := recv.Fun.(*ast.Ident); ok && fn.Name == "callLogger" {
					call = append(call, msg)
					return true
				}
			}
			t.Errorf("%s: the line %q is on a logger that this test does not know", fset.Position(c.Pos()), msg)
			return true
		})
	}
	slices.Sort(pod)
	slices.Sort(call)
	if !slices.Equal(pod, wantPod) {
		t.Errorf("the lines of the proxy on its own logger:\n got %q\nwant %q", pod, wantPod)
	}
	if !slices.Equal(call, wantCall) {
		t.Errorf("the lines of the proxy on the logger of a model call:\n got %q\nwant %q", call, wantCall)
	}
	if !maps.Equal(sinks, wantSinks) {
		t.Errorf("the sinks of the HTTP library by their logger: got %v, want %v", sinks, wantSinks)
	}
}

// holdingStub is recordingStub for a harness run that waits in the middle:
// run n makes the file started.n in dir, and goes on when the file release.n
// is there. The wait has an end of its own, about a minute.
func holdingStub(t *testing.T, dir string) []string {
	t.Helper()
	return recordingStub(t, dir, `
: > "$dir/started.$n"
i=0; while [ ! -e "$dir/release.$n" ] && [ "$i" -lt 1200 ]; do sleep 0.05; i=$((i+1)); done
`)
}

// callInRun makes one model call while harness run n of dir waits
// (holdingStub), so while the task of that run is in execute. It returns the
// keys of the call's line and lets the run go on.
func callInRun(t *testing.T, dir string, n int, proxy *GatewayProxy, sink *syncBuffer, model string) map[string]any {
	t.Helper()
	started := filepath.Join(dir, fmt.Sprintf("started.%d", n))
	for deadline := time.Now().Add(waitDeadline); ; time.Sleep(20 * time.Millisecond) {
		if _, err := os.Stat(started); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("harness run %d did not start:\n%s", n, sink.String())
		}
	}
	if err := modelCall(proxy, model); err != nil {
		t.Fatal(err)
	}
	line := proxyLine(t, sink, proxyModelCallMsg, model)
	if err := os.WriteFile(filepath.Join(dir, fmt.Sprintf("release.%d", n)), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	return line
}

// callWithNoTask makes model calls until the line of one has no key of a
// task, and fails the test when none has: after the end of a task, the
// proxy's logger for a new call is the pod's again. The first call can still
// start inside the task: the state of a task is on the bus before execute
// returns.
func callWithNoTask(t *testing.T, proxy *GatewayProxy, sink *syncBuffer, model string) {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for n := 0; ; n++ {
		name := fmt.Sprintf("%s-%d", model, n)
		if err := modelCall(proxy, name); err != nil {
			t.Fatal(err)
		}
		line := proxyLine(t, sink, proxyModelCallMsg, name)
		if _, has := line[lib.LogKeyTask]; !has {
			wantNoTaskKeys(t, line)
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("a model call after the end of the task still has the task %v", line[lib.LogKeyTask])
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// In a pod that the gateway starts for one task, a model call of the task
// carries the task id and the correlationId of its envelope, each one time:
// the call writes on the task's logger.
func TestAModelCallOfAOneTaskPodCarriesItsTaskKeys(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, task = "chat-otter-pr0x", "task-proxy-one"
	dir := t.TempDir()
	var sink syncBuffer
	cfg := adapterConfig(url, task, session, holdingStub(t, dir))
	cfg.Logger = jsonPodLogger(&sink)
	cfg.GatewayProxy = podProxyFor(t, cfg.Logger, wholeAnswer, 0)
	submit(t, c, session, task, "do it")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	wantTaskKeys(t, callInRun(t, dir, 1, cfg.GatewayProxy, &sink, "m-one"), task)
	waitState(t, c, session, task, lib.StateCompleted)
	waitOutcome(t, done, logBackstop)
}

// In a session pod with reuse, a model call of each task carries the keys of
// that task and no key of the task before it, and a call between two tasks
// has no key of a task.
func TestAModelCallOfEachTaskOfASessionPodCarriesItsTaskKeys(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-pr0y"
	first, second := "task-proxy-s1", "task-proxy-s2"
	dir := t.TempDir()
	var sink syncBuffer
	cfg := reuseConfig(url, first, session, holdingStub(t, dir))
	cfg.Logger = jsonPodLogger(&sink)
	cfg.GatewayProxy = podProxyFor(t, cfg.Logger, wholeAnswer, 0)
	submit(t, c, session, first, "first")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	wantTaskKeys(t, callInRun(t, dir, 1, cfg.GatewayProxy, &sink, "m-s1"), first)
	waitState(t, c, session, first, lib.StateCompleted)
	callWithNoTask(t, cfg.GatewayProxy, &sink, "m-between")
	submit(t, c, session, second, "second")
	wantTaskKeys(t, callInRun(t, dir, 2, cfg.GatewayProxy, &sink, "m-s2"), second)
	waitState(t, c, session, second, lib.StateCompleted)
	cancel()
	waitOutcome(t, done, logBackstop)
}

// In a warm pod, a model call before the claim has no key of a task, and a
// model call of the first task carries the keys of that task.
func TestAModelCallOfAWarmPodsTaskCarriesItsTaskKeys(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, task = "chat-otter-pr0w", "task-proxy-warm"
	dir := t.TempDir()
	ready := freeLoopbackAddr(t)
	var sink syncBuffer
	cfg := warmConfig(url, session, holdingStub(t, dir), ready)
	cfg.Logger = jsonPodLogger(&sink)
	cfg.GatewayProxy = podProxyFor(t, cfg.Logger, wholeAnswer, 0)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitWarmReady(t, ready)
	if err := modelCall(cfg.GatewayProxy, "m-unclaimed"); err != nil {
		t.Fatal(err)
	}
	wantNoTaskKeys(t, proxyLine(t, &sink, proxyModelCallMsg, "m-unclaimed"))
	submit(t, c, session, task, "first")
	wantTaskKeys(t, callInRun(t, dir, 1, cfg.GatewayProxy, &sink, "m-warm"), task)
	waitState(t, c, session, task, lib.StateCompleted)
	cancel()
	waitOutcome(t, done, logBackstop)
}

// In a profile worker, a model call of a task carries the task id, the
// correlationId, the profile and the tier, each one time, and a call after
// the task has no key of a task.
func TestAModelCallOfAProfileTaskCarriesItsTaskKeys(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	const task = "task-proxy-profile"
	dir := t.TempDir()
	started, release := filepath.Join(dir, "started"), filepath.Join(dir, "release")
	// The harness waits in the middle of its run, as holdingStub does.
	harness := stub(t, fmt.Sprintf(`read first || exit 1
echo '{"type":"init","session":"s-proxy","model":"m"}'
: > %q
i=0; while [ ! -e %q ] && [ "$i" -lt 1200 ]; do sleep 0.05; i=$((i+1)); done
echo '{"type":"result","text":"done"}'
`, started, release))
	cfg := profileWorkerConfig(t, url, harness)
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
	var sink syncBuffer
	cfg.Logger = jsonPodLogger(&sink)
	cfg.GatewayProxy = podProxyFor(t, cfg.Logger, wholeAnswer, 0)
	ln, addr := readyListener(t)
	ctx, cancel := context.WithCancel(context.Background())
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		_ = RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
			Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
			PersonaDir: fleetAuditPersona, Harness: persona.CoreAgent, Workdir: "/scratch",
		})
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-ended:
		case <-time.After(logBackstop):
			t.Error("the profile worker did not end")
		}
	})
	waitReady(t, addr)

	// The worker's accept window: far above the time to the confirm.
	const acceptSeconds = 30
	d.offer(task, profileSubmission(t, task, "do the thing", nil), acceptSeconds)
	d.nextAccept(logBackstop)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	for deadline := time.Now().Add(waitDeadline); ; time.Sleep(20 * time.Millisecond) {
		if _, err := os.Stat(started); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the harness of the task did not start:\n%s", sink.String())
		}
	}
	if err := modelCall(cfg.GatewayProxy, "m-profile"); err != nil {
		t.Fatal(err)
	}
	line := proxyLine(t, &sink, proxyModelCallMsg, "m-profile")
	wantTaskKeys(t, line, task)
	if line[lib.LogKeyProfile] != pwProfile || line[lib.LogKeyTier] != pwTier {
		t.Errorf("the model call line has the profile %v and the tier %v, want %s and %s: %v",
			line[lib.LogKeyProfile], line[lib.LogKeyTier], pwProfile, pwTier, line)
	}
	if err := os.WriteFile(release, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, final := drainLeases(d, task, logBackstop); !final {
		t.Fatal("no final renewal")
	}
	callWithNoTask(t, cfg.GatewayProxy, &sink, "m-after-profile")
}

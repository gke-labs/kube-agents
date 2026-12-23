package hermesbridge

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	lib "github.com/gke-labs/kube-agents/a2a/lib"
)

const testAPIKey = "loopback-key"

// apiCall is what the stub API server saw of one request.
type apiCall struct {
	auth, sessionKey, sessionID, idempotency string
	relay                                    string
	prompt                                   string
}

// apiStub is a Hermes API server standing in for the pod's: it records each
// request and answers with handle, or with a chat completion naming the
// prompt when handle is nil.
type apiStub struct {
	mu     sync.Mutex
	calls  []apiCall
	srv    *httptest.Server
	handle func(w http.ResponseWriter, r *http.Request, c apiCall)
	// stops is every turn-stop request's path (turnstop.go), answered by
	// stop, or 404 as an image without the route answers when stop is nil.
	// Neither is a turn, so neither reaches calls or handle.
	stops []string
	stop  func(w http.ResponseWriter, r *http.Request)
}

func newAPIStub(t *testing.T, handle func(w http.ResponseWriter, r *http.Request, c apiCall)) *apiStub {
	t.Helper()
	s := &apiStub{handle: handle}
	s.srv = httptest.NewServer(http.HandlerFunc(s.serve))
	t.Cleanup(s.srv.Close)
	return s
}

// serve records the call and answers it with handle, or with an echo.
func (s *apiStub) serve(w http.ResponseWriter, r *http.Request) {
	if !strings.HasSuffix(r.URL.Path, apiChatCompletionsSuffix) {
		s.mu.Lock()
		s.stops = append(s.stops, r.URL.Path)
		stop := s.stop
		s.mu.Unlock()
		if stop == nil {
			http.NotFound(w, r)
			return
		}
		stop(w, r)
		return
	}
	var req apiChatRequest
	_ = json.NewDecoder(r.Body).Decode(&req)
	c := apiCall{
		auth:        r.Header.Get("Authorization"),
		sessionKey:  r.Header.Get(apiSessionKeyHeader),
		sessionID:   r.Header.Get(apiSessionIDHeader),
		idempotency: r.Header.Get(apiIdempotencyHeader),
		relay:       r.Header.Get(apiRelayHeader),
	}
	if len(req.Messages) > 0 {
		c.prompt = req.Messages[len(req.Messages)-1].Content
	}
	s.mu.Lock()
	s.calls = append(s.calls, c)
	s.mu.Unlock()
	if s.handle != nil {
		s.handle(w, r, c)
		return
	}
	writeCompletion(w, c.sessionID, "answer to "+c.prompt)
}

func (s *apiStub) stopsSeen() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.stops...)
}

func (s *apiStub) seen() []apiCall {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]apiCall(nil), s.calls...)
}

func writeCompletion(w http.ResponseWriter, sessionID, text string) {
	w.Header().Set(apiSessionIDHeader, sessionID)
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"choices": []any{map[string]any{"message": map[string]any{"role": "assistant", "content": text}, "finish_reason": "stop"}},
	})
}

// startAPIBridge runs a bridge on the API executor against stub, with the
// test's door, on a port the kernel picked, standing in for the address the
// pod-wide hook posts to.
func startAPIBridge(t *testing.T, url string, stub *apiStub, mutate func(*Config)) *Bridge {
	t.Helper()
	return startAPIBridgeReaching(t, url, stub, mutate, func(net.Addr) bool { return true })
}

// absentAPIURL is the chat-completions URL of a server that is not there: a
// held address, so nothing else can answer at it while the test runs.
func absentAPIURL(t *testing.T) string {
	t.Helper()
	return "http://" + freeLoopbackAddr(t) + "/v1/chat/completions"
}

// startAPIBridgeReaching is startAPIBridge with the hook-reach check given.
// It is set before the bridge starts and restored at cleanup, because the
// bridge's goroutines read it.
func startAPIBridgeReaching(t *testing.T, url string, stub *apiStub, mutate func(*Config), reaches func(net.Addr) bool) *Bridge {
	t.Helper()
	b, _ := startAPIBridgeHooked(t, url, stub, mutate, nil, reaches)
	return b
}

// startAPIBridgeHooked is startAPIBridgeReaching with the bridge's test
// hooks set before it runs (hook, may be nil), and its stop returned.
func startAPIBridgeHooked(t *testing.T, url string, stub *apiStub, mutate func(*Config), hook func(*Bridge),
	reaches func(net.Addr) bool) (*Bridge, context.CancelFunc) {
	t.Helper()
	cfg := Config{
		NATSURL:      url,
		Executor:     ExecutorAPI,
		APIURL:       stub.srv.URL + "/v1/chat/completions",
		APIKey:       testAPIKey,
		TaskDeadline: 20 * time.Second,
		KillGrace:    500 * time.Millisecond,
		// Armed, as startBridgeCap's are: the scope mintFor writes.
		Scope: capability.NamespaceScope(""),
	}
	if mutate != nil {
		mutate(&cfg)
	}
	prev := activityHookReaches
	activityHookReaches = reaches
	t.Cleanup(func() { activityHookReaches = prev })
	return startBridgeConfig(t, cfg, hook)
}

// submitIn is submit with the caller's contextId, so two tasks can share a
// conversation.
func submitIn(t *testing.T, c *lib.Client, taskID, contextID, prompt string) *lib.Envelope {
	t.Helper()
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, contextID, "corr-"+taskID,
		messagePayload(t, taskID, contextID, prompt), lib.WithTo(lib.Party{Session: "platform"}),
		lib.WithAuthority(authorityFor(t, mintFor(t, c, taskID, "platform"))))
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), env); err != nil {
		t.Fatalf("submission publish: %v", err)
	}
	return env
}

// The point of the executor: two tasks in one conversation are two turns in
// one Hermes session, named by the contextId; another conversation gets
// another session. Each request carries the key and the task id as its
// replay guard, and the answer is the completion's text.
func TestAPI_AConversationIsOneSession(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, nil)
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)

	submitIn(t, c, "task-one", "ctx-shared", "pick a fruit")
	first := waitTerminal(t, c, "task-one")
	submitIn(t, c, "task-two", "ctx-shared", "which fruit did you pick")
	second := waitTerminal(t, c, "task-two")
	submitIn(t, c, "task-other", "ctx-elsewhere", "hello")
	waitTerminal(t, c, "task-other")

	for _, task := range []*lib.Task{first, second} {
		if task.State != lib.StateCompleted {
			t.Fatalf("%s state = %s, want completed", task.ID, task.State)
		}
	}
	if got := second.Artifact(lib.ArtifactResult).Parts[0].Text; got != "answer to which fruit did you pick" {
		t.Fatalf("result = %q, want the completion's text", got)
	}
	calls := stub.seen()
	if len(calls) != 3 {
		t.Fatalf("requests = %d, want 3", len(calls))
	}
	for i, want := range []struct{ session, task string }{
		{"a2a-ctx-shared", "task-one"}, {"a2a-ctx-shared", "task-two"}, {"a2a-ctx-elsewhere", "task-other"},
	} {
		got := calls[i]
		if got.sessionID != want.session || got.sessionKey != want.session {
			t.Errorf("request %d session headers = (%q, %q), want %q for both", i, got.sessionID, got.sessionKey, want.session)
		}
		if got.idempotency != want.task {
			t.Errorf("request %d Idempotency-Key = %q, want the task id %q", i, got.idempotency, want.task)
		}
		if got.auth != "Bearer "+testAPIKey {
			t.Errorf("request %d Authorization = %q", i, got.auth)
		}
		if got.relay != apiRelayValue {
			t.Errorf("request %d %s = %q, want %q: the agent counts an unmarked turn as a person's", i, apiRelayHeader, got.relay, apiRelayValue)
		}
	}
}

// Two tasks in one conversation in flight at once take turns: the second
// request reaches the server only after the first has answered, while a
// task in another conversation is not held behind them.
func TestAPI_TurnsInOneSessionAreSerialized(t *testing.T) {
	_, url := startServer(t)
	release := make(chan struct{})
	var inShared, maxShared atomic.Int32
	otherDone := make(chan struct{})
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if c.sessionID == "a2a-ctx-other" {
			close(otherDone)
			writeCompletion(w, c.sessionID, "other")
			return
		}
		n := inShared.Add(1)
		for {
			m := maxShared.Load()
			if n <= m || maxShared.CompareAndSwap(m, n) {
				break
			}
		}
		select {
		case <-release:
		case <-r.Context().Done():
		}
		inShared.Add(-1)
		writeCompletion(w, c.sessionID, "shared")
	})
	var releaseOnce sync.Once
	open := func() { releaseOnce.Do(func() { close(release) }) }
	// A failed assertion must not leave handlers parked: the stub's Close
	// waits for them.
	t.Cleanup(open)
	startAPIBridge(t, url, stub, func(cfg *Config) { cfg.Concurrency = 3 })
	c := gatewayClient(t, url)

	submitIn(t, c, "task-a", "ctx-turns", "first")
	submitIn(t, c, "task-b", "ctx-turns", "second")
	waitFor(t, 10*time.Second, "the first turn's request", func() bool { return inShared.Load() >= 1 })
	submitIn(t, c, "task-c", "ctx-other", "elsewhere")
	select {
	case <-otherDone:
	case <-time.After(10 * time.Second):
		t.Fatal("a task in another conversation waited behind the held session")
	}
	if n := len(stub.seen()); n != 2 {
		t.Fatalf("requests while the first turn is held = %d, want 2 (the held turn and the other conversation)", n)
	}
	open()
	for _, id := range []string{"task-a", "task-b", "task-c"} {
		if task := waitTerminal(t, c, id); task.State != lib.StateCompleted {
			t.Fatalf("%s state = %s, want completed", id, task.State)
		}
	}
	if maxShared.Load() != 1 {
		t.Fatalf("turns in flight at once in one session = %d, want 1", maxShared.Load())
	}
}

// A task whose deadline passes while it waits behind its session's previous
// turn says so: no request was sent, which is not the persona running long.
func TestAPI_DeadlineWhileWaitingIsNamed(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		writeCompletion(w, c.sessionID, "unexpected")
	})
	b := startAPIBridge(t, url, stub, func(cfg *Config) { cfg.TaskDeadline = 2 * time.Second })
	// The session's turn is held for longer than the task's deadline, as a
	// sibling's long turn would hold it.
	release := b.turns.acquire(context.Background(), "a2a-ctx-wait")
	if release == nil {
		t.Fatal("could not take the session's turn")
	}
	t.Cleanup(release)
	c := gatewayClient(t, url)
	submitIn(t, c, "task-waiter", "ctx-wait", "second")
	task := waitTerminal(t, c, "task-waiter")
	if task.State != lib.StateFailed {
		t.Fatalf("state = %s, want failed", task.State)
	}
	want := "reason: session-busy - waited 2s for the session's previous turn; no request was sent"
	if reason := terminalReason(t, task); reason != want {
		t.Fatalf("reason = %q, want %q", reason, want)
	}
	if n := len(stub.seen()); n != 0 {
		t.Fatalf("requests = %d, want 0: the waiter never reached the server", n)
	}
	if trail := eventTrail(t, replayEvents(t, url, "task-waiter")); slices.Contains(trail, string(lib.StateWorking)) {
		t.Fatalf("events = %v, want no working: the waiter never started a turn", trail)
	}
}

// A cancel that reaches a task still waiting for its session's turn ends it
// as one cancelled out of the queue: no request was sent, nothing ran.
func TestAPI_CancelWhileWaitingIsBeforeStart(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, nil)
	b := startAPIBridge(t, url, stub, nil)
	release := b.turns.acquire(context.Background(), "a2a-ctx-cwait")
	if release == nil {
		t.Fatal("could not take the session's turn")
	}
	t.Cleanup(release)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-cwait", "ctx-cwait", "second")
	waitFor(t, 10*time.Second, "the task queued on the session", func() bool {
		b.turns.mu.Lock()
		defer b.turns.mu.Unlock()
		slot, ok := b.turns.slots["a2a-ctx-cwait"]
		return ok && slot.refs == 2
	})
	publishCancel(t, c, origin)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCanceled {
		t.Fatalf("state = %s, want canceled", task.State)
	}
	if reason := terminalReason(t, task); reason != canceledBeforeStartReason {
		t.Fatalf("reason = %q, want %q", reason, canceledBeforeStartReason)
	}
	if n := len(stub.seen()); n != 0 {
		t.Fatalf("requests = %d, want 0", n)
	}
	if trail := eventTrail(t, replayEvents(t, url, origin.TaskID)); slices.Contains(trail, string(lib.StateWorking)) {
		t.Fatalf("events = %v, want no working", trail)
	}
}

// A turn the server marks incomplete but not failed (truncated, partial)
// completes with its text, as `hermes chat -Q` exits zero on it.
func TestAPI_PartialTurnCompletes(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
		w.Header().Set("X-Hermes-Completed", "false")
		_, _ = io.WriteString(w, `{"choices":[{"message":{"content":"half an answer"},"finish_reason":"length"}],`+
			`"hermes":{"completed":false,"partial":true,"failed":false,"error":"output truncated","error_code":"output_truncated"}}`)
	})
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	submitIn(t, c, "task-partial", "ctx-partial", "go")
	task := waitTerminal(t, c, "task-partial")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
}

// A cancel ends the request: the server sees its client go away, and the
// task's terminal is canceled.
func TestAPI_CancelEndsTheRequest(t *testing.T) {
	_, url := startServer(t)
	started := make(chan struct{})
	gone := make(chan struct{})
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		close(started)
		<-r.Context().Done()
		close(gone)
	})
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)

	origin := submitIn(t, c, "task-cancel-api", "ctx-cancel", "run forever")
	select {
	case <-started:
	case <-time.After(10 * time.Second):
		t.Fatal("the request never reached the server")
	}
	publishCancel(t, c, origin)
	if task := waitTerminal(t, c, origin.TaskID); task.State != lib.StateCanceled {
		t.Fatalf("state = %s, want canceled", task.State)
	}
	select {
	case <-gone:
	case <-time.After(5 * time.Second):
		t.Fatal("the request outlived the cancel")
	}
}

// A cancel that lands after the server sent its headers, while the body is
// still coming, ends the request too: the body read is the request's.
func TestAPI_CancelAfterTheHeadersEndsTheRequest(t *testing.T) {
	_, url := startServer(t)
	headersSent := make(chan struct{})
	gone := make(chan struct{})
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		close(headersSent)
		<-r.Context().Done()
		close(gone)
	})
	// A deadline far past the wait below, so only the cancel can end it.
	startAPIBridge(t, url, stub, func(cfg *Config) { cfg.TaskDeadline = 5 * time.Minute })
	c := gatewayClient(t, url)

	origin := submitIn(t, c, "task-cancel-body", "ctx-cancel-body", "answer slowly")
	select {
	case <-headersSent:
	case <-time.After(10 * time.Second):
		t.Fatal("the server never sent its headers")
	}
	// Past the header read on the bridge's side, so the cancel lands in the
	// body read.
	time.Sleep(200 * time.Millisecond)
	publishCancel(t, c, origin)
	select {
	case <-gone:
	case <-time.After(5 * time.Second):
		t.Fatal("the request outlived the cancel")
	}
	if task := waitTerminal(t, c, origin.TaskID); task.State != lib.StateCanceled {
		t.Fatalf("state = %s (%s), want canceled", task.State, terminalReason(t, task))
	}
}

// Each way the server can fail names itself in the terminal, with the
// session, so a reader can find the turn in the profile's store.
func TestAPI_FailuresAreNamed(t *testing.T) {
	cases := []struct {
		name   string
		handle func(w http.ResponseWriter, r *http.Request, c apiCall)
		want   string
	}{
		{"turn failed with text", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Completed", "false")
			_, _ = io.WriteString(w, `{"choices":[{"message":{"content":"The provider rate-limited me."},"finish_reason":"error"}],`+
				`"hermes":{"completed":false,"partial":false,"failed":true,"error":"HTTP 429 from provider","error_code":"agent_error"}}`)
		}, "reason: hermes-api-failed - HTTP 200, turn failed; session: a2a-ctx-fail; error: HTTP 429 from provider"},
		{"turn gave up on the provider's rate limit", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Failure-Reason", "rate_limit")
			_, _ = io.WriteString(w, `{"choices":[{"message":{"content":"Rate limited."},"finish_reason":"error"}],`+
				`"hermes":{"completed":false,"partial":false,"failed":true,"error":"HTTP 429","error_code":"agent_error"}}`)
		}, "reason: hermes-rate-limited - HTTP 200, turn failed; session: a2a-ctx-fail; error: HTTP 429"},
		{"billing failure with no text", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Failure-Reason", "billing")
			w.WriteHeader(http.StatusBadGateway)
			_, _ = io.WriteString(w, `{"error":{"message":"credits exhausted","code":"agent_incomplete"}}`)
		}, "reason: hermes-rate-limited - HTTP 502; session: a2a-ctx-fail; body tail: "},
		// The model provider's own 5xx, once Hermes's retries ran out
		// (#9785): the provider failed the turn, not the agent's work.
		{"turn failed on the provider's server error", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Completed", "false")
			w.Header().Set("X-Hermes-Failure-Reason", "server_error")
			w.Header().Set("X-Hermes-Error", "HTTP 500: Internal error encountered.")
			_, _ = io.WriteString(w, `{"choices":[{"message":{"content":""},"finish_reason":"error"}],`+
				`"hermes":{"completed":false,"partial":true,"failed":true,"error":"HTTP 500: Internal error encountered.","error_code":"agent_error"}}`)
		}, "reason: hermes-provider-error - HTTP 200, turn failed; session: a2a-ctx-fail; error: HTTP 500: Internal error encountered."},
		{"turn failed on a reason of the agent's own", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Failure-Reason", "tool_error")
			_, _ = io.WriteString(w, `{"choices":[{"message":{"content":"The tool failed."},"finish_reason":"error"}],`+
				`"hermes":{"completed":false,"partial":false,"failed":true,"error":"tool failed","error_code":"agent_error"}}`)
		}, "reason: hermes-api-failed - HTTP 200, turn failed; session: a2a-ctx-fail; error: tool failed"},
		{"provider overloaded with no text", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Failure-Reason", "overloaded")
			w.WriteHeader(http.StatusBadGateway)
			_, _ = io.WriteString(w, `{"error":{"message":"HTTP 529: overloaded","code":"agent_incomplete"}}`)
		}, "reason: hermes-provider-error - HTTP 502; session: a2a-ctx-fail; body tail: "},
		{"other reason with no text", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.Header().Set("X-Hermes-Failure-Reason", "tool_error")
			w.WriteHeader(http.StatusBadGateway)
			_, _ = io.WriteString(w, `{"error":{"message":"boom","code":"agent_incomplete"}}`)
		}, "reason: hermes-api-failed - HTTP 502; session: a2a-ctx-fail; body tail: "},
		{"server error", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = io.WriteString(w, "boom")
		}, "reason: hermes-api-failed - HTTP 500; session: a2a-ctx-fail; body tail: boom"},
		// A 429 whose envelope names no error code is not the run cap's
		// refusal: it ends the task at once, with no retry.
		{"429 with no error code", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, `{"error":{"message":"Too many concurrent runs (max 10)"}}`)
		}, "reason: hermes-rate-limited - HTTP 429; session: a2a-ctx-fail; body tail: "},
		{"key refused", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = io.WriteString(w, `{"error":{"message":"Invalid API key"}}`)
		}, "reason: hermes-api-refused - HTTP 401; session: a2a-ctx-fail; body tail: "},
		{"profile refused", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			w.WriteHeader(http.StatusNotFound)
			_, _ = io.WriteString(w, `{"error":"Unknown or unconfigured profile"}`)
		}, "reason: hermes-api-refused - HTTP 404; session: a2a-ctx-fail; body tail: "},
		{"no choices", func(w http.ResponseWriter, _ *http.Request, _ apiCall) {
			_, _ = io.WriteString(w, `{"choices":[]}`)
		}, "reason: hermes-api-unreadable - HTTP 200; session: a2a-ctx-fail"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, url := startServer(t)
			stub := newAPIStub(t, tc.handle)
			startAPIBridge(t, url, stub, nil)
			c := gatewayClient(t, url)
			taskID := "task-fail-" + strings.NewReplacer(" ", "-", "'", "").Replace(tc.name)
			submitIn(t, c, taskID, "ctx-fail", "doomed")
			task := waitTerminal(t, c, taskID)
			if task.State != lib.StateFailed {
				t.Fatalf("state = %s, want failed", task.State)
			}
			if reason := terminalReason(t, task); !strings.HasPrefix(reason, tc.want) {
				t.Fatalf("reason = %q, want prefix %q", reason, tc.want)
			}
			// Each answer ends the task as it stands: none is retried.
			if n := len(stub.seen()); n != 1 {
				t.Fatalf("requests = %d, want 1", n)
			}
		})
	}
}

// refuseAtRunCap answers as the API server does while it runs its cap of
// concurrent turns: 429 with the cap's error envelope, before any turn
// starts, and retryAfter as the Retry-After it asks for ("" sends none).
func refuseAtRunCap(w http.ResponseWriter, retryAfter string) {
	if retryAfter != "" {
		w.Header().Set("Retry-After", retryAfter)
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusTooManyRequests)
	_, _ = io.WriteString(w, `{"error":{"message":"Too many concurrent runs (max 10)","type":"rate_limit_error","code":"rate_limit_exceeded"}}`)
}

// refuseWhileDraining answers as the API server does while its gateway
// drains its work before it stops: 503 with the drain's error envelope and
// the Retry-After it sends, before any turn starts.
func refuseWhileDraining(w http.ResponseWriter) { refuseWhileDrainingAfter(w, "1") }

// refuseWhileDrainingAfter is refuseWhileDraining with retryAfter as the
// Retry-After it asks for.
func refuseWhileDrainingAfter(w http.ResponseWriter, retryAfter string) {
	w.Header().Set("Retry-After", retryAfter)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusServiceUnavailable)
	_, _ = io.WriteString(w, `{"error":{"message":"Gateway is draining existing work; retry shortly.","type":"invalid_request_error","param":null,"code":"gateway_draining"}}`)
}

// A turn the server refused before it started (a 429 at its concurrent-run
// cap, or a 503 while its gateway drains, each naming its own error code and
// no failure reason) never ran, so the bridge sends it again, with the same
// Idempotency-Key, until the server admits it or the retry runs out, and
// never sooner than the server's Retry-After asks. A drain refusal the retry
// did not outlast ends the task hermes-api-refused. A refusal that names a
// failure reason or another error code, or a Retry-After past half the time
// the task's deadline leaves, ends the task at once.
func TestAPI_RunCapRefusalIsRetried(t *testing.T) {
	const (
		rateLimited  = "reason: hermes-rate-limited - HTTP 429; session: a2a-ctx-runcap; body tail: "
		drainRefused = "reason: hermes-api-refused - HTTP 503; session: a2a-ctx-runcap; body tail: "
	)
	cases := []struct {
		name   string
		answer func(attempt int, w http.ResponseWriter, c apiCall)
		mutate func(*Config)
		state  lib.TaskState
		// reason is the terminal's prefix, checked on a failed task, and
		// tail its end when set.
		reason   string
		tail     string
		requests int
		// minGap is the least time between the first two requests.
		minGap time.Duration
		// within bounds the time from submission to terminal; zero is none.
		within time.Duration
	}{
		{name: "refused twice then admitted", answer: func(n int, w http.ResponseWriter, c apiCall) {
			if n <= 2 {
				refuseAtRunCap(w, "1")
				return
			}
			writeCompletion(w, c.sessionID, "answered once a slot freed")
		}, state: lib.StateCompleted, requests: 3},
		{name: "refused past the retry window", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			refuseAtRunCap(w, "1")
		}, mutate: func(cfg *Config) {
			// Attempts at 0 s and 1 s; the next wait, 2 s, would pass it.
			cfg.APIRunCapRetry = 2500 * time.Millisecond
		}, state: lib.StateFailed, reason: rateLimited, requests: 2},
		{name: "refused with a failure reason", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			w.Header().Set(apiFailureReasonHeader, "rate_limit")
			refuseAtRunCap(w, "1")
		}, state: lib.StateFailed, reason: rateLimited, requests: 1},
		{name: "refused with another error code", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			// The 503 the server answers on other routes while its session
			// store is down: not the drain's refusal, so not retried.
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = io.WriteString(w, `{"error":{"message":"Session database unavailable.","type":"invalid_request_error","param":null,"code":"session_db_unavailable"}}`)
		}, state: lib.StateFailed, reason: "reason: hermes-api-failed - HTTP 503; session: a2a-ctx-runcap; body tail: ", requests: 1},
		{name: "Retry-After longer than the backoff", answer: func(n int, w http.ResponseWriter, c apiCall) {
			if n == 1 {
				refuseAtRunCap(w, "2")
				return
			}
			writeCompletion(w, c.sessionID, "answered after the server's wait")
		}, state: lib.StateCompleted, requests: 2, minGap: 2 * time.Second},
		{name: "Retry-After past half the time to the deadline", answer: func(n int, w http.ResponseWriter, c apiCall) {
			if n == 1 {
				refuseAtRunCap(w, "3")
				return
			}
			writeCompletion(w, c.sessionID, "answered with a second left to run the turn")
		}, mutate: func(cfg *Config) {
			// About 4 s left at the refusal: a 3 s wait would end inside the
			// deadline, but past the first half of it, which the retry keeps to.
			cfg.TaskDeadline = 4 * time.Second
		}, state: lib.StateFailed, reason: rateLimited, requests: 1, within: 2 * time.Second},
		{name: "refused while the gateway drains, then admitted", answer: func(n int, w http.ResponseWriter, c apiCall) {
			if n == 1 {
				refuseWhileDraining(w)
				return
			}
			writeCompletion(w, c.sessionID, "answered once the gateway was back")
		}, state: lib.StateCompleted, requests: 2},
		{name: "refused while the gateway drains past the retry window", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			refuseWhileDraining(w)
		}, mutate: func(cfg *Config) {
			// Attempts at 0 s and 1 s; the next wait, 2 s, would pass it.
			cfg.APIRunCapRetry = 2500 * time.Millisecond
		}, state: lib.StateFailed, reason: drainRefused, requests: 2},
		{name: "refused with a body longer than the tail", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, `{"error":{"message":"`+strings.Repeat("x", 3*apiBodyTailBytes)+`","code":"rate_limit_exceeded"}}`)
		}, mutate: func(cfg *Config) {
			// Shorter than the first wait: the first refusal is the answer.
			cfg.APIRunCapRetry = time.Second / 2
		}, state: lib.StateFailed, reason: rateLimited, tail: `x","code":"rate_limit_exceeded"}}`, requests: 1},
		{name: "refused with a body that breaks off", answer: func(_ int, w http.ResponseWriter, _ apiCall) {
			// A Content-Length the body never reaches: the read fails before
			// the code can be read, and the failure is the answer's, as on
			// any other status.
			w.Header().Set("Content-Length", "4096")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, `{"error":{"code":"rate_l`)
		}, state: lib.StateFailed, reason: "reason: hermes-api-read-failed - ", requests: 1},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, url := startServer(t)
			var mu sync.Mutex
			var at []time.Time
			stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
				mu.Lock()
				at = append(at, time.Now())
				n := len(at)
				mu.Unlock()
				tc.answer(n, w, c)
			})
			startAPIBridge(t, url, stub, tc.mutate)
			c := gatewayClient(t, url)
			taskID := fmt.Sprintf("task-runcap-%d", i)
			start := time.Now()
			submitIn(t, c, taskID, "ctx-runcap", "run when a slot frees")
			task := waitTerminal(t, c, taskID)
			took := time.Since(start)
			if task.State != tc.state {
				t.Fatalf("state = %s (%v), want %s", task.State, task.FinalMessage, tc.state)
			}
			if tc.state == lib.StateFailed {
				reason := terminalReason(t, task)
				if !strings.HasPrefix(reason, tc.reason) {
					t.Fatalf("reason = %q, want prefix %q", reason, tc.reason)
				}
				if !strings.HasSuffix(reason, tc.tail) {
					t.Fatalf("reason ends %q, want the body's tail %q", tail(reason, len(tc.tail)), tc.tail)
				}
			}
			calls := stub.seen()
			if len(calls) != tc.requests {
				t.Fatalf("requests = %d, want %d", len(calls), tc.requests)
			}
			for j, call := range calls {
				if call.idempotency != taskID {
					t.Errorf("request %d Idempotency-Key = %q, want the turn's key %q on every attempt", j, call.idempotency, taskID)
				}
			}
			mu.Lock()
			defer mu.Unlock()
			if tc.minGap > 0 {
				if gap := at[1].Sub(at[0]); gap < tc.minGap {
					t.Fatalf("second request %s after the first, want at least %s", gap, tc.minGap)
				}
			}
			if tc.within > 0 && took > tc.within {
				t.Fatalf("terminal after %s, want within %s: a wait past the deadline is not started", took, tc.within)
			}
		})
	}
}

// A cancel during the wait between two attempts ends the wait: the task ends
// canceled, and neither a further request nor a turn stop is sent, since the
// server refused the turn before it started.
func TestAPI_CancelDuringARunCapWaitEndsIt(t *testing.T) {
	const taskID, contextID = "task-runcap-cancel", "ctx-runcap-cancel"
	_, url := startServer(t)
	refused := make(chan struct{}, 1)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		if c.idempotency != taskID {
			writeCompletion(w, c.sessionID, "answered")
			return
		}
		// A wait inside the window and the deadline, and longer than the
		// terminal wait below, so only the cancel can end it in time.
		refuseAtRunCap(w, "30")
	})
	startAPIBridgeHooked(t, url, stub, func(cfg *Config) {
		cfg.APIRunCapRetry = time.Minute
		cfg.TaskDeadline = 2 * time.Minute
	}, func(b *Bridge) {
		b.onRunCapWait = func() {
			select {
			case refused <- struct{}{}:
			default:
			}
		}
	}, func(net.Addr) bool { return true })
	c := gatewayClient(t, url)
	origin := submitIn(t, c, taskID, contextID, "wait for a slot")
	select {
	case <-refused:
	case <-time.After(10 * time.Second):
		t.Fatal("the request never reached the server")
	}
	publishCancel(t, c, origin)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCanceled || terminalReason(t, task) != "reason: canceled-by-request" {
		t.Fatalf("state = %s reason = %q, want canceled-by-request", task.State, terminalReason(t, task))
	}
	// A turn stop goes out while the canceled task still holds the session's
	// turn, so a later task in the session ends only after any stop has.
	submitIn(t, c, "task-runcap-after-cancel", contextID, "after the cancel")
	waitTerminal(t, c, "task-runcap-after-cancel")
	if stops := stub.stopsSeen(); len(stops) != 0 {
		t.Fatalf("stops = %v, want none: the server refused the turn before it started, so no turn ran to stop", stops)
	}
	n := 0
	for _, call := range stub.seen() {
		if call.idempotency == taskID {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("requests = %d, want 1: the cancel ended the wait before the next attempt", n)
	}
}

// A shutdown ends a wait between two refusals on the card-id restatement too.
// Its run holds the turn's first answer (answerHeld), so shutdownTasks leaves
// the request to the worker and sends it no cancel; only the bridge's
// stopping ends the wait. The server ran no restatement, so the first answer
// is still the turn's: the task completes with it as the result, with no
// attempt after the shutdown and no turn stop, and Run returns (the
// cleanup's check).
func TestAPI_ShutdownDuringARunCapWaitEndsIt(t *testing.T) {
	for _, tc := range []struct {
		name   string
		refuse func(w http.ResponseWriter)
	}{
		// Waits inside the window and the deadline, and longer than the
		// terminal wait below, so only the shutdown can end them in time.
		{"run cap", func(w http.ResponseWriter) { refuseAtRunCap(w, "30") }},
		{"drain", func(w http.ResponseWriter) { refuseWhileDrainingAfter(w, "30") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const taskID, contextID = "task-runcap-shutdown", "ctx-runcap-shutdown"
			// A card id where the prompt asks about no task, so the bridge
			// asks the session for the reply again.
			const answer = "Checked the cluster; see t_0123abcd for the details."
			restateKey := taskID + cardIDRestateKeySuffix
			_, url := startServer(t)
			refused := make(chan struct{}, 1)
			stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
				if c.idempotency != restateKey {
					writeCompletion(w, c.sessionID, answer)
					return
				}
				tc.refuse(w)
			})
			_, stop := startAPIBridgeHooked(t, url, stub, func(cfg *Config) {
				cfg.APIRunCapRetry = time.Minute
				cfg.TaskDeadline = 2 * time.Minute
			}, func(b *Bridge) {
				b.onRunCapWait = func() {
					select {
					case refused <- struct{}{}:
					default:
					}
				}
			}, func(net.Addr) bool { return true })
			c := gatewayClient(t, url)
			submitIn(t, c, taskID, contextID, "how is the cluster doing")
			select {
			case <-refused:
			case <-time.After(10 * time.Second):
				t.Fatal("the restatement never reached the server")
			}
			restatements := func() int {
				n := 0
				for _, call := range stub.seen() {
					if call.idempotency == restateKey {
						n++
					}
				}
				return n
			}
			atStop := restatements()
			stop()
			task := waitTerminalFor(t, c, taskID, 5*time.Second)
			if task.State != lib.StateCompleted {
				t.Fatalf("state = %s (%q), want completed: the shutdown dropped the answer the worker held", task.State, terminalText(t, url, taskID))
			}
			if got := artifactsNamed(t, url, taskID, lib.ArtifactResult); !slices.Equal(got, []string{answer}) {
				t.Fatalf("result %q, want the turn's first answer", got)
			}
			if n := restatements(); n != atStop {
				t.Fatalf("restatement requests = %d, %d at the shutdown: the shutdown ended the wait before the next attempt", n, atStop)
			}
			if stops := stub.stopsSeen(); len(stops) != 0 {
				t.Fatalf("stops = %v, want none: the server refused the restatement before it started", stops)
			}
		})
	}
}

// A shutdown ends the connect retry on the card-id restatement as well. The
// server stops listening as it answers the turn, and the answer closes its
// connection, so the restatement's dial is refused; the run holds the first
// answer, so no cancel ends that request, and only the bridge's stopping can
// end the retry inside the task. The shutdown starts while the answer is on
// its way (closing, then stopping, in Run's order), and the task completes
// with the first answer.
func TestAPI_ShutdownDuringARestatementConnectRetryKeepsTheAnswer(t *testing.T) {
	const taskID, contextID = "task-restate-connect-shutdown", "ctx-restate-connect-shutdown"
	const answer = "Checked the cluster; see t_0123abcd for the details."
	_, url := startServer(t)
	var stub atomic.Pointer[apiStub]
	var bridge atomic.Pointer[Bridge]
	stub.Store(newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		_ = stub.Load().srv.Listener.Close()
		b := bridge.Load()
		b.closing.Store(true)
		b.stopStopping()
		w.Header().Set("Connection", "close")
		writeCompletion(w, c.sessionID, answer)
	}))
	b, _ := startAPIBridgeHooked(t, url, stub.Load(), func(cfg *Config) {
		cfg.APIConnectRetry = time.Minute
		cfg.TaskDeadline = 2 * time.Minute
	}, nil, func(net.Addr) bool { return true })
	bridge.Store(b)
	c := gatewayClient(t, url)
	submitIn(t, c, taskID, contextID, "how is the cluster doing")
	task := waitTerminalFor(t, c, taskID, 10*time.Second)
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s (%q), want completed: the shutdown dropped the answer the worker held", task.State, terminalText(t, url, taskID))
	}
	if got := artifactsNamed(t, url, taskID, lib.ArtifactResult); !slices.Equal(got, []string{answer}) {
		t.Fatalf("result %q, want the turn's first answer", got)
	}
	if n := len(stub.Load().seen()); n != 1 {
		t.Fatalf("%d requests reached the server, want the turn's alone", n)
	}
}

// The retry's waits start at a second and double up to ten seconds, where
// they stay.
func TestAPIRunCapNextWait(t *testing.T) {
	want := []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second, 10 * time.Second, 10 * time.Second}
	wait := apiRunCapFirstWait
	for i, w := range want {
		if wait != w {
			t.Fatalf("wait %d = %s, want %s", i+1, wait, w)
		}
		wait = apiRunCapNextWait(wait)
	}
}

// A server that is not there is named as such, not as a hermes failure,
// once the connect retry gives up on it.
func TestAPI_UnreachableServerIsNamed(t *testing.T) {
	_, url := startServer(t)
	startAPIBridge(t, url, newAPIStub(t, nil), func(cfg *Config) {
		cfg.APIURL = absentAPIURL(t)
		cfg.APIConnectRetry = 1500 * time.Millisecond
	})
	c := gatewayClient(t, url)
	submitIn(t, c, "task-nobody", "ctx-nobody", "anyone there")
	task := waitTerminal(t, c, "task-nobody")
	if reason := terminalReason(t, task); task.State != lib.StateFailed || !strings.HasPrefix(reason, "reason: hermes-api-unreachable - ") {
		t.Fatalf("state = %s reason = %q, want failed hermes-api-unreachable", task.State, reason)
	}
}

// A deadline that ends inside the connect retry ended a wait for a server
// that never listened: infrastructure, as past the retry window, and not a
// turn that ran out of time.
func TestAPI_DeadlineWhileTheServerIsAbsentIsUnreachable(t *testing.T) {
	_, url := startServer(t)
	startAPIBridge(t, url, newAPIStub(t, nil), func(cfg *Config) {
		cfg.APIURL = absentAPIURL(t)
		cfg.APIConnectRetry = time.Minute
		cfg.TaskDeadline = 2 * time.Second
	})
	c := gatewayClient(t, url)
	submitIn(t, c, "task-absent", "ctx-absent", "anyone there")
	task := waitTerminal(t, c, "task-absent")
	want := "reason: hermes-api-unreachable - task deadline 2s ended before the server accepted a connection; no request was sent"
	if reason := terminalReason(t, task); task.State != lib.StateFailed || !strings.HasPrefix(reason, want) {
		t.Fatalf("state = %s reason = %q, want failed with prefix %q", task.State, reason, want)
	}
}

func TestAPI_NewRefusesAURLItCannotSendTo(t *testing.T) {
	_, url := startServer(t)
	for _, apiURL := range []string{
		"localhost:8642/v1/chat/completions",
		"foo",
		"ftp://127.0.0.1/v1/chat/completions",
		"http:///v1/chat/completions",
	} {
		cfg := Config{NATSURL: url, Executor: ExecutorAPI, APIURL: apiURL, APIKey: testAPIKey, ScratchDir: t.TempDir()}
		if b, err := New(testCtx(t), cfg); err == nil {
			b.close()
			t.Errorf("New accepted APIURL %q", apiURL)
		}
	}
	for _, apiURL := range []string{"http://127.0.0.1:8642/v1/chat/completions", "https://hermes.example/v1/chat/completions"} {
		if err := apiExecutorValid(&Config{APIURL: apiURL, APIKey: testAPIKey}); err != nil {
			t.Errorf("apiExecutorValid(%q) = %v, want nil", apiURL, err)
		}
	}
}

func TestAPI_NewRefusesAMissingKeyAndAnUnknownExecutor(t *testing.T) {
	_, url := startServer(t)
	for _, cfg := range []Config{
		{NATSURL: url, Executor: ExecutorAPI},
		{NATSURL: url, Executor: "carrier-pigeon"},
	} {
		cfg.ScratchDir = t.TempDir()
		if b, err := New(testCtx(t), cfg); err == nil {
			b.close()
			t.Fatalf("New(%+v) accepted it", cfg.Executor)
		}
	}
}

func TestAPISessionID(t *testing.T) {
	long := strings.Repeat("a", apiContextIDMaxLen+1)
	sum := sha256.Sum256([]byte(long))
	hashedLong := "a2a-h-" + hex.EncodeToString(sum[:])[:apiHashedSessionHexLen]
	for _, tc := range []struct{ ctx, want string }{
		{"ctx-0123abcd", "a2a-ctx-0123abcd"},
		{long, hashedLong},
	} {
		if got := apiSessionID(tc.ctx); got != tc.want {
			t.Errorf("apiSessionID(%q) = %q, want %q", tc.ctx, got, tc.want)
		}
	}
	// Anything that could be a path, or is not the gateway's shape, is
	// hashed: stable, prefixed, and free of separators.
	for _, ctx := range []string{"../etc", "a/b", `a\b`, "..", "ctx.1", "ctx 1", "ctx-é"} {
		got := apiSessionID(ctx)
		if !strings.HasPrefix(got, "a2a-h-") || strings.ContainsAny(got, `/\. `) {
			t.Errorf("apiSessionID(%q) = %q, want a hashed id", ctx, got)
		}
	}
}

// postDelivery signs and POSTs one hook delivery the way hermes does.
func postDelivery(t *testing.T, url, key, sessionID, event, tool, callID string) {
	t.Helper()
	body, _ := json.Marshal(map[string]any{
		"hook_event_name": event, "tool_name": tool, "tool_input": map[string]any{"q": "x"},
		"session_id": sessionID, "delivery_id": nuid.Next(), "timestamp": "2026-10-02T12:00:00Z",
		"extra": map[string]any{"tool_call_id": callID, "duration_ms": 7, "status": "ok"},
	})
	req, _ := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	mac := hmac.New(sha256.New, []byte(key))
	mac.Write(body)
	req.Header.Set(hookSignatureHeader, hookSignaturePrefix+hex.EncodeToString(mac.Sum(nil)))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Errorf("delivery: %v", err)
		return
	}
	resp.Body.Close()
}

// An API task's heartbeat counts calls when a delivery can reach it (the
// door open, with the shared key to check one against) and says the trace
// is off when none can.
func TestAPI_HeartbeatSaysWhetherTheTraceIsOn(t *testing.T) {
	for _, tc := range []struct {
		name, secret, want string
	}{
		{"door open with the key", "pod-wide-activity-key", "0 tool call(s)"},
		{"door open without the key", "", "tool trace off"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, url := startServer(t)
			var b *Bridge
			ready := make(chan struct{})
			lines := make(chan string, 1)
			stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
				<-ready
				b.mu.Lock()
				run := b.tasks[c.idempotency]
				b.mu.Unlock()
				lines <- run.act.Load().progressLine(time.Now())
				writeCompletion(w, c.sessionID, "done")
			})
			b = startAPIBridge(t, url, stub, func(cfg *Config) {
				cfg.ActivityListen = "127.0.0.1:0"
				cfg.ActivitySecret = tc.secret
			})
			close(ready)
			c := gatewayClient(t, url)
			submitIn(t, c, "task-beat", "ctx-beat", "go")
			waitTerminal(t, c, "task-beat")
			if line := <-lines; !strings.Contains(line, tc.want) {
				t.Fatalf("heartbeat = %q, want it to say %q", line, tc.want)
			}
		})
	}
}

// A door open with the key but not where the pod-wide hook posts hears no
// call, so its heartbeat says the trace is off rather than counting zero.
func TestAPI_DoorElsewhereIsUntraced(t *testing.T) {
	_, url := startServer(t)
	var b *Bridge
	ready := make(chan struct{})
	lines := make(chan string, 1)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		<-ready
		b.mu.Lock()
		run := b.tasks[c.idempotency]
		b.mu.Unlock()
		lines <- run.act.Load().progressLine(time.Now())
		writeCompletion(w, c.sessionID, "done")
	})
	b = startAPIBridgeReaching(t, url, stub, func(cfg *Config) {
		cfg.ActivityListen = "127.0.0.1:0"
		cfg.ActivitySecret = "pod-wide-activity-key"
	}, doorReceivesHook)
	close(ready)
	c := gatewayClient(t, url)
	submitIn(t, c, "task-elsewhere", "ctx-elsewhere", "go")
	waitTerminal(t, c, "task-elsewhere")
	if line := <-lines; !strings.Contains(line, "tool trace off") {
		t.Fatalf("heartbeat = %q, want it to say the trace is off", line)
	}
}

// The pod-wide hook posts to DefaultActivityListen alone: a door hears it on
// that port, bound to that host or to a wildcard.
func TestDoorReceivesHook(t *testing.T) {
	cases := []struct {
		addr net.Addr
		want bool
	}{
		{&net.TCPAddr{IP: net.ParseIP("127.0.0.1"), Port: 8651}, true},
		{&net.TCPAddr{IP: net.IPv4zero, Port: 8651}, true},
		{&net.TCPAddr{IP: net.IPv6unspecified, Port: 8651}, true},
		{&net.TCPAddr{IP: net.ParseIP("127.0.0.1"), Port: 9999}, false},
		{&net.TCPAddr{IP: net.ParseIP("127.0.0.2"), Port: 8651}, false},
		{&net.TCPAddr{IP: net.ParseIP("10.0.0.1"), Port: 8651}, false},
		{&net.UnixAddr{Name: "/tmp/door", Net: "unix"}, false},
	}
	for _, tc := range cases {
		if got := doorReceivesHook(tc.addr); got != tc.want {
			t.Errorf("doorReceivesHook(%s) = %v, want %v", tc.addr, got, tc.want)
		}
	}
}

// The door attributes an API task's tool calls by the session the pod-wide
// hook's payload names, signed with the shared key. A call in another
// session, or signed with another key, is not the task's.
func TestAPI_DoorAttributesBySession(t *testing.T) {
	_, url := startServer(t)
	const shared = "pod-wide-activity-key"
	var door atomic.Value
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		u := door.Load().(string)
		for _, d := range []struct{ key, session, tool, id string }{
			{shared, c.sessionID, "session_search", "call_mine"},
			{shared, "a2a-ctx-someone-else", "kubectl", "call_theirs"},
			{shared, "20261002_120000_cli", "kanban_create", "call_kanban"},
			{"not-the-key", c.sessionID, "forged", "call_forged"},
		} {
			postDelivery(t, u, d.key, d.session, hookPreToolCall, d.tool, d.id)
			postDelivery(t, u, d.key, d.session, hookPostToolCall, d.tool, d.id)
		}
		writeCompletion(w, c.sessionID, "done")
	})
	b := startAPIBridge(t, url, stub, func(cfg *Config) {
		cfg.ActivityListen = "127.0.0.1:0"
		cfg.ActivitySecret = shared
	})
	door.Store(b.ActivityURL())
	c := gatewayClient(t, url)

	submitIn(t, c, "task-door", "ctx-door", "search your memory")
	task := waitTerminal(t, c, "task-door")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	entries := activityEntries(t, task)
	if len(entries) != 1 || entries[0].Tool != "session_search" || entries[0].CallID != "call_mine" {
		t.Fatalf("activity = %+v, want the one call in the task's session", entries)
	}
}

// Without the shared key the door claims nothing for an API task, signed or
// not: an empty key verifies no signature.
func TestAPI_DoorWithoutTheSharedKeyClaimsNothing(t *testing.T) {
	_, url := startServer(t)
	var door atomic.Value
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		u := door.Load().(string)
		postDelivery(t, u, "", c.sessionID, hookPreToolCall, "kubectl", "call_1")
		postDelivery(t, u, "", c.sessionID, hookPostToolCall, "kubectl", "call_1")
		writeCompletion(w, c.sessionID, "done")
	})
	b := startAPIBridge(t, url, stub, func(cfg *Config) { cfg.ActivityListen = "127.0.0.1:0" })
	door.Store(b.ActivityURL())
	c := gatewayClient(t, url)
	submitIn(t, c, "task-nokey", "ctx-nokey", "go")
	task := waitTerminal(t, c, "task-nokey")
	if entries := activityEntries(t, task); len(entries) != 0 {
		t.Fatalf("activity = %+v, want none", entries)
	}
}

// A task waiting for its turn shares the session id with the task holding
// it, so the session alone cannot tell them apart: only the turn holder's
// tool calls are in flight, and every delivery is its. Ten deliveries make a
// lucky map order that hides a wrong match a one-in-a-thousand pass.
func TestAPI_DoorAttributesToTheTurnHolderNotTheWaiter(t *testing.T) {
	_, url := startServer(t)
	const shared = "pod-wide-activity-key"
	const deliveries = 10
	var door atomic.Value
	fire := make(chan struct{})
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if c.idempotency == "task-holder" {
			select {
			case <-fire:
			case <-r.Context().Done():
				return
			}
			u := door.Load().(string)
			for i := 0; i < deliveries; i++ {
				id := fmt.Sprintf("call_%d", i)
				postDelivery(t, u, shared, c.sessionID, hookPreToolCall, "kubectl", id)
				postDelivery(t, u, shared, c.sessionID, hookPostToolCall, "kubectl", id)
			}
		}
		writeCompletion(w, c.sessionID, "done")
	})
	var fireOnce sync.Once
	t.Cleanup(func() { fireOnce.Do(func() { close(fire) }) })
	b := startAPIBridge(t, url, stub, func(cfg *Config) {
		cfg.Concurrency = 2
		cfg.ActivityListen = "127.0.0.1:0"
		cfg.ActivitySecret = shared
	})
	door.Store(b.ActivityURL())
	c := gatewayClient(t, url)

	submitIn(t, c, "task-holder", "ctx-queue", "first")
	waitFor(t, 10*time.Second, "the holder's request", func() bool { return len(stub.seen()) == 1 })
	submitIn(t, c, "task-waiter", "ctx-queue", "second")
	waitFor(t, 10*time.Second, "the waiter queued on the session", func() bool {
		b.turns.mu.Lock()
		defer b.turns.mu.Unlock()
		slot, ok := b.turns.slots["a2a-ctx-queue"]
		return ok && slot.refs == 2
	})
	fireOnce.Do(func() { close(fire) })

	holder := waitTerminal(t, c, "task-holder")
	waiter := waitTerminal(t, c, "task-waiter")
	if got := len(activityEntries(t, holder)); got != deliveries {
		t.Errorf("holder activity = %d entries, want %d", got, deliveries)
	}
	if got := activityEntries(t, waiter); len(got) != 0 {
		t.Errorf("waiter activity = %+v, want none: it never held the turn", got)
	}
}

// The operator's pod-wide entry posts to the same door with the shared key.
// A CLI child keeps the operator's other hooks but not that one, or every
// tool call would arrive twice: once under the task's key, once under the
// shared one.
func TestChildManagedScope_DropsThePodWideDoorEntry(t *testing.T) {
	src := t.TempDir()
	cfg := "hooks:\n  outbound:\n    - name: theirs\n      url: https://audit.example/\n    - name: " + hookEntryName + "\n      url: http://pod-wide.example/hermes/tool-events\n      secret_env: " + ActivitySecretEnv + "\n"
	if err := os.WriteFile(filepath.Join(src, managedConfigFile), []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}
	b := &Bridge{cfg: Config{ScratchDir: t.TempDir(), ManagedScopeDir: src}}
	dir, err := b.childManagedScope("task-cli")
	if err != nil {
		t.Fatal(err)
	}
	out, err := os.ReadFile(filepath.Join(dir, managedConfigFile))
	if err != nil {
		t.Fatal(err)
	}
	if n := strings.Count(string(out), "name: "+hookEntryName); n != 1 {
		t.Fatalf("door entries in the child's config = %d, want 1 (its own): %s", n, out)
	}
	if strings.Contains(string(out), "pod-wide.example") || !strings.Contains(string(out), "name: theirs") {
		t.Fatalf("child config kept the pod-wide entry or lost the operator's: %s", out)
	}
}

// The sidecar can be consuming before hermes's API server listens: a refused
// connection is retried, and a server that comes up inside the window
// answers the task as if it had been there all along.
func TestAPI_AServerThatStartsLateStillAnswers(t *testing.T) {
	_, url := startServer(t)
	held := holdLoopbackAddr(t)
	addr := held.addr
	stub := &apiStub{}
	stub.srv = httptest.NewUnstartedServer(http.HandlerFunc(stub.serve))
	cfg := Config{
		NATSURL: url, Executor: ExecutorAPI, APIURL: "http://" + addr + "/v1/chat/completions", APIKey: testAPIKey,
		TaskDeadline: 20 * time.Second, KillGrace: 500 * time.Millisecond,
		Scope: capability.NamespaceScope(""),
	}
	startBridgeConfig(t, cfg, nil)
	c := gatewayClient(t, url)
	submitIn(t, c, "task-early", "ctx-early", "are you up")
	time.Sleep(1500 * time.Millisecond)
	late, err := held.listen()
	if err != nil {
		if !heldAddrIsExclusive {
			t.Skipf("the port was taken in between: %v", err)
		}
		t.Fatalf("listen on the held address: %v", err)
	}
	stub.srv.Listener = late
	stub.srv.Start()
	t.Cleanup(stub.srv.Close)
	task := waitTerminal(t, c, "task-early")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s (%s), want completed once the server came up", task.State, terminalReason(t, task))
	}
	if n := len(stub.seen()); n != 1 {
		t.Fatalf("server saw %d request(s), want 1: a refused connection sent nothing", n)
	}
}

// keyedStub stands in for a Hermes server's idempotency cache, keyed on the
// Idempotency-Key alone: a repeated key replays its first answer. The real
// cache also matches the request body's fingerprint, so this replays more
// readily than Hermes, which is the strict side for a test that a follow-up
// never reuses turn 1's key. The first request blocks until release closes.
func keyedStub(t *testing.T, release <-chan struct{}) *apiStub {
	var mu sync.Mutex
	cache := map[string]string{}
	first := true
	return newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		mu.Lock()
		if text, ok := cache[c.idempotency]; ok {
			mu.Unlock()
			writeCompletion(w, c.sessionID, text)
			return
		}
		block := first
		first = false
		mu.Unlock()
		if block {
			<-release
		}
		text := "answer to " + c.prompt
		mu.Lock()
		cache[c.idempotency] = text
		mu.Unlock()
		writeCompletion(w, c.sessionID, text)
	})
}

// A follow-up sent during the opening turn runs as a second turn in the same
// session, under its own Idempotency-Key "<taskId>/<envelopeId>": the stub
// replays on a repeated key, so a reused task-id key would hand back turn 1.
func TestAPI_FollowUpIsASecondTurnInTheSameSession(t *testing.T) {
	_, url := startServer(t)
	release := make(chan struct{})
	stub := keyedStub(t, release)
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-turns", "ctx-turns", "long question")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	steer := sendSteer(t, c, origin, "also east")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	if n := steerNotices(t, url, origin.TaskID)[0]; n.Steer != lib.SteerQueued || n.state != lib.StateWorking {
		t.Fatalf("notice %+v, want queued on a working status", n)
	}
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || task.PostFinalDropped != 0 {
		t.Fatalf("state %s post-final %d", task.State, task.PostFinalDropped)
	}
	calls := stub.seen()
	if len(calls) != 2 {
		t.Fatalf("%d requests, want 2", len(calls))
	}
	for _, call := range calls {
		if call.sessionID != "a2a-ctx-turns" || call.sessionKey != "a2a-ctx-turns" {
			t.Fatalf("a turn left the session: %+v", call)
		}
	}
	if calls[0].idempotency != origin.TaskID || calls[1].idempotency != origin.TaskID+"/"+steer.EnvelopeID {
		t.Fatalf("keys %q, %q", calls[0].idempotency, calls[1].idempotency)
	}
	if calls[1].prompt != "also east" {
		t.Fatalf("turn 2 prompt %q", calls[1].prompt)
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to also east"}) {
		t.Fatalf("result %q: a reused key would have replayed turn 1", got)
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactTurn); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("turn answers %q", got)
	}
	if ns := steerNotices(t, url, origin.TaskID); len(ns) != 1 {
		t.Fatalf("notices %+v, want only the queued one", ns)
	}
	// One usage part per turn, each ahead of the final event.
	if got := usageSeen(t, url, origin.TaskID); len(got) != 2 {
		t.Fatalf("usage parts = %+v, want one per turn", got)
	}
}

func TestAPISessionTurnKey(t *testing.T) {
	steer := &lib.Envelope{EnvelopeID: "env-7"}
	if got := apiTurnKey("task-1", nil); got != "task-1" {
		t.Fatalf("opening turn key %q", got)
	}
	if got := apiTurnKey("task-1", steer); got != "task-1/env-7" {
		t.Fatalf("follow-up key %q", got)
	}
}

// A follow-up turn that fails fails the task, naming the turn; a follow-up
// still queued behind it is refused task-ended before the terminal.
func TestAPI_FollowUpFailureNamesTheTurn(t *testing.T) {
	_, url := startServer(t)
	release := make(chan struct{})
	var n atomic.Int32
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if n.Add(1) == 1 {
			<-release
			writeCompletion(w, c.sessionID, "first")
			return
		}
		http.Error(w, "boom", http.StatusBadGateway)
	})
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-fail2", "ctx-fail2", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "second")
	third := sendSteer(t, c, origin, "third")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 2 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	want := "reason: hermes-api-failed - HTTP 502; session: a2a-ctx-fail2; turn: 2; body tail: "
	if task.State != lib.StateFailed || !strings.HasPrefix(terminalReason(t, task), want) {
		t.Fatalf("state %s reason %q, want prefix %q", task.State, terminalReason(t, task), want)
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactTurn); !slices.Equal(got, []string{"first"}) {
		t.Fatalf("turn answers %q", got)
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 3 || ns[2].EnvelopeID != third.EnvelopeID || ns[2].Reason != lib.SteerReasonTaskEnded ||
		ns[2].seq > finalSeq(t, url, origin.TaskID) {
		t.Fatalf("notices %+v, want the third refused task-ended before the terminal", ns)
	}
}

// Review Focus 10: a follow-up is a turn, so it is checked; one without a
// capability is refused and skipped, and turn 1's answer is the deliverable.
func TestAPI_FollowUpWithoutACapabilityIsSkipped(t *testing.T) {
	_, url := startServer(t)
	release := make(chan struct{})
	stub := keyedStub(t, release)
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-nocap", "ctx-nocap", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	bare, err := lib.NewFollowUpEnvelope(origin, gatewayParty,
		messagePayload(t, origin.TaskID, origin.ContextID, "unsigned"), lib.WithTo(lib.Party{Session: "platform"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", origin.TaskID), bare); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 1 {
		t.Fatalf("state %s, %d requests; want completed on one request", task.State, len(stub.seen()))
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 2 || ns[1].Steer != lib.SteerRefused || ns[1].Reason != lib.SteerReasonCapability || ns[1].state != lib.StateWorking {
		t.Fatalf("notices %+v, want the follow-up refused capability on a working status", ns)
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to q"}) {
		t.Fatalf("result %q", got)
	}
}

// A cancel during a follow-up turn ends that turn's request and the task
// canceled; a follow-up queued behind it is refused task-ended.
func TestAPI_CancelDuringAFollowUpTurn(t *testing.T) {
	_, url := startServer(t)
	release, gone := make(chan struct{}), make(chan struct{})
	var n atomic.Int32
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if n.Add(1) == 1 {
			<-release
			writeCompletion(w, c.sessionID, "first")
			return
		}
		<-r.Context().Done() // turn 2 runs until the bridge ends the request
		close(gone)
	})
	// A deadline past waitTerminal's wait: only the cancel can end turn 2 in time.
	startAPIBridge(t, url, stub, func(cfg *Config) { cfg.TaskDeadline = 2 * time.Minute })
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-cancel2", "ctx-cancel2", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "second")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	waitFor(t, 10*time.Second, "turn 2 in flight", func() bool { return len(stub.seen()) == 2 })
	third := sendSteer(t, c, origin, "third")
	waitFor(t, 10*time.Second, "third queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 2 })
	publishCancel(t, c, origin)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCanceled || terminalReason(t, task) != "reason: canceled-by-request" {
		t.Fatalf("state %s reason %q", task.State, terminalReason(t, task))
	}
	select {
	case <-gone:
	case <-time.After(5 * time.Second):
		t.Fatal("turn 2's request outlived the cancel")
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 3 || ns[2].EnvelopeID != third.EnvelopeID || ns[2].Reason != lib.SteerReasonTaskEnded ||
		ns[2].seq > finalSeq(t, url, origin.TaskID) {
		t.Fatalf("notices %+v, want the third refused task-ended before the terminal", ns)
	}
}

// The task deadline landing while a follow-up's request is in flight ends
// that request, and the terminal names the turn it ended (finalizeAPIError's
// deadline arm), as the in-band failure arms do.
func TestAPI_DeadlineDuringAFollowUpTurn(t *testing.T) {
	_, url := startServer(t)
	release, gone := make(chan struct{}), make(chan struct{})
	var n atomic.Int32
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if n.Add(1) == 1 {
			<-release
			writeCompletion(w, c.sessionID, "first")
			return
		}
		<-r.Context().Done() // turn 2 runs until the bridge ends the request
		close(gone)
	})
	startAPIBridge(t, url, stub, func(cfg *Config) { cfg.TaskDeadline = 4 * time.Second })
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-deadline2", "ctx-deadline2", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "second")
	third := sendSteer(t, c, origin, "third")
	waitFor(t, 10*time.Second, "two queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 2 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if reason := terminalReason(t, task); task.State != lib.StateFailed ||
		reason != "reason: deadline-exceeded - request ended after 4s; turn: 2" {
		t.Fatalf("state %s reason %q, want failed deadline-exceeded naming turn 2", task.State, reason)
	}
	select {
	case <-gone:
	case <-time.After(5 * time.Second):
		t.Fatal("turn 2's request outlived the deadline")
	}
	if got := len(stub.seen()); got != 2 {
		t.Fatalf("%d requests, want turn 1 and turn 2", got)
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 3 || ns[2].EnvelopeID != third.EnvelopeID || ns[2].Reason != lib.SteerReasonTaskEnded ||
		ns[2].seq > finalSeq(t, url, origin.TaskID) {
		t.Fatalf("notices %+v, want the third refused task-ended before the terminal", ns)
	}
}

// Once the worker has chosen the current answer as the deliverable, a
// follow-up is refused task-ending, not queued behind the terminal.
func TestAPI_FollowUpAfterTheQueueClosesIsRefused(t *testing.T) {
	_, url := startServer(t)
	release := make(chan struct{})
	stub := keyedStub(t, release)
	b := startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-closed", "ctx-closed", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	if s := b.nextSteer(runOf(b, origin.TaskID)); s != nil { // the worker's decision, taken early
		t.Fatalf("nextSteer = %v on an empty queue", s)
	}
	late := sendSteer(t, c, origin, "too late")
	waitFor(t, 10*time.Second, "refusal", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	if n := steerNotices(t, url, origin.TaskID)[0]; n.Reason != lib.SteerReasonTaskEnding || n.EnvelopeID != late.EnvelopeID {
		t.Fatalf("notice = %+v, want refused task-ending", n)
	}
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || task.PostFinalDropped != 0 || len(stub.seen()) != 1 {
		t.Fatalf("state %s post-final %d requests %d", task.State, task.PostFinalDropped, len(stub.seen()))
	}
}

// Ruling: a follow-up turn sends nothing once the task is canceled, past its
// deadline, or finalized; the follow-up is refused task-ended exactly once,
// before the terminal. The check and the take share one critical section.
// The turn before's answer, which the worker still holds, is attached as the
// result ahead of that terminal (gh#2723 item 15), unless a finalize got
// there first and wrote its own.
func TestAPI_FollowUpTurnDoesNotSendAfterTheTaskStops(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, nil)
	b := startAPIBridge(t, url, stub, nil)
	expired, cancelExpired := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelExpired()
	cases := []struct {
		name    string
		prepare func(run *taskRun)
		ctx     context.Context
		state   lib.TaskState
		reason  string
		exact   bool // the whole reason, not a prefix: no turn is named
	}{
		{"canceled", func(run *taskRun) { run.canceled.Store(true) }, context.Background(), lib.StateCanceled, "reason: canceled-by-request", false},
		{"deadline-fired", func(run *taskRun) { run.deadlineHit.Store(true) }, context.Background(), lib.StateFailed, "reason: deadline-exceeded", false},
		{"deadline-passed", func(*taskRun) {}, expired, lib.StateFailed, "reason: deadline-exceeded", false},
		{"finalized", func(run *taskRun) { b.finalize(run, lib.StateFailed, shutdownReason, nil) }, context.Background(), lib.StateFailed, shutdownReason, false},
		// The bridge stopping before the send: the turn never left the
		// bridge, so the terminal does not name it, as the CLI's pre-spawn
		// gate does not.
		{"closing", func(*taskRun) { b.closing.Store(true) }, context.Background(), lib.StateFailed, shutdownReason, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			taskID := "task-api-nosend-" + tc.name
			run, steer := idleRun(t, b, taskID)
			if got := b.nextSteer(run); got != steer {
				t.Fatalf("nextSteer = %v, want the queued follow-up", got)
			}
			tc.prepare(run)
			defer b.closing.Store(false)
			if _, ok := b.apiTurn(run, tc.ctx, "a2a-ctx-"+taskID, "next", steer, 2, "turn 1's answer", apiTurnKey(run.origin.TaskID, steer)); ok {
				t.Fatal("a follow-up turn answered after the task stopped")
			}
			if n := len(stub.seen()); n != 0 {
				t.Fatalf("%d requests sent after the task stopped", n)
			}
			var final *lib.StatusUpdate
			for _, env := range replayEvents(t, url, taskID) {
				if lib.IsFinalStatus(env) {
					final = &lib.StatusUpdate{}
					_ = json.Unmarshal(env.Payload, final)
				}
			}
			if final == nil || final.Status.State != tc.state || final.Status.Message == nil ||
				!strings.HasPrefix(final.Status.Message.Parts[0].Text, tc.reason) ||
				(tc.exact && final.Status.Message.Parts[0].Text != tc.reason) {
				t.Fatalf("terminal %+v, want %s %q", final, tc.state, tc.reason)
			}
			ns := steerNotices(t, url, taskID)
			if len(ns) != 1 || ns[0].EnvelopeID != steer.EnvelopeID || ns[0].Reason != lib.SteerReasonTaskEnded ||
				ns[0].seq > finalSeq(t, url, taskID) {
				t.Fatalf("notices %+v, want the follow-up refused task-ended once, before the terminal", ns)
			}
			want := []string{"turn 1's answer"}
			if tc.name == "finalized" {
				want = []string{}
			}
			if got := artifactsNamed(t, url, taskID, lib.ArtifactResult); !slices.Equal(got, want) {
				t.Fatalf("result %q, want %q", got, want)
			}
		})
	}
	// Control: with nothing stopping it, the same call sends the turn under
	// the follow-up's key, and the follow-up leaves the queue.
	run, steer := idleRun(t, b, "task-api-nosend-control")
	text, ok := b.apiTurn(run, context.Background(), "a2a-ctx-control", "next", steer, 2, "turn 1's answer", apiTurnKey(run.origin.TaskID, steer))
	if !ok || text != "answer to next" {
		t.Fatalf("control: ok %v text %q", ok, text)
	}
	if calls := stub.seen(); len(calls) != 1 || calls[0].idempotency != "task-api-nosend-control/"+steer.EnvelopeID {
		t.Fatalf("control: calls %+v", calls)
	}
	run.mu.Lock()
	left := len(run.steers)
	run.mu.Unlock()
	if left != 0 {
		t.Fatalf("control: %d follow-ups still queued after the turn started", left)
	}
	b.finalize(run, lib.StateCompleted, "", nil)
}

// Ruling: a notice's state follows the working publish, not the activity
// state, so a notice between working and the activity store on the API
// executor does not fold the task back to submitted.
func TestNoticeState_FollowsTheWorkingPublish(t *testing.T) {
	_, url := startServer(t)
	b := startAPIBridge(t, url, newAPIStub(t, nil), nil)
	run, _ := idleRun(t, b, "task-notice-state")
	read := func() lib.TaskState {
		run.mu.Lock()
		defer run.mu.Unlock()
		return b.noticeStateLocked(run)
	}
	if got := read(); got != lib.StateSubmitted {
		t.Fatalf("before working: %s, want submitted", got)
	}
	if err := b.publishWorking(testCtx(t), run); err != nil {
		t.Fatal(err)
	}
	if run.act.Load() != nil {
		t.Fatal("the activity state is stored; the window under test is gone")
	}
	if got := read(); got != lib.StateWorking {
		t.Fatalf("after working, before the activity store: %s, want working", got)
	}
	b.finalize(run, lib.StateCompleted, "", nil)
}

// holdingStub is an API server whose first request holds until release is
// called or the request ends, so follow-ups arrive while the task runs;
// every later request answers at once. in is closed once the first request
// is in.
func holdingStub(t *testing.T) (stub *apiStub, in <-chan struct{}, release func()) {
	t.Helper()
	inCh, rel := make(chan struct{}), make(chan struct{})
	var inOnce, relOnce sync.Once
	var first atomic.Bool
	stub = newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if first.CompareAndSwap(false, true) {
			inOnce.Do(func() { close(inCh) })
			select {
			case <-rel:
			case <-r.Context().Done():
				return
			}
		}
		writeCompletion(w, c.sessionID, "answer to "+c.prompt)
	})
	release = func() { relOnce.Do(func() { close(rel) }) }
	t.Cleanup(release) // before the stub's Close, which waits for its handlers
	return stub, inCh, release
}

// A follow-up whose text is blank to Hermes is refused no-text when it
// arrives, never acked and then sent. Hermes refuses a turn whose text
// Python's str.strip() empties (400, "No user message found"), and that
// strips U+001C-U+001F, which Go's TrimSpace keeps; a text of NUL bytes
// alone survives both, and asks nothing. Queued, either would fail or waste
// the turn after turn 1's answer.
func TestAPI_BlankFollowUpIsRefusedNoText(t *testing.T) {
	_, url := startServer(t)
	stub, in, release := holdingStub(t)
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-blank", "ctx-blank", "long question")
	<-in
	blanks := []string{"\x00", "\x1f\x1c", " \x00\n\x1e\t", "　\x1d"}
	var ids []string
	for _, text := range blanks {
		ids = append(ids, sendSteer(t, c, origin, text).EnvelopeID)
	}
	waitFor(t, 10*time.Second, "four notices", func() bool { return len(steerNotices(t, url, origin.TaskID)) == len(blanks) })
	for i, n := range steerNotices(t, url, origin.TaskID) {
		if n.Steer != lib.SteerRefused || n.Reason != lib.SteerReasonNoText || n.EnvelopeID != ids[i] {
			t.Fatalf("notice for %q = %+v, want refused no-text", blanks[i], n)
		}
	}
	release()
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 1 {
		t.Fatalf("state %s, %d requests; want completed on the opening request alone", task.State, len(stub.seen()))
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("result %q", got)
	}
}

// heldVerifier holds the verify subject and never replies, closing got when
// the first check arrives: a Check against it blocks until its timeout or
// its context ends.
func heldVerifier(t *testing.T, url string) <-chan struct{} {
	t.Helper()
	nc, err := nats.Connect(url, nats.Name("cap-verifier-held"))
	if err != nil {
		t.Fatalf("held verifier connect: %v", err)
	}
	t.Cleanup(nc.Close)
	got := make(chan struct{})
	var once sync.Once
	if _, err := nc.QueueSubscribe(capability.VerifySubscribe, capability.VerifyQueue,
		func(*nats.Msg) { once.Do(func() { close(got) }) }); err != nil {
		t.Fatalf("held verifier subscribe: %v", err)
	}
	return got
}

// A shutdown between a turn's answer and its publication keeps the answer.
// The worker holds turn 1's answer across the follow-up's capability check;
// shutdownTasks, landing then, must not write bridge-shutdown over it. The
// answer is the result, the follow-up is refused task-ended, and the task
// completes. shutdownTasks is called by hand while the check is parked on a
// verifier that never answers, so the worker cannot finish first and hide
// the race; the bridge's own shutdown follows and ends the check.
func TestAPI_ShutdownWhileAnAnswerIsHeldKeepsTheAnswer(t *testing.T) {
	_, url := startServerNoVerifier(t)
	checked := heldVerifier(t, url)
	stub, in, release := holdingStub(t)
	b, stop := startBridgeConfig(t, Config{
		NATSURL: url, Executor: ExecutorAPI, APIURL: stub.srv.URL + "/v1/chat/completions", APIKey: testAPIKey,
		TaskDeadline: 20 * time.Second, KillGrace: 500 * time.Millisecond, Scope: capability.NamespaceScope(""),
		// The opening runs unchecked, so the one check the verifier sees
		// is the follow-up's.
		CapabilityOptional: true,
	}, nil)
	c := gatewayClient(t, url)
	const taskID = "task-api-held"
	origin, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-held", "corr-"+taskID,
		messagePayload(t, taskID, "ctx-held", "long question"), lib.WithTo(lib.Party{Session: "platform"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), origin); err != nil {
		t.Fatal(err)
	}
	<-in
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty, messagePayload(t, taskID, "ctx-held", "and the west"),
		lib.WithTo(lib.Party{Session: "platform"}),
		lib.WithAuthority(authorityFor(t, capability.Ref{Key: "root." + taskID, Revision: 1})))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), steer); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, taskID)) == 1 })
	release()
	select {
	case <-checked: // the worker holds turn 1's answer, parked in the follow-up's check
	case <-time.After(10 * time.Second):
		t.Fatal("the follow-up's capability check never reached the verifier")
	}
	b.closing.Store(true)
	b.shutdownTasks()
	stop()
	task := waitTerminal(t, c, taskID)
	if task.State != lib.StateCompleted {
		t.Fatalf("state %s (%q), want completed: the shutdown wrote over a finished answer", task.State, terminalText(t, url, taskID))
	}
	if got := artifactsNamed(t, url, taskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("result %q, want turn 1's answer", got)
	}
	ns := steerNotices(t, url, taskID)
	if len(ns) != 2 || ns[1].EnvelopeID != steer.EnvelopeID || ns[1].Reason != lib.SteerReasonTaskEnded ||
		ns[1].seq > finalSeq(t, url, taskID) {
		t.Fatalf("notices %+v, want the follow-up refused task-ended before the terminal", ns)
	}
	if n := len(stub.seen()); n != 1 {
		t.Fatalf("%d requests, want the opening one only", n)
	}
}

// steerQueueCapacity bounds the follow-ups a task runs in total, not the
// ones waiting at one moment: a thread that sends one follow-up per turn,
// each taken off the queue as its turn starts, still stops at the cap, and
// the next is refused queue-full.
func TestAPI_FollowUpsStopAtTheTaskCap(t *testing.T) {
	_, url := startServer(t)
	const turns = steerQueueCapacity + 1
	var started, released [turns + 1]chan struct{}
	for i := range started {
		started[i], released[i] = make(chan struct{}), make(chan struct{})
	}
	var n atomic.Int32
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		i := int(n.Add(1))
		if i <= turns {
			close(started[i])
			select {
			case <-released[i]:
			case <-r.Context().Done():
				return
			}
		}
		writeCompletion(w, c.sessionID, fmt.Sprintf("answer %d", i))
	})
	var once sync.Once
	t.Cleanup(func() {
		once.Do(func() {
			for i := 1; i <= turns; i++ {
				select {
				case <-released[i]:
				default:
					close(released[i])
				}
			}
		})
	})
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-cap", "ctx-cap", "q")
	for turn := 1; turn <= turns; turn++ {
		select {
		case <-started[turn]:
		case <-time.After(10 * time.Second):
			t.Fatalf("turn %d never started", turn)
		}
		steer := sendSteer(t, c, origin, fmt.Sprintf("follow-up %d", turn))
		waitFor(t, 10*time.Second, fmt.Sprintf("notice %d", turn), func() bool { return len(steerNotices(t, url, origin.TaskID)) == turn })
		got := steerNotices(t, url, origin.TaskID)[turn-1]
		want := lib.SteerNotice{Steer: lib.SteerQueued, EnvelopeID: steer.EnvelopeID}
		if turn > steerQueueCapacity {
			want = lib.SteerNotice{Steer: lib.SteerRefused, EnvelopeID: steer.EnvelopeID, Reason: lib.SteerReasonQueueFull}
		}
		if got.SteerNotice != want {
			t.Fatalf("follow-up %d (none waiting, %d taken): notice %+v, want %+v", turn, turn-1, got.SteerNotice, want)
		}
		close(released[turn])
	}
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted {
		t.Fatalf("state %s reason %q", task.State, terminalReason(t, task))
	}
	if got := len(stub.seen()); got != turns {
		t.Fatalf("%d turns ran, want the opening turn plus %d follow-ups", got, steerQueueCapacity)
	}
}

// A message whose text parts hold only blank runes asks nothing, whichever
// executor would carry it; one with any other rune is asked as it is.
func TestPromptFromMessage_BlankRunes(t *testing.T) {
	msg := func(texts ...string) json.RawMessage {
		parts := make([]lib.Part, 0, len(texts))
		for _, s := range texts {
			parts = append(parts, lib.Part{Kind: "text", Text: s})
		}
		raw, err := json.Marshal(lib.Message{Role: "user", MessageID: "m", Parts: parts})
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}
	for _, blank := range []string{"", " \t\n", "\x00", "\x1c\x1d\x1e\x1f", " 　\x00"} {
		if got, ok := promptFromMessage(msg(blank, blank)); ok {
			t.Errorf("parts %q: prompt %q, want nothing to ask", blank, got)
		}
	}
	if got, ok := promptFromMessage(msg("\x00", " a\x00 ")); !ok || got != " a\x00 " {
		t.Errorf("prompt %q, %v; want the one askable part as it is", got, ok)
	}
}

// countingVerifier holds the verify subject and never replies, counting the
// asks it is sent. One check against it asks once per capability.DefaultTimeout
// until its reach window (capability.DefaultReachWindow) is spent, so it
// blocks its caller for the window and sends asksPerSilentCheck asks.
func countingVerifier(t *testing.T, url string) *atomic.Int32 {
	t.Helper()
	nc, err := nats.Connect(url, nats.Name("cap-verifier-counting"))
	if err != nil {
		t.Fatalf("counting verifier connect: %v", err)
	}
	t.Cleanup(nc.Close)
	var n atomic.Int32
	if _, err := nc.QueueSubscribe(capability.VerifySubscribe, capability.VerifyQueue,
		func(*nats.Msg) { n.Add(1) }); err != nil {
		t.Fatalf("counting verifier subscribe: %v", err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return &n
}

// asksPerSilentCheck is how many asks one capability check sends a verifier
// that never answers: one per ask timeout, inside the reach window.
var asksPerSilentCheck = int32(capability.DefaultReachWindow / capability.DefaultTimeout)

// gh#2723 item 1: a turn boundary asks the verifier once per distinct
// capability, not once per queued follow-up. Four follow-ups carrying the
// task's one capability, behind a verifier that never answers, cost one
// check (its reach window) before turn 1's answer posts, not four; all four
// are refused capability on that one verdict.
func TestAPI_TurnBoundaryChecksEachCapabilityOnce(t *testing.T) {
	_, url := startServerNoVerifier(t)
	checks := countingVerifier(t, url)
	stub, in, release := holdingStub(t)
	startAPIBridge(t, url, stub, func(cfg *Config) {
		// The opening runs unchecked, so every check the verifier sees is
		// a follow-up's.
		cfg.CapabilityOptional = true
		cfg.TaskDeadline = time.Minute
	})
	c := gatewayClient(t, url)
	const taskID = "task-api-boundary"
	origin, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-boundary", "corr-"+taskID,
		messagePayload(t, taskID, "ctx-boundary", "long question"), lib.WithTo(lib.Party{Session: "platform"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), origin); err != nil {
		t.Fatal(err)
	}
	<-in
	auth := authorityFor(t, capability.Ref{Key: "root." + taskID, Revision: 1})
	const queued = 4
	for i := 0; i < queued; i++ {
		steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty,
			messagePayload(t, taskID, "ctx-boundary", fmt.Sprintf("follow-up %d", i)),
			lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(auth))
		if err != nil {
			t.Fatal(err)
		}
		if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), steer); err != nil {
			t.Fatal(err)
		}
	}
	waitFor(t, 10*time.Second, "all queued", func() bool { return len(steerNotices(t, url, taskID)) == queued })
	start := time.Now()
	release()
	var task *lib.Task
	waitFor(t, 3*capability.DefaultReachWindow, "terminal", func() bool {
		got, err := c.TasksGet(testCtx(t), "platform", taskID)
		if err != nil || !got.Final {
			return false
		}
		task = got
		return true
	})
	elapsed := time.Since(start)
	if n := checks.Load(); n != asksPerSilentCheck {
		t.Errorf("%d verifier asks at one boundary, want %d: one check for one distinct capability",
			n, asksPerSilentCheck)
	}
	if bound := capability.DefaultReachWindow + 3*time.Second; elapsed > bound {
		t.Errorf("turn 1's answer took %s to post, want under %s (one check's reach window)", elapsed, bound)
	}
	if task.State != lib.StateCompleted {
		t.Fatalf("state %s (%q), want completed", task.State, terminalText(t, url, taskID))
	}
	if got := artifactsNamed(t, url, taskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("result %q, want turn 1's answer", got)
	}
	ns := steerNotices(t, url, taskID)
	refused := 0
	for _, n := range ns[queued:] {
		if n.Steer == lib.SteerRefused && n.Reason == lib.SteerReasonCapability {
			refused++
		}
	}
	if refused != queued {
		t.Fatalf("notices %+v, want all %d follow-ups refused capability", ns, queued)
	}
}

// boundaryCancelMargin is how long past one ask's timeout the turn-boundary
// cancel test waits before counting asks: long enough for a second ask to
// have gone out had the check kept going.
const boundaryCancelMargin = 500 * time.Millisecond

// A cancel while a follow-up's capability is being checked at a turn boundary
// ends that check: the task reaches its terminal promptly rather than after
// the check's reach window, and the verifier is not asked again on behalf of a
// task that is over. Unlike a pending submission, whose cancel handleCancel
// finalizes at once, here the terminal waits on the worker, so a check that
// ignored the cancel would hold it for the whole window.
func TestAPI_ACancelDuringTheBoundaryCheckEndsIt(t *testing.T) {
	_, url := startServerNoVerifier(t)
	asks := countingVerifier(t, url)
	stub, in, release := holdingStub(t)
	startAPIBridge(t, url, stub, func(cfg *Config) {
		cfg.CapabilityOptional = true // the opening runs unchecked
		cfg.TaskDeadline = time.Minute
	})
	c := gatewayClient(t, url)
	const taskID = "task-api-boundary-cancel"
	origin, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-boundary-cancel", "corr-"+taskID,
		messagePayload(t, taskID, "ctx-boundary-cancel", "long question"), lib.WithTo(lib.Party{Session: "platform"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), origin); err != nil {
		t.Fatal(err)
	}
	<-in
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty,
		messagePayload(t, taskID, "ctx-boundary-cancel", "follow-up"),
		lib.WithTo(lib.Party{Session: "platform"}),
		lib.WithAuthority(authorityFor(t, capability.Ref{Key: "root." + taskID, Revision: 1})))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), steer); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, taskID)) == 1 })
	release()
	waitFor(t, capability.DefaultTimeout, "the boundary check's first ask", func() bool { return asks.Load() >= 1 })

	start := time.Now()
	cancelEnv, err := lib.NewCancelEnvelope(gatewayParty, origin.TaskID, origin.ContextID,
		origin.CorrelationID, lib.WithTo(lib.Party{Session: "platform"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), cancelEnv); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 3*capability.DefaultReachWindow, "terminal", func() bool {
		got, err := c.TasksGet(testCtx(t), "platform", taskID)
		return err == nil && got.Final
	})
	if elapsed := time.Since(start); elapsed >= capability.DefaultTimeout {
		t.Errorf("the terminal came %s after the cancel; the boundary check did not end", elapsed)
	}
	time.Sleep(capability.DefaultTimeout + boundaryCancelMargin)
	if n := asks.Load(); n != 1 {
		t.Errorf("the verifier was asked %d times; the boundary check kept asking after the cancel", n)
	}
}

// The verdict is cached for one turn boundary only: each follow-up that
// runs was checked at the boundary before its own turn, so a capability
// revoked between two turns stops the next one.
func TestAPI_EachFollowUpTurnIsCheckedAtItsOwnBoundary(t *testing.T) {
	_, url := startServer(t)
	nc, err := nats.Connect(url, nats.Name("cap-verifier-observer"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	var checks atomic.Int32
	if _, err := nc.Subscribe(capability.VerifySubscribe, func(*nats.Msg) { checks.Add(1) }); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	stub, in, release := holdingStub(t)
	startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-perboundary", "ctx-perboundary", "q")
	<-in
	const queued = 3
	for i := 0; i < queued; i++ {
		sendSteer(t, c, origin, fmt.Sprintf("f%d", i))
	}
	waitFor(t, 10*time.Second, "all queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == queued })
	release()
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 1+queued {
		t.Fatalf("state %s, %d requests; want completed on %d", task.State, len(stub.seen()), 1+queued)
	}
	// The opening's check, then one at each of the three boundaries.
	if n := checks.Load(); n != 1+queued {
		t.Fatalf("%d verifier checks, want %d: one per turn", n, 1+queued)
	}
}

// gh#2723 item 14: a turn answer whose publish fails is not lost. The
// follow-up after it does not run (refused task-ended), and the answer goes
// out as the result instead.
func TestAPI_FailedTurnPublishDeliversTheAnswerAsTheResult(t *testing.T) {
	_, url := startServer(t)
	stub, in, release := holdingStub(t)
	var calls atomic.Int32
	startAPIBridgeHooked(t, url, stub, nil, func(b *Bridge) {
		b.publishTurn = func(context.Context, *taskRun, string, string) error {
			calls.Add(1)
			return errors.New("injected turn publish failure")
		}
	}, func(net.Addr) bool { return true })
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-turnpub", "ctx-turnpub", "long question")
	<-in
	steer := sendSteer(t, c, origin, "and the west")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	release()
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted {
		t.Fatalf("state %s (%q), want completed with turn 1's answer", task.State, terminalReason(t, task))
	}
	if calls.Load() != 1 {
		t.Fatalf("%d turn publishes, want 1", calls.Load())
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("result %q, want turn 1's answer", got)
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 2 || ns[1].EnvelopeID != steer.EnvelopeID || ns[1].Reason != lib.SteerReasonTaskEnded {
		t.Fatalf("notices %+v, want the follow-up refused task-ended", ns)
	}
	if n := len(stub.seen()); n != 1 {
		t.Fatalf("%d requests, want the opening one only", n)
	}
}

// gh#2723 item 15: a cancel that lands after the worker chose the next
// follow-up, here while turn 1's answer is being published, ends the task
// canceled with that answer still attached as the result: a reader of the
// result does not lose an answer the task had in hand.
func TestAPI_CancelBeforeAFollowUpIsSentKeepsTheAnswer(t *testing.T) {
	_, url := startServer(t)
	stub, in, release := holdingStub(t)
	var c *lib.Client
	var origin *lib.Envelope
	ready := make(chan struct{})
	startAPIBridgeHooked(t, url, stub, nil, func(b *Bridge) {
		b.publishTurn = func(ctx context.Context, run *taskRun, artifactID, text string) error {
			<-ready
			publishCancel(t, c, origin)
			waitFor(t, 10*time.Second, "cancel seen", run.canceled.Load)
			return b.publishTextArtifact(ctx, run, artifactID, lib.ArtifactTurn, text)
		}
	}, func(net.Addr) bool { return true })
	c = gatewayClient(t, url)
	origin = submitIn(t, c, "task-api-cancelgap", "ctx-cancelgap", "long question")
	close(ready)
	<-in
	steer := sendSteer(t, c, origin, "and the west")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	release()
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCanceled {
		t.Fatalf("state %s (%q), want canceled", task.State, terminalReason(t, task))
	}
	if got := artifactsNamed(t, url, origin.TaskID, lib.ArtifactResult); !slices.Equal(got, []string{"answer to long question"}) {
		t.Fatalf("result %q, want turn 1's answer attached", got)
	}
	ns := steerNotices(t, url, origin.TaskID)
	if len(ns) != 2 || ns[1].EnvelopeID != steer.EnvelopeID || ns[1].Reason != lib.SteerReasonTaskEnded {
		t.Fatalf("notices %+v, want the follow-up refused task-ended", ns)
	}
	if n := len(stub.seen()); n != 1 {
		t.Fatalf("%d requests, want the opening one only", n)
	}
}

// gh#2723 item 2: a shutdown that ends a follow-up turn's request names
// that turn, whichever of shutdownTasks and the worker writes the terminal.
func TestAPI_ShutdownDuringAFollowUpTurnNamesTheTurn(t *testing.T) {
	_, url := startServer(t)
	release, gone := make(chan struct{}), make(chan struct{})
	var n atomic.Int32
	stub := newAPIStub(t, func(w http.ResponseWriter, r *http.Request, c apiCall) {
		if n.Add(1) == 1 {
			<-release
			writeCompletion(w, c.sessionID, "first")
			return
		}
		<-r.Context().Done() // turn 2 runs until the bridge ends the request
		close(gone)
	})
	_, stop := startAPIBridgeHooked(t, url, stub, func(cfg *Config) { cfg.TaskDeadline = 2 * time.Minute }, nil,
		func(net.Addr) bool { return true })
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-shutdown2", "ctx-shutdown2", "q")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "second")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	waitFor(t, 10*time.Second, "turn 2 in flight", func() bool { return len(stub.seen()) == 2 })
	stop()
	task := waitTerminal(t, c, origin.TaskID)
	if want := shutdownReason + "; turn: 2"; task.State != lib.StateFailed || terminalReason(t, task) != want {
		t.Fatalf("state %s reason %q, want failed %q", task.State, terminalReason(t, task), want)
	}
	select {
	case <-gone:
	case <-time.After(5 * time.Second):
		t.Fatal("turn 2's request outlived the shutdown")
	}
}

// gh#2723 item 4: the follow-up ids a run remembers for redelivery are
// bounded. Refused ones past seenRefusedCapacity are forgotten oldest
// first; a queued one is never forgotten, so its redelivery still runs no
// second turn.
func TestAPI_SeenFollowUpsAreBounded(t *testing.T) {
	_, url := startServer(t)
	stub, in, release := holdingStub(t)
	b := startAPIBridge(t, url, stub, nil)
	c := gatewayClient(t, url)
	origin := submitIn(t, c, "task-api-seen", "ctx-seen", "long question")
	<-in
	kept := sendSteer(t, c, origin, "and the west")
	const blanks = seenRefusedCapacity + 8
	for i := 0; i < blanks; i++ {
		sendSteer(t, c, origin, "\x00")
	}
	waitFor(t, 20*time.Second, "every notice", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1+blanks })
	run := runOf(b, origin.TaskID)
	run.mu.Lock()
	seen, refused, keptSeen := len(run.seenSteers), len(run.seenRefused), run.seenSteers[kept.EnvelopeID]
	run.mu.Unlock()
	if refused != seenRefusedCapacity || seen != seenRefusedCapacity+1 || !keptSeen {
		t.Fatalf("seen %d (refused %d, queued kept %v), want %d refused and the queued one",
			seen, refused, keptSeen, seenRefusedCapacity)
	}
	// The queued one redelivered: answered once already, so no notice.
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", origin.TaskID), kept); err != nil {
		t.Fatal(err)
	}
	release()
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
		t.Fatalf("state %s, %d requests; want completed on two", task.State, len(stub.seen()))
	}
	if n := len(steerNotices(t, url, origin.TaskID)); n != 1+blanks {
		t.Fatalf("%d notices, want %d: the redelivery answered again", n, 1+blanks)
	}
}

// A cancel between two turns keeps its canceled terminal when the copy of
// the previous answer it attaches as the result fails to publish: that
// answer is already on the stream as a turn, and a user's stop ends
// canceled (payload spec assertion 13). A result that is the only copy of
// the deliverable still ends the task failed when it cannot be published.
func TestAPI_CancelBetweenTurnsStaysCanceledWhenTheResultCopyFails(t *testing.T) {
	_, url := startServer(t)
	stub := newAPIStub(t, nil)
	b, _ := startAPIBridgeHooked(t, url, stub, nil, func(b *Bridge) {
		b.resultPublish = func(context.Context, *taskRun, string, []byte) error {
			return errors.New("injected result publish failure")
		}
	}, func(net.Addr) bool { return true })
	terminal := func(taskID string) *lib.StatusUpdate {
		t.Helper()
		var final *lib.StatusUpdate
		for _, env := range replayEvents(t, url, taskID) {
			if lib.IsFinalStatus(env) {
				final = &lib.StatusUpdate{}
				_ = json.Unmarshal(env.Payload, final)
			}
		}
		if final == nil || final.Status.Message == nil {
			t.Fatalf("no terminal with a message on %s", taskID)
		}
		return final
	}

	run, steer := idleRun(t, b, "task-api-copyfail")
	if got := b.nextSteer(run); got != steer {
		t.Fatalf("nextSteer = %v, want the queued follow-up", got)
	}
	run.canceled.Store(true)
	if _, ok := b.apiTurn(run, context.Background(), "a2a-ctx-copyfail", "next", steer, 2, "turn 1's answer", apiTurnKey(run.origin.TaskID, steer)); ok {
		t.Fatal("a follow-up turn answered after the cancel")
	}
	if final := terminal("task-api-copyfail"); final.Status.State != lib.StateCanceled ||
		final.Status.Message.Parts[0].Text != "reason: canceled-by-request" {
		t.Fatalf("terminal %s %q, want canceled canceled-by-request", final.Status.State, final.Status.Message.Parts[0].Text)
	}

	// Control: the deliverable's only copy failing still ends failed.
	only, _ := idleRun(t, b, "task-api-onlycopy")
	answer := "the answer"
	b.finalize(only, lib.StateCompleted, "", &answer)
	if final := terminal("task-api-onlycopy"); final.Status.State != lib.StateFailed ||
		!strings.HasPrefix(final.Status.Message.Parts[0].Text, "reason: bus-publish-failed at result") {
		t.Fatalf("terminal %s %q, want failed bus-publish-failed at result", final.Status.State, final.Status.Message.Parts[0].Text)
	}
	if n := len(stub.seen()); n != 0 {
		t.Fatalf("%d requests sent", n)
	}
}

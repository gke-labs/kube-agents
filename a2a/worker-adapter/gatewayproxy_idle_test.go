package workeradapter

import (
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func proxyWithIdle(t *testing.T, h http.Handler, idle time.Duration) string {
	t.Helper()
	up := httptest.NewServer(h)
	t.Cleanup(up.Close)
	p, err := StartGatewayProxyWith(up.URL, slog.New(slog.NewTextHandler(io.Discard, nil)), GatewayProxyOptions{StreamIdle: idle})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	return p.URL
}

// TestAStalledAnswerBreaksTheConnectionAfterTheIdleBound: the gateway sends
// headers and a chunk, then nothing. After StreamIdle the proxy breaks the
// connection, so the harness's read fails within the bound rather than at
// the task deadline.
func TestAStalledAnswerBreaksTheConnectionAfterTheIdleBound(t *testing.T) {
	release := make(chan struct{})
	t.Cleanup(func() { close(release) })
	proxy := proxyWithIdle(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, sseChunk)
		w.(http.Flusher).Flush()
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}), 300*time.Millisecond)
	client := &http.Client{Timeout: 10 * time.Second}
	start := time.Now()
	resp, err := client.Post(proxy+"/v1beta/models/m:streamGenerateContent", "application/json", strings.NewReader("{}"))
	if err == nil {
		_, err = io.ReadAll(resp.Body)
		resp.Body.Close()
	}
	took := time.Since(start)
	if err == nil {
		t.Fatal("the stalled answer read to a clean end; want the connection broken")
	}
	if took > 5*time.Second {
		t.Errorf("the break took %v; want it soon after the 300ms idle bound", took)
	}
}

// TestASteadyAnswerOutlastsTheIdleBound: chunks that keep coming, each well
// inside the bound, run longer than the bound in total and arrive whole.
func TestASteadyAnswerOutlastsTheIdleBound(t *testing.T) {
	proxy := proxyWithIdle(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for i := 0; i < 6; i++ {
			_, _ = io.WriteString(w, sseChunk)
			w.(http.Flusher).Flush()
			time.Sleep(100 * time.Millisecond)
		}
		_, _ = io.WriteString(w, sseFinish)
	}), 300*time.Millisecond)
	resp, err := http.Post(proxy+"/v1beta/models/m:streamGenerateContent", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	if err != nil || !strings.HasSuffix(string(b), sseFinish) {
		t.Errorf("read %d bytes, err %v; want the whole answer", len(b), err)
	}
}

// TestTheStreamIdleDefault: a zero StreamIdle means the default, the
// install's agents' stale-stream bound.
func TestTheStreamIdleDefault(t *testing.T) {
	if DefaultGatewayProxyStreamIdle != 120*time.Second {
		t.Errorf("default %v, want 120s", DefaultGatewayProxyStreamIdle)
	}
}

// timingLines waits briefly for n "model call" records and returns them: the
// proxy logs a call's line once its handler returns, just after the client
// has read the end.
func timingLines(t *testing.T, sink *syncBuffer, n int) []map[string]any {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		raw := sink.String()
		var out []map[string]any
		for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
			var rec map[string]any
			if json.Unmarshal([]byte(line), &rec) == nil && rec["msg"] == "gateway proxy: model call" {
				out = append(out, rec)
			}
		}
		if len(out) >= n || time.Now().After(deadline) {
			return out
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// TestEachModelCallLogsItsTiming: every generation call logs one line with
// its time to headers and first byte, its total, its bytes and whether the
// idle bound cut it (#9058), with the model route as its path and nothing
// from the query or the bodies. A token count logs no line.
func TestEachModelCallLogsItsTiming(t *testing.T) {
	release := make(chan struct{})
	t.Cleanup(func() { close(release) })
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		if strings.Contains(r.URL.Path, "limited") {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, `{"error":{"code":429}}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		if strings.Contains(r.URL.Path, "silent") {
			w.(http.Flusher).Flush()
			select {
			case <-release:
			case <-r.Context().Done():
			}
			return
		}
		_, _ = io.WriteString(w, sseChunk+sseFinish)
	}))
	t.Cleanup(up.Close)
	sink := &syncBuffer{}
	p, err := StartGatewayProxyWith(up.URL, slog.New(slog.NewJSONHandler(sink, nil)), GatewayProxyOptions{StreamIdle: 300 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	client := &http.Client{Timeout: 10 * time.Second}
	call := func(path string) {
		resp, err := client.Post(p.URL+path, "application/json", strings.NewReader(`{"contents":"prompt-text"}`))
		if err == nil {
			_, _ = io.ReadAll(resp.Body)
			resp.Body.Close()
		}
	}
	call("/v1beta/models/answers:streamGenerateContent?alt=sse&key=query-secret")
	call("/v1beta/models/answers:countTokens")
	call("/v1beta/models/silent:streamGenerateContent")
	call("/v1beta/models/limited:streamGenerateContent")

	got := timingLines(t, sink, 3)
	if len(got) != 3 {
		t.Fatalf("logged %d model call lines, want 3 (none for the token count): %v", len(got), got)
	}
	byPath := map[string]map[string]any{}
	for _, rec := range got {
		byPath[rec["path"].(string)] = rec
	}
	ok := byPath["/v1beta/models/answers:streamGenerateContent"]
	cut := byPath["/v1beta/models/silent:streamGenerateContent"]
	limited := byPath["/v1beta/models/limited:streamGenerateContent"]
	if limited == nil || limited["status"] != float64(429) || limited["headersMs"].(float64) < 0 || limited["idleCut"] != false {
		t.Errorf("the refused call logged %v, want its status and time to headers", limited)
	}
	if ok == nil || cut == nil {
		t.Fatalf("lines by path: %v", byPath)
	}
	if ok["path"] != "/v1beta/models/answers:streamGenerateContent" || ok["status"] != float64(200) || ok["idleCut"] != false ||
		ok["bytes"] != float64(len(sseChunk+sseFinish)) || ok["firstByteMs"].(float64) < 0 || ok["headersMs"].(float64) < 0 ||
		ok["totalMs"].(float64) < ok["firstByteMs"].(float64) {
		t.Errorf("the answered call logged %v", ok)
	}
	if cut["path"] != "/v1beta/models/silent:streamGenerateContent" || cut["idleCut"] != true || cut["firstByteMs"] != float64(-1) ||
		cut["bytes"] != float64(0) || cut["totalMs"].(float64) < 300 {
		t.Errorf("the cut call logged %v", cut)
	}
	all := sink.String()
	for _, leak := range []string{"query-secret", "prompt-text", "hello"} {
		if strings.Contains(all, leak) {
			t.Errorf("the log carries %q: %s", leak, all)
		}
	}
}

// TestAnAnswerCutShortUpstreamLogsHowItEnded: an answer whose stream the
// gateway ends mid-body, under the idle bound, logs the body error's class,
// the time of its last byte and the gateway's call ID, so the run's log can
// tell an upstream truncation from the idle cut and find the gateway's own
// line for the call (#9504). An ID that isn't a plain token is dropped, and
// nothing from the answer or the connection is logged.
func TestAnAnswerCutShortUpstreamLogsHowItEnded(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		if strings.Contains(r.URL.Path, "oddid") {
			w.Header().Set("X-Litellm-Call-Id", "not an id; answer-text")
		} else {
			w.Header().Set("X-Litellm-Call-Id", "3f2a9c1e-77b0-4d1a-9a52-0c6f0d1e2b3a")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Content-Length", "100000")
		_, _ = io.WriteString(w, sseChunk)
		w.(http.Flusher).Flush()
		conn, _, err := w.(http.Hijacker).Hijack()
		if err == nil {
			_ = conn.Close()
		}
	}))
	t.Cleanup(up.Close)
	sink := &syncBuffer{}
	p, err := StartGatewayProxyWith(up.URL, slog.New(slog.NewJSONHandler(sink, nil)), GatewayProxyOptions{StreamIdle: 10 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	client := &http.Client{Timeout: 10 * time.Second}
	for _, path := range []string{"/v1beta/models/truncated:streamGenerateContent", "/v1beta/models/oddid:streamGenerateContent"} {
		resp, err := client.Post(p.URL+path, "application/json", strings.NewReader(`{"contents":"prompt-text"}`))
		if err == nil {
			_, _ = io.ReadAll(resp.Body)
			resp.Body.Close()
		}
	}
	got := timingLines(t, sink, 2)
	if len(got) != 2 {
		t.Fatalf("logged %d model call lines, want 2: %v", len(got), got)
	}
	byPath := map[string]map[string]any{}
	for _, rec := range got {
		byPath[rec["path"].(string)] = rec
	}
	cut := byPath["/v1beta/models/truncated:streamGenerateContent"]
	if cut == nil || cut["idleCut"] != false || cut["bodyError"] != "unexpected EOF" ||
		cut["gatewayCallId"] != "3f2a9c1e-77b0-4d1a-9a52-0c6f0d1e2b3a" ||
		cut["bytes"] != float64(len(sseChunk)) || cut["lastByteMs"].(float64) < 0 {
		t.Errorf("the truncated call logged %v, want bodyError, gatewayCallId, lastByteMs and idleCut false", cut)
	}
	odd := byPath["/v1beta/models/oddid:streamGenerateContent"]
	if odd == nil || odd["gatewayCallId"] != nil {
		t.Errorf("a call ID that isn't a plain token was logged: %v", odd)
	}
	all := sink.String()
	for _, leak := range []string{"prompt-text", "answer-text", "127.0.0.1"} {
		if strings.Contains(all, leak) {
			t.Errorf("the log carries %q: %s", leak, all)
		}
	}
}

// TestTheProxysOwnBreaksLogTheirClass: when the proxy itself breaks an answer
// (one that ends without finishing, or carries an error event), the timing
// line says which, so it can't read as a clean call (#9504).
func TestTheProxysOwnBreaksLogTheirClass(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		switch {
		case strings.Contains(r.URL.Path, "unfinished"):
			_, _ = io.WriteString(w, sseChunk) // ends cleanly, with no finish reason
		case strings.Contains(r.URL.Path, "erroring"):
			_, _ = io.WriteString(w, "event: error\ndata: {\"error\":{\"code\":400,\"message\":\"answer-text\"}}\n\n")
		default:
			_, _ = io.WriteString(w, sseChunk+sseFinish)
		}
	}))
	t.Cleanup(up.Close)
	sink := &syncBuffer{}
	p, err := StartGatewayProxyWith(up.URL, slog.New(slog.NewJSONHandler(sink, nil)), GatewayProxyOptions{StreamIdle: 10 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	client := &http.Client{Timeout: 10 * time.Second}
	for _, name := range []string{"unfinished", "erroring", "finished"} {
		resp, err := client.Post(p.URL+"/v1beta/models/"+name+":streamGenerateContent", "application/json", strings.NewReader(`{}`))
		if err == nil {
			_, _ = io.ReadAll(resp.Body)
			resp.Body.Close()
		}
	}
	got := timingLines(t, sink, 3)
	byPath := map[string]map[string]any{}
	for _, rec := range got {
		byPath[rec["path"].(string)] = rec
	}
	for name, want := range map[string]any{"unfinished": "cut short", "erroring": "error event", "finished": nil} {
		rec := byPath["/v1beta/models/"+name+":streamGenerateContent"]
		if rec == nil || rec["bodyError"] != want || rec["idleCut"] != false {
			t.Errorf("%s logged %v, want bodyError %v and idleCut false", name, rec, want)
		}
	}
	if strings.Contains(sink.String(), "answer-text") {
		t.Errorf("the log carries the answer's text: %s", sink.String())
	}
}

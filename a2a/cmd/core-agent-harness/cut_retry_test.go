package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"iter"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/models"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// cutRetryUpstream is a Gemini endpoint whose first streamed answer is cut,
// as the worker's gateway proxy cuts an answer that stays silent past its
// idle bound: headers, then firstBody (maybe nothing), then the connection
// drops mid-stream. Every later call answers in full.
func cutRetryUpstream(t *testing.T, firstBody string) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		if calls.Add(1) == 1 {
			time.Sleep(20 * time.Millisecond) // past streamTurn's 10 ms bound
			conn, buf, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			_, _ = buf.WriteString("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
			if firstBody != "" {
				_, _ = buf.WriteString(strconv.FormatInt(int64(len(firstBody)), 16) + "\r\n" + firstBody + "\r\n")
			}
			_ = buf.Flush()
			_ = conn.Close()
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"answered\"}]},\"finishReason\":\"STOP\"}]}\n\n")
	}))
	t.Cleanup(up.Close)
	return up, &calls
}

// streamTurn builds the harness's model against up and streams one call,
// returning the text it yielded, the error it ended on, and what the harness
// wrote to stderr.
func streamTurn(t *testing.T, up *httptest.Server) (string, error, string) {
	t.Helper()
	return streamTurnVia(t, up.URL, "10")
}

// streamTurnVia is streamTurn against base, with idleMs as the proxy's idle
// bound the adapter would state (streamIdleEnv).
func streamTurnVia(t *testing.T, base, idleMs string) (string, error, string) {
	t.Helper()
	t.Setenv(streamIdleEnv, idleMs)
	for _, k := range []string{"GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_VERTEX_BASE_URL"} {
		t.Setenv(k, "")
	}
	t.Setenv("GOOGLE_GEMINI_BASE_URL", base)
	var stderr bytes.Buffer
	prevLog, prevBackoff := refusalLog, cutRetryBackoff
	refusalLog, cutRetryBackoff = &stderr, 10*time.Millisecond
	t.Cleanup(func() { refusalLog, cutRetryBackoff = prevLog, prevBackoff })
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	m, err := buildModel(ctx, "gemini-default", false)
	if err != nil {
		t.Fatal(err)
	}
	req := &adkmodel.LLMRequest{Model: "gemini-default", Contents: []*genai.Content{genai.NewContentFromText("ping", genai.RoleUser)}}
	var text strings.Builder
	var last error
	for resp, err := range m.GenerateContent(ctx, req, true) {
		if err != nil {
			last = err
			break
		}
		if resp != nil && resp.Partial && resp.Content != nil {
			for _, p := range resp.Content.Parts {
				text.WriteString(p.Text)
			}
		}
	}
	return text.String(), last, stderr.String()
}

var cutRetryStderrLine = regexp.MustCompile(`^` + regexp.QuoteMeta(coreagentwire.ModelCutRetryLogPrefix) + `[0-9]+ ms; retrying once\n$`)

// A streamed call cut before it sent anything, no sooner than the idle
// bound, is sent once more, and the turn goes on with the second answer
// (#9058). The bound here is 10 ms and the cut comes after 20, so it counts.
func TestACallCutBeforeAnyContentIsSentAgain(t *testing.T) {
	up, calls := cutRetryUpstream(t, "")
	text, err, stderr := streamTurn(t, up)
	if err != nil {
		t.Fatalf("the call failed: %v", err)
	}
	if n := calls.Load(); n != 2 {
		t.Errorf("the endpoint saw %d calls, want 2: the cut one and its retry", n)
	}
	if text != "answered" {
		t.Errorf("the turn read %q, want the retry's answer", text)
	}
	if !cutRetryStderrLine.MatchString(stderr) {
		t.Errorf("stderr %q, want the one retry line", stderr)
	}
}

// A call cut after it sent part of its answer is not sent again: that part
// has reached the turn already. The turn fails on the cut.
func TestACallCutAfterItsFirstChunkIsNotSentAgain(t *testing.T) {
	up, calls := cutRetryUpstream(t, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"part\"}]}}]}\n\n")
	_, err, stderr := streamTurn(t, up)
	if err == nil {
		t.Fatal("the call completed; want the cut's error")
	}
	if !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Errorf("err %v, want an unexpected EOF", err)
	}
	if n := calls.Load(); n != 1 {
		t.Errorf("the endpoint saw %d calls, want 1", n)
	}
	if stderr != "" {
		t.Errorf("stderr %q, want nothing", stderr)
	}
}

// A call that fails any other way is not sent again by the harness.
func TestACallThatFailsOtherwiseIsNotSentAgain(t *testing.T) {
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(w, `{"error":{"code":400,"message":"bad","status":"INVALID_ARGUMENT"}}`)
	}))
	t.Cleanup(up.Close)
	_, err, stderr := streamTurn(t, up)
	if err == nil {
		t.Fatal("the call completed; want its error")
	}
	if n := calls.Load(); n != 1 {
		t.Errorf("the endpoint saw %d calls, want 1", n)
	}
	if stderr != "" {
		t.Errorf("stderr %q, want nothing", stderr)
	}
}

// throughProxy is an upstream behind the worker's real gateway proxy, with a
// 200 ms idle bound; it returns the proxy's URL and the upstream's call count.
func throughProxy(t *testing.T, h func(n int32, w http.ResponseWriter, r *http.Request)) (string, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		h(calls.Add(1), w, r)
	}))
	t.Cleanup(up.Close)
	p, err := workeradapter.StartGatewayProxyWith(up.URL, slog.New(slog.NewTextHandler(io.Discard, nil)), workeradapter.GatewayProxyOptions{StreamIdle: 200 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	return p.URL, &calls
}

const answeredSSE = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"answered\"}]},\"finishReason\":\"STOP\"}]}\n\n"

// End to end through the proxy: an answer silent past the idle bound is cut
// by the proxy and sent once more.
func TestAnAnswerTheProxyCutsForSilenceIsSentAgain(t *testing.T) {
	proxy, calls := throughProxy(t, func(n int32, w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		if n == 1 {
			w.(http.Flusher).Flush()
			<-r.Context().Done()
			return
		}
		_, _ = io.WriteString(w, answeredSSE)
	})
	text, err, stderr := streamTurnVia(t, proxy, "200")
	if err != nil {
		t.Fatalf("the call failed: %v", err)
	}
	if n := calls.Load(); n != 2 || text != "answered" || !cutRetryStderrLine.MatchString(stderr) {
		t.Errorf("calls %d, text %q, stderr %q; want 2 calls, the retry's answer and the retry line", n, text, stderr)
	}
}

// End to end through the proxy: the answers the proxy breaks for carrying an
// error or ending short arrive before the idle bound and are not sent again.
// A deterministic error would repeat, and an in-stream rate limit would skip
// core-agent's retry budget.
func TestAnAnswerTheProxyBreaksForAnErrorIsNotSentAgain(t *testing.T) {
	for name, body := range map[string]string{
		"error event": "event: error\ndata: {\"error\":{\"code\":400,\"message\":\"context too long\"}}\n\n",
		"error chunk": "data: {\"error\":{\"code\":429,\"message\":\"quota\",\"status\":\"RESOURCE_EXHAUSTED\"}}\n\n",
		"empty":       "",
	} {
		t.Run(name, func(t *testing.T) {
			proxy, calls := throughProxy(t, func(n int32, w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, body)
			})
			_, err, stderr := streamTurnVia(t, proxy, "200")
			if err == nil {
				t.Fatal("the call completed; want its error")
			}
			if n := calls.Load(); n != 1 || stderr != "" {
				t.Errorf("calls %d, stderr %q; want 1 call and no retry line", n, stderr)
			}
		})
	}
}

// cutFakeLLM yields its scripted error after a pause, counting calls.
type cutFakeLLM struct {
	calls atomic.Int32
	err   error
	pause time.Duration
}

func (f *cutFakeLLM) Name() string { return "fake" }

func (f *cutFakeLLM) GenerateContent(ctx context.Context, _ *adkmodel.LLMRequest, _ bool) iter.Seq2[*adkmodel.LLMResponse, error] {
	return func(yield func(*adkmodel.LLMResponse, error) bool) {
		f.calls.Add(1)
		time.Sleep(f.pause)
		yield(nil, f.err)
	}
}

func drain(ctx context.Context, m adkmodel.LLM) error {
	var last error
	for _, err := range m.GenerateContent(ctx, &adkmodel.LLMRequest{}, true) {
		if err != nil {
			last = err
		}
	}
	return last
}

// A cut core-agent's own retry already answered (a RetryError around the
// EOF) is not sent a third time; a cut too soon for the idle bound, or an
// error that is not a cut, is not sent again.
func TestOnlyAnUnretriedCutAtTheIdleBoundIsSentAgain(t *testing.T) {
	prevLog := refusalLog
	refusalLog = io.Discard
	t.Cleanup(func() { refusalLog = prevLog })
	for name, tc := range map[string]struct {
		err   error
		pause time.Duration
	}{
		"retried by core-agent": {&models.RetryError{Outcome: "failed", Err: fmt.Errorf("gemini: %w", io.ErrUnexpectedEOF)}, 20 * time.Millisecond},
		"too soon":              {fmt.Errorf("gemini: %w", io.ErrUnexpectedEOF), 0},
		"not a cut":             {errors.New("gemini: Error 400, Status: INVALID_ARGUMENT"), 20 * time.Millisecond},
	} {
		f := &cutFakeLLM{err: tc.err, pause: tc.pause}
		if err := drain(context.Background(), cutRetry{LLM: f, minCut: 10 * time.Millisecond}); !errors.Is(err, tc.err) || f.calls.Load() != 1 {
			t.Errorf("%s: err %v after %d calls; want its error after 1 call", name, err, f.calls.Load())
		}
	}
}

// A turn canceled during the pause before the retry ends on the cut, without
// sending the call again.
func TestACanceledTurnIsNotSentAgain(t *testing.T) {
	prevLog, prevBackoff := refusalLog, cutRetryBackoff
	refusalLog, cutRetryBackoff = io.Discard, 10*time.Second
	t.Cleanup(func() { refusalLog, cutRetryBackoff = prevLog, prevBackoff })
	f := &cutFakeLLM{err: fmt.Errorf("gemini: %w", io.ErrUnexpectedEOF)}
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(50*time.Millisecond, cancel)
	start := time.Now()
	err := drain(ctx, cutRetry{LLM: f})
	if !errors.Is(err, io.ErrUnexpectedEOF) || f.calls.Load() != 1 || time.Since(start) > 5*time.Second {
		t.Errorf("err %v after %d calls in %v; want the cut after 1 call, soon after the cancel", err, f.calls.Load(), time.Since(start))
	}
}

// A turn canceled before the cut arrives writes no retry line and sends
// nothing again.
func TestACutAfterTheTurnWasCanceledIsNotRetried(t *testing.T) {
	var stderr bytes.Buffer
	prevLog := refusalLog
	refusalLog = &stderr
	t.Cleanup(func() { refusalLog = prevLog })
	f := &cutFakeLLM{err: fmt.Errorf("gemini: %w", io.ErrUnexpectedEOF), pause: 50 * time.Millisecond}
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(10*time.Millisecond, cancel)
	if err := drain(ctx, cutRetry{LLM: f}); !errors.Is(err, io.ErrUnexpectedEOF) || f.calls.Load() != 1 || stderr.Len() != 0 {
		t.Errorf("err %v after %d calls, stderr %q; want the cut after 1 call and no retry line", err, f.calls.Load(), stderr.String())
	}
}

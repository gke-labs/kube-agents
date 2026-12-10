package main

import (
	"bytes"
	"context"
	"errors"
	"io"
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

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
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
	for _, k := range []string{"GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_VERTEX_BASE_URL"} {
		t.Setenv(k, "")
	}
	t.Setenv("GOOGLE_GEMINI_BASE_URL", up.URL)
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

// A streamed call cut before it sent anything is sent once more, and the
// turn goes on with the second answer (#9058).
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

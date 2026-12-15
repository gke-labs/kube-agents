package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	cmgemini "github.com/go-steer/core-models/dialect/gemini"
	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// partialAnswer is a streamed answer that carried text and then ended, with
// no finish reason.
const partialAnswer = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]}}]}\n\n"

// fakeGemini records each call's path and key header and answers with body.
type fakeGemini struct {
	body  string
	mu    sync.Mutex
	paths []string
	keys  []string
}

func (f *fakeGemini) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	_, _ = io.ReadAll(r.Body)
	f.mu.Lock()
	f.paths = append(f.paths, r.URL.Path+"?"+r.URL.RawQuery)
	f.keys = append(f.keys, r.Header.Get("x-goog-api-key"))
	f.mu.Unlock()
	w.Header().Set("Content-Type", "text/event-stream")
	_, _ = io.WriteString(w, f.body)
}

// generate runs one streamed turn on buildModel's model, through the real
// core-agent provider and genai client, to gw through the adapter's real
// loopback gateway proxy, and returns the text and the error the stream
// ended with.
func generate(t *testing.T, gw *fakeGemini) (string, error) {
	t.Helper()
	return generateVia(t, gw, true)
}

// generateVia is generate with the adapter's proxy in front of the gateway,
// as every deployment has it, or without it, which shows what the harness's
// client does by itself with an answer the proxy would have stopped.
func generateVia(t *testing.T, gw *fakeGemini, proxied bool) (string, error) {
	t.Helper()
	up := httptest.NewServer(gw)
	t.Cleanup(up.Close)
	// What the adapter's builder leaves in the harness's environment: only
	// the proxy's URL (a2a/cmd/worker-adapter, startHarnessGateway).
	for _, k := range []string{"GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_VERTEX_BASE_URL"} {
		t.Setenv(k, "")
	}
	base := up.URL
	if proxied {
		proxy, err := workeradapter.StartGatewayProxy(up.URL, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = proxy.Close() })
		base = proxy.URL
	}
	t.Setenv("GOOGLE_GEMINI_BASE_URL", base)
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
		if resp != nil && resp.Content != nil && !resp.Partial {
			for _, p := range resp.Content.Parts {
				text.WriteString(p.Text)
			}
		}
	}
	return text.String(), last
}

// TestTheModelCallsTheBaseURLTheAdapterSets: buildModel's Gemini client, the
// real core-agent provider over the genai SDK, sends its call to
// GOOGLE_GEMINI_BASE_URL, the adapter's proxy, which admits its path and
// carries it to the gateway without the placeholder key, and the answer
// comes back.
func TestTheModelCallsTheBaseURLTheAdapterSets(t *testing.T) {
	gw := &fakeGemini{body: "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"pong\"}]},\"finishReason\":\"STOP\"}]}\n\n"}
	text, err := generate(t, gw)
	if err != nil {
		t.Fatal(err)
	}
	if text != "pong" {
		t.Errorf("text %q, want pong", text)
	}
	gw.mu.Lock()
	defer gw.mu.Unlock()
	if len(gw.paths) == 0 {
		t.Fatal("the fake gateway saw no call")
	}
	for i, p := range gw.paths {
		if !strings.HasPrefix(p, "/v1beta/models/gemini-default:streamGenerateContent?") {
			t.Errorf("call %d went to %q, want the proxy's streamGenerateContent path", i, p)
		}
		if gw.keys[i] != "" {
			t.Errorf("call %d reached the gateway with key %q; the proxy forwards none", i, gw.keys[i])
		}
	}
}

// TestAnAnswerThatEndsBadlyFailsTheTurn: through the adapter's proxy, a
// stream that ends cleanly before any finishReason, or that carries an error
// object, ends the turn in an error and not in the partial text. The proxy
// breaks the connection on either, so the error is an unexpected EOF: the
// proxy's doing, not the client's own reading of the answer.
func TestAnAnswerThatEndsBadlyFailsTheTurn(t *testing.T) {
	for name, body := range map[string]string{
		"cut before its finish": partialAnswer,
		"error in the stream":   partialAnswer + "data: {\"error\":{\"code\":500,\"message\":\"upstream\",\"status\":\"INTERNAL\"}}\n\n",
	} {
		t.Run(name, func(t *testing.T) {
			text, err := generate(t, &fakeGemini{body: body})
			if err == nil {
				t.Fatalf("the turn completed with %q; want an error", text)
			}
			if !errors.Is(err, io.ErrUnexpectedEOF) {
				t.Errorf("the turn ended in %v; want the unexpected EOF of the proxy's broken connection", err)
			}
		})
	}
}

// TestTheClientItselfFailsAnAnswerWithNoFinishReason: the harness's Gemini
// client (core-models) ends a streamed answer that carried content and then
// ended with no finish reason in gemini.ErrIncompleteStream, and reads
// FINISH_REASON_UNSPECIFIED as no finish reason. Without the proxy that is
// the only thing between a cut answer and a turn that completes on partial
// text. With the proxy, an answer whose last chunk says
// FINISH_REASON_UNSPECIFIED passes it (the proxy counts any finishReason as
// whole) and still fails here. The call is sent once: a stream that already
// yielded content is not sent again.
func TestTheClientItselfFailsAnAnswerWithNoFinishReason(t *testing.T) {
	unspecified := "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]},\"finishReason\":\"FINISH_REASON_UNSPECIFIED\"}]}\n\n"
	for name, tc := range map[string]struct {
		body    string
		proxied bool
	}{
		"cut before its finish, no proxy":         {partialAnswer, false},
		"an unspecified finish reason, no proxy":  {unspecified, false},
		"an unspecified finish reason, the proxy": {unspecified, true},
	} {
		t.Run(name, func(t *testing.T) {
			gw := &fakeGemini{body: tc.body}
			text, err := generateVia(t, gw, tc.proxied)
			if !errors.Is(err, cmgemini.ErrIncompleteStream) {
				t.Errorf("the turn ended with %q and %v; want gemini.ErrIncompleteStream", text, err)
			}
			if text != "" {
				t.Errorf("the turn kept %q as a whole answer", text)
			}
			if n := len(gw.paths); n != 1 {
				t.Errorf("the call was sent %d times; want once", n)
			}
		})
	}
	// The same answer with a real finish reason completes, with and without the proxy.
	whole := "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"whole\"}]},\"finishReason\":\"STOP\"}]}\n\n"
	for _, proxied := range []bool{false, true} {
		text, err := generateVia(t, &fakeGemini{body: whole}, proxied)
		if err != nil || text != "whole" {
			t.Errorf("proxied=%t: a whole answer ended with %q and %v", proxied, text, err)
		}
	}
}

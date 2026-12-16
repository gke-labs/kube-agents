package workeradapter

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const (
	sseChunk  = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"hi\"}]}}]}\n\n"
	sseFinish = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\" there\"}]},\"finishReason\":\"STOP\"}]}\n\n"
)

// TestAnAnswerThatEndsBadlyBreaksTheConnection: the proxy streams each
// answer through, and one that ends before it finished, or carries an
// error, ends in a broken connection (an error reading the body) rather
// than a clean end; a whole answer reads to a clean EOF, byte for byte.
// Non-2xx answers and countTokens pass unwatched.
func TestAnAnswerThatEndsBadlyBreaksTheConnection(t *testing.T) {
	for _, tc := range []struct {
		name, ctype, body, method string
		status                    int
		broken                    bool
	}{
		{name: "whole stream", ctype: "text/event-stream", body: sseChunk + sseFinish},
		{name: "whole stream, CRLF", ctype: "text/event-stream", body: strings.ReplaceAll(sseChunk+sseFinish, "\n", "\r\n")},
		{name: "whole stream then [DONE]", ctype: "text/event-stream", body: sseChunk + sseFinish + "data: [DONE]\n\n"},
		{name: "blocked prompt", ctype: "text/event-stream", body: "data: {\"promptFeedback\":{\"blockReason\":\"SAFETY\"}}\n\n"},
		{name: "cut before the finish", ctype: "text/event-stream", body: sseChunk, broken: true},
		{name: "last event not closed", ctype: "text/event-stream", body: sseChunk + strings.TrimSuffix(sseFinish, "\n"), broken: true},
		{name: "text after the finish", ctype: "text/event-stream", body: sseFinish + sseChunk, broken: true},
		{name: "error object", ctype: "text/event-stream", body: sseChunk + "data: {\"error\":{\"code\":500,\"message\":\"x\"}}\n\n" + sseFinish, broken: true},
		{name: "error beside a finish", ctype: "text/event-stream", body: "data: {\"candidates\":[{\"finishReason\":\"STOP\"}],\"error\":{\"message\":\"x\"}}\n\n", broken: true},
		{name: "event: error", ctype: "text/event-stream", body: sseChunk + "event: error\ndata: {}\n\n" + sseFinish, broken: true},
		{name: "event that doesn't parse", ctype: "text/event-stream", body: sseChunk + "data: {\"candidates\":[\n\n", broken: true},
		{name: "empty stream", ctype: "text/event-stream", body: "", broken: true},
		{name: "whole unary answer", ctype: "application/json", method: "generateContent", body: `{"candidates":[{"finishReason":"STOP"}]}`},
		{name: "unary answer with no finish", ctype: "application/json", method: "generateContent", body: `{"candidates":[{"content":{}}]}`, broken: true},
		{name: "countTokens", ctype: "application/json", method: "countTokens", body: `{"totalTokens":3}`},
		{name: "gateway error", ctype: "application/json", status: 500, body: `{"error":{"code":500}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", tc.ctype)
				if tc.status != 0 {
					w.WriteHeader(tc.status)
				}
				_, _ = io.WriteString(w, tc.body)
			}))
			t.Cleanup(up.Close)
			p := startProxyFor(t, up.URL)
			method := tc.method
			if method == "" {
				method = "streamGenerateContent"
			}
			resp, err := http.Post(p.URL+"/v1beta/models/m:"+method, "application/json", strings.NewReader("{}"))
			if err != nil {
				// The headers go out before the body is read
				// (headerFlusher), so even a broken answer gets a response.
				t.Fatal(err)
			}
			defer resp.Body.Close()
			b, err := io.ReadAll(resp.Body)
			if tc.broken {
				if err == nil {
					t.Errorf("read %q to a clean end; want the connection broken", b)
				}
				return
			}
			if err != nil || string(b) != tc.body {
				t.Errorf("read %q, err %v; want the answer byte for byte and a clean end", b, err)
			}
		})
	}
}

// TestABrokenAnswerIsBrokenAfterItsHeaders: an answer the check fails on its
// first read still reaches the harness as a response whose body breaks (an
// unexpected EOF), never as a connection closed before any response (a
// plain EOF), which a client may read as a call that never got through.
// ReverseProxy flushes the headers from a timer goroutine, which could
// lose the race to an answer the check fails on its first read, before any
// of it is passed on (#10003); the proxy now flushes them before the body is
// read. Both answers here fail on the first read: an empty stream, which
// lost the race most often, and an error in the same read as the text,
// which lost it rarely, hence the many calls.
func TestABrokenAnswerIsBrokenAfterItsHeaders(t *testing.T) {
	for name, body := range map[string]string{
		"empty stream": "",
		"error object": sseChunk + "data: {\"error\":{\"code\":500,\"message\":\"x\"}}\n\n",
	} {
		t.Run(name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, body)
			}))
			t.Cleanup(up.Close)
			p := startProxyFor(t, up.URL)
			client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
			for i := range 1000 {
				resp, err := client.Post(p.URL+"/v1beta/models/m:streamGenerateContent?alt=sse", "application/json", strings.NewReader("{}"))
				if err != nil {
					t.Fatalf("call %d: %v; want a response whose body breaks", i, err)
				}
				_, err = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if !errors.Is(err, io.ErrUnexpectedEOF) {
					t.Fatalf("call %d: body read ended in %v; want an unexpected EOF", i, err)
				}
			}
		})
	}
}

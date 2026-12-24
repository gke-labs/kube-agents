// Copyright 2026 The Kubernetes Authors.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func newTestProxy(t *testing.T, upstreamURL, cacheFile, modeFile string) *replayProxy {
	t.Helper()
	return newReplayProxy(config{
		inferenceURL: upstreamURL,
		cacheFile:    cacheFile,
		modeFile:     modeFile,
		pollInterval: 20 * time.Millisecond,
		streamDelay:  0,
		timeout:      5 * time.Second,
	}, log.New(io.Discard, "", 0))
}

func TestCanonicalHashing(t *testing.T) {
	t.Parallel()

	bodyA, err := parseJSONObject([]byte(`{
		"model": "gemini-2.5",
		"temperature": 0.2,
		"messages": [
			{"role": "user", "content": "hello", "timestamp": "2026-01-01T00:00:00Z"}
		]
	}`))
	if err != nil {
		t.Fatalf("parse bodyA: %v", err)
	}
	bodyB, err := parseJSONObject([]byte(`{
		"messages": [
			{"timestamp": "2026-12-24T12:34:56Z", "content": "hello", "role": "user"}
		],
		"temperature": 0.2,
		"model": "gemini-2.5"
	}`))
	if err != nil {
		t.Fatalf("parse bodyB: %v", err)
	}

	hashA, err := getRequestHash(bodyA)
	if err != nil {
		t.Fatalf("hashA: %v", err)
	}
	hashB, err := getRequestHash(bodyB)
	if err != nil {
		t.Fatalf("hashB: %v", err)
	}
	if hashA != hashB {
		t.Fatalf("expected identical hashes for key-reordered / timestamp-differing bodies, got %s vs %s", hashA, hashB)
	}

	// Verify input object was not mutated.
	rawMsgs, _ := bodyA.getASCII("messages")
	msgs := rawMsgs.([]any)
	msg0 := msgs[0].(*jsonObject)
	if _, ok := msg0.getASCII("timestamp"); !ok {
		t.Fatal("getRequestHash mutated input body by stripping timestamp")
	}

	bodyDifferent, err := parseJSONObject([]byte(`{
		"model": "gemini-2.5",
		"messages": [{"role": "user", "content": "goodbye"}]
	}`))
	if err != nil {
		t.Fatalf("parse bodyDifferent: %v", err)
	}
	hashDiff, err := getRequestHash(bodyDifferent)
	if err != nil {
		t.Fatalf("hashDiff: %v", err)
	}
	if hashDiff == hashA {
		t.Fatal("expected different hash for different message content")
	}

	// Verify byte-for-byte SHA-256 parity with Python's json.dumps(..., sort_keys=True),
	// including default separators (", ", ": "), ensure_ascii=True (DEL 0x7f, BMP, surrogate pairs),
	// and Python number canonicalization (0.20 -> 0.2, 1e-5 -> 1e-05, 1e2 -> 100.0, -0 -> 0).
	pythonParityBody, err := parseJSONObject([]byte(`{
		"model": "gemini-2.5",
		"temperature": 0.20,
		"eps": 1e-5,
		"small": 1e-7,
		"hundred": 1e2,
		"million": 1000000.0,
		"neg_zero": -0,
		"messages": [{"role": "user", "content": "café \u007f 🚀", "timestamp": "2026-12-24T00:00:00Z"}]
	}`))
	if err != nil {
		t.Fatalf("parse pythonParityBody: %v", err)
	}
	gotParity, err := getRequestHash(pythonParityBody)
	if err != nil {
		t.Fatalf("getRequestHash parity: %v", err)
	}
	const wantPythonHash = "2aead7c9add45b0352763cee7a560b08c8ef073fd49a4819a62a68541405bfd0"
	if gotParity != wantPythonHash {
		t.Fatalf("Python parity hash = %s, want %s", gotParity, wantPythonHash)
	}

	// Verify lone UTF-16 surrogates do not collide on U+FFFD and match Python's json.dumps.
	loneHigh, err := parseJSONObject([]byte(`{"s":"\ud800"}`))
	if err != nil {
		t.Fatalf("parse loneHigh: %v", err)
	}
	loneLow, err := parseJSONObject([]byte(`{"s":"\udc00"}`))
	if err != nil {
		t.Fatalf("parse loneLow: %v", err)
	}
	hashHigh, err := getRequestHash(loneHigh)
	if err != nil {
		t.Fatalf("hashHigh: %v", err)
	}
	hashLow, err := getRequestHash(loneLow)
	if err != nil {
		t.Fatalf("hashLow: %v", err)
	}
	if !strings.HasPrefix(hashHigh, "19def43ee48c") {
		t.Fatalf("lone high surrogate hash = %s, want prefix 19def43ee48c", hashHigh)
	}
	if !strings.HasPrefix(hashLow, "08ac4335275b") {
		t.Fatalf("lone low surrogate hash = %s, want prefix 08ac4335275b", hashLow)
	}

	// Verify overflow floats match Python's Infinity / -Infinity.
	infBody, err := parseJSONObject([]byte(`{"big":1e999,"neg":-1e999}`))
	if err != nil {
		t.Fatalf("parse infBody: %v", err)
	}
	if _, err := getRequestHash(infBody); err != nil {
		t.Fatalf("getRequestHash overflow float: %v", err)
	}
}

func TestModeFileHotReload(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")

	// Missing mode file starts in default "off".
	p := newTestProxy(t, "http://127.0.0.1:1", cacheFile, modeFile)
	if got := p.currentMode(); got != modeOff {
		t.Fatalf("initial mode = %q, want %q", got, modeOff)
	}

	// Create valid mode file with mixed case and whitespace.
	if err := os.WriteFile(modeFile, []byte("  ON \n"), 0o644); err != nil {
		t.Fatalf("write mode file: %v", err)
	}
	p.loadMode()
	if got := p.currentMode(); got != modeOn {
		t.Fatalf("reloaded mode = %q, want %q", got, modeOn)
	}

	// Invalid mode value keeps current mode.
	future := time.Now().Add(2 * time.Second)
	if err := os.WriteFile(modeFile, []byte("invalid-mode\n"), 0o644); err != nil {
		t.Fatalf("write invalid mode: %v", err)
	}
	if err := os.Chtimes(modeFile, future, future); err != nil {
		t.Fatalf("chtimes invalid mode: %v", err)
	}
	p.loadMode()
	if got := p.currentMode(); got != modeOn {
		t.Fatalf("mode after invalid value = %q, want %q", got, modeOn)
	}

	// Background watcher picks up transition back to "off".
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	p.startModeWatcher(ctx)

	later := future.Add(2 * time.Second)
	if err := os.WriteFile(modeFile, []byte("off"), 0o644); err != nil {
		t.Fatalf("write off mode: %v", err)
	}
	if err := os.Chtimes(modeFile, later, later); err != nil {
		t.Fatalf("chtimes off mode: %v", err)
	}

	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if p.currentMode() == modeOff {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("mode watcher did not reload mode to %q, still %q", modeOff, p.currentMode())
}

func TestModeSnapshotPerRequest(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("off"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	started := make(chan struct{})
	release := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		close(started)
		<-release
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"cmpl-1"}`)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	done := make(chan *http.Response, 1)
	go func() {
		resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"m","messages":[{"role":"user","content":"hi"}]}`))
		if err != nil {
			t.Errorf("post: %v", err)
			done <- nil
			return
		}
		done <- resp
	}()

	<-started
	// Flip mode to "on" while request is in flight; in-flight request was snapshotted as "off".
	future := time.Now().Add(2 * time.Second)
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode on: %v", err)
	}
	if err := os.Chtimes(modeFile, future, future); err != nil {
		t.Fatalf("chtimes: %v", err)
	}
	p.loadMode()
	close(release)

	resp := <-done
	if resp == nil {
		t.Fatal("nil response")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	// Because the request started in "off" mode, nothing should have been recorded.
	p.cacheMu.RLock()
	size := len(p.cache)
	p.cacheMu.RUnlock()
	if size != 0 {
		t.Fatalf("cache size = %d, want 0 (mode was snapshotted as off)", size)
	}
}

func TestCompletionCacheHitMissAndPersistence(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "nested", "replay_cache.json")
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	var calls atomic.Int32
	var forwardedBody string
	var sawHopByHop bool
	var sawCustomHeader string

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		raw, _ := io.ReadAll(r.Body)
		forwardedBody = string(raw)
		if r.Header.Get("Connection") != "" {
			sawHopByHop = true
		}
		sawCustomHeader = r.Header.Get("X-Trace-Id")
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"cmpl-123","choices":[{"message":{"content":"cached answer"}}]}`)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	reqBody1 := `{"model":"gemini","messages":[{"role":"user","content":"ping","timestamp":"2026-01-01T00:00:00Z"}]}`
	req1, _ := http.NewRequest(http.MethodPost, srv.URL+"/v1/chat/completions", strings.NewReader(reqBody1))
	req1.Header.Set("Content-Type", "application/json")
	req1.Header.Set("X-Trace-Id", "trace-42")
	req1.Header.Set("Connection", "keep-alive")
	resp1, err := http.DefaultClient.Do(req1)
	if err != nil {
		t.Fatalf("first request: %v", err)
	}
	body1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	if resp1.StatusCode != http.StatusOK {
		t.Fatalf("first status = %d, want 200", resp1.StatusCode)
	}
	if calls.Load() != 1 {
		t.Fatalf("upstream calls = %d, want 1", calls.Load())
	}
	if !strings.Contains(forwardedBody, `"timestamp":"2026-01-01T00:00:00Z"`) {
		t.Fatalf("forwarded body did not preserve original timestamp: %s", forwardedBody)
	}
	if sawHopByHop {
		t.Fatal("hop-by-hop Connection header was forwarded upstream")
	}
	if sawCustomHeader != "trace-42" {
		t.Fatalf("X-Trace-Id = %q, want trace-42", sawCustomHeader)
	}

	// Second request with different timestamp should hit cache without calling upstream.
	reqBody2 := `{"messages":[{"timestamp":"2026-12-24T99:99:99Z","content":"ping","role":"user"}],"model":"gemini"}`
	resp2, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(reqBody2))
	if err != nil {
		t.Fatalf("second request: %v", err)
	}
	body2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("second status = %d, want 200", resp2.StatusCode)
	}
	if calls.Load() != 1 {
		t.Fatalf("upstream calls after cache hit = %d, want 1", calls.Load())
	}
	if string(body2) != string(body1) {
		t.Fatalf("replayed body mismatch: got %s, want %s", body2, body1)
	}

	// Verify cache persisted to disk and no .tmp file remains.
	if _, err := os.Stat(cacheFile + cacheTmpSuffix); !os.IsNotExist(err) {
		t.Fatalf("expected tmp file to be renamed away, stat err = %v", err)
	}

	// Reload into a fresh proxy instance (simulating restart) and verify cache hit without upstream.
	p2 := newTestProxy(t, "http://127.0.0.1:1", cacheFile, modeFile)
	srv2 := httptest.NewServer(p2.Handler())
	defer srv2.Close()

	resp3, err := http.Post(srv2.URL+"/v1/chat/completions", "application/json", strings.NewReader(reqBody2))
	if err != nil {
		t.Fatalf("reloaded proxy request: %v", err)
	}
	body3, _ := io.ReadAll(resp3.Body)
	resp3.Body.Close()
	if resp3.StatusCode != http.StatusOK {
		t.Fatalf("reloaded status = %d, want 200", resp3.StatusCode)
	}
	var compact1, compact3 bytes.Buffer
	if err := json.Compact(&compact1, body1); err != nil {
		t.Fatalf("compact body1: %v", err)
	}
	if err := json.Compact(&compact3, body3); err != nil {
		t.Fatalf("compact body3: %v", err)
	}
	if compact3.String() != compact1.String() {
		t.Fatalf("reloaded body mismatch: got %s, want %s", compact3.String(), compact1.String())
	}
}

func TestStreamCacheHitMiss(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	var calls atomic.Int32
	ssePayload := "data: {\"chunk\":1}\n\ndata: {\"chunk\":2}\n\ndata: [DONE]\n"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, ssePayload)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	reqBody := `{"model":"gemini","stream":true,"messages":[{"role":"user","content":"stream me"}]}`
	resp1, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(reqBody))
	if err != nil {
		t.Fatalf("first stream request: %v", err)
	}
	got1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	if resp1.StatusCode != http.StatusOK {
		t.Fatalf("first stream status = %d, want 200", resp1.StatusCode)
	}
	if !strings.HasPrefix(resp1.Header.Get("Content-Type"), "text/event-stream") {
		t.Fatalf("first Content-Type = %q, want text/event-stream", resp1.Header.Get("Content-Type"))
	}
	if string(got1) != ssePayload {
		t.Fatalf("first stream body = %q, want %q", string(got1), ssePayload)
	}

	// Second request hits cache and replays identical SSE lines.
	resp2, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(reqBody))
	if err != nil {
		t.Fatalf("second stream request: %v", err)
	}
	got2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("second stream status = %d, want 200", resp2.StatusCode)
	}
	if calls.Load() != 1 {
		t.Fatalf("upstream calls = %d, want 1", calls.Load())
	}
	if string(got2) != ssePayload {
		t.Fatalf("replayed stream body = %q, want %q", string(got2), ssePayload)
	}
}

func TestOffModePassthroughDoesNotRecord(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("off"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true}`)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	reqBody := `{"model":"gemini","messages":[{"role":"user","content":"hello"}]}`
	for i := range 2 {
		resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(reqBody))
		if err != nil {
			t.Fatalf("request %d: %v", i, err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("request %d status = %d, want 200", i, resp.StatusCode)
		}
	}
	if calls.Load() != 2 {
		t.Fatalf("upstream calls = %d, want 2", calls.Load())
	}
	if _, err := os.Stat(cacheFile); !os.IsNotExist(err) {
		t.Fatalf("expected no cache file in off mode, stat err = %v", err)
	}
}

func TestErrorAndNon200Handling(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("X-Upstream-Err", "rate-limit")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"error":"slow down"}`)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	// 1. Non-object JSON body returns 400.
	for _, invalid := range []string{`[1,2,3]`, `"just a string"`, `null`, `not-json`} {
		resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(invalid))
		if err != nil {
			t.Fatalf("post %q: %v", invalid, err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest {
			t.Fatalf("body %q status = %d, want 400", invalid, resp.StatusCode)
		}
	}

	// 2. Non-200 upstream response is passed through and NOT cached.
	resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"m"}`))
	if err != nil {
		t.Fatalf("post non-200: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429", resp.StatusCode)
	}
	if resp.Header.Get("X-Upstream-Err") != "rate-limit" {
		t.Fatalf("X-Upstream-Err = %q, want rate-limit", resp.Header.Get("X-Upstream-Err"))
	}
	if string(body) != `{"error":"slow down"}` {
		t.Fatalf("body = %q, want error payload", string(body))
	}
	p.cacheMu.RLock()
	cacheSize := len(p.cache)
	p.cacheMu.RUnlock()
	if cacheSize != 0 {
		t.Fatalf("non-200 response should not be cached, cache size = %d", cacheSize)
	}

	// 3. Unreachable upstream returns 502 (deterministic failing RoundTripper, no freed-port race).
	pDown := newTestProxy(t, "http://upstream.invalid", cacheFile, modeFile)
	pDown.client.Transport = roundTripFunc(func(*http.Request) (*http.Response, error) {
		return nil, errors.New("dial tcp: connection refused")
	})
	srvDown := httptest.NewServer(pDown.Handler())
	defer srvDown.Close()

	resp502, err := http.Post(srvDown.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"m"}`))
	if err != nil {
		t.Fatalf("post 502: %v", err)
	}
	resp502.Body.Close()
	if resp502.StatusCode != http.StatusBadGateway {
		t.Fatalf("unreachable upstream status = %d, want 502", resp502.StatusCode)
	}

	// 4. Upstream 3xx redirect is passed through unchanged and not followed or cached.
	redirectUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Location", "http://example.invalid/redirected")
		w.WriteHeader(http.StatusFound)
	}))
	defer redirectUpstream.Close()

	pRedir := newTestProxy(t, redirectUpstream.URL, cacheFile, modeFile)
	srvRedir := httptest.NewServer(pRedir.Handler())
	defer srvRedir.Close()

	noFollow := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	resp302, err := noFollow.Post(srvRedir.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"m"}`))
	if err != nil {
		t.Fatalf("post 302: %v", err)
	}
	resp302.Body.Close()
	if resp302.StatusCode != http.StatusFound {
		t.Fatalf("redirect status = %d, want 302", resp302.StatusCode)
	}
	if got := resp302.Header.Get("Location"); got != "http://example.invalid/redirected" {
		t.Fatalf("Location = %q, want http://example.invalid/redirected", got)
	}
}

func TestStreamReadTimeoutAbortsWithoutCaching(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	release := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "data: {\"chunk\":1}\n")
		if f, ok := w.(http.Flusher); ok {
			f.Flush()
		}
		<-release
	}))
	defer func() {
		close(release)
		upstream.Close()
	}()

	p := newReplayProxy(config{
		inferenceURL: upstream.URL,
		cacheFile:    cacheFile,
		modeFile:     modeFile,
		pollInterval: 20 * time.Millisecond,
		streamDelay:  0,
		timeout:      100 * time.Millisecond,
	}, log.New(io.Discard, "", 0))
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"m","stream":true,"messages":[{"role":"user","content":"stall"}]}`))
	if err != nil {
		t.Fatalf("post stalled stream: %v", err)
	}
	got, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(got), `data: {"chunk":1}`) {
		t.Fatalf("expected initial chunk before timeout, got %q", string(got))
	}
	p.cacheMu.RLock()
	size := len(p.cache)
	p.cacheMu.RUnlock()
	if size != 0 {
		t.Fatalf("stalled partial stream must not be cached, cache size = %d", size)
	}
}

func TestMalformedCacheFileStartsEmpty(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(cacheFile, []byte("{not valid json"), 0o644); err != nil {
		t.Fatalf("write malformed cache: %v", err)
	}
	p := newTestProxy(t, "http://127.0.0.1:1", cacheFile, filepath.Join(dir, "mode"))
	p.cacheMu.RLock()
	size := len(p.cache)
	p.cacheMu.RUnlock()
	if size != 0 {
		t.Fatalf("cache size = %d, want 0", size)
	}
}

func TestAdminModeAndFallbackRoutes(t *testing.T) {
	t.Parallel()

	dir := t.TempDir()
	modeFile := filepath.Join(dir, "mode")
	cacheFile := filepath.Join(dir, "cache.json")
	if err := os.WriteFile(modeFile, []byte("on"), 0o644); err != nil {
		t.Fatalf("write mode: %v", err)
	}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("X-Echo-Method", r.Method)
		w.Header().Set("X-Echo-Path", r.URL.Path)
		w.Header().Set("X-Echo-Query", r.URL.RawQuery)
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write(body)
	}))
	defer upstream.Close()

	p := newTestProxy(t, upstream.URL, cacheFile, modeFile)
	srv := httptest.NewServer(p.Handler())
	defer srv.Close()

	// Admin endpoint.
	adminResp, err := http.Get(srv.URL + "/admin/mode")
	if err != nil {
		t.Fatalf("GET /admin/mode: %v", err)
	}
	defer adminResp.Body.Close()
	if adminResp.StatusCode != http.StatusOK {
		t.Fatalf("/admin/mode status = %d, want 200", adminResp.StatusCode)
	}
	var status adminModeResponse
	if err := json.NewDecoder(adminResp.Body).Decode(&status); err != nil {
		t.Fatalf("decode /admin/mode: %v", err)
	}
	if status.Mode != modeOn || status.CacheSize != 0 || len(status.ValidModes) != 2 || status.ValidModes[0] != modeOff || status.ValidModes[1] != modeOn {
		t.Fatalf("unexpected /admin/mode payload: %+v", status)
	}

	// Fallback methods with query params and body.
	for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPut, http.MethodDelete} {
		var bodyReader io.Reader
		if method == http.MethodPost || method == http.MethodPut {
			bodyReader = bytes.NewBufferString("payload-" + method)
		}
		req, err := http.NewRequest(method, srv.URL+"/v1/models/test?limit=5&filter=all", bodyReader)
		if err != nil {
			t.Fatalf("new request %s: %v", method, err)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("do %s: %v", method, err)
		}
		gotBody, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusCreated {
			t.Fatalf("%s status = %d, want 201", method, resp.StatusCode)
		}
		if resp.Header.Get("X-Echo-Method") != method {
			t.Fatalf("%s echoed method = %q", method, resp.Header.Get("X-Echo-Method"))
		}
		if resp.Header.Get("X-Echo-Path") != "/v1/models/test" {
			t.Fatalf("%s echoed path = %q", method, resp.Header.Get("X-Echo-Path"))
		}
		if resp.Header.Get("X-Echo-Query") != "limit=5&filter=all" {
			t.Fatalf("%s echoed query = %q", method, resp.Header.Get("X-Echo-Query"))
		}
		if (method == http.MethodPost || method == http.MethodPut) && string(gotBody) != "payload-"+method {
			t.Fatalf("%s echoed body = %q", method, string(gotBody))
		}
	}
}

// Copyright 2026 Google LLC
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
	"context"
	"encoding/pem"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// No test here sleeps or waits on a clock. A run ends on its request limit
// (maxRequests) or on a context the test cancels once a channel has told it
// the state it waits for is reached; the run's own duration is an hour, far
// past any of them. Waits between attempts go to a waitRecorder, which
// returns at once.

// waitRecorder stands in for config.wait: it records the waits asked for and
// returns without waiting, with the context's error once that has ended.
type waitRecorder struct {
	mu    sync.Mutex
	waits []time.Duration
}

func (r *waitRecorder) wait(ctx context.Context, d time.Duration) error {
	r.mu.Lock()
	r.waits = append(r.waits, d)
	r.mu.Unlock()
	return ctx.Err()
}

func (r *waitRecorder) recorded() []time.Duration {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]time.Duration(nil), r.waits...)
}

func testConfig(baseURL string, waits *waitRecorder) config {
	return config{
		baseURL:       baseURL,
		paths:         []string{"/api/v1/pods?limit=500"},
		workers:       1,
		duration:      time.Hour,
		maxRetries:    10,
		retryAfterCap: 5 * time.Second,
		wait:          waits.wait,
	}
}

// proxyRefusalBody is a 429 Status as k8s-api-proxy writes its own, and
// upstreamRefusalBody one as the API server's priority and fairness does.
const (
	proxyRefusalBody    = `{"kind":"Status","apiVersion":"v1","status":"Failure","message":"kube-proxy rejected request: too many requests in flight; retry","reason":"TooManyRequests","code":429}`
	upstreamRefusalBody = `{"kind":"Status","apiVersion":"v1","status":"Failure","message":"Too many requests, please try again later.","reason":"TooManyRequests","code":429}`
)

// refuse answers 429 with that Retry-After and body.
func refuse(w http.ResponseWriter, retryAfter, body string) {
	w.Header().Set("Retry-After", retryAfter)
	w.WriteHeader(http.StatusTooManyRequests)
	_, _ = io.WriteString(w, body)
}

func mustRun(t *testing.T, ctx context.Context, cfg config) result {
	t.Helper()
	r, err := run(ctx, cfg)
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	return r
}

// ended is how many requests reached one of their four ends.
func ended(r result) int64 {
	return r.RequestsCompleted + r.ExhaustedAfterRetries + r.Errors + r.CutOff
}

func TestRunCountsCompletedRequestsAndTheirBytes(t *testing.T) {
	body := strings.Repeat("x", 4096)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, body)
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.workers = 4
	cfg.maxRequests = 200

	r := mustRun(t, context.Background(), cfg)
	if r.RequestsCompleted != 200 || r.ByStatusClass != (statusClasses{Class2xx: 200}) || r.Attempts != 200 {
		t.Errorf("completed %d, classes %+v, attempts %d; want 200 of each, all 2xx", r.RequestsCompleted, r.ByStatusClass, r.Attempts)
	}
	if r.Refusals != 0 || r.ExhaustedAfterRetries != 0 || r.Errors != 0 || r.CutOff != 0 || len(r.ErrorSamples) != 0 {
		t.Errorf("a clean run counted trouble: %+v", r)
	}
	if want := int64(200 * len(body)); r.BytesRead != want {
		t.Errorf("bytes_read = %d, want %d: every body read to its end", r.BytesRead, want)
	}
	if r.Workers != 4 || r.DurationSeconds != time.Hour.Seconds() {
		t.Errorf("workers %d, duration %v; want the configuration echoed", r.Workers, r.DurationSeconds)
	}
	if r.WallSeconds <= 0 || r.RequestsPerSecond2xx <= 0 {
		t.Errorf("wall %v s, %v requests/s; want both positive", r.WallSeconds, r.RequestsPerSecond2xx)
	}
	if r.Upstream429 != 0 || r.BytesIncomplete != 0 {
		t.Errorf("upstream_429 %d, bytes_incomplete %d; want none", r.Upstream429, r.BytesIncomplete)
	}
	for name, l := range map[string]latencySummary{"latency_2xx_ms": r.Latency2xxMS, "latency_including_retries_ms": r.LatencyIncludingRetriesMS} {
		if l.Max <= 0 || l.P50 > l.P90 || l.P90 > l.P99 || l.P99 > l.Max {
			t.Errorf("%s = %+v, want 0 < p50 <= p90 <= p99 <= max", name, l)
		}
	}
}

// One transport for the whole run, and its connections reused. The run asks
// for its transport through a constructor the test counts: once, however
// many workers. The server counts the connections it accepts: four workers
// making four hundred requests may open at most four, where a transport that
// dropped a connection after each response would open four hundred.
func TestRunSharesOneTransportAndReusesItsConnections(t *testing.T) {
	const workers, requests = 4, 400
	var built atomic.Int64
	var opened atomic.Int64
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, strings.Repeat("y", 1024))
	}))
	srv.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			opened.Add(1)
		}
	}
	srv.Start()
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.workers = workers
	cfg.maxRequests = requests
	cfg.transport = func(c config) (*http.Transport, error) {
		built.Add(1)
		return newTransport(c)
	}

	r := mustRun(t, context.Background(), cfg)
	if r.RequestsCompleted != requests {
		t.Fatalf("completed %d requests, want %d", r.RequestsCompleted, requests)
	}
	if got := built.Load(); got != 1 {
		t.Errorf("the run built %d transports for %d workers, want one shared by all", got, workers)
	}
	if got := opened.Load(); got < 1 || got > workers {
		t.Errorf("the server accepted %d connections for %d requests from %d workers, want at most %d", got, requests, workers, workers)
	}
}

func TestRunRetriesA429AndCountsTheRefusals(t *testing.T) {
	const refusedAttempts = 3
	var attempts atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if attempts.Add(1) <= refusedAttempts {
			refuse(w, "7", proxyRefusalBody)
			return
		}
		_, _ = io.WriteString(w, "ok")
	}))
	t.Cleanup(srv.Close)
	waits := &waitRecorder{}
	cfg := testConfig(srv.URL, waits)
	cfg.maxRequests = 1
	cfg.maxRetries = 5
	cfg.retryAfterCap = 2 * time.Second

	r := mustRun(t, context.Background(), cfg)
	if r.RequestsCompleted != 1 || r.ByStatusClass.Class2xx != 1 {
		t.Errorf("completed %d (%+v), want the one request completed as a 2xx", r.RequestsCompleted, r.ByStatusClass)
	}
	if r.Refusals != refusedAttempts || r.Attempts != refusedAttempts+1 || r.Upstream429 != 0 {
		t.Errorf("refusals %d, attempts %d, upstream_429 %d; want %d, %d and none", r.Refusals, r.Attempts, r.Upstream429, refusedAttempts, refusedAttempts+1)
	}
	if r.ExhaustedAfterRetries != 0 || r.Errors != 0 || r.CutOff != 0 {
		t.Errorf("a request the retries absorbed was counted as lost: %+v", r)
	}
	got := waits.recorded()
	if len(got) != refusedAttempts {
		t.Fatalf("waited %d times, want once per refusal (%d): %v", len(got), refusedAttempts, got)
	}
	for _, d := range got {
		if d != cfg.retryAfterCap {
			t.Errorf("waited %v, want Retry-After: 7 bounded to the cap %v", d, cfg.retryAfterCap)
		}
	}
	if want := int64(refusedAttempts*len(proxyRefusalBody) + len("ok")); r.BytesRead != want {
		t.Errorf("bytes_read = %d, want %d: a refusal's body is read too", r.BytesRead, want)
	}
}

func TestRunCountsARequestStillRefusedAfterItsRetriesSeparately(t *testing.T) {
	const workers, requests, retries = 2, 4, 3
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		refuse(w, "1", proxyRefusalBody)
	}))
	t.Cleanup(srv.Close)
	waits := &waitRecorder{}
	cfg := testConfig(srv.URL, waits)
	cfg.workers = workers
	cfg.maxRequests = requests
	cfg.maxRetries = retries

	r := mustRun(t, context.Background(), cfg)
	if r.ExhaustedAfterRetries != requests {
		t.Errorf("exhausted_after_retries = %d, want %d", r.ExhaustedAfterRetries, requests)
	}
	if want := int64(requests * (retries + 1)); r.Refusals != want || r.Attempts != want {
		t.Errorf("refusals %d, attempts %d; want %d each: the first attempt and %d retries of %d requests", r.Refusals, r.Attempts, want, retries, requests)
	}
	if r.RequestsCompleted != 0 || r.ByStatusClass != (statusClasses{}) || r.Errors != 0 || r.CutOff != 0 {
		t.Errorf("a refused request was counted as something else: %+v", r)
	}
	if r.Latency2xxMS != (latencySummary{}) || r.RequestsPerSecond2xx != 0 {
		t.Errorf("latency_2xx_ms = %+v, rate %v; want none: no request completed", r.Latency2xxMS, r.RequestsPerSecond2xx)
	}
	// A request that spent its retries stays in the series that includes
	// them: dropping it would make that series better as refusals grew.
	if l := r.LatencyIncludingRetriesMS; l.Max <= 0 || l.P50 <= 0 || l.P99 > l.Max {
		t.Errorf("latency_including_retries_ms = %+v, want the %d exhausted requests timed", l, requests)
	}
	got := waits.recorded()
	if len(got) != requests*retries {
		t.Errorf("waited %d times, want %d: no wait follows the last refusal", len(got), requests*retries)
	}
	for _, d := range got {
		if d != time.Second {
			t.Errorf("waited %v, want the Retry-After of 1s", d)
		}
	}
}

// Requests in flight when the run ends are cut off, not failures. The
// handler says on a channel that it holds a request and then blocks; the
// test cancels the run only after every worker's request has arrived.
func TestRunCountsRequestsInFlightAtTheEndAsCutOff(t *testing.T) {
	const workers = 3
	arrived := make(chan struct{}, workers)
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		arrived <- struct{}{}
		select {
		case <-r.Context().Done():
		case <-release:
		}
	}))
	// Cleanups run last-in first-out: the handlers are released before
	// Close waits for them.
	t.Cleanup(srv.Close)
	t.Cleanup(func() { close(release) })
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.workers = workers

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan result, 1)
	failed := make(chan error, 1)
	go func() {
		r, err := run(ctx, cfg)
		if err != nil {
			failed <- err
			return
		}
		done <- r
	}()
	for range workers {
		select {
		case <-arrived:
		case err := <-failed:
			t.Fatalf("run: %v", err)
		}
	}
	cancel()
	select {
	case r := <-done:
		if r.CutOff != workers {
			t.Errorf("cut_off = %d, want %d", r.CutOff, workers)
		}
		if r.Errors != 0 || len(r.ErrorSamples) != 0 || r.RequestsCompleted != 0 || r.Attempts != 0 || r.ExhaustedAfterRetries != 0 {
			t.Errorf("a request cut off at the end was counted as something else: %+v", r)
		}
	case err := <-failed:
		t.Fatalf("run: %v", err)
	}
}

// A request waiting out a Retry-After when the run ends is cut off too, not
// exhausted: its retries were not spent.
func TestRunCountsARequestWaitingToRetryAtTheEndAsCutOff(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		refuse(w, "1", proxyRefusalBody)
	}))
	t.Cleanup(srv.Close)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := testConfig(srv.URL, &waitRecorder{})
	// The run ends during the first wait.
	cfg.wait = func(ctx context.Context, _ time.Duration) error {
		cancel()
		return ctx.Err()
	}

	r := mustRun(t, ctx, cfg)
	if r.LatencyIncludingRetriesMS != (latencySummary{}) {
		t.Errorf("latency_including_retries_ms = %+v, want none: a cut-off request is counted, not timed", r.LatencyIncludingRetriesMS)
	}
	if r.Refusals != 1 || r.CutOff != 1 || r.ExhaustedAfterRetries != 0 || r.Errors != 0 || r.RequestsCompleted != 0 {
		t.Errorf("refusals %d, cut_off %d, exhausted %d, errors %d, completed %d; want one refusal and one cut off", r.Refusals, r.CutOff, r.ExhaustedAfterRetries, r.Errors, r.RequestsCompleted)
	}
}

// A connection the server drops without an answer is an error, sampled once
// however many workers met it and without the request's URL.
func TestRunCountsTransportErrorsAndSamplesThem(t *testing.T) {
	const requests = 6
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		conn, _, err := w.(http.Hijacker).Hijack()
		if err == nil {
			_ = conn.Close()
		}
	}))
	t.Cleanup(srv.Close)
	waits := &waitRecorder{}
	cfg := testConfig(srv.URL, waits)
	cfg.workers = 2
	cfg.maxRequests = requests
	cfg.distinctQuery = "worker="

	r := mustRun(t, context.Background(), cfg)
	if r.Errors != requests || r.RequestsCompleted != 0 || r.CutOff != 0 || r.Attempts != 0 {
		t.Errorf("errors %d, completed %d, cut_off %d, attempts %d; want %d errors only", r.Errors, r.RequestsCompleted, r.CutOff, r.Attempts, requests)
	}
	if len(r.ErrorSamples) < 1 || len(r.ErrorSamples) > errorSampleLimit {
		t.Fatalf("error_samples = %v, want between 1 and %d", r.ErrorSamples, errorSampleLimit)
	}
	for _, sample := range r.ErrorSamples {
		if strings.Contains(sample, "worker=") || len(sample) > errorSampleLength {
			t.Errorf("sample %q carries the request URL or is over %d bytes", sample, errorSampleLength)
		}
	}
	got := waits.recorded()
	if len(got) != requests {
		t.Errorf("paused %d times, want once per error (%d)", len(got), requests)
	}
	for _, d := range got {
		if d != errorPause {
			t.Errorf("paused %v after an error, want %v", d, errorPause)
		}
	}
}

func TestErrorSamplesAreBoundedAndDistinct(t *testing.T) {
	samples := &errorSamples{seen: map[string]bool{}}
	for i := range 3 * errorSampleLimit {
		// Each text twice, and more distinct texts than the limit.
		text := strings.Repeat("e", i/2+1)
		samples.add(errors.New(text))
	}
	if len(samples.list) != errorSampleLimit {
		t.Fatalf("kept %d samples, want the limit %d: %v", len(samples.list), errorSampleLimit, samples.list)
	}
	for i, sample := range samples.list {
		if want := strings.Repeat("e", i+1); sample != want {
			t.Errorf("sample %d = %q, want %q", i, sample, want)
		}
	}
	long := &errorSamples{seen: map[string]bool{}}
	long.add(errors.New(strings.Repeat("z", 2*errorSampleLength)))
	if got := len(long.list[0]); got != errorSampleLength {
		t.Errorf("a long error was kept at %d bytes, want %d", got, errorSampleLength)
	}
}

// Any answer that is not a 429 completes the request, whatever its status,
// and a redirect is counted, not followed.
func TestRunCountsFinalStatusesByClass(t *testing.T) {
	var followed atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("/moved", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/target", http.StatusFound)
	})
	mux.HandleFunc("/target", func(http.ResponseWriter, *http.Request) { followed.Add(1) })
	mux.HandleFunc("/missing", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNotFound) })
	mux.HandleFunc("/broken", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusInternalServerError) })
	mux.HandleFunc("/fine", func(http.ResponseWriter, *http.Request) {})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.paths = []string{"/moved", "/missing", "/broken", "/fine"}
	cfg.maxRequests = 8

	r := mustRun(t, context.Background(), cfg)
	if want := (statusClasses{Class2xx: 2, Class3xx: 2, Class4xx: 2, Class5xx: 2}); r.ByStatusClass != want {
		t.Errorf("by_status_class = %+v, want %+v: one worker makes the paths in order, twice", r.ByStatusClass, want)
	}
	if r.RequestsCompleted != 8 || ended(r) != 8 {
		t.Errorf("completed %d of %d ended, want 8 of 8", r.RequestsCompleted, ended(r))
	}
	if r.RequestsPerSecond2xx <= 0 || r.RequestsPerSecond2xx*r.WallSeconds > 2.5 {
		t.Errorf("requests_per_second_2xx = %v over %v s, want the rate of the two 2xx, not of all eight", r.RequestsPerSecond2xx, r.WallSeconds)
	}
	if got := followed.Load(); got != 0 {
		t.Errorf("the redirect was followed %d times, want it counted and left", got)
	}
}

// Over TLS with a CA file and a token file: the certificate verifies, every
// request carries the token, asks for gzip, carries its worker's own query
// after the path's, and is HTTP/1.1 although the server offers HTTP/2.
func TestRunSendsTheTokenAndADistinctQueryOverTLS(t *testing.T) {
	const workers = 3
	var mu sync.Mutex
	queries := map[string]bool{}
	var wrongHeaders []string
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		queries[r.URL.RawQuery] = true
		if got := r.Header.Get("Authorization"); got != "Bearer test-bearer" {
			wrongHeaders = append(wrongHeaders, "Authorization: "+got)
		}
		if got := r.Header.Get("Accept-Encoding"); got != "gzip" {
			wrongHeaders = append(wrongHeaders, "Accept-Encoding: "+got)
		}
		if r.ProtoMajor != 1 {
			wrongHeaders = append(wrongHeaders, "protocol: "+r.Proto)
		}
		_, _ = io.WriteString(w, "{}")
	}))
	// The server offers HTTP/2, so a client that asked for it would get it.
	srv.EnableHTTP2 = true
	srv.StartTLS()
	t.Cleanup(srv.Close)
	dir := t.TempDir()
	caFile := filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(caFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: srv.Certificate().Raw}), 0o600); err != nil {
		t.Fatal(err)
	}
	tokenFile := filepath.Join(dir, "token")
	if err := os.WriteFile(tokenFile, []byte("test-bearer\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := testConfig(srv.URL+"/clusters/kwok/", &waitRecorder{})
	cfg.workers = workers
	cfg.maxRequests = 30
	cfg.caFile = caFile
	cfg.tokenFile = tokenFile
	cfg.acceptGzip = true
	cfg.distinctQuery = "fieldSelector=metadata.name%21%3Dcaller-"

	r := mustRun(t, context.Background(), cfg)
	if r.RequestsCompleted != 30 || r.Errors != 0 {
		t.Fatalf("completed %d, errors %d (%v); want 30 and none", r.RequestsCompleted, r.Errors, r.ErrorSamples)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(wrongHeaders) != 0 {
		t.Errorf("requests arrived wrong: %v", wrongHeaders)
	}
	allowed := map[string]bool{}
	for i := range workers {
		allowed["limit=500&fieldSelector=metadata.name%21%3Dcaller-"+string(rune('0'+i))] = true
	}
	if len(queries) == 0 {
		t.Error("the server saw no query")
	}
	for query := range queries {
		if !allowed[query] {
			t.Errorf("query %q is not one worker's own", query)
		}
	}
}

// A 429 without the proxy's message is the API server's, relayed: counted
// apart from the proxy's refusals, retried the same, and exhausted the same.
func TestRunCountsA429ThatIsNotTheProxysApart(t *testing.T) {
	var attempts atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		switch attempts.Add(1) {
		case 1:
			refuse(w, "1", upstreamRefusalBody)
		case 2:
			refuse(w, "1", proxyRefusalBody)
		case 3:
			refuse(w, "1", "")
		default:
			_, _ = io.WriteString(w, "ok")
		}
	}))
	t.Cleanup(srv.Close)
	waits := &waitRecorder{}
	cfg := testConfig(srv.URL, waits)
	cfg.maxRequests = 1

	r := mustRun(t, context.Background(), cfg)
	if r.Refusals != 1 || r.Upstream429 != 2 || r.Attempts != 4 {
		t.Errorf("refusals %d, upstream_429 %d, attempts %d; want 1, 2 and 4", r.Refusals, r.Upstream429, r.Attempts)
	}
	if r.RequestsCompleted != 1 || r.ExhaustedAfterRetries != 0 || len(waits.recorded()) != 3 {
		t.Errorf("completed %d, exhausted %d, %d waits; want the request completed after three waits", r.RequestsCompleted, r.ExhaustedAfterRetries, len(waits.recorded()))
	}

	always := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		refuse(w, "1", upstreamRefusalBody)
	}))
	t.Cleanup(always.Close)
	cfg = testConfig(always.URL, &waitRecorder{})
	cfg.maxRequests = 2
	cfg.maxRetries = 1
	r = mustRun(t, context.Background(), cfg)
	if r.Upstream429 != 4 || r.Refusals != 0 || r.ExhaustedAfterRetries != 2 {
		t.Errorf("upstream_429 %d, refusals %d, exhausted %d; want 4, 0 and 2", r.Upstream429, r.Refusals, r.ExhaustedAfterRetries)
	}
}

// A fast failure is not a served read: 5xx answers complete requests, and
// feed neither the rate nor the latencies.
func TestRunKeepsNon2xxAnswersOutOfTheRateAndTheLatencies(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.workers = 2
	cfg.maxRequests = 20

	r := mustRun(t, context.Background(), cfg)
	if r.RequestsCompleted != 20 || r.ByStatusClass != (statusClasses{Class5xx: 20}) {
		t.Errorf("completed %d (%+v), want 20, all 5xx", r.RequestsCompleted, r.ByStatusClass)
	}
	if r.RequestsPerSecond2xx != 0 || r.Latency2xxMS != (latencySummary{}) || r.LatencyIncludingRetriesMS != (latencySummary{}) {
		t.Errorf("rate %v, latencies %+v and %+v; want none without a 2xx", r.RequestsPerSecond2xx, r.Latency2xxMS, r.LatencyIncludingRetriesMS)
	}
}

// The bytes of a body that broke off are counted apart from the bodies read
// to their end. The handler promises a hundred bytes and sends ten, so the
// server closes the connection after them.
func TestRunCountsTheBytesOfABrokenBodyApart(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Length", "100")
		_, _ = io.WriteString(w, "0123456789")
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.maxRequests = 3

	r := mustRun(t, context.Background(), cfg)
	if r.Errors != 3 || r.RequestsCompleted != 0 || r.Attempts != 0 {
		t.Errorf("errors %d, completed %d, attempts %d; want three errors only", r.Errors, r.RequestsCompleted, r.Attempts)
	}
	if r.BytesRead != 0 || r.BytesIncomplete != 30 {
		t.Errorf("bytes_read %d, bytes_incomplete %d; want 0 and 30", r.BytesRead, r.BytesIncomplete)
	}
}

func TestRunRefusesACAFileWithoutACertificate(t *testing.T) {
	cfg := testConfig("https://kwok-load.invalid", &waitRecorder{})
	cfg.caFile = filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(cfg.caFile, []byte("not a certificate\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := run(context.Background(), cfg); err == nil || !strings.Contains(err.Error(), "no PEM certificate") {
		t.Fatalf("err = %v, want the CA file refused", err)
	}
}

func TestRunRefusesAnEmptyTokenFile(t *testing.T) {
	cfg := testConfig("http://kwok-load.invalid", &waitRecorder{})
	cfg.tokenFile = filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(cfg.tokenFile, []byte("\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := run(context.Background(), cfg); err == nil || !strings.Contains(err.Error(), "is empty") {
		t.Fatalf("err = %v, want the empty token file refused", err)
	}
}

func TestTargetURL(t *testing.T) {
	cases := []struct {
		name, base, path, distinct string
		worker                     int
		want                       string
	}{
		{"same request for every worker", "https://127.0.0.1:8443/clusters/kwok", "/api/v1/pods?limit=500", "", 7, "https://127.0.0.1:8443/clusters/kwok/api/v1/pods?limit=500"},
		{"after the path's query", "https://127.0.0.1:8443/clusters/kwok", "/api/v1/pods?limit=500", "fieldSelector=metadata.name%21%3Dcaller-", 7, "https://127.0.0.1:8443/clusters/kwok/api/v1/pods?limit=500&fieldSelector=metadata.name%21%3Dcaller-7"},
		{"after a path's query of several parameters", "https://127.0.0.1:8443/clusters/kwok", "/api/v1/events?limit=500&resourceVersion=0", "fieldSelector=metadata.name%21%3Dcaller-", 3, "https://127.0.0.1:8443/clusters/kwok/api/v1/events?limit=500&resourceVersion=0&fieldSelector=metadata.name%21%3Dcaller-3"},
		{"as the only query", "https://127.0.0.1:8443/clusters/kwok", "/api/v1/nodes", "fieldSelector=metadata.name%21%3Dcaller-", 12, "https://127.0.0.1:8443/clusters/kwok/api/v1/nodes?fieldSelector=metadata.name%21%3Dcaller-12"},
		{"base with a trailing slash", "http://127.0.0.1:8080/", "/healthz", "", 0, "http://127.0.0.1:8080/healthz"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			cfg := config{baseURL: c.base, distinctQuery: c.distinct}
			if got := cfg.targetURL(c.path, c.worker); got != c.want {
				t.Errorf("targetURL = %q, want %q", got, c.want)
			}
		})
	}
}

func TestBoundedRetryAfter(t *testing.T) {
	cases := []struct {
		header string
		limit  time.Duration
		want   time.Duration
	}{
		{"1", 5 * time.Second, time.Second},
		{" 3 ", 5 * time.Second, 3 * time.Second},
		{"5", 5 * time.Second, 5 * time.Second},
		{"7", 5 * time.Second, 5 * time.Second},
		{"7", 2500 * time.Millisecond, 2500 * time.Millisecond},
		{"2", 2500 * time.Millisecond, 2 * time.Second},
		{"1", 500 * time.Millisecond, 500 * time.Millisecond},
		{"0", 5 * time.Second, 0},
		{"", 5 * time.Second, time.Second},
		{"soon", 5 * time.Second, time.Second},
		{"-3", 5 * time.Second, time.Second},
		{"Wed, 21 Oct 2026 07:28:00 GMT", 5 * time.Second, time.Second},
		{"", 500 * time.Millisecond, 500 * time.Millisecond},
		{"9000000000000000000", 5 * time.Second, 5 * time.Second},
	}
	for _, c := range cases {
		if got := boundedRetryAfter(c.header, c.limit); got != c.want {
			t.Errorf("boundedRetryAfter(%q, %v) = %v, want %v", c.header, c.limit, got, c.want)
		}
	}
}

// validateTargets looks at the request the flags add up to, so it refuses a
// fragment whichever flag brought it, including one validate does not name.
func TestValidateTargetsRefusesAFragmentFromAnyFlag(t *testing.T) {
	const base = "https://127.0.0.1:8443/clusters/kwok"
	cases := []struct {
		name string
		cfg  config
		ok   bool
	}{
		{"plain", config{baseURL: base, paths: []string{"/api/v1/pods?limit=500"}, distinctQuery: "fieldSelector=x%21%3D"}, true},
		{"no distinct query", config{baseURL: base, paths: []string{"/api/v1/pods"}}, true},
		{"fragment in the distinct query", config{baseURL: base, paths: []string{"/api/v1/pods"}, distinctQuery: "worker=#"}, false},
		{"fragment in a path", config{baseURL: base, paths: []string{"/api/v1/pods#x"}, distinctQuery: "worker="}, false},
		{"fragment in the base URL", config{baseURL: base + "#x", paths: []string{"/api/v1/pods"}, distinctQuery: "worker="}, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			err := c.cfg.validateTargets()
			if c.ok && err != nil {
				t.Errorf("validateTargets() = %v, want nil", err)
			}
			if !c.ok && err == nil {
				t.Error("validateTargets() = nil, want a refusal")
			}
		})
	}
}

package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestChannelPostsStaleFallbackOnUpstreamError(t *testing.T) {
	var failUpstream atomic.Bool
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if failUpstream.Load() {
			http.Error(w, "gateway restarting", http.StatusBadGateway)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/messages") {
			_, _ = w.Write([]byte(`{"data":[{"id":1,"role":"user","content":"Alert","timestamp":1700000001},{"id":2,"role":"assistant","content":"Checked.","timestamp":1700000002}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"data":[{"id":"k8s-evt-11112222","source":"` + sourceAPIServer + `","title":"` + titlePrefix + `k8s-evt-11112222","started_at":1700000000,"last_active":1700000100,"message_count":2}]}`))
	}))
	defer gw.Close()

	s := newServer(config{HermesURL: gw.URL})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()

	// Prime cache with a healthy response.
	resp, posts, failure := s.buildChannelPostsResponse(context.Background(), "alerts", kindEventTriage, true)
	if failure != nil || len(posts) != 1 || resp == nil {
		t.Fatalf("expected healthy initial channel fetch, got failure=%+v posts=%d", failure, len(posts))
	}

	// Stale-while-revalidate window (between TTL and StaleMaxAge) returns cached data
	// immediately and kicks off a background refresh.
	var bgRefreshed atomic.Bool
	s.channelCacheMu.Lock()
	entry := s.channelCache["alerts"]
	entry.at = time.Now().Add(-(channelSnapshotCacheTTL + time.Second))
	s.channelCache["alerts"] = entry
	s.channelCacheMu.Unlock()
	respSWR, postsSWR, failureSWR := s.buildChannelPostsResponse(context.Background(), "alerts", kindEventTriage, true)
	if failureSWR != nil || len(postsSWR) != 1 || respSWR == nil {
		t.Fatalf("expected stale-while-revalidate hit, got failure=%+v posts=%d", failureSWR, len(postsSWR))
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		s.channelCacheMu.Lock()
		refreshed := !s.channelCacheRefreshing["alerts"] && time.Since(s.channelCache["alerts"].at) < channelSnapshotCacheTTL
		s.channelCacheMu.Unlock()
		if refreshed {
			bgRefreshed.Store(true)
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if !bgRefreshed.Load() {
		t.Fatalf("expected background refresh to update alerts cache during stale-while-revalidate window")
	}

	// Expire cache beyond stale max age and simulate upstream 502.
	s.channelCacheMu.Lock()
	entry = s.channelCache["alerts"]
	entry.at = time.Now().Add(-(channelSnapshotStaleMaxAge + time.Second))
	s.channelCache["alerts"] = entry
	s.channelCacheMu.Unlock()
	failUpstream.Store(true)

	resp2, posts2, failure2 := s.buildChannelPostsResponse(context.Background(), "alerts", kindEventTriage, true)
	if failure2 != nil {
		t.Fatalf("expected stale cache fallback on upstream 502, got failure=%+v", failure2)
	}
	if len(posts2) != 1 || resp2 == nil {
		t.Fatalf("expected cached post to be preserved on fallback, got %d", len(posts2))
	}

	// Beyond channelErrorFallbackMaxAge, prolonged outages must surface the error.
	s.channelCacheMu.Lock()
	entry = s.channelCache["alerts"]
	entry.at = time.Now().Add(-(channelErrorFallbackMaxAge + time.Second))
	s.channelCache["alerts"] = entry
	s.channelCacheMu.Unlock()
	if _, _, failure3 := s.buildChannelPostsResponse(context.Background(), "alerts", kindEventTriage, true); failure3 == nil {
		t.Fatalf("expected upstream error once cache exceeds channelErrorFallbackMaxAge")
	}
}

func TestRecentSessionsCachesWithinTTL(t *testing.T) {
	var hits atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[]}`))
	}))
	defer gw.Close()

	s := newServer(config{HermesURL: gw.URL})
	h := s.routes()
	for i := 0; i < 3; i++ {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/sessions/recent", nil)
		req.RemoteAddr = "127.0.0.1:12345"
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("call %d: status=%d, want 200", i, rec.Code)
		}
	}
	if got := hits.Load(); got != 1 {
		t.Fatalf("expected 1 upstream call across 3 requests within TTL, got %d", got)
	}

	s.invalidateRecentCache()
	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/sessions/recent", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if got := hits.Load(); got != 2 {
		t.Fatalf("expected cache invalidation to trigger fresh upstream call, got %d", got)
	}
}

func TestFaviconRequiresLocalHostAndReturns204(t *testing.T) {
	s := newServer(config{HermesURL: "http://127.0.0.1:1"})
	h := s.routes()

	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/favicon.ico", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("GET /favicon.ico local status=%d, want 204", rec.Code)
	}
	if got := rec.Header().Get("Cache-Control"); got != faviconCacheControl {
		t.Fatalf("GET /favicon.ico Cache-Control=%q, want %q", got, faviconCacheControl)
	}

	foreign := httptest.NewRequest(http.MethodGet, "http://evil.example/favicon.ico", nil)
	foreign.RemoteAddr = "127.0.0.1:12345"
	frec := httptest.NewRecorder()
	h.ServeHTTP(frec, foreign)
	if frec.Code != http.StatusForbidden {
		t.Fatalf("GET /favicon.ico foreign host status=%d, want 403", frec.Code)
	}
}

func TestModelsGetCachesAndInvalidates(t *testing.T) {
	var hits atomic.Int32
	ll := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"model_name":"gemini-4-neon","litellm_params":{"model":"vertex_ai/gemini-4-neon"}}]}`))
	}))
	defer ll.Close()

	s := newServer(config{HermesURL: "http://127.0.0.1:1", LiteLLMURL: ll.URL})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()
	h := s.routes()

	for i := 0; i < 3; i++ {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/models", nil)
		req.RemoteAddr = "127.0.0.1:12345"
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("call %d: status=%d, want 200", i, rec.Code)
		}
	}
	firstHits := hits.Load()
	if firstHits == 0 {
		t.Fatalf("expected at least 1 LiteLLM hit on initial /api/models call")
	}

	// ?probe=1 bypasses the TTL cache and makes a fresh LiteLLM read.
	probeReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/models?probe=1", nil)
	probeReq.RemoteAddr = "127.0.0.1:12345"
	probeRec := httptest.NewRecorder()
	h.ServeHTTP(probeRec, probeReq)
	if probeRec.Code != http.StatusOK {
		t.Fatalf("GET /api/models?probe=1 status=%d, want 200", probeRec.Code)
	}
	afterProbe := hits.Load()
	if afterProbe <= firstHits {
		t.Fatalf("expected ?probe=1 to bypass models cache (before=%d after=%d)", firstHits, afterProbe)
	}

	// POST /api/models/test invalidates the cached GET /api/models snapshot.
	testReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080/api/models/test", strings.NewReader(`{"model":"gemini-4-neon"}`))
	testReq.RemoteAddr = "127.0.0.1:12345"
	testReq.Header.Set("Content-Type", "application/json")
	testReq.Header.Set(consoleHeader, consoleHeaderValue)
	testRec := httptest.NewRecorder()
	h.ServeHTTP(testRec, testReq)
	if testRec.Code != http.StatusOK {
		t.Fatalf("POST /api/models/test status=%d, want 200 (body=%s)", testRec.Code, testRec.Body.String())
	}
	afterTestPost := hits.Load()

	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/models", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if hits.Load() <= afterTestPost {
		t.Fatalf("expected POST /api/models/test to invalidate models cache (before=%d after=%d)", afterTestPost, hits.Load())
	}
}

func TestRecentSessionsSummarizesConsoleOnly(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/sessions":
			_, _ = w.Write([]byte(`{"data":[
				{"id":"web-console-0123456789abcdef0123456789abcdef","source":"api_server","title":"Web console 0123","started_at":1700000000,"last_active":1700000100,"message_count":2},
				{"id":"slack-thread-1","source":"slack","title":"Slack chat","started_at":1700000000,"last_active":1700000100,"message_count":2}
			]}`))
		case "/api/sessions/web-console-0123456789abcdef0123456789abcdef/messages":
			_, _ = w.Write([]byte(`{"data":[
				{"id":1,"role":"user","content":"List clusters in prod","timestamp":1700000001},
				{"id":2,"role":"assistant","content":"Found 3 clusters.","timestamp":1700000002}
			]}`))
		default:
			t.Fatalf("unexpected upstream path %s", r.URL.Path)
		}
	}))
	defer gw.Close()

	s := newServer(config{HermesURL: gw.URL})
	h := s.routes()
	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/sessions/recent", nil)
	req.RemoteAddr = "127.0.0.1:12345"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d, want 200", rec.Code)
	}
	body := rec.Body.String()
	if !strings.Contains(body, "List clusters in prod") {
		t.Fatalf("expected console session subject in response, got %s", body)
	}
}

package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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
	probeCache.mu.Lock()
	probeCache.tested = make(map[string]bool)
	probeCache.lastRun = time.Time{}
	probeCache.mu.Unlock()
	t.Cleanup(func() {
		probeCache.mu.Lock()
		probeCache.tested = make(map[string]bool)
		probeCache.lastRun = time.Time{}
		probeCache.mu.Unlock()
	})

	var infoHits atomic.Int32
	ll := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost && r.URL.Path == "/v1/chat/completions" {
			var payload map[string]any
			_ = json.NewDecoder(r.Body).Decode(&payload)
			model, _ := payload["model"].(string)
			if strings.Contains(model, "unverified") {
				w.WriteHeader(http.StatusNotFound)
				_, _ = w.Write([]byte(`{"error":"not found"}`))
				return
			}
			_, _ = w.Write([]byte(`{"choices":[]}`))
			return
		}
		if r.URL.Path == liteLLMModelInfoPath {
			infoHits.Add(1)
		}
		_, _ = w.Write([]byte(`{"data":[` +
			`{"model_name":"model-verified","litellm_params":{"model":"vertex_ai/model-verified"}},` +
			`{"model_name":"model-unverified","litellm_params":{"model":"vertex_ai/model-unverified"}}` +
			`]}`))
	}))
	defer ll.Close()

	s := newServer(config{HermesURL: "http://127.0.0.1:1", LiteLLMURL: ll.URL, ModelName: "model-verified"})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()
	h := s.routes()

	getModels := func(path string) string {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080"+path, nil)
		req.RemoteAddr = "127.0.0.1:12345"
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET %s status=%d, want 200", path, rec.Code)
		}
		return rec.Body.String()
	}

	firstBody := getModels("/api/models")
	if !strings.Contains(firstBody, "model-unverified") {
		t.Fatalf("expected plain GET /api/models to include unverified model, got %s", firstBody)
	}
	firstHits := infoHits.Load()
	if firstHits == 0 {
		t.Fatalf("expected initial GET /api/models to hit LiteLLM /model/info")
	}
	for i := 0; i < 2; i++ {
		_ = getModels("/api/models")
	}
	if got := infoHits.Load(); got != firstHits {
		t.Fatalf("expected subsequent plain GET /api/models calls to serve from cache (after first=%d, after 3=%d)", firstHits, got)
	}

	// ?probe=1 bypasses the TTL cache, filters out the unverified model, and
	// invalidates the shared cache rather than storing the filtered list.
	probeBody := getModels("/api/models?probe=1")
	if strings.Contains(probeBody, "model-unverified") {
		t.Fatalf("expected GET /api/models?probe=1 to filter out unverified model, got %s", probeBody)
	}
	afterProbe := infoHits.Load()
	if afterProbe <= firstHits {
		t.Fatalf("expected ?probe=1 to bypass models cache (before=%d after=%d)", firstHits, afterProbe)
	}

	// Subsequent plain GET must not receive the probe-filtered list, and must
	// re-fetch because ?probe=1 invalidated the cache.
	afterProbeBody := getModels("/api/models")
	if !strings.Contains(afterProbeBody, "model-unverified") {
		t.Fatalf("expected plain GET /api/models after ?probe=1 to keep unverified model, got %s", afterProbeBody)
	}
	afterRepopulate := infoHits.Load()
	if afterRepopulate <= afterProbe {
		t.Fatalf("expected ?probe=1 to invalidate models cache (before=%d after=%d)", afterProbe, afterRepopulate)
	}

	// POST /api/models/test invalidates the cached GET /api/models snapshot.
	testReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080/api/models/test", strings.NewReader(`{"model":"model-verified"}`))
	testReq.RemoteAddr = "127.0.0.1:12345"
	testReq.Header.Set("Content-Type", "application/json")
	testReq.Header.Set(consoleHeader, consoleHeaderValue)
	testRec := httptest.NewRecorder()
	h.ServeHTTP(testRec, testReq)
	if testRec.Code != http.StatusOK {
		t.Fatalf("POST /api/models/test status=%d, want 200 (body=%s)", testRec.Code, testRec.Body.String())
	}
	afterTestPost := infoHits.Load()

	_ = getModels("/api/models")
	if infoHits.Load() <= afterTestPost {
		t.Fatalf("expected POST /api/models/test to invalidate models cache (before=%d after=%d)", afterTestPost, infoHits.Load())
	}
}

func TestRepositoryMutationsBypassCacheTTL(t *testing.T) {
	var mu sync.Mutex
	liveRepos := []map[string]any{
		{"repository": "acme/initial", "role": "gitops", "forge": "github"},
	}
	var lastPatch map[string]any
	fakeAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"spec": map[string]any{
					"integration": map[string]any{
						"forges":       []map[string]any{{"name": "github", "provider": "github"}},
						"repositories": liveRepos,
					},
				},
			})
			return
		}
		if r.Method == http.MethodPatch {
			lastPatch = nil
			_ = json.NewDecoder(r.Body).Decode(&lastPatch)
			if spec, ok := lastPatch["spec"].(map[string]any); ok {
				if integ, ok := spec["integration"].(map[string]any); ok {
					if raw, ok := integ["repositories"].([]any); ok {
						next := make([]map[string]any, 0, len(raw))
						for _, item := range raw {
							if m, ok := item.(map[string]any); ok {
								next = append(next, m)
							}
						}
						liveRepos = next
					}
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "ok"})
			return
		}
		http.NotFound(w, r)
	}))
	defer fakeAPI.Close()

	s := newServer(config{PodNamespace: "kubeagents-system", PlatformAgentName: "platform-agent"})
	s.kube = &kubeClient{base: fakeAPI.URL, token: "sa-token", client: fakeAPI.Client()}
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()
	h := s.routes()

	// Warm the 10s repository cache.
	getReq := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/repositories", nil)
	getReq.RemoteAddr = "127.0.0.1:12345"
	getRec := httptest.NewRecorder()
	h.ServeHTTP(getRec, getReq)
	if getRec.Code != http.StatusOK {
		t.Fatalf("GET /api/repositories status=%d, want 200", getRec.Code)
	}

	// Simulate an out-of-band repository addition while the cache is still fresh.
	mu.Lock()
	liveRepos = append(liveRepos, map[string]any{"repository": "acme/out-of-band", "role": "managed", "forge": "github"})
	mu.Unlock()

	postJSON := func(path, body string) {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080"+path, strings.NewReader(body))
		req.RemoteAddr = "127.0.0.1:12345"
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(consoleHeader, consoleHeaderValue)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("POST %s status=%d, want 200 (body=%s)", path, rec.Code, rec.Body.String())
		}
	}

	postJSON("/api/repositories/connect", `{"repository":"acme/console-added","role":"managed"}`)
	mu.Lock()
	patchBytes, _ := json.Marshal(lastPatch)
	mu.Unlock()
	if !strings.Contains(string(patchBytes), "acme/out-of-band") {
		t.Fatalf("connect patch dropped out-of-band repo added inside TTL: %s", string(patchBytes))
	}

	// Simulate a second out-of-band addition inside TTL before disconnect.
	mu.Lock()
	liveRepos = append(liveRepos, map[string]any{"repository": "acme/out-of-band-2", "role": "managed", "forge": "github"})
	mu.Unlock()
	postJSON("/api/repositories/disconnect", `{"repository":"acme/console-added"}`)
	mu.Lock()
	patchBytes, _ = json.Marshal(lastPatch)
	mu.Unlock()
	if !strings.Contains(string(patchBytes), "acme/out-of-band-2") {
		t.Fatalf("disconnect patch dropped out-of-band repo added inside TTL: %s", string(patchBytes))
	}
}

func TestRejectedChatTurnDoesNotInvalidateCaches(t *testing.T) {
	var hits atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[]}`))
	}))
	defer gw.Close()

	s := newServer(config{HermesURL: gw.URL})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCache = map[string]channelSnapshotEntry{"alerts": {at: time.Now()}}
	s.channelCacheMu.Unlock()
	h := s.routes()

	getRecent := func() {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/api/sessions/recent", nil)
		req.RemoteAddr = "127.0.0.1:12345"
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /api/sessions/recent status=%d, want 200", rec.Code)
		}
	}
	getRecent()
	before := hits.Load()

	for _, path := range []string{"/api/chat", "/api/chat/stream"} {
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080"+path, strings.NewReader("{bad json"))
		req.RemoteAddr = "127.0.0.1:12345"
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(consoleHeader, consoleHeaderValue)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("POST %s status=%d, want 400", path, rec.Code)
		}
	}

	getRecent()
	if hits.Load() != before {
		t.Fatalf("rejected chat turn invalidated recent cache (hits before=%d after=%d)", before, hits.Load())
	}
	s.channelCacheMu.Lock()
	_, kept := s.channelCache["alerts"]
	s.channelCacheMu.Unlock()
	if !kept {
		t.Fatalf("rejected chat turn cleared channelCache entry")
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

func TestChannelCacheGenerationRejectsStaleWrite(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	var calls atomic.Int32
	h := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if calls.Add(1) == 1 {
			close(started)
			<-release
			_, _ = w.Write([]byte(`{"sessions":[{"id":"stale-1","title":"stale","kind":"event_triage"}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"sessions":[{"id":"fresh-2","title":"fresh","kind":"event_triage"}]}`))
	}))
	defer h.Close()

	s := newServer(config{HermesURL: h.URL})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()

	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _, _ = s.buildChannelPostsResponse(context.Background(), "alerts", kindEventTriage, false)
	}()
	<-started
	s.invalidateChannelCache()
	close(release)
	<-done

	s.channelCacheMu.Lock()
	_, stillCached := s.channelCache["alerts"]
	s.channelCacheMu.Unlock()
	if stillCached {
		t.Fatalf("expected in-flight pre-invalidation snapshot not to populate channelCache")
	}
}

func TestRefreshRepositoriesDoesNotCacheColdError(t *testing.T) {
	var gets atomic.Int32
	fakeAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := gets.Add(1)
		if n == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"message":"unavailable"}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"spec":{"integration":{"repositories":[{"forge":"github","repository":"acme/app","role":"app"}]}}}`))
	}))
	defer fakeAPI.Close()

	s := newServer(config{HermesURL: "http://127.0.0.1:1", PodNamespace: "kubeagents-system", PlatformAgentName: "platform-agent"})
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()
	s.kube = &kubeClient{base: fakeAPI.URL, token: "sa-token", client: fakeAPI.Client()}

	s.refreshRepositories(context.Background(), false)
	if !s.cachedUnread {
		t.Fatalf("expected first failed cold read to set cachedUnread=true")
	}
	if !s.reposCachedAt.IsZero() {
		t.Fatalf("expected failed cold read not to populate reposCachedAt, got %v", s.reposCachedAt)
	}
	s.refreshRepositories(context.Background(), false)
	if gets.Load() < 2 {
		t.Fatalf("expected second read after cold error to retry API instead of hitting cache, got %d gets", gets.Load())
	}
	if s.cachedUnread {
		t.Fatalf("expected recovered read to clear cachedUnread")
	}
}

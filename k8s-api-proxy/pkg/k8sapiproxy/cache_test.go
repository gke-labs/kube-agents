package k8sapiproxy

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"k8s.io/apiserver/pkg/endpoints/request"
)

func TestMemoryCacheStoreLRUEvictionAndFrequency(t *testing.T) {
	ctx := context.Background()
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(30)
	store.now = func() time.Time { return now }

	val1 := []byte("0123456789")
	val2 := []byte("abcdefghij")
	val3 := []byte("klmnopqrst")
	val4 := []byte("uvwxyz0123")

	// Verify defensive byte cloning on Set and Get.
	callerBuf := []byte("0123456789")
	if err := store.Set(ctx, "k1", callerBuf, 10*time.Second); err != nil {
		t.Fatalf("Set k1: %v", err)
	}
	callerBuf[0] = 'X'
	got1, ok, err := store.Get(ctx, "k1")
	if err != nil || !ok || !bytes.Equal(got1, val1) {
		t.Fatalf("Get k1 = %q, ok=%v, err=%v; want %q", got1, ok, err, val1)
	}
	got1[0] = 'Z'
	got1Again, ok, err := store.Get(ctx, "k1")
	if err != nil || !ok || !bytes.Equal(got1Again, val1) {
		t.Fatalf("Get k1 after caller slice mutation = %q, want %q", got1Again, val1)
	}

	// k1 now has hits > 0. Insert cold entries k2 and k3 to fill the 30-byte capacity.
	if err := store.Set(ctx, "k2", val2, 10*time.Second); err != nil {
		t.Fatalf("Set k2: %v", err)
	}
	if err := store.Set(ctx, "k3", val3, 10*time.Second); err != nil {
		t.Fatalf("Set k3: %v", err)
	}
	if store.Len() != 3 || store.UsedBytes() != 30 {
		t.Fatalf("Len=%d UsedBytes=%d, want Len=3 UsedBytes=30", store.Len(), store.UsedBytes())
	}

	// Insert k4. k1 is at the back of the LRU list, but its hit counter gives it a second chance,
	// so the oldest cold entry k2 (hits == 0) is evicted instead.
	if err := store.Set(ctx, "k4", val4, 10*time.Second); err != nil {
		t.Fatalf("Set k4: %v", err)
	}
	if store.Len() != 3 || store.UsedBytes() != 30 {
		t.Fatalf("after eviction Len=%d UsedBytes=%d, want Len=3 UsedBytes=30", store.Len(), store.UsedBytes())
	}
	if st := store.Stats(); st != (CacheStats{Bytes: 30, Entries: 3, CapacityEvicted: 1, ExpiredEvicted: 0}) {
		t.Fatalf("after capacity eviction Stats() = %+v, want {Bytes:30 Entries:3 CapacityEvicted:1 ExpiredEvicted:0}", st)
	}
	if _, ok, _ := store.Get(ctx, "k2"); ok {
		t.Errorf("cold entry k2 should have been evicted")
	}
	if _, ok, _ := store.Get(ctx, "k1"); !ok {
		t.Errorf("frequent entry k1 should have survived eviction")
	}
	if _, ok, _ := store.Get(ctx, "k3"); !ok {
		t.Errorf("entry k3 should still be present")
	}
	if _, ok, _ := store.Get(ctx, "k4"); !ok {
		t.Errorf("entry k4 should still be present")
	}

	// Verify explicit Delete updates Len and UsedBytes.
	if err := store.Delete(ctx, "k3"); err != nil {
		t.Fatalf("Delete k3: %v", err)
	}
	if store.Len() != 2 || store.UsedBytes() != 20 {
		t.Fatalf("after Delete Len=%d UsedBytes=%d, want Len=2 UsedBytes=20", store.Len(), store.UsedBytes())
	}
	if st := store.Stats(); st != (CacheStats{Bytes: 20, Entries: 2, CapacityEvicted: 1, ExpiredEvicted: 0}) {
		t.Fatalf("after Delete Stats() = %+v, want {Bytes:20 Entries:2 CapacityEvicted:1 ExpiredEvicted:0}", st)
	}
	if _, ok, _ := store.Get(ctx, "k3"); ok {
		t.Errorf("deleted entry k3 is still present")
	}

	// Verify TTL expiration with the controllable clock.
	now = now.Add(11 * time.Second)
	if _, ok, err := store.Get(ctx, "k1"); err != nil || ok {
		t.Errorf("expired entry k1 returned ok=%v, err=%v; want ok=false", ok, err)
	}
	if _, ok, err := store.Get(ctx, "k4"); err != nil || ok {
		t.Errorf("expired entry k4 returned ok=%v, err=%v; want ok=false", ok, err)
	}
	if store.Len() != 0 || store.UsedBytes() != 0 {
		t.Errorf("after TTL expiration Len=%d UsedBytes=%d, want 0", store.Len(), store.UsedBytes())
	}
	if st := store.Stats(); st != (CacheStats{Bytes: 0, Entries: 0, CapacityEvicted: 1, ExpiredEvicted: 2}) {
		t.Fatalf("after TTL expiration Stats() = %+v, want {Bytes:0 Entries:0 CapacityEvicted:1 ExpiredEvicted:2}", st)
	}

	// Verify pure cold LRU order when all entries have hits == 0.
	_ = store.Set(ctx, "c1", val1, 10*time.Second)
	_ = store.Set(ctx, "c2", val2, 10*time.Second)
	_ = store.Set(ctx, "c3", val3, 10*time.Second)
	_ = store.Set(ctx, "c4", val4, 10*time.Second)
	if _, ok, _ := store.Get(ctx, "c1"); ok {
		t.Errorf("oldest cold entry c1 should have been evicted first")
	}
	if st := store.Stats(); st != (CacheStats{Bytes: 30, Entries: 3, CapacityEvicted: 2, ExpiredEvicted: 2}) {
		t.Fatalf("final Stats() = %+v, want {Bytes:30 Entries:3 CapacityEvicted:2 ExpiredEvicted:2}", st)
	}
}

// testClusterPrefix routes a test request to the in-cluster API server: the handler refuses a
// path that names no cluster.
const testClusterPrefix = "/clusters/" + InClusterID

const (
	// flightJoinTimeout bounds waitForFlightWaiters. It only decides how long a test that is
	// already failing takes to say so, so it is far above what a loaded machine needs.
	flightJoinTimeout = 30 * time.Second
	// flightJoinPollInterval is how often waitForFlightWaiters re-reads the cache's flights.
	flightJoinPollInterval = time.Millisecond
)

// newClusterRequest builds a request for the in-cluster API server unless target already names a
// cluster.
func newClusterRequest(method, target string, body io.Reader) *http.Request {
	if !strings.HasPrefix(target, "/clusters/") {
		target = testClusterPrefix + target
	}
	return httptest.NewRequest(method, target, body)
}

type faultyCacheStore struct {
	mu          sync.Mutex
	inner       *MemoryCacheStore
	getCalls    int
	setCalls    int
	deleteCalls int
	getErr      error
	setErr      error
	deleteErr   error
	// forget makes Get miss, as a store that drops entries without telling the scope index.
	forget bool
	// setEntered and setRelease, when set, park Set until the test releases it.
	setEntered chan struct{}
	setRelease chan struct{}
}

func (s *faultyCacheStore) Get(ctx context.Context, key string) ([]byte, bool, error) {
	s.mu.Lock()
	s.getCalls++
	err, forget := s.getErr, s.forget
	s.mu.Unlock()
	if err != nil {
		return nil, false, err
	}
	if forget {
		return nil, false, nil
	}
	return s.inner.Get(ctx, key)
}

func (s *faultyCacheStore) Set(ctx context.Context, key string, value []byte, ttl time.Duration) error {
	s.mu.Lock()
	s.setCalls++
	err, entered, release := s.setErr, s.setEntered, s.setRelease
	s.mu.Unlock()
	if err != nil {
		return err
	}
	if release != nil {
		select {
		case entered <- struct{}{}:
		default:
		}
		<-release
	}
	return s.inner.Set(ctx, key, value, ttl)
}

func (s *faultyCacheStore) Delete(ctx context.Context, key string) error {
	s.mu.Lock()
	s.deleteCalls++
	err := s.deleteErr
	s.mu.Unlock()
	if err != nil {
		return err
	}
	return s.inner.Delete(ctx, key)
}

func TestHandlerCustomCacheStoreAndFailOpen(t *testing.T) {
	custom := &faultyCacheStore{inner: NewMemoryCacheStore(DefaultCacheMaxBytes)}
	h, upstream := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:  &CacheConfig{Store: custom, DefaultResourceTTL: 10 * time.Second},
	})

	// Healthy custom store caches on miss and serves from cache on hit.
	rec1 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if rec1.Code != http.StatusOK || rec1.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("first GET code=%d Cache-Status=%q", rec1.Code, rec1.Header().Get(headerCacheStatus))
	}
	rec2 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if rec2.Code != http.StatusOK || rec2.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("second GET code=%d Cache-Status=%q", rec2.Code, rec2.Header().Get(headerCacheStatus))
	}
	if upstream.calls != 1 {
		t.Fatalf("upstream.calls = %d, want 1", upstream.calls)
	}

	// Inject errors into Get, Set, and Delete; requests must fail open and succeed with 200 OK.
	custom.mu.Lock()
	custom.getErr = errors.New("redis get timeout")
	custom.setErr = errors.New("redis set timeout")
	custom.deleteErr = errors.New("redis delete timeout")
	custom.mu.Unlock()

	rec3 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if rec3.Code != http.StatusOK {
		t.Fatalf("GET with failing store code = %d, want 200: %s", rec3.Code, rec3.Body.String())
	}
	if upstream.calls != 2 {
		t.Fatalf("upstream.calls = %d, want 2 after fail-open Get", upstream.calls)
	}

	recDel := serve(h, newClusterRequest(http.MethodDelete, "/api/v1/namespaces/default/pods/p1", nil))
	if recDel.Code != http.StatusOK {
		t.Fatalf("DELETE with failing store code = %d, want 200: %s", recDel.Code, recDel.Body.String())
	}
	custom.mu.Lock()
	getCalls, setCalls, delCalls := custom.getCalls, custom.setCalls, custom.deleteCalls
	custom.mu.Unlock()
	if getCalls < 3 || setCalls < 2 || delCalls < 1 {
		t.Errorf("store calls get=%d set=%d delete=%d, want >= 3, 2, 1", getCalls, setCalls, delCalls)
	}

	// The first GET's entry outlived the refused delete; it must not answer once the store heals.
	custom.mu.Lock()
	custom.getErr, custom.setErr, custom.deleteErr = nil, nil, nil
	custom.mu.Unlock()
	if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET after a refused invalidation delete Cache-Status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
}

func TestHandlerCacheHitMissAndObservability(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	var nowMu sync.Mutex
	clock := func() time.Time {
		nowMu.Lock()
		defer nowMu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		nowMu.Lock()
		now = now.Add(d)
		nowMu.Unlock()
	}

	metrics := NewMetrics()
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = clock

	var upstreamCalls atomic.Int32
	// servicesGate holds the upstream's answer for the services path, which only step 4 requests.
	servicesGate := make(chan struct{})

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			if req.URL.Path == "/api/v1/namespaces/default/services" {
				<-servicesGate
			}
			n := upstreamCalls.Add(1)
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","call":` + strconv.Itoa(int(n)) + `}`)),
			}, nil
		},
	}

	h, err := NewHandler(Config{
		Authenticator: shellCaller,
		Upstream:      upstream,
		Policy:        Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true},
		Logger:        slog.New(slog.DiscardHandler),
		Metrics:       metrics,
		Cache: &CacheConfig{
			Store:              store,
			DefaultResourceTTL: 10 * time.Second,
			Now:                clock,
		},
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}

	// 1. Resource LIST and GET: cache miss followed by cache hit with Age header.
	for _, path := range []string{
		"/api/v1/namespaces/default/pods",
		"/api/v1/namespaces/default/pods/pod-a",
		"/openapi/v2",
		"/apis",
	} {
		recMiss := serve(h, newClusterRequest(http.MethodGet, path, nil))
		if recMiss.Code != http.StatusOK {
			t.Fatalf("GET %s miss code = %d: %s", path, recMiss.Code, recMiss.Body.String())
		}
		if got := recMiss.Header().Get(headerCacheStatus); got != cacheStatusMiss {
			t.Errorf("GET %s first Cache-Status = %q, want %q", path, got, cacheStatusMiss)
		}

		advance(2 * time.Second)
		recHit := serve(h, newClusterRequest(http.MethodGet, path, nil))
		if recHit.Code != http.StatusOK {
			t.Fatalf("GET %s hit code = %d: %s", path, recHit.Code, recHit.Body.String())
		}
		if got := recHit.Header().Get(headerCacheStatus); got != cacheStatusHit {
			t.Errorf("GET %s second Cache-Status = %q, want %q", path, got, cacheStatusHit)
		}
		if got := recHit.Header().Get(headerAge); got != "2" {
			t.Errorf("GET %s second Age = %q, want 2", path, got)
		}
		if recHit.Body.String() != recMiss.Body.String() {
			t.Errorf("GET %s hit body = %q, want %q", path, recHit.Body.String(), recMiss.Body.String())
		}
	}

	// 2. Non-cached paths and verbs: /healthz, /livez, /readyz, watch=true, pods/log, and ?dryRun=All writes.
	nonCached := []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodGet, "/healthz", ""},
		{http.MethodGet, "/livez", ""},
		{http.MethodGet, "/readyz", ""},
		{http.MethodGet, "/api/v1/namespaces/default/pods?watch=true", ""},
		{http.MethodGet, "/api/v1/namespaces/default/pods/pod-a/log", ""},
		{http.MethodPost, "/api/v1/namespaces/default/configmaps?dryRun=All", `{"apiVersion":"v1","kind":"ConfigMap"}`},
	}
	for _, tc := range nonCached {
		before := upstreamCalls.Load()
		for i := 0; i < 2; i++ {
			var bodyReader io.Reader
			if tc.body != "" {
				bodyReader = strings.NewReader(tc.body)
			}
			rec := serve(h, newClusterRequest(tc.method, tc.path, bodyReader))
			if rec.Code != http.StatusOK {
				t.Fatalf("%s %s code = %d: %s", tc.method, tc.path, rec.Code, rec.Body.String())
			}
			if got := rec.Header().Get(headerCacheStatus); got != "" {
				t.Errorf("%s %s unexpected Cache-Status = %q", tc.method, tc.path, got)
			}
		}
		if got := upstreamCalls.Load() - before; got != 2 {
			t.Errorf("%s %s upstream calls = %d, want 2 (never cached)", tc.method, tc.path, got)
		}
	}

	// 3. Trigger a bypass metric via Cache-Control: no-store.
	bypassReq := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	bypassReq.Header.Set(headerCacheControl, "no-store")
	if rec := serve(h, bypassReq); rec.Header().Get(headerCacheStatus) != cacheStatusBypass {
		t.Errorf("no-store Cache-Status = %q, want %q", rec.Header().Get(headerCacheStatus), cacheStatusBypass)
	}

	// 4. Trigger a coalesced metric with two concurrent requests on /api/v1/namespaces/default/services.
	// The upstream is released only once both have joined the one fetch: released earlier, the
	// first would store its response and the second would be a hit.
	var wg sync.WaitGroup
	wg.Add(2)
	for i := 0; i < 2; i++ {
		go func() {
			defer wg.Done()
			serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/services", nil))
		}()
	}
	releaseOnceJoined(t, h, 2, servicesGate)
	wg.Wait()

	exposition := scrapeMetricsText(t, metrics)
	for _, want := range []string{
		`kubeagents_kube_proxy_cache_requests_total{resource="pods",result="miss",verb="list"} 1`,
		`kubeagents_kube_proxy_cache_requests_total{resource="pods",result="hit",verb="list"} 1`,
		`kubeagents_kube_proxy_cache_requests_total{resource="pods",result="bypass",verb="list"} 1`,
		`kubeagents_kube_proxy_cache_requests_total{resource="discovery",result="miss",verb="discovery"} 2`,
		`kubeagents_kube_proxy_cache_requests_total{resource="discovery",result="hit",verb="discovery"} 2`,
		`kubeagents_kube_proxy_cache_requests_total{resource="services",result="miss",verb="list"} 1`,
		`kubeagents_kube_proxy_cache_requests_total{resource="services",result="coalesced",verb="list"} 1`,
	} {
		if !strings.Contains(exposition, want) {
			t.Errorf("metrics exposition missing %q\nFull exposition:\n%s", want, exposition)
		}
	}

	// 5. Trigger TTL expiration and capacity eviction metrics and verify occupancy gauges.
	// Advance to t=13s so /api/v1/namespaces/default/pods (stored at t=0, TTL 10s) and
	// pod-a (stored at t=2s, TTL 10s) are expired while services (stored at t=8s, TTL 10s) remains fresh.
	advance(5 * time.Second)
	if !nonCachedDiscoveryPaths.Has("/metrics") {
		t.Fatalf("nonCachedDiscoveryPaths must include /metrics so live Prometheus scrapes are not cached")
	}
	if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods/pod-a", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("expired pod-a status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	// Tightening maxBytes forces Set to evict the remaining expired pods entry and one cold entry by capacity.
	store.mu.Lock()
	store.maxBytes = store.usedBytes - 10
	store.mu.Unlock()
	if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/configmaps", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("configmaps miss status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}

	st := store.Stats()
	if st.ExpiredEvicted != 2 || st.CapacityEvicted != 1 || st.Entries != 4 || st.Bytes <= 0 {
		t.Fatalf("Stats() = %+v, want ExpiredEvicted=2 CapacityEvicted=1 Entries=4 Bytes>0", st)
	}
	expositionAfterEvict := scrapeMetricsText(t, metrics)
	for _, want := range []string{
		`kubeagents_kube_proxy_cache_evictions_total{reason="expired"} 2`,
		`kubeagents_kube_proxy_cache_evictions_total{reason="capacity"} 1`,
		`kubeagents_kube_proxy_cache_bytes ` + strconv.FormatInt(st.Bytes, 10),
		`kubeagents_kube_proxy_cache_entries ` + strconv.Itoa(st.Entries),
	} {
		if !strings.Contains(expositionAfterEvict, want) {
			t.Errorf("eviction metrics exposition missing %q\nFull exposition:\n%s", want, expositionAfterEvict)
		}
	}
}

func TestHandlerCacheControlDirectives(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = func() time.Time { return now }

	var respCacheControl string
	var callCount int
	upstream := &recordingTransport{
		response: func(req *http.Request) *http.Response {
			callCount++
			hdr := http.Header{headerContentType: []string{contentTypeJSON}}
			if respCacheControl != "" {
				hdr.Set(headerCacheControl, respCacheControl)
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     hdr,
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","seq":` + strconv.Itoa(callCount) + `}`)),
				Request:    req,
			}
		},
	}

	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache: &CacheConfig{
			Store:              store,
			DefaultResourceTTL: 5 * time.Second,
			Now:                func() time.Time { return now },
		},
	})

	const podsPath = "/api/v1/namespaces/default/pods"

	// 1. Request Cache-Control: no-store bypasses read and write.
	reqNoStore := newClusterRequest(http.MethodGet, podsPath, nil)
	reqNoStore.Header.Set(headerCacheControl, "no-store")
	rec := serve(h, reqNoStore)
	if got := rec.Header().Get(headerCacheStatus); got != cacheStatusBypass {
		t.Fatalf("no-store Cache-Status = %q, want %q", got, cacheStatusBypass)
	}
	if store.Len() != 0 {
		t.Fatalf("store.Len() = %d after no-store, want 0", store.Len())
	}

	// Populate cache (seq 2).
	rec = serve(h, newClusterRequest(http.MethodGet, podsPath, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":2`) {
		t.Fatalf("populate got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}

	// 2. Request Cache-Control: no-cache forces upstream refresh (seq 3) and updates cache.
	reqNoCache := newClusterRequest(http.MethodGet, podsPath, nil)
	reqNoCache.Header.Set(headerCacheControl, "no-cache")
	rec = serve(h, reqNoCache)
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":3`) {
		t.Fatalf("no-cache got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}
	rec = serve(h, newClusterRequest(http.MethodGet, podsPath, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusHit || !strings.Contains(rec.Body.String(), `"seq":3`) {
		t.Fatalf("after no-cache, hit got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}

	// 3. Request Cache-Control: max-age=0 forces upstream refresh (seq 4) and updates cache.
	reqZeroMaxAge := newClusterRequest(http.MethodGet, podsPath, nil)
	reqZeroMaxAge.Header.Set(headerCacheControl, "max-age=0")
	rec = serve(h, reqZeroMaxAge)
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":4`) {
		t.Fatalf("max-age=0 got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}
	rec = serve(h, newClusterRequest(http.MethodGet, podsPath, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusHit || !strings.Contains(rec.Body.String(), `"seq":4`) {
		t.Fatalf("after max-age=0, hit got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}

	// 4. Request Cache-Control: max-age=2 rejects a 3-second-old entry, whereas normal GET accepts it.
	now = now.Add(3 * time.Second)
	rec = serve(h, newClusterRequest(http.MethodGet, podsPath, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusHit || rec.Header().Get(headerAge) != "3" {
		t.Fatalf("at age 3s normal GET got status=%q age=%q", rec.Header().Get(headerCacheStatus), rec.Header().Get(headerAge))
	}
	reqMaxAge2 := newClusterRequest(http.MethodGet, podsPath, nil)
	reqMaxAge2.Header.Set(headerCacheControl, "max-age=2")
	rec = serve(h, reqMaxAge2)
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":5`) {
		t.Fatalf("at age 3s max-age=2 got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}

	// 5. Request Cache-Control: max-stale=5 accepts an entry past its FreshTTL when stored TTL permits.
	// Set upstream Cache-Control: max-age=2 so FreshTTL is 2s while storeTTL remains 5s.
	respCacheControl = "max-age=2"
	reqRefresh := newClusterRequest(http.MethodGet, podsPath, nil)
	reqRefresh.Header.Set(headerCacheControl, "no-cache")
	rec = serve(h, reqRefresh)
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":6`) {
		t.Fatalf("refresh with upstream max-age=2 got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}
	respCacheControl = ""

	// Advance 4s: entry is still in MemoryCacheStore (storeTTL=5s), but age (4s) > FreshTTL (2s).
	now = now.Add(4 * time.Second)
	reqMaxStale := newClusterRequest(http.MethodGet, podsPath, nil)
	reqMaxStale.Header.Set(headerCacheControl, "max-stale=5")
	rec = serve(h, reqMaxStale)
	if rec.Header().Get(headerCacheStatus) != cacheStatusHit || rec.Header().Get(headerAge) != "4" {
		t.Fatalf("max-stale=5 at age 4s got status=%q age=%q, want hit and age 4", rec.Header().Get(headerCacheStatus), rec.Header().Get(headerAge))
	}

	// Without max-stale, the 4s-old entry (FreshTTL=2s) is stale and triggers a miss (seq 7).
	rec = serve(h, newClusterRequest(http.MethodGet, podsPath, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec.Body.String(), `"seq":7`) {
		t.Fatalf("without max-stale at age 4s got status=%q body=%s", rec.Header().Get(headerCacheStatus), rec.Body.String())
	}

	// 6. Upstream response Cache-Control: no-store and max-age=0 bypass storing, whereas
	// kube-apiserver's default "no-cache, private" header caches under the configured TTL.
	for _, directive := range []string{"no-store", "max-age=0"} {
		respCacheControl = directive
		target := "/api/v1/namespaces/default/services?mode=" + directive
		beforeCalls := callCount
		rec1 := serve(h, newClusterRequest(http.MethodGet, target, nil))
		if got := rec1.Header().Get(headerCacheStatus); got != cacheStatusBypass {
			t.Errorf("upstream %s first Cache-Status = %q, want %q", directive, got, cacheStatusBypass)
		}
		rec2 := serve(h, newClusterRequest(http.MethodGet, target, nil))
		if got := rec2.Header().Get(headerCacheStatus); got != cacheStatusBypass {
			t.Errorf("upstream %s second Cache-Status = %q, want %q", directive, got, cacheStatusBypass)
		}
		if callCount-beforeCalls != 2 {
			t.Errorf("upstream %s callCount delta = %d, want 2", directive, callCount-beforeCalls)
		}
	}

	respCacheControl = "no-cache, private"
	const apiserverDefaultTarget = "/api/v1/namespaces/default/services?mode=apiserver-default"
	beforeCalls := callCount
	rec1 := serve(h, newClusterRequest(http.MethodGet, apiserverDefaultTarget, nil))
	if got := rec1.Header().Get(headerCacheStatus); got != cacheStatusMiss {
		t.Errorf("upstream no-cache, private first Cache-Status = %q, want %q", got, cacheStatusMiss)
	}
	rec2 := serve(h, newClusterRequest(http.MethodGet, apiserverDefaultTarget, nil))
	if got := rec2.Header().Get(headerCacheStatus); got != cacheStatusHit {
		t.Errorf("upstream no-cache, private second Cache-Status = %q, want %q", got, cacheStatusHit)
	}
	if callCount-beforeCalls != 1 {
		t.Errorf("upstream no-cache, private callCount delta = %d, want 1", callCount-beforeCalls)
	}
}

func TestHandlerCacheAcceptAndClusterIsolation(t *testing.T) {
	var calls int
	upstream := &recordingTransport{
		response: func(req *http.Request) *http.Response {
			calls++
			body := `{"cluster":` + strconv.Quote(req.Header.Get("X-Test-Cluster")) +
				`,"accept":` + strconv.Quote(req.Header.Get(headerAccept)) +
				`,"encoding":` + strconv.Quote(req.Header.Get(headerAcceptEncoding)) +
				`,"call":` + strconv.Itoa(calls) + `}`
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(body)),
				Request:    req,
			}
		},
	}

	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache:    &CacheConfig{DefaultResourceTTL: 10 * time.Second},
	})

	// 1. Accept: Table vs Accept: application/json do not collide.
	reqJSON := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	reqJSON.Header.Set(headerAccept, contentTypeJSON)
	recJSON1 := serve(h, reqJSON)
	if recJSON1.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("JSON first request status = %q, want miss", recJSON1.Header().Get(headerCacheStatus))
	}

	reqTable := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	reqTable.Header.Set(headerAccept, acceptTable)
	recTable1 := serve(h, reqTable)
	if recTable1.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("Table first request status = %q, want miss", recTable1.Header().Get(headerCacheStatus))
	}
	if recJSON1.Body.String() == recTable1.Body.String() {
		t.Errorf("Table and JSON responses collided: %s", recTable1.Body.String())
	}

	// 2. Accept-Encoding: gzip vs identity do not collide.
	reqGzip := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	reqGzip.Header.Set(headerAccept, contentTypeJSON)
	reqGzip.Header.Set(headerAcceptEncoding, encodingGzip)
	recGzip := serve(h, reqGzip)
	if recGzip.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("gzip first request status = %q, want miss", recGzip.Header().Get(headerCacheStatus))
	}

	// 3. Different /clusters/{id} prefixes do not collide.
	recClusterA := serve(h, newClusterRequest(http.MethodGet, "/clusters/kind-alpha/api/v1/namespaces/default/pods", nil))
	if recClusterA.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("kind-alpha first request status = %q, want miss", recClusterA.Header().Get(headerCacheStatus))
	}
	recClusterB := serve(h, newClusterRequest(http.MethodGet, "/clusters/kind-beta/api/v1/namespaces/default/pods", nil))
	if recClusterB.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("kind-beta first request status = %q, want miss", recClusterB.Header().Get(headerCacheStatus))
	}
	recClusterAHit := serve(h, newClusterRequest(http.MethodGet, "/clusters/kind-alpha/api/v1/namespaces/default/pods", nil))
	if recClusterAHit.Header().Get(headerCacheStatus) != cacheStatusHit || recClusterAHit.Body.String() != recClusterA.Body.String() {
		t.Fatalf("kind-alpha second request status = %q, want hit matching first response", recClusterAHit.Header().Get(headerCacheStatus))
	}

	// 4. Query parameter canonicalization: ?b=2&a=1 hits cache populated by ?a=1&b=2.
	recQuery1 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods?a=1&b=2", nil))
	if recQuery1.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("?a=1&b=2 status = %q, want miss", recQuery1.Header().Get(headerCacheStatus))
	}
	recQuery2 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods?b=2&a=1", nil))
	if recQuery2.Header().Get(headerCacheStatus) != cacheStatusHit || recQuery2.Body.String() != recQuery1.Body.String() {
		t.Fatalf("?b=2&a=1 status = %q, want hit matching ?a=1&b=2", recQuery2.Header().Get(headerCacheStatus))
	}
}

type countingGetStore struct {
	*MemoryCacheStore
	gets    atomic.Int32
	allSeen chan struct{}
	target  int32
}

func (s *countingGetStore) Get(ctx context.Context, key string) ([]byte, bool, error) {
	if s.gets.Add(1) == s.target {
		close(s.allSeen)
	}
	return s.MemoryCacheStore.Get(ctx, key)
}

// waitForFlightWaiters blocks until the handler's cache holds exactly one fetch in flight
// with want callers waiting on it, read under the cache's own lock. A caller counted there
// has joined the fetch and takes its result, so a test that releases the upstream after
// this returns knows which callers coalesced. When the count is not reached in
// flightJoinTimeout it calls unblock, which must release the held upstream so the test's
// goroutines can finish, and fails the test.
func waitForFlightWaiters(t *testing.T, h http.Handler, want int, unblock func()) {
	t.Helper()
	c := h.(*handler).cache
	deadline := time.Now().Add(flightJoinTimeout)
	for {
		c.flightMu.Lock()
		flights := len(c.flights)
		waiters := make([]int, 0, flights)
		for _, call := range c.flights {
			waiters = append(waiters, call.waiters)
		}
		c.flightMu.Unlock()
		if flights == 1 && waiters[0] == want {
			return
		}
		if time.Now().After(deadline) {
			unblock()
			t.Fatalf("after %v the cache has %d fetches in flight with waiters %v, want 1 fetch with %d waiters",
				flightJoinTimeout, flights, waiters, want)
		}
		time.Sleep(flightJoinPollInterval)
	}
}

// releaseOnceJoined closes release, the channel holding the upstream, once want callers
// wait on the one fetch in flight.
func releaseOnceJoined(t *testing.T, h http.Handler, want int, release chan struct{}) {
	t.Helper()
	waitForFlightWaiters(t, h, want, func() { close(release) })
	close(release)
}

func TestHandlerCacheSingleflightCoalescing(t *testing.T) {
	const workers = 10
	store := &countingGetStore{
		MemoryCacheStore: NewMemoryCacheStore(DefaultCacheMaxBytes),
		allSeen:          make(chan struct{}),
		target:           workers,
	}
	releaseUpstream := make(chan struct{})
	var upstreamCalls atomic.Int32

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			upstreamCalls.Add(1)
			<-releaseUpstream
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","items":[]}`)),
				Request:    req,
			}, nil
		},
	}

	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache:    &CacheConfig{Store: store},
	})

	recorders := make([]*httptest.ResponseRecorder, workers)
	var wg sync.WaitGroup
	wg.Add(workers)
	for i := 0; i < workers; i++ {
		go func(idx int) {
			defer wg.Done()
			recorders[idx] = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		}(i)
	}

	// Wait until all 10 requests have checked Store.Get and joined the one fetch.
	<-store.allSeen
	releaseOnceJoined(t, h, workers, releaseUpstream)
	wg.Wait()

	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream.calls = %d, want 1", got)
	}

	var misses, coalesced int
	for i, rec := range recorders {
		if rec.Code != http.StatusOK {
			t.Fatalf("worker %d code = %d, want 200", i, rec.Code)
		}
		switch rec.Header().Get(headerCacheStatus) {
		case cacheStatusMiss:
			misses++
		case cacheStatusCoalesced:
			coalesced++
			if age := rec.Header().Get(headerAge); age != "0" {
				t.Errorf("coalesced response Age = %q, want 0", age)
			}
		default:
			t.Errorf("worker %d unexpected Cache-Status = %q", i, rec.Header().Get(headerCacheStatus))
		}
	}
	if misses != 1 || coalesced != workers-1 {
		t.Errorf("misses=%d coalesced=%d, want misses=1 coalesced=%d", misses, coalesced, workers-1)
	}
}

func TestHandlerCacheStreamingBypassOverMaxEntryBytes(t *testing.T) {
	const maxEntry = 64
	largeBody := `{"kind":"PodList","apiVersion":"v1","padding":"` + strings.Repeat("x", 256) + `"}`

	for _, tc := range []struct {
		name          string
		contentLength int64
	}{
		{"known Content-Length > MaxEntryBytes", int64(len(largeBody))},
		{"chunked ContentLength -1 > MaxEntryBytes", -1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := NewMemoryCacheStore(DefaultCacheMaxBytes)
			upstream := &recordingTransport{
				response: func(req *http.Request) *http.Response {
					hdr := http.Header{headerContentType: []string{contentTypeJSON}}
					if tc.contentLength >= 0 {
						hdr.Set(headerContentLength, strconv.FormatInt(tc.contentLength, 10))
					}
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        hdr,
						Body:          io.NopCloser(strings.NewReader(largeBody)),
						ContentLength: tc.contentLength,
						Request:       req,
					}
				},
			}

			h, _ := newTestHandler(t, Config{
				Upstream: upstream,
				Cache: &CacheConfig{
					Store:         store,
					MaxEntryBytes: maxEntry,
				},
			})

			rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
			if rec.Code != http.StatusOK {
				t.Fatalf("code = %d, want 200", rec.Code)
			}
			if got := rec.Header().Get(headerCacheStatus); got != cacheStatusBypass {
				t.Errorf("Cache-Status = %q, want %q", got, cacheStatusBypass)
			}
			if rec.Body.String() != largeBody {
				t.Errorf("body length = %d, want full uncorrupted body of length %d", rec.Body.Len(), len(largeBody))
			}
			if store.Len() != 0 || store.UsedBytes() != 0 {
				t.Errorf("store Len=%d UsedBytes=%d, want 0", store.Len(), store.UsedBytes())
			}
		})
	}
}

func TestHandlerCacheSecretRedactionAndMutationInvalidation(t *testing.T) {
	const rawSecretToken = "super-secret-token"
	encodedSecretToken := base64.StdEncoding.EncodeToString([]byte(rawSecretToken))

	secretObjectFixture := `{"apiVersion":"v1","kind":"Secret","type":"Opaque",` +
		`"metadata":{"name":"s1","namespace":"default","annotations":{` +
		`"kubectl.kubernetes.io/last-applied-configuration":"{\"data\":{\"token\":\"` + encodedSecretToken + `\"}}"}},` +
		`"data":{"token":"` + encodedSecretToken + `"},"stringData":{"plain":"` + rawSecretToken + `"}}`

	secretPartialFixture := `{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadata",` +
		`"metadata":{"name":"s1","namespace":"default","annotations":{` +
		`"kubectl.kubernetes.io/last-applied-configuration":"{\"data\":{\"token\":\"` + encodedSecretToken + `\"}}","team":"core"},` +
		`"managedFields":[{"manager":"kubectl","fieldsV1":{"f:data":{".":{},"f:token":{}}}}]}}`

	secretTableFixture := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[],` +
		`"rows":[{"cells":["s1","Opaque",1,"1m"],"object":` + secretObjectFixture + `}]}`

	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	var statusOverride int
	var callSeq int

	upstream := &recordingTransport{
		response: func(req *http.Request) *http.Response {
			callSeq++
			if statusOverride != 0 {
				return &http.Response{
					StatusCode: statusOverride,
					Header:     http.Header{headerContentType: []string{contentTypeJSON}},
					Body:       io.NopCloser(strings.NewReader(`{"apiVersion":"v1","kind":"Status","status":"Failure","code":` + strconv.Itoa(statusOverride) + `}`)),
					Request:    req,
				}
			}
			if strings.Contains(req.URL.Path, "/secrets") {
				body := secretPartialFixture
				if strings.Contains(req.Header.Get(headerAccept), "as=Table") {
					body = secretTableFixture
				}
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{headerContentType: []string{contentTypeJSON}},
					Body:       io.NopCloser(strings.NewReader(body)),
					Request:    req,
				}
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","seq":` + strconv.Itoa(callSeq) + `}`)),
				Request:    req,
			}
		},
	}

	metrics := NewMetrics()
	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Policy:   Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Metrics:  metrics,
		Cache:    &CacheConfig{Store: store, DefaultResourceTTL: 10 * time.Second},
	})

	// 1. Secret redaction before cache storage and isolation across Secret, PartialObjectMetadata, and Table views.
	secretViews := []struct {
		name       string
		accept     string
		wantKind   string
		wantRedVal bool
	}{
		{"Secret view", contentTypeJSON, kindSecret, true},
		{"PartialObjectMetadata view", acceptPartial, asPartial, false},
		{"Table view", acceptTable, asTable, true},
	}
	for _, sv := range secretViews {
		req1 := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/s1", nil)
		req1.Header.Set(headerAccept, sv.accept)
		rec1 := serve(h, req1)
		if rec1.Code != http.StatusOK || rec1.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Fatalf("%s first GET code=%d status=%q: %s", sv.name, rec1.Code, rec1.Header().Get(headerCacheStatus), rec1.Body.String())
		}
		obj := decodeObject(t, rec1.Body.Bytes())
		if obj[fieldKind] != sv.wantKind {
			t.Errorf("%s kind = %v, want %q", sv.name, obj[fieldKind], sv.wantKind)
		}
		if sv.wantRedVal && !strings.Contains(rec1.Body.String(), redactedValue) {
			t.Errorf("%s body missing redacted placeholder %q: %s", sv.name, redactedValue, rec1.Body.String())
		}

		req2 := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/s1", nil)
		req2.Header.Set(headerAccept, sv.accept)
		rec2 := serve(h, req2)
		if rec2.Code != http.StatusOK || rec2.Header().Get(headerCacheStatus) != cacheStatusHit {
			t.Fatalf("%s second GET code=%d status=%q", sv.name, rec2.Code, rec2.Header().Get(headerCacheStatus))
		}
	}

	// Inspect raw bytes in MemoryCacheStore to verify raw secret material never entered memory.
	store.mu.Lock()
	if len(store.items) != 3 {
		t.Errorf("store has %d secret entries, want 3 isolated views", len(store.items))
	}
	for k, ent := range store.items {
		if bytes.Contains(ent.value, []byte(rawSecretToken)) || bytes.Contains(ent.value, []byte(encodedSecretToken)) {
			t.Errorf("cache key %q contains unredacted secret material: %s", k, ent.value)
		}
	}
	store.mu.Unlock()

	// 2. Mutation invalidation in ModeReadWrite:
	// Populate GET and LIST for default/pods, cluster-wide /api/v1/pods, and kube-system/pods.
	pathsToWarm := []string{
		"/api/v1/namespaces/default/pods/p1",
		"/api/v1/namespaces/default/pods",
		"/api/v1/pods",
		"/api/v1/namespaces/kube-system/pods",
	}
	for _, p := range pathsToWarm {
		if rec := serve(h, newClusterRequest(http.MethodGet, p, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Fatalf("warm %s status = %q, want miss", p, rec.Header().Get(headerCacheStatus))
		}
	}

	// A dryRun=All write does not invalidate cached entries.
	dryRunPost := newClusterRequest(http.MethodPost, "/api/v1/namespaces/default/pods?dryRun=All", strings.NewReader(`{"apiVersion":"v1","kind":"Pod"}`))
	if rec := serve(h, dryRunPost); rec.Code != http.StatusOK {
		t.Fatalf("dryRun POST code = %d", rec.Code)
	}
	if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("after dryRun POST, default/pods status = %q, want hit", rec.Header().Get(headerCacheStatus))
	}

	// A non-dry-run POST on default/pods invalidates default/pods GET, default/pods LIST, and cluster-wide /api/v1/pods,
	// while leaving kube-system/pods cached.
	realPost := newClusterRequest(http.MethodPost, "/api/v1/namespaces/default/pods", strings.NewReader(`{"apiVersion":"v1","kind":"Pod"}`))
	if rec := serve(h, realPost); rec.Code != http.StatusOK {
		t.Fatalf("POST default/pods code = %d", rec.Code)
	}
	for _, invalidated := range []string{
		"/api/v1/namespaces/default/pods/p1",
		"/api/v1/namespaces/default/pods",
		"/api/v1/pods",
	} {
		if rec := serve(h, newClusterRequest(http.MethodGet, invalidated, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Errorf("after POST default/pods, %s status = %q, want miss", invalidated, rec.Header().Get(headerCacheStatus))
		}
	}
	if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/kube-system/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Errorf("after POST default/pods, kube-system/pods status = %q, want hit", rec.Header().Get(headerCacheStatus))
	}

	// Non-dry-run DELETE on default/pods/p1 also invalidates default/pods and /api/v1/pods.
	if rec := serve(h, newClusterRequest(http.MethodDelete, "/api/v1/namespaces/default/pods/p1", nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE default/pods/p1 code = %d", rec.Code)
	}
	for _, invalidated := range []string{
		"/api/v1/namespaces/default/pods/p1",
		"/api/v1/namespaces/default/pods",
		"/api/v1/pods",
	} {
		if rec := serve(h, newClusterRequest(http.MethodGet, invalidated, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Errorf("after DELETE default/pods/p1, %s status = %q, want miss", invalidated, rec.Header().Get(headerCacheStatus))
		}
	}

	// 3. Upstream 403 Forbidden and 401 Unauthorized on a resource invalidate cached entries for that resource scope.
	for _, authCode := range []int{http.StatusForbidden, http.StatusUnauthorized} {
		// Ensure default/pods is cached.
		_ = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusHit {
			t.Fatalf("before %d test, default/pods status = %q, want hit", authCode, rec.Header().Get(headerCacheStatus))
		}

		// Trigger upstream 403/401 on another pod in the same namespace resource scope.
		statusOverride = authCode
		recAuth := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods/forbidden-pod", nil))
		if recAuth.Code != authCode {
			t.Fatalf("expected %d, got %d", authCode, recAuth.Code)
		}
		statusOverride = 0

		// Verify default/pods was invalidated by the auth failure.
		if rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Errorf("after upstream %d, default/pods status = %q, want miss", authCode, rec.Header().Get(headerCacheStatus))
		}
	}

	st := store.Stats()
	if st.Entries != 5 || st.Bytes <= 0 {
		t.Fatalf("Stats() = %+v, want Entries=5 Bytes>0", st)
	}
	exposition := scrapeMetricsText(t, metrics)
	for _, want := range []string{
		`kubeagents_kube_proxy_cache_evictions_total{reason="invalidated"} 10`,
		`kubeagents_kube_proxy_cache_bytes ` + strconv.FormatInt(st.Bytes, 10),
		`kubeagents_kube_proxy_cache_entries ` + strconv.Itoa(st.Entries),
	} {
		if !strings.Contains(exposition, want) {
			t.Errorf("metrics exposition missing %q\nFull exposition:\n%s", want, exposition)
		}
	}
}

func TestHandlerCacheLeaderCancelRefreshEvictionAndExpiredInvalidation(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	var nowMu sync.Mutex
	clock := func() time.Time {
		nowMu.Lock()
		defer nowMu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		nowMu.Lock()
		now = now.Add(d)
		nowMu.Unlock()
	}

	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = clock
	metrics := NewMetrics()

	var statusOverride atomic.Int32
	var respCCOverride atomic.Value
	respCCOverride.Store("")
	leaderEntered := make(chan struct{})
	releaseLeader := make(chan struct{})
	var closeOnce sync.Once
	var callSeq atomic.Int32

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			if req.URL.Path == "/api/v1/namespaces/default/services" {
				closeOnce.Do(func() { close(leaderEntered) })
				<-releaseLeader
				if err := req.Context().Err(); err != nil {
					return nil, err
				}
			}
			seq := callSeq.Add(1)
			code := int(statusOverride.Load())
			if code == 0 {
				code = http.StatusOK
			}
			hdr := http.Header{headerContentType: []string{contentTypeJSON}}
			if cc, _ := respCCOverride.Load().(string); cc != "" {
				hdr.Set(headerCacheControl, cc)
			}
			return &http.Response{
				StatusCode: code,
				Header:     hdr,
				Body:       io.NopCloser(strings.NewReader(`{"kind":"List","apiVersion":"v1","seq":` + strconv.Itoa(int(seq)) + `}`)),
				Request:    req,
			}, nil
		},
	}

	h, err := NewHandler(Config{
		Authenticator: shellCaller,
		Upstream:      upstream,
		Policy:        Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Logger:        slog.New(slog.DiscardHandler),
		Metrics:       metrics,
		Cache: &CacheConfig{
			Store:              store,
			DefaultResourceTTL: 10 * time.Second,
			Now:                clock,
		},
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}

	// 1. Singleflight leader context cancellation does not fail coalesced follower.
	ctxLeader, cancelLeader := context.WithCancel(context.Background())
	reqLeader := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/services", nil).WithContext(ctxLeader)
	reqFollower := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/services", nil)

	var recLeader, recFollower *httptest.ResponseRecorder
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		recLeader = serve(h, reqLeader)
	}()
	<-leaderEntered
	go func() {
		defer wg.Done()
		recFollower = serve(h, reqFollower)
	}()
	// The leader is canceled only once the follower has joined its fetch, and the upstream is
	// released only once the leader has left it: released earlier, the leader could take the
	// fetch's result instead of its cancellation.
	unblockLeader := func() { close(releaseLeader) }
	waitForFlightWaiters(t, h, 2, unblockLeader)
	cancelLeader()
	waitForFlightWaiters(t, h, 1, unblockLeader)
	close(releaseLeader)
	wg.Wait()

	if recLeader.Code != http.StatusBadGateway {
		t.Fatalf("canceled leader code = %d, want 502", recLeader.Code)
	}
	if recFollower.Code != http.StatusOK {
		t.Fatalf("coalesced follower code = %d, want 200: %s", recFollower.Code, recFollower.Body.String())
	}

	// 2. Forced refresh (no-cache / max-age=0) receiving non-200 or no-store evicts older entry.
	const podPath = "/api/v1/namespaces/default/pods/p1"
	if rec := serve(h, newClusterRequest(http.MethodGet, podPath, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("initial GET status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	if rec := serve(h, newClusterRequest(http.MethodGet, podPath, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("second GET status = %q, want hit", rec.Header().Get(headerCacheStatus))
	}

	statusOverride.Store(http.StatusNotFound)
	reqRefresh404 := newClusterRequest(http.MethodGet, podPath, nil)
	reqRefresh404.Header.Set(headerCacheControl, "no-cache")
	if rec := serve(h, reqRefresh404); rec.Code != http.StatusNotFound {
		t.Fatalf("refresh 404 code = %d, want 404", rec.Code)
	}
	statusOverride.Store(0)

	// Subsequent normal GET must miss because the 404 refresh evicted the stale 200 entry.
	if rec := serve(h, newClusterRequest(http.MethodGet, podPath, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET after 404 refresh status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}

	// Force refresh that returns 200 with upstream Cache-Control: no-store also evicts the older entry.
	respCCOverride.Store("no-store")
	reqRefreshNoStore := newClusterRequest(http.MethodGet, podPath, nil)
	reqRefreshNoStore.Header.Set(headerCacheControl, "max-age=0")
	if rec := serve(h, reqRefreshNoStore); rec.Header().Get(headerCacheStatus) != cacheStatusBypass {
		t.Fatalf("refresh no-store status = %q, want bypass", rec.Header().Get(headerCacheStatus))
	}
	respCCOverride.Store("")
	if rec := serve(h, newClusterRequest(http.MethodGet, podPath, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET after no-store refresh status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}

	// 3. Scope invalidation does not double-count entries that already expired before the mutation.
	advance(15 * time.Second)
	if rec := serve(h, newClusterRequest(http.MethodDelete, podPath, nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE after TTL expiration code = %d, want 200", rec.Code)
	}
	exposition := scrapeMetricsText(t, metrics)
	if strings.Contains(exposition, `kubeagents_kube_proxy_cache_evictions_total{reason="invalidated"}`) {
		t.Errorf("expired entry should not be counted as invalidated eviction:\n%s", exposition)
	}
}

type auditRecordingSink struct {
	mu     sync.Mutex
	events []AuditEvent
}

func (s *auditRecordingSink) Record(_ context.Context, ev AuditEvent) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.events = append(s.events, ev)
}

func (s *auditRecordingSink) snapshot() []AuditEvent {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]AuditEvent, len(s.events))
	copy(out, s.events)
	return out
}

func TestHandlerCacheSecretRefusalAuditAndLeaderCancelRace(t *testing.T) {
	store := &countingGetStore{
		MemoryCacheStore: NewMemoryCacheStore(DefaultCacheMaxBytes),
		allSeen:          make(chan struct{}),
		target:           2,
	}
	releaseUpstream := make(chan struct{})
	auditSink := &auditRecordingSink{}

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			<-releaseUpstream
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader("not-valid-json")),
				Request:    req,
			}, nil
		},
	}

	h, err := NewHandler(Config{
		Authenticator: shellCaller,
		Upstream:      upstream,
		Policy:        Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true},
		Audit:         auditSink,
		Logger:        slog.New(slog.DiscardHandler),
		Cache:         &CacheConfig{Store: store},
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}

	var rec1, rec2 *httptest.ResponseRecorder
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		rec1 = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/bad", nil))
	}()
	go func() {
		defer wg.Done()
		rec2 = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/bad", nil))
	}()

	<-store.allSeen
	releaseOnceJoined(t, h, 2, releaseUpstream)
	wg.Wait()

	if rec1.Code != http.StatusBadGateway || rec2.Code != http.StatusBadGateway {
		t.Fatalf("codes = (%d, %d), want (502, 502)", rec1.Code, rec2.Code)
	}
	events := auditSink.snapshot()
	if len(events) != 2 {
		t.Fatalf("len(events) = %d, want 2", len(events))
	}
	for i, ev := range events {
		if ev.StatusCode != http.StatusBadGateway || ev.Err == nil {
			t.Errorf("event[%d] StatusCode=%d Err=%v, want StatusCode=502 and non-nil Err", i, ev.StatusCode, ev.Err)
		}
	}

	// Verify no data race on AuditEvent.Err when the leader cancels while a follower remains waiting
	// on an unredactable Secret fetch.
	storeRace := &countingGetStore{
		MemoryCacheStore: NewMemoryCacheStore(DefaultCacheMaxBytes),
		allSeen:          make(chan struct{}),
		target:           2,
	}
	releaseRace := make(chan struct{})
	hRace, err := NewHandler(Config{
		Authenticator: shellCaller,
		Upstream: &fakeUpstream{
			handler: func(_ string, req *http.Request) (*http.Response, error) {
				<-releaseRace
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{headerContentType: []string{contentTypeJSON}},
					Body:       io.NopCloser(strings.NewReader("not-valid-json")),
					Request:    req,
				}, nil
			},
		},
		Policy: Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true},
		Audit:  &auditRecordingSink{},
		Logger: slog.New(slog.DiscardHandler),
		Cache:  &CacheConfig{Store: storeRace},
	})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}

	ctxCancel, cancel := context.WithCancel(context.Background())
	var wgRace sync.WaitGroup
	wgRace.Add(2)
	go func() {
		defer wgRace.Done()
		serve(hRace, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/race", nil).WithContext(ctxCancel))
	}()
	go func() {
		defer wgRace.Done()
		serve(hRace, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets/race", nil))
	}()
	<-storeRace.allSeen
	waitForFlightWaiters(t, hRace, 2, func() { close(releaseRace) })
	cancel()
	close(releaseRace)
	wgRace.Wait()
}

type trackingReadCloser struct {
	io.Reader
	closed atomic.Bool
}

func (r *trackingReadCloser) Close() error {
	r.closed.Store(true)
	return nil
}

func TestHandlerCacheFlightCancelTimeoutAndTooLargeCleanup(t *testing.T) {
	// 1. Sole waiter cancellation aborts upstream fetch immediately and does not wedge the key.
	entered := make(chan struct{})
	var callCount atomic.Int32
	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			if callCount.Add(1) == 1 {
				close(entered)
				<-req.Context().Done()
				return nil, req.Context().Err()
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","items":[]}`)),
				Request:    req,
			}, nil
		},
	}

	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache:    &CacheConfig{},
	})

	ctx1, cancel1 := context.WithCancel(context.Background())
	done1 := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		done1 <- serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil).WithContext(ctx1))
	}()
	<-entered
	cancel1()
	rec1 := <-done1
	if rec1.Code != http.StatusBadGateway {
		t.Fatalf("canceled sole waiter code = %d, want 502", rec1.Code)
	}

	rec2 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if rec2.Code != http.StatusOK {
		t.Fatalf("subsequent GET after canceled flight code = %d, want 200", rec2.Code)
	}

	// 2. Upstream stall is bounded by fetchTimeout.
	hTimeout, _ := newTestHandler(t, Config{
		Upstream: &fakeUpstream{
			handler: func(_ string, req *http.Request) (*http.Response, error) {
				<-req.Context().Done()
				return nil, req.Context().Err()
			},
		},
		Cache: &CacheConfig{},
	})
	hTimeout.(*handler).cache.fetchTimeout = 30 * time.Millisecond
	recTimeout := serve(hTimeout, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if recTimeout.Code != http.StatusBadGateway {
		t.Fatalf("stalled upstream code = %d, want 502", recTimeout.Code)
	}

	// 3. Unclaimed tooLarge streamResp.Body is closed when all waiters cancel.
	largeBody := strings.Repeat("x", 256)
	trackedBody := &trackingReadCloser{Reader: strings.NewReader(largeBody)}
	enteredLarge := make(chan struct{})
	releaseLarge := make(chan struct{})
	hLarge, _ := newTestHandler(t, Config{
		Upstream: &fakeUpstream{
			handler: func(_ string, req *http.Request) (*http.Response, error) {
				close(enteredLarge)
				<-releaseLarge
				return &http.Response{
					StatusCode:    http.StatusOK,
					Header:        http.Header{headerContentType: []string{contentTypeJSON}, headerContentLength: []string{strconv.Itoa(len(largeBody))}},
					Body:          trackedBody,
					ContentLength: int64(len(largeBody)),
					Request:       req,
				}, nil
			},
		},
		Cache: &CacheConfig{MaxEntryBytes: 32},
	})

	ctxLarge, cancelLarge := context.WithCancel(context.Background())
	doneLarge := make(chan struct{})
	go func() {
		defer close(doneLarge)
		serve(hLarge, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil).WithContext(ctxLarge))
	}()
	<-enteredLarge
	cancelLarge()
	<-doneLarge
	close(releaseLarge)

	deadline := time.Now().Add(time.Second)
	for !trackedBody.closed.Load() && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if !trackedBody.closed.Load() {
		t.Errorf("unclaimed tooLarge streamResp.Body was not closed after caller canceled")
	}
}

func TestHandlerCacheConditionalRequestBypassesFlightWithHeadersIntact(t *testing.T) {
	leaderArrived := make(chan struct{})
	releaseLeader := make(chan struct{})
	var upstreamCalls atomic.Int32

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			upstreamCalls.Add(1)
			if req.Header.Get(headerIfNoneMatch) != "" {
				return &http.Response{
					StatusCode: http.StatusNotModified,
					Header:     http.Header{"Etag": []string{`"v1"`}},
					Body:       io.NopCloser(strings.NewReader("")),
					Request:    req,
				}, nil
			}
			close(leaderArrived)
			<-releaseLeader
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}, "Etag": []string{`"v1"`}},
				Body:       io.NopCloser(strings.NewReader(`{"swagger":"2.0"}`)),
				Request:    req,
			}, nil
		},
	}
	h, _ := newTestHandler(t, Config{Upstream: upstream, Cache: &CacheConfig{}})

	var recUncond *httptest.ResponseRecorder
	done := make(chan struct{})
	go func() {
		defer close(done)
		recUncond = serve(h, newClusterRequest(http.MethodGet, "/openapi/v2", nil))
	}()
	<-leaderArrived

	// A conditional request arriving mid-flight neither joins it nor waits on it:
	// it reaches the upstream with its validator and gets the 304 meant for it.
	reqCond := newClusterRequest(http.MethodGet, "/openapi/v2", nil)
	reqCond.Header.Set(headerIfNoneMatch, `"v1"`)
	recCond := serve(h, reqCond)
	close(releaseLeader)
	<-done

	if recCond.Code != http.StatusNotModified || recCond.Header().Get(headerCacheStatus) != cacheStatusBypass {
		t.Errorf("conditional caller got %d %q, want 304 bypass", recCond.Code, recCond.Header().Get(headerCacheStatus))
	}
	if recUncond.Code != http.StatusOK || recUncond.Body.String() != `{"swagger":"2.0"}` || recUncond.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Errorf("unconditional caller got %d %q %q, want 200, the full body and miss",
			recUncond.Code, recUncond.Body.String(), recUncond.Header().Get(headerCacheStatus))
	}
	if n := upstreamCalls.Load(); n != 2 {
		t.Errorf("upstream calls = %d, want 2", n)
	}
}

func TestHandlerCacheConditionalRequestReachesUpstreamPastStoredDiscovery(t *testing.T) {
	var gen atomic.Int32
	gen.Store(1)
	var upstreamCalls atomic.Int32
	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			upstreamCalls.Add(1)
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}, headerCacheControl: []string{"no-cache, private"}},
				Body:       io.NopCloser(strings.NewReader(fmt.Sprintf(`{"gen":%d}`, gen.Load()))),
				Request:    req,
			}, nil
		},
	}
	h, _ := newTestHandler(t, Config{Upstream: upstream, Cache: &CacheConfig{}})

	get := func(header, value string) *httptest.ResponseRecorder {
		req := newClusterRequest(http.MethodGet, "/apis", nil)
		if header != "" {
			req.Header.Set(header, value)
		}
		return serve(h, req)
	}

	if rec := get("", ""); rec.Body.String() != `{"gen":1}` || rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("cold fetch = %q %q", rec.Body.String(), rec.Header().Get(headerCacheStatus))
	}
	gen.Store(2)
	if rec := get("", ""); rec.Body.String() != `{"gen":1}` || rec.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("warm fetch = %q %q, want the stored gen 1", rec.Body.String(), rec.Header().Get(headerCacheStatus))
	}
	// kubectl refetches discovery with a validator after a resource type misses.
	for _, hdr := range []struct{ name, value string }{
		{headerIfNoneMatch, `"gen1"`},
		{headerIfModifiedSince, "Wed, 21 Oct 2015 07:28:00 GMT"},
	} {
		rec := get(hdr.name, hdr.value)
		if rec.Code != http.StatusOK || rec.Body.String() != `{"gen":2}` || rec.Header().Get(headerCacheStatus) != cacheStatusBypass {
			t.Errorf("%s fetch = %d %q %q, want 200 gen 2 bypass", hdr.name, rec.Code, rec.Body.String(), rec.Header().Get(headerCacheStatus))
		}
	}
	if n := upstreamCalls.Load(); n != 3 {
		t.Errorf("upstream calls = %d, want 3", n)
	}
}

type switchAuthenticator struct{ reject atomic.Bool }

func (a *switchAuthenticator) AuthenticateRequest(r *http.Request) (*CallerIdentity, error) {
	if a.reject.Load() {
		return nil, errors.New("token expired")
	}
	return shellCaller.AuthenticateRequest(r)
}

func TestHandlerCacheInvalidationSkipsEntriesTheStoreDropped(t *testing.T) {
	custom := &faultyCacheStore{inner: NewMemoryCacheStore(DefaultCacheMaxBytes)}
	metrics := NewMetrics()
	h, _ := newTestHandler(t, Config{
		Policy:  Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Metrics: metrics,
		Cache:   &CacheConfig{Store: custom, DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("warm-up Cache-Status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	custom.mu.Lock()
	custom.forget = true
	custom.mu.Unlock()
	if rec := serve(h, newClusterRequest(http.MethodDelete, target+"/p1", nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE code = %d, want 200", rec.Code)
	}
	if exposition := scrapeMetricsText(t, metrics); strings.Contains(exposition, `kubeagents_kube_proxy_cache_evictions_total{reason="invalidated"}`) {
		t.Errorf("an entry the store already dropped was counted as invalidated:\n%s", exposition)
	}
}

func TestHandlerCacheWriteDuringStoreEvictsOlderFlightResult(t *testing.T) {
	custom := &faultyCacheStore{
		inner:      NewMemoryCacheStore(DefaultCacheMaxBytes),
		setEntered: make(chan struct{}, 1),
		setRelease: make(chan struct{}),
	}
	h, _ := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:  &CacheConfig{Store: custom, DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	done := make(chan struct{})
	go func() {
		defer close(done)
		serve(h, newClusterRequest(http.MethodGet, target, nil))
	}()
	// The flight has passed its epoch check and is storing; the write lands before the key
	// joins the scope index.
	<-custom.setEntered
	if rec := serve(h, newClusterRequest(http.MethodDelete, target+"/p1", nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE code = %d, want 200", rec.Code)
	}
	close(custom.setRelease)
	<-done

	if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET after the write Cache-Status = %q, want miss: the pre-write result was stored", rec.Header().Get(headerCacheStatus))
	}
}

func TestHandlerCacheWriteInvalidatesOtherAPIVersions(t *testing.T) {
	h, _ := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:  &CacheConfig{DefaultResourceTTL: time.Minute},
	})
	const v1 = "/apis/autoscaling/v1/namespaces/default/horizontalpodautoscalers/web"
	const v2 = "/apis/autoscaling/v2/namespaces/default/horizontalpodautoscalers/web"

	for i, want := range []string{cacheStatusMiss, cacheStatusHit} {
		if rec := serve(h, newClusterRequest(http.MethodGet, v1, nil)); rec.Header().Get(headerCacheStatus) != want {
			t.Fatalf("warm-up %d Cache-Status = %q, want %q", i, rec.Header().Get(headerCacheStatus), want)
		}
	}
	if rec := serve(h, newClusterRequest(http.MethodDelete, v2, nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE via v2 code = %d, want 200", rec.Code)
	}
	if rec := serve(h, newClusterRequest(http.MethodGet, v1, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET via v1 after a v2 write Cache-Status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
}

func TestHandlerCacheAuditRecordsResultAndDropsReplayedAuditID(t *testing.T) {
	const auditID = "upstream-audit-id"
	sink := &auditRecordingSink{}
	upstream := &fakeUpstream{
		handler: func(_ string, _ *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}, headerAuditID: []string{auditID}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1"}`)),
			}, nil
		},
	}
	h, _ := newTestHandler(t, Config{
		Audit:    sink,
		Upstream: upstream,
		Cache:    &CacheConfig{DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	for _, want := range []struct{ result, auditID string }{{CacheResultMiss, auditID}, {CacheResultHit, ""}} {
		rec := serve(h, newClusterRequest(http.MethodGet, target, nil))
		if got := rec.Header().Get(headerAuditID); got != want.auditID {
			t.Errorf("%s: Audit-Id = %q, want %q", want.result, got, want.auditID)
		}
	}
	events := sink.snapshot()
	if len(events) != 2 {
		t.Fatalf("audit events = %d, want 2", len(events))
	}
	for i, want := range []string{CacheResultMiss, CacheResultHit} {
		if events[i].Cache != want || events[i].Outcome != OutcomeForwarded {
			t.Errorf("event %d: Cache = %q Outcome = %q, want %q forwarded", i, events[i].Cache, events[i].Outcome, want)
		}
	}
}

func TestHandlerCachePolicyRefusalReachesNeitherCacheNorUpstream(t *testing.T) {
	h, upstream := newTestHandler(t, Config{Cache: &CacheConfig{DefaultResourceTTL: time.Minute}})
	const target = "/api/v1/namespaces/default/pods/p1"

	if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("warm-up Cache-Status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	// Read-only-with-dry-run refuses a write without dryRun before the cache sees it.
	rec := serve(h, newClusterRequest(http.MethodPatch, target, strings.NewReader(`{}`)))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("PATCH without dryRun code = %d, want 403", rec.Code)
	}
	if cs := rec.Header().Get(headerCacheStatus); cs != "" {
		t.Errorf("Cache-Status = %q on a refusal, want none", cs)
	}
	if upstream.calls != 1 {
		t.Errorf("upstream calls = %d, want 1 (the warm-up miss)", upstream.calls)
	}
}

func TestHandlerCacheServesNothingBeforeAuthentication(t *testing.T) {
	auth := &switchAuthenticator{}
	h, upstream := newTestHandler(t, Config{
		Authenticator: auth,
		Cache:         &CacheConfig{DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	for i, want := range []string{cacheStatusMiss, cacheStatusHit} {
		if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Header().Get(headerCacheStatus) != want {
			t.Fatalf("warm-up %d Cache-Status = %q, want %q", i, rec.Header().Get(headerCacheStatus), want)
		}
	}

	auth.reject.Store(true)
	rec := serve(h, newClusterRequest(http.MethodGet, target, nil))
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("code = %d with a warm entry, want 401", rec.Code)
	}
	if cs := rec.Header().Get(headerCacheStatus); cs != "" {
		t.Errorf("Cache-Status = %q on a refusal, want none", cs)
	}
	if upstream.calls != 1 {
		t.Errorf("upstream calls = %d, want 1 (the warm-up miss)", upstream.calls)
	}
}

func TestHandlerCacheReadAfterWriteDoesNotJoinOlderFlight(t *testing.T) {
	var gen atomic.Int32
	gen.Store(1)
	var listCalls atomic.Int32
	firstArrived := make(chan struct{})
	releaseFirst := make(chan struct{})

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			if req.Method == http.MethodPatch {
				gen.Add(1)
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{headerContentType: []string{contentTypeJSON}},
					Body:       io.NopCloser(strings.NewReader(`{}`)),
					Request:    req,
				}, nil
			}
			body := fmt.Sprintf(`{"gen":%d}`, gen.Load())
			if listCalls.Add(1) == 1 {
				close(firstArrived)
				<-releaseFirst
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(body)),
				Request:    req,
			}, nil
		},
	}
	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Policy:   Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:    &CacheConfig{DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	var recOld *httptest.ResponseRecorder
	done := make(chan struct{})
	go func() {
		defer close(done)
		recOld = serve(h, newClusterRequest(http.MethodGet, target, nil))
	}()
	<-firstArrived

	patch := newClusterRequest(http.MethodPatch, target+"/p", strings.NewReader(`{}`))
	patch.Header.Set(headerContentType, "application/merge-patch+json")
	if rec := serve(h, patch); rec.Code != http.StatusOK {
		t.Fatalf("patch code = %d: %s", rec.Code, rec.Body.String())
	}

	// The read after the write starts its own flight rather than taking the
	// pre-write result of the one still running.
	if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Body.String() != `{"gen":2}` {
		t.Fatalf("read after write = %q %q, want gen 2", rec.Body.String(), rec.Header().Get(headerCacheStatus))
	}
	close(releaseFirst)
	<-done
	if recOld.Body.String() != `{"gen":1}` {
		t.Errorf("read before write = %q, want gen 1", recOld.Body.String())
	}

	// The older flight finished after the write, so its result was not stored.
	rec := serve(h, newClusterRequest(http.MethodGet, target, nil))
	if rec.Body.String() != `{"gen":2}` || rec.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Errorf("next read = %q %q, want the stored gen 2", rec.Body.String(), rec.Header().Get(headerCacheStatus))
	}
}

func TestHandlerCacheScopeKeysPrunedOnExpiryAndEviction(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	var nowMu sync.Mutex
	clock := func() time.Time {
		nowMu.Lock()
		defer nowMu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		nowMu.Lock()
		now = now.Add(d)
		nowMu.Unlock()
	}

	store := NewMemoryCacheStore(220)
	store.now = clock
	h, _ := newTestHandler(t, Config{
		Cache: &CacheConfig{
			Store:              store,
			DefaultResourceTTL: 5 * time.Second,
			Now:                clock,
		},
	})
	rc := h.(*handler).cache

	// Insert two entries in ns-a and ns-b; tight store capacity evicts ns-a when ns-b is stored.
	serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/ns-a/pods", nil))
	serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/ns-b/pods", nil))

	rc.scopeMu.Lock()
	if _, exists := rc.scopeKeys[resourceScopeID(InClusterID, "", "pods", "ns-a")]; exists {
		t.Errorf("capacity-evicted ns-a scope should have been removed from scopeKeys")
	}
	rc.scopeMu.Unlock()

	// Advance past TTL and record a new key in ns-c; expired ns-b scope must be pruned.
	advance(6 * time.Second)
	serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/ns-c/pods", nil))

	rc.scopeMu.Lock()
	if _, exists := rc.scopeKeys[resourceScopeID(InClusterID, "", "pods", "ns-b")]; exists {
		t.Errorf("expired ns-b scope should have been pruned from scopeKeys")
	}
	if len(rc.keyScope) != 1 {
		t.Errorf("len(rc.keyScope) = %d, want 1", len(rc.keyScope))
	}
	rc.scopeMu.Unlock()
}

func TestHandlerCacheForcedRefreshTooLargeEvictsStaleEntry(t *testing.T) {
	const maxEntry = 64
	smallBody := `{"kind":"PodList","apiVersion":"v1","items":[]}`
	largeBody := `{"kind":"PodList","apiVersion":"v1","padding":"` + strings.Repeat("x", 128) + `"}`

	for _, chunked := range []bool{false, true} {
		var returnLarge atomic.Bool
		var seq atomic.Int32
		store := NewMemoryCacheStore(DefaultCacheMaxBytes)
		upstream := &recordingTransport{
			response: func(req *http.Request) *http.Response {
				n := seq.Add(1)
				body := smallBody
				if returnLarge.Load() {
					body = largeBody
				} else {
					body = `{"kind":"PodList","apiVersion":"v1","seq":` + strconv.Itoa(int(n)) + `}`
				}
				cl := int64(len(body))
				hdr := http.Header{headerContentType: []string{contentTypeJSON}}
				if chunked {
					cl = -1
				} else {
					hdr.Set(headerContentLength, strconv.FormatInt(cl, 10))
				}
				return &http.Response{
					StatusCode:    http.StatusOK,
					Header:        hdr,
					Body:          io.NopCloser(strings.NewReader(body)),
					ContentLength: cl,
					Request:       req,
				}
			},
		}

		h, _ := newTestHandler(t, Config{
			Upstream: upstream,
			Cache: &CacheConfig{
				Store:              store,
				MaxEntryBytes:      maxEntry,
				DefaultResourceTTL: 10 * time.Second,
			},
		})

		const path = "/api/v1/namespaces/default/pods"
		if rec := serve(h, newClusterRequest(http.MethodGet, path, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
			t.Fatalf("chunked=%v initial GET status = %q, want miss", chunked, rec.Header().Get(headerCacheStatus))
		}
		if rec := serve(h, newClusterRequest(http.MethodGet, path, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusHit {
			t.Fatalf("chunked=%v second GET status = %q, want hit", chunked, rec.Header().Get(headerCacheStatus))
		}

		// Force refresh when upstream response now exceeds MaxEntryBytes.
		returnLarge.Store(true)
		reqRefresh := newClusterRequest(http.MethodGet, path, nil)
		reqRefresh.Header.Set(headerCacheControl, "no-cache")
		recRefresh := serve(h, reqRefresh)
		if recRefresh.Header().Get(headerCacheStatus) != cacheStatusBypass || recRefresh.Body.String() != largeBody {
			t.Fatalf("chunked=%v refresh got status=%q bodyLen=%d", chunked, recRefresh.Header().Get(headerCacheStatus), recRefresh.Body.Len())
		}

		// Return to small responses and verify the stale pre-refresh entry was evicted.
		returnLarge.Store(false)
		recAfter := serve(h, newClusterRequest(http.MethodGet, path, nil))
		if recAfter.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(recAfter.Body.String(), `"seq":3`) {
			t.Errorf("chunked=%v GET after tooLarge refresh got status=%q body=%s, want miss with seq 3", chunked, recAfter.Header().Get(headerCacheStatus), recAfter.Body.String())
		}
	}
}

func TestParseCacheControlLargeDeltaSecondsClamping(t *testing.T) {
	reqHdr := http.Header{
		headerCacheControl: []string{"max-age=9999999999, max-stale=999999999999999999999999"},
	}
	reqCC := parseRequestCacheControl(reqHdr)
	wantMax := time.Duration(maxDeltaSeconds) * time.Second
	if !reqCC.hasMaxAge || reqCC.maxAge != wantMax {
		t.Errorf("reqCC.maxAge = %v (has=%v), want %v", reqCC.maxAge, reqCC.hasMaxAge, wantMax)
	}
	if !reqCC.hasStale || reqCC.maxStale != wantMax {
		t.Errorf("reqCC.maxStale = %v (has=%v), want %v", reqCC.maxStale, reqCC.hasStale, wantMax)
	}

	invalidStale := parseRequestCacheControl(http.Header{headerCacheControl: []string{"max-stale=invalid"}})
	if invalidStale.hasStale {
		t.Errorf("max-stale=invalid set hasStale=true")
	}

	respCC := parseResponseCacheControl(http.Header{headerCacheControl: []string{"max-age=9999999999"}})
	if !respCC.hasMaxAge || respCC.maxAge != wantMax {
		t.Errorf("respCC.maxAge = %v (has=%v), want %v", respCC.maxAge, respCC.hasMaxAge, wantMax)
	}

	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	entry := &cachedResponse{
		meta: cachedResponseMeta{
			StoredAt: now.Add(-5 * time.Second).UnixNano(),
			FreshTTL: int64(10 * time.Second),
		},
	}
	if !isEntryFreshForRequest(entry, reqCC, now) {
		t.Errorf("entry with large clamped max-age and max-stale should be fresh")
	}
}

func TestNormalizeAcceptEncodingQualityAndOutboundHeader(t *testing.T) {
	cases := []struct {
		header string
		want   string
	}{
		{"", encodingIdentity},
		{"gzip", encodingGzip},
		{"gzip;q=1.0", encodingGzip},
		{"br, gzip;q=0.8", encodingGzip},
		{"gzip;q=0", encodingIdentity},
		{"gzip;q=0.000, identity;q=1", encodingIdentity},
		{"gzip;q=invalid", encodingIdentity},
		{"br, deflate", encodingIdentity},
	}
	for _, tc := range cases {
		h := http.Header{}
		if tc.header != "" {
			h.Set(headerAcceptEncoding, tc.header)
		}
		if got := normalizeAcceptEncoding(h); got != tc.want {
			t.Errorf("normalizeAcceptEncoding(%q) = %q, want %q", tc.header, got, tc.want)
		}
	}

	var seenEncodings []string
	upstream := &recordingTransport{
		response: func(req *http.Request) *http.Response {
			enc := req.Header.Get(headerAcceptEncoding)
			seenEncodings = append(seenEncodings, enc)
			hdr := http.Header{headerContentType: []string{contentTypeJSON}}
			if enc == encodingGzip {
				hdr.Set(headerContentEncoding, encodingGzip)
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     hdr,
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","enc":` + strconv.Quote(enc) + `}`)),
				Request:    req,
			}
		},
	}
	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache:    &CacheConfig{},
	})

	reqBrGzip := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	reqBrGzip.Header.Set(headerAcceptEncoding, "br, gzip")
	rec1 := serve(h, reqBrGzip)
	if rec1.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec1.Body.String(), `"enc":"gzip"`) {
		t.Fatalf("br, gzip got status=%q body=%s", rec1.Header().Get(headerCacheStatus), rec1.Body.String())
	}

	reqRejectGzip := newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	reqRejectGzip.Header.Set(headerAcceptEncoding, "gzip;q=0, identity;q=1")
	rec2 := serve(h, reqRejectGzip)
	if rec2.Header().Get(headerCacheStatus) != cacheStatusMiss || !strings.Contains(rec2.Body.String(), `"enc":""`) {
		t.Fatalf("gzip;q=0 got status=%q body=%s, want miss with empty outbound Accept-Encoding", rec2.Header().Get(headerCacheStatus), rec2.Body.String())
	}
}

func TestHandlerDefaultConfigZeroResourceTTLCoalescesAndCachesDiscovery(t *testing.T) {
	if DefaultResourceCacheTTL != 0 {
		t.Fatalf("DefaultResourceCacheTTL = %v, want 0", DefaultResourceCacheTTL)
	}
	if DefaultDiscoveryCacheTTL != 30*time.Second {
		t.Fatalf("DefaultDiscoveryCacheTTL = %v, want 30s", DefaultDiscoveryCacheTTL)
	}

	store := &countingGetStore{
		MemoryCacheStore: NewMemoryCacheStore(DefaultCacheMaxBytes),
		allSeen:          make(chan struct{}),
		target:           4,
	}
	releasePods := make(chan struct{})
	var discoveryCalls atomic.Int32
	var podCalls atomic.Int32

	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			if req.URL.Path == "/api" {
				n := discoveryCalls.Add(1)
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{headerContentType: []string{contentTypeJSON}},
					Body:       io.NopCloser(strings.NewReader(`{"kind":"APIVersions","versions":["v1"],"call":` + strconv.Itoa(int(n)) + `}`)),
					Request:    req,
				}, nil
			}
			n := podCalls.Add(1)
			if n == 1 {
				<-releasePods
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{headerContentType: []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","call":` + strconv.Itoa(int(n)) + `}`)),
				Request:    req,
			}, nil
		},
	}

	h, _ := newTestHandler(t, Config{
		Upstream: upstream,
		Cache:    &CacheConfig{Store: store},
	})

	// 1. Discovery GET /api caches in MemoryCacheStore for 30s (1st call miss, 2nd call hit).
	recDisc1 := serve(h, newClusterRequest(http.MethodGet, "/api", nil))
	if recDisc1.Code != http.StatusOK || recDisc1.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("first GET /api code=%d status=%q, want 200 and miss", recDisc1.Code, recDisc1.Header().Get(headerCacheStatus))
	}
	recDisc2 := serve(h, newClusterRequest(http.MethodGet, "/api", nil))
	if recDisc2.Code != http.StatusOK || recDisc2.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("second GET /api code=%d status=%q, want 200 and hit", recDisc2.Code, recDisc2.Header().Get(headerCacheStatus))
	}
	if got := discoveryCalls.Load(); got != 1 {
		t.Fatalf("discoveryCalls = %d, want 1", got)
	}
	if st := store.Stats(); st.Entries != 1 {
		t.Fatalf("after discovery caching Stats().Entries = %d, want 1", st.Entries)
	}

	// 2. Two concurrent GET /api/v1/namespaces/default/pods calls coalesce in flight.
	var recPod1, recPod2 *httptest.ResponseRecorder
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		recPod1 = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	}()
	go func() {
		defer wg.Done()
		recPod2 = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	}()

	<-store.allSeen
	releaseOnceJoined(t, h, 2, releasePods)
	wg.Wait()

	if got := podCalls.Load(); got != 1 {
		t.Fatalf("concurrent podCalls = %d, want 1", got)
	}
	var misses, coalesced int
	for _, rec := range []*httptest.ResponseRecorder{recPod1, recPod2} {
		if rec.Code != http.StatusOK {
			t.Fatalf("concurrent pod GET code = %d, want 200", rec.Code)
		}
		switch rec.Header().Get(headerCacheStatus) {
		case cacheStatusMiss:
			misses++
		case cacheStatusCoalesced:
			coalesced++
			if age := rec.Header().Get(headerAge); age != "0" {
				t.Errorf("coalesced Age = %q, want 0", age)
			}
		default:
			t.Errorf("unexpected Cache-Status = %q", rec.Header().Get(headerCacheStatus))
		}
	}
	if misses != 1 || coalesced != 1 {
		t.Fatalf("misses=%d coalesced=%d, want 1 and 1", misses, coalesced)
	}

	// 3. Subsequent sequential GET /api/v1/namespaces/default/pods goes upstream and is not stored.
	recPod3 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
	if recPod3.Code != http.StatusOK || recPod3.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("sequential pod GET code=%d status=%q, want 200 and miss", recPod3.Code, recPod3.Header().Get(headerCacheStatus))
	}
	if got := podCalls.Load(); got != 2 {
		t.Fatalf("total podCalls = %d, want 2", got)
	}
	if st := store.Stats(); st.Entries != 1 {
		t.Fatalf("store.Stats().Entries = %d, want 1 (only discovery entry stored)", st.Entries)
	}
}

func TestHandlerCacheHostClusterAliasSharesKeyAndScope(t *testing.T) {
	const hostID = "gke_proj_us-central1_host"
	h, upstream := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:  &CacheConfig{DefaultResourceTTL: time.Minute, HostClusterID: hostID},
	})
	const path = "/api/v1/namespaces/default/pods/p1"
	inCluster := "/clusters/" + InClusterID + path
	viaHost := "/clusters/" + hostID + path

	for _, step := range []struct{ method, target, want string }{
		{http.MethodGet, inCluster, cacheStatusMiss},
		{http.MethodGet, viaHost, cacheStatusHit},
		{http.MethodDelete, viaHost, ""},
		{http.MethodGet, inCluster, cacheStatusMiss},
	} {
		rec := serve(h, newClusterRequest(step.method, step.target, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s %s code = %d, want 200", step.method, step.target, rec.Code)
		}
		if got := rec.Header().Get(headerCacheStatus); got != step.want {
			t.Fatalf("%s %s Cache-Status = %q, want %q", step.method, step.target, got, step.want)
		}
	}
	if upstream.calls != 3 {
		t.Fatalf("upstream.calls = %d, want 3", upstream.calls)
	}
}

func TestResponseCacheEvictKeyDeletesForAGoneCallerAndKeepsARefusedKey(t *testing.T) {
	const key = "k"
	info := &request.RequestInfo{IsResourceRequest: true, Resource: "pods", Namespace: "default"}
	store := &faultyCacheStore{inner: NewMemoryCacheStore(DefaultCacheMaxBytes)}
	c := newResponseCache(&CacheConfig{Store: store, DefaultResourceTTL: time.Minute}, NewMetrics())
	stored := func() bool {
		_, ok, _ := store.inner.Get(context.Background(), key)
		return ok
	}
	indexed := func() bool {
		c.scopeMu.Lock()
		defer c.scopeMu.Unlock()
		_, ok := c.keyScope[key]
		return ok
	}
	put := func() {
		if err := store.Set(context.Background(), key, []byte("v"), time.Minute); err != nil {
			t.Fatalf("Set: %v", err)
		}
		c.recordScopeKey(InClusterID, "", info, key, c.now(), time.Minute)
	}

	put()
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	c.evictKey(cancelled, key)
	if stored() || indexed() {
		t.Fatalf("after evictKey under a cancelled context stored=%v indexed=%v, want neither", stored(), indexed())
	}

	put()
	store.deleteErr = errors.New("store delete failed")
	c.evictKey(context.Background(), key)
	if !stored() || !indexed() || !c.isStale(key) {
		t.Fatalf("after a refused evictKey stored=%v indexed=%v stale=%v, want all true", stored(), indexed(), c.isStale(key))
	}

	c.invalidateResourceScope(context.Background(), InClusterID, info)
	if !indexed() || !c.isStale(key) {
		t.Fatalf("after a refused invalidation indexed=%v stale=%v, want both true", indexed(), c.isStale(key))
	}
	store.deleteErr = nil
	c.invalidateResourceScope(context.Background(), InClusterID, info)
	if stored() || indexed() || c.isStale(key) {
		t.Fatalf("after a retried invalidation stored=%v indexed=%v stale=%v, want none", stored(), indexed(), c.isStale(key))
	}
}

func TestHandlerCacheNoStoreFlightAnswersLeaderAsBypassAndCoalescesSharer(t *testing.T) {
	const (
		workers = 2
		auditID = "upstream-audit-id"
	)
	store := &countingGetStore{
		MemoryCacheStore: NewMemoryCacheStore(DefaultCacheMaxBytes),
		allSeen:          make(chan struct{}),
		target:           workers,
	}
	release := make(chan struct{})
	var upstreamCalls atomic.Int32
	upstream := &fakeUpstream{
		handler: func(_ string, req *http.Request) (*http.Response, error) {
			upstreamCalls.Add(1)
			<-release
			return &http.Response{
				StatusCode: http.StatusOK,
				Header: http.Header{
					headerContentType:  []string{contentTypeJSON},
					headerCacheControl: []string{"no-store"},
					headerAuditID:      []string{auditID},
				},
				Body:    io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","items":[]}`)),
				Request: req,
			}, nil
		},
	}
	sink := &auditRecordingSink{}
	h, _ := newTestHandler(t, Config{
		Audit:    sink,
		Upstream: upstream,
		Cache:    &CacheConfig{Store: store},
	})

	recorders := make([]*httptest.ResponseRecorder, workers)
	var wg sync.WaitGroup
	wg.Add(workers)
	for i := range workers {
		go func() {
			defer wg.Done()
			recorders[i] = serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		}()
	}
	<-store.allSeen
	releaseOnceJoined(t, h, workers, release)
	wg.Wait()

	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream.calls = %d, want 1", got)
	}
	var bypass, coalesced int
	for i, rec := range recorders {
		switch status := rec.Header().Get(headerCacheStatus); status {
		case cacheStatusBypass:
			bypass++
			if got := rec.Header().Get(headerAuditID); got != auditID {
				t.Errorf("bypass response Audit-Id = %q, want %q", got, auditID)
			}
		case cacheStatusCoalesced:
			coalesced++
			if got := rec.Header().Get(headerAuditID); got != "" {
				t.Errorf("coalesced response Audit-Id = %q, want none", got)
			}
			if age := rec.Header().Get(headerAge); age != "0" {
				t.Errorf("coalesced response Age = %q, want 0", age)
			}
		default:
			t.Errorf("worker %d Cache-Status = %q, want bypass or coalesced", i, status)
		}
	}
	if bypass != 1 || coalesced != 1 {
		t.Fatalf("bypass=%d coalesced=%d, want 1 and 1", bypass, coalesced)
	}
	results := map[string]int{}
	for _, ev := range sink.snapshot() {
		results[ev.Cache]++
	}
	if results[CacheResultBypass] != 1 || results[CacheResultCoalesced] != 1 {
		t.Fatalf("audit cache results = %v, want one bypass and one coalesced", results)
	}
}

type scriptedReadResult struct {
	data []byte
	err  error
}

type scriptedReader struct {
	steps       []scriptedReadResult
	idx         int
	failPastEOF bool
	sawEOF      bool
}

func (r *scriptedReader) Read(p []byte) (int, error) {
	if r.sawEOF && r.failPastEOF {
		return 0, errors.New("unexpected Read after io.EOF")
	}
	if r.idx >= len(r.steps) {
		r.sawEOF = true
		return 0, io.EOF
	}
	step := r.steps[r.idx]
	r.idx++
	n := copy(p, step.data)
	if n < len(step.data) {
		// Re-queue unread remainder so callers with smaller buffers still receive all bytes.
		r.idx--
		r.steps[r.idx].data = step.data[n:]
		return n, nil
	}
	if step.err == io.EOF {
		r.sawEOF = true
	}
	return n, step.err
}

type zeroProgressReader struct {
	prefix    []byte
	prefixOff int
}

func (r *zeroProgressReader) Read(p []byte) (int, error) {
	if r.prefixOff < len(r.prefix) {
		n := copy(p, r.prefix[r.prefixOff:])
		r.prefixOff += n
		return n, nil
	}
	return 0, nil
}

func makePatternBytes(n int) []byte {
	out := make([]byte, n)
	for i := range out {
		out[i] = byte('a' + (i*31+7)%26)
	}
	return out
}

func TestReadBoundedBodyWithHintEdgeCases(t *testing.T) {
	t.Run("nil reader", func(t *testing.T) {
		data, pr, exceeded, err := readBoundedBodyWithHint(nil, -1, 1024)
		if data != nil || pr != nil || exceeded || err != nil {
			t.Fatalf("got (%v, %v, %v, %v), want all zero", data, pr, exceeded, err)
		}
	})

	t.Run("exact and oversized boundaries", func(t *testing.T) {
		tests := []struct {
			name          string
			payloadLen    int
			contentLength int64
			maxBytes      int64
			wantExceeded  bool
		}{
			{"negative maxBytes empty", 0, -1, -5, false},
			{"negative maxBytes non-empty", 1, -1, -5, true},
			{"zero maxBytes empty known CL", 0, 0, 0, false},
			{"zero maxBytes empty chunked", 0, -1, 0, false},
			{"zero maxBytes single byte known CL lied", 1, 0, 0, true},
			{"zero maxBytes multi byte chunked", 5, -1, 0, true},
			{"known CL exact under max", 1024, 1024, 4096, false},
			{"known CL exact at max", 1024, 1024, 1024, false},
			{"known CL premature EOF", 512, 1024, 4096, false},
			{"known CL lied more bytes still within max", 1500, 1000, 2000, false},
			{"known CL equals max-1 actual equals max", 100, 99, 100, false},
			{"known CL equals max-1 actual exceeds max", 105, 99, 100, true},
			{"known CL equals max actual exceeds by 1", 101, 100, 100, true},
			{"known CL equals max actual exceeds by many", 500, 100, 100, true},
			{"known CL under max actual exceeds spanning prefix+slabs+overflow+tail", (3 * readSlabSize) + 777, 128, (2 * readSlabSize) + 333, true},
			{"chunked under max multi-slab", (2 * readSlabSize) + 123, -1, (3 * readSlabSize), false},
			{"chunked exact at max multi-slab", (2 * readSlabSize) + 123, -1, (2 * readSlabSize) + 123, false},
			{"chunked exact at max slab-aligned", 2 * readSlabSize, -1, 2 * readSlabSize, false},
			{"chunked exceeds by 1 multi-slab", (2 * readSlabSize) + 1, -1, 2 * readSlabSize, true},
			{"chunked 3MiB with default 4MiB max", 3 << 20, -1, DefaultCacheMaxEntryBytes, false},
			{"chunked 4MiB exact with default 4MiB max", 4 << 20, -1, DefaultCacheMaxEntryBytes, false},
			{"chunked 5MiB with default 4MiB max", 5 << 20, -1, DefaultCacheMaxEntryBytes, true},
			{"chunked exceeds beyond inlineReadSlabCap", (inlineReadSlabCap + 3) * readSlabSize, -1, int64((inlineReadSlabCap + 2) * readSlabSize), true},
		}

		for _, tc := range tests {
			t.Run(tc.name, func(t *testing.T) {
				payload := makePatternBytes(tc.payloadLen)
				data, pr, exceeded, err := readBoundedBodyWithHint(bytes.NewReader(payload), tc.contentLength, tc.maxBytes)
				if err != nil {
					t.Fatalf("readBoundedBodyWithHint error = %v", err)
				}
				if exceeded != tc.wantExceeded {
					t.Fatalf("exceeded = %v, want %v", exceeded, tc.wantExceeded)
				}
				if !tc.wantExceeded {
					if pr != nil {
						t.Fatalf("unexpected non-nil prefixReader when exceeded=false")
					}
					if !bytes.Equal(data, payload) {
						t.Fatalf("data len=%d differs from payload len=%d", len(data), len(payload))
					}
					return
				}
				if data != nil || pr == nil {
					t.Fatalf("exceeded=true: data=%v pr=%v, want nil data and non-nil prefixReader", data, pr)
				}
				got, err := io.ReadAll(pr)
				if err != nil {
					t.Fatalf("reading prefixReader: %v", err)
				}
				if !bytes.Equal(got, payload) {
					t.Fatalf("streamed len=%d differs from payload len=%d", len(got), len(payload))
				}
				// Verify every slab slot was returned and cleared on drain.
				pr.mu.Lock()
				for i, s := range pr.slabs {
					if s.buf != nil {
						t.Errorf("slab[%d] still non-nil after full drain", i)
					}
				}
				pr.mu.Unlock()
			})
		}
	})

	t.Run("final overflow byte delivered with io.EOF does not re-read tail", func(t *testing.T) {
		for _, tc := range []struct {
			name          string
			contentLength int64
			maxBytes      int64
			steps         []scriptedReadResult
		}{
			{
				name:          "known CL equals max with +1 byte and io.EOF",
				contentLength: 4,
				maxBytes:      4,
				steps: []scriptedReadResult{
					{data: []byte("abcd"), err: nil},
					{data: []byte("e"), err: io.EOF},
				},
			},
			{
				name:          "chunked exact max then +1 byte with io.EOF",
				contentLength: -1,
				maxBytes:      4,
				steps: []scriptedReadResult{
					{data: []byte("abcd"), err: nil},
					{data: []byte("e"), err: io.EOF},
				},
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				sr := &scriptedReader{steps: tc.steps, failPastEOF: true}
				_, pr, exceeded, err := readBoundedBodyWithHint(sr, tc.contentLength, tc.maxBytes)
				if err != nil || !exceeded || pr == nil {
					t.Fatalf("got (pr=%v, exceeded=%v, err=%v), want exceeded with nil err", pr, exceeded, err)
				}
				got, err := io.ReadAll(pr)
				if err != nil {
					t.Fatalf("ReadAll: %v", err)
				}
				if string(got) != "abcde" {
					t.Fatalf("got %q, want %q", got, "abcde")
				}
			})
		}
	})

	t.Run("chunked exact max returned with io.EOF does not probe again", func(t *testing.T) {
		sr := &scriptedReader{
			steps:       []scriptedReadResult{{data: []byte("abcd"), err: io.EOF}},
			failPastEOF: true,
		}
		data, pr, exceeded, err := readBoundedBodyWithHint(sr, -1, 4)
		if err != nil || exceeded || pr != nil {
			t.Fatalf("got (pr=%v, exceeded=%v, err=%v), want non-exceeded", pr, exceeded, err)
		}
		if string(data) != "abcd" {
			t.Fatalf("data = %q, want %q", data, "abcd")
		}
	})

	t.Run("small-chunk multi-read accumulation packs slabs tightly", func(t *testing.T) {
		const chunkSize = 13 << 10 // 13 KiB frames, mimicking HTTP/2 / TCP reads
		newChunkedReader := func(payload []byte) io.Reader {
			var steps []scriptedReadResult
			for off, stepNum := 0, 0; off < len(payload); stepNum++ {
				if stepNum%5 == 2 {
					// Interleave occasional empty (0, nil) reads to verify progress reset.
					steps = append(steps, scriptedReadResult{data: nil, err: nil})
				}
				end := min(off+chunkSize, len(payload))
				steps = append(steps, scriptedReadResult{data: payload[off:end], err: nil})
				off = end
			}
			return &scriptedReader{steps: steps}
		}

		// Within maxBytes across 3 slabs (600 KiB limit, 550 KiB payload).
		fitPayload := makePatternBytes(550 << 10)
		data, pr, exceeded, err := readBoundedBodyWithHint(newChunkedReader(fitPayload), -1, 600<<10)
		if err != nil || exceeded || pr != nil {
			t.Fatalf("fit small-chunk: (pr=%v, exceeded=%v, err=%v), want non-exceeded", pr, exceeded, err)
		}
		if !bytes.Equal(data, fitPayload) {
			t.Fatalf("fit small-chunk: len=%d differs from payload len=%d", len(data), len(fitPayload))
		}

		// Exceeding maxBytes across 3 slabs (600 KiB limit, 1 MiB payload): must pack
		// into ceil(600 KiB / 256 KiB) = 3 slabs rather than one slab per 13 KiB read.
		overPayload := makePatternBytes(1 << 20)
		data, pr, exceeded, err = readBoundedBodyWithHint(newChunkedReader(overPayload), -1, 600<<10)
		if err != nil || !exceeded || pr == nil || data != nil {
			t.Fatalf("over small-chunk: (data=%v, pr=%v, exceeded=%v, err=%v), want exceeded", data != nil, pr, exceeded, err)
		}
		if got := len(pr.slabs); got != 3 {
			t.Fatalf("len(pr.slabs) = %d, want 3 packed 256 KiB slabs", got)
		}
		streamed, err := io.ReadAll(pr)
		if err != nil {
			t.Fatalf("ReadAll over small-chunk: %v", err)
		}
		if !bytes.Equal(streamed, overPayload) {
			t.Fatalf("over small-chunk streamed len=%d differs from payload len=%d", len(streamed), len(overPayload))
		}
		pr.mu.Lock()
		for i, s := range pr.slabs {
			if s.buf != nil {
				t.Errorf("slab[%d] still non-nil after small-chunk drain", i)
			}
		}
		pr.mu.Unlock()
	})

	t.Run("ErrNoProgress protection", func(t *testing.T) {
		for _, tc := range []struct {
			name          string
			reader        io.Reader
			contentLength int64
			maxBytes      int64
		}{
			{"known CL empty reads", &zeroProgressReader{}, 16, 32},
			{"chunked main loop empty reads", &zeroProgressReader{}, -1, 32},
			{"chunked probe loop empty reads", &zeroProgressReader{prefix: []byte("1234")}, -1, 4},
		} {
			t.Run(tc.name, func(t *testing.T) {
				_, pr, exceeded, err := readBoundedBodyWithHint(tc.reader, tc.contentLength, tc.maxBytes)
				if !errors.Is(err, io.ErrNoProgress) {
					t.Fatalf("err = %v, want io.ErrNoProgress", err)
				}
				if pr != nil || exceeded {
					t.Fatalf("got (pr=%v, exceeded=%v), want nil and false", pr, exceeded)
				}
			})
		}
	})

	t.Run("read error propagation", func(t *testing.T) {
		boom := errors.New("upstream reset")
		for _, tc := range []struct {
			name          string
			contentLength int64
			maxBytes      int64
			steps         []scriptedReadResult
		}{
			{
				name:          "known CL mid-read error",
				contentLength: 16,
				maxBytes:      32,
				steps:         []scriptedReadResult{{data: []byte("ab"), err: nil}, {data: nil, err: boom}},
			},
			{
				name:          "chunked mid-slab error",
				contentLength: -1,
				maxBytes:      2 * readSlabSize,
				steps:         []scriptedReadResult{{data: makePatternBytes(readSlabSize + 10), err: nil}, {data: nil, err: boom}},
			},
			{
				name:          "chunked overflow probe error",
				contentLength: -1,
				maxBytes:      4,
				steps:         []scriptedReadResult{{data: []byte("abcd"), err: nil}, {data: []byte("x"), err: boom}},
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				sr := &scriptedReader{steps: tc.steps}
				_, pr, exceeded, err := readBoundedBodyWithHint(sr, tc.contentLength, tc.maxBytes)
				if !errors.Is(err, boom) {
					t.Fatalf("err = %v, want %v", err, boom)
				}
				if pr != nil || exceeded {
					t.Fatalf("got (pr=%v, exceeded=%v), want nil and false", pr, exceeded)
				}
			})
		}
	})
}

func TestSlabPrefixReaderLifecycleAndConcurrentClose(t *testing.T) {
	t.Run("incremental slab return and early close cleanup", func(t *testing.T) {
		maxBytes := int64(3 * readSlabSize)
		payload := makePatternBytes((4 * readSlabSize) + 123)
		body := &trackingReadCloser{Reader: bytes.NewReader(payload)}

		_, pr, exceeded, err := readBoundedBodyWithHint(body, -1, maxBytes)
		if err != nil || !exceeded || pr == nil {
			t.Fatalf("readBoundedBodyWithHint = (pr=%v, exceeded=%v, err=%v), want exceeded", pr, exceeded, err)
		}
		prc := &prefixedReadCloser{Reader: pr, Closer: body, cleanup: pr.release}

		// Zero-length read before close is a no-op.
		if n, err := prc.Read(nil); n != 0 || err != nil {
			t.Fatalf("Read(nil) = (%d, %v), want (0, nil)", n, err)
		}

		// Drain exactly one full slab and verify slab[0] is returned while slabs[1..2] remain live.
		firstSlab := make([]byte, readSlabSize)
		if _, err := io.ReadFull(prc, firstSlab); err != nil {
			t.Fatalf("ReadFull first slab: %v", err)
		}
		if !bytes.Equal(firstSlab, payload[:readSlabSize]) {
			t.Fatalf("first slab content mismatch")
		}
		pr.mu.Lock()
		if pr.slabs[0].buf != nil {
			t.Errorf("slab[0] was not released after being drained")
		}
		if pr.slabs[1].buf == nil || pr.slabs[2].buf == nil {
			t.Errorf("slabs[1..2] were released prematurely")
		}
		pr.mu.Unlock()

		// Early Close must close the underlying body and return all remaining slabs.
		if err := prc.Close(); err != nil {
			t.Fatalf("Close: %v", err)
		}
		if !body.closed.Load() {
			t.Errorf("underlying body was not closed")
		}
		pr.mu.Lock()
		for i, s := range pr.slabs {
			if s.buf != nil {
				t.Errorf("slab[%d] still non-nil after Close", i)
			}
		}
		pr.mu.Unlock()

		// Repeated Close is safe and subsequent Read returns http.ErrBodyReadAfterClose.
		if err := prc.Close(); err != nil {
			t.Fatalf("second Close: %v", err)
		}
		buf := make([]byte, 16)
		if _, err := prc.Read(buf); !errors.Is(err, http.ErrBodyReadAfterClose) {
			t.Fatalf("Read after Close err = %v, want http.ErrBodyReadAfterClose", err)
		}
		if _, err := prc.Read(nil); !errors.Is(err, http.ErrBodyReadAfterClose) {
			t.Fatalf("Read(nil) after Close err = %v, want http.ErrBodyReadAfterClose", err)
		}
	})

	t.Run("concurrent Read and Close under race detector", func(t *testing.T) {
		const iterations = 40
		maxBytes := int64(2 * readSlabSize)
		payload := makePatternBytes((3 * readSlabSize) + 512)

		for range iterations {
			pipeR, pipeW := io.Pipe()
			go func() {
				_, _ = pipeW.Write(payload)
				_ = pipeW.Close()
			}()

			_, pr, exceeded, err := readBoundedBodyWithHint(pipeR, -1, maxBytes)
			if err != nil || !exceeded || pr == nil {
				_ = pipeR.Close()
				t.Fatalf("readBoundedBodyWithHint = (pr=%v, exceeded=%v, err=%v)", pr, exceeded, err)
			}
			prc := &prefixedReadCloser{Reader: pr, Closer: pipeR, cleanup: pr.release}

			start := make(chan struct{})
			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				<-start
				buf := make([]byte, 32<<10)
				for {
					_, rerr := prc.Read(buf)
					if rerr != nil {
						return
					}
				}
			}()
			go func() {
				defer wg.Done()
				<-start
				_ = prc.Close()
			}()
			close(start)
			wg.Wait()

			pr.mu.Lock()
			for i, s := range pr.slabs {
				if s.buf != nil {
					t.Errorf("slab[%d] leaked after concurrent Read/Close", i)
				}
			}
			pr.mu.Unlock()
		}
	})
}

func TestHandlerCacheMultiSlabChunkedStreamingAndSecretRedaction(t *testing.T) {
	const maxEntry = 600 << 10 // spans 3 x 256 KiB slabs

	t.Run("oversized chunked PodList streams intact without caching", func(t *testing.T) {
		largeBody := `{"kind":"PodList","apiVersion":"v1","padding":"` + strings.Repeat("p", 1500<<10) + `"}`
		store := NewMemoryCacheStore(DefaultCacheMaxBytes)
		h, _ := newTestHandler(t, Config{
			Upstream: &recordingTransport{
				response: func(req *http.Request) *http.Response {
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(strings.NewReader(largeBody)),
						ContentLength: -1,
						Request:       req,
					}
				},
			},
			Cache: &CacheConfig{
				Store:              store,
				MaxEntryBytes:      maxEntry,
				DefaultResourceTTL: 10 * time.Second,
			},
		})

		rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("code = %d, want 200", rec.Code)
		}
		if got := rec.Header().Get(headerCacheStatus); got != cacheStatusBypass {
			t.Errorf("Cache-Status = %q, want %q", got, cacheStatusBypass)
		}
		if rec.Body.String() != largeBody {
			t.Fatalf("body len = %d, want %d", rec.Body.Len(), len(largeBody))
		}
		if store.Len() != 0 || store.UsedBytes() != 0 {
			t.Errorf("store Len=%d UsedBytes=%d, want 0", store.Len(), store.UsedBytes())
		}
	})

	t.Run("multi-slab chunked response within MaxEntryBytes caches cleanly", func(t *testing.T) {
		fitBody := `{"kind":"PodList","apiVersion":"v1","padding":"` + strings.Repeat("q", 550<<10) + `"}`
		var calls atomic.Int32
		store := NewMemoryCacheStore(DefaultCacheMaxBytes)
		h, _ := newTestHandler(t, Config{
			Upstream: &fakeUpstream{
				handler: func(_ string, req *http.Request) (*http.Response, error) {
					calls.Add(1)
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(strings.NewReader(fitBody)),
						ContentLength: -1,
						Request:       req,
					}, nil
				},
			},
			Cache: &CacheConfig{
				Store:              store,
				MaxEntryBytes:      maxEntry,
				DefaultResourceTTL: 10 * time.Second,
			},
		})

		rec1 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		if rec1.Code != http.StatusOK || rec1.Body.String() != fitBody {
			t.Fatalf("first GET: code=%d len=%d", rec1.Code, rec1.Body.Len())
		}
		if got := rec1.Header().Get(headerCacheStatus); got != cacheStatusMiss {
			t.Errorf("first GET Cache-Status = %q, want %q", got, cacheStatusMiss)
		}

		rec2 := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
		if rec2.Code != http.StatusOK || rec2.Body.String() != fitBody {
			t.Fatalf("second GET: code=%d len=%d", rec2.Code, rec2.Body.Len())
		}
		if got := rec2.Header().Get(headerCacheStatus); got != cacheStatusHit {
			t.Errorf("second GET Cache-Status = %q, want %q", got, cacheStatusHit)
		}
		if got := calls.Load(); got != 1 {
			t.Errorf("upstream calls = %d, want 1", got)
		}
	})

	t.Run("fetchAndPopulate wires slab cleanup on early Close", func(t *testing.T) {
		cache := newResponseCache(&CacheConfig{MaxEntryBytes: maxEntry}, nil)
		largeBody := makePatternBytes(1500 << 10)
		tracked := &trackingReadCloser{Reader: bytes.NewReader(largeBody)}
		canceled := false
		req := httptest.NewRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
		info := &request.RequestInfo{IsResourceRequest: true, Verb: verbList, Resource: "pods", Namespace: "default"}
		res, err := cache.fetchAndPopulate(
			req,
			&AuditEvent{ClusterID: InClusterID},
			"k8s:test:early-close",
			InClusterID,
			info,
			false,
			func(r *http.Request) (*http.Response, error) {
				return &http.Response{
					StatusCode:    http.StatusOK,
					Header:        http.Header{headerContentType: []string{contentTypeJSON}},
					Body:          tracked,
					ContentLength: -1,
					Request:       r,
				}, nil
			},
			func() { canceled = true },
			0,
		)
		if err != nil {
			t.Fatalf("fetchAndPopulate: %v", err)
		}
		if !res.tooLarge || res.streamResp == nil {
			t.Fatalf("got tooLarge=%v streamResp=%v, want tooLarge stream response", res.tooLarge, res.streamResp)
		}
		canceler, ok := res.streamResp.Body.(*cancelOnCloseReadCloser)
		if !ok {
			t.Fatalf("streamResp.Body = %T, want *cancelOnCloseReadCloser", res.streamResp.Body)
		}
		prc, ok := canceler.ReadCloser.(*prefixedReadCloser)
		if !ok {
			t.Fatalf("wrapped ReadCloser = %T, want *prefixedReadCloser", canceler.ReadCloser)
		}
		pr, ok := prc.Reader.(*slabPrefixReader)
		if !ok {
			t.Fatalf("prefixedReadCloser.Reader = %T, want *slabPrefixReader", prc.Reader)
		}
		pr.mu.Lock()
		liveSlabs := 0
		for _, s := range pr.slabs {
			if s.buf != nil {
				liveSlabs++
			}
		}
		pr.mu.Unlock()
		if liveSlabs != 3 {
			t.Fatalf("live slabs before Close = %d, want 3", liveSlabs)
		}

		if err := res.streamResp.Body.Close(); err != nil {
			t.Fatalf("Close: %v", err)
		}
		if !tracked.closed.Load() || !canceled {
			t.Errorf("closed=%v canceled=%v, want both true", tracked.closed.Load(), canceled)
		}
		pr.mu.Lock()
		closedAfter := pr.closed
		for i, s := range pr.slabs {
			if s.buf != nil {
				t.Errorf("slab[%d] was not returned to pool on streamResp.Body.Close", i)
			}
		}
		pr.mu.Unlock()
		if !closedAfter {
			t.Errorf("slabPrefixReader.closed = false after streamResp.Body.Close; cleanup hook not wired")
		}
	})

	t.Run("unclaimed multi-slab chunked response closes body on cancel", func(t *testing.T) {
		largeBody := makePatternBytes(1500 << 10)
		tracked := &trackingReadCloser{Reader: bytes.NewReader(largeBody)}
		entered := make(chan struct{})
		release := make(chan struct{})
		h, _ := newTestHandler(t, Config{
			Upstream: &fakeUpstream{
				handler: func(_ string, req *http.Request) (*http.Response, error) {
					close(entered)
					<-release
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          tracked,
						ContentLength: -1,
						Request:       req,
					}, nil
				},
			},
			Cache: &CacheConfig{MaxEntryBytes: maxEntry},
		})

		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan struct{})
		go func() {
			defer close(done)
			serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil).WithContext(ctx))
		}()
		<-entered
		cancel()
		<-done
		close(release)

		deadline := time.Now().Add(5 * time.Second)
		for !tracked.closed.Load() && time.Now().Before(deadline) {
			time.Sleep(5 * time.Millisecond)
		}
		if !tracked.closed.Load() {
			t.Fatalf("unclaimed multi-slab chunked stream body was not closed after caller canceled")
		}
	})

	t.Run("oversized chunked SecretList redacts before cache bypass", func(t *testing.T) {
		const rawToken = "redacted-secret-list-token"
		encodedToken := base64.StdEncoding.EncodeToString([]byte(rawToken))
		secretList := `{"apiVersion":"v1","kind":"SecretList","items":[{"apiVersion":"v1","kind":"Secret","type":"Opaque",` +
			`"metadata":{"name":"s1","namespace":"default","annotations":{"pad":"` + strings.Repeat("a", 700<<10) + `",` +
			`"kubectl.kubernetes.io/last-applied-configuration":"{\"data\":{\"token\":\"` + encodedToken + `\"}}"}},` +
			`"data":{"token":"` + encodedToken + `"}}]}`

		h, _ := newTestHandler(t, Config{
			Upstream: &recordingTransport{
				response: func(req *http.Request) *http.Response {
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(strings.NewReader(secretList)),
						ContentLength: -1,
						Request:       req,
					}
				},
			},
			Cache: &CacheConfig{MaxEntryBytes: maxEntry},
		})

		rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/secrets", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("code = %d, want 200", rec.Code)
		}
		if got := rec.Header().Get(headerCacheStatus); got != cacheStatusBypass {
			t.Errorf("Cache-Status = %q, want %q", got, cacheStatusBypass)
		}
		body := rec.Body.String()
		if strings.Contains(body, encodedToken) || strings.Contains(body, rawToken) {
			t.Fatalf("Secret data leaked through oversized response")
		}
		if !strings.Contains(body, `"name":"s1"`) || !strings.Contains(body, redactedValue) || !strings.Contains(body, redactedAnnotation) {
			t.Fatalf("redacted SecretList missing expected metadata or redaction markers")
		}
	})
}

func TestResponseCacheDefaultMaxEntryBytes(t *testing.T) {
	if DefaultCacheMaxEntryBytes != 4<<20 {
		t.Fatalf("DefaultCacheMaxEntryBytes = %d, want %d (4 MiB)", DefaultCacheMaxEntryBytes, 4<<20)
	}

	t.Run("3MiB page caches under default 4MiB limit", func(t *testing.T) {
		payload := makePatternBytes(3 << 20)
		var calls atomic.Int32
		h, _ := newTestHandler(t, Config{
			Upstream: &recordingTransport{
				response: func(req *http.Request) *http.Response {
					calls.Add(1)
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(bytes.NewReader(payload)),
						ContentLength: int64(len(payload)),
						Request:       req,
					}
				},
			},
			Cache: &CacheConfig{DefaultResourceTTL: 30 * time.Second},
		})

		first := serve(h, newClusterRequest(http.MethodGet, "/api/v1/pods?limit=500", nil))
		if first.Code != http.StatusOK {
			t.Fatalf("first code = %d, want 200", first.Code)
		}
		if got := first.Header().Get(headerCacheStatus); got != cacheStatusMiss {
			t.Fatalf("first Cache-Status = %q, want %q", got, cacheStatusMiss)
		}
		if !bytes.Equal(first.Body.Bytes(), payload) {
			t.Fatalf("first body len = %d, want %d", first.Body.Len(), len(payload))
		}

		second := serve(h, newClusterRequest(http.MethodGet, "/api/v1/pods?limit=500", nil))
		if second.Code != http.StatusOK {
			t.Fatalf("second code = %d, want 200", second.Code)
		}
		if got := second.Header().Get(headerCacheStatus); got != cacheStatusHit {
			t.Fatalf("second Cache-Status = %q, want %q", got, cacheStatusHit)
		}
		if !bytes.Equal(second.Body.Bytes(), payload) {
			t.Fatalf("second body len = %d, want %d", second.Body.Len(), len(payload))
		}
		if got := calls.Load(); got != 1 {
			t.Fatalf("upstream calls = %d, want 1", got)
		}
	})

	t.Run("over 4MiB response bypasses cache under default limit", func(t *testing.T) {
		payload := makePatternBytes(int(DefaultCacheMaxEntryBytes) + 1)
		var calls atomic.Int32
		h, _ := newTestHandler(t, Config{
			Upstream: &recordingTransport{
				response: func(req *http.Request) *http.Response {
					calls.Add(1)
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(bytes.NewReader(payload)),
						ContentLength: int64(len(payload)),
						Request:       req,
					}
				},
			},
			Cache: &CacheConfig{DefaultResourceTTL: 30 * time.Second},
		})

		for attempt := 1; attempt <= 2; attempt++ {
			rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/nodes?limit=500", nil))
			if rec.Code != http.StatusOK {
				t.Fatalf("attempt %d code = %d, want 200", attempt, rec.Code)
			}
			if got := rec.Header().Get(headerCacheStatus); got != cacheStatusBypass {
				t.Fatalf("attempt %d Cache-Status = %q, want %q", attempt, got, cacheStatusBypass)
			}
			if !bytes.Equal(rec.Body.Bytes(), payload) {
				t.Fatalf("attempt %d body len = %d, want %d", attempt, rec.Body.Len(), len(payload))
			}
		}
		if got := calls.Load(); got != 2 {
			t.Fatalf("upstream calls = %d, want 2", got)
		}
	})
}

func TestMemoryCacheStoreMutationIsolationAndEdgeCases(t *testing.T) {
	t.Parallel()

	ctx := context.Background()
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(128 << 10)
	store.now = func() time.Time { return now }

	// 1. Multi-KiB payload mutation isolation on Set and Get.
	orig := makePatternBytes(32 << 10)
	input := bytes.Clone(orig)
	if err := store.Set(ctx, "large", input, time.Minute); err != nil {
		t.Fatalf("Set large: %v", err)
	}
	// Poison caller's input slice after Set returns.
	for i := range input {
		input[i] ^= 0xff
	}

	got1, ok, err := store.Get(ctx, "large")
	if err != nil || !ok || !bytes.Equal(got1, orig) {
		t.Fatalf("Get large after input mutation: ok=%v err=%v len=%d equal=%v", ok, err, len(got1), bytes.Equal(got1, orig))
	}
	// Poison caller's returned slice from Get.
	for i := range got1 {
		got1[i] = 0
	}

	got2, ok, err := store.Get(ctx, "large")
	if err != nil || !ok || !bytes.Equal(got2, orig) {
		t.Fatalf("Get large after output mutation: ok=%v err=%v len=%d equal=%v", ok, err, len(got2), bytes.Equal(got2, orig))
	}

	// Overwriting or deleting the key does not affect an already-returned slice.
	savedBeforeOverwrite := bytes.Clone(got2)
	if err := store.Set(ctx, "large", []byte("replacement"), time.Minute); err != nil {
		t.Fatalf("Set replacement: %v", err)
	}
	if !bytes.Equal(got2, savedBeforeOverwrite) {
		t.Fatalf("previously returned slice changed after overwrite")
	}

	// 2. Empty non-nil and nil slices preserve their distinction through clone outside mu.
	if err := store.Set(ctx, "empty", []byte{}, time.Minute); err != nil {
		t.Fatalf("Set empty: %v", err)
	}
	if got, ok, err := store.Get(ctx, "empty"); err != nil || !ok || got == nil || len(got) != 0 {
		t.Fatalf("Get empty = (%#v, %v, %v), want non-nil empty slice", got, ok, err)
	}
	if err := store.Set(ctx, "nilval", nil, time.Minute); err != nil {
		t.Fatalf("Set nilval: %v", err)
	}
	if got, ok, err := store.Get(ctx, "nilval"); err != nil || !ok || got != nil {
		t.Fatalf("Get nilval = (%#v, %v, %v), want nil slice", got, ok, err)
	}

	// 3. Oversized Set and setOwned remove existing entries, update occupancy once, and ignore missing keys.
	var occCalls int
	store.onOccupancy = func(int64, int) { occCalls++ }
	oversized := make([]byte, (128<<10)+1)
	if err := store.Set(ctx, "missing", oversized, time.Minute); err != nil {
		t.Fatalf("Set oversized missing: %v", err)
	}
	if occCalls != 0 {
		t.Fatalf("oversized Set on missing key fired onOccupancy %d times, want 0", occCalls)
	}
	if err := store.Set(ctx, "large", oversized, time.Minute); err != nil {
		t.Fatalf("Set oversized existing: %v", err)
	}
	if occCalls != 1 {
		t.Fatalf("oversized Set on existing key fired onOccupancy %d times, want 1", occCalls)
	}
	if _, ok, _ := store.Get(ctx, "large"); ok {
		t.Fatalf("existing key was not removed when overwritten by oversized value")
	}

	if err := store.setOwned(ctx, "owned-target", []byte("present"), time.Minute); err != nil {
		t.Fatalf("setOwned owned-target: %v", err)
	}
	occCalls = 0
	if err := store.setOwned(ctx, "owned-missing", oversized, time.Minute); err != nil {
		t.Fatalf("setOwned oversized missing: %v", err)
	}
	if occCalls != 0 {
		t.Fatalf("oversized setOwned on missing key fired onOccupancy %d times, want 0", occCalls)
	}
	if err := store.setOwned(ctx, "owned-target", oversized, time.Minute); err != nil {
		t.Fatalf("setOwned oversized existing: %v", err)
	}
	if occCalls != 1 {
		t.Fatalf("oversized setOwned on existing key fired onOccupancy %d times, want 1", occCalls)
	}
	if _, ok, _ := store.Get(ctx, "owned-target"); ok {
		t.Fatalf("existing key was not removed when setOwned received oversized value")
	}

	// 4. Zero/negative TTL removes existing entry without storing.
	if err := store.Set(ctx, "empty", []byte("x"), 0); err != nil {
		t.Fatalf("Set ttl=0: %v", err)
	}
	if _, ok, _ := store.Get(ctx, "empty"); ok {
		t.Fatalf("existing key was not removed by ttl=0 Set")
	}

	// 5. Canceled context returns ctx.Err() without mutating stored entries.
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := store.Set(canceled, "nilval", []byte("should-not-write"), time.Minute); !errors.Is(err, context.Canceled) {
		t.Fatalf("Set canceled err = %v, want context.Canceled", err)
	}
	if _, ok, err := store.Get(canceled, "nilval"); !errors.Is(err, context.Canceled) || ok {
		t.Fatalf("Get canceled = (%v, %v), want (false, context.Canceled)", ok, err)
	}
	if deleted, err := store.deleteReporting(canceled, "nilval"); !errors.Is(err, context.Canceled) || deleted {
		t.Fatalf("deleteReporting canceled = (%v, %v), want (false, context.Canceled)", deleted, err)
	}
	if _, ok, err := store.Get(ctx, "nilval"); err != nil || !ok {
		t.Fatalf("nilval should still exist after canceled operations: ok=%v err=%v", ok, err)
	}
}

func TestMemoryCacheStoreOccupancyCallbackOncePerSet(t *testing.T) {
	t.Parallel()

	ctx := context.Background()
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(50)
	store.now = func() time.Time { return now }

	ten := []byte("0123456789")
	for i := range 5 {
		ttl := 5 * time.Second
		if i >= 3 {
			ttl = 30 * time.Second
		}
		if err := store.Set(ctx, fmt.Sprintf("k%d", i), ten, ttl); err != nil {
			t.Fatalf("Set k%d: %v", i, err)
		}
	}

	// Advance past the 3 short-lived entries; inserting a 40-byte entry must evict all 3 expired
	// entries and 1 cold live entry, yet publish occupancy exactly once with the final state.
	now = now.Add(10 * time.Second)
	var occCalls int
	var lastBytes int64
	var lastEntries int
	store.onOccupancy = func(b int64, n int) {
		occCalls++
		lastBytes = b
		lastEntries = n
	}

	forty := bytes.Repeat([]byte("a"), 40)
	if err := store.Set(ctx, "big", forty, 30*time.Second); err != nil {
		t.Fatalf("Set big: %v", err)
	}
	if occCalls != 1 {
		t.Fatalf("onOccupancy called %d times during evicting Set, want 1", occCalls)
	}
	st := store.Stats()
	if st.ExpiredEvicted != 3 || st.CapacityEvicted != 1 || st.Entries != 2 || st.Bytes != 50 {
		t.Fatalf("Stats() = %+v, want ExpiredEvicted=3 CapacityEvicted=1 Entries=2 Bytes=50", st)
	}
	if lastBytes != st.Bytes || lastEntries != st.Entries {
		t.Fatalf("last occupancy = (%d, %d), want (%d, %d)", lastBytes, lastEntries, st.Bytes, st.Entries)
	}
}

func TestMemoryCacheStoreConcurrentRaceAndIsolation(t *testing.T) {
	t.Parallel()

	const (
		numKeys     = 8
		payloadSize = 16 << 10
		writers     = 4
		readers     = 6
		evictors    = 2
		iterations  = 80
	)
	ctx := context.Background()
	store := NewMemoryCacheStore(int64(numKeys/2) * payloadSize)

	// Each payload is filled with one non-zero marker byte so any torn write or
	// post-return mutation by another goroutine is detected immediately.
	keys := make([]string, numKeys)
	for i := range numKeys {
		keys[i] = fmt.Sprintf("concurrent-key-%d", i)
	}
	checkUniform := func(buf []byte) bool {
		if len(buf) != payloadSize || buf[0] == 0 {
			return false
		}
		mark := buf[0]
		for i := 1; i < len(buf); i++ {
			if buf[i] != mark {
				return false
			}
		}
		return true
	}

	start := make(chan struct{})
	errCh := make(chan error, writers+readers+evictors)
	var wg sync.WaitGroup

	for w := range writers {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			<-start
			for i := range iterations {
				mark := byte(1 + ((id*iterations + i) % 250))
				buf := bytes.Repeat([]byte{mark}, payloadSize)
				key := keys[(id+i)%numKeys]
				if err := store.Set(ctx, key, buf, time.Minute); err != nil {
					errCh <- fmt.Errorf("Set(%s): %w", key, err)
					return
				}
				// Immediately poison caller buffer after Set returns to prove isolation.
				clear(buf)
			}
		}(w)
	}

	for r := range readers {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			<-start
			for i := range iterations {
				key := keys[(id+i)%numKeys]
				if id%2 == 0 {
					got, ok, err := store.Get(ctx, key)
					if err != nil {
						errCh <- fmt.Errorf("Get(%s): %w", key, err)
						return
					}
					if ok {
						if !checkUniform(got) {
							errCh <- fmt.Errorf("Get(%s) returned corrupted slice", key)
							return
						}
						// Mutate returned slice to prove it is isolated from store internals.
						clear(got)
					}
				} else {
					got, ok, err := store.getReadOnly(ctx, key)
					if err != nil {
						errCh <- fmt.Errorf("getReadOnly(%s): %w", key, err)
						return
					}
					if ok && !checkUniform(got) {
						errCh <- fmt.Errorf("getReadOnly(%s) returned corrupted slice", key)
						return
					}
				}
			}
		}(r)
	}

	for e := range evictors {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			<-start
			for i := range iterations {
				key := keys[(id+i)%numKeys]
				if i%2 == 0 {
					if _, err := store.deleteReporting(ctx, key); err != nil {
						errCh <- fmt.Errorf("deleteReporting(%s): %w", key, err)
						return
					}
				} else {
					if err := store.Delete(ctx, key); err != nil {
						errCh <- fmt.Errorf("Delete(%s): %w", key, err)
						return
					}
				}
				_ = store.Stats()
			}
		}(e)
	}

	close(start)
	wg.Wait()
	close(errCh)
	for err := range errCh {
		t.Fatal(err)
	}
}

func TestResponseCacheConcurrentHitsAndEvictScopeRace(t *testing.T) {
	t.Parallel()

	const (
		payloadSize = 32 << 10
		readers     = 4
		invalidator = 2
		iterations  = 60
	)
	payloadA := `{"kind":"PodList","apiVersion":"v1","pad":"` + strings.Repeat("a", payloadSize) + `"}`
	payloadB := `{"kind":"PodList","apiVersion":"v1","pad":"` + strings.Repeat("b", payloadSize) + `"}`
	var flip atomic.Int32

	h, _ := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Upstream: &fakeUpstream{
			handler: func(_ string, req *http.Request) (*http.Response, error) {
				body := payloadA
				if flip.Add(1)%2 == 0 {
					body = payloadB
				}
				return &http.Response{
					StatusCode:    http.StatusOK,
					Header:        http.Header{headerContentType: []string{contentTypeJSON}},
					Body:          io.NopCloser(strings.NewReader(body)),
					ContentLength: int64(len(body)),
					Request:       req,
				}, nil
			},
		},
		Cache: &CacheConfig{DefaultResourceTTL: time.Minute},
	})

	start := make(chan struct{})
	errCh := make(chan error, readers+invalidator)
	var wg sync.WaitGroup

	for range readers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			for range iterations {
				rec := serve(h, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil))
				if rec.Code != http.StatusOK {
					errCh <- fmt.Errorf("GET code = %d, want 200", rec.Code)
					return
				}
				got := rec.Body.String()
				if got != payloadA && got != payloadB {
					errCh <- fmt.Errorf("GET returned corrupted body of len %d", len(got))
					return
				}
			}
		}()
	}

	for range invalidator {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			for range iterations {
				rec := serve(h, newClusterRequest(http.MethodDelete, "/api/v1/namespaces/default/pods/p1", nil))
				if rec.Code != http.StatusOK {
					errCh <- fmt.Errorf("DELETE code = %d, want 200", rec.Code)
					return
				}
			}
		}()
	}

	close(start)
	wg.Wait()
	close(errCh)
	for err := range errCh {
		t.Fatal(err)
	}
}

func TestResponseCacheEvictScopeMemoryStoreExpiredAndMissingAccounting(t *testing.T) {
	t.Parallel()

	ctx := context.Background()
	storeNow := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	scopeNow := storeNow
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = func() time.Time { return storeNow }
	metrics := NewMetrics()
	cache := newResponseCache(&CacheConfig{
		Store:              store,
		DefaultResourceTTL: time.Minute,
		Now:                func() time.Time { return scopeNow },
	}, metrics)

	info := &request.RequestInfo{
		IsResourceRequest: true,
		Resource:          "pods",
		Namespace:         "default",
	}
	const (
		liveKey    = "k8s:in-cluster:live"
		expiredKey = "k8s:in-cluster:expired"
		missingKey = "k8s:in-cluster:missing"
	)

	// liveKey stays live; expiredKey expires in MemoryCacheStore while still indexed in scopeKeys;
	// missingKey is indexed in scopeKeys but not present in MemoryCacheStore.
	if err := store.Set(ctx, liveKey, []byte("live-bytes"), time.Minute); err != nil {
		t.Fatalf("Set liveKey: %v", err)
	}
	if err := store.Set(ctx, expiredKey, []byte("expired-bytes"), 5*time.Second); err != nil {
		t.Fatalf("Set expiredKey: %v", err)
	}
	cache.recordScopeKey(InClusterID, "", info, liveKey, scopeNow, time.Minute)
	cache.recordScopeKey(InClusterID, "", info, expiredKey, scopeNow, time.Minute)
	cache.recordScopeKey(InClusterID, "", info, missingKey, scopeNow, time.Minute)

	// Advance only the store's clock past expiredKey's 5s TTL so scopeKeys does not prune it
	// before deleteReporting inspects the store entry.
	storeNow = storeNow.Add(10 * time.Second)
	cache.evictScope(ctx, InClusterID, info, func(string) bool { return true })

	st := store.Stats()
	if st.Entries != 0 || st.Bytes != 0 || st.ExpiredEvicted != 1 {
		t.Fatalf("Stats() = %+v, want Entries=0 Bytes=0 ExpiredEvicted=1", st)
	}
	exposition := scrapeMetricsText(t, metrics)
	for _, want := range []string{
		`kubeagents_kube_proxy_cache_evictions_total{reason="invalidated"} 1`,
		`kubeagents_kube_proxy_cache_evictions_total{reason="expired"} 1`,
		`kubeagents_kube_proxy_cache_bytes 0`,
		`kubeagents_kube_proxy_cache_entries 0`,
	} {
		if !strings.Contains(exposition, want) {
			t.Errorf("metrics missing %q\nFull exposition:\n%s", want, exposition)
		}
	}
}

func TestResponseCacheStaleKeySkipsStoreGetBeforeMiss(t *testing.T) {
	t.Parallel()

	custom := &faultyCacheStore{inner: NewMemoryCacheStore(DefaultCacheMaxBytes)}
	h, _ := newTestHandler(t, Config{
		Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Cache:  &CacheConfig{Store: custom, DefaultResourceTTL: time.Minute},
	})
	const target = "/api/v1/namespaces/default/pods"

	// Populate the key, then refuse Delete during invalidation so the key is marked stale.
	if rec := serve(h, newClusterRequest(http.MethodGet, target, nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("warm-up status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	custom.mu.Lock()
	custom.deleteErr = errors.New("delete refused")
	custom.mu.Unlock()
	if rec := serve(h, newClusterRequest(http.MethodDelete, target+"/p1", nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE code = %d, want 200", rec.Code)
	}

	// Heal Delete and count Get calls on the next GET: the pre-Get stale check must skip Get.
	custom.mu.Lock()
	custom.deleteErr = nil
	getsBefore := custom.getCalls
	custom.mu.Unlock()

	rec := serve(h, newClusterRequest(http.MethodGet, target, nil))
	if rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET on stale key status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	custom.mu.Lock()
	getsAfter := custom.getCalls
	custom.mu.Unlock()
	if getsAfter != getsBefore {
		t.Errorf("stale key called store.Get %d times, want 0", getsAfter-getsBefore)
	}

	// The recovered miss refilled the cache and cleared the stale marker via setStale(key, false),
	// so staleCount drops back to 0 and the next GET hits the store.
	rc := h.(*handler).cache
	if got := rc.staleCount.Load(); got != 0 {
		t.Fatalf("staleCount after recovered fill = %d, want 0", got)
	}
	recHit := serve(h, newClusterRequest(http.MethodGet, target, nil))
	if recHit.Header().Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("follow-up GET after recovery status = %q, want %q", recHit.Header().Get(headerCacheStatus), cacheStatusHit)
	}
}

func TestResponseCacheStaleKeyConcurrentToggleRace(t *testing.T) {
	t.Parallel()

	const (
		keyCount   = 4
		togglers   = 4
		readers    = 4
		iterations = 200
	)
	rc := newResponseCache(&CacheConfig{DefaultResourceTTL: time.Minute}, NewMetrics())
	keys := make([]string, keyCount)
	for i := range keyCount {
		keys[i] = fmt.Sprintf("k8s:%s:stale-toggle-%d", InClusterID, i)
	}

	start := make(chan struct{})
	var wg sync.WaitGroup
	for g := range togglers {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			<-start
			for i := range iterations {
				k := keys[(id+i)%keyCount]
				rc.setStale(k, true)
				rc.setStale(k, false)
			}
		}(g)
	}
	for g := range readers {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			<-start
			for i := range iterations {
				_ = rc.isStale(keys[(id+i)%keyCount])
			}
		}(g)
	}

	close(start)
	wg.Wait()

	for _, k := range keys {
		rc.setStale(k, false)
	}
	if got := rc.staleCount.Load(); got != 0 {
		t.Fatalf("staleCount after clearing all keys = %d, want 0", got)
	}
	for _, k := range keys {
		if rc.isStale(k) {
			t.Fatalf("isStale(%q) = true after clearing all keys", k)
		}
	}
}

func TestResponseCacheSharedMemoryStoreUpdatesSecondCacheMetrics(t *testing.T) {
	t.Parallel()

	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	m1 := NewMetrics()
	m2 := NewMetrics()

	// First cache claims store.onOccupancy; second cache shares the same store and must still
	// keep its own occupancy gauges synced via CacheStatsProvider.
	_ = newResponseCache(&CacheConfig{Store: store, DefaultResourceTTL: time.Minute}, m1)
	h2, _ := newTestHandler(t, Config{
		Policy:  Policy{Mode: ModeReadWrite, RedactSecrets: true},
		Metrics: m2,
		Cache:   &CacheConfig{Store: store, DefaultResourceTTL: time.Minute},
	})

	if rec := serve(h2, newClusterRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)); rec.Header().Get(headerCacheStatus) != cacheStatusMiss {
		t.Fatalf("GET status = %q, want miss", rec.Header().Get(headerCacheStatus))
	}
	st := store.Stats()
	exp := scrapeMetricsText(t, m2)
	if !strings.Contains(exp, `kubeagents_kube_proxy_cache_entries 1`) ||
		!strings.Contains(exp, `kubeagents_kube_proxy_cache_bytes `+strconv.FormatInt(st.Bytes, 10)) {
		t.Fatalf("second cache metrics did not reflect Set occupancy:\n%s", exp)
	}

	if rec := serve(h2, newClusterRequest(http.MethodDelete, "/api/v1/namespaces/default/pods/p1", nil)); rec.Code != http.StatusOK {
		t.Fatalf("DELETE code = %d, want 200", rec.Code)
	}
	expAfter := scrapeMetricsText(t, m2)
	if !strings.Contains(expAfter, `kubeagents_kube_proxy_cache_entries 0`) ||
		!strings.Contains(expAfter, `kubeagents_kube_proxy_cache_bytes 0`) {
		t.Fatalf("second cache metrics did not reflect evictScope occupancy:\n%s", expAfter)
	}
}

func TestBuildResponseFromCacheNilHeader(t *testing.T) {
	t.Parallel()

	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	req := httptest.NewRequest(http.MethodGet, "/api/v1/pods", nil)
	entry := &cachedResponse{
		meta: cachedResponseMeta{
			StatusCode: http.StatusOK,
			Header:     nil,
			StoredAt:   now.UnixNano(),
			FreshTTL:   int64(time.Minute),
		},
		body: []byte(`{"items":[]}`),
	}
	resp := buildResponseFromCache(req, entry, now)
	if resp.Header.Get(headerCacheStatus) != cacheStatusHit {
		t.Fatalf("Cache-Status = %q, want %q", resp.Header.Get(headerCacheStatus), cacheStatusHit)
	}
	if resp.Header.Get(headerContentLength) != strconv.Itoa(len(entry.body)) {
		t.Fatalf("Content-Length = %q, want %d", resp.Header.Get(headerContentLength), len(entry.body))
	}
}

func BenchmarkResponseCacheEvictScope(b *testing.B) {
	const (
		entries      = 16
		payloadBytes = 1 << 20
		ttl          = time.Minute
	)
	ctx := context.Background()
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = func() time.Time { return now }
	cache := newResponseCache(&CacheConfig{
		Store:              store,
		DefaultResourceTTL: ttl,
		Now:                func() time.Time { return now },
	}, NewMetrics())

	info := &request.RequestInfo{
		IsResourceRequest: true,
		APIGroup:          "",
		Resource:          "pods",
		Namespace:         "default",
	}
	encoded, err := encodeCachedResponse(cachedResponseMeta{
		StatusCode: http.StatusOK,
		Header:     http.Header{headerContentType: []string{contentTypeJSON}},
		StoredAt:   now.UnixNano(),
		FreshTTL:   int64(ttl),
	}, makePatternBytes(payloadBytes))
	if err != nil {
		b.Fatalf("encodeCachedResponse: %v", err)
	}
	keys := make([]string, entries)
	for i := range entries {
		keys[i] = fmt.Sprintf("k8s:%s:bench-evict-%d", InClusterID, i)
	}

	b.ReportAllocs()
	b.ResetTimer()
	for range b.N {
		b.StopTimer()
		for _, k := range keys {
			if err := store.setOwned(ctx, k, encoded, ttl); err != nil {
				b.Fatalf("setOwned: %v", err)
			}
			cache.recordScopeKey(InClusterID, "", info, k, now, ttl)
		}
		b.StartTimer()
		cache.evictScope(ctx, InClusterID, info, func(string) bool { return true })
	}
}

func BenchmarkResponseCacheHit(b *testing.B) {
	const (
		payloadBytes = 1 << 20
		ttl          = time.Minute
	)
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = func() time.Time { return now }
	cache := newResponseCache(&CacheConfig{
		Store:              store,
		DefaultResourceTTL: ttl,
		Now:                func() time.Time { return now },
	}, NewMetrics())

	payload := makePatternBytes(payloadBytes)
	info := &request.RequestInfo{
		IsResourceRequest: true,
		Verb:              verbList,
		Resource:          "pods",
		Namespace:         "default",
	}
	makeReq := func() *http.Request {
		req := httptest.NewRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
		ctx := context.WithValue(req.Context(), auditEventKey{}, &AuditEvent{ClusterID: InClusterID})
		ctx = context.WithValue(ctx, cacheRequestMetaKey{}, cacheRequestMeta{info: info, callerAccept: contentTypeJSON})
		return req.WithContext(ctx)
	}
	next := func(r *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode:    http.StatusOK,
			Header:        http.Header{headerContentType: []string{contentTypeJSON}},
			Body:          io.NopCloser(bytes.NewReader(payload)),
			ContentLength: int64(len(payload)),
			Request:       r,
		}, nil
	}

	// Warm the cache once.
	warmResp, err := cache.roundTrip(makeReq(), next)
	if err != nil {
		b.Fatalf("warm roundTrip: %v", err)
	}
	_, _ = io.Copy(io.Discard, warmResp.Body)
	_ = warmResp.Body.Close()

	req := makeReq()
	b.ReportAllocs()
	b.ResetTimer()
	for range b.N {
		resp, err := cache.roundTrip(req, next)
		if err != nil {
			b.Fatalf("roundTrip: %v", err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
	}
}

func BenchmarkResponseCacheMissStore(b *testing.B) {
	const (
		payloadBytes = 1 << 20
		ttl          = time.Minute
	)
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	store.now = func() time.Time { return now }
	cache := newResponseCache(&CacheConfig{
		Store:              store,
		DefaultResourceTTL: ttl,
		Now:                func() time.Time { return now },
	}, NewMetrics())

	payload := makePatternBytes(payloadBytes)
	info := &request.RequestInfo{
		IsResourceRequest: true,
		Verb:              verbList,
		Resource:          "pods",
		Namespace:         "default",
	}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/namespaces/default/pods", nil)
	req.Header.Set(headerCacheControl, "no-cache")
	ctx := context.WithValue(req.Context(), auditEventKey{}, &AuditEvent{ClusterID: InClusterID})
	ctx = context.WithValue(ctx, cacheRequestMetaKey{}, cacheRequestMeta{info: info, callerAccept: contentTypeJSON})
	req = req.WithContext(ctx)

	next := func(r *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode:    http.StatusOK,
			Header:        http.Header{headerContentType: []string{contentTypeJSON}},
			Body:          io.NopCloser(bytes.NewReader(payload)),
			ContentLength: int64(len(payload)),
			Request:       r,
		}, nil
	}

	b.ReportAllocs()
	b.ResetTimer()
	for range b.N {
		resp, err := cache.roundTrip(req, next)
		if err != nil {
			b.Fatalf("roundTrip: %v", err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
	}
}

func BenchmarkMemoryCacheStoreGetParallel(b *testing.B) {
	const (
		payloadBytes = 1 << 20
		ttl          = time.Minute
		key          = "bench-get-parallel"
	)
	ctx := context.Background()
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	if err := store.Set(ctx, key, makePatternBytes(payloadBytes), ttl); err != nil {
		b.Fatalf("Set: %v", err)
	}

	b.ReportAllocs()
	b.ResetTimer()
	b.RunParallel(func(pb *testing.PB) {
		for pb.Next() {
			got, ok, err := store.Get(ctx, key)
			if err != nil || !ok || len(got) != payloadBytes {
				b.Fatalf("Get = (len=%d, ok=%v, err=%v)", len(got), ok, err)
			}
		}
	})
}

func BenchmarkMemoryCacheStoreSetParallel(b *testing.B) {
	const (
		keyCount     = 16
		payloadBytes = 1 << 20
		ttl          = time.Minute
	)
	ctx := context.Background()
	store := NewMemoryCacheStore(DefaultCacheMaxBytes)
	payload := makePatternBytes(payloadBytes)
	keys := make([]string, keyCount)
	for i := range keyCount {
		keys[i] = fmt.Sprintf("bench-set-parallel-%d", i)
	}
	var seq atomic.Uint64

	b.ReportAllocs()
	b.ResetTimer()
	b.RunParallel(func(pb *testing.PB) {
		for pb.Next() {
			k := keys[seq.Add(1)%keyCount]
			if err := store.Set(ctx, k, payload, ttl); err != nil {
				b.Fatalf("Set: %v", err)
			}
		}
	})
}

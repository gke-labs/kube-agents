package proxyserver

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

// An embedder's Options.Streams reaches the handler: a watch through the server is tracked,
// and Close ends it.
func TestOptionsStreamsReachTheHandler(t *testing.T) {
	clearProxyEnv(t)
	entered := make(chan struct{}, 1)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", testContentJSON)
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		entered <- struct{}{}
		<-r.Context().Done()
	}))
	t.Cleanup(up.Close)
	review := newReviewServer(t, map[string]reviewedToken{"own": {testReviewCaller, testReviewAudience}})
	streams := k8sapiproxy.NewStreams()
	h := buildTestHandler(t, assembled(t, tokenReviewArgs(up.URL, review.URL), Options{Streams: streams}), slog.New(slog.DiscardHandler))

	// Canceled on the way out, after the upstream's Close is registered and so before it
	// runs: a failed assertion must not leave the watch holding the test server open.
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	req := httptest.NewRequestWithContext(ctx, http.MethodGet, testPodsPath+"?watch=true", nil)
	req.Header.Set("Authorization", "Bearer own")
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.ServeHTTP(httptest.NewRecorder(), req)
	}()
	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("the watch never reached the upstream")
	}
	if got := streams.Len(); got != 1 {
		t.Fatalf("%d streams tracked, want the watch's 1", got)
	}
	if got := streams.Close(func(c *k8sapiproxy.CallerIdentity) bool { return c.Username == testReviewCaller }); got != 1 {
		t.Errorf("Close ended %d streams, want 1", got)
	}
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the watch is still open after Close")
	}
}

// An embedder's collector is served on the metrics endpoint beside the server's; one that
// reuses a metric name the server exports stops the build.
func TestOptionsCollectorsAreServedBesideTheServers(t *testing.T) {
	clearProxyEnv(t)
	args := tokenReviewArgs(testUnusedAPIServer, testUnusedAPIServer)
	logger := slog.New(slog.DiscardHandler)

	gauge := prometheus.NewGauge(prometheus.GaugeOpts{Name: "embedder_test_gauge", Help: "An embedder's gauge."})
	gauge.Set(7)
	metrics := k8sapiproxy.NewMetrics()
	if _, err := buildHandler(context.Background(), assembled(t, args, Options{Collectors: []prometheus.Collector{gauge}}), k8sapiproxy.ModeReadOnlyWithDryRun, logger, metrics, nil); err != nil {
		t.Fatalf("buildHandler: %v", err)
	}
	rec := httptest.NewRecorder()
	metrics.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	body, _ := io.ReadAll(rec.Body)
	for _, want := range []string{"embedder_test_gauge 7\n", "kubeagents_kube_proxy_long_running_requests"} {
		if !strings.Contains(string(body), want) {
			t.Errorf("the metrics endpoint lacks %q", want)
		}
	}

	clash := prometheus.NewGauge(prometheus.GaugeOpts{Name: "kubeagents_kube_proxy_long_running_requests", Help: "Collides."})
	if _, err := buildHandler(context.Background(), assembled(t, args, Options{Collectors: []prometheus.Collector{clash}}), k8sapiproxy.ModeReadOnlyWithDryRun, logger, k8sapiproxy.NewMetrics(), nil); err == nil || !strings.Contains(err.Error(), "metrics collector") {
		t.Errorf("a collector reusing the server's metric name: err = %v, want a registration error", err)
	}
}

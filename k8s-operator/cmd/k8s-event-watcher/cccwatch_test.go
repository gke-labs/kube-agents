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
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/prometheus/client_golang/prometheus/testutil"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

func writeTempJSON(t *testing.T, dir, name, content string) string {
	t.Helper()
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
		t.Fatalf("write %s: %v", p, err)
	}
	return p
}

func sustainedSeries(project, location, cluster, entityName string, now time.Time, count int64) monitoringTimeSeries {
	pts := make([]monitoringPoint, 0, cccFireWindowBuckets)
	for i := range cccFireWindowBuckets {
		end := now.Add(-time.Duration(i) * time.Minute).UTC().Format(time.RFC3339)
		pts = append(pts, monitoringPoint{
			Interval: monitoringTimeInterval{EndTime: end},
			Value:    monitoringTypedValue{Int64Value: json.RawMessage(fmt.Sprintf("%q", fmt.Sprintf("%d", count)))},
		})
	}
	return monitoringTimeSeries{
		Metric: monitoringMetric{
			Type:   cccMetricPendingPods,
			Labels: map[string]string{"type": cccMetricLabelTypeUserPod, "reason": cccMetricLabelReasonUnprov},
		},
		Resource: monitoringResource{
			Type: cccResourceTypeK8sEntity,
			Labels: map[string]string{
				cccResourceLabelProject:    project,
				cccResourceLabelLocation:   location,
				cccResourceLabelCluster:    cluster,
				cccResourceLabelEntityName: entityName,
			},
		},
		Points: pts,
	}
}

func healthySeries(project, location, cluster, entityName string, now time.Time) monitoringTimeSeries {
	return monitoringTimeSeries{
		Resource: monitoringResource{
			Type: cccResourceTypeK8sEntity,
			Labels: map[string]string{
				cccResourceLabelProject:    project,
				cccResourceLabelLocation:   location,
				cccResourceLabelCluster:    cluster,
				cccResourceLabelEntityName: entityName,
			},
		},
		Points: []monitoringPoint{{
			Interval: monitoringTimeInterval{EndTime: now.UTC().Format(time.RFC3339)},
			Value:    monitoringTypedValue{Int64Value: json.RawMessage(`"0"`)},
		}},
	}
}

func newTestCCCWatcherWithBroker(
	t *testing.T,
	handler http.Handler,
	clusters []targetCluster,
	universe string,
) (*cccWatcher, *clusterprofiles.Broker, string) {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)

	dir := t.TempDir()
	tokPath := writeTempJSON(t, dir, "token", "watcher-tok\n")
	cfgPath := writeTempJSON(t, dir, "ccc-watch.json", `{"capacityMetricsEnabled":true}`+"\n")
	holdPath := writeTempJSON(t, dir, "hold.json", "{}\n")

	broker := &clusterprofiles.Broker{
		URL:            srv.URL,
		TokenFile:      tokPath,
		UniverseDomain: universe,
	}
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	w := newCCCWatcher(cccWatcherConfig{
		clusters:   func() []targetCluster { return clusters },
		metrics:    newMetrics(),
		configFile: cfgPath,
		holdFile:   holdPath,
	})
	w.brokerFn = func() (*clusterprofiles.Broker, error) { return broker, nil }
	w.now = func() time.Time { return now }
	return w, broker, dir
}

func TestCCCWatchConfigFileDefaultOffAndHotReload(t *testing.T) {
	captureLog(t)
	var hits atomic.Int32
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		_ = json.NewEncoder(w).Encode(monitoringTimeSeriesResponse{})
	}), clusters, "")

	offCases := []struct {
		name    string
		setup   func() string
		wantHit int32
	}{
		{name: "empty path", setup: func() string { return "" }},
		{name: "missing file", setup: func() string { return filepath.Join(dir, "does-not-exist.json") }},
		{name: "empty file", setup: func() string { return writeTempJSON(t, dir, "empty.json", "   \n") }},
		{name: "array instead of object", setup: func() string { return writeTempJSON(t, dir, "arr.json", `[]`) }},
		{name: "bool instead of object", setup: func() string { return writeTempJSON(t, dir, "bool.json", `true`) }},
		{name: "null instead of object", setup: func() string { return writeTempJSON(t, dir, "null.json", `null`) }},
		{name: "malformed json", setup: func() string { return writeTempJSON(t, dir, "bad.json", `{"capacityMetricsEnabled":`) }},
		{name: "wrong type string", setup: func() string { return writeTempJSON(t, dir, "str.json", `{"capacityMetricsEnabled":"true"}`) }},
		{name: "trailing data", setup: func() string { return writeTempJSON(t, dir, "trail.json", `{"capacityMetricsEnabled":true}{}`) }},
		{name: "absent field", setup: func() string { return writeTempJSON(t, dir, "absent.json", `{}`) }},
		{name: "explicit false", setup: func() string { return writeTempJSON(t, dir, "false.json", `{"capacityMetricsEnabled":false}`) }},
	}
	for _, tc := range offCases {
		t.Run(tc.name, func(t *testing.T) {
			hits.Store(0)
			w.configFile = tc.setup()
			w.poll(context.Background())
			if got := hits.Load(); got != 0 {
				t.Errorf("%s: got %d HTTP calls, want 0 (default off)", tc.name, got)
			}
		})
	}

	// Hot-reload toggle: false -> true -> false in place on the same file.
	hotPath := writeTempJSON(t, dir, "hot.json", `{"capacityMetricsEnabled":false}`+"\n")
	w.configFile = hotPath
	hits.Store(0)
	w.poll(context.Background())
	if hits.Load() != 0 {
		t.Fatalf("before enable: got %d hits, want 0", hits.Load())
	}

	writeTempJSON(t, dir, "hot.json", `{"capacityMetricsEnabled":true}`+"\n")
	w.poll(context.Background())
	if hits.Load() != 1 {
		t.Fatalf("after enable: got %d hits, want 1", hits.Load())
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeOK)); got != 1 {
		t.Errorf("ok polls = %v, want 1", got)
	}

	writeTempJSON(t, dir, "hot.json", `{"capacityMetricsEnabled":false}`+"\n")
	w.poll(context.Background())
	if hits.Load() != 1 {
		t.Fatalf("after disable: got %d hits, want still 1", hits.Load())
	}
}

func TestCCCWatchHoldFileFailClosedAndPerCluster(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{
		{Name: "c1", ProjectID: "p1", Location: "us-central1"},
		{Name: "c2", ProjectID: "p1", Location: "us-central1"},
	}

	var mu sync.Mutex
	var filters []string
	var respSeries []monitoringTimeSeries

	w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		mu.Lock()
		filters = append(filters, r.URL.Query().Get(cccQueryParamFilter))
		series := append([]monitoringTimeSeries(nil), respSeries...)
		mu.Unlock()
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
	}), clusters, "")
	w.now = func() time.Time { return now }

	// Seed active episodes on both c1 and c2 via one sustained poll.
	mu.Lock()
	respSeries = []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 3),
		sustainedSeries("p1", "us-central1", "c2", "cpu-class", now, 2),
	}
	mu.Unlock()
	w.poll(context.Background())

	k1 := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}
	k2 := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c2", EntityName: "cpu-class"}
	if _, ok := w.detector.Episode(k1); !ok {
		t.Fatal("expected active episode on c1")
	}
	if _, ok := w.detector.Episode(k2); !ok {
		t.Fatal("expected active episode on c2")
	}

	// Switch responses to healthy (empty) for subsequent polls.
	mu.Lock()
	respSeries = nil
	filters = nil
	mu.Unlock()

	// 1. Every unreadable/malformed hold.json variant fails closed: zero HTTP
	// calls, error metric increments, and active episodes never tick or clear.
	badHoldCases := []struct {
		name string
		path string
	}{
		{"missing", filepath.Join(dir, "missing-hold.json")},
		{"empty", writeTempJSON(t, dir, "hold-empty.json", "  \n")},
		{"not object", writeTempJSON(t, dir, "hold-arr.json", `[]`)},
		{"malformed", writeTempJSON(t, dir, "hold-bad.json", `{"all":`)},
		{"trailing", writeTempJSON(t, dir, "hold-trail.json", `{}{}`)},
		{"incomplete cluster", writeTempJSON(t, dir, "hold-incomplete.json", `{"clusters":[{"projectId":"p1","clusterName":"c1"}]}`)},
	}
	wantErrs := 0.0
	for _, tc := range badHoldCases {
		w.holdFile = tc.path
		now = now.Add(5 * time.Minute)
		w.poll(context.Background())
		wantErrs++
		if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != wantErrs {
			t.Errorf("%s: error polls = %v, want %v", tc.name, got, wantErrs)
		}
	}
	mu.Lock()
	if len(filters) != 0 {
		t.Fatalf("bad hold files still queried Monitoring: %v", filters)
	}
	mu.Unlock()
	for _, k := range []cccEpisodeKey{k1, k2} {
		ep, ok := w.detector.Episode(k)
		if !ok || !ep.active() || ep.HealthyTicks != 0 {
			t.Errorf("bad hold file altered episode %v: ok=%v ep=%+v", k, ok, ep)
		}
	}

	// 2. spec.hold.all=true skips Monitoring and never bumps healthyTicks.
	w.holdFile = writeTempJSON(t, dir, "hold-all.json", `{"all":true,"reason":"incident"}`+"\n")
	for range 3 {
		now = now.Add(5 * time.Minute)
		w.poll(context.Background())
	}
	mu.Lock()
	if len(filters) != 0 {
		t.Fatalf("hold.all=true still queried Monitoring: %v", filters)
	}
	mu.Unlock()
	for _, k := range []cccEpisodeKey{k1, k2} {
		ep, ok := w.detector.Episode(k)
		if !ok || !ep.active() || ep.HealthyTicks != 0 {
			t.Errorf("hold.all=true altered episode %v: ok=%v ep=%+v", k, ok, ep)
		}
	}

	// 3. Per-cluster hold on c1: only c2 is queried; after 2 healthy polls c2
	// clears while c1 stays active with HealthyTicks == 0.
	w.holdFile = writeTempJSON(t, dir, "hold-c1.json",
		`{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"c1"}]}`+"\n")
	for range 2 {
		now = now.Add(5 * time.Minute)
		w.poll(context.Background())
	}
	mu.Lock()
	gotFilters := append([]string(nil), filters...)
	mu.Unlock()
	if len(gotFilters) != 2 {
		t.Fatalf("per-cluster hold queries = %d, want 2", len(gotFilters))
	}
	for _, f := range gotFilters {
		if strings.Contains(f, `"c1"`) || !strings.Contains(f, `cluster_name="c2"`) {
			t.Errorf("unexpected filter with c1 held: %s", f)
		}
	}
	if ep, ok := w.detector.Episode(k1); !ok || !ep.active() || ep.HealthyTicks != 0 {
		t.Errorf("held cluster c1 episode changed: ok=%v ep=%+v", ok, ep)
	}
	if _, ok := w.detector.Episode(k2); ok {
		t.Errorf("unheld cluster c2 episode did not clear after 2 healthy polls")
	}
}

func TestCCCWatchBrokerSkippedAndNoIdentity(t *testing.T) {
	logs := captureLog(t)
	var hits atomic.Int32
	clusters := []targetCluster{
		{Name: "direct-host", ProjectID: "", Location: ""},
		{Name: "gke-1", ProjectID: "p1", Location: "us-central1"},
	}
	w, broker, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
	}), clusters, "")

	// Non-brokered: silent skip, no skipped_no_identity and no error.
	w.brokerFn = func() (*clusterprofiles.Broker, error) { return nil, nil }
	w.poll(context.Background())
	if hits.Load() != 0 {
		t.Fatalf("non-brokered made %d HTTP calls, want 0", hits.Load())
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeSkippedNoIdentity)); got != 0 {
		t.Errorf("non-brokered skipped_no_identity = %v, want 0", got)
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 0 {
		t.Errorf("non-brokered error = %v, want 0", got)
	}

	// Broker config error: emits error metric, 0 HTTP calls.
	w.brokerFn = func() (*clusterprofiles.Broker, error) { return nil, fmt.Errorf("bad env") }
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 1 {
		t.Errorf("broker error metric = %v, want 1", got)
	}

	// Brokered with direct cluster lacking identity: emits skipped_no_identity
	// every poll, logs once per cluster, and queries only gke-1.
	w.brokerFn = func() (*clusterprofiles.Broker, error) { return broker, nil }
	w.poll(context.Background())
	w.poll(context.Background())
	if hits.Load() != 2 {
		t.Fatalf("brokered hits = %d, want 2", hits.Load())
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeSkippedNoIdentity)); got != 2 {
		t.Errorf("skipped_no_identity = %v, want 2", got)
	}
	if n := strings.Count(logs.String(), `skipping cluster "direct-host"`); n != 1 {
		t.Errorf("no-identity log count = %d, want 1", n)
	}
}

func TestCCCWatchBatchSizeBoundaries49_50_51AndConcurrency(t *testing.T) {
	makeClusters := func(project string, n int) []targetCluster {
		out := make([]targetCluster, 0, n)
		for i := range n {
			out = append(out, targetCluster{
				Name:      fmt.Sprintf("cluster-%03d", i),
				ProjectID: project,
				Location:  "us-central1",
			})
		}
		return out
	}

	cases := []struct {
		count     int
		wantSizes []int
	}{
		{count: 49, wantSizes: []int{49}},
		{count: 50, wantSizes: []int{50}},
		{count: 51, wantSizes: []int{50, 1}},
	}
	for _, tc := range cases {
		t.Run(fmt.Sprintf("%d_clusters", tc.count), func(t *testing.T) {
			batches := buildCCCBatches(map[string][]targetCluster{"proj": makeClusters("proj", tc.count)}, maxCCCClustersPerBatch)
			if len(batches) != len(tc.wantSizes) {
				t.Fatalf("len(batches) = %d, want %d", len(batches), len(tc.wantSizes))
			}
			for i, want := range tc.wantSizes {
				if len(batches[i].clusters) != want {
					t.Errorf("batch[%d] size = %d, want %d", i, len(batches[i].clusters), want)
				}
			}
		})
	}

	// Deterministic multi-project ordering.
	ordered := buildCCCBatches(map[string][]targetCluster{
		"proj-b": makeClusters("proj-b", 1),
		"proj-a": makeClusters("proj-a", 1),
	}, maxCCCClustersPerBatch)
	if len(ordered) != 2 || ordered[0].project != "proj-a" || ordered[1].project != "proj-b" {
		t.Fatalf("project order = %+v, want proj-a then proj-b", ordered)
	}

	// Bounded concurrency: 16 projects with 8-worker cap must reach exactly 8
	// concurrent calls and never exceed 8 in flight.
	captureLog(t)
	var allClusters []targetCluster
	for i := range 16 {
		allClusters = append(allClusters, targetCluster{
			Name:      "c1",
			ProjectID: fmt.Sprintf("proj-%02d", i),
			Location:  "us-central1",
		})
	}
	var inFlight atomic.Int32
	var maxSeen atomic.Int32
	arrived := make(chan struct{}, 16)
	release := make(chan struct{})
	var releaseOnce sync.Once
	w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		cur := inFlight.Add(1)
		for {
			prev := maxSeen.Load()
			if cur <= prev || maxSeen.CompareAndSwap(prev, cur) {
				break
			}
		}
		arrived <- struct{}{}
		<-release
		inFlight.Add(-1)
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
	}), allClusters, "")

	pollDone := make(chan struct{})
	go func() {
		defer close(pollDone)
		w.poll(context.Background())
	}()

	deadline := time.NewTimer(30 * time.Second)
	defer deadline.Stop()
	for range cccWatchMaxConcurrency {
		select {
		case <-arrived:
		case <-deadline.C:
			releaseOnce.Do(func() { close(release) })
			<-pollDone
			t.Fatalf("timed out waiting for %d concurrent Monitoring workers", cccWatchMaxConcurrency)
		}
	}
	// Hold the 8 workers briefly to ensure no 9th worker enters while slots are full.
	select {
	case <-arrived:
		releaseOnce.Do(func() { close(release) })
		<-pollDone
		t.Fatalf("9th Monitoring worker entered while %d workers were in flight", cccWatchMaxConcurrency)
	case <-time.After(25 * time.Millisecond):
	}
	releaseOnce.Do(func() { close(release) })
	<-pollDone
	if got := maxSeen.Load(); got != cccWatchMaxConcurrency {
		t.Errorf("max concurrent Monitoring calls = %d, want %d", got, cccWatchMaxConcurrency)
	}
}

func TestCCCWatchUniverseDomainAndExactStage1Query(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)

	cases := []struct {
		name         string
		universe     string
		clusters     []targetCluster
		wantPath     string
		wantClusterQ string
	}{
		{
			name:         "default commercial single cluster",
			universe:     "",
			clusters:     []targetCluster{{Name: "prod-a", ProjectID: "proj-a", Location: "us-central1"}},
			wantPath:     "/v1/watcher/gcp/monitoring.googleapis.com/v3/projects/proj-a/timeSeries",
			wantClusterQ: `resource.labels.cluster_name="prod-a"`,
		},
		{
			name:     "custom universe multi cluster",
			universe: "custom-universe.example",
			clusters: []targetCluster{
				{Name: "prod-b", ProjectID: "proj-a", Location: "us-east1"},
				{Name: "prod-a", ProjectID: "proj-a", Location: "us-central1"},
			},
			wantPath:     "/v1/watcher/gcp/monitoring.custom-universe.example/v3/projects/proj-a/timeSeries",
			wantClusterQ: `resource.labels.cluster_name=one_of("prod-a","prod-b")`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var gotPath, gotRawQuery, gotAuth string
			var gotQuery url.Values
			w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
				gotPath = r.URL.Path
				gotRawQuery = r.URL.RawQuery
				gotQuery = r.URL.Query()
				gotAuth = r.Header.Get("Authorization")
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
			}), tc.clusters, tc.universe)
			w.now = func() time.Time { return now }

			w.poll(context.Background())

			if gotPath != tc.wantPath {
				t.Errorf("path = %q, want %q", gotPath, tc.wantPath)
			}
			if gotAuth != "Bearer watcher-tok" {
				t.Errorf("Authorization = %q, want Bearer watcher-tok", gotAuth)
			}
			if strings.Contains(gotRawQuery, ";") {
				t.Errorf("raw query contains raw semicolon: %q", gotRawQuery)
			}
			for key, vals := range gotQuery {
				if len(vals) != 1 {
					t.Errorf("query key %q repeated %d times", key, len(vals))
				}
			}
			wantFilter := fmt.Sprintf(
				`metric.type="kubernetes.io/autoscaler/cluster_pending_pods_per_ccc" AND metric.labels.type="user_pod" AND metric.labels.reason="unable_to_provision" AND resource.type="k8s_entity" AND resource.labels.entity_type="ComputeClass" AND resource.labels.project_id="proj-a" AND %s`,
				tc.wantClusterQ,
			)
			if got := gotQuery.Get(cccQueryParamFilter); got != wantFilter {
				t.Errorf("filter =\n  %s\nwant\n  %s", got, wantFilter)
			}
			if got := gotQuery.Get(cccQueryParamView); got != "FULL" {
				t.Errorf("view = %q, want FULL", got)
			}
			if got := gotQuery.Get(cccQueryParamPageSize); got != "20000" {
				t.Errorf("pageSize = %q, want 20000", got)
			}
			if got := gotQuery.Get(cccQueryParamStartTime); got != "2026-06-01T11:45:00Z" {
				t.Errorf("startTime = %q, want 2026-06-01T11:45:00Z", got)
			}
			if got := gotQuery.Get(cccQueryParamEndTime); got != "2026-06-01T12:00:00Z" {
				t.Errorf("endTime = %q, want 2026-06-01T12:00:00Z", got)
			}
		})
	}
}

func TestCCCWatchPaginationBoundary20Pages(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	epKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	runCase := func(t *testing.T, finalPageHasToken bool) (int, bool, float64, float64) {
		t.Helper()
		var reqCount atomic.Int32
		var phase atomic.Int32 // 0 = seed sustained, 1 = 20-page healthy read
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			if phase.Load() == 0 {
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 4)},
				})
				return
			}
			n := int(reqCount.Add(1))
			pageInPoll := ((n - 1) % maxCCCPages) + 1
			tok := ""
			if pageInPoll < maxCCCPages || finalPageHasToken {
				tok = fmt.Sprintf("tok-%d", pageInPoll)
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{NextPageToken: tok})
		}), clusters, "")
		cur := now
		w.now = func() time.Time { return cur }

		// Seed active episode.
		w.poll(context.Background())
		if _, ok := w.detector.Episode(epKey); !ok {
			t.Fatal("failed to seed episode")
		}

		// Run 2 polls of 20 pages each (enough to clear if cccReadComplete).
		phase.Store(1)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		_, stillOpen := w.detector.Episode(epKey)
		okPolls := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeOK))
		truncPolls := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeTruncated))
		return int(reqCount.Load()), stillOpen, okPolls, truncPolls
	}

	// Exact boundary: 20 pages ending with empty nextPageToken -> ok & clears.
	reqs, stillOpen, okPolls, truncPolls := runCase(t, false)
	if reqs != 40 || stillOpen || okPolls != 3 || truncPolls != 0 {
		t.Errorf("20 pages empty token: reqs=%d stillOpen=%v ok=%v truncated=%v; want 40, false, 3, 0",
			reqs, stillOpen, okPolls, truncPolls)
	}

	// Exact boundary: 20 pages ending with non-empty nextPageToken -> truncated,
	// stops at 20 requests/poll (no 21st), never clears.
	reqs, stillOpen, okPolls, truncPolls = runCase(t, true)
	if reqs != 40 || !stillOpen || okPolls != 1 || truncPolls != 2 {
		t.Errorf("20 pages non-empty token: reqs=%d stillOpen=%v ok=%v truncated=%v; want 40, true, 1, 2",
			reqs, stillOpen, okPolls, truncPolls)
	}
}

func TestCCCWatchResponseSizeBoundary8MiB(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	epKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	paddedEmptyResponse := func(exactSize int) []byte {
		base := []byte(`{"timeSeries":[]}`)
		pad := exactSize - len(base)
		out := make([]byte, exactSize)
		copy(out, base)
		for i := len(base); i < exactSize; i++ {
			out[i] = ' '
		}
		if pad < 0 {
			panic("size too small")
		}
		return out
	}

	exact8MiB := paddedEmptyResponse(maxCCCResponseBytes)
	over8MiB := paddedEmptyResponse(maxCCCResponseBytes + 1)

	runSizeCase := func(t *testing.T, payload []byte) (stillOpen bool, okPolls, errPolls float64) {
		t.Helper()
		var seeded atomic.Bool
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			if !seeded.Swap(true) {
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 2)},
				})
				return
			}
			_, _ = rw.Write(payload)
		}), clusters, "")
		cur := now
		w.now = func() time.Time { return cur }

		w.poll(context.Background())
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		_, open := w.detector.Episode(epKey)
		return open,
			testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeOK)),
			testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeError))
	}

	if open, okP, errP := runSizeCase(t, exact8MiB); open || okP != 3 || errP != 0 {
		t.Errorf("exact 8 MiB: open=%v ok=%v err=%v; want false, 3, 0", open, okP, errP)
	}
	if open, okP, errP := runSizeCase(t, over8MiB); !open || okP != 1 || errP != 2 {
		t.Errorf("8 MiB + 1: open=%v ok=%v err=%v; want true, 1, 2", open, okP, errP)
	}
}

func TestCCCWatchHTTPErrorClassificationAndPreservesEpisodes(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	epKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	cases := []struct {
		name        string
		status      int
		body        string
		wantOutcome string
	}{
		{
			name:        "404 unsupported",
			status:      http.StatusNotFound,
			body:        `{"error":{"code":404,"status":"NOT_FOUND"}}`,
			wantOutcome: cccPollOutcome404Unsupported,
		},
		{
			name:        "403 google IAM JSON",
			status:      http.StatusForbidden,
			body:        `{"error":{"code":403,"message":"Permission monitoring.timeSeries.list denied","status":"PERMISSION_DENIED"}}`,
			wantOutcome: cccPollOutcome403IAM,
		},
		{
			name:        "403 non-JSON",
			status:      http.StatusForbidden,
			body:        `forbidden`,
			wantOutcome: cccPollOutcome403IAM,
		},
		{
			name:        "403 broker security policy",
			status:      http.StatusForbidden,
			body:        `{"status":"blocked","code":"SECURITY_POLICY_BLOCKED","rule":"gcp.watcher.monitoring-timeseries-list","message":"blocked"}`,
			wantOutcome: cccPollOutcome403Policy,
		},
		{
			name:        "429 quota",
			status:      http.StatusTooManyRequests,
			body:        `{"error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}`,
			wantOutcome: cccPollOutcome429Quota,
		},
		{
			name:        "500 server error",
			status:      http.StatusInternalServerError,
			body:        `internal`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "200 malformed JSON",
			status:      http.StatusOK,
			body:        `{"timeSeries": [`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "200 JSON null",
			status:      http.StatusOK,
			body:        `null`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "200 empty body",
			status:      http.StatusOK,
			body:        `   `,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "200 trailing data",
			status:      http.StatusOK,
			body:        `{"timeSeries":[]}{}`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "200 non-empty executionErrors",
			status:      http.StatusOK,
			body:        `{"timeSeries":[],"executionErrors":[{"code":13,"message":"partial backend error"}]}`,
			wantOutcome: cccPollOutcomeError,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var seeded atomic.Bool
			w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
				if !seeded.Swap(true) {
					_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
						TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 2)},
					})
					return
				}
				rw.WriteHeader(tc.status)
				_, _ = rw.Write([]byte(tc.body))
			}), clusters, "")
			cur := now
			w.now = func() time.Time { return cur }

			w.poll(context.Background())
			for range 2 {
				cur = cur.Add(5 * time.Minute)
				w.poll(context.Background())
			}
			if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", tc.wantOutcome)); got != 2 {
				t.Errorf("%s: outcome %q count = %v, want 2", tc.name, tc.wantOutcome, got)
			}
			if ep, ok := w.detector.Episode(epKey); !ok || !ep.active() || ep.HealthyTicks != 0 {
				t.Errorf("%s: failed read altered open episode: ok=%v ep=%+v", tc.name, ok, ep)
			}
		})
	}
}

func TestCCCWatchLabelSanitizationBoundaries252_253_254AndControls(t *testing.T) {
	s252 := strings.Repeat("a", 252)
	s253 := strings.Repeat("b", 253)
	s254 := strings.Repeat("c", 254)

	if got := sanitizeCCCLabel(s252); got != s252 || utf8.RuneCountInString(got) != 252 {
		t.Errorf("252 len = %d, want 252", utf8.RuneCountInString(got))
	}
	if got := sanitizeCCCLabel(s253); got != s253 || utf8.RuneCountInString(got) != 253 {
		t.Errorf("253 len = %d, want 253", utf8.RuneCountInString(got))
	}
	if got := sanitizeCCCLabel(s254); got != strings.Repeat("c", 253) || utf8.RuneCountInString(got) != 253 {
		t.Errorf("254 len = %d, want 253", utf8.RuneCountInString(got))
	}

	// Control characters stripped before applying the 253-rune cap.
	withControls := "gpu\n\r\t\x00\x1b\x7f-" + strings.Repeat("x", 255)
	sanitized := sanitizeCCCLabel(withControls)
	if utf8.RuneCountInString(sanitized) != 253 || !strings.HasPrefix(sanitized, "gpu-xxx") {
		t.Errorf("control-stripped label = %q (runes=%d)", sanitized, utf8.RuneCountInString(sanitized))
	}
	if got := sanitizeCCCLabel("\n\r\t\x00\x1b\x7f"); got != "" {
		t.Errorf("all-control label = %q, want empty", got)
	}
	// Multi-byte UTF-8 capped by rune count without corrupting encoding.
	utf8Input := strings.Repeat("é", 254)
	utf8Out := sanitizeCCCLabel(utf8Input)
	if !utf8.ValidString(utf8Out) || utf8.RuneCountInString(utf8Out) != 253 {
		t.Errorf("utf8 label valid=%v runes=%d", utf8.ValidString(utf8Out), utf8.RuneCountInString(utf8Out))
	}

	// parseStage1Series drops all-control/empty entity_name, empty project_id,
	// and mismatched project_id even if batchClusters contains the foreign project.
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	allowed := map[cccClusterKey]bool{
		{Project: "p1", Location: "us-central1", Cluster: "c1"}:      true,
		{Project: "p-other", Location: "us-central1", Cluster: "c1"}: true,
	}
	pts := parseStage1Series("p1", allowed, []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "\n\t\r", now, 1),
		sustainedSeries("p1", "us-central1", "c1", "", now, 1),
		sustainedSeries("", "us-central1", "c1", "gpu-no-proj", now, 1),
		sustainedSeries("p-other", "us-central1", "c1", "gpu", now, 1),
		sustainedSeries("p1", "us-central1", "c1", "good\n-"+strings.Repeat("z", 260), now, 1),
	})
	if len(pts) != cccFireWindowBuckets {
		t.Fatalf("parsed points = %d, want %d", len(pts), cccFireWindowBuckets)
	}
	if got := pts[0].Key.EntityName; utf8.RuneCountInString(got) != 253 || !strings.HasPrefix(got, "good-zzz") {
		t.Errorf("parsed entityName = %q (runes=%d)", got, utf8.RuneCountInString(got))
	}
}

func TestCCCWatchAlertExcludeRulesAndMetrics(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}

	// 1. Rules verify Kind/Reason/Name/Cluster matching and namespace-rule non-matching.
	nsRule := []alertExcludeRule{{Namespace: "payments"}}
	if isCCCExcluded(nsRule, cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu"}) {
		t.Error("namespace-scoped alertExclude rule must not match cluster-scoped ComputeClass metrics")
	}
	for _, tc := range []struct {
		name string
		rule alertExcludeRule
		want bool
	}{
		{name: "kind match case-insensitive", rule: alertExcludeRule{Kind: "computeclass"}, want: true},
		{name: "reason match", rule: alertExcludeRule{Reason: "ComputeClassStockout"}, want: true},
		{name: "name exact", rule: alertExcludeRule{Kind: "ComputeClass", Name: "dev-gpu"}, want: true},
		{name: "name prefix wildcard", rule: alertExcludeRule{Kind: "ComputeClass", Name: "dev-*"}, want: true},
		{name: "name mismatch", rule: alertExcludeRule{Kind: "ComputeClass", Name: "prod-*"}, want: false},
		{name: "cluster match", rule: alertExcludeRule{Cluster: &alertExcludeCluster{ProjectID: "p1", Location: "us-central1", ClusterName: "c1"}, Reason: "ComputeClassStockout"}, want: true},
		{name: "cluster mismatch", rule: alertExcludeRule{Cluster: &alertExcludeCluster{ClusterName: "other"}, Reason: "ComputeClassStockout"}, want: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := isCCCExcluded([]alertExcludeRule{tc.rule}, cccEpisodeKey{
				Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "dev-gpu",
			})
			if got != tc.want {
				t.Errorf("isCCCExcluded(%s) = %v, want %v", tc.name, got, tc.want)
			}
		})
	}

	// 2. End-to-end poll: 1 excluded sustained class + 1 excluded healthy class
	// + 2 non-excluded sustained classes. Excluded sustained counts suppressed_excluded
	// and does NOT consume a 2/poll slot; excluded healthy counts nothing.
	series := []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "dev-gpu-1", now, 5),
		healthySeries("p1", "us-central1", "c1", "dev-gpu-healthy", now),
		sustainedSeries("p1", "us-central1", "c1", "prod-a", now, 2),
		sustainedSeries("p1", "us-central1", "c1", "prod-b", now, 3),
	}
	w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
	}), clusters, "")
	w.now = func() time.Time { return now }
	w.alertExclude = func() []alertExcludeRule {
		return []alertExcludeRule{
			{Namespace: "payments"}, // must be ignored for ComputeClass
			{Kind: "ComputeClass", Name: "dev-*", Reason: "ComputeClassStockout"},
		}
	}

	w.poll(context.Background())

	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 1 {
		t.Errorf("suppressed_excluded = %v, want 1", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
		t.Errorf("detected_dry_run = %v, want 2 (excluded class must not burn per-poll slot)", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 0 {
		t.Errorf("suppressed_cap = %v, want 0", got)
	}
	if _, exists := w.detector.Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "dev-gpu-1"}); exists {
		t.Error("excluded ComputeClass should not consume a detector episode slot")
	}
}

func TestCCCWatchMetricsOnlyContractAndOutcomes(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}

	// 3 sustained classes on 1 poll + 1 class in cooldown -> 2 detected_dry_run,
	// 1 suppressed_cap (DeferredCap), 1 suppressed_cooldown.
	series := []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "class-1", now, 2),
		sustainedSeries("p1", "us-central1", "c1", "class-2", now, 2),
		sustainedSeries("p1", "us-central1", "c1", "class-3", now, 2),
		sustainedSeries("p1", "us-central1", "c1", "class-cool", now, 2),
	}
	w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
	}), clusters, "")
	w.now = func() time.Time { return now }

	// Pre-seed class-cool in an active post-recovery cooldown.
	coolKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "class-cool"}
	w.detector.mu.Lock()
	w.detector.episodes[coolKey] = &cccEpisode{CooldownUntil: now.Add(2 * time.Hour)}
	w.detector.mu.Unlock()

	w.poll(context.Background())

	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
		t.Errorf("detected_dry_run = %v, want 2", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 1 {
		t.Errorf("suppressed_cap (DeferredCap) = %v, want 1", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCooldown)); got != 1 {
		t.Errorf("suppressed_cooldown = %v, want 1", got)
	}

	// Metrics-only: LastAlertAt must stay zero (no RecordOutcome Accepted).
	for _, name := range []string{"class-1", "class-2", "class-3"} {
		ep, ok := w.detector.Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: name})
		if !ok {
			t.Fatalf("episode %s missing", name)
		}
		if !ep.LastAlertAt.IsZero() {
			t.Errorf("episode %s LastAlertAt = %v, want zero in metrics-only PR", name, ep.LastAlertAt)
		}
	}

	// Verify DroppedCap also counts as suppressed_cap when store is full of
	// active alerted episodes.
	w.detector = newCCCDetector(cccDetectorConfig{MaxEpisodes: 1, Now: w.clock})
	heldAlertedKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "already-alerted"}
	w.detector.mu.Lock()
	w.detector.episodes[heldAlertedKey] = &cccEpisode{
		FirstUnhealthyAt: now.Add(-10 * time.Minute),
		LastAlertAt:      now.Add(-5 * time.Minute),
	}
	w.detector.mu.Unlock()
	series = []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "already-alerted", now, 1),
		sustainedSeries("p1", "us-central1", "c1", "newcomer-dropped", now, 1),
	}
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 2 {
		t.Errorf("suppressed_cap after DroppedCap = %v, want 2", got)
	}

	// Scrape /metrics and /healthz: verify exposed families, no emitted, no
	// pinned_cluster, and /healthz untouched.
	srv, err := startMetrics("127.0.0.1:0", w.m)
	if err != nil {
		t.Fatalf("startMetrics: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		_ = srv.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		<-runDone
	})
	base := "http://" + srv.ln.Addr().String()

	body := httpGet(t, base+"/metrics")
	for _, want := range []string{
		`k8s_event_watcher_ccc_polls_total{outcome="ok",project="p1"} 2`,
		`k8s_event_watcher_ccc_alerts_total{cluster="c1",location="us-central1",outcome="detected_dry_run",project="p1"} 2`,
		`k8s_event_watcher_ccc_alerts_total{cluster="c1",location="us-central1",outcome="suppressed_cooldown",project="p1"} 1`,
		`k8s_event_watcher_ccc_alerts_total{cluster="c1",location="us-central1",outcome="suppressed_cap",project="p1"} 2`,
	} {
		if !strings.Contains(body, want) {
			t.Errorf("/metrics missing %q:\n%s", want, body)
		}
	}
	for _, forbidden := range []string{`outcome="emitted"`, `pinned_cluster`} {
		if strings.Contains(body, forbidden) {
			t.Errorf("/metrics unexpectedly contains %q", forbidden)
		}
	}
	if got := httpGet(t, base+"/healthz"); got != "ok\n" {
		t.Errorf("/healthz = %q, want ok\\n", got)
	}
}

func TestCCCWatchFlagsParseAndValidate(t *testing.T) {
	base := []string{"--dry-run", "--cluster-name=c1"}
	f, err := parseFlags(base)
	if err != nil {
		t.Fatalf("parseFlags default: %v", err)
	}
	if err := f.validate(); err != nil {
		t.Fatalf("validate default: %v", err)
	}
	if f.cccWatchInterval != 5*time.Minute || f.cccWatchConfigFile != "" || f.holdFile != "" {
		t.Errorf("defaults = interval:%v config:%q hold:%q", f.cccWatchInterval, f.cccWatchConfigFile, f.holdFile)
	}

	fZero, err := parseFlags(append(base, "--ccc-watch-interval=0", "--ccc-watch-config-file=/etc/ccc.json", "--hold-file=/etc/hold.json"))
	if err != nil {
		t.Fatalf("parseFlags zero: %v", err)
	}
	if err := fZero.validate(); err != nil {
		t.Fatalf("validate zero: %v", err)
	}
	if fZero.cccWatchInterval != 0 || fZero.cccWatchConfigFile != "/etc/ccc.json" || fZero.holdFile != "/etc/hold.json" {
		t.Errorf("parsed = interval:%v config:%q hold:%q", fZero.cccWatchInterval, fZero.cccWatchConfigFile, fZero.holdFile)
	}

	fNeg, err := parseFlags(append(base, "--ccc-watch-interval=-1s"))
	if err != nil {
		t.Fatalf("parseFlags neg: %v", err)
	}
	if err := fNeg.validate(); err == nil || !strings.Contains(err.Error(), "--ccc-watch-interval") {
		t.Errorf("negative interval err = %v, want --ccc-watch-interval error", err)
	}
}

func TestCCCWatchMonitoringTypedValueAsInt64(t *testing.T) {
	cases := []struct {
		name   string
		val    monitoringTypedValue
		want   int64
		wantOK bool
	}{
		{name: "int64 string", val: monitoringTypedValue{Int64Value: json.RawMessage(`"7"`)}, want: 7, wantOK: true},
		{name: "int64 number", val: monitoringTypedValue{Int64Value: json.RawMessage(`4`)}, want: 4, wantOK: true},
		{name: "double number", val: monitoringTypedValue{DoubleValue: json.RawMessage(`3.0`)}, want: 3, wantOK: true},
		{name: "double fractional positive rounds up", val: monitoringTypedValue{DoubleValue: json.RawMessage(`0.5`)}, want: 1, wantOK: true},
		{name: "double zero", val: monitoringTypedValue{DoubleValue: json.RawMessage(`0.0`)}, want: 0, wantOK: true},
		{name: "double overflow positive rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`1e30`)}, wantOK: false},
		{name: "double overflow negative rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`-1e30`)}, wantOK: false},
		{name: "double NaN rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`"NaN"`)}, wantOK: false},
		{name: "double Inf rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`"+Inf"`)}, wantOK: false},
		{name: "empty rejected", val: monitoringTypedValue{}, wantOK: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := tc.val.asInt64()
			if ok != tc.wantOK || got != tc.want {
				t.Errorf("asInt64() = (%d, %v), want (%d, %v)", got, ok, tc.want, tc.wantOK)
			}
		})
	}
}

func TestCCCWatchPersistErrorBlocksEmissionAndRecovers(t *testing.T) {
	logs := captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	k1 := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
			TimeSeries: []monitoringTimeSeries{
				sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 3),
			},
		})
	}), clusters, "")
	w.now = func() time.Time { return now }

	// Block persistence by placing a regular file where the state directory lives
	// (reliable under both non-root and root test runners).
	blocker := filepath.Join(dir, "state-dir")
	if err := os.WriteFile(blocker, []byte("not-a-dir"), 0o600); err != nil {
		t.Fatalf("create blocker: %v", err)
	}
	persistPath := filepath.Join(blocker, cccEpisodesFilename)
	w.detector = newCCCDetector(cccDetectorConfig{PersistPath: persistPath, Now: w.clock})

	// Poll 1: Evaluate inserts k1 in memory, Persist() fails -> error metric
	// increments, error is logged, and ZERO alert outcomes are emitted.
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 1 {
		t.Fatalf("poll 1 error metric = %v, want 1", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 0 {
		t.Fatalf("poll 1 detected_dry_run = %v, want 0 while persist fails", got)
	}
	if !strings.Contains(logs.String(), "episode state persist failed") {
		t.Errorf("expected persist failure log, got:\n%s", logs.String())
	}

	// Poll 2 (unchanged sustained series, state dir STILL unwritable):
	// stateGen != persistedGen forces Evaluate to retry Persist(), so error
	// increments again and candidate emission stays blocked.
	now = now.Add(5 * time.Minute)
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 2 {
		t.Fatalf("poll 2 error metric = %v, want 2", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 0 {
		t.Fatalf("poll 2 detected_dry_run = %v, want 0 while persist still fails", got)
	}

	// Hold-all poll while state dir is still broken also surfaces persist error.
	savedHold := w.holdFile
	w.holdFile = writeTempJSON(t, dir, "hold-all-err.json", `{"all":true}`+"\n")
	now = now.Add(5 * time.Minute)
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 3 {
		t.Fatalf("hold-all persist failure error metric = %v, want 3", got)
	}
	if !strings.Contains(logs.String(), "held-tick persist failed") {
		t.Errorf("expected held-tick persist failure log, got:\n%s", logs.String())
	}
	w.holdFile = savedHold

	// Restore writable state directory: Poll 3 succeeds, persists k1 with Poll 1's
	// original FirstUnhealthyAt, and records detected_dry_run without incrementing error.
	if err := os.Remove(blocker); err != nil {
		t.Fatalf("remove blocker: %v", err)
	}
	if err := os.MkdirAll(blocker, 0o700); err != nil {
		t.Fatalf("mkdir state dir: %v", err)
	}
	now = now.Add(5 * time.Minute)
	w.poll(context.Background())
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 3 {
		t.Fatalf("poll 3 error metric = %v, want unchanged 3", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
		t.Fatalf("poll 3 detected_dry_run = %v, want 1 after persist recovers", got)
	}
	reloaded := newCCCDetector(cccDetectorConfig{PersistPath: persistPath, Now: w.clock})
	wantFirst := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	if ep, ok := reloaded.Episode(k1); !ok || !ep.FirstUnhealthyAt.Equal(wantFirst) {
		t.Fatalf("reloaded episode = (%+v, %v), want FirstUnhealthyAt=%v", ep, ok, wantFirst)
	}
}

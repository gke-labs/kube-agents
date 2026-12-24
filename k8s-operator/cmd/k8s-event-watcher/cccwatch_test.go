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
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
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
		name  string
		setup func() string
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
	// concurrent calls, never exceed 8 in flight, and finish all 16 batches.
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
	var totalHandled atomic.Int32
	var exceeded atomic.Bool
	arrived := make(chan struct{}, 16)
	releaseOne := make(chan struct{}, 16)
	w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		cur := inFlight.Add(1)
		if cur > 8 {
			exceeded.Store(true)
		}
		for {
			prev := maxSeen.Load()
			if cur <= prev || maxSeen.CompareAndSwap(prev, cur) {
				break
			}
		}
		arrived <- struct{}{}
		<-releaseOne
		inFlight.Add(-1)
		totalHandled.Add(1)
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
	}), allClusters, "")
	if w.workers != 8 {
		t.Fatalf("default workers = %d, want 8", w.workers)
	}

	pollDone := make(chan struct{})
	go func() {
		defer close(pollDone)
		w.poll(context.Background())
	}()

	drainRelease := func() {
		for range 16 {
			select {
			case releaseOne <- struct{}{}:
			default:
			}
		}
	}

	deadline := time.NewTimer(30 * time.Second)
	defer deadline.Stop()
	// Wait for the initial wave of 8 concurrent workers to fill all slots.
	for range 8 {
		select {
		case <-arrived:
		case <-deadline.C:
			drainRelease()
			<-pollDone
			t.Fatal("timed out waiting for 8 concurrent Monitoring workers")
		}
	}
	// Release one worker at a time and await each newly admitted worker until
	// all 16 have entered, keeping all 8 slots saturated with no sleep windows.
	for range 8 {
		releaseOne <- struct{}{}
		select {
		case <-arrived:
		case <-deadline.C:
			drainRelease()
			<-pollDone
			t.Fatal("timed out waiting for next Monitoring worker after slot release")
		}
	}
	// Release the final 8 in-flight workers.
	for range 8 {
		releaseOne <- struct{}{}
	}
	select {
	case <-pollDone:
	case <-deadline.C:
		drainRelease()
		t.Fatal("timed out waiting for poll to finish all 16 batches")
	}
	if exceeded.Load() {
		t.Errorf("concurrent Monitoring calls exceeded 8 (maxSeen=%d)", maxSeen.Load())
	}
	if got := maxSeen.Load(); got != 8 {
		t.Errorf("max concurrent Monitoring calls = %d, want 8", got)
	}
	if got := totalHandled.Load(); got != 16 {
		t.Errorf("total handled Monitoring batches = %d, want 16", got)
	}
	var okSum float64
	for i := range 16 {
		okSum += testutil.ToFloat64(w.m.cccPolls.WithLabelValues(fmt.Sprintf("proj-%02d", i), cccPollOutcomeOK))
	}
	if okSum != 16 {
		t.Errorf("sum of ok poll metrics across 16 projects = %v, want 16", okSum)
	}

	// Verify semaphore honors a smaller worker limit (2 across 8 projects),
	// proving slots is sized from w.workers rather than a larger hardcoded value.
	t.Run("semaphore-honors-workers-limit-2", func(t *testing.T) {
		var smallClusters []targetCluster
		for i := range 8 {
			smallClusters = append(smallClusters, targetCluster{
				Name:      "c1",
				ProjectID: fmt.Sprintf("small-%02d", i),
				Location:  "us-central1",
			})
		}
		var curInFlight atomic.Int32
		var maxInFlight atomic.Int32
		var handled atomic.Int32
		arr := make(chan struct{}, 8)
		rel := make(chan struct{}, 8)
		sw, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			cur := curInFlight.Add(1)
			for {
				prev := maxInFlight.Load()
				if cur <= prev || maxInFlight.CompareAndSwap(prev, cur) {
					break
				}
			}
			arr <- struct{}{}
			<-rel
			curInFlight.Add(-1)
			handled.Add(1)
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
		}), smallClusters, "")
		sw.workers = 2

		done := make(chan struct{})
		go func() {
			defer close(done)
			sw.poll(context.Background())
		}()
		dl := time.NewTimer(30 * time.Second)
		defer dl.Stop()
		drain := func() {
			for range 8 {
				select {
				case rel <- struct{}{}:
				default:
				}
			}
		}
		for range 2 {
			select {
			case <-arr:
			case <-dl.C:
				drain()
				<-done
				t.Fatal("timed out waiting for 2 workers")
			}
		}
		for range 6 {
			rel <- struct{}{}
			select {
			case <-arr:
			case <-dl.C:
				drain()
				<-done
				t.Fatal("timed out waiting for next worker")
			}
		}
		for range 2 {
			rel <- struct{}{}
		}
		select {
		case <-done:
		case <-dl.C:
			drain()
			t.Fatal("timed out waiting for small worker poll")
		}
		if got := maxInFlight.Load(); got != 2 {
			t.Errorf("max in-flight with workers=2 = %d, want 2", got)
		}
		if got := handled.Load(); got != 8 {
			t.Errorf("handled batches = %d, want 8", got)
		}
	})

	// Duplicate clusters in set.clusters() are deduplicated before batching:
	// 51 copies of the same cluster produce 1 HTTP request, not 2 batches.
	var dupHits atomic.Int32
	dups := make([]targetCluster, 51)
	for i := range dups {
		dups[i] = targetCluster{Name: "dup-c1", ProjectID: "p1", Location: "us-central1"}
	}
	dupW, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		dupHits.Add(1)
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
	}), dups, "")
	dupW.poll(context.Background())
	if got := dupHits.Load(); got != 1 {
		t.Errorf("51 duplicate clusters made %d Monitoring requests, want 1", got)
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
			wantToken := ""
			if pageInPoll > 1 {
				wantToken = fmt.Sprintf("tok-%d", pageInPoll-1)
			}
			if gotToken := r.URL.Query().Get(cccQueryParamPageToken); gotToken != wantToken {
				t.Errorf("page %d: pageToken = %q, want %q", pageInPoll, gotToken, wantToken)
				rw.WriteHeader(http.StatusBadRequest)
				return
			}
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
		if _, ok := w.ensureDetector().Episode(epKey); !ok {
			t.Fatal("failed to seed episode")
		}

		// Run 2 polls of 20 pages each (enough to clear if cccReadComplete).
		phase.Store(1)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		_, stillOpen := w.ensureDetector().Episode(epKey)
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

	// Series returned on page 1 of a 2-page response must be preserved across
	// page concatenation, and page 2 must carry page 1's nextPageToken.
	t.Run("series-on-page-1-of-2-retained", func(t *testing.T) {
		var page atomic.Int32
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			switch page.Add(1) {
			case 1:
				if got := r.URL.Query().Get(cccQueryParamPageToken); got != "" {
					t.Errorf("page 1 pageToken = %q, want empty", got)
				}
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries:    []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-page1", now, 5)},
					NextPageToken: "page-2-tok",
				})
			case 2:
				if got := r.URL.Query().Get(cccQueryParamPageToken); got != "page-2-tok" {
					t.Errorf("page 2 pageToken = %q, want page-2-tok", got)
					rw.WriteHeader(http.StatusBadRequest)
					return
				}
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
			default:
				t.Errorf("unexpected extra page request")
			}
		}), clusters, "")
		w.now = func() time.Time { return now }
		w.poll(context.Background())

		if got := page.Load(); got != 2 {
			t.Fatalf("page count = %d, want 2", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Errorf("detected_dry_run = %v, want 1 from page 1 series", got)
		}
		if _, ok := w.ensureDetector().Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-page1"}); !ok {
			t.Error("expected episode from page 1 to be tracked")
		}
	})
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

	exact8MiB := paddedEmptyResponse(8 << 20)
	over8MiB := paddedEmptyResponse((8 << 20) + 1)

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
		_, open := w.ensureDetector().Episode(epKey)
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
		wantLog     string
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
			name:        "300 redirect treated as error",
			status:      http.StatusMultipleChoices,
			body:        `{"timeSeries":[]}`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "400 broker bad query logs code",
			status:      http.StatusBadRequest,
			body:        `{"code":"API_RELAY_BAD_QUERY","error":"unexpected query keys"}`,
			wantOutcome: cccPollOutcomeError,
			wantLog:     "code=API_RELAY_BAD_QUERY",
		},
		{
			name:        "500 server error",
			status:      http.StatusInternalServerError,
			body:        `internal`,
			wantOutcome: cccPollOutcomeError,
		},
		{
			name:        "502 broker upstream unrelayable",
			status:      http.StatusBadGateway,
			body:        `{"code":"UPSTREAM_UNRELAYABLE","error":"upstream error"}`,
			wantOutcome: cccPollOutcomeError,
			wantLog:     "code=UPSTREAM_UNRELAYABLE",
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
			logs := captureLog(t)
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
			if tc.wantLog != "" && !strings.Contains(logs.String(), tc.wantLog) {
				t.Errorf("%s: log missing %q:\n%s", tc.name, tc.wantLog, logs.String())
			}
			if ep, ok := w.ensureDetector().Episode(epKey); !ok || !ep.active() || ep.HealthyTicks != 0 {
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
	// mismatched project_id, and same-project series outside batchClusters
	// (unwatched location or unknown cluster).
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	allowed := map[cccClusterKey]bool{
		{Project: "p1", Location: "us-central1", Cluster: "c1"}:      true,
		{Project: "p-other", Location: "us-central1", Cluster: "c1"}: true,
	}
	pts, err := parseStage1Series("p1", allowed, []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "\n\t\r", now, 1),
		sustainedSeries("p1", "us-central1", "c1", "", now, 1),
		sustainedSeries("", "us-central1", "c1", "gpu-no-proj", now, 1),
		sustainedSeries("p-other", "us-central1", "c1", "gpu", now, 1),
		sustainedSeries("p1", "us-east1", "c1", "gpu-wrong-loc", now, 1),
		sustainedSeries("p1", "us-central1", "c-unknown", "gpu-unknown-cluster", now, 1),
		sustainedSeries("p1", "us-central1", "c1", "good\n-"+strings.Repeat("z", 260), now, 1),
	})
	if err != nil {
		t.Fatalf("parseStage1Series unexpected error: %v", err)
	}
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
	// + 2 non-excluded sustained classes + 1 same-project unwatched-location
	// excluded class (must be dropped before alert-exclude counting). Excluded
	// sustained counts suppressed_excluded and does NOT consume a 2/poll slot;
	// excluded healthy and out-of-batch series count nothing.
	series := []monitoringTimeSeries{
		sustainedSeries("p1", "us-central1", "c1", "dev-gpu-1", now, 5),
		sustainedSeries("p1", "us-east1", "c1", "dev-gpu-unwatched-loc", now, 5),
		sustainedSeries("p1", "us-central1", "c-unknown", "dev-gpu-unknown", now, 5),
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
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-east1", cccAlertOutcomeSuppressedExcluded)); got != 0 {
		t.Errorf("unwatched location suppressed_excluded = %v, want 0", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c-unknown", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 0 {
		t.Errorf("unknown cluster suppressed_excluded = %v, want 0", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
		t.Errorf("detected_dry_run = %v, want 2 (excluded class must not burn per-poll slot)", got)
	}
	if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 0 {
		t.Errorf("suppressed_cap = %v, want 0", got)
	}
	if _, exists := w.ensureDetector().Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "dev-gpu-1"}); exists {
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
	det := w.ensureDetector()
	det.mu.Lock()
	det.episodes[coolKey] = &cccEpisode{CooldownUntil: now.Add(2 * time.Hour)}
	det.mu.Unlock()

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
		ep, ok := det.Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: name})
		if !ok {
			t.Fatalf("episode %s missing", name)
		}
		if !ep.LastAlertAt.IsZero() {
			t.Errorf("episode %s LastAlertAt = %v, want zero in metrics-only PR", name, ep.LastAlertAt)
		}
	}

	// Verify DroppedCap also counts as suppressed_cap when store is full of
	// active alerted episodes.
	w.detectorMu.Lock()
	w.detector = newCCCDetector(cccDetectorConfig{MaxEpisodes: 1, Now: w.clock, IsBackedOff: w.isDryRunEpisodeCounted})
	w.detectorMu.Unlock()
	heldAlertedKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "already-alerted"}
	det = w.ensureDetector()
	det.mu.Lock()
	det.episodes[heldAlertedKey] = &cccEpisode{
		FirstUnhealthyAt: now.Add(-10 * time.Minute),
		LastAlertAt:      now.Add(-5 * time.Minute),
	}
	det.mu.Unlock()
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
	for _, forbidden := range []string{`outcome="emitted"`, `outcome="cleared"`, `pinned_cluster`} {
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
		{name: "double fractional 0.5 rounds up", val: monitoringTypedValue{DoubleValue: json.RawMessage(`0.5`)}, want: 1, wantOK: true},
		{name: "double fractional 0.99 rounds up", val: monitoringTypedValue{DoubleValue: json.RawMessage(`0.99`)}, want: 1, wantOK: true},
		{name: "double 1.0 exact", val: monitoringTypedValue{DoubleValue: json.RawMessage(`1.0`)}, want: 1, wantOK: true},
		{name: "double zero", val: monitoringTypedValue{DoubleValue: json.RawMessage(`0.0`)}, want: 0, wantOK: true},
		{name: "double max representable int64 accepted", val: monitoringTypedValue{DoubleValue: json.RawMessage(`9223372036854774784`)}, want: 9223372036854774784, wantOK: true},
		{name: "double 2^63 rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`9223372036854775808`)}, wantOK: false},
		{name: "double min int64 accepted", val: monitoringTypedValue{DoubleValue: json.RawMessage(`-9223372036854775808`)}, want: -9223372036854775808, wantOK: true},
		{name: "double below min int64 rejected", val: monitoringTypedValue{DoubleValue: json.RawMessage(`-9223372036854777856`)}, wantOK: false},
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
	w.persistPath = persistPath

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

func TestCCCWatchDefaultOffWritesNoStateFile(t *testing.T) {
	logs := captureLog(t)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	var hits atomic.Int32
	w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
	}), clusters, "")

	// 1. Default off (missing config file and explicit false) must not create
	// ccc-episodes.json on disk, even when persistPath is configured.
	writableState := filepath.Join(dir, "state", cccEpisodesFilename)
	if err := os.MkdirAll(filepath.Dir(writableState), 0o700); err != nil {
		t.Fatalf("mkdir state: %v", err)
	}
	w.persistPath = writableState
	w.configFile = filepath.Join(dir, "missing-ccc-watch.json")
	w.poll(context.Background())
	if _, err := os.Stat(writableState); !os.IsNotExist(err) {
		t.Fatalf("missing config created state file: err=%v", err)
	}

	offCfg := writeTempJSON(t, dir, "off-ccc-watch.json", `{"capacityMetricsEnabled":false}`+"\n")
	w.configFile = offCfg
	w.poll(context.Background())
	if _, err := os.Stat(writableState); !os.IsNotExist(err) {
		t.Fatalf("explicit false config created state file: err=%v", err)
	}

	// 2. Unwritable persist directory while off must log zero errors and emit zero metrics.
	blocker := filepath.Join(dir, "unwritable-off")
	if err := os.WriteFile(blocker, []byte("file"), 0o600); err != nil {
		t.Fatalf("create blocker: %v", err)
	}
	offW := newCCCWatcher(cccWatcherConfig{
		clusters:    func() []targetCluster { return clusters },
		metrics:     newMetrics(),
		configFile:  offCfg,
		holdFile:    w.holdFile,
		persistPath: filepath.Join(blocker, cccEpisodesFilename),
	})
	offW.poll(context.Background())
	if hits.Load() != 0 {
		t.Errorf("off watcher made %d HTTP calls, want 0", hits.Load())
	}
	if logs.String() != "" {
		t.Errorf("default-off watcher logged unexpectedly:\n%s", logs.String())
	}
	if got := testutil.ToFloat64(offW.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != 0 {
		t.Errorf("default-off error metric = %v, want 0", got)
	}

	// 3. Once opted in, the first enabled poll lazily initializes the detector
	// and writes ccc-episodes.json.
	writeTempJSON(t, dir, "off-ccc-watch.json", `{"capacityMetricsEnabled":true}`+"\n")
	w.poll(context.Background())
	if hits.Load() != 1 {
		t.Fatalf("enabled watcher made %d HTTP calls, want 1", hits.Load())
	}
	if _, err := os.Stat(writableState); err != nil {
		t.Fatalf("enabled watcher did not initialize state file: %v", err)
	}
}

func TestCCCWatchHoldProjectNumberAndSameNameLocationParity(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)

	// 1. Two clusters with the SAME name in different locations, holding only
	// us-central1: us-east1 must still be polled and clear, while us-central1
	// stays active with HealthyTicks == 0.
	t.Run("same-name-different-location-only-held-preserved", func(t *testing.T) {
		clusters := []targetCluster{
			{Name: "shared", ProjectID: "p1", Location: "us-central1"},
			{Name: "shared", ProjectID: "p1", Location: "us-east1"},
		}
		var mu sync.Mutex
		var respSeries []monitoringTimeSeries
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			mu.Lock()
			series := append([]monitoringTimeSeries(nil), respSeries...)
			mu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		cur := now
		w.now = func() time.Time { return cur }

		mu.Lock()
		respSeries = []monitoringTimeSeries{
			sustainedSeries("p1", "us-central1", "shared", "gpu-a", cur, 2),
			sustainedSeries("p1", "us-east1", "shared", "gpu-b", cur, 2),
		}
		mu.Unlock()
		w.poll(context.Background())

		kHeld := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "shared", EntityName: "gpu-a"}
		kUnheld := cccEpisodeKey{Project: "p1", Location: "us-east1", Cluster: "shared", EntityName: "gpu-b"}
		if _, ok := w.ensureDetector().Episode(kHeld); !ok {
			t.Fatal("missing seeded episode on held location")
		}
		if _, ok := w.ensureDetector().Episode(kUnheld); !ok {
			t.Fatal("missing seeded episode on unheld location")
		}

		mu.Lock()
		respSeries = nil
		mu.Unlock()
		w.holdFile = writeTempJSON(t, dir, "hold-central.json",
			`{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"shared"}]}`+"\n")
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if ep, ok := w.ensureDetector().Episode(kHeld); !ok || !ep.active() || ep.HealthyTicks != 0 {
			t.Errorf("held us-central1/shared altered: ok=%v ep=%+v", ok, ep)
		}
		if _, ok := w.ensureDetector().Episode(kUnheld); ok {
			t.Errorf("unheld us-east1/shared did not clear after 2 healthy polls")
		}
	})

	// 2. hold.clusters entry with all-digit projectId holds (location, cluster)
	// in any project, without holding the same cluster name in another location.
	t.Run("hold-entry-project-number-matches-any-project", func(t *testing.T) {
		clusters := []targetCluster{
			{Name: "c1", ProjectID: "my-proj", Location: "us-central1"},
			{Name: "c1", ProjectID: "my-proj", Location: "us-east1"},
		}
		var mu sync.Mutex
		var respSeries []monitoringTimeSeries
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			mu.Lock()
			series := append([]monitoringTimeSeries(nil), respSeries...)
			mu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		cur := now
		w.now = func() time.Time { return cur }

		mu.Lock()
		respSeries = []monitoringTimeSeries{
			sustainedSeries("my-proj", "us-central1", "c1", "gpu-central", cur, 2),
			sustainedSeries("my-proj", "us-east1", "c1", "gpu-east", cur, 2),
		}
		mu.Unlock()
		w.poll(context.Background())

		mu.Lock()
		respSeries = nil
		mu.Unlock()
		w.holdFile = writeTempJSON(t, dir, "hold-num.json",
			`{"clusters":[{"projectId":"123456789012","location":"us-central1","clusterName":"c1"}]}`+"\n")
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		kCentral := cccEpisodeKey{Project: "my-proj", Location: "us-central1", Cluster: "c1", EntityName: "gpu-central"}
		kEast := cccEpisodeKey{Project: "my-proj", Location: "us-east1", Cluster: "c1", EntityName: "gpu-east"}
		if ep, ok := w.ensureDetector().Episode(kCentral); !ok || !ep.active() || ep.HealthyTicks != 0 {
			t.Errorf("cluster held by project number altered: ok=%v ep=%+v", ok, ep)
		}
		if _, ok := w.ensureDetector().Episode(kEast); ok {
			t.Errorf("different-location cluster did not clear")
		}
	})

	// 3. Target cluster whose ProjectID is all digits fails closed whenever
	// hold.clusters is non-empty, and polls normally when hold.clusters is empty.
	t.Run("target-project-number-fails-closed-when-holds-nonempty", func(t *testing.T) {
		clusters := []targetCluster{
			{Name: "c1", ProjectID: "123456789012", Location: "us-central1"},
		}
		var mu sync.Mutex
		var hits atomic.Int32
		var respSeries []monitoringTimeSeries
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			hits.Add(1)
			mu.Lock()
			series := append([]monitoringTimeSeries(nil), respSeries...)
			mu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		cur := now
		w.now = func() time.Time { return cur }

		// Empty hold.clusters: numeric-project target polls normally.
		mu.Lock()
		respSeries = []monitoringTimeSeries{
			sustainedSeries("123456789012", "us-central1", "c1", "gpu-num", cur, 2),
		}
		mu.Unlock()
		w.poll(context.Background())
		if hits.Load() != 1 {
			t.Fatalf("empty hold hits = %d, want 1", hits.Load())
		}

		// Non-empty hold.clusters naming an unrelated cluster: numeric-project
		// target fails closed (0 HTTP calls, episode preserved).
		mu.Lock()
		respSeries = nil
		mu.Unlock()
		w.holdFile = writeTempJSON(t, dir, "hold-other.json",
			`{"clusters":[{"projectId":"other-proj","location":"europe-west1","clusterName":"other"}]}`+"\n")
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if hits.Load() != 1 {
			t.Fatalf("numeric-project target still polled while hold.clusters non-empty: hits=%d", hits.Load())
		}
		kNum := cccEpisodeKey{Project: "123456789012", Location: "us-central1", Cluster: "c1", EntityName: "gpu-num"}
		if ep, ok := w.ensureDetector().Episode(kNum); !ok || !ep.active() || ep.HealthyTicks != 0 {
			t.Errorf("numeric-project held episode altered: ok=%v ep=%+v", ok, ep)
		}
	})
}

func TestCCCWatchUndecodablePointsFailBatchAndPreserveEpisodes(t *testing.T) {
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	epKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	badPointSeries := func(pt monitoringPoint) monitoringTimeSeries {
		return monitoringTimeSeries{
			Resource: monitoringResource{
				Type: cccResourceTypeK8sEntity,
				Labels: map[string]string{
					cccResourceLabelProject:    "p1",
					cccResourceLabelLocation:   "us-central1",
					cccResourceLabelCluster:    "c1",
					cccResourceLabelEntityName: "gpu-class",
				},
			},
			Points: []monitoringPoint{pt},
		}
	}

	cases := []struct {
		name  string
		point monitoringPoint
	}{
		{
			name: "int64Value overflow",
			point: monitoringPoint{
				Interval: monitoringTimeInterval{EndTime: now.Add(5 * time.Minute).Format(time.RFC3339)},
				Value:    monitoringTypedValue{Int64Value: json.RawMessage(`"9223372036854775808"`)},
			},
		},
		{
			name: "doubleValue 1e30 overflow",
			point: monitoringPoint{
				Interval: monitoringTimeInterval{EndTime: now.Add(5 * time.Minute).Format(time.RFC3339)},
				Value:    monitoringTypedValue{DoubleValue: json.RawMessage(`1e30`)},
			},
		},
		{
			name: "doubleValue 2^63 boundary overflow",
			point: monitoringPoint{
				Interval: monitoringTimeInterval{EndTime: now.Add(5 * time.Minute).Format(time.RFC3339)},
				Value:    monitoringTypedValue{DoubleValue: json.RawMessage(`9223372036854775808`)},
			},
		},
		{
			name: "unparsable endTime",
			point: monitoringPoint{
				Interval: monitoringTimeInterval{EndTime: "not-a-timestamp"},
				Value:    monitoringTypedValue{Int64Value: json.RawMessage(`"3"`)},
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captureLog(t)
			var seeded atomic.Bool
			w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
				if !seeded.Swap(true) {
					_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
						TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 2)},
					})
					return
				}
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries: []monitoringTimeSeries{badPointSeries(tc.point)},
				})
			}), clusters, "")
			cur := now
			w.now = func() time.Time { return cur }

			w.poll(context.Background())
			for range 2 {
				cur = cur.Add(5 * time.Minute)
				w.poll(context.Background())
			}
			if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeOK)); got != 1 {
				t.Errorf("%s: ok polls = %v, want 1 (seed only)", tc.name, got)
			}
			if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeError)); got != 2 {
				t.Errorf("%s: error polls = %v, want 2", tc.name, got)
			}
			if ep, ok := w.ensureDetector().Episode(epKey); !ok || !ep.active() || ep.HealthyTicks != 0 {
				t.Errorf("%s: undecodable point altered open episode: ok=%v ep=%+v", tc.name, ok, ep)
			}
		})
	}
}

func TestCCCWatchDryRunDeduplicatesPerEpisodeAcrossPolls(t *testing.T) {
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}

	// 1. 3 unchanged simultaneous incidents over 12 polls (1 hour): Poll 1 caps at
	// 2/poll (detected_dry_run=2, suppressed_cap=1), Poll 2 counts the 3rd
	// (detected_dry_run=3, suppressed_cap=1), Polls 3..12 emit 0 additional
	// detected_dry_run or suppressed_cap.
	t.Run("three-simultaneous-incidents-over-12-polls", func(t *testing.T) {
		captureLog(t)
		cur := now
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
				TimeSeries: []monitoringTimeSeries{
					sustainedSeries("p1", "us-central1", "c1", "cls-1", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "cls-2", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "cls-3", cur, 2),
				},
			})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		for i := range 12 {
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 3 {
			t.Errorf("detected_dry_run over 12 polls = %v, want 3", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 1 {
			t.Errorf("suppressed_cap over 12 polls = %v, want 1 (Poll 1 deferral only)", got)
		}
		for _, name := range []string{"cls-1", "cls-2", "cls-3"} {
			ep, ok := w.ensureDetector().Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: name})
			if !ok || !ep.LastAlertAt.IsZero() {
				t.Errorf("episode %s: ok=%v LastAlertAt=%v, want active with zero LastAlertAt", name, ok, ep.LastAlertAt)
			}
		}
	})

	// 2. Staggered 3 unchanged incidents (2 on Poll 1, 3rd on Poll 2) across 12
	// polls emit detected_dry_run=3 and suppressed_cap=0.
	t.Run("staggered-three-incidents-zero-suppressed-cap", func(t *testing.T) {
		captureLog(t)
		cur := now
		var pollNum atomic.Int32
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			series := []monitoringTimeSeries{
				sustainedSeries("p1", "us-central1", "c1", "cls-1", cur, 2),
				sustainedSeries("p1", "us-central1", "c1", "cls-2", cur, 2),
			}
			if pollNum.Load() >= 2 {
				series = append(series, sustainedSeries("p1", "us-central1", "c1", "cls-3", cur, 2))
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		for i := range 12 {
			pollNum.Store(int32(i + 1))
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 3 {
			t.Errorf("detected_dry_run = %v, want 3", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 0 {
			t.Errorf("suppressed_cap = %v, want 0", got)
		}
	})

	// 3. Clearing an episode prunes it from dryRunCounted; re-sticking opens a
	// new episode with a new FirstUnhealthyAt and counts once more.
	t.Run("clear-prunes-dedup-and-restick-counts-again", func(t *testing.T) {
		captureLog(t)
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-1", cur, 2)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		// Stuck for 3 polls -> counted once.
		for i := range 3 {
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("after 3 stuck polls: detected_dry_run = %v, want 1", got)
		}

		// 2 healthy polls clear the episode, increment cleared_dry_run, and prune dryRunCounted.
		stuck.Store(false)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("after clear: cleared_dry_run = %v, want 1", got)
		}
		w.dryRunMu.Lock()
		remaining := len(w.dryRunCounted)
		w.dryRunMu.Unlock()
		if remaining != 0 {
			t.Fatalf("dryRunCounted len after clear = %d, want 0", remaining)
		}

		// Re-stick -> new episode counted once across 2 polls.
		stuck.Store(true)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Errorf("after clear + re-stick: detected_dry_run = %v, want 2", got)
		}
	})

	// 4. Dry-run marker stays strictly in memory and separate from persisted
	// LastAlertAt: an open episode counted in dry-run persists with zero
	// LastAlertAt and is still selected when switching to live alerting.
	t.Run("dry-run-marker-never-suppresses-live-alerting", func(t *testing.T) {
		captureLog(t)
		cur := now
		k1 := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-live-upgrade"}
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
				TimeSeries: []monitoringTimeSeries{
					sustainedSeries("p1", "us-central1", "c1", "cls-live-upgrade", cur, 4),
				},
			})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		persistPath := filepath.Join(dir, cccEpisodesFilename)
		w.persistPath = persistPath

		// Poll twice in dry-run mode -> detected_dry_run == 1, persisted state has
		// original FirstUnhealthyAt and zero LastAlertAt.
		for i := range 2 {
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("dry-run detected_dry_run = %v, want 1", got)
		}

		// Simulate switching to live alerting: fresh detector loaded from the same
		// ccc-episodes.json with no dry-run suppression callback.
		cur = cur.Add(5 * time.Minute)
		liveDetector := newCCCDetector(cccDetectorConfig{
			PersistPath: persistPath,
			Now:         func() time.Time { return cur },
		})
		ep, ok := liveDetector.Episode(k1)
		if !ok || !ep.active() {
			t.Fatalf("reloaded episode missing or inactive: ok=%v ep=%+v", ok, ep)
		}
		if !ep.FirstUnhealthyAt.Equal(now) {
			t.Errorf("reloaded FirstUnhealthyAt = %v, want %v", ep.FirstUnhealthyAt, now)
		}
		if !ep.LastAlertAt.IsZero() {
			t.Fatalf("dry-run unexpectedly wrote LastAlertAt=%v into persisted state", ep.LastAlertAt)
		}
		if !ep.CooldownUntil.IsZero() {
			t.Fatalf("dry-run unexpectedly wrote CooldownUntil=%v into persisted state", ep.CooldownUntil)
		}

		dec, err := liveDetector.Evaluate([]cccPollBatch{{
			Clusters: []cccClusterKey{{Project: "p1", Location: "us-central1", Cluster: "c1"}},
			Status:   cccReadComplete,
			Points:   cccSustainedPoints(k1, cur),
		}})
		if err != nil {
			t.Fatalf("live Evaluate: %v", err)
		}
		if len(dec.Candidates) != 1 || dec.Candidates[0].Key != k1 || !dec.Candidates[0].FirstUnhealthyAt.Equal(now) {
			t.Fatalf("live Candidates = %+v, want single candidate for %v with FirstUnhealthyAt=%v", dec.Candidates, k1, now)
		}
		if len(dec.SuppressedCooldown) != 0 {
			t.Errorf("live SuppressedCooldown = %v, want empty", dec.SuppressedCooldown)
		}
	})

	// 5. 5 simultaneous new episodes exceed the 2/poll cap: Poll 1 caps at 2
	// with 3 in suppressed_cap, draining all 5 by Poll 3 with 0 excess after.
	t.Run("five-simultaneous-new-episodes-cap-excess", func(t *testing.T) {
		captureLog(t)
		cur := now
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			series := make([]monitoringTimeSeries, 0, 5)
			for i := range 5 {
				series = append(series, sustainedSeries("p1", "us-central1", "c1", fmt.Sprintf("cls-%d", i), cur, 2))
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		// Poll 1: 2 detected, 3 capped.
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 2", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 3 {
			t.Fatalf("poll 1 suppressed_cap = %v, want 3", got)
		}
		// Polls 2..6: remaining 3 drain (2 on poll 2 with 1 capped, 1 on poll 3),
		// then steady-state polls 4..6 emit 0 more.
		for range 5 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 5 {
			t.Errorf("final detected_dry_run = %v, want 5", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 4 {
			t.Errorf("final suppressed_cap = %v, want 4", got)
		}
	})
}

func TestCCCWatchMidPollContextCancel(t *testing.T) {
	captureLog(t)
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
	epKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "gpu-class"}

	var seeded atomic.Bool
	var cancelMu sync.Mutex
	var cancelPoll context.CancelFunc

	w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if !seeded.Swap(true) {
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
				TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-class", now, 2)},
			})
			return
		}
		cancelMu.Lock()
		fn := cancelPoll
		cancelMu.Unlock()
		if fn != nil {
			fn()
		}
		<-r.Context().Done()
	}), clusters, "")
	cur := now
	w.now = func() time.Time { return cur }

	// Seed active episode.
	w.poll(context.Background())
	if _, ok := w.ensureDetector().Episode(epKey); !ok {
		t.Fatal("failed to seed episode")
	}

	// Cancel context mid-poll and ensure poll returns cleanly without recording
	// empty-label metrics or altering open episodes.
	ctx, cancel := context.WithCancel(context.Background())
	cancelMu.Lock()
	cancelPoll = cancel
	cancelMu.Unlock()
	cur = cur.Add(5 * time.Minute)
	done := make(chan struct{})
	go func() {
		defer close(done)
		w.poll(ctx)
	}()
	timer := time.NewTimer(30 * time.Second)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		cancel()
		t.Fatal("timed out waiting for cancelled poll to return")
	}

	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", "")); got != 0 {
		t.Errorf("empty-label cccPolls = %v, want 0 after mid-poll cancel", got)
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeError)); got != 0 {
		t.Errorf("error cccPolls = %v, want 0 after mid-poll cancel", got)
	}
	if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeOK)); got != 1 {
		t.Errorf("ok cccPolls = %v, want 1 (seed only)", got)
	}
	if ep, ok := w.ensureDetector().Episode(epKey); !ok || !ep.active() || ep.HealthyTicks != 0 {
		t.Errorf("cancelled poll altered episode: ok=%v ep=%+v", ok, ep)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

func TestCCCWatchCallTimeoutSetsRequestDeadline(t *testing.T) {
	captureLog(t)
	clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}

	// 1. Outgoing Monitoring request carries a bounded context deadline matching
	// both custom callTimeout and the 30s default when callTimeout == 0.
	for _, tc := range []struct {
		name        string
		callTimeout time.Duration
		wantMax     time.Duration
	}{
		{name: "custom 5s timeout", callTimeout: 5 * time.Second, wantMax: 5 * time.Second},
		{name: "default 30s timeout", callTimeout: 0, wantMax: 30 * time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var gotHasDeadline bool
			var gotRemaining time.Duration
			w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
			}), clusters, "")
			w.callTimeout = tc.callTimeout
			w.httpClient = &http.Client{
				Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
					dl, ok := req.Context().Deadline()
					gotHasDeadline = ok
					if ok {
						gotRemaining = time.Until(dl)
					}
					return http.DefaultTransport.RoundTrip(req)
				}),
			}
			w.poll(context.Background())
			if !gotHasDeadline {
				t.Fatalf("%s: outgoing Monitoring request had no context deadline", tc.name)
			}
			if gotRemaining <= 0 || gotRemaining > tc.wantMax {
				t.Errorf("%s: request deadline remaining = %v, want in (0, %v]", tc.name, gotRemaining, tc.wantMax)
			}
		})
	}

	// 2. A hung handler times out on callTimeout and records outcome="error".
	t.Run("hung-handler-times-out", func(t *testing.T) {
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			<-r.Context().Done()
		}), clusters, "")
		w.callTimeout = 50 * time.Millisecond
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		w.poll(ctx)
		if ctx.Err() != nil {
			t.Fatalf("call did not time out on callTimeout (parent ctx expired: %v)", ctx.Err())
		}
		if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("p1", cccPollOutcomeError)); got != 1 {
			t.Errorf("timed-out call error metric = %v, want 1", got)
		}
	})
}

func TestCCCWatchLoopInitialAndTickerPolls(t *testing.T) {
	captureLog(t)

	// 1. Deterministic channel-driven loop: initial poll fires before any tick,
	// ticker fires poll 2, and context cancel stops the loop cleanly.
	t.Run("channel-driven-initial-and-tick", func(t *testing.T) {
		polled := make(chan int, 4)
		var count atomic.Int32
		ticks := make(chan time.Time)
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan struct{})
		go func() {
			defer close(done)
			runCCCWatchLoopOn(ctx, func(context.Context) {
				polled <- int(count.Add(1))
			}, ticks)
		}()

		timer := time.NewTimer(30 * time.Second)
		defer timer.Stop()
		select {
		case n := <-polled:
			if n != 1 {
				t.Fatalf("first poll count = %d, want 1", n)
			}
		case <-timer.C:
			cancel()
			t.Fatal("timed out waiting for initial poll")
		}

		ticks <- time.Now()
		select {
		case n := <-polled:
			if n != 2 {
				t.Fatalf("second poll count = %d, want 2", n)
			}
		case <-timer.C:
			cancel()
			t.Fatal("timed out waiting for ticker poll")
		}

		cancel()
		select {
		case <-done:
		case <-timer.C:
			t.Fatal("timed out waiting for loop exit")
		}
	})

	// 2. Real runCCCWatchLoop invokes w.poll immediately on startup (even with
	// 1h interval) and again on ticker firing.
	t.Run("real-loop-initial-and-ticker", func(t *testing.T) {
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		polled := make(chan struct{}, 16)
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			select {
			case polled <- struct{}{}:
			default:
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
		}), clusters, "")

		// 1h interval proves initial poll runs immediately without waiting for tick.
		ctx1, cancel1 := context.WithCancel(context.Background())
		done1 := make(chan struct{})
		go func() {
			defer close(done1)
			runCCCWatchLoop(ctx1, w, time.Hour)
		}()
		timer := time.NewTimer(30 * time.Second)
		defer timer.Stop()
		select {
		case <-polled:
		case <-timer.C:
			cancel1()
			t.Fatal("timed out waiting for initial runCCCWatchLoop poll")
		}
		cancel1()
		select {
		case <-done1:
		case <-timer.C:
			t.Fatal("timed out waiting for 1h runCCCWatchLoop exit")
		}

		// Short ticker interval proves subsequent ticker polls execute too.
		ctx2, cancel2 := context.WithCancel(context.Background())
		done2 := make(chan struct{})
		go func() {
			defer close(done2)
			runCCCWatchLoop(ctx2, w, 10*time.Millisecond)
		}()
		for i := range 2 {
			select {
			case <-polled:
			case <-timer.C:
				cancel2()
				t.Fatalf("timed out waiting for poll %d in runCCCWatchLoop", i+1)
			}
		}
		cancel2()
		select {
		case <-done2:
		case <-timer.C:
			t.Fatal("timed out waiting for ticker runCCCWatchLoop exit")
		}
	})
}

func TestCCCWatchWiringFromFlagsAndRealMain(t *testing.T) {
	t.Run("startCCCWatchIfEnabled-wires-every-field", func(t *testing.T) {
		captureLog(t)
		m := newMetrics()
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		rules := []alertExcludeRule{{Kind: "ComputeClass", Name: "dev-*"}}

		// Interval 0 disables the loop completely.
		var called bool
		started := startCCCWatchIfEnabled(
			context.Background(),
			&flags{cccWatchInterval: 0},
			func() []targetCluster { return clusters },
			func() []alertExcludeRule { return rules },
			m,
			func(context.Context, *cccWatcher, time.Duration) { called = true },
		)
		if started || called {
			t.Fatalf("interval=0: started=%v called=%v, want false, false", started, called)
		}

		// Non-dry-run wires configFile, holdFile, alertExclude, clusters, metrics,
		// interval, and persistPath derived from --dedup-persist.
		var gotW *cccWatcher
		var gotInterval time.Duration
		started = startCCCWatchIfEnabled(
			context.Background(),
			&flags{
				cccWatchInterval:   5 * time.Minute,
				cccWatchConfigFile: "/etc/kube-agents/event-watcher/ccc-watch.json",
				holdFile:           "/etc/kube-agents/hold/hold.json",
				dedupPersist:       "/var/lib/watcher/dedup.json",
				dryRun:             false,
			},
			func() []targetCluster { return clusters },
			func() []alertExcludeRule { return rules },
			m,
			func(_ context.Context, w *cccWatcher, interval time.Duration) {
				gotW = w
				gotInterval = interval
			},
		)
		if !started || gotW == nil {
			t.Fatalf("expected watcher to start, started=%v gotW=%v", started, gotW)
		}
		if gotInterval != 5*time.Minute {
			t.Errorf("interval = %v, want 5m", gotInterval)
		}
		if gotW.configFile != "/etc/kube-agents/event-watcher/ccc-watch.json" {
			t.Errorf("configFile = %q", gotW.configFile)
		}
		if gotW.holdFile != "/etc/kube-agents/hold/hold.json" {
			t.Errorf("holdFile = %q", gotW.holdFile)
		}
		if gotW.persistPath != "/var/lib/watcher/"+cccEpisodesFilename {
			t.Errorf("persistPath = %q, want /var/lib/watcher/%s", gotW.persistPath, cccEpisodesFilename)
		}
		if gotW.alertExclude == nil || len(gotW.alertExclude()) != 1 || gotW.alertExclude()[0].Name != "dev-*" {
			t.Errorf("alertExclude not wired properly (nil=%v)", gotW.alertExclude == nil)
		}
		if gotW.m != m {
			t.Errorf("metrics not wired to watcher")
		}
		if gotW.clusters == nil || len(gotW.clusters()) != 1 || gotW.clusters()[0].Name != "c1" {
			t.Errorf("clusters not wired properly")
		}

		// Dry-run clears persistPath so nothing writes to disk.
		var dryW *cccWatcher
		startCCCWatchIfEnabled(
			context.Background(),
			&flags{
				cccWatchInterval:   5 * time.Minute,
				cccWatchConfigFile: "/etc/ccc.json",
				holdFile:           "/etc/hold.json",
				dedupPersist:       "/var/lib/watcher/dedup.json",
				dryRun:             true,
			},
			func() []targetCluster { return clusters },
			func() []alertExcludeRule { return rules },
			m,
			func(_ context.Context, w *cccWatcher, _ time.Duration) { dryW = w },
		)
		if dryW == nil || dryW.persistPath != "" {
			t.Errorf("dry-run persistPath = %q, want empty", dryW.persistPath)
		}
	})

	// End-to-end realMain test: confirms realMain starts the CCC watch loop and
	// forwards --ccc-watch-config-file, --hold-file, and --alert-exclude to it.
	t.Run("realMain-starts-loop-and-honors-hold-file", func(t *testing.T) {
		logs := captureLog(t)
		stubGKE(t)

		dir := t.TempDir()
		profilesDir := filepath.Join(dir, "profiles")
		if err := os.MkdirAll(profilesDir, 0o700); err != nil {
			t.Fatalf("mkdir profiles: %v", err)
		}
		writeClusterProfile(t, profilesDir, "cluster-projA-prod-us-central1", "projA", "prod", "us-central1")
		writeClusterProfile(t, profilesDir, "cluster-projA-held-us-central1", "projA", "held", "us-central1")

		tokPath := writeTempJSON(t, dir, "token", "watcher-tok\n")
		cfgPath := writeTempJSON(t, dir, "ccc-watch.json", `{"capacityMetricsEnabled":true}`+"\n")
		holdPath := writeTempJSON(t, dir, "hold.json",
			`{"clusters":[{"projectId":"projA","location":"us-central1","clusterName":"held"}]}`+"\n")

		gotFilterCh := make(chan string, 4)
		brokerSrv := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			if strings.Contains(r.URL.Path, "/timeSeries") {
				select {
				case gotFilterCh <- r.URL.Query().Get(cccQueryParamFilter):
				default:
				}
				nowUTC := time.Now().UTC()
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries: []monitoringTimeSeries{
						sustainedSeries("projA", "us-central1", "prod", "dev-excluded", nowUTC, 3),
						sustainedSeries("projA", "us-central1", "prod", "prod-stuck", nowUTC, 3),
					},
				})
				return
			}
			rw.WriteHeader(http.StatusNotFound)
		}))
		defer brokerSrv.Close()

		t.Setenv("WATCHER_BROKER_URL", brokerSrv.URL)
		t.Setenv("WATCHER_BROKER_TOKEN_FILE", tokPath)

		sigs := make(chan os.Signal, 1)
		signal.Notify(sigs, syscall.SIGTERM)
		t.Cleanup(func() { signal.Stop(sigs) })

		var termOnce sync.Once
		sendSIGTERM := func() { termOnce.Do(func() { _ = syscall.Kill(os.Getpid(), syscall.SIGTERM) }) }

		var mainErr error
		done := make(chan struct{})
		go func() {
			defer close(done)
			mainErr = realMain([]string{
				"--dry-run",
				"--profiles-dir", profilesDir,
				"--fleet-shape-interval", "0",
				"--ccc-watch-interval", time.Hour.String(),
				"--ccc-watch-config-file", cfgPath,
				"--hold-file", holdPath,
				"--alert-exclude", `[{"kind":"ComputeClass","name":"dev-*"}]`,
			})
		}()
		t.Cleanup(func() {
			select {
			case <-done:
			default:
				sendSIGTERM()
				<-done
			}
		})

		timer := time.NewTimer(30 * time.Second)
		defer timer.Stop()
		var filter string
		select {
		case filter = <-gotFilterCh:
		case <-timer.C:
			sendSIGTERM()
			<-done
			t.Fatal("timed out waiting for realMain CCC watch loop to poll Monitoring")
		}
		if !strings.Contains(filter, `cluster_name="prod"`) || strings.Contains(filter, `"held"`) {
			t.Errorf("realMain Monitoring filter = %q; want only unheld cluster prod", filter)
		}

		// Wait for the poll to finish processing the sustained response.
		logDeadline := time.Now().Add(30 * time.Second)
		for !strings.Contains(logs.String(), `detected sustained ComputeClass stockout "prod-stuck"`) {
			if time.Now().After(logDeadline) {
				sendSIGTERM()
				<-done
				t.Fatalf("timed out waiting for prod-stuck detection log:\n%s", logs.String())
			}
			time.Sleep(5 * time.Millisecond)
		}
		if strings.Contains(logs.String(), `detected sustained ComputeClass stockout "dev-excluded"`) {
			t.Errorf("realMain did not honor --alert-exclude for ComputeClass:\n%s", logs.String())
		}

		sendSIGTERM()
		select {
		case <-done:
			if mainErr != nil {
				t.Fatalf("realMain: %v", mainErr)
			}
		case <-timer.C:
			t.Fatal("realMain did not exit after SIGTERM")
		}
	})
}

func TestCCCWatchClearedDryRunAndPerPollSuppressed(t *testing.T) {
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)

	// 1. Detected then cleared gives 1 detected_dry_run and 1 cleared_dry_run;
	// further healthy polls do not re-increment cleared_dry_run.
	t.Run("detected-then-cleared-gives-1-and-1", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-a", cur, 3)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("detected_dry_run = %v, want 1", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("cleared_dry_run before clear = %v, want 0", got)
		}

		// 3 consecutive healthy polls: clears on poll 2 (1), stays 1 on poll 3.
		stuck.Store(false)
		for range 3 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Errorf("detected_dry_run = %v, want 1", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Errorf("cleared_dry_run = %v, want 1", got)
		}
	})

	// 2. Opened-but-never-detected then cleared gives 0 detected_dry_run and 0
	// cleared_dry_run (both for cap-deferred episodes and cooldown-suppressed ones).
	t.Run("opened-but-never-detected-then-cleared-gives-0-and-0", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{
			{Name: "c1", ProjectID: "p1", Location: "us-central1"},
			{Name: "c2", ProjectID: "p1", Location: "us-central1"},
		}
		cur := now
		var phase atomic.Int32 // 0 = seed 2 on c1 + 1 deferred on c2 + 1 cooldown on c2, 1 = healthy
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if phase.Load() == 0 {
				series = []monitoringTimeSeries{
					sustainedSeries("p1", "us-central1", "c1", "a-1", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "a-2", cur, 2),
					sustainedSeries("p1", "us-central1", "c2", "z-deferred", cur, 2),
					sustainedSeries("p1", "us-central1", "c2", "z-cooldown", cur, 2),
				}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		// Pre-seed z-cooldown in active cooldown so it opens without being selected.
		coolKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c2", EntityName: "z-cooldown"}
		det := w.ensureDetector()
		det.mu.Lock()
		det.episodes[coolKey] = &cccEpisode{CooldownUntil: cur.Add(2 * time.Hour)}
		det.mu.Unlock()

		// Poll 1: a-1 and a-2 on c1 take the 2/poll slots; z-deferred and z-cooldown on c2 are never detected.
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c2", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 0 {
			t.Fatalf("c2 detected_dry_run = %v, want 0", got)
		}
		if _, ok := det.Episode(cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c2", EntityName: "z-deferred"}); !ok {
			t.Fatal("expected z-deferred episode to be open before clearing")
		}

		// 2 healthy polls clear all episodes: c1 clears 2 (both detected), c2 clears 0 (neither detected).
		phase.Store(1)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 2 {
			t.Errorf("c1 cleared_dry_run = %v, want 2", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c2", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 0 {
			t.Errorf("c2 detected_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c2", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Errorf("c2 cleared_dry_run = %v, want 0 (never detected)", got)
		}
	})

	// 3. Watcher restart between detect and clear loses the in-memory marker, so
	// Process 2 does NOT increment cleared_dry_run (preserving cleared <= detected
	// within every watcher process).
	t.Run("restart-between-detect-and-clear-keeps-cleared-le-detected", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		handler := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-restart", cur, 2)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		})

		// Process 1 detects and persists episode to disk.
		w1, broker, dir := newTestCCCWatcherWithBroker(t, handler, clusters, "")
		persistPath := filepath.Join(dir, cccEpisodesFilename)
		w1.persistPath = persistPath
		w1.now = func() time.Time { return cur }
		w1.poll(context.Background())
		if got := testutil.ToFloat64(w1.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("process 1 detected_dry_run = %v, want 1", got)
		}

		// Process 2 starts fresh from the same persisted file with empty dryRunCounted
		// and observes 2 healthy polls that close the restored episode.
		stuck.Store(false)
		w2 := newCCCWatcher(cccWatcherConfig{
			clusters:    func() []targetCluster { return clusters },
			metrics:     newMetrics(),
			configFile:  w1.configFile,
			holdFile:    w1.holdFile,
			persistPath: persistPath,
		})
		w2.brokerFn = func() (*clusterprofiles.Broker, error) { return broker, nil }
		w2.now = func() time.Time { return cur }
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w2.poll(context.Background())
		}
		if got := testutil.ToFloat64(w2.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 0 {
			t.Errorf("process 2 detected_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w2.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Errorf("process 2 cleared_dry_run = %v, want 0 (must not exceed detected_dry_run after restart)", got)
		}
	})

	// 4. Hold, HTTP error, and truncated reads never increment cleared_dry_run.
	t.Run("hold-and-failed-reads-never-count-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var mode atomic.Int32 // 0 = seed, 1 = HTTP 500, 2 = truncated
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			switch mode.Load() {
			case 0:
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
					TimeSeries: []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "gpu-keep", cur, 2)},
				})
			case 1:
				rw.WriteHeader(http.StatusInternalServerError)
			case 2:
				_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{NextPageToken: "more"})
			}
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.maxPages = 2

		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("seed detected_dry_run = %v, want 1", got)
		}

		// 2 held polls.
		savedHold := w.holdFile
		w.holdFile = writeTempJSON(t, dir, "hold-all-clear.json", `{"all":true}`+"\n")
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		w.holdFile = savedHold

		// 2 failed reads (HTTP 500).
		mode.Store(1)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}

		// 2 truncated reads.
		mode.Store(2)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}

		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Errorf("cleared_dry_run after hold/error/truncated = %v, want 0", got)
		}
	})

	// 5. All suppressed_* outcomes (suppressed_excluded, suppressed_cooldown,
	// suppressed_cap on a full store) count per poll while the condition persists,
	// while detected_dry_run counts once per open episode.
	t.Run("suppressed-outcomes-count-per-poll", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
				TimeSeries: []monitoringTimeSeries{
					sustainedSeries("p1", "us-central1", "c1", "dev-excl", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "cool-cls", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "normal-cls", cur, 2),
				},
			})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.alertExclude = func() []alertExcludeRule {
			return []alertExcludeRule{{Kind: "ComputeClass", Name: "dev-*"}}
		}

		coolKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cool-cls"}
		det := w.ensureDetector()
		det.mu.Lock()
		det.episodes[coolKey] = &cccEpisode{CooldownUntil: cur.Add(4 * time.Hour)}
		det.mu.Unlock()

		for i := range 3 {
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Errorf("detected_dry_run over 3 polls = %v, want 1 (once per episode)", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 3 {
			t.Errorf("suppressed_excluded over 3 polls = %v, want 3 (per poll)", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCooldown)); got != 3 {
			t.Errorf("suppressed_cooldown over 3 polls = %v, want 3 (per poll)", got)
		}

		// DroppedCap on a store full of active alerted episodes also counts per poll.
		wCap, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{
				TimeSeries: []monitoringTimeSeries{
					sustainedSeries("p1", "us-central1", "c1", "alerted-cls", cur, 2),
					sustainedSeries("p1", "us-central1", "c1", "dropped-cls", cur, 2),
				},
			})
		}), clusters, "")
		wCap.now = func() time.Time { return cur }
		wCap.detectorMu.Lock()
		wCap.detector = newCCCDetector(cccDetectorConfig{MaxEpisodes: 1, Now: wCap.clock, IsBackedOff: wCap.isDryRunEpisodeCounted})
		wCap.detectorMu.Unlock()
		alertedKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "alerted-cls"}
		wCap.ensureDetector().mu.Lock()
		wCap.ensureDetector().episodes[alertedKey] = &cccEpisode{
			FirstUnhealthyAt: cur.Add(-10 * time.Minute),
			LastAlertAt:      cur.Add(-5 * time.Minute),
		}
		wCap.ensureDetector().mu.Unlock()
		for i := range 3 {
			if i > 0 {
				cur = cur.Add(5 * time.Minute)
			}
			wCap.poll(context.Background())
		}
		if got := testutil.ToFloat64(wCap.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 3 {
			t.Errorf("suppressed_cap (DroppedCap) over 3 polls = %v, want 3 (per poll)", got)
		}
	})

	// 6. Eviction at episode cap prunes dryRunCounted without emitting cleared_dry_run.
	t.Run("eviction-prunes-dry-run-marker-without-counting-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var phase atomic.Int32
		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if phase.Load() == 0 {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-old", cur, 2)}
			} else {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-new", cur, 2)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.detectorMu.Lock()
		w.detector = newCCCDetector(cccDetectorConfig{MaxEpisodes: 1, Now: w.clock, IsBackedOff: w.isDryRunEpisodeCounted})
		w.detectorMu.Unlock()

		// Poll 1: cls-old detected -> dryRunCounted has cls-old.
		w.poll(context.Background())
		oldKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-old"}
		w.dryRunMu.Lock()
		_, hasOld := w.dryRunCounted[oldKey]
		w.dryRunMu.Unlock()
		if !hasOld {
			t.Fatal("expected cls-old in dryRunCounted after poll 1")
		}

		// Poll 2: cls-old gets 1 absent tick (not cleared) and is evicted by cls-new.
		phase.Store(1)
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Errorf("cleared_dry_run after eviction = %v, want 0", got)
		}
		w.dryRunMu.Lock()
		_, stillHasOld := w.dryRunCounted[oldKey]
		w.dryRunMu.Unlock()
		if stillHasOld {
			t.Errorf("evicted cls-old was not pruned from dryRunCounted")
		}
	})

	// 7. Failed Persist() on clear ticks defers cleared_dry_run until persistence
	// succeeds without losing clears, emitting on failing polls, or miscounting
	// evictions or uncounted episodes.
	t.Run("failed-persist-defers-cleared-dry-run-across-polls-and-hold-all", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now

		var seriesMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		setSeries := func(s []monitoringTimeSeries) {
			seriesMu.Lock()
			currentSeries = s
			seriesMu.Unlock()
		}

		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			seriesMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			seriesMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-dir")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatalf("mkdir stateDir: %v", err)
		}
		persistPath := filepath.Join(stateDir, cccEpisodesFilename)
		w.persistPath = persistPath

		breakPersist := func(t *testing.T) {
			t.Helper()
			if err := os.RemoveAll(stateDir); err != nil {
				t.Fatalf("remove stateDir: %v", err)
			}
			if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
				t.Fatalf("create blocker: %v", err)
			}
		}
		restorePersist := func(t *testing.T) {
			t.Helper()
			if err := os.Remove(stateDir); err != nil {
				t.Fatalf("remove blocker: %v", err)
			}
			if err := os.MkdirAll(stateDir, 0o700); err != nil {
				t.Fatalf("recreate stateDir: %v", err)
			}
		}

		// Poll 1 (persist OK): cls-a and cls-b are sustained -> both counted
		// (detected_dry_run=2); cls-c is cap-deferred (maxCCCAlertsPerPoll=2),
		// so cls-c is open in detector memory but NOT in dryRunCounted.
		setSeries([]monitoringTimeSeries{
			sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
			sustainedSeries("p1", "us-central1", "c1", "cls-b", cur, 2),
			sustainedSeries("p1", "us-central1", "c1", "cls-c", cur, 2),
		})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 2", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedCap)); got != 1 {
			t.Fatalf("poll 1 suppressed_cap = %v, want 1 (cls-c deferred)", got)
		}
		clsCKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-c"}
		if ep, ok := w.getDetector().Episode(clsCKey); !ok || !ep.active() {
			t.Fatalf("poll 1 cls-c episode active=%v ok=%v, want active open uncounted episode", ep.active(), ok)
		}

		// Break persistence before any clear happens.
		breakPersist(t)

		// Polls 2a & 2b (persist fails): 2 consecutive healthy ticks clear cls-a
		// AND uncounted cls-c, while cls-b stays sustained. Failing polls MUST emit
		// 0 cleared_dry_run, defer cls-a, and ignore uncounted cls-c.
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{
				healthySeries("p1", "us-central1", "c1", "cls-a", cur),
				sustainedSeries("p1", "us-central1", "c1", "cls-b", cur, 2),
				healthySeries("p1", "us-central1", "c1", "cls-c", cur),
			})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 2 (failed persist) cleared_dry_run = %v, want 0", got)
		}

		// Polls 3a & 3b (persist STILL fails): 2 consecutive healthy ticks clear
		// cls-b AND cls-a opens a brand-new sustained episode. Failing polls MUST
		// still emit 0 cleared_dry_run and 0 new detected_dry_run, while queuing
		// cls-b alongside cls-a.
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{
				sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
				healthySeries("p1", "us-central1", "c1", "cls-b", cur),
			})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 3 (failed persist) cleared_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("poll 3 (failed persist) detected_dry_run = %v, want still 2", got)
		}

		// Poll 4 (hold.All while persist STILL fails): must NOT flush pending clears.
		savedHold := w.holdFile
		w.holdFile = writeTempJSON(t, dir, "hold-all-defer.json", `{"all":true}`+"\n")
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 4 (hold.All with failed persist) cleared_dry_run = %v, want 0", got)
		}

		// Restore persistence; Poll 5 (normal poll with cls-a's new sustained episode):
		// flushes BOTH deferred clears (cls-a old + cls-b = 2, NOT uncounted cls-c)
		// AND selects cls-a's brand-new episode (detected_dry_run -> 3).
		w.holdFile = savedHold
		restorePersist(t)
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{
			sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
		})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 2 {
			t.Fatalf("poll 5 (recovered persist) cleared_dry_run = %v, want 2 (cls-a old + cls-b; uncounted cls-c excluded)", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 3 {
			t.Fatalf("poll 5 (recovered persist) detected_dry_run = %v, want 3 (new cls-a episode not confused with old)", got)
		}

		// Polls 6a & 6b (cls-a clears on failed persist, then Poll 7 recovers under hold.All):
		// verify hold.All successful Persist() flushes the deferred clear too, and
		// Poll 8 does not double-emit.
		breakPersist(t)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{
				healthySeries("p1", "us-central1", "c1", "cls-a", cur),
			})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 2 {
			t.Fatalf("poll 6 (failed persist on cls-a clear) cleared_dry_run = %v, want still 2", got)
		}
		restorePersist(t)
		w.holdFile = writeTempJSON(t, dir, "hold-all-recover.json", `{"all":true}`+"\n")
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 3 {
			t.Fatalf("poll 7 (hold.All with recovered persist) cleared_dry_run = %v, want 3", got)
		}
		w.holdFile = savedHold
		cur = cur.Add(5 * time.Minute)
		setSeries(nil)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 3 {
			t.Fatalf("poll 8 cleared_dry_run = %v, want unchanged 3 (no double flush)", got)
		}
	})

	// 8. Eviction during a failed Persist() never enters dryRunPendingClears and
	// is pruned cleanly on recovery without incrementing cleared_dry_run.
	t.Run("eviction-during-failed-persist-does-not-count-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var phase atomic.Int32
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if phase.Load() == 0 {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-old", cur, 2)}
			} else {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-new", cur, 2)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-evict")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatalf("mkdir: %v", err)
		}
		persistPath := filepath.Join(stateDir, cccEpisodesFilename)
		w.persistPath = persistPath
		w.detectorMu.Lock()
		w.detector = newCCCDetector(cccDetectorConfig{
			MaxEpisodes: 1,
			PersistPath: persistPath,
			Now:         w.clock,
			IsBackedOff: w.isDryRunEpisodeCounted,
		})
		w.detectorMu.Unlock()

		// Poll 1 (persist OK): cls-old detected.
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Break persistence; Poll 2 evicts cls-old for cls-new while Persist() fails.
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		phase.Store(1)
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 2 cleared_dry_run = %v, want 0", got)
		}

		// Restore persistence; Poll 3 persists cls-new, prunes evicted cls-old,
		// and MUST emit 0 cleared_dry_run.
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 3 cleared_dry_run after eviction-during-persist-fail = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("poll 3 detected_dry_run = %v, want 2 (cls-old + cls-new)", got)
		}
		oldKey := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-old"}
		w.dryRunMu.Lock()
		_, stillCounted := w.dryRunCounted[oldKey]
		pendingLen := len(w.dryRunPendingClears)
		w.dryRunMu.Unlock()
		if stillCounted || pendingLen != 0 {
			t.Errorf("post-eviction state: stillCounted=%v pendingLen=%d, want false and 0", stillCounted, pendingLen)
		}
	})

	// 9. When all clusters disappear after a clear's Persist() failed, pending
	// clears stay queued while Persist() fails and flush once Persist() recovers.
	t.Run("empty-clusters-flushes-pending-clear-only-after-persist-recovers", func(t *testing.T) {
		captureLog(t)
		var clustersMu sync.Mutex
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-gone", cur, 2)}
			} else {
				series = []monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-gone", cur)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), nil, "")
		w.clusters = func() []targetCluster {
			clustersMu.Lock()
			defer clustersMu.Unlock()
			return append([]targetCluster(nil), clusters...)
		}
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-empty")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		w.persistPath = filepath.Join(stateDir, cccEpisodesFilename)

		// Poll 1: detect cls-gone (persist OK).
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Break persistence; Poll 2 clears cls-gone (2 healthy ticks via healthySeries).
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		stuck.Store(false)
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("failed-persist clear emitted cleared_dry_run = %v, want 0", got)
		}

		// All clusters disappear from watch set while persist STILL fails ->
		// must NOT flush cleared_dry_run yet (both normal empty-clusters and hold.All empty-clusters)
		// and MUST record the empty-cluster persist failure in cccPolls error counter.
		clustersMu.Lock()
		clusters = nil
		clustersMu.Unlock()
		errBeforeEmpty := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError))
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("empty clusters while persist broken flushed cleared_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError)); got != errBeforeEmpty+1 {
			t.Fatalf("empty clusters while persist broken cccPolls error = %v, want %v", got, errBeforeEmpty+1)
		}
		savedHold := w.holdFile
		w.holdFile = writeTempJSON(t, dir, "hold-all-empty.json", `{"all":true}`+"\n")
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("hold.All + empty clusters while persist broken flushed cleared_dry_run = %v, want 0", got)
		}

		// Restore persistence; next poll (even with empty clusters) flushes cleared_dry_run = 1.
		w.holdFile = savedHold
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("empty clusters after persist recovery cleared_dry_run = %v, want 1", got)
		}
	})

	// 10. If a counted episode clears during a failed Persist(), and a second
	// episode on the same key opens and clears while Persist() is still failing
	// (so the second episode was never counted as detected_dry_run), recovery
	// MUST flush cleared_dry_run == 1 (never 2), preserving cleared <= detected.
	t.Run("uncounted-reopen-and-clear-during-persist-fail-does-not-double-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-flap", cur, 2)}
			} else {
				series = []monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-flap", cur)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-flap")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		w.persistPath = filepath.Join(stateDir, cccEpisodesFilename)

		// Poll 1 (persist OK): first episode counted (detected_dry_run = 1).
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Break persistence; Polls 2a/2b clear first episode (deferred).
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		stuck.Store(false)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}

		// Poll 3 (persist STILL fails): second episode opens on the same key,
		// uncounted because Persist() fails before detected_dry_run increments.
		stuck.Store(true)
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 3 detected_dry_run = %v, want still 1", got)
		}

		// Polls 4a/4b (persist STILL fails): second uncounted episode clears.
		// Must NOT increment dryRunPendingClears a second time.
		stuck.Store(false)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 4 cleared_dry_run = %v, want 0 while persist broken", got)
		}

		// Restore persistence; Poll 5 flushes exactly 1 clear (the counted first episode).
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("poll 5 cleared_dry_run = %v, want 1 (must not double-clear uncounted second episode)", got)
		}
	})

	// 11. Eviction during a failed Persist() must prune dryRunCounted immediately
	// so a later uncounted reopen+clear on the evicted key cannot match the stale
	// marker and emit a false cleared_dry_run.
	t.Run("evict-during-persist-fail-reopen-and-clear-does-not-count-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now

		var seriesMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		setSeries := func(s []monitoringTimeSeries) {
			seriesMu.Lock()
			currentSeries = s
			seriesMu.Unlock()
		}

		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			seriesMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			seriesMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-evict-reopen")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		persistPath := filepath.Join(stateDir, cccEpisodesFilename)
		w.persistPath = persistPath
		w.detectorMu.Lock()
		w.detector = newCCCDetector(cccDetectorConfig{
			MaxEpisodes: 1,
			PersistPath: persistPath,
			Now:         w.clock,
			IsBackedOff: w.isDryRunEpisodeCounted,
		})
		w.detectorMu.Unlock()

		// Poll 1 (persist OK): cls-a counted (detected_dry_run = 1).
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Break persistence; Poll 2 evicts cls-a for cls-b (not a clear).
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-b", cur, 2)})
		w.poll(context.Background())

		// Poll 3 (persist STILL fails): cls-a reopens uncounted (evicting cls-b).
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 3 detected_dry_run = %v, want still 1", got)
		}

		// Polls 4a/4b (persist STILL fails): uncounted reopened cls-a clears.
		// Must NOT match the stale evicted marker from Poll 1.
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)})
			w.poll(context.Background())
		}

		// Restore persistence; Poll 5 recovers and MUST emit 0 cleared_dry_run.
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		setSeries(nil)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 5 cleared_dry_run = %v, want 0 (evicted key reopened uncounted)", got)
		}
	})

	// 12. Malformed/unreadable hold.json keeps pending clears deferred while
	// Persist() fails and flushes them once held-tick Persist() succeeds.
	t.Run("malformed-hold-flushes-pending-clear-only-after-persist-recovers", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now
		var stuck atomic.Bool
		stuck.Store(true)
		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			var series []monitoringTimeSeries
			if stuck.Load() {
				series = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-hold", cur, 2)}
			} else {
				series = []monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-hold", cur)}
			}
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: series})
		}), clusters, "")
		w.now = func() time.Time { return cur }

		stateDir := filepath.Join(dir, "state-bad-hold")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		w.persistPath = filepath.Join(stateDir, cccEpisodesFilename)

		// Poll 1 (persist OK): detect cls-hold.
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Break persistence; Polls 2a/2b clear cls-hold (deferred).
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		stuck.Store(false)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 2 cleared_dry_run = %v, want 0 while persist broken", got)
		}

		// Poll 3: malformed hold.json while persist STILL fails -> must NOT flush.
		savedHold := w.holdFile
		w.holdFile = writeTempJSON(t, dir, "hold-malformed.json", "{not-json\n")
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("poll 3 (malformed hold + broken persist) cleared_dry_run = %v, want 0", got)
		}

		// Poll 4: restore persistence with malformed hold.json still active ->
		// held-tick Persist() succeeds and flushes cleared_dry_run = 1.
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("poll 4 (malformed hold + recovered persist) cleared_dry_run = %v, want 1", got)
		}

		// Poll 5: restore valid hold.json -> stays 1 (no double flush).
		w.holdFile = savedHold
		cur = cur.Add(5 * time.Minute)
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("poll 5 cleared_dry_run = %v, want unchanged 1", got)
		}
	})

	// 13. Hot-reloading alert-exclude mid-stockout strips the excluded class's
	// points before Evaluate: subsequent excluded polls MUST emit
	// suppressed_excluded with ZERO cleared_dry_run, stay silent while still
	// excluded, and re-detect cleanly once the exclude rule is removed while
	// still stuck.
	t.Run("hot-reload-alert-exclude-mid-stockout-suppresses-false-clear", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now

		var seriesMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		setSeries := func(s []monitoringTimeSeries) {
			seriesMu.Lock()
			currentSeries = s
			seriesMu.Unlock()
		}

		var rulesMu sync.Mutex
		var rules []alertExcludeRule
		setRules := func(r []alertExcludeRule) {
			rulesMu.Lock()
			rules = r
			rulesMu.Unlock()
		}

		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			seriesMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			seriesMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.alertExclude = func() []alertExcludeRule {
			rulesMu.Lock()
			defer rulesMu.Unlock()
			return append([]alertExcludeRule(nil), rules...)
		}

		// Poll 1: cls-a is sustained and un-excluded -> detected_dry_run = 1.
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 3)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// (i) Hot-reload alert-exclude mid-stockout: the very first excluded
		// complete poll drops cls-a immediately without accruing a healthy tick
		// or synthesizing cleared_dry_run, while emitting suppressed_excluded.
		setRules([]alertExcludeRule{{Kind: "ComputeClass", Name: "cls-a", Reason: "ComputeClassStockout"}})
		keyA := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-a"}
		for i := 1; i <= 2; i++ {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 3)})
			w.poll(context.Background())
			if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != float64(i) {
				t.Fatalf("excluded poll %d suppressed_excluded = %v, want %d", i+1, got, i)
			}
			if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
				t.Fatalf("excluded poll %d cleared_dry_run = %v, want 0 (must not synthesize clear on alert-exclude)", i+1, got)
			}
			if _, exists := w.getDetector().Episode(keyA); exists {
				t.Fatalf("excluded poll %d: expected cls-a episode dropped immediately from detector", i+1)
			}
		}
		w.dryRunMu.Lock()
		_, stillCounted := w.dryRunCounted[keyA]
		pendingLen := len(w.dryRunPendingClears)
		w.dryRunMu.Unlock()
		if stillCounted || pendingLen != 0 {
			t.Fatalf("post-exclude dryRun state: stillCounted=%v pendingLen=%d, want false and 0", stillCounted, pendingLen)
		}

		// (ii) Subsequent polls while still excluded keep counting
		// suppressed_excluded with zero cleared_dry_run and zero new detected_dry_run.
		for i := 3; i <= 4; i++ {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 3)})
			w.poll(context.Background())
			if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != float64(i) {
				t.Fatalf("continued excluded poll %d suppressed_excluded = %v, want %d", i+1, got, i)
			}
			if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
				t.Fatalf("continued excluded poll %d cleared_dry_run = %v, want 0", i+1, got)
			}
			if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
				t.Fatalf("continued excluded poll %d detected_dry_run = %v, want 1", i+1, got)
			}
		}

		// (iii) Removing the exclude rule while cls-a is still stuck re-detects
		// cleanly (detected_dry_run -> 2), and genuine recovery afterwards
		// emits cleared_dry_run -> 1.
		setRules(nil)
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 3)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("post-unexclude stuck poll detected_dry_run = %v, want 2", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("post-unexclude stuck poll cleared_dry_run = %v, want 0", got)
		}
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("genuine recovery after unexclude cleared_dry_run = %v, want 1", got)
		}
	})

	// 14. Removing an alert-exclude rule after the excluded class has recovered
	// emits neither a spurious cleared_dry_run nor a spurious detected_dry_run.
	t.Run("remove-alert-exclude-after-recovery-no-spurious-counts", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now

		var seriesMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		setSeries := func(s []monitoringTimeSeries) {
			seriesMu.Lock()
			currentSeries = s
			seriesMu.Unlock()
		}

		var rulesMu sync.Mutex
		var rules []alertExcludeRule
		setRules := func(r []alertExcludeRule) {
			rulesMu.Lock()
			rules = r
			rulesMu.Unlock()
		}

		w, _, _ := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			seriesMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			seriesMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.alertExclude = func() []alertExcludeRule {
			rulesMu.Lock()
			defer rulesMu.Unlock()
			return append([]alertExcludeRule(nil), rules...)
		}

		// Poll 1: detect cls-a.
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 1", got)
		}

		// Exclude cls-a for 2 stuck polls, then let it recover while still excluded.
		setRules([]alertExcludeRule{{Kind: "ComputeClass", Name: "cls-a"}})
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)})
			w.poll(context.Background())
		}
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)})
			w.poll(context.Background())
		}

		// Remove exclude rule after recovery: 2 healthy polls emit zero new
		// cleared_dry_run and zero new detected_dry_run.
		setRules(nil)
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("after unexclude post-recovery cleared_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 1 {
			t.Fatalf("after unexclude post-recovery detected_dry_run = %v, want still 1", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 2 {
			t.Fatalf("suppressed_excluded = %v, want 2 (only the 2 stuck excluded polls)", got)
		}
	})

	// 15. Persist() failure during mid-stockout alert-exclude suppresses the
	// excluded class's clear permanently (never queueing into
	// dryRunPendingClears), while preserving a simultaneous non-excluded
	// class's deferred clear until Persist() recovers.
	t.Run("persist-failure-during-mid-stockout-alert-exclude", func(t *testing.T) {
		captureLog(t)
		clusters := []targetCluster{{Name: "c1", ProjectID: "p1", Location: "us-central1"}}
		cur := now

		var seriesMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		setSeries := func(s []monitoringTimeSeries) {
			seriesMu.Lock()
			currentSeries = s
			seriesMu.Unlock()
		}

		var rulesMu sync.Mutex
		var rules []alertExcludeRule
		setRules := func(r []alertExcludeRule) {
			rulesMu.Lock()
			rules = r
			rulesMu.Unlock()
		}

		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			seriesMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			seriesMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), clusters, "")
		w.now = func() time.Time { return cur }
		w.alertExclude = func() []alertExcludeRule {
			rulesMu.Lock()
			defer rulesMu.Unlock()
			return append([]alertExcludeRule(nil), rules...)
		}

		stateDir := filepath.Join(dir, "state-excl-persist")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		w.persistPath = filepath.Join(stateDir, cccEpisodesFilename)

		// Poll 1 (persist OK): cls-a and cls-b both detected (detected_dry_run = 2).
		setSeries([]monitoringTimeSeries{
			sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
			sustainedSeries("p1", "us-central1", "c1", "cls-b", cur, 2),
		})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("poll 1 detected_dry_run = %v, want 2", got)
		}

		// Break persistence and hot-reload alert-exclude for cls-a only.
		if err := os.RemoveAll(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
			t.Fatal(err)
		}
		setRules([]alertExcludeRule{{Kind: "ComputeClass", Name: "cls-a"}})

		// Polls 2 & 3 (persist FAIL): cls-a stays stuck (excluded) and cls-b
		// genuinely recovers (un-excluded). Both clear in detector on Poll 3,
		// emitting 0 alert outcomes on failing polls, queueing ONLY cls-b in
		// dryRunPendingClears, and dropping both from dryRunCounted.
		for range 2 {
			cur = cur.Add(5 * time.Minute)
			setSeries([]monitoringTimeSeries{
				sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
				healthySeries("p1", "us-central1", "c1", "cls-b", cur),
			})
			w.poll(context.Background())
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 0 {
			t.Fatalf("failed-persist polls cleared_dry_run = %v, want 0", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 0 {
			t.Fatalf("failed-persist polls suppressed_excluded = %v, want 0", got)
		}
		keyA := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-a"}
		keyB := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-b"}
		w.dryRunMu.Lock()
		countedLen := len(w.dryRunCounted)
		pendingA := w.dryRunPendingClears[keyA]
		pendingB := w.dryRunPendingClears[keyB]
		w.dryRunMu.Unlock()
		if countedLen != 0 || pendingA != 0 || pendingB != 1 {
			t.Fatalf("post-failed-persist dryRun state: countedLen=%d pendingA=%d pendingB=%d, want 0, 0, 1",
				countedLen, pendingA, pendingB)
		}

		// Restore persistence; Poll 4 (cls-a still excluded & stuck, cls-b
		// healthy) flushes ONLY cls-b's clear (cleared_dry_run == 1) and counts
		// cls-a's suppressed_excluded == 1.
		if err := os.Remove(stateDir); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{
			sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2),
			healthySeries("p1", "us-central1", "c1", "cls-b", cur),
		})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("recovery poll cleared_dry_run = %v, want 1 (cls-b only, cls-a excluded)", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeSuppressedExcluded)); got != 1 {
			t.Fatalf("recovery poll suppressed_excluded = %v, want 1", got)
		}

		// Remove exclude rule while cls-a is healthy -> no spurious clear or detect.
		setRules(nil)
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun)); got != 1 {
			t.Fatalf("unexclude healthy poll cleared_dry_run = %v, want unchanged 1", got)
		}
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 2 {
			t.Fatalf("unexclude healthy poll detected_dry_run = %v, want unchanged 2", got)
		}

		// cls-a becomes stuck again un-excluded -> cleanly re-detects (detected_dry_run == 3).
		cur = cur.Add(5 * time.Minute)
		setSeries([]monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)})
		w.poll(context.Background())
		if got := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun)); got != 3 {
			t.Fatalf("re-stuck poll detected_dry_run = %v, want 3", got)
		}
	})

	// 16. Table-driven verification of single-poll and multi-poll alert-exclude
	// sequences, persist failures, holds, and non-complete reads (failed,
	// truncated, per-cluster held).
	// Token legend (1 poll per symbol; '!' breaks Persist() for the NEXT poll):
	//   S = stuck (un-excluded), H = healthy (un-excluded),
	//   s = stuck (excluded),    h = healthy (excluded),
	//   # = spec.hold.all,       X = HTTP 500 while excluded,
	//   T = truncated while excluded, D = per-cluster held while excluded.
	t.Run("alert-exclude-sequence-table-and-non-complete-reads", func(t *testing.T) {
		captureLog(t)
		cases := []struct {
			seq      string
			wantDet  float64
			wantClr  float64
			checkDsk bool
		}{
			{seq: "SHS", wantDet: 1, wantClr: 0},
			{seq: "SsHS", wantDet: 2, wantClr: 0},
			{seq: "Ss#HS", wantDet: 2, wantClr: 0},
			{seq: "SH!Hs", wantDet: 1, wantClr: 1},
			{seq: "SH!HsS", wantDet: 2, wantClr: 1},
			{seq: "SsS", wantDet: 2, wantClr: 0},
			{seq: "SssS", wantDet: 2, wantClr: 0},
			{seq: "SHh", wantDet: 1, wantClr: 0},
			{seq: "Shh", wantDet: 1, wantClr: 0},
			{seq: "Ss!ssS", wantDet: 2, wantClr: 0},
			{seq: "S!sH", wantDet: 1, wantClr: 0, checkDsk: true},
			// Non-complete reads while excluded MUST NOT drop the active episode.
			{seq: "SXHH", wantDet: 1, wantClr: 1},
			{seq: "STHH", wantDet: 1, wantClr: 1},
			{seq: "SDHH", wantDet: 1, wantClr: 1},
		}
		for _, tc := range cases {
			t.Run(tc.seq, func(t *testing.T) {
				// Include a second cluster c2 in project p2 that always gets a
				// complete read so len(completeClusters) > 0 even when c1 is
				// failed, truncated, or per-cluster held.
				clusters := []targetCluster{
					{Name: "c1", ProjectID: "p1", Location: "us-central1"},
					{Name: "c2", ProjectID: "p2", Location: "us-central1"},
				}
				cur := now

				var mu sync.Mutex
				var respMode string // "ok", "500", "trunc"
				var currentSeries []monitoringTimeSeries
				var currentRules []alertExcludeRule

				w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
					if strings.Contains(r.URL.Path, "/projects/p2/") {
						_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{})
						return
					}
					mu.Lock()
					mode := respMode
					s := append([]monitoringTimeSeries(nil), currentSeries...)
					mu.Unlock()
					switch mode {
					case "500":
						rw.WriteHeader(http.StatusInternalServerError)
					case "trunc":
						_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{NextPageToken: "more"})
					default:
						_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
					}
				}), clusters, "")
				w.now = func() time.Time { return cur }
				w.maxPages = 2
				w.alertExclude = func() []alertExcludeRule {
					mu.Lock()
					defer mu.Unlock()
					return append([]alertExcludeRule(nil), currentRules...)
				}

				holdNone := w.holdFile
				holdAll := writeTempJSON(t, dir, "hold-all.json", `{"all":true}`+"\n")
				holdC1 := writeTempJSON(t, dir, "hold-c1.json", `{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"c1"}]}`+"\n")

				stateDir := filepath.Join(dir, "state")
				if err := os.MkdirAll(stateDir, 0o700); err != nil {
					t.Fatal(err)
				}
				persistPath := filepath.Join(stateDir, cccEpisodesFilename)
				w.persistPath = persistPath

				persistBroken := false
				setBroken := func(broken bool) {
					if broken == persistBroken {
						return
					}
					if broken {
						if err := os.RemoveAll(stateDir); err != nil {
							t.Fatal(err)
						}
						if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
							t.Fatal(err)
						}
					} else {
						if err := os.Remove(stateDir); err != nil {
							t.Fatal(err)
						}
						if err := os.MkdirAll(stateDir, 0o700); err != nil {
							t.Fatal(err)
						}
					}
					persistBroken = broken
				}

				exclRule := []alertExcludeRule{{Kind: "ComputeClass", Name: "cls-a"}}
				nextBroken := false
				for _, ch := range tc.seq {
					if ch == '!' {
						nextBroken = true
						continue
					}
					setBroken(nextBroken)
					nextBroken = false
					cur = cur.Add(5 * time.Minute)
					w.holdFile = holdNone

					mu.Lock()
					respMode = "ok"
					currentRules = nil
					currentSeries = nil
					switch ch {
					case 'S':
						currentSeries = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)}
					case 'H':
						currentSeries = []monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)}
					case 's':
						currentRules = exclRule
						currentSeries = []monitoringTimeSeries{sustainedSeries("p1", "us-central1", "c1", "cls-a", cur, 2)}
					case 'h':
						currentRules = exclRule
						currentSeries = []monitoringTimeSeries{healthySeries("p1", "us-central1", "c1", "cls-a", cur)}
					case '#':
						w.holdFile = holdAll
					case 'X':
						currentRules = exclRule
						respMode = "500"
					case 'T':
						currentRules = exclRule
						respMode = "trunc"
					case 'D':
						currentRules = exclRule
						w.holdFile = holdC1
					default:
						mu.Unlock()
						t.Fatalf("unknown sequence token %q", ch)
					}
					mu.Unlock()

					w.poll(context.Background())
				}

				gotDet := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeDetectedDryRun))
				gotClr := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues("c1", "p1", "us-central1", cccAlertOutcomeClearedDryRun))
				if gotDet != tc.wantDet || gotClr != tc.wantClr {
					t.Fatalf("seq %q: got detected=%v cleared=%v, want detected=%v cleared=%v",
						tc.seq, gotDet, gotClr, tc.wantDet, tc.wantClr)
				}
				w.dryRunMu.Lock()
				pendingLen := len(w.dryRunPendingClears)
				w.dryRunMu.Unlock()
				if pendingLen != 0 {
					t.Fatalf("seq %q: leaked %d dryRunPendingClears entries", tc.seq, pendingLen)
				}
				if tc.checkDsk {
					reloaded := newCCCDetector(cccDetectorConfig{PersistPath: persistPath, Now: w.clock})
					keyA := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: "c1", EntityName: "cls-a"}
					if ep, ok := reloaded.Episode(keyA); ok {
						t.Fatalf("seq %q: expected dropped episode absent on disk, got %+v", tc.seq, ep)
					}
				}
			})
		}
	})
}

// TestCCCWatchDryRunStateMachineInvariants runs deterministic randomized poll
// sequences mixing sustained/healthy/absent series, hot-reloaded alert-exclude
// rules mid-stockout, Persist() failures, episode-cap evictions, hold.All,
// malformed hold.json, capacityMetricsEnabled toggles, and empty cluster sets,
// verifying every dry-run accounting and exclusion invariant after every poll.
func TestCCCWatchDryRunStateMachineInvariants(t *testing.T) {
	captureLog(t)
	const (
		numSeeds    = 100
		pollsPerRun = 60
		maxEpisodes = 2
	)
	type clusterClass struct {
		cluster string
		class   string
	}
	// Three clusters in one project keep each poll to a single HTTP batch while
	// giving each class its own Prometheus cluster label so per-key
	// cleared<=detected and excluded-clear invariants are checked individually.
	targets := []clusterClass{
		{cluster: "c1", class: "cls-a"},
		{cluster: "c2", class: "cls-b"},
		{cluster: "c3", class: "cls-c"},
	}
	allClusters := []targetCluster{
		{Name: "c1", ProjectID: "p1", Location: "us-central1"},
		{Name: "c2", ProjectID: "p1", Location: "us-central1"},
		{Name: "c3", ProjectID: "p1", Location: "us-central1"},
	}

	var totalDetected, totalCleared, totalExcl, totalPollErr float64
	for seed := uint64(1); seed <= numSeeds; seed++ {
		rng := rand.New(rand.NewPCG(seed, seed*31+7))
		cur := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)

		var stateMu sync.Mutex
		var currentSeries []monitoringTimeSeries
		currentClusters := append([]targetCluster(nil), allClusters...)
		var currentRules []alertExcludeRule

		w, _, dir := newTestCCCWatcherWithBroker(t, http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			stateMu.Lock()
			s := append([]monitoringTimeSeries(nil), currentSeries...)
			stateMu.Unlock()
			_ = json.NewEncoder(rw).Encode(monitoringTimeSeriesResponse{TimeSeries: s})
		}), nil, "")
		w.now = func() time.Time { return cur }
		w.clusters = func() []targetCluster {
			stateMu.Lock()
			defer stateMu.Unlock()
			return append([]targetCluster(nil), currentClusters...)
		}
		w.alertExclude = func() []alertExcludeRule {
			stateMu.Lock()
			defer stateMu.Unlock()
			return append([]alertExcludeRule(nil), currentRules...)
		}

		cfgOn := w.configFile
		cfgOff := writeTempJSON(t, dir, "ccc-off.json", `{"capacityMetricsEnabled":false}`+"\n")
		holdNone := w.holdFile
		holdAll := writeTempJSON(t, dir, "hold-all.json", `{"all":true}`+"\n")
		holdBad := writeTempJSON(t, dir, "hold-bad.json", "{malformed\n")

		stateDir := filepath.Join(dir, "state")
		if err := os.MkdirAll(stateDir, 0o700); err != nil {
			t.Fatalf("seed %d mkdir: %v", seed, err)
		}
		persistPath := filepath.Join(stateDir, cccEpisodesFilename)
		w.persistPath = persistPath
		w.detectorMu.Lock()
		w.detector = newCCCDetector(cccDetectorConfig{
			MaxEpisodes: maxEpisodes,
			PersistPath: persistPath,
			Now:         w.clock,
			IsBackedOff: w.isDryRunEpisodeCounted,
		})
		w.detectorMu.Unlock()

		persistBroken := false
		setPersistBroken := func(broken bool) {
			if broken == persistBroken {
				return
			}
			if broken {
				if err := os.RemoveAll(stateDir); err != nil {
					t.Fatalf("seed %d remove stateDir: %v", seed, err)
				}
				if err := os.WriteFile(stateDir, []byte("not-a-dir"), 0o600); err != nil {
					t.Fatalf("seed %d write blocker: %v", seed, err)
				}
			} else {
				if err := os.Remove(stateDir); err != nil {
					t.Fatalf("seed %d remove blocker: %v", seed, err)
				}
				if err := os.MkdirAll(stateDir, 0o700); err != nil {
					t.Fatalf("seed %d recreate stateDir: %v", seed, err)
				}
			}
			persistBroken = broken
		}

		prevDetected := make([]float64, len(targets))
		prevCleared := make([]float64, len(targets))
		prevExcl := make([]float64, len(targets))
		var prevPollErr float64
		for step := range pollsPerRun {
			cur = cur.Add(5 * time.Minute)

			// Randomly toggle persist failure, feature switch, hold mode,
			// empty clusters, and per-class alert-exclude rules.
			wantBroken := rng.IntN(4) == 0
			setPersistBroken(wantBroken)

			featureOn := rng.IntN(10) != 0
			if featureOn {
				w.configFile = cfgOn
			} else {
				w.configFile = cfgOff
			}

			holdMode := rng.IntN(10)
			switch holdMode {
			case 0:
				w.holdFile = holdAll
			case 1:
				w.holdFile = holdBad
			default:
				w.holdFile = holdNone
			}

			emptyClusters := rng.IntN(12) == 0
			var rules []alertExcludeRule
			excludedSet := make(map[string]bool)
			for _, tgt := range targets {
				if rng.IntN(4) == 0 {
					excludedSet[tgt.class] = true
					rules = append(rules, alertExcludeRule{Kind: "ComputeClass", Name: tgt.class})
				}
			}

			var series []monitoringTimeSeries
			for _, tgt := range targets {
				switch rng.IntN(3) {
				case 0:
					series = append(series, sustainedSeries("p1", "us-central1", tgt.cluster, tgt.class, cur, 2))
				case 1:
					series = append(series, healthySeries("p1", "us-central1", tgt.cluster, tgt.class, cur))
				}
			}

			stateMu.Lock()
			if emptyClusters {
				currentClusters = nil
			} else {
				currentClusters = append([]targetCluster(nil), allClusters...)
			}
			currentRules = rules
			currentSeries = series
			stateMu.Unlock()

			// Snapshot pre-poll pending clears per key to detect any illegal
			// excluded-key clear addition or emission during this poll.
			w.dryRunMu.Lock()
			prePending := make(map[cccEpisodeKey]int, len(w.dryRunPendingClears))
			for k, v := range w.dryRunPendingClears {
				prePending[k] = v
			}
			w.dryRunMu.Unlock()

			w.poll(context.Background())

			pollErr := testutil.ToFloat64(w.m.cccPolls.WithLabelValues("", cccPollOutcomeError))
			dPollErr := pollErr - prevPollErr
			prevPollErr = pollErr

			for i, tgt := range targets {
				detected := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues(tgt.cluster, "p1", "us-central1", cccAlertOutcomeDetectedDryRun))
				cleared := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues(tgt.cluster, "p1", "us-central1", cccAlertOutcomeClearedDryRun))
				excl := testutil.ToFloat64(w.m.cccAlerts.WithLabelValues(tgt.cluster, "p1", "us-central1", cccAlertOutcomeSuppressedExcluded))

				dDetected := detected - prevDetected[i]
				dCleared := cleared - prevCleared[i]
				dExcl := excl - prevExcl[i]

				// Invariant 1: monotonic non-decreasing and cleared <= detected per key.
				if dDetected < 0 || dCleared < 0 || dExcl < 0 {
					t.Fatalf("seed=%d step=%d %s negative counter delta: det=%v clr=%v excl=%v",
						seed, step, tgt.class, dDetected, dCleared, dExcl)
				}
				if cleared > detected {
					t.Fatalf("seed=%d step=%d %s cleared_dry_run (%v) > detected_dry_run (%v)",
						seed, step, tgt.class, cleared, detected)
				}

				// Invariant 2: feature-off emits zero alert outcomes; when persist
				// is broken, cleared never increments (a clear always requires a
				// save or flushes a prior dirty save), and whenever Persist()
				// actually fails (dPollErr > 0), detected and suppressed_excluded
				// also stay 0. (An already-persisted episode whose cursor is
				// unchanged may legitimately count detected with dPollErr == 0
				// even if the directory is broken again.)
				if !featureOn && (dDetected != 0 || dCleared != 0 || dExcl != 0) {
					t.Fatalf("seed=%d step=%d %s featureOn=false emitted alert deltas det=%v clr=%v excl=%v",
						seed, step, tgt.class, dDetected, dCleared, dExcl)
				}
				if wantBroken && (dCleared != 0 || (dPollErr > 0 && (dDetected != 0 || dExcl != 0))) {
					t.Fatalf("seed=%d step=%d %s persistBroken=true dPollErr=%v emitted alert deltas det=%v clr=%v excl=%v",
						seed, step, tgt.class, dPollErr, dDetected, dCleared, dExcl)
				}

				// Invariant 3: an excluded class never synthesizes cleared_dry_run
				// on this poll (any cleared delta must come strictly from a
				// pre-existing non-excluded pending clear queued on an earlier poll).
				key := cccEpisodeKey{Project: "p1", Location: "us-central1", Cluster: tgt.cluster, EntityName: tgt.class}
				if excludedSet[tgt.class] && int(dCleared) > prePending[key] {
					t.Fatalf("seed=%d step=%d excluded %s emitted dCleared=%v exceeding prePending=%d (dExcl=%v)",
						seed, step, tgt.class, dCleared, prePending[key], dExcl)
				}

				prevDetected[i], prevCleared[i], prevExcl[i] = detected, cleared, excl
			}

			// Invariant 4: dryRunCounted and dryRunPendingClears stay bounded,
			// dryRunPendingClears never gains an excluded key on this poll,
			// dryRunCounted matches active detector episodes, and recovery
			// flushes dryRunPendingClears to empty.
			d := w.getDetector()
			w.dryRunMu.Lock()
			countedSnap := make(map[cccEpisodeKey]time.Time, len(w.dryRunCounted))
			for k, v := range w.dryRunCounted {
				countedSnap[k] = v
			}
			pendingSnap := make(map[cccEpisodeKey]int, len(w.dryRunPendingClears))
			for k, v := range w.dryRunPendingClears {
				pendingSnap[k] = v
			}
			w.dryRunMu.Unlock()

			if len(countedSnap) > maxEpisodes || len(pendingSnap) > maxEpisodes {
				t.Fatalf("seed=%d step=%d unbounded dryRun maps: counted=%d pending=%d max=%d",
					seed, step, len(countedSnap), len(pendingSnap), maxEpisodes)
			}
			for key, count := range pendingSnap {
				if count > prePending[key] && excludedSet[key.EntityName] {
					t.Fatalf("seed=%d step=%d excluded key %q was queued into dryRunPendingClears (%d -> %d)",
						seed, step, key.EntityName, prePending[key], count)
				}
				if count > 1 {
					t.Fatalf("seed=%d step=%d key %q pending clear count = %d, want <= 1", seed, step, key.EntityName, count)
				}
			}
			for key, countedAt := range countedSnap {
				ep, ok := d.Episode(key)
				if !ok || !ep.active() || !ep.FirstUnhealthyAt.Equal(countedAt) {
					t.Fatalf("seed=%d step=%d stale dryRunCounted[%q]=%v (episode ok=%v active=%v first=%v)",
						seed, step, key.EntityName, countedAt, ok, ep.active(), ep.FirstUnhealthyAt)
				}
			}
			if featureOn && !wantBroken && len(pendingSnap) != 0 {
				t.Fatalf("seed=%d step=%d persist succeeded while featureOn=true, but dryRunPendingClears still has %d entries",
					seed, step, len(pendingSnap))
			}
		}
		for i := range targets {
			totalDetected += prevDetected[i]
			totalCleared += prevCleared[i]
			totalExcl += prevExcl[i]
		}
		totalPollErr += prevPollErr
	}
	// Non-vacuity guard: confirm randomized runs actually exercised detections,
	// clears, exclusions, and persist/hold errors.
	if totalDetected == 0 || totalCleared == 0 || totalExcl == 0 || totalPollErr == 0 {
		t.Fatalf("vacuous randomized invariant run: detected=%v cleared=%v excluded=%v pollErr=%v (all must be > 0)",
			totalDetected, totalCleared, totalExcl, totalPollErr)
	}
}

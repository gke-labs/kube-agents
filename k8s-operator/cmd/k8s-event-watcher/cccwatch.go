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
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"net/http"
	"net/url"
	"os"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

const (
	// defaultCCCWatchInterval is how often the ComputeClass capacity-metrics
	// loop polls Cloud Monitoring (--ccc-watch-interval). 0 disables it.
	defaultCCCWatchInterval = 5 * time.Minute

	// Batching, concurrency, pagination, timeout, and response size bounds.
	maxCCCClustersPerBatch = 50
	cccWatchMaxConcurrency = 8
	cccWatchCallTimeout    = 30 * time.Second
	maxCCCPages            = 20
	maxCCCPageSize         = 20000
	maxCCCResponseBytes    = 8 << 20
	maxCCCErrorBodyBytes   = 64 << 10
	maxCCCErrorCodeRunes   = 64
	maxCCCLabelRunes       = 253

	// Cloud Monitoring REST v3 route, query parameters, and Stage 1 filter constants.
	cccMonitoringProjectsPathPrefix = "v3/projects/"
	cccMonitoringTimeSeriesSuffix   = "/timeSeries"
	cccQuerySep                     = "?"
	cccQueryParamFilter             = "filter"
	cccQueryParamStartTime          = "interval.startTime"
	cccQueryParamEndTime            = "interval.endTime"
	cccQueryParamView               = "view"
	cccQueryParamPageSize           = "pageSize"
	cccQueryParamPageToken          = "pageToken"
	cccQueryViewFull                = "FULL"

	cccMetricPendingPods       = "kubernetes.io/autoscaler/cluster_pending_pods_per_ccc"
	cccMetricLabelTypeUserPod  = "user_pod"
	cccMetricLabelReasonUnprov = "unable_to_provision"
	cccResourceTypeK8sEntity   = "k8s_entity"
	cccResourceEntityTypeCCC   = "ComputeClass"

	cccResourceLabelProject    = "project_id"
	cccResourceLabelLocation   = "location"
	cccResourceLabelCluster    = "cluster_name"
	cccResourceLabelEntityName = "entity_name"

	cccStage1FilterFormat = `metric.type=%q AND metric.labels.type=%q AND metric.labels.reason=%q AND resource.type=%q AND resource.labels.entity_type=%q AND resource.labels.project_id=%q AND resource.labels.cluster_name=%s`
	cccOneOfPrefix        = "one_of("
	cccOneOfSuffix        = ")"
	cccListSep            = ","

	// Synthetic TriageEvent fields for alert-exclude matching.
	cccObjectKind     = "ComputeClass"
	cccStockoutReason = "ComputeClassStockout"

	// JSON and numeric parsing helpers.
	cccJSONObjectPrefix    = "{"
	cccQuoteChar           = `"`
	cccIntBase             = 10
	cccIntBits             = 64
	cccFloatBits           = 64
	cccHTTPStatusOKMin     = http.StatusOK
	cccHTTPStatusOKMax     = http.StatusMultipleChoices
	cccBrokerPolicyBlocked = "SECURITY_POLICY_BLOCKED"

	// Prometheus k8s_event_watcher_ccc_polls_total{project, outcome} outcomes.
	cccPollOutcomeOK                = "ok"
	cccPollOutcomeTruncated         = "truncated"
	cccPollOutcome404Unsupported    = "404_unsupported"
	cccPollOutcome403IAM            = "403_iam"
	cccPollOutcome403Policy         = "403_policy"
	cccPollOutcome429Quota          = "429_quota"
	cccPollOutcomeSkippedNoIdentity = "skipped_no_identity"
	cccPollOutcomeError             = "error"

	// Prometheus k8s_event_watcher_ccc_alerts_total{cluster, project, location, outcome}
	// outcomes for metrics-only wiring (alert submission is wired in a follow-up PR).
	cccAlertOutcomeDetectedDryRun     = "detected_dry_run"
	cccAlertOutcomeClearedDryRun      = "cleared_dry_run"
	cccAlertOutcomeSuppressedExcluded = "suppressed_excluded"
	cccAlertOutcomeSuppressedCooldown = "suppressed_cooldown"
	cccAlertOutcomeSuppressedCap      = "suppressed_cap"
)

var (
	errCCCResponseTooLarge     = errors.New("monitoring response exceeds 8 MiB limit")
	errCCCResponseNotObject    = errors.New("monitoring response must be a JSON object")
	errCCCResponseTrailingData = errors.New("monitoring response has trailing data")
	errCCCHoldFileEmpty        = errors.New("hold file is empty")
	errCCCHoldFileNotObject    = errors.New("hold file must be a JSON object")
	errCCCHoldFileTrailingData = errors.New("hold file has trailing data")
	errCCCHoldFileBadCluster   = errors.New("hold file contains an incomplete cluster entry")
)

// cccWatchFileConfig is the JSON schema of ccc-watch.json rendered by the
// operator inside <agent>-event-watcher-alert-exclude.
type cccWatchFileConfig struct {
	CapacityMetricsEnabled *bool `json:"capacityMetricsEnabled"`
}

// cccHoldFile mirrors the operator's hold.json (<agent>-hold ConfigMap).
type cccHoldFile struct {
	All      bool                            `json:"all"`
	Clusters []agentv1alpha1.ScopeClusterRef `json:"clusters"`
	Reason   string                          `json:"reason"`
}

// monitoringTimeSeriesResponse is the Cloud Monitoring v3 timeSeries.list reply.
type monitoringTimeSeriesResponse struct {
	TimeSeries      []monitoringTimeSeries `json:"timeSeries"`
	NextPageToken   string                 `json:"nextPageToken"`
	ExecutionErrors []json.RawMessage      `json:"executionErrors,omitempty"`
}

type monitoringTimeSeries struct {
	Metric   monitoringMetric   `json:"metric"`
	Resource monitoringResource `json:"resource"`
	Points   []monitoringPoint  `json:"points"`
}

type monitoringMetric struct {
	Type   string            `json:"type"`
	Labels map[string]string `json:"labels"`
}

type monitoringResource struct {
	Type   string            `json:"type"`
	Labels map[string]string `json:"labels"`
}

type monitoringPoint struct {
	Interval monitoringTimeInterval `json:"interval"`
	Value    monitoringTypedValue   `json:"value"`
}

type monitoringTimeInterval struct {
	StartTime string `json:"startTime"`
	EndTime   string `json:"endTime"`
}

// monitoringTypedValue decodes Cloud Monitoring TypedValue numeric payloads
// (int64Value is encoded as a JSON string in Google REST APIs or as a number
// in fixtures; doubleValue is a JSON number).
type monitoringTypedValue struct {
	Int64Value  json.RawMessage `json:"int64Value,omitempty"`
	DoubleValue json.RawMessage `json:"doubleValue,omitempty"`
}

func (v monitoringTypedValue) asInt64() (int64, bool) {
	if len(v.Int64Value) > 0 {
		raw := strings.TrimSpace(string(v.Int64Value))
		raw = strings.TrimPrefix(raw, cccQuoteChar)
		raw = strings.TrimSuffix(raw, cccQuoteChar)
		if n, err := strconv.ParseInt(raw, cccIntBase, cccIntBits); err == nil {
			return n, true
		}
	}
	if len(v.DoubleValue) > 0 {
		raw := strings.TrimSpace(string(v.DoubleValue))
		raw = strings.TrimPrefix(raw, cccQuoteChar)
		raw = strings.TrimSuffix(raw, cccQuoteChar)
		if f, err := strconv.ParseFloat(raw, cccFloatBits); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) &&
			f >= float64(math.MinInt64) && f < float64(math.MaxInt64) {
			if f > 0 && f < 1 {
				return 1, true
			}
			return int64(f), true
		}
	}
	return 0, false
}

type cccBatch struct {
	project  string
	clusters []targetCluster
}

type cccBatchResult struct {
	batch   cccBatch
	series  []monitoringTimeSeries
	outcome string
	err     error
}

// cccWatcherConfig configures a cccWatcher instance.
type cccWatcherConfig struct {
	clusters     func() []targetCluster
	alertExclude func() []alertExcludeRule
	metrics      *metrics
	configFile   string
	holdFile     string
	persistPath  string
}

// cccWatcher polls Cloud Monitoring every --ccc-watch-interval for sustained
// GKE ComputeClass unable_to_provision stockouts, evaluates them through
// cccDetector, and records Prometheus metrics on :9095.
type cccWatcher struct {
	clusters     func() []targetCluster
	alertExclude func() []alertExcludeRule
	m            *metrics
	configFile   string
	holdFile     string
	persistPath  string

	detectorMu sync.Mutex
	detector   *cccDetector

	dryRunMu            sync.Mutex
	dryRunCounted       map[cccEpisodeKey]time.Time
	dryRunPendingClears map[cccEpisodeKey]int

	// Overridable seams for unit tests.
	brokerFn         func() (*clusterprofiles.Broker, error)
	httpClient       *http.Client
	now              func() time.Time
	callTimeout      time.Duration
	workers          int
	batchSize        int
	maxPages         int
	maxResponseBytes int64

	logMu            sync.Mutex
	loggedNoIdentity map[string]bool
}

func newCCCWatcher(cfg cccWatcherConfig) *cccWatcher {
	m := cfg.metrics
	if m == nil {
		m = newMetrics()
	}
	return &cccWatcher{
		clusters:            cfg.clusters,
		alertExclude:        cfg.alertExclude,
		m:                   m,
		configFile:          cfg.configFile,
		holdFile:            cfg.holdFile,
		persistPath:         cfg.persistPath,
		dryRunCounted:       make(map[cccEpisodeKey]time.Time),
		dryRunPendingClears: make(map[cccEpisodeKey]int),
		brokerFn:            clusterprofiles.BrokerFromEnv,
		callTimeout:         cccWatchCallTimeout,
		workers:             cccWatchMaxConcurrency,
		batchSize:           maxCCCClustersPerBatch,
		maxPages:            maxCCCPages,
		maxResponseBytes:    maxCCCResponseBytes,
		loggedNoIdentity:    make(map[string]bool),
	}
}

func newCCCWatcherFromFlags(f *flags, clusters func() []targetCluster, alertExclude func() []alertExcludeRule, m *metrics) *cccWatcher {
	persistPath := ""
	if !f.dryRun {
		persistPath = cccEpisodesPersistPath(f.dedupPersist)
	}
	return newCCCWatcher(cccWatcherConfig{
		clusters:     clusters,
		alertExclude: alertExclude,
		metrics:      m,
		configFile:   f.cccWatchConfigFile,
		holdFile:     f.holdFile,
		persistPath:  persistPath,
	})
}

func startCCCWatchIfEnabled(
	ctx context.Context,
	f *flags,
	clusters func() []targetCluster,
	alertExclude func() []alertExcludeRule,
	m *metrics,
	start func(context.Context, *cccWatcher, time.Duration),
) bool {
	if f.cccWatchInterval <= 0 {
		return false
	}
	cccw := newCCCWatcherFromFlags(f, clusters, alertExclude, m)
	log.Printf("k8s-event-watcher: ComputeClass capacity-metrics poll loop armed every %s (--ccc-watch-interval; config=%q, default off until enabled)",
		f.cccWatchInterval, f.cccWatchConfigFile)
	start(ctx, cccw, f.cccWatchInterval)
	return true
}

func (w *cccWatcher) getDetector() *cccDetector {
	w.detectorMu.Lock()
	defer w.detectorMu.Unlock()
	return w.detector
}

// ensureDetector lazily constructs cccDetector on the first enabled poll so
// default-off installs never create or write ccc-episodes.json on disk.
func (w *cccWatcher) ensureDetector() *cccDetector {
	w.detectorMu.Lock()
	defer w.detectorMu.Unlock()
	if w.detector == nil {
		w.detector = newCCCDetector(cccDetectorConfig{
			PersistPath: w.persistPath,
			Now:         w.clock,
			IsBackedOff: w.isDryRunEpisodeCounted,
		})
	}
	return w.detector
}

// isDryRunEpisodeCounted suppresses re-selection of an open incident episode
// that has already incremented detected_dry_run in this watcher process,
// keyed on (key, FirstUnhealthyAt). It runs outside cccDetector.mu.
func (w *cccWatcher) isDryRunEpisodeCounted(key cccEpisodeKey, _ time.Time) bool {
	d := w.getDetector()
	if d == nil {
		return false
	}
	ep, ok := d.Episode(key)
	if !ok || !ep.active() {
		return false
	}
	w.dryRunMu.Lock()
	countedAt, seen := w.dryRunCounted[key]
	w.dryRunMu.Unlock()
	return seen && countedAt.Equal(ep.FirstUnhealthyAt)
}

// deferCountedClears moves any cleared key that was counted as detected_dry_run
// in this watcher process out of dryRunCounted into dryRunPendingClears.
// Calling this before returning on a Persist() error ensures the failed poll
// emits zero alert metrics while preserving pending cleared_dry_run counts so
// pruneDryRunCounted cannot drop them as stale and a new episode on the same
// key is not confused with the old FirstUnhealthyAt. Bounded naturally by
// maxCCCEpisodes because only keys already in dryRunCounted can enter and no
// new detected_dry_run entries are recorded while Persist() fails.
func (w *cccWatcher) deferCountedClears(cleared []cccEpisodeKey) {
	if len(cleared) == 0 {
		return
	}
	w.dryRunMu.Lock()
	for _, key := range cleared {
		if _, wasCounted := w.dryRunCounted[key]; wasCounted {
			delete(w.dryRunCounted, key)
			w.dryRunPendingClears[key]++
		}
	}
	w.dryRunMu.Unlock()
}

func (w *cccWatcher) hasPendingClears() bool {
	w.dryRunMu.Lock()
	has := len(w.dryRunPendingClears) > 0
	w.dryRunMu.Unlock()
	return has
}

// flushPendingClears emits cleared_dry_run once per deferred close in
// deterministic key order after episode state persistence succeeds.
func (w *cccWatcher) flushPendingClears() {
	w.dryRunMu.Lock()
	if len(w.dryRunPendingClears) == 0 {
		w.dryRunMu.Unlock()
		return
	}
	pending := w.dryRunPendingClears
	w.dryRunPendingClears = make(map[cccEpisodeKey]int)
	w.dryRunMu.Unlock()

	keys := make([]cccEpisodeKey, 0, len(pending))
	for key := range pending {
		keys = append(keys, key)
	}
	slices.SortFunc(keys, compareCCCEpisodeKey)
	for _, key := range keys {
		if count := pending[key]; count > 0 {
			w.m.cccAlerts.WithLabelValues(key.Cluster, key.Project, key.Location, cccAlertOutcomeClearedDryRun).Add(float64(count))
		}
	}
}

// pruneDryRunCounted removes evicted or replaced episodes from dryRunCounted
// so memory stays bounded by maxCCCEpisodes without falsely counting evictions
// as cleared_dry_run.
func (w *cccWatcher) pruneDryRunCounted(d *cccDetector) {
	w.dryRunMu.Lock()
	snapshot := make(map[cccEpisodeKey]time.Time, len(w.dryRunCounted))
	for k, v := range w.dryRunCounted {
		snapshot[k] = v
	}
	w.dryRunMu.Unlock()

	var stale []cccEpisodeKey
	for key, countedAt := range snapshot {
		ep, ok := d.Episode(key)
		if !ok || !ep.active() || !ep.FirstUnhealthyAt.Equal(countedAt) {
			stale = append(stale, key)
		}
	}
	if len(stale) == 0 {
		return
	}
	w.dryRunMu.Lock()
	for _, key := range stale {
		if cur, ok := w.dryRunCounted[key]; ok && cur.Equal(snapshot[key]) {
			delete(w.dryRunCounted, key)
		}
	}
	w.dryRunMu.Unlock()
}

func (w *cccWatcher) clock() time.Time {
	if w.now != nil {
		return w.now()
	}
	return time.Now()
}

// runCCCWatchLoop polls once at start and then every interval until ctx ends.
func runCCCWatchLoop(ctx context.Context, w *cccWatcher, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	runCCCWatchLoopOn(ctx, w.poll, t.C)
}

func runCCCWatchLoopOn(ctx context.Context, pollFn func(context.Context), ticks <-chan time.Time) {
	pollFn(ctx)
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticks:
			pollFn(ctx)
		}
	}
}

// poll executes one ComputeClass capacity-metrics poll cycle across the live
// cluster set. Default-off config and holds fail closed without clearing open
// episodes.
func (w *cccWatcher) poll(ctx context.Context) {
	if ctx.Err() != nil {
		return
	}
	// 1. Check hot-reloaded ccc-watch.json; default OFF when absent or malformed.
	if !w.isCapacityMetricsEnabled() {
		return
	}

	// 2. Check broker availability; non-brokered installs skip silently.
	broker, err := w.brokerFn()
	if err != nil {
		w.m.cccPolls.WithLabelValues("", cccPollOutcomeError).Inc()
		log.Printf("k8s-event-watcher: ccc watch: broker config error: %v", err)
		return
	}
	if broker == nil {
		return
	}

	if w.clusters == nil {
		return
	}
	clusters := w.clusters()

	// 3. Check hot-reloaded hold.json; fail closed on unreadable/malformed files
	// and skip held clusters / spec.hold.all without bumping healthyTicks.
	hold, err := w.readHoldFile()
	if err != nil {
		w.m.cccPolls.WithLabelValues("", cccPollOutcomeError).Inc()
		log.Printf("k8s-event-watcher: ccc watch: fail-closed on hold file %s: %v", w.holdFile, err)
		if herr := w.evaluateHeldOnly(clusters); herr != nil {
			log.Printf("k8s-event-watcher: ccc watch: held-tick persist failed: %v", herr)
		} else {
			w.flushPendingClears()
		}
		return
	}
	if hold.All {
		if herr := w.evaluateHeldOnly(clusters); herr != nil {
			w.m.cccPolls.WithLabelValues("", cccPollOutcomeError).Inc()
			log.Printf("k8s-event-watcher: ccc watch: held-tick persist failed: %v", herr)
		} else {
			w.flushPendingClears()
		}
		return
	}
	holdMatcher := newCCCHoldMatcher(hold)

	// 4. Partition live clusters into identity-less skips, held clusters, and
	// eligible GKE clusters grouped by project.
	eligibleByProject := make(map[string][]targetCluster)
	seenClusters := make(map[cccClusterKey]bool)
	var heldClusters []cccClusterKey
	for _, tc := range clusters {
		if tc.ProjectID == "" || tc.Location == "" || tc.Name == "" {
			w.m.cccPolls.WithLabelValues("", cccPollOutcomeSkippedNoIdentity).Inc()
			w.logNoIdentityOnce(tc.Name)
			continue
		}
		ck := cccClusterKey{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
		if seenClusters[ck] {
			continue
		}
		seenClusters[ck] = true
		if holdMatcher.isHeld(ck) {
			heldClusters = append(heldClusters, ck)
			continue
		}
		eligibleByProject[tc.ProjectID] = append(eligibleByProject[tc.ProjectID], tc)
	}

	batches := buildCCCBatches(eligibleByProject, w.batchSize)
	now := w.clock().UTC()

	// 5. Query Cloud Monitoring for eligible batches with bounded concurrency.
	results := make([]cccBatchResult, len(batches))
	if len(batches) > 0 {
		hc := w.httpClient
		if hc == nil {
			hc = broker.HTTPClient()
		}
		workers := w.workers
		if workers <= 0 {
			workers = cccWatchMaxConcurrency
		}
		slots := make(chan struct{}, workers)
		var wg sync.WaitGroup
		for i, batch := range batches {
			wg.Add(1)
			go func(idx int, b cccBatch) {
				defer wg.Done()
				select {
				case slots <- struct{}{}:
					defer func() { <-slots }()
				case <-ctx.Done():
					return
				}
				series, outcome, qerr := w.queryStage1Batch(ctx, broker, hc, b, now)
				results[idx] = cccBatchResult{
					batch:   b,
					series:  series,
					outcome: outcome,
					err:     qerr,
				}
			}(i, batch)
		}
		wg.Wait()
	}
	if ctx.Err() != nil {
		return
	}

	// 6. Build cccDetector batches, apply alert-exclude rules before Evaluate
	// so excluded classes never consume episode or per-poll slots, and record
	// poll metrics.
	var excludeRules []alertExcludeRule
	if w.alertExclude != nil {
		excludeRules = w.alertExclude()
	}

	evalBatches := make([]cccPollBatch, 0, len(results)+1)
	if len(heldClusters) > 0 {
		evalBatches = append(evalBatches, cccPollBatch{
			Clusters: heldClusters,
			Status:   cccReadHeld,
		})
	}

	excludedAllowed := make(map[cccClusterKey]bool)
	completeClusters := make(map[cccClusterKey]bool)
	var excludedPoints []cccPoint

	for _, res := range results {
		clusterKeys := make([]cccClusterKey, 0, len(res.batch.clusters))
		batchClusterMap := make(map[cccClusterKey]bool, len(res.batch.clusters))
		for _, tc := range res.batch.clusters {
			ck := cccClusterKey{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
			clusterKeys = append(clusterKeys, ck)
			batchClusterMap[ck] = true
		}

		switch res.outcome {
		case cccPollOutcomeOK:
			parsed, parseErr := parseStage1Series(res.batch.project, batchClusterMap, res.series)
			if parseErr != nil {
				w.m.cccPolls.WithLabelValues(res.batch.project, cccPollOutcomeError).Inc()
				log.Printf("k8s-event-watcher: ccc watch: project %s Stage 1 response had undecodable point (preserving open episodes): %v",
					res.batch.project, parseErr)
				evalBatches = append(evalBatches, cccPollBatch{
					Clusters: clusterKeys,
					Status:   cccReadFailed,
				})
				continue
			}
			w.m.cccPolls.WithLabelValues(res.batch.project, res.outcome).Inc()
			for _, ck := range clusterKeys {
				completeClusters[ck] = true
			}
			kept := make([]cccPoint, 0, len(parsed))
			for _, pt := range parsed {
				if isCCCExcluded(excludeRules, pt.Key) {
					excludedAllowed[pt.Key.clusterKey()] = true
					excludedPoints = append(excludedPoints, pt)
					continue
				}
				kept = append(kept, pt)
			}
			evalBatches = append(evalBatches, cccPollBatch{
				Clusters: clusterKeys,
				Status:   cccReadComplete,
				Points:   kept,
			})
		case cccPollOutcomeTruncated:
			w.m.cccPolls.WithLabelValues(res.batch.project, res.outcome).Inc()
			log.Printf("k8s-event-watcher: ccc watch: project %s Stage 1 response truncated at %d pages; preserving open episodes",
				res.batch.project, w.effectiveMaxPages())
			evalBatches = append(evalBatches, cccPollBatch{
				Clusters: clusterKeys,
				Status:   cccReadTruncated,
			})
		default:
			w.m.cccPolls.WithLabelValues(res.batch.project, res.outcome).Inc()
			log.Printf("k8s-event-watcher: ccc watch: project %s Stage 1 query %s: %v",
				res.batch.project, res.outcome, res.err)
			evalBatches = append(evalBatches, cccPollBatch{
				Clusters: clusterKeys,
				Status:   cccReadFailed,
			})
		}
	}

	if len(evalBatches) == 0 {
		if w.hasPendingClears() {
			if d := w.getDetector(); d != nil {
				if _, err := d.Evaluate(nil); err != nil {
					w.m.cccPolls.WithLabelValues("", cccPollOutcomeError).Inc()
					log.Printf("k8s-event-watcher: ccc watch: episode state persist failed (deferring pending clears): %v", err)
					return
				}
				w.flushPendingClears()
			}
		}
		return
	}

	detector := w.ensureDetector()
	if len(excludeRules) > 0 && len(completeClusters) > 0 {
		// End tracking immediately for active episodes on complete-read
		// clusters that now match alert-exclude so excluded polls never accrue
		// healthy ticks, trigger false clears, or start a clear cooldown.
		detector.DropActiveMatching(func(key cccEpisodeKey) bool {
			return completeClusters[key.clusterKey()] && isCCCExcluded(excludeRules, key)
		})
	}
	decision, err := detector.Evaluate(evalBatches)
	w.deferCountedClears(decision.Cleared)
	w.pruneDryRunCounted(detector)
	if err != nil {
		w.m.cccPolls.WithLabelValues("", cccPollOutcomeError).Inc()
		log.Printf("k8s-event-watcher: ccc watch: episode state persist failed (skipping candidate emission): %v", err)
		return
	}
	w.flushPendingClears()

	// Count alert-excluded sustained series without passing them to cccDetector.
	if len(excludedPoints) > 0 {
		excludedBuckets, excludedNewest := bucketCCCPoints(excludedAllowed, excludedPoints, now)
		excludedKeys := make([]cccEpisodeKey, 0, len(excludedBuckets))
		for key := range excludedBuckets {
			excludedKeys = append(excludedKeys, key)
		}
		slices.SortFunc(excludedKeys, compareCCCEpisodeKey)
		for _, key := range excludedKeys {
			obs := evaluateCCCBuckets(excludedBuckets[key], excludedNewest[key], now)
			if obs.State == cccSeriesSustained {
				w.m.cccAlerts.WithLabelValues(key.Cluster, key.Project, key.Location, cccAlertOutcomeSuppressedExcluded).Inc()
			}
		}
	}

	// 7. Record metrics-only alert outcomes. Submission and RecordOutcome are
	// deliberately not wired in this change; dryRunCounted deduplicates
	// detected_dry_run to once per open (key, FirstUnhealthyAt) episode per
	// watcher process.
	for _, key := range decision.SuppressedCooldown {
		w.m.cccAlerts.WithLabelValues(key.Cluster, key.Project, key.Location, cccAlertOutcomeSuppressedCooldown).Inc()
	}
	for _, key := range decision.DeferredCap {
		w.m.cccAlerts.WithLabelValues(key.Cluster, key.Project, key.Location, cccAlertOutcomeSuppressedCap).Inc()
	}
	for _, key := range decision.DroppedCap {
		w.m.cccAlerts.WithLabelValues(key.Cluster, key.Project, key.Location, cccAlertOutcomeSuppressedCap).Inc()
	}
	for _, cand := range decision.Candidates {
		w.dryRunMu.Lock()
		w.dryRunCounted[cand.Key] = cand.FirstUnhealthyAt
		w.dryRunMu.Unlock()
		w.m.cccAlerts.WithLabelValues(cand.Key.Cluster, cand.Key.Project, cand.Key.Location, cccAlertOutcomeDetectedDryRun).Inc()
		log.Printf("k8s-event-watcher: ccc watch: [%s] detected sustained ComputeClass stockout %q (pending=%d, stuckBuckets=%d/%d, metrics-only)",
			cand.Key.Cluster, cand.Key.EntityName, cand.LatestCount, cand.StuckBuckets, cccFireWindowBuckets)
	}
}

func (w *cccWatcher) evaluateHeldOnly(clusters []targetCluster) error {
	seen := make(map[cccClusterKey]bool)
	held := make([]cccClusterKey, 0, len(clusters))
	for _, tc := range clusters {
		ck := cccClusterKey{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
		if !cccClusterKeyValid(ck) || seen[ck] {
			continue
		}
		seen[ck] = true
		held = append(held, ck)
	}
	if len(held) == 0 {
		if !w.hasPendingClears() {
			return nil
		}
		d := w.getDetector()
		if d == nil {
			return nil
		}
		_, err := d.Evaluate(nil)
		return err
	}
	_, err := w.ensureDetector().Evaluate([]cccPollBatch{{Clusters: held, Status: cccReadHeld}})
	return err
}

func (w *cccWatcher) logNoIdentityOnce(clusterName string) {
	w.logMu.Lock()
	already := w.loggedNoIdentity[clusterName]
	w.loggedNoIdentity[clusterName] = true
	w.logMu.Unlock()
	if !already {
		log.Printf("k8s-event-watcher: ccc watch: skipping cluster %q (missing GKE project/location identity)", clusterName)
	}
}

func (w *cccWatcher) effectiveMaxPages() int {
	if w.maxPages > 0 {
		return w.maxPages
	}
	return maxCCCPages
}

func (w *cccWatcher) effectiveMaxResponseBytes() int64 {
	if w.maxResponseBytes > 0 {
		return w.maxResponseBytes
	}
	return maxCCCResponseBytes
}

// isCapacityMetricsEnabled reads --ccc-watch-config-file on every tick.
// Missing, empty, non-object, malformed, or absent-field files fail closed
// (default OFF).
func (w *cccWatcher) isCapacityMetricsEnabled() bool {
	if w.configFile == "" {
		return false
	}
	raw, err := os.ReadFile(w.configFile) // #nosec G304 -- operator-configured --ccc-watch-config-file path
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			log.Printf("k8s-event-watcher: ccc watch: unreadable config %s (defaulting off): %v", w.configFile, err)
		}
		return false
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return false
	}
	if !bytes.HasPrefix(trimmed, []byte(cccJSONObjectPrefix)) {
		log.Printf("k8s-event-watcher: ccc watch: malformed config %s (expected JSON object; defaulting off)", w.configFile)
		return false
	}
	var cfg cccWatchFileConfig
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	if err := dec.Decode(&cfg); err != nil {
		log.Printf("k8s-event-watcher: ccc watch: malformed config %s (defaulting off): %v", w.configFile, err)
		return false
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		log.Printf("k8s-event-watcher: ccc watch: malformed config %s (trailing data; defaulting off)", w.configFile)
		return false
	}
	return cfg.CapacityMetricsEnabled != nil && *cfg.CapacityMetricsEnabled
}

// readHoldFile reads --hold-file on every tick. When configured, any missing,
// unreadable, empty, non-object, trailing-data, malformed, or incomplete
// cluster entry fails closed by returning an error.
func (w *cccWatcher) readHoldFile() (cccHoldFile, error) {
	if w.holdFile == "" {
		return cccHoldFile{}, nil
	}
	raw, err := os.ReadFile(w.holdFile) // #nosec G304 -- operator-configured --hold-file path
	if err != nil {
		return cccHoldFile{}, err
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return cccHoldFile{}, errCCCHoldFileEmpty
	}
	if !bytes.HasPrefix(trimmed, []byte(cccJSONObjectPrefix)) {
		return cccHoldFile{}, errCCCHoldFileNotObject
	}
	var hold cccHoldFile
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	if err := dec.Decode(&hold); err != nil {
		return cccHoldFile{}, err
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		return cccHoldFile{}, errCCCHoldFileTrailingData
	}
	for _, c := range hold.Clusters {
		if c.ProjectID == "" || c.Location == "" || c.ClusterName == "" {
			return cccHoldFile{}, errCCCHoldFileBadCluster
		}
	}
	return hold, nil
}

// cccHoldMatcher matches spec.hold.clusters with the same project-number rules
// enforced by credential_proxy (scope_exclude.py) and kube-proxy (hold.go):
// an all-digit projectId in hold.clusters matches (location, cluster) in any
// project, and any target cluster whose ProjectID is all digits fails closed
// whenever hold.clusters is non-empty.
type cccHoldMatcher struct {
	exact           map[cccClusterKey]bool
	numbered        map[[2]string]bool
	hasHeldClusters bool
}

func newCCCHoldMatcher(hold cccHoldFile) cccHoldMatcher {
	m := cccHoldMatcher{
		exact:           make(map[cccClusterKey]bool, len(hold.Clusters)),
		numbered:        make(map[[2]string]bool),
		hasHeldClusters: len(hold.Clusters) > 0,
	}
	for _, c := range hold.Clusters {
		m.exact[cccClusterKey{Project: c.ProjectID, Location: c.Location, Cluster: c.ClusterName}] = true
		if isAllDigits(c.ProjectID) {
			m.numbered[[2]string{c.Location, c.ClusterName}] = true
		}
	}
	return m
}

func (m cccHoldMatcher) isHeld(ck cccClusterKey) bool {
	if !m.hasHeldClusters {
		return false
	}
	if m.exact[ck] || m.numbered[[2]string{ck.Location, ck.Cluster}] {
		return true
	}
	return isAllDigits(ck.Project)
}

// buildCCCBatches deterministically groups clusters by project and splits each
// project into batches of at most batchSize clusters.
func buildCCCBatches(byProject map[string][]targetCluster, batchSize int) []cccBatch {
	if batchSize <= 0 {
		batchSize = maxCCCClustersPerBatch
	}
	projects := make([]string, 0, len(byProject))
	for p := range byProject {
		projects = append(projects, p)
	}
	sort.Strings(projects)
	var batches []cccBatch
	for _, project := range projects {
		list := append([]targetCluster(nil), byProject[project]...)
		sort.Slice(list, func(i, j int) bool {
			if list[i].Name != list[j].Name {
				return list[i].Name < list[j].Name
			}
			return list[i].Location < list[j].Location
		})
		for start := 0; start < len(list); start += batchSize {
			end := min(start+batchSize, len(list))
			batches = append(batches, cccBatch{
				project:  project,
				clusters: list[start:end],
			})
		}
	}
	return batches
}

// buildStage1Filter formats the Stage 1 Cloud Monitoring filter for one
// project batch, anchored on project_id and cluster_name (single or one_of).
func buildStage1Filter(project string, clusters []targetCluster) string {
	seenNames := make(map[string]bool, len(clusters))
	names := make([]string, 0, len(clusters))
	for _, tc := range clusters {
		if !seenNames[tc.Name] {
			seenNames[tc.Name] = true
			names = append(names, tc.Name)
		}
	}
	sort.Strings(names)
	var clusterClause string
	if len(names) == 1 {
		clusterClause = strconv.Quote(names[0])
	} else {
		quoted := make([]string, len(names))
		for i, n := range names {
			quoted[i] = strconv.Quote(n)
		}
		clusterClause = cccOneOfPrefix + strings.Join(quoted, cccListSep) + cccOneOfSuffix
	}
	return fmt.Sprintf(
		cccStage1FilterFormat,
		cccMetricPendingPods,
		cccMetricLabelTypeUserPod,
		cccMetricLabelReasonUnprov,
		cccResourceTypeK8sEntity,
		cccResourceEntityTypeCCC,
		project,
		clusterClause,
	)
}

func (w *cccWatcher) queryStage1Batch(
	ctx context.Context,
	broker *clusterprofiles.Broker,
	hc *http.Client,
	batch cccBatch,
	now time.Time,
) ([]monitoringTimeSeries, string, error) {
	baseURL := broker.WatcherGCPBaseURL(clusterprofiles.MonitoringAPIHost) +
		cccMonitoringProjectsPathPrefix +
		url.PathEscape(batch.project) +
		cccMonitoringTimeSeriesSuffix
	filterExpr := buildStage1Filter(batch.project, batch.clusters)
	startTime := now.Add(-cccWatchWindow).UTC().Format(time.RFC3339)
	endTime := now.UTC().Format(time.RFC3339)
	pageSize := strconv.Itoa(maxCCCPageSize)

	pages := w.effectiveMaxPages()
	var all []monitoringTimeSeries
	pageToken := ""
	for page := 0; page < pages; page++ {
		params := url.Values{}
		params.Set(cccQueryParamFilter, filterExpr)
		params.Set(cccQueryParamStartTime, startTime)
		params.Set(cccQueryParamEndTime, endTime)
		params.Set(cccQueryParamView, cccQueryViewFull)
		params.Set(cccQueryParamPageSize, pageSize)
		if pageToken != "" {
			params.Set(cccQueryParamPageToken, pageToken)
		}
		parsed, outcome, err := w.fetchMonitoringPage(ctx, hc, baseURL+cccQuerySep+params.Encode())
		if err != nil {
			return nil, outcome, err
		}
		all = append(all, parsed.TimeSeries...)
		if parsed.NextPageToken == "" {
			return all, cccPollOutcomeOK, nil
		}
		pageToken = parsed.NextPageToken
	}
	// Reached maxPages and the server still returned a non-empty nextPageToken.
	return all, cccPollOutcomeTruncated, nil
}

func (w *cccWatcher) fetchMonitoringPage(ctx context.Context, hc *http.Client, rawURL string) (monitoringTimeSeriesResponse, string, error) {
	timeout := w.callTimeout
	if timeout <= 0 {
		timeout = cccWatchCallTimeout
	}
	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	// #nosec G704 -- URL targets the operator-configured watcher broker and resolved Monitoring host
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, rawURL, nil)
	if err != nil {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, fmt.Errorf("build monitoring request: %w", err)
	}
	resp, err := hc.Do(req) // #nosec G704 -- same operator-configured broker URL
	if err != nil {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, fmt.Errorf("monitoring GET: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	if resp.StatusCode < cccHTTPStatusOKMin || resp.StatusCode >= cccHTTPStatusOKMax {
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, maxCCCErrorBodyBytes))
		code := extractBrokerErrorCode(errBody)
		outcome := classifyCCCMonitoringHTTPError(resp.StatusCode, code)
		if code != "" {
			return monitoringTimeSeriesResponse{}, outcome, fmt.Errorf("monitoring status %d (code=%s)", resp.StatusCode, code)
		}
		return monitoringTimeSeriesResponse{}, outcome, fmt.Errorf("monitoring status %d", resp.StatusCode)
	}

	limit := w.effectiveMaxResponseBytes()
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, fmt.Errorf("read monitoring body: %w", err)
	}
	if int64(len(body)) > limit {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, errCCCResponseTooLarge
	}
	trimmed := bytes.TrimSpace(body)
	if !bytes.HasPrefix(trimmed, []byte(cccJSONObjectPrefix)) {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, errCCCResponseNotObject
	}
	var parsed monitoringTimeSeriesResponse
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	if err := dec.Decode(&parsed); err != nil {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, fmt.Errorf("decode monitoring response: %w", err)
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, errCCCResponseTrailingData
	}
	if len(parsed.ExecutionErrors) > 0 {
		return monitoringTimeSeriesResponse{}, cccPollOutcomeError, fmt.Errorf("monitoring response contained %d executionErrors", len(parsed.ExecutionErrors))
	}
	return parsed, cccPollOutcomeOK, nil
}

// classifyCCCMonitoringHTTPError maps non-2xx Cloud Monitoring / broker HTTP
// responses to the closed k8s_event_watcher_ccc_polls_total outcome set.
func classifyCCCMonitoringHTTPError(statusCode int, brokerCode string) string {
	switch statusCode {
	case http.StatusNotFound:
		return cccPollOutcome404Unsupported
	case http.StatusTooManyRequests:
		return cccPollOutcome429Quota
	case http.StatusForbidden:
		if brokerCode == cccBrokerPolicyBlocked {
			return cccPollOutcome403Policy
		}
		return cccPollOutcome403IAM
	default:
		return cccPollOutcomeError
	}
}

func extractBrokerErrorCode(body []byte) string {
	var env struct {
		Code string `json:"code"`
	}
	if err := json.Unmarshal(body, &env); err != nil {
		return ""
	}
	return sanitizeCCCLabelLimit(env.Code, maxCCCErrorCodeRunes)
}

// parseStage1Series converts raw Cloud Monitoring TimeSeries rows into
// sanitized cccPoints scoped strictly to the requested project and batchClusters.
// Any undecodable endTime or value on an in-scope series returns an error so
// the caller fails the batch closed instead of mistaking dropped points for
// healthy recovery.
func parseStage1Series(project string, batchClusters map[cccClusterKey]bool, series []monitoringTimeSeries) ([]cccPoint, error) {
	var points []cccPoint
	for _, ts := range series {
		entityName := sanitizeCCCLabel(ts.Resource.Labels[cccResourceLabelEntityName])
		if entityName == "" {
			continue
		}
		proj := sanitizeCCCLabel(ts.Resource.Labels[cccResourceLabelProject])
		if proj != project {
			continue
		}
		loc := sanitizeCCCLabel(ts.Resource.Labels[cccResourceLabelLocation])
		cluster := sanitizeCCCLabel(ts.Resource.Labels[cccResourceLabelCluster])
		ck := cccClusterKey{Project: proj, Location: loc, Cluster: cluster}
		if !batchClusters[ck] {
			continue
		}
		key := cccEpisodeKey{
			Project:    proj,
			Location:   loc,
			Cluster:    cluster,
			EntityName: entityName,
		}
		for _, pt := range ts.Points {
			endTime, err := time.Parse(time.RFC3339Nano, pt.Interval.EndTime)
			if err != nil {
				return nil, fmt.Errorf("invalid point endTime %q for %s/%s: %w", sanitizeCCCLabelLimit(pt.Interval.EndTime, maxCCCErrorCodeRunes), cluster, entityName, err)
			}
			val, ok := pt.Value.asInt64()
			if !ok {
				return nil, fmt.Errorf("undecodable point value for %s/%s", cluster, entityName)
			}
			points = append(points, cccPoint{
				Key:     key,
				EndTime: endTime.UTC(),
				Value:   val,
			})
		}
	}
	return points, nil
}

// sanitizeCCCLabel strips Unicode control characters and caps labels at
// maxCCCLabelRunes (253) runes so untrusted ComputeClass or resource labels
// cannot inject log control characters or unbounded strings.
func sanitizeCCCLabel(s string) string {
	return sanitizeCCCLabelLimit(s, maxCCCLabelRunes)
}

func sanitizeCCCLabelLimit(s string, maxRunes int) string {
	var b strings.Builder
	b.Grow(min(len(s), maxRunes))
	count := 0
	for _, r := range s {
		if unicode.IsControl(r) {
			continue
		}
		if count >= maxRunes {
			break
		}
		b.WriteRune(r)
		count++
	}
	return b.String()
}

// isCCCExcluded evaluates the watcher's alert-exclude rules against a
// cluster-scoped ComputeClass stockout. Namespace rules ignore empty Namespace.
func isCCCExcluded(rules []alertExcludeRule, key cccEpisodeKey) bool {
	if len(rules) == 0 {
		return false
	}
	return alertExcluded(rules, TriageEvent{
		Cluster:      key.Cluster,
		Project:      key.Project,
		Location:     key.Location,
		KindOfObject: cccObjectKind,
		Name:         key.EntityName,
		Key:          EventKey{Reason: cccStockoutReason},
	})
}

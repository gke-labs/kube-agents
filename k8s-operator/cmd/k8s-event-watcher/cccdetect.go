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
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"
)

const (
	// cccSchemaVersion is the on-disk schema version written to
	// ccc-episodes.json. A file with any other version (after an upgrade that
	// skipped releases or a rollback) is discarded, started empty, and
	// rewritten in this version.
	cccSchemaVersion = 1

	// cccWatchWindow is the lookback window [now - 15m, now] for Stage 1
	// unable_to_provision pending-pod samples. Points outside this window are
	// ignored when bucketing and classifying.
	cccWatchWindow = 15 * time.Minute
	// cccBucketWidth is the 1-minute alignment width for Stage 1 end timestamps.
	cccBucketWidth = time.Minute
	// cccMaxStaleness is the maximum age of the newest sample before a series
	// is classified as stale (60s period + 120s lag + 60s margin). 4m00s is
	// fresh; 4m01s is stale.
	cccMaxStaleness = 4 * time.Minute
	// cccFireWindowBuckets is the trailing count of 1-minute buckets ending at
	// the newest bucket examined by the fire rule.
	cccFireWindowBuckets = 6
	// cccFireMinStuckBuckets is the minimum number of buckets in
	// cccFireWindowBuckets with value > 0 required to fire, with the newest
	// bucket itself > 0 (5 of the last 6 tolerates a single 1-minute backoff dip).
	cccFireMinStuckBuckets = 5
	// cccRecoveryTicks is the number of consecutive healthy complete polls
	// required to clear an active episode.
	cccRecoveryTicks = 2
	// cccRecoveryCooldown is the post-recovery cooldown started when an active
	// episode clears. The entry stays persisted until now >= CooldownUntil.
	cccRecoveryCooldown = 4 * time.Hour

	// maxCCCEpisodes caps the total number of tracked entries (active episodes
	// plus cooldown-only entries) held in memory and written to disk.
	maxCCCEpisodes = 4096
	// maxCCCAlertsPerPoll caps the number of new alert candidates selected per
	// poll. The install-wide daily cap lives in Session KV's triage gate, not here.
	maxCCCAlertsPerPoll = 2

	// cccEvictTierCooldownOnly through cccEvictTierActiveAlerted order eviction
	// when the store is at maxEpisodes after pruning expired cooldowns (lowest
	// tier is evicted first). Active alerted episodes are evicted last so an
	// ongoing stuck incident does not emit duplicate alerts.
	cccEvictTierCooldownOnly    = 0
	cccEvictTierRecovering      = 1
	cccEvictTierActiveUnalerted = 2
	cccEvictTierActiveAlerted   = 3

	// State-file naming and formatting, matching dedupCache's atomic write
	// convention (temp file + rename, mode 0600, 2-space indented JSON).
	cccEpisodesFilename  = "ccc-episodes.json"
	cccEpisodesTmpSuffix = ".tmp"
	cccEpisodesFileMode  = 0o600
	cccJSONIndent        = "  "

	cccLogReadErrFormat     = "k8s-event-watcher: ccc detect: read %s (starting empty): %v"
	cccLogDecodeErrFormat   = "k8s-event-watcher: ccc detect: decode %s (starting empty and rewriting): %v"
	cccLogBadVersionFormat  = "k8s-event-watcher: ccc detect: %s has schemaVersion=%d, want %d (starting empty and rewriting)"
	cccLogRewriteErrFormat  = "k8s-event-watcher: ccc detect: rewrite %s: %v"
	cccErrMarshalSnapFormat = "ccc detect: marshal snapshot: %w"
	cccErrWriteSnapFormat   = "ccc detect: write %s: %w"
	cccErrRenameSnapFormat  = "ccc detect: rename %s -> %s: %w"
)

// cccClusterKey identifies one GKE cluster across projects and locations.
type cccClusterKey struct {
	Project  string
	Location string
	Cluster  string
}

func (k cccClusterKey) valid() bool {
	return k.Project != "" && k.Location != "" && k.Cluster != ""
}

// cccEpisodeKey identifies one ComputeClass on a GKE cluster.
type cccEpisodeKey struct {
	Project    string `json:"project"`
	Location   string `json:"location"`
	Cluster    string `json:"cluster"`
	EntityName string `json:"entityName"`
}

func (k cccEpisodeKey) clusterKey() cccClusterKey {
	return cccClusterKey{Project: k.Project, Location: k.Location, Cluster: k.Cluster}
}

func (k cccEpisodeKey) valid() bool {
	return k.clusterKey().valid() && k.EntityName != ""
}

func compareCCCEpisodeKey(a, b cccEpisodeKey) int {
	if c := strings.Compare(a.Project, b.Project); c != 0 {
		return c
	}
	if c := strings.Compare(a.Location, b.Location); c != 0 {
		return c
	}
	if c := strings.Compare(a.Cluster, b.Cluster); c != 0 {
		return c
	}
	return strings.Compare(a.EntityName, b.EntityName)
}

// cccPoint is one parsed sample from the unable_to_provision pending-pods
// series. Points with an empty EntityName (non-ComputeClass workloads) or an
// incomplete cluster identity are dropped during bucketing.
type cccPoint struct {
	Key     cccEpisodeKey
	EndTime time.Time
	Value   int64
}

// cccReadStatus classifies the outcome of reading Stage 1 metrics for a batch
// of clusters on one poll. Only cccReadComplete updates or clears episodes.
type cccReadStatus uint8

const (
	// cccReadComplete means the query succeeded across all pages with no truncation.
	cccReadComplete cccReadStatus = iota
	// cccReadTruncated means the query stopped at the page cap with a non-empty
	// nextPageToken; open episodes are preserved and never cleared.
	cccReadTruncated
	// cccReadFailed means the query failed (HTTP error, size-cap overflow,
	// timeout, or decode error); open episodes are preserved and never cleared.
	cccReadFailed
	// cccReadHeld means the cluster (or whole install) is held; open episodes
	// do not tick.
	cccReadHeld
)

// cccPollBatch is one cluster-batch's Stage 1 input for a single poll.
type cccPollBatch struct {
	// Clusters lists every cluster covered by this batch.
	Clusters []cccClusterKey
	// Status is the outcome of reading those clusters.
	Status cccReadStatus
	// Points holds parsed unable_to_provision samples for Clusters. Ignored
	// unless Status == cccReadComplete.
	Points []cccPoint
}

// cccSeriesState classifies one ComputeClass's bucketed Stage 1 points.
type cccSeriesState uint8

const (
	cccSeriesAbsent cccSeriesState = iota
	cccSeriesSustained
	cccSeriesPendingShort
	cccSeriesHealthy
	cccSeriesStale
)

// cccSeriesObservation is the evaluation result for one ComputeClass on a poll.
type cccSeriesObservation struct {
	State        cccSeriesState
	NewestEnd    time.Time
	LatestCount  int64
	StuckBuckets int
}

// cccEpisode tracks one ComputeClass's active stuck period and/or post-recovery
// cooldown. FirstUnhealthyAt is zero when the entry holds only a cooldown that
// outlived a cleared episode.
type cccEpisode struct {
	FirstUnhealthyAt time.Time `json:"firstUnhealthyAt,omitzero"`
	LastAlertAt      time.Time `json:"lastAlertAt,omitzero"`
	HealthyTicks     int       `json:"healthyTicks,omitempty"`
	CooldownUntil    time.Time `json:"cooldownUntil,omitzero"`
}

func (e *cccEpisode) active() bool {
	return !e.FirstUnhealthyAt.IsZero()
}

func (e *cccEpisode) evictionTier() int {
	if !e.active() {
		return cccEvictTierCooldownOnly
	}
	if e.HealthyTicks > 0 {
		return cccEvictTierRecovering
	}
	if e.LastAlertAt.IsZero() {
		return cccEvictTierActiveUnalerted
	}
	return cccEvictTierActiveAlerted
}

func (e *cccEpisode) evictionTime() time.Time {
	if !e.active() {
		return e.CooldownUntil
	}
	return e.FirstUnhealthyAt
}

// cccAlertOutcome is the caller's report after attempting to emit a selected
// alert candidate (gate ask + gateway submit in a later slice). The zero value
// is unknown and never marks an episode alerted.
type cccAlertOutcome uint8

const (
	cccOutcomeUnknown cccAlertOutcome = iota
	// cccOutcomeAccepted means the alert and its investigation run were
	// accepted. Only this outcome stamps LastAlertAt on the active episode.
	cccOutcomeAccepted
	// cccOutcomeRetryLater means the attempt failed transiently (for example
	// rate_limited, unavailable, or timeout). The episode stays unalerted with
	// the same FirstUnhealthyAt so a later poll can retry it.
	cccOutcomeRetryLater
	// cccOutcomeRefused means the gateway refused the submission with a
	// non-transient reason (for example profile_unknown, tier_not_allowed, or
	// invalid). The episode stays unalerted; the caller's refusal back-off
	// policy (wired via cccDetectorConfig.IsBackedOff) decides when to suppress
	// future polls without consuming a per-poll alert slot.
	cccOutcomeRefused
)

// cccAlertCandidate is one sustained, unalerted, non-cooldown ComputeClass
// selected for emission on a poll.
type cccAlertCandidate struct {
	Key              cccEpisodeKey
	FirstUnhealthyAt time.Time
	NewestEnd        time.Time
	LatestCount      int64
	StuckBuckets     int
}

// IsRecent reports whether the candidate's newest sample is still within
// cccMaxStaleness (4m inclusive) of now. Callers dispatching candidates can
// re-check this immediately before emitting a later candidate in the batch.
func (c cccAlertCandidate) IsRecent(now time.Time) bool {
	return cccIsRecent(c.NewestEnd, now)
}

// cccPollDecision is the deterministic output of one Evaluate call. All slices
// except Candidates are sorted by key; Candidates is in selection order (oldest
// FirstUnhealthyAt first, rotated past the previous poll's cursor).
type cccPollDecision struct {
	Candidates         []cccAlertCandidate
	Cleared            []cccEpisodeKey
	SuppressedCooldown []cccEpisodeKey
	SuppressedBackoff  []cccEpisodeKey
	DeferredCap        []cccEpisodeKey
}

// cccStateSnapshot is the versioned JSON representation of ccc-episodes.json.
type cccStateSnapshot struct {
	SchemaVersion int                    `json:"schemaVersion"`
	CursorKey     *cccEpisodeKey         `json:"cursorKey,omitempty"`
	CursorAt      time.Time              `json:"cursorAt,omitzero"`
	Episodes      []cccStateSnapshotItem `json:"episodes"`
}

type cccStateSnapshotItem struct {
	Key     cccEpisodeKey `json:"key"`
	Episode cccEpisode    `json:"episode"`
}

// cccDetectorConfig configures a cccDetector.
type cccDetectorConfig struct {
	// PersistPath is the path to ccc-episodes.json (typically returned by
	// cccEpisodesPersistPath). Empty disables disk persistence (memory-only).
	PersistPath string
	// MaxEpisodes caps tracked entries (active episodes plus cooldown-only
	// entries). Zero or negative uses maxCCCEpisodes (4096).
	MaxEpisodes int
	// MaxAlertsPerPoll caps candidates returned by one Evaluate call. Zero or
	// negative uses maxCCCAlertsPerPoll (2).
	MaxAlertsPerPoll int
	// IsBackedOff is an optional seam for the caller's in-memory refusal
	// back-off ladder (per-class or install-wide). When non-nil and returning
	// true for an eligible candidate, Evaluate places it in SuppressedBackoff
	// without spending a per-poll slot or marking it alerted.
	IsBackedOff func(key cccEpisodeKey, now time.Time) bool
}

// cccDetector holds the ComputeClass episode state machine, selection cursor,
// and optional atomic persistence. Safe for concurrent use; disk writes are
// serialized outside mu via writeMu (matching dedupCache).
type cccDetector struct {
	mu               sync.Mutex
	writeMu          sync.Mutex
	persistPath      string
	maxEpisodes      int
	maxAlertsPerPoll int
	isBackedOff      func(key cccEpisodeKey, now time.Time) bool
	episodes         map[cccEpisodeKey]*cccEpisode
	cursorKey        *cccEpisodeKey
	cursorAt         time.Time
	now              func() time.Time
}

// cccEpisodesPersistPath returns the path to ccc-episodes.json in the
// directory of dedupPersist (--dedup-persist is a file path), or "" when
// dedupPersist is empty.
func cccEpisodesPersistPath(dedupPersist string) string {
	if dedupPersist == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(dedupPersist), cccEpisodesFilename)
}

// newCCCDetector constructs a cccDetector and, when cfg.PersistPath is set,
// restores state from disk. A missing file, corrupt JSON, or unknown schema
// version starts empty and rewrites the file in cccSchemaVersion.
func newCCCDetector(cfg cccDetectorConfig) *cccDetector {
	maxEpisodes := cfg.MaxEpisodes
	if maxEpisodes <= 0 {
		maxEpisodes = maxCCCEpisodes
	}
	maxAlerts := cfg.MaxAlertsPerPoll
	if maxAlerts <= 0 {
		maxAlerts = maxCCCAlertsPerPoll
	}
	d := &cccDetector{
		persistPath:      cfg.PersistPath,
		maxEpisodes:      maxEpisodes,
		maxAlertsPerPoll: maxAlerts,
		isBackedOff:      cfg.IsBackedOff,
		episodes:         make(map[cccEpisodeKey]*cccEpisode),
	}
	d.restore()
	return d
}

func (d *cccDetector) clock() time.Time {
	if d.now != nil {
		return d.now()
	}
	return time.Now()
}

// cccIsRecent reports whether newestEnd is non-zero and no older than
// cccMaxStaleness relative to now (4m00s inclusive).
func cccIsRecent(newestEnd, now time.Time) bool {
	if newestEnd.IsZero() {
		return false
	}
	return !newestEnd.UTC().Before(now.UTC().Add(-cccMaxStaleness))
}

// evaluateCCCBuckets classifies one ComputeClass's 1-minute bucketed
// unable_to_provision pending-pod counts as of now. Freshness checks newestEnd
// (falling back to the newest bucket timestamp when newestEnd is zero) against
// now - cccMaxStaleness (inclusive). Firing requires the newest fresh bucket
// to be > 0 and at least cccFireMinStuckBuckets (5) of the trailing
// cccFireWindowBuckets (6) 1-minute buckets ending at the newest bucket to be > 0.
func evaluateCCCBuckets(buckets map[time.Time]int64, newestEnd, now time.Time) cccSeriesObservation {
	if len(buckets) == 0 {
		return cccSeriesObservation{State: cccSeriesAbsent}
	}
	var newest time.Time
	first := true
	for ts := range buckets {
		if first || ts.After(newest) {
			newest = ts
			first = false
		}
	}
	latest := buckets[newest]
	freshnessAt := newestEnd
	if freshnessAt.IsZero() {
		freshnessAt = newest
	}
	freshnessAt = freshnessAt.UTC()
	if !cccIsRecent(freshnessAt, now) {
		return cccSeriesObservation{State: cccSeriesStale, NewestEnd: freshnessAt, LatestCount: latest}
	}
	if latest <= 0 {
		return cccSeriesObservation{State: cccSeriesHealthy, NewestEnd: freshnessAt, LatestCount: latest}
	}
	stuck := 0
	for step := range cccFireWindowBuckets {
		ts := newest.Add(-time.Duration(step) * cccBucketWidth)
		if buckets[ts] > 0 {
			stuck++
		}
	}
	if stuck >= cccFireMinStuckBuckets {
		return cccSeriesObservation{
			State:        cccSeriesSustained,
			NewestEnd:    freshnessAt,
			LatestCount:  latest,
			StuckBuckets: stuck,
		}
	}
	return cccSeriesObservation{
		State:        cccSeriesPendingShort,
		NewestEnd:    freshnessAt,
		LatestCount:  latest,
		StuckBuckets: stuck,
	}
}

// bucketCCCPoints groups points for allowedClusters inside [now - 15m, now]
// into 1-minute truncated UTC buckets per valid ComputeClass key, dropping
// empty entity names, incomplete keys, zero timestamps, and out-of-window
// samples. Positive values within the same bucket are summed; zero/non-positive
// values establish an explicit 0 bucket without erasing a positive value.
func bucketCCCPoints(
	allowedClusters map[cccClusterKey]bool,
	points []cccPoint,
	nowUTC time.Time,
) (map[cccEpisodeKey]map[time.Time]int64, map[cccEpisodeKey]time.Time) {
	windowStart := nowUTC.Add(-cccWatchWindow)
	bucketsByKey := make(map[cccEpisodeKey]map[time.Time]int64)
	newestEndByKey := make(map[cccEpisodeKey]time.Time)
	for _, pt := range points {
		if !pt.Key.valid() || !allowedClusters[pt.Key.clusterKey()] || pt.EndTime.IsZero() {
			continue
		}
		endUTC := pt.EndTime.UTC()
		if endUTC.Before(windowStart) || endUTC.After(nowUTC) {
			continue
		}
		if prev, seen := newestEndByKey[pt.Key]; !seen || endUTC.After(prev) {
			newestEndByKey[pt.Key] = endUTC
		}
		bucket := endUTC.Truncate(cccBucketWidth)
		buckets := bucketsByKey[pt.Key]
		if buckets == nil {
			buckets = make(map[time.Time]int64)
			bucketsByKey[pt.Key] = buckets
		}
		if pt.Value > 0 {
			buckets[bucket] += pt.Value
		} else if _, exists := buckets[bucket]; !exists {
			buckets[bucket] = 0
		}
	}
	return bucketsByKey, newestEndByKey
}

// Evaluate processes one poll's Stage 1 batches as of d.clock(), updating
// episodes, clearing recovered episodes into a 4-hour cooldown, selecting at
// most MaxAlertsPerPoll new alert candidates, and atomically persisting state
// whenever it changed. Returns any persistence error (state remains updated in
// memory so the caller can decide how to proceed).
func (d *cccDetector) Evaluate(batches []cccPollBatch) (cccPollDecision, error) {
	now := d.clock().UTC()

	// If any batch marks a cluster held, failed, or truncated, treat that
	// cluster as incomplete for the entire poll (fail closed).
	blockedClusters := make(map[cccClusterKey]bool)
	completeClusters := make(map[cccClusterKey]bool)
	for _, batch := range batches {
		if batch.Status == cccReadComplete {
			continue
		}
		for _, ck := range batch.Clusters {
			if ck.valid() {
				blockedClusters[ck] = true
			}
		}
	}
	var allPoints []cccPoint
	for _, batch := range batches {
		if batch.Status != cccReadComplete {
			continue
		}
		for _, ck := range batch.Clusters {
			if ck.valid() && !blockedClusters[ck] {
				completeClusters[ck] = true
			}
		}
		allPoints = append(allPoints, batch.Points...)
	}

	bucketsByKey, newestEndByKey := bucketCCCPoints(completeClusters, allPoints, now)
	obsKeys := make([]cccEpisodeKey, 0, len(bucketsByKey))
	observations := make(map[cccEpisodeKey]cccSeriesObservation, len(bucketsByKey))
	for key, buckets := range bucketsByKey {
		obsKeys = append(obsKeys, key)
		observations[key] = evaluateCCCBuckets(buckets, newestEndByKey[key], now)
	}
	slices.SortFunc(obsKeys, compareCCCEpisodeKey)

	var decision cccPollDecision
	type firingItem struct {
		key cccEpisodeKey
		obs cccSeriesObservation
	}
	var firing []firingItem

	d.mu.Lock()
	stateChanged := d.pruneExpiredCooldownsLocked(now)

	for _, key := range obsKeys {
		obs := observations[key]
		switch obs.State {
		case cccSeriesSustained:
			ep, exists := d.episodes[key]
			if !exists {
				d.evictIfFullLocked()
				ep = &cccEpisode{FirstUnhealthyAt: now}
				d.episodes[key] = ep
				stateChanged = true
			} else if !ep.active() {
				ep.FirstUnhealthyAt = now
				ep.LastAlertAt = time.Time{}
				ep.HealthyTicks = 0
				stateChanged = true
			} else if ep.HealthyTicks != 0 {
				ep.HealthyTicks = 0
				stateChanged = true
			}
			firing = append(firing, firingItem{key: key, obs: obs})
		case cccSeriesPendingShort:
			if ep, exists := d.episodes[key]; exists && ep.active() && ep.HealthyTicks != 0 {
				ep.HealthyTicks = 0
				stateChanged = true
			}
		case cccSeriesHealthy:
			if ep, exists := d.episodes[key]; exists && ep.active() {
				if d.recordHealthyTickLocked(ep, now) {
					decision.Cleared = append(decision.Cleared, key)
				}
				stateChanged = true
			}
		case cccSeriesStale:
			// Stale samples neither fire nor count toward or reset recovery.
		}
	}

	// Active episodes on clusters with a complete read and zero points in the
	// 15-minute window (after dropping empty entity names) count as healthy.
	for key, ep := range d.episodes {
		if !ep.active() || !completeClusters[key.clusterKey()] {
			continue
		}
		if _, seen := observations[key]; seen {
			continue
		}
		if d.recordHealthyTickLocked(ep, now) {
			decision.Cleared = append(decision.Cleared, key)
		}
		stateChanged = true
	}

	var eligible []cccAlertCandidate
	for _, item := range firing {
		ep := d.episodes[item.key]
		if ep == nil || !ep.active() {
			continue
		}
		if !ep.LastAlertAt.IsZero() {
			// Once per stuck incident: no repeat reminder while stuck.
			continue
		}
		if !ep.CooldownUntil.IsZero() {
			// pruneExpiredCooldownsLocked already cleared expired cooldowns.
			decision.SuppressedCooldown = append(decision.SuppressedCooldown, item.key)
			continue
		}
		if d.isBackedOff != nil && d.isBackedOff(item.key, now) {
			decision.SuppressedBackoff = append(decision.SuppressedBackoff, item.key)
			continue
		}
		eligible = append(eligible, cccAlertCandidate{
			Key:              item.key,
			FirstUnhealthyAt: ep.FirstUnhealthyAt,
			NewestEnd:        item.obs.NewestEnd,
			LatestCount:      item.obs.LatestCount,
			StuckBuckets:     item.obs.StuckBuckets,
		})
	}

	slices.SortFunc(eligible, func(a, b cccAlertCandidate) int {
		if c := a.FirstUnhealthyAt.Compare(b.FirstUnhealthyAt); c != 0 {
			return c
		}
		return compareCCCEpisodeKey(a.Key, b.Key)
	})

	if len(eligible) > 1 && d.cursorKey != nil {
		start := 0
		for idx, item := range eligible {
			if item.FirstUnhealthyAt.After(d.cursorAt) ||
				(item.FirstUnhealthyAt.Equal(d.cursorAt) && compareCCCEpisodeKey(item.Key, *d.cursorKey) > 0) {
				start = idx
				break
			}
		}
		if start > 0 {
			rotated := make([]cccAlertCandidate, 0, len(eligible))
			rotated = append(rotated, eligible[start:]...)
			rotated = append(rotated, eligible[:start]...)
			eligible = rotated
		}
	}

	if len(eligible) > 0 {
		selectedCount := min(len(eligible), d.maxAlertsPerPoll)
		decision.Candidates = append(decision.Candidates, eligible[:selectedCount]...)
		for _, deferred := range eligible[selectedCount:] {
			decision.DeferredCap = append(decision.DeferredCap, deferred.Key)
		}
		last := decision.Candidates[selectedCount-1]
		lastKey := last.Key
		d.cursorKey = &lastKey
		d.cursorAt = last.FirstUnhealthyAt
		stateChanged = true
	}
	d.mu.Unlock()

	slices.SortFunc(decision.Cleared, compareCCCEpisodeKey)
	slices.SortFunc(decision.SuppressedCooldown, compareCCCEpisodeKey)
	slices.SortFunc(decision.SuppressedBackoff, compareCCCEpisodeKey)
	slices.SortFunc(decision.DeferredCap, compareCCCEpisodeKey)

	if stateChanged {
		if err := d.Persist(); err != nil {
			return decision, err
		}
	}
	return decision, nil
}

// RecordOutcome records the caller's attempt result for key. Only
// cccOutcomeAccepted marks an active, unalerted episode alerted (stamping
// LastAlertAt and persisting state). Idempotent if already alerted, and a
// no-op when the episode is absent or already cleared.
func (d *cccDetector) RecordOutcome(key cccEpisodeKey, outcome cccAlertOutcome) error {
	if outcome != cccOutcomeAccepted {
		return nil
	}
	now := d.clock().UTC()
	d.mu.Lock()
	ep, exists := d.episodes[key]
	if !exists || !ep.active() || !ep.LastAlertAt.IsZero() {
		d.mu.Unlock()
		return nil
	}
	ep.LastAlertAt = now
	d.mu.Unlock()
	return d.Persist()
}

// Len reports the number of tracked entries (active episodes plus
// cooldown-only entries).
func (d *cccDetector) Len() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return len(d.episodes)
}

// Episode returns a copy of the stored entry for key, if present.
func (d *cccDetector) Episode(key cccEpisodeKey) (cccEpisode, bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	ep, ok := d.episodes[key]
	if !ok {
		return cccEpisode{}, false
	}
	return *ep, true
}

func (d *cccDetector) recordHealthyTickLocked(ep *cccEpisode, now time.Time) bool {
	ep.HealthyTicks++
	if ep.HealthyTicks < cccRecoveryTicks {
		return false
	}
	ep.FirstUnhealthyAt = time.Time{}
	ep.LastAlertAt = time.Time{}
	ep.HealthyTicks = 0
	ep.CooldownUntil = now.Add(cccRecoveryCooldown)
	return true
}

func (d *cccDetector) pruneExpiredCooldownsLocked(now time.Time) bool {
	changed := false
	for key, ep := range d.episodes {
		if ep.CooldownUntil.IsZero() || now.Before(ep.CooldownUntil) {
			continue
		}
		ep.CooldownUntil = time.Time{}
		if !ep.active() {
			delete(d.episodes, key)
		}
		changed = true
	}
	return changed
}

// evictIfFullLocked removes the single lowest-priority entry when the store is
// at maxEpisodes. Caller prunes expired cooldowns first when a clock is
// available (Evaluate).
func (d *cccDetector) evictIfFullLocked() {
	if len(d.episodes) < d.maxEpisodes {
		return
	}
	var victimKey cccEpisodeKey
	var victimEp *cccEpisode
	for key, ep := range d.episodes {
		if victimEp == nil || cccEpisodeEvictBefore(key, ep, victimKey, victimEp) {
			victimKey = key
			victimEp = ep
		}
	}
	if victimEp != nil {
		delete(d.episodes, victimKey)
	}
}

func cccEpisodeEvictBefore(aKey cccEpisodeKey, aEp *cccEpisode, bKey cccEpisodeKey, bEp *cccEpisode) bool {
	aTier, bTier := aEp.evictionTier(), bEp.evictionTier()
	if aTier != bTier {
		return aTier < bTier
	}
	aTime, bTime := aEp.evictionTime(), bEp.evictionTime()
	if !aTime.Equal(bTime) {
		return aTime.Before(bTime)
	}
	return compareCCCEpisodeKey(aKey, bKey) < 0
}

// Persist atomically writes the current state to PersistPath via temp file and
// rename. No-op when PersistPath is empty.
func (d *cccDetector) Persist() error {
	if d.persistPath == "" {
		return nil
	}
	d.writeMu.Lock()
	defer d.writeMu.Unlock()

	d.mu.Lock()
	items := make([]cccStateSnapshotItem, 0, len(d.episodes))
	for key, ep := range d.episodes {
		items = append(items, cccStateSnapshotItem{Key: key, Episode: *ep})
	}
	var cursorKey *cccEpisodeKey
	if d.cursorKey != nil {
		k := *d.cursorKey
		cursorKey = &k
	}
	cursorAt := d.cursorAt
	d.mu.Unlock()

	slices.SortFunc(items, func(a, b cccStateSnapshotItem) int {
		return compareCCCEpisodeKey(a.Key, b.Key)
	})
	data, err := json.MarshalIndent(cccStateSnapshot{
		SchemaVersion: cccSchemaVersion,
		CursorKey:     cursorKey,
		CursorAt:      cursorAt,
		Episodes:      items,
	}, "", cccJSONIndent)
	if err != nil {
		return fmt.Errorf(cccErrMarshalSnapFormat, err)
	}
	tmp := d.persistPath + cccEpisodesTmpSuffix
	if err := os.WriteFile(tmp, data, cccEpisodesFileMode); err != nil {
		return fmt.Errorf(cccErrWriteSnapFormat, tmp, err)
	}
	if err := os.Rename(tmp, d.persistPath); err != nil {
		_ = os.Remove(tmp)
		return fmt.Errorf(cccErrRenameSnapFormat, tmp, d.persistPath, err)
	}
	return nil
}

func (d *cccDetector) restore() {
	if d.persistPath == "" {
		return
	}
	raw, err := os.ReadFile(d.persistPath) // #nosec G304 -- derived from operator-configured --dedup-persist directory
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			d.rewriteEmpty()
			return
		}
		log.Printf(cccLogReadErrFormat, d.persistPath, err)
		return
	}
	var snap cccStateSnapshot
	if err := json.Unmarshal(raw, &snap); err != nil {
		log.Printf(cccLogDecodeErrFormat, d.persistPath, err)
		d.rewriteEmpty()
		return
	}
	if snap.SchemaVersion != cccSchemaVersion {
		log.Printf(cccLogBadVersionFormat, d.persistPath, snap.SchemaVersion, cccSchemaVersion)
		d.rewriteEmpty()
		return
	}
	slices.SortStableFunc(snap.Episodes, func(a, b cccStateSnapshotItem) int {
		return compareCCCEpisodeKey(a.Key, b.Key)
	})
	d.mu.Lock()
	if snap.CursorKey != nil && snap.CursorKey.valid() {
		k := *snap.CursorKey
		d.cursorKey = &k
		d.cursorAt = snap.CursorAt.UTC()
	}
	for _, item := range snap.Episodes {
		if !item.Key.valid() {
			continue
		}
		ep := item.Episode
		ep.FirstUnhealthyAt = ep.FirstUnhealthyAt.UTC()
		ep.LastAlertAt = ep.LastAlertAt.UTC()
		ep.CooldownUntil = ep.CooldownUntil.UTC()
		if !ep.active() {
			if ep.CooldownUntil.IsZero() {
				continue
			}
			ep.LastAlertAt = time.Time{}
			ep.HealthyTicks = 0
		} else if ep.HealthyTicks < 0 {
			ep.HealthyTicks = 0
		}
		if _, exists := d.episodes[item.Key]; !exists {
			d.evictIfFullLocked()
		}
		copyEp := ep
		d.episodes[item.Key] = &copyEp
	}
	d.mu.Unlock()
}

func (d *cccDetector) rewriteEmpty() {
	if err := d.Persist(); err != nil {
		log.Printf(cccLogRewriteErrFormat, d.persistPath, err)
	}
}

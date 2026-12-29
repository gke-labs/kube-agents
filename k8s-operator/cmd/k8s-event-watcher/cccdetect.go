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

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

const (
	// cccSchemaVersion is the on-disk schema version written to
	// ccc-episodes.json. A file with any other version (after an upgrade that
	// skipped releases or a rollback) is discarded, started empty, and
	// rewritten in this version.
	cccSchemaVersion = 1

	// cccWatchWindow is the lookback window [now - 15m, now] for
	// unable_to_provision pending-pod samples.
	cccWatchWindow = 15 * time.Minute
	// cccMaxFutureSkew is the maximum positive clock skew tolerated on a sample
	// end timestamp relative to now (inclusive). Samples in (now, now + 1m] are
	// kept at their original timestamp (unlike scaleup.go, which clamps
	// unbounded future timestamps to now) so brief watcher clock lag neither
	// drops the newest sample into a false healthy reading nor collapses two
	// distinct 1-minute buckets across a minute boundary; samples strictly
	// after now + 1m are dropped. cccIsRecent uses the same +1m upper bound.
	cccMaxFutureSkew = time.Minute
	// cccBucketWidth is the 1-minute alignment width for sample end timestamps.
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
	// cccRecoveryCooldown is the post-recovery cooldown started when an alerted
	// active episode clears. The entry stays persisted until now >= CooldownUntil.
	// An episode that clears without ever alerting starts no cooldown and does
	// not extend an existing one.
	cccRecoveryCooldown = 4 * time.Hour

	// maxCCCEpisodes caps the total number of tracked entries (active episodes
	// plus cooldown-only entries) held in memory and written to disk.
	maxCCCEpisodes = 4096
	// maxCCCAlertsPerPoll caps the number of new alert candidates selected per
	// poll. The install-wide daily cap lives in Session KV's triage gate, not here.
	maxCCCAlertsPerPoll = 2

	// Eviction tiers order candidates when trimming to maxEpisodes (lowest tier
	// is evicted first). Tiers at or above cccEvictTierRecoveringAlerted hold
	// active, alerted episodes and are never evicted in favor of newcomers or
	// lower-tier entries so an ongoing stuck incident cannot emit a duplicate
	// alert.
	cccEvictTierCooldownOnly        = 0
	cccEvictTierRecoveringUnalerted = 1
	cccEvictTierActiveUnalerted     = 2
	cccEvictTierRecoveringAlerted   = 3
	cccEvictTierActiveAlerted       = 4

	// State-file naming and formatting, matching dedupCache's atomic write
	// convention (unique temp file + rename, mode 0600, 2-space indented JSON).
	cccEpisodesFilename   = "ccc-episodes.json"
	cccEpisodesTmpPattern = "ccc-episodes.json.tmp.*"
	cccEpisodesFileMode   = 0o600
	cccJSONIndent         = "  "

	cccLogReadErrFormat     = "k8s-event-watcher: ccc detect: read %s (starting empty without rewriting): %v"
	cccLogDecodeErrFormat   = "k8s-event-watcher: ccc detect: decode %s (starting empty and rewriting): %v"
	cccLogBadVersionFormat  = "k8s-event-watcher: ccc detect: %s has schemaVersion=%d, want %d (starting empty and rewriting)"
	cccLogRewriteErrFormat  = "k8s-event-watcher: ccc detect: rewrite %s: %v"
	cccErrMarshalSnapFormat = "ccc detect: marshal snapshot: %w"
	cccErrWriteSnapFormat   = "ccc detect: write %s: %w"
	cccErrRenameSnapFormat  = "ccc detect: rename %s -> %s: %w"
)

// cccClusterKey aliases clusterprofiles.Identity so ComputeClass tracking
// shares the package's existing (Project, Location, Cluster) identity type.
type cccClusterKey = clusterprofiles.Identity

func cccClusterKeyValid(k cccClusterKey) bool {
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
	return cccClusterKeyValid(k.clusterKey()) && k.EntityName != ""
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

// cccReadStatus classifies the outcome of reading pending-pod metrics for a
// batch of clusters on one poll. Only cccReadComplete updates or clears
// episodes; unknown values are treated as incomplete (fail closed).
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

// cccPollBatch is one cluster-batch's metric input for a single poll.
type cccPollBatch struct {
	// Clusters lists every cluster covered by this batch.
	Clusters []cccClusterKey
	// Status is the outcome of reading those clusters.
	Status cccReadStatus
	// Points holds parsed unable_to_provision samples for Clusters. Ignored
	// unless Status == cccReadComplete, and scoped strictly to this batch's own
	// Clusters.
	Points []cccPoint
}

// cccSeriesState classifies one ComputeClass's bucketed metric points.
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
// outlived a cleared alerted episode.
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
	if e.LastAlertAt.IsZero() {
		if e.HealthyTicks > 0 {
			return cccEvictTierRecoveringUnalerted
		}
		return cccEvictTierActiveUnalerted
	}
	if e.HealthyTicks > 0 {
		return cccEvictTierRecoveringAlerted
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

// IsRecent reports whether the candidate's newest sample is within
// [now - cccMaxStaleness, now + cccMaxFutureSkew] (both inclusive). Callers
// dispatching candidates can re-check this immediately before emitting a later
// candidate in the batch.
func (c cccAlertCandidate) IsRecent(now time.Time) bool {
	return cccIsRecent(c.NewestEnd, now)
}

// cccPollDecision is the deterministic output of one Evaluate call. All slices
// except Candidates are sorted by key; Candidates is in selection order (oldest
// FirstUnhealthyAt first, with cursor rotation breaking ties only among equal
// FirstUnhealthyAt values).
type cccPollDecision struct {
	Candidates []cccAlertCandidate
	// Cleared lists every active episode that cleared on this poll after
	// cccRecoveryTicks consecutive healthy complete polls (whether or not it
	// had alerted; only alerted episodes start a cooldown).
	Cleared            []cccEpisodeKey
	SuppressedCooldown []cccEpisodeKey
	SuppressedBackoff  []cccEpisodeKey
	// DeferredCap lists tracked eligible candidates not selected because this
	// poll reached MaxAlertsPerPoll.
	DeferredCap []cccEpisodeKey
	// DroppedCap lists new sustained ComputeClasses that could not be inserted
	// on this poll because the store is full of active alerted episodes, so the
	// caller can count them without displacing an ongoing alerted incident.
	DroppedCap []cccEpisodeKey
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
	// without spending a per-poll slot or marking it alerted. Invoked without
	// holding the detector's mutex, so callbacks may safely inspect Episode/Len
	// or acquire caller locks.
	IsBackedOff func(key cccEpisodeKey, now time.Time) bool
	// Now overrides the wall clock for restore-time cooldown pruning and
	// subsequent calls. When nil, time.Now is used.
	Now func() time.Time
}

// cccDetector holds the ComputeClass episode state machine, selection cursor,
// and optional atomic persistence. Individual methods are safe for concurrent
// use (disk writes are serialized outside mu via persistMu, matching dedupCache),
// and IsBackedOff runs outside mu; callers should still serialize each poll's
// Evaluate -> dispatch -> RecordOutcome cycle so two concurrent polls do not
// dispatch the same unalerted candidate twice before RecordOutcome runs.
type cccDetector struct {
	mu               sync.Mutex
	persistMu        sync.Mutex
	persistPath      string
	maxEpisodes      int
	maxAlertsPerPoll int
	isBackedOff      func(key cccEpisodeKey, now time.Time) bool
	episodes         map[cccEpisodeKey]*cccEpisode
	cursorKey        *cccEpisodeKey
	cursorAt         time.Time
	stateGen         uint64
	persistedGen     uint64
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
// restores state from disk (pruning expired cooldowns via cfg.Now before
// enforcing MaxEpisodes). A missing file (os.ErrNotExist), corrupt JSON, or
// unknown schema version (including JSON "null", which decodes as version 0)
// starts empty and rewrites the file in cccSchemaVersion. Other read errors
// (such as permission denied or reading a directory) log and start empty
// without rewriting the file.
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
		now:              cfg.Now,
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

// cccIsRecent reports whether newestEnd is non-zero and within
// [now - cccMaxStaleness, now + cccMaxFutureSkew] (4m00s past and 1m00s future,
// both inclusive).
func cccIsRecent(newestEnd, now time.Time) bool {
	if newestEnd.IsZero() {
		return false
	}
	endUTC := newestEnd.UTC()
	nowUTC := now.UTC()
	return !endUTC.Before(nowUTC.Add(-cccMaxStaleness)) && !endUTC.After(nowUTC.Add(cccMaxFutureSkew))
}

// evaluateCCCBuckets classifies one ComputeClass's 1-minute bucketed
// unable_to_provision pending-pod counts as of now. Freshness checks newestEnd
// (falling back to the newest bucket timestamp when newestEnd is zero) against
// cccIsRecent. Firing requires the newest fresh bucket to be > 0 and at least
// cccFireMinStuckBuckets (5) of the trailing cccFireWindowBuckets (6) 1-minute
// buckets ending at the newest bucket to be > 0.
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

// bucketCCCPoints groups points for allowedClusters inside
// [now - 15m, now + cccMaxFutureSkew] into 1-minute truncated UTC buckets per
// valid ComputeClass key, keeping timestamps in (now, now + cccMaxFutureSkew]
// unclamped so skew across a minute boundary does not collapse two distinct
// 1-minute buckets, and dropping empty entity names, incomplete keys, zero
// timestamps, and samples outside that range. Positive values within the same
// bucket are summed; zero/non-positive values establish an explicit 0 bucket
// without erasing a positive value.
func bucketCCCPoints(
	allowedClusters map[cccClusterKey]bool,
	points []cccPoint,
	nowUTC time.Time,
) (map[cccEpisodeKey]map[time.Time]int64, map[cccEpisodeKey]time.Time) {
	windowStart := nowUTC.Add(-cccWatchWindow)
	maxEnd := nowUTC.Add(cccMaxFutureSkew)
	bucketsByKey := make(map[cccEpisodeKey]map[time.Time]int64)
	newestEndByKey := make(map[cccEpisodeKey]time.Time)
	for _, pt := range points {
		if !pt.Key.valid() || !allowedClusters[pt.Key.clusterKey()] || pt.EndTime.IsZero() {
			continue
		}
		endUTC := pt.EndTime.UTC()
		if endUTC.Before(windowStart) || endUTC.After(maxEnd) {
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

// sortAndRotateCCCCandidates orders candidates by (FirstUnhealthyAt ascending,
// Key ascending) and, when cursorKey is non-nil, rotates only the contiguous
// tie group whose FirstUnhealthyAt equals cursorAt so it starts at the first
// key strictly greater than cursorKey. Strictly older episodes always stay
// ahead of newer ones.
func sortAndRotateCCCCandidates(eligible []cccAlertCandidate, cursorKey *cccEpisodeKey, cursorAt time.Time) {
	slices.SortFunc(eligible, func(a, b cccAlertCandidate) int {
		if c := a.FirstUnhealthyAt.Compare(b.FirstUnhealthyAt); c != 0 {
			return c
		}
		return compareCCCEpisodeKey(a.Key, b.Key)
	})
	if cursorKey == nil {
		return
	}
	for i := 0; i < len(eligible); {
		j := i + 1
		for j < len(eligible) && eligible[j].FirstUnhealthyAt.Equal(eligible[i].FirstUnhealthyAt) {
			j++
		}
		if j-i > 1 && eligible[i].FirstUnhealthyAt.Equal(cursorAt) {
			group := eligible[i:j]
			start := 0
			for idx, item := range group {
				if compareCCCEpisodeKey(item.Key, *cursorKey) > 0 {
					start = idx
					break
				}
			}
			if start > 0 {
				rotated := make([]cccAlertCandidate, 0, len(group))
				rotated = append(rotated, group[start:]...)
				rotated = append(rotated, group[:start]...)
				copy(group, rotated)
			}
		}
		i = j
	}
}

// Evaluate processes one poll's metric batches as of d.clock(), updating
// existing episodes and applying healthy/absent clears before inserting new
// sustained episodes (never evicting an active alerted episode in favor of a
// newcomer), selecting at most MaxAlertsPerPoll new alert candidates, and
// atomically persisting state whenever it changed. Callers must not submit
// decision.Candidates when err != nil unless willing to accept duplicate alerts
// on a crash, because a failed persist means FirstUnhealthyAt is not durably
// recorded pre-submit for the idempotency key (state remains updated in memory).
func (d *cccDetector) Evaluate(batches []cccPollBatch) (cccPollDecision, error) {
	now := d.clock().UTC()

	// If any batch marks a cluster held, failed, or truncated (or any unknown
	// status), treat that cluster as incomplete for the entire poll (fail closed).
	blockedClusters := make(map[cccClusterKey]bool)
	completeClusters := make(map[cccClusterKey]bool)
	for _, batch := range batches {
		if batch.Status == cccReadComplete {
			continue
		}
		for _, ck := range batch.Clusters {
			if cccClusterKeyValid(ck) {
				blockedClusters[ck] = true
			}
		}
	}
	var allPoints []cccPoint
	for _, batch := range batches {
		if batch.Status != cccReadComplete {
			continue
		}
		batchAllowed := make(map[cccClusterKey]bool, len(batch.Clusters))
		for _, ck := range batch.Clusters {
			if cccClusterKeyValid(ck) && !blockedClusters[ck] {
				completeClusters[ck] = true
				batchAllowed[ck] = true
			}
		}
		for _, pt := range batch.Points {
			if batchAllowed[pt.Key.clusterKey()] {
				allPoints = append(allPoints, pt)
			}
		}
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
	var newSustainedKeys []cccEpisodeKey

	d.mu.Lock()
	stateChanged := d.pruneExpiredCooldownsLocked(now)

	// Phase 1: update all existing observed episodes before inserting newcomers
	// so healthy clears and sustained refreshes happen before any eviction.
	for _, key := range obsKeys {
		obs := observations[key]
		switch obs.State {
		case cccSeriesSustained:
			ep, exists := d.episodes[key]
			if !exists {
				newSustainedKeys = append(newSustainedKeys, key)
			} else if !ep.active() {
				ep.FirstUnhealthyAt = now
				ep.LastAlertAt = time.Time{}
				ep.HealthyTicks = 0
				stateChanged = true
			} else if ep.HealthyTicks != 0 {
				ep.HealthyTicks = 0
				stateChanged = true
			}
		case cccSeriesPendingShort:
			if ep, exists := d.episodes[key]; exists && ep.active() && ep.HealthyTicks != 0 {
				ep.HealthyTicks = 0
				stateChanged = true
			}
		case cccSeriesHealthy:
			if ep, exists := d.episodes[key]; exists && ep.active() {
				if d.recordHealthyTickLocked(key, ep, now) {
					decision.Cleared = append(decision.Cleared, key)
				}
				stateChanged = true
			}
		case cccSeriesStale:
			// Stale samples neither fire nor count toward or reset recovery.
		}
	}

	// Phase 2: active episodes on clusters with a complete read and zero points
	// in the lookback window (after dropping empty entity names) count as healthy.
	for key, ep := range d.episodes {
		if !ep.active() || !completeClusters[key.clusterKey()] {
			continue
		}
		if _, seen := observations[key]; seen {
			continue
		}
		if d.recordHealthyTickLocked(key, ep, now) {
			decision.Cleared = append(decision.Cleared, key)
		}
		stateChanged = true
	}

	// Phase 3: insert new sustained episodes, evicting only unalerted or
	// cooldown-only entries. If the store is full of active alerted episodes,
	// drop the newcomer for this poll and report it in DroppedCap.
	for _, key := range newSustainedKeys {
		if !d.evictUnalertedIfFullLocked() {
			decision.DroppedCap = append(decision.DroppedCap, key)
			continue
		}
		d.episodes[key] = &cccEpisode{FirstUnhealthyAt: now}
		stateChanged = true
	}

	var preBackoff []cccAlertCandidate
	for _, key := range obsKeys {
		obs := observations[key]
		if obs.State != cccSeriesSustained {
			continue
		}
		ep := d.episodes[key]
		if ep == nil {
			continue
		}
		if !ep.LastAlertAt.IsZero() {
			// Once per stuck incident: no repeat reminder while stuck.
			continue
		}
		if !ep.CooldownUntil.IsZero() {
			// pruneExpiredCooldownsLocked already cleared expired cooldowns.
			decision.SuppressedCooldown = append(decision.SuppressedCooldown, key)
			continue
		}
		preBackoff = append(preBackoff, cccAlertCandidate{
			Key:              key,
			FirstUnhealthyAt: ep.FirstUnhealthyAt,
			NewestEnd:        obs.NewestEnd,
			LatestCount:      obs.LatestCount,
			StuckBuckets:     obs.StuckBuckets,
		})
	}

	var needsPersist bool
	if d.isBackedOff != nil && len(preBackoff) > 0 {
		if stateChanged {
			d.stateGen++
		}
		d.mu.Unlock()
		eligible := make([]cccAlertCandidate, 0, len(preBackoff))
		for _, cand := range preBackoff {
			if d.isBackedOff(cand.Key, now) {
				decision.SuppressedBackoff = append(decision.SuppressedBackoff, cand.Key)
				continue
			}
			eligible = append(eligible, cand)
		}
		d.mu.Lock()
		if len(eligible) > 0 {
			stillEligible := eligible[:0]
			for _, cand := range eligible {
				ep := d.episodes[cand.Key]
				if ep == nil || !ep.active() || !ep.LastAlertAt.IsZero() || !ep.CooldownUntil.IsZero() || !ep.FirstUnhealthyAt.Equal(cand.FirstUnhealthyAt) {
					continue
				}
				stillEligible = append(stillEligible, cand)
			}
			if d.selectCandidatesLocked(stillEligible, &decision) {
				d.stateGen++
			}
		}
		needsPersist = d.stateGen != d.persistedGen
		d.mu.Unlock()
	} else {
		if d.selectCandidatesLocked(preBackoff, &decision) {
			stateChanged = true
		}
		if stateChanged {
			d.stateGen++
		}
		needsPersist = d.stateGen != d.persistedGen
		d.mu.Unlock()
	}

	slices.SortFunc(decision.Cleared, compareCCCEpisodeKey)
	slices.SortFunc(decision.SuppressedCooldown, compareCCCEpisodeKey)
	slices.SortFunc(decision.SuppressedBackoff, compareCCCEpisodeKey)
	slices.SortFunc(decision.DeferredCap, compareCCCEpisodeKey)
	slices.SortFunc(decision.DroppedCap, compareCCCEpisodeKey)

	if needsPersist {
		if err := d.Persist(); err != nil {
			return decision, err
		}
	}
	return decision, nil
}

func (d *cccDetector) selectCandidatesLocked(eligible []cccAlertCandidate, decision *cccPollDecision) bool {
	if len(eligible) == 0 {
		return false
	}
	sortAndRotateCCCCandidates(eligible, d.cursorKey, d.cursorAt)
	selectedCount := min(len(eligible), d.maxAlertsPerPoll)
	decision.Candidates = append(decision.Candidates, eligible[:selectedCount]...)
	for _, deferred := range eligible[selectedCount:] {
		decision.DeferredCap = append(decision.DeferredCap, deferred.Key)
	}
	last := decision.Candidates[selectedCount-1]
	lastKey := last.Key
	if d.cursorKey == nil || *d.cursorKey != lastKey || !d.cursorAt.Equal(last.FirstUnhealthyAt) {
		d.cursorKey = &lastKey
		d.cursorAt = last.FirstUnhealthyAt
		return true
	}
	return false
}

// RecordOutcome records the caller's attempt result for the episode identified
// by (key, firstUnhealthyAt). Only cccOutcomeAccepted marks an active,
// unalerted episode alerted (stamping LastAlertAt and persisting state).
// Outcomes whose firstUnhealthyAt does not match the current active episode are
// ignored as stale, and the call is a no-op when the episode is absent or
// already cleared. When an episode is already marked alerted in memory but a
// prior Persist failed (stateGen != persistedGen), retrying RecordOutcome
// retries Persist so durability is not silently lost.
func (d *cccDetector) RecordOutcome(key cccEpisodeKey, firstUnhealthyAt time.Time, outcome cccAlertOutcome) error {
	if outcome != cccOutcomeAccepted {
		return nil
	}
	now := d.clock().UTC()
	d.mu.Lock()
	ep, exists := d.episodes[key]
	if !exists || !ep.active() || !ep.FirstUnhealthyAt.Equal(firstUnhealthyAt) {
		d.mu.Unlock()
		return nil
	}
	if ep.LastAlertAt.IsZero() {
		ep.LastAlertAt = now
		d.stateGen++
		d.mu.Unlock()
		return d.Persist()
	}
	dirty := d.stateGen != d.persistedGen
	d.mu.Unlock()
	if dirty {
		return d.Persist()
	}
	return nil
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

// DropActiveMatching ends tracking for every active episode matching match
// without emitting a clear and without starting or extending any post-recovery
// cooldown. Existing cooldowns are preserved while active fields are cleared;
// entries without a cooldown are removed. Increments stateGen whenever at least
// one active episode is dropped so the next Evaluate persists the change.
func (d *cccDetector) DropActiveMatching(match func(cccEpisodeKey) bool) int {
	if match == nil {
		return 0
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	dropped := 0
	for key, ep := range d.episodes {
		if !ep.active() || !match(key) {
			continue
		}
		ep.FirstUnhealthyAt = time.Time{}
		ep.LastAlertAt = time.Time{}
		ep.HealthyTicks = 0
		if ep.CooldownUntil.IsZero() {
			delete(d.episodes, key)
		}
		dropped++
	}
	if dropped > 0 {
		d.stateGen++
	}
	return dropped
}

func (d *cccDetector) recordHealthyTickLocked(key cccEpisodeKey, ep *cccEpisode, now time.Time) bool {
	ep.HealthyTicks++
	if ep.HealthyTicks < cccRecoveryTicks {
		return false
	}
	wasAlerted := !ep.LastAlertAt.IsZero()
	ep.FirstUnhealthyAt = time.Time{}
	ep.LastAlertAt = time.Time{}
	ep.HealthyTicks = 0
	if wasAlerted {
		ep.CooldownUntil = now.Add(cccRecoveryCooldown)
		return true
	}
	// Never-alerted episodes start no cooldown and do not extend an existing
	// one; remove the entry entirely when no prior cooldown remains.
	if ep.CooldownUntil.IsZero() {
		delete(d.episodes, key)
	}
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

// evictUnalertedIfFullLocked ensures there is room for one new entry by
// removing the single lowest-priority unalerted or cooldown-only entry when the
// store is at maxEpisodes. Active alerted entries (recovering or stuck) are
// never evicted; returns false when the store is full of such entries.
func (d *cccDetector) evictUnalertedIfFullLocked() bool {
	if len(d.episodes) < d.maxEpisodes {
		return true
	}
	var victimKey cccEpisodeKey
	var victimEp *cccEpisode
	for key, ep := range d.episodes {
		if ep.evictionTier() >= cccEvictTierRecoveringAlerted {
			continue
		}
		if victimEp == nil || compareCCCEpisodeEvict(key, ep, victimKey, victimEp) < 0 {
			victimKey = key
			victimEp = ep
		}
	}
	if victimEp == nil {
		return false
	}
	delete(d.episodes, victimKey)
	return true
}

func compareCCCEpisodeEvict(aKey cccEpisodeKey, aEp *cccEpisode, bKey cccEpisodeKey, bEp *cccEpisode) int {
	aTier, bTier := aEp.evictionTier(), bEp.evictionTier()
	if aTier != bTier {
		if aTier < bTier {
			return -1
		}
		return 1
	}
	aTime, bTime := aEp.evictionTime(), bEp.evictionTime()
	if c := aTime.Compare(bTime); c != 0 {
		return c
	}
	return compareCCCEpisodeKey(aKey, bKey)
}

// Persist atomically writes the current state to PersistPath via a unique
// mode-0600 temp file and rename. No-op when PersistPath is empty.
func (d *cccDetector) Persist() error {
	if d.persistPath == "" {
		return nil
	}
	d.persistMu.Lock()
	defer d.persistMu.Unlock()

	d.mu.Lock()
	gen := d.stateGen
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
	f, err := os.CreateTemp(filepath.Dir(d.persistPath), cccEpisodesTmpPattern)
	if err != nil {
		return fmt.Errorf(cccErrWriteSnapFormat, d.persistPath, err)
	}
	tmp := f.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmp)
		}
	}()
	if err := f.Chmod(cccEpisodesFileMode); err != nil {
		_ = f.Close()
		return fmt.Errorf(cccErrWriteSnapFormat, tmp, err)
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		return fmt.Errorf(cccErrWriteSnapFormat, tmp, err)
	}
	if err := f.Close(); err != nil {
		return fmt.Errorf(cccErrWriteSnapFormat, tmp, err)
	}
	if err := os.Rename(tmp, d.persistPath); err != nil {
		return fmt.Errorf(cccErrRenameSnapFormat, tmp, d.persistPath, err)
	}
	cleanup = false

	d.mu.Lock()
	if gen > d.persistedGen {
		d.persistedGen = gen
	}
	d.mu.Unlock()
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
	now := d.clock().UTC()
	d.mu.Lock()
	if snap.CursorKey != nil && snap.CursorKey.valid() {
		k := *snap.CursorKey
		d.cursorKey = &k
		d.cursorAt = snap.CursorAt.UTC()
	}
	// Insert and deduplicate all valid entries first, then prune expired
	// cooldowns and trim lowest-tier entries down to maxEpisodes so a
	// later-sorting lower-tier entry can never displace a higher-tier entry.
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
		copyEp := ep
		d.episodes[item.Key] = &copyEp
	}
	d.pruneExpiredCooldownsLocked(now)
	if len(d.episodes) > d.maxEpisodes {
		keys := make([]cccEpisodeKey, 0, len(d.episodes))
		for key := range d.episodes {
			keys = append(keys, key)
		}
		slices.SortFunc(keys, func(a, b cccEpisodeKey) int {
			return compareCCCEpisodeEvict(a, d.episodes[a], b, d.episodes[b])
		})
		for _, key := range keys[:len(keys)-d.maxEpisodes] {
			delete(d.episodes, key)
		}
	}
	d.mu.Unlock()
}

func (d *cccDetector) rewriteEmpty() {
	d.mu.Lock()
	d.stateGen++
	d.mu.Unlock()
	if err := d.Persist(); err != nil {
		log.Printf(cccLogRewriteErrFormat, d.persistPath, err)
	}
}

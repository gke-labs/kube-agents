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
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

// clusterRun is one watched cluster's running state: what stop needs to end
// it and snapshot what it leaves behind.
type clusterRun struct {
	cluster targetCluster
	cache   *dedupCache
	// excluded is the dispatcher's alert-exclude recorder, flushed when the
	// cluster stops; nil in a dry run.
	excluded *excludedRecorder
	cancel   context.CancelFunc
	// done is closed once the cluster's watcher goroutine has returned.
	done chan struct{}
	// fromScope records explicit provenance: true when this watch was started
	// from scope ConfigMap discovery rather than --profiles-dir.
	fromScope bool
	// scopeBacked records whether this running watch has been backed by the
	// scope ConfigMaps (either started from scope discovery or confirmed in
	// ScopeSnapshot.Lists), so dual-source rescans stop deleted profile-only
	// clusters while retaining scope-backed clusters across transient scope
	// degradations.
	scopeBacked bool
}

// clusterSet is every cluster this process is watching, with the shared
// pieces each one is started from. main builds it once, starts the boot watch
// set through it, and the reload loop (runWatchSetReload) adds and removes
// clusters through the same two calls, so a cluster started on a rescan runs
// exactly as one started at boot: its own dedup cache and dispatcher, its
// snapshot and sweep loops, the shared filter, injector, metrics and gate.
type clusterSet struct {
	f      *flags
	filter *filter
	inj    *injector
	m      *metrics
	gate   *listGate
	// synced counts clusters whose initial list has completed at least once;
	// main's no-cluster-synced exit reads it.
	synced atomic.Int64

	mu      sync.Mutex
	running map[string]*clusterRun // keyed by targetCluster.Profile
	// directIdentity is the project/location/cluster triple the direct cluster
	// (directProfile) stands for: stamped at boot from the explicit
	// --management-project / --cluster-location flags, or absorbed from a
	// matching profile or scope entry at boot (buildWatchSet) or on rescan
	// (reconcileWatchSet). Empty until stamped or absorbed.
	directIdentity clusterprofiles.Identity
	// directSource is the profile or scope key directIdentity was absorbed
	// from: carried on the direct entry's Source at boot, or set when a rescan
	// absorbs a matching profile or scope entry. Empty while directIdentity is
	// empty or came only from the explicit direct-identity flags (so
	// watchedIdentities still lets the matching entry be described once to
	// learn its Autopilot bit). Cleared with directIdentity on ambiguity, so
	// reportClaimedDuplicates can name the owner of the direct cluster's
	// identity without inferring it from the directory.
	directSource string
	// directSourceFromScope records whether directSource came from scope
	// ConfigMap discovery rather than --profiles-dir, so
	// reportClaimedDuplicates never infers provenance from the key prefix.
	directSourceFromScope bool
	// lastMalformedGlobs remembers the last set of malformed exclude.projects
	// globs logged during rescan so repeated ticks do not spam the same line.
	lastMalformedGlobs string
	// wrapDispatcher, when set, wraps each started cluster's dispatcher before
	// its watcher is built. nil in the binary; a test sets it to hold a
	// delivery in flight while it stops the cluster.
	wrapDispatcher func(eventDispatcher) eventDispatcher
	// scopeReader supplies validated scope snapshots during rescan; nil when
	// scope discovery is disabled.
	scopeReader clusterprofiles.ScopeReader
	// stopping counts stops in progress, which wait joins through stopped
	// before it snapshots; closed is set by wait once ctx is done, after which
	// stop leaves a run to the shutdown snapshot rather than racing it.
	stopping int
	stopped  *sync.Cond
	closed   bool
}

func newClusterSet(f *flags, filter *filter, inj *injector, m *metrics, gate *listGate) *clusterSet {
	s := &clusterSet{
		f:           f,
		filter:      filter,
		inj:         inj,
		m:           m,
		gate:        gate,
		running:     map[string]*clusterRun{},
		scopeReader: f.resolvedScopeReader(),
	}
	s.stopped = sync.NewCond(&s.mu)
	return s
}

// start begins watching tc: a dedup cache of its own (restored from its
// snapshot when --dedup-persist is set), a dispatcher around it, the snapshot
// and sweep loops, and the watcher goroutine. The error is a dedup cache that
// could not be built, which is the one per-cluster failure before the
// informer; everything after it is reported through cluster_up, never
// returned, because an informer that cannot reach its cluster waits rather
// than fails (see watcher.Run).
func (s *clusterSet) start(ctx context.Context, tc targetCluster) error {
	// Suffixed with the profile, not the cluster name: two clusters can share
	// a name across locations, and they must not share a snapshot. Pair
	// synthetic scope-* and legacy cluster-* snapshot files bidirectionally so
	// whichever source saw the cluster most recently preserves dedup history
	// across restarts and Hermes retirement.
	persistPath := dedupPersistPath(s.f.dedupPersist, tc.Profile)
	peerPath := ""
	if s.f.dedupPersist != "" && tc.ProjectID != "" && tc.Location != "" && tc.Name != "" {
		id := clusterprofiles.Identity{
			Project:  tc.ProjectID,
			Location: tc.Location,
			Cluster:  tc.Name,
		}
		switch {
		case tc.FromScope:
			peerPath = dedupPersistPath(s.f.dedupPersist, clusterprofiles.LegacyProfileName(id))
		case (s.scopeReader != nil || s.f.scopeEnabled()) && tc.Profile != directProfile && tc.Profile != clusterprofiles.NoProfile:
			peerPath = dedupPersistPath(s.f.dedupPersist, clusterprofiles.ScopeProfileName(id))
		}
	}
	cache, err := newDedupCacheWithPeer(s.f.dedupWindow, persistPath, peerPath)
	if err != nil {
		return fmt.Errorf("dedup cache: %w", err)
	}
	disp := newDispatcher(s.f, s.filter, cache, s.inj, s.m)
	disp.cluster = tc
	disp.owners = newOwnerResolver(tc.Client)
	cctx, cancel := context.WithCancel(ctx)
	run := &clusterRun{
		cluster:     tc,
		cache:       cache,
		excluded:    disp.excluded,
		cancel:      cancel,
		done:        make(chan struct{}),
		fromScope:   tc.FromScope,
		scopeBacked: tc.ScopeBacked || tc.FromScope,
	}
	// done closes once the watcher and both loops have returned, so a stop
	// that waits on it deletes the cluster's gauge series after the last
	// goroutine that could write one. Local to this start, so the group is
	// never reused.
	var loops sync.WaitGroup
	loops.Add(2)
	go func() {
		defer loops.Done()
		if s.f.dedupPersist != "" && s.f.snapshotInterval > 0 {
			runSnapshotLoop(cctx, cache, s.f.snapshotInterval)
		}
	}()
	go func() {
		defer loops.Done()
		runSweepLoop(cctx, disp, sweepInterval)
	}()

	// Registered under the lock that wait takes once ctx is done, so a start
	// racing shutdown either lands in wait's snapshot or is refused here.
	s.mu.Lock()
	if ctx.Err() != nil {
		s.mu.Unlock()
		cancel()
		return fmt.Errorf("not started: %w", ctx.Err())
	}
	s.running[tc.Profile] = run
	if tc.Profile == directProfile && tc.ProjectID != "" {
		s.directIdentity = clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
		s.directSource = tc.Source
		s.directSourceFromScope = tc.SourceFromScope
	}
	s.mu.Unlock()

	// Published at 0 before the goroutine exists, and 1 only once the initial
	// list completes. Setting 1 any earlier would have reported every cluster
	// up the instant its goroutine started, including ones whose control
	// plane was unreachable — those block inside Run forever rather than
	// failing, so liveness of the goroutine proves nothing.
	s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
	loops.Add(1)
	go func() {
		loops.Wait()
		close(run.done)
	}()
	go func() {
		defer loops.Done()
		defer s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
		var delivery eventDispatcher = disp
		if s.wrapDispatcher != nil {
			delivery = s.wrapDispatcher(delivery)
		}
		w := newWatcher(tc.Client, delivery, tc)
		w.gate = s.gate
		// A relist after the sync is the loop a slow batch can fall into (a
		// watch the API server would not resume, a watch-list stream that
		// failed); the counter makes it visible beside cluster_up.
		w.onRelist = func() {
			s.m.relists.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Inc()
		}
		log.Printf("k8s-event-watcher: [%s] starting: preflight, then informer (source=%s project=%s location=%s)",
			tc.Name, tc.Profile, tc.ProjectID, tc.Location)
		// The gauge follows every transition the watcher reports: 1 on the
		// initial sync and again when a held cluster recovers, 0 while a
		// 403 holds it. Only the first 1 counts toward synced — a recovery
		// is the same cluster coming back, not another one syncing — and
		// the guard is atomic because the watcher calls in from its own
		// goroutines.
		var counted atomic.Bool
		onWatching := func(watching bool) {
			if !watching {
				s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
				// Blind again: nothing it does not see can be called quiet.
				disp.readyAt.Store(0)
				log.Printf("k8s-event-watcher: [%s] events are not being delivered (the watch was refused or failed), no longer watching until the next successful attempt", tc.Name)
				return
			}
			s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(1)
			disp.readyAt.Store(disp.clock().UnixNano())
			if !counted.Swap(true) {
				s.synced.Add(1)
				log.Printf("k8s-event-watcher: [%s] informer synced, now watching", tc.Name)
				return
			}
			log.Printf("k8s-event-watcher: [%s] events permitted again, watching resumed", tc.Name)
		}
		if err := w.Run(cctx, onWatching); err != nil {
			// Log and continue — one cluster's informer failing
			// must not blind the rest. The peer goroutines keep
			// running.
			log.Printf("k8s-event-watcher: [%s] informer exited: %v", tc.Name, err)
		}
	}()
	return nil
}

// stop ends the watcher started for profile, waits for its goroutine to
// return, writes the cluster's dedup snapshot (the restore a restart would
// read, had the profile come back) and deletes its two gauge series
// (deleteClusterGauges), so a torn-down cluster does not read as a cluster at
// cluster_up=0 for the life of the process; its counter series stay, so the
// pod's summed counters never fall. A profile that is not running is a no-op.
//
// Once wait has begun shutting the set down (closed), a stop is a no-op: the
// run stays in the set, wait joins it and the shutdown snapshot writes it,
// which is what a removal would have done. A stop already in progress is
// joined by wait before it snapshots, so no removal's snapshot is cut by the
// process exiting.
func (s *clusterSet) stop(profile string) {
	s.mu.Lock()
	run, ok := s.running[profile]
	if ok && !s.closed {
		delete(s.running, profile)
		s.stopping++
	} else {
		ok = false
	}
	s.mu.Unlock()
	if !ok {
		return
	}
	defer func() {
		s.mu.Lock()
		s.stopping--
		s.stopped.Broadcast()
		s.mu.Unlock()
	}()
	run.cancel()
	<-run.done
	if err := run.cache.Snapshot(); err != nil {
		log.Printf("k8s-event-watcher: [%s] dedup snapshot on removal: %v", run.cluster.Name, err)
	}
	run.flushExcluded()
	s.m.deleteClusterGauges(run.cluster.Name, run.cluster.ProjectID, run.cluster.Location)
}

// wait blocks until ctx is done and every watcher goroutine has returned.
// Watchers return only once their context, derived from ctx, ends (see
// watcher.Run), so there is nothing to wait for before then; and once ctx is
// done start refuses, under the same lock, so the snapshot taken here is
// every watcher there will be. A stop in progress is joined first, and a
// stop that arrives later finds the set closed and leaves its run here.
func (s *clusterSet) wait(ctx context.Context) {
	<-ctx.Done()
	s.mu.Lock()
	s.closed = true
	for s.stopping > 0 {
		s.stopped.Wait()
	}
	runs := make([]*clusterRun, 0, len(s.running))
	for _, run := range s.running {
		runs = append(runs, run)
	}
	s.mu.Unlock()
	for _, run := range runs {
		<-run.done
	}
}

// snapshotAll writes every running cluster's dedup snapshot, for shutdown.
func (s *clusterSet) snapshotAll() {
	s.mu.Lock()
	runs := make([]*clusterRun, 0, len(s.running))
	for _, run := range s.running {
		runs = append(runs, run)
	}
	s.mu.Unlock()
	for _, run := range runs {
		if err := run.cache.Snapshot(); err != nil {
			log.Printf("dedup snapshot on shutdown: %v", err)
		}
		run.flushExcluded()
	}
}

// flushExcluded sends the cluster's pending alert-exclude sightings, with a
// fresh context bounded by excludedFinalFlushTimeout: the cluster's own has
// ended by now, and the memo goes with it.
func (run *clusterRun) flushExcluded() {
	if run.excluded == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), excludedFinalFlushTimeout)
	defer cancel()
	run.excluded.Flush(ctx)
}

// count is how many clusters are running.
func (s *clusterSet) count() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.running)
}

// profiles lists the running profiles, for logs and tests.
func (s *clusterSet) profiles() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]string, 0, len(s.running))
	for p := range s.running {
		out = append(out, p)
	}
	return out
}

// clusters is the running set as a slice, in profile order, for the
// fleet-shape probe: a copy, so the probe reads the clusters as they stood
// when it began and holds no lock while it reads them.
func (s *clusterSet) clusters() []targetCluster {
	s.mu.Lock()
	defer s.mu.Unlock()
	profiles := make([]string, 0, len(s.running))
	for p := range s.running {
		profiles = append(profiles, p)
	}
	sort.Strings(profiles)
	out := make([]targetCluster, 0, len(profiles))
	for _, p := range profiles {
		out = append(out, s.running[p].cluster)
	}
	return out
}

// watchedIdentities is the set of identity triples the running clusters
// stand for, by Identity.String(): every profile cluster's, and the direct
// cluster's once a profile has named it. The rescan's Want excludes these,
// so a cluster already watched costs no describe and is never started twice.
func (s *clusterSet) watchedIdentities() map[string]bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	ids := make(map[string]bool, len(s.running)+1)
	for profile, run := range s.running {
		if profile == directProfile {
			continue
		}
		tc := run.cluster
		ids[clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}.String()] = true
	}
	if s.directIdentity != (clusterprofiles.Identity{}) && (s.directSource != "" || !s.f.hasExplicitDirectIdentity()) {
		ids[s.directIdentity.String()] = true
	}
	return ids
}

// runWatchSetReload reconciles the configured cluster sources (profiles
// directory and/or scope ConfigMaps) every interval until ctx ends.
func runWatchSetReload(ctx context.Context, s *clusterSet, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.reconcileWatchSet(ctx)
		}
	}
}

// reconcileWatchSet brings the running set in step with all configured cluster
// sources. When scope discovery is off it delegates straight to
// reconcileProfiles so installs without scope ConfigMaps stay byte-identical.
func (s *clusterSet) reconcileWatchSet(ctx context.Context) {
	reader := s.scopeReader
	if reader == nil {
		reader = s.f.resolvedScopeReader()
	}
	if reader == nil {
		if s.f.profilesDir != "" {
			s.reconcileProfiles(ctx, s.f.profilesDir)
		}
		return
	}

	snap := reader.Read(ctx)
	badGlobsKey := strings.Join(snap.MalformedExcludeGlobs, "\x00")
	s.mu.Lock()
	prevBadGlobs := s.lastMalformedGlobs
	s.lastMalformedGlobs = badGlobsKey
	s.mu.Unlock()
	if badGlobsKey != "" && badGlobsKey != prevBadGlobs {
		log.Printf("k8s-event-watcher: scope.json contains malformed exclude.projects glob(s) %q (%v); skipping invalid patterns when checking exclusions and failing closed on new non-management admissions", snap.MalformedExcludeGlobs, snap.MalformedExcludeGlobErr)
	}
	if !snap.Usable {
		log.Printf("k8s-event-watcher: scope rescan degraded (%s); retaining non-excluded watched clusters", snap.DegradedReason)
	}

	// Inspect the profiles directory if configured. A missing directory when
	// scope discovery is enabled is treated as an empty profile set (the
	// post-Hermes state); a non-ENOENT read error is treated as unreadable so
	// profile watches are retained.
	profilesDirPresent := false
	profilesDirOK := false
	profileByName := map[string]clusterprofiles.Identity{}
	profileByID := map[string]string{}
	if s.f.profilesDir != "" {
		if _, err := os.Stat(s.f.profilesDir); err == nil {
			profilesDirPresent = true
			ids, err := clusterprofiles.ReadIdentities(s.f.profilesDir, nil)
			if err != nil {
				log.Printf("k8s-event-watcher: profile rescan: %v; retaining profile-backed clusters", err)
			} else {
				profilesDirOK = true
				for _, pi := range ids {
					profileByName[pi.Profile] = pi.Identity
					if isReservedProfileName(pi.Profile, true) {
						continue
					}
					if _, dup := profileByID[pi.Identity.String()]; !dup {
						profileByID[pi.Identity.String()] = pi.Profile
					}
				}
			}
		} else if errors.Is(err, os.ErrNotExist) {
			profilesDirOK = true
		} else {
			log.Printf("k8s-event-watcher: profile rescan: %v; retaining profile-backed clusters", err)
		}
	}

	// Decide removals on the current running set (never touching directProfile).
	type removal struct {
		run    *clusterRun
		reason string
	}
	s.mu.Lock()
	var toRemove []removal
	for profile, run := range s.running {
		if profile == directProfile {
			continue
		}
		id := clusterprofiles.Identity{Project: run.cluster.ProjectID, Location: run.cluster.Location, Cluster: run.cluster.Name}
		// Refresh scope-backing state whenever a usable snapshot confirms or
		// positively drops this cluster.
		if snap.Usable {
			if snap.Lists(id) {
				run.scopeBacked = true
			} else if drop, _ := snap.ShouldDrop(id); drop {
				run.scopeBacked = false
			}
		}
		// Rule 1: explicit exclusions in scope.json / excludedProjects always
		// take effect immediately, even when the rest of the snapshot is
		// refreshing or a stale profile directory still sits on disk.
		if excluded, reason := snap.IsExcluded(id); excluded {
			toRemove = append(toRemove, removal{run: run, reason: reason})
			continue
		}
		if !run.fromScope {
			// Rule 2: a profile-started cluster. Distinguish a profile
			// directory that still exists on disk (even with a transiently
			// unparseable config.yaml), a single deleted profile inside an
			// existing --profiles-dir, and the whole --profiles-dir vanishing.
			if s.f.profilesDir != "" && profilesDirPresent {
				_, statErr := os.Stat(filepath.Join(s.f.profilesDir, profile))
				switch {
				case statErr == nil:
					// Profile directory still exists. Keep unless the config
					// parsed cleanly to a *different* identity (repointed), in
					// which case stop this profile so the repointed identity
					// can start under it (if the old identity is still in
					// scope, the scope discovery pass below starts it under its
					// synthetic scope- key).
					if profilesDirOK {
						if diskID, parsed := profileByName[profile]; parsed && diskID != id {
							toRemove = append(toRemove, removal{run: run, reason: fmt.Sprintf("profile %s now names %s", profile, diskID)})
						}
					}
					continue
				case errors.Is(statErr, os.ErrNotExist):
					// Profile was genuinely deleted while --profiles-dir still
					// exists. Keep if scope currently lists it, or if scope
					// previously backed it and has not confirmed departure;
					// stop a profile-only cluster immediately so it cannot leak.
					if snap.Lists(id) {
						continue
					}
					if run.scopeBacked {
						if drop, reason := snap.ShouldDrop(id); drop {
							toRemove = append(toRemove, removal{run: run, reason: reason})
						}
						continue
					}
					toRemove = append(toRemove, removal{run: run, reason: fmt.Sprintf("profile %s is gone and cluster is not in scope", profile)})
					continue
				default:
					// Transient stat error on the profile directory: retain.
					continue
				}
			}
			if s.f.profilesDir != "" && !profilesDirOK {
				// Transient stat/read error on --profiles-dir itself: retain.
				continue
			}
			// Whole --profiles-dir is absent (or unset): keep if scope lists
			// it, else consult fail-safe ShouldDrop (retains across degraded
			// or incomplete scope, stops on confirmed departure).
			if snap.Lists(id) {
				continue
			}
			if drop, reason := snap.ShouldDrop(id); drop {
				toRemove = append(toRemove, removal{run: run, reason: reason})
			}
			continue
		}

		// Rule 3: a scope-started cluster. Keep if --profiles-dir suffered a
		// transient read error (cannot tell whether a profile backs it) or if
		// an active directory profile backs this identity; otherwise consult
		// fail-safe ShouldDrop.
		if s.f.profilesDir != "" {
			if !profilesDirOK {
				continue
			}
			if profilesDirPresent {
				if _, exists := profileByID[id.String()]; exists {
					continue
				}
			}
		}
		if drop, reason := snap.ShouldDrop(id); drop {
			toRemove = append(toRemove, removal{run: run, reason: reason})
		}
	}
	s.mu.Unlock()
	for _, r := range toRemove {
		log.Printf("k8s-event-watcher: stopping %s (%s): %s", r.run.cluster.Profile, r.run.cluster.identity(), r.reason)
		s.stop(r.run.cluster.Profile)
	}

	// Start/absorb newly discovered clusters from --profiles-dir (if present
	// and readable), enforcing scope.json admission rules (exclusions and
	// fail-closed malformed globs). When scope.json itself cannot be read
	// (!snap.ScopeReadable), do not start new profiles on rescan so an excluded
	// cluster on disk cannot be admitted during a transient scope fault; boot
	// still admits profiles when scope.json is unreadable so a boot-time fault
	// does not leave the fleet unwatched. Track excluded profiles matching
	// --cluster-name so bare-name direct matching applies the same ambiguity
	// rule as boot.
	excludedProfileNamed := false
	refusedByGlob := make(map[string]bool)
	filterProject := ""
	if s.f.managementProject != "" && !isAllDigits(s.f.managementProject) {
		filterProject = s.f.managementProject
	}
	if snap.ScopeReadable && s.f.profilesDir != "" && profilesDirPresent && profilesDirOK {
		s.reportClaimedDuplicates(s.f.profilesDir)
		watched := s.watchedIdentities()
		discovered, err := discoverClusterProfilesWanting(ctx, s.f.profilesDir, s.m, true, func(id clusterprofiles.Identity) bool {
			if watched[id.String()] {
				return false
			}
			if ok, _ := snap.ProfileAdmissible(id); !ok {
				if excluded, _ := snap.IsExcluded(id); excluded {
					if id.Cluster == s.f.clusterName && (filterProject == "" || id.Project == "" || id.Project == filterProject) {
						excludedProfileNamed = true
					}
				} else if snap.MalformedExcludeGlobErr != nil {
					prof := profileByID[id.String()]
					if prof == "" {
						prof = clusterprofiles.ScopeProfileName(id)
					}
					s.m.clusterDiscoveryErrors.WithLabelValues(prof).Inc()
					refusedByGlob[id.String()] = true
				}
				return false
			}
			return true
		})
		if err != nil {
			log.Printf("k8s-event-watcher: profile rescan of %s failed, keeping the current watch set: %v", s.f.profilesDir, err)
		} else {
			for i := range discovered {
				id := clusterprofiles.Identity{Project: discovered[i].ProjectID, Location: discovered[i].Location, Cluster: discovered[i].Name}
				discovered[i].ScopeBacked = snap.Lists(id)
			}
			s.startDiscovered(ctx, discovered, &snap, excludedProfileNamed)
		}
	}

	// Start/absorb newly discovered clusters from scope ConfigMaps (if usable),
	// skipping any identity already watched (including one just started from a
	// profile above).
	if snap.Usable {
		watched := s.watchedIdentities()
		for _, pi := range snap.MalformedGlobRefused {
			if !watched[pi.Identity.String()] && !refusedByGlob[pi.Identity.String()] {
				s.m.clusterDiscoveryErrors.WithLabelValues(pi.Profile).Inc()
			}
		}
		if len(snap.Clusters) > 0 {
			discovered, err := discoverScopeClustersWanting(ctx, snap.Clusters, s.m, func(id clusterprofiles.Identity) bool {
				return !watched[id.String()]
			})
			if err != nil {
				log.Printf("k8s-event-watcher: scope rescan failed, keeping the current watch set: %v", err)
			} else {
				for i := range discovered {
					discovered[i].ScopeBacked = true
				}
				s.startDiscovered(ctx, discovered, &snap, excludedProfileNamed)
			}
		}
	}
}

func (s *clusterSet) startDiscovered(ctx context.Context, discovered []targetCluster, snap *clusterprofiles.ScopeSnapshot, excludedProfileNamed bool) {
	for _, tc := range discovered {
		if ctx.Err() != nil {
			return
		}
		switch s.absorbIntoDirect(tc, snap, excludedProfileNamed) {
		case absorbedNow:
			s.restartDirect(ctx, tc)
			continue
		case absorbedBefore:
			continue
		case ambiguous:
			s.stop(directProfile)
		}
		s.mu.Lock()
		_, replacing := s.running[tc.Profile]
		s.mu.Unlock()
		if replacing {
			log.Printf("k8s-event-watcher: profile %s now names %s; restarting its watcher", tc.Profile, tc.identity())
			s.stop(tc.Profile)
		} else {
			log.Printf("k8s-event-watcher: profile %s found on rescan; starting a watcher for %s", tc.Profile, tc.identity())
		}
		if err := s.start(ctx, tc); err != nil {
			log.Printf("k8s-event-watcher: [%s] %v, this cluster will NOT be watched", tc.Name, err)
			s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
		}
	}
}

// reconcileProfiles brings the running set in step with the profiles
// directory, which buildWatchSet read once at boot:
//
//   - a running profile cluster whose directory is gone is stopped (see stop);
//   - discovery runs again with Want excluding every cluster already watched,
//     so a profile written since the last read, or one skipped on an earlier
//     read because the GKE lookup was refused (a 429 or a 5xx, which Discover
//     skips rather than retries), is started now, through the same start as
//     boot; a profile already running under a different identity is replaced;
//   - a profile naming the direct cluster is absorbed as buildWatchSet absorbs
//     it at boot: the direct entry keeps the watch and the profile starts
//     nothing. The direct entry is restarted under the profile's project,
//     location and Autopilot bit (see restartDirect), since a dispatcher's
//     cluster is fixed when it is built;
//   - a profile naming a cluster another profile already watches is logged
//     and counted as a skip, as Discover reports it at boot (see
//     reportClaimedDuplicates).
//
// A discovery error on a tick (the directory gone, the credential proxy
// unreachable) is logged and the running set is left as it is, never an exit:
// the boot already proved the set could be built, and the next tick asks again.
func (s *clusterSet) reconcileProfiles(ctx context.Context, dir string) {
	// The directory itself gone is not every profile removed: a volume that
	// has come unmounted says nothing about the clusters, and Discover would
	// refuse it anyway. Keep the set and ask again next tick.
	if _, err := os.Stat(dir); err != nil {
		log.Printf("k8s-event-watcher: profile rescan: %v; keeping the current watch set", err)
		return
	}
	s.mu.Lock()
	var removed []*clusterRun
	for profile, run := range s.running {
		if profile == directProfile {
			continue
		}
		if _, err := os.Stat(filepath.Join(dir, profile)); errors.Is(err, os.ErrNotExist) {
			removed = append(removed, run)
		}
	}
	s.mu.Unlock()
	for _, run := range removed {
		log.Printf("k8s-event-watcher: profile %s is gone; no longer watching %s", run.cluster.Profile, run.cluster.identity())
		s.stop(run.cluster.Profile)
	}

	s.reportClaimedDuplicates(dir)
	watched := s.watchedIdentities()
	discovered, err := discoverClusterProfilesWanting(ctx, dir, s.m, false, func(id clusterprofiles.Identity) bool {
		return !watched[id.String()]
	})
	if err != nil {
		log.Printf("k8s-event-watcher: profile rescan of %s failed, keeping the current watch set: %v", dir, err)
		return
	}
	s.startDiscovered(ctx, discovered, nil, false)
}

// absorption is what absorbIntoDirect decided about a discovered profile.
type absorption int

const (
	// notAbsorbed: the profile is unrelated to the direct entry (no direct
	// entry is running, or the name differs); the caller starts it as any
	// other profile.
	notAbsorbed absorption = iota
	// absorbedNow: the first profile to name the direct cluster. Its identity
	// is recorded, the caller restarts the direct entry under it (see
	// restartDirect) and starts nothing for the profile.
	absorbedNow
	// absorbedBefore: the profile names the identity already recorded; the
	// caller starts nothing. The rescan's Want excludes a recorded identity
	// before any describe, so this is reached only if that exclusion is
	// bypassed.
	absorbedBefore
	// ambiguous: a profile has been absorbed and this one carries a different
	// project or location. The recorded identity is cleared and the caller
	// stops the direct entry and starts this profile.
	ambiguous
)

// absorbIntoDirect decides what a discovered entry named like the direct
// cluster is.
//
// When explicit direct identity is set (--management-project and
// --cluster-location), only the exact triple f.directTriple() is absorbed:
// every other same-named cluster returns notAbsorbed, and the matching triple
// records directSource / directSourceFromScope (returning absorbedNow only if
// its Autopilot bit differs from the running direct entry so restartDirect
// picks it up, else absorbedBefore).
//
// Otherwise matching falls back to the bare --cluster-name (narrowed to
// --management-project whenever a non-numeric project ID is known, so a peer
// in another project is never absorbed). If an excluded cluster shares that
// bare name in the matching project (excludedProfileNamed or
// snap.HasExcludedClusterNamed), or if a second candidate arrives with a
// different project or location after an earlier absorption, the bare-name
// match is ambiguous: directIdentity/directSource are cleared and the caller
// drops the direct entry so every non-excluded candidate is watched through
// its own discovered client.
func (s *clusterSet) absorbIntoDirect(tc targetCluster, snap *clusterprofiles.ScopeSnapshot, excludedProfileNamed bool) absorption {
	s.mu.Lock()
	defer s.mu.Unlock()
	run, direct := s.running[directProfile]
	if !direct || tc.Name != s.f.clusterName {
		return notAbsorbed
	}
	id := clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
	// When a non-numeric management project ID is known, never absorb a cluster
	// from another project into direct (even without --cluster-location).
	if s.f.managementProject != "" && !isAllDigits(s.f.managementProject) && tc.ProjectID != s.f.managementProject {
		return notAbsorbed
	}
	if s.f.hasExplicitDirectIdentity() {
		if id != s.f.directTriple() {
			return notAbsorbed
		}
		if s.directSource == "" {
			s.directIdentity, s.directSource, s.directSourceFromScope = id, tc.Profile, tc.FromScope
			log.Printf("k8s-event-watcher: %s names %s, which the direct client already watches as %s; starting no second watcher for it",
				tc.Profile, id, s.f.clusterName)
			if tc.Autopilot != run.cluster.Autopilot {
				return absorbedNow
			}
			run.cluster.Source = tc.Profile
			run.cluster.SourceFromScope = tc.FromScope
			return absorbedBefore
		}
		return absorbedBefore
	}
	if excludedProfileNamed || (snap != nil && snap.HasExcludedClusterNamed(tc.Name)) {
		log.Printf("k8s-event-watcher: %q matches both %s and an excluded cluster and the in-cluster client cannot say which one it is; watching %s through %s and dropping the direct entry",
			s.f.clusterName, id, id, tc.Profile)
		s.directIdentity, s.directSource, s.directSourceFromScope = clusterprofiles.Identity{}, "", false
		return ambiguous
	}
	switch {
	case s.directIdentity == (clusterprofiles.Identity{}):
		s.directIdentity, s.directSource, s.directSourceFromScope = id, tc.Profile, tc.FromScope
		log.Printf("k8s-event-watcher: profile %s names %s, which the direct client already watches as %s; starting no second watcher for it",
			tc.Profile, id, s.f.clusterName)
		return absorbedNow
	case s.directIdentity == id:
		return absorbedBefore
	default:
		log.Printf("k8s-event-watcher: profiles name both %s and %s %q, and the in-cluster client cannot say which one it is; watching both through their profiles and dropping the direct entry",
			s.directIdentity, id, s.f.clusterName)
		s.directIdentity, s.directSource, s.directSourceFromScope = clusterprofiles.Identity{}, "", false
		return ambiguous
	}
}

// restartDirect restarts the direct entry carrying the project, location and
// Autopilot bit of the profile just absorbed, as buildWatchSet stamps them on
// it at boot. A dispatcher's cluster is fixed when it is built, so without the
// restart the running entry's payloads and cluster_up series would carry an
// empty project and location, and its FailedScheduling gate would read the
// host as Standard, for the life of the process; on a fresh install that is
// every host, since its profile is written by the first reconcile tick, after
// the watcher has started. The stop snapshots the entry's dedup cache and the
// start restores it from the same file (the snapshot is named by profile, and
// the profile is still directProfile), so the relist replays no incident; the
// gauge series under the unlabelled triple go with the stop and the labelled
// ones come with the start, and the counter series under the unlabelled
// triple stay, so the pod's sums do not fall by the host's first minute. The
// restarted entry carries the absorbed profile as its Source, so start
// records it as directSource again.
func (s *clusterSet) restartDirect(ctx context.Context, absorbed targetCluster) {
	s.mu.Lock()
	run, ok := s.running[directProfile]
	s.mu.Unlock()
	if !ok {
		return
	}
	direct := run.cluster
	direct.ProjectID, direct.Location, direct.Autopilot = absorbed.ProjectID, absorbed.Location, absorbed.Autopilot
	direct.Source = absorbed.Profile
	direct.SourceFromScope = absorbed.FromScope
	log.Printf("k8s-event-watcher: restarting the direct watcher as %s, so its payloads and series carry the project and location profile %s names", direct.identity(), absorbed.Profile)
	s.stop(directProfile)
	if ctx.Err() != nil {
		// Shutting down: the stop above was a no-op on the closed set and
		// wait snapshots the run as it is.
		return
	}
	if err := s.start(ctx, direct); err != nil {
		log.Printf("k8s-event-watcher: [%s] %v, this cluster will NOT be watched", direct.Name, err)
		s.m.clusterUp.WithLabelValues(direct.Name, direct.ProjectID, direct.Location).Set(0)
	}
}

// reportClaimedDuplicates logs and counts, as Discover does at boot, every
// profile that names a cluster another profile already watches. Discover
// applies Want before its own duplicate check, so on a rescan a second
// profile for a running cluster would otherwise be dropped in silence: its
// identity is excluded as watched before the check that would have called it
// a duplicate, and the README's promise that every skip logs and increments
// cluster_discovery_errors_total would hold at boot and not after. The
// identities come from the profiles' config files alone, the directory read
// the tick pays anyway; nothing is described. A directory that cannot be read
// is left to discovery, which reports it on the same tick.
//
// A running profile cluster's identity is owned by its profile. The direct
// cluster's is owned by directSource, the profile boot or a rescan absorbed,
// which is not always the first in directory order: a lexically earlier copy
// whose describe was refused on the boot read is skipped there, and the later
// one is absorbed. Reserved directory names (directProfile, or scope-* when
// scope discovery is enabled) are left out: discoverClusterProfilesWanting
// refuses them via ValidateProfile with a skip of its own.
func (s *clusterSet) reportClaimedDuplicates(dir string) {
	ids, err := clusterprofiles.ReadIdentities(dir, nil)
	if err != nil {
		return
	}
	reserveScopePrefix := s.scopeReader != nil || s.f.scopeEnabled()
	s.mu.Lock()
	defer s.mu.Unlock()
	owners := make(map[string]string, len(s.running))
	for profile, run := range s.running {
		if profile == directProfile || run.fromScope {
			continue
		}
		tc := run.cluster
		owners[clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}.String()] = profile
	}
	for _, pi := range ids {
		if isReservedProfileName(pi.Profile, reserveScopePrefix) {
			continue
		}
		if s.directIdentity != (clusterprofiles.Identity{}) && pi.Identity == s.directIdentity {
			if s.directSource != "" && !s.directSourceFromScope && pi.Profile != s.directSource {
				s.reportSkip(pi.Profile, fmt.Errorf("cluster %s is already claimed by profile %s, which the direct client watches as %s", pi.Identity, s.directSource, s.f.clusterName))
			}
			continue
		}
		if owner, claimed := owners[pi.Identity.String()]; claimed && owner != pi.Profile {
			s.reportSkip(pi.Profile, fmt.Errorf("cluster %s is already claimed by profile %s", pi.Identity, owner))
		}
	}
}

// reportSkip logs and counts a profile skipped by the rescan itself, in the
// form clusterprofiles.DiscoverAndBuild uses for the skips it reports.
func (s *clusterSet) reportSkip(profile string, err error) {
	log.Printf("%s: skipping profile %s, its cluster will NOT be %s: %v", componentName, profile, skipConsequence, err)
	s.m.clusterDiscoveryErrors.WithLabelValues(profile).Inc()
}

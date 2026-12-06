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
	"sync"
	"sync/atomic"
	"time"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

const (
	// reloadLoopShards spreads periodic Sweep and Snapshot runs across 30
	// staggered buckets so a large fleet does not spawn per-cluster ticker
	// goroutines or spike CPU and disk writes on a single tick.
	reloadLoopShards = 30
	// reloadLoopMinStep floors the inter-shard tick period when a test
	// configures a very small interval.
	reloadLoopMinStep = time.Millisecond
)

// clusterRun is one watched cluster's running state: what stop needs to end
// it and snapshot what it leaves behind.
type clusterRun struct {
	cluster targetCluster
	cache   *dedupCache
	disp    *dispatcher
	// excluded is the dispatcher's alert-exclude recorder, flushed when the
	// cluster stops; nil in a dry run.
	excluded *excludedRecorder
	// ctx is the cluster's cancellation context passed to Sweep so stop aborts
	// in-flight daemon calls promptly instead of waiting for a full timeout.
	ctx    context.Context
	cancel context.CancelFunc
	// done is closed once the cluster's watcher goroutine has returned.
	done    chan struct{}
	opMu    sync.Mutex
	stopped bool
	bucket  int
}

// clusterSet is every cluster this process is watching, with the shared
// pieces each one is started from. main builds it once, starts the boot watch
// set through it, and the reload loop (runProfileReload) adds and removes
// clusters through the same two calls, so a cluster started on a rescan runs
// exactly as one started at boot: its own dedup cache and dispatcher, the
// shared paced snapshot and sweep loops, the shared filter, injector, metrics
// and gate.
type clusterSet struct {
	f      *flags
	filter *filter
	inj    *injector
	m      *metrics
	gate   *listGate
	// synced counts clusters whose initial list has completed at least once;
	// main's no-cluster-synced exit reads it.
	synced atomic.Int64

	reconcileMu   sync.Mutex
	scratchOwners map[clusterprofiles.Identity]string
	scratchRuns   []*clusterRun

	mu      sync.Mutex
	running map[string]*clusterRun // keyed by targetCluster.Profile
	// directIdentity is the project/location the direct cluster
	// (directProfile) stands for, when a profile has said: the one
	// buildWatchSet absorbed at boot, or one absorbed on a rescan (see
	// reconcileProfiles). Empty while no profile has named it.
	directIdentity clusterprofiles.Identity
	// directSource is the profile directIdentity was read from: the one
	// buildWatchSet absorbed at boot, carried on the direct entry's Source,
	// or the one a rescan absorbed. Set and cleared with directIdentity, so
	// reportClaimedDuplicates can name the owner of the direct cluster's
	// identity without inferring it from the directory.
	directSource string
	// wrapDispatcher, when set, wraps each started cluster's dispatcher before
	// its watcher is built. nil in the binary; a test sets it to hold a
	// delivery in flight while it stops the cluster.
	wrapDispatcher func(eventDispatcher) eventDispatcher
	// stopping counts stops in progress, which wait joins through stopped
	// before it snapshots; closed is set by wait once ctx is done, after which
	// stop leaves a run to the shutdown snapshot rather than racing it.
	stopping     int
	stopped      *sync.Cond
	closed       bool
	nextBucket   int
	loopsStarted bool
	loopCancel   context.CancelFunc
	loopWG       sync.WaitGroup
}

func newClusterSet(f *flags, filter *filter, inj *injector, m *metrics, gate *listGate) *clusterSet {
	s := &clusterSet{f: f, filter: filter, inj: inj, m: m, gate: gate, running: map[string]*clusterRun{}}
	s.stopped = sync.NewCond(&s.mu)
	return s
}

// ensureSharedLoopsLocked starts the two process-wide paced loops (sweep and,
// when persistence is configured, snapshot) on the first started cluster.
// Caller must hold s.mu.
func (s *clusterSet) ensureSharedLoopsLocked(ctx context.Context) {
	if s.loopsStarted || s.closed {
		return
	}
	s.loopsStarted = true
	loopCtx, loopCancel := context.WithCancel(ctx)
	s.loopCancel = loopCancel
	s.loopWG.Add(1)
	go func() {
		defer s.loopWG.Done()
		s.runPacedClusterLoop(loopCtx, sweepInterval, func(run *clusterRun) {
			run.disp.Sweep(run.ctx)
		})
	}()
	if s.f.dedupPersist != "" && s.f.snapshotInterval > 0 {
		snapInterval := s.f.snapshotInterval
		s.loopWG.Add(1)
		go func() {
			defer s.loopWG.Done()
			s.runPacedClusterLoop(loopCtx, snapInterval, func(run *clusterRun) {
				if err := run.cache.Snapshot(); err != nil {
					log.Printf("dedup snapshot: %v", err)
				}
			})
		}()
	}
}

func (s *clusterSet) collectBucketRuns(shard int, dst []*clusterRun) []*clusterRun {
	s.mu.Lock()
	dst = dst[:0]
	for _, run := range s.running {
		if run.bucket == shard {
			dst = append(dst, run)
		}
	}
	s.mu.Unlock()
	return dst
}

// runPacedClusterLoop visits one of reloadLoopShards buckets every
// interval/reloadLoopShards, executing fn for each running cluster in that
// bucket while holding run.opMu so stop waits for any in-flight operation.
func (s *clusterSet) runPacedClusterLoop(ctx context.Context, interval time.Duration, fn func(*clusterRun)) {
	step := interval / reloadLoopShards
	if step < reloadLoopMinStep {
		step = reloadLoopMinStep
	}
	// Delay the initial tick by interval - step so boot-time clusters first run
	// across [interval, 2*interval - step] (shard 0 at t = interval) instead of
	// firing immediately during startup sync bursts. Clusters added later via
	// reconcileProfiles join the active ring on their bucket's next turn.
	if initialDelay := interval - step; initialDelay > 0 {
		initTimer := time.NewTimer(initialDelay)
		select {
		case <-ctx.Done():
			initTimer.Stop()
			return
		case <-initTimer.C:
		}
	}
	t := time.NewTicker(step)
	defer t.Stop()
	shard := 0
	var runs []*clusterRun
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			runs = s.collectBucketRuns(shard, runs)
			for i, run := range runs {
				runs[i] = nil
				if ctx.Err() != nil {
					return
				}
				run.opMu.Lock()
				if !run.stopped && run.ctx.Err() == nil {
					fn(run)
				}
				run.opMu.Unlock()
			}
			shard++
			if shard >= reloadLoopShards {
				shard = 0
			}
		}
	}
}

// start begins watching tc: a dedup cache of its own (restored from its
// snapshot when --dedup-persist is set), a dispatcher around it, registration
// into the shared paced snapshot and sweep loops, and the watcher goroutine.
// The error is a dedup cache that could not be built, which is the one
// per-cluster failure before the informer; everything after it is reported
// through cluster_up, never returned, because an informer that cannot reach
// its cluster waits rather than fails (see watcher.Run).
func (s *clusterSet) start(ctx context.Context, tc targetCluster) error {
	// Suffixed with the profile, not the cluster name: two clusters can share
	// a name across locations, and they must not share a snapshot.
	cache, err := newDedupCache(s.f.dedupWindow, dedupPersistPath(s.f.dedupPersist, tc.Profile))
	if err != nil {
		return fmt.Errorf("dedup cache: %w", err)
	}
	disp := newDispatcher(s.f, s.filter, cache, s.inj, s.m)
	disp.cluster = tc
	disp.owners = newOwnerResolver(tc.Client)
	cctx, cancel := context.WithCancel(ctx)
	run := &clusterRun{cluster: tc, cache: cache, disp: disp, excluded: disp.excluded, ctx: cctx, cancel: cancel, done: make(chan struct{})}

	// Registered under the lock that wait takes once ctx is done, so a start
	// racing shutdown either lands in wait's snapshot or is refused here.
	s.mu.Lock()
	if ctx.Err() != nil {
		s.mu.Unlock()
		cancel()
		return fmt.Errorf("not started: %w", ctx.Err())
	}
	if s.closed {
		s.mu.Unlock()
		cancel()
		return errors.New("not started: cluster set closed")
	}
	run.bucket = s.nextBucket
	s.nextBucket = (s.nextBucket + 1) % reloadLoopShards
	s.ensureSharedLoopsLocked(ctx)
	s.running[tc.Profile] = run
	if tc.Profile == directProfile && tc.ProjectID != "" {
		s.directIdentity = clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
		s.directSource = tc.Source
	}
	s.mu.Unlock()

	// Published at 0 before the goroutine exists, and 1 only once the initial
	// list completes. Setting 1 any earlier would have reported every cluster
	// up the instant its goroutine started, including ones whose control
	// plane was unreachable — those block inside Run forever rather than
	// failing, so liveness of the goroutine proves nothing.
	s.m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
	go func() {
		defer close(run.done)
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

// stop ends the watcher started for profile, waits for its goroutine and any
// in-flight paced sweep or snapshot to return, writes the cluster's dedup
// snapshot (the restore a restart would read, had the profile come back) and
// deletes its two gauge series (deleteClusterGauges), so a torn-down cluster
// does not read as a cluster at cluster_up=0 for the life of the process; its
// counter series stay, so the pod's summed counters never fall. A profile that
// is not running is a no-op.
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
	run.opMu.Lock()
	run.stopped = true
	run.opMu.Unlock()
	if err := run.cache.Snapshot(); err != nil {
		log.Printf("k8s-event-watcher: [%s] dedup snapshot on removal: %v", run.cluster.Name, err)
	}
	run.flushExcluded()
	s.m.deleteClusterGauges(run.cluster.Name, run.cluster.ProjectID, run.cluster.Location)
}

// wait blocks until ctx is done and both the shared paced loops and every
// watcher goroutine have returned. Watchers return only once their context,
// derived from ctx, ends (see watcher.Run), so there is nothing to wait for
// before then; and once ctx is done start refuses, under the same lock, so the
// snapshot taken here is every watcher there will be. A stop in progress is
// joined first, and a stop that arrives later finds the set closed and leaves
// its run here.
func (s *clusterSet) wait(ctx context.Context) {
	<-ctx.Done()
	s.mu.Lock()
	s.closed = true
	if s.loopCancel != nil {
		s.loopCancel()
	}
	for s.stopping > 0 {
		s.stopped.Wait()
	}
	runs := make([]*clusterRun, 0, len(s.running))
	for _, run := range s.running {
		runs = append(runs, run)
	}
	s.mu.Unlock()
	s.loopWG.Wait()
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

// runProfileReload reads the profiles directory again every interval until
// ctx ends (see reconcileProfiles).
func runProfileReload(ctx context.Context, s *clusterSet, dir string, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.reconcileProfiles(ctx, dir)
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
	s.reconcileMu.Lock()
	defer s.reconcileMu.Unlock()

	// The directory itself gone is not every profile removed: a volume that
	// has come unmounted says nothing about the clusters, and Discover would
	// refuse it anyway. Keep the set and ask again next tick.
	if _, err := os.Stat(dir); err != nil {
		log.Printf("k8s-event-watcher: profile rescan: %v; keeping the current watch set", err)
		return
	}
	s.mu.Lock()
	s.scratchRuns = s.scratchRuns[:0]
	for profile, run := range s.running {
		if profile == directProfile {
			continue
		}
		s.scratchRuns = append(s.scratchRuns, run)
	}
	s.mu.Unlock()
	for i, run := range s.scratchRuns {
		s.scratchRuns[i] = nil
		if _, err := os.Stat(filepath.Join(dir, run.cluster.Profile)); errors.Is(err, os.ErrNotExist) {
			log.Printf("k8s-event-watcher: profile %s is gone; no longer watching %s", run.cluster.Profile, run.cluster.identity())
			s.stop(run.cluster.Profile)
		}
	}
	s.scratchRuns = s.scratchRuns[:0]

	s.mu.Lock()
	if s.scratchOwners == nil {
		s.scratchOwners = make(map[clusterprofiles.Identity]string, len(s.running))
	} else {
		clear(s.scratchOwners)
	}
	defer clear(s.scratchOwners)
	for profile, run := range s.running {
		if profile == directProfile {
			continue
		}
		tc := run.cluster
		id := clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
		s.scratchOwners[id] = profile
	}
	directID := s.directIdentity
	directSrc := s.directSource
	s.mu.Unlock()

	if ids, err := clusterprofiles.ReadIdentities(dir, nil); err == nil {
		s.reportClaimedDuplicates(ids, s.scratchOwners, directID, directSrc)
	}
	discovered, err := discoverClusterProfilesWanting(ctx, dir, s.m, func(id clusterprofiles.Identity) bool {
		if directID != (clusterprofiles.Identity{}) && id == directID {
			return false
		}
		_, watched := s.scratchOwners[id]
		return !watched
	})
	if err != nil {
		log.Printf("k8s-event-watcher: profile rescan of %s failed, keeping the current watch set: %v", dir, err)
		return
	}
	for _, tc := range discovered {
		if ctx.Err() != nil {
			return
		}
		switch s.absorbIntoDirect(tc) {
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

// absorbIntoDirect decides what a discovered profile named like the direct
// cluster is. The match is the one buildWatchSet makes at boot, on
// --cluster-name against the profile's cluster name, and it is a guess: the
// in-cluster client reads no cluster_identity, so a bare name is all there is
// to compare, and a fleet may run two clusters of that name in different
// projects or locations. Boot resolves the guess by count: one same-named
// profile is absorbed, two or more and the direct entry is dropped and every
// one of them watched through its profile. The rescan sees the profiles one
// at a time, so the same rule plays out in two steps: the first is absorbed
// (absorbedNow), and a second with a different project or location makes
// the earlier absorption a guess between two clusters (ambiguous): the one
// absorbed earlier is no longer excluded by identity, so the next read
// discovers it and starts it too, which leaves both watched through their
// profiles and the direct entry gone, as at boot.
func (s *clusterSet) absorbIntoDirect(tc targetCluster) absorption {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, direct := s.running[directProfile]; !direct || tc.Name != s.f.clusterName {
		return notAbsorbed
	}
	id := clusterprofiles.Identity{Project: tc.ProjectID, Location: tc.Location, Cluster: tc.Name}
	switch {
	case s.directIdentity == (clusterprofiles.Identity{}):
		s.directIdentity, s.directSource = id, tc.Profile
		log.Printf("k8s-event-watcher: profile %s names %s, which the direct client already watches as %s; starting no second watcher for it",
			tc.Profile, id, s.f.clusterName)
		return absorbedNow
	case s.directIdentity == id:
		return absorbedBefore
	default:
		log.Printf("k8s-event-watcher: profiles name both %s and %s %q, and the in-cluster client cannot say which one it is; watching both through their profiles and dropping the direct entry",
			s.directIdentity, id, s.f.clusterName)
		s.directIdentity, s.directSource = clusterprofiles.Identity{}, ""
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
// one is absorbed. A directory named directProfile is left out:
// discoverClusterProfilesWanting refuses it with a skip of its own.
func (s *clusterSet) reportClaimedDuplicates(ids []clusterprofiles.ProfileIdentity, owners map[clusterprofiles.Identity]string, directID clusterprofiles.Identity, directSrc string) {
	for _, pi := range ids {
		if pi.Profile == directProfile {
			continue
		}
		if directID != (clusterprofiles.Identity{}) && pi.Identity == directID {
			if pi.Profile != directSrc {
				s.reportSkip(pi.Profile, fmt.Errorf("cluster %s is already claimed by profile %s, which the direct client watches as %s", pi.Identity, directSrc, s.f.clusterName))
			}
			continue
		}
		if owner, claimed := owners[pi.Identity]; claimed && owner != pi.Profile {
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

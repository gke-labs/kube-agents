package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

const (
	// capBucketMinBytes is the byte limit the provision Job creates the
	// bucket with (`--max-bucket-size=268435456`, 256 MiB).
	capBucketMinBytes = 256 << 20

	// capBucketCheckInterval paces the config check. A subject transform on
	// the bucket leaves no header for the per-read check
	// (capability.ErrNotMinted), so this check is what sees one. A STREAM.INFO
	// every 5 seconds from each of two replicas is 24 small reads a minute.
	capBucketCheckInterval = 5 * time.Second
)

// capBucketDrift names each provisioned setting cfg no longer holds, in a
// stable order; nil when it holds them all: deletes denied, new entries
// refused rather than old ones dropped when full, the bucket's one subject,
// one value per key, a byte limit not below the provision Job's, no subject
// transform, republish, source or mirror, and not sealed.
func capBucketDrift(cfg jetstream.StreamConfig) []string {
	var drift []string
	if !cfg.DenyDelete {
		drift = append(drift, "deny_delete")
	}
	if cfg.Discard != jetstream.DiscardNew {
		drift = append(drift, "discard")
	}
	if len(cfg.Subjects) != 1 || cfg.Subjects[0] != capability.SubjectPrefix+">" {
		drift = append(drift, "subjects")
	}
	// A stream subject transform rewrites subjects as they are stored. It
	// leaves no header, so only this check sees it.
	if cfg.SubjectTransform != nil {
		drift = append(drift, "subject_transform")
	}
	if cfg.MaxMsgsPerSubject != 1 {
		drift = append(drift, "max_msgs_per_subject")
	}
	if cfg.MaxBytes != -1 && cfg.MaxBytes < capBucketMinBytes {
		drift = append(drift, "max_bytes")
	}
	if cfg.RePublish != nil {
		drift = append(drift, "republish")
	}
	if len(cfg.Sources) != 0 {
		drift = append(drift, "sources")
	}
	if cfg.Mirror != nil {
		drift = append(drift, "mirror")
	}
	if cfg.Sealed {
		drift = append(drift, "sealed")
	}
	return drift
}

// driftGuard holds the config check's verdict. While the bucket has drifted,
// the store it wraps refuses every read and readiness is false; both clear on
// the first check that finds the settings back.
//
// It also remembers what was written meanwhile. Each clean check records the
// bucket's last sequence; when a check finds drift, every revision after the
// last clean one may have been written under it (a subject transform leaves
// no mark on the entry), so once the settings are back the store goes on
// refusing those revisions, up to the bucket's last sequence at the clean
// check that ended it. Drift found at the first check has no clean sequence
// before it, so it covers every revision from 1. The record is in memory: a
// verifier that restarts, or was not running across the drift, does not
// have it.
//
// A check that cannot read the config leaves everything as it stands. Until
// one check has read it, the guard refuses every read and readiness is
// false, as while drifted.
//
// The sequences only mean anything within one bucket. A check that finds the
// bucket recreated (its creation time changed, or its last sequence below
// the last clean one) starts the record again: the earlier windows are
// dropped, and drift found in the new bucket covers it from revision 1.
type driftGuard struct {
	mu        sync.Mutex
	checked   bool
	drifted   bool
	created   time.Time
	lastClean uint64
	openFrom  uint64
	windows   [][2]uint64
}

// isDrifted reports whether the last check found drift.
func (g *driftGuard) isDrifted() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.drifted
}

// createdAt is the bucket's created time as the last check that read it
// found it, zero before one has. The signed-since gate holds only for this
// bucket (capability.SignedSinceGate).
func (g *driftGuard) createdAt() time.Time {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.created
}

// isChecked reports whether any check has read the bucket's config.
func (g *driftGuard) isChecked() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.checked
}

// refuses reports whether a read at revision is refused: every read before
// the first check and while drifted, and afterwards each revision inside a
// window drift covered.
func (g *driftGuard) refuses(revision uint64) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.checked || g.drifted {
		return true
	}
	for _, w := range g.windows {
		if revision >= w[0] && revision <= w[1] {
			return true
		}
	}
	return false
}

// observe records one check's verdict over a bucket created at created
// (zero when unknown) whose last sequence is lastSeq, and reports whether the
// verdict changed.
func (g *driftGuard) observe(drifted bool, lastSeq uint64, created time.Time) (changed bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	recreated := g.checked && (lastSeq < g.lastClean || (!g.created.IsZero() && !created.IsZero() && !created.Equal(g.created)))
	g.checked, g.created = true, created
	if recreated {
		g.windows, g.lastClean = nil, 0
		if g.drifted {
			g.openFrom = 1
		}
	}
	switch {
	case drifted && !g.drifted:
		g.drifted, g.openFrom = true, g.lastClean+1
		return true
	case !drifted && g.drifted:
		g.drifted = false
		g.windows = append(g.windows, [2]uint64{g.openFrom, lastSeq})
		g.lastClean = lastSeq
		return true
	case !drifted:
		g.lastClean = lastSeq
	}
	return false
}

// guardedStore refuses a read its guard refuses.
type guardedStore struct {
	capability.Store
	guard *driftGuard
}

func (s guardedStore) GetRevision(ctx context.Context, key string, revision uint64) ([]byte, error) {
	if s.guard.refuses(revision) {
		return nil, capability.ErrBucketDrifted
	}
	return s.Store.GetRevision(ctx, key, revision)
}

// check reads the bucket's config once and records the verdict, logging only
// when it changes.
func (g *driftGuard) check(ctx context.Context, log *slog.Logger, js jetstream.JetStream) {
	s, err := js.Stream(ctx, capability.Stream)
	if err != nil {
		if ctx.Err() == nil {
			log.Warn("cannot read the cap bucket's config; keeping the last check's verdict",
				"stream", capability.Stream, "drifted", g.isDrifted(), "err", err)
		}
		return
	}
	info := s.CachedInfo()
	drift := capBucketDrift(info.Config)
	if !g.observe(len(drift) != 0, info.State.LastSeq, info.Created) {
		return
	}
	if len(drift) != 0 {
		log.Error("ALERT verifier_cap_bucket_drift: the cap bucket lost a provisioned setting; "+
			"refusing every capability until it is back. To clear it, "+
			"restore the provisioned setting (this line lists it), or, if that isn't possible, delete the bucket and let provisioning recreate it; this drops every live capability, so in-flight tasks fail their next check",
			"stream", capability.Stream, "drift", drift)
		return
	}
	log.Info("the cap bucket's provisioned settings are back; verifying again, "+
		"except entries written while they were not",
		"stream", capability.Stream, "last_sequence", info.State.LastSeq)
}

// checkFirst runs check every interval until one has read the bucket's
// config, so the verifier subscribes only once it has a verdict. It returns
// ctx's error if ctx ends first, and errBusClosed if the bus connection ends
// for good.
func (g *driftGuard) checkFirst(ctx context.Context, log *slog.Logger, js jetstream.JetStream, busClosed <-chan struct{}, interval time.Duration) error {
	for {
		g.check(ctx, log, js)
		if g.isChecked() {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-busClosed:
			return errBusClosed
		case <-time.After(interval):
		}
	}
}

// watch runs check every interval until ctx ends.
func (g *driftGuard) watch(ctx context.Context, log *slog.Logger, js jetstream.JetStream, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			g.check(ctx, log, js)
		}
	}
}

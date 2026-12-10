package main

import (
	"context"
	"log/slog"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

const (
	// capBucketMinBytes is the byte limit the provision Job creates the
	// bucket with (`--max-bytes=256MiB`).
	capBucketMinBytes = 256 << 20

	// capBucketCheckInterval paces the config check. The per-read check
	// (capability.ErrNotMinted) already refuses every entry a source or a
	// republish put in the bucket, at the read, so this check is not what
	// stands between a forged entry and a verdict. It is what notices a
	// setting that changes the bucket's other guarantees (deletes allowed,
	// old entries dropped when full, more than one value per key, a
	// republish or source left in place) and says so, ten times sooner than
	// the operator's five-minute bus poll. A STREAM.INFO every 30 seconds
	// from each of two replicas is four small reads a minute.
	capBucketCheckInterval = 30 * time.Second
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
	// A stream subject transform rewrites a write's subject as it is
	// stored, so a write to one key would be kept under another. It leaves
	// no header, so only this check sees it.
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

// driftGuard holds the latest config check's verdict. While the bucket has
// drifted, the store it wraps refuses every read and readiness is false; both
// clear on the first check that finds the settings back. A check that cannot
// read the config leaves the verdict as it stands.
type driftGuard struct{ drifted atomic.Bool }

// guardedStore refuses every read while its guard reports drift.
type guardedStore struct {
	capability.Store
	guard *driftGuard
}

func (s guardedStore) GetRevision(ctx context.Context, key string, revision uint64) ([]byte, error) {
	if s.guard.drifted.Load() {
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
				"stream", capability.Stream, "drifted", g.drifted.Load(), "err", err)
		}
		return
	}
	drift := capBucketDrift(s.CachedInfo().Config)
	was := g.drifted.Swap(len(drift) != 0)
	switch {
	case len(drift) != 0 && !was:
		log.Error("ALERT verifier_cap_bucket_drift: the cap bucket lost a provisioned setting; "+
			"refusing every capability until it is back",
			"stream", capability.Stream, "drift", drift)
	case len(drift) == 0 && was:
		log.Info("the cap bucket's provisioned settings are back; verifying again", "stream", capability.Stream)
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

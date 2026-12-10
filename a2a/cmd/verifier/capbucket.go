package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"reflect"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// The verifier holds the cap bucket to the limits the provision Job creates
// it with, and gives an existing bucket the max age the operator computes
// (#8958). The provision Job creates a new bucket with that age but never
// edits a stream, so a bucket created before the age existed has none, and
// nothing removes its entries.
//
// Both happen once per start, between the bind and the first answer: a
// bucket that no longer holds its limits is never served, and the age is
// raised before anything else touches the bucket. The verifier is the only
// principal granted an update on the bucket's stream, and this is the only
// code that uses it.

const (
	// capBucketMaxAgeEnv carries the operator's bound, in whole seconds. The
	// operator renders it (a2aCapBucketMaxAgeEnv, the same name the provision
	// Job reads). Unset means no bound: the limits are still held, and the
	// age is left as it is.
	capBucketMaxAgeEnv = "CAP_BUCKET_MAX_AGE_SECONDS"

	// capBucketMinAge is the operator's floor on the bound
	// (a2aCapBucketMinAge).
	capBucketMinAge = 7 * 24 * time.Hour

	// capBucketMaxAge is the operator's highest bound: the dispatcher's
	// year-long cap on the submit stream's retention (a2aMaxSubmitRetention),
	// plus the 6-hour ceiling the CRD puts on the task deadline cap, plus the
	// bound's hour of margin. A larger value is not one the operator renders.
	capBucketMaxAge = 365*24*time.Hour + 6*time.Hour + time.Hour

	// capBucketMinBytes is the byte limit the provision Job creates the
	// bucket with. A larger one, or none (-1), is an admin's raise and passes.
	capBucketMinBytes = 256 << 20
)

// errCapBucketLimits is a bucket that no longer holds one of its fixed
// limits. It is not retried: run exits, and every restart checks again.
var errCapBucketLimits = errors.New("the cap bucket no longer holds the limits the provision Job gives it")

// capBucketTarget reads the operator's bound. Unset is 0 (no bound); a value
// that is not a whole number of seconds from capBucketMinAge to
// capBucketMaxAge is an error, and the caller makes no edit.
func capBucketTarget(getenv func(string) string) (time.Duration, error) {
	v := getenv(capBucketMaxAgeEnv)
	if v == "" {
		return 0, nil
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil || strconv.FormatInt(n, 10) != v {
		return 0, fmt.Errorf("%s=%q is not a whole number of seconds", capBucketMaxAgeEnv, v)
	}
	if lo, hi := int64(capBucketMinAge/time.Second), int64(capBucketMaxAge/time.Second); n < lo || n > hi {
		return 0, fmt.Errorf("%s=%d is outside %d..%d", capBucketMaxAgeEnv, n, lo, hi)
	}
	return time.Duration(n) * time.Second, nil
}

// capBucketDrift names each fixed limit cfg no longer holds, in a stable
// order; nil when it holds them all. The limits are the ones the provision
// Job creates the bucket with and the capability design depends on: deletes
// denied, new entries refused rather than old ones dropped when full, the
// bucket's one subject, one value per key, a byte limit not below the
// Job's, no republish, source or mirror, and not sealed.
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

// capBucketComparable is cfg with the fields a server fills in on its own
// cleared, so a read-back can be compared with what was sent: the server's
// own metadata (the _nats. keys newer servers stamp on every create and
// update) and an empty placement, which some servers drop on update.
func capBucketComparable(cfg jetstream.StreamConfig) jetstream.StreamConfig {
	if cfg.Metadata != nil {
		md := maps.Clone(cfg.Metadata)
		maps.DeleteFunc(md, func(k, _ string) bool { return strings.HasPrefix(k, "_nats.") })
		if len(md) == 0 {
			md = nil
		}
		cfg.Metadata = md
	}
	if cfg.Placement != nil && cfg.Placement.Cluster == "" && len(cfg.Placement.Tags) == 0 {
		cfg.Placement = nil
	}
	return cfg
}

// holdCapBucket reads the bucket's config, refuses it (errCapBucketLimits)
// if it lost a fixed limit, and raises its age to target when target is set
// and the bucket has no age or a shorter one. The edit sends the config it
// read with only the age changed, and the result is read back.
//
// Only a lost limit stops the verifier. An edit that fails, or an age that
// doesn't take, is logged and the verifier serves: the age bounds the
// bucket's size, which the operator's A2ACapBucketHealthy condition reports,
// and the next start tries again. A read error is returned for the caller
// to retry.
func holdCapBucket(ctx context.Context, log *slog.Logger, js jetstream.JetStream, target time.Duration) error {
	s, err := js.Stream(ctx, capability.Stream)
	if err != nil {
		return fmt.Errorf("read the %s config: %w", capability.Stream, err)
	}
	cfg := s.CachedInfo().Config
	if drift := capBucketDrift(cfg); drift != nil {
		return fmt.Errorf("%w: %s", errCapBucketLimits, strings.Join(drift, ", "))
	}
	if target == 0 || cfg.MaxAge >= target {
		return nil
	}
	want := cfg
	want.MaxAge = target
	if _, err := js.UpdateStream(ctx, want); err != nil {
		log.Warn("could not set the cap bucket's max age; serving anyway, and the next start tries again",
			"stream", capability.Stream, "from", cfg.MaxAge.String(), "to", target.String(), "err", err)
		return nil
	}
	s, err = js.Stream(ctx, capability.Stream)
	if err != nil {
		return fmt.Errorf("read back the %s config: %w", capability.Stream, err)
	}
	got := s.CachedInfo().Config
	if drift := capBucketDrift(got); drift != nil {
		return fmt.Errorf("%w after setting its max age: %s", errCapBucketLimits, strings.Join(drift, ", "))
	}
	switch {
	case got.MaxAge != target:
		log.Warn("the cap bucket's max age did not take; serving anyway",
			"stream", capability.Stream, "want", target.String(), "got", got.MaxAge.String())
	case !reflect.DeepEqual(capBucketComparable(got), capBucketComparable(want)):
		log.Error("setting the cap bucket's max age changed another field; its fixed limits still hold",
			"stream", capability.Stream, "sent", fmt.Sprintf("%+v", want), "got", fmt.Sprintf("%+v", got))
	default:
		log.Info("set the cap bucket's max age", "stream", capability.Stream,
			"from", cfg.MaxAge.String(), "to", target.String())
	}
	return nil
}

// capBucketRetryInterval paces keepRaisingCapBucket. A var so a test can
// shorten it.
var capBucketRetryInterval = time.Minute

// keepRaisingCapBucket retries the age raise while the verifier serves, for
// a raise the bind could not make: the update grant reaches the verifier
// through the callout's identity map, which can take effect after the
// verifier connects, and nothing else would roll the verifier to try again.
// It stops once the bucket's age is at least target, on ctx's end, or on a
// bucket that lost a fixed limit, which it logs; the next start refuses it.
func keepRaisingCapBucket(ctx context.Context, log *slog.Logger, js jetstream.JetStream, target time.Duration) {
	if target == 0 {
		return
	}
	for {
		s, err := js.Stream(ctx, capability.Stream)
		if err == nil && s.CachedInfo().Config.MaxAge >= target {
			return
		}
		if err == nil {
			if err = holdCapBucket(ctx, log, js, target); errors.Is(err, errCapBucketLimits) {
				log.Error("stopped retrying the cap bucket's max age: "+err.Error(), "stream", capability.Stream)
				return
			}
		}
		if err != nil && ctx.Err() == nil {
			log.Warn("cannot read the cap bucket's config; retrying its max age later", "stream", capability.Stream, "err", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(capBucketRetryInterval):
		}
	}
}

package gateway

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"
	"time"
)

const (
	entraRefreshHalfBackoff = a2aEntraKeysMinRefresh / 2
	entraRefreshPreExpiry   = time.Hour
	entraHeaderAlgKey       = "alg"
	entraHeaderKidKey       = "kid"
)

var entraRefreshTestStart = time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)

func entraHeaderFor(kid string) map[string]any {
	return map[string]any{entraHeaderAlgKey: a2aEntraAlgorithm, entraHeaderKidKey: kid}
}

func (f *fakeTenant) unpublish(kid string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	delete(f.keys, kid)
}

// TestEntraVerifierColdStartFailureRespectsBackoff: when the first fetch fails
// with nothing cached, requests inside a2aEntraKeysMinRefresh return the fetch
// failure without retrying, and a request at a2aEntraKeysMinRefresh retries
// and caches the key set once the endpoint recovers.
func TestEntraVerifierColdStartFailureRespectsBackoff(t *testing.T) {
	t.Parallel()
	f := newFakeTenant(t)
	f.answer(http.StatusServiceUnavailable)
	v := testEntraVerifier(f)
	clock := entraRefreshTestStart
	v.now = func() time.Time { return clock }
	signing, _, _ := entraKeys(t)

	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err == nil || errors.Is(err, errEntraTokenRefused) || !strings.Contains(err.Error(), "HTTP 503") {
		t.Fatalf("cold-start outage: err = %v, want HTTP 503 fetch failure", err)
	}
	if n := f.fetches.Load(); n != 1 {
		t.Fatalf("cold-start fetches = %d, want 1", n)
	}

	// Even if the endpoint recovers inside a2aEntraKeysMinRefresh, the verifier
	// stays in backoff and returns the cached fetch error without refetching.
	f.answer(http.StatusOK)
	clock = clock.Add(entraRefreshHalfBackoff)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err == nil || errors.Is(err, errEntraTokenRefused) || !strings.Contains(err.Error(), "HTTP 503") {
		t.Fatalf("cold-start inside backoff: err = %v, want cached HTTP 503 fetch failure", err)
	}
	if n := f.fetches.Load(); n != 1 {
		t.Fatalf("cold-start inside backoff fetches = %d, want 1", n)
	}

	// At the exact a2aEntraKeysMinRefresh boundary: the verifier retries,
	// succeeds, and records fetched so subsequent calls stay cached.
	clock = clock.Add(a2aEntraKeysMinRefresh - entraRefreshHalfBackoff)
	id, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock)))
	if err != nil {
		t.Fatalf("cold-start retry after backoff: %v", err)
	}
	if id.objectID != entraTestObjectID {
		t.Fatalf("cold-start retry identity = %+v, want objectID %q", id, entraTestObjectID)
	}
	if n := f.fetches.Load(); n != 2 {
		t.Fatalf("cold-start retry fetches = %d, want 2", n)
	}

	clock = clock.Add(a2aEntraKeysMinRefresh)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("post-recovery verify: %v", err)
	}
	if n := f.fetches.Load(); n != 2 {
		t.Fatalf("post-recovery cached fetches = %d, want 2", n)
	}
}

// TestEntraVerifierFailedRefreshRetriesAfterMinRefresh: when a cached key set
// expires and the refresh fails transiently, the cached key still verifies
// through the outage, retries are held off for a2aEntraKeysMinRefresh, and the
// next attempt after that backoff retries the fetch rather than trusting the
// stale set for another a2aEntraKeysTTL. Once the endpoint recovers, a revoked
// key is refused immediately and a newly published key is cached for a full TTL.
func TestEntraVerifierFailedRefreshRetriesAfterMinRefresh(t *testing.T) {
	t.Parallel()
	f := newFakeTenant(t)
	v := testEntraVerifier(f)
	clock := entraRefreshTestStart
	v.now = func() time.Time { return clock }
	signing, rotated, _ := entraKeys(t)

	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("initial verify: %v", err)
	}
	if n := f.fetches.Load(); n != 1 {
		t.Fatalf("initial fetches = %d, want 1", n)
	}

	// The set expires while the tenant's keys endpoint is down: the refresh is
	// tried once and fails, while the cached key still verifies.
	f.answer(http.StatusServiceUnavailable)
	clock = clock.Add(a2aEntraKeysTTL)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("stale key during outage: %v", err)
	}
	if n := f.fetches.Load(); n != 2 {
		t.Fatalf("expired set fetches = %d, want 2", n)
	}

	// Inside the minimum refresh interval after the failed attempt: cached key
	// serves with no extra fetch.
	clock = clock.Add(entraRefreshHalfBackoff)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("stale key inside backoff: %v", err)
	}
	if n := f.fetches.Load(); n != 2 {
		t.Fatalf("inside backoff fetches = %d, want 2", n)
	}

	// After a2aEntraKeysMinRefresh: the verifier retries the fetch rather than
	// waiting another a2aEntraKeysTTL.
	clock = clock.Add(a2aEntraKeysMinRefresh)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("stale key on retry during continued outage: %v", err)
	}
	if n := f.fetches.Load(); n != 3 {
		t.Fatalf("after min refresh fetches = %d, want 3 (failed refresh must not reset TTL)", n)
	}

	// Endpoint recovers with the old key revoked and the rotated key published.
	f.unpublish(entraTestKid)
	f.publish(entraTestRotatedKid, &rotated.PublicKey)
	f.answer(http.StatusOK)
	clock = clock.Add(a2aEntraKeysMinRefresh)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); !errors.Is(err, errEntraTokenRefused) || !strings.Contains(err.Error(), "does not publish") {
		t.Fatalf("revoked key after recovery: err = %v, want refusal for unpublished key", err)
	}
	if n := f.fetches.Load(); n != 4 {
		t.Fatalf("recovery fetches = %d, want 4", n)
	}

	// The rotated key verifies from the refreshed cache without another fetch,
	// and stays cached past a2aEntraKeysMinRefresh because fetched was updated
	// on the successful refresh.
	rotatedHeader := entraHeaderFor(entraTestRotatedKid)
	if _, err := v.verify(context.Background(), mintEntra(t, rotated, rotatedHeader, entraClaimsAt(clock))); err != nil {
		t.Fatalf("rotated key after recovery: %v", err)
	}
	clock = clock.Add(a2aEntraKeysMinRefresh)
	if _, err := v.verify(context.Background(), mintEntra(t, rotated, rotatedHeader, entraClaimsAt(clock))); err != nil {
		t.Fatalf("rotated key after min refresh: %v", err)
	}
	if n := f.fetches.Load(); n != 4 {
		t.Fatalf("post-recovery cached fetches = %d, want 4", n)
	}
}

// TestEntraVerifierFailedUnknownKeyFetchDoesNotExtendTTL: a failed refresh
// triggered by an unknown key id must not advance the cached set's TTL.
func TestEntraVerifierFailedUnknownKeyFetchDoesNotExtendTTL(t *testing.T) {
	t.Parallel()
	f := newFakeTenant(t)
	v := testEntraVerifier(f)
	clock := entraRefreshTestStart
	v.now = func() time.Time { return clock }
	signing, rotated, _ := entraKeys(t)

	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); err != nil {
		t.Fatalf("initial verify: %v", err)
	}

	// Just before the cached set expires, an unknown key triggers a fetch that
	// fails transiently.
	clock = clock.Add(a2aEntraKeysTTL - entraRefreshPreExpiry)
	f.answer(http.StatusServiceUnavailable)
	rotatedHeader := entraHeaderFor(entraTestRotatedKid)
	if _, err := v.verify(context.Background(), mintEntra(t, rotated, rotatedHeader, entraClaimsAt(clock))); err == nil || errors.Is(err, errEntraTokenRefused) {
		t.Fatalf("unknown key during outage: err = %v, want a failure to check", err)
	}
	if n := f.fetches.Load(); n != 2 {
		t.Fatalf("unknown-key fetches = %d, want 2", n)
	}

	// At the original TTL expiry, the cached set must still be treated as
	// expired and refreshed rather than having its TTL extended by the failed
	// unknown-key fetch.
	f.unpublish(entraTestKid)
	f.publish(entraTestRotatedKid, &rotated.PublicKey)
	f.answer(http.StatusOK)
	clock = clock.Add(entraRefreshPreExpiry)
	if _, err := v.verify(context.Background(), mintEntra(t, signing, nil, entraClaimsAt(clock))); !errors.Is(err, errEntraTokenRefused) || !strings.Contains(err.Error(), "does not publish") {
		t.Fatalf("revoked key at original TTL expiry: err = %v, want refusal for unpublished key", err)
	}
	if n := f.fetches.Load(); n != 3 {
		t.Fatalf("post-TTL fetches = %d, want 3", n)
	}
}

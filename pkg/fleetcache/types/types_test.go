package types

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

func TestValidateCacheableKind(t *testing.T) {
	t.Parallel()

	t.Run("allowed kinds", func(t *testing.T) {
		t.Parallel()
		expectedAllowed := []ResourceKind{
			KindCluster,
			KindNodePool,
			KindNamespace,
			KindDeployment,
			KindStatefulSet,
			KindDaemonSet,
		}
		if len(AllowedResourceKinds) != len(expectedAllowed) {
			t.Fatalf("AllowedResourceKinds len = %d, want %d", len(AllowedResourceKinds), len(expectedAllowed))
		}
		for _, kind := range expectedAllowed {
			t.Run(string(kind), func(t *testing.T) {
				if err := ValidateCacheableKind(kind); err != nil {
					t.Errorf("ValidateCacheableKind(%q) = %v, want nil", kind, err)
				}
			})
		}
	})

	t.Run("forbidden kinds rejected", func(t *testing.T) {
		t.Parallel()
		cases := []ResourceKind{
			KindPod,
			KindEvent,
			KindLog,
			KindSecret,
			KindConfigMap,
			ResourceKind("pod"),
			ResourceKind("Pods"),
			ResourceKind("EVENT"),
			ResourceKind("logs"),
			ResourceKind("secrets"),
			ResourceKind("configmaps"),
			ResourceKind("  Secret  "),
		}
		for _, kind := range cases {
			t.Run(string(kind), func(t *testing.T) {
				err := ValidateCacheableKind(kind)
				if err == nil {
					t.Fatalf("ValidateCacheableKind(%q) = nil, want ErrForbiddenResourceKind", kind)
				}
				if !errors.Is(err, ErrForbiddenResourceKind) {
					t.Errorf("ValidateCacheableKind(%q) error = %v, want wrapping ErrForbiddenResourceKind", kind, err)
				}
			})
		}
	})

	t.Run("unknown and empty kinds rejected", func(t *testing.T) {
		t.Parallel()
		cases := []ResourceKind{
			"",
			"   ",
			"ServiceAccount",
			"Ingress",
			"cluster", // must match canonical ResourceKind
		}
		for _, kind := range cases {
			t.Run(string(kind), func(t *testing.T) {
				err := ValidateCacheableKind(kind)
				if err == nil {
					t.Fatalf("ValidateCacheableKind(%q) = nil, want ErrUnknownResourceKind", kind)
				}
				if !errors.Is(err, ErrUnknownResourceKind) {
					t.Errorf("ValidateCacheableKind(%q) error = %v, want wrapping ErrUnknownResourceKind", kind, err)
				}
			})
		}
	})
}

func TestFreshnessInfoCalculation(t *testing.T) {
	t.Parallel()

	now := time.Date(2026, 12, 9, 12, 0, 0, 0, time.UTC)
	ttl := 15 * time.Minute

	tests := []struct {
		name           string
		observedAt     time.Time
		ttl            time.Duration
		wantAgeSeconds int64
		wantStale      bool
		wantTTLSeconds int64
	}{
		{
			name:           "fresh within ttl",
			observedAt:     now.Add(-5 * time.Minute),
			ttl:            ttl,
			wantAgeSeconds: 300,
			wantStale:      false,
			wantTTLSeconds: 900,
		},
		{
			name:           "exactly at ttl boundary is not stale",
			observedAt:     now.Add(-15 * time.Minute),
			ttl:            ttl,
			wantAgeSeconds: 900,
			wantStale:      false,
			wantTTLSeconds: 900,
		},
		{
			name:           "one second past ttl is stale",
			observedAt:     now.Add(-15*time.Minute - time.Second),
			ttl:            ttl,
			wantAgeSeconds: 901,
			wantStale:      true,
			wantTTLSeconds: 900,
		},
		{
			name:           "zero observed_at is stale",
			observedAt:     time.Time{},
			ttl:            ttl,
			wantAgeSeconds: 0,
			wantStale:      true,
			wantTTLSeconds: 900,
		},
		{
			name:           "future observed_at clamps age to zero",
			observedAt:     now.Add(2 * time.Minute),
			ttl:            ttl,
			wantAgeSeconds: 0,
			wantStale:      false,
			wantTTLSeconds: 900,
		},
		{
			name:           "zero ttl marks record stale",
			observedAt:     now.Add(-10 * time.Second),
			ttl:            0,
			wantAgeSeconds: 10,
			wantStale:      true,
			wantTTLSeconds: 0,
		},
		{
			name:           "negative ttl clamps ttl seconds and marks stale",
			observedAt:     now,
			ttl:            -5 * time.Second,
			wantAgeSeconds: 0,
			wantStale:      true,
			wantTTLSeconds: 0,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			got := NewFreshnessInfo(tc.observedAt, now, tc.ttl)
			if got.AgeSeconds != tc.wantAgeSeconds {
				t.Errorf("AgeSeconds = %d, want %d", got.AgeSeconds, tc.wantAgeSeconds)
			}
			if got.Stale != tc.wantStale {
				t.Errorf("Stale = %v, want %v", got.Stale, tc.wantStale)
			}
			if got.FreshnessTTLSeconds != tc.wantTTLSeconds {
				t.Errorf("FreshnessTTLSeconds = %d, want %d", got.FreshnessTTLSeconds, tc.wantTTLSeconds)
			}
		})
	}
}

func TestJSONForwardAndBackwardCompatibility(t *testing.T) {
	t.Parallel()

	t.Run("ClusterRecord ignores unknown N+1 fields and tolerates missing N-1 fields", func(t *testing.T) {
		t.Parallel()

		// N+1 payload with extra fields not yet known to an N reader.
		nPlusOne := `{
			"id": "projects/p1/locations/us-central1/clusters/c1",
			"project_id": "p1",
			"name": "c1",
			"location": "us-central1",
			"k8s_version": "1.33.1-gke.100",
			"status": "RUNNING",
			"endpoint": "10.0.0.1",
			"ca_cert_hash": "sha256:abc123",
			"node_pools": [
				{
					"name": "default-pool",
					"version": "1.33.1-gke.100",
					"node_count": 12,
					"machine_type": "e2-standard-4",
					"status": "RUNNING",
					"locations": ["us-central1-a"],
					"future_pool_flag": true
				}
			],
			"workload_count": 42,
			"observed_at": "2026-12-09T12:00:00Z",
			"source": "cai",
			"stage": 1,
			"future_v2_field": {"nested": [1, 2, 3]}
		}`

		var rec ClusterRecord
		if err := json.Unmarshal([]byte(nPlusOne), &rec); err != nil {
			t.Fatalf("Unmarshal N+1 ClusterRecord failed: %v", err)
		}
		if rec.ID != "projects/p1/locations/us-central1/clusters/c1" || rec.ProjectID != "p1" || rec.Name != "c1" {
			t.Errorf("unexpected cluster identity: %+v", rec)
		}
		if rec.WorkloadCount != 42 || rec.Stage != DiscoveryStageShape || len(rec.NodePools) != 1 {
			t.Errorf("unexpected cluster fields: %+v", rec)
		}
		if rec.NodePools[0].NodeCount != 12 || rec.NodePools[0].MachineType != "e2-standard-4" {
			t.Errorf("unexpected node pool fields: %+v", rec.NodePools[0])
		}

		// Older N-1 payload omitting optional additive fields (endpoint, ca_cert_hash, node_pools).
		nMinusOne := `{
			"id": "c2",
			"project_id": "p2",
			"name": "c2",
			"location": "europe-west1",
			"k8s_version": "1.32.0",
			"status": "RUNNING",
			"observed_at": "2026-12-09T11:00:00Z",
			"source": "k8s",
			"stage": 1
		}`
		var older ClusterRecord
		if err := json.Unmarshal([]byte(nMinusOne), &older); err != nil {
			t.Fatalf("Unmarshal N-1 ClusterRecord failed: %v", err)
		}
		if older.ID != "c2" || older.Endpoint != "" || older.CACertHash != "" || len(older.NodePools) != 0 {
			t.Errorf("unexpected N-1 ClusterRecord: %+v", older)
		}
	})

	t.Run("WorkloadMetadataRecord ignores unknown fields", func(t *testing.T) {
		t.Parallel()

		payload := `{
			"cluster_id": "c1",
			"project_id": "p1",
			"namespace": "payments",
			"kind": "Deployment",
			"name": "checkout",
			"images": ["gcr.io/p1/checkout:v1"],
			"replicas": 3,
			"ready_replicas": 3,
			"label_keys": ["app", "team", "secret-tag"],
			"allowed_labels": {"app": "checkout", "team": "payments"},
			"annotation_keys": ["owner"],
			"allowed_annotations": {},
			"observed_at": "2026-12-09T12:00:00Z",
			"future_workload_metric": 99
		}`

		var rec WorkloadMetadataRecord
		if err := json.Unmarshal([]byte(payload), &rec); err != nil {
			t.Fatalf("Unmarshal WorkloadMetadataRecord failed: %v", err)
		}
		if rec.Kind != KindDeployment || rec.Replicas != 3 || rec.ReadyReplicas != 3 {
			t.Errorf("unexpected workload fields: %+v", rec)
		}
		if rec.AllowedLabels["team"] != "payments" || len(rec.LabelKeys) != 3 {
			t.Errorf("unexpected labels: keys=%v allowed=%v", rec.LabelKeys, rec.AllowedLabels)
		}
	})

	t.Run("SweepResponse and CacheStaleError round-trip with unknown fields ignored", func(t *testing.T) {
		t.Parallel()

		sweepJSON := `{
			"items": [],
			"total_in_scope": 100,
			"stale_count": 5,
			"missing_count": 2,
			"stale_ratio": 0.07,
			"coverage": {"stage": 2, "gaps": ["stage3 pending"], "future_cov": 1},
			"future_sweep_field": "ignored"
		}`
		var sweep SweepResponse
		if err := json.Unmarshal([]byte(sweepJSON), &sweep); err != nil {
			t.Fatalf("Unmarshal SweepResponse failed: %v", err)
		}
		if sweep.TotalInScope != 100 || sweep.StaleCount != 5 || sweep.MissingCount != 2 || sweep.StaleRatio != 0.07 {
			t.Errorf("unexpected SweepResponse: %+v", sweep)
		}
		if sweep.Coverage.Stage != DiscoveryStageHealth || len(sweep.Coverage.Gaps) != 1 {
			t.Errorf("unexpected CoverageInfo: %+v", sweep.Coverage)
		}

		staleErr := &CacheStaleError{
			Code:              ErrorCodeCacheStale,
			Message:           "stale share exceeds threshold",
			TotalInScope:      100,
			StaleCount:        20,
			MissingCount:      5,
			StaleRatio:        0.25,
			Threshold:         DefaultStaleAbortRatio,
			MaxLiveFallback:   DefaultMaxLiveFallback,
			RetryAfterSeconds: 60,
		}
		if !strings.Contains(staleErr.Error(), ErrorCodeCacheStale) {
			t.Errorf("CacheStaleError.Error() = %q, want containing %q", staleErr.Error(), ErrorCodeCacheStale)
		}
		raw, err := json.Marshal(staleErr)
		if err != nil {
			t.Fatalf("Marshal CacheStaleError failed: %v", err)
		}
		var decoded CacheStaleError
		if err := json.Unmarshal(raw, &decoded); err != nil {
			t.Fatalf("Unmarshal CacheStaleError failed: %v", err)
		}
		if decoded.Code != ErrorCodeCacheStale || decoded.StaleRatio != 0.25 || decoded.MaxLiveFallback != 25 {
			t.Errorf("decoded CacheStaleError = %+v", decoded)
		}
	})
}

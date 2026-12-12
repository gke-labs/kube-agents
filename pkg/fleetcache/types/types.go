// Package types defines the frozen domain records, freshness/sweep wire types,
// R5a resource-class guards, and package interfaces for the Fleet Cache service.
//
// See docs/designs/fleet-cache.md for the architecture decision record and
// api/fleetcache/v1/openapi.yaml for the frozen HTTP/JSON wire contract.
package types

import (
	"errors"
	"fmt"
	"strings"
	"time"
)

const (
	// DefaultStaleAbortRatio is the default fraction of authorized in-scope
	// clusters that may be stale or missing before a fleet sweep aborts with
	// HTTP 503 cache_stale rather than triggering a fleet-wide live fallback.
	DefaultStaleAbortRatio = 0.20

	// DefaultMaxLiveFallback is the default cap on bounded background-class
	// live cluster reads permitted for a single sweep when the stale ratio is
	// at or below DefaultStaleAbortRatio.
	DefaultMaxLiveFallback = 25

	// ErrorCodeCacheStale is the stable machine-readable error code returned
	// with HTTP 503 when a sweep exceeds the configured stale_abort_ratio.
	ErrorCodeCacheStale = "cache_stale"
)

// DiscoveryStage identifies the R6 zero-model discovery stage reached for a
// cluster or fleet sweep.
type DiscoveryStage int

const (
	// DiscoveryStageUnknown indicates no discovery stage has completed yet.
	DiscoveryStageUnknown DiscoveryStage = 0
	// DiscoveryStageShape is Stage 1 (<= 30m): cluster, node pools, k8s version,
	// location, endpoint/CA hash, and workload count.
	DiscoveryStageShape DiscoveryStage = 1
	// DiscoveryStageHealth is Stage 2 (<= 4h): health summary and replica rollups.
	DiscoveryStageHealth DiscoveryStage = 2
	// DiscoveryStageDetail is Stage 3 (<= 24h): full R5a-allowlisted workload metadata.
	DiscoveryStageDetail DiscoveryStage = 3
)

// String returns a human-readable label for the discovery stage.
func (s DiscoveryStage) String() string {
	switch s {
	case DiscoveryStageShape:
		return "stage1_shape"
	case DiscoveryStageHealth:
		return "stage2_health"
	case DiscoveryStageDetail:
		return "stage3_detail"
	default:
		return "unknown"
	}
}

// ResourceKind identifies a Kubernetes or GKE resource class for R5a ingress
// enforcement.
type ResourceKind string

const (
	// Allowed resource kinds (R5a metadata allowlist).
	KindCluster     ResourceKind = "Cluster"
	KindNodePool    ResourceKind = "NodePool"
	KindNamespace   ResourceKind = "Namespace"
	KindDeployment  ResourceKind = "Deployment"
	KindStatefulSet ResourceKind = "StatefulSet"
	KindDaemonSet   ResourceKind = "DaemonSet"

	// Explicitly forbidden resource kinds (live-only or secret/payload-bearing).
	KindPod       ResourceKind = "Pod"
	KindEvent     ResourceKind = "Event"
	KindLog       ResourceKind = "Log"
	KindSecret    ResourceKind = "Secret"
	KindConfigMap ResourceKind = "ConfigMap"
)

// AllowedResourceKinds lists the canonical resource kinds permitted in the
// Fleet Cache under R5a.
var AllowedResourceKinds = []ResourceKind{
	KindCluster,
	KindNodePool,
	KindNamespace,
	KindDeployment,
	KindStatefulSet,
	KindDaemonSet,
}

// ForbiddenResourceKinds lists resource kinds that are explicitly prohibited
// from ever being persisted in the Fleet Cache.
var ForbiddenResourceKinds = []ResourceKind{
	KindPod,
	KindEvent,
	KindLog,
	KindSecret,
	KindConfigMap,
}

var (
	// ErrForbiddenResourceKind is returned when a caller attempts to cache an
	// explicitly forbidden resource class (Pod, Event, Log, Secret, ConfigMap).
	ErrForbiddenResourceKind = errors.New("resource kind is forbidden from fleet cache")

	// ErrUnknownResourceKind is returned when a resource kind is not on the
	// R5a cacheable allowlist.
	ErrUnknownResourceKind = errors.New("resource kind is not on the fleet cache allowlist")
)

// ValidateCacheableKind enforces the R5a resource-class allowlist. It returns
// an error wrapping ErrForbiddenResourceKind for explicitly forbidden classes
// (case-insensitively, including plural forms) and an error wrapping
// ErrUnknownResourceKind for any kind not on the canonical allowlist.
func ValidateCacheableKind(kind ResourceKind) error {
	trimmed := strings.TrimSpace(string(kind))
	if trimmed == "" {
		return fmt.Errorf("validate cacheable kind: empty kind: %w", ErrUnknownResourceKind)
	}

	switch ResourceKind(trimmed) {
	case KindCluster, KindNodePool, KindNamespace, KindDeployment, KindStatefulSet, KindDaemonSet:
		return nil
	}

	switch strings.ToLower(trimmed) {
	case "pod", "pods",
		"event", "events",
		"log", "logs",
		"secret", "secrets",
		"configmap", "configmaps":
		return fmt.Errorf("validate cacheable kind %q: %w", trimmed, ErrForbiddenResourceKind)
	default:
		return fmt.Errorf("validate cacheable kind %q: %w", trimmed, ErrUnknownResourceKind)
	}
}

// NodePoolRecord holds R5a-allowlisted metadata for a single node pool on a
// cluster.
type NodePoolRecord struct {
	Name        string   `json:"name"`
	Version     string   `json:"version"`
	NodeCount   int      `json:"node_count"`
	MachineType string   `json:"machine_type,omitempty"`
	Status      string   `json:"status"`
	Locations   []string `json:"locations,omitempty"`
}

// ClusterRecord holds R5a-allowlisted metadata for a single cluster.
type ClusterRecord struct {
	ID            string           `json:"id"`
	ProjectID     string           `json:"project_id"`
	Name          string           `json:"name"`
	Location      string           `json:"location"`
	K8sVersion    string           `json:"k8s_version"`
	Status        string           `json:"status"`
	Endpoint      string           `json:"endpoint,omitempty"`
	CACertHash    string           `json:"ca_cert_hash,omitempty"`
	NodePools     []NodePoolRecord `json:"node_pools,omitempty"`
	WorkloadCount int              `json:"workload_count"`
	ObservedAt    time.Time        `json:"observed_at"`
	Source        string           `json:"source"`
	Stage         DiscoveryStage   `json:"stage"`
}

// WorkloadMetadataRecord holds R5a-allowlisted metadata for a single
// Deployment, StatefulSet, or DaemonSet. Label and annotation keys are stored
// in LabelKeys and AnnotationKeys; values are persisted in AllowedLabels and
// AllowedAnnotations only for admin-approved keys.
type WorkloadMetadataRecord struct {
	ClusterID          string            `json:"cluster_id"`
	ProjectID          string            `json:"project_id"`
	Namespace          string            `json:"namespace"`
	Kind               ResourceKind      `json:"kind"`
	Name               string            `json:"name"`
	Images             []string          `json:"images,omitempty"`
	Replicas           int32             `json:"replicas"`
	ReadyReplicas      int32             `json:"ready_replicas"`
	LabelKeys          []string          `json:"label_keys,omitempty"`
	AllowedLabels      map[string]string `json:"allowed_labels,omitempty"`
	AnnotationKeys     []string          `json:"annotation_keys,omitempty"`
	AllowedAnnotations map[string]string `json:"allowed_annotations,omitempty"`
	ObservedAt         time.Time         `json:"observed_at"`
}

// SyncCheckpoint persists durable progress for a feed or background fill
// pipeline so pod restarts and upgrades resume without full rediscovery.
type SyncCheckpoint struct {
	Pipeline  string         `json:"pipeline"`
	ScopeKey  string         `json:"scope_key"`
	Cursor    string         `json:"cursor"`
	Stage     DiscoveryStage `json:"stage"`
	UpdatedAt time.Time      `json:"updated_at"`
}

// ChangeEventType classifies an incremental change feed event.
type ChangeEventType string

const (
	ChangeEventUpsert ChangeEventType = "upsert"
	ChangeEventDelete ChangeEventType = "delete"
)

// ChangeEvent represents a single incremental mutation delivered by a
// ClusterFeedAdapter.
type ChangeEvent struct {
	ID         string                  `json:"id"`
	Type       ChangeEventType         `json:"type"`
	Kind       ResourceKind            `json:"kind"`
	ProjectID  string                  `json:"project_id"`
	ClusterID  string                  `json:"cluster_id"`
	OccurredAt time.Time               `json:"occurred_at"`
	Source     string                  `json:"source"`
	Cluster    *ClusterRecord          `json:"cluster,omitempty"`
	Workload   *WorkloadMetadataRecord `json:"workload,omitempty"`
}

// FreshnessInfo describes the observation timestamp, age, and staleness of a
// cached record relative to a caller's freshness TTL.
type FreshnessInfo struct {
	ObservedAt          time.Time `json:"observed_at"`
	AgeSeconds          int64     `json:"age_seconds"`
	Stale               bool      `json:"stale"`
	FreshnessTTLSeconds int64     `json:"freshness_ttl_seconds"`
}

// NewFreshnessInfo computes a FreshnessInfo for observedAt evaluated at now
// against ttl. Zero observedAt is always stale; future timestamps (clock skew)
// clamp AgeSeconds to 0; non-positive ttl is always stale.
func NewFreshnessInfo(observedAt, now time.Time, ttl time.Duration) FreshnessInfo {
	ttlSeconds := int64(ttl / time.Second)
	if ttlSeconds < 0 {
		ttlSeconds = 0
	}
	if observedAt.IsZero() {
		return FreshnessInfo{
			ObservedAt:          observedAt,
			AgeSeconds:          0,
			Stale:               true,
			FreshnessTTLSeconds: ttlSeconds,
		}
	}

	age := now.Sub(observedAt)
	if age < 0 {
		age = 0
	}
	ageSeconds := int64(age / time.Second)
	stale := ttl <= 0 || age > ttl

	return FreshnessInfo{
		ObservedAt:          observedAt.UTC(),
		AgeSeconds:          ageSeconds,
		Stale:               stale,
		FreshnessTTLSeconds: ttlSeconds,
	}
}

// CoverageInfo reports the R6 discovery stage reached for a response and any
// explicit coverage gaps (for example, clusters still in Stage 1).
type CoverageInfo struct {
	Stage DiscoveryStage `json:"stage"`
	Gaps  []string       `json:"gaps,omitempty"`
}

// SweepItem pairs a cached cluster record with its computed freshness and
// optional workload metadata.
type SweepItem struct {
	Cluster   ClusterRecord            `json:"cluster"`
	Freshness FreshnessInfo            `json:"freshness"`
	Workloads []WorkloadMetadataRecord `json:"workloads,omitempty"`
}

// SweepResponse is the HTTP/JSON response payload for GET /v1/sweep. All
// counts and StaleRatio are computed strictly over the caller's authorized
// in-scope clusters.
type SweepResponse struct {
	Items        []SweepItem  `json:"items"`
	TotalInScope int          `json:"total_in_scope"`
	StaleCount   int          `json:"stale_count"`
	MissingCount int          `json:"missing_count"`
	StaleRatio   float64      `json:"stale_ratio"`
	Coverage     CoverageInfo `json:"coverage"`
}

// CacheStaleError is returned (as HTTP 503) when the fraction of stale or
// missing authorized in-scope clusters exceeds the configured
// stale_abort_ratio.
type CacheStaleError struct {
	Code              string  `json:"code"`
	Message           string  `json:"message"`
	TotalInScope      int     `json:"total_in_scope"`
	StaleCount        int     `json:"stale_count"`
	MissingCount      int     `json:"missing_count"`
	StaleRatio        float64 `json:"stale_ratio"`
	Threshold         float64 `json:"threshold"`
	MaxLiveFallback   int     `json:"max_live_fallback"`
	RetryAfterSeconds int     `json:"retry_after_seconds,omitempty"`
}

// Error implements the error interface.
func (e *CacheStaleError) Error() string {
	if e == nil {
		return ErrorCodeCacheStale
	}
	if e.Message != "" {
		return fmt.Sprintf("%s: %s (stale=%d missing=%d total=%d ratio=%.3f threshold=%.3f)",
			e.codeOrDefault(), e.Message, e.StaleCount, e.MissingCount, e.TotalInScope, e.StaleRatio, e.Threshold)
	}
	return fmt.Sprintf("%s: stale=%d missing=%d total=%d ratio=%.3f threshold=%.3f",
		e.codeOrDefault(), e.StaleCount, e.MissingCount, e.TotalInScope, e.StaleRatio, e.Threshold)
}

func (e *CacheStaleError) codeOrDefault() string {
	if e.Code != "" {
		return e.Code
	}
	return ErrorCodeCacheStale
}

// ClusterFilter narrows cluster queries within an already-enforced GrantScope.
type ClusterFilter struct {
	ProjectID  string `json:"project_id,omitempty"`
	Location   string `json:"location,omitempty"`
	K8sVersion string `json:"k8s_version,omitempty"`
	Limit      int    `json:"limit,omitempty"`
	Cursor     string `json:"cursor,omitempty"`
}

// WorkloadFilter narrows workload queries within an already-enforced GrantScope.
type WorkloadFilter struct {
	ProjectID string       `json:"project_id,omitempty"`
	ClusterID string       `json:"cluster_id,omitempty"`
	Namespace string       `json:"namespace,omitempty"`
	Kind      ResourceKind `json:"kind,omitempty"`
	LabelKey  string       `json:"label_key,omitempty"`
	Limit     int          `json:"limit,omitempty"`
	Cursor    string       `json:"cursor,omitempty"`
}

// ExportBundle is the payload produced by POST /v1/admin/export.
type ExportBundle struct {
	ExportedAt  time.Time                `json:"exported_at"`
	Clusters    []ClusterRecord          `json:"clusters"`
	Workloads   []WorkloadMetadataRecord `json:"workloads"`
	Checkpoints []SyncCheckpoint         `json:"checkpoints,omitempty"`
}

// DeleteDataRequest scopes an on-demand deletion for DELETE /v1/admin/data.
type DeleteDataRequest struct {
	ProjectID string `json:"project_id,omitempty"`
	ClusterID string `json:"cluster_id,omitempty"`
	All       bool   `json:"all,omitempty"`
}

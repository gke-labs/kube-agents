package types

import (
	"context"
	"time"
)

// IngressFilter enforces R5a write-time data rules before any record is
// persisted to the Store. Implementations must project only allowlisted
// fields, reject forbidden resource kinds, and drop label/annotation values
// whose keys are not on the admin-approved allowlist.
type IngressFilter interface {
	// ValidateKind checks whether kind is permitted in the Fleet Cache.
	ValidateKind(kind ResourceKind) error

	// FilterCluster validates and projects raw into an R5a-compliant ClusterRecord.
	FilterCluster(ctx context.Context, raw ClusterRecord) (ClusterRecord, error)

	// FilterWorkload validates and projects raw into an R5a-compliant WorkloadMetadataRecord,
	// retaining all label/annotation keys while stripping values for non-allowlisted keys.
	FilterWorkload(ctx context.Context, raw WorkloadMetadataRecord) (WorkloadMetadataRecord, error)
}

// GrantScope represents the verified set of projects and clusters an asking
// task is authorized to read. Implementations must enforce scoping at the
// storage query layer (SQL WHERE predicates), never by caller-side filtering.
type GrantScope interface {
	// Subject returns the authenticated caller identity (task/pod subject).
	Subject() string

	// AllowsProject reports whether the caller's grant covers projectID.
	AllowsProject(projectID string) bool

	// AllowsCluster reports whether the caller's grant covers clusterID in projectID.
	AllowsCluster(projectID, clusterID string) bool

	// ProjectIDs returns the explicit list of authorized project IDs, or nil
	// when the grant is bounded only by cluster IDs or is cluster-admin scoped.
	ProjectIDs() []string

	// ClusterIDs returns the explicit list of authorized cluster IDs, or nil
	// when all clusters in ProjectIDs are authorized.
	ClusterIDs() []string

	// IsUnbounded reports whether the caller holds a full-install read grant
	// (for example, an operator admin export token).
	IsUnbounded() bool
}

// CallerIdentity holds the pod and ServiceAccount identity attested by
// Kubernetes TokenReview (never taken from unverified request headers) plus
// the profile/tier resolved from the service's identity map.
type CallerIdentity struct {
	Username string
	PodName  string
	PodUID   string
	Profile  string
	Tier     string
}

// ScopeAuthorizer verifies a caller's Kubernetes ServiceAccount token (via
// TokenReview + identity-map lookup) and binds the accompanying
// X-Kube-Agents-Task-Credential a2a/taskcred JWT (pod name, pod UID, profile,
// tier, and AudienceFleetCache), returning the narrowed GrantScope for that
// request.
type ScopeAuthorizer interface {
	Authorize(ctx context.Context, saToken string, taskCredential string) (GrantScope, error)
}

// Store is the durable, grant-scoped persistence contract for the Fleet Cache
// (implemented by embedded SQLite in WAL mode on a StatefulSet PVC).
type Store interface {
	UpsertCluster(ctx context.Context, rec ClusterRecord) error
	DeleteCluster(ctx context.Context, projectID, clusterID string) error
	GetCluster(ctx context.Context, scope GrantScope, projectID, clusterID string) (*ClusterRecord, error)
	ListClusters(ctx context.Context, scope GrantScope, filter ClusterFilter) ([]ClusterRecord, error)

	UpsertWorkload(ctx context.Context, rec WorkloadMetadataRecord) error
	DeleteWorkload(ctx context.Context, projectID, clusterID, namespace string, kind ResourceKind, name string) error
	ListWorkloads(ctx context.Context, scope GrantScope, filter WorkloadFilter) ([]WorkloadMetadataRecord, error)

	GetCheckpoint(ctx context.Context, pipeline, scopeKey string) (*SyncCheckpoint, error)
	SaveCheckpoint(ctx context.Context, cp SyncCheckpoint) error

	Export(ctx context.Context, scope GrantScope) (*ExportBundle, error)
	DeleteData(ctx context.Context, req DeleteDataRequest) (int64, error)
	PruneBefore(ctx context.Context, cutoff time.Time) (int64, error)

	Close() error
}

// ClusterFeedAdapter abstracts the Stage-1 cluster metadata bootstrap and
// incremental change stream. Cloud Asset Inventory (CAI) is the primary GCP
// adapter; stock Kubernetes clusters degrade gracefully via the k8s adapter.
type ClusterFeedAdapter interface {
	// Name returns the stable adapter identifier (for example, "cai" or "k8s").
	Name() string

	// Bootstrap performs an initial point-in-time snapshot of clusters in
	// projectIDs and returns the starting SyncCheckpoint for incremental Watch.
	Bootstrap(ctx context.Context, projectIDs []string) ([]ClusterRecord, SyncCheckpoint, error)

	// Watch streams incremental cluster mutations into events starting from
	// checkpoint until ctx is cancelled or a fatal error occurs.
	Watch(ctx context.Context, checkpoint SyncCheckpoint, events chan<- ChangeEvent) error
}

// WorkloadFetcher retrieves R5a-allowlisted workload metadata for a single
// cluster during Stage-2/Stage-3 background fills using delta/resourceVersion
// cursors.
type WorkloadFetcher interface {
	FetchWorkloads(ctx context.Context, cluster ClusterRecord, sinceCursor string) ([]WorkloadMetadataRecord, string, error)
}

// RateLimiter enforces per-cluster API budgets (<= 1 non-watch req/s over 5m,
// <= 5 concurrent requests per cluster) and HTTP 429 exponential backoff.
type RateLimiter interface {
	// Wait blocks until a request slot for clusterID is available or ctx ends.
	Wait(ctx context.Context, clusterID string) error

	// RecordThrottle records an HTTP 429 / throttling response from clusterID
	// and applies backoff for at least retryAfter.
	RecordThrottle(ctx context.Context, clusterID string, retryAfter time.Duration)

	// Release frees a concurrency slot previously acquired by Wait.
	Release(clusterID string)
}

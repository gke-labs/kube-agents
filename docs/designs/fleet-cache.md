# Fleet Cache Architecture Decision Record

- **Status:** Accepted (Wave 1 frozen contract)
- **Authors:** Platform Agent / Scale Team
- **Related:** [Credential Broker Exec Tier](credential-broker-exec-tier.md) §6, `pkg/fleetcache/types/`, `api/fleetcache/v1/openapi.yaml`

## Context

`kube-agents` currently answers fleet-wide questions (for example, "which clusters are behind on 1.33?") by querying every cluster live through the credential broker. At 16 clusters a sweep takes ~30 minutes; at 1,000–2,500 clusters live sweeps overrun hourly schedules and force 8–70 broker exec pods, breaching host resource (**R7**) and monthly infrastructure cost (**R9**, <= $500/month at 2,500 clusters) budgets.

The **Fleet Cache** (`cmd/fleet-cache`) stores slow-changing, R5a-allowlisted cluster and workload metadata so fleet sweeps read from the cache first with zero live reads on a warm cache, falling back to bounded `background`-class broker reads only for stale or missing entries.

This document freezes the architectural decisions, Go package contracts (`pkg/fleetcache/types/`), and HTTP/JSON wire contract (`api/fleetcache/v1/openapi.yaml`) so downstream Wave 2 modules can build independently in parallel.

---

## Decision 1: Cluster Change Feed — Cloud Asset Inventory (CAI) Behind `ClusterFeedAdapter`

**Decision:** Use **Cloud Asset Inventory (CAI)** for initial point-in-time bootstrap (`ListAssets`/`ExportAssets`) plus an incremental Pub/Sub change feed, isolated behind the `ClusterFeedAdapter` interface (`pkg/fleetcache/types/interfaces.go`). Stock Kubernetes installations disable the GCP adapter and degrade gracefully via a `k8s` fallback adapter.

**Justification over Admin Activity Audit Logs:**

1. **Point-in-time cold-start bootstrap (R6 <= 30m SLA):** CAI `ListAssets`/`ExportAssets` produces a complete point-in-time snapshot of every cluster and node pool across all resolved scope projects without touching the credential broker or running per-cluster live `describe` calls. Admin Activity audit logs record mutations only and cannot populate a cold cache without thousands of live API reads.
2. **Full post-mutation state:** CAI emits the complete post-mutation `container.googleapis.com/Cluster` resource (including node pools, Kubernetes versions, locations, non-secret endpoint, and CA certificate hash for broker kubeconfig synthesis), whereas audit logs carry narrower request/response diffs.
3. **Least-privilege IAM (R4):** CAI requires read-only `roles/cloudasset.viewer` (`cloudasset.assets.listResource` / `cloudasset.assets.exportResource`) plus Pub/Sub subscriber access, declared pre-install per R4.
4. **Cost at 2,500 clusters:** CAI snapshots and incremental feed delivery cost **< $5/month** at 2,500 clusters, comfortably inside the R9 budget.
5. **Stock Kubernetes portability:** Isolating CAI behind `ClusterFeedAdapter` lets non-GCP installs run the `k8s` fallback adapter with bounded, rate-limited Kubernetes API fills (<= 1 non-watch req/s over 5 minutes, <= 5 concurrent per cluster, HTTP 429 exponential backoff).

---

## Decision 2: Service Topology — Standalone Authority-Bearing Go Service (`cmd/fleet-cache`)

**Decision:** Deploy the Fleet Cache as a standalone, deterministic, single-replica Go reconciler and HTTP API service (`cmd/fleet-cache`, Kubernetes `StatefulSet` `<agent>-fleet-cache`) with **zero LLM/model calls**.

**Security and authority boundary (Hard Rule 1):**

- The cache holds metadata for the entire install's resolved scope (`<name>-resolved-scope` ConfigMap), making it an **authority-bearing component**.
- Every read endpoint (`GET /v1/clusters`, `GET /v1/workloads`, `GET /v1/sweep`) enforces grant scoping in the cache's own read path via `ScopeAuthorizer`, following the same two-credential binding pattern as `kube-proxy/taskgate`: the caller's Kubernetes ServiceAccount token (`Authorization: Bearer`) is verified via `TokenReview` to attest username, pod name, and pod UID (plus identity-map lookup for profile/tier), and the accompanying `X-Kube-Agents-Task-Credential` `a2a/taskcred` JWT (using a new `AudienceFleetCache` audience to be added to `a2a/taskcred/taskcred.go` in Wave 2) is bound to that attested identity.
- Verified grants (`GrantScope`) are compiled directly into SQL `WHERE` predicates inside `Store`. Caller-side post-filtering is explicitly prohibited.
- Keeping `cmd/fleet-cache` separate from the credential broker isolates whole-fleet authority, keeps the stateful broker pod free of a 55 GB persistent store, and avoids `ReadWriteOnce` PVC rolling-update deadlocks on multi-replica broker rollouts.

---

## Decision 3: Storage Engine & R9 Cost Budget — Embedded SQLite WAL on StatefulSet PVC

**Decision:** Use **embedded SQLite in WAL mode** backed by a `StatefulSet` `PersistentVolumeClaim` (`ReadWriteOnce`, `PD-balanced` or `PD-SSD` in the customer's host project and selected region, encrypted at rest with optional CMEK).

**Sizing and R9 Cost Budget (<= $500/month at 2,500 clusters):**

| Component                                                           | Estimate @ 2,500 Clusters / 250,000 Workloads | Monthly Cost (List)    |
| :------------------------------------------------------------------ | :-------------------------------------------- | :--------------------- |
| Active state                                                        | ~5 GB                                         | —                      |
| 90-day change history                                               | ~50 GB (customer-configurable retention)      | —                      |
| Persistent Disk PVC (PD-balanced/PD-SSD, 64–100 GiB, optional CMEK) | Single `StatefulSet` PVC                      | **~$10–$20/month**     |
| CAI bootstrap + Pub/Sub feed                                        | 2,500 clusters                                | **< $5/month**         |
| Total `kube-agents` infra (cache included)                          | 2,500 clusters                                | **<= $500/month (R9)** |

- A dedicated managed database (Cloud SQL / Spanner) would push total 2,500-cluster cost to $390–$560/month (risking an R9 breach) and break stock-Kubernetes portability.
- WAL mode enables concurrent readers alongside a single batched writer; graceful `SIGTERM` handling runs `PRAGMA wal_checkpoint(TRUNCATE)` so pod restarts, upgrades, and reinstalls preserve data and resume from durable `SyncCheckpoint` rows without full rediscovery.
- All queries use covering indexes (no unindexed full-table scans); write throttling (HTTP `429`) engages at 80% PVC capacity (R8) before kubelet eviction.
- Data lifecycle: retention defaults to **90 days** (customer-configurable) with on-demand export (`POST /v1/admin/export`) and deletion (`DELETE /v1/admin/data`).

---

## Decision 4: Staleness Abort Share & Bounded Live Fallback

**Decision:** Configure a sweep staleness circuit breaker with:

- `stale_abort_ratio`: default **`0.20`** (20% of the caller's authorized in-scope clusters stale or missing).
- `max_live_fallback`: default **`25`** clusters per sweep.

**Behavior:**

1. Every cached record is returned with `FreshnessInfo` (`observed_at`, `age_seconds`, `stale`, `freshness_ttl_seconds`).
2. `total_in_scope`, `stale_count`, `missing_count`, and `stale_ratio` (`(stale_count + missing_count) / total_in_scope`) are computed **strictly over the caller's authorized `GrantScope`** so unauthorized clusters never influence the ratio or leak existence.
3. When `stale_ratio > stale_abort_ratio`, `GET /v1/sweep` aborts with **HTTP `503 Service Unavailable`** and a `CacheStaleError` payload (`code: "cache_stale"`). Collectors report `"cache stale"` and trigger **zero** fleet-wide live fallback.
4. When `stale_ratio <= stale_abort_ratio`, callers may perform bounded `background`-class live reads through the credential broker exec tier for at most `max_live_fallback` stale/missing clusters.
5. Both `stale_abort_ratio` and `max_live_fallback` are operator-configurable (R11).

---

## Decision 5: `N <-> N+1` Compatibility Policy

**Decision:** Enforce **additive-only (expand-and-contract) schema migrations** versioned in a `schema_migrations` table, paired with tolerant JSON decoding on all HTTP/JSON contracts.

- **SQLite schema:** New releases only add nullable or defaulted columns, new tables, and new indexes. Destructive column drops or renames are forbidden within a single release cycle. All queries use explicit `SELECT` column lists (never `SELECT *`).
- **HTTP/JSON wire format:** Readers (`N` and `N+1`) ignore unknown JSON fields (`json.Unmarshal` default behavior) and treat newly added optional fields as zero-valued when absent.
- **Operational guarantees:** Daily releases ship safely `N -> N+1`, rollbacks `N+1 -> N` read the persisted `N+1` PVC with zero manual downgrade, and skipped releases (`N -> N+k`) apply idempotent forward migrations in order without rediscovery.

---

## Decision 6: R5a Allowlist Specification & R6 Staged Discovery Schedule

### R5a Write-Time Allowlist (Hard Rule 2)

Enforced strictly at ingress via `IngressFilter` and `ValidateCacheableKind` (`pkg/fleetcache/types/types.go`) before any write reaches `Store`:

- **Allowed resource kinds (`AllowedResourceKinds`):** `Cluster`, `NodePool`, `Namespace`, `Deployment`, `StatefulSet`, `DaemonSet`.
- **Forbidden resource kinds (`ForbiddenResourceKinds`):** `Pod`, `Event`, `Log`, `Secret`, `ConfigMap` (always rejected with `ErrForbiddenResourceKind`, plus any unknown kind rejected with `ErrUnknownResourceKind`).
- **Labels and annotations:** All _keys_ are persisted (`label_keys`, `annotation_keys`). _Values_ are persisted (`allowed_labels`, `allowed_annotations`) **only** for admin-approved keys. The default value allowlist is **empty** (strictest least-data posture), with a documented starter preset (`team`, `app`). Removing a key from the allowlist scrubs previously stored values.
- **Strictly excluded data:** Secret values, ConfigMap contents, environment variable values, logs, request payloads, and live-only state (`describe`, Pod status, events). Writes and remediations always perform live precondition reads and never rely on cached data.

### R6 Staged Discovery Schedule (Zero Model Calls)

| Stage       | Constant                     | Target SLA    | Populated Data                                                                             | Fill Source & Budget                                                                                                                           |
| :---------- | :--------------------------- | :------------ | :----------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------- |
| **Stage 1** | `DiscoveryStageShape` (`1`)  | **<= 30 min** | Every cluster, node pool, K8s version, location, endpoint/CA hash, workload count          | Scope ConfigMap seed + `ClusterFeedAdapter` (CAI snapshot / Pub/Sub; zero broker calls)                                                        |
| **Stage 2** | `DiscoveryStageHealth` (`2`) | **<= 4 hr**   | Namespace inventory, workload counts, ready/desired replica health summary                 | Checkpointed background fill via `WorkloadFetcher`                                                                                             |
| **Stage 3** | `DiscoveryStageDetail` (`3`) | **<= 24 hr**  | Full R5a-allowlisted workload metadata (images, label/annotation keys, allowlisted values) | Delta (`resourceVersion`) background fill via `WorkloadFetcher` + `RateLimiter` (<= 1 req/s 5m avg, <= 5 concurrent/cluster, HTTP 429 backoff) |

Questions work from Stage 1 onward, with `CoverageInfo` (`stage`, `gaps`) explicitly stating any incomplete stages.

---

## Frozen Contracts for Wave 2 Modules

- **Go domain types, R5a guard & interfaces:** `pkg/fleetcache/types/types.go`, `pkg/fleetcache/types/interfaces.go`
  - Domain records: `ClusterRecord`, `NodePoolRecord`, `WorkloadMetadataRecord`, `SyncCheckpoint`, `ChangeEvent`
  - Freshness & sweep: `FreshnessInfo`, `CoverageInfo`, `SweepItem`, `SweepResponse`, `CacheStaleError`
  - Resource guard: `AllowedResourceKinds`, `ForbiddenResourceKinds`, `ValidateCacheableKind`
  - Interfaces: `IngressFilter`, `ScopeAuthorizer`, `GrantScope`, `Store`, `ClusterFeedAdapter`, `WorkloadFetcher`, `RateLimiter`
- **HTTP/JSON OpenAPI specification:** `api/fleetcache/v1/openapi.yaml`
  - Read endpoints: `GET /v1/clusters`, `GET /v1/workloads`, `GET /v1/sweep`
  - Admin endpoints: `POST /v1/admin/export`, `DELETE /v1/admin/data`
  - Operational endpoints: `GET /healthz`, `GET /readyz`, `GET /metrics`

---
name: gke-cost-optimization
description: >-
  Optimizes GKE costs, rightsizes workloads, and configures Spot VMs, CUDs, cost
  allocation, and resource quotas. Use when optimizing GKE cluster or workload
  costs, configuring GKE cost allocation or quotas, rightsizing CPU/memory
  requests, or selecting Spot VMs and machine types. Don't use for general
  compute class provisioning or GPU Selection (use gke-compute-classes instead).
metadata:
  category: CloudObservabilityAndMonitoring
---

# GKE Cost Optimization

This reference covers strategies and workflows for reducing Google Kubernetes
Engine (GKE) costs while maintaining a secure and reliable posture.

> **MCP Tools:** `get_k8s_resource`, `describe_k8s_resource`, `get_cluster`
>
> A change goes out as a pull request to the GitOps repository, never as a write from here: Kubernetes objects as YAML through `gke-manifest-generation`, cluster settings and other Google Cloud resources as Config Connector YAML through `gcp-config-connector`, opened with `submit-suggestion`. Each profile's config offers only the `gke` MCP server's read tools, and the broker refuses `kubectl` and `gcloud` writes.

## Golden Path Cost Features

The golden path already includes cost-optimizing settings:

| Setting                  | Value                  | Impact                  |
| ------------------------ | ---------------------- | ----------------------- |
| `autoscalingProfile`     | `OPTIMIZE_UTILIZATION` | Aggressive node         |
:                          :                        : scale-down reduces idle :
:                          :                        : compute                 :
| `verticalPodAutoscaling` | `enabled`              | VPA recommendations     |
:                          :                        : prevent                 :
:                          :                        : over-provisioning       :
| Autopilot pricing        | Pay per pod request    | No charge for unused    |
:                          :                        : node capacity           :
| Node Auto Provisioning   | enabled                | Right-sized node pools  |
:                          :                        : created automatically   :

## Workflows & Optimization Strategies

### 1. Prerequisite: Cost Allocation & Monitoring

To enable GKE cost allocation (`--enable-cost-allocation`) for billing tracking
across namespaces and labels, inspect live cluster utilization (`kubectl top`),
or run historical cost breakdown queries in BigQuery (`bq`), use the
**`gke-cost-analysis`** skill. Once tracking is active and waste is diagnosed,
apply the optimization workflows below.

### 2. Configure Resource Quotas

Resource quotas restrict total resource consumption across tenants in
multi-tenant clusters, preventing runaway costs. The quota is proposed as a pull request
through `submit-suggestion`:

```yaml
apiVersion: v1
kind: ResourceQuota
metadata:
  name: compute-quota
  namespace: {namespace}
spec:
  hard:
    requests.cpu: "4"
    requests.memory: 16Gi
    limits.cpu: "8"
    limits.memory: 32Gi
```

### 3. Pod Rightsizing (VPA & MPA)

Adjust pod resource requests to match actual utilization. Over-provisioned
requests are one of the largest sources of waste.

-   **Use VPA in Recommendation Mode**: propose the VPA as a pull request through
    `submit-suggestion`, wait 24+ hours for data collection, then read its recommendations.

```yaml
apiVersion: autoscaling.k8s.io/v1
kind: VerticalPodAutoscaler
metadata:
  name: {deployment_name}-vpa
spec:
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: {deployment_name}
  updatePolicy:
    updateMode: "Off"
```

```bash
kubectl get vpa {deployment_name}-vpa -o jsonpath='{.status.recommendation}'
```

-   **Optimization Rules:**

Condition                     | Action                             | Savings
----------------------------- | ---------------------------------- | -------
CPU request >5x P95 actual    | Reduce to `P95 * 1.2`              | High
Memory request >3x P95 actual | Reduce to `P95 * 1.2`              | High
CPU request >2x P95 actual    | Reduce to `P95 * 1.2`              | Medium
No resource requests set      | Add requests (enables bin-packing) | Medium

-   **Use MPA**: Reconcile HPA and VPA recommendations when scaling both
    horizontally and vertically to avoid conflicting scale events.
-   **Review Cost Recommendations**: Check Google Cloud Console (`Cost
    Management` > `GKE Cost Optimization`) for built-in rightsizing suggestions.

### 4. Spot VMs via ComputeClasses & NodeSelector

Use Spot VMs for fault-tolerant workloads to achieve 60-90% cost reduction.

#### 4.1 ComputeClass Configuration

```yaml
apiVersion: cloud.google.com/v1
kind: ComputeClass
metadata:
  name: spot-with-fallback
spec:
  activeMigration:
    optimizeRulePriority: true
  priorities:
  - machineFamily: n4
    spot: true
  - machineFamily: n4
    spot: false
```

#### 4.2 Direct Workload Spot Selection (`nodeSelector`)

For stateless or batch workloads in GKE Autopilot, target Spot capacity directly
using `nodeSelector`:

> [!WARNING] **Preemption Warning**: Spot VMs are interruptible and can be
> preempted at any time with a 30-second notice. Workloads must be
> fault-tolerant and run with at least 2 replicas for high availability. Always
> explicitly warn users about this preemption risk when recommending Spot VMs.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stateless-spot-app
spec:
  replicas: 2
  template:
    spec:
      nodeSelector:
        cloud.google.com/gke-provisioning: Spot
      terminationGracePeriodSeconds: 25  # Must be < 30s for Spot preemption handling
      containers:
      - name: app
        image: {image_name}
        lifecycle:
          preStop:
            exec:
              command: ["/bin/sh", "-c", "sleep 5"]
```

**Spot-Suitable Workloads:**

Workload                          | Spot-Suitable?
--------------------------------- | ---------------
Batch / data processing           | Yes
Dev / test environments           | Yes
Stateless web/API (replicas >= 2) | Yes (with PDBs)
Jobs with checkpointing           | Yes
Stateful workloads (databases)    | No
Single-replica critical services  | No

### 5. Machine Type Selection

When choosing node shapes or configuring ComputeClasses:

| Family        | Use Case                                     | Relative Cost |
| ------------- | -------------------------------------------- | ------------- |
| e2            | General purpose, burstable                   | Lowest        |
| t2a / t2d     | Scale-out (Arm/AMD), price-performance       | Low           |
:               : optimized                                    :               :
| n4a           | Axion Arm-based, general-purpose             | Low           |
:               : price-performance                            :               :
| n4 / n4d      | General purpose (Intel/AMD), flexible shapes | Low-Medium    |
| c4a           | Compute-optimized (Arm), high efficiency     | Medium-High   |
| c3 / c4       | Compute-optimized (Intel)                    | Medium-High   |
| c3d / c4d     | Compute-optimized (AMD), high throughput     | Medium-High   |
| ek-standard   | Autopilot enhanced (golden path)             | Medium        |
| m3 / x4       | Memory-optimized, SAP HANA, large databases  | High          |
| g2 (L4 GPU)   | AI inference                                 | High          |
| a3 (H100 GPU) | AI training                                  | Highest       |
| a4 / a4x      | Ultra-scale AI (Blackwell GPUs)              | Highest       |

### 6. Committed Use Discounts (CUDs)

For steady-state workloads with predictable baseline usage, purchase 1-year or
3-year CUDs:

-   1-year: ~20-30% discount
-   3-year: ~50-55% discount
-   Applied automatically to matching usage across the region.
-   Purchase via Google Cloud Console > Billing > Committed use discounts.

### 7. Cluster Management & Multi-Tenancy

-   **Stop/start dev clusters**: Idle dev clusters cost money even with no
    workloads due to control plane fees.
-   **Right-size node pools (Standard)**: Use Cluster Autoscaler with
    appropriate min/max limits.
-   **Multi-tenant consolidation**: Share a single cluster across multiple
    engineering teams instead of maintaining per-team clusters, using Namespaces
    and ResourceQuotas to isolate workloads.

## Cost & Utilization Monitoring

To inspect live node/pod utilization (`kubectl top nodes/pods`), view cluster
cost budgets (`gcloud billing budgets list`), or query detailed billing reports
in BigQuery (`bq query`), refer to the **`gke-cost-analysis`** skill.

## Dev/Test Cost Savings

For non-production environments, the following golden path deviations provide
cost efficiency without impacting production safety:

| Setting                 | Production (Golden | Dev/Test                      |
:                         : Path)              :                               :
| ----------------------- | ------------------ | ----------------------------- |
| Cluster mode            | Autopilot          | Autopilot (cheaper with fewer |
:                         :                    : pods)                         :
| Release channel         | Regular            | Rapid (get fixes faster)      |
| Private nodes           | Required           | Optional (simpler access)     |
| Monitoring components   | Full suite         | `SYSTEM_COMPONENTS` only      |
| Secret Manager rotation | 120s               | Disabled                      |
| Maintenance windows     | Configured         | Not needed                    |

## Best Practices Summary

1.  **Enable Cost Allocation**: Always enable GKE cost allocation
    (`--enable-cost-allocation`) to gain billing transparency across namespaces
    and labels.
2.  **Enforce Resource Quotas**: Restrict namespace CPU/memory limits in
    multi-tenant environments to prevent runaway costs or noisy neighbors.
3.  **Rightsize Continuously**: Run VPA in recommendation mode (`updateMode:
    Off`) and adjust requests to match `P95 * 1.2`.
4.  **Leverage Spot VMs**: Use Spot VMs with `nodeSelector` or `ComputeClass`
    for stateless, fault-tolerant workloads to save 60-90%.
5.  **Optimize Autoscaling Profile**: Use `OPTIMIZE_UTILIZATION` for aggressive
    node scale-down on idle compute.
6.  **Consolidate & Clean Up**: Stop idle development clusters and consolidate
    multi-team workloads into shared multi-tenant clusters.

<!-- kube-agents: local addition -->

## On a kube-agents install

- **No ungrounded dollar figures; use `cloud_billing_pricing.py` for comparative SKU list pricing.**
  The sandbox has no `bq` CLI, so do not run `bq` commands or write SQL to run yourself; billed
  spend has the item below. Where that item does not apply, see the `gke-cost-analysis` skill for
  BigQuery SQL queries the user can run against their billing export. For fleet-wide waste audits (`fleet_wide_cost_analysis_sop.md`) and general
  fleet waste sweeps (`fleet_waste.py`), report strictly in resource units (vCPU, GiB, nodes,
  disks) with no dollar or percentage figures. For interactive requests that explicitly compare VM
  machine families (`n1`, `e2`, `n2`, `n2d`, `n4`, `c3`, `c4`), GKE Standard vs. Enterprise
  management tiers, or a buffered GKE Standard node pool vs. GKE Autopilot pod-request billing:
  when the user has not provided BigQuery billing export data, run
  `python3 /opt/data/scripts/cloud_billing_pricing.py` (for example,
  `python3 /opt/data/scripts/cloud_billing_pricing.py --region <region> --machine-types <types> --nodes <n> --standard-machine <type> --pod-vcpu <vcpu> --pod-memory-gib <gib>`,
  adding `--skus-json <path>` when a SKU fixture file is provided) and report the helper's regional
  Cloud Billing Catalog SKU list-price hourly (`$/hr`), monthly (`$/mo` at 730 hours/month), dollar
  delta, and percentage delta figures, explicitly labeled as public list prices (noting that
  actual discounted spend and CUDs are in the BigQuery billing export, not in these figures).
  Never invent prices from memory.
- **Billed spend: ask `billing_export_queries.py` first.** Run
  `python3 /opt/data/scripts/billing_export_queries.py status`. When it exits 0, this install has
  billing queries configured: answer a question about billed spend with its named queries. `list`
  shows them and the values each takes, and `run <query> --param name=value` prints the rows (for
  example `run cost_by --param from=2026-11-01 --param to=2026-11-30 --param group=service`).
  Report those figures as billed spend (cost, credits and net, in the currency the rows carry),
  name the usage-date range or the invoice month, and say that a figure for the current month is
  partial. Keep billed figures apart from list prices: label each, and never add or compare the
  two as one kind of number. On any other answer (exit 3, a refusal or an error), or when no query
  answers the question, billed spend is out of reach here: say so and follow the item above.
- **Billing export data stays in the chat that asked.** Never put a figure, project name, label
  or resource name read through `billing_export_queries.py` into an issue, a pull request, a
  proposal or a file. Answer in the conversation that asked.
- **A cluster running kube-agents is not empty.** "Stop idle dev clusters" above applies only to a
  cluster with no workload. System pods (`kube-system`, `gke-*`, `gmp-*`) are not workload. The
  kube-agents operator, the agents and their sidecars are workload. Never recommend stopping or
  deleting a cluster without naming the workloads you counted on it.
- **Stay inside the install's scope.** Read `fleet_scope()` first, and leave out every cluster it
  lists in `excluded_clusters` (#3081).
- **GKE Autopilot Headroom Invariant.** `kube-system/gke-system-balloon-pod` pods and GKE system
  reservation pods in `kube-system` or `gke-managed-*` hold low-priority spare scheduling headroom
  that GKE preempts automatically when user workloads need capacity. Never report them as idle waste
  or rightsizing candidates, never run per-pod `kubectl` queries or documentation/web searches on
  `balloon` pods, and scope workload optimization reads to non-system user namespaces (#3141).

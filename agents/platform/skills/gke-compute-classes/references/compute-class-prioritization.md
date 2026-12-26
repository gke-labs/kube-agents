# ComputeClass: Prioritization, Logic & Fallbacks

## Traversal & Tie-Breaking

-   **Sequential:** Evaluated top-to-bottom. Unobtainable shapes enter a **5-minute cooldown**. Keep priority lists compact (aim for ≤6–8 rungs).
-   **Tie-break (No Score):** Top entry wins. If multiple shapes match one rule, lowest unit cost wins.
-   **Tie-break (`priorityScore`):** Int 1–1000 (Higher = Preferred). If one rule has a score, **all** must. Max **3 rules per score**. Tied rules evaluated together; lowest cost wins. (GKE 1.35.2+).
-   **Equal-Score Zonal Balancing (Round-Robin)**: Since GKE reservations are zonal, to achieve balanced scale-up across multiple zones (e.g., `us-central1-a`, `b`, and `c`), you can define separate priority rules for each zone and assign them the **exact same `priorityScore`**. GKE will evaluate these tied zonal rules together, performing a round-robin selection to achieve roughly equal zonal distribution of nodes. Note that this requires using specific reservation names per zone.

## Cooldown & Fallback Mechanics in Practice

-   **5-Minute Fixed Cooldown**: When a scale-up fails due to stockout (`scale.up.error.out.of.resources` / `ZONE_RESOURCE_POOL_EXHAUSTED`), Cluster Autoscaler applies a 5-minute cooldown to that priority rule. Unlike standard node pool MIG backoffs, this cooldown is fixed (not exponential).
-   **Cooldown Prolongation Across Rungs**: When sequential stockouts occur down the priority ladder, each failure resets the 5-minute cooldown timer for all previously failing rungs in that ComputeClass. This pushes Cluster Autoscaler forward toward the first obtainable priority rather than immediately restarting from the top after individual MIG backoffs expire.
-   **Fallback Floor Safety Guarantee**: The final priority rule in `priorities[]` (and implicit `ScaleUpAnyway` rule) is **never backed off** by the ComputeClass cooldown, so the last rule always stays eligible for scale-up. This is about the cooldown only: it does not mean capacity for that rule is available.
-   **Zonal vs Regional Cooldown Scope**:
    -   *Legacy GKE Behavior (< 1.36.3-gke.1244000)*: In GKE versions prior to `1.36.3-gke.1244000`, a single-zone stockout on a declarative rule triggers a **regional** ~5-minute cooldown across all zones for that priority tier.
    -   *Modern GKE Behavior (≥ 1.36.3-gke.1244000)*: Starting in GKE `1.36.3-gke.1244000+`, stockout cooldowns are strictly **zonal** (failing zone enters cooldown, while healthy zones continue provisioning the preferred tier). Quota errors (`QUOTA_EXCEEDED`) remain regional across all zones.
-   **Zonal Cooldown Cascades & Mitigations**:
    -   *Root Cause*: Unconstrained pods with `locationPolicy: BALANCED` do not trigger cascades on their own (the autoscaler skews provisioning to healthy zones). Cascades to the bottom tier occur when **zonally constrained workloads** (pods bound to a zonal PersistentVolume or rigid zonal `nodeSelector`/affinity) demand capacity in a stocked-out zone, forcing evaluation of subsequent fallback rungs.
    -   *Mitigation 1 (Intermediate Rungs)*: Insert intermediate machine family rungs (e.g. `c4` -> `c3` -> `n4` -> `n2d`) instead of a steep drop from scarce hardware directly to baseline `e2`/`n2d`.
    -   *Mitigation 2 (Stateful Workload Isolation)*: Isolate stateful and zonally constrained workloads into a dedicated ComputeClass separate from the stateless fleet.
    -   *Mitigation 3 (`dynamic-rwo` StorageClass)*: Back stateful workloads with `dynamic-rwo` (`type: dynamic`, `use-allowed-disk-topology: "true"`), enabling disk-topology-aware scaling.
-   **Manual `nodepools` Priority Traps**:
    -   Rules referencing existing manual node pools via `priorities[].nodepools` do **not** use ComputeClass cooldown prolongation; they rely solely on standard 5-minute GCE MIG backoffs.
    -   With sprawling manual pool lists (e.g. 10+ pools across multiple zones), early MIG backoffs expire before lower tiers are evaluated, causing Cluster Autoscaler to bounce back to the top of the priority list and loop indefinitely without reaching lower tiers.
    -   *Best Practice*: Prefer declarative `machineFamily` rules with `nodePoolAutoCreation.enabled: true`. If manual pools must be used, cap total manual pools at **6–8 node pools**.
-   **`flexStart` Ordering Rule**:
    -   DWS Flex Start priorities use queued capacity provisioning, which takes 3–15+ minutes to return a stockout signal.
    -   If placed high or middle in `priorities[]`, higher-tier backoffs expire during the queue wait, resetting Cluster Autoscaler to the top of the ladder.
    -   *Best Practice*: Place `flexStart: true` below every reservation and On-Demand rung, so it is the last non-preemptible tier (`Res -> OD -> DWS -> Spot`, as the CRITICAL AI/ML RULE and the Inference pattern below give); Spot may follow it. Keep the rungs above it few, and do not put it above On-Demand unless the queue wait is acceptable, as in the Prod Training pattern.
-   **`min-nodes` Interaction with Scheduler**:
    -   `kube-scheduler` places incoming pods on existing idle capacity (held warm by `min-nodes`) *before* Cluster Autoscaler evaluates ComputeClass priorities.
    -   If lower-priority manual pools have idle capacity due to high `min-nodes`, pods immediately schedule onto those lower-priority nodes, bypassing preferred ComputeClass tiers entirely.
    -   *Best Practice*: Set `min-nodes` to 0 on manual pools and use `CapacityBuffer` (or upcoming `spec.minimumCapacity.targetNodeCount`) for warm headroom.
-   **GKE 1.36+ Synchronous Obtainability**:
    -   Starting in GKE 1.36, Cluster Autoscaler queries an internal capacity obtainability service synchronously in memory before issuing VM creation calls.
    -   It skips currently exhausted machine families in memory without generating GCE API errors or tripping 5-minute cooldowns.
-   **Coarse Heuristics of `advice.capacity`**:
    -   The `gcloud beta compute advice capacity` CLI returns discrete Spot/Flex probability buckets (`0.1`, `0.5`, `0.9`). Google does not expose public real-time on-demand obtainability APIs.
    -   Declare preferred ordering in ComputeClasses; Cluster Autoscaler arbitrates obtainability at runtime.

## Fallback Patterns

Pattern        | Priority Order           | Rationale                                                                                   | Asset
-------------- | ------------------------ | ------------------------------------------------------------------------------------------- | -----
Inference      | Res -> OD -> DWS -> Spot | Accelerator node startup is slow. Avoid Spot preemption risk for latency-sensitive serving. | `genai-inference-g4-compute-class.yaml`
Prod Training  | Res -> DWS -> OD -> Spot | DWS wait acceptable. Spot preemption disruptive. Put DWS before Spot; here DWS deliberately sits above OD, the exception to the Flex-last rule. | `tpu-v5e-training-compute-class.yaml`
Dev Training   | Spot -> OD               | Spot for cost; OD floor unblocks dev.                                                       |
Cost Batch     | Spot -> OD               | Use `priorityScore` to pick cheapest Spot family.                                           | `spot-cost-tiebreak-compute-class.yaml`
Latency Hybrid | Manual -> Auto-creation  | Skip auto-creation delay by hitting warm pools (limit manual pools to ≤6–8).                | `manual-pool-tiebreak-compute-class.yaml`

## Key Rules

-   **No repetition:** Doesn't improve obtainability.
-   **Vary dimensions:** Zone, Family, Capacity (Spot/OD), **machine size (cores)**.
-   **Size obtainability (large shapes are scarce):** Shapes **>32 vCPU** draw from thinner capacity pools and hit `out.of.resources` stockouts far more than ≤32-core shapes. A ComputeClass pinned to large machines **only** has no escape hatch → `Pending`. Add **smaller-core fallback priorities** *if the workload allows it*. **Gate on Pod requests:** node auto-creation sizes nodes to Pod *requests*, so a single pod requesting >32 vCPU **cannot** land on a smaller node — only horizontally-scalable workloads (many small pods that bin-pack) benefit. For a genuinely large single pod, vary **zone/family** instead, not cores.
-   **Always include a floor:** End with high-availability OD (e.g., N4/E2) to reduce the risk of `Pending`. The floor does not remove it: On-Demand can stock out too, and only a reservation holds capacity.
-   **Stateful Gen Isolation:** For PV workloads, do NOT mix hardware generations (e.g., all Gen 4 OR all Gen 2) in `priorities[]`. Mixing causes Hyperdisk vs PD attachment failures. **Exception (GKE 1.35.3-gke.1290000+):** with the built-in `dynamic-rwo` StorageClass (`type: dynamic` + `use-allowed-disk-topology: "true"`) the autoscaler scales up only disk-compatible nodes, so it skips the incompatible-generation priority instead of attach-failing — mixing generations is then safe.
-   **Mixed Architectures:** Mix ARM (`n4a`) and x86 (`n4`) in `priorities[]`. Autoscaler skips incompatible shapes based on Pod constraints. **Must use multi-platform image builds.**
-   **Spot Availability:** For CPU, if OD is out, Spot usually is too. For Accelerators, Spot often has capacity when OD doesn't.

## Cross-Family GPU Time-Sharing Fallback (`g4-standard-48` and larger -> `g2-standard-*` -> `n1-standard-*`)

-   **Matching `gpu.gpuSharing` Across Fallback Tiers (GKE `1.35.2-gke.1485000+`):** GKE applies the node labels `cloud.google.com/gke-gpu-sharing-strategy` (`time-sharing` or `mps`) and `cloud.google.com/gke-max-shared-clients-per-gpu` (`"<N>"`) only to nodes with GPU sharing configured. When a workload PodSpec selects those labels via `nodeSelector` or required `nodeAffinity`, **every GPU priority rule in the `ComputeClass` fallback chain** (`g4-standard-48` and larger with `nvidia-rtx-pro-6000` -> `g2-standard-*` with `nvidia-l4` -> `n1-standard-*` with `nvidia-tesla-t4`) must declare a matching `gpu.gpuSharing` block (`sharingStrategy` and `maxSharedClientsPerGPU`). G4 time-sharing and MPS require at least one whole GPU (`g4-standard-48` or larger; fractional-GPU `g4-standard-6`, `g4-standard-12`, and `g4-standard-24` shapes cannot use time-sharing or MPS).
-   **Dedicated GPU Fallback Trap & Per-Tier VRAM Sizing:** If a lower-priority rule (such as an `n1-standard-8` / `nvidia-tesla-t4` tier) omits `gpu.gpuSharing` or sets a different `maxSharedClientsPerGPU`, Cluster Autoscaler cannot match pods carrying the sharing `nodeSelector` to that tier (`scale.up.no.scale.up`), blocking fallback even when T4 capacity and quota are available. Because uniform `maxSharedClientsPerGPU: 4` across families divides unequal GPU memory (~24 GB per client on a 96 GB `nvidia-rtx-pro-6000`, ~6 GB on a 24 GB `nvidia-l4`, ~4 GB on a 16 GB `nvidia-tesla-t4`), size the workload's GPU memory footprint to the smallest fallback tier's per-client slice (or omit `cloud.google.com/gke-max-shared-clients-per-gpu` from the PodSpec if tiers use different per-family client counts; if falling back to dedicated GPUs is acceptable, omit both hard GPU-sharing node selectors and select only `cloud.google.com/compute-class: <NAME>`).

```yaml
# EXAMPLE TEMPLATE - DO NOT DEPLOY
apiVersion: cloud.google.com/v1
kind: ComputeClass
metadata:
  name: shared-gpu-inference
spec:
  # IMPORTANT: Align machineFamily with your existing CUDs/Reservations
  nodePoolAutoCreation:
    enabled: true
  priorityDefaults:
    location:
      # Prefer ANY for scarce GPU obtainability across zones (BALANCED is for readily available accelerators and only balances at scale-up)
      locationPolicy: ANY
      zones: ['us-central1-a', 'us-central1-b', 'us-central1-c']
  priorities:
  - machineType: g4-standard-48
    spot: false
    gpu:
      count: 1
      type: nvidia-rtx-pro-6000
      driverVersion: default
      gpuSharing:
        sharingStrategy: TIME_SHARING
        maxSharedClientsPerGPU: 4
  - machineType: g2-standard-8
    spot: false
    gpu:
      count: 1
      type: nvidia-l4
      driverVersion: default
      gpuSharing:
        sharingStrategy: TIME_SHARING
        maxSharedClientsPerGPU: 4
  - machineType: n1-standard-8
    spot: false
    gpu:
      count: 1
      type: nvidia-tesla-t4
      driverVersion: default
      gpuSharing:
        sharingStrategy: TIME_SHARING
        maxSharedClientsPerGPU: 4
  whenUnsatisfiable: DoNotScaleUp
```

## Zonal GPU Capacity Skew (`gpu-zonal-capacity-skew`)

-   **Definition & Formula:** Multi-zone GPU node pools frequently accumulate asymmetric zonal node distributions after single-zone stockouts. Compute `gpu-zonal-capacity-skew` across the configured zones (`locations`) of a multi-zone GPU pool (including configured zones with `0` active GPU nodes as `smallest_zone_gpu_nodes = 0`) as:
    `skew = (largest_zone_gpu_nodes - smallest_zone_gpu_nodes) / largest_zone_gpu_nodes`
-   **Severity Thresholds:**
    -   **Difference `< 2` GPU nodes** (`largest_zone_gpu_nodes - smallest_zone_gpu_nodes < 2`): **`none`** (no finding; e.g., 2 GPU nodes in zone C vs. 1 GPU node in zone B is a 1-node difference → `none`, even though the raw percentage is 50%).
    -   **`skew <= 25%`** (with `>= 2` GPU nodes difference): **`none`** (no finding).
    -   **`25% < skew <= 50%`** (with `>= 2` GPU nodes difference): **`minor`** (e.g., 20 GPU nodes in zone C vs. 14 GPU nodes in zone B = `(20 - 14) / 20 = 30%` → `minor`).
    -   **`skew > 50%`** (with `>= 2` GPU nodes difference): **`major`**.
-   **Declarative Recovery & `locationPolicy` Trade-Off vs. Custom Scripts:** Never use custom cron scripts that poll `gcloud` and manually cordon or drain GPU nodes to rebalance zones — manual drains evict active GPU inference pods and fight Cluster Autoscaler. None of `location.locationPolicy`, pod `topologySpreadConstraints`, or `CapacityBuffer` clears or rebalances an existing zonal node skew: Cluster Autoscaler only balances across zones during scale-up events and scales down regardless of relative zonal sizes, and GKE recommends `location.locationPolicy: ANY` for scarce resources such as accelerators to maximize capacity obtainability across zones (reserving `BALANCED` for readily available accelerator resources). Likewise, pod `topologySpreadConstraints` with `whenUnsatisfiable: ScheduleAnyway` keeps replicas scheduling into healthy zones during a zonal stockout instead of stalling `Pending` once `maxSkew` is reached under `DoNotSchedule`, but `ScheduleAnyway` does not rebalance existing pods/nodes or trigger autoscaler zonal balancing (`SKILL.md:205-208`). Instead, keep workloads scheduling through stockouts by combining a multi-family `ComputeClass` fallback chain (`g4-standard-48` and larger -> `g2-standard-*` -> `n1-standard-*`, preferring `location.locationPolicy: ANY` for scarce GPU obtainability), pod `topologySpreadConstraints` (`topologyKey: topology.kubernetes.io/zone`, `whenUnsatisfiable: ScheduleAnyway`), and zonal `CapacityBuffer` (`autoscaling.x-k8s.io`) reservations in the under-provisioned zone so capacity is acquired there when stock returns while existing skew decays only as older nodes naturally scale down or roll.




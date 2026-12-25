# ComputeClass: CRD Fields & Spec Reference

Full CRD: `kubectl describe crd computeclasses.cloud.google.com`.

## Minimal Shape

```yaml
apiVersion: cloud.google.com/v1
kind: ComputeClass
metadata: { name: my-class }
spec:
  nodePoolAutoCreation: { enabled: true }
  priorities:
  - machineFamily: n4
    minCores: 16
```

## Top-Level Spec Fields

| Field                          | Purpose              | Default / Note       |
| ------------------------------ | -------------------- | -------------------- |
| `description`                  | Arbitrary guidelines | Optional string      |
:                                : on when to use this  : (GKE 1.33+).         :
:                                : ComputeClass.        :                      :
| `nodePoolAutoCreation.enabled` | Enable node pool     | `false`              |
:                                : auto-creation for    :                      :
:                                : this ComputeClass.   :                      :
:                                : **Does NOT require   :                      :
:                                : cluster-level Node   :                      :
:                                : Auto Provisioning.** :                      :
| `nodePoolAutoCreation.shieldedInstanceConfig` | Shielded GKE Nodes   | Optional. Toggles    |
:                                               : settings for auto-   : `enableSecureBoot`   :
:                                               : created pools.       : and `enableIntegrity-:
:                                               :                      : Monitoring` (GKE     :
:                                               :                      : 1.36.3-gke.1244000+).:
| `nodePoolConfig`               | Defaults for node    | See below.           |
:                                : pool auto-creation   :                      :
:                                : pools (image, SA,    :                      :
:                                : labels, taints).     :                      :
| `priorityDefaults`             | Defaults applied to  | e.g. `zones`,        |
:                                : all `priorities[]`   : `sysctls`.           :
:                                : entries.             :                      :
| `priorities[]`                 | Ordered list of      | Tried top-to-bottom. |
:                                : provisioning         :                      :
:                                : attempts.            :                      :
| `autoscalingPolicy`            | Consolidation        | `1` min floor.       |
:                                : thresholds and       :                      :
:                                : delay.               :                      :
| `activeMigration`              | Drift logic to       | Honors PDBs.         |
:                                : higher priorities.   :                      :
| `whenUnsatisfiable`            | Fallback behavior    | `DoNotScaleUp`       |
:                                : when priorities      : (Default).           :
:                                : exhaust.             :                      :

## `nodePoolConfig` (node pool auto-creation Only)

Applied to pools created by the autoscaler.

-   `imageType`: `cos_containerd`, `ubuntu_containerd` (must be **lowercase**).
-   `nodeLabels`: Key-value pairs.
-   `taints`: List of `{ key, value, effect }`. Valid for an intentional
    dedication taint; keys **cannot contain `kubernetes.io`** (GKE Warden
    rejects it). **DO NOT re-add `cloud.google.com/compute-class` on
    auto-created pools — GKE applies and auto-tolerates it. (Manual pools, by
    contrast, REQUIRE it as label + taint to bind.)**
-   `serviceAccount`: Identity for nodes (use custom SA with least privilege,
    not default).

## `priorities[]` Fields

-   `machineFamily` / `machineType`: Intent vs. strict. Prefer family.
-   `minCores`, `minMemoryGb`: Lower bounds for intent-based matching.
-   `spot`: `true` for Spot, `false` for On-Demand.
-   `location.zones`: List of zones to attempt. **Cannot combine with
    `reservations.affinity: Specific`** (error: *location config with specific
    reservations enabled*) — with Specific reservations, zones come from
    `reservations.specific[].zones` and you keep only a policy-only
    `location.locationPolicy`.
-   `location.locationPolicy`: `ANY` (default; packs for utilization, tends to
    fill one zone) or `BALANCED` (best-effort even **node** spread across zones
    at scale-up — *infrastructure* layer; still scales up if a zone is short).
    Balances nodes, **not** pods — for even *pod* distribution add pod
    `topologySpreadConstraints`/`DoNotSchedule` (*workload* layer).
-   `reservations`: `affinity: Specific`, `AnyBestEffort` or `None`; `AnyThenFail` from GKE 1.36.0-gke.3204000.
-   `flexStart`: `{ enabled: true }` for DWS queued provisioning.
-   `gpu` / `tpu`: Accelerator requests (`count`, `type`, `driverVersion`,
    `gpuSharing` with `sharingStrategy` and `maxSharedClientsPerGPU` on GKE
    `1.35.2-gke.1485000+`; TPU `count`, `type`, `topology`).
-   `nodepools`: (Standard Only) List of manual pool names to target.
-   `nodeSystemConfig`:
    -   `linuxNodeConfig`: `sysctls` (e.g., `net.ipv4.tcp_tw_reuse: true`,
        `net.core.somaxconn: 4096`). **Never quote integer or boolean values.**
    -   `kubeletConfig`: `cpuCfsQuota`, `podPidsLimit`, etc.
-   `secondaryBootDisks`: Attach secondary boot disks (e.g. pre-warmed container image disks) to auto-provisioned nodes for zero-delay container startup.
-   `bootDiskProfile`: Performance profile for boot disks (e.g. `BALANCED`).
-   `ephemeralLocalSsdProfile` / `dedicatedLocalSsdProfile`: Intent-based NVMe scratch space profiles.
-   `storage`: Set `bootDiskType`, `bootDiskSize`, and `localSSDCount`
    specifically for this priority. Overrides cluster/nodePoolConfig defaults.
    **This is the NODE boot disk, NOT the workload's data PV** — for attached
    PVs use a Kubernetes `StorageClass` (recommend the built-in `dynamic-rwo`
    with `use-allowed-disk-topology: "true"` on GKE 1.35.3-gke.1290000+; see
    [provisioning methods](./compute-class-provisioning-methods.md)).

### `priorities[].gpu` & `gpu.gpuSharing` Schema

`gpu.gpuSharing` requires GKE version `1.35.2-gke.1485000` or later.

```yaml
priorities:
- machineType: g4-standard-48
  gpu:
    count: 1
    type: nvidia-rtx-pro-6000
    driverVersion: default
    gpuSharing:
      sharingStrategy: TIME_SHARING
      maxSharedClientsPerGPU: 4
```

-   `gpu.type` and machine-family pairings:
    -   `nvidia-rtx-pro-6000`: `g4-standard-48` and larger (e.g., `g4-standard-48`; GPU time-sharing and MPS require at least one whole GPU and cannot be enabled on fractional-GPU `g4-standard-6`, `g4-standard-12`, or `g4-standard-24` shapes).
    -   `nvidia-l4`: `g2-standard-*` (e.g., `g2-standard-8`, `g2-standard-24`).
    -   `nvidia-tesla-t4`: `n1-standard-*` (e.g., `n1-standard-8`).
-   `gpu.count`: Unquoted integer accelerator count per node (e.g., `1`, `2`).
-   `gpu.driverVersion`: `default` or `latest`.
-   `gpu.gpuSharing.sharingStrategy` (GKE `1.35.2-gke.1485000+`): `TIME_SHARING` or `MPS`.
-   `gpu.gpuSharing.maxSharedClientsPerGPU` (GKE `1.35.2-gke.1485000+`): Unquoted integer (`2`–`48`).
    **CRD vs. GKE NodePool field names:** The `ComputeClass` CRD uses
    `gpu.gpuSharing.sharingStrategy` and `gpu.gpuSharing.maxSharedClientsPerGPU`
    (uppercase `GPU`), whereas GKE NodePool resources use
    `gpuSharingConfig.gpuSharingStrategy` and `maxSharedClientsPerGpu`
    (lowercase `Gpu`). Never place `gpuSharingConfig`, `gpuSharingStrategy`, or
    `maxSharedClientsPerGpu` inside a `ComputeClass` manifest.

## Important Schema Constraints

-   **Case Sensitivity**: `imageType` must be lowercase (e.g.,
    `cos_containerd`).
-   **Field Hallucinations**: NEVER use `transparentHugepageEnabled` or
    `shutdownGracePeriodSeconds`. They do not exist in the CRD.
-   **YAML Formatting**: ALWAYS use literal integers for fields like
    `bootDiskSize`, `minCores`, and `somaxconn`. **DO NOT wrap them in quotes.**
    -   **Correct**: `bootDiskSize: 50`
    -   **Incorrect**: `bootDiskSize: "50"`
-   **Storage**: Use `bootDiskSize`, NOT `bootDiskSizeGb`.

## `whenUnsatisfiable`

-   `DoNotScaleUp` (Default): Pods stay `Pending`. Best for specific hardware
    needs.
-   `ScaleUpAnyway`: Provisions **E2** nodes on Standard with node pool
    auto-creation. Avoid for specialized workloads.

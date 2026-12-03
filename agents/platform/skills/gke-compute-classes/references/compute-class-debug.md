# GKE ComputeClasses: Debugging

## First Check: GKE Version

If fields are ignored or fail with "not supported," the control plane is likely
too old.

-   **Verify CRD:** `kubectl describe crd computeclasses.cloud.google.com`
-   **Check Versions:** `gcloud container clusters describe <CLUSTER>
    --format="value(currentMasterVersion,currentNodeVersion)"`

## Symptom 1: ComputeClass Config Error

Check `status.conditions` on the ComputeClass object via `kubectl describe
ComputeClass <NAME>`.

-   **Common Error:** `location config with specific reservations enabled`.
-   **Fix:** Remove `location.zones` from the reservation priority — zones come
    from `reservations.specific[].zones` instead. Only `location.zones`
    collides; a policy-only `location.locationPolicy` (e.g. `BALANCED`) may
    remain.

## Symptom 2: Scale-Up Failure (Pods Pending)

Check **Autoscaler Visibility logs**
([docs](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/cluster-autoscaler-visibility)).

-   **Log Filter:**
    `log_id("container.googleapis.com/cluster-autoscaler-visibility")`
-   **Asset:** `assets/log-autoscaler-events.sh <cluster-name>` (Live tail).

| `messageId`                         | Meaning           | Fix                |
| ----------------------------------- | ----------------- | ------------------ |
| `scale.up.error.out.of.resources`   | GCE stockout      | Add zone/family    |
:                                     :                   : fallbacks.         :
| `scale.up.error.quota.exceeded`     | Project quota cap | Raise quota in     |
:                                     :                   : target region.     :
| `scale.up.error.ip.space.exhausted` | Subnet full       | Expand subnet      |
:                                     :                   : ranges.            :
| `scale.up.no.scale.up`              | No priority       | Check Pod requests |
:                                     : matched           : vs shapes.         :

No `messageId` at all (empty `NotTriggerScaleUp` reason, no rejected or skipped
pool) on a pool that carries the compute-class label: see Symptom 13.

## Symptom 3: Trapped in Pending (GPU Tolerations Missing)

-   **Symptom:** Pod requesting a GPU ComputeClass is stuck in `Pending` with
    `noScaleUp` logs.
-   **Cause:** GKE auto-taints GPU nodes (`nvidia.com/gpu:NoSchedule`).
    Scheduler refuses placement without a toleration.
-   **Fix:** Add toleration to pod spec:

    ```yaml
    tolerations:
    - key: "nvidia.com/gpu"
      operator: "Exists"
      effect: "NoSchedule"
    ```

## Symptom 4: Wrong Nodes Provisioned (E2 Fallback Trap)

-   **Symptom:** Requested specific nodes (e.g., `C3` or `N4`), but GKE
    provisions default `E2` nodes.
-   **Cause:** `whenUnsatisfiable: ScaleUpAnyway` provisions generic E2 nodes to
    start the pod if preferred hardware fails.
-   **Fix:** Set `whenUnsatisfiable: DoNotScaleUp` to strictly enforce hardware
    list.

## Symptom 5: Active Migration Blocked

-   **Symptom:** Spot capacity returned, but pods stuck on On-Demand nodes.
-   **Cause:** Pod Disruption Budgets (PDBs) block eviction. Active migration
    strictly honors PDBs.
-   **Fix:** Ensure PDBs allow at least 1 disruption. `maxUnavailable: 0` blocks
    migration.
-   **Common GKE blocker — system-managed pods:** Non-DaemonSet pods in system
    namespaces (`kube-system`, `gke-managed-*`, `gmp-system`) often carry tight
    PDBs + low replicas, so the source node cannot drain (also blocks ordinary
    scale-down). Check `kubectl get pdb -A` and the autoscaler `noScaleDown`
    reason; raise replicas to add PDB headroom or isolate them onto a separate
    ComputeClass.
-   **Note:** PDBs / `safe-to-evict` only gate *voluntary* disruption; Spot
    preemption is involuntary and ignores both.

## Symptom 6: ImageType Fragmentation Bug (Pre-1.33.5)

-   **Symptom:** Autoscaler creates hundreds of tiny, fragmented node pools.
-   **Cause:** Explicitly defining `imageType: UBUNTU_CONTAINERD` (or COS) on
    versions older than 1.33.5-gke.1862000 (and 1.34.1-gke.2541000).
-   **Fix:** Upgrade cluster or temporarily remove `imageType`.

## Symptom 7: Pods Ignoring ComputeClass

-   **Fixes:** Ensure pod has `nodeSelector: cloud.google.com/compute-class:
    <NAME>`. **Translate non-GKE node selectors** — a generic/AWS-style
    `machine-family: c4` won't match; use GKE-native
    `cloud.google.com/machine-family: c4` (family) or
    `node.kubernetes.io/instance-type` (shape), or better, move the constraint
    into the ComputeClass `priorities[]`. Verify manual pools have correct
    label/taint. Check if Pod requests exceed priority bounds.

## Symptom 8: "ANY" Reservation Bypasses Fallbacks

-   **Cause:** `reservations.affinity: AnyBestEffort` consumes On-Demand capacity at
    the GCE layer before evaluating your remaining ComputeClass priorities, preventing your intended fallback.
-   **Fix:** Use `affinity: AnyThenFail` (GKE 1.36.0-gke.3204000+) or `affinity: Specific` with named reservations.

## Symptom 9: Disk/PV Attachment Fail

-   **Cause:** Mixing Gen 4 VMs (Hyperdisk) and Gen 2 (PD) in the same priority
    list.
-   **Fix:** Do not mix generations for workloads with attached PVs. **Or (GKE
    1.35.3-gke.1290000+):** back the data PVs with the built-in `dynamic-rwo`
    StorageClass (`type: dynamic` + `use-allowed-disk-topology: "true"`) — the
    autoscaler becomes disk-topology-aware and scales up only compatible nodes,
    so a mixed-generation `priorities[]` no longer attach-fails.

## Symptom 10: Zonal PV Deadlock (Pending Pods)

-   **Symptom:** StatefulSet pod is Pending because disk is in zone B but node
    is in zone A.
-   **Fix:** Do **not** hardcode `location` in priorities. Use a `StorageClass`
    with `volumeBindingMode: WaitForFirstConsumer` so the disk provisions in the
    chosen node's zone — the built-in `dynamic-rwo` (GKE 1.35.3-gke.1290000+)
    already sets this plus `use-allowed-disk-topology: "true"`.

## Symptom 11: List Loops / Backoff

-   **Cause:** A long list of rules that name manual node pools
    (`priorities[].nodepools`). Those rules rely on 5-minute GCE MIG backoffs
    rather than the ComputeClass cooldown prolongation, so early backoffs expire
    before the lower rungs are tried and the autoscaler restarts from the top.
    Declarative `machineFamily` rungs prolong each other's cooldown and move
    forward instead (`compute-class-prioritization.md`).
-   **Fix:** Keep the list to 6–8 rungs; replace manual-pool rules with
    `machineFamily` rules and `nodePoolAutoCreation.enabled: true`.

## Symptom 12: Pods on Low-Priority Nodes

-   **Symptom:** Pods land on existing low-priority nodes (e.g., On-Demand)
    instead of triggering scale-up for available high-priority nodes (e.g.,
    Spot).
-   **Cause:** ComputeClass controls *node provisioning*, not *pod scheduling*.
    K8s schedules pods on any existing node with capacity before scaling up.
-   **Fix:**
    1.  **ActiveMigration:** Set `optimizeRulePriority: true` to eventually move
        workloads to higher-priority nodes.
    2.  **PriorityClass:** Use native K8s PriorityClass for pod-level
        preemption.
    3.  **Kueue:** Use Kueue for complex batch/AI/ML fair-sharing and queueing.

## Symptom 13: Pods With No Class Stay Pending, Labelled Pool Does Not Grow

-   **Symptom:** Pods are `Pending` with `Insufficient cpu`, and a node pool
    that could hold them stays below its maximum. The `cluster-autoscaler`
    event on each Pod is `NotTriggerScaleUp` with the message `Pod didn't
    trigger scale-up:` and **nothing after the colon**, repeated. In the
    visibility log the Pods sit in `noScaleUp.unhandledPodGroups` with no
    `rejectedMigs` and no `skippedMigs`, and no `scaleUp` decision follows.
-   **Cause:** The pool carries the node label
    `cloud.google.com/compute-class=<NAME>` with **no matching taint** (the
    ComputeClass status shows `NodepoolMisconfigured`, reason `TaintMissing`),
    so Pods that name no class ran on its existing nodes while those had room.
    On the affected GKE versions the Cluster Autoscaler does not scale such a
    pool up for a Pod that names no class.
-   **Versions:** Seen on `1.35.8-gke.1796000`. **Not** seen on
    `1.36.4-gke.2377000`, where the same Pods scaled the same kind of pool up.
    Other versions were not tested (one small zonal cluster per version, one
    try per case), so read the cluster's version first and do not assume the
    behaviour for a version that is not one of these two.
-   **Confirm all four** before naming this cause: (1) the Pod spec has no
    `nodeSelector` and no required `nodeAffinity` on
    `cloud.google.com/compute-class`, and no cluster default class is on (a
    namespace default class that reached the Pod shows in its spec as a
    `nodeSelector` that GKE added; a namespace label set after the Pod was
    created does not count); (2) every pool that could grow carries the
    compute-class label with no taint; (3) the
    `NotTriggerScaleUp` message stays empty and the visibility log names no
    rejected or skipped pool, while the pool is below its maximum
    (`autoscaling.maxNodeCount` is for each zone: compare the pool's node
    count with `autoscaling.totalMaxNodeCount` when it is set, else with
    `autoscaling.maxNodeCount` times the number of zones in the pool's
    `locations`); (4) the cluster's version is one where the behaviour was
    seen.
-   **Not this cause:** an empty `unhandledPodGroups` record **alone**. The
    autoscaler can write one for a new group of waiting Pods before it gives a
    reason (for a pool at its maximum, `no.scale.up.mig.skipped` with `max node
    group size reached` followed). And **not a stockout**: no scale-up was
    tried, so there is no `scale.up.error.out.of.resources` and no quota
    message.
-   **Fix:** Name the class on the workload: `nodeSelector:
    cloud.google.com/compute-class: <NAME>`, or a required `nodeAffinity` on
    that key (with either form the pool grew on both versions). For workloads
    that no manifest in Git describes, the namespace default
    (`cloud.google.com/default-compute-class=<NAME>`) is the route: GKE then
    adds the class `nodeSelector` and toleration to new Pods and the pool
    grows for them (seen on `1.35.8-gke.1796000` for Deployment Pods, one
    try). Pods that already wait get neither, so recreate them after the
    label is set. Adding the missing taint does not
    start these Pods: a tainted pool takes only Pods that name the class.

## Symptom 14: GPU Time-Sharing Fallback Blocked Across Machine Families (G4 / L4 / T4)

-   **Symptom:** Primary shared GPU tiers (`g4-standard-48` and larger with
    `nvidia-rtx-pro-6000` or `g2-standard-*` with `nvidia-l4`) hit a zonal
    stockout (`scale.up.error.out.of.resources`), and a lower-priority GPU
    fallback tier (such as `n1-standard-*` with `nvidia-tesla-t4`) has available
    capacity and quota, but pods stay `Pending` with `scale.up.no.scale.up`
    (`noScaleUp`).
-   **Cause:** The PodSpec sets a hard `nodeSelector` (or required
    `nodeAffinity`) on `cloud.google.com/gke-gpu-sharing-strategy: time-sharing`
    (or `mps`) and `cloud.google.com/gke-max-shared-clients-per-gpu: "<N>"`,
    while the fallback priority rule in the `ComputeClass` (or the target manual
    fallback node pool) either omits `gpu.gpuSharing` (dedicated GPUs only),
    sets a different client count or strategy, targets a fractional-GPU G4 shape
    (`g4-standard-6`, `g4-standard-12`, or `g4-standard-24`, which have less
    than one GPU and do not support time-sharing or MPS), or uses GKE NodePool
    field names (`gpuSharingConfig.gpuSharingStrategy` /
    `maxSharedClientsPerGpu` instead of the `ComputeClass` CRD fields
    `gpu.gpuSharing.sharingStrategy` and
    `gpu.gpuSharing.maxSharedClientsPerGPU`, GKE `1.35.2-gke.1485000+`).
-   **Fix:**
    1.  Match the Pod's sharing strategy (`TIME_SHARING` for `time-sharing`, or
        `MPS` for `mps`) and client count `<N>` across every fallback tier: on
        every `ComputeClass` GPU fallback priority rule (`g4-standard-48` and
        larger, `g2-standard-*`, and `n1-standard-*`), declare `gpu.gpuSharing`
        with `sharingStrategy: TIME_SHARING` (or `MPS`) and
        `maxSharedClientsPerGPU: <N>` (uppercase `GPU`); on any backing manual
        GKE `NodePool`, configure the NodePool API fields
        `gpuSharingConfig.gpuSharingStrategy: TIME_SHARING` (or `MPS`) and
        `maxSharedClientsPerGpu: <N>` (lowercase `Gpu`).
    2.  Or, if falling back to dedicated (non-shared) GPUs is acceptable, remove
        `cloud.google.com/gke-gpu-sharing-strategy` and
        `cloud.google.com/gke-max-shared-clients-per-gpu` from the Pod's
        `nodeSelector` so it selects only `cloud.google.com/compute-class:
        <NAME>` (plus the `nvidia.com/gpu: Exists` toleration).

## Useful Commands

```bash
kubectl get nodes -L cloud.google.com/compute-class
kubectl get pods -A -o json | jq -r '.items[] | select(.spec.nodeSelector["cloud.google.com/compute-class"]=="<name>") | .metadata.name'
gcloud logging read 'log_id("container.googleapis.com/cluster-autoscaler-visibility")' --freshness=1h --limit=50
```

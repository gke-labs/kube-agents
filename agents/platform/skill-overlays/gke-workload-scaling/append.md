<!-- kube-agents: local addition (auto-injected by sync-upstream-skills.py) -->

## Before recommending GPU/TPU or large-shape capacity for a scale-up

Before recommending capacity for a GPU/TPU or large-shape scale-up, load the
[capacity-obtainability](../capacity-obtainability/SKILL.md) skill and run its diagnostics: the
regional quota for the exact accelerator metric, then live obtainability advice for the requested
shape across zones and provisioning models — and, for a deadline-bound batch scale-up, its
**Future windows** section (`gcloud beta compute advice calendar-mode`). That skill owns what to
probe and how to report it; follow it rather than restating it here.

## VPA Controller (`targetRef`) and GKE Node Swap (KEP-2400) Constraints

### VPA Requires an Owning Controller (`targetRef`)

- `VerticalPodAutoscaler` `targetRef` must target a managing controller (`Deployment`,
  `StatefulSet`, `DaemonSet`, `ReplicaSet`, `Job`, or `CronJob`).
- VPA cannot target or resize standalone/unowned Pods (`metadata.ownerReferences` absent) in any
  update mode, including `InPlaceOrRecreate` (GKE 1.34+).
- Ephemeral CI/CD runner or build Pods created directly as bare `Pod` objects without an owning
  controller cannot use VPA; wrap them in a `Job` or `Deployment`, or size CPU and memory
  `requests` and `limits` directly on the Pod spec from observed peak working set.

### GKE Node Swap (KEP-2400 / `NodeSwap`)

- Although upstream Kubernetes graduated `NodeSwap` (`LimitedSwap`) to GA in Kubernetes 1.34
  (KEP-2400), managed GKE Standard and Autopilot nodes run with swap disabled and GKE exposes no
  supported node-pool or kubelet configuration to enable swap as a workload memory buffer.
- Do not rely on node swap to absorb bursty memory spikes (such as CI/CD compilation or test peaks);
  size container memory `requests` and `limits` to cover peak working set (plus a 20% buffer) so
  pods avoid cgroup `OOMKilled` (`exitCode: 137`).

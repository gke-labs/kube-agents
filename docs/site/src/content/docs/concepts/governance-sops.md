---
title: Governance SOPs
description: Standard operating procedures that codify how the fleet is audited, standardized, and kept in policy.
sidebar:
  order: 5
---

Governance SOPs are the fleet-wide playbooks the Platform Agent executes on schedule (via cron watchdogs) or on request. They codify **how** the agent audits, remediates, and standardises clusters — separating the strategy from the tactics (skills).

The SOPs live in [`agents/platform/governance/`](https://github.com/gke-labs/kube-agents/tree/main/agents/platform/governance).

## The ten audit SOPs

Ten SOPs back the enabled [fleet audits](/concepts/autonomous-watchdogs/). They share one shape: enumerate the fleet, run read-only checks, write a validated findings file, and hand it to the [`fleet-audit`](/skills/) skill, which owns the stream's ledger issue and any remediation pull requests it spawns. Each check in each SOP states how it is read (its exact command, or the collector script that runs it), its flag-when predicate, an explicit **do NOT flag** list, a severity, an impact sentence, a recommendation, and a remediation kind, so a finding is either reproducible or it is dropped.

<!-- BEGIN GENERATED: governance-audits -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

| SOP file | Watchdog | Cadence | Audit |
| -------- | -------- | ------- | ----- |
| `compliance_audit_sop.md` | `compliance-audit` | Daily 06:20 | Security & RBAC Posture Audit |
| `obtainability_audit_sop.md` | `obtainability-audit` | Daily 06:50 | Workload Reliability Audit |
| `gce_compute_fleet_sop.md` | `gce-compute-fleet-audit` | Daily 07:45 | GCE Compute Engine and MIG Fleet Audit |
| `gcp_networking_fabric_sop.md` | `gcp-networking-fabric-audit` | Daily 08:00 | GCP Networking Fabric & VPC IPAM Audit |
| `ai_security_audit_sop.md` | `ai-security-audit` | Daily 08:50 | AI Workload Security Audit |
| `stockout_prevention_sop.md` | `stockout-prevention` | Daily 09:20 | Fleet Stockout Prevention & Capacity Audit |
| `security_patch_orchestrator_sop.md` | `security-patch-orchestrator` | Weekly, Monday 07:20 | Upgrade & Patch Readiness Audit |
| `fleet_wide_cost_analysis_sop.md` | `fleet-wide-cost-analysis` | Weekly, Monday 07:50 | Fleet Waste Audit |
| `fleet_consistency_drift_sop.md` | `fleet-consistency-drift` | Weekly, Monday 08:20 | Fleet Consistency Drift Audit |
| `upgrade_retrospective_sop.md` | `upgrade-retrospective` | Weekly, Sunday 18:00 | Upgrade Retrospective |

<!-- prettier-ignore-end -->
<!-- END GENERATED: governance-audits -->

The exact cron expressions are on [Reference → Cron jobs](/reference/cron-jobs/). `upgrade-retrospective` also runs once at onboarding, through `oobe`. Each bullet below names what the SOP audits, how many checks it carries, and what they are.

### What each SOP checks

- **`compliance_audit_sop.md`**, security and RBAC posture. Twenty-two checks: privileged and `SYS_ADMIN` containers, host namespace sharing, `hostPath` mounts, `cluster-admin` and wildcard grants on **bound** roles only, namespaces without enforcing `NetworkPolicy`, `default` ServiceAccount token automount, Workload Identity disabled, legacy GCE metadata endpoints, public control planes without authorized networks, Pod Security `restricted` gaps, stalled Config Connector objects, Config Connector `ContainerNodePool` `cpuCfsQuota` declared-versus-effective drift, halted Config Sync reconcilers, floating image tags, tokens mounted for ungranted ServiceAccounts, LoadBalancer Services exposing management ports, bindings granted to everyone, fail-closed admission webhooks with unreachable backends, cross-namespace Istio ServiceEntry host collisions, admission webhooks with expired or expiring CA bundles, and Workload Identity annotations naming unreadable projects.
- **`obtainability_audit_sop.md`**, workload reliability: which workloads break when a node pool is upgraded, and which cannot scale (the cron id predates the rename).

  Thirty-six checks. Most read workload **templates** (not live Pods) and surrounding objects: missing requests, memory and ephemeral-storage limits, multi-replica workloads without a PodDisruptionBudget, drain-blocking and overlapping PDBs, unscaled and unscalable Deployments, autoscalers flooring at one replica or scaling down aggressively without `preStop` hooks, hostname and single-zone pinning, missing and unachieved spreading, missing probes and liveness probes firing before readiness, single-replica Service-backed Deployments, rollouts and update strategies dropping traffic, `preStop` hooks exceeding the grace period, Services, routes and health checks targeting no pod or an unexposed port, failing or overlapping CronJobs, single-node volumes claimed across nodes, untargeted workloads on ComputeClass clusters, negative client QPS flags disabling API rate limiting, and host mounts that receive other pods' volumes.

  One check reads the API server request log, where a cluster writes it, and the pod at each caller's address. It names the workload, or the address, behind a program that lists a whole type across the cluster again and again. On a cluster whose log is off, GKE's default, the check is not applicable and clears nothing.

  Three other checks read live Pods. One names a workload whose pods have failed to pull their image for ten minutes or more, issued only when a workload is short of available pods or mid-rollout. The other two inspect observability collectors (FluentBit, Managed Prometheus, `kube-state-metrics`, `gke-metrics-agent`, and DCGM exporters) for OOMKills, crash loops, unschedulable GPU exporters, and CPU usage at or above 80% of CPU limits.

  Two checks inspect Node taints or conditions directly beside the templates: one names a node-networking DaemonSet that a node pool's taint keeps off that pool's nodes, and the ephemeral-storage limit check reads node `DiskPressure` conditions and taints to elevate severity.

  One check reads node pools' kubelet configuration beside the templates. It names a container whose command starts processes of its own, such as a shell script with background jobs, on a Standard node pool with no pod PID limit. A process leak there could use up the node's process IDs.

  One check evaluates Standard node pools against Cloud Monitoring write throughput and Cloud Logging kubelet logs. It flags pools whose boot-disk log writes pass half the disk ceiling, or that show `DiskPressure`, ephemeral-storage saturation, or kubelet log-rotation stalls, attaching a GKE 1.34 `pd-standard` advisory note when a finding fires.

- **`security_patch_orchestrator_sop.md`**, upgrade and patch readiness. Thirteen checks: control-plane and node-pool versions compared against every version `gcloud container get-server-config` still offers at the cluster's location, and against its release channel's default; node skew against GKE's two-minor ceiling; fleet-wide minor spread; clusters on no release channel; `autoUpgrade`/`autoRepair` off; missing maintenance windows; upgrade-blocking maintenance exclusions; deprecated node image variants; absent upgrade notifications; regional GCE quota headroom (`gcloud compute regions describe`) for each Standard node pool's surge or blue-green upgrade (inapplicable on Autopilot); and fail-closed admission webhooks blocking GKE 1.35+ system CRDs.

  For a cluster found behind, it also runs the `fleet-upgrade-verification` readiness grade and reports the upgrade as blocked when a drain-blocking PodDisruptionBudget would hold it (GKE holds each node's drain for up to an hour and then evicts the workload anyway), when node-pool skew would stop it from completing, or when one of the readiness report's per-entry rules blocks it: a load balancer draining longer than GKE waits per node, a Node whose instance is gone, a cluster held by an operation, or a withdrawn target patch.

  With `roles/recommender.viewer`, it also reads `google.container.DiagnosisInsight` once per `(project, location)` with candidates and attaches webhook, deprecated-API, and node-pool insights as corroborating evidence on existing readiness findings (never new finding types). Missing permissions are recorded in collector `notes`, never `scope.skipped`.

- **`fleet_wide_cost_analysis_sop.md`**, fleet waste. Fourteen checks, run by a collector script the agent starts: over-requested, under-requested, unsized and idle workloads, judged against a week of Cloud Monitoring usage; orphaned PersistentVolumes, unconsumed PVCs, unattached Compute Engine disks, idle reserved IPs, orphaned load-balancer resources, under-allocated node pools, the scale-down blockers pinning them, terminal-pod accumulation, idle namespaces still holding billable objects, and Artifact Registry repositories with no cleanup policy.

  With `roles/recommender.viewer`, the collector reads Cloud Recommender (`google.container.*` and `google.compute.*`) once per `(project, location, recommender)` and attaches matching recommendations and their stated monthly savings as corroboration. Uncovered active cost recommendations appear under `Open GKE recommendations not covered by this audit` (never promoted to findings or `/remediate`), and denied projects go in collector `notes`, never `scope.skipped`.

- **`fleet_consistency_drift_sop.md`**, clusters diverging from what the majority of comparable clusters do. Twenty-three checks: twenty-one comparative settings, plus two that run without a cohort.

  For each setting it computes what the majority of _comparable_ clusters do and reports the outliers: release channel; Shielded Nodes, secure boot and integrity monitoring; network policy enforcement; private nodes, private endpoint and authorized networks; logging and monitoring component sets and managed Prometheus; Binary Authorization; cluster autoscaling and node auto-provisioning; intra-node visibility and dataplane provider; resource label key set; node image type; database encryption (etcd CMEK); and, per node pool, boot disk type and size and the kubelet's CPU, PID and log-rotation limits.

  The two cohort-independent checks report a cluster whose missing environment label keeps it out of every comparison, and any Standard Linux node pool with `cpuCfsQuota` disabled whose scheduled pods declare CPU limits. Workload Identity and the maintenance window are owned by other streams and are not compared here.

- **`stockout_prevention_sop.md`**, capacity obtainability and ComputeClass resilience. Seventeen checks. Fourteen cover ComputeClasses, CapacityBuffers, GCP reservations, workload affinities, and regional capacity: missing fallback machine families and dimension diversity, missing On-Demand floors for Spot priority lists, large-shape (>32 vCPU) obtainability risks, excessive priority rules causing autoscaler starvation, mixed disk generations on PV-attached ComputeClasses, Hyperdisk generation compatibility, regional quota saturation, Spot preemption and obtainability risks, single-zone standard node pools, GCP reservation bypasses or unallocated capacity mismatches, autoscaler out-of-resources visibility indicators, dangling or invalid ComputeClass configurations, ComputeClasses that list machine options they cannot use, and unprovisioned or failing CapacityBuffers.

  The other three cover accelerator node pools and node auto-provisioning on Standard clusters. They flag GPU node pools that no taint protects from workloads without a GPU, and multi-family `cloud.google.com/machine-family` required `nodeAffinity` without a ComputeClass. They also flag missing or undersized node auto-provisioning TPU resource limits on direct TPU workloads, and explicit low TPU caps on auto-creating TPU ComputeClasses.

- **`ai_security_audit_sop.md`**, AI workload security: who can reach the models, what can rewrite them, and where their weights came from. Six checks over the workloads a three-pronged discriminator identifies as AI workloads (a container image naming a known inference runtime, a container requesting an `nvidia.com/gpu` / `google.com/tpu`, **or** a container declaring a named model-provider credential such as `OPENAI_API_KEY` or `HF_TOKEN`): inference endpoints on external LoadBalancers, model repositories trusted to execute their own code (`--trust-remote-code`), model weights mounted writable by the serving process, model artifacts pulled from an unpinned source, model-registry credentials in plaintext environment variables, and model-server images on floating tags.
- **`gcp_networking_fabric_sop.md`**, GCP networking fabric and VPC IPAM. Eleven checks. Eight cover subnet IP exhaustion, Cloud NAT port exhaustion, PSC routing deadlocks, MTU mismatches across peerings, Cloud Armor anomalies, management ports open to the internet, Standard clusters without NodeLocal DNSCache, and DENY rules blocking health checks. Two find GKE firewall rules left behind by a deleted cluster or a deleted LoadBalancer Service; the second reads the Services of the cluster the rule targets. One checks GKE clusters on default-deny VPCs for missing higher-priority control-plane, health-check, and Google API VIP firewall rules.
- **`gce_compute_fleet_sop.md`**, the GCE Compute Engine and MIG fleet. Five checks over instances, Managed Instance Groups, sole-tenant node groups, snapshots and the serial console log of GKE nodes. They cover startup-script failures in serial port output, MIGs that cannot converge on their target size, sole-tenant headroom exhaustion, snapshots orphaned by a deleted source disk, and GKE nodes whose kernel dropped connections on a full connection tracking table. Ops Agent guest telemetry is deliberately not audited by this stream.
- **`upgrade_retrospective_sop.md`**, what the last upgrades broke, classified against the upgrade failure catalogue. It looks back rather than ahead. The collector reviews every cluster that is new or was upgraded since the last run, records which `UPGRADE_MASTER` and `UPGRADE_NODES` operations ran and from which version to which, reads pods, nodes, events and budgets for what stayed down, stuck or restarting afterwards, classifies each symptom against the twenty entries of the upgrade failure catalogue with a confidence and its evidence, and lists the catalogue shapes a clean cluster carries today as risks for its next upgrade.

  Seven checks grade the result. An upgrade that broke a workload, an operation GKE reported failed, and a node broken after its pool's rebuild file as Errors. A tentative match, an unclassified symptom, a symptom that predates the upgrade, and a container whose Cloud Logging ingestion rose past the thresholds in the seven days after the upgrade file as Warnings. Each reviewed cluster also carries a gate (`clear`, `risk` or `pending`) that the rollout orchestration SOP reads before the rest of a family follows. A failure still present from an earlier review is re-filed under its original check, as a Warning that says since when it has persisted. The SOP copies the collector's grade and never moves it.

  The report is written to the shell volume with the latest at a fixed path, chat gets `finish`'s rendering (the headline with the fleet's counts and the most severe findings by object), and a quiet weekend posts nothing. The same SOP answers a generic question about the last upgrades from the saved report when it is newer than the last upgrade operation, and runs the collector first when it is not.

### Five stream bounds

1. **No CVE claims.** `security_patch_orchestrator_sop.md` forbids the words "vulnerable", "unpatched", and "CVE" in its findings. There is no vulnerability feed in this environment, so every finding covers version currency, upgrade-policy hygiene, upgrade blockers, regional GCE surge-quota shortfalls, or system-CRD-blocking admission webhooks.
2. **Resource units rather than dollars.** `fleet_wide_cost_analysis_sop.md` reports kube-agents' own measurements in GiB, vCPU, node and object counts, never invented dollars. There is no billing export to price against, and the SOP treats a fabricated figure as worse than no figure. When Cloud Recommender corroborates a finding (or appears in the uncovered-recommendations list), the collector quotes Recommender's stated monthly saving (normalized to 30 days) and attributes it to that recommendation name. No remediation it emits may delete a PV, PVC, namespace, disk, snapshot, or address.
3. **A live-fleet drift baseline.** `fleet_consistency_drift_sop.md` derives its baseline from the live fleet and nowhere else. That is what makes it runnable where the retired blueprint-sync and standardization-validator SOPs were not: it needs no master blueprint, no CMDB, and no standards document.
4. **AI and compliance scopes do not overlap.** `ai_security_audit_sop.md` deliberately does **not** evaluate the model. Prompt-injection resistance, jailbreak susceptibility, output filtering, and training-data provenance are real AI risks that no `kubectl` read can decide, and the SOP treats an unfalsifiable finding in a public issue as worse than no finding. It also stays off the generic container-hardening surface: privileged containers, host namespaces, RBAC, NetworkPolicy, and Workload Identity on AI workloads all belong to `compliance_audit_sop.md`, which already audits them there, so one object never carries two verdicts in two ledgers.
5. **The Sunday upgrade review is manual-only.** In `upgrade_retrospective_sop.md`, Errors file at `major` and Warnings at `minor`, never `critical`, and every remediation is `manual` naming the manifest and the change, so the stream opens no pull request on its own; a fix is a user's "apply". The ledger issue is the one thing a GitHub repository adds: without one `start` and `finish` still run, with no forge, and `finish` stores the document in the report store in place of an issue; chat receives `finish`'s rendering either way.

## The retired SOPs

The SOPs behind the five watchdogs [retired from the roster](/concepts/autonomous-watchdogs/#the-retired-jobs) — blueprint sync, policy propagation, global capacity orchestration, standardization validation, and lifecycle deprecation — are no longer in the tree or the image; git history has them. As written, each depended on an input a stock install does not provide — a master blueprint, a `/opt/defaults/templates/` directory, a corporate patterns document — or duplicated an audit above, so reviving one means writing a new SOP against what an install actually has, not restoring the old file.

## SOPs that are not fleet audits

`inventory.md` is not a fleet audit. It is the first-boot environment discovery procedure behind [first-run onboarding](/concepts/chatops/#first-run-onboarding), which lists the fleet once and audits the clusters no Cluster Agent card covers; the onboarding gate files the per-cluster audits itself, up to a first-run cap. Its companions run as separate cards on the same one-shot path: `cluster_inventory_audit_sop.md` is what each Cluster Agent follows on the one cluster it is pinned to, returning structured `metadata` that the onboarding gate's hand-off script merges into the raw file, and `inventory_prioritize_sop.md` scores the merged findings against a fixed rubric, registers all of them in the findings queue, and renders the short `/opt/data/INVENTORY.md` that reaches the user from the top of that order.

`onboarding_audit_sop.md` is the same inventory, under the same check slugs, on the fleet-audit agent profile. The [`onboarding-canary` schedule](/operator/agentschedule-crd/) is to run it once on a session-route install's first boot; that first-boot run ships off for now, so it runs only by an admin's run-now. One task per cluster reads that cluster, and the profile ranks what they return into a report on the `onboarding` stream. While it runs in shadow it stores that report and posts nothing, and the first-run onboarding above still runs beside it.

`upgrade_readiness_brief_sop.md` is not a fleet audit either. It is the procedure behind `upgrade-readiness-weekly-brief`, the Saturday model turn that composes the week's upgrade readiness brief from the weekly review's summary and the findings queue: what needs a decision, what else the week found, and where the full report is. It registers nothing and opens no ledger; the queue the review writes to is the durable record, and the review itself is a `no_agent` script with no SOP.

`upgrade_rollout_orchestration_sop.md` is not a fleet audit either, and no cron job runs it. It is the procedure behind a request to plan or run an upgrade across cluster families, or with a RolloutSequence: the precheck of the fleet host project's existing sequences (the platform allows one per host project), one cluster per family first, a seven-day soak, the upgrade retrospective's scoped diff on that cluster with its gate (`clear`, `risk` or `pending`), then the rest; and the same order per cluster through the `gke-upgrades` skill's runbook steps when the sequence cannot be created. It registers nothing and writes nothing: the operator creates the sequence and runs every upgrade, and each cluster change is a pull request.

The k8s-event-watcher daily recap has no SOP here: it is a `no_agent` script, `eod_report_generator.py`, that renders the recap deterministically from the session ledger and prompts no model, so its description is a design note rather than agent material — [`docs/designs/eod-event-watcher-daily-report.md`](https://github.com/gke-labs/kube-agents/blob/main/docs/designs/eod-event-watcher-daily-report.md).

## How SOPs work

Each SOP is a Markdown file that opens with a `**Purpose:**` line and a `**Data sources:**` line naming exactly what the run may read, followed by a single `## Execution Checklist` broken into numbered steps (loose convention, not enforced). The audit SOPs additionally close with a `## Red Lines` section — the things the run must never do, stated as prohibitions rather than guidance.

The cron watchdog invokes the SOP by prompting the agent to read `governance/<sop>.md` **relative to its profile home** and execute it. `profile_scaffold.py` overlays the baked `/opt/platform-template/governance/` directory there at container start; there is no `/opt/defaults/governance/`, so an absolute path of that shape does not resolve.

## SOPs vs. skills

- A **skill** is a reusable capability (how to onboard an app, how to submit a PR, how to open and close an audit run).
- An **SOP** composes skills into a fleet-wide procedure with a policy for when to act.

The division of labour in the audit streams is deliberate: **the SOP decides what is true, the skill decides what happens to it.** The model reasons, runs read-only commands, and emits evidence; `fleet-audit`'s helper owns every forge call, through the version-control broker, and renders every body itself — the stream's ledger issue and the remediation PRs promoted from it. The SOPs forbid hand-writing any of those bodies or invoking git directly, which is what keeps the ten ledgers uniform and their run-to-run deltas computable.

The audit jobs preload the skill through their cron entry (`"skills": ["fleet-audit"]`). An SOP that needs no preloaded skill can omit the key or leave it empty — the run loads what it needs.

## Where to go next

- [Autonomous watchdogs](/concepts/autonomous-watchdogs/) — the schedules that invoke SOPs.
- [Skill catalog](/skills/) — the capabilities SOPs compose.
- [Declarative workflow](/concepts/declarative-workflow/) — how SOP-generated remediations become PRs.
- [Team runbooks](/concepts/runbooks/) — how to lay out, version, and review your team's own OKF runbooks in Git.

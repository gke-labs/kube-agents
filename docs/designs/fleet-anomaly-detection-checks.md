# Fleet observability and anomaly detection checks for a large GKE fleet

**Status:** requirements. Nothing in this document is built beyond what the Scope table credits to
an existing audit.

## Scope

Scheduled audits already cover part of this ground. The table maps each area below to the job that
runs it today; the SOP behind that job is canonical for exactly what it checks and at what
threshold, and this document does not restate those checks; each job's cadence is in the
[cron jobs reference](../site/src/content/docs/reference/cron-jobs.md). What a builder picks up from
here is the third column.

| Area                                    | Already runs on `main`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | New in this document                                                                                                                                                                                        |
| --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Guardrails — tenant isolation           | `obtainability-audit` (`agents/platform/governance/obtainability_audit_sop.md`): missing requests and memory limits, missing PodDisruptionBudgets, missing spreading, on workload templates.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | ResourceQuota and LimitRange coverage per namespace; eviction concentration by tenant.                                                                                                                      |
| Guardrails — security posture           | `compliance-audit` (`agents/platform/governance/compliance_audit_sop.md`): privileged containers, host namespaces, `hostPath`, cluster-admin and wildcard RBAC, namespaces without NetworkPolicy, default ServiceAccount automount, Workload Identity off, legacy metadata endpoint, public control plane, Pod Security gaps. `ai-security-audit` flags plaintext credentials in AI workloads' environments. `gcp-networking-fabric-audit` flags firewall rules that open a management port to the internet.                                                                                                                                                                                                                | Registry allowlist and Binary Authorization attestation on running pods; plaintext secrets in the environment of every workload, not only AI ones.                                                          |
| Guardrails — cluster hardening          | `fleet-consistency-drift` (`agents/platform/governance/fleet_consistency_drift_sop.md`) compares shielded nodes, private nodes and endpoints, Binary Authorization, logging and monitoring components, and database encryption against the cohort majority — a fleet uniformly lacking one raises nothing.                                                                                                                                                                                                                                                                                                                                                                                                                  | Backup plans on clusters holding stateful workloads; an absolute rule for a facet where the cohort comparison is silent.                                                                                    |
| Guardrails — drift within a family      | `fleet-consistency-drift`: a live-derived baseline per environment or project cohort across its facets (release channel, image type, dataplane, logging and monitoring, labels, and the rest). Node-pool version drift is `security-patch-orchestrator`'s; Workload Identity is `compliance-audit`'s by the drift SOP's own choice.                                                                                                                                                                                                                                                                                                                                                                                         | Grouping by cluster family (label or naming convention) instead of environment; taint drift; add-on version drift.                                                                                          |
| Guardrails — capacity                   | `stockout-prevention` (`agents/platform/governance/stockout_prevention_sop.md`): ComputeClass fallbacks, Spot floors, quota exhaustion risk, single-zone pools, autoscaler out-of-resources indicators, autoscaler backoff loops from priority rules, reservation bypass and unallocated reservations.                                                                                                                                                                                                                                                                                                                                                                                                                      | Nothing material.                                                                                                                                                                                           |
| Guardrails — expiry, telemetry coverage | `obtainability-audit` (`agents/platform/governance/obtainability_audit_sop.md`, §3.32–§3.33): OOM-killed, crash-looping, repeatedly restarting, or unschedulable observability collectors (FluentBit, Managed Prometheus, `kube-state-metrics`, `gke-metrics-agent`, DCGM exporters) and collector containers running at or above 80% of their CPU limit via `pods.metrics.k8s.io`.                                                                                                                                                                                                                                                                                                                                         | Expiry and rotation checks; cluster-level log and metric ingestion-gap detection when telemetry stops arriving.                                                                                             |
| Usage                                   | `leeway-watch` (`agents/platform/scripts/leeway_watch.py`): a daily `leeway report` sweep that relays leeway's topology findings (`leeway.contract_violated`, `leeway.placement_drift`, `leeway.domain_unavailable`) and ComputeClass priority-rank findings (`leeway.rank_wedged`, `leeway.rank_degraded`, `leeway.rank_no_migration`, `leeway.rank_tier_unused`) with leeway's `suspectedCause` and the single-zone share of running replicas. Several other usage checks need a metrics source the audits currently forbid, and the obtainability SOP records HPA-at-maximum, VPA right-sizing, and historical Prometheus/GMP or Cloud Monitoring queries over general application workloads as dropped for that reason. | Per-family utilization baselines, autoscaler and scaling health beyond ComputeClass rank findings, workload health trends, control-plane load, accelerator utilization — and the metrics source they need.  |
| Costs                                   | `fleet-wide-cost-analysis` (`agents/platform/governance/fleet_wide_cost_analysis_sop.md`): over-request, orphaned volumes and disks, unconsumed claims, idle addresses, orphaned load balancers, under-allocated pools, scale-down blockers, terminal pods, idle namespaces. `gce-compute-fleet-audit` reports orphaned snapshots; `gcp-networking-fabric-audit` reports Cloud NAT saturation.                                                                                                                                                                                                                                                                                                                              | Committed-use coverage, Spot-share drift and machine-generation cost; cost anomaly attribution; cross-zone and cross-region traffic; observability spend; storage tiering against measured use; chargeback. |

## The problem, in one paragraph

A dashboard averaged over hundreds of clusters hides the one cluster that is in trouble. Nobody
watches any single cluster family or region closely, so a problem confined to one of them is found
when it becomes an outage rather than before. That is not hypothetical: the team this came from
lost a region to **zonal skew** — pods quietly piling into one zone of a region instead of
spreading across three — which nobody saw until the zone had a bad day. This document lists the
checks an agent should run on a schedule so that kind of problem is reported while it is still
boring.

The checks are **read-only**: they look and report, never change a cluster.

## How the findings are shaped

Three rules apply to every check below, and they are what make the output usable rather than
another dashboard:

- **Report per cluster family and region, never fleet-wide.** One combined report across dozens of
  multi-tenant clusters is unreadable, and averaging is exactly what hid the problem.
- **Compare a cluster to its siblings, not to an average.** A family is a set of clusters built
  from the same template, so they should look alike. A cluster is interesting when it differs from
  the others in its own family — that is a much sharper signal than "above the fleet mean".
- **Every finding names an owner and a trend.** Who owns it (from the team label) and whether it
  got better or worse since last week. A finding with neither is noise.

The three sections that follow are the operator's own words for what they want watched:
**guardrails** (rules that must hold), **usage** (how the fleet is actually behaving), and
**costs**.

## Guardrails

Rules that are supposed to hold everywhere, and the places they have quietly stopped holding. Where
the Scope table names a job, that job's checks are not repeated here.

- **Tenant isolation.** Namespaces with no ResourceQuota or LimitRange; node-pressure evictions
  concentrated on a few tenants.
- **Security posture.** Images pulled from registries outside the allowlist or without Binary
  Authorization attestation; secrets passed as plain environment variables in any workload.
- **Cluster hardening.** Backup plans missing on clusters holding stateful workloads; an absolute
  rule for a hardening facet the operator requires everywhere, where the cohort comparison would
  stay silent on a uniformly weak fleet.
- **Drift within a family.** A baseline derived per family (by label or naming convention) rather
  than per environment, so a family that is deliberately different is not reported as a fleet of
  drifted clusters; taint drift; add-on version drift.
- **Expiry and rotation.** Cluster CA rotation due; service account keys older than policy
  allows; certificates in Secrets near expiry; Workload Identity bindings pointing at deleted
  service accounts.
- **Telemetry coverage.** A cluster whose logs or metrics stopped arriving is the "issue nobody
  noticed" case in its purest form; report ingestion gaps as findings, not as missing data.
  (OOM-killed, crash-looping, repeatedly restarting, unschedulable, and CPU-throttled in-cluster
  observability collectors are already checked by `obtainability-audit` §3.32–§3.33 in the Scope
  table.)

## Usage

How the fleet is actually being used, and where a family, cluster, or zone has drifted from its
own norm. Most of these need a metrics source — Cloud Monitoring, managed Prometheus, or VPA
recommendations — that the scheduled audits currently do without; the source is part of the
requirement.

- **Zonal and topology balance.** The acute case in this document — the operator's motivating
  outage began as undetected skew — so it does not wait for a weekly report: the daily
  `leeway-watch` job (`agents/platform/scripts/leeway_watch.py`) sweeps pod and node distribution
  per zone per cluster with `leeway report --topology-tier-c-signals` and relays each finding with
  leeway's own cause (`constraint_ignored` for a spread constraint the scheduler could not honour,
  `volume_pinning` for zone-pinned PersistentVolumes, `domain_capacity_shortfall` for a zone out of
  capacity, `taint_exclusion` or `domain_outage` for a cordoned or NotReady zone, and
  `selector_confined` at `info` severity when a `nodeSelector` or required `nodeAffinity` confines a
  workload onto a single-zone node pool) and the single-zone share of running replicas; the
  on-demand `topology-drift` skill confirms which node pool or constraint produced each row before
  recommending a fix. Still to come: the re-evaluation on the event trigger the
  [capability delivery vehicle](capability-delivery-vehicle.md) defines when an autoscaler
  out-of-resources event arrives, cross-zone traffic cost estimation, zonal autoscaler headroom
  (autoscaler maximum against current size per zone), and load-balancer backend distribution per
  zone.
- **Utilization per family.** Requested-versus-used CPU and memory per family, flagging the
  cluster that diverges from its siblings; bin-packing efficiency trend per family; per-namespace
  usage shifts week over week inside multi-tenant clusters.
- **Autoscaler and scheduling health.** Cluster Autoscaler scale-up/scale-down loops beyond the
  priority-rule case capacity already covers; nodes stuck `NotReady` or unregistered; a long tail
  of pending pods with requests nothing can satisfy; HPAs pinned at maximum for days; VPA
  recommendations far below current requests; event-driven scalers in error.
- **Workload health trends.** Restart-count growth per namespace; OOMKilled concentration; image
  pull latency outliers; PersistentVolumeClaims near full; Jobs whose run time is climbing.
- **Control-plane load.** API server latency and error-rate outliers per cluster; etcd
  object-count growth, which thousands of namespaces stress; admission webhook p99; request
  volume by user agent, to catch a controller in a hot loop, beyond the cluster-wide lists
  `obtainability-audit` §3.36 already names where the API server log is on.
- **Accelerator utilization.** GPU and TPU allocation versus measured utilization, and idle
  accelerator nodes held by pending or completed Jobs, where the fleet runs them.

## Costs

Where money leaks, and why a bill moved. The idle-resource, over-request, scale-down-blocker,
orphaned-snapshot and NAT-saturation checks are served today (see Scope).

- **Purchase-model drift.** Committed-use discount coverage per family and region; Spot share
  falling back to on-demand; machine-family generations that are dearer than an equivalent newer
  one.
- **Cost anomaly attribution.** A regional spend jump decomposed into new node pools, Spot to
  on-demand fallback, a raised HPA maximum, cross-region registry pulls, or a drop in
  committed-use coverage. Detection is a dashboard; the attribution across billing, GKE
  configuration, and workload changes is the manual work.
- **Network and egress.** Cross-zone traffic from unbalanced backends; cross-region image pulls;
  external load balancer counts growing faster than workloads.
- **Observability spend.** Cloud Logging and Monitoring ingestion volume per cluster and
  namespace, and the workloads or metric cardinality driving it; at this scale telemetry is a
  line item, and the agent's own footprint belongs in the same report.
- **Storage tiering.** Disk types and sizes against measured IOPS and fill level; backups past
  retention; regional disks where zonal would do.
- **Chargeback.** Namespace-level cost allocation drift inside multi-tenant clusters, and tenants
  whose allocated share no longer matches their quota or label.

## How it is delivered

These checks are one audit capability on the
[capability delivery vehicle](capability-delivery-vehicle.md), which gives them five properties
that are not built here: it **ships with the agent**; it **runs on a schedule**, one job per
section at its own cadence; it can be **asked for in chat** at any time, for the whole fleet or
one family or region; its criteria are **customizable**, held apart from the procedure so an
operator can change a threshold by agreeing the edit with the agent; and it is **self-learning**,
refining those criteria from what the operator says, within limits the operator sets.

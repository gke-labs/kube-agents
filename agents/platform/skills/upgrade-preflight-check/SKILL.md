---
name: upgrade-preflight-check
description: Run GKE upgrade preflight checks via the GKE OneMCP `run_preflight_check` tool for one or more clusters (or a specific node pool), verify returned findings against live cluster workloads, report actionable upgrade blockers and remediation steps, and (on interactive requests when asked) hand off verified declarative fixes to `submit-suggestion` for GitOps PR review. Separate from `gke-upgrades` and `fleet-upgrade-verification`; never mutates live clusters or initiates upgrades.
---

# GKE Upgrade Preflight Check

Run server-side GKE upgrade preflight checks (`run_preflight_check` on the `gke` MCP server) to surface known issues and upgrade compatibility risks for a cluster or node pool before an upgrade. Use this skill when a user asks to run preflight checks, check known upgrade issues for a cluster/node pool, or from the scheduled `upgrade-preflight-check` cron job.

This skill is read-only and standalone: it does not replace `fleet-upgrade-verification` (version skew, PDBs, webhooks, API deprecations) or `gke-upgrades` (upgrade runbooks and planning). Never upgrade a cluster or apply live mutations from this skill.

## Steps

1. **Resolve target clusters and scope**
   - If the user named a cluster (or node pool), confirm its project, location, and resource name.
   - If running across the fleet (or no cluster was named), call the `platform_control` `fleet_scope` tool first to get the declared projects, `excluded_clusters`, and any `unread` projects. Then discover clusters in each readable project using the `gke` MCP `list_clusters` tool (`parent: projects/{PROJECT}/locations/-`), skipping any cluster in `excluded_clusters` and noting any `unread` projects in the report.
   - Do not run preflight checks for downgrade targets or when the requested `targetGKEVersion` equals the cluster's current version; inform the user instead.

2. **Invoke `run_preflight_check` on the `gke` MCP server**
   - Call `run_preflight_check` for each target resource:
     - `name`:
       - Cluster: `projects/{PROJECT}/locations/{LOCATION}/clusters/{CLUSTER}`
       - Single node pool: `projects/{PROJECT}/locations/{LOCATION}/clusters/{CLUSTER}/nodePools/{POOL}`
     - `scope` (optional):
       - `PREFLIGHT_SCOPE_CLUSTER` (default when `name` is a cluster)
       - `PREFLIGHT_SCOPE_CONTROL_PLANE`
       - `PREFLIGHT_SCOPE_ALL_NODE_POOLS`
       - `PREFLIGHT_SCOPE_NODE_POOL` (use when `name` is a node pool)
     - `targetGKEVersion` (optional): pass only when the user specified a target GKE version (for example, `1.32.2-gke.1000000`). Omit it to let GKE evaluate the cluster's next recommended upgrade target.
   - If `run_preflight_check` is unavailable or returns an error (such as method not found, permission denied, or transient backend failure), report the exact error clearly and stop — never invent findings.

3. **Verify findings against live cluster state (read-only)**
   - For each issue returned in `issues`, inspect `severity`, `title`, `description`, `remediation`, `affectedResource`, `affectedComponents`, and (when populated) `agentPrompt`.
   - Verify **both** cluster/node-pool configuration (accelerators such as GPUs/TPUs, machine types, node OS, release channel, enabled addons via `get_cluster`) **and** workload features, sidecars, CSI drivers, annotations, or Kubernetes resources (via `get_k8s_resource`, `describe_k8s_resource`). If falling back to `kubectl`, first fetch a per-target kubeconfig under `${HERMES_HOME:-/opt/data}/.kubeconfigs/` and pass `--kubeconfig` (never run bare `kubectl` against the default context) so you confirm which concrete nodes or workloads are affected and filter out false positives.
   - If the cluster lacks the affected hardware, addon, or workload (for example, a GPU-only known issue on a CPU-only cluster), mark the finding **not applicable**. If live verification cannot be run, mark it **unverified**. Never open a remediation PR for findings that are not applicable or unverified.
   - Deduplicate repeated findings across node pools when they point to the same underlying issue and remediation.

4. **Propose a GitOps remediation PR when requested (interactive runs only)**
   - On an **interactive** request where the user explicitly asked to fix or open a PR for preflight findings, for any **verified, applicable** finding that has a clear declarative manifest or configuration fix in an **existing** file in a managed GitOps repository (and is not already tracked by an open remediation PR), hand off to `submit-suggestion` to open a pull request for human review. Check existing open PRs first so you never open duplicate PRs, never edit files outside the managed GitOps repository (if the manifest lives in an external/context repo, cite the repo/file/diff in the report without opening a PR), and never fabricate a brand-new cluster definition (such as a new Config Connector `ContainerCluster` or Terraform cluster resource) from scratch when the cluster is not already managed in the repo.
   - Before proposing any GKE version change in a PR, verify that the target version is a valid single-minor (or same-minor) sequential upgrade from the cluster's current version and is listed in `validVersions` for the cluster's release channel. Never blindly copy a "fixed in X.Y.Z" version from remediation prose, never skip minor versions (for example, `1.33` → `1.35`), and never use creation-only fields (such as Config Connector `minMasterVersion`) to upgrade an existing cluster.
   - On a **scheduled `upgrade-preflight-check` cron run**, do **not** open a `submit-suggestion` pull request (per `SOUL.md`, scheduled jobs report findings rather than opening PRs on their own judgment). Report the verified finding and recommended declarative fix directly in the post so a human can decide whether to act on it.
   - If the user only asked to check or diagnose (without asking for a PR), or if the finding is not applicable/unverified, has no existing declarative manifest fix, or no managed GitOps repo is configured, skip PR creation and explain why directly in the report.

5. **Present the report**
   - Group findings by cluster and severity (`SEVERITY_CRITICAL`, `SEVERITY_WARNING`, `SEVERITY_INFO`).
   - For each finding, include:
     - Target resource and evaluated target version.
     - Severity and short summary of the issue.
     - Verification result (which live workloads/resources matched, or note if verification could not be run).
     - Concrete remediation steps from `remediation` (and `agentPrompt` if present), plus the remediation PR link if one was opened or already exists.
   - If `issues` is empty for every checked cluster:
     - On an interactive request, state clearly that `run_preflight_check` returned no preflight issues for the evaluated cluster(s) and target version(s).
     - On a scheduled cron run, emit `[SILENT]` so clean scheduled runs do not post noise to chat.

## Red Lines

- Never mutate live cluster state or trigger a GKE upgrade directly; all declarative remediations go through `submit-suggestion` as pull requests for human review.
- Never open a PR — even when a user explicitly asks to "open a fix" — if the finding is not applicable to the cluster's actual nodes/workloads, could not be verified, has no existing declarative manifest in the managed GitOps repository, or proposes an invalid or multi-minor GKE version jump.
- Never open duplicate PRs for a finding that already has an open remediation PR.
- Never fabricate known issues, versions, or workarounds when `run_preflight_check` returns an error or empty results.

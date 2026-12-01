---
title: Autonomy pilot runbook
description: Enable Earned Autonomy and the Autonomy dial for a phased pilot, from practice mode with zero unattended merges to automated merges in non-production environments.
sidebar:
  order: 11
---

All Earned Autonomy switches ship `off` by default. This runbook walks through enabling them for a phased pilot. Start in **Phase 1** (Trusted Propose with `practice` mode and zero unattended merges), validate the signals on real pull requests, and move to **Phase 2** (`KUBEAGENTS_AUTOMERGE=on`) only when your repository and merge pipeline are ready.

## Prerequisites

Confirm these four items before turning on the switches:

- **Flat rendered Kubernetes YAML.** Deterministic pull request risk classification inspects rendered Kubernetes manifests. Unrendered Helm charts (`values.yaml`), Kustomize overlays, and Terraform files post an `unsupported` `kube-agents/risk` commit status and stay human-reviewed.
- **Supported GitOps reconciler.** Post-merge sync verification reads in-cluster Argo CD `Application` resources (including those from an `ApplicationSet` targeting the local cluster), Flux `Kustomization` and `HelmRelease` resources backed by a `GitRepository`, and Config Sync `RootSync` or `RepoSync` (Git source). `HelmRelease` checks require read access to `helmreleases`. Non-Git `HelmRepository` and OCI sources, and remote-cluster Argo CD `Application` resources, report `unknown` for post-merge sync checks.
- **Environment mapping and isolation.** Label each GKE cluster with `environment` (or fallback `env`, `stage`, or `tier`), or declare `environments:` path and branch bindings in `.kube-agents/automation.yaml`. Keep `dev` and `test` synced paths isolated from `staging` and `prod` so a non-production rule cannot reach production through a shared directory.
- **Slack on the A2A gateway with Home tab enabled.** Every current install routes Slack through the A2A gateway (the former `spec.mode: next` path; `spec.mode` is deprecated). Confirm your Slack app manifest enables `features.app_home.home_tab_enabled: true`, subscribes to `app_home_opened`, and has interactivity turned on ([Slack app setup](/kube-agents/install/slack-app/#for-the-a2a-gateway)). If `allowedUsers` is empty, the Home tab also requires the `users:read` scope. Apps migrated from the older Hermes Slack listener must drop `features.slash_commands` and add the Home tab settings ([Moving an app made for the Hermes listener](/kube-agents/install/slack-app/#moving-an-app-made-for-the-hermes-listener)).

## Switches and supporting settings

Configure all switches in `platformAgent.deployment.env` (Helm or Terraform) or `spec.deployment.env` (standalone `PlatformAgent` CR). Changing `KUBEAGENTS_DIAL`, `KUBEAGENTS_POST_MERGE_CHECK`, or `KUBEAGENTS_AUTOMERGE` rolls the agent, sandbox, and credential-broker Pods. `KUBEAGENTS_AUTOMERGE_MAX_RISK` and `GKE_PROJECTS` apply to the credential-broker Pod, and `KUBEAGENTS_DIAL_ADMINS` applies to the agent Pod.

| Variable                        | Default  | Phase 1 value | Phase 2 value     | Purpose                                                                                                                                                   |
| ------------------------------- | -------- | ------------- | ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `KUBEAGENTS_DIAL`               | `off`    | `on`          | `on`              | Shows the Autonomy dial on the Slack Home tab and lets the dial bound broker writes.                                                                      |
| `KUBEAGENTS_POST_MERGE_CHECK`   | `off`    | `report`      | `report`          | Verifies merged `no-pdb` fixes against the reconciler and cluster, and comments the result on the pull request.                                           |
| `KUBEAGENTS_AUTOMERGE`          | `off`    | `practice`    | `on`              | Reads `.kube-agents/automation.yaml` and marks qualifying pull requests (`kube-agents:would-auto-merge` in `practice`, `kube-agents:auto-merge` in `on`). |
| `KUBEAGENTS_AUTOMERGE_MAX_RISK` | `off`    | `low` (opt.)  | `low` or `medium` | Optional install ceiling for `max_risk` rules in `dev` or `test`. Unset or `off` disables risk-tier auto-merge even when `on` is set.                     |
| `KUBEAGENTS_DIAL_ADMINS`        | _(none)_ | Member IDs    | Member IDs        | Comma-separated Slack member IDs (`U…` or `W…`) allowed to change the dial or toggle per-kind auto-merge.                                                 |
| `GKE_PROJECTS`                  | _(none)_ | Project IDs   | Project IDs       | Optional comma-separated GCP project IDs for multi-project fleets when resolving `clusters/<cluster>/` environment labels.                                |

`KUBEAGENTS_DIAL_ADMINS` accepts Slack member IDs only; emails and display names never match. When unset, the dial panel is read-only for everyone.

`GKE_PROJECTS` is separate from `spec.scope.projects` and replaces `GKE_PROJECT_ID` when set, so include the management project if it holds target clusters. The credential broker's service account must be able to list clusters in every listed project, or environment resolution fails closed.

## Phase 1: Trusted Propose and `practice` mode

In Phase 1, kube-agents proposes fixes as pull requests, classifies risk on every broker-opened pull request, verifies merged `no-pdb` fixes, and marks qualifying pull requests with `kube-agents:would-auto-merge`. Nothing merges unattended.

### 1. Configure the install switches

On an `install.sh` install, merge the entries into `TF_VAR_extra_helm_values` in `install.env` and run `./upgrade.sh --upgrade-mode=full` ([Operator settings](/kube-agents/install/quickstart-gke/#operator-settings)):

```bash
TF_VAR_extra_helm_values='{platformAgent={deployment={env=[
  {name="KUBEAGENTS_DIAL",value="on"},
  {name="KUBEAGENTS_DIAL_ADMINS",value="U0123ABCD,U0456EFGH"},
  {name="KUBEAGENTS_POST_MERGE_CHECK",value="report"},
  {name="KUBEAGENTS_AUTOMERGE",value="practice"},
  {name="KUBEAGENTS_AUTOMERGE_MAX_RISK",value="low"},
  {name="GKE_PROJECTS",value="dev-fleet-project,prod-fleet-project"}
]}}}'
```

On a Helm install, set the same list under `platformAgent.deployment.env`:

```yaml
platformAgent:
  deployment:
    env:
      - name: KUBEAGENTS_DIAL
        value: "on"
      - name: KUBEAGENTS_DIAL_ADMINS
        value: "U0123ABCD,U0456EFGH"
      - name: KUBEAGENTS_POST_MERGE_CHECK
        value: "report"
      - name: KUBEAGENTS_AUTOMERGE
        value: "practice"
      - name: KUBEAGENTS_AUTOMERGE_MAX_RISK
        value: "low"
      - name: GKE_PROJECTS
        value: "dev-fleet-project,prod-fleet-project"
```

Omit `KUBEAGENTS_AUTOMERGE_MAX_RISK` if you only want to pilot recipe-based `no-pdb` fixes. Omit `GKE_PROJECTS` on a single-project install.

### 2. Add `.kube-agents/automation.yaml`

Create `.kube-agents/automation.yaml` on your GitOps repository's base branch and protect `.kube-agents/` with a `CODEOWNERS` entry so every edit requires human review ([Automation rules file](/kube-agents/reference/automation-rules/)).

```yaml
version: 1
automerge:
  allow:
    - fix: no-pdb
      environments: [dev]
    - max_risk: low
      environments: [dev, test]
  deny:
    - fix: "*"
      environments: [prod]
```

If your repository organizes manifests by directory or branch rather than `clusters/<cluster>/`, add a top-level `environments` mapping ([The environment of a fix](/kube-agents/reference/automation-rules/#the-environment-of-a-fix)).

### 3. Keep the dial at Propose fixes

Open the app's **Home** tab in Slack. The **Autonomy dial** panel appears above the Home channel panel ([The Slack Home tab](/kube-agents/concepts/chatops/#the-slack-home-tab)).

The stored default level is **Propose fixes**. After a credential-broker Pod restart, the broker stays at **Explain** until `session-kv` reports the stored level (reported on startup and every minute). Leave the dial at **Propose fixes** throughout Phase 1.

### 4. Verify and observe

From the shell sandbox Pod (assuming the default `kubeagents-system` namespace and `platform-agent` name), validate `.kube-agents/automation.yaml` and inspect a pull request's deterministic risk classification. When testing a `max_risk` rule inside the sandbox, pass `KUBEAGENTS_AUTOMERGE_MAX_RISK=<level>` inline because that variable is not forwarded to the sandbox Pod:

```bash
kubectl exec -n kubeagents-system platform-agent-shell-0 -c shell -- \
  python3 /opt/defaults/scripts/automation_rules.py <checkout> --fix no-pdb --environment dev

kubectl exec -n kubeagents-system platform-agent-shell-0 -c shell -- \
  python3 /opt/defaults/scripts/vcs_client.py proposal-classify-risk <pr-number> --repo <owner/name> --format summary
```

During Phase 1, observe four signals:

- **Risk labels and commit statuses.** Every broker-opened pull request receives a tamper-proof `risk:*` label (on GitHub and Gitea) and a SHA-bound `kube-agents/risk` commit status citing the base SHA and driving reasons.
- **Practice labels.** Qualifying pull requests receive `kube-agents:would-auto-merge` on GitHub and Gitea. Compare these pull requests against the ones your team reviews and merges.
- **Post-merge verification.** Merged `no-pdb` fix pull requests receive a post-merge comment confirming whether the reconciler applied the change and the workload is healthy.
- **Baseline metrics.** Record your team's merge rate and review time on proposed pull requests before considering unattended merges.

## Phase 2: Unattended auto-merge (`KUBEAGENTS_AUTOMERGE=on`)

kube-agents never merges a pull request itself. Under `KUBEAGENTS_AUTOMERGE=on`, the credential broker signals qualifying pull requests so your own pipeline can merge them:

- **Risk-based (`max_risk`) pull requests** receive a green `kube-agents/auto-merge` commit status on the current head SHA (on all supported forges) plus `kube-agents:auto-merge` on GitHub and Gitea.
- **Recipe (`no-pdb`) pull requests** receive the `kube-agents:auto-merge` label on GitHub and Gitea only (no `kube-agents/auto-merge` commit status).

### Before flipping to `on`

Complete these checks before switching `KUBEAGENTS_AUTOMERGE` from `practice` to `on`:

- **Branch protection and approvals.** GitHub, GitLab, and Bitbucket cannot exempt pull requests from required human approvals by label or path. Use a dedicated zero-approval `dev` or `test` branch or repository gated on CI and the qualifying auto-merge signal.
- **Merge pipeline.** For `max_risk` rules, configure a CI workflow (GitHub Actions or GitLab CI) that merges only when the head SHA carries a green `kube-agents/auto-merge` commit status and the branch is up to date (or queued in a merge queue). Do not merge `max_risk` pull requests on the label alone. For `no-pdb` recipe fixes on GitHub or Gitea, gate on CI plus the `kube-agents:auto-merge` label.
- **Shared-path safety for `max_risk`.** Before enabling `KUBEAGENTS_AUTOMERGE_MAX_RISK` alongside `KUBEAGENTS_AUTOMERGE=on`, verify that no `dev` or `test` synced directory or path glob is shared with a `staging` or `prod` reconciler. Post-merge health verification and automatic step-down currently cover registered fix recipes (`no-pdb`) only, not `max_risk` merges.

### Enable Phase 2

1. Update `KUBEAGENTS_AUTOMERGE` from `practice` to `on` in `platformAgent.deployment.env` and apply the upgrade.
2. In Slack, an admin listed in `KUBEAGENTS_DIAL_ADMINS` selects **Auto-merge proven fixes** on the Home tab's Autonomy dial panel.
3. For recipe fixes such as `no-pdb`, click **Request auto-merge** on the repository row (or merge an allow rule directly in `.kube-agents/automation.yaml`).

If an auto-merged `no-pdb` fix is still broken after merge, kube-agents opens a revert pull request and a step-down pull request that adds a deny rule to `.kube-agents/automation.yaml` ([When an auto-merged fix is still broken](/kube-agents/reference/automation-rules/#when-an-auto-merged-fix-is-still-broken)).

## Reverting or pausing

To stop new auto-merge grants without redeploying, an admin in `KUBEAGENTS_DIAL_ADMINS` moves the Autonomy dial on the Slack Home tab back to **Propose fixes** (or **Explain** to pause all pull requests). The credential broker immediately blocks new grants and removes existing ones when a pull request is re-evaluated. For already-eligible open pull requests that must not merge before re-evaluation, hold or close them or pause your merge workflow.

To turn the switches off permanently, set `KUBEAGENTS_AUTOMERGE` (and optionally `KUBEAGENTS_DIAL` and `KUBEAGENTS_POST_MERGE_CHECK`) back to `off` in `platformAgent.deployment.env` and apply the upgrade.

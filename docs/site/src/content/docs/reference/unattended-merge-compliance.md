---
title: Unattended-merge compliance
description: Compliant GitHub setups for merging qualifying kube-agents fixes without a human reviewer, with a non-prod default and an auditor summary.
sidebar:
  order: 13
---

Enterprise production repositories usually require a non-author approval, and auditors sample that approval as SOC 2, PCI DSS, or SOX change-control evidence. On GitHub, a bot cannot approve its own pull request. Letting qualifying kube-agents fixes merge unattended therefore requires a deliberate repository configuration.

kube-agents never merges a pull request itself. The credential broker evaluates [`.kube-agents/automation.yaml`](/kube-agents/reference/automation-rules/) and signals eligibility; your repository rules and merge pipeline enforce the gate.

## Start in non-prod environments

Enable unattended merges in `dev` and `staging` first before considering production branches. Non-prod environments let your team run `KUBEAGENTS_AUTOMERGE=practice`, compare the broker's labels against what engineers merge, and build clean-merge history without relaxing production change controls.

kube-agents enforces a non-prod default in two places. Risk-based `max_risk` rules in `.kube-agents/automation.yaml` are restricted to dev/test environments (such as `dev`, `test`, `qa`, or `sandbox`); `staging` and `prod` are refused on `max_risk` rules and accept only proven fix recipes such as `no-pdb`. On the autonomy dial, the `Disruption budgets` (`no-pdb`) row's `Request auto-merge` action targets `dev`.

## Compliant GitHub setups

Choose one of two GitHub patterns for branches that require pull request approvals. Both rely on required status checks to block unqualified commits.

### Option A: Ruleset bypass actor

Create two GitHub repository rulesets targeting the branch:

1. A **status-checks ruleset** with no bypass actors that requires your repository CI checks on every pull request.
2. An **approvals ruleset** requiring human review, with a dedicated merge bot GitHub App (or the GitHub App your merge pipeline authenticates as) listed as a bypass actor.

Splitting the rules into two rulesets ensures the bypass actor can bypass only the human approval requirement, never CI checks.

GitHub's native auto-merge button and merge queues still enforce required review counts even for ruleset bypass actors. Under Option A, your merge workflow must call the GitHub merge API directly with the bypass actor's token once CI passes. Before merging, the workflow must also verify the broker's eligibility signal on the current head SHA (`kube-agents/auto-merge` commit status for `max_risk` rules, or `kube-agents:auto-merge` for registered fix recipes such as `no-pdb`). Because the bypass actor can also bypass `CODEOWNERS` on the approvals ruleset, have the merge workflow explicitly refuse pull requests that touch `.kube-agents/`.

Option A avoids operating an approval-only App and works even when `CODEOWNERS` requires human review on the approvals ruleset. The trade-off is that GitHub's audit log records a ruleset bypass rather than a non-author approval, and the bypass actor holds bypass rights across the entire approvals ruleset.

### Option B: Separate approver App

Operate a second, customer-owned GitHub App whose sole job is approving qualifying kube-agents pull requests. When an open pull request authored by kube-agents passes CI and carries the broker's eligibility signal on the current head commit (`kube-agents/auto-merge` for `max_risk` rules, or `kube-agents:auto-merge` for registered fix recipes), the approver App submits an `APPROVE` review.

Because the approver App has a separate identity from the kube-agents App that opened the pull request, GitHub counts its approval toward the required review total. GitHub's native auto-merge and merge queue can then merge the pull request with no ruleset bypass actors.

Option B keeps every ruleset intact and records an explicit non-author approval in the pull request audit trail. The trade-off is that GitHub Apps cannot satisfy `CODEOWNERS` review requirements. Paths touched by unattended fixes must therefore not require code-owner review, while `CODEOWNERS` stays on protected paths such as `.kube-agents/` and production directories. You also operate and secure a second GitHub App.

### Comparing the two options

| Dimension                         | Option A: Ruleset bypass actor            | Option B: Separate approver App                |
| --------------------------------- | ----------------------------------------- | ---------------------------------------------- |
| Audit log record                  | Ruleset bypass event by merge bot         | Non-author `APPROVE` review by approver App    |
| `CODEOWNERS` compatibility        | Works (bypassed by approvals ruleset)     | Blocked on paths requiring code-owner review   |
| GitHub auto-merge and merge queue | Requires direct API merge by bypass actor | Works natively with auto-merge and merge queue |
| Status check enforcement          | Enforced via separate no-bypass ruleset   | Enforced via standard ruleset                  |
| Extra GitHub App to operate       | None if reusing existing merge bot        | Dedicated approver App required                |

## Required status checks as the gate

Under either setup, required status checks on the target branch are the enforcement gate. Put your repository's CI checks (manifest validation, policy checks, and linting) in the branch-wide ruleset so broken YAML never merges on any pull request.

Do not add `kube-agents/auto-merge` or `kube-agents/risk` to a branch-wide no-bypass ruleset on a shared branch where humans also open pull requests. The broker posts `kube-agents/risk` only on kube-agents pull requests (as an informational `success` status carrying the risk verdict in its description), and posts `kube-agents/auto-merge` only on qualifying `max_risk` pull requests. Requiring either branch-wide would block human pull requests, `no-pdb` fixes, and revert or step-down pull requests.

Instead, enforce the broker's gate at the right layer:

- On a shared branch, verify the broker's signal inside your Option A merge workflow or Option B approver App. Require a green `kube-agents/auto-merge` commit status on the head SHA for `max_risk` rules, and `kube-agents:auto-merge` on the verified head SHA for registered fix recipes such as `no-pdb`.
- On a dedicated bot-only `max_risk` branch, you can require `kube-agents/auto-merge` directly in the branch ruleset. Because commit statuses bind to a head SHA, any new push starts without `kube-agents/auto-merge` until the broker re-evaluates it (and the broker strips carried labels before pushing, or posts `pending` on revocation).
- Require branches to be up to date before merging, or use a merge queue, so changes cannot merge against a stale base.

Protect `.kube-agents/automation.yaml` with a `CODEOWNERS` entry requiring human review (see [`examples/gitops-repo/CODEOWNERS.example`](https://github.com/gke-labs/kube-agents/blob/main/examples/gitops-repo/CODEOWNERS.example)), and reject `.kube-agents/` paths in any Option A bypass workflow. That prevents any bot from expanding its own allowlist.

## Auditor summary

You can adapt the following paragraph for SOC 2, PCI DSS, or SOX change-control documentation to describe unattended merges as pre-approved standard changes:

> Qualifying automated Kubernetes remediation pull requests opened by kube-agents are managed as pre-approved standard changes. The permitted fix types (or bounded risk tiers) and target environments are explicitly approved in Git through a human-reviewed pull request to `.kube-agents/automation.yaml`, which is protected by `CODEOWNERS` review requirements. Before signalling a pull request as eligible, kube-agents' isolated credential broker re-runs deterministic safety checks against the exact commit SHA and target environment, and repository branch rules enforce required CI status checks before merge. Registered fix recipes are automatically verified on the cluster after merge; if a fix fails verification, kube-agents opens both a revert pull request and a step-down pull request that adds a deny rule to `.kube-agents/automation.yaml`.

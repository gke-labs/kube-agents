---
title: Automation rules file
description: .kube-agents/automation.yaml, the file in your GitOps repository that says which kube-agents fixes may merge without a human.
sidebar:
  order: 12
  badge: { text: Preview, variant: caution }
---

:::caution[Preview]
This feature is off unless you turn it on, and it can change or be removed in any release. See
[Preview features](/reference/preview-features/).
:::

Earned Autonomy (the Autonomy dial and auto-merge) is off by default, and nothing is marked for an unattended merge until you opt in for the install and for each repository. Human-reviewed pull requests stay the default and are not affected.

`.kube-agents/automation.yaml` in your GitOps repository lists the kinds of kube-agents fix your
pipeline may merge without a human review, and in which environments. Nothing is allowed unless an
allow rule names it, a deny rule beats every allow rule, and a file kube-agents cannot read in full
allows nothing.

kube-agents reads the file only when the install's `KUBEAGENTS_AUTOMERGE` switch is `practice` or
`on`. The switch is an entry in the PlatformAgent's `spec.deployment.env`, and it defaults to `off`
([credential isolation](/reference/credential-isolation/) lists where it reaches). On a
chart, `install.sh` or Terraform install, set it through the chart value
`platformAgent.deployment.env`. On an `install.sh` install, that is a line in `install.env`:

```bash
TF_VAR_extra_helm_values='{platformAgent={deployment={env=[{name="KUBEAGENTS_AUTOMERGE",value="practice"}]}}}'
```

There is one such line for every extra chart value, so merge this entry into one already there
([Operator settings](/install/quickstart-gke/#operator-settings) covers the line and a
hand-driven Terraform or Helm install). A hand edit of the CR can be lost at the next chart apply. With
it off the file is never opened. Adding the file changes nothing until the switch is turned on.
kube-agents never merges a pull request itself: the file is input to your own pipeline's merge
decision.

## Format

```yaml
version: 1
automerge:
  allow:
    - fix: no-pdb
      environments: [dev]
    - max_risk: low
      environments: [test]
    - max_risk: medium
      environments: [dev]
  deny:
    - fix: "*"
      environments: [prod]
```

`version` is required and must be `1`. `automerge` holds two optional lists, `allow` and `deny`. A
file with only `version: 1` is valid and allows nothing.

Each rule has `environments` plus one target selector:

- `fix`: the kind of fix, named by the audit check that finds the problem. The one kind today is
  `no-pdb`, which adds a missing PodDisruptionBudget. A rule naming any other kind refuses the
  whole file.
- `max_risk` (in `allow` rules only): the highest deterministic pull request risk level (`low` or
  `medium`) permitted for unattended auto-merge in `dev` or `test` environments when the change also
  has `disruptiveness: non_disruptive`, `revertability: easy`, `supported: true`, and
  `effective_changes: true`. `high`, `critical`, `unknown`, and `*` are refused in `allow` rules.
  Non-dev environments such as `staging` and `prod` are refused on `max_risk` rules and require
  proven `fix` recipes.
- `risk` (in `deny` rules only): denies risk-based auto-merge at or above that risk level (`low`,
  `medium`, `high`, `critical`, or `*`). A `deny` rule with `fix: "*"` denies both recipe fixes and
  risk-based rules in those environments.
- `reason` (in `deny` rules only): denies risk-based auto-merge for pull requests carrying a
  specific uppercase classifier reason code (such as `REPLICA_COUNT_CHANGE`) without disabling the
  entire risk tier.
- `environments`: a non-empty list of environment names, written as GKE label values (lowercase
  letters, digits, `_` and `-`, at most 63 characters).

`*` matches every fix, risk level, or environment, in deny rules only. An allow rule must name its
fix or `max_risk` level and its environments, so a new kind of fix, or a new environment, never
merges unattended because of a rule written before it existed.

Risk-based auto-merge stays off by default even when `KUBEAGENTS_AUTOMERGE` is `on` for `no-pdb`.
An install admin must set `KUBEAGENTS_AUTOMERGE_MAX_RISK` to `low` or `medium` to opt in (`off` or unset disables it).
`max_risk` rules obey the Autonomy dial's top-level Auto-merge ceiling.
When `KUBEAGENTS_POST_MERGE_CHECK` is enabled, non-recipe pull requests under `clusters/<cluster>/` are tracked as `risk:pending`, classified on merge from broker-verified `proposal-classify-risk`, and verified as `verified_healthy` after reconciler apply and health-window checks. If an auto-merged workload does not stay healthy, kube-agents opens a step-down pull request with a `reason:` deny rule.
Run `KUBEAGENTS_AUTOMERGE=practice` in `dev` or `test` before turning `on`.

The credential broker computes `risk:low`, `risk:medium`, `risk:high`, `risk:critical`, or `risk:unknown` labels on GitHub and Gitea; callers cannot modify any `risk:*` label.
Unrendered Helm, Kustomize, or Terraform changes record an `unsupported` `kube-agents/risk` commit status without adding a `risk:unknown` label.

## The environment of a fix

For changes under `clusters/<cluster>/`, kube-agents resolves the cluster across `GKE_PROJECT_ID` (or comma-separated `GKE_PROJECTS`) and reads its `environment` resource label. When that label is not
set, kube-agents reads `env`, then `stage`, then `tier`, the same keys the fleet-drift audit groups
clusters by. The value is compared exactly as written: fleet drift reads `production` as `prod`,
this file does not, so a rule names the label value your clusters carry. A cluster with none of
these labels has no environment, and no rule matches it.

For repositories organized by directory or branch rather than `clusters/<cluster>/`, declare an optional top-level `environments` mapping:

```yaml
environments:
  dev:
    paths: ["envs/dev/**", "apps/*/envs/dev/**"]
    branches: [main]
```

Every changed file in the pull request must match at least one glob in `paths` (and target a branch in `branches` when set). If zero or multiple declared environments match, evaluation fails closed. Before granting `max_risk` auto-merge, the broker checks every in-scope cluster's GitOps reconcilers (Argo CD `Application`, Flux `Kustomization`, Config Sync `RootSync` and `RepoSync`). Auto-merge is refused if any reconciler outside the resolved cluster or environment syncs a changed path, targets an external cluster, or cannot be read.

## How a fix is decided

1. The switch is `off`: not allowed. The file is not read.
2. The file is absent: not allowed.
3. The file is refused: not allowed. See the next section.
4. No single environment can be verified from `clusters/<cluster>/` resource labels or from a declared `environments` entry: not allowed.
5. For risk-based rules (`max_risk`), the credential broker classifies the pull request from git
   across four orthogonal axes before consulting allow/deny rules:
   - `risk_level`: `low | medium | high | critical | unknown` (only `low` or `medium` can qualify,
     capped by `KUBEAGENTS_AUTOMERGE_MAX_RISK`, which must be `low` or `medium`).
   - `blast_radius`: `low | medium | high | critical | unknown`.
   - `revertability`: `easy | moderate | difficult | irreversible | unknown` (auto-merge requires
     `easy`).
   - `disruptiveness`: `non_disruptive | disruptive | destructive | unknown` (auto-merge requires
     `non_disruptive`).
     Auto-merge also requires `supported: true`, `effective_changes: true`, and `stale_base: false`
     (if the base branch modified any of the same files since the pull request branched, a rebase is
     required). Registered fix-recipe pull requests (both added and edited manifests, such as `no-pdb`) are always evaluated under their recipe rule and live cluster safety checks, never via `max_risk`.
6. A deny rule matches the fix, risk level, or reason code and the environment: not allowed.
7. An allow rule matches the fix or `max_risk` threshold and the environment: allowed.
8. Otherwise: not allowed.

## When the file is refused

Any one of these refuses the whole file, never just the rule it is in, so a misspelt key or fix
kind in a deny rule cannot leave the allow rules beside it in force. A misspelt environment name
cannot be caught this way: it is a valid label value that matches no cluster.

- It is not YAML, is larger than 64 KiB, or is not UTF-8.
- `.kube-agents` or the file is a symbolic link.
- `version` is missing or is not the number `1`.
- A key is unknown or appears twice, at any level. YAML merge keys (`<<`) are not supported.
- A rule is missing `environments`, omits a selector (`fix` or `max_risk` in `allow`; `fix`, `risk`,
  or `reason` in `deny`), or sets more than one selector on the same rule.
- A rule names an unknown fix kind or invalid risk level, has an environment that is not a label
  value, sets `max_risk` on a non-dev/test environment (such as `staging` or `prod`), or uses `*`
  inside an `allow` rule.
- An `environments` entry omits both `paths` and `branches`, or contains an invalid relative glob or branch name.

## The auto-merge labels

With the switch `practice` or `on`, each time the fleet audit opens or refreshes a pull request for a
`no-pdb` fix, kube-agents' credential broker judges it. A pull request from the branch
`platform-agent/schedule` or one below it, the branches kept for scheduled work, gets no label, and
neither does one whose head branch the forge does not name. For each other pull request, when all
of these hold it adds a label, `kube-agents:would-auto-merge` under `practice` and
`kube-agents:auto-merge` under `on`:

1. The pull request is open and was opened by kube-agents.
2. It adds one file and changes nothing else, and that file is, byte for byte, the
   PodDisruptionBudget the audit generates: `maxUnavailable: 1` over the workload's own selector. The
   file sits in its cluster's own directory, `clusters/<cluster>/`, as in the reference layout.
3. The pull request targets the repository's base branch, and this file, read from that branch,
   allows `no-pdb` in the cluster's environment.
4. The cluster, read at that moment, passes three safety checks. The workload has at least two
   replicas and all of them are Ready. No other PodDisruptionBudget selects its pods or has the new
   one's name. The new budget's selector is the workload's live selector and selects no other
   workload's pods.
5. No `active` or `proposed` Decision Memory guard on the base branch reports a `warn` or `block`
   finding on the changed files, and the Decision Memory guard check itself succeeds.

For general GitOps pull requests opened by kube-agents (`proposal-create`) or updated via `publish`,
the broker also runs deterministic git risk classification (`proposal-risk-label`):

1. The pull request is open, originates from the managed repository (not a fork), was opened by
   kube-agents, and targets the repository's base branch at a verified head commit SHA.
2. The broker applies the computed `risk:low`, `risk:medium`, `risk:high`, `risk:critical`, or
   `risk:unknown` label, removes any stale `risk:*` label, and posts a `kube-agents/risk` commit status
   on the head SHA citing the base SHA and reason codes.
3. The broker checks `KUBEAGENTS_AUTOMERGE_MAX_RISK` (`low` or `medium`) and `.kube-agents/automation.yaml`
   on the base branch for a matching `max_risk` rule in the verified cluster environment. It also requires
   `disruptiveness: non_disruptive`, `revertability: easy`, `supported: true`, `effective_changes: true`,
   and `stale_base: false`. No GitOps reconciler outside the resolved cluster or environment may sync
   the changed paths, and no `active` or `proposed` Decision Memory `warn`/`block` finding (or
   guard-check error) may match the changed files. When all hold, it records a green
   `kube-agents/auto-merge` commit status on the head SHA (`on`) and applies
   `kube-agents:would-auto-merge` (`practice`) or `kube-agents:auto-merge` (`on`, when the autonomy
   dial allows auto-merge). A pull request from `platform-agent/schedule` or a branch below it, or
   one whose head branch the forge does not name, gets its `risk:` label and neither of these.

   If a Decision Memory finding or guard-check error holds back an eligible pull request under `on`,
   the pull request still opens without an auto-merge label. A finding posts a `pending`
   `kube-agents/auto-merge` commit status naming the finding ID so a human verifies it before merge.
   A guard-check error posts the fixed hold text (`Decision Memory guard check failed; auto-merge held for human review`) without a finding ID.

   Single-resource, version-only bumps of the official `kube-agents` OCI Helm chart (`KUBE_AGENTS_VERSION_BUMP`) stay `risk:medium`, `disruptive`, and `moderate` revertability statically because upgrading restarts the gateway, broker, and sandbox. Pre-`1.0.0` minor bumps, major bumps, downgrades, and `0.54.0` NATS step-up crossings keep standard reconciler risk. The broker lowers a bump to `risk:low` for `.kube-agents/automation.yaml` only when `verify_bump` finds a complete, clean release range (no breaking changes, affected OpenVEX entries, or target known issues), the path is not escalated, and every pre-merge checklist item is checked. Refused or unverified bumps are labeled `risk:high`.

A pull request that carries a label and no longer qualifies loses it when re-evaluated, which
includes after the switch is turned back to `off` or if a pull request is retargeted. A change of
switch value swaps one label for the other. While the autonomy dial is below Auto-merge, or
[draft mode](/reference/security-and-iam/#draft-mode) is on, `kube-agents:auto-merge`
is held back and a carried one comes off. The broker reads all of this
itself, verifies the head commit SHA before and after applying labels, and refuses any caller request
to add, remove, or create `kube-agents:*` auto-merge or `risk:*` labels.

A green `kube-agents/auto-merge` commit status on the current head of a pull request that no longer
qualifies is set to pending when it is next re-evaluated, label or no label.

Before pushing a new commit in `publish`, the broker strips carried `risk:*` and auto-merge labels,
then re-evaluates the pushed head SHA. For `max_risk` pull requests, your auto-merge pipeline should require the green
`kube-agents/auto-merge` commit status on the current head SHA (plus up-to-date base branches or a merge
queue), rather than merging on the `kube-agents:auto-merge` label alone. A `no-pdb` recipe pull request
gets the label and never a green `kube-agents/auto-merge` status, so gate it on the label and CI.

GitHub, GitLab, and Bitbucket branch protection cannot exempt pull requests from required human approvals by path or label. GitHub auto-merge and merge queues also enforce required review counts even for ruleset bypass actors. Unattended `max_risk` auto-merge therefore requires a dedicated zero-approval `dev` or `test` branch or repository gated on CI and the `kube-agents/auto-merge` commit status.

Commit statuses (`kube-agents/risk` and `kube-agents/auto-merge`) are posted on GitHub, Gitea, GitLab, Bitbucket Cloud, Bitbucket Data Center, and Azure DevOps. Pull request labels are applied only on GitHub and Gitea. Bitbucket and Azure DevOps have no broker-managed labels, and on GitLab a `/label` line in a comment or a description sets a
label, so no label there is kube-agents' alone. Under `practice` the label is the only signal kube-agents grants:
compare the pull requests that carry it with the ones your team merged. Under `on` your pipeline may
merge a `max_risk` pull request whose head SHA carries a green `kube-agents/auto-merge` commit status, and a `no-pdb` pull request that carries `kube-agents:auto-merge`. kube-agents merges nothing in either
mode.

## Unattended merge checks

When an install admin requests auto-merge from the autonomy dial, and periodically while a rule is on, kube-agents checks whether the target branch can merge pull requests unattended:

- It inspects workflow and CI files in the repository (`.github/workflows/*.{yml,yaml}`, `.gitlab-ci.yml`, `.gitlab/**/*.{yml,yaml}`) for a job referencing `kube-agents:auto-merge` or `kube-agents/auto-merge`.
- On GitHub, it reads the repository's auto-merge setting, classic branch protection, and active branch rulesets to check required approvals, `CODEOWNERS` reviews, and bypass actors.

Reading classic branch protection on GitHub requires `Administration: read`. A stock kube-agents installation keeps only `Contents`, `Pull requests`, and `Issues` (plus GitHub's automatic `Metadata: read`) so upgrades do not fail with HTTP 422 on unapproved permissions. Auto-merge settings, active branch rulesets (required approvals and `CODEOWNERS`), unprotected branches, and repository workflows all work with stock permissions.

On a protected branch without `Administration: read`, kube-agents shows `Could not verify unattended merge` on the dial row and rules pull request while still checking workflows and active rulesets. GitHub also strips ruleset `bypass_actors` from read-only tokens, so kube-agents omits the bypass hint unless write access returns it. Granting `Administration: read` to both the GitHub App and the token-minter scope policy enables classic branch-protection reads.

## When an auto-merged fix is still broken

A fix that carries the `kube-agents:auto-merge` label merged without a human review. When it has
merged and kube-agents' after-merge check finds the problem still there, it opens pull requests
against the branch the fix merged into, and comments once on the fix to link them:

- `platform-agent/revert-<number>` undoes the fix's changes, whether it merged as a merge commit, a
  squash or a rebase. The label decides this, so turning the switch off after a bad auto-merge still
  gets the revert.
- With the switch `on`, `platform-agent/automerge-step-down-<number>` adds a deny rule for that kind
  of fix (or a `reason: <REASON_CODE>` deny rule for a risk-gated change) in that environment to
  this file. It edits the file in place and keeps everything else you wrote; in a block-style file a
  comment above the rule names the fix. Delete the rule later to allow those changes again. Under
  `off` or `practice` nothing else merges unattended, so no rule is proposed and the comment says so.

Both go through your normal review; kube-agents merges neither. Until the rules change merges, fixes
of that kind can still merge on their own. A fix a person merged gets only the after-merge report.

When one of the two cannot be made, the comment says why and the other still opens. The revert is
skipped when the fix's changes no longer undo cleanly, for example because someone already reverted
it. The rules change is skipped when the file is absent or refused on that branch, already denies
that kind there, or is laid out in a way kube-agents cannot add a rule to.

A failure that persists
is tried again on later runs, five attempts in all; then kube-agents comments once on the fix with what did and did not
open, and stops. A run the forge refuses for its rate limit is not one of the five: kube-agents tries
again on the next run, until the outcome is one day old.

## GitLab CI auto-merge example

On GitLab, kube-agents posts `kube-agents/risk` and `kube-agents/auto-merge` commit statuses for qualifying `max_risk` merge requests, and never applies `kube-agents:auto-merge` labels (because `/label` quick actions are not broker-exclusive). Earned fix recipes such as `no-pdb` rely on the `kube-agents:auto-merge` label and remain human-reviewed on GitLab.

Use [`docs/samples/gitlab-ci-automerge.yml`](https://github.com/gke-labs/kube-agents/blob/main/docs/samples/gitlab-ci-automerge.yml) via an external protected CI configuration (or Pipeline Execution Policy) on a dedicated zero-approval `dev` or `test` GitLab project using fast-forward or semi-linear merges (or Merge Trains). The sample verifies the live merge request head SHA and up-to-date target branch base SHA, and confirms the latest `kube-agents/auto-merge` commit status by kube-agents' token user is `success`. It also checks commit authorship, refuses `.kube-agents/` and GitLab CI file changes, and calls the GitLab merge API pinned to that SHA with a separate scoped Project Access Token. See [Auto-merge pipeline](/install/gitlab/#auto-merge-pipeline) for the required GitLab CI/CD variables and version notes.

## Check a file or classify a pull request

In the install's shell sandbox (the `<name>-shell` Pod), where the agent's checkouts live:

```bash
# Check a recipe fix rule:
python3 /opt/defaults/scripts/automation_rules.py <checkout> --fix no-pdb --environment dev

# Check a risk-based rule across risk_level, disruptiveness, and revertability:
KUBEAGENTS_AUTOMERGE_MAX_RISK=low python3 /opt/defaults/scripts/automation_rules.py <checkout> \
  --risk low --disruptiveness non_disruptive --revertability easy --environment test

# Deterministically classify an open or merged pull request via the credential broker (read-only):
python3 /opt/defaults/scripts/vcs_client.py proposal-classify-risk <number> --repo <owner/name> --format summary
```

`automation_rules.py` prints the parsed rules, the reason a file was refused, and the decision for
the fix or risk evaluation and environment given, as JSON. It exits 1 when the file is refused. With
the switch `off` it reports `switch-off` without reading the file. `vcs_client.py proposal-classify-risk`
returns the full 4-axis classification (`risk_level`, `blast_radius`, `revertability`,
`disruptiveness`), `risk_label`, driving `reasons`, and `automerge` eligibility as JSON (default) or
as a concise multi-line summary (`--format summary`).

The parser is
[`agents/platform/scripts/automation_rules.py`](https://github.com/gke-labs/kube-agents/blob/main/agents/platform/scripts/automation_rules.py),
the reference repository layout carries an
[example file](https://github.com/gke-labs/kube-agents/blob/main/examples/gitops-repo/.kube-agents/automation.yaml),
and the [Autonomy pilot runbook](/deploy/autonomy-pilot/) walks through enabling the switches in phases.

Protect the file the way the reference layout protects all of `.kube-agents/`: a CODEOWNERS entry
that requires a human review for every change to it (`examples/gitops-repo/CODEOWNERS.example`).

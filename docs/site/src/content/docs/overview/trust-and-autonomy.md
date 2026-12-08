---
title: Trust, security, and autonomy
description: Read-only cluster boundaries, hands-on failure tests in devops-bench, two-layer memory with deterministic pre-push checks, and the graduated autonomy model.
---

Trusting an operations agent with a production fleet requires enforced boundaries, repeatable testing, and human approval. kube-agents is designed around four layers: enforced isolation defaults, hands-on failure evaluations, curated memory, and graduated autonomy.

## 1. Read-only by default, human-in-the-loop GitOps

- **Workload Identity, no static cluster keys.** Runs under Google Cloud IAM Workload Identity using short-lived tokens.
- **Wire-level read-only Kubernetes access by default.** Configured with read-only cluster roles and fronted by `k8s-api-proxy`, which blocks mutating verbs and redacts `Secret` values before the agent sees them.
- **Credentialless shell sandbox.** Model-authored commands run inside a gVisor-sandboxed pod that holds no API keys or Git tokens. An isolated Envoy credential broker injects short-lived Cloud KMS-signed GitHub App tokens (or scoped forge access tokens) at the network boundary.
- **GitOps pull requests for proposed changes.** Proposed fixes arrive as peer-reviewed pull requests on GitHub, GitHub Enterprise Server, GitLab, Bitbucket (Cloud or Data Center), or Gitea. The broker exposes no merge operation, so your team reviews, merges, and lets your GitOps controller reconcile.

For the exact enforcement boundary on Kubernetes RBAC, GCP IAM (including `--permission-set=custom` implications), and GitOps, see [What the agent can and cannot do](/kube-agents/reference/security-and-iam/#what-the-agent-can-and-cannot-do).

## 2. Tested against real GKE failure scenarios

Rather than relying on static prompts, kube-agents is tested against real GKE failure scenarios planted in test clusters using [`devops-bench`](https://github.com/gke-labs/kube-agents/tree/main/bench), an open-source Kubernetes benchmark.

- **Broad GKE domain coverage.** Evaluation cases cover reliability, debugging, incident triage, remediation, upgrades, security, capacity, cost, fleet audits, observability, source control, and chat routing.
- **Cluster mutations fail the test.** Evaluation cases assert that the agent diagnoses and proposes fixes without mutating cluster state directly.
- **Reproducible by your team.** The test tasks live in the public repository (`bench/`). You can re-run them against your own dev clusters or add private tasks that mirror your fleet.

## 3. Graduated autonomy model

:::note
The ladder below describes an **exploratory open-source design direction** and carries no delivery commitment or timeline; roadmap levels are subject to change without notice. Production installs operate at **New hire** (read-only audits and explanations) and **Junior** (GitOps pull requests reviewed and merged by your team). For non-production `dev` and `test` environments, an opt-in [Autonomy pilot](/kube-agents/deploy/autonomy-pilot/) supports practice and gated auto-merge plus post-merge verification.
:::

kube-agents starts read-only and takes on more responsibility only as your team opts in per workflow. You choose the level for each workflow and can lower it at any time.

| Level        | Status                                   | What kube-agents does                                                                                                  | What your team still does                             |
| :----------- | :--------------------------------------- | :--------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------- |
| **New hire** | **Available now**                        | Watches clusters, runs upgrade-readiness rules and fleet audits, and explains root causes in chat. Changes nothing.    | Writes and merges all changes.                        |
| **Junior**   | **Available now**                        | Drafts manifest and Terraform fixes as GitOps pull requests with reproducible evidence.                                | Reviews and merges every pull request.                |
| **Senior**   | **Exploratory roadmap (dev/test pilot)** | Tests fixes in a designated staging or non-prod space and verifies post-merge outcomes (opt-in pilot in `dev`/`test`). | Approves one merge with verification results in hand. |
| **Expert**   | **Exploratory roadmap (admin-granted)**  | Hands admin-pre-approved fix classes to your CI/CD with automated rollback checks. Revocable at any time.              | Sets policy bounds and audits outcomes.               |

## 4. How kube-agents remembers

Operations knowledge usually disappears into old tickets and chat threads. kube-agents uses a **two-layer memory architecture**, enabled by default via `--memory=file` (disable with `--memory=off`, or opt into Postgres-backed `--memory=hindsight`):

- **Layer 1 — Personal chat memory.** Remembers each engineer's formatting preferences and local context in direct messages, isolated per verified user identity.
- **Layer 2 — Curate-as-Code decisions and lessons.** Stores architectural decisions (`knowledge/decision/DEC-*.md`) and operational lessons (`knowledge/lesson/LES-*.md`) in your GitOps repository via human-reviewed pull requests. Rejected proposals and opt-in post-merge verification checks (`KUBEAGENTS_POST_MERGE_CHECK`) feed back so the agent avoids repeating rejected changes.
- **Deterministic pre-push check.** Before pushing a branch, the credential proxy evaluates active decision-memory assertions deterministically with zero LLM calls, flagging warnings and blocking (`HTTP 409`) pushes that violate `severity: block` rules.

## Where to go next

- [Security & IAM](/kube-agents/reference/security-and-iam/) — full RBAC, IAM, and enforcement matrix.
- [Credential isolation](/kube-agents/reference/credential-isolation/) — how the sandbox, Envoy broker, and Minty separate execution from secrets.
- [Autonomy pilot](/kube-agents/deploy/autonomy-pilot/) — opt-in non-production auto-merge and post-merge checks.
- [Skill catalog](/kube-agents/skills/) — all shipping GKE skills grouped by operational domain.

---
title: Why kube-agents
description: Reviewed GitOps change loops alongside coding agents, proactive fleet health, faster triage, and why home-built SRE agents stall.
---

Coding agents let teams write and change applications faster, raising the volume of production changes GKE platform teams must review and keep healthy. kube-agents is an open-source GKE operations teammate that runs inside your environment around the clock. It proposes every fix as a pull request your team reviews, verifies supported merged changes when opted in, and audits your fleet using GKE skills maintained in `gke-labs`.

## Three goals platform teams are measured on

1. **Ship reviewed production changes.** Faster code generation increases the number of changes reaching production. kube-agents drafts manifest and Terraform changes as reviewed GitOps pull requests, flags upgrade blockers beforehand, and verifies merged `no-pdb` and `clusters/<cluster>/` risk-classified changes when `KUBEAGENTS_POST_MERGE_CHECK` is enabled. Opt-in [preview](/reference/preview-features/) auto-merge ([Autonomy pilot](/deploy/autonomy-pilot/)) covers recipe-based `no-pdb` fixes in any environment an allow rule names and risk-based `max_risk` rules in dev and test; daily automated patching and broader auto-merge stay on the roadmap.
2. **Proactive fleet health.** Reliability, security, and cost problems are often found after they reach users or the bill. kube-agents runs scheduled audits including daily security, reliability, capacity, networking, and compute checks plus weekly upgrade-patch readiness, waste, drift, and upgrade-retrospective reports across every cluster.
3. **Faster triage and less toil.** Developers normally file tickets and wait on platform teams for routine questions and fixes. With kube-agents, they ask in chat — why a pod is failing, how to scale a service, or how to right-size requests — and get a grounded answer or a pull request to review.

Underneath all three goals is a single foundation: your team stays in control. kube-agents is read-only in your clusters, keeps credentials in an isolated broker, and routes every production change through your GitOps review process.

## Why home-built SRE agents stall

Connecting an LLM to Slack or Google Chat is easy. Keeping an operations agent safe and useful in production is hard for three reasons:

- **Production safety.** One bad command can take down a cluster, and an automated agent can run it fast. kube-agents enforces wire-level read-only Kubernetes access with Secrets redacted. It runs commands in a credentialless shell sandbox and proposes every fix as a reviewed pull request.
- **Keeping know-how current.** GKE APIs, release channels, and best practices change constantly. A home-built agent's prompts go stale unless a team maintains and tests them. kube-agents ships a curated [Skill catalog](/skills/) kept current in the open and tested against hands-on failure scenarios (`devops-bench`).
- **Accountability.** Engineers are accountable for production uptime. kube-agents never applies changes behind your back and attaches the exact reproducible read commands to every finding so your team can verify every claim.

## Coding agents and continuous fleet operations

Teams often ask how an always-on cluster agent fits alongside IDE or CLI coding agents (such as Antigravity or Claude Code). Coding agents accelerate inner-loop authoring and acute break-fix, raising change volume. kube-agents handles the continuous fleet loop: turning routine GKE changes into reviewed pull requests, running scheduled checks, and tracking fleet drift over time.

| Dimension             | Coding agents                                                                                   | kube-agents                                                                                                              |
| :-------------------- | :---------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------- |
| **When it runs**      | On-demand sessions triggered by an engineer for an incident, ticket, or feature; stops on exit. | 24/7 inside your cluster across scheduled [watchdogs](/reference/cron-jobs/), stall sweeps, and event triage.            |
| **State and memory**  | Scoped to the active branch, pasted logs, and current window.                                   | Longitudinal fleet record: standing audit ledgers, peer-cluster drift baselines, upgrade retros, and curated Git memory. |
| **Security boundary** | Usually runs with the engineer's workstation shell, local `kubeconfig`, and personal tokens.    | Isolated read-only Kubernetes proxy (Secrets redacted), credentialless sandbox, brokered tokens, and PR-only writes.     |
| **Primary strength**  | Inner-loop code authoring, refactoring, and acute break-fix.                                    | Continuous GKE fleet checks backed by the [Skill catalog](/skills/) and `devops-bench` failure scenarios.                |

**Better together via MCP:** Engineers can keep using their preferred IDE or CLI coding agent and connect it to kube-agents' A2A MCP server (enabled by default; disable with `operator.mcpServer.enabled: false`). The MCP pod holds no forge credentials and operates within the install's read-only cluster and PR-only GitOps posture. See [Using kube-agents over MCP](/install/mcp/).

## What installs on your cluster

kube-agents installs into a single `kubeagents-system` namespace and co-exists alongside other workloads on an existing GKE Standard or Autopilot cluster (no dedicated cluster required):

- **Kubernetes operator (`k8s-operator/`)** — reconciles `PlatformAgent`, `AgentProfile`, `AgentPlugin`, `AgentSchedule`, and `Tier` custom resources.
- **Agent runtime** — hosts the **Planning Agent** (chat front door and router), the **Platform Agent** (fleet audits, GitOps PRs, and skills), and per-cluster read-only **Cluster Agents** (single-cluster runtime debugging).
- **Inference gateway (`LiteLLM`)** — one in-cluster OpenAI-compatible endpoint. Gemini (API key) is the default provider, Vertex AI Workload Identity (`vertex_ai`) provides keyless GKE access, and you can switch to Claude, GPT, SAP AI Core, or self-hosted Gemma in config without changing agent code.
- **Security and A2A stack** — NATS JetStream message bus, A2A chat gateway (Google Chat, Slack, and Microsoft Teams), `k8s-api-proxy` (read-only enforcement), Envoy credential broker, and Minty (Cloud KMS GitHub App token minter). The opt-in Web Console talks directly to the agent API.

## Where to go next

- [Architecture](/overview/architecture/) — request flows, pod topology, and deployment footprint.
- [Models, cost, and BYOT](/overview/models-and-cost/) — supported model providers, prompt caching, and spend caps.
- [Trust, security, and autonomy](/overview/trust-and-autonomy/) — read-only boundaries, `devops-bench` exams, three autonomy levels, and two-layer memory.
- [A day with kube-agents](/overview/day-in-the-life/) — from hour-one scan to day-one audits and pull requests.
- [Agent access to clusters that are not GKE](/reference/non-gke-clusters/) — what needs GKE or Google Cloud today when managing non-GKE clusters.

---
title: Manual install
description: Install the Platform Agent workspace into an existing Hermes-compatible harness by hand.
---

If you're not using GKE or the shipping automated installation flow, you can install the Platform Agent workspace into an existing Hermes-compatible harness by hand. This page covers the harness-side setup only; you still need to arrange cluster access, chat ingress, an inference gateway, and (for GitOps flows) a token minter separately. To deploy the official operator and Helm chart on GKE through Flux or Argo CD without running `install.sh`, see [Enterprise Helm & GitOps](/kube-agents/install/enterprise-gitops/).

For a token minter on a GitHub Enterprise Server, see [GitHub Enterprise Server](/kube-agents/deploy/token-minter/#github-enterprise-server) in the token minter guide, and the install steps in [INSTALL.md](https://github.com/gke-labs/kube-agents/blob/main/INSTALL.md#github-enterprise-server).

## Prerequisites

- A harness or platform that runs the Hermes agent runtime (`nousresearch/hermes-agent`) with workspace file access and tool execution.
- `kubectl` configured with access to the target Kubernetes cluster(s).
- [cert-manager](/kube-agents/install/prerequisites/#cert-manager-on-the-target-cluster) v1.13.0+ on any cluster where you plan to install the operator's webhook.

## Step 1: Copy the workspace

The Platform Agent needs a dedicated workspace directory containing its persona, config, skills, governance SOPs, and cron definitions.

```bash
cp -r agents/platform /path/to/harness/workspace/agents/platform
```

A scheduled audit prompt in the copied `cron/jobs.json` can hold two placeholders, `{sop-line-count}` and `{section-line-range}`, where the length of its SOP and the line range of its checks go. The agent image writes these numbers when it is built. A workspace that you copy by hand needs the same step, from the repository root, before the harness loads the workspace:

```bash
WORKSPACE=/path/to/harness/workspace/agents/platform
python3 scripts/generate_sop_geography.py --fill \
  --roster "$WORKSPACE/cron/jobs.json" --sop-dir "$WORKSPACE/governance"
```

Run it again after each new copy of the workspace. The command fails if a placeholder would stay. A prompt that still holds a placeholder reaches the agent with the placeholder as text.

The directory layout your harness will see:

```
platform/
├── SOUL.md                  # persona / system prompt
├── AGENTS.md                # workspace runtime instructions
├── CAPABILITIES.md          # one-line routing description for the front door
├── config.yaml              # MCP servers, toolsets, plugins
├── skills/                  # SKILL.md bundles
├── governance/              # SOPs the scheduled governance jobs point at
├── cron/jobs.json           # the governance watchdog roster (see below)
├── plugins/                 # in-tree Hermes plugins (eval_run_tag, incident_context, model_identity, pr_opened)
├── docs/                    # workspace docs (glossary, console-link templates)
└── scripts/                 # in-pod Python MCP servers + kanban helpers
```

In the operator-deployed pod this workspace is one of several Hermes profiles: chat ingress is owned by the separate Planning Agent workspace (`agents/chat/`, whose `defaults/` holds the chat-ingress hooks and plugins), which delegates to the Platform Agent over the kanban board, and per-cluster Cluster Agent profiles are scaffolded at runtime from the `agents/cluster/` template. A manual install that only registers `agents/platform/` gives you a working direct-query agent; to reproduce the shipped chat front-door behaviour you also need to register `agents/chat/` as the chat-facing profile.

## Step 2: Register the agent

Configure your harness to register a new agent named `platform`:

- **Workspace directory**: the `platform/` directory copied in step 1.
- **System prompt**: load from `SOUL.md`.
- **Config**: load MCP servers, toolsets, and plugins from `config.yaml`.
- **Skills**: point the harness at `skills/` (the runtime discovers `SKILL.md` files automatically).
- **Registration**: perform the platform-specific agent registration and reload/restart the harness if required.

## Step 3: Enable the scheduled watchdogs

The Platform Agent runs its routine maintenance and drift detection as autonomous governance jobs on cron schedules. They live in the workspace you just copied, at `agents/platform/cron/jobs.json`, and each carries a pre-authored `prompt` that points at a [governance SOP](/kube-agents/concepts/governance-sops/) under the Platform Agent's `governance/`.

- If your harness has native cron support (Hermes does), the jobs register automatically once the workspace is loaded — no extra configuration is needed. Ticking is a property of the profile that owns the running gateway, so a second job, `profile-cron-tick` on the Planning Agent's roster (`agents/chat/defaults/cron/jobs.json`), is what advances this profile's schedule; it ships with that workspace.
- Otherwise, wire each job into your scheduler by hand: for every entry in `agents/platform/cron/jobs.json`, create a recurring task on the job's `schedule.expr` (a standard 5-field cron expression) that sends the job's `prompt` verbatim to the `platform` agent.

See [Autonomous watchdogs](/kube-agents/concepts/autonomous-watchdogs/) and [Reference → Cron jobs](/kube-agents/reference/cron-jobs/) for the full, annotated job list.

## Step 4: Wire the surrounding infrastructure

The manual install covers only the agent workspace. To reach parity with an automated `install.sh` installation, you still need:

- **Cluster access**: a Kubernetes context the agent can call. The shipping config reaches the [GKE MCP server](https://container.googleapis.com/mcp) through the credential proxy's MCP relay, which the operator wires up (`KUBE_AGENTS_MCP_RELAY_URL`). A manual install has no relay, so point the `gke` entry at your own Kubernetes MCP server or add `kubectl` to the toolset.
- **Chat ingress**: Google Chat Pub/Sub, Slack Socket Mode, or Microsoft Teams through Bot Framework ([Microsoft Teams app setup](/kube-agents/install/teams-app/)). See [ChatOps](/kube-agents/concepts/chatops/).
- **Inference gateway**: any Completions-API-compatible endpoint (LiteLLM is the default recommendation). See [Inference gateway](/kube-agents/concepts/inference-gateway/).
- **GitHub token minter**: for the `submit-suggestion` and `github-issue-resolver` skills. See [Deploy → Token minter](/kube-agents/deploy/token-minter/). A GitOps repository on GitLab or Bitbucket needs no minter: the credential broker holds the forge's access token. See [GitLab as the GitOps forge](/kube-agents/install/gitlab/) and [Bitbucket as the GitOps forge](/kube-agents/install/bitbucket/).

## Verify

Interact with the agent through your harness's chat surface. It should respond with a status update, and it will begin running the governance SOPs autonomously as their cron schedules fire.

## Post-install

- Read [SOUL.md](https://github.com/gke-labs/kube-agents/blob/main/agents/platform/SOUL.md) to understand the persona's guardrails.
- Review the [skill catalog](/kube-agents/skills/) to see what the agent can do on request.
- Review [Autonomous watchdogs](/kube-agents/concepts/autonomous-watchdogs/) to understand what runs on its own.

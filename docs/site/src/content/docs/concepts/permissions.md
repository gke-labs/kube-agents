---
title: How permissions flow
description: How permissions narrow from a chat message or schedule to a profile worker's tool calls on a cluster, what each hop checks, and what comes back.
sidebar:
  order: 11
---

Permissions in `kube-agents` only ever narrow. Every request runs underneath the installation's own cloud identity—a Google Service Account bound via Workload Identity, read-only by default—and each component along the path shrinks what a single task can touch. Nothing in this flow can widen access beyond that ceiling.

[Security & IAM](/reference/security-and-iam/) is the canonical reference for that base ceiling. The person-to-tier mapping on this page is managed by `kube-agents` itself and does not grant Cloud IAM roles.

:::note[When tiers apply]
Tiers govern tasks that run on an [AgentProfile](/operator/agentprofile-crd/), such as the built-in `cluster` profile, which executes in dedicated worker pods.

By default, ordinary chat requests run outside tiers: the Planning Agent files a kanban card, and an in-pod specialist (including per-cluster [Cluster Agents](/concepts/cluster-agents/)) handles it under the agent's own identity, bounded as [Security & IAM](/reference/security-and-iam/) describes.
:::

## What tiers enforce today

Today, tiers control **who can invoke which profile**, **how workers are isolated** and, optionally, **what a task may read**:

- They gate which profiles a user or schedule may target (`allowedTiers`) and block chat threads that mix authors from different tiers.
- They isolate each `(profile, tier)` onto its own Kubernetes ServiceAccount and NATS queue.
- They separate `unattended` scheduled runs from interactive user requests.
- They can narrow what a task reads from the Kubernetes API, when the tier sets read rules in `spec.permissions`.

A [`Tier`](/operator/tier-crd/#permissions) can declare read rules in `spec.permissions`. `<agent>-kube-proxy` holds each of that tier's `kubectl` requests to those rules, on top of its own read-only policy, so a tier can take reads away but never add them. The broker can't check individual requests, so it refuses to run `kubectl` at all for such a tier. A tier without rules keeps the install's default read policy. Tiers don't yet run under their own target-cluster identity: tier ServiceAccounts have no bindings on target clusters, and that requires the [per-tier identity](/operator/platformagent-crd/#per-tier-identity-preview) preview (inactive until the operator reports `TierIdentityReady`). `writeMode` on a tier has no effect yet.

## The pieces

### Components

- **A2A gateway**: The front door for Slack, Google Chat, Discord, the web console, MCP clients, and schedules. (The one exception is Microsoft Teams on installs that keep Teams on the agent pod's own adapter.) It authenticates senders, resolves their tier, and submits profile tasks.
- **NATS bus**: Carries tasks, events, and the capability store (`cap` key-value bucket). NATS restricts each pod's publish/subscribe subjects based on its Kubernetes pod identity.
- **Capability verifier**: A standalone Deployment and the only workload allowed to read the `cap` bucket.
- **Profile dispatcher**: Admits profile tasks, assigns each task to a worker pod, and mints short-lived, pod-bound task credentials.
- **Profile worker and tier ServiceAccount**: A pod in `<agent-namespace>-profiles` that runs one AgentProfile's persona and harness as `agentprofile-<profile>-<tier>`.
- **Credential broker and `kube-proxy`**: Hold the agent's actual cloud and cluster access. The broker executes `gcloud` and Git commands on a worker's behalf; `<agent>-kube-proxy` proxies `kubectl` calls.

### What moves between them

- **Tier**: The permission level assigned to a sender (`read`, a custom `Tier`, or `unattended` for built-in schedules).
- **Capability**: A signed grant written by the gateway to the `cap` bucket for one task. The task message carries only a reference to it.
- **Task credential**: A short-lived credential minted by the dispatcher for one specific worker pod after the verifier approves the capability. Workers present this credential to the broker and `kube-proxy`.
- **Write permit**: An explicit authorization inside a task credential that allows a write action (today, opening a pull request).

## A request to an AgentProfile

A profile task starts in one of two ways: the agent handling a conversation delegates work to an AgentProfile, or a web console or MCP user addresses a profile directly. Either way, the gateway derives the tier from the human authors involved, never from the agent's request.

_Example: a chat turn delegated to an AgentProfile._

```mermaid
sequenceDiagram
    participant P as Person
    participant G as A2A gateway
    participant A as Conversation agent
    participant B as NATS bus & cap store
    participant V as Verifier
    participant D as Dispatcher
    participant W as Profile worker
    participant K as Broker / kube-proxy
    P->>G: chat message
    G->>A: turn
    A->>G: delegate to profile
    G->>G: allowlist, pseudonym, tier lookup
    G->>B: write signed capability
    G->>B: submit task on a2a.submit.<profile>.<tier>
    D->>B: claim submission
    D->>V: verify capability for profile and tier
    D->>W: assign task with signed task credentials
    W->>K: kubectl (kube-proxy), gcloud & git (broker)
    K-->>W: confined, redacted output
    W->>B: scrubbed progress and answer
    B-->>G: task events
    G-->>P: reply in thread
```

1. **The message arrives.** The chat platform delivers the message to the gateway over its authenticated connection. If the sender is not on the channel's allowlist, the gateway posts a refusal notice and drops the request. See [ChatOps](/concepts/chatops/) for each platform's allowlist.

2. **The gateway resolves the tier.** It hashes the sender's ID into an install-salted pseudonym (so raw user IDs do not travel further) and looks them up in the PlatformAgent's `spec.tiers.membership`, which maps individual users by backend and user ID (no groups). Unlisted users run at `read`. On the web console, only a verified login counts, and a console turn without one runs at `read`. If a thread contains messages from people at different tiers, the gateway refuses the request and names the conflicting tiers. See [Mapping people to a tier](/operator/tier-crd/#mapping-people-to-a-tier). Nothing a user types can raise their tier.

3. **The gateway validates the route.** The target profile must list the resolved tier in `allowedTiers`, the tier must fit within the gateway's own authority, and any target cluster must be in the install's scope. If any check fails, the gateway replies with a notice and publishes nothing.

4. **The gateway mints a capability.** It writes an entry to the `cap` bucket recording the tier, scope, target profile, and allowed resolver (the dispatcher), then signs it with `<agent>-a2a-cap-signing-key`. The task message carries only a reference to this entry. The verifier rejects entries with invalid signatures, though it still accepts unsigned entries written by older gateways for backwards compatibility.

5. **The task rides the bus.** The gateway publishes the task to `a2a.submit.<profile>.<tier>.top.<task>`. Because the profile and tier are part of the NATS subject, the bus enforces who may publish to that queue.

6. **The dispatcher admits the task and mints task credentials.** It asks the verifier to validate the capability for that profile and tier, and rejects tasks whose tier is not listed on the profile or that are missing required parameters. It then assigns the task to a worker pod for that `(profile, tier)` and signs short-lived credentials bound to that pod:
   - A **bus credential** limited to reading this task's input and publishing its events.
   - A **broker credential** pinned to the target cluster. Tasks without a target cluster get a broker credential only for a few narrow routes (such as repository reads or posting their own report), or none at all.
   - Tasks carrying a **write permit** always run in an isolated one-off Job pod, never a reused warm worker pod.

7. **The worker runs as its tier ServiceAccount.** The pod runs as `agentprofile-<profile>-<tier>`. That ServiceAccount authenticates the pod to the bus and the broker—never to a target Kubernetes cluster—and the broker rejects any task credential presented by a different pod. See [What the operator renders](/operator/agentprofile-crd/#what-the-operator-renders) for the ServiceAccounts and profiles-namespace NetworkPolicy.

8. **Every tool call is confined to the task.** The worker holds no cloud credentials of its own:
   - **`kubectl`** goes through `<agent>-kube-proxy`, which pins requests to the task's target cluster under its `read-only-dry-run` policy, and to the tier's read rules when it has them. Reads are allowed; `create`, `update`, and `patch` are forced to server-side dry runs so nothing persists.
   - **`gcloud`** goes through the broker, which pins `--project` to the target's project, requires any cluster or location flag to match the target, and blocks identity flags like `--impersonate-service-account`.
   - **Git / version control** goes through the broker. Reads are allowed; opening a pull request requires a write permit in the task credential.

   See [Credential isolation](/reference/credential-isolation/#request-paths) for the full list of broker routes.

9. **The answer is scrubbed on the way back.** `<agent>-kube-proxy` redacts Secret values, and the broker replaces credential-shaped strings in command output with `[REDACTED]`. Before publishing progress or a final answer, the worker also strips any Secret values (plain or base64) and credential-shaped text from its tool results. The gateway relays the scrubbed events back to the original thread.

**How write permits are minted:** The dispatcher mints a pull-request permit only when a user confirms a change through the gateway's Confirm action—never from free-text chat. Today, only the web console sends that action. A Confirm control for chat platforms is planned, so a chat message alone never carries a write permit.

## A scheduled run

An [AgentSchedule](/operator/agentschedule-crd/) runs through the same gateway as a user message. When a schedule slot comes due, the operator submits it to the gateway's trigger subject. The gateway validates the run against the live schedule and applies a per-trigger rate limit. Retrying the same slot reuses its idempotency key and returns the existing task instead of starting a second run.

### Built-in schedules

Built-in schedules (such as daily fleet audits) have no human requester. The gateway mints them at the `unattended` tier, records which schedule triggered the run, and verifies that the target profile lists `unattended`.

The task credential carries that trigger identity, and the broker uses it to restrict a built-in schedule to writing only its own audit-report stream. The run executes in an isolated Job pod rather than a warm worker. Unattended pull-request creation is planned: `spec.schedules.unattendedWrites` can name a schedule, but nothing grants a write permit from it yet.

### User-created schedules (not yet enabled)

User-created schedules do not fire yet: the operator does not submit them, and an admitted one reports `Accepted=False` (`UserSchedulesDeferred`). Creating schedules from chat via the agent's schedule tool is also planned.

When a user schedule is created, it records **who** created it—not what they are allowed to do—in annotations that only the operator or a gateway listed in [ScheduleRunners](/operator/schedulerunners-crd/) may set. Once user schedules are enabled, the gateway re-evaluates the creator's permissions at fire time:

- The creator's chat backend must still be enabled, and its allowlist must still admit them. Otherwise, the run is refused as `creator_unauthorized`, counted in `status.skipCounts`, and not retried.
- The gateway looks up the creator's current tier as if they had sent a chat message. If the target profile does not allow that interactive tier, the run is refused as `tier_not_allowed`. It never falls back to `unattended` or a wider tier.

By default, the gateway also refuses user-schedule runs with `run_claims_off` while `spec.harness.tuning.runClaims` is disabled.

## What each hop narrows (and can't widen)

| Hop                     | Narrows to                                                                                             | Can't                                                               |
| ----------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------- |
| Gateway                 | The sender's tier, inside the install's scope and gateway's authority                                  | Raise a tier from message text, or mint outside the install's scope |
| Capability entry        | One profile, one tier, and the dispatcher as the sole resolver                                         | Be read by anything except the verifier                             |
| Delegation              | A child task at its parent's tier (or `read` under an `unattended` parent), within the parent's scope  | Pick a wider tier or a target its parent cannot reach               |
| Dispatcher              | One task, one target, one pod, and a PR permit only for a confirmed change                             | Start a task at a tier the profile does not list                    |
| Tier ServiceAccount     | Bus and broker access for its `(profile, tier)`                                                        | Authorize a Kubernetes API call                                     |
| Broker and `kube-proxy` | The task's cluster and project, read verbs (and the tier's read rules), and writes only under a permit | Exceed the agent's own Workload Identity and RBAC                   |
| Schedule                | `unattended` for built-ins; creator's live tier at fire time for user schedules (once enabled)         | Keep a tier the creator has lost                                    |

## Enforced controls vs. model guidance

Everything above is enforced in code outside the model: allowlists, tier lookups, signed capabilities and the verifier, NATS subject permissions, task credentials, broker and proxy confinement, and the agent's underlying IAM and RBAC.

By contrast, a profile's persona, skills, and system instructions are guidance. A prompt injection or reasoning error can change what the model _attempts_, while the controls above bound what it can _actually do_. Read-only enforcement on the cloud plane holds because of the `read-only` IAM permission set and read-only Kubernetes RBAC, as [Security & IAM](/reference/security-and-iam/#what-that-means-in-practice) explains.

## Where to go next

- [Tier CRD](/operator/tier-crd/): tiers, their modes, and mapping people to them.
- [AgentProfile CRD](/operator/agentprofile-crd/): `allowedTiers`, tier ServiceAccounts, and what the operator renders per profile.
- [AgentSchedule CRD](/operator/agentschedule-crd/): built-in and user schedules, creators, and skip counts.
- [Security & IAM](/reference/security-and-iam/): the agent's Workload Identity, IAM permission sets, and Kubernetes RBAC.
- [Credential isolation](/reference/credential-isolation/): where credentials live and every route the broker serves.

---
title: How permissions flow
description: How a request carries authority from a person or a schedule to a profile worker's tool calls on a cluster, what each hop checks, and what comes back.
sidebar:
  order: 11
---

This page follows one request from the person who asked, or the schedule that fired, to a command on a cluster and back. At each hop it says what moves, what is checked, and what the hop cannot widen.

The whole chain sits under the agent's own cloud access: the Google service account its credential broker uses through Workload Identity, read-only by default. Nothing on this page adds to that access. Every hop narrows what one request may use of it. [Security & IAM](/kube-agents/reference/security-and-iam/) is the canonical page for that ceiling. The person-to-tier lookup below is the install's own, and Cloud IAM plays no part in it.

Tiers apply to work that runs on an [AgentProfile](/kube-agents/operator/agentprofile-crd/), such as the built-in `cluster` profile. A chat message first reaches the agent that handles the conversation, by default the Planning Agent, which holds no infrastructure tools. When that agent hands work to an AgentProfile, or a console or MCP user addresses one directly, the steps below apply. The specialists that run inside the agent pod work under the agent's own identity, described on [Security & IAM](/kube-agents/reference/security-and-iam/).

## The pieces

- **The A2A gateway** is the front door for every person and every schedule. It checks who the sender is, decides the tier, and starts each profile task.
- **The bus** is the install's NATS server. It carries tasks and their events. Each connection may publish and subscribe only on the subjects the auth callout granted it when it connected, and the callout derives a pod's identity from what the Kubernetes API server attests about that pod. The bus also holds the capability store, the `cap` key-value bucket.
- **The capability verifier** is its own Deployment and the only workload that may read the capability store.
- **The profile dispatcher** admits each profile task, hands it to one worker, and signs that task's credentials.
- **A profile worker** is a pod that runs one AgentProfile's persona and harness for a task. It runs in the `<agent-namespace>-profiles` namespace.
- **The tier ServiceAccount** is the Kubernetes identity a profile worker runs as, `agentprofile-<profile>-<tier>`, one for each tier the profile allows.
- **The credential broker** holds the agent's cloud access and runs a worker's `gcloud` and version-control commands. A worker's `kubectl` goes through the Kubernetes API proxy, `<agent>-kube-proxy`.

## A chat request, step by step

```mermaid
sequenceDiagram
    participant P as Person
    participant G as A2A gateway
    participant B as Bus and cap store
    participant V as Verifier
    participant D as Dispatcher
    participant W as Profile worker
    participant K as Broker and kube-proxy
    P->>G: message on Slack, Google Chat, Discord or Teams
    G->>G: allowlist, pseudonym, tier lookup
    G->>B: write capability entry
    G->>B: submit task on a2a.submit.<profile>.<tier>
    D->>B: take submission
    D->>V: check the grant for this profile and tier
    D->>W: offer task with signed task credentials
    W->>K: kubectl, gcloud, git with task credential
    K-->>W: confined result, redacted
    W->>B: scrubbed progress and answer
    B-->>G: task events
    G-->>P: reply in the same thread
```

1. **The message arrives.** The chat platform delivers it to the gateway over the platform's own authenticated connection. The gateway refuses a sender the channel's allowed-users list does not admit, with one notice and no task. See [ChatOps](/kube-agents/concepts/chatops/) for each platform's list.

2. **The gateway decides the tier.** It turns the sender's account into an install-salted pseudonym (the backend plus an `hmac:` subject), so raw user IDs don't travel further. It then looks the person up in the PlatformAgent's [`spec.tiers.membership`](/kube-agents/operator/tier-crd/#mapping-people-to-a-tier). That list has one entry per person, keyed by backend (`gchat`, `slack`, `discord`, `a2a-google` or `a2a-entra`) and that backend's user ID. Anyone not listed runs at `read`, and there is no group mapping. Microsoft Teams is not a membership backend, so Teams users run at `read`, as do web console users, who share one principal.

   A thread runs at one tier: if its authors are at different tiers, the turn is refused with a notice naming them. Nothing the person types changes the tier.

3. **The gateway checks the route.** The target profile must list the tier in `allowedTiers`, the tier must fit inside the gateway's own authority, and the target cluster must be inside the install's scope. Any failure is a notice in the thread, and nothing is published.

4. **The gateway mints a capability.** It writes an entry to the `cap` bucket with the tier, the scope, the profile the grant is for, and the one principal allowed to resolve it. The task on the bus carries only a reference to that entry. The gateway signs each entry it mints with a key from the Secret `<agent>-a2a-cap-signing-key`, and the verifier refuses an entry whose signature does not verify. It still accepts an unsigned entry, so entries an older gateway wrote stay valid.

5. **The task rides the bus.** The gateway publishes it on `a2a.submit.<profile>.<tier>.top.<task>`, so the profile and tier are part of the address. The bus's subject permissions decide who may publish there.

6. **The dispatcher admits the task.** It asks the verifier to check the grant. The verifier refuses unless the grant names this profile and tier, and the dispatcher refuses a tier the profile doesn't list or a missing required parameter. It then offers the task to one warm worker for that (profile, tier), and signs two short-lived credentials for that task and that one pod. One lets the worker's second bus connection publish that task's events and read its input, and nothing else. The other is for the broker and names the task's target: a project, location and cluster.

7. **The worker runs as its tier's ServiceAccount.** The operator creates `agentprofile-<profile>-<tier>` with token automount off and no RoleBinding. Its token authenticates the pod to the bus and the broker. It never authorizes a call to a cluster. The broker keeps a map from each tier ServiceAccount to its (profile, tier) and reloads it without a restart. A task credential is accepted only from the pod it names, attested by the cluster, and only when its profile and tier match that pod's entry. A copied credential is useless without the pod's own token. The profiles namespace's NetworkPolicy lets the pod reach DNS, the bus, the model gateway, the broker and the Kubernetes API proxy, and nothing else.

8. **Every tool call is confined to the task.** The worker holds no cloud credential. By default its `kubectl` goes through `<agent>-kube-proxy`, which holds each request to the cluster the task credential names, under the proxy's read-only policy. Its `gcloud` goes to the broker, which pins `--project` to the target's project, requires any cluster or location flag to be the target's, and refuses identity flags such as `--impersonate-service-account`. The broker runs version-control reads, and a write that opens a pull request only under a permit in the task credential. See [Credential isolation](/kube-agents/reference/credential-isolation/#request-paths) for every route.

9. **The answer comes back scrubbed.** Before the worker publishes its progress or its answer, it removes the Secret values its tool results carried, in plain and base64 form, and text shaped like a credential. The broker has already replaced credential-shaped strings in command output with `[REDACTED]`, and the Kubernetes API proxy redacts Secret values. The gateway reads the task's events and posts them into the thread the request came from.

A permit to open a pull request is minted only for a task whose person confirmed a change through the gateway's confirm action, never from free text. The web console sends that action today. A confirm control on the chat platforms is planned, so a chat request alone never carries the permit.

## A scheduled run

An [AgentSchedule](/kube-agents/operator/agentschedule-crd/) fires through the same gateway as a person's message. When a slot comes due, the operator submits the run to the gateway's trigger subject. The gateway checks the run against the live schedule and applies a per-trigger rate limit. A retry of the same slot carries the same idempotency key and gets the same task back, never a second run.

**Built-in schedules**, such as the daily fleet audits, have no person behind them. The gateway mints them at the `unattended` tier and records which schedule triggered the run, and the target profile must list `unattended`. The task credential carries that trigger, and the broker checks it: a built-in schedule's run writes only its own audit-report stream. The rest of the path is the same as above, with the run as a Job rather than a warm worker. Letting a built-in schedule open pull requests with nobody watching is planned: `spec.schedules.unattendedWrites` can name the schedule, but nothing grants a write permit from it yet.

**A person's schedule** records who created it in annotations that only the operator, or the gateway the namespace's [ScheduleRunners](/kube-agents/operator/schedulerunners-crd/) names, may set. It records who, not what that person may do. When it fires, the gateway works the permissions out again:

- The creator's backend must still be enabled, and its allowed-users list must still admit them. Otherwise the run is refused as `creator_unauthorized`, counted in `status.skipCounts`, and not retried.
- The creator's tier is looked up as for their own chat turn. It must be an interactive tier the profile allows, or the run is refused as `tier_not_allowed`. Nothing falls back to `unattended` or to a wider tier.

These runs need the gateway's run claims, `spec.harness.tuning.runClaims`, which is off by default. With it off, every person's schedule is refused as `run_claims_off`. Creating a schedule from chat through the agent's schedule tool is planned.

## What each hop can and can't widen

| Hop                 | Narrows to                                                                           | Can't                                                               |
| ------------------- | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------- |
| Gateway             | The person's tier, inside the install's scope and the gateway's authority            | Raise a tier from message text, or mint outside the install's scope |
| Capability entry    | One profile, one tier, one principal allowed to resolve it                           | Be read by anything but the verifier                                |
| Delegation          | A child at its parent's tier, with a target inside its parent's scope                | Pick a wider tier or a target its parent couldn't reach             |
| Dispatcher          | One task, one target, one pod, and a pull-request permit only for a confirmed change | Start a task at a tier the profile doesn't list                     |
| Tier ServiceAccount | Bus and broker access for its (profile, tier)                                        | Authorize a Kubernetes call                                         |
| Broker and proxy    | The task's cluster, its project, read verbs, and writes only under a permit          | Exceed the agent's own Workload Identity and RBAC                   |
| Schedule            | The creator's tier at fire time, or `unattended` for a built-in                      | Keep a tier the creator has lost                                    |

Per-tier Kubernetes permissions do not narrow anything yet. A [`Tier`](/kube-agents/operator/tier-crd/#permissions) can carry read rules in `spec.permissions`, which the operator renders into ClusterRoles for your own provisioning to apply. The broker doesn't read them, and the tier ServiceAccount has no binding on target clusters. Running each tier's commands under its own identity on the target cluster is the [per-tier identity](/kube-agents/operator/platformagent-crd/#per-tier-identity-preview) preview, which changes nothing until the operator reports `TierIdentityReady`. Today every interactive tier permits the same verbs, and `writeMode` on a tier has no effect.

## What is enforced and what is guidance

The checks above are enforced in code outside the model: the allowlist, the tier lookup, the capability and its verifier, the bus's subject permissions, the task credentials, the broker's and proxy's confinement, and the agent's IAM and RBAC. A profile's persona, its skills and the agent's own instructions are guidance. A prompt injection or a reasoning error can change what the model tries, and the controls above bound what it can do. Read-only on the cloud plane holds because of the `read-only` permission set and the read-only Kubernetes role, as [Security & IAM](/kube-agents/reference/security-and-iam/#what-that-means-in-practice) explains.

## Where to go next

- [Tier CRD](/kube-agents/operator/tier-crd/): tiers, their modes, and mapping people to them.
- [AgentProfile CRD](/kube-agents/operator/agentprofile-crd/): `allowedTiers`, tier ServiceAccounts, and what the operator renders per profile.
- [AgentSchedule CRD](/kube-agents/operator/agentschedule-crd/): built-in and user schedules, creators, and skip counts.
- [Security & IAM](/kube-agents/reference/security-and-iam/): the agent's Workload Identity, IAM permission sets and Kubernetes RBAC.
- [Credential isolation](/kube-agents/reference/credential-isolation/): where credentials live and every route the broker serves.

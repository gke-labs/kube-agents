# Declarative subagent profiles

- **Author:** [@bnaylor]
- **Date:** 2026-08-24
- **Status:** stage 3 in progress. Built: the `AgentProfile` CRD and what the operator renders
  from one (the ServiceAccount, the callout identity, the agent card). The execution model,
  routing, persona format and tiers are now decided in
  [`spec-profiles-dispatch.md`](spec-profiles-dispatch.md), which supersedes this spec where
  they differ (warm pools for interactive profiles, one generic cluster agent, no kanban).
- **Companions:** the A2A payload spec (`spec-a2a-payloads.md`) - envelope, subjects, task
  lifecycle; the NATS deployment spec (`spec-nats-deployment.md`) - streams, accounts,
  connection-time authz

## Purpose

This spec defines how a subagent becomes a declarative, first-class thing: a profile the
operator knows about, a pod per task, and a stream of status back to whoever asked. It
covers the profile format (a CRD, argued below), how a profile becomes a pod, how thinking
and status stream back to the originating session over the bus, and the task lifecycle -
spawn, done, killed, orphaned.

It ends with two worked profiles (the platform agent and a per-cluster agent) and an
explicit accounting of what the kanban board does today that this framework does not.
That last section is the checklist for retiring kanban. Nothing in it is allowed to
disappear silently.

## What a subagent is today

There is one operator-deployed pod per `PlatformAgent` CR. Everything we call an agent -
the chat front door, the platform agent, every per-cluster cluster agent - is a Hermes
profile: a directory under `$HERMES_HOME/profiles/<name>` on the shared data PVC, holding
`SOUL.md`, `config.yaml`, and skills (`agents/platform/scripts/profile_scaffold.py:1-14`).
Cluster agent profiles are scaffolded at runtime, one per managed cluster
(`agents/platform/scripts/cluster_agent_profile.py:66-78`), with names sanitized and
truncated to fit - which is why recovering a cluster's identity from its agent name is
already documented as unreliable (`docs/designs/agent-communication.md`).

A subagent invocation is a fresh OS subprocess in the same container: an orchestrator
files a kanban card, and the dispatcher spawns
`hermes -p <profile> chat -q "work kanban task <id>"` against the shared board
(`deploy/docker/patches/kanban_result_required.py:105`). Isolation between subagents is
whatever a process boundary gives you. They share the PVC, the pod's service account,
and the network identity. Concurrency is capped board-wide at 2
(`k8s-operator/api/v1alpha1/common_types.go:278-311`) because each worker is a few
hundred MiB inside one pod's memory budget.

The A2A demo already ran the target shape: a delegator builds a `V1Pod` in application
code (the demo's chatops delegator; the demo repo is not part of this repository), the
worker learns its task id from
env and pulls the task itself off JetStream, output streams back over the bus, and the pod
is deleted when done. It worked, and it also accumulated exactly the hacks this spec is
here to remove: pod specs assembled in application code, a `[thinking]` string prefix
standing in for a message type, an in-memory delegation map that dies with the delegator,
and no cancel path at all.

## The profile format is a CRD

The profile is a namespaced custom resource, `AgentProfile`, in the operator's existing
`kubeagents.x-k8s.io/v1alpha1` group. The argument:

- **Profiles are created at runtime, so install-time config is out.** Cluster agent
  profiles come and go with the clusters they watch - the reconciler creates one per
  discovered cluster and prunes on deletion (`agents/platform/scripts/cluster_agent_reconcile.py`).
  Helm values and image-baked templates cannot express that. Whatever the format is, it
  needs a create/delete API with admission validation, and the API server already is one.
- **The profile is where identity gets anchored.** The point of subagents-as-pods is that
  a subagent becomes something the enforcers can see. Three things have to agree for
  that: the KSA the pod runs as, the NATS user the auth callout grants (the deployment
  spec's identity-to-permissions map), and the persona the pod boots. One object the
  operator renders all three from, or they drift apart.
- **Defining an agent is a privileged act.** A profile grants bus permissions and a
  workload identity. With a CRD, who may create or mutate profiles is ordinary RBAC on
  one resource type, auditable in the API server log like everything else.
- **It's the house pattern.** The operator already reconciles `PlatformAgent` and
  `AgentPlugin`. Profile content mounted from an OCI image volume already exists for
  plugins (`k8s-operator/internal/controller/platformagent_manifests.go:1954`). A third
  CRD is more of the same machinery, not new machinery.

Rejected alternatives:

- **Today's shape** (image-baked templates plus PVC directories). Not declarative,
  invisible to Kubernetes, and the roster is a directory listing. This is what we're
  replacing.
- **ConfigMaps.** No schema, no status, and ConfigMap write access in the namespace
  would quietly become the right to mint agents with topic write grants.
- **Agent cards on the bus as the definition.** Cards are presence, not desired state -
  and the bus deciding who may exist on the bus is circular. Cards stay what the payload
  spec says they are: a runtime directory, published on startup.
- **A per-persona CRD zoo** (`ClusterAgent`, `AuditAgent`, ...). The personas differ in
  data, not shape. One resource type.

One deliberate non-decision: there is no separate template/instance split, no
`AgentProfileTemplate`. A profile CR is concrete - one per agent identity. The
per-cluster case is the reconciler stamping out one CR per cluster, exactly as it stamps
out profile directories today. The scaffolder is the template engine. We don't need a
second one.

"Profile" means two things in this tree, so to be plain about it: the CRD is the A2A side's
profile. The Hermes side's profile model (the platform and cluster templates the platform
agent scaffolds, the config overlay, `AgentPlugin.spec.targetProfile`) is a different thing
with the same name. The CRD does not absorb it. Both stay as they are until the Hermes-side
model is retired.

Relationship to the architecture set: `docs/architecture/06-api-and-data-contracts.md`
defines `kind: Agent` and 08 reconciles it into one isolated pod per agent.
`AgentProfile` is the concrete stage-3 resource on that road - profile-shaped identity,
pod-per-task execution. Whether the two objects merge or `AgentProfile` supersedes
`Agent` is settled in the 01-08 revision, which this design feeds; nothing here forecloses
either answer.

### What the CRD deliberately does not hold: task state

There is no `AgentTask` CR and no task status mirrored into the API server. Tasks live
on the bus: submission on `a2a.tasks.{profile}.{taskId}.in`, the executor's events on
`a2a.tasks.{profile}.{taskId}.events` and its supervisor's terminal on
`a2a.tasks.{profile}.{taskId}.supervisor`, status answered by replaying both. Both, not
just the first: a status-by-replay built on `…events` alone never terminates a task the
supervisor declared dead. Mirroring that into etcd would create a second source of truth
that is guaranteed to lag the first, plus an API-server write per status event. The
kanban board is a task database bolted to the side of the harness. The durable stream is
the task database now, and it comes with the audit story attached. The only Kubernetes
object a task gets is the Job that runs it, and that object carries no task semantics
beyond "the process ran here."

## The AgentProfile resource

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentProfile
metadata:
  name: platform
spec:
  description: >-
    One-paragraph routing description.  Feeds the agent card and the roster.
  persona:
    image: <registry>/kube-agents/persona-platform:2026.08 # /files: persona.yaml, instructions.md, skills/, mcp.yaml
  harness:
    image: <registry>/kube-agents/agent-worker:2026.08 # headless-contract runner + adapter
    model: model-default # via LiteLLM, as today
    maxTurns: 250
    # type: core-agent # optional; absent is core-agent
  tools: # each mounted read-only at /opt/tools/<name>, bin/ on PATH
    - name: helm
      image: <registry>/kube-agents/tools-helm:3.17 # /files/bin/helm
  bus:
    publishTopics:
      - agent.platform.upgrade-readiness
      - agent.platform.version-skew
    subscribeTopics:
      - shared.blueprint
  identity:
    serviceAccountName: agent-platform
  lifecycle:
    activeDeadlineSeconds: 3600
    ttlSecondsAfterFinished: 600
  concurrency: 2
  resources:
    requests: { cpu: 250m, memory: 512Mi }
    limits: { cpu: "1", memory: 2Gi }
```

| Field                                   | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `description`                           | The routing blurb - today's `CAPABILITIES.md` first line. Rendered into the A2A agent card.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `persona.image`                         | OCI artifact holding the persona (the neutral layout of #3656: `persona.yaml`, `instructions.md`, `skills/`, `mcp.yaml`) under the image's `/files` directory, mounted read-only at `/persona`. Image volume (with `subPath: files`), the `AgentPlugin` mechanism, including its fallback: where image volumes are unavailable (GKE Autopilot, Kubernetes below 1.35) an init container copies `/files` into an emptyDir with the operator's copier, so it needs no shell. One image works in both modes. Rendered by `k8s-operator/internal/profilepod`. (Decided 8/24: OCI-only, no `configMapRef` variant.)                |
| `harness.image`                         | The worker image: a harness speaking the headless CLI contract, wrapped by the bus adapter (below).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `harness.model`, `maxTurns`             | Model routing and the turn budget, as in profile config today.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `harness.type`                          | Optional: the harness the worker image runs, passed to the worker as `A2A_HARNESS` only when set. Absent is `core-agent`, the harness the worker image carries; `claude-code` is still accepted so an existing profile validates, and the operator refuses it with a condition. Pod configuration only: not on the card, and no bus subject or permission depends on it. A type the operator doesn't render refuses the profile (`IdentityReady` False, `HarnessNotSupported`).                                                                                                                                               |
| `tools`                                 | Optional list of `{name, image, imagePullPolicy}` (name at most 24 characters): OCI images of command-line tools, each with its payload under `/files` mounted read-only at `/opt/tools/<name>` (same mechanism and fallback as `persona.image`), and `/opt/tools/<name>/bin` put at the end of `PATH` in list order, so one tools image serves every harness. A tools image holds no credentials; a tool that needs them gets them from the broker, per task. Rendered by `k8s-operator/internal/profilepod`.                                                                                                                |
| `bus.publishTopics` / `subscribeTopics` | Topic grants beyond the task subjects every executor gets. The operator renders these into the auth callout's identity-to-permissions map; the deny-by-default posture is the deployment spec's.                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `identity.serviceAccountName`           | The KSA the pod runs as. Optional. Absent means the operator creates a KSA with **zero** RBAC bindings, which is the default posture - the token exists to authenticate to NATS, not to talk to the API server.                                                                                                                                                                                                                                                                                                                                                                                                               |
| `clusterRef`                            | (Cluster agents only.) `{projectId, cluster, location}` as structured fields. The operator renders the scoped read-only kubeconfig from it. This also ends the parse-the-sanitized-name problem: the cluster identity is spec data, not a naming convention.                                                                                                                                                                                                                                                                                                                                                                  |
| `yieldToPinned`                         | Optional, default `false`. A task addressed to this profile for a cluster that has a pinned profile (`clusterRef`) goes to the pinned profile, unless that profile sets `scriptsOnly`. The generic cluster agent sets it; a specialist leaves it unset and keeps tasks addressed to it by name (#5435).                                                                                                                                                                                                                                                                                                                       |
| `lifecycle.activeDeadlineSeconds`       | Hard ceiling on one task's wall clock, enforced by Kubernetes. The clock starts at Job spawn - queue time is bounded separately by `queueTimeoutSeconds`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `queueTimeoutSeconds`                   | Optional, default 3600. How stale a queued submission may be before the dispatcher refuses to run it: at dequeue, if the message's JetStream server ingest timestamp is older than this, the dispatcher acks and publishes terminal `failed` (`reason: queue-deadline-exceeded`) instead of spawning a Job. A burst past `concurrency` cannot silently execute hours-stale diagnostics. The arbiter is the server ingest time, deliberately - the envelope's `ts` is publisher-asserted, and a freshness guard keyed to a spoofable field is not a guard.                                                                     |
| `lifecycle.ttlSecondsAfterFinished`     | How long a finished Job lingers for `kubectl` inspection before GC.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `concurrency`                           | Max simultaneous tasks of one kind for this profile, across its tiers: top-level tasks and delegated children are each counted against it. A cap, not a guarantee: the install ceiling and the warm pool's pods can hold a task below it. Replaces the board-wide `max_in_progress`, per profile instead of global. Rendered onto the agent card (`concurrency`), from which the gateway tells a requester at submit that the profile is at it (the at-limit notice, #8830).                                                                                                                                                  |
| `delegates`                             | Optional, default `false`. The profile's tasks may delegate; the gateway refuses a delegation from a profile without it (`delegation.profile-not-delegating`, #6789). Rendered onto the card, and onto the worker as `A2A_PROFILE_DELEGATES=true` in place of `A2A_DELEGATE_TOOL=off`, so its worker offers the delegate tool and a task that delegates waits open for its children (`spec-chatops-gateway.md`, "The profile parent's wait"). On a `scriptsOnly` profile it serves a script run a per-task delegate socket for script children instead (`profile-worker-hooks.md`).                                           |
| `allowedTiers`                          | Optional, default `[read]`. The tiers this profile may run at, `read` and `unattended` (#3660, "Tiers and identity"). A task runs at its requester's tier and the dispatcher refuses one whose tier is not listed; a pinned production profile might allow only `read`. Tier is authority, so it lives on the CR, never in the persona.                                                                                                                                                                                                                                                                                       |
| `parameters`                            | Optional. The task parameters the persona declares, `[{name, required}]`, at most 16 (amended 10/28, #3655). The gateway routes cluster work by them and the dispatcher refuses a submission missing a required one, since neither can read the persona image; the worker refuses to run when this list and the persona's differ.                                                                                                                                                                                                                                                                                             |
| `targetShape`                           | Optional, with one value, `namespace`: the mark of a bound profile, as [`profile-namespace-bound.md`](profile-namespace-bound.md) proposes it ("The profile and the binding"). The CRD holds a profile with the mark to the closed list of fields of that proposal. It refuses each other field, the tier name `unattended` and a parameter named `project`, `location` or `cluster`, and the profile must declare `namespace` as a required parameter. The operator refuses a marked profile with a `Tier` of the mode `unattended` under another name, and reads the mark for that and for the warm pool (below the table). |
| `resources`                             | Pod resources. Default is the demo-proven class: 250m/512Mi requests, 1 CPU/2Gi limits.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |

Everything here renders on every install; the `spec.mode` switch that once held it dark
is gone.

The operator reads `targetShape` for the warm pool: the pool worker of a profile with the mark
ends after each task that reached its start, and the kubelet starts its container again, so
the restart of the container, with the kubelet's back-off, is added to the time between two
tasks. No other component reads the mark yet.

As built, the CRD reserves the name `platform`, because the Hermes bridge is that addressee's
executor, and refuses a new profile named `session`, the gateway's session route (one created
before that rule keeps working), and `resources` and `concurrency` are required rather than defaulted. The example
above and the platform worked profile below are design sketches from before the CRD existed.

## How a profile becomes a pod

**Amended 10/22 (#3655, #3660):** profile pods and their ServiceAccounts run in their own namespace, `<agent-ns>-profiles`, not the CR's, so profile work never takes a session slot. The chart creates it, and the operator renders its pod quota (the warm workers, a surge pod per warm pool, and `spec.harness.tuning.profiles.ceiling` for Jobs) and a fence that lets its pods reach DNS, the bus, LiteLLM and the credential broker's credentialed port only (and `<agent>-kube-proxy`'s port once that proxy admits profile workers). The rest of this section describes the Job-per-task path and changes with the dispatcher PRs, as #3660's "Changes to companion specs" lists.

**Submission is a message, not an API call.** An orchestrator delegates by publishing a
`kind: message` envelope to `a2a.tasks.{profile}.{taskId}.in` - the profile is the
addressee token, and `to` agrees with it. Profile names are reserved addressees in the
directory, and "who may delegate to which profiles" is a connect-time publish grant on
exactly these subjects. That is the entire client-side surface -
the requester needs zero Kubernetes permissions to delegate. (The demo's delegator
carried a Role with pod create/delete/watch; that goes away.)

**The dispatcher turns messages into Jobs.** A dispatcher controller in the operator
binary holds one durable consumer per profile on `a2a.tasks.{profile}.*.in`. The
dispatcher and the janitor run under the operator manager's leader election - the
`--leader-elect` machinery the operator already ships, required on the operator Deployment (the chart passes `--leader-elect`) -
so "one dispatcher" and "exactly one final event" are elected properties, not deployment
accidents. Scaling the operator for HA changes nothing here: followers hold no
consumers. Only a
task-starting submission renders a Job: before creating, the dispatcher checks the
task's `…events` and `…supervisor` subjects, and both empty means new task. A task with events already is not
the dispatcher's business - follow-ups, steers, and cancels for a live task belong to
the in-pod adapter, and `…in` traffic for a task with a terminal event is acked with a
warning and no Job. Without that check, a follow-up or cancel arriving after
`ttlSecondsAfterFinished` GC'd the Job would resurrect a completed task, and every steer
against a running Job would burn an API-server create on a 409. Session-addressed
subjects are not in its grants at all. Per-profile consumers also isolate backlogs: a
capped or crash-looping profile's unacked redeliveries cannot head-of-line block another
profile's dispatch. Notes on the mechanics:

- The Job name derives from the taskId, so Job creation is idempotent - a JetStream
  redelivery hits `AlreadyExists` and acks. Combined with envelope dedup this is the
  claim/lease story: there is one dispatcher, and creates are idempotent, so
  double-execution needs no lock table. The events-check above also closes the GC
  window: a redelivery arriving after `ttlSecondsAfterFinished` reaped the finished Job
  finds the terminal event on the stream and does not re-create.
- The dispatcher acks _after_ the Job is created. A dispatcher restart replays
  unacked submissions from the durable consumer - the queue is the stream, and there is
  no in-memory delegation map to lose.
- `concurrency` is enforced here: submissions beyond a profile's cap are redelivered
  with backoff until a slot frees. Nothing is dropped; the stream holds the backlog.
- A new profile's first dispatch waits on its `BusCredentialsReady` status condition -
  the deployment spec owns why (auth-callout propagation). The rule that gate reads is
  the one the gateway's creation gate ships: one callout replica ready on the current
  spec, taken from the callout Deployment's status, not the all-replicas condition on the
  `PlatformAgent` - a per-profile gate built on that reading reinstates, per profile, the
  indefinite hold on a quota-capped cluster that the deployment spec's 9/17 amendment
  removes for the gateway. Submissions queue on the
  stream meanwhile. Note the name is already taken by a coarser condition: until this
  CRD exists it lives on the `PlatformAgent` and means "the callout is ready and serving
  a map" rather than "this profile's user is served". The deployment spec records both
  readings so the two do not silently collide when profiles arrive.
- At dequeue the dispatcher checks queue staleness against `queueTimeoutSeconds` using
  the message's server ingest timestamp (see the field table for why not `ts`), and
  refuses stale work with a terminal `failed` rather than running it late.
- The demo created the pod first and published the task second, and papered over the race
  with a stream lookup. This ordering is the fix: the pod exists _because_ the message
  is already durable, so the worker's task fetch cannot miss.

**Amended 10/28 (#3655):** the dispatcher is its own Deployment (`<agent>-a2a-dispatcher`,
one replica, replaced with `Recreate`), not a controller in the operator, and it reads one
shared durable per (profile, tier, kind) on `PROFILE_SUBMITS` (`a2a.submit.>`) rather than
one per profile on `…in`. Ack-after-create is replaced by holding: the dispatcher keeps each
submission unacknowledged for the task's whole life, with in-progress acks, and acks it
only when the task ends (the worker's final lease renewal, an expired lease, or a passed
deadline). A restart therefore redelivers every held task, and the task's lease record
decides whether it is re-adopted, failed or dispatched. A submission past
`queueTimeoutSeconds` gets terminal `rejected` with `reason: queue-timeout`, since nothing
ran, in place of the field table's `failed` and `queue-deadline-exceeded`. The design spec's
"Admission and holding" ([`spec-profiles-dispatch.md`](spec-profiles-dispatch.md)) has the
rest.

**The Job.** `backoffLimit: 0` - Kubernetes does not get to re-run an LLM task that may
have half-performed side effects. Retry is a decision for the requester, made against the
terminal event (see lifecycle). `restartPolicy: Never`, `activeDeadlineSeconds` and
`ttlSecondsAfterFinished` from the profile. The pod spec follows the demo's worker
posture: non-root, scratch on an emptyDir, no secrets. Two deltas from the demo:

- **Model auth is Workload Identity, not an API key.** The harness talks to the model
  through the Vertex backend (or LiteLLM as today). No per-worker Anthropic key in a
  Secret.
- **The pod does mount a KSA token - for the bus.** The demo set
  `automountServiceAccountToken: false` and connected to an unauthenticated NATS. Here
  the deployment spec's auth callout validates a KSA token at connect, so the pod gets a
  projected token volume, audience-bound to NATS, short-lived. API server access is
  still nil for the default profile (a KSA with no RoleBindings has a name and nothing
  else). Automount stays off; the projected volume is explicit.

Env is minimal, and this list is the design's intent rather than the rendered set --
`a2a/gateway/spawn.go` is what the spawner actually writes: `TASK_ID`, `PROFILE`,
`NATS_URL`, and `A2A_ORIGIN_SEQ`, plus (9/9, with the capability envelope)
`A2A_AUTHORITY_SCOPE` and `A2A_CAPABILITY_REQUIRED`. Those two are rendered from the
gateway's own resolved settings rather than passed through from its environment,
because the scope the executor checks a capability at has to be the scope the gateway
minted it under, and because a mixed-version install has to relax both halves together
or the gateway mints nothing while the executor insists on a capability. A profile pod
also needs `A2A_POD_NAME` from the downward API and `A2A_PROFILE_EXECUTOR=true`, which
tells the adapter it is a profile pod rather than a session pod that lost its session
name. A session pod with the cluster view also gets `CREDENTIAL_PROXY_SESSION_TOKEN_FILE`, naming a file on a
memory-backed emptyDir the spawner mounts at `/var/run/kube-agents/task-token`, where the worker
writes a turn's own credential for that turn only (#5624; `spec-a2a-payloads.md`, "Session turn
credential"). Everything else -
prompt, correlation, context - is in the task message, which the adapter fetches by the
stream sequence `A2A_ORIGIN_SEQ` names rather than by scanning the subject. The spawner
knows that sequence because it publishes the submission before it spawns the pod, and the
ack carries it. The variable can also read `unknown`, from a spawner that could not tell;
absence means an older spawner. Both send the adapter back to the subject scan, which is
correct only while the submission is still the head of the subject.

**The adapter.** Inside the pod, a thin adapter sits between the bus and the harness.
It fetches the task message, opens its own ephemeral consumer on the task's `…in`
subject positioned just after that message - this is where live input arrives, because
the `…in` subject has two reader roles by design: the dispatcher for new tasks, the
executor for everything after the submission - publishes `submitted`, drives the harness
over the headless contract (`-p`, stream-json in/out), maps the harness's output stream
onto A2A events (next section), forwards cancels, steers, and follow-up input onto the
harness stdin, publishes the terminal event, and exits with a matching code. Ephemeral,
deliberately: a rehydrated session's fresh pod opens a fresh consumer with no durable
name to collide with its predecessor's. The adapter is stage 3 code. The
client library under it (envelopes, dedup, resilience contract) is stage 1's.

**Discovery.** The operator publishes an agent card to `a2a.agents.{profile}` when a
profile lands and a tombstone when it is deleted, rendered from `description`. Deletion
is finalizer-ordered: the tombstone publish precedes finalizer removal, and reconcile
republishes the card whenever a live CR's directory entry is missing or tombstoned,
or is not the card the profile renders, including a card with a key the operator
doesn't render (a newer operator's, left by a rollback; #9485) -
level-triggered, so a crash on either side of a delete converges instead of leaving a
stale card routing traffic to a profile that no longer exists. The chat
front door's roster becomes a read of the directory stream instead of a listing of
profile directories. Same information, but it exists whether or not any worker is
running.

What the operator renders per profile, as built (amended 10/6):

- The ServiceAccounts: one per allowed tier, `agentprofile-<profile>-<tier>`, in the
  profile namespace, token automount off, no RoleBinding anywhere (amended 10/23). They
  carry the profile's name and UID instead of an owner reference, which can't cross
  namespaces. A profile that names its own in `identity.serviceAccountName` gets none
  created, and may then allow only one tier. A profile may not name a ServiceAccount name
  the operator uses for the agent (the agent's, the session pods', the callout's, and so on)
  or `default`.
  Those are refused with a condition, and the profile renders nothing.
- The callout identity: one entry per profile and tier in the PlatformAgent's identity map,
  user `profile-<profile>-<tier>`. A tier's entry adds the dispatch subjects for its own pod
  (`a2a.dispatch.<profile>.<tier>.<pod>`, plus `.accept` and `.lease` to publish) and no KV
  grant: the dispatcher is the only writer of `PROFILE_LEASES`. A static
  entry cannot work here. Every pod of a profile publishes as the profile, but two of them
  running at once need their own consumers and inboxes, and a shared consumer name or a
  wildcard one is worse than either. So the entry narrows on `profile`. It carries the
  profile name and its topic grants, never subjects. The callout derives the dispatch subjects
  and the inbox from the profile, the tier and the attested pod name. It derives a task's
  subjects on a task connection only (next bullet), with the consumer names and the inbox from
  the pod name and the task. A refused profile is left out of the map rather than
  failing it for everyone.
- Per-task credentials (#3889). A worker gets two connections. Its pod connection,
  which presents the ServiceAccount token alone, gets the dispatch subjects, its inbox and
  its topics, and no task subject. On the `helpers` profile's `unattended` tier only, while the map the callout
  serves holds the curator's own identity (the operator writes it only when it renders the
  curator), the pod connection also gets the curator's subjects: publish on `a2a.memory.query`
  and `a2a.topics.agent.platform.curator-outcomes`, and subscribe on
  `a2a.memory.reply.<pod>.>`, its own reply prefix. A pod name that isn't one subject token
  gets none of the three. The memory sweeps' helper scripts are to use these (#9951), once a
  script entry can opt into the bus; a script without that opt-in has no bus connection. After it accepts a task it opens a task connection with the token as the
  connection token and a task credential as the password. The dispatcher signs the
  credential (`a2a/taskcred`) and sends it on the confirm as `taskCredential`, with a
  `proxyToken` for the credential proxy when the task names a cluster (contract addendum 8;
  [the dispatch design](spec-profiles-dispatch.md) has the details). The callout refuses it
  unless its pod name and UID are the pod the token is bound to, and its profile and tier
  are the entry's. The task connection gets that one task's `.events` publish and its
  three consumers, filtered exactly on the task. They and its inbox are named for the task, not the pod
  (`<pod>_<task>-origin`, `-in`, `-events`, and `_INBOX.<pod>_<task>`), because a consumer's
  info, pull and delete subjects carry only its name, and a pod-named consumer would be
  reachable from the pod's next task. A credential may run to the callout's maximum task
  lifetime, measured both from now and from its issue time. That is 6h until #4121's
  operator renders it from the profile deadline cap, and it can exceed the grant TTL. A setting the callout can't use refuses every task credential, never
  falling back to 6h, and the callout keeps serving everything else. The connection's JWT
  still expires at the earlier of the credential and the grant TTL, and the worker
  reconnects with the same credential. The password carries the credential because the
  server copies CONNECT's `jwt` field into its `$SYS` advisories and `connz`, and a refused
  connection would publish it. The operator generates the task-signing key beside the
  callout's keys, in a Secret that only the dispatcher mounts, and
  renders the public half into the callout's environment. A worker runs no task for a
  confirm that carries no task credential.
- Proxy confinement (#3889). A worker's `gcloud` is the credential-proxy shim, and so is
  its `kubectl` until the operator routes it through `<agent>-kube-proxy`. The shim reaches
  the shared broker, not a proxy in the worker's pod (one there could
  ask the metadata server for the broker's Workload Identity token). `worker-adapter` also
  carries a loopback proxy that sends `kubectl` to `<agent>-kube-proxy`; it holds no
  upstream credential, and it starts only when the worker pod has `KUBE_PROXY_URL`, which
  the operator sets once `<agent>-kube-proxy`'s side below is applied and rolled out, unless its
  `A2A_PROFILE_KUBE_PROXY` is set to anything but `true`; `kubectl` then goes through that proxy and `gcloud`
  stays on the broker ([the kube-proxy design](kube-proxy.md#11-deployment-topology-in-kube-agents)).
  The operator renders `<agent>-kube-proxy`'s side of that path from the values
  below: the audience, the identity map, the signing key and the max lifetime on its
  Deployment (the workers on neither of its own caller lists), the profile namespace on its
  fence, its pod read in the profile namespace and a copy of its CA bundle there. The broker gives the
  worker's `kubectl` and `gcloud` a role of its own, `profile`, by the audience `kubeagents-credential-proxy-profile`: the exec
  route, `kubectl` and `gcloud` only, with the session pods' `kubectl` flag allowlist; with a
  task credential, the MCP relay for Developer Knowledge's two document reads alone
  (`mcp_policy.PROFILE_SERVER_TOOLS`); the Cloud API relay for the Monitoring, Trace and Logging
  reads on the project of the task (`PROFILE_API_RELAY_RULES`); the version-control routes under the permit rule
  below; and the audit-report store's `/v1/audit-reports` routes under the reports allowlist,
  the own-stream rule (#5622) and the builtin-schedule write rule (#5619,
  [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §1 item 4).
  What the exec route, the MCP relay, the Cloud API relay, the audit-report reads and the forge-text
  version-control reads return to this role, and to the session role, has every credential
  shape replaced with `[REDACTED]` first (`REDACTED_OUTPUT_ROLES`;
  [`credential-isolation-design.md`](../credential-isolation-design.md#cli-commands)).
  The operator renders the audience, an identity map from each tier's ServiceAccount to its
  (profile, tier) (from the callout map's profile entries), and the task-signing public key
  (`A2A_TASK_SIGNING_PUBLIC_KEYS`). It newly reserves five names against `spec.deployment.env`:
  `CREDENTIAL_PROXY_PROFILE_AUDIENCE`, `CREDENTIAL_PROXY_PROFILE_IDENTITIES`,
  `A2A_TASK_SIGNING_PUBLIC_KEYS`, `A2A_TASK_CREDENTIAL_MAX_LIFETIME` and
  `A2A_TASK_SIGNING_SEED_FILE`; `CREDENTIAL_PROXY_ALLOWED_CALLERS` was reserved already.
  **Amended 12/4 (#8155):** the identity map is a file. The operator writes it to its
  `<agent>-profile-identities` Secret, mounted on the broker and `kube-proxy`, and renders
  `CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE` and the map's hash,
  `CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256`, both newly reserved. The profile
  ServiceAccounts are no longer on the broker's callers: the profile audience admits the map's
  keys.
  **Amended 12/10 (#8155):** the map's hash is rendered only on a proxy in rollout fallback,
  one the operator can't confirm from its replicas' reports. Elsewhere a binding changes no
  pod template, and each replica reloads the mounted file.
  **Amended 11/5 (#4471):** the operator renders the max lifetime, one value for the callout,
  the broker and the dispatcher. The broker's fence admits the profile namespace and
  the profile namespace's fence lets it out to the broker's credentialed port.
  - The shim reads the dispatcher's `proxyToken` from `CREDENTIAL_PROXY_TASK_TOKEN_FILE` on
    every call and sends it in `X-Kube-Agents-Task-Credential`, never in the body. The
    broker verifies it in Python (`task_credential.py`, held to `taskcred.Verify` by golden
    fixtures in `a2a/taskcred/testdata`) and binds it: its pod and pod UID must be the ones
    the TokenReview attests, and its profile and tier the ServiceAccount's map entry. It logs
    the credential's `jti`, never the token. A credential that fails refuses the request. No
    credential leaves the caller local-only commands: `gcloud version`,
    `kubectl version --client`, `--help` on a command, and the `kubectl config` reads
    `get-contexts` and `current-context`, the ones the read-only policy admits (`config view` is refused, since
    `--flatten` prints credentials). The confinement asks the policy rather than
    mirroring it: `--help` on a command the policy refuses (`kubectl apply --help`,
    `gcloud init --help`) gets the policy's own refusal. A local-only command runs
    isolated, against no kubeconfig and with no `get-credentials` handling, with or
    without a credential, so `get-credentials <cluster> --help` is a help read.
    `gcloud config` and `gcloud auth` are refused whole, since even their reads print the
    broker's own account and default project.
  - Version control (#3993). `/v1/vcs/` admits the profile role, and every verb there needs a
    valid task credential: one with no credential is refused before the body is read, not
    run local-only. The reads (`clone`, `proposal-view`, `proposal-list`, `proposal-commits`,
    `branch-view`, `identity`, `issue-list`, `issue-view`, `capabilities`) need nothing more, except that an
    `issue-list` whose `query` is not plain words (a `:`, quote, backslash or parenthesis,
    or `OR`, `AND` or `NOT` as a word), or whose label names hold a quote or a backslash, is
    refused (`PROFILE_QUERY_QUALIFIER`, rule `caller.vcs-query`): GitHub composes those
    fields into a search ahead of its own `repo:` qualifier, and any of them could add a
    qualifier, swallow that one, or make it an alternative, reaching past the managed
    repository. An `identity` with no `repository` answers the install's managed
    repositories instead (`{managedRepositories: [host/path, …]}`), the names every verb is
    held to, with no repository resolved and no forge called, so a task that names none can
    find the one it may use. `capabilities` skips the managed list for every other caller;
    for this role the dispatch resolves the repository and asks the list before the verb runs,
    and refuses a project repository. `publish`,
    `proposal-create` and `proposal-update` also need the credential's `permits` claim to hold
    `vcs:proposal-create`, which the dispatcher mints only when the submission's
    `changeRequested` is true, and only the gateway sets that, for a structured confirm. The
    claim is a closed list of strings, allowed only on the `credential-proxy` audience: an
    unknown permit, a malformed list or a `permits` key on a `nats` credential refuses the
    token, in both verifiers. The permit names no repository; the managed list bounds where
    every verb lands, a permitted write included. The permit names one task, so its writes
    reach only what that task made (#6400): `publish` a branch the task already published, or
    one absent from the remote, claimed by the first task to publish it; `proposal-create`
    only from a branch the task published; `proposal-update` only on a proposal the task
    opened (`PROPOSAL_NOT_THIS_TASKS`, rule `caller.vcs-ownership`). The record is the one
    stateful broker pod's own memory, so a restart refuses a task's later writes rather than
    permitting anyone's. Under the permit the writes are also held
    to the install's own work (`VcsBroker.require_agent_proposal`, profile role only, rule
    `caller.vcs-ownership`): `proposal-update` only on a proposal `forge.is_agent_pull_request`
    calls the install's (opened by the credential's login, from a branch under
    `platform-agent/`, in this repository rather than a fork); `publish` only to a branch
    under `platform-agent/`, and, `advance` or not, onto a branch carrying open proposals only
    when every one passes that same test (a full or truncated list is refused, and `advance`
    still needs one open proposal); `proposal-create` only from a bare `platform-agent/` branch
    of this repository, with no field beyond `repository`, `title`, `body`, `source`, `target`
    and `draft`, so `owner:branch` and any source-repository field are refused. None of the
    three reaches `platform-agent/schedule` or a branch below it, a schedule's branches
    (`docs/designs/unattended-write-permit.md`, row 7): the `branch` of a `publish`, the
    `source` and the `target` of a `proposal-create`, and the head branch of a
    `proposal-update` are refused there with code `SCHEDULE_BRANCH_RESERVED` under rule
    `caller.vcs-schedule-branch`. A
    `proposal-update` carries only `repository`, `number`, `title` and `body`: a label edit
    (`labelsAdd`, `labelsRemove`, or any key naming labels) is refused even on the install's
    own proposal, with code `PROFILE_LABELS_FORBIDDEN` under rule `caller.vcs-labels`, since a
    hold or an approval label is a person's call. A `branch` or `source` must be the bare
    name: `refs/heads/...` and `heads/...` are refused, because `publish` pushes the name as
    given. A credential that cannot name its login is refused where a login is compared: on
    `proposal-update`, and on a `publish` onto a branch that carries open proposals.
    The shell's `publish` is held to the same prefix (rule `caller.vcs-branch-namespace`) and
    keeps its own, weaker `advance` bar. Every other verb is refused: `snapshot`,
    which is not in the profile's set, and every other write, `branch-delete`
    among them. The shim sends the credential on these calls as it does on an exec. Known
    limits: a task that names no cluster gets no targeted `proxyToken` (at most a report
    credential, which the broker refuses here unless its table lists the run's schedule on its
    profile, or a repository-read one, below), so it reaches no version-control verb unless its
    profile sets `spec.repositoryReads` or the broker lists its schedule; and `submit-suggestion` deletes a spent branch with
    `branch-delete`, so on a profile worker that one path is refused.
  - A report credential (no target, a tier in unattended mode and a trigger; #5619) is refused on
    `/v1/exec` and the MCP relay before any of this runs.
  - A repository-read credential (no target, `repo_read`; #8290) is refused on every route but
    seven version-control read verbs, `/v1/exec` and the MCP relay included, before any of this
    runs. The dispatcher mints it for a `read`-tier task naming no cluster of a profile that
    sets `spec.repositoryReads`.
  - An audit-report-read credential (no target, `audit_report_read`; #10882) is refused on every
    route but six reads of the audit-report store, `/v1/exec` and the MCP relay included, before
    any of this runs. Nothing mints it yet.
  - With a credential, every call is held to its target (`task_confinement.py`). Every
    `kubectl --context`, `--kubeconfig` and `kubeconfigContext` must name the target, and a
    call naming none gets the target, not the host cluster; `--cluster`, `--server`, `--user`
    and `--insecure-skip-tls-verify` are refused. `gcloud --project` must be the target's, and
    a missing one is set to it, not the broker's default; `--cluster`, `--location`,
    `--region`, `--zone` and `-z` must be the target's, past the exceptions under
    Known limits; `--zones` and `--regions` are refused; `get-credentials` must name the target
    exactly; `--impersonate-service-account`, `--account` and the other identity flags are
    refused; reads with no project scope (`projects list`, `organizations`, `billing`,
    org-scoped `asset` searches, `storage`) are refused; and a `projects/<id>/...` name in any
    argument must name the target. gcloud is held to an allowlist of its own
    (`GCLOUD_CONFINED_COMMANDS`): each read says how it names a project (by `--project`, by a
    positional project id, by a metrics scope, by a `<location>-docker.pkg.dev/<project>` or
    `gcr.io/<project>` image path, by a required `--scope=projects/<id>`, or by a required
    quota consumer, `--consumer=projects/<id>`), and a read the policy admits but the table
    doesn't name is refused, so a later addition to the read list fails closed. Each argv is parsed once,
    with the CLI's flag arity; a flag whose value starts with `-` when written apart from it,
    or with `--` when written `=value`, is refused, as is an unknown flag. The broker runs
    the argv rebuilt from that parse (the command words, then each flag as one
    `--name=value` token, then positionals), and its executor reads the parse for the
    kubeconfig, isolation and `get-credentials`, never parsing the argv again. The shim honours no
    `KUBECONFIG` or `CLOUDSDK_*` override for a task, and says so. The one exception is on a worker
    routed through kube-proxy, whose stock `kubectl` reads `KUBECONFIG`: there a `get-credentials`
    files its loopback kubeconfig where `KUBECONFIG` names it, if that path is directly in the
    kubeconfig directory and isn't a symlink. The file names the cluster the broker chose and
    carries no credential (#7965). Profile calls hold at most
    `CREDENTIAL_PROXY_PROFILE_SLOTS` (default 4) of the broker's command slots, clamped to the
    background share: profile work is background, which holds at most the admitted count less two,
    so on a pod that admits three or more, interactive work keeps two admissions ([`credential-broker-exec-tier.md`](credential-broker-exec-tier.md) §4.2).
  - Nothing may change what a later bare command targets. `gcloud config set`, `unset` and
    `configurations`, and every `kubectl config` write (`use-context`, `set-context`,
    `set-cluster`, `set-credentials` and the rest) are refused with or without a credential.
    And the injection is unconditional: every credentialed `kubectl` call carries `--context`
    for the target, and every `gcloud` call `--project` (a GKE call `--location`, a node-pool
    call `--cluster`), so a stored default changed some other way still can't move a call.
  - A log read leaves out the container logs of the profile namespace and of the platform
    namespace: a `gcloud logging read` gets a filter clause, and a `kubectl logs` there, or with
    `--all-namespaces`, is refused (`caller.profile-log-read`).
  - Known limits. It is a confinement layer over the broker's IAM, not a sandbox. A project
    named by number is refused; one inside a `--filter` or `--format` expression, or in a form
    the allowlist doesn't parse for a command it admits as flag-named, is bounded by IAM
    alone. A zonal read under a regional target, or a regional read under a zonal one, is
    refused rather than matched, except that capacity advice may name a zonal target's region,
    a `compute regions describe` names the target's region, and the recommender may name a zone
    of a regional target's region. A warm pod's credential stays
    valid until its task's deadline plus the skew: the adapter removes the file at task end,
    and a broker check that a newer credential supersedes an older one would need per-pod
    state across replicas. A change to the identity map re-renders the broker's environment
    and so restarts it.
- The card: the operator is a bus principal for this and nothing else. Its entry publishes on
  `a2a.agents.*` and direct-gets the directory, so reconcile can tell a missing or stale card
  from a current one. The grant is a wildcard over the profile token because callout grants are
  fixed for the life of a connection, and a profile created later still has to be publishable.

One limit of what is built. Nothing sweeps directory entries
that have no profile: a profile deleted while its agent was still on `spec.mode: today`, before
that mode went, released its finalizer with no tombstone, because there was no bus to publish one
on, and its entry stays on the bus's PVC until the operator gains a read of the whole directory.

Profile names and session names share the addressee space on `a2a.tasks.>`. A profile named
exactly like a live session pod (`<profile>-<animal>-<hex>`) would get that session's events
subject. Only `platform` and `session` are reserved. Matching the session shape would mean a regex that has
to track how the gateway mints names, and creating an AgentProfile is already a privileged act.

The CR binds to the PlatformAgent in its namespace. The field table has no agentRef, and with
two agents in one namespace (only possible with the singleton webhook off) a profile renders
nothing. The name `platform` is reserved: it is the Hermes bridge's addressee. So is `session`,
the gateway's session route, for new profiles.

Spawn latency is the demo's: roughly 5-10 seconds to first streamed output with a warm
node and pre-pulled image. Fine for delegated tasks, which today sit in a 5-second
dispatch poll anyway.

## Thinking and status, back over the bus

Everything a worker emits rides `a2a.tasks.{profile}.{taskId}.events` as the payload
spec's two
event kinds. The originating session is already subscribed - streaming is how the bus
works. Correlation is `taskId` for the task and `correlationId` for the thread. A child
task inherits its parent's `correlationId`, so one identifier still spans the user's
question, the delegation, and the result.

The demo taught the anti-lesson here: it shipped thinking as a `[thinking] ` string
prefix inside message chunks, progress as a `[progress] ` prefix, and made the UI
pattern-match text. The rendering pain was immediate and is documented in its tweak
notes. Prefixes are not a protocol. Instead:

**`status-update` carries state transitions only** - `submitted`, `working`,
`input-required`, and one terminal event with `final: true`. Not progress, not tool
chatter.

**`artifact-update` carries the streams, as named artifacts.** Seven reserved names:

| Artifact name | Content                                                                                   | Producer                                               | Default consumer                                                                                                                            |
| ------------- | ----------------------------------------------------------------------------------------- | ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `result`      | The deliverable, chunked per A2A chunking rules                                           | harness output                                         | posted to the requester, laid out as a chat message where it has one (payload spec, Chat messages), with the step line left out of the text |
| `thinking`    | Thinking/reasoning deltas                                                                 | adapter, from the harness stream                       | debug views only                                                                                                                            |
| `activity`    | Tool-call trace: one entry per tool invocation; a live view that can lose an entry        | adapter                                                | debug views; for a profile task, the [per-tool record](profile-worker-hooks.md#the-per-tool-record) is the adapter's log line               |
| `progress`    | Agent-authored milestones - the heartbeat-note replacement                                | an explicit progress tool exposed to the agent         | rendered to chat at zero model cost                                                                                                         |
| `delegate`    | A session's request to hand a task on: one data part (`lib.DelegateRequest`)              | adapter, from the harness's delegate tool              | the gateway, which mints the child or refuses; never rendered to chat                                                                       |
| `turn`        | One finished turn's answer on a task with more turns queued, chunked like `result`        | an executor that queues follow-ups (the hermes-bridge) | renderers post it as it completes; never the deliverable - the last turn's answer is `result`                                               |
| `notice`      | A post of its own, mid-task, optionally with a chat message (payload spec, Chat messages) | the executor                                           | the gateway, which posts it once                                                                                                            |

This maps one-to-one onto what exists. Kanban heartbeat notes become `progress` updates:
the gateway's notifier can render them into a rolling chat line without waking any model,
which preserves the property that mid-run visibility costs no LLM turn
(`deploy/docker/patches/kanban_progress_lines.py` is the bar to meet). The chat display
modes survive as a rendering policy: default mode shows `progress` and terminal events,
debug mode adds `activity` and `thinking` - the same split the Google Chat `mode` field
draws today (`platformagent_manifests.go:1348-1371`).

Artifact names are data, so the set can grow without touching the envelope or the payload
spec. These seven are reserved so that renderers and the audit tooling can rely on them.

Deviation, recorded 8/31: the worker adapter as first built (ahead of its stage 3
slot, for the gateway's session workers) produces `progress` from the model's own
narration, not from an explicit tool. It maps the harness's assistant text blocks to
`progress` chunks (thinking deltas to `thinking`, tool calls to `activity`), so the
milestones are whatever the model chose to say out loud, at the model's cadence. The
rendering path is unaffected - the gateway's rolling line consumes them the same way -
but "agent-authored milestones" overstates what rides the artifact today. What closes
it: the adapter exposing the progress tool (the demo used an in-process MCP server for
this) and mapping only its calls to `progress` - the rest of the stage 3 adapter work.

**Input flows the other way on the same subjects.** A worker that needs a human lands on
`input-required` with a message saying what it needs - the `needs_input` escalation, now a
first-class task state. The requester (or the gateway, relaying a human) publishes a
follow-up `message` on `…in`, and the adapter injects it into the harness stdin. The
same path handles unsolicited mid-run steering, which today is `kanban_comment` plus a
patched injection hook. The stdin stream is the inject API this harness family actually
has. Nothing to black-hole.

## Lifecycle

**Spawn.** Covered above: durable submission, idempotent Job create, adapter publishes
`submitted` then `working`.

**Done.** The adapter publishes the terminal `status-update` (`completed`, `failed`,
`rejected`) with `final: true`, closes its bus connection, exits. Job completes, TTL
reaps it. Nobody deletes pods by hand and no component needs delete rights for the happy
path. The stream retains the full event history for the audit window regardless of pod
GC - replay is not tied to the pod's existence.

**Killed.** Two layers, on purpose:

- _Protocol cancel:_ `kind: cancel` on `…in`. The adapter interrupts the harness and
  publishes terminal `canceled` (or the task wins the race and completes - both legal per
  the payload spec). The demo defined this and never built it. Here it is adapter table
  stakes and a conformance case.
- _Enforcer kill:_ delete the Job. This is the pod-shape payoff - killing a subagent is
  a Kubernetes verb with Kubernetes RBAC, not an API the harness may or may not
  implement. The janitor (below) writes the terminal event on the dead task's behalf.
  `activeDeadlineSeconds` is the same path triggered by the clock.

**Stopped at a write refusal.** A profile task's adapter stops the harness at the first
definitive write refusal the credential broker made, as the in-pod broker client recorded
it, or at the first write attempt the kubectl wrapper recorded on a worker routed through
`<agent>-kube-proxy` (below), and never on a tool's output. The client appends a record to the task's
`write-refusals` file (on the task token's tmpfs, named in `CREDENTIAL_PROXY_REFUSAL_FILE`)
when the broker's 403 carries `write_refusal: true`;
[the dispatch design](spec-profiles-dispatch.md) states which refusals those are. The
adapter reads the file after each tool result, stops the harness as a cancel does, and
publishes terminal `failed` with `reason: write-refused`, naming the record's rule and
verb and nothing of the output, which the chat shows after the failed notice. Nothing the
harness prints after the refusal is published. It is `failed`, not `rejected`, because work
ran before the refusal; a delegating parent reads its reason, and the eval harness grades it.
A version-control refusal (a write without the task's permit) never stops the task: the
version-control skill's answer to it is the patch, which the task still gives. The broker
refuses the write either way: a record that is lost leaves the task running, and every
further write is refused too.

A session pod's turn stops the same way, with the gateway's chat showing the reason. Its
kubectl goes to `<agent>-kube-proxy`, not the broker, so no broker answer marks the refusal.
Instead the kubectl wrapper (`deploy/sandbox/session-kubectl.sh`) records a write attempt
when kubectl exits non-zero, the gateway has passed the pod a read-only kube-proxy mode
(`KUBE_PROXY_MODE`, from the mode the operator gives kube-proxy), and the argv tries a
change that mode refuses: a mutating verb, as the command policy resolves it, that is not
a local render or, under `read-only-dry-run`, a server-side dry run. It reads the argv and
the exit code, never kubectl's output. The adapter makes each turn's record file empty
under the pod's scratch directory before the turn's harness starts, so one turn's record
never stops the next. The wrapper can't tell which side refused, or whether kubectl
reached the proxy at all, so the reason says a change was attempted and not made, and that
writes are refused here, not that a server refused it. On a session pod the adapter counts
only the wrapper's own rule, with a verb of one or two lowercase words, since the reason's
verb is shown in chat and the record file is the harness's to write. A writable kube-proxy mode, or none, records nothing.
A profile task's adapter counts the wrapper's rule too, beside the broker's two, and its
reason then says the task stopped. The operator gives a worker pod `KUBE_PROXY_MODE` when it
routes the worker's `kubectl` through `<agent>-kube-proxy`
([the kube-proxy design](kube-proxy.md#11-deployment-topology-in-kube-agents)), so the wrapper
records there and the rule stops a routed worker's task; an unrouted worker's `kubectl` is
the broker's, under its two rules.

**Evicted.** Node drains, spot preemptions, and GKE upgrades deliver `SIGTERM` with a
grace period (a dispatch Job's pod is held by a PodDisruptionBudget against voluntary
evictions, a scale-down or a drain, for its one task, #8135; a spot preemption still reaches
it), and the adapter MUST trap it: flush the pending output buffer, publish
terminal `failed` with `reason: worker-evicted`, exit 143. That keeps an infrastructure
eviction distinguishable from an agent crash in the audit trail and in the breaker's
failure classes - the same infra-vs-agent distinction the kanban board's forgiveness
classes draw today. The one exception is a turn that has already delegated: its
deliverable is decided (the one-line "delegated to" result), and the gateway retiring its
pod for the wake is expected, so the adapter publishes `completed` with that result
and exits 0 instead.

**A panic while the adapter handles one task.** It is recovered, and the process keeps
serving: a session pod or a profile pod takes its next task in the same process. The
exception is the worker of the warm pool of a profile with the mark
(`spec.targetShape: namespace`): it ends after each task that reached its start, the kubelet
starts its container again, and its next task runs in that new process. Three places
are guarded: one task's run, from the terminal check to the terminal (the adapter's
`execute`, which every caller goes through); the harness's start, between the process
starting and the run loop taking it over; and each harness stdout line's decode, on the
goroutine that reads the harness's output. The task ends `failed` with
`reason: internal-panic` and no answer: no result, no partial output, no stderr tail, no
delegation, and nothing more on its stream artifacts. A decode panic fails the task closed
from that moment, whichever way it then ends (a cancel, a SIGTERM, a result line read
earlier). The harness is killed, and reaped before the terminal, so nothing of the task is
running when the next one starts. If the reap doesn't finish within the kill grace plus the
leftover-reap bound (a process outside the harness's group can hold its output open), the
terminal goes out anyway and a reused pod exits instead of taking another task. What went out
before the panic stays. A panic before the task's execution exists publishes nothing; the run
returns an error, and a reused pod exits on it. Each recovery is logged at Error with the
message `recovered a panic`, the panic's type or runtime error, and the stack, never the line
or text being handled. The count is kept in the process with no endpoint, so alert on the log
message or the reason. A panic in pod-level work, rather than one task's handling, still ends
the process: the gateway proxy, the delegate listener's goroutines, a profile worker's
dispatch loop and its workspace-reset and lease-renewal goroutines, the script runner's
goroutines, the task's in-subject consumer callback, and the reaper goroutine. The orphan
path below finalizes its task.

**Orphaned.** A worker can die without a terminal event - OOM, node loss, image bug.
The dispatcher doubles as the janitor: it watches the Jobs it created, and when a Job
reaches a terminal phase (or vanishes) while the task's event stream has no `final`
event, it publishes terminal `failed` with a reason naming the evidence
(`pod-failed-without-final-event`, `deadline-exceeded`, `job-deleted`). The demo's sweep
did exactly this and it worked. The janitor inherits the pattern with the Job as the
source of truth instead of a poll over pods.

The synthesize is a compare-and-swap, not a read-then-write: the janitor publishes its
terminal event with the expected last subject sequence it observed when it found no
terminal, so two janitor incarnations - a leader-election flap, a restart mid-sweep -
cannot both finalize the same task. One of them is rejected and re-reads.

**What that CAS stopped covering on 9/9, and what replaces it.** JetStream's
expected-last-subject-sequence is per SUBJECT. While the janitor and the executor both
wrote to `…events`, the janitor's expected sequence was invalidated by the executor's
racing SIGTERM flush, and the losing writer was refused at the server - the property
this paragraph used to claim. The supervisor split ends that: the janitor's CAS is now
on `…supervisor`, a subject no executor can write, so an executor's terminal landing
between the janitor's read and its publish does not invalidate anything and both
terminals reach the stream. The CAS still does the job it is written for above, which
is janitor-against-janitor; it no longer arbitrates janitor-against-executor.

"Exactly one final event" is therefore arbitrated by the FOLD, not by the write. The
two subjects share the `TASKS` sequence, so replay sees a total order: the first
terminal in stream order is the task's, and the other is a post-final drop, counted
like any other. A janitor should still re-read both subjects immediately before
publishing - it narrows the window and costs one `GetLastMsgForSubject` per subject -
but it must not be written as though a refusal will save it, because none is coming.
The cost of the change is a duplicate terminal on the wire where there used to be a
server-side refusal; live consumers drop it, and a relay that renders terminals should
expect to see one it has already rendered.

This is the dispatcher's half of the payload spec's orphaned-task answer; the gateway
sweeps its own chat sessions the same way (the ratified 8/24 split - every task's
supervisor is its janitor). The janitor's grant is publish on its own profiles'
`…supervisor` subjects (the 9/9 split; before it, `…events`, which made every
executor's subject two-writer) - subject-level, since NATS permissions cannot see the
envelope `kind`; that a janitor emits only terminal `status-update` (the dispatcher's hold
notice aside) is a conformance assertion (payload spec 22), not a connect-time control. The grant is in the
identity-to-permissions map like every other. Replay distinguishes "the worker said
failed" from "the janitor declared it dead" by which subject the terminal is on, and
consumers check `from` for agreement with that subject rather than trusting it. Until
the dispatcher exists there is no janitor ROLE for profile-addressed tasks; the Hermes
bridge's startup sweep is the executor finalising its own predecessor's orphan and writes
on `…events` as itself. No role is not the same as no writer, and the render is the thing
to read: the gateway's supervisor grant is `a2a.tasks.*.*.supervisor`, a wildcard over the
addressee, which a static render cannot scope to the sessions the gateway spawned. The render
instead denies the gateway `a2a.tasks.<profile>.*.supervisor` for each bound or draining
profile, so it cannot publish directly to a profile's supervisor subject. That deny covers
direct publishes only. A consumer with no configured supervisor name falls back to the
negative form - `from` is not the addressee - which a gateway-credentialled terminal
satisfies. So do not model a profile task's `…supervisor` as unreachable, and do not treat
an envelope arriving there as impossible.

**What is deliberately absent: automatic retry.** Today the board charges a retry
budget, forgives infrastructure deaths, and trips a breaker on repeat offenders. This
framework marks the task failed with an honest reason and stops. Whether to resubmit is
the requester's call, made with the failure in hand. The gap this opens is real and is
in the kanban table below.

**Restart safety.** Dispatcher state is the durable consumer position plus the live Jobs,
both recoverable. Worker state is the event stream. The only in-memory thing anywhere
is the harness process itself, and its death is the orphan path.

## Worked profile: the platform agent

The platform agent is the privileged doer - provisioning, fleet audits, the GitOps write
path - and today it is also a kanban worker like any other when the front door delegates
to it. Everything it does today, and what a profile still lacks for each, is in
[the platform-as-profile inventory](platform-as-profile-inventory.md). As a profile:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentProfile
metadata:
  name: platform
spec:
  description: >-
    Fleet-wide GKE architecture and the privileged doer.  Provisioning and cluster
    lifecycle, multi-tenancy and RBAC isolation, fleet-wide audits, Config Connector and
    GitOps operations, and any change proposed as a Pull Request.  Owns cluster agent
    lifecycle and acting on cluster agents' proposed fixes.
  persona:
    image: <registry>/kube-agents/persona-platform:2026.08
    # /files: persona.yaml, instructions.md (with the governance SOPs), the platform skills, mcp.yaml
    # (toolsets: mcp-gke, mcp-developer_knowledge; memory: no recall tool, the gateway attaches
    # recalled shared records in an untrusted-data block to the tasks that row 6 of
    # profile-worker-runs-writes-recall.md names)
  harness:
    image: <registry>/kube-agents/agent-worker:2026.08
    model: model-default
    maxTurns: 250 # the fleet audits' per-entry value today; the profile itself carries 150
  bus:
    publishTopics:
      - agent.platform.upgrade-readiness
      - agent.platform.version-skew
    subscribeTopics:
      - shared.blueprint
  identity:
    serviceAccountName: agent-platform
    # The exception to the zero-RBAC default: this KSA carries the Workload Identity
    # binding for gcloud/Config Connector reads and the GitOps write path, i.e. the
    # grants the shared pod SA holds today - now scoped to this persona alone.
  lifecycle:
    activeDeadlineSeconds: 7200
    ttlSecondsAfterFinished: 600
  concurrency: 2
  resources:
    requests: { cpu: 250m, memory: 512Mi }
    limits: { cpu: "1", memory: 2Gi }
```

The interesting delta from today is the identity line. Right now the platform persona's
authority is the pod's authority, shared with every other profile in the container. As a
profile it is the only persona whose KSA carries real grants, and a cluster agent
compromise no longer sits one process boundary away from the GitOps credentials.

The governance cron personas (compliance audit, cost analysis, and friends) are not
separate profiles in this pass - they run on the platform persona today and keep doing so.
When cron moves to Kubernetes Jobs in stage 4, each job becomes a submission addressed to
`platform` (or graduates to its own profile if its authority should be narrower). The
CRD needs nothing new for that.

## Worked profile: a cluster agent

One CR per managed cluster, created and pruned by the reconciler exactly as profile
directories are today - except the reconciler now writes an API object instead of a
directory, so the roster is visible to `kubectl` and the cluster identity is structured
data instead of a sanitized name.

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentProfile
metadata:
  name: cluster-acme-prod-prod-a-us-east1
  labels:
    kubeagents.x-k8s.io/persona: cluster
spec:
  description: >-
    SRE scoped to exactly one GKE cluster, read-only on it.  Live runtime state and
    workload debugging: crash loops, OOMKills, unschedulable pods, autoscaling behavior,
    storage binding.  Returns a grounded RCA and a proposed manifest patch; never mutates
    the cluster, and opens a PR only when the task asks for that change.
  clusterRef:
    projectId: acme-prod
    cluster: prod-a
    location: us-east1
  persona:
    image: <registry>/kube-agents/persona-cluster:2026.08
    # /files: persona.yaml, instructions.md, the gke-* debugging skills, the
    # version-control skill, mcp.yaml
    # (developer_knowledge only: profile workers are refused gke and platform_control)
  harness:
    image: <registry>/kube-agents/agent-worker:2026.08
    model: model-default
    maxTurns: 50
  bus: {} # task subjects only; no topic grants
  identity: {} # operator-created KSA, zero RoleBindings
  lifecycle:
    activeDeadlineSeconds: 1800
    ttlSecondsAfterFinished: 600
  concurrency: 2
  resources:
    requests: { cpu: 250m, memory: 512Mi }
    limits: { cpu: "1", memory: 2Gi }
```

The operator renders the scoped read-only kubeconfig from `clusterRef`, replacing the
scaffold-time kubeconfig pinning in `cluster_agent_profile.py`. The read-only posture is
unchanged. What changes is that "read-only" stops being a property of a config file on a
shared volume and becomes a property of a principal with no write grants anywhere.

Fan-out looks the same as today's rebalancing CUJ, minus the board: the platform agent
publishes one submission per cluster profile, each cluster worker streams `progress` and
lands a `result` artifact (the structured feasibility verdict that used to ride
`kanban_complete` metadata), and the platform agent submits its own aggregation task -
or just synthesizes in its current turn - with the results in hand.

## What kanban does today that a profile does not cover

Kanban is a patched SQLite board doing real work: dispatch, locking, retry management,
chat notification, DAG scheduling. Stage 3 retires it, so here is the full inventory and
where each piece lands. "Gateway" means the chatops gateway design owns rebuilding it -
this spec only guarantees the bus carries what that rebuild needs.

| Kanban capability (where it lives today)                                                                                                                                                                                                       | Under profiles                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Verdict                                                                  |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| Card body as the worker's pre-built context                                                                                                                                                                                                    | The submission message's parts                                                                                                                                                                                                                                                                                                                                                                                                                                   | Covered                                                                  |
| Dispatch: 5s poll plus wake-file nudge (`kanban_wake_nudge.py`)                                                                                                                                                                                | Push durable consumer                                                                                                                                                                                                                                                                                                                                                                                                                                            | Covered                                                                  |
| Claim/lease, `host:pid` fencing, 15-min lease (`kanban_ownership.py`, `kanban_scheduling.py` part 2)                                                                                                                                           | Single dispatcher, idempotent Job create keyed on taskId, envelope dedup                                                                                                                                                                                                                                                                                                                                                                                         | Covered                                                                  |
| `max_in_progress` board cap (`common_types.go:278-311`)                                                                                                                                                                                        | `spec.concurrency`, per profile                                                                                                                                                                                                                                                                                                                                                                                                                                  | Covered                                                                  |
| Structured result posted verbatim, summary clipping (`kanban_result_required.py`)                                                                                                                                                              | `result` artifact + terminal status; rendering moves                                                                                                                                                                                                                                                                                                                                                                                                             | Gateway                                                                  |
| Heartbeat notes as a rolling, edited chat line at zero LLM cost (`kanban_progress_lines.py`)                                                                                                                                                   | `progress` artifact carries the notes; the rolling-message rendering must be rebuilt                                                                                                                                                                                                                                                                                                                                                                             | Gateway                                                                  |
| Auto-subscribe of the originating thread, inheritance to child cards, at-least-once delivery cursor, wake policy - completed does not wake the creator (the upstream `create_task()`, `kanban_auto_subscribe.py`, `kanban_notify_delivery.py`) | `correlationId` + durable replay are the substrate; subscription and wake policy are gateway session state                                                                                                                                                                                                                                                                                                                                                       | Gateway                                                                  |
| Report-by-thread `incidents` store, so "apply Option A" replies have context (`kanban_notifier.py`)                                                                                                                                            | No bus home; gateway session state                                                                                                                                                                                                                                                                                                                                                                                                                               | Gateway - flagged to that design                                         |
| `needs_input` escalation to a human                                                                                                                                                                                                            | `input-required` state, first-class                                                                                                                                                                                                                                                                                                                                                                                                                              | Covered                                                                  |
| Mid-run steering: `kanban_comment` injected into a running worker (`kanban_comment_status.py`)                                                                                                                                                 | Follow-up message on `…in`, adapter injects via harness stdin                                                                                                                                                                                                                                                                                                                                                                                                    | Covered (adapter work)                                                   |
| Exit-without-terminal reaper stamping `protocol_violation` (`kanban_guardrail_exit.py`)                                                                                                                                                        | Janitor synthesizes terminal `failed` with reason                                                                                                                                                                                                                                                                                                                                                                                                                | Covered                                                                  |
| Attachments (`kanban_attach`)                                                                                                                                                                                                                  | A2A FileParts; backing store is the payload spec's open question                                                                                                                                                                                                                                                                                                                                                                                                 | Covered, pending that call                                               |
| Board inspection (`kanban_list`, board-health cron)                                                                                                                                                                                            | `kubectl get jobs`, stream replay, the `runtime-state` KV                                                                                                                                                                                                                                                                                                                                                                                                        | Covered, different tools                                                 |
| **Parent/child DAG, ready-gating, fan-in cards fed every parent's metadata, self-parenting repair** (`kanban_scheduling.py`)                                                                                                                   | Nothing. The orchestrating agent sequences its own fan-out and feeds results forward itself                                                                                                                                                                                                                                                                                                                                                                      | **Gap**                                                                  |
| **Retry budget, forgiveness classes (pod-replaced vs died-in-place), failure-limit breaker, crash-loop fingerprinting** (`kanban_scheduling.py` part 3, `kanban_board_health.py`)                                                              | Nothing for the budget and the classes. The count survives the move: `status.usage.backgroundTasksGaveUpTotal` is the cards that gave up, read by the operator from the `chat_metrics` plugin's `kubeagents_kanban_tasks_gave_up_total`, which today reads the board's `gave_up` events; the stage-3 breaker must emit that series, or a sibling the poller is taught, when it trips, or the counter stops moving and a failing install passes the At-Risk check | **Gap** for the budget and the classes; the count is owed by the breaker |

The two gaps, plainly:

**DAG scheduling.** The board is a small workflow engine: children unclaimable until
parents settle, fan-in cards that aggregate parent metadata, and plan state that survives
an orchestrator crash. This framework replaces it with "the orchestrator sequences."
The design of record (`docs/designs/agent-communication.md`) already treats delegation as
an optimization the platform _chooses_,
not a requirement, which is most of why I think we can live without an engine at stage 3 -
the fan-out patterns in use are one level deep. What is genuinely lost is crash-safe
plan state: an orchestrator that dies mid-fan-out must reconstruct its plan from task
replay rather than from a board. If that proves painful in practice, the cheap fix is
the orchestrator journaling its plan to a topic, not a workflow engine on the bus.

**Failure management.** The board's retry budget distinguishes "the pod got replaced,
forgiven" from "the agent crashed, charged," and trips a breaker on repeat offenders. We
keep the _signal_ (the janitor's reason field carries the same infra-vs-agent distinction,
straight from the Job status) but lose the _policy_. A crash-looping profile today gets
blocked by the breaker. Under this spec it fails one submission at a time, forever, at
one pod per failure. `concurrency` bounds the blast radius but does not stop the loop.
A minimal dispatcher-side breaker - N consecutive janitor-declared failures for a profile
pauses dispatch to it and raises an event - is a stage 3 requirement (decided 8/24).

## Payload spec reconciliation

Three small items to fold back into the payload spec rather than fork here (folded 8/24):

- An additive `from.profile` field (display/routing, same trust rules as the rest of
  `from`), so renderers stop parsing session names. Additive within the major, per its
  own field rules.
- The four reserved artifact names, so conformance can assert renderers and audit tooling
  agree on them.
- The janitor as the answer to its orphaned-task open question, with the permission
  scoping above.

## Open Questions ([@bnaylor])

- ~~**Janitor authority sign-off.**~~ Ratified 8/24; the payload spec records it, and
  the deployment spec's map amendment carries the janitor's static entry.
- ~~**Who creates cluster AgentProfiles.**~~ Decided 8/24: the operator. Discovery
  moves into a controller, in Go, and agents never write identity objects. No
  flexibility is lost, and it is worth restating why: spawning a worker from an existing
  profile is a bus message, not a CR write - the interactive path never touches the API
  server. The only runtime CR writer is the operator's instance stamper.
- ~~**The failure breaker.**~~ Decided 8/24: stage 3 scope, as specified in the failure
  management section.
- ~~**Persona packaging.**~~ Decided 8/24: OCI-only. One versioned path; dev friction is
  a tooling problem (a push target is seconds), not a second mechanism. Revisit only if
  the iteration friction proves real. **Amended 10/21 (#3656):** what the image carries is
  a harness-neutral persona directory (`persona.yaml`, `instructions.md`, `skills/`,
  `mcp.yaml`; [`a2a/lib/persona`](../../a2a/lib/persona/README.md), with the cluster agent as
  the example in [`agents/cluster/persona`](../../agents/cluster/persona/README.md)), and an adapter per
  harness renders it into that harness's config inside the pod. MCP servers are named on the
  broker's relay only, so a persona cannot route a tool call around the broker's policy.
- ~~**Per-task bus credentials.**~~ Decided 8/24: lands with the authority work - it is
  the same attenuation machinery, and that stream owns it. Stays reserved as a named
  tightening; stage 3 ships profile-level credentials. **Amended 9/9:** the authority
  work has landed as the capability envelope and did not bring this with it. The
  attenuation machinery exists (`Attenuate`, the hop chain) but has no production
  caller, and bus credentials are still per-principal. It is a named tightening
  against built machinery now rather than against a plan, which is a better position
  to be in, but it is not done. **Amended 10/28 (#3889):** staged. Its first PR adds a
  worker's task connection, granted one task's subjects on a task credential the
  dispatcher signs; the worker PR moves the worker onto it and removes the pod
  connection's profile-wide task reach, before #3659's tiers stronger than Read go live.
  **Amended 12/7 (#3889):** done. A worker runs each task on a task connection, and its
  pod connection holds no grant on a task subject.
- ~~**Worker session naming.**~~ Decided 8/24: the animals stay - `<profile>-<animal>`
  per run, with `from.profile` carrying the structure.

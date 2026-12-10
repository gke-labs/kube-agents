---
title: AgentProfile fields
description: Every spec and status field of the AgentProfile custom resource, generated from the operator's Go API types.
sidebar:
  order: 6
---

<!-- BEGIN GENERATED: crd-fields-agentprofile -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

Every field of the `AgentProfile` resource's `spec` and `status`, generated from the operator's Go API types. The standard Kubernetes `apiVersion`, `kind` and `metadata` are not listed. A field whose type comes from the Kubernetes API (`corev1`, `metav1`, `networkingv1`, `resource.Quantity`) names that type and is not expanded; the Kubernetes API reference describes it. Paths read `parent.child`, with `[]` for each item of a list and `{}` for each value of a map. Each description is the opening paragraph of the field's documentation, plus its deprecation notice when it has one, and names other fields in their Go spelling (`MaxSessions` for `maxSessions`); `kubectl explain agentprofile.spec.<field>` (`agentprofile.status.<field>` for a row of the Status table) prints the whole text. The Constraints column lists the schema bounds on a field: allowed values, ranges, lengths and patterns. The API server also enforces CEL rules on these fields and on whole sections, which the column does not show; `kubectl get crd agentprofiles.kubeagents.x-k8s.io -o yaml` lists them under `x-kubernetes-validations`, each with the message the API server returns when a value breaks it. For what the fields do together, read the [AgentProfile CRD](/kube-agents/operator/agentprofile-crd/) guide.

## Spec

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `description` | `string` | yes |  | min length `1`; max length `4096` | Description is the routing blurb, rendered into the A2A agent card. |
| `persona` | `object` | yes |  |  | Persona is the OCI artifact holding the persona (persona.yaml, instructions.md, skills/, mcp.yaml) under its /files directory, mounted read-only at /persona. |
| `persona.image` | `string` | yes |  | min length `1` | Image is the OCI reference of the persona artifact. |
| `harness` | `object` | yes |  |  | Harness is the worker image and its model routing. |
| `harness.image` | `string` | yes |  | min length `1` | Image is the worker image: a harness speaking the headless CLI contract, wrapped by the bus adapter. |
| `harness.model` | `string` | no |  |  | Model is the model route, via LiteLLM. |
| `harness.maxTurns` | `integer` | no |  | min `0` | MaxTurns is the turn budget: how many model calls one task's turn may make. On core-agent the call past it is refused and the task fails with error_max_turns. Unset or 0 is the worker's default, 20. |
| `harness.type` | `string` | no |  | one of `core-agent`, `claude-code` | Type is the harness the worker image runs. Absent is core-agent, the harness the worker image carries. The operator passes it to the worker as A2A_HARNESS, which the worker adapter's harness selector reads to pick its stream driver, argv and env, and persona adapter. It is passed only when set. It is pod configuration only: it is not on the profile's card, and no bus subject or permission depends on it. claude-code is still accepted so an existing profile validates, but the worker image no longer carries it, and the operator refuses such a profile with a condition. |
| `tools` | `[]object` | no |  | max items `16` | Tools are OCI images of command-line tools for the profile's pods. Each is mounted read-only at /opt/tools/&lt;name&gt; and its bin/ directory is put on PATH, in list order, so one tools image serves every harness. A tools image holds no credentials: a tool that needs them (kubectl or gcloud against the fleet, a forge CLI) gets them from the broker, per task. |
| `tools[].name` | `string` | yes |  | min length `1`; max length `24`; pattern `^[a-z0-9]([-a-z0-9]{0,22}[a-z0-9])?$` | Name is the tool's directory under /opt/tools: a DNS-1123 label unique in the list, at most 24 characters so the staging init container's name ("stage-tool-&lt;name&gt;") stays within the 35 GKE Autopilot allows. |
| `tools[].image` | `string` | yes |  | min length `1` | Image is the OCI reference of the tools image. Its payload is the image's /files directory, mounted at /opt/tools/&lt;name&gt;; binaries go in /files/bin. |
| `tools[].imagePullPolicy` | `corev1.PullPolicy` | no |  | one of `Always`, `IfNotPresent`, `Never` | ImagePullPolicy is the pull policy for the image. Absent means IfNotPresent. |
| `bus` | `object` | no |  |  | Bus holds topic grants beyond the task subjects every executor gets. Absent or empty grants no topic at all. |
| `bus.publishTopics` | `[]string` | no |  | max items `32`; items pattern `^(shared\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\|agent\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)$`; items max length `133` | PublishTopics are the topics the profile's pods may write. |
| `bus.subscribeTopics` | `[]string` | no |  | max items `32`; items pattern `^(shared\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\|agent\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)$`; items max length `133` | SubscribeTopics are the topics the profile's pods may read. |
| `identity` | `object` | no |  |  | Identity names the ServiceAccount the profile's pods run as. Absent, the operator creates one with zero RBAC bindings: the token exists to authenticate to the bus, not to talk to the API server. |
| `identity.serviceAccountName` | `string` | no |  | max length `253`; pattern `^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$` | ServiceAccountName is an existing ServiceAccount in the profile namespace (&lt;namespace&gt;-profiles), and it serves the profile's one allowed tier. Naming one hands this profile's pods whatever RBAC it holds; absent, the operator creates a ServiceAccount per tier with none. |
| `clusterRef` | `object` | no |  |  | ClusterRef is set on cluster agents only: the cluster this profile is scoped to, as structured data rather than a parsed name. |
| `clusterRef.projectId` | `string` | yes |  | min length `1` |  |
| `clusterRef.cluster` | `string` | yes |  | min length `1` |  |
| `clusterRef.location` | `string` | yes |  | min length `1` |  |
| `yieldToPinned` | `boolean` | no |  |  | YieldToPinned hands a task addressed to this profile to the profile pinned to the task's target cluster (clusterRef), when there is one that doesn't set scriptsOnly. Set it on the generic cluster agent, whose pinned profiles are its per-cluster variants. Leave it unset on a specialist: a task addressed to one by name keeps its own persona on a pinned cluster. It has no effect on a pinned profile, or on one that takes no target. |
| `delegates` | `boolean` | no |  |  | Delegates lets this profile's tasks hand tasks on to other profiles. With it set, the profile's worker offers each task a delegate tool, and a task that delegates stays open until its children report back (or its deadline nears), then answers from their reports. A task that is itself a delegated child gets no tool. The gateway refuses a delegation from a task of a profile without it, and a child it starts is held to the gateway's delegation checks (tier, scope, chain, the target's allow-lists) whatever this says. |
| `repositoryReads` | `boolean` | no |  |  | RepositoryReads lets this profile's read-tier tasks that name no cluster read the install's managed repositories. With it set, the dispatcher mints such a task a repository-read credential: no target, no permit, and the credential broker admits it to the version-control read verbs alone (identity, clone, issue list and view, pull request list and view, branch view). A task that names a cluster, carries a trigger or runs at another tier is minted as before. Such a task that is a person's own turn carries the requester on this credential but not interactive, which it can't carry beside the repository reads. Unset, a no-cluster task of this profile reaches no version-control verb. |
| `lifecycle` | `object` | yes |  |  | Lifecycle bounds one task's wall clock and how long the finished Job lingers. |
| `lifecycle.activeDeadlineSeconds` | `integer` | yes |  | min `1` | ActiveDeadlineSeconds is the hard ceiling on one task's wall clock, enforced by Kubernetes from Job spawn. |
| `lifecycle.ttlSecondsAfterFinished` | `integer` | yes |  | min `0` | TTLSecondsAfterFinished is how long a finished Job lingers for inspection before garbage collection. |
| `queueTimeoutSeconds` | `integer` | no |  | min `0` | QueueTimeoutSeconds is how stale a queued submission may be, by its JetStream server ingest time, before the dispatcher refuses to run it. Absent or zero means DefaultAgentProfileQueueTimeoutSeconds. |
| `concurrency` | `integer` | yes |  | min `1` | Concurrency is the most pods this profile runs at once. |
| `allowedTiers` | `[]string` | no |  | min items `1`; max items `4`; items max length `10`; items pattern `^[a-z0-9]+$` | AllowedTiers are the tiers this profile may run at. A task runs at its requester's tier, and the dispatcher refuses one whose tier is not listed here; a pinned production profile might allow only read. Tier is authority, so it lives on the CR, never in the persona. Absent means read alone (AllowedTierList). |
| `parameters` | `[]object` | no |  | max items `16` | Parameters are the task parameters this profile's persona declares, as the gateway and the dispatcher need them without reading the persona image: the gateway routes cluster work to a profile that declares project, location and cluster, and the dispatcher refuses a submission missing a required one. The worker checks this list against the persona's at start and refuses to run a task when they differ. |
| `parameters[].name` | `string` | yes |  | pattern `^[a-z][a-z0-9_]{0,62}$` |  |
| `parameters[].required` | `boolean` | no |  |  | Required means a submission without it is refused. |
| `scripts` | `[]object` | no |  | max items `16` | Scripts are the helper scripts this profile may run as a script-run task: a built-in schedule's run that execs one of them, with no model turn. A task names a script, and the dispatcher refuses one this list doesn't name. The path comes from here, through the operator's render of the dispatch config, never from the task. Absent means the profile runs no scripts. Set by an admin or the chart, like the rest of the spec. |
| `scripts[].name` | `string` | yes |  | min length `1`; max length `63`; pattern `^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$` | Name is how a task names the script: a DNS-1123 label, unique in the list. It is a subject token on the bus, so it can't hold a dot. |
| `scripts[].path` | `string` | yes |  | min length `1`; max length `255`; pattern `^/opt/kube-agents/scripts/[A-Za-z0-9_][-A-Za-z0-9_.]*(/[A-Za-z0-9_][-A-Za-z0-9_.]*)*$` | Path is the script's absolute path in the worker image, under /opt/kube-agents/scripts/. Each segment starts with a letter, digit or underscore and holds only those, dots and hyphens, so there is no ".." or "." segment, no empty segment, and no shell metacharacter. There is no args field: a script takes its input from the task's parameters. |
| `scripts[].timeoutSeconds` | `integer` | yes |  | min `1` | TimeoutSeconds bounds one run of the script. It may not exceed spec.lifecycle.activeDeadlineSeconds, which bounds the whole task. |
| `scriptsOnly` | `boolean` | no |  |  | ScriptsOnly, set, makes the profile run script-run tasks alone: the gateway refuses any other submission to it, a chat turn, a delegation or a schedule run with a prompt, and the dispatcher refuses one that reaches it anyway. It is an opt-in, never inferred from spec.scripts, so a profile with no scripts listed yet can still refuse model turns. Absent or false, the profile takes both. |
| `targetShape` | `string` | no |  | one of `namespace` | TargetShape marks the profile for tasks whose target is one namespace of a cluster, not a whole cluster. The one value is namespace. With it set, the profile may set only description, persona, harness, tools, lifecycle, queueTimeoutSeconds, concurrency, allowedTiers, parameters and resources, with these limits: allowedTiers may not list the tier name unattended (a Tier resource of the unattended mode with another name is not refused here), and parameters must declare namespace as required and may not declare project, location or cluster. The operator reads the mark for one thing: the worker of the profile's warm pool ends after each task that reached its start, and the kubelet starts its container again. No other component reads the mark yet: a task of such a profile takes no target. Absent, none of this applies. |
| `resources` | `object` | yes |  |  | Resources is the pod resource class. |
| `resources.requests` | `object` | yes |  |  | AgentProfileResourceList is a cpu and memory pair. |
| `resources.requests.cpu` | `resource.Quantity` | yes |  |  |  |
| `resources.requests.memory` | `resource.Quantity` | yes |  |  |  |
| `resources.limits` | `object` | yes |  |  | AgentProfileResourceList is a cpu and memory pair. |
| `resources.limits.cpu` | `resource.Quantity` | yes |  |  |  |
| `resources.limits.memory` | `resource.Quantity` | yes |  |  |  |

## Status

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `observedGeneration` | `integer` | no |  |  | ObservedGeneration is the .metadata.generation the status was last computed from. |
| `agentRef` | `string` | no |  |  | AgentRef is the PlatformAgent this profile is bound to: the one in its namespace. |
| `serviceAccountName` | `string` | no |  |  | ServiceAccountName lists the ServiceAccounts the profile's pods run as, in the profile namespace: one per rendered tier, comma-separated, or the one named in spec.identity. |
| `renderedTiers` | `[]string` | no |  | max items `4`; items max length `10`; items pattern `^[a-z0-9]+$` | RenderedTiers are the tiers the operator last rendered this profile's identities, durables and pools for, kept through a pass whose identities aren't ready. The operator reads it to tell an incumbent unattended-mode tier from a newcomer. It is a hint, not authority: a tier here never creates anything the spec and the Tier catalog don't, cleanup still acts only on objects carrying this profile's labels, and when it is absent (a restore that dropped status) the operator derives it once from the profile's own objects. |
| `durableTiers` | `[]string` | no |  | max items `32`; items max length `10`; items pattern `^[a-z0-9]+$` | DurableTiers are the tiers whose PROFILE_SUBMITS durables the operator last made or found, written only after a durable sync succeeds and left as it was by any other pass. The operator reads it to tell a durable that existed, which it re-creates only once it is still missing a pass later, from one it never made, which it makes at once. A hint like renderedTiers: absent, every durable counts as new. It holds at most 32: the rendered tiers first, then the draining ones by name. |
| `conditions` | `[]metav1.Condition` | no |  |  | Conditions represent the latest available observations of the profile. |

<!-- prettier-ignore-end -->
<!-- END GENERATED: crd-fields-agentprofile -->

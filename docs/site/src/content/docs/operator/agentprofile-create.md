---
title: Create your own AgentProfile
description: How to write a persona, build its image, choose an AgentProfile's settings, apply it, check it, use it, and change or remove it.
sidebar:
  order: 3.5
---

An `AgentProfile` adds a specialist agent to an install: a persona (what the agent is told, its skills and its tools) and the settings of the pods that run it. This page walks through one small read-only profile from start to finish. The [AgentProfile CRD](/kube-agents/operator/agentprofile-crd/) page is the reference for every field and what the operator renders from it, and [AgentProfile fields](/kube-agents/operator/agentprofile-fields/) lists each field's type.

The example is `pod-health`. Given a cluster and a namespace, it lists the pods there that aren't Ready, with their restart counts and recent events. It changes nothing.

## 1. Write the persona

A persona is a directory. The format reference is the [persona README](https://github.com/gke-labs/kube-agents/blob/main/a2a/lib/persona/README.md), and the shipped personas under [`agents/*/persona/`](https://github.com/gke-labs/kube-agents/tree/main/agents) are working examples. The example's directory:

```text
pod-health/
├── persona.yaml
├── instructions.md
└── skills/
    └── check-pod-health/
        └── SKILL.md
```

`persona.yaml` is the manifest. `apiVersion`, `name` and `description` are required. `instructions.md` is required too, and must not be empty.

```yaml
apiVersion: persona.kube-agents.x-k8s.io/v1alpha1
name: pod-health
description: >-
  Reports the pods in one namespace of one GKE cluster that aren't Ready, with
  their restart counts and recent events. Read-only.
tools:
  - shell
parameters:
  - name: project
    description: The GCP project of the target cluster.
    required: true
  - name: location
    description: The target cluster's zone or region.
    required: true
  - name: cluster
    description: The target cluster's name.
    required: true
  - name: namespace
    description: The namespace to check.
    required: true
requires:
  commands: [kubectl]
```

- `tools` lists what the agent may use: `read_file`, `web_search`, `shell`, or an MCP server from the persona's `mcp.yaml`. `shell` lets the agent run any command in its pod.
- `parameters` are the values each task supplies. The worker exports each one to the agent as `PROFILE_TASK_<NAME>`, for example `PROFILE_TASK_NAMESPACE`. The persona's list is documentation only: the agent isn't shown it, so name the variables in `instructions.md`, as the example does. The profile's `spec.parameters` (step 3) is the list the platform checks. Nothing compares the two, so keep them the same.
- `requires` is a hint for whoever builds the images. Nothing enforces it.

`instructions.md` is what the agent is told on every task:

```markdown
You check pod health in one namespace of one GKE cluster. The task gives you
the cluster and the namespace in PROFILE_TASK_PROJECT, PROFILE_TASK_LOCATION,
PROFILE_TASK_CLUSTER and PROFILE_TASK_NAMESPACE.

Use the check-pod-health skill. Never change anything in the cluster.

Answer with one line per pod that isn't Ready, or "All pods in <namespace>
are Ready." when there are none.
```

`skills/check-pod-health/SKILL.md` is a skill in the Agent Skills layout: frontmatter with a `name` and a `description`, then the steps.

```markdown
---
name: check-pod-health
description: List the pods in a namespace that aren't Ready, with restarts and recent events.
---

1. Run `kubectl get pods -n "$PROFILE_TASK_NAMESPACE" -o wide`.
2. For each pod whose READY column isn't complete, or whose STATUS isn't
   Running or Completed, note its name, status and restart count.
3. For each pod you noted, run
   `kubectl get events -n "$PROFILE_TASK_NAMESPACE" --field-selector involvedObject.name=<pod>`
   and keep the last three events.
4. Report one line per pod: name, status, restarts, and the latest event's reason and message.
```

Check the persona with the `persona` command from a checkout of the repository. There's no released binary, so run it with Go, and give it absolute paths:

```sh
go -C a2a run ./cmd/persona validate --in /path/to/pod-health
go -C a2a run ./cmd/persona render --harness core-agent --in /path/to/pod-health --out "$(mktemp -d)/render"
```

Run both, because `render` refuses some things that `validate` accepts. For a persona that grants an MCP server, add `--relay-url http://relay.invalid --relay-command 'relay {url}'` to `render`: they stand in for the relay the worker supplies in the pod, and without them `render` refuses every MCP server. Examples are an MCP server or tool name with a hyphen, a grant of a whole MCP server with no `include` list, and an executable skill file in a persona that doesn't grant `shell`.

`go -C a2a run ./cmd/persona manifest --in /path/to/pod-health` writes `skills_manifest.sha256`, a content manifest of the persona's files. It's optional. When it's present, the worker checks every file against it and refuses a persona that doesn't match. When it's absent, the worker logs that the persona is unverified.

## 2. Build and push the persona image

The persona image carries the directory under `/files`. The pod mounts it read-only at `/persona`. Where the cluster can't mount image volumes (GKE Autopilot, or Kubernetes below 1.35), an init container copies `/files` with the image's own `/bin/sh`, `cp` and `ls`, so use a base image that has them. The shipped persona images use `debian:trixie-slim`.

`/files` must hold only the persona's own files: the worker refuses a persona with any other top-level entry, such as a Dockerfile. So keep the Dockerfile one level up, beside the persona directory:

```text
pod-health-image/
├── .dockerignore
├── Dockerfile
└── pod-health/
    ├── persona.yaml
    ├── instructions.md
    └── skills/...
```

```dockerfile
FROM debian:trixie-slim
COPY pod-health/ /files/
```

Add a `.dockerignore` beside the Dockerfile with the line `**/.DS_Store`, or any similar file your editor or OS leaves behind, since it would land in `/files` too.

Build and push to a registry your cluster pulls from:

```sh
docker build -t REGISTRY/persona-pod-health:1.0 pod-health-image
docker push REGISTRY/persona-pod-health:1.0
```

Or build it with Cloud Build: `gcloud builds submit --tag REGISTRY/persona-pod-health:1.0 pod-health-image`.

Limits:

- A persona file is at most 1 MiB, and the whole persona at most 16 MiB.
- Where the init container copies it, each image's `/files` must fit in 512Mi.
- The example needs `kubectl`, which the worker image already has. For a command it lacks, add a tools image (`spec.tools`). Its `/files` mounts at `/opt/tools/<name>`, and `/opt/tools/<name>/bin` goes on `PATH`. A profile can list up to 16 tools, or 10 where the init container copies them.

## 3. Choose the profile settings

The manifest for the example:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentProfile
metadata:
  name: pod-health
  namespace: kubeagents-system # the namespace of your PlatformAgent
spec:
  description: >-
    Reports the pods in one namespace of one GKE cluster that aren't Ready,
    with their restart counts and recent events. Read-only.
  persona:
    image: REGISTRY/persona-pod-health:1.0
  harness:
    image: ghcr.io/gke-labs/kube-agents/a2a-worker:VERSION # your install's version
    model: model-default
    maxTurns: 20
  allowedTiers: [read]
  parameters:
    - name: project
      required: true
    - name: location
      required: true
    - name: cluster
      required: true
    - name: namespace
      required: true
  lifecycle:
    activeDeadlineSeconds: 900
    ttlSecondsAfterFinished: 600
  concurrency: 1
  resources:
    requests: { cpu: 250m, memory: 512Mi }
    limits: { cpu: "1", memory: 2Gi }
```

**Name.** The name is the profile's address on the bus. It's a DNS label with no dots. With `allowedTiers: [read]` it can be up to 50 characters, and with `unattended` up to 44. `platform` and `session` are reserved.

**Description.** Write it for a model. An agent that delegates to profiles is shown each profile's description, cut to its first 200 bytes, and chooses from those. Say what the profile does and what it never does.

**Harness.** `harness.image` is the worker image. Use the `a2a-worker` image of your install's version. `harness.model` is a model route on your install's LiteLLM gateway. `harness.maxTurns` caps how many model calls one task's turn may make, and 0 or unset means the worker's default of 20. Leave `harness.type` out: absent means `core-agent`, the harness the worker image carries.

**Parameters.** `spec.parameters` is the list the platform checks: a task that lacks a required parameter is refused, and so is one with a parameter the profile doesn't declare. The dispatcher's reason is `parameters-invalid`. A task's cluster comes from its `project`, `location` and `cluster` parameters (or from `spec.clusterRef`, which pins the profile to one cluster). So a profile that reads a cluster declares those three.

**Tiers.** `allowedTiers` lists the tiers a task for this profile may run at. Absent means `read`. A task runs at its requester's tier, and a task at a tier the profile doesn't list is refused with `tier-not-allowed`. Today the built-in `read` tier runs on a pool of warm worker pods, and the built-in `unattended` tier runs each task as its own Job. [Tier CRD](/kube-agents/operator/tier-crd/) has the rest, including custom tiers.

**Cluster access.** A profile's pods don't call the Kubernetes API with their own ServiceAccount. Cluster calls go through the install's credential broker and its Kubernetes API proxy, on a credential minted for each task, scoped to that task's cluster. The operator creates a ServiceAccount per allowed tier, `agentprofile-<name>-<tier>` in the `<namespace>-profiles` namespace, and that ServiceAccount carries no cluster RBAC today. So there is no Role to write for the example. [Credential isolation](/kube-agents/reference/credential-isolation/) describes the broker and what it allows.

**Topics.** `bus.subscribeTopics` and `bus.publishTopics` grant the profile topics on the bus, written as `shared.<topic>` or `agent.<agent>.<topic>`. A profile may publish to `shared` topics, and of agent topics only to its own, `agent.<profile-name>.<topic>`. The example needs none.

**Concurrency and lifecycle.** `concurrency` caps how many of the profile's tasks run at once. `lifecycle.activeDeadlineSeconds` is a task's deadline, and `lifecycle.ttlSecondsAfterFinished` is how long a finished Job is kept. A task waits in the queue up to `queueTimeoutSeconds`, 3600 by default.

**Resources.** `resources.requests` and `resources.limits` are required, each with `cpu` and `memory`. On Autopilot, keep the ratio of CPU to memory within Autopilot's bounds: the `JobResourcesFit` condition reports `OutsideAutopilotRatio` when a Job's resources aren't.

**Chart values.** For a profile that needs only a name, description, persona image, harness, tiers, parameters, lifecycle, concurrency and resources, you can instead add an entry under the chart's `profiles.custom`. [AgentProfile CRD → From the chart's values](/kube-agents/operator/agentprofile-crd/#from-the-charts-values) lists what an entry takes. The chart also reserves the names of the profiles it ships. The example fits.

## 4. Apply it and check its status

```sh
kubectl apply -f pod-health.yaml
kubectl get agentprofile pod-health -n kubeagents-system
kubectl get agentprofile pod-health -n kubeagents-system -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'
```

A profile that's ready shows:

- `IdentityReady=True` (`Rendered`): its ServiceAccounts and bus identities exist;
- `TiersRendered=True` (`AllTiersRendered`);
- `CardPublished=True` (`Published`): its agent card is on the bus, so it can be addressed;
- `JobResourcesFit=True` (`Fits`).

`CardPublished` reads `BusConfigPending` for a short while after an apply, while the bus loads the new profile.

Then check its worker pods:

```sh
kubectl get pods -n kubeagents-system-profiles -l kubeagents.x-k8s.io/agentprofile=pod-health
```

Common refusals:

| Condition and reason                      | What it means                                                                                                                                                                                    |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `IdentityReady` `NoPlatformAgent`         | There's no PlatformAgent in the profile's namespace. Apply the profile in the PlatformAgent's namespace.                                                                                         |
| `IdentityReady` `InvalidProfile`          | The name is refused (too long for its tiers, or reserved), or a topic grant isn't `shared.<topic>` or `agent.<agent>.<topic>`, or it publishes to another agent's topic. The message says which. |
| `IdentityReady` `HarnessNotSupported`     | `harness.type` names a harness the operator doesn't run. Remove the field.                                                                                                                       |
| `TiersRendered` `TierUnknown`             | A tier in `allowedTiers` is neither built-in nor a `Tier` in the install's namespace.                                                                                                            |
| `TiersRendered` `TierModeConflict`        | More than one unattended-mode tier is listed.                                                                                                                                                    |
| `JobResourcesFit` `OutsideAutopilotRatio` | The Job's CPU and memory are outside Autopilot's ratio.                                                                                                                                          |

The operator doesn't read the persona, so a bad persona never shows in these conditions. It shows at the pod: the `stage-persona` init container fails (where the image is copied, and its `/files` is missing or empty), the `persona-render` init container fails, or the `worker` container stops before it takes a task. Read their logs:

```sh
kubectl logs -n kubeagents-system-profiles -l kubeagents.x-k8s.io/agentprofile=pod-health -c stage-persona --tail=-1
kubectl logs -n kubeagents-system-profiles -l kubeagents.x-k8s.io/agentprofile=pod-health -c persona-render --tail=-1
kubectl logs -n kubeagents-system-profiles -l kubeagents.x-k8s.io/agentprofile=pod-health -c worker --tail=-1
```

## 5. Use it

A chat message goes to the platform agent. The gateway doesn't send it to a profile on its own. A profile is reached in one of two ways:

- **Address it directly** with the MCP server's `send_message`, using `addressee: pod-health` and `parameters` for the project, location, cluster and namespace. [A2A MCP server → Sending a turn to an AgentProfile](/kube-agents/reference/a2a-mcp/#sending-a-turn-to-an-agentprofile) describes the call.
- **Delegate to it** from an agent session with the `delegate` tool, which lists the profiles the session's tier may use, with their descriptions.

To see that it answered: in chat, a task shows as submitted and then posts its answer, or a line that says, in words, that it failed or was refused and why. Through MCP, `send_message` returns the answer, or a task you can read later with `task_control`, and a refusal names a reason such as `tier-not-allowed` or `parameters-invalid`.

## 6. Change or remove it

Edit the manifest and apply it again. A change to the pod's settings (the images, harness, resources) rolls the warm pool one pod at a time. To ship a new persona, push it under a new tag and set `persona.image` to that tag.

Removing a tier from `allowedTiers` drains it: its running tasks finish, and no new task starts at that tier.

To remove the profile:

```sh
kubectl delete agentprofile pod-health -n kubeagents-system
```

The delete waits until the profile's agent card is withdrawn from the bus. Then the operator removes the ServiceAccounts it created, the profile's queues and its warm pool. A ServiceAccount you named in `identity.serviceAccountName` is left in place. For about six hours after the delete (the ceiling on any task's deadline, plus a margin), the profile stays in the dispatcher's configuration marked as draining, and then it's dropped. Delete the persona image from your registry yourself.

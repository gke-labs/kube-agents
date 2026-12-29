---
title: Operator overview
description: The Kubebuilder-based Go controller that reconciles PlatformAgent custom resources.
sidebar:
  order: 0
---

The `k8s-operator` is a Kubernetes controller that turns a `PlatformAgent` custom resource into a running Platform Agent Deployment plus everything it needs — Service, ServiceAccount, RBAC, PersistentVolumeClaims, and ConfigMaps for the agent config and logging. It also runs mutating (defaulting) and validating admission webhooks for the `PlatformAgent` type (see [Admission webhooks](#admission-webhooks)).

Source: [`k8s-operator/`](https://github.com/gke-labs/kube-agents/tree/main/k8s-operator). Full README: [`k8s-operator/README.md`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/README.md).

## Layout

```text
k8s-operator/
├── api/v1alpha1/           # CRD type definitions (Kubebuilder)
├── cmd/                    # manager entrypoint
├── config/                 # Kustomize base for the operator + integrations
├── internal/               # controller reconciler + admission webhook logic
├── examples/               # sample PlatformAgent CR
├── Dockerfile              # controller manager image
└── Makefile                # generate, build, test, deploy
```

## What the operator manages

Custom resources in the `kubeagents.x-k8s.io/v1alpha1` API group:

- **`PlatformAgent`** — declares a Platform Agent instance, container image, service account, chat integrations, and harness toggles.
- **`AgentPlugin`** — declares OCI plugin extensions, secret environment variables, and allowed configuration overrides targeted to a `PlatformAgent`. The repository ships the Pub/Sub alert adapter and the GKE stockout investigator: [Shipped plugins](/operator/agentplugin-crd/#shipped-plugins).
- **`AgentProfile`** — declares one kind of A2A agent pod; the operator renders its ServiceAccount, bus identity and agent card. See [AgentProfile CRD](/operator/agentprofile-crd/).
- **`Tier`** — names what a task may do at a tier. The operator renders every `Tier` into the tiers file the capability verifier, the gateway and the auth callout load, and an `AgentProfile` lists the tiers it runs at in `allowedTiers`; the PlatformAgent's `spec.tiers.membership` maps people to them. See [Tier CRD](/operator/tier-crd/).
- **`AgentSchedule`** — runs a prompt, or a built-in schedule's helper script, on an `AgentProfile` on a cron schedule, each run an `Unattended` task. On by default (`operator.agentSchedules.enabled`); the built-in schedules render only where their profiles are enabled, and a user schedule with a creator doesn't fire yet (one the Hermes cron import made fires once its job yields). See [AgentSchedule CRD](/operator/agentschedule-crd/).
- **`TeamBinding`** — lists the people of a team, and the team's namespaces on its clusters. Nothing reads it yet. See [TeamBinding CRD](/operator/teambinding-crd/).
- **`ScheduleRunners`** — the operator's list, in each namespace with a PlatformAgent, of the one A2A gateway that may write a person's schedules for them: the creator admission policy's param. The operator writes it; nothing else may. See [ScheduleRunners CRD](/operator/schedulerunners-crd/).

The controller reconciles a `PlatformAgent` into:

- A `Deployment` (named `<name>-gateway`) for the Platform Agent, running the Hermes runtime with a Fluent Bit log-forwarding sidecar and an `agent-api-auth` sidecar that terminates the PlatformAgent API bearer key, runs the `k8s-event-watcher`, runs the `drift-detector` where an install has enabled it, and runs the audit-report store listener on 8700, which renders with the A2A stack on every install. The gateway executes nothing the model wrote; which credentials it does hold, and why, are on [Credential isolation](/reference/credential-isolation/).
- A `StatefulSet` (named `<name>-shell`) and its `Service`, the shell sandbox: `sshd` on `2222`, the durable `/opt/data`, the wrapper that stands in for `gcloud`, and a stock `kubectl` routed through `<name>-kube-proxy`. This is the pod that runs model-authored commands, and its ServiceAccount carries no Workload Identity annotation.
- A `Deployment` (named `<name>-credential-proxy`), a `ClusterIP` `Service` on port `8765`, a `PodDisruptionBudget` (`maxUnavailable: 1`, which on its one active replica refuses no eviction and blocks no drain), a control `Secret` (`<name>-credential-proxy-control`) under `sizingProfile: auto` in-cluster or with `spec.security.tierIdentity` set, and under `auto` only a `Lease` (`<name>-credential-proxy`, `coordination.k8s.io/v1`) for active-standby `RollingUpdate` cutovers (default and fixed profiles use `Recreate`), plus a `NetworkPolicy` narrowing who may reach it (the sandbox and the gateway on `8765`; pods in `gke-gmp-system`, where the managed-Prometheus collector runs, and the operator's own pods on port `8766`, which serves `/metrics` unauthenticated and, under `auto`, `/control/*` bearer-authenticated) — the credential broker, which holds every credential in the install and executes the real CLIs on the sandbox's behalf. See [Credential isolation](/reference/credential-isolation/).
- A `Service` fronting the gateway `Deployment` (API port `8642`, plus dashboard port `9119` when the dashboard is enabled).
- A `PodDisruptionBudget` selecting the Deployment's pods, `maxUnavailable: 1` at every replica count. That declares the agent evictable rather than blocking node drains, and it stays correct when the agent is scaled — a budget keyed to the replica count would deadlock drains the first time someone scaled back to one.
- A `ServiceAccount` (annotated for Workload Identity) plus RBAC — a viewer `ClusterRoleBinding` and an "explorer" `ClusterRole` with its own `ClusterRoleBinding`.
- `PersistentVolumeClaim`s for the agent's data and system metadata.
- `ConfigMap`s for the pod: config overlays merged into each Hermes profile's `config.yaml` at startup (including the whole rendered config for the default, Planning Agent, profile — see [how config reaches each profile](/operator/platformagent-crd/#how-config-reaches-each-profile)), a `SETTINGS.md` (GKE scope) mounted into `/opt/data/`, the [`spec.scope`](/operator/platformagent-crd/#specscope) declaration as `scope.json` mounted at `/etc/kube-agents/`, and a Fluent Bit config for the logging sidecar. Each profile's base config is baked into the image and scaffolded at startup.
- A `ConfigMap` (named `<name>-hold`) holding [`spec.hold`](/operator/platformagent-crd/#spechold) as `hold.json`, mounted into the credential broker, `kube-proxy`, and `agent-api-auth` at `/etc/kube-agents/hold/`. No pod template hashes it, so a hold rolls nothing.
- A `ConfigMap` (named `<name>-credential-proxy-pinned-bases`), only while a repository sets [`baseBranch`](/operator/platformagent-crd/#specintegrationrepositoriesbasebranch), holding every base as `pinned-bases.json`, mounted read-only into the credential broker and its exec tier. The broker's pod template carries the list's hash, so a changed base rolls the broker and its exec tier.
- A `Secret` (named `<name>-profile-identities`) holding the profile identity map as `identities.json`, `{}` with no `AgentProfile` bound, mounted into the credential broker, its exec tier and `kube-proxy` at `/var/run/secrets/kubeagents/profile-identities`. It names ServiceAccounts and holds no credential. The name is reserved: a Secret by that name that the `PlatformAgent` does not own is an error.
- A `Secret` (named `<name>-report-seed-grant`), only while an audit-report seed grant is live, mounted read-only into `agent-api-auth` at `/var/run/secrets/kubeagents/report-seed-grant`. While a request is being hashed, also a clone of the shell sandbox's data claim (`<name>-report-seed-clone`), and a one-shot pod and a deny-all `NetworkPolicy`, both named `<name>-report-seed-hash`; all three are deleted when it finishes.
- A `ConfigMap` (named `<name>-usage-counters`) holding the totals and per-pod baseline behind `status.usage`'s counters, owned by the CR, so it is collected with it, and written outside the reconcile loop; the operator writes it on the leader, at most once per five-minute poll, when a total or the per-pod baseline changed; a quiet poll writes nothing.
- Optional integrations wired through the CR `spec.integration` block: Google Chat (Pub/Sub topic/subscription), Slack (bot/app token secret refs), and version control (`forges` and the `repositories` on them — GitOps, managed and read-only context — with `github` as a deprecated alias).
- The A2A stack (NATS, bus provisioning, the auth callout, the capability verifier and the A2A gateway, on the console door alone until a chat backend is configured), and a `hermes-bridge` container in the agent pod, the bus's task executor, from the first render unless the CR declares its own — see the [PlatformAgent CRD page](/operator/platformagent-crd/) for what it renders.

## Fields another writer adds to a Deployment

The operator applies each Deployment it renders with server-side apply, which takes back every field the render sets but leaves fields that another field manager added. On the Deployments below it then reads the Deployment's `managedFields` and reports, without changing anything, each field that another field manager owns and its own apply does not.

It checks the credential broker `<name>-credential-proxy`, its exec tier, `<name>-kube-proxy`, the Teams inbound relay `<name>-teams-inbound` and the profile worker pools in `<namespace>-profiles`; and the gateway Deployment `<name>-gateway` and the A2A gateway, auth callout, dispatcher, capability verifier, MCP server and curator. A gateway run as a StatefulSet, and every other workload, isn't checked.

What counts:

- Anything under the pod template's spec, whatever the field: a container, an env var, a volume, a port, a `nodeSelector`, or a field inside an entry the operator renders, such as an env entry's `valueFrom`.
- `spec.paused`: a paused Deployment keeps its old pods.
- On the broker, its exec tier, kube-proxy, the Teams inbound relay and the profile worker pools, the pod template's labels and annotations, key by key. A label can match a permissive NetworkPolicy, and an annotation can make a webhook inject a container. A label the Deployment's selector uses isn't reported. The gateway takes template labels and annotations from its spec, so they aren't checked there or on the A2A components; an injection annotation on the gateway's template is not reported.

A field the operator's own apply also owns is the operator's. Common values the API server sets by default, such as `dnsPolicy: ClusterFirst`, a port's `protocol: TCP` or a volume's `defaultMode`, aren't reported when another manager owns them, so applying an exported copy of the Deployment reports only what it adds. The annotation `kubectl rollout restart` writes isn't reported, and `replicas` and status are out of scope.

When a Deployment gains a foreign field, the operator writes one `ForeignFieldFound` Warning event on the PlatformAgent listing that Deployment's new fields and their managers: containers, template annotations, volumes and host settings first, template labels last. The `ForeignPodTemplateFields` condition lists the fields the pass found, in the same order. A full pass that finds none removes the condition; a pass that parks early never clears it and writes what it found. A field stays reported while it is on the Deployment and the operator's apply doesn't own it, even if its writer removes its own `managedFields` entry. Nothing is removed, and `Ready` and the phase are unaffected.

On the credential broker, a rollout whose template carries such a field isn't handed to its new pod: the old pod keeps serving, and the [`CredentialProxyHandoffHeld`](/operator/platformagent-crd/#status) condition names the fields until no such field is left on the template.

The report reads `managedFields`, so it can't see a field that no entry names: one an admission webhook or a `MutatingAdmissionPolicy` adds to the operator's own apply, or one whose writer removed its entry before the operator first looked. No condition doesn't prove that no field was added.

To keep an env var, a volume or a sidecar on the gateway, add it through the PlatformAgent spec (`spec.deployment.env`, `extraVolumes`, `extraVolumeMounts`, `sidecars` and the rest of [`spec.deployment`](/operator/platformagent-crd/#specdeployment)). On a chart install, set env through the chart value `platformAgent.deployment.env`: the chart owns the PlatformAgent, and a hand edit of it can be lost at the next chart apply. The A2A components and the credential-holding Deployments take no env, volumes or sidecars from the spec, so a field reported there is one to remove.

To remove a field, change the tool that added it (the manager the event names), or the field returns. A field added by hand can be removed with `kubectl edit deployment <name>` or a JSON patch, such as `kubectl patch deployment <name> --type=json -p '[{"op":"remove","path":"/spec/template/spec/containers/0/env/3"}]'` with the index the field has in `kubectl get deployment <name> -o yaml`. Removing a pod-template field rolls the workload. The condition clears on the next full pass.

## Custom resource shape

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: PlatformAgent
metadata:
  name: platformagent
  namespace: kubeagents-system
spec:
  harness:
    clusterName: cluster-a
    location: us-central1-a
    projectId: example-project
    hermes:
      dashboardEnabled: true
      pluginsDebug: false
      apiServerSecretRef:
        name: platformagent-secrets
        key: api-key
  deployment:
    # Image is optional and omitted here on purpose. Omit it to use the
    # operator's default image (its PLATFORM_AGENT_IMAGE env var for
    # private-registry installs, else the public ghcr.io image; see the Docker
    # images page). Set it only to pin an image/registry for this agent:
    #   image: registry.example.com/kube-agents/platform-agent
    imagePullPolicy: IfNotPresent
  security:
    serviceAccountName: kubeagents-platform-agent
    serviceAccountAnnotations:
      iam.gke.io/gcp-service-account: kubeagents-platform-gsa@<project>.iam.gserviceaccount.com
  integration:
    googleChat:
      # subscription config...
```

`harness.clusterName`, `harness.location`, and `harness.projectId` are all required. The credential
proxy only bootstraps a kubectl context when it has the complete triple; leave any one out and every
`kubectl` call the agent makes resolves to `localhost:8080` instead of a cluster.

Full walkthroughs: [PlatformAgent CRD](/operator/platformagent-crd/), [AgentPlugin CRD](/operator/agentplugin-crd/) and [AgentProfile CRD](/operator/agentprofile-crd/).

## Admission webhooks

The manager serves a mutating (defaulting) and a validating webhook for `PlatformAgent`. The
Kustomize install registers them with `failurePolicy: Fail`. The Helm chart leaves them off by
default (`operator.webhooks.enabled=false`, because the chart cannot install the cert-manager they
need) and registers them at `operator.webhooks.failurePolicy`, which defaults to `Ignore`. The
Terraform full-install composition turns them on, since `enable_webhooks` defaults to `true`
there. So on a supported install the webhooks are registered — but under `Ignore` an unreachable
one admits the object with validation skipped rather than failing the apply, and on a fresh
full-install that is the first `PlatformAgent` rather than an edge case: Helm applies the webhook
configurations ahead of the cert-manager `Certificate` and the CR in the same release, which is
why the default is `Ignore` at all. Setting it to `Fail` is supported and documented (see the
[chart README](https://github.com/gke-labs/kube-agents/blob/main/charts/kube-agents/README.md)).
Controls that must hold regardless are enforced in the render as well as at admission.

**An update that leaves the spec as it is stored can be admitted over an entry the operator leaves out.** The operator leaves some entries out of the agent Pod whatever admission did. They are a `hostPath` volume, a storage whose volume or claim name the API server would refuse, and an environment variable under a sensitive name. So is a volume under one of the gateway Pod's own volume names, except `a2a-bus-token`, `a2a-nats-ca` and `watcher-credential-proxy-token`, which still refuse. So are an init container or sidecar whose `securityContext` the webhook refuses, named in the `ContainersDropped` condition, and a volume whose source is an inference key Secret. The volumes and storages are named in the `VolumesDropped` condition.

The operator also leaves out an item of `spec.integration.mcpServers` whose `credentialsRef` names one of the keys that the chart and the operator use in the shared credentials Secret. The credential broker does not get that item, and an `IntegrationWarning` Event names it.

Such an entry can be stored when the webhook was off or unreachable, or before a release refused it.

An update that leaves the spec unchanged is then admitted with a warning naming each such entry, so labels, annotations, finalizers and the operator's own writes still go through, and the condition naming the entry still reaches status. Any other refusal still refuses the update, including a second refusal on the same entry, and any change to the spec is checked in full.

**An update that leaves the spec as it is stored is also admitted while another `PlatformAgent` exists.** One `PlatformAgent` per cluster is supported, and the webhook refuses a second on create and on any change to its spec. An update that leaves a stored agent's spec as it is, such as the operator's finalizer add, a label or an annotation, is admitted with a warning. The agent then reconciles, parked unless it is the cluster's oldest ([`AnotherPlatformAgentInCluster`](/operator/platformagent-crd/#what-ready-reports)), and every `PlatformAgent` names the others on its `SinglePlatformAgent` condition. The spec is compared as the defaulting webhook leaves it, so a stored object that lacks a default still counts as unchanged.

**The webhook server listens on port `10250`, not Kubebuilder's usual `9443`.** GKE creates one
firewall rule from the control plane to the nodes, and it permits only `tcp:443` and `tcp:10250`. The
API server dials the endpoint pod IP on the Service's `targetPort`, so on a private cluster a webhook
on any other port is unreachable until someone adds a VPC firewall rule for it — per cluster, by
hand. Serving on 10250 lands inside the rule GKE already made. It does not collide with the kubelet,
which binds 10250 on the node IP in a different network namespace.

The port is set in three places that must agree, and a test under `make test` fails if they drift: the
`--webhook-port` flag default in the webhook package, the manager `containerPort`, and the Service
`targetPort`. The Service `port` stays `443` regardless — that is what the `*WebhookConfiguration`
`clientConfig` resolves to, not what crosses the network.

### Serving on a different port

On a cluster where 10250 is not the reachable port — one that scopes GKE's rule to node IPs, or a
non-GKE cluster with its own constraints — **moving `--webhook-port` on its own wedges the cluster.**
The flag moves only the listener; the Service keeps sending the API server to 10250, nothing answers,
and `failurePolicy: Fail` blocks every `PlatformAgent` write. That is the outage this port change
exists to prevent, reached from the other side.

All three have to move together, so the override is a Kustomize patch rather than a flag:

```yaml
# config/webhook-port-patch.yaml, referenced from your overlay's `patches:`
- target:
    kind: Deployment
    name: controller-manager
  patch: |
    - op: add
      path: /spec/template/spec/containers/0/args/-
      value: --webhook-port=8443
    - op: replace
      path: /spec/template/spec/containers/0/ports/1/containerPort
      value: 8443
- target:
    kind: Service
    name: webhook-service
  patch: |
    - op: replace
      path: /spec/ports/0/targetPort
      value: 8443
```

Changing the compiled-in default instead of patching means changing the flag default in the webhook
package as well — the test reads both manifests and fails if either still names the old
port. `--webhook-port` rejects anything outside 1–65535 at startup rather than letting
controller-runtime fall back to its own 9443 default.

### Upgrading from an operator that served 9443

Re-apply the manifests; do not bump the image alone. `targetPort` lives in the Service, so a
`kubectl set image` — or any pipeline that rolls the tag without re-applying `config/webhook/` —
leaves the Service pointing at 9443 while the new pod listens on 10250, which is the wedge described
below. `make deploy IMG=$IMG` applies both.

Applying both together still leaves a short window: the Service starts sending traffic to 10250 the
moment it is applied, and the old pod does not answer there. Any `PlatformAgent` write in the gap
between the Service change and the new pod becoming Ready fails closed. It is seconds on a healthy
rollout, but schedule the upgrade accordingly rather than alongside a `PlatformAgent` change.

**If the API server cannot reach the webhook**, `failurePolicy: Fail` means every `PlatformAgent`
create, update, and delete fails with a timeout — including the edits you would use to fix it. Errors
read `context deadline exceeded` or `failed calling webhook`. To recover, and to roll back a bad
webhook deployment:

```bash
kubectl delete validatingwebhookconfiguration kubeagents-validating-webhook-configuration
kubectl delete mutatingwebhookconfiguration kubeagents-mutating-webhook-configuration
kubectl -n kubeagents-system set env deploy/kubeagents-controller-manager ENABLE_WEBHOOKS=false
```

That leaves the cluster with the validation coverage a chart install with
`operator.webhooks.enabled=false` has. The CRD's own schema and CEL rules still run -- those
belong to the API server, not to the webhook -- as does whatever the render enforces on its own.
What goes away is everything the operator's admission checks add on top, the bus-credential
refusals among them. Re-apply with `make deploy IMG=$IMG` once the cause is fixed.

## An image ahead of its ClusterRole

The webhook port above is one instance of a general skew: `make deploy` ships the operator's RBAC objects
with the image, and only when it is re-run. A controller deployed from a floating tag such as `:latest`
is upgraded on its next pod reschedule while the applied roles stay put, and the first verb
the newer controller needs that the older role lacks fails every reconcile with `forbidden`.
Two things say so.

`make deploy` refuses an `IMG` whose tag is `latest`, `main`, `master`, `HEAD`, `dev`, or missing,
unless `ALLOW_MUTABLE_IMG=1` is set for a cluster that will be thrown away before its next
reschedule.

The controller checks its own permissions with `SelfSubjectAccessReview` when it starts and every
five minutes after, on its own ticker rather than on the reconcile worker. A denial is one
`RBAC self-check failed` line in the startup log naming the denied permissions
(`patch poddisruptionbudgets.policy`) and the fix, and a `Degraded` condition with reason
`RBACIncomplete` carrying the same text on each `PlatformAgent` it reconciles that is not already
`Degraded` for another reason. The namespaced write verbs are also probed in the namespace of each
`PlatformAgent` once the controller has reconciled it, and in its profile namespace once that
namespace exists. A denial there is learned after startup,
logged as `RBAC self-check result changed`, and written on that agent alone, with the namespace in
the label. Reconciles continue; the steps that need the missing verb still fail
until the manifests are re-applied. Re-applying them with the same image tag restarts nothing and
triggers no reconcile, so the condition follows the next reconcile after the probe notices: every
five minutes while the condition stands and the reconcile completes, or, while the reconcile itself
is failing on the missing verb, on controller-runtime's retry backoff, which caps at about seventeen
minutes.

## Manager cache and memory sizing

Every informer the manager starts is cluster-wide (`PlatformAgent` is namespaced, and the RBAC prune and foreign-`ServiceAccount` checks have to see unlabelled objects in the cluster). Pods, Secrets and the A2A bookkeeping objects are read live without informers, and `Coordination/v1` `Lease` watches are filtered by the A2A gateway label. The manager caches the twelve cluster-scaling resource kinds below across all namespaces, stripping `metadata.managedFields` on ingest and keeping `kubectl.kubernetes.io/last-applied-configuration` so cached `Update` calls do not strip that annotation from live objects.

The chart's default memory limit for the manager is `512Mi` (and the chart refuses a lower limit). At startup the manager sets its Go soft memory limit (`GOMEMLIMIT`) to nine tenths of `OPERATOR_MEMORY_LIMIT_BYTES` (`460.8 MiB` at `512Mi`). On GKE Autopilot without Pod bursting, the cluster clamps a container's limit to its request (`256Mi` by default), so an Autopilot install on a large host cluster must raise `operator.resources.requests.memory` alongside `limits.memory`.

| Cached kind              | Raw live heap per 1,000 objects | Cached live heap per 1,000 objects (`managedFields` stripped) | Without `last-applied-configuration` per 1,000 objects | `managedFields` saved | `last-applied-configuration` share of cached heap |
| ------------------------ | ------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------ | --------------------- | ------------------------------------------------- |
| `Deployment`             | 11.2 MiB                        | 8.5 MiB                                                       | 6.2 MiB                                                | 23.8%                 | 27.3%                                             |
| `StatefulSet`            | 9.5 MiB                         | 7.9 MiB                                                       | 6.2 MiB                                                | 16.5%                 | 21.0%                                             |
| `PersistentVolumeClaim`  | 4.6 MiB                         | 3.7 MiB                                                       | 3.0 MiB                                                | 19.2%                 | 19.0%                                             |
| `NetworkPolicy`          | 3.9 MiB                         | 3.5 MiB                                                       | 2.4 MiB                                                | 9.9%                  | 30.9%                                             |
| `ConfigMap` (~0.6 KiB)   | 3.6 MiB                         | 3.2 MiB                                                       | 1.9 MiB                                                | 11.2%                 | 41.9%                                             |
| `Service`                | 3.7 MiB                         | 3.0 MiB                                                       | 1.9 MiB                                                | 18.5%                 | 36.2%                                             |
| `ClusterRole`            | 3.4 MiB                         | 3.0 MiB                                                       | 2.0 MiB                                                | 10.8%                 | 34.3%                                             |
| `Role`                   | 3.2 MiB                         | 2.9 MiB                                                       | 1.9 MiB                                                | 11.3%                 | 32.6%                                             |
| `PodDisruptionBudget`    | 3.3 MiB                         | 2.4 MiB                                                       | 1.5 MiB                                                | 27.4%                 | 35.7%                                             |
| `ClusterRoleBinding`     | 2.4 MiB                         | 2.0 MiB                                                       | 1.1 MiB                                                | 16.5%                 | 45.1%                                             |
| `RoleBinding`            | 2.4 MiB                         | 2.0 MiB                                                       | 1.1 MiB                                                | 16.8%                 | 43.7%                                             |
| `ServiceAccount`         | 2.2 MiB                         | 1.8 MiB                                                       | 1.3 MiB                                                | 18.4%                 | 24.1%                                             |
| **Balanced 12-kind mix** | **4.5 MiB**                     | **3.7 MiB**                                                   | **2.6 MiB**                                            | **17.5%**             | **29.9%**                                         |

`ConfigMap` cache cost grows linearly with payload size above the 0.6 KiB baseline in the table (and doubles when `kubectl.kubernetes.io/last-applied-configuration` mirrors the `data` map).

To size `operator.resources.limits.memory` (and `requests.memory` on Autopilot), sum the host cluster's object counts across the twelve kinds using the cached column above:

```text
cache_live_heap_mib =
  8.5 * (Deployments / 1000) +
  7.9 * (StatefulSets / 1000) +
  3.7 * (PersistentVolumeClaims / 1000) +
  3.5 * (NetworkPolicies / 1000) +
  3.2 * (ConfigMaps / 1000) +
  3.0 * ((Services + ClusterRoles + Roles) / 1000) +
  2.4 * (PodDisruptionBudgets / 1000) +
  2.0 * ((ClusterRoleBindings + RoleBindings) / 1000) +
  1.8 * (ServiceAccounts / 1000)
```

Reserve at least 2.5 times `cache_live_heap_mib` (plus 64 MiB for the base runtime, goroutine stacks and webhook TLS state) so initial list decoding and periodic relists stay below the 0.9 Go soft limit without GC thrashing or OOM kills:

- **Raise above `512Mi` (`1Gi` request and limit, as in `examples/values-fleet.yaml`)** when `cache_live_heap_mib` exceeds **180 MiB**. That threshold is reached at roughly **50,000 watched objects** in a balanced cluster mix, or at roughly **20,000 `Deployment` and `StatefulSet` objects** (or 15,000 workloads alongside 20,000 `ConfigMap`, `Service` and RBAC objects).
- **On GKE Autopilot without bursting**, the default `256Mi` request clamps the container limit to `256Mi` (`230.4 MiB` soft limit). Raise `operator.resources.requests.memory` to `512Mi` once `cache_live_heap_mib` exceeds **75 MiB** (roughly **20,000 watched objects** in a balanced mix, or **9,000 `Deployment` and `StatefulSet` objects**), and to `1Gi` past 50,000 watched objects. See [Fleet and host-cluster sizing](/deploy/fleet-sizing/).

## Related resources

- [PlatformAgent CRD](/operator/platformagent-crd/) — reference for `PlatformAgent` custom resource.
- [AgentPlugin CRD](/operator/agentplugin-crd/) — reference for `AgentPlugin` custom resource.
- [AgentProfile CRD](/operator/agentprofile-crd/) — reference for `AgentProfile` custom resource.
- [PlatformAgent fields](/operator/platformagent-fields/), [AgentPlugin fields](/operator/agentplugin-fields/) and [AgentProfile fields](/operator/agentprofile-fields/) — every `spec` and `status` field of each resource, generated from the operator's Go API types.
- [`k8s-operator/README.md`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/README.md) — build, test, and run the operator locally.
- [`scripts/installer/README.md`](https://github.com/gke-labs/kube-agents/blob/main/scripts/installer/README.md) — the installer helper scripts (`install.env` loader, tfvars generator), at the repository root rather than under `k8s-operator/`.

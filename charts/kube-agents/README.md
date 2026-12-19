# kube-agents Helm Chart

Canonical GKE-oriented Helm chart for deploying the Kube-Agents Kubernetes Operator and Platform Agent Custom Resource.

## Prerequisites

- NetworkPolicy enforcement on the cluster (Dataplane V2 or Calico): the chart's NetworkPolicies need it. On a cluster without it, set `platformAgent.annotations."kubeagents.x-k8s.io/network-policy-enforcement": absent-accepted` to record that the install proceeded without it
- Kubernetes 1.29+ (GKE Autopilot or Standard) — the credential proxy is a native sidecar, and `SidecarContainers` is beta and on by default from 1.29 (alpha and off in 1.28, GA in 1.33)
- A Google Service Account (GSA) with a Workload Identity binding to the credential
  broker's Kubernetes ServiceAccount — `kubeagents-platform-agent` in the release
  namespace by default (`platformAgent.security.serviceAccountName`). The agent
  gateway runs as its own `<name>-gateway-agent`, which holds no cloud identity:

  ```bash
  gcloud iam service-accounts add-iam-policy-binding <GSA>@<PROJECT>.iam.gserviceaccount.com \
    --role roles/iam.workloadIdentityUser \
    --member "serviceAccount:<PROJECT>.svc.id.goog[kubeagents-system/kubeagents-platform-agent]"
  ```

  Then set the KSA annotation via
  `--set platformAgent.security.serviceAccountAnnotations."iam\.gke\.io/gcp-service-account"=<GSA>@<PROJECT>.iam.gserviceaccount.com`.

- A Secret with the agent's credentials in the release namespace (name from
  `platformAgent.credentials.secretName`, default `platform-agent-secrets`),
  holding `API_SERVER_KEY` plus your model-provider key (`ANTHROPIC_API_KEY`,
  `GEMINI_API_KEY`, or `OPENAI_API_KEY` — `vertex_ai` needs none by default,
  since it authenticates with Workload Identity unless
  `litellm.vertex.credentialsSecretRef` is set, and for `openai_compatible` the
  `OPENAI_COMPATIBLE_API_KEY` is optional) and optional `SLACK_BOT_TOKEN` /
  `SLACK_APP_TOKEN`. For dev installs the chart can create it from values
  (`platformAgent.credentials.create=true` + `platformAgent.credentials.data`).

  Two further keys are read from the same Secret but generated rather than
  asked for, since no value an operator could choose is better than a random
  one: `SESSION_KV_API_KEY` (bearer token for the pod-local Session KV server)
  and `SESSION_KV_SALT` (HMAC salt for pseudonymising chat identities). With
  `create=true` the chart generates them on install and carries the existing
  values forward on upgrade — rotating the salt would re-anonymise every user,
  severing their past sessions from their future ones. With `create=false`,
  whatever created the Secret supplies them; the Terraform full-install
  composition does.

  Two more, `SANDBOX_SSH_PRIVATE_KEY` and `SANDBOX_SSH_PUBLIC_KEY`, are the
  agent's keypair for the shell sandbox, and they are the one pair the chart
  cannot generate: sprig can make an ed25519 private key but has no function
  that encodes the public half in `authorized_keys` form. Supply both or
  neither. The Terraform full-install composition generates them and
  `upgrade.sh` backfills them, so only a bare `helm install` has to supply them
  by hand. Given the public half, the chart
  also renders `<platformAgent.name>-shell-authorized-keys`, the single-entry
  Secret the sandbox mounts — the sandbox never mounts the credential Secret
  itself. With `create=false`, the template reads `SANDBOX_SSH_PUBLIC_KEY` via
  Helm `lookup`, so offline `helm template` renders (such as Argo CD) omit
  `<platformAgent.name>-shell-authorized-keys` and you must provision that
  Secret alongside `platform-agent-secrets`; see
  [Deploying kube-agents via Argo CD without Helm lookup](../../docs/site/src/content/docs/deploy/gitops-argocd.md#deploying-kube-agents-via-argo-cd-without-helm-lookup)
  for the `ExternalSecret` layout and SSH keypair rotation procedure. The sandbox
  is always on — `harness.experimental.shellSandbox.enabled`
  is not a toggle, the operator refuses `false`, and this chart fails at template
  time — so without the pair the agent has no key to dial the sandbox with. See
  [`docs/designs/agent-shell-sandboxing.md`](../../docs/designs/agent-shell-sandboxing.md).

  Absent, the pod starts anyway — but the in-pod `k8s-event-watcher`
  authenticates with `SESSION_KV_API_KEY`, treats an empty value as fatal, and
  exits on every start, so **no cluster events are watched at all**; the
  container stays Ready and its log is the only place that says so. The Session
  KV server also answers `503` to every request, and identity hashing falls back
  to a per-pod salt with a warning. Add the keys to the Secret before upgrading
  an installation that predates them.

## Usage

Helm installs OCI charts directly (there is no `helm repo add` for OCI
registries):

```bash
helm install kube-agents oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents \
  --version X.Y.Z \
  --namespace kubeagents-system --create-namespace \
  --set platformAgent.harness.clusterName=my-cluster \
  --set platformAgent.harness.location=us-central1 \
  --set platformAgent.harness.projectId=my-gcp-project
```

`platformAgent.harness.{clusterName,location,projectId}` are required and have
no defaults — rendering fails until they are set.

The chart ships a `values.schema.json`, so an unknown or mistyped key — a
`clustername` for `clusterName`, a `replicaCount` of `two` — fails `helm lint`,
`helm template`, `helm install` and `helm upgrade` with the offending path before
anything renders; the Terraform `helm_release` validates the same way. Blocks the
templates hand on without reading, such as `platformAgent.annotations` and the
`resources` maps, are not checked below their key; the schema's `description`
lists every one. An all-digit image tag is admitted as an integer, so
`--set operator.image.tag=20260913` renders without `--set-string`.

These commands also sandbox the model-executing pods — the shell sandbox
(`<agent>-shell`), `AgentProfile` workers, and A2A session pods — under the
`gvisor` RuntimeClass, which the chart enables by default via
`platformAgent.harness.experimental.shellSandbox.runtimeClassName`. On a
cluster that has no such RuntimeClass the operator reports
`RuntimeClassNotFound` and stops before reconciling the workloads; add
`--set platformAgent.harness.experimental.shellSandbox.runtimeClassName=""` to
run on the standard container runtime. See
[Agent runtime knobs](#agent-runtime-knobs) for what the sandbox needs.

**Upgrading an existing release picks this up too.** Helm applies the new
chart's defaults for any key your release does not already set, so a release
installed before this default and upgraded without pinning the value starts
asking for the sandbox on its model-executing pods. On a cluster with no
`gvisor` RuntimeClass that upgrade is quiet rather than loud: the operator
stops at its RuntimeClass check before touching the workloads, so the
workloads from the previous reconcile keep running on the standard runtime —
and every later change to the CR goes unapplied — while `.status` reports
`Degraded` with `RuntimeClassNotFound`. `helm upgrade` itself reports success.
Pass `--set platformAgent.harness.experimental.shellSandbox.runtimeClassName=""`
to stay on the standard runtime, or check
`kubectl get platformagent -n kubeagents-system -o jsonpath='{.items[0].status}'`
after the upgrade.

### Installing from a repository checkout

The `appVersion` in a checkout's `Chart.yaml` is a placeholder that never
corresponds to a published image tag, so checkout installs must override
**both** image tags with tags that exist. A `main` checkout's chart can be
ahead of the newest release, so for a commit of `main` build its images, and
set `global.imageRegistry` to the registry that holds them and both tags to the
tag you pushed. GHCR carries releases: a release version, or `latest` for the
newest release, as here:

```bash
helm install kube-agents ./charts/kube-agents \
  --namespace kubeagents-system --create-namespace \
  --set platformAgent.harness.clusterName=my-cluster \
  --set platformAgent.harness.location=us-central1 \
  --set platformAgent.harness.projectId=my-gcp-project \
  --set operator.image.tag=latest \
  --set platformAgent.deployment.image.tag=latest
```

### Installing from a mirrored registry

Clusters that may only pull from an approved registry need every image copied
there first — `make mirror-images MIRROR_PREFIX=<prefix>` from the repository
root does that, driven by `images.json`. Then point the chart at the copy:

```bash
helm install kube-agents ./charts/kube-agents \
  --namespace kubeagents-system --create-namespace \
  --set global.imageRegistry=registry.example.com/kube-agents \
  --set global.thirdPartyImageRegistry=registry.example.com/kube-agents \
  --set platformAgent.harness.clusterName=my-cluster \
  --set platformAgent.harness.location=us-central1 \
  --set platformAgent.harness.projectId=my-gcp-project \
  --set operator.image.tag=latest \
  --set platformAgent.deployment.image.tag=latest
```

This example installs from a checkout, so the two tag overrides above still
apply — and they have to name the tag the mirror was populated with, which is
whatever `IMAGE_TAG` `make mirror-images` copied (`latest` by default). From a
published chart, drop them and let `appVersion` pick the release.

`global.imageRegistry` rewrites each image onto the prefix keeping the trailing
name only, matching the flat layout `mirror-images` writes. Set
`global.thirdPartyImageRegistry` to mirror third-party images (LiteLLM,
fluent-bit, the NATS bus's four, Hindsight); empty leaves them on their
upstream registries.

> **Breaking:** `global.thirdPartyImageRegistry` previously fell back to
> `global.imageRegistry`. An empty `global.thirdPartyImageRegistry` now leaves
> third-party images on their upstream registries. If mirroring all images to a
> single private registry prefix, pass `--set global.thirdPartyImageRegistry=<prefix>`
> alongside `--set global.imageRegistry=<prefix>`.

It reaches more than the containers the chart renders. The operator resolves
images at reconcile time that appear in no chart template — the agent
image for a `PlatformAgent` that omits `spec.deployment.image`, the shell
sandbox StatefulSet it renders beside every agent pod, the fluent-bit
logging sidecar it injects into that pod, and the four images of the A2A NATS
bus it renders for every install — so the chart passes them to the
operator as `PLATFORM_AGENT_IMAGE`, `AGENT_SANDBOX_IMAGE`,
`FLUENT_BIT_IMAGE`, `A2A_NATS_IMAGE`, `A2A_PROVISION_IMAGE`,
`A2A_NATS_RELOADER_IMAGE` and `A2A_NATS_EXPORTER_IMAGE`. `PLATFORM_AGENT_IMAGE`
and `AGENT_SANDBOX_IMAGE` follow `global.imageRegistry`, while `FLUENT_BIT_IMAGE`
and the four bus images follow `global.thirdPartyImageRegistry` (the bus images
from `a2aBus.images`, below). Without passing both, a mirrored install reaches
`ghcr.io` and Docker Hub minutes after `helm install` reported success.
`CREDENTIAL_PROXY_IMAGE` and `A2A_BRIDGE_IMAGE` are passed only when
`credentialProxy.image` or `hermesBridge.image` names a `repository` or a `tag`;
empty, the default, leaves the operator deriving the broker from each agent's
image, and the bridge from the agent image when that is the release
`platform-agent` image by tag, else from the operator's release set. A pin
renders under `global.imageRegistry` like the other first-party images and
applies to every `PlatformAgent` the operator manages; `values.yaml` has the
contract. The sandbox image is not derived from the agent image, so the chart
always names it.

The prefix is not a per-image default — it replaces every image's registry and
path, keeping the trailing name, because that is the flat layout
`make mirror-images` writes. Setting `litellm.image.repository` while
`global.thirdPartyImageRegistry` is set therefore changes only the name the prefix is
joined to, not where the image is pulled from. To place images individually —
most on the mirror, one somewhere else — leave `global.imageRegistry` and
`global.thirdPartyImageRegistry` empty and give each `*.image.repository` its full
mirrored path instead; the operator's `PLATFORM_AGENT_IMAGE`, `AGENT_SANDBOX_IMAGE`,
`FLUENT_BIT_IMAGE` and the four `A2A_NATS_*`/`A2A_PROVISION_IMAGE` variables are
rendered from those values either way, and `CREDENTIAL_PROXY_IMAGE` and `A2A_BRIDGE_IMAGE`
from `credentialProxy.image` and `hermesBridge.image` when those are set.
Set `*.image.tag` to the tag alone too, unless the copy keeps the upstream digest: the default tag
carries the upstream digest, and only the registry prefix drops it.

Anything in `operator.extraEnv` is appended after the env vars above and
therefore wins.

`global.imagePullSecrets` is the pull identity for a mirror the nodes' own
credentials cannot read — Harbor or Artifactory with token auth, rather than an
in-project Artifact Registry. An entry is either a bare Secret **name**, so a
single one is reachable with `--set global.imagePullSecrets[0]=regcred`, or the
`{name: <secret>}` map a `PodSpec` takes; any other shape fails the render. It
reaches every pod the chart renders (operator, LiteLLM, the pre-delete cleanup Job)
and the agent pods the operator renders, via `IMAGE_PULL_SECRETS` on the manager and
`spec.deployment.imagePullSecrets` on the `PlatformAgent`. A hand-written `PlatformAgent`
that sets that field replaces the operator's default rather than adding to it.

The Secrets are referenced, never created: keeping registry credentials out of
Helm release data is the point, and the chart has no way to write one that would
not end up there. Create them yourself before installing, which for the usual
case means creating the namespace first, since Helm has not made it yet:

```bash
kubectl create namespace kubeagents-system
kubectl create secret docker-registry regcred \
  --namespace kubeagents-system \
  --docker-server=harbor.example.com \
  --docker-username=robot\$kube-agents \
  --docker-password="$TOKEN"
```

Both commands are idempotent against what Helm then finds. The cleanup Job is
the one to get right: it is a `pre-delete` hook, so a pull it cannot
authenticate fails `helm uninstall` at the one moment the operator is still
running to clear the CR's finalizer.

It does not reach cert-manager, which this chart never renders and which
`operator.webhooks.enabled` requires you to have installed already. Pull that
one from the mirror through its own chart's values.

### Shipped profile images by digest

A release of the chart records the digest of each shipped profile's persona
and worker image (`release-digests.yaml`, written by the release stamp in
`scripts/release/common.sh`). It then renders those images as
`repository:tag@sha256:<digest>` when the profile keeps the chart's own
repository and sets no tag, and the image tag in effect
(`platformAgent.deployment.image.tag`, else the chart's `appVersion`) is the
chart's `appVersion` exactly. Anything else renders `repository:tag`, as before.
A chart from a checkout of `main` records no digests. The digests come from that
file, not from values, so no `--set` can supply one.

Under `global.imageRegistry` the repository is rewritten to the mirror and the
digest kept. Set `global.imageRegistryKeepsDigest: false` when the mirror's
copies have other digests. Each `AgentProfile` carries a
`kubeagents.x-k8s.io/image-pin` annotation saying which images are pinned and
why the others are not, and the install notes say the same.

### A2A NATS bus images (`a2aBus.images`)

The operator renders the A2A NATS bus for every install: the nats-server
StatefulSet, the nats-box provision Job it runs against it, and the config
reloader and Prometheus exporter sidecars in the server's pod. The chart never
renders those workloads; it passes their images to the operator as
`A2A_NATS_IMAGE`, `A2A_PROVISION_IMAGE`, `A2A_NATS_RELOADER_IMAGE` and
`A2A_NATS_EXPORTER_IMAGE`, from these values, the same way `fluentBit.image`
feeds `FLUENT_BIT_IMAGE`:

| Value                              | Env var                   | Upstream repository                            |
| ---------------------------------- | ------------------------- | ---------------------------------------------- |
| `a2aBus.images.nats`               | `A2A_NATS_IMAGE`          | `docker.io/library/nats`                       |
| `a2aBus.images.natsBox`            | `A2A_PROVISION_IMAGE`     | `docker.io/natsio/nats-box`                    |
| `a2aBus.images.configReloader`     | `A2A_NATS_RELOADER_IMAGE` | `docker.io/natsio/nats-server-config-reloader` |
| `a2aBus.images.prometheusExporter` | `A2A_NATS_EXPORTER_IMAGE` | `docker.io/natsio/prometheus-nats-exporter`    |

Each takes `repository` and `tag`; the pins are those in `images.json`, which
`make mirror-images` copies, and the operator's compiled defaults and the chart's
own copy in `templates/_helpers.tpl` (`kube-agents.a2aBusImageDefaults`) are the
same pins (`make images-check` holds the four in step). All four are pinned by
digest as well as tag. Under
`global.thirdPartyImageRegistry` each renders as `<prefix>/<trailing name>:<tag>`
with the digest dropped, because the mirror holds the copy by tag and the
copy's digest differs from the upstream one. A release whose values carry no
`a2aBus` key, as `helm upgrade --reuse-values` from a release before the key
renders, takes the same pins from the chart's templates, so a mirrored install
upgraded that way still pulls the bus from its mirror rather than from the
operator's compiled Docker Hub defaults. `operator.extraEnv` is appended
after these and wins, as for every other variable the chart renders; an entry
that clears `A2A_NATS_EXPORTER_IMAGE` while `A2A_NATS_IMAGE` stays set makes the
operator render the bus without its exporter sidecar, and the chart then
renders no PodMonitoring or scrape alert for it. An `extraEnv` entry is the way to
run the bus without the exporter: a null in `a2aBus.images.prometheusExporter` does
not omit it, because the chart fills the field from its own pins.

`a2aBus.hopImages` lists the NATS server versions a bus upgrade steps through
on its way to `a2aBus.images.nats`, each with `version`, `name` (its
`images.json` entry), `repository` and `tag`. The chart passes them to the
operator as `A2A_NATS_HOP_IMAGES`, comma-separated `version=image` pairs, each
image rendered like the four above but under the mirror as
`<prefix>/<name>:<tag>`, the copy `make mirror-images` writes. An unset or empty
list takes the chart's pins (`kube-agents.a2aBusHopImageDefaults`), which
`make images-check` holds to `images.json`. The operator walks the bus through them, in order, to the nats pin. A list that leaves out or adds a version, or whose tag says another, isn't used: a step whose image the StatefulSet already names keeps it when the list or the operator's registry path names its repository, and any other step takes the operator's own hop. An `A2ABusHopImagesIgnored` Warning event says why, and so does the `A2ABusServerVersion` condition while the bus steps.

### LiteLLM gateway

The agent's baked default model endpoint is
`http://inference-gateway.<namespace>.svc.cluster.local/v1`, so the chart deploys the
LiteLLM gateway by default (`litellm.enabled=true`), mirroring
`k8s-operator/config/integrations/litellm/base` and its provider overlays. `litellm.modelProvider`
(gemini/anthropic/openai/vertex_ai/openai_compatible/sap, or any other LiteLLM provider slug with
`litellm.modelDefaultName` set) picks which provider `model-default` routes to
— the matching API key must be in the credentials Secret, except `vertex_ai`, which
uses Workload Identity by default (or a service-account key Secret when
`litellm.vertex.credentialsSecretRef` is set), `openai_compatible`, whose key is optional, and `sap` and the other slugs,
whose credentials come from the Secret `litellm.envFromSecret` names (all below); `litellm.modelDefaultName`
overrides the per-provider default model; `litellm.maxTokens` (default `0`,
meaning none) puts a `max_tokens` under every alias for a request that names
none, which a self-hosted backend with one combined prompt-plus-output budget
needs — a request's own `max_tokens` still wins (on non-adaptive Claude models
with `fallback.reasoningEffort` set to `low`/`medium`/`high`, LiteLLM sets
`thinking.budget_tokens` to `1024`/`2048`/`4096` and Anthropic requires
`maxTokens > budget_tokens`). `litellm.reasoningEffort`
(`low`/`medium`/`high`, default empty, meaning none) puts a `reasoning_effort`
under every primary alias the same way (the fallback alias carries
`fallback.reasoningEffort`); LiteLLM maps it to `thinkingLevel` on Gemini 3.x
([details](https://kubeagents.dev/concepts/inference-gateway/#setting-the-reasoning-effort)).
On a Gemini 2.5 or 3.x model the gateway asks for the model's thoughts with a
`thinking` key under every primary alias, which a `reasoningEffort` value replaces
([why](https://kubeagents.dev/concepts/inference-gateway/#geminis-thoughts)).
`litellm.budget.usd` (default `0`, meaning none) with `litellm.budget.period`
(default `1d`) puts a spend ceiling on the gateway, LiteLLM's provider budget
for the model's provider split evenly across `litellm.replicaCount`; a replica
whose share is spent refuses model calls until the window ends, and exports the
remaining share as `litellm_provider_remaining_budget_metric`
([details](https://kubeagents.dev/concepts/inference-gateway/#setting-a-spend-ceiling)).
On a Claude model behind `anthropic`, `vertex_ai` or `sap` the gateway
drops `temperature`, `top_p` and `top_k` from every request
([why](https://kubeagents.dev/concepts/inference-gateway/#setting-the-default-model)),
and only a Claude model gets the prompt-caching breakpoints
([why](https://kubeagents.dev/concepts/inference-gateway/#prompt-caching)).
`litellm.fallback` and `litellm.dropParams` (both off
by default) add a fallback alias at a specified reasoning effort with
`router_settings.fallbacks` to it and drop parameters the
provider refuses; `litellm.vertex.credentialsSecretRef` and `projectSecretRef`
read a Vertex service-account key and project from a Secret. The site's
inference-gateway page has the rendered shapes. Set `litellm.enabled=false`
only if you operate your own gateway at that address. LLM-call telemetry is
opt-in (`litellm.otel=true`) — enable it only on clusters that run a reachable
collector, since without one the otel callback aborts every LLM request on DNS
failure.

`litellm.replayShadow` is an eval-only fixture, off by default: CI turns it on to put the
inference-replay shadow proxy in front of LiteLLM ([`hack/replay-proxy/README.md`](../../hack/replay-proxy/README.md)).

`litellm.rollingUpdate.maxUnavailable` defaults to `1` so that a rollout can
replace a Pod in place. Set it to `0` for a zero-downtime rollout, but only
where the namespace has quota headroom for one more LiteLLM Pod: at `0` the
surge Pod is mandatory, and a `ResourceQuota` with no room for it stalls the
rollout instead of completing it. At the default `litellm.replicaCount` of 2 one
replica keeps serving either way; at `replicaCount: 1` the default of `1` means
a rollout drops the only Pod before its replacement is ready, so LiteLLM is
unreachable for up to the three minutes its `startupProbe` allows. `values.yaml`
states the trade in full.

`litellm.redaction.enabled` (on by default; `false` turns it off) makes the
gateway redact every request body before it reaches the provider: the ConfigMap gains the shared redactor module,
the redaction pre-call hook and a `redaction.yaml` rule file, all mounted beside
`/app/config.yaml`, and the gateway container gets `KUBE_AGENTS_REDACTION_CONFIG`
plus an optional `SESSION_KV_SALT` from the credentials Secret to salt the
pseudonyms. The PlatformAgent CR gains a read-only projection of `redaction.yaml` from
that ConfigMap at `/etc/kube-agents-redaction/redaction.yaml`, the fixed path
the agent image looks for, so the image applies the rules to what it writes to
its volume as well. `litellm.redaction.ip.action` (`pseudonym`, `mask`, `"off"` — quoted,
because YAML reads the bare word as a boolean and the render refuses it; unset,
the default, leaves IP literals alone at the gateway and in the agent pod, but
an install that sets `enabled: true` explicitly keeps IP pseudonymisation
unless it sets an action) and
`litellm.redaction.ip.allowCidrs` govern IP literals; `litellm.redaction.rules`
adds named `literal` or `pattern` rules with a `mask` or `pseudonym` action, and
a name, action or source the chart does not accept fails the render.
`install.sh` sets it
from the `LITELLM_REDACTION_*` keys in `install.env`, through the Terraform
example's `litellm_redaction` variable; the kustomize dev base carries no
redaction, so by default the gateway diverges from that base. The site's
[inference gateway page](../../docs/site/src/content/docs/concepts/inference-gateway.md)
owns what is redacted, what is not (responses, chat egress) and why a
pseudonymised identifier is one the agent cannot act on; the site's
[security and IAM page](../../docs/site/src/content/docs/reference/security-and-iam.md)
owns what the image redacts in the files on the agent's volume.

`litellm.traceLogEnabled=true` turns on pass-through trajectory logging across
the gateway: the ConfigMap gains `llm_trace_logger.py` and the shared
`redactor.py` module, mounted at `/app/llm_trace_logger.py` and
`/app/redactor.py` beside `config.yaml`, registers
`llm_trace_logger.proxy_handler_instance` under `litellm_settings.callbacks`, and sets
`LITELLM_TRACE_LOG_PATH` (`litellm.traceLogPath`, default
`"/tmp/litellm_traces.jsonl"`, which must be a normalised file path under `/tmp/`,
with no `.` or `..` component, because the gateway runs with
`readOnlyRootFilesystem: true`) plus an optional `SESSION_KV_SALT`
from the credentials Secret. Every model request and response (model alias, custom
LLM provider, messages, tool definitions, assistant responses, reasoning content,
token usage, and latency) is redacted through `AuditRedactor` (credentials, Secret
data blocks, sensitive keys, emails, and IP literals, plus operator rules when
`litellm.redaction.enabled` is also set) before being appended as one JSONL line to
the path. IP literals are pseudonymised by default; with `litellm.redaction.enabled`
on and `litellm.redaction.ip.action` set, they follow `litellm.redaction.ip` instead: `"off"` writes them verbatim,
`mask` masks them, and addresses in `allowCidrs` pass through. The trace file
rotates at `5 MiB` across `3` backups (`.1`–`.3`) under an `flock` on `<path>.lock`;
a record over `1 MiB` keeps its metadata and drops `messages`, `tools` and
`response` behind a `truncated` marker, every caller-chosen string is clipped, and a
line that would still carry a file past its cap is refused with the once-per-path
warning, so the trail on the pod's `/tmp` `emptyDir` holds at most `20 MiB`. Each record is serialised, redacted and written on one
writer thread, off the proxy's event loop and in order.
Pass-through only: the logger never mutates live request or response payloads, and
I/O failures log a once-per-path warning to stderr so inference never fails. Off by
default, and the rendered default ConfigMap and rollout checksum are unchanged while
it is off.

#### Vertex AI (`litellm.modelProvider=vertex_ai`)

Vertex AI has no API key by default. The gateway calls
`projects/<litellm.vertex.projectId>/locations/<litellm.vertex.location>`
as a Google Service Account reached through Workload Identity by default (or a
service-account key Secret when `litellm.vertex.credentialsSecretRef` is set).
`projectId`
defaults to `platformAgent.harness.projectId`; `location` defaults to `global`
rather than the harness location, since a model is only callable from a
location that serves it. Set a region for a data-residency requirement or a
Model Garden partner model: [Concepts → Inference gateway](https://kubeagents.dev/concepts/inference-gateway/#vertex-ai-and-model-garden). That GSA, its
`roles/aiplatform.user` grant, and its binding to the gateway's KSA are not
chart resources — see
[Security & IAM](https://kubeagents.dev/reference/security-and-iam/).

The chart does create the gateway KSA whenever `modelProvider=vertex_ai`, since no
operator reconciles this one. Pass the Workload Identity annotation so it
resolves to that GSA:

```bash
--set litellm.modelProvider=vertex_ai \
--set litellm.modelDefaultName=<publisher-model-id> \
--set litellm.vertex.serviceAccountAnnotations."iam\.gke\.io/gcp-service-account"=<LITELLM_GSA>@<PROJECT>.iam.gserviceaccount.com
```

`terraform/examples/full-install` wires all of this up when
`model_provider = "vertex_ai"` — the second `kube-agents-iam` module
instantiation creates the identity and roles, and the chart values above carry
the annotated KSA.

`litellm.vertex.sessionAffinity` (off by default) sends each Gemini
conversation a Vertex `session_id` so a new conversation's first turn can read
a prompt another conversation warmed:
[Concepts → Inference gateway](https://kubeagents.dev/concepts/inference-gateway/#prompt-caching).

To override the Vertex AI endpoint host through `litellm.envFromSecret`
([below](#a-credentials-secret-for-the-gateway-litellmenvfromsecret)) with
`VERTEXAI_API_BASE` or render a custom-universe Vertex `api_base` in
`config.yaml` via `platformAgent.harness.universeDomain`, pair them with
`litellm.vertex.projectId` (or `litellm.vertex.projectSecretRef`) and
`litellm.vertex.location`:

```bash
kubectl create secret generic vertex-endpoint -n kubeagents-system \
  --from-literal=VERTEXAI_API_BASE=https://vertex-gateway.example.com

helm upgrade --install kube-agents ./charts/kube-agents -n kubeagents-system \
  --set platformAgent.harness.clusterName=my-cluster \
  --set platformAgent.harness.location=us-central1 \
  --set platformAgent.harness.projectId=my-gcp-project \
  --set litellm.modelProvider=vertex_ai \
  --set litellm.modelDefaultName=gemini-3.8-flash \
  --set litellm.vertex.projectId=my-serving-project \
  --set litellm.vertex.location=us-east4 \
  --set litellm.envFromSecret=vertex-endpoint
```

When `api_base` is empty in `config.yaml`, LiteLLM reads `VERTEXAI_API_BASE`
from the environment and appends
`/v1/projects/<VERTEXAI_PROJECT>/locations/<VERTEXAI_LOCATION>/...` to a
host-only base, so the chart's project and location still apply. Setting a
non-default `platformAgent.harness.universeDomain` renders `api_base`
(`https://aiplatform.<universeDomain>` for `global` or
`https://<location>-aiplatform.<universeDomain>` for a regional location) in
`config.yaml`, which wins over `VERTEXAI_API_BASE`. Container `env` entries
(`VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`, and `GOOGLE_CLOUD_UNIVERSE_DOMAIN`
when `platformAgent.harness.universeDomain` is non-default) always override
matching keys in `litellm.envFromSecret`. Full precedence and examples:
[Concepts → Inference gateway](https://kubeagents.dev/concepts/inference-gateway/#vertex-ai-and-model-garden).

#### OpenAI-compatible endpoints (`litellm.modelProvider=openai_compatible`)

`openai_compatible` routes `model-default` to any server that speaks the OpenAI
chat-completions API (vLLM, TGI, an internal gateway), self-hosted or private.
All model traffic still goes through the gateway, so the agent and Hindsight
are unchanged. Nothing has a default: `litellm.modelDefaultName` (the model name
the server serves) and `litellm.openaiCompatible.apiBase` (its base URL,
including `/v1`) are required, and the render fails without them. Set
`litellm.maxTokens` for a server with a small context window.

- **Key.** Optional. Put it in the credentials Secret as
  `OPENAI_COMPATIBLE_API_KEY`; the gateway sends it as the bearer token. The
  provider renders through LiteLLM's `hosted_vllm` handler, which reads only
  that key (as `HOSTED_VLLM_API_KEY`), rather than `openai/`, which falls back
  to `OPENAI_API_KEY` when the key is unset. For this provider the gateway
  reads none of `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`, so
  no SaaS key can reach this server. It also uses the model cost map bundled
  in its image (`LITELLM_LOCAL_MODEL_COST_MAP`) instead of fetching it from
  GitHub at startup.
- **Private CA.** `litellm.openaiCompatible.caBundleSecretRef` (`name`, and `key`,
  default `ca.crt`) names a Secret in the release namespace holding the PEM
  bundle that signs the server's certificate. It is mounted read-only at
  `/etc/litellm/openai-compatible-ca/` and set as `ssl_verify` on this
  provider's model entries only, so it replaces the public roots for this
  endpoint and no other.
- **Egress.** The gateway's `litellm-policy` gets one rule derived from
  `apiBase`:
  - An in-cluster Service (`<svc>`, `<svc>.<ns>.svc`, or
    `<svc>.<ns>.svc.cluster.local`; a bare `<svc>` is the release namespace,
    and a two-label host such as `openrouter.ai` is a hostname, not
    `<svc>.<ns>`; write an in-cluster Service as `<svc>.<ns>.svc`) opens that
    namespace on `litellm.openaiCompatible.targetPort`, the server pod's port,
    which is then required. The policy matches after the Service
    translates the address, so the Service port in the URL opens nothing. A
    server in another namespace must also admit the gateway in its own policy.
  - Anything else with `litellm.openaiCompatible.egressCIDRs` set opens those
    CIDRs on the URL's port (443 or 80 by scheme when the URL names none). Each
    entry must be no broader than /12 (IPv4) or /48 (IPv6) and must not overlap
    link-local space or the metadata server's addresses.
  - A public endpoint on port 443 needs no rule: the policy's existing 443 rule
    reaches public addresses. A hostname that resolves to a private address
    needs `egressCIDRs`, since that rule excepts private ranges.
  - Any other endpoint (a private or IPv6 address, or a hostname on another
    port) fails the render until `egressCIDRs` is set, because a
    NetworkPolicy cannot name a DNS name.

  The chart renders the rule in the static `litellm-policy` and, for the
  operator's copy, stamps it on the `PlatformAgent` as the
  `kubeagents.x-k8s.io/litellm-upstream-egress` annotation (below).

```bash
--set litellm.modelProvider=openai_compatible \
--set litellm.modelDefaultName=<served-model-name> \
--set litellm.openaiCompatible.apiBase=http://vllm.models.svc.cluster.local:8000/v1 \
--set litellm.openaiCompatible.targetPort=8000
```

#### A credentials Secret for the gateway (`litellm.envFromSecret`)

`litellm.envFromSecret` names a Secret in the release namespace that the chart
mounts whole into the gateway container as environment variables (`envFrom`,
optional, so the pod starts without it). You create it; the chart only names
it, and a Helm upgrade never touches it. It carries whatever the LiteLLM
provider reads from the environment — credentials for providers without a key
in the credentials Secret, or custom environment variables for `vertex_ai`:

- **SAP AI Core (`litellm.modelProvider=sap`).** LiteLLM's `sap/` driver
  exchanges the service key's client credentials at your tenant's token URL
  and renews the token itself. Put the service key JSON under
  `AICORE_SERVICE_KEY` and the resource group under `AICORE_RESOURCE_GROUP`;
  the default model is `anthropic--claude-4.5-sonnet`, SAP's
  `<publisher>--<model>` name. A Claude model behind SAP has its sampling keys
  dropped like any other Claude model; prompt caching stays off.
- **Any other LiteLLM provider** (`azure`, `bedrock`, `databricks`, ...): set
  `litellm.modelProvider` to the slug, `litellm.modelDefaultName` to the model
  (required; the chart has no default for it), and the driver's variables in
  the Secret. For `openrouter` that is `OPENROUTER_API_KEY`, with the model
  in OpenRouter's `<vendor>/<model>` form
  ([what the chart derives for it](https://kubeagents.dev/concepts/inference-gateway/#other-litellm-providers)).
- **An OpenAI-compatible gateway behind OAuth2 client credentials.** With
  `openai_compatible` and `OPENAI_COMPATIBLE_OAUTH_TOKEN_URL`,
  `OPENAI_COMPATIBLE_OAUTH_CLIENT_ID` and `OPENAI_COMPATIBLE_OAUTH_CLIENT_SECRET`
  in the Secret, the chart ships a pre-call hook that fetches the bearer token,
  caches it and renews it before expiry
  ([details](https://kubeagents.dev/concepts/inference-gateway/#oauth2-client-credentials)).
- **Vertex AI custom environment variables (`litellm.modelProvider=vertex_ai`).**
  Set `VERTEXAI_API_BASE` (a host that resolves to a public address) or other custom
  variables in the Secret (`envFrom`, which does not render `api_base` in
  `config.yaml`, so a non-default `platformAgent.harness.universeDomain`
  rendering `api_base` wins over `VERTEXAI_API_BASE`); pair with
  `litellm.vertex.projectId` (or `projectSecretRef`) and
  `litellm.vertex.location`
  ([above](#vertex-ai-litellmmodelprovidervertex_ai)).

A variable the chart sets directly in container `env` — keys from the
credentials Secret (`GEMINI_API_KEY`, `HOSTED_VLLM_API_KEY`, ...), plus
`VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`, and `GOOGLE_CLOUD_UNIVERSE_DOMAIN`
(when `platformAgent.harness.universeDomain` is non-default) on `vertex_ai` —
wins over the same name in this Secret. Rotating the Secret does not roll the
pods: `kubectl rollout restart deployment/litellm`.

```bash
kubectl create secret generic sap-aicore -n kubeagents-system \
  --from-file=AICORE_SERVICE_KEY=./aicore-service-key.json \
  --from-literal=AICORE_RESOURCE_GROUP=default
helm upgrade --install kube-agents ./charts/kube-agents -n kubeagents-system \
  --set litellm.modelProvider=sap --set litellm.envFromSecret=sap-aicore
```

#### Upgrade notes: proposal counters become readings

The operator now exports the proposal fields of `kubeagents_platformagent_usage` as readings of the forge: `remediationsMergedTotal`, `remediationsClosedUnmergedTotal`, `proposalsAuthored`, `remediationsOpen`, `proposalHumanTouches` and `proposalsMergedUntouched`. The first reading after the upgrade replaces a count of what the old process saw with the forge's all-time count. The health rules take a fourteen-day window over these readings, so they read that step as fourteen days of outcomes. For two weeks after the upgrade, `proposals_rejected_ratio_14d` and `proposals_merge_rate_14d` are distorted, and the merge rate can read above one. The same step occurs for two weeks after a repository with proposal history enters the managed list.

A reading can also fall: a repository leaves the managed list, or a proposal is deleted. When `proposalsAuthored` falls inside the window, the rules drop both proposal ratios, and `KubeAgentsProposalsRejected` and `KubeAgentsProposalsUnmerged` cannot fire for the fourteen days the fall stays in the window. A proposal that a person closes and reopens does not cause this. The thresholds keep their names and values; `proposalsProposedMin14d` now counts proposals authored in the window.

`status.usage.remediationsAppliedTotal`, which nothing ever wrote, leaves the CRD schema and the operator's export in this release. `remediationsMergedTotal` and `remediationsClosedUnmergedTotal` keep their names but are absent, not 0, until the first reading lands and whenever two polls in a row read none, so a dashboard that read them as counters sees a gap rather than a zero.

#### Upgrade notes: inference-gateway Service rename

The agent-facing K8s Service was renamed from `litellm` to `inference-gateway` (and `litellm-gateway` to `inference-gateway-upstream` for the upstream gateway). The operator now renders `base_url: http://inference-gateway.<namespace>.svc.cluster.local/v1` into the managed agent config on every reconcile; the managed scope is overlaid on load, so agents cannot retain the old name via a local override.

**Default installs (`litellm.enabled=true`):** Helm deletes the old `litellm` Service and creates `inference-gateway` in the same upgrade. The operator re-renders the agent ConfigMap once the new pod rolls out. There is a brief window between Helm's delete of `litellm` and the completion of the operator reconcile and agent rolling-restart during which agent pods still resolve `litellm` (now gone) and model calls fail. To eliminate this window, annotate the live `litellm` Service before upgrading so Helm retains it alongside the new `inference-gateway`:

```bash
kubectl annotate svc litellm helm.sh/resource-policy=keep -n <namespace>
helm upgrade ...
```

Old agent pods continue routing through `Service/litellm` until the operator updates the ConfigMap and the rolling restart completes. Once all pods have migrated to `inference-gateway`, remove the retained Service:

```bash
kubectl delete svc litellm -n <namespace>
```

**Custom-gateway installs (`litellm.enabled=false`):** If you exposed your own gateway as a Service named `litellm` in the release namespace (the documented path before this release), expose a parallel `inference-gateway` Service (for example, an `ExternalName` pointing at your existing Service) before upgrading. Once the upgrade completes and the operator has reconciled — agent pods are resolving `inference-gateway` — remove the old `litellm` Service. Renaming `litellm` before the upgrade cuts off the active name that running agent pods depend on. When Hindsight is enabled alongside `litellm.enabled=false`, `hindsight-api`'s `NetworkPolicy` renders as `Ingress`-only (omitting the `Egress` rules that pin `app: litellm` / `app: standalone-replay` pods in the release namespace) while still confining `hindsight-api` ingress on port 8888 and rendering `hindsight-postgresql`. To confine its egress to your gateway instead, name the gateway in `hindsight.api.networkPolicy.additionalEgress` ([Hindsight memory store](#hindsight-memory-store)); to replace the policy with one of your own, set `hindsight.api.networkPolicy.enabled=false`, which leaves `hindsight-postgresql` in place.

#### Upgrade notes: static to dynamic NetworkPolicy

**Upgrading from a chart version that shipped the static `litellm-policy`:** on the first `helm upgrade` after dynamic management takes effect, Helm prunes the static `litellm-policy` (unless the live object already carries `helm.sh/resource-policy: keep`, in which case Helm retains it and the operator adopts it). The operator recreates it once the new operator pod rolls out, acquires leader election, and reconciles. During this operator rollout window LiteLLM is selected by no NetworkPolicy and its egress is unrestricted (fail-open). Measured on a GKE Autopilot cluster with the operator Deployment created from scratch in the same upgrade, the gap between Helm's delete and the operator's recreate was 19 seconds. To eliminate this window on an existing cluster, annotate the live policy before upgrading: `kubectl annotate netpol litellm-policy helm.sh/resource-policy=keep -n <namespace>`. Helm will retain the policy across the upgrade, and the operator will seamlessly adopt it via Server-Side Apply. The annotation outlives the transition: a policy that carries it also survives `helm uninstall`, and a reinstall under a different release name then fails on its ownership metadata, so delete the policy or drop the annotation before that. Alternatively, pre-roll the new operator image (e.g. updating the `<release>-controller-manager` deployment image) to narrow the window to controller watch latency (~1s), or set `litellm.networkPolicy=false` and manage `litellm-policy` out-of-band during the transition. To opt out of operator management permanently, set the annotation `kubeagents.x-k8s.io/enable-litellm-network-policy: "false"` on the `PlatformAgent` (and manage `litellm-policy` out-of-band to prevent fail-open egress).

**The same window opens on a fresh default install.** Helm renders no `litellm-policy` there, so the LiteLLM Deployment starts serving, with the provider API key in its environment, before the operator pod has rolled out, won leader election, and reconciled. How long depends on which image pulls first: measured on a GKE Autopilot cluster, the policy existed 10 seconds before the first LiteLLM container started on a cold cluster, and 23 seconds after it on a reinstall whose nodes already held the LiteLLM image. Nothing exists yet for `kubectl annotate` to keep. If that window matters for the install, apply a NetworkPolicy of your own that selects `app: litellm` before the release, under a name other than `litellm-policy` so the operator does not have to adopt it, and delete it once `litellm-policy` exists. (Flipping `operator.enabled` or `platformAgent.enabled` from `false` to `true` on a live release is the upgrade case above: the static policy is live, so annotate it first.)

#### Handing `litellm-policy` back to Helm

Once the operator has created or adopted `litellm-policy`, a `helm upgrade` back to the static copy — `operator.enabled=false` or `platformAgent.enabled=false` — fails. The object is in the cluster, absent from the current release manifest, and labelled `app.kubernetes.io/managed-by: platformagent-controller`, so Helm refuses to import it (`NetworkPolicy "litellm-policy" … exists and cannot be imported into the current release: invalid ownership metadata`) and the release stays at its previous revision. Hand it over first, with the operator stopped so its watch does not re-stamp the label between the relabel and the upgrade:

```bash
kubectl scale deployment <release>-controller-manager -n <namespace> --replicas=0
kubectl label netpol litellm-policy -n <namespace> app.kubernetes.io/managed-by=Helm --overwrite
kubectl annotate netpol litellm-policy -n <namespace> \
  meta.helm.sh/release-name=<release> meta.helm.sh/release-namespace=<namespace> --overwrite
helm upgrade <release> … --set operator.enabled=false
```

Helm adopts the object and rewrites its spec to the static copy in the same upgrade, so LiteLLM is never unselected. If the upgrade keeps the operator (`platformAgent.enabled=false` alone), scale it back up afterwards: the CR that upgrade deletes carries a finalizer only the operator clears, and with no `PlatformAgent` the operator leaves the policy alone. That route also deletes the CR while the operator's validating webhook has no backend, which `operator.webhooks.failurePolicy=Fail` rejects; under that policy take the `operator.enabled=false` route, or set the policy to `Ignore` for the upgrade. Go back with `helm upgrade` and the earlier values rather than `helm rollback`: rollback skips Helm's adoption step, so the relabel does nothing for it.

### Hindsight memory store

`hindsight.*` renders the agents' long-term memory store — the Hindsight API
Deployment, the Postgres/pgvector StatefulSet behind it, NetworkPolicies
isolating the API pod (`hindsight-api`) and standing in for the database's
deliberate lack of a password (`hindsight-postgresql`),
and a `PodMonitoring` (`hindsight.podMonitoring`, `null` by default so it renders when the cluster serves `monitoring.googleapis.com/v1/PodMonitoring`). `hindsight.enabled` is a tri-state: `null` (the default)
follows `platformAgent.harness.memory.provider`, so selecting a
Hindsight-backed provider (`kube_agents_memory`, `hindsight`) brings the store
with it and everything else renders nothing; `true`/`false` override. The
image pins mirror `images.json`; `hindsight.postgresql.storage` sizes the
volumeClaimTemplate (immutable once the StatefulSet exists), and the PVC —
which **is** the memory — survives uninstall.

`hindsight.networkPolicy` is the umbrella over both policies: `false` renders
neither. Each policy also has its own switch, `hindsight.api.networkPolicy.enabled`
and `hindsight.postgresql.networkPolicy.enabled`, so an install can drop
`hindsight-api`'s policy and keep `hindsight-postgresql`'s, the only guard on a
database that takes no password. Leave the Postgres switch on; the install
notes warn when the store renders without it.

`hindsight.api.networkPolicy.additionalEgress` appends egress rules to
`hindsight-api`'s policy in the shape of the `PlatformAgent` CR's
`spec.networkPolicy.additionalEgress` (`to[].cidr` with an optional `except`,
`ports[].protocol` and `port`), bounded as the CRD bounds them: 32 rules, 16
peers and 16 ports each, a `/12` (IPv4) or `/48` (IPv6) prefix floor, and an
`except` that must lie inside its peer or the API server rejects the policy.
The render also refuses what `litellm.openaiCompatible.egressCIDRs` refuses: a
malformed address, an IPv4-mapped IPv6 block, and a peer in a
link-local range (`169.254.0.0/16`, `fe80::/10`) or inside `fd20:ce::/48`; the
first and last of those ranges hold the metadata server's addresses. A bare
address renders as a `/32` or `/128`. Peers are CIDR blocks, so a gateway in
another namespace is named by its Pod range. A non-empty list also turns the egress
half on under `litellm.enabled=false`, after the DNS, Postgres and in-cluster
gateway rules:

```yaml
hindsight:
  api:
    networkPolicy:
      additionalEgress:
        - to: [{ cidr: "10.200.0.0/16" }]
          ports: [{ protocol: TCP, port: 443 }]
```

`hindsight.api.rollingUpdate.maxUnavailable` defaults to `0` to keep the
existing Pod serving while the replacement pulls its image and loads models (up
to the 5-minute `startupProbe` budget). Set it to `1` on installs with strict
namespace `ResourceQuota` that lack room for a surge Pod, accepting that memory
recall will be offline during the rollout. `values.yaml` states the trade-off in
full.

### GitHub token minter

`githubMinter.*` renders the minty Deployment, Service, NetworkPolicy,
Workload Identity KSA, and rule ConfigMap, plus the `github-app-credentials`
Secret when `githubMinter.appId` is set (leave it empty to manage that Secret
yourself). `enabled` defaults to `false`; `org` and `repo` are required when
it is on, and `org` must be a GitHub **organization**: Minty resolves App
installations at `/orgs/{org}/installation`, which does not exist for a
personal account. `kms.keyring`, `kms.key` and `kms.keyVersion` address the
Cloud KMS key version holding the App's private key. This is the Kubernetes
half only: the minter GSA, its Workload Identity binding, and the import-only
KMS signing key come from `terraform/modules/github-minter`, and the App
private key must be imported into that key (see the module README) before the
Deployment passes its readiness probe. The chart never imports it;
`install.sh --github-pem-path` does, or you import it yourself Ahead-Of-Time —
see the [Token minter guide](https://kubeagents.dev/deploy/token-minter/).

The image is `github-token-minter`, which this project builds: minty compiled
from upstream's source with newer Go modules than upstream's own image. It
renders like the other first-party images: `githubMinter.image.tag` empty
takes the operator image's tag, else the agent image's tag, else the chart's
`appVersion`, and
`global.imageRegistry` moves it to a mirror.

When the GitHub forge in `platformAgent.integration.forges` is at a GitHub
Enterprise Server host, the minter mints there, from the forge declaration
alone: no `githubMinter.*` value repeats the host or the CA. What the chart
sets, and the restart a new or rotated CA Secret needs, are in
[GitHub Enterprise Server](https://kubeagents.dev/deploy/token-minter/#github-enterprise-server)
in the token minter guide.

### Web console

`webConsole.*` renders the web console's Deployment, a ClusterIP Service and a
deny-all ingress NetworkPolicy. `enabled` defaults to `false`;
`install.sh --enable-web-console` turns it on, and the render fails if it is set
without `platformAgent.enabled`. The Service type is not configurable,
because the console holds the agent's API key and has no login of its own:
by default `kubectl port-forward` is the only way in. `webConsole.gateway` is
the one other way: it opens the console to an ingress gateway the install runs.
The block takes `hosts` (the names the console answers through the ingress
gateway, four at most), `ingressFrom` (the namespaces the ingress gateway's
pods run in, four at most) and `gatewayAuthenticates: true`, all required, an
optional `identityToken`, and an optional `signOutUrl` (a path or `https://`
URL with no `$`, which the page's "Sign out" link opens, carried as
`GATEWAY_SIGN_OUT_URL`). With the block the NetworkPolicy admits pods in the named
namespaces that carry the label `kubeagents.x-k8s.io/console-ingress: "true"`
on port 8080, the Deployment carries the hosts as `GATEWAY_HOSTS` and the
`identityToken` block as `GATEWAY_IDENTITY_TOKEN`, its strategy is `Recreate`,
and its readiness probe reads `/healthz/gateway`. The render refuses a loopback
name or an IP address in `hosts` and the release's own namespace in
`ingressFrom`. Unset, the render is the port-forward-only one. The ingress
gateway must sign every person in; the Web console page linked below opens its
section on the setting with what the ingress gateway owes. When
`litellm.enabled`, the chart
also renders a headless Service, `<release>-web-console-litellm-peers`, that
selects the LiteLLM pods so the console can read each replica's token and spend
counters. `webConsole.agentIdentity.gcpServiceAccount` and `.roles` record the
agent's Google Cloud identity for the console's About panel; the Terraform
composition fills them from the IAM module, and the console never reads IAM
itself. The console runs as its own ServiceAccount, `<platformAgent.name>-web-console`,
which also carries its bus identity. With `webConsole.environment.enabled` (the default) the chart also
binds it to a ClusterRole that lists nodes,
namespaces, pods and workloads, and a namespaced Role that lists ReplicaSets,
gets/lists `AgentProfile` resources (for `@`-mention autocomplete and the Agents drawer), and
gets/patches the `PlatformAgent` resource (for the repository list and topology, preferred
model annotations, applied PR annotations, and the `status.usage` block behind
the banner's totals and the feedback attachment). With it set to `false` the
console is given the repository list in one environment variable instead, and
the render fails for a list over 131,000 bytes of JSON. `webConsole.resources` is
sized to run under its requests, which is what GKE Autopilot without Pod
bursting clamps the limits to; the console reads the memory limit the cluster
admitted through the Downward API and sets its Go soft memory limit to nine
tenths of it. For a busier console raise `webConsole.resources.requests.memory`
under that clamp, where the request is the ceiling, and `limits.memory` where
bursting is on and the limit is. `values.yaml`
describes each toggle. The
[Web console page](https://kubeagents.dev/deploy/web-console/)
is canonical for what it does and how it is reached.

### Telemetry

`telemetry.otlpEndpoint` (default `""`) is the OTLP/HTTP collector base URL.
Empty means "do not decide here": on default installs (`platformAgent.enabled=true` and
`operator.enabled=true`), the operator dynamically discovers an in-cluster collector at
reconcile time for the agent's NetworkPolicy, while LiteLLM's exporter and NetworkPolicy
default to the GKE Managed OpenTelemetry collector (`gke-managed-otel`). When either is
false, the LiteLLM exporter and static NetworkPolicy keep the GKE Managed OpenTelemetry collector.
Setting it moves the agent and the policy's egress namespace together, and pins
the agent so a release can't be internally split. It also moves the LiteLLM exporter,
but that variable only exists when `litellm.otel=true` — off by default, and not
turned on by naming a collector.

The egress namespace is read off the endpoint host when it names an in-cluster
Service. An external endpoint or bare hostname has no namespace to read, and
both renders then do the same thing: with `litellm.otel=true` they emit no OTLP
egress rule (unless `telemetry.collectorNamespace` names one), so the exporter
leaves over the policy's port-443 rule, which excepts private ranges. The
endpoint therefore has to be a public host on port 443; an external endpoint on
any other port fails the render, because the exporter would be blocked (unless
nothing selects LiteLLM: `litellm.networkPolicy=false`, or on the default
install the CR's `networkPolicy.enabled=false` or the opt-out annotation), and
a 443 endpoint whose DNS name resolves to private address space (an internal
load balancer behind a hostname, say) is blocked without a render error; given
as a private IP literal it fails the render instead. With the callback off
the static copy keeps `gke-managed-otel` and the operator emits no rule.
`telemetry.collectorNamespace` is for an in-cluster collector whose host does
not name its namespace: it tells both renders the collector is in-cluster
whatever the host looks like, and they open 4317/4318 to that namespace instead
of applying the port-443 check. The site's telemetry page is canonical for this
rule as well as for the full precedence
ladder and discovery rules: [Deploy → Telemetry](https://kubeagents.dev/deploy/telemetry/#pointing-at-your-own-collector).

`platformAgent.podMonitoring` renders a `PodMonitoring` for each of the agent's
pods that serves metrics: the gateway pod, so GKE Managed Prometheus scrapes the
event watcher's `k8s_event_watcher_*` metrics from the `agent-api-auth` sidecar's port 9095 on every replica, and, under a second `PodMonitoring` that selects the leader label alone, the chat plugin's `kubeagents_chat_*` series (`kubeagents_chat_messages_inbound_total` among them) from the `platform-agent` container's port 9097 on the one pod that runs Hermes, and the credential-proxy pod (plus its exec tier on port 8766 while `platformAgent.deployment.credentialProxy.exec.replicas` is above 0), so it scrapes the broker's `kubeagents_*`
tool-invocation, request and version-control metrics from its port 8766 (which also serves bearer-authenticated `/control/*` handoff endpoints under `sizingProfile: auto` in-cluster), and the A2A
gateway pod, so it scrapes the gateway's inbound-message,
task terminal and Google Chat pull counters from its metrics-only port 9096, the profile dispatcher's task counter from its port 9098 (`<name>-a2a-dispatcher-monitoring`), and the kube-proxy pod on port 8444, and `<name>-curator-monitoring`, so it scrapes the OKF memory curator (`<name>-curator`) `kubeagents_curator_*` series from port 8080 when operator env `A2A_CURATOR=true` renders the curator pod (matching no pod while `A2A_CURATOR` is off), and `<name>-a2a-nats-monitoring` on port 7777 when the A2A NATS exporter renders.
The operator's policies on those pods admit the
collector's namespace, `gke-gmp-system`, and the operator's own pods on those ports
either way; the value only decides
whether a scrape is configured, and the operator's own read of the counters and
cluster gauges into `status.usage` does not depend on it.

Non-GMP clusters scrape the gateway, credential-proxy (including exec tier when `credentialProxy.exec.replicas > 0`), A2A gateway, profile dispatcher, and kube-proxy pods (ports 9095, 9097, 8766, 9096, 9098, and 8444) through the corresponding alternative knobs (`<name>-a2a-nats-monitoring` on port 7777 and `<name>-curator-monitoring` on port 8080 are `PodMonitoring`-only):

- `platformAgent.serviceMonitor` renders Prometheus Operator `ServiceMonitor` objects and headless metrics `Service`s for the gateway, credential-proxy, A2A gateway, profile dispatcher, and kube-proxy pods (selects `monitoring.coreos.com/v1/ServiceMonitor`).
- `platformAgent.vmPodScrape` renders VictoriaMetrics Operator `VMPodScrape` objects for the gateway, credential-proxy, A2A gateway, profile dispatcher, and kube-proxy pods (selects `operator.victoriametrics.com/v1beta1/VMPodScrape`).

Each monitoring knob (`podMonitoring`, `serviceMonitor`, `vmPodScrape`) is an independent tri-state:
`null`, the default, renders them when the cluster serves the corresponding API and
nothing elsewhere, so an install off GKE, or on a cluster without Prometheus Operator or
VictoriaMetrics Operator, upgrades without setting anything; `true` renders them
regardless and fails at apply time where the CRD is absent; `false` never renders them.
`helm template` alone has no cluster to ask: pass `--api-versions monitoring.googleapis.com/v1/PodMonitoring`,
`--api-versions monitoring.coreos.com/v1/ServiceMonitor`, or `--api-versions operator.victoriametrics.com/v1beta1/VMPodScrape`
to see the default render.

On clusters enforcing NetworkPolicy, scrapes are dropped unless admitted: set `platformAgent.monitoringScraperNamespace: <namespace>` to render admitting NetworkPolicies for ports 9095, 9097, 8766, 9096, and 9098, or create an admitting NetworkPolicy manually. The gateway admitting policy includes rules for the agent API door (8643 from the web console and `platformAgent.networkPolicy.agentAPIClients`), the GMP collector in `gke-gmp-system` (9095/9097), and operator poller metrics (9095/9097 assuming `operator.enabled: true` in the chart release namespace) alongside the scraper namespace, isolating inbound traffic on the gateway pod to this explicit peer set when operator-managed NetworkPolicies are disabled. Credential proxy (8766), A2A gateway (9096) and profile dispatcher (9098) guardrails are applied unconditionally and still require an admitting NetworkPolicy. For Prometheus Operator release selectors (e.g. `kube-prometheus-stack` matching `release: <stack-release-name>`), supply labels via `platformAgent.serviceMonitorLabels`, or configure Prometheus with `serviceMonitorSelectorNilUsesHelmValues: false`.

When deploying via GitOps tools like ArgoCD, `helm template` passes the destination cluster's discovered API versions by default when connected to the target cluster. If default detection does not pick up your CRDs or if running disconnected templates, explicitly set `platformAgent.serviceMonitor: true` or `platformAgent.vmPodScrape: true` in your Helm values.

`operator.metrics` is the operator's own listener: the manager serves controller-runtime's
series and every `PlatformAgent`'s `status.usage`, `status.phase` and `status.inference` as gauges
(`kubeagents_platformagent_usage`, `kubeagents_platformagent_usage_time_seconds`,
`kubeagents_platformagent_phase`, `kubeagents_platformagent_model`; [Observability](https://kubeagents.dev/concepts/observability/#prometheus-metrics))
on port `8080` (container port `metrics`), plain HTTP on the pod network.
`operator.metrics.podMonitoring` renders `<release>-operator-monitoring` over the operator's
pods, the same `null` tri-state as `platformAgent.podMonitoring`, `litellm.podMonitoring`
(`litellm-monitoring`), and `hindsight.podMonitoring` (`hindsight-monitoring`). `operator.metrics.enabled: false`
binds no listener and renders neither the port, the `PodMonitoring` nor the policy.
`<release>-operator-netpol` bounds the plain listener as the broker's and gateway's
policies bound theirs: ingress to the metrics port from `gke-gmp-system`, and from
`platformAgent.monitoringScraperNamespace` when set, and nothing else; the health port, and
the webhook port when the webhooks render, stay open. A `helm upgrade --reuse-values` from
a release that predates `operator.metrics` renders with the listener off until the value is set.

### Health-cohort rules (`platformAgent.healthRules`)

`platformAgent.healthRules.enabled: true` renders `<name>-health-rules`, a Managed Prometheus
`Rules` object in the release namespace with the install's At-Risk and Friction alerts over the
operator's gauges (plus one over the A2A gateway's Slack connection gauge, one over the profile
dispatcher's task counter and one over the scrape jobs' `up`), and the recording rules for their ratios; the alerts are listed on
[Observability](https://kubeagents.dev/concepts/observability/#health-cohorts-and-alerts).
Off by default, and a plain boolean rather than the tri-state above: on means alerts fire,
into Managed Prometheus's managed Alertmanager, which routes them by the `alertmanager` Secret
in `gmp-public`; configure that first, since a Cloud Monitoring alerting policy does not read a
`Rules` object. `true` fails at apply time where the `Rules` CRD is absent. Every threshold and
sample floor is a value under `platformAgent.healthRules.thresholds`, with its default in
`values.yaml`; set a ratio through a values file or `--set-json` (`helm --set` keeps a decimal as a
string, which the schema refuses). A `helm upgrade --reuse-values` from a release that predates
the key keeps the rules off; turning them on from such a release needs `--reset-then-reuse-values`, which applies the new
defaults and keeps the release's values, or every threshold set; the schema requires the whole
block and the template says so when it is missing. Three keys are the exception:
`slackDisconnectedFor` (default `5m`), `profileTasksFailedRatio` (`0.2`) and
`profileTasksFailedMinTasks` (`5`) are optional, so a `--reuse-values` upgrade from a release
without them keeps rendering. The rules read the operator's scrape, so
enabling them with `operator.metrics` off, or where the `PodMonitoring` CRD is absent, fails at
render with a message. The two proposal alerts read the forge's proposal readings, and a fall in
`proposalsAuthored` (a repository leaving the managed list, or a deleted proposal) silences them for two weeks; see
[Upgrade notes: proposal counters become readings](#upgrade-notes-proposal-counters-become-readings).

### Turning telemetry off

A cluster with no collector needs nothing done: when discovery completes and
finds none — a plain `gke-cluster` module cluster has no `gke-managed-otel`
namespace — the operator gives the agent no endpoint and sets
`OTEL_SDK_DISABLED=true` itself. `status.telemetry.otlpEndpointSource` reads
`None`, and the operator re-probes every 15 minutes, so installing a collector
later turns export back on without a restart. `None` also silences the
`hermes_otel` plugin (`enabled: false`, `backends: []`), so neither metrics nor
agent trace spans are exported to a missing collector.

The manual switch is still there for the cases the operator will not decide:
discovery switched off with `OTEL_COLLECTOR_DISCOVERY=false`, an endpoint pinned
through `telemetry.otlpEndpoint`, or a collector that exists but that you do not
want this agent exporting to. `platformAgent.deployment.env` is applied after the
operator's own container environment, so it wins either way:

```yaml
platformAgent:
  deployment:
    env:
      - name: OTEL_SDK_DISABLED
        value: "true"
```

To turn off agent trace spans specifically without disabling the OpenTelemetry
SDK metrics, set `HERMES_OTEL_ENABLED="false"`. Both variables are on the agent
container environment allowlist.

Conversely, on a cluster where discovery resolved `None`, setting
`HERMES_OTEL_ENABLED="true"` in `platformAgent.deployment.env` force-enables
trace export via `hermes_otel` using the baked fallback collector endpoint, and
the operator retains the ports 4317/4318 collector egress rule in the gateway
NetworkPolicy.

Setting `OTEL_SDK_DISABLED="false"` on its own re-enables the SDK on a cluster
where discovery found nothing, but does not produce a working exporter: the
operator emitted no endpoint, so the SDK falls back to `http://localhost:4318`,
and unless `HERMES_OTEL_ENABLED="true"` is set, the NetworkPolicy it renders for
a `None` agent carries no collector egress rule. Pair it with
`telemetry.otlpEndpoint` if you want the export to land somewhere.

Use `telemetry.otlpEndpoint` instead when you do have a collector to point at.

### Integrations

- **Google Chat** — `platformAgent.integration.googleChat.enabled=true` plus the
  topic/subscription names (defaults match the `chat-pubsub` Terraform
  module). Requires the Chat Pub/Sub backend to exist
  (`terraform/modules/chat-pubsub`); `projectId`
  defaults to `platformAgent.harness.projectId` when empty, and
  `serviceAccountEmail` optionally names the dedicated Chat service account
  (`kubeagents-chat-gsa@<chat_project_id>.iam.gserviceaccount.com`) impersonated
  by the credential broker when the Chat project differs from the GKE host
  project. Restrict access via `allowedUsers` (empty = everyone).
- **Slack** — `platformAgent.integration.slack.enabled=true`; the bot/app
  tokens are read from the credentials Secret's `SLACK_BOT_TOKEN` /
  `SLACK_APP_TOKEN` keys (the CRD requires both refs when Slack is enabled).
  Custom Secret references can be configured via `botTokenSecretRef` and
  `appTokenSecretRef` (`name` and `key`) if tokens are kept in a separate Secret.
  On an installer-managed install (`upgrade.sh` full mode), custom refs can
  be preserved across upgrades by specifying them via `TF_VAR_extra_helm_values`
  in `install.env` (e.g.
  `TF_VAR_extra_helm_values='{platformAgent={integration={slack={botTokenSecretRef={name="custom-slack-secret"},appTokenSecretRef={name="custom-slack-secret"}}}}}'`).
  Note: installer recovery heuristics and front-door flag validation for split
  Secrets are decoupled and deferred to follow-up work; the installer expects
  the tokens in `install.env` or the shared Secret until that lands.
- **Microsoft Teams** — `platformAgent.integration.teams.enabled=true`; the bot
  credentials are read from the credentials Secret's `TEAMS_APP_ID` and
  `TEAMS_APP_PASSWORD` keys. Custom Secret references can be configured via
  `appIdSecretRef` and `appPasswordSecretRef` (`name` and `key`). Optional
  single-tenant lock-down is set via `tenantId`, and user authorization is
  configured via `allowedUsers` (or `allowAllUsers: true`). Supports Microsoft
  Adaptive Cards v1.5 with markdown fallback. `inbound.enabled: true` (with
  `tenantId`) runs the receiver that accepts the messages Microsoft delivers for
  the bot; expose its Service with your own Ingress, or set
  `inbound.delivery: socket` (a preview) to need none. Custom refs can likewise be
  preserved across `upgrade.sh` upgrades via `TF_VAR_extra_helm_values`.
- **Git forges and repositories** — `platformAgent.integration.forges` lists
  the forges the agent talks to (`name`, `provider`, optional `host`,
  `scheme`, `port`, `namespace`, `credentialsRef`, `caBundleRef` and
  `identity`), and
  `platformAgent.integration.repositories` the repositories on them (`forge`,
  `repository`, optional `namespace`, and `role`: `gitops` for the one the
  agent publishes to, `managed` for others it may change, `context` for
  read-only reference). `provider` is `github`, `gitlab`, `gitea`, `bitbucket` (Bitbucket Cloud) or `bitbucket-datacenter`. If you omit it, it is `github`. A forge at a host other than github.com must name it. `credentialsRef` is
  ignored for `github` and required for `gitlab`, `gitea`, `bitbucket` and `bitbucket-datacenter`: a Secret holding the access
  token under the key `token`, mounted into the credential broker only. A
  `gitlab` forge's `host` is gitlab.com by default or a self-managed instance,
  never a GitHub name, and one `gitlab` forge per host. A `github` forge's
  `host` is github.com by default or a GitHub Enterprise Server instance,
  never a host under a domain where GitHub runs its own services (such as
  `api.github.com` or `<name>.ghe.com`). An install serves one GitHub host:
  a second `github` forge at another host, or one host for two providers,
  fails the render. A self-managed
  instance whose certificate a private CA signed (`gitlab` at a self-managed
  host, `github` at a GitHub Enterprise Server host, or `gitea` over `https`)
  also sets `caBundleRef`
  (`name`, and an optional `key` that defaults to `ca.crt`): a Secret that
  holds the CA, which the broker trusts for that host only. On a GitHub
  Enterprise Server forge, the token minter also gets the CA, and it trusts
  the CA for all of its outbound calls (see the token minter guide). A Secret, so
  changing the CA needs the same rights as changing the token. It is for a
  forge at a self-managed host, GitLab, GitHub Enterprise Server, or `https`
  Gitea, never gitlab.com or github.com. With a `gitlab`, `gitea` or Bitbucket forge
  declared beside GitHub, a bare `owner/name` still works for a GitHub
  repository that the install registered by URL. Name a GitLab, Gitea or Bitbucket repository, or
  a GitHub repository that the install did not register, by its URL. Apply `crds/` before upgrading
  to a release that adds a provider, since `helm upgrade` does not update CRDs. A GitHub forge's
  `host` is a spelling of github.com (`github.com`, `www.github.com`,
  `ssh.github.com`) or a GitHub Enterprise Server hostname, as above, and it
  takes neither `port` nor `scheme: http`. A Gitea forge is self-managed:
  `host` is required, `scheme` may be `http` only for an in-cluster Service
  (`*.svc` or `*.svc.cluster.local`), `port` is set when the forge is not on
  the scheme's default port, and `credentialsRef` names the Secret holding its
  API token under the key `token`. A `bitbucket` forge is at bitbucket.org
  only: it takes no `host` other than that, no `port`, no `scheme` and no
  `caBundleRef`, its `namespace` is a lowercase workspace ID, and one
  `bitbucket` forge per install. A `bitbucket-datacenter` forge needs `host`
  (the instance, served at the root path on port 443, so no `port` and no
  `scheme: http`), may set `caBundleRef`, and its `namespace` is a project key.
  `identity` is for these two providers only: the account the token acts as,
  1 to 255 letters, digits and `. _ @ + { } -`; on `bitbucket` it is the
  account UUID, which a workspace, project or repository access token needs.
  A repository must name a declared forge.
  `platformAgent.integration.github.org` / `.gitRepo` remain as a deprecated
  alias for one GitHub forge and its gitops repository — set the lists or the
  alias, not both. For a github.com GitOps repository, the alias is still what
  `install.sh` and the `full-install` Terraform composition write. For a
  GitLab, Bitbucket or GitHub Enterprise Server GitOps repository, they write the
  `forges` and `repositories` lists. One GitHub forge with no
  `credentialsRef`, no `caBundleRef`, no host other than a spelling of
  github.com, and at most one repository, the gitops one, with no
  namespace of its own, renders as `github`, whichever key set it, because
  `helm upgrade` does not update CRDs — provided the forge declares a
  namespace or the repository, and the repository is one the operator would
  accept for GitHub (`name`, `owner/name`, or an `http(s)://`, `ssh://` or `git://` URL, a schemeless host or an scp remote on `github.com`, `www.github.com` or `ssh.github.com`, with no port, naming `owner/name`). Anything else renders as the lists, and on a live
  install the render fails unless the installed CRD has them — apply
  `charts/kube-agents/crds/` first. Enabling `githubMinter` when forges are
  declared and none is GitHub fails the render, since minty issues GitHub App
  tokens only.
  GitOps repositories can also be registered in the ConfigMap by cluster administrators.
  `platformAgent.integration.repositories[].baseBranch`, on a gitops or
  managed repository, names the branch every pull request onto it must
  target, enforced by the credential broker; unset means the repository's
  own default branch. A context repository may not set it. The alias has no
  place for it, so a repository that sets one renders as the lists, and on a
  live install the render fails unless the installed CRD has the field. A
  repository registered only in the ConfigMap is not pinned. The
  [PlatformAgent CRD reference](https://kubeagents.dev/operator/platformagent-crd/)
  describes what the broker does with it.
- **External MCP servers** — `platformAgent.integration.mcpServers` lists the
  external MCP servers that are on (`name`, `site`, and `credentialsRef` with
  `name` and `key`). The operator mounts the one Secret key into the credential
  broker only. In this tree, no code outside the operator, the chart, the tests
  and the docs names the variable `EXTERNAL_MCP_SERVERS_CONFIG` or the list key
  `external-mcp-servers.json`, and no code that a request reaches reads the mount folder
  `/var/run/kube-agents/external-mcp-credentials`, so an item has no effect for an agent. On a live install the render fails unless the installed
  CRD has the field.

Chat, Slack, and Teams each need a one-time manual registration that no install
automation can perform (the Chat app on the Chat API console page pointed at
the Pub/Sub topic; Socket Mode + bot scopes in the Slack app console; Azure Bot
registration & Teams App manifest) —
[INSTALL.md § Enable Chat Integrations](../../INSTALL.md) and
[Microsoft Teams ChatOps Guide](../../docs/chatops/microsoft-teams.md) are the
canonical walkthroughs.

### Component stack

Every install runs the A2A stack: the operator puts the NATS bus and the A2A
gateway in front of the agent, and the chart renders the profile namespace and
counts the stack in its quota preflight on every render. The chart writes no
`spec.mode` on the `PlatformAgent`. `platformAgent.mode`, which once chose
between this stack and the previous one, is deprecated: the schema still
accepts it so an older values file renders, and the chart ignores it.
`platformAgent.harness.tuning.maxSessions` caps the A2A session pods the
install runs at once and renders only when set.

### MCP server (`operator.mcpServer.enabled`)

The operator renders the MCP server (`<agent>-a2a-mcp`) beside every `PlatformAgent` it
manages by default (`operator.mcpServer.enabled: true`). Setting `operator.mcpServer.enabled: false`
sets `A2A_MCP_DOOR=false` on the controller manager and removes the server, its Service, its
ServiceAccount, its NetworkPolicy and its token Secret. An `A2A_MCP_DOOR` entry in
`operator.extraEnv` still works and wins over the value. A hand-run `helm upgrade` from a
release where `operator.mcpServer.enabled` defaulted to `false` uses
`--reset-then-reuse-values` (or `--set operator.mcpServer.enabled=true`), since
`--reuse-values` preserves the earlier chart's default. The
[MCP server page](https://kubeagents.dev/reference/a2a-mcp/) is canonical for
what it renders and how a client connects.

### Scheduled runs (`operator.agentSchedules.enabled`)

The operator runs `AgentSchedule` objects by default (`operator.agentSchedules.enabled: true`):
it submits each due run to the A2A gateway as an unattended task and renders the built-in
schedules. The one built-in row is the compliance-audit canary, which renders only where the fleet-audit profile is enabled (`profiles.fleetAudit.enabled`, off by default) and runs that audit daily in shadow. A user-created schedule is admitted but doesn't fire yet. Setting
`operator.agentSchedules.enabled: false` sets `A2A_AGENT_SCHEDULES=false` on the controller
manager: schedules are then stored and nothing fires, and the operator holds no trigger grant
on the bus. An `A2A_AGENT_SCHEDULES` entry in `operator.extraEnv` still works and wins over the
value. The [AgentSchedule page](https://kubeagents.dev/operator/agentschedule-crd/)
is canonical for what a schedule does.

### Card stop (`operator.cardStop.enabled`)

`operator.cardStop.enabled: true` sets `A2A_CARD_STOP=true` on the controller manager, which
renders it onto the A2A gateway: a chat `stop`, or Slack's Stop button, then also stops the
kanban cards the conversation filed. It defaults to `false`, because the stop needs a
hermes-bridge sidecar and agent image that answer it; an older pair answers that it couldn't
confirm the cards stopped. An `A2A_CARD_STOP` entry in `operator.extraEnv` wins over the value.
The install's `CARD_STOP_ENABLED` key sets it through `terraform/examples/full-install`. The
[ChatOps page](https://kubeagents.dev/concepts/chatops/) is canonical for what a
stop replies.

### Slack end-to-end test users (`operator.slackTestUsers`)

Meant for CI and eval installs. `operator.slackTestUsers` lists Slack member ids (`U…`) whose
posts the A2A gateway reads as theirs even though they carry an app's `bot_id`, which a post
made with a user token through an app does; the gateway otherwise drops those as bot traffic.
It renders as `A2A_SLACK_TEST_USERS` on the controller manager, which hands it to the gateway
when the gateway runs the Slack adapter. Empty by default, and an `operator.extraEnv` entry of that name wins. A listed
user still has to be on `integration.slack.allowedUsers`. Nothing but the value itself keeps it
off a real install, and a listed member's posts through any app in the workspace read as theirs.

### Delegation rounds (`operator.delegation.roundsMax`)

How many delegate requests one AgentProfile task may make, each minted or refused using one up;
the A2A gateway refuses one past it under its `delegation.rounds` rule. `1`, the default, is the
only value supported for now (lifting it is a later change): the values schema and the render
refuse any other. The controller manager renders `A2A_DELEGATION_ROUNDS_MAX=1` onto the gateway,
and an `A2A_DELEGATION_ROUNDS_MAX` it carries from `operator.extraEnv` other than `1` is refused
in its startup log and rendered as `1`.

### Microsoft Teams on the A2A gateway

The A2A gateway's `teams` backend consumes the credential broker's Teams queue for every
`PlatformAgent` whose `integration.teams` is enabled, in place of the Planning Agent's Teams
adapter, unless the CR's `spec.integration.teams.backend` is `hermes`. An `operator.extraEnv` entry
`A2A_TEAMS_BACKEND=false` keeps every `PlatformAgent` that names no backend on the Planning Agent's
adapter; `true` or unset changes nothing, and the field on the CR wins either way.
`platformAgent.integration.teams.backend` and `platformAgent.integration.teams.answerFeedback` set
the two CR fields.

On the gateway, replies render as Adaptive Cards, the gateway's `chat.notify` route posts proactive
alerts and reports into `integration.teams.homeChannel`, and the agent's delivery resolver names
Teams for the roster's scheduled reports. A Hermes cron job that names `deliver: teams` or
`deliver: chat` by hand does not reach Teams there: the Hermes scheduler has no Teams platform on
such an install. The broker admits the gateway on its Teams routes only while the gateway serves
Teams. `docs/chatops/microsoft-teams.md` in the repository has the details.

### Data volume size (`platformAgent.storage.size`)

`platformAgent.storage.size` is the CR's `spec.storage.size`: the request of the agent's
`<name>-data` claim and of the shell sandbox's data claim. The operator requests the same size
for both.
It defaults to `null`, which renders no field, and the operator default (50Gi) applies.
Raising it expands both existing claims online where their StorageClass sets
`allowVolumeExpansion`; where it does not, the claims keep their size and the CR carries the
`DataVolumeNotExpanded` condition. A claim cannot shrink, so the admission webhook refuses a
lower value when `operator.webhooks.enabled` is `true` (off by default). Without the webhook, a
lower value is admitted and the operator keeps the claims at their size. Setting the value back
to `null` leaves claims above the default at their size, and grows claims below it to the
default. The render fails on a size of zero or above `64Ti`, and on a live install whose CRD
predates `spec.storage`. The
[PlatformAgent CRD page](https://kubeagents.dev/operator/platformagent-crd/#specstorage)
is canonical for the behaviour.

`platformAgent.storage.expectedClusterProfiles` (CR: `spec.storage.expectedClusterProfiles`, 1 to 20000) raises the agent's claim alone to at least `8Gi` plus `400Mi` per expected Cluster Agent
profile, rounded up to whole GiB, the size the session stores settle at under 90-day retention.
The claim takes the larger of that and `size` (or the default), and the formula passes the 50Gi
default above 107 profiles. The quota preflight counts the raised claim.

### Sizing for a fleet (`examples/values-fleet.yaml`)

The defaults fit a fleet of under 10 clusters. `examples/values-fleet.yaml` sets what the chart
exposes for 25 clusters or more: `operator.resources` at 1Gi, `platformAgent.storage.size` at
100Gi, `platformAgent.harness.tuning.maxInProgress` at 3, the credential-proxy and
`agent-api-auth` resource blocks, and one `platformAgent.deployment.env` entry
(`KUBEAGENTS_AUDIT_AUTO_PROMOTE`), each commented with its reason and what GKE Autopilot without
bursting runs it at. The fold window is not in it: `incidentWorkloadDedupSeconds` already renders
the hour, and an `env` entry for the name would override that key. It does not size the agent
container itself, which is the CR's `spec.deployment.resources` and has no chart value, nor the shell
sandbox, whose `platformAgent.harness.experimental.shellSandbox.resources` it leaves at the
operator's 2 CPU and 2Gi defaults. The env name reaches the container that reads it;
`MALLOC_ARENA_MAX` is not on the agent container's allowlist, would reach only the
credential-proxy and `agent-api-auth` containers, and is left out.
`CLOUDSDK_CORE_DISABLE_FILE_LOGGING` is left out because it has no effect on `gcloud` there: the
credential proxy does not pass the pod's value to the commands it runs, and sets the variable
itself for every command it runs. Pass the file beside your own values with
`-f charts/kube-agents/examples/values-fleet.yaml`,
after applying `crds/` on an existing install ([Notes](#notes)). The tier thresholds, the per-pod sum and the host-cluster shapes are on the
[fleet sizing page](https://kubeagents.dev/deploy/fleet-sizing/).

### People seen (`platformAgent.telemetry.peopleSeen`)

`platformAgent.telemetry.peopleSeen` is the CR's `spec.telemetry.peopleSeen`. The A2A
gateway keeps one hashed key and a last-active time per chat person
for 30 days, and serves the people seen in the last 7 and 30 days as
`kubeagents_a2a_gateway_people_seen`.
It defaults to `true`, which renders no field, and the CRD default (`true`) applies.
`false` renders the field: the gateway writes no key, purges the bucket at its next start, and
serves no sample. Set it with `--set platformAgent.telemetry.peopleSeen=false`, or on an
`install.sh` install with
`TF_VAR_extra_helm_values='{platformAgent={telemetry={peopleSeen=false}}}'` in `install.env`.
The render fails on a live install whose CRD predates `spec.telemetry.peopleSeen`. The
[PlatformAgent CRD page](https://kubeagents.dev/operator/platformagent-crd/#spectelemetry)
is canonical for the behaviour.

### Agent runtime knobs

`platformAgent.harness.hermes`, `platformAgent.harness.memory`,
`platformAgent.harness.driftDetector`, `platformAgent.harness.universeDomain`, and
`platformAgent.deployment.availability`
expose the remaining PlatformAgent CR fields, so a chart install can reach every
field of the CR without editing it by hand. Each one defaults
to `null`/`""` (or `{}`/`[]` for the scheduling fields under `deployment.availability`), which **omits** the field and lets the CRD's own default apply
— setting `false` is therefore distinct from leaving it unset, and `replicas: 0`
means zero rather than unset. Setting `platformAgent.harness.universeDomain` fails
`helm upgrade` on an install whose served `PlatformAgent` CRD predates
`spec.harness.universeDomain`; apply this chart's `crds/` directory first. A value under
`googleapis.com`, such as `mtls.googleapis.com`, also fails `helm upgrade`: it names hosts
of standard Google Cloud, so use `googleapis.com` or leave the value empty. When set
to a domain other than `googleapis.com`, the chart also sets
`GOOGLE_CLOUD_UNIVERSE_DOMAIN` on `litellm` (`vertex_ai`) and `githubMinter`,
renders `api_base` on `litellm` (`vertex_ai`) `model_list` entries in
`config.yaml`, and renders `githubMinter`'s `ISSUER_ALLOWLIST` against
`https://container.<universeDomain>/...`.

`platformAgent.deployment.credentialProxy.resources` sizes the credential-proxy
container, the broker that runs every credentialed command in a pod of its own.
It is forwarded to the CR's `spec.deployment.credentialProxy.resources` when any
key is set, and the operator merges it over its defaults per key, so
`limits: {memory: 3Gi}` raises the memory limit and keeps the rest. The
[`spec.deployment` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#specdeployment)
is canonical for the defaults, what the operator refuses and how it reports it,
and the Autopilot warnings;
[the child memory budget design](../../docs/designs/credential-proxy-child-memory-budget.md)
has the arithmetic behind the memory floor. The chart fails the render on an
override the operator would refuse, on a quantity it cannot read, and on any key
under `resources` other than `requests`, `limits` and `claims` (`limit:` for
`limits:`), which the CRD would prune silently. A quantity with more than 15
significant digits is refused at render as well, and so is one with an exponent
below -18 (`1e-19`), which the operator decodes only slowly and no resource
needs: the chart compares quantities as
float64, scaled in decimal arithmetic, so `1005m` equals `1.005` and the
comparison matches the operator's for every decimal value within the cap. A
binary-suffixed value within float64 rounding (about one part in 10^16) of a
decimal one can compare equal to it; the operator decides that pair. A request
set without its limit is checked against the sizing profile row's limit, and
under `auto` against the fleet row's, the highest `status.effectiveSizingTier` reaches:
the chart cannot read `status.effectiveSizingTier`, so it refuses only a request no row admits and
leaves the row the install runs to the webhook. The quota
preflight sums the
override merged over the operator's defaults. On an existing install, apply the
chart's `crds/` before setting the value (`helm upgrade` does not, `upgrade.sh`
does): against a CRD that predates `spec.deployment.credentialProxy`, the API
server would prune the value silently while the release record kept it, so the
chart looks up the installed CRD and fails the upgrade instead.

`platformAgent.harness.experimental.shellSandbox.resources` sizes the shell
container the same way: forwarded to the CR's
`spec.harness.experimental.shellSandbox.resources` when any key is set and merged
over the operator's defaults per key, with the
[`shellSandbox` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#shellsandbox)
canonical for the defaults and the refusals. The chart fails the render on the
same shape faults (a key other than `requests`, `limits` and `claims`, a name
the container does not declare, a quantity it cannot read) and leaves the
crossed-pair and zero-limit refusals to the operator; the quota preflight counts
the override, at the defaults when the operator would refuse it (it then renders
the shell at them), and the same CRD guard fails the upgrade when the installed CRD
predates the field.

`platformAgent.deployment.sizingProfile` picks the preset the credential proxy,
the `agent-api-auth` sidecar and the shell container start from, forwarded to the
CR's `spec.deployment.sizingProfile` when set: `small` (the operator's defaults,
and what an unset value means), `medium`, `fleet`, or `auto`, which sets a cluster-count
floor (`medium` at 10, `fleet` at 25), promotes proactively when sustained utilization
hits 75%, steps back on quota refusal or unschedulable surge pods, and steps down one
tier at a time when shrinking dimensions remain at or below 55% of the lower row. The
[`spec.deployment` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#specdeployment)
has each row's figures and the auto rules. The three per-key overrides (the two
above and `platformAgent.deployment.agentAPIAuth.resources`, the sidecar's) are
applied over the preset, so an explicit key wins. The quota preflight counts
`medium` and `fleet` at their rows and `auto` at the small row it starts from (with no `credential-proxy` surge headroom in chart preflight). The
same CRD guard fails the upgrade when the installed CRD predates the field.

`platformAgent.deployment.alertDailyLimits` sets the daily alert ceilings. Its keys are
`critical`, `warning`, `info` and `drift`, and each key that is set becomes an
`ALERT_DAILY_LIMIT_<KEY>` entry in the CR's `spec.deployment.env`. A key that is not set keeps the
default in the agent image, and `0` removes the cap. An entry with the same name in
`platformAgent.deployment.env` wins over the key. A `valueFrom` entry for a key that is set fails
the render, because the operator forwards only literal values. Each apply that changes the env list
that the chart renders replaces the full list on the CR, so entries added to the CR by hand are
lost. Move them to `platformAgent.deployment.env` first. A re-tag to a chart without the value needs
`upgrade.sh --drop-undeclared-values`. The
[chatops page](https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling) gives
the buckets, the defaults and a sizing method.

`platformAgent.deployment.incidentMaxOpenPullRequests` limits how many triage pull requests are open
or being opened at once when `INCIDENT_TRIAGE_OPEN_PULL_REQUEST` is `"true"` in
`platformAgent.deployment.env`. Above `0` it becomes an `INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS`
entry in the CR's `spec.deployment.env`; `0`, the default, is no limit and renders no entry. The same
rules as `alertDailyLimits` apply: an entry with the same name in `platformAgent.deployment.env`
wins, and a `valueFrom` entry for it fails the render while the key is above `0`. Above `0`, with
`INCIDENT_TRIAGE_OPEN_PULL_REQUEST` `"true"`, it also has the credential broker keep its listing of
the install's open pull requests, which the count reads and which the broker keeps anyway where its
readings sweep runs (the default), unless
`CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING` in `platformAgent.deployment.env` is `off`. The
[chatops page](https://kubeagents.dev/concepts/chatops/#limiting-the-open-triage-pull-requests)
says what is counted and what a held triage does.

`platformAgent.deployment.evalRunTags` is for eval installs that run the replay proxy in front of
LiteLLM. `true` renders `KUBEAGENTS_EVAL_RUN_TAGS=1` into the CR's `spec.deployment.env`, and the
agent then names the eval run, case and repetition in HTTP headers on its model requests, which the
proxy logs and does not forward. `false`, the default, renders nothing. A literal entry with the
same name in `platformAgent.deployment.env` wins. A `valueFrom` entry with the key `true` fails the
render, because the operator forwards only literal values and would drop it.

`platformAgent.deployment.eventWatcher` sets the event watcher's tuning settings: `dedupWindow`,
`backoffMinCount`, `imagePullTransientMinCount`, `failedSchedulingMinCount`,
`failedSchedulingMinSpan`, `scaleUpHold`, `settle`, `quietAfter` and `autopilotScaleToZeroHold`.
Each key that is set becomes a `WATCHER_<NAME>` entry in the CR's `spec.deployment.env`, for example
`failedSchedulingMinSpan` becomes `WATCHER_FAILEDSCHEDULING_MIN_SPAN`. The operator passes it to the
`agent-api-auth` container, which runs the watcher. A key that is not set keeps the watcher's
default. The schema checks the shape of each value: a Go duration, a count of at least 1 or a
boolean. A duration that the watcher cannot read keeps its default, and the container log names it.
An entry with the same name in `platformAgent.deployment.env` wins over the key, a `valueFrom`
entry included. A change rolls the agent pod and the credential-proxy pod. The
[watcher README](../../k8s-operator/cmd/k8s-event-watcher/README.md#4-configuration--operations)
gives each setting's meaning and default. Alert excludes are under
`platformAgent.harness.eventWatcher.alertExclude`.

`platformAgent.harness.eventWatcher.alertExclude` is a list of rules for events that open no
incident, while their clusters stay in scope for reads. The list is forwarded to the CR's
`spec.harness.eventWatcher.alertExclude` when it has a rule, and an empty list omits it. The schema
holds the CRD's bounds (at most 64 rules, a length limit and a pattern on each part), so a rule the
API server would refuse fails the render. A change is in force within about two minutes, without a
pod restart (at the next pod restart if the agent image is older than the operator). On an existing
install, apply the chart's `crds/` first: against a CRD that predates the field, the chart fails the
upgrade instead of letting the API server prune the rules. A `helm upgrade` that removes the last
rule also removes an `enabled: false` set on the CR by hand. The
[`spec.harness.eventWatcher` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#specharnesseventwatcher)
gives the rule parts, how they match, and an example.

`platformAgent.deployment.incidentWorkloadDedupSeconds` is the window in which a broken workload's
later events fold into its open incident, rendered as the `INCIDENT_WORKLOAD_DEDUP_SECONDS` entry
in `spec.deployment.env`. It defaults to `3600`, so a default render carries that entry; `0` turns
folding off, the most is `86400`, and `null` renders no entry and leaves the default the operator
renders into the agent container, the same hour. The same precedence rules as the ceilings apply:
an entry of that name in `platformAgent.deployment.env` wins, and a `valueFrom` entry for it fails
the render while the key is set. A re-tag to a chart that does not declare the key, after it was
set, needs `upgrade.sh --drop-undeclared-values`. The
[chatops page](https://kubeagents.dev/concepts/chatops/#one-incident-per-workload)
has the fold rules.

`platformAgent.deployment.autonomyPilot` is a preset that expands into the Earned Autonomy pilot's
`KUBEAGENTS_*` entries in `spec.deployment.env`. With `enabled: false` (the default), it renders no
entries. Setting `enabled: true` emits `KUBEAGENTS_DIAL="on"`,
`KUBEAGENTS_POST_MERGE_CHECK="report"`, and `KUBEAGENTS_AUTOMERGE` set to `mode` (`"practice"` by
default, or `"on"`). Do not enable the preset on an install without Slack: with `KUBEAGENTS_DIAL="on"`
only the Slack Home tab can raise the dial, so the install stays capped at Propose. Optional `admins` accepts Slack member IDs (`U...` or `W...`, matching
`^[UW][A-Z0-9]{2,20}$`) and emits a comma-joined `KUBEAGENTS_DIAL_ADMINS` when non-empty; leaving
`admins` empty omits the variable, so the operator pins it empty and the Slack Home tab dial stays
read-only for everyone. Optional `maxRisk` accepts `""` (default, omits
`KUBEAGENTS_AUTOMERGE_MAX_RISK`), `"off"`, `"low"`, or `"medium"`, emitting
`KUBEAGENTS_AUTOMERGE_MAX_RISK` when non-empty (the credential broker treats unset and `"off"` the
same). Quote `"on"` and `"off"` in YAML values files so YAML 1.1 parsers keep them as strings.
Multi-project fleets that also need `GKE_PROJECTS` keep setting it in
`platformAgent.deployment.env`. An explicit entry with the same name in
`platformAgent.deployment.env` wins over the preset without creating duplicate env names. While
`enabled` is `true`, a `valueFrom` entry for `KUBEAGENTS_DIAL`, `KUBEAGENTS_POST_MERGE_CHECK`,
`KUBEAGENTS_AUTOMERGE`, or (when `admins` is non-empty) `KUBEAGENTS_DIAL_ADMINS` fails the render,
because the operator forwards only literal values for those variables to the agent pod's managed
`.env` and the shell sandbox. A `valueFrom` entry for `KUBEAGENTS_AUTOMERGE_MAX_RISK` overrides the
preset, because only the credential broker reads it and the operator forwards `valueFrom` entries
there. Both `values.schema.json` and the template reject invalid `mode`, `maxRisk`, and `admins`
values. A re-tag to a chart that does not declare the key, after it was set, needs
`upgrade.sh --drop-undeclared-values`. The
[autonomy pilot runbook](https://kubeagents.dev/deploy/autonomy-pilot/) covers
prerequisites, `.kube-agents/automation.yaml`, and Phase 1/Phase 2 rollout steps.

#### PlatformAgent annotations

`platformAgent.annotations` is copied onto the CR's `metadata.annotations`, and
it is the chart's route to the `kubeagents.x-k8s.io/*` annotations the operator
reads, such as `prevent-deletion`, `enable-litellm-network-policy`, and
`otlp-collector-namespace` (see the
[PlatformAgent CRD reference](https://kubeagents.dev/operator/platformagent-crd/)).
The Terraform composition uses the same route for
`network-policy-enforcement: absent-accepted`, the record of an install that
chose to proceed onto a cluster enforcing no NetworkPolicy; the operator doesn't
act on it. A direct Helm install onto a cluster without enforcement should set
it here.
Four of those the chart also stamps from values: `litellm.networkPolicy=false`
stamps `enable-litellm-network-policy: "false"`, a non-empty
`telemetry.collectorNamespace` stamps `otlp-collector-namespace`, and
`litellm.modelProvider=openai_compatible` stamps `litellm-upstream-egress`
with the egress rule derived from `litellm.openaiCompatible`, as compact JSON:
`{"namespace":"<ns>","port":<targetPort>}` for an in-cluster Service, or
`{"cidrs":["<cidr>",...],"port":<port>}` (not stamped for a public port-443
endpoint, which needs no rule), and every render stamps
`a2a-quota-chart-pods` with the chart's pods and their rollout surges (see Quota
preflight). When the
chart stamps a key, the value wins because it drives the rest of the release
too, and an entry in `platformAgent.annotations` that disagrees with it fails
the render instead of being overwritten. When the chart does not stamp the key
— `litellm.networkPolicy` left `true`, `telemetry.collectorNamespace` left
empty, a provider other than `openai_compatible` or a public port-443
endpoint — the entry passes through, which is how the permanent opt-out above is
set from values. The one check the render still applies is that, with
`litellm.otel=true`, an `otlp-collector-namespace` entry names a namespace (a
lowercase RFC 1123 label): the operator would otherwise ignore it or open OTLP
egress to a namespace that cannot exist, so the render fails instead.

`platformAgent.deployment.image.pullPolicy` defaults to `Always`. Under
`IfNotPresent` a node that has already cached the tag never
picks up a rebuild, which is the normal case for the Terraform composition's
default `image_tag = "latest"`.

**Consider `IfNotPresent` when you pin the tag.** The chart's own default tag is
`.Chart.AppVersion`, which the release workflow overwrites with the git tag — an
immutable tag, where `Always` buys nothing and costs a registry round-trip on
every pod start. It also removes a fallback: if the agent pod is rescheduled
while ghcr.io is unreachable or rate-limiting, `Always` fails the pull and the
pod sits in `ImagePullBackOff` where `IfNotPresent` would have started from the
node's cache. The chart and the Terraform composition agree on `Always` for the
mutable-tag case they were both written for; an install at a pinned release
tag is the case that wants the override.

These knobs need context beyond the chart:

- `harness.experimental.shellSandbox.runtimeClassName` defaults to `gvisor`,
  putting the shell sandbox (`<agent>-shell`), `AgentProfile` worker pods, and
  A2A session pods behind a user-space kernel because they execute
  model-authored commands that would otherwise share the node kernel. That
  needs a GKE Sandbox node pool on a Standard cluster — the `gke-cluster`
  module's `enable_gvisor_node_pool` creates one; Autopilot ships the
  RuntimeClass natively from GKE `1.27.4-gke.800`. Where neither holds, the
  operator refuses to reconcile the workloads and reports `RuntimeClassNotFound`
  on the PlatformAgent; set the value to `""` to run on the standard container
  runtime instead. The Terraform composition renders this explicitly from
  `agent_runtime_class` (defaulting to `gvisor` on Autopilot or when
  `enable_gvisor_node_pool = true`, and `""` on Standard without a gVisor pool),
  which `install.sh` writes from `--enable-gvisor`.
- `deployment.availability.runtimeClassName` is the RuntimeClass for the agent
  gateway pod (`<agent>-gateway`), and defaults to `""` (the node's standard
  runtime). The gateway pod holds SQLite databases whose WAL mode gVisor
  corrupts on the gofer mount and does not execute model-authored shell
  commands, so keeping it separate lets an install sandbox the untrusted
  execution pods without sandboxing the gateway pod. Set `gvisor` here only if
  you also want to isolate `<agent>-gateway` (which pins Hermes' own SQLite
  databases to `DELETE` journal mode; the session KV store stays in WAL).
- `deployment.availability.{nodeSelector,tolerations,affinity}` and the matching
  `{nodeSelector,tolerations,affinity}` blocks under `operator`, `litellm`,
  `litellm.replayShadow`, `hindsight.api`, `hindsight.postgresql`, `githubMinter`,
  `platformAgent.cleanupHook`, and `webConsole` steer pods onto specific node
  pools. Each defaults to empty (`{}`, `[]`), which omits the key from the
  rendered manifest so default installs add no scheduling constraints. The eight
  chart-managed blocks render onto their own `PodSpec`s
  (`Deployment/<release>-controller-manager`, `Deployment/litellm`,
  `Deployment/inference-replay-shadow`, `Deployment/hindsight-api`,
  `StatefulSet/hindsight-postgresql`, `Deployment/github-token-minter`,
  `Job/<release>-cr-cleanup`, and `Deployment/<release>-web-console`). The
  `platformAgent.deployment.availability` block forwards non-empty fields into
  `spec.deployment.availability` on the `PlatformAgent` CR, which the operator
  applies only to `<agent>-gateway`, `<agent>-credential-proxy`,
  `<agent>-credential-proxy-exec-tier` (when `credentialProxy.exec.replicas` is
  above 0), and `<agent>-kube-proxy`; the shell sandbox (`<agent>-shell`), the
  A2A stack pods, `AgentProfile` workers, and the Teams inbound receiver are not
  placed by it and need schedulable room on an untainted pool (see the
  [`spec.deployment` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#specdeployment)).
  Do not set a key-less `operator: Exists` toleration or the GKE Sandbox taint
  toleration on control-plane or credentialed workloads (`platformAgent.deployment.availability`,
  `githubMinter`, `operator`, `litellm`, or `hindsight`), or those pods can land
  on the `gvisor-pool` meant only for sandboxed execution pods. Neither the
  installer nor `quotaPreflight` evaluates node-pool labels, taints, or per-node
  schedulable capacity against custom placement rules.
- `harness.experimental.shellSandbox.resources` sizes the shell container; see
  the sizing-override paragraph above.
- `security.workloadIdentityFederation` needs a Workload Identity pool and
  provider trusting the cluster's OIDC issuer, and one
  `roles/iam.workloadIdentityUser` grant on the agent's GSA. Nothing creates
  them: the three `gcloud` commands are in
  [`designs/agent-shell-sandboxing.md`](../../docs/designs/agent-shell-sandboxing.md#setting-up-the-pool).
  Set `audience` and `serviceAccountEmail` together — the chart fails the
  render on one without the other, because the operator reads a half-filled
  block as absent and leaves the credential proxy on the metadata server
  without saying so. Federation takes effect wherever that proxy runs beside
  the sandbox, which is every install: `shellSandbox.enabled: false` is refused.
- `harness.hermes.dashboardEnabled` defaults to `null`, which leaves the field
  out of the CR so the CRD default (`true`) applies. Set it explicitly when an
  install must pin the dashboard on or off rather than float with the CRD.
- `harness.driftDetector.enabled` needs
  [`terraform/modules/drift-pubsub`](../../terraform/modules/drift-pubsub/)
  applied against the project first.
  [`terraform/examples/full-install`](../../terraform/examples/full-install/README.md#drift-audit-log-ingress)
  does that as part of its own apply when `enable_drift_pubsub = true`, and
  writes this value itself from `enable_drift_detector`, refusing an apply that
  asks for the second without the first; an install that renders this chart
  without the composition applies the module itself. The chart does not check,
  and neither does
  the detector: enabled without a subscription to read, it comes up and retries
  a pull that cannot succeed for ten minutes, then exits and is restarted, with
  an ALERT in the container log after the third exit, and the pod stays Ready
  throughout. That is why it defaults to off.
- `harness.stallWatch` tunes the controller stall watch with
  `excludeNamespaces`, `minStallAgeMinutes` and `kinds`. The default `{}`
  renders no block, and the watch keeps its own defaults. The operator delivers
  the values in the agent's managed `.env`, so a change rolls the agent pod. The
  [`spec.harness.stallWatch` section of the CRD reference](https://kubeagents.dev/operator/platformagent-crd/#specharnessstallwatch)
  is canonical for each field and for the opt-out annotation. If a field is
  set, the chart fails the render against an installed CRD that predates
  `spec.harness.stallWatch`.

### Plugins & Runtime Tuning

`plugins.*` renders optional `AgentPlugin` resources into the main `kube-agents` release:

- `plugins.pubsubPlatform.enabled` (default `false`): Deploys the Cloud Pub/Sub platform adapter (`AgentPlugin/pubsubplatform`), providing Pub/Sub message ingress and kanban task dispatching.
- `plugins.stockoutInvestigator.enabled` (default `false`): Deploys the GKE Stockout Investigator (`AgentPlugin/gkestockoutinvestigator`) targeting the `platform` profile, which investigates autoscaler scale-up failures. Requires `plugins.pubsubPlatform.enabled=true`.
- `plugins.stockoutInvestigator.applyTuning` (default `true`): merges the plugin's execution limits into `platformAgent.harness.tuning`. `false` keeps the install's own tuning, for an install that runs the plugin only to prove its ingress.

When `plugins.stockoutInvestigator.enabled=true` and `plugins.stockoutInvestigator.applyTuning` is not `false`, the chart automatically seeds `platformAgent.harness.tuning` execution limits (`maxInProgress: 3`, `platform: {apiMaxRetries: 8, maxTurns: 200}`, `cluster: {apiMaxRetries: 8, maxTurns: 150}`). Stockout remediation is long-running and quota-intensive; these limits ensure the platform agent and delegated cluster workers have sufficient turns and retry budgets to diagnose and remediate capacity incidents across the fleet. Explicit settings in `platformAgent.harness.tuning.*` take precedence over these defaults.

### Scoped service accounts

`platformAgent.security.scopedServiceAccountPool` maps each GCP project the
agent may read to the Google service account that reads its clusters, and
`enabled` under it arms the credential broker onto that mapping. The list
alone arms nothing: the `terraform/examples/full-install` composition fills
`serviceAccounts` in from its `scoped_service_accounts` output and passes
`scoped_pool_enabled` through as `enabled`, so the mapping can be declared
while the switch stays off. Off is the default and should stay off: the
accounts hold no IAM grant as of 2026-08-12, so an armed pool puts the broker
onto identities that can read nothing, and every cluster read fails — a mapped
project gets a powerless token and a `Forbidden` from GKE, an unmapped one is
refused by the broker before any GKE call. `enabled: true` with an empty list
is refused at install. So is `enabled: true` against a live `PlatformAgent` CRD
that predates the field: `helm upgrade` does not apply `crds/`, and an older
CRD would admit the CR with the block pruned, leaving the broker on the agent's
own identity while the release record says armed, so the chart looks the CRD
up and fails the render until `kubectl apply --server-side -f
charts/kube-agents/crds/` has run. The schema refuses the retired per-cluster
key `platformAgent.security.scopedServiceAccounts` by name, empty or
populated. A release record whose last install or full upgrade ran at 0.4.0
to 0.8.0, before the pool moved to projects, still carries that key, so a
harness- or operator-mode retag from such a record is refused: run `--upgrade-mode=full` once, and `install.env`
renders the new block. `upgrade.sh --drop-undeclared-values` drops the key
instead, and with it a populated list, which was a pool armed under the old
per-cluster field; the pool then stays off until a full upgrade arms the new
block. See the site's
[security-and-iam reference](https://github.com/gke-labs/kube-agents/blob/main/docs/site/src/content/docs/reference/security-and-iam.md)
for what the pool does and does not bound.

### Projects, folders, organisations and selectors in scope

`platformAgent.scope` is rendered as `spec.scope` on the `PlatformAgent`: the GCP projects,
folders, organisations, Shared VPC hosts and Metrics Scopes, beyond the project the agent runs
in, whose GKE clusters get a Cluster Agent, and the projects and clusters it leaves unmanaged (the
[CRD reference](https://github.com/gke-labs/kube-agents/blob/main/docs/site/src/content/docs/operator/platformagent-crd.md#specscope)
documents the field). An empty scope is a present block with empty lists, and the chart renders it whenever it is given one, `{}` included (`folders`, `organizations`, `sharedVpcHosts`, `metricsScopes` and `maxProjects` only when the value carries the key, so a release record written before the chart knew them re-renders without them and a retag's patch leaves the CR's lists alone; the composition always passes all five; the reverse holds too: a chart rolled back past the keys patches them off a CR that carries them, which an operator that knows them renders as emptied lists, a drop, and the cap as its default of 100, so take the block off the CR first as the CRD page says), because the reconcile reads an emptied `projects` list as the declaration that drops projects. `null`, the chart's default, is not an empty scope: it is the chart being told nothing, and the composition never tells it nothing. The block is never dropped for being empty. While no earlier revision rendered the block, a `null` leaves a scope the CR already carries alone, because Helm patches a custom resource from the difference between its rendered manifests; once a revision has rendered it, a render without it removes `spec.scope` from the CR, which the reconcile reads as no declaration (the management project alone, nothing retired), so `null` clears a scope without retiring its projects and emptying `projects` is how projects are dropped. The
`terraform/examples/full-install` composition always passes a map, so on that path a project
leaves the scope by being removed from `projects` and applied. Once a release has rendered the block the value is the declaration: the installer refuses the next full upgrade over a `spec.scope` edited by hand until `install.env` records it or the CR is put back, and a retag, or a hand-driven composition apply whose rendered scope is unchanged, leaves the edit in place because Helm sends only the difference between its rendered manifests.
The agent's service account needs the read roles in each project named, the read roles plus
`roles/cloudasset.viewer` on each folder and organisation (numeric IDs, every project beneath
inherits the grant), and the read roles in every project a Shared VPC host or Metrics Scope
(project IDs) resolves to, in each scoping project, and `roles/compute.viewer` alone in a host not otherwise in scope; the composition binds them from the same
value, resolving the two selectors at plan time, and a chart installed on its own needs them
granted by hand.

### ServiceAccount ownership

Exactly one owner creates the broker's KSA, depending on
`platformAgent.security.serviceAccountAnnotations`:

- **Annotations set** (at least one non-null, non-empty string value — the Workload Identity case): the **operator** creates
  and manages the KSA with those annotations.
- **No annotations** (empty map, `null`, or inherited keys cleared to `null` or `""` in a layered values file): the operator treats the named KSA as user-managed and
  does not create it — the **chart** renders it instead, so a default install
  still starts. (`litellm.vertex.serviceAccountAnnotations` filters `null` and `""` entries the same way.)

### Secret metadata read access (`platformAgent.security.disallowSecretsRead`)

`platformAgent.security.disallowSecretsRead` sets `spec.security.disallowSecretsRead` on the
`PlatformAgent` CR. When unset (`null`, the default), a new install omits core `secrets` from
`kubeagents:minimal:<ns>:<name>`, while an existing install keeps whatever `secrets` permission
its `kubeagents:minimal:<ns>:<name>` `ClusterRole` already holds. An existing install whose
`ClusterRole` was deleted or renamed is treated as new. Set
`--set platformAgent.security.disallowSecretsRead=false` (or `--disallow-secrets-read=false` /
`DISALLOW_SECRETS_READ=false` in `install.sh`) to grant `get`, `list`, and `watch` on `secrets`
so `<name>-kube-proxy` can serve redacted `Secret` metadata (`KUBE_PROXY_REDACT_SECRETS=true`),
or set `--set platformAgent.security.disallowSecretsRead=true` to omit `secrets` on an existing
install that holds them.

### Admission policies

`admissionPolicy.enabled` (default `true`) installs cluster-scoped
`ValidatingAdmissionPolicy` objects and their bindings, some only where the
feature they hold is on. Two are generated from
`k8s-operator/config/admission/agent-rbac-policy.yaml`. They deny agent RBAC
that grants a write or privilege-escalation verb, grants Secrets, or gives a
namespace-tier agent ServiceAccount a cluster-scoped binding. They do **not**
check the rules of a role a binding _references_ — CEL cannot read another
object — and the content policy only selects manifests carrying the
`kube-agents/tier` label; see that file's header.

Another, `kube-agents-a2a-gateway-pod`, is generated from
`k8s-operator/config/admission/a2a-gateway-pod-policy.yaml`. It holds every pod
the A2A gateway's ServiceAccount creates to the session pod shape: the session
ServiceAccount, no automount, the session token audiences, no Secret volume, no
Secret read but the session's own inference key, no host access, Pod Security
"restricted", exactly the session labels, no runtime
class, node selector, affinity or positive priority, and only the scheduler and
tolerations the API server and GKE add. Where it is
rendered, the chart also sets `A2A_GATEWAY_POD_POLICY=true` on the operator, a
signal for operator features that must run only where this policy is installed.
Setting `admissionPolicy.enabled=false` removes this policy and that signal too.

Another, `kube-agents-agentschedule-builtin`, is generated from
`k8s-operator/config/admission/agentschedule-builtin-policy.yaml`. It keeps
everyone but the operator's ServiceAccount from making or unmaking a built-in
`AgentSchedule`. Nobody else may set, change or remove its
`kubeagents.x-k8s.io/origin: builtin` label or its controller reference, on create or update, or change a built-in schedule's spec (except `spec.suspend`). The garbage collector may still orphan a schedule. Annotating a built-in schedule (`run-now`) or suspending it (`spec.suspend`) still
works for anyone the RBAC lets write it.

Another, `kube-agents-agentschedule-creator`, is generated from
`k8s-operator/config/admission/agentschedule-creator-policy.yaml`. A user
`AgentSchedule` runs at its creator's tier, named by its
`kubeagents.x-k8s.io/created-by-backend` and `created-by-subject` annotations,
so the policy keeps everyone but the operator's ServiceAccount from setting or
changing them, or the `kubeagents.x-k8s.io/created-under-policy` annotation that
names the policy a creator was written under (the operator admits a creator only
when it names the live policy's uid). Anyone else's change to a schedule's spec (except `spec.suspend`)
must remove them. Where it is rendered, the chart also sets
`A2A_AGENTSCHEDULE_CREATOR_POLICY=true` on the operator. The operator reads the
policy and its binding each time it reconciles a user schedule, and admits none
while either is missing, loosened or exempts anyone but the operator itself, so with `admissionPolicy.enabled=false` or on
Kubernetes 1.29 every user schedule reads `Accepted=False`
(`CreatorPolicyMissing`).

Another, `kube-agents-agentschedule-provenance`, is generated from
`k8s-operator/config/admission/agentschedule-provenance-policy.yaml`. It lets
only the operator's ServiceAccount create an `AgentSchedule` carrying the
`kubeagents.x-k8s.io/migrated-from` label or the
`kubeagents.x-k8s.io/migrated-job-id` annotation, and no update, the operator's
included, may add, remove or change either. On a schedule carrying them, anyone
but the operator may change nothing in its spec but `spec.suspend`, and only the
operator or an admin may add or change `run-now`. A schedule without them is
held only to not gaining them or the `migrated-paused`, `migrated-timezone` and
`migrated-deliver` annotations, which only the operator's create may carry. The marks name the Hermes cron job a migrated schedule came from; the
import that writes them hasn't shipped yet.

Another, `kube-agents-operator-rbac`, is generated from
`k8s-operator/config/admission/operator-rbac-policy.yaml`. It holds the
operator's own RBAC writes to the objects it manages. The operator's
ServiceAccount may create, update and delete Roles, RoleBindings, ClusterRoles
and ClusterRoleBindings only when the object carries its
`app.kubernetes.io/managed-by: platformagent-controller` label. It may update or
delete one only if it was already the operator's: a `kubeagents:` name, or that
label (or, for a delete, a legacy `kubeagents-` ClusterRoleBinding with the agent's
labels). A binding it writes may refer only to its own role of the same name (a Role,
or a `kubeagents:` ClusterRole) or to `system:auth-delegator`, and may name
ServiceAccounts only. A ClusterRole it writes may not aggregate, or carry a
label but the operator's own with the value it sets; on update, a label it
already had with the same value also passes, unless it's an `aggregate-to-`
label. Everything it writes has a
name it renders: `kubeagents:` for cluster-scoped objects, and for a Role or
RoleBinding that or the agent's name with an A2A component suffix. The operator holds no
write access to admission policies, so it can't change this one. On Kubernetes
1.29, or with `admissionPolicy.enabled=false`, the chart renders no policy and
its notes warn that only the API server's escalation check bounds the
operator's RBAC writes.

Another, `kube-agents-teambinding`, is generated from
`k8s-operator/config/admission/teambinding-policy.yaml`. It lets only the
principals that `admissionPolicy.teamBindingPrincipals` names create or change a
`TeamBinding`. Each name is a user name as the API server sees it
(`kubectl auth whoami` prints yours): on GKE the email of a Google account or of
a Google service account, or `system:serviceaccount:<namespace>:<name>` for a
ServiceAccount. A name must match exactly, letter case included. The list is
empty by default, and an empty list refuses each create and each change. The
chart adds no name itself: the principal that applies the chart and the operator
are refused unless the list names them.

The policy holds a direct write. An identity that can act as a named principal
writes under that name: one with the `impersonate` verb on a named user, or one
that can get a token of a named ServiceAccount or run a pod as it. So a
ServiceAccount of the install's namespace or of a profile namespace is a poor
name for the list. The policy does not hold a delete of a binding. A delete with
foreground or orphan propagation still finishes only when a named principal
removes the finalizer, because the garbage collector's update is refused like
each other update.

The policy holds bindings in each namespace. In a cluster with a second
release, which sets `admissionPolicy.enabled=false`, the list of the release
that installs the policy holds both releases' bindings; the second release's
own list has no effect, and an uninstall of the first release removes the hold
for both. On Kubernetes 1.29, or with `admissionPolicy.enabled=false`, the chart
renders no policy, and each principal with a role for the kind can write a
binding.

`teamBindings` is a list of bindings that the chart renders, one `TeamBinding`
per entry in the release namespace
([TeamBinding CRD](https://kubeagents.dev/operator/teambinding-crd/)).
An entry has a `name`, `members` and `clusters`, in the form of the kind's
spec, and the values schema holds it to the limits of the kind's CRD in this
chart. With an entry and no name in `admissionPolicy.teamBindingPrincipals` the
chart refuses to render. The check reads this release's list alone, also where
the policy does not render.

Where the policy is in force, the API server checks each create and each
change of a binding against the list that the policy in the cluster has at
that time, and it refuses a principal that the list does not name; the upgrade
then fails at that binding. So name the principals in one upgrade and add the
entries in the next one, and name the principal that applies the chart. In a
cluster with a second release, the list that counts is the one of the release
that installs the policy.

With Helm 3.22 on an install whose policy has the empty list, one `helm
upgrade` that brings the first name and an entry together creates the binding
ahead of the change of the policy: the upgrade fails at the binding (`UPGRADE
FAILED: failed to create resource`), the policy keeps the empty list, and the
same upgrade fails again. The two upgrades above pass. The Terraform provider
that `install.sh` uses and Helm 4 were not tested.

A rendered binding is an object of the Helm release: an entry that leaves the
list, and an uninstall, delete it. Its labels do not change with the chart
version, so another version of the chart renders the same binding for the
same entry. A `helm upgrade` applies no CRDs: on an install from before the
kind, apply `crds/` first, or an upgrade with an entry fails on the unknown
kind.

Another, `kube-agents-tier-permissions`, is generated from
`k8s-operator/config/admission/tier-permissions-policy.yaml`. It refuses a
create or update that sets, changes or removes a `Tier`'s `spec.permissions`,
or a delete of a tier that has them, unless the requester may `escalate`
clusterroles. A delete in a namespace that is being deleted isn't checked, so
the namespace controller can empty it. The limits on the rules themselves are in
the `Tier` CRD and hold without it. With the preview
`platformAgent.security.tierIdentity: Enabled`, the chart's own `read` and
`unattended` tiers carry read rules, so whatever applies the chart needs
`escalate` on clusterroles to install, roll back or uninstall it, or to upgrade
it with changed rules.

Another, `kube-agents-helpers-script-paths`, is written in the chart itself
(`templates/helpers-script-paths-admission-policy.yaml`), since what it pins
comes from the chart's values; it has no copy under `k8s-operator/config`. On a
create or update of an `AgentProfile` named `helpers`, it refuses a
`spec.scripts` entry named `sa-role-watch` or `upgrade-readiness-watch` whose
path isn't the one reserved for that script in the worker image, a `spec.scriptsOnly` that isn't `true`, any
`spec.tools` entry (a tools image's `bin/` goes ahead on the script's `PATH`), and a
`spec.harness.image` or `spec.persona.image` outside the repository the chart
renders for the profile (`profiles.helpers.harness.image.repository` and
`profiles.helpers.persona.image.repository`, through `global.imageRegistry`).
Any tag, digest, or both after the repository passes, so an upgrade or a
rollback is admitted. The credential broker gives a run of that script reads no
other task gets, so what runs under the name can't be changed. It checks the
content, not who writes it, since Helm applies the chart's profiles. Other
entries and other profiles pass, and so does a `helpers` profile in another
namespace (the broker serves only its own release's profiles). An update that
leaves `spec` as it was on a profile being deleted passes too, so the
operator's finalizer removal completes the delete of a profile that no longer
matches.

Another, `kube-agents-fleet-audit-shape`, is also written in the chart
(`templates/fleet-audit-admission-policy.yaml`), with no copy under
`k8s-operator/config`. On a create or update of an `AgentProfile` named
`fleet-audit` in the release's namespace, it refuses `spec.parameters` other
than `dry_run` and, optionally, `report_only` (neither required), a
`spec.clusterRef` or `spec.targetShape`, `spec.yieldToPinned`,
`spec.repositoryReads` or `spec.scriptsOnly` set true, any
`spec.tools` or `spec.scripts` entry, a bus topic, a
`spec.identity.serviceAccountName`, a tier other than `read` or `unattended`,
and a `spec.harness.image` or `spec.persona.image` outside the repository the
chart renders for the profile (`profiles.fleetAudit.harness.image.repository`
and `profiles.fleetAudit.persona.image.repository`, through
`global.imageRegistry`), followed by anything but a tag, a digest, or both.
`spec.delegates` may be either value. The operator runs the fleet-audit
built-ins on whatever profile holds that name, so the policy checks the content,
as the helpers one does. It renders whether or not `profiles.fleetAudit.enabled`,
and the profile doesn't depend on it: where admission policies are off, the
profile renders unpinned. An update that leaves `spec` as it was on a profile
being deleted passes.
Like the other admission policies, it checks writes only: a profile edited by
hand before the policy shipped keeps its edits until it is written again. Helm
updates the profile before the policy, so a change of the profile's image
registry or repository (`global.imageRegistry`, or
`profiles.fleetAudit.*.image.repository`) is refused by the policy still in
place. The helpers policy has the same limit (#10606). Tested recovery:

- **Upgrade:** the first `helm upgrade` fails with "the fleet-audit AgentProfile's
  harness image must be in the worker image repository the chart renders for
  it", after it has already updated the policy. Run the same `helm upgrade`
  again; it succeeds. Until then the policy refuses any write to the profile.
- **Rollback across such a change:** `helm rollback` fails the same way, and
  running it again fails too, because Helm compares against the failed
  release. First set the profile's images to the repository the policy now
  names, then run the rollback again:
  `kubectl -n <namespace> patch agentprofile fleet-audit --type merge -p '{"spec":{"harness":{"image":"<the target revision's harness image>"}}}'`
  (and `spec.persona.image` too, if it changed).

Another, `kube-agents-unattended-writes`, is generated from
`k8s-operator/config/admission/unattended-writes-policy.yaml`. It refuses a
create or update of a `PlatformAgent` that adds or changes an entry of
`spec.schedules.unattendedWrites` whose `setBy` is not the requester's user
name, and any change of that list by the web console's ServiceAccount. The
operator uses an entry of the list only when it saw the entry arrive while this
policy and its binding were in the cluster as they ship. After a change of the
policy or of its binding, the operator uses no entry until each one is removed
and set again.

Another, `kube-agents-unattended-writes-record`, is generated from
`k8s-operator/config/admission/unattended-writes-record-policy.yaml`. It refuses
an update or a patch of the status of a `PlatformAgent` that adds, changes or
removes `status.unattendedWrites`, the operator's record of that list, unless
the requester is the operator's ServiceAccount. A status write that leaves the
record as it is passes.

Another, `kube-agents-web-console-cr`, is generated from
`k8s-operator/config/admission/web-console-cr-policy.yaml` and renders where the
web console and its environment page are on. It holds the console's
ServiceAccount to its own annotations and `spec.integration.forges`,
`repositories` and `github` on the PlatformAgent, and refuses any other change it
makes. Inside `forges`, the console may not move an existing forge's credential to
another host or change the account it acts as, add a forge with a credential, add a GitHub forge at a new host, or
change the install's GitHub host. While the `PlatformAgent` has a forge the operator
refuses, the console may not add, remove or reorder forges until an administrator fixes it. The same
holds while two forges of providers other than GitHub declare one host, and there the console
may not change the repositories on those two either.

The templates check `.Capabilities.KubeVersion` as well as this value, so on a
cluster below Kubernetes 1.30 — where the policy API is not yet `v1` — it
renders nothing instead of failing the install. `Chart.yaml` accepts `>=1.29.0-0`,
so that case is inside the supported range and has to work.

Set `admissionPolicy.enabled=false` for a second kube-agents release in a cluster
that already has them: the objects are cluster singletons with fixed names, so
Helm refuses the second install on ownership rather than duplicating them. The
first release's gateway pod policy also holds the second release's gateway,
since it derives the install's name from the requester, but the second release's
operator does not get `A2A_GATEWAY_POD_POLICY`, so features gated on it stay off
there. The first release's `kube-agents-operator-rbac` names the first release's
operator only, so the second release's operator's RBAC writes go unchecked. The
first release's `kube-agents-unattended-writes-record` also names the first
release's operator only: it refuses a change of `status.unattendedWrites` by the
second release's operator, which then uses no entry of
`spec.schedules.unattendedWrites`. The second release ships no
`kube-agents-helpers-script-paths`, so its broker does not serve the
sa-role-watch or upgrade-readiness watch routes.

### Quota preflight

`quotaPreflight.enabled` (default `true`) checks the namespace's `ResourceQuota`
objects before anything is applied, and fails the render with a diagnosis and a
ready-to-run `kubectl patch` rather than letting the install stall later on pod
creation. `--set quotaPreflight.enabled=false` skips it.

What it sums: the chart's own workloads from `values.yaml` — the operator, LiteLLM and
the GitHub minter, each multiplied by its `replicaCount`, Hindsight's two pods, which
have no replica count to multiply, and the pre-delete cleanup hook Job (one pod, when
`platformAgent.cleanupHook.enabled` is true) and the web console (one pod, when
`webConsole.enabled` is true) — plus the pods the operator renders, whose
sizes come from `files/footprint.yaml` because the chart cannot render them itself. The agent
pod is multiplied by `platformAgent.deployment.availability.replicas` (an over-count above one,
since the operator runs the gateway as a single replica whatever the value); the shell sandbox, the
credential proxy and the PersistentVolumeClaims are not, because they do not scale with
it. The credential proxy is counted with `platformAgent.deployment.credentialProxy.resources`
merged over its footprint entry per key, as the operator renders it, so a raised limit is
summed at the raised figure; on GKE Autopilot (a cluster serving the `auto.gke.io` AllowlistedWorkload resource) it is counted at
the operator's Autopilot requests, 2 CPU and 2Gi, with a CPU request the override does not set
held to at most one CPU per GiB of the memory request. A cpu or memory limit set alone below the default
request lowers the counted request to that limit, as the operator does. An override setting only
`limits.ephemeral-storage` is counted
as a request of that size too, because the operator renders no ephemeral-storage request and
the API server defaults it to the limit. A proxy override the operator refuses against the row
the preflight counts (a zero limit, a request above that row's limit) is counted at the row; under
`auto` that is a request set alone between the small row's limit and the fleet row's, which the
CR template admits and the small tier refuses. The shell sandbox is counted the same way with
`platformAgent.harness.experimental.shellSandbox.resources` merged over its footprint entry, the
ephemeral-storage rule included, since the shell declares no ephemeral-storage of its own; an
override the operator refuses (a zero limit, a request above its limit) is counted at the defaults
the operator renders in its place, because the chart does not fail the render on those. Under
`platformAgent.deployment.sizingProfile` `medium` or `fleet` the proxy, the sidecar and the shell
are counted at that row, with each override merged over it; `auto` is counted at the small row it
starts from, and the operator checks the quota itself before each later promotion. A
`PlatformAgent` edited by hand after the install is outside what the chart can see. A replica count of `0` costs nothing, and a `resources` key you have pruned
(`--set litellm.resources.limits=null`) counts as zero rather than failing the render —
though note that if a namespace ResourceQuota restricts that compute resource (such as
`limits.cpu` or `limits.memory`), Kubernetes quota admission requires every container to
declare it (or a `LimitRange` to default it), and will reject the pod if omitted.
The credential broker's exec tier is counted as `platformAgent.deployment.credentialProxy.exec.replicas`
times one replica's footprint (`operatorRenderedPerReplica.credentialProxyExecTier`), and not at
all at `0`. Its cpu, memory and ephemeral storage are fixed: a key in
`platformAgent.deployment.credentialProxy.resources` moves the stateful broker, not the tier. It needs no surge headroom: it rolls with `maxSurge: 0` and `maxUnavailable: 1`, so a
rollout replaces a pod in place and adds none. The check counts the
quota only; whether a node has room for each 2 CPU replica is the scheduler's.
The Teams inbound receiver is counted as one pod (`operatorRenderedPerReplica.teamsInboundReceiver`)
while `platformAgent.integration.teams.inbound.enabled` is set beside `teams.enabled`; its cpu and
memory are fixed in the operator.
The two data claims are counted at `platformAgent.storage.size` when it is set: footprint.yaml
records how many claims follow it (`dataClaims`) and their default size, and each one moves by
the difference, so a raise of 30Gi adds 60Gi to `requests.storage`.
It counts the A2A stack with the rest of the operator's workloads, from the same
footprint.yaml entries: NATS and its 40Gi JetStream claims (`storage.busClaims`, scaled to one
with `platformAgent.harness.tuning.busReplicas: 1`), the two auth callouts, the two capability
verifiers, the console, the A2A gateway, the provisioning Job (counted although it runs to
completion, because the operator runs it again whenever its spec changes and about daily once
its TTL removes it, with the rest of the release standing), and the
`hermes-bridge` container in each agent pod: at the operator's default, or, when `operator.extraEnv`
sets `A2A_BRIDGE_RESOURCES` in any form, at no less than the agent
container's size (a stand-in for an override the chart cannot read), raised per key by any readable figure
in `A2A_BRIDGE_RESOURCES`. `A2A_BRIDGE_EXECUTOR` does not change the count. The chart bounds the operator's reading of those values from above
rather than re-implementing it, so it can over-count; it never fails the render on them.
It also counts the standing pods the operator renders only behind an opt-in operator flag,
listed with their sizes in `files/flagged-pods.yaml` (such as the OKF memory curator when
`A2A_CURATOR` is `true`).
The MCP server and the profile dispatcher both run by default, so they are in `footprint.yaml`,
and switched off (`operator.mcpServer.enabled: false` or `operator.profileDispatcher.enabled: false`)
each is still counted. The profile dispatcher has a ceiling: about 200
AgentProfiles that allow `unattended` under Job mode (the default on Kubernetes 1.30+, where each
carries its Job template in the dispatch config), about 650 at two tiers otherwise. The operator binds
profiles oldest first while the dispatcher's identity and its config both fit, leaves newer ones
unbound (`IdentityReady` reads `DispatcherCeiling`), and the PlatformAgent's `DispatcherCeiling`
condition says so. Adding a tier to an older profile can
leave the newest one out. A flag set in a form the chart cannot read (a `valueFrom`, a non-string value) counts
as on. An operator test holds that file to the operator's own list and sizes. It counts the A2A gateway at two pods, the operator's default under its
election, with one gateway pod of surge room for a rollout, unless `operator.extraEnv` sets
`A2A_GATEWAY_ELECTION` to `false`. It also counts the
scope publisher's Job pod, sized in `files/transient-pods.yaml`, which the operator starts every
15 minutes, one at a time, where the gateway pod admission policy is on (rendered by the chart,
or `A2A_GATEWAY_POD_POLICY` set through `operator.extraEnv`), whatever `platformAgent.scope`
declares. The footprint summary prices that pod as if it ran all month, as it does the
provisioning Job, so it overstates both.
It counts the session pods the gateway spawns on demand at their cap:
`platformAgent.harness.tuning.maxSessions` (10 by default) times one session pod, from
`files/footprint.yaml`'s `operatorRenderedPerReplica.sessionPod` with each key
`platformAgent.harness.tuning.sessionResources` sets laid over it, as the operator resolves
them, and on GKE Autopilot at Autopilot's per-Pod minimums. The refusal says how much of
what it requires is that share. The operator also caps the session pods with
a `ResourceQuota` of its own, sized above the session cap by the pods it runs, the chart's own
pods with the surge pods each one's rollout can add, from its `maxSurge` (which the chart stamps on the
`PlatformAgent` as `kubeagents.x-k8s.io/a2a-quota-chart-pods`; 5 for a CR without it, unless the ConfigMap or workloads below apply)
and a margin of 7. With `platformAgent.enabled=false` the chart renders no `PlatformAgent`, and instead renders
the same count in a ConfigMap, `a2a-quota-chart-pods`, in the release namespace, which the
operator reads for one written by hand there. The operator reads it from its own namespace only. For a
hand-written CR in any other namespace, such as beside a release with `operator.enabled=false` (a CR the
operator's validating webhook, where it is enabled, refuses on create), it counts the chart's
Deployments and StatefulSets there (those labelled `app.kubernetes.io/managed-by: Helm` and
`app.kubernetes.io/part-of: kube-agents`) at their replicas and rollout surge pods, as the chart does. An annotation on
the CR still wins. A count past the cap of 64, unreadable, or missing from the ConfigMap counts 5 instead and records an
`A2AQuotaChartPodsDiscarded` Warning naming it, as does a failed read of the workloads. The operator reads the
ConfigMap and the workloads on each reconcile but doesn't watch them, so a changed count reaches the quota on the next
reconcile, which can be the operator's periodic one.
The one value it will not guess is `hindsight.postgresql.storage`: the schema permits
`null`, a claim sized from it would be counted as zero, so an empty one fails the check
by name.

How it decides. For each quota it compares `hard` against what the release needs, on
install and upgrade alike; on install it also compares `hard - used`. It reads
CPU, memory and ephemeral-storage (requests and limits), `pods` (`count/pods`),
`persistentvolumeclaims` (`count/persistentvolumeclaims`) and `requests.storage`; other
keys, including `services`, `secrets` and other `count/<resource>` entries, are not
modelled and are skipped rather than guessed at. **Scoped quotas are skipped entirely** —
a quota with `scopes` or a `scopeSelector` applies to a subset of pods the template cannot
identify, so comparing the whole release against it would be wrong either way. So is a quota
a `PlatformAgent` owns: the operator's session-pod quota (`pods` of `maxSessions`
plus a headroom), which it puts back on every reconcile, so a printed patch would not stick;
raise `spec.harness.tuning.maxSessions` instead. Every quota
that falls short is reported in one failure, so a namespace with two of them takes one
patch rather than two rounds.

Two carve-outs in that comparison, both to stop it refusing an install that would have
worked:

- **`hard - used` is not applied on upgrade**, because the release's own pods are already
  counted in `used` and subtracting them again refuses every upgrade of a release that
  exactly fits. The cost is that a neighbouring workload's usage is in `used` too and
  cannot be told apart from the release's own, so in a shared namespace an upgrade is
  checked against `hard` alone.
- **`hard - used` is not applied to claims** — `persistentvolumeclaims` and
  `requests.storage` — on install either. The shell sandbox's StatefulSet sets
  `persistentVolumeClaimRetentionPolicy` to `Retain`, so its claims outlive
  `helm uninstall` and show up in `used` on the next install, to be reused by name rather
  than created again. `hard` still has to fit the release, which is what catches a quota
  genuinely too small for it.

The patch it prints raises `hard` to what the release needs plus one rollout surge Pod —
adding `used` on install for compute and pod quotas, where `used` is somebody else's, and
not on upgrade or for claim-shaped keys, where `used` already holds the release's own
running pods or retained PVCs. Claim counts and `requests.storage` get no surge allowance,
because a surge Pod mounts the existing claim rather than creating one. The surge Pod it
sizes for is the largest one in the release that a rollout actually creates: rollouts are
per-workload, so room for one at a time is enough. The shell sandbox's StatefulSet, the default/`Recreate` credential proxy, and the pre-delete cleanup Job do not surge in chart preflight, and neither does the agent pod at the default
`platformAgent.deployment.availability.replicas` of one, where the operator rolls the
gateway Deployment with `strategy: Recreate`. The check counts an agent-pod surge from two
replicas up, which the operator no longer renders: it runs the gateway as a single replica
under `Recreate` at any value, so that surge is an over-count.

**Where it is silent, and where it is not.** The check needs a cluster to query, so it
does nothing under `helm template` and nothing in a namespace with no ResourceQuota — a
clean render in either case is not evidence that a quota fits. Its sum still runs there: the
footprint summary below calls the same template on every render while `quotaPreflight.enabled`
is on, so an input the sum refuses (an empty `hindsight.postgresql.storage`, a quantity it
cannot parse, a damaged `footprint.yaml`, `flagged-pods.yaml` or `transient-pods.yaml`) stops a quota-less render and `helm template` too,
and `--set quotaPreflight.enabled=false` lifts the summary with the check.

It reads ResourceQuota and nothing else, so a `LimitRange` in the namespace is invisible
to it. A LimitRange with a per-container `max`, or a `default` that rewrites what the pods
request, rejects or resizes them at admission no matter how much quota is free — the same
stall, from an object this check never looks at. Check it separately with
`kubectl describe limitrange -n <release-namespace>`.

Conversely, a ResourceQuota that restricts compute resources (`requests.cpu`, `limits.cpu`,
`requests.memory`, `limits.memory`, `requests.ephemeral-storage`, `limits.ephemeral-storage`)
requires every container in the namespace to declare that request or limit unless a
`LimitRange` provides a default. LiteLLM, Hindsight's Postgres and the cleanup Job declare an
ephemeral-storage request and an equal limit by default (each emptyDir's sizeLimit plus its
logs), as do the a2a session pods; the operator, the minter and the Hindsight API do not, nor
do several operator containers (such as the shell sandbox, dashboard, and agent container),
and pruning a workload's requests leaves it without them; the preflight checks total headroom against what is declared, not whether every
individual container declares every resource the quota constrains. A namespace quota constraining
ephemeral storage therefore additionally requires a `LimitRange` defaulting it, or the API
server will reject pod creation.

It does need `get`/`list` on `resourcequotas` in the release namespace. Helm's `lookup`
returns nothing for a NotFound and raises a template error for everything else, so an
identity without that permission gets `error calling lookup: resourcequotas is
forbidden` and no install rather than a quiet pass. Grant the permission, or install with
`--set quotaPreflight.enabled=false`.

#### Footprint summary and modeled cost

The install notes end with what the release asks of the cluster and what that costs at list
price: the total pod CPU and memory requests, the pod count, and the persistent storage over
its claims, summed exactly as the preflight above sums them (`kube-agents.footprintSummary`
in `_helpers.tpl` calls the same template), then a monthly figure modeled from us-central1
GKE Autopilot list prices: the `kube-agents.footprintPrice*` defines in `_helpers.tpl` pin the
rate per vCPU-hour and per GiB-hour of memory, applied over the `footprintHoursPerMonth`
billing month, and the rate per GiB-month of balanced persistent disk, with the
`footprintClusterFeePerMonth` GKE cluster fee on its own line because it is per cluster rather
than per release. The block is labelled `(modeled from us-central1 list prices, excluding LLM
tokens)`: the rates are pinned in the chart, not looked up, and are applied to the declared
requests, so model tokens, Autopilot's per-Pod minimums and request rounding, ephemeral-storage
requests, node overheads and anything outside the release are not in it, and on a Standard
cluster the bill is the node pools, which pod requests do not price. Helm prints the notes
after an install or upgrade, and on `helm install --dry-run` without applying (`helm template`
renders no notes). `install.sh` applies through Terraform, which shows no notes, so it renders
the same template in its pre-flight summary and prints the figures the notes carry, for the
values its generator writes, telling the render the cluster serves the `auto.gke.io`
AllowlistedWorkload resource unless the generated `cluster_mode` is `standard`, so the
credential proxy is counted at the operator's Autopilot requests there as the notes count it
on the cluster; `helm get notes kube-agents -n <namespace>` prints them after the
apply. It follows
`quotaPreflight.enabled`, because it shares the preflight's arithmetic and the preflight's
refusals name that switch as the way round them, but not the preflight's quota gate: it sums
on every render, a namespace with no ResourceQuota and `helm template` included, so the
refusals the preflight section lists apply wherever the summary prints. Its figures
and cost are the standing release; it prints the session pods' share at the cap on a line
of its own, as the
[install prerequisites](../../docs/site/src/content/docs/install/prerequisites.md) do.

#### Upgrade notes: operator memory floor

`operator.resources.limits.memory` has a floor at its default, 512Mi, and the chart fails the
render on a smaller limit, naming the key; the preflight, which sums that block, runs the same
check first, and both skip it when `operator.enabled` is false. Releases up to 0.16.0 shipped
the Kubebuilder scaffold's 128Mi, and `helm upgrade --reuse-values` renders a new chart against
the old release's values, defaults included, so an install upgraded that way kept 128Mi and the
operator was OOM-killed as its cache filled. A hand-run upgrade from such a release uses
`--reset-then-reuse-values` (Helm 3.14+), which takes the new defaults and keeps the release's
own overrides; `upgrade.sh` resets the values the same way, so it never meets the floor on the
old defaults. An explicit limit under 512Mi, in a values file or `extra_helm_values`, fails on
every path: raise it to 512Mi or more, or drop the key. The operator reads whatever limit is
rendered through the Downward API and sets its Go soft memory limit to nine tenths of it, so a
larger cluster raises this one value. On GKE Autopilot the floor still applies. A cluster without
bursting sets the limits equal to the requests, so the manager runs under its memory request, 256Mi
by default, and `operator.resources.requests.memory` is the value to raise there; where Autopilot
also raises the Pod to its per-Pod minimums, 250m CPU and 512 MiB, the manager runs under 512Mi
and the admitted pod differs from the rendered manifest. Either way the manager reads the admitted
limit. A cluster with bursting admits the manifest as rendered.

### Optional AgentProfiles (`profiles.tse`, `profiles.cluster`, `profiles.fleetAudit`, `profiles.helpers`, `profiles.helpersCluster`)

`profiles.tse.enabled` (default `false`) renders the optional `AgentProfile/tse`
(GKE Support Agent — Customer-Side Technical Solutions Engineer)
(`templates/profiles.yaml`, gated on both `platformAgent.enabled` and
`profiles.tse.enabled`), with `profiles.tse.{description,persona.image,harness,bus,lifecycle,concurrency,resources}`
controlling its `AgentProfile` spec. Its persona is the `persona-tse` image,
built from `agents/tse/persona`, which a profile worker pod mounts at
`/persona`; like the cluster profile below, it takes its target per task through
the `project`, `cluster` and `location` parameters, fixed in the persona's
order. When bound, the operator also passes
`KUBE_AGENTS_ENABLED_PROFILES=tse` to the gateway Deployment so the entrypoint
scaffolds the Hermes profile `/opt/data/profiles/tse` from `/opt/tse-template`
on startup; that profile does not use the persona image.

`profiles.cluster.enabled` (default `false`) renders `AgentProfile/cluster`, the
generic cluster agent: one profile for every cluster in scope, with the
target named per task by the `project`, `cluster` and `location` parameters.
Its persona is the `persona-cluster` image, built from `agents/cluster/persona`,
and its harness is `a2a-worker`. `profiles.cluster.{description,persona.image,harness,allowedTiers,lifecycle,concurrency,resources}`
control its spec. The parameters are fixed to the persona's own, in its order.
Nothing compares the two lists at run time, so the chart holds them equal.
Enabled, it gets its ServiceAccounts, bus identity and agent card, and the
profile dispatcher, on by default, runs its warm worker pool and its
unattended Jobs. A cluster that needs its own
persona or tier gets a second `AgentProfile` with `clusterRef` set (`k8s-operator/examples/agentprofile-cluster.yaml`).
The chart sets `yieldToPinned: true` on `cluster`, so that second profile receives
the cluster's tasks; a specialist such as `tse` keeps the tasks addressed to it.

`profiles.fleetAudit.enabled` (default `false`) renders `AgentProfile/fleet-audit`,
the parent of the install's fleet-wide scheduled audits and of onboarding's first
inventory. It takes no target: it reads no cluster itself, and each cluster's
checks run as a delegated `cluster` task. Its one parameter, `dry_run`, marks a
shadow run. Its persona is the `persona-fleet-audit`
image, built from `agents/fleet-audit/persona`, and its report scripts are in the
`a2a-worker` image under `/opt/kube-agents/scripts/fleet-audit`. `profiles.fleetAudit.{description,persona.image,harness,allowedTiers,delegates,lifecycle,concurrency,resources}`
control its spec. Its one tier is `unattended`, the tier a scheduled audit runs
at. It has no `read` tier until its persona can do an on-demand run, since a
`read` tier would make it a delegate target of every chat session. With it
enabled and the operator's schedules on, the operator runs the
`compliance-audit-canary` and `ai-security-audit-canary` built-ins on it daily and the
`fleet-consistency-drift-canary` and `upgrade-retrospective-canary` built-ins
weekly, shadow runs that keep their reports in the report store (and the
retrospective its ledger and guards) and post nothing. Its children go to the `cluster` profile,
which must list `unattended` for a scheduled run's children. With admission
policies on (Kubernetes 1.30 or later), the `kube-agents-fleet-audit-shape`
admission policy holds an `AgentProfile/fleet-audit` in the release's namespace
to that shape, whether or not the profile is enabled; with them off the profile
still renders, unpinned.

`profiles.helpers.enabled` (default `false`) renders `AgentProfile/helpers`, which
runs the install's deterministic helper scripts as script-run tasks: each task
runs one script from the profile's `spec.scripts` allowlist, with no model turn.
Its allowlist is the chart's, not a value: each entry is a ported Hermes job's
script, which a built-in schedule runs. The first is `feedback-prompt`, run by
the `feedback-prompt-canary` built-in at 13:00 UTC daily, a shadow run of the
feedback request that records its decision in the report store and posts
nothing. The second is `memory-dream`, run hourly by the `memory-dream-canary`
built-in, a shadow run of the decision-memory dream pass that records which
managed repository a live run would dream for, and runs no curator command.
`sa-role-watch` is at the path the worker image puts that script (the
`kube-agents-helpers-script-paths` admission policy pins it); no schedule runs
it yet. Its persona is the `persona-helpers`
image, built from `agents/helpers/persona`, which grants no tools and has no
skills. It takes no target cluster; its parameters are the persona's fixed
set of non-target inputs helper schedules pass (`dry_run`, `namespace`,
`management_project`, `min_age_minutes`, leeway-watch's thresholds, and
feedback-prompt's `installed_at`, `enabled` and `delay`, and memory-dream's
`interval_hours`), all optional. `profiles.helpers.{description,persona.image,harness,allowedTiers,lifecycle,concurrency,resources}`
control its spec. Its one tier is `unattended`, the tier a helper schedule runs
at. It always sets `scriptsOnly`, which isn't a value: the gateway refuses a
prompt task on it (a chat turn, a model child, a schedule's prompt run).
Enabling it needs this chart's `AgentProfile` CRD. `helm upgrade` doesn't apply
`crds/`, so on an install whose CRD predates `scriptsOnly`, `helm upgrade` and
`helm install` fail at render until you apply them (`upgrade.sh` does).
`helm template` can't read the installed CRD, so a tool that renders with it
gets no such check: apply `crds/` first there too.

`profiles.helpersCluster.enabled` (default `false`) renders
`AgentProfile/helpers-cluster`, the cluster-target sibling of `helpers`. It runs
the install's deterministic helper scripts that read one target cluster, as
script-run tasks. It is meant for a helper that reads every cluster in scope, as
one task per cluster, each confined to the cluster it names; nothing sends it
those tasks yet. Its parameters are that
target, `project`, `cluster` and `location`, all required. Its tiers are
`read` and `unattended`, and `spec.scriptsOnly` is always set; none is a value.
So the gateway refuses a prompt task sent to it, and no chat session sees it as
a delegate target. `unattended` is what lets a scheduled run hand it a child,
and the AgentProfile CRD refuses that tier on `helpers` or `helpers-cluster`
without `spec.scriptsOnly`. It can't run anything yet: it ships with an empty allowlist. At `read`
the dispatcher runs only a script child, in Job mode, on a cluster target
(#8282), and nothing sends this profile one yet. As a `scriptsOnly` profile it gets no warm pool. Its
persona is the `persona-helpers-cluster` image, built from
`agents/helpers-cluster/persona`, which grants no tools and has no skills.
`profiles.helpersCluster.{description,persona.image,harness,lifecycle,concurrency,resources}`
control the rest of its spec. A tool image mounted on this profile alone assumes
every task on it is a helper script run.

`profiles.projectPlanner.enabled` (default `false`) renders
`AgentProfile/project-planner`, which answers questions about the install's own
history: is anyone already on this, what happened last time, who owns it. It
reads the managed repositories' issues and pull requests and the reviewed
records in the GitOps repository, cites what it finds, and reads no cluster.
Its persona is the `persona-project-planner` image, built from
`agents/project-planner/persona`.
`profiles.projectPlanner.{description,persona.image,harness,allowedTiers,repositoryReads,lifecycle,concurrency,resources}`
control its spec. Its default tier is `read`, so it is a delegate target of chat
sessions. `repositoryReads: true` gives its `read` tasks a credential for the
version-control read verbs alone, and never a write. Set to `false`, the
planner can read no repository and says so, as it does on a task at any
other tier. The rendered field needs the
current AgentProfile CRD: `helm upgrade` does not apply `crds/`, so the chart
refuses to render it over an older CRD.

`profiles.custom` is a list of profiles of your own, rendered when
`platformAgent.enabled` is set, like the built-ins. Each entry renders one
`AgentProfile` named by its `name`. It takes `name`, `description` and
`persona.image`, and optionally `harness.{image,model,maxTurns}`, `allowedTiers` (`read`,
`unattended` or both; `read` by default), `parameters`, `lifecycle`,
`concurrency` and `resources`; `values.yaml` shows the defaults.

```yaml
profiles:
  custom:
    - name: finops
      description: Answers cost questions from billing and usage data.
      persona:
        image: registry.example/personas/finops:1.0
```

`persona.image` is your image's full reference, with a tag or a digest (a bare
repository is refused), and is used as written: `global.imageRegistry` does not rewrite it, since a mirror
holds the chart's images and not yours. `harness.image` is the chart's worker,
as `{repository, tag}`, and follows the mirror and the chart's tag.
`parameters` repeats the list the persona image declares, in its order.
Nothing compares the profile's list with the persona's, so keep them the same.

The list takes up to 32 entries. A name is a lowercase DNS label of at most 44 characters, listed once, and not
`tse`, `cluster`, `fleet-audit`, `helpers`, `helpers-cluster`, `project-planner`, `platform` or `session`. An entry takes no
other field of the spec, such as a ServiceAccount of its own, topic grants,
tools, scripts, a `clusterRef`, a worker `type` or a tier that is a `Tier`
resource; a profile that needs one is an `AgentProfile` manifest applied
beside the release (`k8s-operator/examples/`).

## Uninstalling

```bash
helm uninstall kube-agents -n kubeagents-system
```

The `PlatformAgent` and `AgentProfile` resources carry finalizers that only the
operator can clear, and Helm deletes the CRs and the operator in the same pass —
so nothing would be left to clear them, the CRs would strand, and the namespace
would hang in `Terminating`. `platformAgent.cleanupHook` (on by default)
prevents that with a `pre-delete` hook that deletes all `AgentProfile` CRs first
(while the `PlatformAgent` and NATS bus are still running so tombstone cards are
published), then deletes the `PlatformAgent` CR and waits for the finalizers
while the operator is still running. The hook pod carries
`cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` and its Job retries
twice, so a scale-down of the node the agent just left does not abort the
uninstall; the retries run inside the same `activeDeadlineSeconds`, and a retry
that cannot finish by then still fails the hook.

The hook runs `kubectl` from this release's own `a2a-worker` image, which has
`kubectl` and a shell. The operator image is distroless and carries no client,
and the hook needs a shell: it is best-effort on purpose, exiting 0 (`|| true`)
even when the wait times out, since a failed `pre-delete` hook aborts the entire
uninstall — worse than the stranded CR it prevents. The image is the
`a2a-worker` the operator resolves for session pods. In the common case that is
the operator image's reference with the trailing name swapped for `a2a-worker`:
under `global.imageRegistry`, or beside `operator.image.repository`, at
`operator.image.tag`, else the chart's `appVersion`. A mirrored install already
holds it, and the hook's `kubectl` moves with the release. Like the other
first-party images it is built for `linux/amd64` only, where the earlier image
also had an `arm64` build; the hook pod needs an `amd64` node.

`A2A_WORKER_IMAGE`, `OPERATOR_IMAGE` and `PLATFORM_AGENT_IMAGE` in
`operator.extraEnv` change the hook's image as they change the operator's
answer; [the helper's notes](docs/helpers.md#kube-agentscleanuphookimage) give
the order. An entry that takes `A2A_WORKER_IMAGE`, `OPERATOR_IMAGE` or
`PLATFORM_AGENT_IMAGE` from `valueFrom` has no value the chart can read: set
`platformAgent.cleanupHook.image` on such an install.

Set `platformAgent.cleanupHook.image.repository` and `.tag`, both, to run the
hook on another image; any image with `kubectl` and `/bin/sh` works. That image
is third-party: it follows `global.thirdPartyImageRegistry`, and a mirrored
install has to copy it to `<prefix>/<trailing name>:<tag>` itself. A values file
that still names `docker.io/alpine/k8s` and its tag, the default of earlier
releases, keeps that image, and so does a `helm upgrade --reuse-values` from one
of them: drop both keys to take the release image. One key without the other
fails the render, because a tag alone was a tag of the earlier default image.

> **Breaking:** `platformAgent.cleanupHook.image` was a single string
> (`<repository>:<tag>`) and is now a `{repository, tag}` map, because the
> registry rewrite needs the two halves separately. A values file that still
> sets the string form fails the schema check rather than installing something
> wrong. Split it, or drop the key to take the chart default:
>
> ```yaml
> platformAgent:
>   cleanupHook:
>     image:
>       repository: <repository> # was: image: <repository>:<tag>
>       tag: "<tag>"
> ```

With `platformAgent.cleanupHook.enabled=false`, the ordering is yours to keep:

```bash
kubectl delete agentprofile --all -n kubeagents-system --ignore-not-found --wait
kubectl delete platformagent platform-agent -n kubeagents-system --wait
helm uninstall kube-agents -n kubeagents-system
```

## Notes

- **The release record has a size budget.** Helm stores each revision of the
  release in a Secret, and Kubernetes refuses one over 1 MiB, so an upgrade
  whose record passes that fails and leaves the release on its previous
  revision. `make chart-release-size` computes the record offline, as
  Helm stores it, with the two default-off settings that render the most turned on, and CI fails it
  above a threshold that leaves room for an install's own values. This README
  and `examples/` are left out of the packaged chart (`.helmignore`) for the
  same reason, so `helm show readme` on the published chart prints nothing;
  read them here. The developer notes for `templates/_helpers.tpl` are kept out of the
  package the same way, in [docs/helpers.md](docs/helpers.md), one section per define.

- **Admission webhooks are off by default** (`operator.webhooks.enabled=false`)
  and the chart renders the full wiring when you turn them on: the webhook
  Service, a self-signed `Issuer` and `Certificate`, both
  `*WebhookConfiguration`s with cert-manager's `inject-ca-from` annotation, and
  the manager's cert mount on `:10250`. Left off, the webhooks' validation,
  defaulting, and delete-protection don't apply (CRD-level CEL validation and
  OpenAPI defaulting still do).

  They are off by default only because they need **cert-manager** and the chart
  cannot install it for you — a default-on chart would fail at apply time on
  every cluster without the CRDs. Install cert-manager, then:

  ```bash
  helm upgrade kube-agents … --set operator.webhooks.enabled=true
  ```

  `terraform/examples/full-install` does both in one apply.

  Two behaviours worth knowing before you enable them:
  - **`failurePolicy` defaults to `Ignore`, where the kustomize path uses
    `Fail`.** Helm applies the webhook configurations before both the
    `Certificate` and the `PlatformAgent` CR, so under `Fail` the API server
    rejects this chart's own CR on a fresh install and the release never
    completes. The chart refuses that combination at render time rather than
    letting you discover it half-applied. `Fail` is available and correct once
    the operator is serving — set it on a later upgrade, or on a release
    installed with `platformAgent.enabled=false`.
  - **The configurations are cluster-scoped and match every namespace**, as
    they do under kustomize, because the manager reconciles PlatformAgents
    cluster-wide. Two releases with webhooks on therefore both intercept every
    PlatformAgent in the cluster; under `Fail` an outage of either one blocks
    writes for both. Run webhooks from one release.
  - **`operator.rollingUpdate.maxUnavailable` defaults to `0`** to hold the
    existing operator Pod until the replacement passes readiness checks on
    `:10250`, preventing admission webhook outages during upgrades when
    `failurePolicy` is `Fail`. Setting it to `1` replaces in place under a tight
    `ResourceQuota`, but PlatformAgent writes will be rejected (under `Fail`) or
    unvalidated (under `Ignore`) until the new Pod is ready.

- **CRDs** live in `crds/` and are installed by Helm on first install but never
  upgraded (a Helm limitation) — apply `k8s-operator/config/crd/bases/`
  manually when upgrading across CRD changes. From a release before 0.32.0, set
  `spec.mode` first, as
  [Moving to the A2A stack](https://kubeagents.dev/install/upgrade/#moving-to-the-a2a-stack)
  says. Automating this (pre-upgrade hook) is deliberate follow-up scope; it
  first matters when upgrading between two published releases.
- The CRD, RBAC and admission-policy manifests under this chart are generated
  copies of `k8s-operator/config/` — edit the source and run `make chart-sync`
  (CI enforces this via `make chart-check`). `make chart-check` also renders
  `templates/operator-webhooks.yaml`, which is hand-maintained, and fails when
  its webhooks or Service `targetPort` differ from `k8s-operator/config/webhook`
  (`hack/check_chart_webhooks.py`); fix that one by editing the template. It
  also renders the chart across its feature-toggle value sets and fails if any
  rendered YAML document repeats a mapping key
  (`tests/test_chart_no_duplicate_keys.py`). The same test holds the default
  render still: `tests/testdata/chart_default_render_digests.txt` records one
  digest per document of a default install, and a value that is off by default
  must render the same unset. A change meant to alter the default render
  regenerates the record with
  `UPDATE_CHART_DEFAULT_RENDER=1 python3 -m unittest discover -s tests -p 'test_chart_no_duplicate_keys.py'`.
- `files/flagged-pods.yaml` is hand-kept: the pods the operator renders only behind an
  operator flag, which no golden renders. `TestTheChartCountsEveryFlaggedPod`
  (`k8s-operator/internal/controller`) fails when it and the operator's `a2aFlaggedPods`
  differ, so edit both together.
- `files/transient-pods.yaml` is hand-kept too: the scope publisher's Job pod, which runs on a
  schedule and which no golden declares a scope for. `TestTheChartCountsTheScopePublishersJobPod`
  holds its size, its one-at-a-time count and its scope fields to the operator.
- `files/footprint.yaml` is generated too, but from a different source: it is summed from
  the operator's **golden manifests**
  (`k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml`, and `platformagent-exec-1.yaml` for the exec tier's per-replica entry),
  not from `k8s-operator/config/` and not from a live render. Changing the operator's
  resources therefore takes two steps in order — re-bless the goldens
  (`cd k8s-operator && go test ./internal/testing/... -update`), then `make chart-sync`.
  Running `chart-sync` first regenerates the old numbers from the stale golden. The
  package matters: the goldens are written by `internal/testing/golden_test.go`, and
  `./internal/controller/...` has an unrelated `-update` flag of its own, so pointing the
  command there exits 0 without touching them.

See [docs/site/src/content/docs/deploy/release-versioning.md](../../docs/site/src/content/docs/deploy/release-versioning.md) for versioning rules.

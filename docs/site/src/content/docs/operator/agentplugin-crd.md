---
title: AgentPlugin CRD
description: Custom resource for injecting OCI packaged plugins, skills, environment variables, and allowed configuration overrides into PlatformAgent workloads.
sidebar:
  order: 2
---

The `AgentPlugin` custom resource declares external plugin extensions (skills, tools, prompt overrides, secret environment variables, and configuration) for `PlatformAgent` workloads.

- **API group / version**: `kubeagents.x-k8s.io/v1alpha1`
- **Kind**: `AgentPlugin`
- **Short Name**: `ap`
- **Source**: [`k8s-operator/api/v1alpha1/agentplugin_types.go`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/api/v1alpha1/agentplugin_types.go)
- **Sample**: [`k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentplugins.yaml`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentplugins.yaml)

## Specification

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentPlugin
metadata:
  # Must match ^[a-z][a-z0-9]*$ (max 56 chars): the name is both the mount
  # directory and the module identifier Hermes imports.
  name: stockouthandler
  namespace: kubeagents-system
spec:
  agentRef: "platform-agent"
  image: "us-docker.pkg.dev/my-project/plugins/stockouthandler:v1.0.0"
  imagePullPolicy: IfNotPresent
  env:
    - name: SLACK_API_TOKEN
      valueFrom:
        secretKeyRef:
          name: slack-secrets
          key: api-token
  config: |
    platform_toolsets:
      google_chat:
        - stockout
```

### Key Fields

[AgentPlugin fields](/operator/agentplugin-fields/) lists every `spec` and `status` field with its type, default and constraints, generated from the Go API types. `agentRef` is required and names the one `PlatformAgent` the plugin reaches; a name that matches no `PlatformAgent` in the namespace leaves the plugin applied nowhere, reported as `AgentNotFound` below.

## Architecture & How It Works

1. **Naming**:
   `metadata.name` must match `^[a-z][a-z0-9]*$` and be at most 56 characters, enforced by a CEL rule on the CRD. The name is used three ways: as the mount directory, as the entry in `plugins.enabled`, and as the module identifier Hermes imports. Hyphens, dots, underscores, and uppercase are therefore rejected up front rather than failing later at mount or import time.
2. **OCI Image Volume Mounting**:
   Plugin assets packaged in OCI container images are mounted using Kubernetes OCI Image Volumes (`corev1.ImageVolumeSource`) at `$PLATFORM_AGENT_HOME/plugins/<plugin-name>` (e.g., `/opt/data/plugins/<plugin-name>`) via a volume named `plugin-<plugin-name>`. With `targetProfile` set, the image is mounted at `/opt/agent-plugins/<profile>/<plugin-name>` — outside the data PVC — and the entrypoint links it into `$PLATFORM_AGENT_HOME/profiles/<profile>/plugins/<plugin-name>`, where Hermes resolves a profile's plugins from. The mount and the link both belong to the gateway container: sidecars built from the same image share the data PVC but not the plugin volumes, so the entrypoint's setup runs only there.

   The indirection is not cosmetic. The kubelet creates a volume's mount point before the container entrypoint runs, so mounting into `profiles/<profile>/` would create that directory on the PVC ahead of the profile's own scaffold. A directory is what every "is this profile built?" check reads. A fresh volume would come up with a profile that was never registered with Hermes and never received its skills, and because the directory persists, no later restart would repair it. Staging outside the PVC and linking in keeps the kubelet out of the profile tree.

   A volume the PlatformAgent itself declares under the plugin's volume name, `plugin-<plugin-name>`, on `spec.deployment.extraVolumes` or `sidecarVolumes`, is left out of the agent Pod along with every mount naming it, and the agent reports it in `VolumesDropped`. The plugin keeps its volume. So a running agent whose own `plugin-<name>` volume later meets an attached plugin `<name>` restarts without that volume, and `VolumesDropped` names it. A storage on `spec.deployment.storages` whose volume, its name with `-vol` appended, is the plugin's volume name is left out of the Pod the same way, and its claim is still created.

3. **Plugin Auto-Registration**:
   The operator automatically appends `metadata.name` to Hermes `config.yaml` under `plugins.enabled`. Names that collide with a built-in Hermes plugin after separators are stripped (for example `sessionstore` against the built-in `session_store`) are refused, and the plugin is marked `Degraded` with `Reason: DuplicatePluginName`.
4. **Profile Targeting**:
   A Hermes plugin is only usable by the profile it is installed in — the profile's load is what runs the plugin's `register(ctx)` hook, and hooks such as `ctx.register_skill()` are what make its skills resolvable. Mounting alone is not enough: a plugin absent from that profile's `plugins.enabled` is inert. So the operator emits one config overlay per profile into the same ConfigMap, as `profile-<profile>.overlay.yaml`, carrying the `plugins.enabled` entry plus the plugin's allowlisted `spec.config` subtrees. The entrypoint merges each overlay into `profiles/<profile>/config.yaml` at startup, after the image force-sync that would otherwise overwrite it.

   A plugin with no `targetProfile` belongs to the default profile and takes the same route, through `profile-default.overlay.yaml`, merged into `$HERMES_HOME/config.yaml`; its `platforms` subtree additionally reaches the pod-wide managed scope. Spelling that out as `targetProfile: default` is rejected by a CEL rule: the default profile's home is the agent home root rather than a directory under `profiles/`, so targeting it by name would mount the plugin where nothing reads it. Mount and enablement are always written together — for any profile name, `cluster-<...>` included — so a plugin cannot be present but inert.

   The operator renders an overlay rather than the whole profile config on purpose — see [how config reaches each profile](/operator/platformagent-crd/#how-config-reaches-each-profile), which is canonical on the delivery mechanism, its ordering constraint, and its merge semantics.

   A plugin targeting a profile is **not** enabled on the default profile. The operator cannot verify the profile exists, because profiles are scaffolded at pod startup rather than by the operator; a name matching no profile yields a plugin that never loads, and the entrypoint logs a warning naming the missing profile. A `cluster-<...>` name is reported as a note instead of a warning: those profiles appear when their cluster is onboarded, and that profile links and enables the plugin as it is scaffolded.

5. **Config Subtree Allowlisting**:
   `spec.config` overrides are restricted to the top-level subtrees `approvals`, `platforms`, and `platform_toolsets`. Any other key (such as `agent`, `leader_election`, or `logging`) is dropped and logged as an error by the operator. Within an allowlisted subtree, list values are unioned with the operator's own entries rather than replacing them. Allowlisting scopes which `spec.config` keys reach the profile; the [AgentPlugin trust boundary](/reference/security-and-iam/#change-control--safety) says what it does and does not prevent.

## Shipped plugins

The plugins that ship in the repository live under [`agentplugins/`](https://github.com/gke-labs/kube-agents/tree/main/agentplugins), each a Helm chart that creates an `AgentPlugin` plus the OCI image it mounts:

- [`pubsub-platform`](https://github.com/gke-labs/kube-agents/tree/main/agentplugins/pubsub-platform) — a Pub/Sub ingress adapter that pulls filtered Cloud Logging alerts from a subscription, deduplicates them, and turns what survives into agent work.
- [`gke-stockout-investigator`](https://github.com/gke-labs/kube-agents/tree/main/agentplugins/gke-stockout-investigator) — a skill, installed into the `platform` profile, that diagnoses GKE scale-up failures and proposes a GitOps remediation pull request (or posts a chat diagnostic report when no GitOps repository is configured). Its alerts arrive through the adapter.

`install.sh --enable-pubsub-platform --enable-stockout-investigator` (`enable_pubsub_platform` and `enable_stockout_investigator` in `terraform.tfvars` on the Terraform + Helm method) has the chart render both resources and Terraform create the Pub/Sub topic, subscription and logging sink. Each plugin's README covers its standalone developer install.

To give the agent the tools of a remote MCP server that kube-agents does not ship, see [Custom MCP server with an AgentPlugin](/operator/agentplugin-custom-mcp/).

## Requirements & Compatibility Gating

- **Kubernetes Version & Staging Fallback**: Native `ImageVolumeSource` support requires **Kubernetes 1.35+** (where the feature gate is enabled by default; it is beta but off by default in 1.33 and 1.34). On clusters where OCI image volumes are unsupported or restricted (such as GKE Autopilot where Warden blocks `ImageVolumeSource`, or GKE Standard < 1.35), the operator automatically falls back to init container staging. An `emptyDir` volume is mounted and a `stage-<plugin>` init container extracts the plugin files into it. The plugin status is updated to `Phase: Ready` with condition `Reason: Applied` and a message noting that the plugin was staged via init container.
- **Staging Container Names**: Where plugins are staged, a PlatformAgent init container or sidecar named `stage-<plugin>` for an attached plugin is left out of the agent Pod, and `ContainersDropped` on the PlatformAgent names it. A failure of such a container is not reported on the plugin.
- **No shell needed in a plugin image**: On clusters using init container staging (GKE Autopilot or Kubernetes < 1.35), the copy into the plugin's volume runs a static copier the operator supplies. A first init container, `kube-agents-stager`, installs it from the operator's own image (pinned by digest), and each staging container runs it. So a plugin image without a shell (`FROM scratch`, `distroless/static`) stages too. The agent's namespace must be able to pull the operator image. If the operator can't read its own image digest at startup, it stages with a `/bin/sh` script as before, and then a plugin image needs a shell (for example, `busybox:musl` or `alpine`).
- **The operator image in the profile namespace**: profile worker pods that stage a persona or tools image run the same `kube-agents-stager` container in the profile namespace (`<agent-namespace>-profiles`). The operator sets no `imagePullSecrets` on them, so a private registry needs a pull credential on the nodes or on the ServiceAccounts of that namespace.
- **Built-in plugin base**: built-in plugins, like the persona images, are built on `gcr.io/distroless/static:nonroot` and hold files only. They need the copier above where they are staged, so an operator that stages with the `/bin/sh` script can't stage them.
- **Fail-closed capability probe**: The operator resolves the cluster's ImageVolume capability once, from the API server version. If that probe fails or the version cannot be parsed, image volumes are treated as **unsupported** and the operator safely falls back to init container staging.
- **Annotation Override**: Image volume support can be explicitly toggled via the `kubeagents.x-k8s.io/enable-image-volumes="true"|"false"` annotation on the `PlatformAgent` resource. Setting `"false"` forces init container staging; setting `"true"` opts into native `ImageVolumeSource` (useful on 1.33 or 1.34 clusters with the feature gate enabled).
- **Decoupled Dependency**: The operator reconciles `PlatformAgent` workloads gracefully even if the `AgentPlugin` CRD is not installed on the cluster.
- **Restart the operator after installing the CRD**: the `AgentPlugin` watch is registered at operator startup only. If the CRD is installed into a running cluster afterwards, restart the controller manager so it picks the watch up.
- **Plugin changes restart the agent**: adding, changing, or removing an `AgentPlugin` alters the agent's `config.yaml` and pod spec, so the agent pod is rolled. Hermes loads plugins at startup and does not hot-reload them.
- **A bad plugin image takes the agent down**: the plugin volume (or staging init container) lives in the agent's pod spec. An image that cannot be pulled keeps the whole agent pod from starting, not just that plugin from loading. Prefer immutable digests over mutable tags, and check plugin status after any image change.

## Status

`status.phase` is `Ready` or `Degraded`, with the detail on the `Ready` condition:

| `Reason`              | Meaning                                                                                                                                                                                                                                                                                                                       |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Applied`             | Mounted natively or staged via init container. Any config keys dropped by the allowlist are named in the message.                                                                                                                                                                                                             |
| `AgentNotFound`       | `spec.agentRef` names no `PlatformAgent` in this namespace — usually a typo. The plugin is applied nowhere.                                                                                                                                                                                                                   |
| `InvalidPluginName`   | `metadata.name` breaks the naming rule (only reachable for objects created before the rule existed).                                                                                                                                                                                                                          |
| `DuplicatePluginName` | The name collides with a built-in Hermes plugin, or with another plugin, after separators are stripped.                                                                                                                                                                                                                       |
| `ImagePullFailed`     | `spec.image` could not be pulled, or, where plugins are staged by init container, the operator's own image for the `kube-agents-stager` container. The agent pod is blocked from starting until this is fixed.                                                                                                                |
| `StagingFailed`       | The staging init container failed or crashed (for example, the image's `/files` is empty, or it has no `/files` and nothing outside the system directories, or, with the shell fallback, it lacks `/bin/sh`). The agent pod is blocked. A failed `kube-agents-stager` is reported on every plugin it holds, with its message. |

`status.observedGeneration` records the `metadata.generation` the status was computed
from, so a stale condition is distinguishable from a current one.

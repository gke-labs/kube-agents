---
name: service-connectivity
description: Finds why one workload cannot reach another service in the cluster, hits DNS resolution failures, or suffers Istio / Cloud Service Mesh sidecar version skew and Envoy xDS NACK loops. Use for HTTP 502, 503 or 504 that a workload gets from a Service it calls, connection timeouts, "dial tcp i/o timeout", "connection refused" to a Service, a Service with no endpoints, traffic blocked by a NetworkPolicy, DNS resolution timeouts ("lookup ... i/o timeout", "no such host", "Temporary failure in name resolution", "SERVFAIL") or kube-dns saturation during rapid node scaling, and service-mesh Envoy NACK loops (`gRPC config for type.googleapis.com/envoy.config.* rejected`, `istio_authn`), `istio-proxy` OOMKilled restarts, or ingress gateway HTTP 503 `UH` (`no_healthy_upstream`). Reads the Service, its endpoints, NetworkPolicies, kube-system DNS components, and `istio-system`/`asm-system` mesh control-plane revisions alongside `istio-proxy` versions and logs, and proposes the fix.
---

# Task

Name why traffic from a source workload to a target Service fails, why DNS resolution times out, or why service-mesh `istio-proxy` sidecars hit Envoy xDS NACK loops and OOMKills, quote the evidence, and propose the fix.

# Workflow

## Service-to-service connectivity

Run every step below before you report, whatever the first one finds: one fault on the path can hide another. A NetworkPolicy that drops the call or its DNS lookup hides a `targetPort` that no container serves, and a numeric `targetPort` mismatch still leaves the endpoints ready.

1. Read the target Service and its ready endpoints:

   ```bash
   kubectl get service <target_service> -n <target_namespace> -o custom-columns='NAME:.metadata.name,TYPE:.spec.type,SELECTOR:.spec.selector,PORTS:.spec.ports[*].port,TARGET:.spec.ports[*].targetPort'
   kubectl get endpointslices -n <target_namespace> -l kubernetes.io/service-name=<target_service> -o custom-columns='NAME:.metadata.name,ADDRESSES:.endpoints[*].addresses[*],READY:.endpoints[*].conditions.ready,PORTS:.ports[*].port'
   ```

2. Read the target pods' readiness, declared ports, command and args, and compare each Service port's `targetPort` with them:

   ```bash
   kubectl get pods -n <target_namespace> -l <selector> -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,READY:.status.containerStatuses[*].ready,PORTS:.spec.containers[*].ports[*].containerPort,PORT_NAMES:.spec.containers[*].ports[*].name,COMMAND:.spec.containers[*].command,ARGS:.spec.containers[*].args'
   ```

   If there are no ready endpoints, the target itself is failing or its selector matches nothing. Check the Service's selector against the labels of the target workload's pods (`kubectl get pods -n <target_namespace> --show-labels`), then load the skill the target's state calls for (`pod-crashloop-oom`, `pod-pending-scheduling`, `pod-container-creating`) to find the target's cause. Then come back for step 3, and report every fault from this skill's Reporting section.

3. Read the NetworkPolicies on both sides, projected to selectors and rules:

   ```bash
   kubectl get networkpolicies -n <source_namespace> -o json | jq '[.items[] | {name: .metadata.name, podSelector: .spec.podSelector, policyTypes: .spec.policyTypes, egress: .spec.egress, ingress: .spec.ingress}]'
   ```

   Repeat for `<target_namespace>` when it differs.

## DNS resolution timeouts and kube-dns saturation

When workloads report DNS errors (`lookup ... i/o timeout`, `no such host`, `Temporary failure in name resolution`, `SERVFAIL`) or DNS timeouts during rapid node scaling, inspect `kube-system` directly without skipping it:

1. Read cluster mode, DNS provider, NodeLocal DNSCache status, and recent `kube-system` Warning events first (before inspecting `kube-dns-autoscaler`):

   ```bash
   gcloud container clusters describe <cluster_name> --location <cluster_location> --project <project_id> --format="json(autopilot,networkConfig.dnsConfig,addonsConfig.dnsCacheConfig)"
   kubectl get daemonset node-local-dns -n kube-system --ignore-not-found -o custom-columns='NAME:.metadata.name,DESIRED:.status.desiredNumberScheduled,READY:.status.numberReady'
   kubectl get pods -n kube-system -l k8s-app=node-local-dns --ignore-not-found -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,NODE:.spec.nodeName'
   kubectl get events -n kube-system --field-selector type=Warning
   ```

   **Autopilot stop gate:** If `autopilot.enabled` is `true`, **stop inspecting `kube-dns` and `kube-dns-autoscaler` here** and go straight to Step 3 (Autopilot branch). GKE Autopilot defaults to `CLOUD_DNS` with mandatory NodeLocal DNSCache (`node-local-dns` forwards cache misses via `/etc/resolv.conf` to Cloud DNS at `169.254.169.254`, **never** to `Deployment/kube-dns`, even when `ConfigMap/node-local-dns` binds the `kube-dns` Service IP or legacy `Deployment/kube-dns` and `ConfigMap/kube-dns-autoscaler` objects still exist in `kube-system`), and Autopilot does not support editing `ConfigMap/kube-dns-autoscaler`. Even when `node-local-dns` is currently healthy and no active DNS errors appear on the cluster, **never** fall back to blaming `kube-dns` or proposing `ConfigMap/kube-dns-autoscaler` tuning or YAML blocks on an Autopilot cluster — instead confirm `CLOUD_DNS` and NodeLocal DNSCache are active, state that `kube-dns-autoscaler` is unmanaged/not on the resolution path, and recommend checking `NetworkPolicy` egress to `169.254.20.10` / `169.254.169.254`, workload `ndots:5` / FQDN trailing dots, Cloud DNS quotas or forwarding latency, and `node-local-dns` readiness on newly scaled nodes.

   On **Standard** clusters (`autopilot.enabled` absent or `false`), an omitted `addonsConfig.dnsCacheConfig` key or `enabled: false` means NodeLocal DNSCache is disabled (Standard 1.34.1+ enables NodeLocal DNSCache by default, though it can be disabled). When `networkConfig.dnsConfig.clusterDns` is `CLOUD_DNS`, `Deployment/kube-dns` is absent on clusters created with `CLOUD_DNS` (or scaled to 0 after migration), whereas Standard clusters migrated from `kube-dns` continue running `kube-dns` until manually scaled to 0.

2. **Standard clusters only** (skip on Autopilot; also skip `kube-dns-autoscaler` on Standard `CLOUD_DNS` once `Deployment/kube-dns` is confirmed absent or scaled to 0): inspect `kube-dns`, `kube-dns-autoscaler`, node capacity, DNS pod status/restarts/resources, live usage, and logs (if `kubectl top` is unavailable because Metrics Server is absent, note that and rely on pod status, limits, restarts, and logs; `-c dnsmasq` applies to legacy multi-container `kube-dns` on GKE 1.35 and earlier, whereas GKE 1.36+ runs CoreDNS in the single `kubedns` container):

   ```bash
   kubectl get deployment kube-dns kube-dns-autoscaler -n kube-system --ignore-not-found -o custom-columns='NAME:.metadata.name,DESIRED:.spec.replicas,READY:.status.readyReplicas,AVAILABLE:.status.availableReplicas'
   kubectl get configmap kube-dns-autoscaler -n kube-system --ignore-not-found -o jsonpath='{.data}'
   kubectl get nodes -o custom-columns='NAME:.metadata.name,CPU:.status.capacity.cpu'
   kubectl get pods -n kube-system -l k8s-app=kube-dns -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,CPU_REQ:.spec.containers[*].resources.requests.cpu,CPU_LIM:.spec.containers[*].resources.limits.cpu,MEM_REQ:.spec.containers[*].resources.requests.memory,MEM_LIM:.spec.containers[*].resources.limits.memory,NODE:.spec.nodeName'
   kubectl top pods -n kube-system -l k8s-app=kube-dns
   kubectl logs -n kube-system -l k8s-app=kube-dns -c kubedns --tail=100
   kubectl logs -n kube-system -l k8s-app=kube-dns -c dnsmasq --tail=100
   ```

   If `DaemonSet/node-local-dns` exists and has unready or restarting pods, also inspect `kubectl logs -n kube-system -l k8s-app=node-local-dns --tail=100`. If only one namespace sees DNS failures, check that namespace's `NetworkPolicy` egress rules for UDP/TCP 53 to `kube-system` DNS pods (`kube-dns` / `node-local-dns`, or an `ipBlock` for the `kube-dns` Service `ClusterIP/32` on non-Dataplane-V2 clusters with legacy NetworkPolicy) and to `169.254.20.10` / `169.254.169.254`.

3. Branch the diagnosis and recommendations by cluster DNS provider:
   - **GKE Autopilot, or Standard `CLOUD_DNS` with no running `Deployment/kube-dns` (`networkConfig.dnsConfig.clusterDns: CLOUD_DNS` and `Deployment/kube-dns` absent or scaled to 0):** Confirm `CLOUD_DNS` and NodeLocal DNSCache (`DaemonSet/node-local-dns` / `addonsConfig.dnsCacheConfig.enabled: true`) are active, explain that `kube-dns` autoscaling does not apply, and do **not** propose `ConfigMap/kube-dns-autoscaler` edits or Standard-cluster `kube-dns-autoscaler` tuning blocks (Autopilot does not support them — even if legacy `kube-dns` / `kube-dns-autoscaler` system objects still exist in `kube-system` — and `CLOUD_DNS` with no active `kube-dns` bypasses `kube-dns`). Note the resolver path (`CLOUD_DNS` + NodeLocal DNSCache sends pod queries to `169.254.20.10` and forwards cache misses to `169.254.169.254`; `CLOUD_DNS` without NodeLocal DNSCache resolves directly against `169.254.169.254`) and instead inspect `NetworkPolicy` egress to `169.254.20.10` / `169.254.169.254` (UDP/TCP 53), `node-local-dns` pod health and logs, and Cloud DNS quotas, forwarding zones, or upstream resolver latency. If a Standard cluster shows `CLOUD_DNS` while `Deployment/kube-dns` still has running replicas mid-migration, pods on un-recreated node pools still resolve through `kube-dns`, so continue inspecting `kube-dns` and `ConfigMap/kube-dns-autoscaler` under the Standard `kube-dns` branch below and note completing node-pool recreation.
   - **Standard cluster on `kube-dns`:** Compare the observed `kube-dns` replica count, pod resource headroom, and `ConfigMap/kube-dns-autoscaler` formula (`replicas = max(ceil(cores / coresPerReplica), ceil(nodes / nodesPerReplica))`, clamped to `[min, max]`) against rapid node scaling bursts. GKE Standard's default (`coresPerReplica: 256`, `nodesPerReplica: 16`, `preventSinglePointFailure: true`, `includeUnschedulableNodes: true`; `min` unset/1, so a 1-node cluster runs 1 replica and 2+ nodes get a 2-replica floor via `preventSinglePointFailure`) scales slowly during sudden node bursts and leaves pods exposed to `kube-dns` CPU/memory throttling, `dnsmasq` concurrent-query limits, and node UDP conntrack saturation (amplified by `ndots:5` when NodeLocal DNSCache is off). Propose concrete read-only YAML and configuration changes:
     - Tune `ConfigMap/kube-dns-autoscaler` `linear` JSON: lower `nodesPerReplica` (for example `4`–`8`) and/or `coresPerReplica` (for example `64`–`128`), set both an explicit `min` (for example `4`) for baseline burst headroom and an explicit `max` cap (up to node count, capped at `500` on large clusters so `kube-dns` API watches do not overload the control plane), and keep `preventSinglePointFailure: true`.
     - Enable NodeLocal DNSCache (`addonsConfig.dnsCacheConfig.enabled: true`) when disabled — or confirm its active status if already enabled — to cache lookups locally on each node (`kube-dns` + NodeLocal DNSCache keeps the `kube-dns` Service ClusterIP in `/etc/resolv.conf` intercepted locally and upgrades upstream queries to TCP, eliminating per-lookup UDP conntrack exhaustion; enabling it on Standard recreates nodes, so schedule a maintenance window).
     - Recommend migrating node pools to Cloud DNS for GKE (`networkConfig.dnsConfig.clusterDns: CLOUD_DNS`) when scaling velocity routinely exceeds `kube-dns` autoscaler headroom (`CLOUD_DNS` + NodeLocal DNSCache uses `169.254.20.10` forwarding misses to `169.254.169.254`, while `CLOUD_DNS` without NodeLocal DNSCache queries `169.254.169.254` directly; existing Standard node pools must be recreated during migration, and `Deployment/kube-dns` continues running on migrated clusters until manually scaled to 0).

## Service mesh (Istio / Cloud Service Mesh) version skew and Envoy NACK loops

When `istio-proxy` sidecars restart with `OOMKilled` (exit code `137`), emit Envoy xDS rejection logs (`gRPC config for type.googleapis.com/envoy.config.* rejected`, such as `Listener` / `RouteConfiguration` / `Cluster` / `ClusterLoadAssignment` NACKs or `Didn't find a registered implementation for 'istio_authn'`), or ingress gateways return HTTP `503` with `response_flag: "UH"` and `response_details: "no_healthy_upstream"` (especially after a GKE release-channel change), inspect `istio-system` and `asm-system` directly without skipping them:

1. Compare active mesh control-plane revisions against injected `istio-proxy` sidecar image tags (both `containers` and native-sidecar `initContainers`), `istio.io/rev` labels, `proxy.istio.io/config` annotations, and `istio-proxy` `OOMKilled` restarts using bounded read-only projections:

   ```bash
   kubectl get deployments -n istio-system --ignore-not-found -o custom-columns='NAME:.metadata.name,REV:.metadata.labels.istio\.io/rev,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[*].image'
   kubectl get deployments -n asm-system --ignore-not-found -o custom-columns='NAME:.metadata.name,REV:.metadata.labels.istio\.io/rev,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[*].image'
   kubectl get controlplanerevisions.mesh.cloud.google.com -A --ignore-not-found -o custom-columns='NAMESPACE:.metadata.namespace,NAME:.metadata.name,CHANNEL:.spec.channel,VERSION:.metadata.annotations.mesh\.cloud\.google\.com/version'
   kubectl get mutatingwebhookconfigurations -o custom-columns='NAME:.metadata.name,REV:.metadata.labels.istio\.io/rev' | grep -i istio || true
   kubectl get pods -n <affected_namespace> -o json | jq '[.items[] | {name: .metadata.name, rev: .metadata.labels["istio.io/rev"], proxyConfig: .metadata.annotations["proxy.istio.io/config"], proxyImages: ([.spec.containers[], (.spec.initContainers // [])[]] | map(select(.name == "istio-proxy") | .image)), proxyStatus: ([(.status.containerStatuses // [])[], (.status.initContainerStatuses // [])[]] | map(select(.name == "istio-proxy") | {restarts: .restartCount, lastReason: .lastState.terminated.reason, lastExit: .lastState.terminated.exitCode}))} | select((.proxyImages | length) > 0)]'
   ```

   If the cluster uses managed Cloud Service Mesh (`asm-managed*` revision with no in-cluster `istiod` Deployment image version), note that the managed control-plane minor version must also be confirmed by an operator running `gcloud container fleet mesh describe --project <host_project>` (read-only operator check; not in the Cluster Agent's gcloud allowlist).

2. Inspect bounded logs from one affected `istio-proxy` (both `--previous` if restarted and current), `istiod` (when present in `istio-system`/`asm-system`), and the ingress gateway proxy:

   ```bash
   kubectl logs <affected_pod> -n <affected_namespace> -c istio-proxy --previous --tail=200
   kubectl logs <affected_pod> -n <affected_namespace> -c istio-proxy --tail=200
   kubectl logs -n istio-system -l app=istiod --tail=200
   kubectl logs -n <gateway_namespace> -l istio=ingressgateway -c istio-proxy --tail=200
   ```

3. Join all four signals into **one root-cause finding** when they occur together:
   - Control-plane minor version older than running `istio-proxy` sidecars (for example, `1.19` control plane pushing xDS to `1.20` sidecars)
   - Envoy xDS NACK rejections (`LDS`/`RDS`/`CDS`/`EDS`/`ECDS` — `Listener`, `RouteConfiguration`, `Cluster`, `ClusterLoadAssignment`, including `Didn't find a registered implementation for 'istio_authn'`) in `istio-proxy` or `ADS:...: ACK ERROR` in `istiod` logs
   - `istio-proxy` containers restarting with `OOMKilled` (exit code `137`)
   - Ingress gateway access logs showing HTTP `503` with `response_flag` / `response_flags` `"UH"` and `response_details: "no_healthy_upstream"`

   Name **mesh control-plane vs. sidecar version skew** (control-plane minor < sidecar minor — for example after moving a managed Cloud Service Mesh cluster to a faster GKE release channel such as `RAPID` so default injected proxies move ahead of the older managed control plane, or having newer sidecars connected to an older control plane; note that moving from `REGULAR` to `STABLE` is still unsupported in place though the control plane stays newer than realigned proxies) as the cause when control-plane minor < sidecar minor.

   **Do not recommend raising `istio-proxy` `resources.limits.memory` as the primary fix** when xDS NACK loops are present: Envoy leaks memory on every unbounded reject-and-retry cycle, so a higher memory limit only delays OOMKill while the loop persists. For managed Cloud Service Mesh ("Changing release channels is not supported" and "Having multiple control plane channels in the cluster is not supported"), do **not** advise changing the GKE release channel or managed control-plane channel in place — after verifying fleet mesh state via operator-run `gcloud container fleet mesh describe --project <host_project>`, prescribe provisioning a new cluster on the target GKE release channel, migrating workloads to it, and rolling/re-injecting proxies so sidecars match the active control plane (on self-managed/in-cluster Istio, roll affected workloads onto an active `istiod` revision at or above the sidecar minor).

## Reporting

Record the finding as the `workload-triage-scan` skill's reporting reference (`load_skill_resource` with `skill_name` `workload-triage-scan`, `resource_path` `references/reporting.md`) describes. Stop once the cause, the evidence and the patch are written. For service-to-service connectivity, report only after every step of that section: name every fault the steps found, and fix all of them in one patch.

# Signatures

- Empty endpoints with matching pods Ready: the Service selector or `targetPort` is wrong; correct it.
- An `Egress` policy on the source pods with no rule allowing the target's pod labels and port, or none for DNS (UDP and TCP 53 to the cluster's DNS: the `kube-dns` and `node-local-dns` pods in `kube-system`, or an `ipBlock` for the `kube-dns` Service `ClusterIP/32` on non-Dataplane-V2 clusters with legacy NetworkPolicy, and `169.254.20.10` and `169.254.169.254`): add the missing egress rule. Without DNS, the source cannot resolve the Service's name (`bad address`, `no such host`).
- An `Ingress` policy on the target pods with no rule for the source: add the ingress rule.
- `connection refused` with ready endpoints, or a named `targetPort` that no container port's `name` matches: the Service cannot reach the container on `targetPort`; set `targetPort` to the port the container serves.
- Ready endpoints with a numeric `targetPort` that matches no declared `containerPort`: a lead, not proof, because `containerPort` is informational. Confirm the port the container serves from its command and args, and quote only that port setting from them; if they set another port, set `targetPort` to it.
- `lookup ... i/o timeout`, `no such host`, `Temporary failure in name resolution`, or `SERVFAIL` during rapid node scaling on a Standard `kube-dns` cluster with `kube-dns` high CPU/memory utilization, restarts, `dnsmasq` concurrent-query errors, or coarse `ConfigMap/kube-dns-autoscaler` ratios (`nodesPerReplica` / `coresPerReplica` / low `min`): propose a tighter `ConfigMap/kube-dns-autoscaler` `linear` override (with explicit `min` and `max`) and recommend enabling NodeLocal DNSCache (`addonsConfig.dnsCacheConfig.enabled: true`) or migrating to Cloud DNS (`CLOUD_DNS`).
- DNS timeouts during scale-outs with `DaemonSet/node-local-dns` absent and `addonsConfig.dnsCacheConfig` omitted or disabled: every pod UDP lookup to the `kube-dns` ClusterIP takes a node conntrack entry (multiplied by `ndots:5`) and saturates `kube-dns` before `kube-dns-autoscaler` adds replicas; recommend enabling NodeLocal DNSCache (in a maintenance window on Standard) or migrating to Cloud DNS (`CLOUD_DNS`), plus tighter `kube-dns-autoscaler` overrides if staying on `kube-dns`.
- DNS timeouts on GKE Autopilot, or on a `CLOUD_DNS` cluster with `Deployment/kube-dns` absent or scaled to 0: confirm `CLOUD_DNS` and NodeLocal DNSCache status, do not propose `ConfigMap/kube-dns-autoscaler` edits, and check `NetworkPolicy` egress to `169.254.20.10` / `169.254.169.254`, `node-local-dns` pod health/logs, and Cloud DNS quotas or forwarding latency.
- `Deployment/kube-dns-autoscaler` below desired replicas or crashing: `kube-dns` cannot scale out with new nodes; inspect `kube-dns-autoscaler` pods and events.
- `istio-proxy` `OOMKilled` (exit code `137`) + `gRPC config for type.googleapis.com/envoy.config.* rejected` (`Listener`/`RouteConfiguration`/`Cluster`/`ClusterLoadAssignment` NACKs, including `Didn't find a registered implementation for 'istio_authn'`) + ingress gateway `503` `UH` `no_healthy_upstream`: control-plane-older-than-sidecar version skew (for example after moving a managed Cloud Service Mesh cluster to a faster channel or leaving newer sidecars connected to an older control plane); do not fix by blindly raising `istio-proxy` memory limits — for managed Cloud Service Mesh do not change the channel in place (provision a new cluster on the target channel, migrate workloads, and roll/re-inject proxies; on self-managed Istio, roll workloads onto a control-plane revision at or above the sidecar minor).

# Rules

- Budget about five commands for service-to-service checks, up to eight batched read-only commands for DNS diagnostics, or up to nine batched read-only commands for service-mesh version-skew and Envoy NACK diagnostics. Do not `exec` into pods to test connectivity, and never run mutating `kubectl` (`patch`, `apply`, `edit`, `scale`, `delete`) or `gcloud` (`--update-addons`, `update`) commands — not even to probe whether Autopilot or RBAC blocks them; the boundary is read-only. Once `gcloud container clusters describe` confirms Autopilot, or confirms `CLOUD_DNS` with `Deployment/kube-dns` absent or scaled to 0, stop inspecting `kube-dns-autoscaler`.
- If a live read fails or is refused, do not retry the cluster in a loop or write a patch from workspace manifests: when the cluster API is unreachable before any evidence is gathered, stop and report as the `workload-triage-scan` skill's reporting reference (`load_skill_resource` with `skill_name` `workload-triage-scan`, `resource_path` `references/reporting.md`) ("Cannot proceed") describes, quoting the exact stderr line; when an individual `kubectl` read mid-investigation is refused (`Error from server (Forbidden)`, HTTP 403), treat it as terminal for that query only and complete with what you read, naming that refusal as the gap.

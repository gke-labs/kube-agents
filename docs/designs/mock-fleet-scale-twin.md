# Mock Fleet Scale Twin

## High level summary

Real GKE testbeds are practical up to roughly 40 clusters because cluster quotas, subnet exhaustion, and billing cap larger runs. The Mock Fleet Scale Twin exercises the full, unmodified kube-agents control plane—the operator, `kube-proxy`, `k8s-event-watcher`, `drift-detector`, `credential_proxy.py`, and agent runtime scripts—against synthetic fleets of up to 2,500 clusters, 100,000 nodes, 1,600 node pools per cluster, 100,000 pods, and 500 GitHub repositories with thousands of historical issues and pull requests, at zero GKE or LLM token cost.

The twin intercepts outbound HTTPS traffic at the boundary through a fail-closed, TLS-terminating egress proxy (`mocks/fleet/`), multiplexes procedural Kubernetes API servers (`k8s-operator/pkg/fakeapiserver`) with O(1) memory per cluster, stubs GCP Container/Pub/Sub/Compute/Observability and GitHub REST v3 endpoints, and provides a deterministic OpenAI-compatible mock LLM (`mocks/llm/`). Scale profiles (`bench/scale/mock-profiles/`), sibling-namespace manifests (`deploy/mock-fleet/`), and the CLI runner (`hack/mock_fleet.py`) support both local single-host sweeps and in-cluster runs.

## Architecture

Every kube-agents component runs unmodified. Isolation happens strictly at the network and credential boundary:

```text
kube-agents components (unmodified)
  ├─ k8s-event-watcher / drift-detector ──► credential_proxy.py ──┐
  ├─ kube-proxy ──────────────────────────────────────────────────┼─► mock-egress-proxy (:3128)
  ├─ agent skills / GitHubForge ──────────────────────────────────┘      ├─ *.mock-fleet.internal -> fakeapiserver.Handler farm
  └─ agent gateway / LiteLLM ──► mocks/llm (:8080)                       ├─ container/pubsub/compute/monitoring/logging.googleapis.com
                                                                         ├─ metadata.google.internal / 169.254.169.254
                                                                         ├─ api.github.com / github.com
                                                                         └─ any other host -> HTTP 502 (fail-closed)
```

### Components

1. Procedural Kubernetes API server (`k8s-operator/pkg/fakeapiserver`).
   Exports `NewHandler(opts)` as a socketless `http.Handler` so thousands of virtual clusters share one process without opening one listening socket per cluster. Beyond `Node`, `Pod`, and `Event`, it generates `Namespace`, `Service`, `Deployment`, `ReplicaSet`, `StatefulSet`, `DaemonSet`, `Job`, `CronJob`, `HorizontalPodAutoscaler`, `PodDisruptionBudget`, and `ResourceQuota` lists with deterministic `?limit=` pagination, `?limit=1` `PartialObjectMetadataList` responses with `remainingItemCount` for `fleetShapeProbe`, API discovery (`/version`, `/api`, `/api/v1`, `/apis`), and `ThrottleEveryN` HTTP 429 fault injection.

2. Multi-cluster egress proxy and API stubs (`mocks/fleet/`).
   Generates an ephemeral ECDSA CA at startup and mints leaf certificates on demand per requested hostname (renewed automatically before expiry). Terminates HTTP `CONNECT` tunnels on `:3128`, routes `c-NNNN.mock-fleet.internal` to the procedural `ClusterFarm`, serves GCP Container (`clusters.list`, `clusters.get` with ~5.7 KiB `NodePool` entries and `?fields=` partial-response filtering), Pub/Sub (`:pull` honoring `maxMessages` with configurable batch byte size, `k8s.io` audit `serviceName`, and node-lease ratio, plus `:acknowledge`, `:modifyAckDeadline`, and `GET .../subscriptions/...`), Compute, Resource Manager, Monitoring, Logging, OAuth2/STS token endpoints, GCE metadata (`metadata.google.internal` / `169.254.169.254`), and GitHub REST v3 (`/repos/{owner}/{repo}/issues`, `/pulls`, `/comments`, `/search/issues` enforcing GitHub's 1,000-result cap and mixed PR/Issue ordering). Any unmocked external host returns HTTP `502` and increments `mock_egress_unmocked_total`.

3. Runtime control plane (`:8090`).
   Exposes live scale mutation, CA distribution, GCE metadata (`GCE_METADATA_HOST=<host>:8090`), and chaos triggers without restarting the proxy:
   - `GET /admin/ca.crt` serves the ephemeral CA PEM bundle for `spec.proxy.caBundleRef`.
   - `GET/POST /admin/config` reads or updates active fleet dimensions and fault parameters (strict JSON decoding rejects unknown keys).
   - `POST /admin/expire` forces a `410 Gone` watch rollover across all active virtual clusters.
   - `POST /admin/inject-events` accepts `{"per_cluster": N}` (or `?count=N`) and pushes synthetic Warning events to active event streams.
   - `GET /admin/stats` and `GET /metrics` export request counts, unmocked refusals, and GitHub call counters.

4. Deterministic mock LLM (`mocks/llm/`).
   Serves `/v1/chat/completions` (both buffered JSON and Server-Sent Events streaming with indexed `tool_calls` deltas) and `/v1/models` with scripted tool-call sequences and configurable per-token latency, eliminating model non-determinism and token spend during harness scale runs.

5. Scale profiles, manifests, and runner (`bench/scale/mock-profiles/`, `deploy/mock-fleet/`, `hack/mock_fleet.py`).
   Three declarative profiles (`small.yaml`, `medium-250.yaml`, `large-2500.yaml`) define target fleet dimensions, chaos defaults, and two-tier verdict gates. Tier 1 (Harness Stability) enforces hard pass/fail limits on container restarts, unmocked egress attempts, and RSS budgets. Tier 2 (Latency & Shape) reports watch sync duration and paged walk timings against profile targets. Missing metrics are marked `UNMEASURED` rather than passing as zero; pass collected pod/latency metrics via `--measurements <path>`.

## Usage

### Local dry run and profile validation

```bash
python3 hack/mock_fleet.py --profile small --dry-run
```

### Running locally and applying profiles

```bash
# Start mock-fleet and mock-llm locally
cd mocks/fleet && go run . --proxy-addr=127.0.0.1:3128 --admin-addr=127.0.0.1:8090 --ca-cert-out=/tmp/mock-ca.crt
python3 -m mocks.llm.server --host=127.0.0.1 --port=8080

# Apply a scale profile (optionally with --chaos for 429s and oversize Pub/Sub batches)
python3 hack/mock_fleet.py --profile medium-250 --admin-url=http://127.0.0.1:8090 --chaos --measurements=/tmp/metrics.json --verdict-out=/tmp/verdict.json

# Trigger a live watch 410 rollover and Warning event burst against active virtual clusters
python3 hack/mock_fleet.py --admin-url=http://127.0.0.1:8090 --trigger-chaos
```

The Kustomize manifests under `deploy/mock-fleet/` target locally built images (`mock-fleet:local` from `mocks/fleet/Dockerfile` and `mock-llm:local` from `mocks/llm/Dockerfile`, with `imagePullPolicy: IfNotPresent`); build and load those two images into your test cluster before applying `kubectl apply -k deploy/mock-fleet/`.

## Limitations

- The twin measures control-plane, proxy, watcher, and forge-client behavior, not real GKE control-plane scheduling latency or real kubelet throughput.
- Python's standard-library `http.client.HTTPSConnection` does not read `HTTPS_PROXY` automatically; running `credential_proxy.py` against `mock-egress-proxy` without transparent cluster egress interception requires explicit CONNECT tunneling (`set_tunnel`).

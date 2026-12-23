# Mock Fleet Scale Twin

## High level summary

Real GKE testbeds are practical up to roughly 40 clusters because cluster quotas, subnet exhaustion, and billing cap larger runs. The Mock Fleet Scale Twin is built to exercise the kube-agents control plane (the operator, `kube-proxy`, `k8s-event-watcher`, `drift-detector`, `credential_proxy.py`, and the agent runtime scripts) against a synthetic fleet, with no GKE cluster and no model tokens. The largest profile, `large-2500`, has 2,500 clusters with 40 nodes, 16 node pools and 2,000 pods each, and 600 issues and 600 pull requests per GitHub repository. [Limitations](#limitations) lists what the twin does not model and the one component that needs a change to reach it.

The twin intercepts outbound HTTPS traffic at the boundary through a fail-closed, TLS-terminating egress proxy (`mocks/fleet/`), multiplexes procedural Kubernetes API servers (`k8s-operator/pkg/fakeapiserver`) with O(1) memory per cluster, stubs GCP Container/Pub/Sub/Compute/Observability and GitHub REST v3 endpoints, and provides a deterministic OpenAI-compatible mock LLM (`mocks/llm/`). Scale profiles (`bench/scale/mock-profiles/`), manifests for a namespace of their own (`deploy/mock-fleet/`), and the CLI runner (`hack/mock_fleet.py`) apply a fleet shape to the mock and grade a measurements file against the limits of the profile. [What ships](#what-ships) says which parts of a scale run exist and which do not.

## Architecture

The design runs the components as an install runs them, with one exception that [Limitations](#limitations) records. Isolation happens at the network and credential boundary:

```text
kube-agents components
  ├─ k8s-event-watcher / drift-detector ──► credential_proxy.py ──┐
  ├─ kube-proxy ──────────────────────────────────────────────────┼─► mock-egress-proxy (:3128)
  ├─ agent skills / GitHubForge ──────────────────────────────────┘      ├─ *.mock-fleet.internal -> fakeapiserver.Handler farm
  └─ agent gateway / LiteLLM ──► mocks/llm (:8080)                       ├─ container/pubsub/compute/cloudresourcemanager/monitoring/logging/oauth2/sts.googleapis.com
                                                                         ├─ metadata.google.internal / 169.254.169.254
                                                                         ├─ api.github.com / github.com / github.mock-fleet.internal
                                                                         └─ any other host -> HTTP 502 (fail-closed)
```

### Components

1. Procedural Kubernetes API server (`k8s-operator/pkg/fakeapiserver`).
   Exports `NewHandler(opts)` as a socketless `http.Handler` so thousands of virtual clusters share one process without opening one listening socket per cluster. Beyond `Node`, `Pod`, and `Event`, it generates `Namespace`, `Service`, `Deployment`, `ReplicaSet`, `StatefulSet`, `DaemonSet`, `Job`, `CronJob`, `HorizontalPodAutoscaler`, `PodDisruptionBudget`, and `ResourceQuota` lists with deterministic `?limit=` pagination, `?limit=1` `PartialObjectMetadataList` responses with `remainingItemCount` for `fleetShapeProbe`, API discovery (`/version`, `/api`, `/api/v1`, `/apis`), and `ThrottleEveryN` HTTP 429 fault injection.

2. Multi-cluster egress proxy and API stubs (`mocks/fleet/`).
   Generates an ephemeral ECDSA CA at startup and mints leaf certificates on demand per requested hostname (renewed automatically before expiry). Terminates HTTP `CONNECT` tunnels on `:3128`, routes `c-NNNN.mock-fleet.internal` to the procedural `ClusterFarm`, serves GCP Container (`clusters.list`, `clusters.get` with ~5.7 KiB `NodePool` entries and `?fields=` partial-response filtering), Pub/Sub (`:pull` honoring `maxMessages` with configurable batch byte size, `k8s.io` audit `serviceName`, and node-lease ratio, plus `:acknowledge`, `:modifyAckDeadline`, and `GET .../subscriptions/...`), Compute, Resource Manager, Monitoring, Logging, OAuth2/STS token endpoints, GCE metadata (`metadata.google.internal` / `169.254.169.254`), and GitHub REST v3 (`/repos/{owner}/{repo}/issues`, `/pulls`, the comments of an issue or pull request, labels, and `/search/issues` with GitHub's 1,000-result cap; the issues list returns issues and pull requests together, highest number first). Any unmocked external host returns HTTP `502` and increments `mock_egress_unmocked_total`. The stubs model reads: a write they do not model gets `405`. [`mocks/fleet/README.md`](../../mocks/fleet/README.md) lists the exceptions and the other limits.

3. Runtime control plane (`:8090`).
   Exposes live scale mutation, CA distribution, GCE metadata (`GCE_METADATA_HOST=<host>:8090`), and chaos triggers without restarting the proxy:
   - `GET /admin/ca.crt` serves the ephemeral CA PEM bundle for `spec.proxy.caBundleRef`.
   - `GET /admin/config` reads the live fleet dimensions and fault parameters. `POST /admin/config` replaces them: the posted object is read over the defaults, not over the live config, so a key the post omits goes back to its default. An unknown key is refused. A replace ends every open watch and sets the unmocked-egress count back to zero.
   - `POST /admin/expire` forces a `410 Gone` watch rollover across all active virtual clusters.
   - `POST /admin/inject-events` accepts `{"per_cluster": N}` (or `?count=N`) and pushes synthetic Warning events to the clusters a request has already reached.
   - `GET /admin/stats` exports request counts, unmocked refusals, and GitHub call counters as JSON; `GET /metrics` exports a subset of them in the Prometheus text format.

4. Deterministic mock LLM (`mocks/llm/`).
   Serves `/v1/chat/completions` (both buffered JSON and Server-Sent Events streaming with indexed `tool_calls` deltas) and `/v1/models` from a fixed script: one call to the `terminal` tool when the request offers it, then a fixed reply. A streamed reply comes in four chunks with a configurable wait before each; the wait does not depend on the length of the prompt or the reply, so it does not model per-token latency. [`mocks/llm/README.md`](../../mocks/llm/README.md) has the script and its limits.

5. Scale profiles, manifests, and runner (`bench/scale/mock-profiles/`, `deploy/mock-fleet/`, `hack/mock_fleet.py`).
   Four declarative profiles (`small.yaml`, `l3-enterprise.yaml`, `medium-250.yaml`, `large-2500.yaml`) define fleet dimensions, a chaos default, and the limits of a two-tier verdict. The runner refuses an unknown key outside `fleet`, so a misspelled limit cannot pass by checking nothing. The mock refuses an unknown `fleet` key when the profile is applied, so `--dry-run` does not catch one. `throttle_every_n` goes under `chaos`, not under `fleet`.

   The runner reads the measurements from the JSON object in `--measurements <path>`; it collects none itself, with two exceptions: `--grade-only` reads `unmocked_egress` from the mock, and an apply records `apply_seconds`, which no limit reads. Tier 1 (`tier1_stability`) bounds `restarts`, `unmocked_egress`, `watcher_rss_mib` and `kube_proxy_rss_mib`. Tier 2 (`tier2_latency`) bounds `watcher_sync_seconds` and `paged_pod_walk_seconds`. A limit the profile sets is checked, and a limit it does not set is not.

   | Tier 1 result                                 | `overall`    | Exit code |
   | --------------------------------------------- | ------------ | --------- |
   | A measurement breaks a limit, or is not valid | `FAIL`       | `1`       |
   | No limit broken, a measurement is missing     | `UNMEASURED` | `1`       |
   | Every limit has a measurement inside it       | `PASS`       | `0`       |

   A missing measurement does not pass as zero, and it fails the run. `--allow-unmeasured` makes `UNMEASURED` exit `0`, for an invocation that only applies a profile. Tier 2 reports `WARN` and never changes `overall` or the exit code. A profile that does not load, a measurements file that cannot be read, or an admin endpoint that refuses, does not answer, or is not a mock fleet is exit code `2` with one line on stderr and no verdict.

## Usage

Run every command from the repository root.

### Check a profile

```bash
python3 hack/mock_fleet.py --profile small --dry-run
```

This prints the config the runner would post and contacts nothing.

### Run the two mocks

Each of the two servers runs until it is stopped, so start each in its own terminal.

```bash
go -C mocks/fleet run . \
  -proxy-addr=127.0.0.1:3128 \
  -admin-addr=127.0.0.1:8090 \
  -ca-cert-out=/tmp/mock-fleet-ca.crt
```

```bash
python3 -m mocks.llm.server
```

### Apply a profile, then grade the run

Apply the profile before the run. No measurement exists yet, so allow the `UNMEASURED` verdict.

```bash
python3 hack/mock_fleet.py \
  --profile medium-250 \
  --admin-url=http://127.0.0.1:8090 \
  --chaos \
  --allow-unmeasured
```

This replaces the live config of the mock. A replace ends every open watch and sets the unmocked-egress count of the mock to zero. `--chaos` adds `429` throttling, a `Retry-After` of 1 second when the profile sets none, and oversize Pub/Sub batches to the applied config.

After the run, grade it.

```bash
python3 hack/mock_fleet.py \
  --profile medium-250 \
  --admin-url=http://127.0.0.1:8090 \
  --grade-only \
  --measurements=/tmp/measurements.json \
  --verdict-out=/tmp/verdict.json
```

`--grade-only` changes nothing on the mock. It reads the unmocked-egress count from `/admin/stats`, and that count replaces an `unmocked_egress` value in the file. Stats without the count are an error, not a reason to use the file: the mock LLM serves the same path. The file supplies the other measurements. Without `--grade-only`, one invocation applies the profile and then grades the file, so the count of the mock is already zero and the file must supply `unmocked_egress`.

```bash
python3 hack/mock_fleet.py \
  --admin-url=http://127.0.0.1:8090 \
  --trigger-chaos
```

This ends every open watch with `410` and injects Warning events into the clusters a request has already reached. It does not change the config.

### Run the mocks in a cluster

The Kustomize manifests under `deploy/mock-fleet/` use locally built images (`mock-fleet:local` from `mocks/fleet/Dockerfile` and `mock-llm:local` from `mocks/llm/Dockerfile`, with `imagePullPolicy: IfNotPresent`). Build the two images and load them onto the nodes of a test cluster that takes side-loaded images, such as kind, then run `kubectl apply -k deploy/mock-fleet/`. Neither mock has authentication, so the manifests include a NetworkPolicy that lets only pods of the `mock-fleet` and `kubeagents-system` namespaces reach them; it has an effect only on a cluster that enforces NetworkPolicy. The manifests create the two mocks in the `mock-fleet` namespace and change nothing in a kube-agents install: nothing here points an install at them (its proxy, its certificate bundle, its model endpoint).

## What ships

The mock fleet, the mock LLM, the profiles, the manifests, the runner (`hack/mock_fleet.py`), the collector (`hack/mock_fleet_collect.py`), and the nightly workflow (`.github/workflows/mock-fleet-nightly.yml`, gating Tier 1 on `l3-enterprise`) exist and have unit tests. These parts of an in-cluster scale run do not exist yet:

- Nothing configures a full kube-agents Helm install to use the mocks (`deploy/mock-fleet/`).
- The profile limits remain starting ceilings to calibrate across larger profiles (`medium-250`, `large-2500`).

## Limitations

- `github_repos` in a profile is accepted but the GitHub stub does not read it: it answers for any owner and repository name.
- The twin measures control-plane, proxy, watcher, and forge-client behavior, not real GKE control-plane scheduling latency or real kubelet throughput.
- The Google API relays of `credential_proxy.py` and its fleet-Kubernetes relay read `HTTPS_PROXY` and ask the proxy for a `CONNECT` tunnel. They verify a Google host and a DNS endpoint against the public roots only, so against `mock-egress-proxy`, which terminates TLS with its own CA, they need `spec.proxy.caBundleRef` with `spec.proxy.trustCABundleForCloudAPIRelay: true` (exercised locally and in CI by `hack/mock_fleet_collect.py` via `CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE`, not yet in a full Helm install).

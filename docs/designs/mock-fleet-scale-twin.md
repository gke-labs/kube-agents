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

   The runner reads the measurements from the JSON object in `--measurements <path>`. `hack/mock_fleet_collect.py` collects them from components that it starts on one machine, and `hack/mock_fleet_collect_install.py` writes that file from an install ([Collect the measurements from an install](#collect-the-measurements-from-an-install)). The runner collects none itself, with two exceptions: `--grade-only` reads `unmocked_egress` from the mock, and an apply records `apply_seconds`, which no limit reads. Tier 1 (`tier1_stability`) bounds `restarts`, `unmocked_egress`, `watcher_rss_mib` and `kube_proxy_rss_mib`. Tier 2 (`tier2_latency`) bounds `watcher_sync_seconds` and `paged_pod_walk_seconds`. A limit the profile sets is checked, and a limit it does not set is not.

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

`--grade-only` changes nothing on the mock. It reads the unmocked-egress count from `/admin/stats`, and that count replaces an `unmocked_egress` value in the file. The mock logs the host of each request that it refuses. Stats without the count are an error, not a reason to use the file: the mock LLM serves the same path. The file supplies the other measurements. Without `--grade-only`, one invocation applies the profile and then grades the file, so the count of the mock is already zero and the file must supply `unmocked_egress`.

```bash
python3 hack/mock_fleet.py \
  --admin-url=http://127.0.0.1:8090 \
  --trigger-chaos
```

This ends every open watch with `410` and injects Warning events into the clusters a request has already reached. It does not change the config.

### Run the mocks in a cluster

The Kustomize manifests under `deploy/mock-fleet/` use locally built images (`mock-fleet:local` from `mocks/fleet/Dockerfile` and `mock-llm:local` from `mocks/llm/Dockerfile`, with `imagePullPolicy: IfNotPresent`). Build the two images and load them onto the nodes of a test cluster that takes side-loaded images, such as kind, then run `kubectl apply -k deploy/mock-fleet/`. Neither mock has authentication, so the manifests include a NetworkPolicy that lets only pods of the `mock-fleet` and `kubeagents-system` namespaces reach them; it has an effect only on a cluster that enforces NetworkPolicy. The manifests create the two mocks in the `mock-fleet` namespace and change nothing in a kube-agents install: nothing here points an install at them (its proxy, its certificate bundle, its model endpoint).

### Put an install behind the mocks

No script does this. These are the settings a run needs, on a development install with the mocks in the same cluster.

1. Model. In `install.env`, set `MODEL_PROVIDER=openai_compatible`, `MODEL_DEFAULT_NAME` to the model that the mock LLM serves, `OPENAI_COMPATIBLE_API_BASE` to the `/v1` address of the mock LLM Service and `OPENAI_COMPATIBLE_TARGET_PORT=8080`.
2. Proxy. Set `platformAgent.proxy` in the Helm values: `httpsProxy` to the mock fleet on port 3128, `caBundleRef` to a Secret that holds the certificate from `/admin/ca.crt` of the mock, `trustCABundleForCloudAPIRelay: true`, and `egress` to the pod and Service ranges on port 3128.
3. Host cluster. The credential broker reads the install's own cluster by name from the Container API when it starts. The mock answers `404` for a name it does not generate, and the broker does not start. Give the mock the real description:

   ```bash
   gcloud container clusters describe <cluster> --region <region> --format=json > /tmp/host.json
   python3 hack/mock_fleet.py \
     --profile l3-enterprise \
     --admin-url=http://127.0.0.1:8090 \
     --allow-unmeasured \
     --host-cluster <cluster>=/tmp/host.json
   ```

   The mock returns the file on a get of that name and leaves the cluster out of the list. The mock answers that name at any location. A later apply without `--host-cluster` removes the host cluster, because an apply replaces the config. Give the flag on each apply of the run. Put the endpoint of the host cluster, its DNS name and its addresses, in `noProxy`, so that the calls to it do not go to the mock.

4. Token minter. An install with the GitHub token minter calls Cloud KMS when the minter starts. Add `cloudkms.googleapis.com` to `noProxy`. One run with this setting counted no unmocked request.

The certificate authority and the config of the mock live in its process. After a restart of the mock, write the new certificate to the Secret, apply the profile and the host cluster again, and restart the pods that loaded the old certificate.

The mock does not read the project in a Container API path, so an install with a scope of two projects sees each generated cluster two times. The install's own project is always in the scope. Name it as the only scope project to see each cluster one time.

A change of the scope projects is a change of the install. The full upgrade removes the role bindings of a project that leaves the scope. The fleet reconcile removes the Cluster Agent profiles of that project and makes new ones when the project returns. Copy the profiles first if their history matters.

The fleet reconcile of the Platform Agent runs each hour and makes a limited number of Cluster Agent profiles in one pass. A fleet larger than that limit needs more than one pass before the watcher has every cluster.

### Collect the measurements from an install

`hack/mock_fleet_collect_install.py` reads the install with `kubectl` and writes the file that the runner grades. It changes nothing on the install. `hack/mock_fleet_collect.py` is a different script: it starts the components on one machine and needs no install.

```bash
python3 hack/mock_fleet_collect_install.py \
  --kubeconfig <kubeconfig of the host cluster> \
  --walk-kubeconfig <path of one fleet cluster's kubeconfig in the shell sandbox> \
  --out /tmp/measurements.json
```

| Measurement              | Source                                                                                                             |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------ |
| `restarts`               | The restart counts of the containers of each pod that has not completed, plus the exits of the watcher process.    |
| `watcher_rss_mib`        | The peak resident set (`VmHWM`) of the event watcher process, from `/proc` in the `agent-api-auth` container.      |
| `kube_proxy_rss_mib`     | The largest `kube-proxy` container figure of `kubectl top`. The image has no shell, so this is not a peak.         |
| `watcher_sync_seconds`   | The time from the `watching N cluster(s)` line of the watcher to the `informer synced` line of its last cluster.   |
| `paged_pod_walk_seconds` | The slowest of `--walk-count` runs of `kubectl get pods -A --chunk-size=100` in the shell sandbox for one cluster. |

A measurement that the install cannot give is not in the file, and the script names it on stderr. The runner then reports `UNMEASURED`. When the script cannot list the pods, or no pod runs, it writes no file and its exit code is `2`. The script does not read `unmocked_egress`; `--grade-only` takes that from the mock.

The watcher runs in a loop in its container, so an exit of the watcher does not restart the container. The script counts each `k8s-event-watcher exited after` line of the current log as a restart. A restart count is for the life of a pod, so a restart from before the run is in the figure.

`watcher_sync_seconds` is not in the file until each of the N clusters has an `informer synced` line. It comes from the log of the current gateway pod. Restart the gateway after the fleet is complete, so that one start of the watcher syncs every cluster. The watcher logs a cluster by its name. Two clusters with one name in two projects count as one, and the script then gives no figure. The script also gives no figure when the watcher started a cluster again after its start line: for a profile that a rescan found, for a profile that now names a different cluster, or for the direct watcher.

## What ships

The mock fleet, the mock LLM, the profiles, the manifests, the runner (`hack/mock_fleet.py`), the collector (`hack/mock_fleet_collect.py`), and the nightly workflow (`.github/workflows/mock-fleet-nightly.yml`, gating Tier 1 on `l3-enterprise`) exist and have unit tests. These parts of an in-cluster scale run do not exist yet:

- No script configures a kube-agents Helm install to use the mocks (`deploy/mock-fleet/`). [Put an install behind the mocks](#put-an-install-behind-the-mocks) has the settings, and `hack/mock_fleet_collect_install.py` reads the measurements from such an install.
- Two runs have put an install behind the mocks with `l3-enterprise`. The first had a scope of two projects, so the install saw 120 clusters. The second had a scope of one project and 60 clusters.
- The profile limits remain starting ceilings to calibrate across larger profiles (`medium-250`, `large-2500`). Two runs do not calibrate a profile.

## Limitations

- `github_repos` in a profile is accepted but the GitHub stub does not read it: it answers for any owner and repository name.
- The twin measures control-plane, proxy, watcher, and forge-client behavior, not real GKE control-plane scheduling latency or real kubelet throughput.
- The Google API relays of `credential_proxy.py` and its fleet-Kubernetes relay read `HTTPS_PROXY` and ask the proxy for a `CONNECT` tunnel. They verify a Google host and a DNS endpoint against the public roots only, so against `mock-egress-proxy`, which terminates TLS with its own CA, they need `spec.proxy.caBundleRef` with `spec.proxy.trustCABundleForCloudAPIRelay: true` (exercised locally and in CI by `hack/mock_fleet_collect.py` via `CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE`, and in the two runs of a Helm install above).

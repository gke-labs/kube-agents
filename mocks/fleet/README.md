# Mock fleet

`mocks/fleet` is a scale-test fixture: one process that stands in for a fleet of GKE clusters and
the Google Cloud and GitHub APIs around them. It lets the kube-agents control plane run against
thousands of synthetic clusters without a GKE cluster or a GitHub repository. An install never
deploys it. [`mock-fleet-scale-twin.md`](../../docs/designs/mock-fleet-scale-twin.md) has the design
of the scale twin it is part of: the [mock LLM](../llm/README.md), the profiles and the runner.

## What it serves

The process is an egress proxy: it terminates HTTPS `CONNECT` tunnels and also takes plain HTTP
proxy requests. A client that uses it as its proxy, and trusts its certificate authority, reaches
these hosts:

- `c-NNNN.<cluster_domain>`: one Kubernetes API server per cluster, built on
  [`k8s-operator/pkg/fakeapiserver`](../../k8s-operator/pkg/fakeapiserver). Objects are generated
  from the cluster index, so the same request returns the same objects on every run.
- The Container, Pub/Sub, Compute, Resource Manager, Monitoring and Logging APIs, the OAuth2 and
  STS token endpoints, and the GCE metadata server.
- `api.github.com`, `github.com` and `github.<cluster_domain>`: the GitHub REST API for issues,
  pull requests, comments, labels and search.

The Container API also describes each real cluster that the config names under `host_clusters`,
a map from a cluster name to the JSON of `gcloud container clusters describe`. The mock refuses an entry with an empty name or with no object. A get of that name
at any location returns the JSON, and the list does not include the cluster. An install that sends its Container
API calls to the mock reads its own host cluster this way
([Put an install behind the mocks](../../docs/designs/mock-fleet-scale-twin.md#put-an-install-behind-the-mocks)).

A request for any other host, as a `CONNECT` or as a plain HTTP proxy request, gets `502`, and
`mock_egress_unmocked_total` counts it. That includes a cluster name past the cluster count. Applying a
config through the admin API sets that count back to zero.

## Run it

```bash
go -C mocks/fleet run . -profile "$PWD/profile.json" -ca-cert-out /tmp/mock-fleet-ca.pem
```

`go -C` runs the program in `mocks/fleet`, so give `-profile` an absolute path.

`go -C mocks/fleet run . -h` lists the flags. The proxy listens on `:3128` and the admin API on
`:8090`. `-require-auth` refuses a proxied call that has no `Authorization` header with a token: a
bearer token on any host, or the `token` scheme on a GitHub host. The token endpoints and the
metadata server are exempt. A config applied later through the admin API cannot turn the flag off.
The profile key `require_auth_header` turns the same check on without the flag, and a later config
can clear it.

The profile is a JSON object read over the defaults. Its keys are the JSON tags of `FleetConfig` in
[`config.go`](config.go): the fleet shape (clusters, and objects per cluster), the GitHub history
per repository, and the fault injectors (`throttle_every_n`, `retry_after_seconds`,
`describe_delay_ms`). An unknown key is an error. `namespaces_per_cluster` and
`node_pools_per_cluster` must be at least 1. `github_repos` is accepted but not read yet: the
GitHub stub answers for any owner and repository name.

The certificate authority is made at start and lives for seven days. Restart the process, and give
its clients the new certificate, before then.

## Admin API

The admin port has no authentication. Do not expose it outside the test namespace.

| Path                        | What it does                                                                                                      |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `GET /admin/ca.crt`         | Returns the certificate authority as PEM.                                                                         |
| `GET`, `POST /admin/config` | Reads the live config, or replaces it with the posted profile over the defaults. A replace ends every open watch. |
| `POST /admin/expire`        | Ends every open watch with a `410` status event.                                                                  |
| `POST /admin/inject-events` | Adds watch events to each cluster a request has already reached.                                                  |
| `GET /admin/stats`          | Returns the request counters as JSON.                                                                             |
| `GET /metrics`              | Returns a subset of those counters, and two gauges, in the Prometheus text format.                                |
| `GET /healthz`              | Answers `200` when the process is up.                                                                             |
| `GET /computeMetadata/…`    | Serves the GCE metadata paths, for a client that sets `GCE_METADATA_HOST` to the admin address.                   |

## Limits

The mock models reads. These stubs refuse a write they do not model with `405`:

- Google Cloud: every write. Pub/Sub takes the three subscriber calls (`:pull`, `:acknowledge`,
  `:modifyAckDeadline`) as `POST`, and the token endpoints take `POST`.
- GitHub: every write under `/repos/` except `/repos/{owner}/{repo}/labels`. A label write
  answers with success but the stub does not keep the label. Outside `/repos/` the stub does not
  check the method, except that an installation token takes `POST`.
- GraphQL answers the query for the login of the `viewer` and refuses any other document with
  `400`.
- The metadata server takes `GET` and `HEAD` only, and answers `403` for a request without the
  `Metadata-Flavor: Google` header.

The Compute, Resource Manager, Monitoring and Logging stubs answer `200` for any path they are read
on, with a body that does not depend on the resource the path names, so a read they do not model
does not fail. On the cluster list of the Container API, the field mask `clusters` returns empty
objects; name the fields (`clusters(name,location)`). The tunnel offers HTTP/1.1, so a gRPC client
cannot connect.

The three APIs do not share one identity for a cluster. The Container API does not check the project
in the path, and the objects a cluster serves carry the generator's own project and region. A pull
request has different text on `/issues/N` and `/pulls/N`, and search matches the issue text.

## Test it

```bash
go -C mocks/fleet test -race ./...
```

`make verify` runs `go build`, `go vet` and the tests of the module, and `make gosec` scans it.
[`mock-fleet-test.yml`](../../.github/workflows/mock-fleet-test.yml) runs `gofmt`, `go vet`, gosec
and the tests with the race detector on a pull request that touches the module.

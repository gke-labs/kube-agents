# Mock fleet

`mocks/fleet` is a scale-test fixture: one process that stands in for a fleet of GKE clusters and
the Google Cloud and GitHub APIs around them. It lets the kube-agents control plane run against
thousands of synthetic clusters without a GKE cluster or a GitHub repository. An install never
deploys it.

## What it serves

The process is an HTTPS `CONNECT` proxy. A client that uses it as its egress proxy, and trusts its
certificate authority, reaches these hosts:

- `c-NNNN.<cluster_domain>`: one Kubernetes API server per cluster, built on
  [`k8s-operator/pkg/fakeapiserver`](../../k8s-operator/pkg/fakeapiserver). Objects are generated
  from the cluster index, so the same request returns the same objects on every run.
- The Container, Pub/Sub, Compute, Resource Manager, Monitoring and Logging APIs, the OAuth2 and
  STS token endpoints, and the GCE metadata server.
- `api.github.com`, `github.com` and `github.<cluster_domain>`: the GitHub REST API for issues,
  pull requests, comments, labels and search.

A `CONNECT` to any other host gets `502`, and `mock_egress_unmocked_total` counts it.

## Run it

```bash
go -C mocks/fleet run . -profile profile.json -ca-cert-out /tmp/mock-fleet-ca.pem
```

`go -C mocks/fleet run . -h` lists the flags. The proxy listens on `:3128` and the admin API on
`:8090`. `-require-auth` makes every proxied call carry a bearer token; a config applied later
through the admin API cannot turn that off.

The profile is a JSON object read over the defaults. Its keys are the JSON tags of `FleetConfig` in
[`config.go`](config.go): the fleet shape (clusters, and objects per cluster), the GitHub history
per repository, and the fault injectors (`throttle_every_n`, `retry_after_seconds`,
`describe_delay_ms`). An unknown key is an error. `github_repos` is accepted but not read yet: the
GitHub stub answers for any owner and repository name.

The certificate authority is made at start and lives for seven days. Restart the process, and give
its clients the new certificate, before then.

## Admin API

The admin port has no authentication. Do not expose it outside the test namespace.

| Path                        | What it does                                                                     |
| --------------------------- | -------------------------------------------------------------------------------- |
| `GET /admin/ca.crt`         | Returns the certificate authority as PEM.                                        |
| `GET`, `POST /admin/config` | Reads the live config, or replaces it with the posted profile over the defaults. |
| `POST /admin/expire`        | Ends every open watch with a `410` status event.                                 |
| `POST /admin/inject-events` | Adds watch events to each cluster a request has already reached.                 |
| `GET /admin/stats`          | Returns the request counters as JSON.                                            |
| `GET /metrics`              | Returns the same counters in the Prometheus text format.                         |

## Limits

The mock models reads. It refuses a write it does not model with `405`: every Google Cloud write
except the Pub/Sub pull and acknowledge calls and the token endpoints, and every GitHub repository
write except labels. GraphQL answers the
`viewer` query only. The tunnel offers HTTP/1.1, so a gRPC client cannot connect.

The three APIs do not share one identity for a cluster. The Container API ignores the project in
the path, and the objects a cluster serves carry the generator's own project and region. A pull
request has different text on `/issues/N` and `/pulls/N`, and search matches the issue text.

## Test it

```bash
go -C mocks/fleet test -race ./...
```

`make verify` and `make gosec` cover the module, and
[`mock-fleet-test.yml`](../../.github/workflows/mock-fleet-test.yml) runs both checks on a pull
request that touches it.

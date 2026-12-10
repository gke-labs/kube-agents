# Kubernetes API Proxy

## Summary

The shell sandbox runs the agent's terminal, file tools, and scripts in an isolated pod with no cloud or cluster credentials. Today, when the agent runs `kubectl`, a wrapper script in the sandbox sends the command-line arguments (`argv`) over HTTP to `credential-proxy`. The `credential-proxy` pod validates `argv` against a flag denylist and spawns a `kubectl` child process that holds the cluster credentials.

That `argv` wrapper has three structural limits:

1. It must re-implement `kubectl` flag parsing in Python to block dangerous flags (`--token`, `--server`, `--kubeconfig`, `--raw`), and any flag-parsing mismatch between the checker and `kubectl` becomes a policy bypass.
2. It spawns a `kubectl` and `gke-gcloud-auth-plugin` child process (~102 MiB RSS) inside `credential-proxy` for every call, which caps concurrency at 4–8 commands in a 1–2 GiB pod.
3. It runs `kubectl` on `credential-proxy`'s filesystem instead of the sandbox's filesystem, and it cannot return `Secret` metadata (`kubectl get secrets`) without either blocking all `Secret` access or exposing secret values.

This document designs **`kube-proxy`** (`k8s-api-proxy`), a standalone Go Kubernetes API reverse proxy that replaces the `credential-proxy` `kubectl` wrapper. Stock `kubectl` runs natively inside the shell sandbox against a credential-free `kubeconfig` that points to `kube-proxy`. `kube-proxy` authenticates the sandbox caller, parses each HTTP request with the Kubernetes API server's own `RequestInfoFactory`, enforces read-only and server-side dry-run verb rules, rewrites `Secret` reads to `PartialObjectMetadata` with response redaction, attaches the upstream cluster credential, and forwards the request to `kube-apiserver`.

`credential-proxy` remains in place for Git forge operations (`/v1/vcs/*`), read-only Cloud REST calls (`/v1/gcp/*`), and `gcloud` execution (`/v1/exec`). All Kubernetes operations move to `kube-proxy`.

| Layer                                    | Where it lives                                                                                                                       |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Go module                                | [`k8s-api-proxy/go.mod`](../../k8s-api-proxy/go.mod) (`github.com/gke-labs/kube-agents/k8s-api-proxy`)                               |
| Core HTTP handler and L7 policy          | [`k8s-api-proxy/pkg/k8sapiproxy/`](../../k8s-api-proxy/pkg/k8sapiproxy/)                                                             |
| Pluggable upstream transport interface   | [`k8s-api-proxy/pkg/k8sapiproxy/transport.go`](../../k8s-api-proxy/pkg/k8sapiproxy/transport.go)                                     |
| Caller authentication (TokenReview)      | [`k8s-api-proxy/pkg/tokenreview/`](../../k8s-api-proxy/pkg/tokenreview/)                                                             |
| Caller authentication (signed JWT)       | [`k8s-api-proxy/pkg/jwtauth/`](../../k8s-api-proxy/pkg/jwtauth/)                                                                     |
| Caller authentication (mutual TLS)       | [`k8s-api-proxy/pkg/mtlsauth/`](../../k8s-api-proxy/pkg/mtlsauth/)                                                                   |
| GKE HTTPS upstream transport             | [`k8s-api-proxy/pkg/upstream/`](../../k8s-api-proxy/pkg/upstream/)                                                                   |
| Rotated TLS certificate and CA reload    | [`k8s-api-proxy/pkg/certreload/`](../../k8s-api-proxy/pkg/certreload/)                                                               |
| Server flags, environment and lifecycle  | [`k8s-api-proxy/pkg/proxyserver/`](../../k8s-api-proxy/pkg/proxyserver/)                                                             |
| Standalone proxy binary                  | [`k8s-api-proxy/cmd/k8s-api-proxy/`](../../k8s-api-proxy/cmd/k8s-api-proxy/)                                                         |
| Image binary and task credential gate    | [`kube-proxy/`](../../kube-proxy/) (`github.com/gke-labs/kube-agents/kube-proxy`)                                                    |
| Container image an install runs          | [`deploy/kube-proxy/Dockerfile`](../../deploy/kube-proxy/Dockerfile)                                                                 |
| Container image of the standalone binary | [`deploy/k8s-api-proxy/Dockerfile`](../../deploy/k8s-api-proxy/Dockerfile)                                                           |
| Sandbox `kubectl` and `kubeconfig` setup | [`deploy/sandbox/Dockerfile`](../../deploy/sandbox/Dockerfile), [`deploy/sandbox/entrypoint.sh`](../../deploy/sandbox/entrypoint.sh) |
| Operator manifests                       | [`k8s-operator/internal/controller/kube_proxy_manifests.go`](../../k8s-operator/internal/controller/kube_proxy_manifests.go)         |

## How to read this document

Each section goes one level deeper than the section before it. Stop as soon as you have the level of detail you need.

| Section                           | What it gives you                                                                           |
| --------------------------------- | ------------------------------------------------------------------------------------------- |
| [Why](#why)                       | the problem, the architectural shift, and the benefits in one page                          |
| [Background](#background)         | how `credential-proxy` runs `kubectl` today and why `argv` wrapping hits a ceiling          |
| [The decision](#the-decision)     | why we move `kubectl` to an HTTP reverse proxy with a pluggable transport                   |
| [The design](#the-design)         | package split, wire protocol, L7 verb policy, `Secret` redaction, and multi-cluster routing |
| [The experiment](#the-experiment) | how we verify security parity, streaming, and memory footprint against `credential-proxy`   |

---

## Why

Sandboxed agents need to run stock `kubectl` in bash pipelines (`kubectl get pods -A -o json | jq ...`, `kubectl logs -f`, `kubectl apply --dry-run=server`) without holding cluster credentials inside the sandbox.

Today, `kube-agents` places a Python `argv` shim at `/opt/credential-proxy/bin/kubectl` inside the sandbox. The shim sends the `argv` list to `credential-proxy`, which inspects the flags and spawns a real `kubectl` subprocess on the trusted side. This approach couples security to `kubectl`'s client-side CLI flag grammar (~50 global flags, abbreviations, `--raw` URLs, and subcommand-specific flags) and pays ~102 MiB of child-process memory for every concurrent `kubectl` call.

`kube-proxy` moves the boundary from **`kubectl` CLI `argv`** to the **Kubernetes HTTP API wire protocol**:

- **Stock `kubectl` runs inside the sandbox**: The sandbox image ships the unmodified `kubectl` binary and a credential-free `kubeconfig` pointed at `kube-proxy`. Files, pipes, `-f -`, `--output-directory`, and `kubectl config view` execute locally inside the sandbox.
- **Canonical Kubernetes API parsing**: `kube-proxy` parses every HTTP request with `k8s.io/apiserver/pkg/endpoints/request.RequestInfoFactory`—the exact code `kube-apiserver` uses to resolve API groups, versions, resources, subresources, and verbs.
- **Safe `Secret` discovery without payload disclosure**: When `kubectl` reads `v1/secrets`, `kube-proxy` rewrites the request to `PartialObjectMetadata` and redacts `.data`, `.stringData`, and `kubectl.kubernetes.io/last-applied-configuration` on the response. Agents can verify whether a `Secret` exists and inspect its labels and timestamps without ever seeing secret values.
- **Zero child processes per request**: `kube-proxy` is a stateless Go HTTP reverse proxy. It replaces ~102 MiB per-command child processes with multiplexed HTTP/2 streams.
- **Reusable library with pluggable transport**: `k8s-api-proxy` separates the pure `http.Handler` policy engine (`pkg/k8sapiproxy`) from the upstream `http.RoundTripper` transport (`pkg/upstream`). Other sandbox runtimes (such as NVIDIA OpenShell) and managed platforms can import `pkg/k8sapiproxy` directly and supply their own upstream transport.

---

## Background

### Two security assets: cluster credentials and in-cluster `Secret` data

A Kubernetes sandbox boundary must protect two distinct assets:

- **Asset A1 (Upstream cluster credential)**: The Google Cloud OAuth access token or Kubernetes `ServiceAccount` token that authenticates `kubectl` to `kube-apiserver`. If this token enters the sandbox, the agent can call `kube-apiserver` or Google Cloud APIs directly and bypass sandbox policy.
- **Asset A2 (In-cluster `Secret` values)**: Sensitive data stored inside the target cluster. This includes `v1/Secret` `.data` and `.stringData` fields, `kubectl.kubernetes.io/last-applied-configuration` annotations on `Secret` objects, `serviceaccounts/token` minting, and `pods/exec` into privileged pods.

### How `credential-proxy` handles `kubectl` today

In the three-pod layout ([`docs/designs/agent-shell-sandboxing.md`](agent-shell-sandboxing.md)), the agent's shell runs in `<agent>-shell` with no GCP or Kubernetes credentials. `/opt/credential-proxy/bin/kubectl` is a symlink to `credential_proxy_client.py`, which sends `POST /v1/exec` to `credential_proxy.py` in the `<agent>-credential-proxy` pod.

On every `kubectl` call, `credential_proxy.py`:

1. Authenticates the sandbox's projected `ServiceAccount` token via `TokenReview`.
2. Evaluates `argv` in `command_policy.py` against `KUBECTL_READ_VERBS`, `_KUBECTL_FLAGS_WITH_VALUE`, `_KUBECTL_IDENTITY_FLAGS`, and `policy.json`.
3. Resolves the target GKE cluster (`gke_<project>_<location>_<cluster>`), runs `gcloud container clusters get-credentials` if no kubeconfig exists on the broker's volume, and spawns a `kubectl` child process.
4. Buffers and truncates `stdout` and `stderr` up to `CREDENTIAL_PROXY_MAX_OUTPUT_BYTES` and returns a JSON envelope (`exit_code`, `stdout`, `stderr`) to the sandbox shim.

### Where `argv` wrapping hits a ceiling

1. **Checker-executor parsing divergence**: `kubectl` uses `pflag` and `cobra`, which accept flag abbreviations, repeated flags where the last flag wins, nested subcommands, and `--raw` paths. Every difference between `command_policy.py`'s parser and `kubectl`'s parser is a potential security bypass. For example, `command_policy.py` must refuse `kubectl apply --dry-run=server` altogether because a trailing `--dry-run=none` after an unparsed flag would execute a live write.
2. **All-or-nothing `Secret` access**: At the `argv` layer, blocking `secret` words in `policy.json` either prevents the agent from checking whether a required `Secret` exists or leaks secret payloads through `kubectl get all`, `--raw /api/v1/secrets`, or `last-applied-configuration` annotations.
3. **Filesystem split between sandbox and broker**: Because `kubectl` executes inside the `<agent>-credential-proxy` pod, any file flag (`-f ./manifest.yaml`, `--patch-file`, `cluster-info dump --output-directory`) references the broker's filesystem instead of the sandbox's filesystem. `credential_proxy_client.py` carries ~500 lines of special-case code just to translate `--kubeconfig`, `$KUBECONFIG`, and per-shell `.context` pin files across the pod boundary.
4. **Child-process memory ceiling**: Each concurrent `kubectl` + `gke-gcloud-auth-plugin` invocation in `credential-proxy` consumes ~102 MiB of resident memory ([`docs/designs/credential-proxy-child-memory-budget.md`](credential-proxy-child-memory-budget.md)). A 1 GiB Autopilot pod can admit only 4 concurrent commands across all kanban workers and chat sessions.

### Why `credential-proxy` stays for Git forges and `gcloud`

Git forge operations (`/v1/vcs/*`, designed in [`docs/designs/version-control-support.md`](version-control-support.md)), read-only Cloud REST calls (`/v1/gcp/*`, designed in [`docs/designs/gcp-api-relay.md`](gcp-api-relay.md)), and `gcloud` CLI commands operate on non-Kubernetes protocols and credentials (GitHub App / GitLab PAT tokens and Google Cloud APIs). Those routes remain in `credential-proxy`. Moving `kubectl` to `kube-proxy` removes Kubernetes CLI execution from `credential-proxy` without disturbing the VCS or Cloud API paths.

### Why generic HTTP credential proxies and IAM token downscoping are not enough

Two alternatives appear simpler at first glance, but neither protects **Asset A2** (`Secret` values) or enforces Kubernetes API semantics:

1. **Server-side IAM or RBAC token downscoping**:
   - Standard Kubernetes RBAC and Google Cloud IAM evaluate permissions at the resource and verb level (`get` or `list` on `secrets`). They cannot permit `kubectl get secrets` metadata while hiding `.data` and `.stringData` payloads.
   - Neither IAM nor RBAC can permit `create`, `update`, and `patch` requests only when the `?dryRun=All` query parameter is present.
2. **Generic HTTP credential proxies (such as Envoy or NVIDIA OpenShell's built-in HTTP proxy)**:
   - Generic sandbox proxies keep `Asset A1` outside the sandbox and inject `Authorization: Bearer <token>` on outbound HTTP requests.
   - However, generic proxies have no Kubernetes API grammar (`RequestInfoFactory`). Outbound L7 rules (such as OpenShell's `OPA/Rego` rules on `method` and `path`) inspect only request headers before forwarding. They cannot strip `Impersonate-*` or `X-Remote-*` headers, cannot enforce `?dryRun=All` on mutations, cannot rewrite `Accept` headers to `PartialObjectMetadata`, and cannot scrub `v1/Secret` response bodies (`Asset A2`).
   - Instead of replacing generic sandboxes, `kube-proxy` acts as the Kubernetes-aware backend behind them (see [Section 12](#12-integration-with-generic-agent-sandboxes-nvidia-openshell)).

---

## The decision

We will build **`kube-proxy`** as a standalone Go module (`k8s-api-proxy/`) inside this repository and route all sandbox `kubectl` traffic through it.

Three architectural decisions govern the design:

1. **Enforce policy on the Kubernetes HTTP API wire protocol, not on `kubectl` `argv`.**
   Every `kubectl` command ultimately sends standard Kubernetes REST requests (`/api/v1/...`, `/apis/<group>/<version>/...`) to `kube-apiserver`. Parsing the HTTP method, URL path, and query parameters with `k8s.io/apiserver/pkg/endpoints/request.RequestInfoFactory` eliminates CLI flag-parsing ambiguity and enforces the exact resource, subresource, and verb boundaries that `kube-apiserver` evaluates.
2. **Separate the core HTTP handler (`pkg/k8sapiproxy`) from the upstream transport (`pkg/upstream`).**
   `pkg/k8sapiproxy` is a pure Go `http.Handler` that depends only on the Go standard library, `k8s.io/apimachinery`, and `k8s.io/apiserver`. It accepts an `UpstreamTransport` interface (`RoundTripCluster(ctx, clusterID, req)`) and knows nothing about how upstream tokens are minted or how cluster endpoints are dialed. For `kube-agents`, `pkg/upstream` implements `UpstreamTransport` over HTTPS using GKE control-plane discovery (`container.googleapis.com`), in-cluster `ServiceAccount` credentials, and GKE Workload Identity OAuth tokens. Other environments can import `pkg/k8sapiproxy` and plug in generic kubeconfig transports, custom RPC tunnels, or Unix-socket transports without modifying the handler.
3. **Keep `k8s-api-proxy` as an independent Go submodule in `gke-labs/kube-agents`.**
   Following the existing pattern of `k8s-operator/go.mod` and `a2a/go.mod`, `k8s-api-proxy/go.mod` defines `module github.com/gke-labs/kube-agents/k8s-api-proxy`. External projects can import `github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy` without pulling in the rest of `kube-agents`, and the repository builds a dedicated `kube-proxy` container image alongside `agent-sandbox` and `credential-proxy`.

---

## The design

### 1. Module and package layout

```text
k8s-api-proxy/
├── go.mod                        # module github.com/gke-labs/kube-agents/k8s-api-proxy
├── go.sum
├── cmd/
│   └── k8s-api-proxy/
│       └── main.go               # Calls proxyserver.Run with the build's version and no other option
└── pkg/
    ├── proxyserver/
    │   ├── server.go             # Run and Options: CLI flags, server lifecycle, wires pkg/k8sapiproxy + pkg/upstream + pkg/certreload
    │   ├── auth.go               # --auth-mode list, --jwt-* flags, authenticator chain, --partition-by-caller
    │   ├── clientcert.go         # --mtls-* and --requestheader-* flags, the certificate rule, the listener's client CAs
    │   └── tokens.go             # Workload Identity Federation and Application Default Credentials token source
    ├── k8sapiproxy/
    │   ├── handler.go            # Core http.Handler: auth -> route -> RequestInfo -> policy -> proxy
    │   ├── policy.go             # Verb allowlist, subresource denylist, dryRun=All check
    │   ├── secrets.go            # PartialObjectMetadata rewrite + Secret response redaction
    │   ├── cache.go              # Pluggable CacheStore, MemoryCacheStore, in-flight request coalescing, and RFC 9111/9211 cache
    │   ├── headers.go            # Strip Authorization, Impersonate-*, X-Remote-*, unsafe Upgrade headers; validate/append outbound User-Agent suffix
    │   ├── audit.go              # AuditSink interface, AuditEvent struct, and slog audit sink
    │   ├── metrics.go            # Closed-vocabulary Prometheus metrics collector
    │   ├── telemetry.go          # OpenTelemetry OTLP HTTP tracer setup
    │   └── transport.go          # CallerAuthenticator and UpstreamTransport interfaces, ErrAuthenticationUnavailable
    ├── tokenreview/
    │   └── tokenreview.go        # TokenReview CallerAuthenticator with TTL cache (the binary's)
    ├── certreload/
    │   └── certreload.go         # Server certificate, CA bundle and CA bundle union PEM files reloaded when rotated on disk
    ├── jwtauth/
    │   └── jwtauth.go            # Signed-JWT CallerAuthenticator against an issuer's JSON Web Key Set
    ├── mtlsauth/
    │   ├── mtlsauth.go           # Per-request client certificate verification and the single name field
    │   ├── clientcert.go         # Client-certificate CallerAuthenticator
    │   └── frontproxy.go         # Front-proxy CallerAuthenticator: allowed proxy certificate, identity from headers
    └── upstream/
        ├── upstream.go           # GKE HTTPS UpstreamTransport for in-cluster and fleet GKE clusters
        ├── gke.go                # Resolves gke_<project>_<location>_<cluster> via container.googleapis.com
        ├── static.go             # Static HTTP/HTTPS UpstreamTransport for single-upstream bridges
        └── tokenfile.go          # Rotating bearer token file a static upstream is sent
```

#### Core interfaces (`pkg/k8sapiproxy`)

```go
package k8sapiproxy

import (
	"context"
	"net/http"
)

// CallerIdentity describes an authenticated sandbox caller.
type CallerIdentity struct {
	Username string
	UID      string
	Groups   []string
	// Partition is a tenant the authenticator verified; Config.CallerPartition may separate by it.
	Partition string
	// Authenticator names the authenticator that admitted the caller; empty when it does not say.
	Authenticator string
	// Extra holds further verified attributes of the caller, under the authenticator's own keys;
	// pkg/tokenreview copies the TokenReview's status.user.extra. The default audit sink omits it.
	Extra map[string][]string
}

// ErrAuthenticationUnavailable is wrapped by an authenticator that could not decide, so the
// handler answers 503 rather than 401.
var ErrAuthenticationUnavailable = errors.New("caller authentication is unavailable")

// CallerAuthenticator verifies that an incoming request comes from an authorized sandbox.
type CallerAuthenticator interface {
	AuthenticateRequest(r *http.Request) (*CallerIdentity, error)
}

// UpstreamTransport forwards a sanitized Kubernetes API request to the target cluster.
// The request URL Path and RawQuery are already normalized to canonical kube-apiserver paths
// (for example, "/api/v1/namespaces/default/pods").
type UpstreamTransport interface {
	RoundTripCluster(ctx context.Context, clusterID string, req *http.Request) (*http.Response, error)
}

// AuditSink records structured Kubernetes API audit events.
// Implementations must be safe for concurrent use by multiple goroutines.
type AuditSink interface {
	Record(ctx context.Context, event AuditEvent)
}

// Mode controls which Kubernetes API verbs the proxy permits.
type Mode string

const (
	// ModeReadOnly permits get, list, and watch on resources, plus safe discovery paths.
	ModeReadOnly Mode = "read-only"
	// ModeReadOnlyWithDryRun additionally permits create, update, and patch when dryRun=All is set.
	// This is the mode that kube-agents uses.
	ModeReadOnlyWithDryRun Mode = "read-only-dry-run"
	// ModeReadWrite permits mutating verbs (create, update, patch, delete, deletecollection)
	// for external agent platforms that authorize writes, while still stripping caller auth/impersonation
	// headers, redacting Secret payloads, and refusing credential-minting subresources.
	ModeReadWrite Mode = "read-write"
)

// Config configures NewHandler.
type Config struct {
	Authenticator    CallerAuthenticator
	Upstream         UpstreamTransport
	Policy           Policy
	Audit            AuditSink
	Logger           *slog.Logger
	Metrics          *Metrics
	TracerProvider   trace.TracerProvider
	Cache            *CacheConfig
	Exclusions       *Exclusions
	Holds            *Holds
	// Authorize is the embedder's own per-request rule; an error is a 403 before the policy,
	// the cache, coalescing and the upstream.
	Authorize func(AuthorizeAttributes) error
	// ExtraCallerHeaders are further request headers stripped before forwarding.
	ExtraCallerHeaders []string
	// UserAgentSuffix is appended (space-separated) to outbound User-Agent headers.
	UserAgentSuffix string
	CallerPartition  func(*CallerIdentity) string
	MaxInFlight      int
	DefaultClusterID string
	// ConnectFailureTTL, when positive, is how long a cluster's requests are answered 502
	// without the upstream after two connection attempts, one after the other, failed;
	// zero, the default, and negative are off.
	ConnectFailureTTL time.Duration
}

// AuthorizeAttributes is what Config.Authorize decides on.
type AuthorizeAttributes struct {
	Request     *http.Request // as received, headers not yet stripped, without its body
	Caller      *CallerIdentity
	ClusterID   string
	RequestInfo *request.RequestInfo
}

// AuthorizeError lets Config.Authorize choose the audit reason and the caller's message.
type AuthorizeError struct {
	Reason  RejectionReason
	Message string
}
```

The handler decides in a fixed order: it authenticates the caller, computes `Config.CallerPartition`, splits the cluster ID from the path, checks `Exclusions` and `Holds`, classifies the request (`RequestInfo`), calls `Config.Authorize` when one is set, evaluates `Policy`, counts the request against its caller's limits and its group's when `Config.CallerLimits` sets any, takes an in-flight slot (a watch or another long-running request takes none), strips the caller's headers, appends `Config.UserAgentSuffix` when configured, and only then reaches the response cache, the in-flight coalescer and the upstream. `Config.Authorize` sits where it does for two reasons: after classification, because a rule on the verb or the resource needs it, and ahead of the cache and the coalescer, because both share responses across callers, so a check any later could serve a refused caller a response fetched for another. The existing checks keep their order, which is why exclusions and holds still answer before the hook. [`k8s-api-proxy/README.md`](../../k8s-api-proxy/README.md) owns how an embedder uses the hook, `CallerIdentity.Extra`, `Config.ExtraCallerHeaders`, and `Config.UserAgentSuffix`: what the hook is handed, what a refusal looks like, and which header names or suffixes are refused.

### 2. End-to-end request flow

```mermaid
sequenceDiagram
    participant K as Stock kubectl (in <agent>-shell pod)
    participant P as kube-proxy (pkg/k8sapiproxy)
    participant T as GKE HTTPS Transport (pkg/upstream)
    participant A as Target kube-apiserver

    K->>P: GET /clusters/gke_proj_loc_clu/api/v1/namespaces/default/secrets<br/>Authorization: Bearer <projected-sa-token>
    P->>P: 1. Verify caller token via CallerAuthenticator (TokenReview cache)
    P->>P: 2. Extract clusterID ("gke_proj_loc_clu") & normalize path ("/api/v1/namespaces/default/secrets")
    P->>P: 3. Refuse an excluded or held cluster (Exclusions, Holds)
    P->>P: 4. Parse RequestInfo (Verb="list", Resource="secrets", Version="v1")
    P->>P: 5. Call Config.Authorize when the embedder set one (403 on any error)
    P->>P: 6. Enforce Policy (allow "list"; rewrite Accept -> PartialObjectMetadata)
    P->>P: 7. Strip caller Authorization, Impersonate-*, X-Remote-* headers
    P->>T: 8. RoundTripCluster(ctx, "gke_proj_loc_clu", sanitizedReq)
    T->>A: GET /api/v1/namespaces/default/secrets<br/>Authorization: Bearer <upstream-gcp-or-ksa-token>
    A-->>T: 200 OK (PartialObjectMetadataList / SecretList)
    T-->>P: *http.Response
    P->>P: 9. Redact any residual .data, .stringData, last-applied-configuration
    P-->>K: 200 OK (Metadata only)
```

### 3. URL routing and multi-cluster addressing

Every request names its cluster in the path: `/clusters/{clusterID}/{k8s-path...}`.

- `{clusterID}` is the keyword `in-cluster`, a GKE context name matching `^gke_[a-z0-9-]+_[a-z0-9-]+_[a-z0-9-]+\z`, or a `kind-<cluster>` context name.
- `pkg/k8sapiproxy` extracts `{clusterID}` and rewrites `req.URL.Path` to `/{k8s-path...}` before running `RequestInfoFactory`.
- By default (`Config.DefaultClusterID == ""`, which operator-managed `kube-agents` deployments always use), a path that doesn't start with `/clusters/` is refused with `400 Bad Request`, naming the shape it needs. Every kubeconfig the sandbox builds already points each context at `/clusters/<context>`, the host's included, so a request without the prefix comes from a server URL configured without it, or from a client that dropped it. kubectl before 1.34 does that on `kubectl get --raw`, and a default cluster used to answer those fleet reads with the host's data and no error ([#4739](https://github.com/gke-labs/kube-agents/issues/4739)). Standalone single-upstream deployments (`--upstream-url` / `upstream.NewStatic`) set `Config.DefaultClusterID` to `in-cluster` (`SplitClusterPathWithDefault`) so bare `/api/...` paths and `/clusters/in-cluster/...` paths both route to the single static upstream.

Before parsing the path, `pkg/k8sapiproxy` rejects any request whose raw path contains `.` or `..` segments, empty internal segments (`//`), or percent-encoded slashes (`%2f`, `%2F`) with `400 Bad Request`. This guarantees that `RequestInfoFactory` and the upstream `kube-apiserver` interpret the URL path identically.

Once the cluster is known, and before policy, cache or upstream, two install-wide refusals apply, each answered as a `403` whose message ends in its `policy rule:` line and counted under that reason. A resource request gets the usual `Status`. A discovery path (`/api`, `/api/<v>`, `/apis`, `/apis/<g>`, `/apis/<g>/<v>`, `/version`, `/openapi/...`) gets the same message as `text/plain`, because client-go's discovery client can't decode a `Status` there and reports it as `unknown`, so `kubectl cluster-info` would hide the refusal; a text body becomes its error message:

| Rule                       | When                                                                                                                                            |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `scope.excluded-cluster`   | `spec.scope.exclude.clusters` names the cluster (`--scope-file`, `KUBE_PROXY_SCOPE_FILE`, the `scope.json` key of `<agent>-config`).            |
| `scope.exclude-unreadable` | The configured scope file can't be read or parsed; every cluster is refused until it can.                                                       |
| `scope.held-cluster`       | `spec.hold` names the cluster, or sets `all` (`--hold-file`, `KUBE_PROXY_HOLD_FILE`, the `hold.json` key of `<agent>-hold`). Quotes the reason. |
| `scope.hold-unreadable`    | The configured hold file can't be read or parsed; every cluster is refused until it can.                                                        |

Both files are ConfigMap directory mounts the proxy stats on every request and re-parses when they change, so an edit applies without a restart. An empty path refuses nothing. `in-cluster` is checked as `--exclude-host-cluster-id`. The credential broker refuses the same clusters under the same rule names (`scope_exclude.py`).

Both refusals are checked when a request starts. A watch, a followed log, or an `exec`, `attach`, `portforward` or `proxy` stream opened before an exclusion or a hold reached the proxy keeps running until it ends; the broker's relayed watcher streams behave the same way.

### 4. Sandbox `kubectl` and `kubeconfig` setup

In [`deploy/sandbox/Dockerfile`](../../deploy/sandbox/Dockerfile):

- The stock `kubectl` binary is installed at `/usr/local/libexec/kubectl`, with a thin `/usr/local/bin/kubectl` wrapper that, when `KUBE_PROXY_URL` is set and `--context` is passed, invokes `credential_proxy_client.py --ensure-kubectl-context` unless `/usr/local/libexec/kubectl-context-registered` finds that step's own record (written beside the kubeconfig under its lock) that it found the context current in these exact file bytes for this proxy URL, CA file and token file, at the helper's own record version, before `exec`ing the kubectl admission (`/usr/local/libexec/kubectl-admit`, [`agent-shell-sandboxing.md`](agent-shell-sandboxing.md#a-cost-check-in-front-of-kubectl)), which runs `/usr/local/libexec/kubectl`. The pinned version is 1.34 or later: before 1.34, `kubectl get --raw` replaced the server URL's path with the raw path, so a paged collection read through a `/clusters/<ctx>` kubeconfig reached the proxy with no cluster in it, which the proxy now refuses (section 3). The pin is 1.36, inside kubectl's one-minor skew for GKE 1.35, 1.36 and 1.37. The image build (`check_kubectl_base_path.py`) and the image's smoke test both prove the installed binary keeps the path. kubectl 1.36 prints no Events for a `describe` that matches more than one object unless `--show-events` is given, so the wrapper sets `KUBERC` to a root-owned preferences file the image installs ([`kubectl-kuberc.yaml`](../../deploy/sandbox/kubectl-kuberc.yaml)) on every call; its one entry defaults `describe` to `--show-events=true`. Because the wrapper sets the variable itself, and unsets `KUBECTL_KUBERC` (which switches preferences off when `false`), a call through the wrapper does not read a `KUBERC` the session exports or a `~/.kube/kuberc` it writes, and a `KUBECTL_KUBERC=false` the session exports does not turn the default off. This is a default for the agents, not a boundary: `--kuberc` on the command line still takes precedence, as any flag the session writes does, and a session that runs `/usr/local/libexec/kubectl` directly gets neither the admission nor this file; the brokered path refuses `--kuberc` and runs with preferences off, so the broker adds `--show-events=true` to a `describe` itself ([`credential-isolation-design.md`](../credential-isolation-design.md)). The session worker image's wrapper (`session-kubectl.sh`) does the same on every path that runs that image's kubectl.
- Only the kubeconfig's owner registers a context in it. `--ensure-kubectl-context` run by another user (root through `kubectl exec` into the shell pod, for example) changes nothing and makes no lock beside the file: a lock that root made is one the `agent` user cannot open. Where the file is missing, that user creates none. The client creates a default kubeconfig only in a folder that its caller owns. A kubeconfig that root made in the agent's folder is one the agent cannot add a cluster to. If the owner cannot open the lock, the step says so on stderr; the wrapper discards that step's stderr, so the line shows on `gcloud container clusters get-credentials`, which does the same merge, and on a direct run. `sandbox-entrypoint` removes a lock left on the volume at pod start, before any session can hold it.
- A `get-credentials` with no `--kubeconfig` and no `KUBECONFIG` writes its per-target file and its shell's pin only in a `${HERMES_HOME:-/opt/data}/.kubeconfigs` that its caller owns, or in `$KUBE_AGENTS_KUBECONFIG_DIR` when that is set (a profile worker's `/scratch/.kubeconfigs`, #7462), under the same owner check. The client makes that folder, when it is missing, only below a folder that belongs to the caller or to root: a session pod's home can be a mount that root made for the pod's user. Root in the shell pod thus makes no `.kubeconfigs` in the agent's home and writes nothing in the agent's one; its command still exits 0, and stderr tells it to name a file of its own. A destination that the caller names with `--kubeconfig` or `KUBECONFIG` is written as given, with no owner check: the caller chose that file.
- `/opt/credential-proxy/bin/kubectl` is removed; `/opt/credential-proxy/bin/gcloud` remains a symlink to `/usr/local/bin/credential-proxy-exec`.
- No client-side `kubectl` `exec` auth plugin (such as `gke-gcloud-auth-plugin`) is installed in the sandbox. Running `gke-gcloud-auth-plugin` inside the sandbox would place the upstream Google Cloud access token (**Asset A1**) inside the untrusted environment. Instead, `kube-proxy` attaches the upstream token outside the sandbox.

In the sandbox, `kubectl` uses a credential-free `kubeconfig` where every cluster entry points at the `<agent>-kube-proxy` Service over HTTPS, trusts the operator-generated CA certificate mounted at `/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt`, and authenticates with the sandbox pod's projected `ServiceAccount` token (`CREDENTIAL_PROXY_TOKEN_FILE`, mounted at `/var/run/secrets/kubeagents/credential-proxy/token`):

```yaml
apiVersion: v1
kind: Config
current-context: gke_my-project_us-central1_host-cluster
clusters:
  - name: gke_my-project_us-central1_host-cluster
    cluster:
      server: https://platform-agent-kube-proxy:8443/clusters/gke_my-project_us-central1_host-cluster
      certificate-authority: /var/run/secrets/kubeagents/kube-proxy-ca/ca.crt
users:
  - name: kube-proxy-caller
    user:
      tokenFile: /var/run/secrets/kubeagents/credential-proxy/token
contexts:
  - name: gke_my-project_us-central1_host-cluster
    context:
      cluster: gke_my-project_us-central1_host-cluster
      user: kube-proxy-caller
```

(`client-go` sends `tokenFile` bearer tokens only over `https://` connections. The operator generates an ECDSA CA and server certificate in the `<agent>-kube-proxy-tls` Secret, mounts `tls.crt` and `tls.key` into `<agent>-kube-proxy`, mounts `ca.crt` read-only into `<agent>-shell`, and publishes `ca.crt` in the `<agent>-kube-proxy-ca-bundle` ConfigMap, which session pods mount when the session pods' cluster view is on (the session route's default, or the operator's `A2A_SESSION_CLUSTER_VIEW=true`).)

One `kubeconfig` carries neither `certificate-authority` nor `tokenFile`: the one written for the `worker-adapter` loopback proxy on an `AgentProfile` worker, a plain-HTTP server on `127.0.0.1` that attaches the credentials itself ([section 11](#11-deployment-topology-in-kube-agents)). The rest of this section describes every other caller.

How multi-cluster context switching works:

1. **`sandbox-entrypoint`**: On startup, writes the default `kubeconfig` at `/opt/data/.kubeconfig` (and sets `KUBECONFIG=/opt/data/.kubeconfig`) seeded with `KUBE_CONTEXT_NAME`, `certificate-authority: /var/run/secrets/kubeagents/kube-proxy-ca/ca.crt`, and `tokenFile: /var/run/secrets/kubeagents/credential-proxy/token` (from `CREDENTIAL_PROXY_TOKEN_FILE`).
2. **`gcloud container clusters get-credentials`**: When the agent runs `gcloud container clusters get-credentials <cluster> --location=<loc> --project=<proj>`, `credential_proxy_client.py` checks that the cluster exists and is running with one `/v1/gcp/` relay read (a call that does not name the cluster, location and project in full, or any other answer, goes to the broker's `gcloud` as before) and writes a `kubeconfig` entry whose `server:` points to `${KUBE_PROXY_URL}/clusters/gke_<project>_<location>_<cluster>`, whose `certificate-authority:` points to `/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt`, and whose `user:` (`kube-proxy-caller`) references `tokenFile` from `CREDENTIAL_PROXY_TOKEN_FILE`. No cluster credentials or GCP tokens ever enter the sandbox.
3. **Stock `kubectl config` commands**: An agent or script can also register any fleet cluster directly inside the sandbox with `kubectl config set-cluster gke_<project>_<location>_<cluster> --server="${KUBE_PROXY_URL}/clusters/gke_<project>_<location>_<cluster>" --certificate-authority=/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt`.

### 5. Caller authentication (`pkg/tokenreview/tokenreview.go`)

`kube-proxy` authenticates every request from the sandbox or session pod before inspecting the Kubernetes API path:

1. Reads `Authorization: Bearer <caller-token>` from the incoming request and immediately deletes the `Authorization` header so the caller's token can never travel upstream.
2. Verifies the token against the host cluster's `authentication.k8s.io/v1` `TokenReview` API with `spec.audiences` set to all configured audiences (`CREDENTIAL_PROXY_AUDIENCE` for `<agent>-shell`, plus `CREDENTIAL_PROXY_SESSION_AUDIENCE` when the session pods' cluster view is on (the session route's default, or the operator's `A2A_SESSION_CLUSTER_VIEW=true`), plus `CREDENTIAL_PROXY_PROFILE_AUDIENCE` in the `kube-proxy` binary when the task credential gate is on, which the operator turns on in an install with `AgentProfile` identities (section 5a)).
3. Checks `AudienceCallers` so `status.user.username` matches the allowlist bound to the specific audience that authenticated (`CREDENTIAL_PROXY_ALLOWED_CALLERS` for `CREDENTIAL_PROXY_AUDIENCE`, `CREDENTIAL_PROXY_SESSION_CALLERS` for `CREDENTIAL_PROXY_SESSION_AUDIENCE`, and the keys of the profile identity map for `CREDENTIAL_PROXY_PROFILE_AUDIENCE`). An embedding binary adds an audience and its callers through `proxyserver.Options.AudienceCallers`; one the server already accepts is a startup error (an `*AudienceCallersError`, which the `kube-proxy` binary rewords to name the two variables its operator set), not a union of the caller lists, so an embedder cannot widen who the proxy's own audience or the session audience admits.
4. Caches verified token results (`sha256(token)`) in memory for `min(10s, tokenExpiry)` (`defaultTokenReviewCacheTTL`) so repeated `kubectl` calls do not block on `TokenReview` round trips.
5. Holds the request to the pod the token was issued to ([`pkg/tokenreview/podbinding.go`](../../k8s-api-proxy/pkg/tokenreview/podbinding.go)). The `TokenReview` of a projected token names its pod in `status.user.extra` (`authentication.kubernetes.io/pod-name` and `pod-uid`). `kube-proxy` reads that pod (`get` on pods in the caller's namespace, which is its `ServiceAccount`'s), checks its UID, and requires the request's direct TCP peer to be one of its `status.podIPs` (or `status.podIP`). The peer is the connection's own address, never a header: nothing fronts `kube-proxy`, and the sandbox and session pods dial its ClusterIP Service directly, which keeps the source address. A token that names no pod, a pod that is gone, unreadable or stopped (`Succeeded` or `Failed`), a UID that does not match, an API error, or a peer that is not one of the pod's addresses gets the same `401` as an unknown token. A `403` on the pod read also logs, at most once a minute per namespace, the permission and namespace. A matched pod's addresses are reused for the `TokenReview` cache's TTL (at most 30 seconds); a refusal is not cached, concurrent lookups of one pod share one read, and one pod and UID is read at most once a second, so a token refused on the read costs one read a second however often it is sent. In a chain (`--auth-mode=token-review,jwt`) this refusal is final: the token never reaches the next authenticator. The `jwt` authenticator also refuses any token carrying the `kubernetes.io` claim, which every Kubernetes `ServiceAccount` token carries, so in either order a pod's token is admitted only by `token-review` and only from its pod.
6. Returns the review's `status.user.extra` as `CallerIdentity.Extra`, so a `Config.Authorize` can decide on more than the caller's name, such as the pod a pod-bound token belongs to.

**`kubectl port-forward` to `kube-proxy` is refused.** A request that reaches `kube-proxy` through a port-forward arrives from the forwarding path, not from the pod its token was issued to, so it fails the pod check above even with a valid sandbox token. To run `kubectl` the way the agent does, run it inside the sandbox (`kubectl exec -it <agent>-shell-0 -c shell -- kubectl ...`), where the pod's own token and address match; to inspect the cluster as an operator, use your own credentials against the API server directly.

**Why the projected `ServiceAccount` token is not a cluster credential**:
The token mounted at `/var/run/secrets/kubeagents/credential-proxy/token` is a short-lived Kubernetes projected `ServiceAccount` JWT bound to `aud: ["kubeagents-credential-proxy"]` (or `aud: ["kubeagents-credential-proxy-session"]` on session pods). It is not a Kubernetes API token (`aud: "https://kubernetes.default.svc"`) and not a Google Cloud access token (**Asset A1**). If a caller attempts to present this token directly to `kube-apiserver`, `kube-apiserver` rejects it because the audience does not match.

**Caller authentication across sandbox substrates**:
Because `Config.Authenticator` is an interface (`CallerAuthenticator`), deployments can choose the caller authentication mechanism that matches their sandbox boundary:

- **Projected `ServiceAccount` JWT (`TokenReview`)**: Default for multi-pod Kubernetes sandboxes (`kube-agents`).
- **Signed JWT from the sandbox platform (`pkg/jwtauth`, `--auth-mode=jwt`)**: The platform mints a per-sandbox token (for example an agent runtime's actor token, injected at its egress gateway); the proxy verifies it against the issuer's key set, issuer, audience and expiry, with no call back to the issuer per request. The key set URL is configured (`--jwt-jwks-url`) or discovered from `<issuer>/.well-known/openid-configuration`, read again on every key set fetch, whose `issuer` must equal the configured one and whose `jwks_uri` must be `https://`; redirects stay on `https://` and on the host being fetched. The username, UID, groups and partition are read from claim paths (`--jwt-username-claim`, `--jwt-uid-claim`, `--jwt-groups-claim`, `--jwt-partition-claim`), where dots separate nested keys and `\.` is a dot inside a key. `--jwt-required-sub-prefix` and `--jwt-allowed-partitions` narrow who is admitted, a bearer token over 16 KiB is refused unparsed, and a token whose unverified `iss` is not the configured issuer is refused before any key set lookup, so another authenticator's tokens never make the proxy fetch from or wait on this issuer. [`k8s-api-proxy/examples/egress-gateway/`](../../k8s-api-proxy/examples/egress-gateway/) is a reference deployment of this mode behind such a gateway.
- **Several authenticators in order (`--auth-mode=token-review,jwt`)**: For a migration or a deployment with mixed sandbox runtimes, the binary tries the listed bearer-token authenticators in order and admits the caller the first one accepts. When none does, it answers `503` if any of them could not decide and `401` only when every one refused. Each authenticator sees the request's original `Authorization` header, and the audit record's `caller_authenticator` says which one admitted the caller, since two authenticators can name different callers alike.
- **Workload mTLS (`pkg/mtlsauth`, `ClientCertAuthenticator`, `--auth-mode=mtls`)**: The sandbox authenticates to `kube-proxy` with a client TLS certificate, such as a SPIFFE X.509-SVID or the certificate of a Kubernetes `podCertificate` projected volume, without reading a bearer token file. The binary configures it with `--mtls-client-ca-file`, `--mtls-identity-source`, `--mtls-allowed-identities` and `--mtls-required-uri-prefix`. Four choices shape it:
  - _One identity field._ The username is read from the field the configuration names (`uri`, `dns` or `cn`) and from no other. A fallback chain (the URI, else the DNS name, else the common name) lets whoever can obtain a certificate that lacks the preferred field choose which namespace their name is read from, and two fields can hold the same text for different principals. For the same reason a certificate with two values in the field is refused rather than read by position, as SPIFFE validators refuse an SVID with two URI SANs. Names are compared exactly. A URI name is the certificate's own text with the scheme in lower case and nothing else changed, and it must have a scheme, no userinfo, query or fragment, no percent-encoding, no `.` or `..` path segment, and the form Go's `net/url` writes it back in; a certificate whose URI is anything else is refused, and a configuration entry that is fails at construction, so two spellings never stand for one username. X.509 name constraints do not apply to the subject common name, so with `cn` a name-constrained CA in the bundle can still issue any name.
  - _Verification on every request, in addition to the handshake._ The listener must verify the client certificate when the connection opens (`tls.VerifyClientCertIfGiven` or `tls.RequireAndVerifyClientCert` against the union pool below); a listener that only requests one would let a peer no CA vouches for make every request pay for a chain search, and as a bound of its own the authenticator refuses a peer that presented more than eight certificates. The TLS handshake checks a certificate once, and an HTTP/2 connection can outlive both the certificate and the CA that signed it. The authenticator verifies the leaf and the intermediates the peer sent against its current CA bundle, for client authentication, at the current time, on each request, so expiry and a CA rotated out of the bundle take effect on connections that are already open. The cost is one chain verification per request, with no network call, so the authenticator is never unavailable: a bundle that stops loading keeps the last good one (`pkg/certreload`). Revocation lists and OCSP are out of scope; withdrawing trust means short-lived certificates or rotating the CA.
  - _A CA bundle per authenticator._ The listener has to advertise and accept the union of every client CA (`certreload.NewCAPoolUnion`), so a handshake that succeeded says only that some configured CA signed the certificate. Each authenticator therefore verifies against its own bundle, and a certificate from another authenticator's CA is a plain refusal that a chain follows with the next authenticator.
  - _Filters instead of trust in the whole CA._ `AllowedIdentities` (exact) and `RequiredURIPrefix` (a URI with a scheme and a host that must end in `/`, so it cannot match a longer trust domain or path segment, or every trust domain) narrow which of the CA's certificates are callers; without them every client certificate the CA issues is admitted.
- **Authenticating front proxy (`pkg/mtlsauth`, `FrontProxyAuthenticator`, `--auth-mode=requestheader`)**: An egress gateway or mesh proxy authenticates the sandbox itself and forwards the request over mutual TLS with the caller's username, UID, groups and partition in request headers, the pattern of the Kubernetes API server's request-header authentication. The proxy's certificate is verified per request as above, against a CA bundle of its own (the library takes any bundle; the binary's rule for a CA shared with `mtls` is below), and its name (one field, as above) must be in a required allowlist. Trusting a front proxy means believing whatever identity it sends: a compromised or misconfigured proxy, or any other holder of a certificate with an allowed name, can act as every caller and choose every partition. That is why the CA is separate from the one that signs workloads (a workload certificate must never verify as a proxy), why the allowlist cannot be empty, and why the header names are configuration with no defaults: the deployment names headers its proxy is known to overwrite. Stripping them before the request is forwarded is the embedder's obligation: it passes the authenticator's `HeaderNames()` to `Config.ExtraCallerHeaders`, and the constructor accepts only names that field takes (`ValidateCallerHeaderNames`). The binary does so for the headers its `--requestheader-*-headers` flags name, merged with an embedding binary's `Options.ExtraCallerHeaders`. The headers fail closed: a missing, empty or repeated username (or UID or partition, once configured) refuses the request, and that refusal wraps `ErrCallerRefused` so it ends a chain, because a request from an allowed proxy that names no caller must not be admitted by a later authenticator on a bearer token the proxy only passed along. A peer that is not an allowed proxy is the opposite case: its headers are ignored and the request goes to the next authenticator. The final refusal binds only the authenticators after this one, so it must come first in a chain: with `TokenReview` or the JWT authenticator ahead of it, a request from an allowed proxy that forwards a bearer token is admitted under the token's identity and the empty partition. The binary therefore tries `requestheader` first whatever order `--auth-mode` lists; its chain is not exported, so an embedder that combines these authenticators writes its own chain that stops at `ErrCallerRefused`. Only the header failures of a proxy that verifies now are final: a proxy whose certificate expired or whose CA was rotated out of the bundle is a peer like any other, so its requests fall through, and a bearer-token authenticator behind it would admit a request the proxy forwards with the caller's own `Authorization` header under the token's identity and that authenticator's partition. An embedder therefore does not chain a bearer-token authenticator behind the front proxy on a listener where the proxy forwards callers' `Authorization`, or has the proxy strip it. A name that the allowlist or prefix of either authenticator rejects is also a plain refusal, by choice, so that a chain can admit the caller another way, as the JWT authenticator's filters do.
- **The binary's certificate modes (`pkg/proxyserver/clientcert.go`)**: `--auth-mode` takes `mtls` and `requestheader` alone or in a list with each other, `token-review` and `jwt`. Five decisions are the binary's own, on top of the library's:
  - _The listener._ With either mode the listener must serve TLS, and each handshake asks for a client certificate and verifies one that is given (`tls.VerifyClientCertIfGiven`, set per handshake through `GetConfigForClient`) against `certreload.NewCAPoolUnion` over the listed modes' CA files. It requires none, so kubelet probes of `/_kube_proxy/healthz` and bearer-token callers still connect, and a rotated CA file applies to the next handshake without a restart. With neither mode the TLS configuration is unchanged and no peer is asked for a certificate.
  - _A fixed order._ The authenticators are tried as `requestheader`, `mtls`, then `token-review` and `jwt` in the order listed. The order of `--auth-mode` is not read for the first two, because the front proxy's final refusal protects only what follows it; rejecting a list written in another order was the alternative, and would have added a startup error without adding safety.
  - _A certificate decides the lane._ A request whose connection presented a client certificate is admitted by `requestheader` or `mtls` or answered `401`; `token-review` and `jwt` are consulted only for a connection without one. This closes the gap the library leaves open above: a front proxy whose certificate expired or lost its CA on an open connection is no longer admitted by its forwarded token, because the connection still carries the certificate it opened with. The cost is that a peer presenting a certificate under a client CA cannot fall back to a bearer token on that connection, where the library's plain refusals alone would allow it; a workload meant to authenticate with a token connects without a certificate. `token-review`'s pod check is unaffected: its callers present no certificate, and a ServiceAccount token forwarded by a front proxy was already refused there, since the request's peer is the proxy and not the pod.
  - _Names and records._ Listed with any other mode, `mtls` requires `--mtls-identity-source=uri` and `--mtls-required-uri-prefix`, so a certificate cannot carry a username another authenticator issues (`system:serviceaccount:<namespace>:<name>`). The audit record's `caller_authenticator` is `mtls` or `requestheader` for the callers they admit, and a changed client CA file that does not load is counted in `kubeagents_kube_proxy_certificate_reload_failures_total`. In the `kube-proxy` binary the task credential gate (section 5a) keys on the caller's username whichever mode admitted it, so a front proxy that names a worker's ServiceAccount username gets that worker's gate and limits.
  - _One CA under both modes._ The library asks that the front proxies' CA sign nothing else, and the binary checks what it can: with both modes listed, when the two CA flags name one file or the two bundles hold a certificate with the same bytes, it refuses to start if `--mtls-identity-source` and `--requestheader-name-source` differ, because a workload's certificate could then carry an allowed front proxy's name in the other field, and it starts with a warning when they are equal, where the allowed names are all that separates a front proxy from a workload. Bundles that come to share a certificate through a reload are warned of once per occurrence, at the handshake that finds the client CAs reloaded, since the proxy cannot refuse by then. Two different certificates of one CA key, and a CA both bundles reach through cross-signed intermediates, are not detected.
- **Caller partitions (`--partition-by-caller`)**: `--partition-by-caller` sets `Config.CallerPartition`, so the response cache and the in-flight coalescer of section 8a share nothing across partitions. `partition` separates callers by `CallerIdentity.Partition`: a tenant the JWT authenticator verified (`--jwt-partition-claim`) or an allowed front proxy named (`--requestheader-partition-headers`). It requires the flag of each of those two modes that is listed, and refuses `mtls`, whose callers have no partition. `username` separates them by `CallerIdentity.Username` under whichever single authenticator is configured; it is refused with more than one mode in `--auth-mode`, where two authenticators could name different callers alike. The default, `none`, keeps every caller in one partition, which is what the operator-managed deployment runs.
- **Host-local network isolation (`veth` pair or Unix domain socket)**: When `kube-proxy` runs on the host or hypervisor boundary for a single local sandbox (such as a local VM or NVIDIA OpenShell supervisor), binding `kube-proxy` to the dedicated host-side interface or socket authenticates the caller by transport endpoint (`--auth-mode=none` or a caller-provided `CallerAuthenticator`).

### 5a. Task credential gate for profile workers (`kube-proxy/taskgate`)

The `kube-proxy` image does not run `cmd/k8s-api-proxy`. It runs [`kube-proxy/cmd/kube-proxy`](../../kube-proxy/cmd/kube-proxy/), a second main package in a module of its own that calls the same `proxyserver.Run` with `Options.UserAgentSuffix` set to `kube-agents/<version>` (`kube-agents/dev` without a valid build version), the credential's header in `Options.ExtraCallerHeaders`, and, when the gate is on, `Options.Authorize` set to the task credential gate, `Options.AudienceCallers` binding the profile audience to the gate's workers, and `Options.CallerLimits` holding each worker pod, and all of them together, to limits (section 11, "Per-caller and group limits"). The gate lives outside `k8s-api-proxy/` because it imports `a2a/taskcred` and knows the `AgentProfile` identity model, and that module stays free of kube-agents imports so other platforms can take it alone. The release archives still build the generic binary, and so does a second image, `k8s-api-proxy` ([`deploy/k8s-api-proxy/Dockerfile`](../../deploy/k8s-api-proxy/Dockerfile)), published, signed and promoted beside `kube-proxy` from the same commit for platforms other than kube-agents. It is in the release image list (`REQUIRED_RELEASE_IMAGES`), so a release tags it `X.Y.Z`, signs it and attaches its SBOM, and a failed build of it fails that commit's publish. No install pulls it, so it is not in `images.json`, which `make mirror-images` copies from.

The gate applies only to callers the profile identity map (`CREDENTIAL_PROXY_PROFILE_IDENTITIES`) names: a worker is a caller whose username is a key of the map, whichever `--auth-mode` entry admitted it. Every other caller the proxy admits, the shell sandbox and session pods included, is never asked for a credential, and an empty map in the environment turns the gate off; a map read from a file keeps it on (below). The same map decides who is admitted as a worker: with the gate on, the binary accepts the profile audience (`CREDENTIAL_PROXY_PROFILE_AUDIENCE`, the audience the broker gives the profile role by) from exactly the map's keys, so a caller admitted for that audience is always a caller the gate checks, and a ServiceAccount with a valid profile-audience token and no map entry is refused at authentication, as the broker refuses it. A map key that is also in the proxy's own or the session callers, or a profile audience equal to one of those audiences, stops the binary at startup (with the map read from a file, a key in another caller list is refused for the profile audience on each request instead), as does a map that names a worker with no profile audience and a gate without `token-review` in `--auth-mode`. What remains ungated is a caller admitted through another audience and absent from the map, so a worker ServiceAccount belongs in the map and in no other caller list. Worker pods are held to their address like every TokenReview caller, which needs `get` on `pods` for the proxy's ServiceAccount in the workers' namespace. A worker's request must carry the task credential the dispatcher minted for the task it is running, once, in `X-Kube-Agents-Task-Credential`. The gate verifies it with `taskcred.Verify` for the `credential-proxy` audience, binds its pod name and UID to `CallerIdentity.Extra` and its profile and tier to the identity map entry, and requires its target, written `gke_<project>_<location>_<cluster>`, to equal the cluster ID the request addresses. A credential that names no cluster, a report credential or a claims-only one, is refused. A request on a path with no `/clusters/<id>` prefix is refused too: with a default cluster it never matches a task's target, and without one it is an invalid route. Because the hook runs before the response cache and the coalescer (section 1), a worker confined to one cluster is never served a response another caller fetched from a different one.

This is the rule the credential broker applies to a worker's brokered `kubectl` (`ProfileTaskGate` in `credential_proxy.py`, `task_credential.py`), read from the same four environment variables (three configure the gate; the fourth, the profile audience, admits rather than gates), with one deliberate difference: the broker admits a worker with no credential to commands that reach no cluster, and the gate refuses it, since every request at the proxy reaches one. The gate also follows `taskcred.Verify` where the broker's Python verifier is stricter about encoding (non-canonical base64url, a JSON `null`, extra header keys).

The credential is checked once, when a request starts. A watch, a log follow or an upgraded connection opened under one task keeps streaming after its credential expires and after the pod moves on to another task, so the component that attaches the credential must close the worker's connections when a task ends. Route validation, exclusions and holds answer before the hook, so a worker with no credential still receives those refusals; [`k8s-api-proxy/README.md`](../../k8s-api-proxy/README.md) owns that ordering.

A refusal is `403 Forbidden` with a fixed message and the audit reason `caller.task-credential` (no credential, more than one, one that fails verification or binding, a former worker a reload of the identity file took out of the map, one with no target, or one whose target names a project and no cluster) or `caller.task-target` (another cluster); the verifier's detail goes to the audit record's `error` only, and the credential is never logged. The hook cannot add fields to the proxy's audit record, so an admitted request is logged separately with its task id and the credential's `jti`. The gate is off unless the identity map is set. The operator sets it on `<agent>-kube-proxy` in an install with `AgentProfile` identities, from the value it renders the broker's profile role from, read once per reconcile, so the two name the same workers, trust the same signing key and share one lifetime ceiling ([section 11](#11-deployment-topology-in-kube-agents)). There the gate is on, and the operator sends the workers' `kubectl` to the proxy once its side in the profile namespace is in place ([section 11](#11-deployment-topology-in-kube-agents)). Before that, worker pods are given no `KUBE_PROXY_URL` and the profile namespace's egress `NetworkPolicy` does not admit `<agent>-kube-proxy`. Under the operator's `A2A_PROFILE_KUBE_PROXY=false` worker pods are given no `KUBE_PROXY_URL` either, while the egress rule follows the gate. On an install whose network plugin does not enforce `NetworkPolicy`, a worker that dials the Service directly with its own token and task credential is admitted for its task's cluster all the same. In an install without profiles the gate is off. With the gate off the image runs the same server with the same flags as the generic binary, differing in these respects: it is built in the `kube-proxy` module, so a dependency both modules require resolves to the higher of the two versions; the `a2a` credential libraries are linked in; the credential header is stripped from every caller's request; and `Options.UserAgentSuffix` is set to `kube-agents/<version>` (`kube-agents/dev` without a valid build version) for forwarded requests and proxy-originated discovery, token-exchange, and host-cluster API calls. [`kube-proxy/README.md`](../../kube-proxy/README.md) owns the configuration and the startup failure modes.

The identity map can come from a file instead (`CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE`), so the map changes without a restart. Set, the file is the only source of the map and the gate is on. The profile audience is required, but without it the binary still starts: it admits no worker, serves every other caller, and reports its generation as `unconfigured`, so a configuration slip refuses workers without taking down every agent's `kubectl`. The binary re-reads the file when it changes. The profile audience's callers are a `tokenreview.CallerSet` it replaces on each reload (`proxyserver.Options.ReloadableAudienceCallers`), so a ServiceAccount a reload adds is admitted on its next request and one it drops is refused at authentication. A worker a reload drops, or gives another profile or tier, has its open long-running requests closed through `k8sapiproxy.Streams`, and a request of its that was already past authentication is refused by the gate rather than passed as a caller outside the map: the gate remembers every username a reload took out until a later map names it again. A file that can't be read or parsed, is blank, or (with `CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256` set) has another SHA-256 and adds or changes a worker keeps the map last loaded (a map that only takes workers away loads, so an unbind is not held to the roll that brings the new value), and one missing or bad at startup leaves the gate on with no workers; the binary never exits over the file. The metric `kubeagents_kube_proxy_profile_gate_info` carries the loaded map's generation, the SHA-256 of the file's bytes, which a bad file never changes, so a reader can confirm that every replica has loaded a given map.

An admitted worker's request is then held to the log read rule, the rule the broker applies to a worker's `kubectl logs` (`check_log_namespaces` in `task_confinement.py`): a log read by the profile role does not return the container logs of the profile namespace or of the platform namespace. At the proxy a container log is a request for the `log` subresource of `pods`, so the gate refuses that request when its namespace is the namespace of the worker's ServiceAccount or the platform namespace. The operator renders the platform namespace on `kube-proxy` as `KUBE_DEFAULT_NAMESPACE`, the variable the broker reads it from. A gate that cannot name the two namespaces starts and refuses each worker log read, and so does a log request whose namespace is empty or not a namespace name. The refusal is `403 Forbidden` with a fixed message and the audit reason `caller.profile-log-read`, the broker's rule id. A log read in another namespace, every other read of a worker, and each caller the identity map does not name are not held to the rule.

Four of the broker's per-task limits have no counterpart on this path, and that difference is accepted: the ceiling on a task's calls, the loop breaker for a command that keeps failing, the deadline of one call, and the cap on its output. A worker's requests are bounded here by the per-pod and group limits (section 11) and by the wrapper's memory admission in its pod.

A routed worker's `kubectl` never reaches the broker, so each rule the broker applies to a profile caller's `kubectl` is recorded in [`tests/conformance/fixtures/profile-kubectl-rules.json`](../../tests/conformance/fixtures/profile-kubectl-rules.json) with its counterpart on this path, the reason it needs none or the recorded decision that it has none, or as a gap. A conformance row reads the broker's side from its source (the rule constants, tables and branches of the exec route that name the profile role, the calls in the exec handler's profile block and the rule constants of the modules they reach, the confinement refusals, and the `kubectl` policy rule ids) and fails when one of them is not in the file. It does not see a clause added to an existing function under an existing rule id that raises no new refusal, a limit in the executor, or a condition widened in place; such a change needs its entry written by hand, and the file marks the entries no derived site guards. The session role has no such file because the broker runs no `kubectl` for it: another row pins the session and shell roles to `gcloud` alone on the exec route, so admitting `kubectl` there for either fails until the pin is changed by hand, which is where its broker rules get compared with this path's.

### 6. Request parsing and L7 verb policy (`pkg/k8sapiproxy/policy.go`)

`pkg/k8sapiproxy` constructs a `request.RequestInfoFactory` configured with `APIPrefixes: sets.NewString("api", "apis")` and `GrouplessAPIPrefixes: sets.NewString("api")`.

Every request is classified as either a **resource request** (`info.IsResourceRequest == true`) or a **non-resource request** (`info.IsResourceRequest == false`). `pkg/k8sapiproxy` supports three modes (`read-only`, `read-only-dry-run`, and `read-write`) so external agent platforms can select their posture. In `kube-agents`, the operator always configures `kube-proxy` with `read-only-dry-run` (`ModeReadOnlyWithDryRun`) so agents can validate manifests with `kubectl apply --dry-run=server` without mutating cluster state:

| Request class          | Allowed in `read-only`                                                                                                                     | Allowed in `read-only-dry-run` (`kube-agents` default)                                                         | Allowed in `read-write`                                                                                                                                                                         | Refused in all modes (`403 Forbidden`)                                                                                                                                             |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Non-resource paths** | `GET` or `HEAD` on `/api`, `/apis`, `/version`, `/openapi/v2`, `/openapi/v3`, `/openapi/v3/*`, `/healthz`, `/livez`, `/readyz`, `/metrics` | Same as `read-only`                                                                                            | Same as `read-only`                                                                                                                                                                             | Any other non-resource path (`/debug/*`, `/logs/*`) or any non-`GET`/`HEAD` method                                                                                                 |
| **Resource verbs**     | `get`, `list`, `watch`                                                                                                                     | `get`, `list`, `watch`, plus `create`, `update`, `patch` **only when** query parameter `dryRun=All` is present | `get`, `list`, `watch`, `create`, `update`, `patch`, `delete`, `deletecollection`                                                                                                               | `proxy`, `connect` (and mutations without `dryRun=All` in `read-only` / `read-only-dry-run`)                                                                                       |
| **Subresources**       | Safe read subresources (`status`, `scale`, `log` via `get`, `list`, `watch`)                                                               | `status` and `scale` with `dryRun=All`                                                                         | `status`, `scale`, `log` (`get`, `list`, `watch`), `eviction` (`create`), plus `exec`/`attach`/`portforward`/`proxy` when `AllowUpgradeSubresources` (`-allow-upgrade-subresources`) is enabled | `exec`, `attach`, `portforward`, `proxy` (unless `ModeReadWrite` with `AllowUpgradeSubresources`), `ephemeralcontainers`, `binding`, `token` (`serviceaccounts/token`), `approval` |

With `RedactSecrets` on, `update` and `patch` on `Secret`s and on Config Connector `containerclusters` and `containernodepools` are refused in every mode, dry run included ([section 7](#7-secret-metadata-rewrite-and-response-redaction-pkgk8sapiproxysecretsgo), [section 7a](#7a-config-connector-node-metadata-pkgk8sapiproxynodemetadatago)).

**Read method enforcement**:
A resource request that `info.Verb` names `get`, `list`, or `watch` is admitted only with the HTTP method `GET` or `HEAD`, in every mode. Any other method is refused with the reason `verb_blocked`.

**Dry-run query enforcement**:
When `Mode == ModeReadOnlyWithDryRun` and `info.Verb` is `create`, `update`, or `patch`:

- The proxy parses the raw query with `url.ParseQuery` (`HasStrictDryRunAll`) and refuses a query that does not parse or that contains `;`.
- It admits the request only when `dryRun` has exactly one value and that value is `All`. It does not rewrite the outbound query: the query that passed the check is the query that `kube-apiserver` receives.

**Native Kubernetes refusal responses**:
When the policy blocks a request, `kube-proxy` returns HTTP `403 Forbidden` with a standard `metav1.Status` JSON body (a scope refusal on a discovery path is the exception: plain text, section 3):

```json
{
  "kind": "Status",
  "apiVersion": "v1",
  "metadata": {},
  "status": "Failure",
  "message": "kube-proxy policy blocked verb \"delete\" on resource \"pods\": this proxy enforces read-only cluster access. This is a permission boundary, not an error to work around: the change is refused however it is attempted.\npolicy rule: kubernetes.read-only\npolicy verb: delete",
  "reason": "Forbidden",
  "code": 403
}
```

Because `kubectl` natively renders `metav1.Status` responses, the agent sees a clean `Error from server (Forbidden): ...` message with exit code `1`.

### 7. `Secret` metadata rewrite and response redaction (`pkg/k8sapiproxy/secrets.go`)

When `Config.RedactSecrets` is enabled (the default) and `RequestInfo` matches core `v1` `secrets` (`info.APIGroup == "" && info.APIVersion == "v1" && info.Resource == "secrets"`):

1. **Subresource refusal**: Any subresource on a `Secret` is refused with `403 Forbidden`.
2. **Request header rewrite (Layer 1 — server-side stripping)**:
   - Deletes `Accept-Encoding` so `net/http.Transport` manages transparent gzip decompression and the upstream response arrives uncompressed for JSON inspection.
   - If the caller requested a table (`as=Table` in `Accept`, used by `kubectl get secrets`), the proxy preserves `as=Table` because `kube-apiserver`'s `Secret` table printer only returns `NAME`, `TYPE`, `DATA` (count), and `AGE`.
   - For all other `Accept` headers on `get`, `list`, `create`, `update`, and `patch` (such as `kubectl get secret foo -o yaml` or `-o json`, `kubectl apply --dry-run=server`, or `--raw /api/v1/secrets`), the proxy rewrites `Accept` to `application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1` (or `PartialObjectMetadataList` for `list`), instructing `kube-apiserver` to return only `TypeMeta` and `ObjectMeta`.
3. **Response body scrubber (Layer 2 — defense in depth)**:
   - On every response for a `secrets` request (including `PartialObjectMetadata`, `Table`, `watch` streams, or `dryRun=All`), `kube-proxy` decompresses any residual `Content-Encoding: gzip` stream, inspects the JSON payload, and scrubs sensitive payloads while preserving `Secret` key names:
     - Top-level and `items[*]` `.data` and `.stringData` keys are collected (along with any key names recorded in `metadata.managedFields[*].fieldsV1["f:data"]` and `["f:stringData"]`), `.stringData` is removed, and `.data` is populated with `"REDACTED"` values for each key so `kubectl get secret -o yaml` and `kubectl describe secret` display the key names without exposing secret bytes.
     - Annotation `kubectl.kubernetes.io/last-applied-configuration` in `metadata.annotations` (which otherwise contains the plaintext JSON of a `Secret` applied with `kubectl apply`) is deleted, and `kubeagents.x-k8s.io/redacted: "true (secret data values are redacted by kube-proxy)"` is added so `kubectl describe secret` explicitly indicates redaction.
   - If a buffered `secrets` response exceeds the 16 MiB payload cap or cannot be parsed as valid JSON, `kube-proxy` fails closed and returns `502 Bad Gateway` rather than forwarding unverified bytes; a watch event over 4 MiB ends the stream with an error event instead.

### 7a. Config Connector node metadata (`pkg/k8sapiproxy/nodemetadata.go`)

Under the same switch, reads of Config Connector `ContainerCluster` and `ContainerNodePool` objects (`container.cnrm.cloud.google.com`) come back with each `spec.nodeConfig.metadata` value replaced and its keys kept, and with every annotation value replaced too, except a short list of Config Connector settings such as `cnrm.cloud.google.com/project-id`. Update and patch on them are refused (`node_metadata_write_blocked`). The request is rewritten to plain JSON with no content encoding, and a reply the proxy can't read is refused with `502 Bad Gateway`. The rule, and the other read paths that apply it, are in [Config Connector node metadata](config-connector-node-metadata.md).

### 8. Header sanitization and streaming (`pkg/k8sapiproxy/headers.go`)

On every incoming request, before invoking `UpstreamTransport`, `pkg/k8sapiproxy` strips:

- `Authorization`, `Proxy-Authorization`, and `Cookie` (consumed or dropped at ingress and never forwarded)
- `Impersonate-User`, `Impersonate-Group`, `Impersonate-Uid`, and any header matching `^Impersonate-Extra-` (case-insensitive)
- `X-Remote-User`, `X-Remote-Group`, and `X-Remote-Extra-*`
- `Connection` and `Upgrade` (unless `ModeReadWrite` with `AllowUpgradeSubresources` is enabled and `Upgrade` is non-empty, in which case `Connection: Upgrade` is set)
- Every header `Config.ExtraCallerHeaders` names, for an embedder whose authenticator or `Config.Authorize` reads the caller's identity or credential from headers of its own. The binary sets none.

The authenticator and `Config.Authorize` run on the request as received, so they still read these headers; the handler strips them from its own copy of the request at one point, after the policy admits it, and every forwarded request (plain, watch, and upgrade) is built from that copy.

The generic `k8s-api-proxy` binary leaves `User-Agent` unchanged by default (`Config.UserAgentSuffix` empty), while `kube-proxy` sets `Options.UserAgentSuffix` to `kube-agents/<version>` (or `kube-agents/dev`), preserving the caller's leading product token (such as `kubectl/v1.x`) and appending the product suffix. On `AgentProfile` worker `kubectl` requests, `KubeProxyLoopback` appends `agent-skills/1.0 (skill:<name>)` before `kube-proxy` appends `kube-agents/<version>`, so the outbound header ends `... agent-skills/1.0 (skill:<name>) kube-agents/<version>` (the reverse of `mcp-relay` and `gcloud`, which place `kube-agents/<version>` first; telemetry parsers should therefore match tokens order-independently). Neither proxy adds a per-caller `kproxy/<caller-username>` suffix: the target cluster's Kubernetes API audit log sees the proxy's upstream identity and the stamped outbound `User-Agent` without naming the sandbox caller, while `kube-proxy`'s own `AuditEvent.UserAgent` continues to record the caller's incoming header unchanged. Outbound `User-Agent` stamping is for metrics-only attribution and must never be used for authorization or policy decisions: a caller can supply its own `kube-agents/...` segment (which deduplication preserves), and same-UID tool children in a worker pod can write any syntactically valid name to the active-skill file. The record of the caller is the proxy's own audit record (`caller_username`, `caller_uid`, `caller_groups`, `caller_partition` when the authenticator named one, and `caller_authenticator`, the `--auth-mode` entry that admitted the caller; see section 10). A request that the proxy forwarded is matched to the cluster's audit log by its `cluster`, its time (the record is written when the request ends, and `duration_ms` gives the start) and its request fields (`verb`, `api_group`, `resource`, `namespace`, `name`). A record whose `cache` is `hit` or `coalesced` has no entry of its own in the cluster's audit log. The two logs share no request ID.

For allowed streaming requests (`kubectl logs -f` and `kubectl get -w`), `httputil.ReverseProxy` runs with `FlushInterval: -1` so chunks flush immediately to the sandbox without buffering. When `Policy.DenyStreaming` (`--deny-streaming` or `KUBE_PROXY_DENY_STREAMING`) is set, the proxy refuses `watch` requests, `log` `follow` streams (`streaming_blocked`), and protocol upgrades with `403 Forbidden`.

### 8a. HTTP response cache and in-flight coalescing (`pkg/k8sapiproxy/cache.go`)

When `Config.Cache` is non-nil (`--cache-max-bytes` / `KUBE_PROXY_CACHE_MAX_BYTES > 0`), `pkg/k8sapiproxy` wraps the upstream transport with a response cache and an in-flight request coalescer:

1. **Pluggable `CacheStore` and default `MemoryCacheStore`**:
   - `CacheStore` defines `Get(ctx, key)`, `Set(ctx, key, value, ttl)`, and `Delete(ctx, key)`. Optional `CacheStatsProvider` exposes `Stats() CacheStats` (`Bytes`, `Entries`, `CapacityEvicted`, `ExpiredEvicted`). Any store error fails open and forwards the request to the upstream cluster. A key whose `Delete` the store refused is answered as a miss until a later store or delete of it succeeds, and stays indexed so the next invalidation of its scope retries it.
   - When `CacheConfig.Store` is nil, `NewMemoryCacheStore` provides an in-memory store bounded to `DefaultCacheMaxBytes` (`64 MiB`) with `DefaultCacheMaxEntryBytes` (`2 MiB`, configured via `--cache-max-entry-bytes` / `KUBE_PROXY_CACHE_MAX_ENTRY_BYTES`). `MaxEntryBytes` is clamped to the 64 MiB envelope cap and to the memory store's `MaxBytes`. It evicts expired entries first and uses second-chance frequency decay with LRU ordering so one-time list scans do not evict hot entries.
2. **Cache eligibility and default TTLs**:
   - Resource `get` and `list` requests (`GET`, no subresource, no `watch=`, and no `dryRun`) use `DefaultResourceCacheTTL` (`0s` by default). With `0s`, the proxy coalesces concurrent in-flight requests without post-flight storage across per-pod `MemoryCacheStore` replicas. Operators and embedders can enable post-flight resource storage via `--cache-resource-ttl` / `KUBE_PROXY_CACHE_RESOURCE_TTL` or `CacheConfig.DefaultResourceTTL` when callers stick to one replica (`sessionAffinity`).
   - Discovery `GET` requests use `DefaultDiscoveryCacheTTL` (`30s`, configured via `--cache-discovery-ttl` / `KUBE_PROXY_CACHE_DISCOVERY_TTL`). Nothing the proxy forwards invalidates discovery, so a CRD or APIService installed out of band reaches kubectl within one TTL. Health and metrics paths in `nonCachedDiscoveryPaths` (`/healthz`, `/livez`, `/readyz`, `/metrics`) are never cached.
   - Responses larger than `MaxEntryBytes` bypass the cache (`Cache-Status: k8s-api-proxy; bypass`) and stream directly to the caller without full buffering. They are not coalesced either: one waiter takes the leader's stream and each other waiter fetches its own.
3. **Cache key isolation and `Secret` redaction before storage**:
   - Keys include `clusterID` (the host cluster's `gke_` ID, when `--host-cluster-id` routes it in-cluster, is keyed and invalidated as `in-cluster`), canonical URL path, canonical query string, normalized caller `Accept` header (captured before `Secret` `PartialObjectMetadata` header rewrites), `Accept-Encoding`, and, when set, `Config.CallerPartition`'s value for the caller (length-prefixed). The `UpstreamTransport` reads that value with `PartitionFromContext` to choose a credential.
   - `baseRoundTrip` executes `redactSecretResponse` before returning the response to `responseCache`, so raw `core/v1` `Secret` values never enter `CacheStore`.
4. **Coalescing, RFC 9111 `Cache-Control`, and RFC 9211 `Cache-Status` / `Age`**:
   - Concurrent cache misses for the same key coalesce into one upstream call, except for a response over `MaxEntryBytes`. Coalescing runs at a `0s` resource TTL too, and the coalesced call carries no single caller, so a transport that picks a credential per caller needs `Config.CallerPartition` (calls coalesce only within a partition) or the cache off.
   - The proxy honors request `Cache-Control` directives (`no-store`, `no-cache`, `max-age=0`, `max-age=<seconds>`, `max-stale`) and upstream response `Cache-Control` (`no-store`, `max-age=0`, `max-age=<seconds>`), while caching `kube-apiserver`'s default `no-cache, private` responses under the configured TTL. That deviates from RFC 9111, which requires revalidating a `no-cache` response before reuse. A conditional request (`If-None-Match`, `If-Modified-Since`, `If-Match`, `If-Unmodified-Since`, or `If-Range`) bypasses the cache with its headers intact, so kubectl's disk cache gets the API server's `304` or the current document, and its discovery refetch after an unknown resource type is never answered from the store.
   - A coalesced fetch, including the leader's streamed body of a response over `MaxEntryBytes`, is bounded by a 60-second upstream deadline independent of any one caller.
   - Responses set `Cache-Status` (`k8s-api-proxy; hit`, `k8s-api-proxy; hit; coalesced`, `k8s-api-proxy; miss`, or `k8s-api-proxy; bypass`) and `Age`. A hit or a coalesced response carries no `Audit-Id`, because the API server's ID names the request that filled the entry.
5. **Write and auth-failure scope invalidation**:
   - Non-dry-run mutating requests (`create`, `update`, `patch`, `delete`, `deletecollection`) that return `2xx` or `401`/`403`, and read requests that return `401`/`403`, invalidate cached entries for that cluster, API group and resource (every served version), and namespace (plus cluster-wide list entries). A `2xx` write invalidates them in every `Config.CallerPartition` partition; a `401` or `403` only in the caller's partition, whose credential's access changed.
   - A request arriving after an invalidation never joins a fetch that started before it, and such a fetch does not keep its result: it skips the store, or evicts what it stored if the invalidation landed while it was storing.
   - Invalidation is per replica: the scope index lives in the process, and `CacheStore` has no prefix delete. A shared `CacheStore` across replicas keeps entries another replica stored after a write it did not see, so resource TTLs above `0s` stay correct only with `sessionAffinity` routing a caller to one replica.

### 9. Pluggable upstream transports (`pkg/upstream`)

`pkg/upstream` implements `k8sapiproxy.UpstreamTransport` twice: `upstream.New` for the cluster the proxy runs in and the fleet's GKE clusters, as `kube-agents` deploys it, and `upstream.NewStatic` for one API server on any Kubernetes cluster:

1. **`in-cluster` (or host cluster matching `KUBE_CONTEXT_NAME`)**:
   - Uses `https://kubernetes.default.svc.cluster.local` (`CREDENTIAL_PROXY_KUBE_API_SERVER`, which the operator sets; the proxy's own default is `https://kubernetes.default.svc`) with the mounted CA certificate (`CREDENTIAL_PROXY_KUBE_CA_FILE`, `/var/run/secrets/kubernetes.io/serviceaccount/ca.crt`) and the proxy pod's projected Kubernetes API `ServiceAccount` token (`CREDENTIAL_PROXY_KUBE_TOKEN_FILE`, `/var/run/secrets/kubeagents/kube-api/token`), avoiding external round trips to `container.googleapis.com` for the host cluster.
2. **Fleet GKE clusters (`gke_<project>_<location>_<cluster>`)**:
   - Validates `<project>`, `<location>`, and `<cluster>` against `^[a-z0-9][a-z0-9-]*\z`.
   - Calls `GET https://container.googleapis.com/v1/projects/{project}/locations/{location}/clusters/{cluster}` using the proxy pod's `GCPTokenSource` (Workload Identity Federation via `CREDENTIAL_PROXY_WIF_AUDIENCE`, `CREDENTIAL_PROXY_WIF_SERVICE_ACCOUNT`, and `CREDENTIAL_PROXY_WIF_TOKEN_FILE`, or the GCE metadata server), sending `upstream.Config.UserAgent` on the discovery call (and the same `User-Agent` on WIF/IAM token exchanges) when configured via `proxyserver.Options.UserAgentSuffix`.
   - Dials `https://<endpoint>` verified against the cluster's `masterAuth.clusterCaCertificate` root CA.
   - Caches the per-cluster `*http.Transport` and resolved endpoint URL in memory with a 10-minute TTL and automatic invalidation on connection failure.
   - Injects `Authorization: Bearer <gcp-access-token>` on every upstream request and refuses `3xx` upstream redirects (`502 Bad Gateway`) so the bearer token is never followed to a redirect target.
   - When `spec.security.scopedServiceAccountPool.enabled` (`CREDENTIAL_PROXY_SCOPED_SA_POOL=1`) is armed, `kube-proxy` loads `/etc/credential-proxy/scoped-sa-pool.json`, constructs a per-project `upstream.Transport` that exchanges the base credential for that project's scoped service account token via `iamcredentials.googleapis.com`, and refuses any cluster whose project has no entry in the pool without falling back to the ambient credential.
3. **One static upstream on any Kubernetes cluster (`--upstream-url`, `upstream.NewStatic`)**:
   - Forwards `in-cluster` to one `http://` or `https://` endpoint with no cloud discovery, for a sidecar, workstation or CI proxy in front of a single API server. With an `--auth-mode` without `token-review` the binary then reads no ServiceAccount file and no Google credentials.
   - `--upstream-token-file` (`KUBE_PROXY_UPSTREAM_TOKEN_FILE`, `StaticConfig.BearerTokenFile`) is the bearer token the proxy sends in place of the caller's `Authorization` header. It requires an `https://` upstream, loopback included, is re-read at most once a second so a rotated token needs no restart, and fails closed: an unusable file stops the proxy at startup, and a request that reaches the upstream while the file is missing or empty gets `502 Bad Gateway` rather than an earlier token. Three things outlast a withdrawn or changed token: it can still be sent for up to a second, until the file is read again; a request already in flight (a watch, a log follow or an exec) keeps streaming; and answers already in the response cache (section 8a), discovery documents by default, are served until their TTL ends (`--cache-max-bytes=0` turns the cache off). With `--auth-mode=none` every peer that can reach the listener acts with the token's identity, so the listener is bound to loopback or otherwise restricted, and the proxy logs a startup warning for the combination.
   - `--upstream-ca-file` (`KUBE_PROXY_UPSTREAM_CA_FILE`, `StaticConfig.CAFile`) is the PEM bundle the upstream's certificate is verified against, reloaded by `certreload.CAPool` on rotation with hostname verification unchanged; a changed bundle that does not load is logged and counted in `kubeagents_kube_proxy_certificate_reload_failures_total`, and the previous one kept. A removed or permanently unreadable bundle file is reported once and its roots stay trusted until restart, so trust in a CA is withdrawn by replacing the bundle's contents, not by deleting the file.

Neither transport needs Google credentials to start, so a proxy that serves `in-cluster` alone runs on a cluster that has none, and only a `gke_` request fails, naming the missing credentials. The binary's own token source (`pkg/proxyserver/tokens.go`) looks them up on first use; `upstream.New` does the same for an embedder that passes no `Config.TokenSource`.

### 10. Observability: Prometheus metrics, OpenTelemetry tracing, and audit logging (`pkg/k8sapiproxy/metrics.go`, `pkg/k8sapiproxy/telemetry.go`, `pkg/k8sapiproxy/audit.go`)

`kube-proxy` exposes Prometheus metrics on a dedicated metrics-only HTTP listener (`KUBE_PROXY_METRICS_PORT=8444`, port name `kube-metrics`), exports OpenTelemetry trace spans via OTLP HTTP, and writes a structured JSON audit log entry for every Kubernetes API request:

1. **Prometheus metrics (`/metrics` on port `8444`)**:
   - All label values come from closed vocabularies so caller-supplied paths or CRD resource names cannot increase series cardinality.
   - `kubeagents_kube_proxy_requests_total` (`verb`, `resource`, `subresource`, `mode`, `dry_run`, `outcome`, `status_code`): Total Kubernetes API requests processed by `kube-proxy`.
   - `kubeagents_kube_proxy_rejected_requests_total` (`reason`, `verb`, `resource`, `subresource`, `mode`): Total requests rejected before reaching `kube-apiserver`, labeled by closed rejection reason (`unauthenticated`, `protocol_upgrade_blocked`, `invalid_route`, `discovery_path_blocked`, `auth_resource_blocked`, `secret_subresource_blocked`, `secret_write_blocked`, `node_metadata_write_blocked`, `subresource_blocked`, `dry_run_required`, `verb_blocked`, `streaming_blocked`, `scope.excluded-cluster`, `scope.exclude-unreadable`, `scope.held-cluster`, `scope.hold-unreadable`, `authorize.refused`, `caller_in_flight_limit`, `caller_long_running_limit`, `caller_group_in_flight_limit`, `caller_group_long_running_limit`; a reason of an embedder's own from `Config.Authorize` is counted as `other`).
   - `kubeagents_kube_proxy_secrets_redacted_total` (`action`): Total `core/v1` `Secret` redaction actions (`accept_header_rewritten` and `payload_scrubbed`).
   - `kubeagents_kube_proxy_cache_requests_total` (`result`, `verb`, `resource`): Total cache lookups in `kube-proxy`, labeled by result (`hit`, `miss`, `coalesced`, `bypass`), verb, and resource.
   - `kubeagents_kube_proxy_cache_evictions_total` (`reason`): Total cached responses evicted from the `kube-proxy` cache, labeled by reason (`capacity`, `expired`, `invalidated`).
   - `kubeagents_kube_proxy_cache_bytes`: Gauge of the current byte size of serialized responses stored in the `kube-proxy` cache.
   - `kubeagents_kube_proxy_cache_entries`: Gauge of the current number of serialized responses stored in the `kube-proxy` cache.
   - `kubeagents_kube_proxy_request_duration_seconds` (`verb`, `resource`, `outcome`): Histogram of request durations in seconds.
   - `kubeagents_kube_proxy_in_flight_requests`: Gauge of requests currently in flight: every request the handler is working on, long-running ones and ones it is about to refuse included, so it is not comparable with `--max-in-flight`.
   - `kubeagents_kube_proxy_in_flight_slots_in_use`: Gauge of the shared `--max-in-flight` slots held by admitted requests that are not long-running; `0` when there is no cap.
   - `kubeagents_kube_proxy_in_flight_slots_capacity`: Gauge of the shared cap, `--max-in-flight`; `0` when there is no cap. Slots in use over capacity is the saturation.
   - `kubeagents_kube_proxy_in_flight_slots_refused_total`: Total requests the shared cap answered `429`: the shared cap's part of `outcome="throttled"` in `kubeagents_kube_proxy_requests_total`, which counts every `429`; the per-caller and group part is `kubeagents_kube_proxy_rejected_requests_total` under the `caller_*` reasons, where the shared cap's `429` is not counted.
   - `kubeagents_kube_proxy_upstream_fail_fast_total`: Total requests answered `502` without a connection attempt because two attempts to connect to their cluster, one after the other, failed (section 11, "Fail fast"); the attempts that failed are not counted here, and both are `outcome="upstream_error"` in `kubeagents_kube_proxy_requests_total`.
   - `kubeagents_kube_proxy_long_running_requests`: Gauge of admitted watches and long-running subresource requests open, which take no shared slot.
   - `kubeagents_kube_proxy_certificate_reload_failures_total`: Total changed TLS server certificate or key files, `--upstream-ca-file` bundles, or `--mtls-client-ca-file` and `--requestheader-client-ca-file` bundles, that could not be loaded, each time keeping the previous one.
   - `kubeagents_kube_proxy_profile_gate_info` (`generation`), `kube-proxy` binary only, with the identity map from a file: 1 for the profile identity map the task credential gate runs with, labelled with its generation: the hex SHA-256 of the file as last loaded, empty before any has loaded, or `unconfigured` when the profile audience is unset.
   - `kubeagents_kube_proxy_profile_gate_reload_failures_total`, `kube-proxy` binary only, with the identity map from a file: changes to the profile identity map file that could not be loaded, so the gate kept the map it ran with.
   - `process_start_time_seconds`: Gauge of the process start timestamp since the Unix epoch in seconds.
2. **OpenTelemetry distributed tracing**:
   - The operator injects `OTEL_SERVICE_NAME=<agent>-kube-proxy`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`, and `OTEL_RESOURCE_ATTRIBUTES` (or `OTEL_SDK_DISABLED=true` when the cluster has no collector).
   - For every Kubernetes API request, `kube-proxy` extracts incoming W3C `traceparent`/`tracestate` headers before header sanitization, starts a server span (`k8s.api.proxy <verb> <resource>`), records structured attributes (`k8s.cluster.id`, `k8s.verb`, `k8s.resource`, `k8s.subresource`, `k8s.namespace`, `k8s.dry_run`, `kube_proxy.mode`, `kube_proxy.outcome`, `kube_proxy.rejection_reason`, `kube_proxy.secret_redacted`, `http.response.status_code`), and wraps the upstream round trip in a child client span (`k8s.api.upstream`).
3. **Pluggable audit sink and structured JSON audit logging (`pkg/k8sapiproxy/audit.go`)**:
   - `pkg/k8sapiproxy` defines the `AuditSink` interface (`Record(ctx context.Context, event AuditEvent)`), `AuditSinkFunc`, and `NewSlogAuditSink(logger)` so OSS deployments and hosted services can route typed `AuditEvent` records to different backends.
   - By default (`NewSlogAuditSink(logger)`), `kube-proxy` emits a structured audit record (`msg: "k8s-api-proxy request"`) via `log/slog` for every Kubernetes API request (excluding `/_kube_proxy/healthz` health probes) with `outcome`, `cluster`, `caller_username` (with `caller_uid` and `caller_groups`, `caller_partition` only when the authenticator named one, and `caller_authenticator`, which the binary sets to the `--auth-mode` entry that admitted the caller, `token-review`, `jwt`, `requestheader` or `mtls`, and an embedder's authenticator may leave out), `http_method`, `path`, `verb`, `api_group`, `api_version`, `resource`, `subresource`, `namespace`, `name`, `dry_run`, `rejection_reason`, `status_code`, `duration_ms`, `user_agent`, `error`, and `cache` (the response cache's result when it handled the request; `hit` and `coalesced` never reached the cluster).
   - Request and response bodies and authentication credentials are never written to the audit log.

### 11. Deployment topology in `kube-agents`

The operator reconciles a dedicated **`<agent>-kube-proxy` Deployment and ClusterIP Service** alongside `<agent>-credential-proxy` ([`k8s-operator/internal/controller/kube_proxy_manifests.go`](../../k8s-operator/internal/controller/kube_proxy_manifests.go)):

- **Separate Deployment and Service**: `<agent>-kube-proxy` runs as its own Deployment of two replicas, rolled one at a time with no surge (`maxSurge: 0`, `maxUnavailable: 1`) and covered by a `maxUnavailable: 1` PodDisruptionBudget, with a 5-second `preStop` sleep so a terminating replica keeps listening until its endpoint removal propagates, and exposes port `8443` on the `<agent>-kube-proxy` ClusterIP Service, plus port `8444` (`kube-metrics`) for Prometheus scraping. A dedicated `NetworkPolicy` restricts ingress on port `8443` to the `<agent>-shell` pod (plus session pods when the session pods' cluster view is on (the session route's default, or the operator's `A2A_SESSION_CLUSTER_VIEW=true`), plus the profile namespace when the task credential gate is rendered and that namespace's own `NetworkPolicy` is in place), and admits `gmp-system` on port `8444`. It also admits the operator's own pods (its namespace and `app.kubernetes.io/name: kube-agents-operator`, in one peer) on port `8444` alone, so the operator can read each replica's loaded profile map generation from its pod IP, as it reads the broker's. The profile peer waits for the profile namespace's policy for the reason the bus's and LiteLLM's peers do: a policy that admits profile pods is not applied over pods their own policy does not yet confine. `kube-proxy` is reconciled before that policy in a pass, so the peer follows it by one pass.
- **In-flight cap**: each replica forwards at most 24 requests at once (`--max-in-flight`, `KUBE_PROXY_MAX_IN_FLIGHT`; `0` turns the cap off) and answers the next with `429 Too Many Requests` and `Retry-After: 1`, which client-go, and so `kubectl`, waits out and retries up to 10 times; a caller that is not client-go sees the 429 unless it retries on its own. Every forwarded list holds upstream response buffers in the proxy, and with no cap concurrent lists drove a replica past its memory limit; 24 was sized to keep one under a 512Mi limit at the roughly 9.5 MiB that a 500-object page held in flight (a redacted Secret response can buffer up to 16 MiB, but Secret lists carry metadata only). The limit is now 1Gi, with a response cache added since, and the cap was not re-measured; the saturation sweep in [`tests/scale/kwok/README.md`](../../tests/scale/kwok/README.md#proxy-saturation-sweep) observes the proxy under concurrent callers at each candidate cap, but its load is bound by the callers and does not yet locate the proxy's limit. Watches and the `log`, `exec`, `attach`, `portforward` and `proxy` subresources stay open as long as the caller follows them, so, as in kube-apiserver's own max-in-flight limit, they take no slot. A request the policy refuses is answered before the cap. A throttled request is audited and counted with outcome `throttled`.
- **Fail fast for an unreachable cluster (off by default)**: a request to a cluster that cannot be reached holds a slot until its connection attempt fails, so a fleet sweep or several agents on one dead cluster can take every slot from the callers of healthy ones. The proxy can instead answer such a cluster's requests `502` at once after two failed connection attempts, one after the other; `--connect-failure-ttl` turns that on, and the [module README](../../k8s-api-proxy/README.md) holds the rules (what counts, the window, the probe, the bound, the limits). The operator does not set the flag, so an operator-managed install forwards every request as before: the handler keeps no state and installs no connection trace, and `kubeagents_kube_proxy_upstream_fail_fast_total` stays at `0`. What turning it on would trade here: `kube-proxy` reaches every fleet cluster through the install's outbound proxy (`HTTPS_PROXY`) when one is set, so a short failure of that proxy, or of the resolver, fails connections to every cluster at once, and each is then refused for up to a window after it recovers, where today the next request succeeds. Behind that proxy the 30-second dial timeout covers only the TCP connection to the proxy, the wait for its answer to `CONNECT` is bounded by `net/http`'s own one minute, and a cached read's 60-second fetch deadline ends first, uncounted; so a cluster the proxy cannot reach, met only by cached reads, never opens a window.
- **Per-caller and group limits**: the shared cap does not stop one caller from holding all 24 slots, and a watch is outside it, so one caller could starve the others or open streams without end. `Config.CallerLimits` gives a caller two limits of its own, counted apart: requests in flight, and watches plus long-running subresource requests open (every `log` request, followed or not). It can also name a group with the same two limits, counted across every caller that returns the name; a request needs room under both, and per-caller limits alone would not bound a set of callers. A caller at a limit is answered the same `429` with `Retry-After: 1`, audited as `throttled` with the reason `caller_in_flight_limit` or `caller_long_running_limit` (its own limit, checked first) or `caller_group_in_flight_limit` or `caller_group_long_running_limit` (its group's). The check runs after `Config.Authorize` and the policy and before the shared slot, so a refused request counts for nothing and a caller at a limit never holds a shared slot; a request counts until the handler finishes it, which for a watch, a log follow or an upgraded connection is when the stream closes. A caller's own limits are counted under a key, the username unless the embedder sets one, per replica. The generic binary limits nobody unless `--max-in-flight-per-caller` (`KUBE_PROXY_MAX_IN_FLIGHT_PER_CALLER`) or `--max-long-running-per-caller` (`KUBE_PROXY_MAX_LONG_RUNNING_PER_CALLER`) is set, and the operator sets neither, so the shell and session pods are unlimited as before. With the task credential gate on, the `kube-proxy` binary keys each worker by its ServiceAccount username and the pod name in its TokenReview, limits a worker pod to 8 requests in flight and 8 long-running requests (`KUBE_PROXY_PROFILE_MAX_IN_FLIGHT`, `KUBE_PROXY_PROFILE_MAX_LONG_RUNNING`), and puts every worker in one group limited to 16 and 32 (`KUBE_PROXY_PROFILE_GROUP_MAX_IN_FLIGHT`, `KUBE_PROXY_PROFILE_GROUP_MAX_LONG_RUNNING`). Of the 24 shared slots, workers together therefore take at most 16 and 8 are always left to the shell and session pods, as the broker's slot count for the profile role is one count for all profile callers. The reserve holds only while the group's limit is below `--max-in-flight`; when it is not, the handler logs one warning for the group. A worker limit set to `0` is no limit for workers, and the per-caller flags do not apply to them. [`kube-proxy/README.md`](../../kube-proxy/README.md) owns the numbers and their variables.
- **Operator-managed TLS (`<agent>-kube-proxy-tls` Secret)**: The operator generates an ECDSA P-256 CA and server certificate with SANs `<agent>-kube-proxy`, `<agent>-kube-proxy.<namespace>`, `<agent>-kube-proxy.<namespace>.svc`, and `<agent>-kube-proxy.<namespace>.svc.cluster.local`. The `<agent>-kube-proxy` pod mounts `tls.crt` and `tls.key` at `/var/run/secrets/kubeagents/kube-proxy-tls`; the proxy reloads them when the volume updates (`pkg/certreload`), and the operator also rolls the Deployment when the certificate's hash changes. The `<agent>-shell` pod mounts only the public `ca.crt` key read-only at `/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt`, and the operator publishes `ca.crt` in `<agent>-kube-proxy-ca-bundle` (mounted into session pods under `mode: next` when `A2A_SESSION_CLUSTER_VIEW=true`). When the task credential gate is rendered and the profile namespace's `NetworkPolicy` is in place it also copies that ConfigMap into the profile namespace under the same name, on every reconcile, so a new CA reaches the copy in the pass that mints it; a worker routed through the proxy mounts the copy read-only.
- **Caller pod read (`<agent>-kube-proxy-pod-read` Role and RoleBinding)**: `get` on pods in the agent's namespace, where the sandbox and the session pods run, bound to its `ServiceAccount`, for the pod check of section 5. When the task credential gate is rendered and the profile namespace's `NetworkPolicy` is in place, as for the broker's pod read there, the operator applies the same Role and RoleBinding in the profile namespace, where `AgentProfile` workers run, marked with the agent's labels in place of an owner reference and removed when the PlatformAgent is deleted. The minimal audit ClusterRole bound to the same `ServiceAccount` already grants pod reads cluster-wide; these Roles are the backstop that keeps the check working if that grant is narrowed. The operator renders them, so a chart rollback leaves them in place until the PlatformAgent is deleted.
- **Upstream identity**: `<agent>-kube-proxy` runs as `agentServiceAccountName(agent)` in its own isolated pod, using the same Workload Identity / Workload Identity Federation configuration, `scopedServiceAccountPool` mapping (`<agent>-credential-proxy-policy`), and `kubeagents:tokenreview:<namespace>:<agent>` / host-cluster reader RBAC bindings as `<agent>-credential-proxy` while restricting network ingress to authorized callers on `:8443`, and to `gmp-system` and the operator's pods on `:8444`.
- **Clean split of responsibilities**: `<agent>-credential-proxy` continues serving `/v1/vcs/*`, `/v1/gcp/*`, and `gcloud` `/v1/exec` on port `8765` (plus `kubectl` `/v1/exec` for `AgentProfile` workers the operator has not routed through `<agent>-kube-proxy`, below). `<agent>-shell` and A2A session pods under the cluster view (the session route's default, or the operator's `A2A_SESSION_CLUSTER_VIEW=true`) receive `KUBE_PROXY_URL=https://<agent>-kube-proxy.<namespace>.svc.cluster.local:8443` and route all `kubectl` operations through `<agent>-kube-proxy`. Session pods also receive `KUBE_PROXY_MODE`, the mode the operator runs `<agent>-kube-proxy` in, passed through the gateway's `A2A_KUBE_PROXY_MODE`, so their kubectl wrapper records a failed write attempt only under a read-only mode ([the subagent-profiles spec](spec-subagent-profiles.md), "Stopped at a write refusal"). The gateway's agent container gets the same URL as `KUBE_PROXY_IN_USE_URL`, a sign only: it runs no `kubectl` through the proxy, and its scripts read the variable to skip choosing `get-credentials` endpoint flags the sandbox would not use.
- **`AgentProfile` workers: a loopback proxy in `worker-adapter`, enabled by the operator**: A worker's `kubectl` goes through a loopback reverse proxy in `worker-adapter` to `<agent>-kube-proxy` ([`a2a/worker-adapter/kubeproxy.go`](../../a2a/worker-adapter/kubeproxy.go)) when the operator gives its pod `KUBE_PROXY_URL`, and to the broker's `/v1/exec` otherwise. `KUBE_PROXY_URL` in the worker pod's environment alone turns it on; without it nothing listens. With it set, a URL that is not `https://`, a missing or unloadable `KUBE_PROXY_CA_FILE`, or a missing `CREDENTIAL_PROXY_TOKEN_FILE` stops the worker at startup. A worker pod must be given `KUBE_PROXY_URL` only once the `kube-proxy` it names admits the profile audience and requires the task credential: that check, of the credential's signature, pod and cluster, is the precondition for enabling this path, and until then `kube-proxy` refuses a worker's token. That precondition holds in an install with `AgentProfile` identities. The binary admits the map's workers for the profile audience and holds them to the credential ([section 5a](#5a-task-credential-gate-for-profile-workers-kube-proxytaskgate)), and the operator renders the gate's five variables on `<agent>-kube-proxy` with the broker's values, the profile namespace on its `NetworkPolicy`, its pod read there and the CA bundle's copy there ([`kube_proxy_profiles.go`](../../k8s-operator/internal/controller/kube_proxy_profiles.go)). It withholds all five, with a `KubeProxyProfileGateWithheld` Warning Event on the PlatformAgent, from a configuration the binary would refuse to start on or would not run as written (a worker `ServiceAccount` that is also one of the proxy's own callers, a malformed identity, key or lifetime): the proxy then runs as it does without profiles and refuses a worker's token. That guard copies the binary's startup rules into a module that cannot import them, so [`kube-proxy/testdata/operator_gate_env.json`](../../kube-proxy/testdata/operator_gate_env.json) holds the two together for the cases it lists: the operator's tests render and withhold exactly what it lists, and the binary's tests start on exactly what it says starts and admit exactly its map's workers. A new guard branch or startup rule needs a case there. The gate's settings are environment, so every change to them rolls `<agent>-kube-proxy`: adding or removing an `AgentProfile` or one of its tiers, a change to the task deadline ceiling, a rotated signing key, and a gate that goes off or is withheld each restart both replicas, one at a time, and a terminating replica cuts the watches, log follows and execs it is serving. The identity map itself is a file: the operator writes it to its `<agent>-profile-identities` Secret, which both proxies mount, and renders the file's path and its SHA-256 (`CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256`). The binary reloads the file ([section 5a](#5a-task-credential-gate-for-profile-workers-kube-proxytaskgate)), but the hash is environment, so a profile change still rolls the proxy. The operator also reads each replica's loaded generation from its metrics port (`kubeagents_kube_proxy_profile_gate_info`, and the broker's counterpart) and routes, dispatches or publishes the card of a newly bound profile only once every replica reports the new map ([`proxy_profile_confirm.go`](../../k8s-operator/internal/controller/proxy_profile_confirm.go), the PlatformAgent's `ProxyProfileMapLoaded`). A replica on an image without the gauge, or one that hasn't reported within three minutes of the map's write, hands the answer to the rollout. The roll stays until an unbind is confirmed the same way and the hash leaves the template. The hash also pins the file: a map the operator did not write loads only if it takes workers away. The pod read in the profile namespace follows the gate: the operator removes it when it reads the profile configuration and renders no gate. The CA copy stays until the PlatformAgent is deleted, since a worker pod or a Job from an earlier template may still mount it and the bundle is public; the next gate applies the current bundle before any worker is routed. When the operator cannot read the profile configuration in a pass (the signing key's Secret, the profile namespace or an `AgentProfile` read fails), `<agent>-kube-proxy` keeps the gate variables its Deployment already carries and is otherwise reconciled as usual, so the fault neither turns the gate off nor rolls the proxy; the pass fails at the broker. The worker's side follows from each reconcile's answer to whether `<agent>-kube-proxy` admits workers, which is one of three. It is _on_ when the pass rendered the gate, found the profile namespace's `NetworkPolicy` in place, applied the pod read and the CA copy there, read the proxy's Deployment back with every replica updated and available, and every replica reports the identity map the pass wrote (or, for one that can't, its rollout decided). It is _off_ when the profile configuration was read and renders no gate (no profile identity, or a withheld gate). Everything else is _keep_: an unreadable profile configuration, a profile namespace `NetworkPolicy` not yet in place or unreadable, a failed write in the profile namespace, a proxy that is still rolling (it rolls on every profile change), a replica not yet reporting the map the pass wrote or a failed read of it, and a pass that reconciles only the network guardrails before the proxy is reconciled. While only the proxy's rollout is outstanding the operator writes a `KubeProxyProfileRouteWaiting` Normal Event on the PlatformAgent, with a fixed message, so a roll that never ends (a Pending or crash-looping replica, a paused Deployment) is visible. A warm pool or Job template first created on a keep pass has nothing applied to keep, so it renders without the route and changes at the next on. On, the operator gives the worker pods of the warm pools and the Job templates `KUBE_PROXY_URL`, `KUBE_PROXY_CA_FILE` and `KUBE_PROXY_MODE`, mounts the CA copy read-only, and adds an egress rule to `<agent>-kube-proxy`'s port on the profile namespace's `NetworkPolicy`. Off, it renders none of them, and the worker's `kubectl` goes to the broker, whose profile role still serves it. On keep, each warm pool, Job template and the policy keeps what its applied object has, read uncached, so a transient fault neither rolls a pool nor closes the path under a routed worker. `A2A_PROFILE_KUBE_PROXY=false` on the operator is the rollback switch: it renders the warm pools and the Job templates without the route, whatever the answer; unset or `true` is on, and any other value is off, as for `A2A_SESSION_CLUSTER_VIEW`. The switch does not close the egress rule, which follows the answer alone: a worker that still holds the variables finishes its task, and the proxy's gate and its own ingress policy remain the control. When it runs, the loopback binds `127.0.0.1` on an ephemeral port and gives each task's harness `KUBE_PROXY_URL=http://127.0.0.1:<port>` in place of the pod's value, no `KUBE_PROXY_CA_FILE`, and the task's target cluster as `KUBE_PROXY_HOST_CONTEXT`, so a `kubectl` that names no context reads the task's cluster. A task with no cluster the loopback can hold it to gets a placeholder context there instead, which is no cluster's name, so that `kubectl` still asks the loopback and prints its refusal. For that URL `credential_proxy_client.py` writes a `kubeconfig` with no `certificate-authority` and no `tokenFile`. On every request the proxy deletes the caller's `Authorization`, `X-Kube-Agents-Task-Credential`, `Impersonate-*`, `X-Forwarded-*` and `Forwarded` headers, then sets `Authorization` from the pod's projected token and `X-Kube-Agents-Task-Credential` from the active task's cluster credential, which it holds in memory. When the per-task active-skill file (placed beside `TaskTokenFile`, where `makeActiveSkillFile` points `CREDENTIAL_PROXY_ACTIVE_SKILL_FILE`) holds a valid skill name, it also appends `agent-skills/1.0 (skill:<name>)` to the outbound `User-Agent` header (preserving the caller's leading product token and avoiding duplicates; `kube-proxy` then appends `kube-agents/<version>` after it). It also holds a task to its target cluster itself: the cluster in the path must equal the task's `gke_<project>_<location>_<cluster>` context exactly, or the answer is a local `403`; a path outside `/clusters/`, with a `.` or `..` segment, or with percent-encoding in the cluster is a local `404`. It streams without buffering over HTTP/1.1, and answers `403` itself, for every path under `/clusters/`, when no task is active or the task holds no cluster credential. A worker pod runs one task after another, so when a task ends the proxy closes everything opened under it (requests in flight, watches, upgraded connections and idle connections) before the outcome is reported.

### 12. Integration with generic agent sandboxes (NVIDIA OpenShell)

Generic agent sandboxes such as NVIDIA OpenShell (`v0.1.2`) isolate agent processes and route outbound HTTP traffic through an egress proxy with `OPA/Rego` L7 policy rules. However, generic HTTP credential injection does not understand Kubernetes API semantics:

- **Outbound-only `OPA/Rego` evaluation**: OpenShell's `OPA/Rego` L7 engine evaluates only outbound request metadata (`method`, `path`, `host`) before forwarding. It cannot rewrite `Accept` headers to `PartialObjectMetadata`, cannot inspect or scrub `v1/Secret` response bodies (**Asset A2**), cannot strip `Impersonate-*` or `X-Remote-*` headers, and cannot require `?dryRun=All` on `POST`/`PUT`/`PATCH` requests.
- **GKE `kubeconfig` and error-message token leaks in OpenShell `0.1.2`**: OpenShell's built-in `install-kubeconfig.sh` helper fails when parsing standard `gcloud`-generated GKE `kubeconfig` files (`args: null` under `users[*].user.exec`), and when an upstream `kube-apiserver` connection fails, OpenShell's HTTP connector returns the injected `Authorization: Bearer <access-token>` header inside the `502` error message to the sandbox.

`kube-proxy` does not replace generic sandboxes. Instead, it serves as the Kubernetes-aware backend for OpenShell in two ways:

1. **Explicit `tls: skip` proxy endpoint (zero changes to OpenShell)**:
   - Run `k8s-api-proxy` outside the OpenShell sandbox (on the host or in the cluster) and configure the sandbox `kubeconfig` `server:` to point to `https://<kube-proxy>:8443/clusters/<context>`. Without `--upstream-url` (`Config.DefaultClusterID`), the proxy refuses a path that names no cluster (section 3).
   - In the OpenShell sandbox policy, add a `network_policies` rule for the `kube-proxy` endpoint with `tls: skip` so `kubectl` connects to `kube-proxy` over TLS directly while `kube-proxy` enforces `RequestInfoFactory` verb policy, `Secret` redaction, and upstream GKE authentication.
2. **OpenShell `SupervisorMiddleware` gRPC adapter**:
   - OpenShell defines a `SupervisorMiddleware` gRPC service (`AuthorizeRequest` and `TransformResponse` in `proto/openshell/sandbox.proto`) for external L7 inspection.
   - A small gRPC adapter around `pkg/k8sapiproxy` can implement `AuthorizeRequest` (running `RequestInfoFactory` policy, header sanitization, and `PartialObjectMetadata` header rewrites) and `TransformResponse` (running `Secret` payload redaction) directly inside OpenShell's proxy pipeline.

---

## The experiment

We verify the prototype against the current `credential-proxy` `kubectl` wrapper across four test suites before switching the default in the operator:

1. **Differential parser and policy suite (`k8s-api-proxy/pkg/k8sapiproxy/policy_test.go`)**:
   - Sends the same corpus of Kubernetes API paths (standard resources, cluster-wide `/api/v1/secrets`, aggregated APIs, CRDs named `secrets.example.com`, subresources `pods/log`, `pods/exec`, `serviceaccounts/token`, `--raw` paths, path-traversal encodings, and `dryRun` query permutations) through both `pkg/k8sapiproxy` and a real `kube-apiserver` `RequestInfoFactory` to verify zero parser disagreement and fail-closed behavior.
2. **`Secret` redaction suite (`k8s-api-proxy/pkg/k8sapiproxy/secrets_test.go`)**:
   - Verifies that `kubectl get secrets`, `kubectl get secret <name> -o yaml`, `kubectl get secret <name> -o jsonpath='{.data}'`, `kubectl get secrets -w`, and `kubectl get --raw /api/v1/secrets` return resource metadata (`name`, `namespace`, `labels`, `creationTimestamp`) while never returning `.data`, `.stringData`, or `kubectl.kubernetes.io/last-applied-configuration` bytes.
3. **End-to-end sandbox `kubectl` compatibility**:
   - Verifies stock `kubectl` inside `<agent>-shell` across pipelines (`kubectl get pods -A -o json | jq`), streaming (`kubectl logs -f`, `kubectl get events -w`), server-side dry-run (`kubectl apply -f - --dry-run=server`), and multi-cluster context switching (`kubectl --context=gke_<project>_<location>_<cluster>`).
4. **Concurrency and memory benchmark**:
   - Runs 16 parallel multi-cluster `kubectl` listing passes from `<agent>-shell` and measures resident memory in the `<agent>-credential-proxy` pod compared to the 102 MiB-per-child `argv` wrapper baseline.
5. **Future extension — Large-scale fleet simulation (`UpstreamTransport` for 100+ clusters and 10,000+ workloads)**:
   - Provisioning 100+ live GKE clusters and 10,000+ workloads for fleet-scale `bench/` evaluations is expensive and slow. Because `pkg/k8sapiproxy` depends only on the `UpstreamTransport` interface (`RoundTripCluster(ctx, clusterID, req)`), we can add a simulated or replay `UpstreamTransport` that serves pre-canned cluster snapshots or parameterized synthetic topologies (100+ clusters, 10,000+ workloads, with injected failure modes such as `CrashLoopBackOff`, `OOMKilled`, or stockout events). Stock `kubectl` and multi-cluster audit scripts inside `<agent>-shell` run against `/clusters/gke_<project>_<location>_<cluster>/...` through the full proxy policy and `Secret` redaction pipeline without provisioning live GKE clusters.

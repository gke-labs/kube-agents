# A CA bundle for an install behind a TLS-inspecting proxy

Some corporate proxies open every HTTPS call and answer it with a certificate signed by the
company's own CA. A pod that trusts only the public CAs refuses that certificate, so behind such
a proxy every outside call fails. `spec.proxy` gives the pods the proxy; nothing gives them its
CA. When this was written, a CA could be set for one forge host (`caBundleRef`) and for one LiteLLM
endpoint (`litellm.openaiCompatible.caBundleSecretRef`), and for nothing else. With
`litellm.openaiCompatible.trustCAProcessWide` on, the LiteLLM endpoint's CA now also joins the
gateway's combined trust file, beside the public roots and the proxy's bundle (see the open points
below).

This document decides how an install names that CA once, which pods trust it, and how each pod
is made to.

## The decision

The bundle is one field inside the proxy setting: `spec.proxy.caBundleRef` on the
`PlatformAgent`, `platformAgent.proxy.caBundleRef` in the chart. It names a Secret key holding
PEM certificates. `spec.proxy` already requires a proxy URL, so a bundle with no proxy cannot be
written; the bundle also requires `httpsProxy`, because a proxy for plain HTTP alone re-signs
nothing.

The pods that trust it are the ones the proxy setting reaches: the credential broker, the A2A
gateway, the Teams inbound receiver, LiteLLM, `kube-proxy` ([`kube-proxy`](#kube-proxy)) and, where the install has one, the GitHub token minter. The agent container gets nothing, as with the proxy variables. Those pods trust it for outbound calls beside the public CAs, with one explicit exception on the credential broker: the broker's Google API relays (`GoogleApiRelay`, serving `/v1/gcp/`, `/v1/mcp/`, `/v1/watcher/gcp/`, `/v1/pubsub/gcp/`, and `/v1/k8s/` endpoint discovery) verify against the public roots only by default and ignore `SSL_CERT_FILE`, so a re-signing proxy must exempt `*.googleapis.com` (or the install's custom universe domain) unless the admin opts in with `spec.proxy.trustCABundleForCloudAPIRelay: true` (which exposes the relay's Google access token to the proxy). The broker's fleet-Kubernetes relay (`/v1/k8s/`) to a cluster reached by its DNS endpoint carries the same token with no cluster CA to pin, so it uses the same context: public roots only (exempt `*.gke.goog`) unless that field is `true`. The bundle is added to the public CAs, so a host on `noProxy` that shows a public certificate keeps working.

An install that sets no bundle renders the same objects as before.

## What trusting the bundle means

Whoever holds the private key of a CA in the bundle can present a certificate for any host name
to these pods, and so read and change their outside calls, including the ones that carry
the forge, chat and cloud credentials. For the company that runs the proxy this is the purpose.
It is wider than any trust the install grants today, so the setting is guarded:

- It is a Secret, not a ConfigMap, for the reason `ForgeCABundleRef` gives: changing it then
  needs the same rights as changing the token Secrets.
- Where the console's admission policy is on, the web console cannot add or change it: the
  console may change only `spec.integration`, so `spec.proxy` is out of its reach and the policy
  needs no change.
- It cannot be set without an HTTPS proxy.

## How each pod is made to trust it

The pods take a CA in three different ways. Each line below was measured in the image named,
against an HTTPS server signed by a test CA and against a public site.

| Pod                         | Image                               | What works                                                                                                                                                                                                                                                                                                                     |
| --------------------------- | ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A2A gateway, Teams receiver | Go on `distroless/static`           | `SSL_CERT_DIR` naming the mounted directory: the test CA and the public site are both accepted                                                                                                                                                                                                                                 |
| LiteLLM                     | the LiteLLM image at `v1.108.6`     | One file holding the image's bundle and the CA, named by `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE`                                                                                                                                                                                                                              |
| Credential broker           | the repo's `credential-proxy` image | The same file, named by `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `HTTPLIB2_CA_CERTS`, `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`, `CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE` (git's `http.sslCAInfo`), and — only when `spec.proxy.trustCABundleForCloudAPIRelay: true` — `CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE` (for `GoogleApiRelay`) |

What the measurements ruled out:

- `SSL_CERT_FILE` naming the CA alone replaces the public CAs in both Python images: the test
  server is accepted and the public site refused. The LiteLLM image already sets `SSL_CERT_FILE`
  to its own bundle.
- `SSL_CERT_DIR` does not reach LiteLLM's clients. With the CA in a directory under its OpenSSL
  hash name, `urllib` and `aiohttp` accept the test server; `httpx`, `requests` and LiteLLM's own
  completion calls refuse it.
- In the broker, `SSL_CERT_FILE` alone leaves `requests`, `gcloud` and `git` refusing.
  `REQUESTS_CA_BUNDLE` fixes the first two. git is built on GnuTLS and takes only its own
  setting.

So "added" needs a combined file in the two Python pods, and their root filesystems are
read-only. In both, an init container from the pod's own image writes that image's bundle
followed by the mounted CA into an `emptyDir`, and the main container mounts the `emptyDir`
read-only:

- The file is not written by the main container, and not into a volume it can write. A brokered
  command can write the broker's scratch volumes, so a trust file there could be changed by one.
- In the broker, child commands already inherit `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`,
  `HTTPLIB2_CA_CERTS` and `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH` (the executor's forwarded list); git
  gets `http.sslCAInfo` in the configuration layer the broker forces on every git it runs, beside
  the per-forge entries. `GoogleApiRelay` ignores `SSL_CERT_FILE` and verifies against the system
  public roots only unless the operator renders `CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE`
  (reserved in `SensitiveEnvVars` and `mergeCredentialProxyEnv`) from
  `spec.proxy.trustCABundleForCloudAPIRelay: true`. That field governs the relay's own connections
  and nothing else of the broker. The token the relay sends comes from
  `GoogleApiRelay.authorization_header`, which refreshes through the Google auth library on
  `requests`: it reads `REQUESTS_CA_BUNDLE` and the proxy variables. On an install with
  `spec.security.workloadIdentityFederation`, the refresh is an HTTPS call to Google, so it goes
  through the proxy and trusts the bundle whatever the field says, and a proxy that re-signs it can
  read the token. On an install with Workload Identity alone, the token comes from the metadata
  server, which is on `NO_PROXY` always. `gcloud` and `kubectl` under `/v1/exec` trust the bundle by
  design: they are the child commands of the first sentence of this item.
- The exec tier, the pods that run the brokered commands and `/v1/gcp/`, is a copy of the broker's
  Deployment with every Secret-backed volume dropped but two, kept by name. It keeps the proxy
  variables, the bundle's volume, and (when opted in) `CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE`:
  the bundle holds public certificates, and a brokered command sent through the proxy fails on the
  certificate without it. The other is the profile identity map, which names ServiceAccounts.
- The gateway, the Teams receiver and `kube-proxy` take a volume and one variable. No file is
  built. `kube-proxy` is the same Go image family as the first row of the table; it was measured
  on an install, not in the table's run.
- The `agent-api-auth` container in the agent's pod runs from the broker's image; it gets no
  proxy variables and gets no bundle.

The named key, and no other key of the Secret, is mounted read-only as `ca.crt` at
`/etc/kube-agents/outbound-ca` under the volume name `outbound-ca` in every pod. That name is
outside the reserved `vcs-forge-ca-` prefix and differs from `a2a-nats-ca`, `openai-compatible-ca`
and `ghes-ca`, so it cannot collide with a per-forge bundle or the bus CA.

The GitHub token minter is not in this design's build and follows it. The chart renders it, so
the chart gives it the proxy variables, the proxy's egress rules on its own policy, and the bundle
as the A2A gateway takes it, through `SSL_CERT_DIR`, beside a GitHub Enterprise Server CA where the
install has one.

## `kube-proxy`

`<agent>-kube-proxy` also calls out of the cluster: the GKE API, Google's token endpoints and the
fleet control planes. It takes both `spec.proxy` and the bundle:

- The operator sets `spec.proxy`'s variables on it, with the same built-in `NO_PROXY`. Its
  NetworkPolicy limits ingress only, so it takes no egress rule for the proxy.
- It takes the bundle as the A2A gateway does: the named key mounted read-only at
  `/etc/kube-agents/outbound-ca`, and `SSL_CERT_DIR` naming that directory. It is Go on
  `distroless/static`, and its clients for Google's APIs and for a cluster's DNS endpoint verify
  against the system roots.

### A fleet cluster reached by IP address

The bundle does not fix one case. `kube-proxy`, the broker's `kubectl`, and the broker's
fleet-Kubernetes watcher relay (`/v1/k8s/`) reach a fleet cluster's API server by its DNS endpoint
or by an IP address. `kube-proxy` reaches the install's own cluster the same way when the agent
names it by its `gke_` ID, so what follows holds for it too. By DNS endpoint, `kube-proxy` and
the broker's `kubectl` check the server's certificate against the system roots, which the bundle
adds to. The broker's watcher relay does not: its request carries the broker's Google access token,
so by DNS endpoint it checks against the public roots only, and against the bundle only when
`spec.proxy.trustCABundleForCloudAPIRelay` is `true`
(`CredentialProxyHandler._watcher_k8s_connection`). By IP address, each of the three checks against
that cluster's own CA, so behind a proxy that re-signs HTTPS the call fails whatever the bundle
holds.

To resolve it, the address is listed in `spec.proxy.noProxy`, so the call skips the proxy and
sees the cluster's own certificate. This needs nothing outside the install, it is the setting the
same installer uses for every other host that must bypass the proxy, and it was measured on an
install: the call failed through the proxy and succeeded with the address on `noProxy`.

The cost accepted is that it works only for an address the pod can reach without the proxy. A
private control-plane address, the usual way to reach a private cluster, is such an address. A
control plane on a public IP address, on a network whose only way out is the proxy, is not, and
needs one of the options below.

Other options considered and not chosen:

| Option                                             | For                                                                                      | Why not chosen                                                                                                                                                                                                                                                                             |
| -------------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| The proxy exempts that destination from re-signing | Works where the proxy is the only way out; no kube-agents change                         | It is the company's proxy policy, which the install neither sets nor sees; one entry per control plane; that traffic is no longer inspected                                                                                                                                                |
| Reach the cluster by its DNS endpoint              | Verified against the system roots, so the bundle covers it; no list of addresses to keep | The cluster must publish a DNS endpoint and admit the caller on it, and this design does not change which endpoint a cluster is reached by; the agent's endpoint rule ([private-endpoint-selection.md](private-endpoint-selection.md)) already prefers the DNS endpoint where there is one |

## What stays as it is

- Per-forge `caBundleRef` keeps its meaning: a CA for one host. A forge behind the proxy needs
  only the new bundle; a forge on `noProxy` with its own CA still needs its own field. The
  LiteLLM endpoint bundle still names the server's CA for that host alone by default. With
  `trustCAProcessWide` on, the gateway's combined trust file holds it too (see the open points
  below).
- Calls that check their own CA are untouched: the Kubernetes API, the bus, a fleet cluster
  reached by address.
- A private CA with no proxy (a network that intercepts silently, or internal services alone) is
  not served. A later change can accept the bundle without a proxy and keep this field working.

## Alternatives not taken

- A bundle that works without a proxy has the same exposure once on and covers more networks.
  The narrower form can be widened later; the wider one could not be narrowed.
- Choosing the pods: a pod left out does not become safer behind this proxy; its calls fail.
- Per-host trust, as the forge field does: the proxy re-signs every host, so every host would
  need listing, and each client would need its own trust code.
- Replacing the public CAs is stricter, but a `noProxy` host with a public certificate, such as
  Google's APIs over a private route, then fails. It can be added later as an opt-in.

## Open points for the build

- Rotation: Go reads its roots once and the combined files are written at start, so a changed
  Secret takes effect on a restart. Whether the operator rolls the pods on a change, or the
  docs tell the installer to, is decided in the build.
- A forge with both bundles: git's per-host `http.<url>.sslCAInfo` takes precedence over the
  host-less one. The build must show a forge that names its own CA still verifies through the
  proxy.
- A LiteLLM endpoint with both bundles: the endpoint bundle replaces the public CAs for its
  entries and the chart sets no process-wide TLS variable beside it today. The build decides what
  an endpoint that names its own CA and is reached through the proxy trusts. The site page and
  the chart test that state today's rule are updated in the same change. Decided in #9973: the
  endpoint bundle keeps `ssl_verify` on its entries. Behind an explicit opt-in that is off by
  default (`litellm.openaiCompatible.trustCAProcessWide`), it is also appended to the gateway's
  combined file after the proxy's, because LiteLLM's Gemini-native routes read only the
  process-wide file.
- The volume name: `outbound-ca` is not reserved against volumes an install adds itself. The build
  decides whether it joins the reserved names.
- The CRD guard: `helm upgrade` does not update CRDs, so the chart's existing guard must fail the
  render when the value is set against a CRD that predates the field.

## Tests

- Operator unit tests: the volume, the mount and the variables on the broker, the gateway, the
  Teams receiver and `kube-proxy`; nothing on any container of the agent's pod; no change with no bundle set; a
  bundle beside a per-forge `caBundleRef` with distinct volume names.
- `kube-proxy`'s own tests: its Container API client and its cluster transports keep the
  environment's proxy function, and a DNS endpoint's transport names no roots of its own.
- Chart tests: LiteLLM's init container, volume and variables; the value reaching the
  `PlatformAgent`; no change with no bundle set. The kustomize copy of LiteLLM gets no bundle.
- Admission: the field refused without `httpsProxy`.
- Live validation: a forward proxy that re-signs TLS with a test CA, on a private address in the
  install's VPC. Without the bundle a forge call, a chat call and a model call fail on the
  certificate; with it they succeed, and a public `noProxy` host still verifies.

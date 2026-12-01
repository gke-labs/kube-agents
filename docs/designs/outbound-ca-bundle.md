# A CA bundle for an install behind a TLS-inspecting proxy

Some corporate proxies open every HTTPS call and answer it with a certificate signed by the
company's own CA. A pod that trusts only the public CAs refuses that certificate, so behind such
a proxy every outside call fails. `spec.proxy` gives the pods the proxy; nothing gives them its
CA. A CA can be set today for one forge host (`caBundleRef`) and for one LiteLLM endpoint
(`litellm.openaiCompatible.caBundleSecretRef`), and for nothing else.

This document decides how an install names that CA once, which pods trust it, and how each pod
is made to.

## The decision

The bundle is one field inside the proxy setting: `spec.proxy.caBundleRef` on the
`PlatformAgent`, `platformAgent.proxy.caBundleRef` in the chart. It names a Secret key holding
PEM certificates. `spec.proxy` already requires a proxy URL, so a bundle with no proxy cannot be
written; the bundle also requires `httpsProxy`, because a proxy for plain HTTP alone re-signs
nothing.

The pods that trust it are the four the proxy setting reaches: the credential broker, the A2A
gateway, the Teams inbound receiver and LiteLLM. The agent container gets nothing, as with the
proxy variables. They trust it for every outside call, not for named hosts, because the proxy
re-signs every host. The bundle is added to the public CAs, so a host on `noProxy` that shows a
public certificate keeps working.

An install that sets no bundle renders the same objects as before.

## What trusting the bundle means

Whoever holds the private key of a CA in the bundle can present a certificate for any host name
to these four pods, and so read and change their outside calls, including the ones that carry
the forge, chat and cloud credentials. For the company that runs the proxy this is the purpose.
It is wider than any trust the install grants today, so the setting is guarded:

- It is a Secret, not a ConfigMap, for the reason `ForgeCABundleRef` gives: changing it then
  needs the same rights as changing the token Secrets.
- Where the console's admission policy is on, the web console cannot add or change it: the
  console may change only `spec.integration`, so `spec.proxy` is out of its reach and the policy
  needs no change.
- It cannot be set without an HTTPS proxy.

## How each pod is made to trust it

The four pods take a CA in three different ways. Each line below was measured in the image named,
against an HTTPS server signed by a test CA and against a public site.

| Pod                         | Image                               | What works                                                                                        |
| --------------------------- | ----------------------------------- | ------------------------------------------------------------------------------------------------- |
| A2A gateway, Teams receiver | Go on `distroless/static`           | `SSL_CERT_DIR` naming the mounted directory: the test CA and the public site are both accepted    |
| LiteLLM                     | the pinned image (`v1.108.6` here)  | One file holding the image's bundle and the CA, named by `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` |
| Credential broker           | the repo's `credential-proxy` image | The same file, named by `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and git's `http.sslCAInfo`          |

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
- In the broker, child commands already inherit `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` (the
  executor's forwarded list); git gets `http.sslCAInfo` in the configuration layer the broker
  forces on every git it runs, beside the per-forge entries.
- The exec tier, the pods that run the brokered commands, is a copy of the broker's Deployment
  with every Secret-backed volume dropped. It keeps the proxy variables, so it keeps this one
  Secret volume, by name: the bundle holds public certificates, and a brokered command sent
  through the proxy fails on the certificate without it.
- The gateway and the Teams receiver take a volume and one variable. No file is built.
- The `agent-api-auth` container in the agent's pod runs from the broker's image; it gets no
  proxy variables and gets no bundle.

The named key, and no other key of the Secret, is mounted read-only as `ca.crt` at
`/etc/kube-agents/outbound-ca` under the volume name `outbound-ca` in every pod. That name is
outside the reserved `vcs-forge-ca-` prefix and differs from `a2a-nats-ca`, `openai-compatible-ca`
and `ghes-ca`, so it cannot collide with a per-forge bundle or the bus CA.

## What stays as it is

- Per-forge `caBundleRef` and the LiteLLM endpoint bundle keep their meaning: a CA for one host.
  A forge behind the proxy needs only the new bundle; a forge on `noProxy` with its own CA still
  needs its own field.
- Calls that check their own CA are untouched: the Kubernetes API, the bus, a fleet cluster
  reached by address.
- The GitHub token minter gets no proxy from `spec.proxy` and gets no bundle here. An install
  that mints GitHub tokens behind an inspecting proxy still needs it; that is a separate change.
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
  Secret takes effect on a restart. Whether the operator rolls the four pods on a change, or the
  docs tell the installer to, is decided in the build.
- A forge with both bundles: git's per-host `http.<url>.sslCAInfo` takes precedence over the
  host-less one. The build must show a forge that names its own CA still verifies through the
  proxy.
- A LiteLLM endpoint with both bundles: the endpoint bundle replaces the public CAs for its
  entries and the chart sets no process-wide TLS variable beside it today. The build decides what
  an endpoint that names its own CA and is reached through the proxy trusts. The site page and
  the chart test that state today's rule are updated in the same change.
- The volume name: `outbound-ca` is not reserved against volumes an install adds itself. The build
  decides whether it joins the reserved names.
- The CRD guard: `helm upgrade` does not update CRDs, so the chart's existing guard must fail the
  render when the value is set against a CRD that predates the field.

## Tests

- Operator unit tests: the volume, the mount and the variables on the broker, the gateway and the
  Teams receiver; nothing on any container of the agent's pod; no change with no bundle set; a
  bundle beside a per-forge `caBundleRef` with distinct volume names.
- Chart tests: LiteLLM's init container, volume and variables; the value reaching the
  `PlatformAgent`; no change with no bundle set. The kustomize copy of LiteLLM gets no bundle.
- Admission: the field refused without `httpsProxy`.
- Live validation: a forward proxy that re-signs TLS with a test CA, on a private address in the
  install's VPC. Without the bundle a forge call, a chat call and a model call fail on the
  certificate; with it they succeed, and a public `noProxy` host still verifies.

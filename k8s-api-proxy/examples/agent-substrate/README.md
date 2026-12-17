# Agent Substrate actors behind the egress gateway

One `k8s-api-proxy` Deployment serves actors running on
[Agent Substrate](https://github.com/agent-substrate/substrate), started directly or as
[AX](https://github.com/google/ax) tasks. An actor holds no credential: its `kubectl` sends a
placeholder token, Substrate's egress gateway replaces it with a short-lived JWT minted for that
actor, and the proxy verifies the JWT, applies its policy and forwards the request with a
credential of its own. The proxy needs no code for this: `--auth-mode=jwt` and the flags below
match the token Substrate documents. The flags are described in the
[module README](../../README.md), and the [egress gateway example](../egress-gateway/) covers the
deployment questions that are the same for any gateway: the serving certificate, why the
NetworkPolicy is not the boundary, and what the partition and the shared capacity do and do not
isolate. The Service name here differs from that example's. What the proxy holds an actor to,
beside what it holds a pod to, is in the module README's
[caller contract](../../README.md#what-the-proxy-holds-each-caller-to).

[`proxy.yaml`](proxy.yaml) holds the Kubernetes objects. The rule that makes the gateway inject
the token is given twice, once per project: [`egress-policy-rules.yaml`](egress-policy-rules.yaml)
for Substrate and [`ax-gateway.yaml`](ax-gateway.yaml) for AX.
[`actor-kubeconfig.yaml`](actor-kubeconfig.yaml) is the kubeconfig an actor uses.

What is said here about Substrate and AX comes from the public documents under [Sources](#sources),
at Substrate `v1.1.0` and AX `v0.4.0`. Check another release against its own documents.

## What an admitted actor can do

The proxy admits an actor of the atespaces listed in `--jwt-allowed-partitions`, on a token the
gateway injected for the proxy's audience. The list is what narrows it. Substrate's guide says
"Atespace editors write the egress policy, so they choose both the audience and the host that
receives the token", and that a relying party should check `sub` or `actor.ate.dev` as well as
`aud` ([known limitations][actor-jwts-limits]): anyone who can edit an atespace on the install can
write the rule in this example, so without the list their actors would be admitted too.

Every admitted actor reads what the proxy's own ServiceAccount can read, whatever its atespace:
the proxy sends every request upstream with that one credential. `proxy.yaml` binds it to the
`view` ClusterRole in one namespace, `shared-readonly`, and `view` does not include Secrets. The
proxy runs in its default mode, which forwards reads and server-side dry runs and no other write,
with Secret redaction on, also the default. The partition keeps cached responses and coalesced
fetches within one atespace; it does not give atespaces different authority.

## Who provides what

Substrate provides the identity: it mints the actor JWT, and its identity provider serves the
OpenID Connect discovery document and the key set a relying party verifies it with
([Actor JWTs][actor-jwts]). Substrate's egress gateway provides the injection: for a request an
`https` rule matches, it terminates the actor's TLS, replaces the header the rule names with the
token and opens its own TLS connection to the origin
([egress credential injection][egress-injection]). Whoever writes the actor's egress policy (or
the AX `Gateway`) provides the rule, and so chooses the audience and the host that receives the
token.

You provide the proxy: the Deployment, its serving certificate, its upstream credential and the
flags that say which tokens it admits.

## The proxy's arguments

Each caller argument in `proxy.yaml` matches one property of the token:

- `--auth-mode=jwt`: callers present a signed JWT as a bearer token.
- `--jwt-issuer=https://idp.ate-system.svc`: the token's `iss`. Substrate's default is
  `https://idp.<namespace>.svc`, and the proxy reads the key set's URL from the discovery document
  the issuer serves under it, so no `--jwt-jwks-url` is needed.
- `--jwt-ca-file=/var/run/secrets/k8s-api-proxy/issuer-ca/ca.crt`: the roots the issuer's serving
  certificate is verified against. `proxy.yaml` projects the ClusterTrustBundle of the signer
  Substrate's guide names for that certificate ([reaching the issuer][actor-jwts-issuer]).
- `--jwt-signature-algorithms=ES256`: the token's `alg`. An install signs with `ES256` unless it
  was set to `RS256`; name the one yours uses. A token signed with another algorithm is refused
  before the key set is consulted.
- `--jwt-audiences=k8s-api-proxy.actor-proxy.svc.cluster.local`: the token's `aud`, which is the
  rule's `audiences`. Substrate adds no audience of its own.
- `--jwt-required-sub-prefix=actor/`: the token's `sub`, `actor/<atespace>/<name>`. The same keys
  sign `worker-for-actor/...` tokens, which Substrate's guide says a relying party that wants the
  actor itself must reject; this flag rejects them.
- `--jwt-uid-claim=actor\.ate\.dev.actorUID`: the caller's UID, from the object under the token's
  `actor.ate.dev` claim. The key holds dots, so each is escaped. The UID tells apart an actor
  deleted and recreated under one name, which the `sub` does not.
- `--jwt-partition-claim=actor\.ate\.dev.atespace`: the caller's partition, the actor's atespace.
  A token without it is refused.
- `--jwt-allowed-partitions=team-a,team-b`: the atespaces admitted; an actor of any other is
  refused ([What an admitted actor can do](#what-an-admitted-actor-can-do)).
- `--partition-by-caller=partition`: cached responses and coalesced fetches stay within one
  atespace.

No `--jwt-username-claim` is set, so the username is the `sub`. For an AX task that is
`actor/<atespace>/<task>`: AX names a task's actor after the task ([AX networking][ax-networking]).
The audit record carries the username, the UID and the partition.

## Limits for one actor

Every actor's request reaches the proxy from the egress gateway, so the source address says
nothing about who sent it. The proxy's per-caller limits do not read it: they count under the
username the token gave the caller, here the `sub`, `actor/<atespace>/<name>`. `proxy.yaml` sets
both, per replica:

- `--max-in-flight-per-caller=8`: the requests one actor may have in flight. The replica forwards
  24 at once for all callers (`--max-in-flight`, not set in the example), so one actor holds at
  most a third of them.
- `--max-long-running-per-caller=8`: the watches and pod `log` reads one actor may have open,
  followed or not. The shared cap does not count these. The flag also counts `exec`, `attach`,
  `portforward` and `proxy`, which this example's mode refuses before anything is counted.

An actor at a limit is answered `429`, and other actors are served meanwhile, those of the same
atespace included. `kubectl` retries the answer, which is enough for a request in flight; a ninth
watch fails unless one of the actor's streams closes within those retries. The
[module README](../../README.md) has the answer, its audit reasons and what a low in-flight limit
costs a cold `kubectl`.

The count is per actor name. The UID is not part of it, so an actor recreated under one name
shares the count with requests its predecessor still has open. Nothing here limits an atespace:
three actors at the in-flight limit fill the shared cap whichever atespaces they are in, and the
partition separates cached responses, not capacity. Size the limit and `--max-in-flight` for the
number of actors you expect to be busy at once.

## The egress rule

[`egress-policy-rules.yaml`](egress-policy-rules.yaml) is the rule in the form Substrate's guide
gives ([Actor JWTs in an egress rule][egress-injection-jwt]): an `https` rule for the proxy's
hostname whose `effects.replaceHeaders` entry names the `Authorization` header, the prefix
`"Bearer "` and `actorJwt` with its `audiences` and `expirationSeconds`. The audience must be one
of `--jwt-audiences`. `expirationSeconds` has no default and is from 300 to 3600; the gateway
reuses a token until a third of its lifetime is left.

[`ax-gateway.yaml`](ax-gateway.yaml) is the same rule in an AX `Gateway`. AX's manifest guide says
each entry of `spec.egress` is a Substrate `EgressRule`, that a header can take `actorJwt`, and
that a task binds one `Gateway` through `spec.gateway` ([AX manifests][ax-gateway]); for the fields
under `actorJwt` it points to Substrate's guide, which is where the ones here come from.

The rule injects a token; the proxy admits it only for an actor of a listed atespace. The
`Gateway`'s `metadata.atespace` must therefore be one of `--jwt-allowed-partitions`: AX's guide
says the bound `Gateway` must exist in the task's atespace ([binding a gateway][ax-binding]), so a
task that binds this one is an actor of that atespace, and the proxy answers an actor of an
unlisted one `401`. The example uses `team-a`: it is the `Gateway`'s atespace in `ax-gateway.yaml`
and one of the two listed in `proxy.yaml`. Substrate's form of the rule carries no atespace or
namespace; there it is the atespace of the actor whose policy holds the rule that must be listed.

The Service listens on port 443, the port an `https` rule matches when it lists none. The hostname
is the Service's `.svc.cluster.local` name, the form AX's guide uses for a service inside the
cluster. Use that one name in the rule, in the kubeconfig and in the proxy's certificate.

## The actor's kubeconfig

`token: placeholder` gives `kubectl` an `Authorization` header for the gateway to replace: the
gateway discards the value the actor sent. `certificate-authority` is the egress trust bundle,
because the actor's TLS connection ends at the gateway ([egress trust bundle][egress-trust]); the
path in the file is where an AX sandbox has it ([outbound TLS and credentials][ax-sandbox]).

A request to a host no rule allows is refused by the gateway and never reaches the proxy. The
placeholder reaches the proxy only when a rule allows the proxy's host without the
`replaceHeaders` entry, and the proxy answers it `401`. When the gateway cannot mint the token it
fails the request itself, so the proxy never sees it.

## Before applying, replace

- the image tag, with a kube-agents release whose `k8s-api-proxy` image has the
  `--jwt-signature-algorithms` flag. Shipping the image is not enough: an image from before the
  flag stops at startup on it;
- the atespaces in `--jwt-allowed-partitions`, with the ones whose actors may use the proxy;
- the `podCertificate` volume's `signerName`;
- `--jwt-issuer`, when your install's issuer is not `https://idp.ate-system.svc`;
- `--jwt-signature-algorithms`, when your install signs with `RS256`;
- the NetworkPolicy's selectors, when the egress gateway does not run in `ate-system` with the
  pod label `app: atenet-egress`;
- the `shared-readonly` namespace and the RoleBinding in it, to grant what actors may read;
- the `atespace` in `ax-gateway.yaml`, with the atespace of the tasks that bind the `Gateway`. It
  must be one of the atespaces in `--jwt-allowed-partitions`.

The two projected volumes need Kubernetes features that are off by default before 1.37
([feature gates](https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates/)):
`PodCertificateRequest` for the `podCertificate` source (from 1.34) and
`ClusterTrustBundleProjection` for the `clusterTrustBundle` source (from 1.29). The second mounts
the issuer's roots with the selector Substrate's own controller uses ([ate-controller.yaml][ate-controller]).

## What this does not cover

### The gateway trusting the proxy's certificate

The gateway verifies an origin's certificate
against the public roots in its image, so a proxy certificate from a private signer fails there.
Substrate has a gateway-wide setting, `--egress-upstream-ca-bundle-configmap`, that replaces those
roots with a bundle; the gateway then trusts it for every actor and every `https` origin
([origins signed by a private CA][egress-injection-ca]). Trust scoped to one origin is requested in
[agent-substrate/substrate#3648](https://github.com/agent-substrate/substrate/issues/3648)
(private upstream CA trust scoped to a configured origin), and an operator-provided additional
bundle at install time in
[agent-substrate/substrate#2684](https://github.com/agent-substrate/substrate/issues/2684). This
example does not set either up.

### A proxy in another cluster than the issuer

`proxy.yaml` assumes the proxy runs where
`idp.<namespace>.svc` resolves and the signer's ClusterTrustBundle exists. Elsewhere the issuer
has to be published on a host with a publicly trusted certificate and Substrate's issuer set to
that host ([reaching the issuer][actor-jwts-issuer]); `--jwt-issuer` is then that URL and
`--jwt-ca-file` is deleted.

### Certificate binding, and authority for one task

A token the gateway bound to a client certificate carries `cnf`, and Substrate's guide says the
upstream must compare it with the certificate on its connection. The proxy's `jwt` mode does not
read `cnf`: it admits the token as a bearer token. A bound token that is stolen is therefore usable
from any connection the NetworkPolicy admits, for the rest of its lifetime.

The token's claims name the actor, not a piece of work the actor was given, so the proxy can admit
an actor but cannot limit a request to a task.

The module README lists these beside what the proxy does not hold a pod to:
[What the proxy holds each caller to](../../README.md#what-the-proxy-holds-each-caller-to).

### Revocation and a recreated actor

Substrate lists both as known limitations: a token stays
valid until its `exp`, and for part of a token's lifetime after an actor is recreated the gateway
can inject a token with the old actor's UID ([known limitations][actor-jwts-limits]).

### A run against Substrate

This example has been exercised only by the tests in this repository
([`pkg/proxyserver/agent_substrate_test.go`](../../pkg/proxyserver/agent_substrate_test.go)), which build the binary's handler from the arguments
in `proxy.yaml` and send it tokens made to the description in Substrate's guide, signed by a
stand-in issuer; [`agent_substrate_limits_test.go`](../../pkg/proxyserver/agent_substrate_limits_test.go)
beside it holds one actor at its limit while others are served. It has not been run against a Substrate or AX installation.

## Sources

- Agent Substrate, [Actor JWTs][actor-jwts]: the token's header and claims, the issuer, the
  discovery document and key set, the signing algorithm, `worker-for-actor` tokens.
- Agent Substrate, [egress credential injection][egress-injection]: the rule, `actorJwt`, what the
  gateway does when it cannot inject, origins signed by a private CA.
- Agent Substrate, [egress trust bundle][egress-trust]: the CA an actor trusts for connections
  through the gateway.
- AX, [writing manifests][ax-gateway]: the `Gateway`, `metadata.atespace`, `spec.egress`,
  `actorJwt`, that a bound `Gateway` is in the task's atespace, hostnames inside the cluster.
- AX, [inside the sandbox][ax-sandbox]: the trust bundle's path, in the table "Outbound TLS and
  credentials".
- AX, [networking][ax-networking]: a task's actor is named after the task.
- Agent Substrate, [ate-controller.yaml][ate-controller]: the selector the issuer's trust bundle
  is mounted with.
- Kubernetes, the feature gate reference linked above: the two projected volume sources.

[actor-jwts]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/actor-jwts.md
[actor-jwts-issuer]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/actor-jwts.md#reaching-the-issuer
[actor-jwts-limits]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/actor-jwts.md#known-limitations
[egress-injection]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/egress-credential-injection.md
[egress-injection-jwt]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/egress-credential-injection.md#actor-jwts
[egress-injection-ca]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/egress-credential-injection.md#origins-signed-by-a-private-ca
[egress-trust]: https://github.com/agent-substrate/substrate/blob/v1.1.0/docs/guides/egress-trust-bundle.md
[ax-gateway]: https://github.com/google/ax/blob/v0.4.0/docs/manifests.md#gateway
[ax-binding]: https://github.com/google/ax/blob/v0.4.0/docs/manifests.md#binding-a-gateway
[ax-sandbox]: https://github.com/google/ax/blob/v0.4.0/docs/sandbox.md#outbound-tls-and-credentials
[ax-networking]: https://github.com/google/ax/blob/v0.4.0/docs/networking.md
[ate-controller]: https://github.com/agent-substrate/substrate/blob/v1.1.0/manifests/ate-install/ate-controller.yaml

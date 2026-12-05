# Reaching the Consoles Through an Internal Gateway

**Status:** proposed for review. Nothing in this document is built.

## Summary

An install has two browser consoles: the web console, which the chart renders, and the A2A console,
which the operator renders. Both are reached with `kubectl port-forward` and nothing else. Each sits
behind a NetworkPolicy that admits no ingress and answers only a loopback `Host`, and neither has a
login.

A regulated install reported that it serves internal tools through an Istio Gateway and cannot hand
its operators `pods/portforward`. To put the consoles behind its gateway it added a NetworkPolicy of
its own for the gateway's pods and had the gateway rewrite the authority to `localhost`, and for
the web console the `Origin` as well. Both are workarounds around locks the product placed on
purpose, and the rewrite removes the one check that tells the console which name the browser used.

This document proposes an opt-in setting, per console, with two parts that only work together: the
pods that may reach the console's port, named by namespace and pod labels, and the exact host names
the console answers to those pods. With the setting absent, both consoles are exactly as closed as
today. With it set, the gateway becomes the console's access control, and the install must make
that gateway authenticate every request and admit only the people who should use the console,
because the consoles still have no login and the product cannot check a gateway it does not render.

The setting has costs the reviewers should see before the detail. Turning it on or off for the A2A
console restarts the bus and the auth callout. It supports a gateway that runs as pods on the pod network, and not one
that reaches pods from node or load-balancer addresses. It makes a shared credential reachable by
everyone the gateway admits.

The document also records what stays out: a login inside the consoles, per-user identity on the
bus, wildcard hosts, CIDR peers, and any object of the gateway itself.

## The two consoles today

|                       | Web console                                                                                                                                      | A2A console                                                                                                                                                                      |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Rendered by           | the chart, `charts/kube-agents/templates/web-console.yaml`, when `webConsole.enabled`                                                            | the operator, `k8s-operator/internal/controller/platformagent_a2a_console.go`                                                                                                    |
| Server                | `a2a/cmd/web-console/`                                                                                                                           | `a2a/cmd/console/`, `a2a/console/`; page in `a2a/web/`                                                                                                                           |
| Service               | ClusterIP, port 8080; the type is a literal                                                                                                      | ClusterIP, port 8080                                                                                                                                                             |
| Replicas              | 1, a literal; turn state is in memory                                                                                                            | 1, `Recreate`                                                                                                                                                                    |
| What it holds         | the agent's API key (`API_SERVER_KEY`), server-side; the browser never receives it                                                               | the shared `console` bus password, which `GET /config.json` hands to the page                                                                                                    |
| What a visitor can do | chat with the agent, and, with `webConsole.environment.enabled` (the default), change repositories, models and patches through its `POST` routes | read the bus as `console`, send chat turns and confirmations                                                                                                                     |
| NetworkPolicy         | `ingress: []` on the console's pods                                                                                                              | no ingress rules on the console's pods (`<name>-a2a-console-netpol`), applied with the fences                                                                                    |
| `Host` check          | `requireLocalHost`: the host part must be `localhost`, `127.0.0.1` or `::1`; any port; 403 otherwise                                             | `guard`: `Host` must equal `localhost:8080` or `127.0.0.1:8080`, ignoring case; 421 otherwise. The list is the env `CONSOLE_ALLOWED_HOSTS`, which the operator sets to those two |
| Cross-origin check    | `requireConsoleRequest` on every `POST`: a custom header, a JSON content type, and an `Origin`, when present, whose host equals `Host`           | none in the server. The page's websocket goes through `GET /bus` to the bus, which checks `Origin` against `allowed_origins`: `http://localhost:8080`, `http://127.0.0.1:8080`   |
| Framing               | refused on every answer                                                                                                                          | refused on every passing answer                                                                                                                                                  |
| Login                 | none                                                                                                                                             | none                                                                                                                                                                             |
| Request log           | none                                                                                                                                             | none                                                                                                                                                                             |

Why each lock is there, in the source's own words:

- **No ingress.** "Any pod that reached it could GET /config.json and read the console password, so
  no pod reaches it" (the A2A console's policy). For the web console, no other workload may "reach
  the console and borrow the agent API key it holds". A port-forward enters from the node, which a
  NetworkPolicy does not govern.
- **Loopback `Host`.** A page on another origin can point its own DNS name at `127.0.0.1` while a
  port-forward runs. The browser still sends that page's name in `Host`, so a check against the
  loopback names refuses it. This is the DNS-rebinding defence, and for the A2A console it is the
  only thing between such a page and `/config.json`.
- **No login.** `kubectl port-forward` carries no end-user identity. The Kubernetes grant
  `pods/portforward` on the namespace is the access gate for both consoles.

The A2A console's own notes already expect this to change: "This is where the console starts, not
where it is expected to stay", and `a2a/web/README.md` says "We expect this to grow into in-cluster
ingress with per-user identity, which needs the NATS account split." `docs/designs/spec-nats-deployment.md`
says a TLS front for "an Ingress or Gateway in front of the console" is not rendered. The web
console's page says "Never expose the console through an unauthenticated LoadBalancer, Ingress, or
NodePort", which already allows for an authenticated front in words while the product refuses one
in fact.

Two other browser surfaces are out of scope: the Hermes dashboard on the gateway pod's loopback, and
the local Kube Agents Console in `admin_console/` (`docs/designs/admin-console.md`).

## What the report did, and why it is not good enough

1. A hand-made NetworkPolicy admitting the gateway's pods to each console. NetworkPolicies are
   additive, so it works, but it lives outside the release, nothing ties it to the console's port,
   and an upgrade that renames a label silently closes or leaves open the wrong thing.
2. The gateway rewrites the authority to `localhost:8080`, and for the web console rewrites
   `Origin` too. After the rewrite the console sees `localhost` for every request, whatever name
   the browser used. The `Host` check then proves nothing, and the web console's cross-origin check
   compares two values the gateway wrote.
3. For the A2A console the authority rewrite alone is not enough: the page's websocket carries the
   browser's real `Origin` to the bus, and the bus refuses any origin not in `allowed_origins`. The
   gateway must rewrite `Origin` on the websocket path as well, after which the bus's check too
   compares a value the gateway wrote.

## The decision asked of the reviewers

Four questions, in order. The rest of the document assumes "yes" to each, and says where a "no"
stops the work.

1. **May a console be reached through a gateway at all, while it has no login of its own?** The
   proposal is yes, as an explicit opt-in, on the condition that the install's gateway
   authenticates every request. The product then states plainly that the gateway is the access
   control. A "no" here ends the work with documentation only (alternative A).
2. **Both consoles, or the web console only?** They hold different things. The web console keeps
   its key on the server. The A2A console hands the page a shared bus password, and turning its
   setting on or off restarts the bus. The proposal is both, in two changes, web console first. A
   reviewer may accept the first and hold the second until the bus has per-user accounts.
3. **Is a gateway that runs as pods enough?** The setting names pods. A gateway on the host
   network, or a managed load balancer that reaches pods from its own subnet, cannot be named that
   way. See [Gateways the setting cannot name](#gateways-the-setting-cannot-name).
4. **Is a required acknowledgement value worth its cost?** See [The acknowledgement](#the-acknowledgement).

## The design

### One setting per console, two parts

Each console gets one optional block. It has the same shape for both; where it lives differs
because the renderers differ.

```yaml
# Web console: a chart value.
webConsole:
  gateway:
    hosts:
      - console.agents.internal.example
    ingressFrom:
      - namespace: istio-ingress
        podLabels:
          istio: internal-gateway
    gatewayAuthenticates: true

# A2A console: a PlatformAgent field, set through platformAgent.* in the chart.
spec:
  a2aConsole:
    gateway:
      hosts:
        - a2a.agents.internal.example
      ingressFrom:
        - namespace: istio-ingress
          podLabels:
            istio: internal-gateway
      gatewayAuthenticates: true
```

Both consoles serve from the root path, so each needs a host name of its own. A single shared block
would force the two to be opened together, and question 2 above may be answered differently for
each; hence two blocks.

Rules that hold for both:

- `hosts` and `ingressFrom` are required together. Hosts without a peer changes nothing a browser
  can reach. A peer without hosts admits pods that the `Host` check then refuses, which reads as a
  broken setup; refusing the half-set block at render is clearer.
- An absent block renders today's objects byte for byte. A block that is present must be whole:
  at least one host, at least one peer, and the acknowledgement. Anything less, an empty block
  included, is refused.
- The setting never changes the Service type, adds a Service, or renders any gateway object
  (`Gateway`, `VirtualService`, `HTTPRoute`, `AuthorizationPolicy`, `Ingress`). The install owns
  its gateway.
- The block is refused where the install has accepted the absence of NetworkPolicy enforcement.
  See [NetworkPolicy enforcement](#networkpolicy-enforcement).

### `ingressFrom`: which pods may reach the console

Each entry is one NetworkPolicy peer with **both** selectors set:

```yaml
- from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: istio-ingress
      podSelector:
        matchLabels:
          istio: internal-gateway
  ports:
    - protocol: TCP
      port: 8080
```

- `namespace` is one namespace name, a DNS label. It is matched on `kubernetes.io/metadata.name`,
  the label the API server sets and a namespace owner cannot forge, as the chart's
  `platformAgent.monitoringScraperNamespace` and the operator's metrics peers already do. The name
  is all the peer checks about the namespace. If no namespace of that name exists, because of a
  typo or because the gateway was removed, whoever can create one with that name, and a pod with
  the labels in it, is admitted as the gateway. For the A2A console the operator sets a condition
  while a named namespace is absent; the chart cannot see it for the web console, and the docs say
  to check the name.
- `podLabels` is a non-empty map of exact label values. An empty map would admit every pod in the
  namespace, and a gateway namespace often holds more than the gateway. The schema requires at
  least one label; there are no match expressions.
- No `ipBlock`. See [Gateways the setting cannot name](#gateways-the-setting-cannot-name).
- At most four entries. One is the expected number; a second covers a gateway being moved.
- The rule names the console's port only.
- The console's own namespace is refused as `namespace`: the pods beside the console are the
  agent's, and none of them is a gateway.

**For an admitted pod, this rule is the only control.** Traffic from the console's own node is
not governed by NetworkPolicy at all, as the kubelet's probes are not, so a host-network pod on
that node counts as admitted while the block is set, as it can reach the console under a loopback
name today. A pod the rule admits can send any `Host`
and any `Origin` it likes, so the host list below does nothing against it. The labels must select
the gateway's pods and nothing else, and everything said below about hosts and origins is about
browsers and about gateways that behave as gateways.

The web console's rule is added to the policy the chart already renders, so the selector that
closes the pod and the rule that opens it cannot drift apart. The A2A console's rule is added in
`buildA2AConsoleNetworkPolicy`, which stays in the fence list. That list is applied before the
console's pod in a normal pass, and on its own when the resource is refused, degraded or frozen, so
the builder cannot decide from the block alone; when it renders the rule is set out under
[Who can log in to the bus through `/bus`](#who-can-log-in-to-the-bus-through-bus).

The bus's own policy does not change. It admits the websocket port from the console server's pods
only, and behind a gateway the console server is still the only websocket client of the bus. It
is a relay, though: see [Who can log in to the bus through `/bus`](#who-can-log-in-to-the-bus-through-bus).

The chart already takes one ingress peer from values, `platformAgent.monitoringScraperNamespace`,
a namespace name. This is the first setting that names pod labels for ingress, and the first on the
`PlatformAgent`. For egress the resource is of two minds: `spec.proxy.egress` and
`spec.networkPolicy.additionalEgress` deliberately take CIDRs only, to forbid "the selector-based
peers that would let a CR reference pods/namespaces the operator does not vet", while the egress
allow-list's extra rules are whole NetworkPolicy rules, selectors included. The shape above is the narrowest selector that can name a gateway: one
namespace by its immutable name and one set of exact labels, on one port, on a pod that today
admits nothing. It cannot express "every pod" or "every namespace".

### Gateways the setting cannot name

A pod selector matches pods that connect from their own pod addresses. Three kinds of gateway do
not, and the first version of the setting does not support them:

- **A gateway on the host network.** Its connections arrive from node addresses.
- **A managed load balancer that reaches pods directly**, such as a GKE Gateway backed by an
  internal Application Load Balancer with container-native load balancing. Its connections arrive
  from the load balancer's proxy-only subnet.
- **Istio ambient mode.** In-mesh traffic reaches the pod on the mesh's own tunnel port, and with a
  waypoint the source is the waypoint and not the gateway. A rule for port 8080 from the gateway's
  pods does not admit it.

Admitting the first two means an `ipBlock`. A node range or a proxy-only subnet is shared: every
host-network pod on those nodes, or every internal load balancer in that region of the network,
would be admitted, and the host list does nothing against an admitted peer. That is a weaker
setting than the one proposed, and it is question 3 for the reviewers: accept the pod-only scope
for now, or design a CIDR form with its own, stricter conditions. The proposal is the pod-only
scope, stated in the docs as a limit.

The report's gateway, an Istio ingress gateway Deployment, is covered.

### `hosts`: which names the console answers, and to whom

- Each entry is one exact host name: lowercase DNS labels, no scheme, no path, no wildcard, no IP
  address, no trailing dot, and no port. The first version supports a gateway that serves the
  name on port 443 and nothing else: a browser then sends the bare name in `Host` and in `Origin`,
  and the checks below compare like with like. A name served on another port is left out until
  someone needs it. An Istio ingress gateway was observed to forward `Host` as the client sent it,
  port included, and to route a listed name with each port tried in the `Host`, so a `Host` with a
  port does reach the console, which refuses it.
- An entry is compared with the whole `Host` value, ignoring case, so a `Host` that carries any
  port does not match. Both consoles compare the same way.
- At most four entries.
- A wildcard is refused because the rebinding defence rests on the console knowing every name it
  answers. An attacker who can create any name under a wildcard's suffix is back in.
- A loopback name in `hosts` is refused.

**Which connection may use which name.** This is what keeps the report's rewrite from working once
the port is open:

- A loopback name (the ones each console accepts today) is accepted only on a connection whose peer
  address is `127.0.0.1` or `::1`. A port-forward was observed to arrive that way (see below), since it
  dials the loopback address inside the pod's network namespace; traffic from the pod network does not.
- A listed host is accepted only on a connection whose peer address is not one of those two.

The peer address is compared after an IPv4-mapped IPv6 address is unmapped, since both servers
listen on both families.

So a gateway that rewrites the authority to `localhost:8080`, or an admitted pod that sends it, is
refused, and a port-forward cannot use the gateway's name. With the block absent the peer address
is not consulted and the check is today's.

The rule has a precondition: traffic from the pod network must not arrive from `127.0.0.1` or
`::1`. A mesh whose sidecar hands inbound traffic to the application from one of those addresses
inverts the rule: the listed host would be refused and a rewrite to a loopback name accepted. The
setting is not supported with such a sidecar on the console's pod, and the docs say so.

What was observed on a GKE cluster with Dataplane V2 (see
[What was tried before review](#what-was-tried-before-review)):

- a port-forward arrived from `127.0.0.1`, whether the client dialled `127.0.0.1`, `localhost` or
  `[::1]` on a pod without a sidecar, and for `localhost` on a pod with an Istio sidecar;
- traffic from another pod arrived from that pod's address;
- with an Istio sidecar on the pod, inbound traffic from the pod network arrived from the sidecar's
  address `127.0.0.6`, which is in the loopback range but is neither of the two addresses above,
  so it is treated as pod-network traffic;
- a host-network pod on the server's own node arrived from a link-local address
  (`169.254.4.6`), so it also counts as pod-network traffic.

Other container runtimes and dataplanes were not tried. If a port-forward does not arrive from
`127.0.0.1` or `::1` on one of them, the fallback is that loopback names are refused entirely
while the block is set, and port-forward access to that console stops for as long as it is.

How each server takes the list:

- **Web console.** A new env on the Deployment carries the list. `requireLocalHost` applies the two
  rules above. `/healthz` keeps answering any host. The 403 text, which today says the console
  only answers on localhost, names the hosts it answers.
- **A2A console.** A new env carries the listed hosts, apart from `CONSOLE_ALLOWED_HOSTS`, which
  keeps the two loopback entries it has today, with their port. Two lists let `guard` tell a
  loopback entry from a listed one without guessing, and leave the operator's default untouched.
  The 421 message, which today tells the reader to port-forward, names the hosts the console
  answers.

Neither server reads `X-Forwarded-Host` or `Forwarded` to decide which name was used. The gateway
must pass the browser's authority through unchanged, which is a gateway's default.

### `https` only on a listed host

A browser omits port 80 as readily as port 443, so a port-less entry also matches a request the
browser made over plain `http` to the same name. Neither console can see whether the browser used
TLS. Three things hold a listed host to `https`:

- **The requirement on the gateway, stated in the docs:** it must not route a listed host on a
  plain-HTTP listener, other than to redirect to `https`.
- **`X-Forwarded-Proto`.** On a listed host each console refuses a request whose
  `X-Forwarded-Proto` is not `https`. The header is set by the gateway, and an admitted peer can
  lie in it, but only to be refused, never to be let in: the check narrows and cannot widen. A
  gateway that does not set the header gets a refusal that names it. When the header carries
  several values the last one is used, the one written by the nearest proxy. An Istio ingress
  gateway was observed to write the header itself from the listener the request came in on, and to
  replace a value the client sent, in both directions; a sidecar on the pod passed it through. One
  case is left for live validation: a TLS-terminating load balancer in front of the gateway, where
  the gateway writes `http` unless it is told to trust that hop.
- **`Strict-Transport-Security`** on every answer on a listed host, with a `max-age` of one day
  and without `includeSubDomains`, so a browser that has reached the console does not try plain
  `http` again that day, and the pin lapses by itself after the block is removed.

This matters most for the A2A console's `/config.json`, which carries a password, and for the web
console's `GET` routes, which carry session transcripts; the cross-origin rules below cover only
`POST` and the websocket.

### Cross-origin checks under a gateway name

**Web console.** `requireConsoleRequest` compares the host of `Origin` with `Host` and lets a
request with no `Origin` through. Behind a gateway that preserves the authority the comparison
holds without change. Two things tighten for a request on a listed host:

- `Origin` is required on a `POST`. A browser sends it on every `POST` a page makes; its absence on
  a gateway name means a non-browser client, and refusing costs nothing.
- The scheme of `Origin` must be `https`.

Loopback requests are checked exactly as today.

**A2A console.** The page opens its websocket to its own origin, and already picks `wss:` when the
page was loaded over `https`. The console server forwards the browser's `Origin` unchanged to the
bus. The operator therefore adds one origin per listed host to the bus's `allowed_origins`:
`https://<host>`. `http://` is never added for a listed host. The loopback origins stay.

`Origin` is asserted by the browser, so, as the bus configuration's own comment says, this "stops a
browser page and nothing else. The boundary is the grant lists below." That stays true: the
`console` user's grants do not change.

The console server's proxy to the bus today passes the browser's request headers through. Behind a
gateway that authenticates, those headers carry the person's gateway session: a cookie, a bearer
token, or a header the gateway's own login step adds. On a listed host the console server forwards
to the bus only the headers a websocket handshake needs and `Origin`, and drops the rest.

### Who can log in to the bus through `/bus`

`/bus` is a relay: the console server proxies any websocket upgrade to the bus and the login that
follows is the caller's own. The page logs in as `console`, or as the read-only `web` user. But a
client that is not a browser can send no `Origin`, which the bus permits, and log in as any static
bus user whose password it holds; the bus has no rule today about which users may connect over
its websocket listener. Under a port-forward that takes `pods/portforward`. Behind a gateway it
would take only being admitted by the gateway.

So with the A2A block set, the operator renders the bus's users so that only `console` and `web`
can log in over the websocket listener. Every other user the configuration names is held to the
bus's standard client connections through the server's per-user connection-type setting: the
static identities, `console-mcp` and the system user among them, and the auth callout's own user,
which is rendered apart from them. A non-browser client with the `web` password can still log in as
`web` through `/bus`; that user reads and cannot write.

An identity the auth callout admits is a second case, and needs a change in the callout: today it
issues a user with no connection-type limit, and nothing tells it whether the block is set. With
the block set the operator passes the callout a setting, and the callout issues every user for
standard connections only, so a ServiceAccount token presented through `/bus` is refused. The
callout's Deployment therefore rolls when the block is set or removed, at the same time as the
bus, and every bus client reconnects through it once.

The limit must be in force before the console opens. Otherwise there would be a window, as long as
the bus rollout takes or stalls, in which the gateway reaches `/bus` and the bus still admits any
login. So opening is a recorded step and not a consequence of the block being set:

- The operator records on the resource's status that the console is open to the gateway, with the
  hosts and peers it was opened for, only once three things hold: every bus server's pod runs the
  pod template that carries the new configuration; the callout is ready; the console's own pod is
  ready with the gateway hosts.
- "Ready" has to mean "enforces the setting". The bus server is an upstream image and is judged by
  its configuration. The callout and the console are the product's own binaries, and an image from
  before this change would ignore the new settings and still become ready. So with the block set
  their readiness probes ask a path that only a binary from this change answers; an older image
  never becomes ready, its Service has no endpoint, and the record is never set.
- The fence builder renders the gateway's rule from that record and not from the block. Opening
  happens only on the normal reconcile. A refused, degraded or frozen resource keeps what was
  last recorded: it never opens a console that was closed.
- Closing is allowed on every path. A block that is removed, invalid, or refused for missing
  enforcement clears the record wherever the operator next looks at the resource, the refusal path
  included.
- Once open, the console stays open through later bus rollouts; the limit is in both the old and
  the new configuration.
- Turning the block off runs the other way: the rule goes first, then the console's pod, then the
  bus and the callout.

The conformance rows hold the result: over the websocket listener, nothing but `console` and `web`
logs in. The operator's tests run a newer bus server than the image an install runs, so the limit
was tried on that server version: a user limited to other connection types was refused over the websocket
listener. The conformance rows are checked on it again in live validation. Whether to render the limit on every
install, block or no block, is an open question; it is a hardening of today's default and would
restart the bus once on upgrade.

### An open websocket outlives the gateway's session

The gateway authenticates the upgrade request once. After that the socket stays open, and the A2A
console server sets no read or write timeout on it, on purpose. A person whose gateway session
ends, or is revoked, keeps a working socket until the console or the bus restarts. On a listed
host the console server closes each `/bus` socket after a fixed lifetime, proposed as one hour.
The page reconnects, and the reconnect is a new request through the gateway. A port-forward socket
is not limited, as today.

A websocket handshake cannot carry a person through an interactive login. If the gateway session
has lapsed, the reconnect fails, and the page today retries without end and shows only that the
connection is down. A failed websocket tells the page nothing about why, so before doing anything
else the page off loopback asks its own server for `/config.json`. If the console answers, the bus
or the console is restarting and the page keeps retrying, as today. If something that is not the
console answers, a redirect or a login page, the gateway session has lapsed and the page reloads,
which sends the browser through the gateway's login. The web console's page does the same when a
request to its own server is answered by the gateway's login instead of the console.

### Changing the origin list restarts the bus

`allowed_origins` is in the static part of `nats.conf`. The operator stamps a hash of that
configuration on the bus's pod template, so any change to it rolls the bus servers; only the
gateway's per-profile deny is delivered by reload. The NATS server refuses to reload a change to
its websocket settings: on the bus server version an install runs, a reload with a changed origin list
logged that reload is not supported for websocket and the old list stayed in force until a
restart. Moving the origin list to the reload path is not available.

Consequences, stated plainly:

- Setting, changing or removing the A2A console's `hosts` restarts every bus server, one rollout, and setting or removing the block restarts the auth callout.
  Every bus client reconnects. What an in-flight turn sees is what it sees on any bus rollout, such
  as an upgrade that changes bus configuration; this change does not make that better or worse,
  but it adds an occasion for it.
- The docs say to make the change in a maintenance window, and the upgrade page carries it.
- The web console's block never touches the bus.

An alternative that avoids the restart, and why it is not proposed, is alternative L.

### The hop from the gateway to the console

Both consoles serve plain HTTP on 8080. Today the only clients are a port-forward and the kubelet's probes. With
the setting on, the gateway's pods connect to the console's Service over the pod network, and that
hop carries the web console's chat content and the A2A console's `/config.json` answer, which
contains the bus password.

The design does not add TLS to either console server. What protects the hop is whatever the
install's network gives it:

- In a mesh with sidecars on the console's pods, the mesh encrypts it. The install is
  responsible for the mesh admitting the gateway's identity to the console and no other; the
  NetworkPolicy is a second fence, not a substitute.
- Outside a mesh the hop is plain text inside the cluster network. The docs say so.

Putting only the consoles in a mesh has no supported path today. Neither console's pod template
takes labels or annotations from the install, so sidecar injection means labelling the whole
namespace, which also injects the bus, the agent and every fenced pod, and nothing has validated
the product that way. Whether the consoles should take pod labels and annotations for this, or
serve TLS themselves, is an open question; until one of them exists, an install that needs this hop
encrypted cannot use the setting.

Serving TLS from the console servers is left out of this design because it adds a certificate to
rotate to two servers and changes their probes.

With an Istio sidecar on a pod the NetworkPolicy still judged the calling pod: on Dataplane V2 the
gateway pod was admitted and a pod the policy did not name was refused, and with the policy removed
that pod got through. Other dataplanes were not tried.

### Gateway behaviour the consoles depend on

- **Request timeouts.** The web console's `POST /api/chat` holds its answer for a whole turn, and
  the server's own write timeout is sized to outlast one. A gateway whose request timeout is
  shorter cuts the turn. The streaming route sends keepalives; the non-streaming one does not. The
  docs give the timeout the gateway route needs.
- **Websocket.** The A2A page needs a websocket upgrade through the gateway on `/bus`.
- **No caching.** Both consoles already answer with `Cache-Control: no-store` where it matters,
  `/config.json` included.
- **No rewriting** of the authority or of `Origin`.

### Authentication is the gateway's, and the product says so

With the setting on, everyone the gateway lets through is the console. For the web console that
means driving the agent and changing repository and model settings; for the A2A console it means
holding the `console` bus credential. Neither console learns who the person is.

**What the install must guarantee** is wider than "the listed hosts require a login". A console
sees an admitted pod and a `Host` value; it cannot tell which of the gateway's routes a request
came through. On a gateway that several teams configure, anyone who can attach a route to it can
point that route at the console's Service and set the authority to a listed host. The requirement
is therefore: **no route on any admitted gateway reaches the console's Service without
authentication, and each such route admits only the people who should use the console.** A login
that every employee passes is authentication and not a restriction: today the gate is a grant on
one namespace, and the gateway's rule for these hosts should name a group as narrow. The docs
recommend a gateway deployment used for the consoles alone, or one whose
routes only the platform team can change, and say that a multi-tenant gateway does not meet the
requirement unless its own policy enforces it.

What the product does:

- **It is off by default, per console.**
- **The docs state the requirement first**, in the words above, and that the gateway must not be
  reachable from the internet. The product cannot check either.
- **It is refused where the install recorded that the cluster does not enforce NetworkPolicy.**
  That record is an annotation the Terraform module sets, or an install's own values; see
  [NetworkPolicy enforcement](#networkpolicy-enforcement).
- **The consoles log requests on listed hosts.** See [Logging](#logging).
- **An acknowledgement value**, below.

What the product does not do: verify a token from the gateway, read a user header for
authorisation, or render an `AuthorizationPolicy`. Each would bind the product to one gateway's
conventions and would still leave a console with no notion of a user to apply the result to.

### The acknowledgement

`gatewayAuthenticates: true` is required when the block is set; the render fails without it, with a
message that states what the installer is asserting: "every route on a gateway named here that
reaches this console authenticates its users and admits only those who should use it".

It checks nothing. Its purpose is that the one thing the product cannot verify is written down in
the install's own values, where a reviewer of that install's change reads it, instead of in the
product's documentation, where they may not. The cost is one more required key and the risk that it
is set by rote. The proposal keeps it; a reviewer who finds it theatre can strike it without
touching the rest of the design.

### NetworkPolicy enforcement

With the port opened to one peer, the NetworkPolicy is still what keeps every other pod out, so the
block is only as good as the cluster's enforcement of it.

- **Web console.** The installer and the Terraform module already refuse the web console together
  with an accepted absence of NetworkPolicy enforcement. That refusal covers the block without
  change. The chart itself cannot see whether the cluster enforces policy, so a plain `helm install`
  or a `HelmRelease` on a cluster that does not is not refused, for the web console today or for
  this block; the docs state the requirement.
- **A2A console.** The install's Terraform marks a release that accepted the absence with the
  annotation `kubeagents.x-k8s.io/network-policy-enforcement: absent-accepted`. The operator
  refuses the block, with a condition, on a `PlatformAgent` that carries it: the block opens
  nothing there, whatever else the operator does with the console on such an install. An install
  made another way carries the annotation only if its values set it, and is otherwise not refused.
- `spec.networkPolicy.enabled: false` does not affect either console's policy: the A2A fences, the
  console's among them, are applied whatever it says, and the web console's policy is the chart's.

### Logging

Neither console logs requests today, so a console reached through a gateway would leave its only
trace in the gateway's logs.

For a request on a listed host, each console writes one structured line: the method, the path
without its query string, the matched host, the status, and the connection's peer address. A
refusal on the `Host`, peer-address, scheme or cross-origin check is logged with the refused
value, bounded in length. The A2A console logs each `/config.json` hand-out on a listed host, since
that is the moment a credential leaves. Port-forward requests are not logged, as today.

The peer address is the gateway pod's outside a mesh. With a sidecar on the console's pod it is the
sidecar's address and says nothing about the caller; the docs say so.

No user is logged, because the console does not know one. Logging a user header the gateway sets is
an open question below: it would be useful for audit and is unverified input.

Neither console has a metrics endpoint or a rate limit, and this change adds neither. A console
open to more people is the gateway's to rate-limit; the docs say so. The web console keeps its
in-flight turn state in memory for one replica, which bounds how much use it can take.

### Credentials in the A2A page's URL

The A2A page accepts `?ws=…&user=web&pass=…` to connect as the read-only `web` user, and keeps a
connection it was given in session storage. Through a gateway that query string is in the
gateway's access log before the page ever runs, so nothing in the page can keep it out. Today the
page honours those parameters wherever it was loaded from. The proposal is that a page not loaded
from a loopback name ignores `ws`, `user`, `pass` and any stored connection, uses only what
`/config.json` serves, and says why, so that nobody builds a habit of it; the docs say never to put
a password in a URL sent through a gateway. The consequence is that the read-only
`web` view has no path through a gateway: everyone the gateway admits gets the `console` user,
which can send chat turns and confirmations. A port-forward keeps the parameters.

### The pages' own text

Both pages assume a port-forward when something fails. `a2a/web/src/NotConnected.tsx` prints the
port-forward command and `http://localhost:8080`; the web console's HTML page asks "Is the
port-forward still running?". Both do so wherever they were loaded from. The proposal is that a
page loaded from a name that is not loopback says instead that the console could not be reached
and that the install's administrator should check the gateway and the console's host list,
without the command.

### Replicas and availability

Both consoles stay at one replica.

- The web console keeps which sessions have a turn in flight in memory, so a second replica behind
  a gateway would lose that across requests. Sharing that state is a separate change.
- The A2A console uses `Recreate`. A rollout or a node drain drops the page's connection, and so
  does a bus rollout; the page reconnects, as it does today when a port-forward restarts.

A gateway makes these gaps visible to more people than a port-forward did. The docs say what to
expect; the design does not change the replica counts.

### What an install that does not set it sees

Nothing changes in what is rendered or in what the servers accept:

- the chart's render of the web console is byte-identical, and a test holds it;
- the operator's rendered Deployment, policy and bus configuration are identical, held by the
  existing goldens, so the bus does not restart on upgrade for this change's sake;
- the web console binary with the new env unset, and the A2A console with the operator's two
  hosts, accept and refuse exactly what they do today, held by their existing tests; the peer
  address is not consulted;
- no new log lines, since no host is listed;
- port-forward access and the CI probe that reaches the web console by port-forward are
  unaffected.

One thing does change for every install, because it is keyed on where the page was loaded from and
not on the block: the pages' behaviour off loopback. A page loaded from a name that is not loopback
ignores connection parameters in its URL, shows the gateway text when it cannot connect, and
reloads when its own server stops answering as the console. No install reaches a page that way
today except one running the report's workaround, and for that install these three are the
change.

### What does not change for an install that sets it

- The Service types, the replica counts, and both servers' plain HTTP listeners.
- The web console's server-side hold on the agent's API key, its console-session scoping, and the
  admission policy on its writes to the `PlatformAgent`.
- The `console` bus user, its grants, and the bus's policy on the websocket port.
- Port-forward access, for anyone who holds `pods/portforward`, subject to the fallback named
  under `hosts`.
- The A2A console's tier: it still runs at `read` whatever a tier binding says, because everyone on
  it shares one principal.

## Where the setting lives

- **Web console:** `webConsole.gateway` in `values.yaml`, with a closed schema. The chart validates
  and renders it; the operator is not involved. The installer and the Terraform module gain no
  flag for it; an install sets it through the extra Helm values they already accept.
- **A2A console:** a new optional field on the `PlatformAgent`, proposed as `spec.a2aConsole.gateway`,
  with CEL rules for the "both or neither" and acknowledgement rules, and the chart's
  `platformAgent.a2aConsole.gateway` passing it through. The field's name and place are an open
  question: the A2A console has no settings today, and `spec.security` or `spec.networkPolicy`
  are the other candidates.

The operator validates what CEL cannot, such as a namespace equal to its own. An invalid block sets
a condition and leaves the console closed: it never renders half of the setting.

A chart that renders the new `PlatformAgent` field against an older installed CRD would have the
field pruned silently, which here means "the install believes the console is open through the
gateway and it is not": a safe failure, but a confusing one. The chart guards the field with the
existing CRD field guard, so the upgrade fails with the instruction to apply the CRDs first.

## Upgrade and rollback

- **Upgrade with the setting unset:** no pod rolls for this change's sake beyond the image update
  any upgrade brings, and the bus configuration is unchanged.
- **Turning the web console's block on:** its Deployment is replaced (new env) and its policy gains
  a rule. The chart applies the two together, so a pod without the block could sit behind the open
  rule and answer a rewriting gateway under a loopback name, unlogged, for as long as a rollout
  takes or stalls. With the block set the chart therefore gives the Deployment the `Recreate`
  strategy, so the old pod is gone before the new one starts, and a readiness probe on a path that
  only a binary from this change answers. The console's image can be older than the chart in more
  than one way, through its own tag or through the agent's, and an older image would ignore the
  setting; with the probe it never becomes ready and the Service gives the gateway nothing. Two
  things remain and are accepted for the web console: the rule is in place for the moments the old
  pod takes to stop, and a pod that is not ready can still be reached by its address by a pod the
  rule admits. Switching an applied Deployment to `Recreate` must also clear the rolling-update
  settings the API server filled in, which the operator's own console already has to do.
- **Turning the A2A console's block on:** the bus servers and the auth callout roll once, then the
  console's Deployment rolls once (a new env), then its policy gains a rule. The operator keeps
  that order through the recorded step described under
  [Who can log in to the bus through `/bus`](#who-can-log-in-to-the-bus-through-bus). The A2A
  console and callout images can also be pinned apart; the readiness probes are what stop an older
  one from being opened.
- **Changing the hosts:** for the web console, its pod is replaced. For the A2A console the bus
  rolls with the new origins and the console's pod is replaced with the new hosts; the callout
  does not roll. The record keeps the console open on the old hosts until both are done and then
  takes the new ones, so a browser on a new host is refused until then and a browser on a removed
  host until its pod is replaced.
- **Turning a block off:** the same objects return to their closed form, the rule first; for the
  A2A console the bus and the callout roll again. With the rule gone the gateway cannot connect,
  and a browser on the gateway name sees the gateway's own error. The `console` password a page
  already received is not changed by turning the setting off; see the security review and the open
  questions.
- **Changing the peers** changes the policy, and also replaces the console's pod: a digest of the
  block is on the pod template. A dataplane may let a connection that a removed peer already holds
  go on carrying new requests after the rule is gone (on Dataplane V2 a held connection was
  observed to carry no further answer), and the A2A console server never closes an
  idle connection; replacing the pod closes them. The bus does not roll for a change of peers.
- **Rollback to a release without the setting:** the chart's older schema is closed for both
  `webConsole` and `platformAgent`, so it refuses either block, and whoever set the block in the
  install's values removes it first. The older operator ignores the
  unknown field once the older CRD is applied, and renders the closed console, with a bus rollout
  as the origins return to the default. An older operator with the newer CRD still installed
  ignores the field: the console is closed while the resource says otherwise. The upgrade page says
  to remove the block before rolling back.

## Failure modes

| What goes wrong                                                           | What the person sees                                                                          | What stops it being worse                                                                                                                      |
| ------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| A route on an admitted gateway reaches the console without authentication | Anyone who can reach that route uses the console                                              | Nothing in the product. The acknowledgement and the docs are the only guards; this is the risk the reviewers are asked to accept in question 1 |
| The gateway is reachable from the internet                                | As above, for the internet                                                                    | As above                                                                                                                                       |
| `podLabels` matches more pods than the gateway                            | Those pods can use the console, whatever `Host` they send                                     | Nothing after the NetworkPolicy. Choose labels only the gateway carries                                                                        |
| The gateway rewrites the authority to a loopback name                     | A refusal, logged                                                                             | The peer-address rule: a loopback name is refused from the pod network                                                                         |
| The gateway rewrites the authority to something else                      | A refusal, logged                                                                             | The host list                                                                                                                                  |
| The gateway serves a listed host over plain `http`                        | A refusal on `X-Forwarded-Proto`, if the gateway sets it truthfully                           | The header check; the docs' requirement on the gateway; HSTS after a first visit                                                               |
| A page on another origin posts to the web console through the gateway     | 403                                                                                           | `requireConsoleRequest`, plus the required `https` `Origin`                                                                                    |
| A page on another origin opens the bus websocket through the gateway      | The bus refuses the origin                                                                    | `allowed_origins`                                                                                                                              |
| A listed name is spoofed in a victim's DNS                                | The browser does not reach a server with a valid certificate for the name                     | The gateway's TLS certificate, which is why `https` is required                                                                                |
| The cluster does not enforce NetworkPolicy                                | Every pod reaches the console's port                                                          | The refusal, for an install that recorded the absence through the installer or Terraform; otherwise nothing, and the docs' requirement         |
| The namespace in a peer does not exist                                    | No ingress; and whoever can create a namespace of that name, with a labelled pod, is admitted | A condition on the `PlatformAgent` for the A2A console; for the web console nothing, and the docs' instruction to check the name               |
| The bus rollout stalls after the A2A block is set                         | The gateway cannot connect: the console is not yet recorded as open, so the rule is absent    | The recorded step; the operator's existing reporting of the bus rollout                                                                        |
| The console pod is in a mesh with strict mTLS and the gateway is not      | Connection reset                                                                              | The mesh; the docs name the symptom                                                                                                            |
| The gateway's request timeout is shorter than a turn                      | A chat turn is cut                                                                            | The docs' timeout for the route                                                                                                                |
| The gateway is one the setting cannot name                                | No connection                                                                                 | The docs' statement of scope                                                                                                                   |
| A sidecar on the console's pod delivers inbound traffic from `127.0.0.1`  | The listed host is refused and a rewrite to a loopback name is accepted                       | Nothing detects it; the docs' statement that such a mesh is unsupported. An Istio sidecar was observed to deliver from `127.0.0.6`             |
| A person's gateway session ends while their page is connected             | The socket keeps working until its lifetime ends                                              | The socket lifetime                                                                                                                            |
| Someone can create pods with the gateway's labels in its namespace        | They reach the console as the gateway does                                                    | Nothing in the product; the namespace's own access control                                                                                     |

## Security review

What a reviewer should weigh, stated without softening:

1. **The access gate moves from Kubernetes RBAC to the install's gateway.** Today "who can use the
   console" is "who holds `pods/portforward`", a grant the cluster audits. With the setting on it is
   "who any route on the admitted gateway lets through", which the product neither sees nor logs
   beyond a peer address.
2. **The web console's writes become reachable without cluster access.** Changing repositories and
   models, and submitting patches, are today behind a cluster grant. The admission policy still
   bounds what the console can write to the `PlatformAgent`. The console also has no notion of
   whose session is whose. Its list of recent sessions carries the titles, ids and sources of
   sessions of every origin, chat platforms included, and it opens the transcript of any console,
   event-triage or scheduled session. Everyone the gateway admits sees all of that.
3. **The A2A console hands out a shared credential.** Every admitted browser receives the same
   `console` password, and the product cannot tell two people apart or revoke one. Through the
   console the password is usable while the gateway admits its holder, and for up to the socket
   lifetime after. It is also a plain bus user, and the bus's client port, which the console server
   does not use, admits many pods: among others the auth callout, the agent's gateway pod, the A2A gateway, the verifier,
   the dispatcher, session pods, the bus's own Jobs, the operator's pod, the MCP server and the
   curator where they run, and every pod in the profile namespace. Someone who kept the password
   and has a foothold in one of those, or holds `pods/portforward` on the bus, can still use it.
   Turning the setting off does not change the password.
4. **An ingress peer whose pod labels come from the install's values exists for the first time.**
   It is bounded to one named namespace and exact labels on one port of one pod, and for the pods
   it admits it is the only control. Labels are set by whoever creates a pod, so anyone who can
   create or edit pods in the named namespace, or exec into a gateway pod, can reach the console
   as the gateway does: write access to the gateway's namespace becomes access to the console.
5. **`/bus` is a relay to the bus's login.** Without the limit proposed above, anyone the gateway
   admits could log in as any bus user whose password they hold.
6. **The rebinding defence is the same one.** A rebinding page sends its own name in `Host`, which
   is not listed, and carries no gateway session, so it is refused as today. What is new is that a
   listed name can itself be spoofed in a victim's DNS; against that, the defence is the gateway's
   TLS certificate for the name, which is why a listed host is held to `https`.
7. **Plain HTTP on the last hop**, unless the install's mesh covers it.
8. **A forwarded header is read**, `X-Forwarded-Proto`, only to refuse.
9. **The agent's own tools and credentials do not change**, with one consequence to weigh. On an
   install whose role set lets the agent create pods on its own cluster, the agent could be
   steered into creating a pod with the gateway's labels in the gateway's namespace. That pod
   reaches the web console's writes and the `console` credential, which can publish confirmations.
   Today no pod reaches either. On the default read-only role set the agent cannot create one.
10. **The report's workaround keeps working where the block is not set.** An install with a
    hand-made policy and a rewrite to a loopback name passes every check after this change as it
    does today, unlogged, because the peer address is consulted only with the block set. And a
    hand-made policy left in place beside the block still admits whatever it admitted. Open
    question 7 is whether to apply the peer-address rule on every install, which would end the
    first.

Conformance: `tests/conformance/` does not cover either console's ingress or host list today. This
change adds rows that hold the closed default (no ingress rule, loopback hosts only, loopback
origins only) and rows that hold the open form to exactly the peers and hosts set and to the
peer-address rule, with mutations for each, so that the next widening is a visible change to a
security invariant.

## Tests

**Web console, chart (`tests/test_chart_web_console.py`).**

- `test_network_policy_refuses_all_ingress` keeps its assertion for the default render.
- A new test renders the block and asserts the policy's ingress is exactly the listed peers, each
  with both selectors, on port 8080.
- `test_no_access_widening_knobs` today forbids the string `ALLOWED_HOSTS` in the template. It
  becomes: the env that carries hosts appears only inside the `webConsole.gateway` conditional, and
  with the block absent the Deployment has no such env.
- Schema refusals: hosts without peers and the reverse; a missing acknowledgement; a wildcard, an
  IP address, a scheme, a path or a trailing dot in a host; a loopback name; an empty `podLabels`;
  a fifth entry. The release's own namespace is refused by the template, which can see it.
- The default render is byte-identical to the base chart.
- The literal Service type, the replica count and the document kinds keep their tests.

**Web console, binary (`a2a/cmd/web-console/main_test.go`).**

- `TestNonLoopbackHostIsRefused` keeps its cases with the env unset.
- With a host listed: the listed host passes from a pod-network peer and fails from a loopback
  peer; a loopback name passes from `127.0.0.1` and `::1` and fails from a pod-network peer and
  from `127.0.0.6`, the mapped form of `127.0.0.1` counting as loopback; the listed host fails
  with any port; a suffix and a prefix of the listed host fail; case is ignored.
- The binary checks its list of gateway hosts at start and refuses to run with an entry that
  carries a port, is a loopback name, or is not a plain host name, so a Deployment edited outside
  the chart fails loudly. The A2A console's binary does the same with its list.
- On a listed host: a request without `X-Forwarded-Proto: https` is refused; a `POST` with no
  `Origin`, with an `http` `Origin`, or with an `https` `Origin` for another host is refused; every
  answer carries `Strict-Transport-Security`.
- `TestEveryRouteHasItsGuards` is unchanged and still walks every route.
- The request log line appears for a listed host and not for a port-forward.

**A2A console, operator.**

- `TestBuildA2AConsoleNetworkPolicy` keeps "want none" for the default and gains the open form.
- `TestTheWebsocketOriginsAreTheConsoleServers` keeps the exact default string and gains the open
  form, asserting no `http://` origin for a listed host.
- `TestBuildA2ANATSNetworkPolicy` keeps its assertion that the websocket port is admitted from the
  console's pods only.
- The bus's configuration hash changes when the block's `hosts` change, or when the block is set
  or removed, so the bus rolls; a change to `ingressFrom` alone does not roll it; and the hash is
  unchanged for an install that leaves the block unset.
- Goldens: unchanged for existing fixtures; one new fixture with the block set.
- CRD validation in envtest: the CEL rules, and the operator's refusals setting a condition and
  rendering the closed form, the accepted-absence case among them.

**A2A console, binary and page.** The peer-address rule, the scheme check, the header allow-list
before the bus, the socket lifetime, the new 421 wording and the hand-out log get tests beside the
existing host tests. The bus's login limit is tested against a real bus server, as the console's
grants are today: a static user other than `console` and `web` cannot log in over the websocket
listener. The page's refusal of `pass` off
loopback and its changed not-connected text get unit tests.

**Auth callout (`a2a/authcallout/`).** With the setting, every issued user is limited to standard
connections; without it, issued users are as today. Against a real bus server: a token presented
over the websocket listener is refused with the setting and admitted without it.

**Operator ordering.** The record is set only after the bus pods run the new template and the
callout and the console's pod are ready on the new probe; the fence builder renders the rule from
the record, on the normal path and on the refusal path; a refused or frozen resource never opens a
closed console and can always close an open one; turning off removes the rule first; a pod whose
binary does not answer the new probe is never opened. A change of hosts or of peers replaces the
console's pod. The condition for a peer whose namespace is absent.

**Web console, chart, for the roll.** With the block set the Deployment's strategy is `Recreate`
with no rolling-update settings left behind, a digest of the block is on the pod template, and the
readiness probe is the new path. The chart passes `platformAgent.a2aConsole.gateway` through to
the resource.

**Pages.** For each page off loopback: the changed not-connected text, the probe of its own server
and the reload. The web console's 403 text, and the A2A console's HSTS header and its request and
refusal log lines, beside the tests already listed for the web console's.

**Conformance and mutations.** As listed under Security review.

## What was tried before review

Nothing in this design is built. What it says about the network, the gateway and the bus server
was tried by hand first, on a throwaway GKE cluster with Dataplane V2, a stand-in server that
reports the peer address and headers it receives, Istio 1.30.9 installed with Helm, and the bus
server version an install runs (NATS 2.10.29) in a local container.

**Port-forward.** The server saw `127.0.0.1` for a port-forward whether the client dialled
`127.0.0.1`, `localhost` or `[::1]` on a pod without a sidecar, and for `localhost` on a pod with
an Istio sidecar.

**NetworkPolicy.** With a policy that admits nothing, all three pod-network callers were refused,
and so was a host-network pod on another node. A host-network pod on the server's own node got
through with no policy, under that policy and under the one below, and arrived from `169.254.4.6`
each time. With a policy that admits
one namespace and one label on port 8080, the labelled pod in that namespace got through; an
unlabelled pod there and a labelled pod in another namespace did not.

**Removing a peer.** A pod held one connection open while the policy was changed to admit nothing.
A new connection was refused, and a second request on the held connection had no answer when last
read, more than a minute after the change. Whether the dataplane closed the connection was not
recorded.

**An Istio ingress gateway in its own namespace, in front of a pod without a sidecar.**

- The server saw the gateway pod's address, and the caller's in `X-Forwarded-For`, after a value
  the caller sent.
- `Host` arrived as sent, port included, on the plain and the TLS listener. A listed name was
  routed with each port tried, the listener's own and another; another name, `localhost` and `127.0.0.1:8080` got the
  gateway's 404.
- `X-Forwarded-Proto` was `http` on the plain listener and `https` on the TLS listener, whatever
  the caller sent. `Origin` passed through.
- A pod the policy did not name could not reach the server directly.

**The same with an Istio sidecar on the server's pod.** The server saw `127.0.0.6` for traffic
through the gateway and for a direct caller. On the TLS listener `Host` and `X-Forwarded-Proto: https` arrived
unchanged; the port and plain-listener cases were not repeated. The
policy still refused the pod it did not name. With strict mTLS on the pod the gateway still got
through, and a pod outside the mesh, with the policy out of its way, had its connection reset.

**A websocket through the gateway.** With the bus server (NATS 2.10.29) behind the gateway's TLS
listener, no sidecar on its pod, its websocket listener without TLS and `https://` plus the listed name in its origin list, an upgrade
carrying that origin was accepted through the gateway, one carrying another origin was refused by
the bus server, and one with no `Origin` was accepted.

**The bus server, in a local container, with password users.** A user limited to other connection types was refused over the websocket
listener. A handshake with no `Origin`, or with a listed one, was accepted; the `https` form of a
name listed as `http`, another origin and `null` were refused. A reload with a changed origin list
was refused as unsupported and the old list stayed in force; a restart applied it. A reload that
changed only users succeeded.

Not tried: another container runtime or dataplane, an IPv6 peer, Istio ambient mode, a gateway on
the host network, a managed load balancer, a TLS-terminating load balancer in front of the gateway,
a gateway with an authentication step, a sidecar on the bus's pod, the bus's auth callout, and the
two consoles themselves behind a gateway, which need the build.

## Live validation

On a throwaway GKE cluster with Dataplane V2, and on a full install for the chat turn and the bus
rollout:

1. With nothing set: both consoles answer through port-forward as today; a pod in another
   namespace cannot connect to either port. The peer address a port-forward arrives from is
   recorded.
2. A real Istio ingress gateway Deployment in its own namespace, with a certificate for two
   internal names and an authentication step in front. With the blocks set and no authority
   rewrite: the web console loads over `https`, a chat turn completes, including one longer than
   the gateway's default timeout with the route's timeout raised, and a repository setting can be
   changed; the A2A console loads, receives its configuration, connects its websocket as `wss`, and
   shows bus traffic. Port-forward still works for both.
3. Each refusal, observed: a pod in the gateway's namespace without the labels cannot connect; a
   pod with the labels and a loopback `Host` is refused; a pod with the labels and a listed `Host`
   is admitted, which is the documented limit; the gateway with the report's authority rewrite is
   refused; plain `http` on a listed host is refused; a cross-origin `POST` and a cross-origin
   websocket are refused; an unauthenticated request stops at the gateway.
4. The mesh cases: the console's namespace with sidecar injection and strict mTLS, and without a
   mesh, recording which peer the NetworkPolicy sees, which peer address the console sees, and what
   the last hop looks like. Ambient mode, to record how it fails. A TLS-terminating load
   balancer in front of the gateway, to record what `X-Forwarded-Proto` the console receives.
5. The bus rollout when the A2A block is set and when it is removed: how long it takes, and what a
   chat turn in flight sees.
6. Turning each block off: the gateway can no longer connect. Changing the hosts: a browser on a
   new host is refused until the bus and the console's pod carry it. Removing a peer while it holds
   an open connection, to record what the dataplane does with it and that replacing the pod closes
   it. An image from before this change behind the block: it never becomes ready.
7. On the bus image an install runs: through the gateway's `/bus`, a non-browser client cannot log
   in with another bus user's password or with a ServiceAccount token. A socket is closed at its
   lifetime and the page reconnects; with the gateway session expired, the page reloads into the
   gateway's login.
8. `helm upgrade` from the previous release with nothing set, then with the block, then back; and
   the same through a `HelmRelease`.
9. An older installed CRD: the upgrade fails with the guard's message.
10. A second dataplane (Calico) for the selector peer, if a cluster is available; if not, the pull
    request says it was not run.

## Documentation to change

- `docs/site/src/content/docs/deploy/web-console.mdx`: the access section, which says never to
  expose the console through an unauthenticated front and that Kubernetes RBAC governs access; a
  new section for the gateway setting that opens with the requirement on the gateway.
- `docs/site/src/content/docs/reference/user-interfaces.md`: the rows and paragraphs that say the
  port-forward is the only way in and that the A2A console accepts no other host.
- `docs/site/src/content/docs/reference/credential-isolation.md`: "Reachable only through
  `kubectl port-forward`".
- `docs/site/src/content/docs/reference/security-and-iam.md`: the sentence that the browser's own
  leg is the port-forward tunnel.
- `docs/site/src/content/docs/operator/platformagent-crd.md` and the generated field reference: the
  new field, and the sentence that the enforcement annotation "is a record, not a control", which
  the operator reading it for this block makes untrue; `reference/security-and-iam.md` says the
  annotation "records that choice".
- `docs/site/src/content/docs/install/upgrade.md`: a row for the bus rollout and the rollback note.
- `charts/kube-agents/README.md` and `values.yaml`: the web console's port-forward-only text and
  the new block.
- `a2a/web/README.md`: the posture paragraph.
- `docs/designs/spec-nats-deployment.md`: the `allowed_origins` rationale and the sentence that a
  front for the console is not rendered.
- Comments that state the port-forward-only posture: the header of `web-console.yaml`; the package
  comment and the loopback-hosts comment in `a2a/cmd/web-console/main.go`; the package comment and
  the `guard` comment in `a2a/console/console.go`; the header of `a2a/cmd/console/main.go`; and
  `platformagent_a2a_console.go`.
- The installer's help text and `print_web_console_access`.

## What ships, in order

1. This document, reviewed, with a security approver's decision on the four questions.
2. The web console: schema, template, binary, page text, tests, conformance rows, docs, live
   validation.
3. The A2A console: CRD field, operator rendering and the recorded step, bus origins and the bus
   login limit, the auth callout's change, server and page changes, conformance rows, docs, live
   validation. Not started unless question 2 is answered "both".

Steps 2 and 3 are each a pull request with its own live validation. Neither changes what an agent
does, and each says so in one line under Live validation.

## Rejected alternatives

**A. Keep port-forward only; document the workaround.** No product change, and the closed posture
stays absolute. Rejected as the proposal because the workaround is worse than a supported setting:
the authority rewrite defeats the `Host` check for everyone behind that gateway, the hand-made
policy drifts, and the A2A console works only with a second rewrite, of `Origin`, that defeats
the bus's check as well. It remains the outcome if question 1 is answered "no", with the docs then
saying plainly that a gateway in front of the consoles is unsupported and why.

**B. Ingress peers only; leave the `Host` check on loopback and have the gateway rewrite.** Half
the work, and it keeps the consoles' code unchanged. Rejected: it makes the report's rewrite the
supported path, so the console can no longer tell which name the browser used, the web console's
cross-origin check compares gateway-written values, and so does the bus's once the gateway rewrites `Origin` for the A2A console.

**C. Ingress peers and an exact-host list** is the proposal, listed here to keep the letters in order.

**D. A login inside the consoles (OIDC).** The right end state for per-user identity. Rejected for
this change: neither console has a notion of a user to attach a session to; the web console calls
the agent with one shared key and the bus has one `console` user. It needs the bus account split
that `a2a/web/README.md` names, session storage, and a second replica story. It does not replace
the network setting either: a console with a login still needs its port opened to the gateway.

**E. Reuse the A2A door's caller authentication** (Google tokens or Entra tokens with an
allow-list) in front of the consoles. It is the one per-user precedent in the product. Rejected for
now for the same reason as D, and because the door authenticates API callers with bearer tokens,
not browsers with sessions.

**F. Render an authenticating proxy beside each console** (for example an OAuth proxy sidecar).
Rejected: it puts an identity provider's configuration, a client secret and a cookie key in the
chart, duplicates what the install's gateway already does, and still ends in a console that cannot
use the identity.

**G. A CIDR peer** as `spec.proxy.egress` uses. Not proposed; see
[Gateways the setting cannot name](#gateways-the-setting-cannot-name) and question 3.

**H. Wildcard or suffix hosts.** Rejected: see `hosts` above.

**I. A `LoadBalancer` or `NodePort` Service type.** Rejected without discussion: it bypasses the
gateway that is the whole premise, and the web console's tests exist to prevent it.

**J. Trust `X-Forwarded-Host`.** Rejected: any admitted pod can set it, and it would bring back
the rewrite's problem with a header instead of the authority.

**K. Open the peer with no host list**, as the Teams receiver's port is open to any source because
the front that reaches it has no label to name. Rejected: that receiver verifies a signed token on
every request; the consoles verify nothing.

**L. Check `Origin` in the console server and leave the bus's list alone**, by having the console
server refuse an unlisted origin itself and present a loopback origin to the bus. It would avoid
the bus restart. Rejected: today "The browser's Origin goes through unchanged, so the bus's
allowed_origins checks the page and not the proxy"; this would move the check out of the bus and
make the proxy's word what the bus trusts.

**M. Keep the loopback names for every connection.** Rejected: once
the port is open, a rewrite to `localhost:8080` or an admitted pod sending it passes every check,
so the report's workaround would keep working and nothing would log it.

## Open questions

1. **Questions 1 to 4 above**, for the security approver.
2. **The field's place for the A2A console:** `spec.a2aConsole.gateway`, or under `spec.security`
   or `spec.networkPolicy`.
3. **The hop from the gateway.** TLS on the console servers, or pod labels and annotations on the
   console pods so a mesh can take them alone, or neither for now.
4. **Logging a user header.** Should the consoles log, for audit only and marked unverified, a
   header the gateway sets with the authenticated user (the name of the header being part of the
   setting)? It would give an install one place to see who used a console. It must never be used
   for authorisation.
5. **Changing the `console` password when the setting is turned off**, so a page that kept it
   holds nothing; and whether the `console` user should be held to websocket connections, so the
   password is worth nothing off the console server.
6. **A security approver's sign-off as a rule.** No `OWNERS` filter routes a change to these fences
   to `security-approvers` today. Whether the conformance rows this change adds should carry that
   routing is a process question for the maintainers.
7. **The peer-address rule on every install.** With the block absent the peer address is not
   consulted, so a host-network pod on the console's node, which NetworkPolicy does not govern,
   can send a loopback `Host` today. Applying the rule always would close that, and would change
   the default; it depends on the port-forward peer address being confirmed on every supported
   runtime.
8. **The bus's websocket login limit on every install**, as described under
   [Who can log in to the bus through `/bus`](#who-can-log-in-to-the-bus-through-bus).
9. **A content security policy on the A2A page.** It sets none today. Under a name on a shared
   internal domain, a script injected into the page would hold the `console` credential.
10. **Other dataplanes and meshes.** Which the docs name as validated depends on what live
    validation can reach; ambient mode and a CIDR form for managed gateways are the known gaps.

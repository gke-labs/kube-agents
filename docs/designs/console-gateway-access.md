# Reaching the Consoles Through an Internal Gateway

**Status:** The web console part (step 2 of [What ships, in order](#what-ships-in-order)) is built; the A2A console part (step 3) is not. The sections below describe the consoles as they were before either step.

**Update (#8701):** the A2A console is removed, so only the web console is left for this proposal to
cover. What follows still describes both.

## Summary

In this document "ingress gateway" always means the install's own: the gateway its organisation
runs in front of internal web tools, with its login. It is not the A2A gateway, the agent's gateway
pod or the inference gateway, which are parts of kube-agents.

An install has two browser consoles: the web console, which the chart renders, and the A2A console,
which the operator renders. Both are reached with `kubectl port-forward` and nothing else. Each sits
behind a NetworkPolicy that admits no ingress and answers only a loopback `Host`, and neither has a
login.

A regulated install reported that it serves internal tools through an Istio Gateway and cannot hand
its operators `pods/portforward`. To put the consoles behind its ingress gateway it added a NetworkPolicy of
its own for the ingress gateway's pods and had the ingress gateway rewrite the authority to `localhost`, and for
the web console the `Origin` as well. Both are workarounds around locks the product placed on
purpose, and the rewrite removes the one check that tells the console which name the browser used.

This document proposes an opt-in setting, per console, with two required parts that only work together: the
pods that may reach the console's port, named by their namespace and a label the product fixes, and the exact host names
the console answers to those pods. With the setting absent, both consoles are exactly as closed as
today. With it set, the ingress gateway becomes the console's access control, and the install must make
that ingress gateway authenticate every request and admit only the people who should use the console,
because the consoles still have no login and the product cannot check an ingress gateway it does not render.

The setting has costs the reviewers should see before the detail. Turning it on or off for the A2A
console restarts the bus and the auth callout. It supports an ingress gateway that runs as pods on the pod network, and not one
that reaches pods from node or load-balancer addresses. It makes a shared credential reachable by
everyone the ingress gateway admits.

Three questions need a security approver's answer: whether a console may be reached through an
ingress gateway at all while it has no login of its own, whether that covers both consoles or the
web console only, and whether the required acknowledgement value is worth its cost.
[Questions and decisions](#questions-and-decisions) lists them with the smaller points this
document decides and one it leaves open.

The document also records what stays out: a login inside the consoles, per-user identity on the
bus, wildcard hosts, CIDR peers, and any object of the ingress gateway itself.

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

Two other browser surfaces are out of scope: the Hermes dashboard on the agent's gateway pod's loopback, and
the local Kube Agents Console in `admin_console/` (`docs/designs/admin-console.md`).

## What the report did, and why it is not good enough

1. A hand-made NetworkPolicy admitting the ingress gateway's pods to each console. NetworkPolicies are
   additive, so it works, but it lives outside the release, nothing ties it to the console's port,
   and an upgrade that renames a label silently closes or leaves open the wrong thing.
2. The ingress gateway rewrites the authority to `localhost:8080`, and for the web console rewrites
   `Origin` too. After the rewrite the console sees `localhost` for every request, whatever name
   the browser used. The `Host` check then proves nothing, and the web console's cross-origin check
   compares two values the ingress gateway wrote.
3. For the A2A console the authority rewrite alone is not enough: the page's websocket carries the
   browser's real `Origin` to the bus, and the bus refuses any origin not in `allowed_origins`. The
   ingress gateway must rewrite `Origin` on the websocket path as well, after which the bus's check too
   compares a value the ingress gateway wrote.

## The design

The design has six parts, in this order: what an install configures; who can connect to a
console; which requests a console accepts; the A2A console's connection to the bus; the
requirements for the ingress gateway; and what running it looks like. Each part opens with a
plain statement of what it covers, and most subsections open with an "In short" line that states
the outcome.

The path of a request, with each check drawn where it happens. The diagram shows parts 2 to 5,
which are the checks on the path:

```mermaid
flowchart LR
    B["Person's browser"]
    G["Ingress gateway<br/>(the install's own)<br/>signs the person in<br/>Part 5"]
    N{{"Network rule<br/>only the ingress<br/>gateway's pods connect<br/>Part 2"}}
    C["Console pod<br/>checks each request:<br/>address asked for, HTTPS,<br/>own page, login token (optional)<br/>Part 3"]
    S["Bus<br/>(A2A console only)<br/>which accounts, how long<br/>a connection stays open<br/>Part 4"]
    O["Any other pod"]
    PF["Port-forward<br/>(works as today)"]

    B -- HTTPS --> G
    G --> N
    N --> C
    C -- "websocket /bus" --> S
    O -. refused .-> N
    PF -- loopback --> C
```

Parts 1 and 6 are not in the diagram because they are not checks on the path. Part 1 is the
setting an install writes to turn this path on for a console. Part 6 is about running it: what the
consoles log, the text on the pages, how many pods run, and what stays the same.

Terms used below:

| Term                         | Meaning                                                                                                               |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Ingress gateway              | The install's own gateway in front of its internal web tools, with its login. Not a part of kube-agents               |
| Network rule (NetworkPolicy) | A Kubernetes rule saying which pods may connect to a pod. The cluster's networking enforces it, not the console       |
| Peer                         | The pod, or address, a connection arrives from                                                                        |
| `Host`                       | Part of every request: the address the browser asked for                                                              |
| `Origin`                     | Part of some requests: the address of the page that sent the request                                                  |
| Loopback                     | `127.0.0.1`, `::1` and the names for them: a connection from inside the same pod, which is how a port-forward arrives |
| Bus                          | The message bus the agents exchange tasks on. The A2A console's page reads it over a websocket                        |
| Sidecar                      | A mesh's proxy inside a pod, which receives the pod's traffic first                                                   |

### 1. What an install configures

One optional setting per console. It says which namespace the ingress gateway is in and which
addresses the console answers. The two consoles are set separately, so an install can open one and
not the other.

#### One setting per console

**In short:** Each console gets one optional block of settings, off by default. The same rules hold for both consoles.

Each console gets one optional block. It has the same shape for both, except `socketLifetime`, which only the A2A console's takes, and `signOutUrl`, which only the web console's takes; where it lives differs
because the renderers differ.

```yaml
# Web console: a chart value.
webConsole:
  gateway:
    hosts:
      - console.agents.internal.example
    ingressFrom:
      - namespace: istio-ingress
    gatewayAuthenticates: true

# A2A console: a PlatformAgent field, set through platformAgent.* in the chart.
spec:
  a2aConsole:
    gateway:
      hosts:
        - a2a.agents.internal.example
      ingressFrom:
        - namespace: istio-ingress
      gatewayAuthenticates: true
      socketLifetime: 15m
```

Why two blocks and not one:

- Each console expects to be at the top of an address (`https://name/`), so the two cannot share
  one address. Each gets a host name of its own.
- One shared block would force the two to be opened together. The reviewers may answer question 2
  differently for each console, and an install may want only one.

Rules that hold for both:

- `hosts` and `ingressFrom` are required together. Hosts without a peer changes nothing a browser
  can reach. A peer without hosts admits pods that the `Host` check then refuses, which reads as a
  broken setup; refusing the half-set block at render is clearer.
- An absent block renders today's objects byte for byte. A block that is present must be whole:
  at least one host, at least one peer, and the acknowledgement. Anything less, an empty block
  included, is refused.
- The setting never changes the Service type, adds a Service, or renders any ingress gateway object
  (`Gateway`, `VirtualService`, `HTTPRoute`, `AuthorizationPolicy`, `Ingress`). The install owns
  its ingress gateway.
- The block is refused where the install has accepted the absence of NetworkPolicy enforcement.
  See [NetworkPolicy enforcement](#networkpolicy-enforcement).

#### Where each console's setting lives

**In short:** The web console's setting is a chart value, because the chart creates that console. The A2A console's setting is a field on the `PlatformAgent`, because the operator creates that one.

- **Web console:** `webConsole.gateway` in `values.yaml`, with a closed schema. The chart validates
  and renders it; the operator is not involved. The installer and the Terraform module gain no
  flag for it; an install sets it through the extra Helm values they already accept. An optional
  `signOutUrl` in the block (a path or an `https://` URL, with no `$` because Kubernetes expands
  `$(NAME)` in a container's environment) puts a "Sign out" link in the page's header that opens
  the ingress gateway's sign-out address; the console still holds no session.
- **A2A console:** a new optional field on the `PlatformAgent`, `spec.a2aConsole.gateway`,
  with CEL rules for the "both or neither" and acknowledgement rules, and the chart's
  `platformAgent.a2aConsole.gateway` passing it through. The A2A console has no
  settings today; item 7 of [Questions and decisions](#questions-and-decisions) says why the field
  sits here and not under `spec.security` or `spec.networkPolicy`.

The operator validates what CEL cannot, such as a namespace equal to its own. An invalid block sets
a condition and leaves the console closed: it never renders half of the setting.

A chart that renders the new `PlatformAgent` field against an older installed CRD would have the
field pruned silently, which here means "the install believes the console is open through the
ingress gateway and it is not": a safe failure, but a confusing one. The chart guards the field with the
existing CRD field guard, so the upgrade fails with the instruction to apply the CRDs first.

### 2. Who can connect to a console

Today no pod can connect to a console. With the setting, the ingress gateway's pods can, and
still no other pod. This part is about that network rule and its limits.

#### Which pods may reach the console (`ingressFrom`)

**In short:** The console's policy admits only pods in the namespaces the install names that carry one label kube-agents fixes.

Each entry names one namespace. The install also puts one label on its ingress gateway's pods,
`kubeagents.x-k8s.io/console-ingress: "true"`, which is the product's and the same on every install. The rule
admits pods that are in a named namespace and carry that label:

```yaml
- from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: istio-ingress
      podSelector:
        matchLabels:
          kubeagents.x-k8s.io/console-ingress: "true"
  ports:
    - protocol: TCP
      port: 8080
```

- `namespace` is one namespace name, a DNS label. It is matched on `kubernetes.io/metadata.name`,
  the label the API server sets and a namespace owner cannot forge, as the chart's
  `platformAgent.monitoringScraperNamespace` and the operator's metrics peers already do. The name
  is all the peer checks about the namespace. If no namespace of that name exists, because of a
  typo or because the ingress gateway was removed, whoever can create one with that name, and a pod with
  the label in it, is admitted as the ingress gateway. For the A2A console the operator sets a condition
  while a named namespace is absent; the chart cannot see it for the web console, and the docs say
  to check the name.
- The pod label is fixed by the product and is not part of the setting. The install adds it to
  its ingress gateway's pod template, which an Istio ingress gateway's chart takes as its `labels` value. A
  label of the install's own choosing could match pods that are not the ingress gateway, as `app`
  or `istio` labels often do in a namespace that holds more than one workload; no unrelated pod
  carries this one. It also means the setting cannot point the rule at pods of the install's
  choosing.
- No `ipBlock`. See [Ingress gateways this version does not support](#ingress-gateways-this-version-does-not-support).
- At most four entries. The list needs a limit for two reasons: every entry lets one more
  namespace's ingress gateway pods connect to the console, and Kubernetes requires a maximum
  length on a list before it accepts validation rules that check each entry. Four comes from the
  largest case expected. One entry is the usual case, a single ingress gateway. Two covers moving
  that ingress gateway to another namespace, while the old and the new one must both work. Four
  covers an install with two ingress gateways in front of the console that moves both at once.
- The rule names the console's port only.
- The console's own namespace is refused as `namespace`: the pods beside the console are the
  agent's, and none of them is an ingress gateway.

**For a pod the rule lets in, this rule is the only control, unless `identityToken` is set.**

- The checks on `Host` and `Origin` described below work against browsers, which fill those in
  honestly, and against an ingress gateway that is misconfigured. A program in a pod can write any
  `Host` and any `Origin` it likes, so those checks do not stop a pod the rule has let in.
- So only the ingress gateway's pods may carry the label. Whoever can create a pod in the named
  namespace can put the label on it, and protecting that namespace is the install's.
- A host-network pod on the console's own node also gets through. Kubernetes network rules do not
  filter traffic from the node itself, as they do not filter the kubelet's probes. Such a pod can
  already reach the console under a loopback name today.

**Where the rule is written.** Each console already has a network rule that admits nobody. The
ingress gateway's pods are added to that same rule, not to a new one beside it, so "closed" and
"open to the ingress gateway" are defined in one place and cannot disagree.

- Web console: in the policy the chart already renders.
- A2A console: in the operator's `buildA2AConsoleNetworkPolicy`, which stays in the fence list.
  That list is applied before the console's pod in a normal pass, and on its own when the resource
  is refused, degraded or frozen, so the builder cannot decide from the block alone; when it
  renders the rule is set out under
  [Which bus accounts work through the console's `/bus`](#which-bus-accounts-work-through-the-consoles-bus).

**The bus's own network rule does not change.** It admits the websocket port from the console
server's pods only. Behind an ingress gateway the path is browser, ingress gateway, console
server, bus, so the console server is still the only websocket client of the bus. What changes is
who can use that path; see
[Which bus accounts work through the console's `/bus`](#which-bus-accounts-work-through-the-consoles-bus).

**How this compares with the network settings kube-agents already has.** kube-agents already has
settings that let an install open a network exception. Some are narrow and one is wide:

| Existing setting                                              | What the install writes in it                                                                                                                                                                                         | How wide it is     |
| ------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------ |
| `platformAgent.monitoringScraperNamespace`, a chart value     | A namespace name. Pods in that namespace may connect to the agent to read metrics                                                                                                                                     | Narrow             |
| `spec.proxy.egress` and `spec.networkPolicy.additionalEgress` | Address ranges (CIDRs) the agent may call out to, and nothing else. Their code comment gives the reason: to forbid "the selector-based peers that would let a CR reference pods/namespaces the operator does not vet" | Narrow, on purpose |
| The egress allow-list's extra rules                           | Whole NetworkPolicy rules, which can pick pods and namespaces by label                                                                                                                                                | Wide               |

This design adds one more exception, so that the ingress gateway's pods can connect to a console,
and keeps it as narrow as that use allows, following least privilege. The install writes one
thing, the name of the namespace its ingress gateway runs in. The product fixes the rest:

- which pods in that namespace: only pods that carry the product's label;
- which port: only the console's;
- which pod is opened: only the console's, which today accepts no connections from other pods.

The rule matches the namespace by its name, which cannot change after the namespace is created,
and not by a label someone could add to another namespace. Because the install can write nothing
but a namespace name, the setting cannot express "every pod", "every namespace" or a selector of
the install's own.

Two things are new compared with the existing settings: this is the first that admits pods by a
label, and the first for incoming traffic on the `PlatformAgent` resource. None of the existing
settings changes.

#### Ingress gateways this version does not support

**In short:** Three kinds of ingress gateway do not connect from their own pods' addresses, so the network rule cannot recognise them. This version does not support them; supporting them is follow-up work.

The network rule recognises the ingress gateway by its pods: it admits a connection only when the
connection comes from the address of one of the ingress gateway's pods. An ingress gateway that
runs as ordinary pods in the cluster, such as an Istio ingress gateway Deployment, connects that
way and is supported.

Three kinds of ingress gateway connect from some other address, so the rule does not recognise
them. This version does not support them:

| Kind of ingress gateway                                                                                                                                        | Where its connections come from                                                                                    |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| An ingress gateway on the host network                                                                                                                         | The node's address, not a pod's                                                                                    |
| A managed load balancer that reaches pods directly, such as a GKE Gateway backed by an internal Application Load Balancer with container-native load balancing | The load balancer's proxy-only subnet. There is no ingress gateway pod in the cluster                              |
| Istio ambient mode                                                                                                                                             | The mesh's own tunnel port on the console's pod and, with a waypoint, the waypoint in place of the ingress gateway |

Why this version leaves the first two out: supporting them means admitting a range of addresses
(an `ipBlock`) in place of named pods. Such a range is shared. A node range admits every
host-network pod on those nodes, and a proxy-only subnet admits every internal load balancer in
that region of the network. The list of addresses a console answers does not help against a peer
the rule has already admitted. So a range is a weaker protection than the one proposed here.
Supporting these ingress gateways, with stricter conditions of their own, is follow-up work, and
the docs state the limit.

A GKE Gateway with Identity-Aware Proxy (IAP) is the first candidate for that follow-up. GKE lists
IAP for every GatewayClass, the internal `gke-l7-rilb` included, and IAP hands the backend a signed
token (`x-goog-iap-jwt-assertion`, `ES256`, issuer `https://cloud.google.com/iap`) whose audience
names the backend service, which is what [`identityToken`](#checking-the-ingress-gateways-signed-login-token-identitytoken)
checks. With that check required, another load balancer in the same proxy-only subnet could still
connect to the console, but it could not present a token for this backend's audience, so the
shared range would no longer decide who is served. This version still leaves it out for two
reasons: the peer rule would need the address range this design declines to render, tied to a
required `identityToken`, and no such Gateway was tried.

The report's ingress gateway, an Istio ingress gateway Deployment, is covered.

What was tried is GKE Dataplane V2, with and without Istio sidecars. Other dataplanes and meshes
were not tried, and the docs name only what was tried as validated.

#### NetworkPolicy enforcement

**In short:** On a cluster that does not enforce NetworkPolicy the network rule protects nothing. Where the install has recorded that, the setting is refused; otherwise the docs state the requirement.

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

### 3. Which requests a console accepts

Being able to connect is not enough: the console also checks each request. It checks which
address the browser asked for, that the browser used HTTPS, that the request came from the
console's own page, and, where the install turns it on, that the ingress gateway signed the person
in.

#### Which addresses a console answers (`hosts`)

**In short:** The ingress gateway's address is accepted only on connections from the pod network, and `localhost` only on a port-forward. So with the block set, an ingress gateway that rewrites the address to `localhost` no longer gets a request in.

- Each entry is one exact host name: lowercase DNS labels, no scheme, no path, no wildcard, no IP
  address, no trailing dot, and no port. The first version supports an ingress gateway that serves the
  name on port 443 and nothing else: a browser then sends the bare name in `Host` and in `Origin`,
  and the checks below compare like with like. A name served on another port is left out until
  someone needs it. An Istio ingress gateway was observed to forward `Host` as the client sent it,
  port included, and to route a listed name with each port tried in the `Host`, so a `Host` with a
  port does reach the console, which refuses it.
- An entry is compared with the whole `Host` value, ignoring case, so a `Host` that carries any
  port does not match. Both consoles compare the same way.
- At most four entries, for the same reasons as the limit on `ingressFrom`: a console usually has
  one name, a second while its name is being changed, and four when it is reached under two names
  and both are being changed.
- A wildcard is refused because the rebinding defence rests on the console knowing every name it
  answers. An attacker who can create any name under a wildcard's suffix is back in.
- A loopback name in `hosts` is refused.

**Each kind of address is accepted only on its own kind of connection.** This is what keeps the
report's rewrite from working once the port is open:

- A loopback name (the ones each console accepts today) is accepted only on a connection whose peer
  address is `127.0.0.1` or `::1`. A port-forward was observed to arrive that way (see below), since it
  dials the loopback address inside the pod's network namespace; traffic from the pod network does not.
- A listed host is accepted only on a connection whose peer address is not one of those two.

The peer address is compared after an IPv4-mapped IPv6 address is unmapped, since both servers
listen on both families.

So an ingress gateway that rewrites the authority to `localhost:8080`, or an admitted pod that sends it, is
refused, and a port-forward cannot use the ingress gateway's name. With the block absent the peer address
is not consulted and the check is today's.

**With a mesh.** With an Istio sidecar the consoles are expected to work as described; the peer addresses they rely on were observed with a stand-in server. A mesh whose sidecar makes
ingress gateway traffic indistinguishable from a port-forward is not supported.

Why a mesh matters here: the console tells a port-forward from ingress gateway traffic by the
address a request arrives from. A mesh puts a proxy, the sidecar, inside the console's pod. The
sidecar receives the pod's traffic first and passes it on, so the console sees the sidecar as the
sender and no longer the ingress gateway.

| Setup                                                                  | The console sees the request arrive from                        | It reads that as        | Result        |
| ---------------------------------------------------------------------- | --------------------------------------------------------------- | ----------------------- | ------------- |
| A port-forward, with or without an Istio sidecar                       | `127.0.0.1`                                                     | a port-forward          | works         |
| The ingress gateway, no mesh                                           | the ingress gateway pod's address                               | ingress gateway traffic | works         |
| The ingress gateway, Istio sidecar on the console                      | `127.0.0.6`, the address Istio's sidecar passes traffic on from | ingress gateway traffic | works         |
| The ingress gateway, a sidecar that passes traffic on from `127.0.0.1` | `127.0.0.1`                                                     | a port-forward, wrongly | not supported |

In the last row the console would refuse the listed host, which it accepts only from the ingress
gateway, and accept a rewrite to a loopback name, which the rule exists to refuse. The docs say
such a mesh is not supported.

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
  rules above. `/healthz` keeps answering any host, and so does the readiness path the block adds:
  the kubelet asks both from the node, with the pod's address as
  `Host`. The 403 text, which today says the console
  only answers on localhost, names the hosts it answers.
- **A2A console.** A new env carries the listed hosts, apart from `CONSOLE_ALLOWED_HOSTS`, which
  keeps the two loopback entries it has today, with their port. Two lists let `guard` tell a
  loopback entry from a listed one without guessing, and leave the operator's default untouched.
  The 421 message, which today tells the reader to port-forward, names the hosts the console
  answers.

Neither server reads `X-Forwarded-Host` or `Forwarded` to decide which name was used. The ingress gateway
must pass the browser's authority through unchanged, which is an ingress gateway's default.

#### Refusing plain HTTP on the ingress gateway's address

**In short:** A request that reached the ingress gateway over plain HTTP is refused, so transcripts and the bus password are not sent unencrypted from the browser.

A browser omits port 80 as readily as port 443, so a port-less entry also matches a request the
browser made over plain `http` to the same name. Neither console can see whether the browser used
TLS. Three things hold a listed host to `https`:

- **The requirement on the ingress gateway, stated in the docs:** it must not route a listed host on a
  plain-HTTP listener, other than to redirect to `https`.
- **`X-Forwarded-Proto`.** On a listed host each console refuses a request whose
  `X-Forwarded-Proto` is not `https`. The header is set by the ingress gateway, and an admitted peer can
  write what it likes in it: one that writes `https` passes this check. So the check catches an
  ingress gateway that routes a listed host over plain `http` and says so truthfully; it is no
  protection against a peer the network rule has admitted. An
  ingress gateway that does not set the header gets a refusal that names it. When the header carries
  several values the last one is used, the one written by the nearest proxy. An Istio ingress
  gateway was observed to write the header itself from the listener the request came in on, and to
  replace a value the client sent, in both directions; a sidecar on the pod passed it through. One
  case is left for live validation: a TLS-terminating load balancer in front of the ingress gateway, where
  the ingress gateway writes `http` unless it is told to trust that hop.
- **`Strict-Transport-Security`** on every answer on a listed host, with a `max-age` of one day
  and without `includeSubDomains`, so a browser that has reached the console does not try plain
  `http` again that day, and the pin lapses by itself after the block is removed.

This matters most for the A2A console's `/config.json`, which carries a password, and for the web
console's `GET` routes, which carry session transcripts; the cross-origin rules below cover only
`POST` and the websocket.

#### Refusing requests from other websites

**In short:** A request that another website's page sends from the same browser is refused, so that site cannot act as the signed-in person.

**Web console.** `requireConsoleRequest` compares the host of `Origin` with `Host` and lets a
request with no `Origin` through. Behind an ingress gateway that preserves the authority the comparison
holds without change. Two things tighten for a request on a listed host:

- `Origin` is required on a `POST`. A browser sends it on every `POST` a page makes; its absence on
  an ingress gateway name means a non-browser client, and refusing costs nothing.
- The scheme of `Origin` must be `https`.

Loopback requests are checked exactly as today.

**A2A console.** The page opens its websocket to its own origin, and already picks `wss:` when the
page was loaded over `https`. The console server forwards the browser's `Origin` unchanged to the
bus. The operator therefore adds one origin per listed host to the bus's `allowed_origins`:
`https://<host>`. `http://` is never added for a listed host. The loopback origins stay.

`Origin` is asserted by the browser, so, as the bus configuration's own comment says, this "stops a
browser page and nothing else. The boundary is the grant lists below." That stays true: the
`console` user's grants do not change.

The console server's proxy to the bus today passes the browser's request headers through. Behind an
ingress gateway that authenticates, those headers carry the person's ingress gateway session: a cookie, a bearer
token, or a header the ingress gateway's own login step adds. On a listed host the console server forwards
to the bus only the headers a websocket handshake needs and `Origin`, and drops the rest.

#### Checking the ingress gateway's signed login token (`identityToken`)

**In short:** Optional. When it is set, the console checks the ingress gateway's signed login token on each request itself, and no longer relies on the ingress gateway's configuration alone.

An ingress gateway with a login commonly holds, for each signed-in person, a token its login system signed: who the person is, which application the token is for, and when it expires. The setting takes an optional `identityToken` part:

```yaml
gateway:
  identityToken:
    header: Authorization
    issuer: https://login.example.com
    audiences:
      - kube-agents-console
    jwksUri: https://login.example.com/.well-known/jwks.json
    requiredClaims:
      hd:
        - example.com
```

With it set, on a listed host:

- A request is served only when the named header carries a token that the issuer's keys signed, that names the issuer and one of the audiences, that is inside its validity time, and that carries every claim `requiredClaims` names. Any other request is refused, and the refusal names the setting.
- The signature must use `RS256` or `ES256`, and the algorithm must fit the type of the key that the token's key id selects. A token with the `none` algorithm, with a shared-secret algorithm (`HS256` and the like), or with an algorithm that does not fit the key is refused.
- The token's expiry (`exp`) is required. Its not-before time (`nbf`) is checked when the token carries one. Both are checked with 30 seconds of allowed clock difference.
- `requiredClaims` is optional. It names claims and, for each, the values the install accepts, for example the `hd` claim with the organisation's domain. "Which claims to name" below lists the ones fit for this. A token passes when each named claim is present and equals one of its listed values; a claim that holds a list, such as `groups`, passes when one of its entries does. Values are compared as exact text.
- The websocket's opening request is checked the same way, so the [socket lifetime](#closing-connections-so-the-login-is-checked-again-socketlifetime) below also re-checks the token.
- The console logs the token's subject with the request, which is the first time a console can say who a request was from.
- A port-forward is not affected: it carries no token and is not asked for one.

What it changes: without it the console trusts whatever the admitted ingress gateway sends. With it, a request that carries no valid token is refused, whatever route it came by. The consoles still have no accounts of their own, and every person with a valid token sees the same console.

**What a valid token proves, and when `requiredClaims` is needed.** Without `requiredClaims` the check proves one thing: the issuer signed this token for one of the audiences. Whether that stops a route with no login in front depends on who can get such a token:

- Where the issuer gives out a token for the audience only after its own login for this application, as an identity-aware proxy in front of the ingress gateway does, a client on a no-login route has no way to get one, and the check stops that route.
- Where the issuer is a general login system, a client can ask it for a token for the audience and send that token itself in the header. Google's login system was tried: it signed a token for a service account with an audience the caller chose, with issuer `https://accounts.google.com` and no `hd` or `email` claim (see [What was tried before review](#what-was-tried-before-review)). There the check without `requiredClaims` stops only callers who have no account at that issuer at all.

An install whose issuer is a general login system therefore sets `requiredClaims` to what marks its own people, and the docs say so beside the setting. With it set, a token the client obtained for itself passes only when it carries those claims, which the issuer and not the client fills in.

**Which claims to name.** A claim is fit for `requiredClaims` when the issuer fills it in, neither the person nor an administrator of another organisation can set it, and it does not change while the person stays. An address does not meet that, so `email` is not a claim to decide by:

- **Google's login system:** `hd`, the organisation's domain, which Google says must be checked to hold access to one domain's members; `sub` for one account. Google says not to identify a person by `email`, which is not unique to an account and can change.
- **IAP:** `hd` and `sub`, as above, but IAP writes `sub` with a prefix (`accounts.google.com:` and the account's id). Values are compared as exact text, so the bare id does not match.
- **Microsoft Entra ID:** `tid`, the tenant, together with `roles` or `groups`; or `tid` with `oid` for one person. `tid` alone also passes the tenant's service principals. Prefer `roles`: for a person in more than 200 groups Entra ID leaves the `groups` claim out of the token, and the check then refuses that person. Microsoft says never to decide access by `email`, `preferred_username` or `unique_name`, which are not unique and which an administrator or the person can set, nor by `upn`, which changes.
- **Another issuer:** the claim its own guidance names for access decisions, by the same three conditions.

What was observed with an Istio ingress gateway (see [What was tried before review](#what-was-tried-before-review)):

- Set to validate tokens, it refused an expired token, a token for another audience and text that is no token.
- It let through a request with no token at all, unless a second policy required one. That is the misconfiguration this check catches.
- It did not pass the token on to the backend by default; with its `forwardOriginalToken` option it did. An install that uses this check must turn that option on, and the docs say so.

**Where the keys come from.** To check a token the console needs the login system's public keys. There are two ways to give them to it, and the setting supports both. An install sets exactly one:

- **Fetching (`jwksUri`).** The console downloads the keys from the address in `jwksUri` and downloads them again when the login system changes them. This is the usual choice.
- **Written in (`jwks`).** The install copies the keys into the setting, as the key set document the login system publishes, and the console makes no outgoing call.

| Way        | Does it work on every install?                                                                                                                                                                                                                                            | Drawback                                                                                                              |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Fetching   | No. It fails where the console's pod cannot reach the login system: an install that forbids the pod's outgoing calls, or one that reaches the login system only through a corporate proxy or a private certificate authority, neither of which the consoles support today | None once it is set up. It is a new outgoing call from each console's pod                                             |
| Written in | Yes                                                                                                                                                                                                                                                                       | The install updates the setting by hand at every key change. A missed update locks everyone out until it is corrected |

The consoles' own network rules cover incoming traffic only, so they do not stop the fetch. What stops it is a rule the install adds, or a proxy or certificate authority in between.

**Bounds on the keys.** Each console holds the fetch and the key set to fixed limits:

- The fetch is over `https`, follows no redirect, is given 10 seconds, and reads at most 1 MiB. A key set written in is held to the same size.
- A fetched set is used for 24 hours and then fetched again. A set that cannot be fetched again stays in use.
- A token that names a key the console does not hold causes a new fetch, at most one a minute, so a stream of such tokens cannot make the console call the login system once per request.
- Keys come from the setting alone. A key or a key address in a token's own header (`jwk`, `jku`, `x5u`) is never read, and a key's own `x5u` and `x5c` are ignored.

Why both: each way alone leaves some installs worse off. With fetching alone, the check could not
be used at all on an install where the console's pod cannot reach the login system. With
written-in keys alone, every install would have to update the setting by hand at each key change,
including the installs where fetching would have worked with no upkeep. With both, an install
that can fetch does, and an install that cannot still has the check.

A console that has no usable keys, because a fetch has never succeeded or the written-in keys no
longer match, refuses requests on its listed hosts and says why in its log. It does not fall back
to serving without the check.

### 4. The A2A console's connection to the bus

The A2A console's page reads the bus directly from the browser, over a websocket that passes
through the console's server. Behind an ingress gateway that connection needs five things settled:
which bus accounts may use it, how long it may stay open, what happens to the bus when the address
changes, where the page gets its bus password from, and what the page that holds that password
may load and connect to.

#### Which bus accounts work through the console's `/bus`

**In short:** Only the two bus accounts meant for consoles can log in through `/bus`. A person the ingress gateway admits cannot log in to the bus as an agent or an internal component.

`/bus` is a relay: the console server proxies any websocket upgrade to the bus and the login that
follows is the caller's own. The page logs in as `console`, or as the read-only `web` user. But a
client that is not a browser can send no `Origin`, which the bus permits, and log in as any static
bus user whose password it holds; the bus has no rule today about which users may connect over
its websocket listener. Under a port-forward that takes `pods/portforward`. Behind an ingress gateway it
would take only being admitted by the ingress gateway.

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
the bus rollout takes or stalls, in which the ingress gateway reaches `/bus` and the bus still admits any
login. So opening is a recorded step and not a consequence of the block being set:

- The operator records on the resource's status that the console is open to the ingress gateway, with the
  hosts and peers it was opened for and the digest of the bus configuration it was opened against
  (the digest the operator already puts on the bus pod template), only once three things hold: every bus server's pod runs the
  pod template that carries the new configuration; the callout is ready; the console's own pod is
  ready with the ingress gateway hosts.
- "Ready" has to mean "enforces the setting". The bus server is an upstream image and is judged by
  its configuration. The callout and the console are the product's own binaries, and an image from
  before this change would ignore the new settings and still become ready. So with the block set
  their readiness probes ask a path that only a binary from this change answers; an older image
  never becomes ready, its Service has no endpoint, and the record is never set. Like `/healthz`,
  that path answers any host and is not held to the listed hosts: the kubelet's probe comes from
  the node with the pod's address as `Host`, and the network rule does not filter it.
- The fence builder renders the ingress gateway's rule from that record and not from the block. Opening
  happens only on the normal reconcile. A refused, degraded or frozen resource keeps what was
  last recorded: it never opens a console that was closed.
- Closing is allowed on every path. A block that is removed, invalid, or refused for missing
  enforcement clears the record wherever the operator next looks at the resource, the refusal path
  included.
- The record is checked again before every use. A record can outlive the state it was earned
  against: after a rollback to an operator from before this change with the newer CRD still
  installed, the older operator puts the bus and the callout back without the limit, and it may
  leave the record in place, because some of its status writes replace the whole status and drop a
  field it does not know while others patch and keep it. On the roll forward the record would
  open the console before the bus has the limit again. So before the fence builder renders the
  rule from the record, on every path, the operator checks that every running bus pod carries
  either the digest in the record or the digest of the configuration it renders now, that the
  callout's Deployment carries the setting, and that every callout pod runs that template. If one
  of these fails the operator clears the record, which removes the rule, and the console opens
  again only through the recorded step above.
- Once open, the console stays open through a later bus rollout. Both configurations carry the
  limit: the pods not yet replaced carry the digest in the record and the new pods carry the
  digest being rolled out, and when the rollout is complete the record takes the new digest. A
  second change of the bus configuration that starts before the first rollout is complete leaves
  pods on a digest that is neither, and the console is closed until the rollout completes.
- Turning the block off runs the other way: the rule goes first, then the console's pod, then the
  bus and the callout.

The conformance rows hold the result: over the websocket listener, nothing but `console` and `web`
logs in. The operator's tests run a newer bus server than the image an install runs, so the limit
was tried on the image an install ran then, NATS 2.11.17: a user limited to other connection types was refused over the websocket
listener. The conformance rows are checked again in live validation, on the version an install runs then. The limit is not rendered on an
install without the block: that would harden today's default, and would restart the bus once on
upgrade for every install.

#### Closing connections so the login is checked again (`socketLifetime`)

**In short:** Each websocket is closed after `socketLifetime`, 15 minutes by default. The page reconnects through the ingress gateway, which checks the person's login again, so a person whose login has ended stops reading the bus.

The ingress gateway authenticates the upgrade request once. After that the socket stays open, and the A2A
console server sets no read or write timeout on it, on purpose. A person whose ingress gateway session
ends, or is revoked, keeps a working socket until the console or the bus restarts. On a listed
host the console server closes each `/bus` socket after a set lifetime. The page reconnects, and
the reconnect is a new request through the ingress gateway, which checks the person's session
again. A port-forward socket is not limited, as today.

The lifetime is the A2A console block's `socketLifetime`. It is optional, defaults to 15 minutes,
and takes a value from 1 minute to 1 hour: the lifetime is the longest a person whose session has
ended keeps reading the bus, so an install that needs that shorter sets it lower, at the price of
more reconnects, and the setting cannot switch the limit off. The web console's block has no such
key: its page uses no websocket, each request is checked by the ingress gateway when it starts, and
its longest request, a streamed chat turn, ends within 15 minutes by the server's own ceiling.

A websocket handshake cannot carry a person through an interactive login. If the ingress gateway session
has lapsed, the reconnect fails, and the page today retries without end and shows only that the
connection is down. A failed websocket tells the page nothing about why, so before doing anything
else the page off loopback asks its own server for `/config.json`. If the console answers, the bus
or the console is restarting and the page keeps retrying, as today. If something that is not the
console answers, a redirect or a login page, the ingress gateway session has lapsed and the page reloads,
which sends the browser through the ingress gateway's login. The web console's page does the same when a
request to its own server is answered by the ingress gateway's login instead of the console.

#### Changing a console's address restarts the bus

**In short:** Setting, changing or removing the A2A console's address restarts the bus, because the bus reads its list of allowed page addresses only when it starts.

`allowed_origins` is in the static part of `nats.conf`. The operator stamps a hash of that
configuration on the bus's pod template, so any change to it rolls the bus servers; only the
A2A gateway's per-profile deny is delivered by reload. The NATS server refuses to reload a change to
its websocket settings: on NATS 2.11.17, a reload with a changed origin list
logged that reload is not supported for websocket and the old list stayed in force until a
restart. Moving the origin list to the reload path is not available.

Consequences, stated plainly:

- Setting, changing or removing the A2A console's `hosts` restarts every bus server, one rollout, and setting or removing the block restarts the auth callout.
  Every bus client reconnects. What an in-flight turn sees is what it sees on any bus rollout, such
  as an upgrade that changes bus configuration; this change does not make that better or worse,
  but it adds an occasion for it.
- The docs say to make the change in a maintenance window, and the upgrade page carries it.
- During an upgrade the operator steps the bus to the version it pins, 2.14.11, one version at a
  time (2.11.17, then 2.12.15, then 2.14.11), each step a rolling restart taken once every server
  is current on the last. A change to the A2A console's `hosts` in the middle of that is not held
  back: the operator rolls the bus with the new configuration at the version it is on, takes no
  version step on that reconcile, and takes the next step once the bus has passed the step's check
  again. So a change to `hosts` never starts a version step; it adds a rollout to the upgrade
  and delays the next step. A change made while a step is still rolling reaches the servers not
  yet restarted together with that step. A `busReplicas` change waits for the steps to finish,
  and a bus reshape request is refused until they have, as today.
- The web console's block never touches the bus.

An alternative that avoids the restart, and why it is not proposed, is alternative L.

#### Credentials in the A2A page's URL

**In short:** A page loaded through the ingress gateway ignores a bus password given in its URL, so nobody gets used to putting one where the ingress gateway's access log records it.

The A2A page accepts `?ws=…&user=web&pass=…` to connect as the read-only `web` user, and keeps a
connection it was given in session storage. Through an ingress gateway that query string is in the
ingress gateway's access log before the page ever runs, so nothing in the page can keep it out. Today the
page honours those parameters wherever it was loaded from. The proposal is that a page not loaded
from a loopback name ignores `ws`, `user`, `pass` and any stored connection, uses only what
`/config.json` serves, and says why, so that nobody builds a habit of it; the docs say never to put
a password in a URL sent through an ingress gateway. The consequence is that the read-only
`web` view has no path through an ingress gateway: everyone the ingress gateway admits gets the `console` user,
which can send chat turns and confirmations. A port-forward keeps the parameters.

#### A content security policy on the A2A console's responses

**In short:** The A2A console sends a content security policy that holds its page to scripts, styles and connections of its own origin, because that page holds the bus password.

The A2A console's server sends this header on every response, with the setting on or off:

```text
Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
```

The page holds the `console` password in memory. Text from the bus reaches the page, and so far
only React's escaping keeps that text from running as script. With the policy, a script that is
not one of the page's own files does not run, and the page cannot fetch from another origin or
open a websocket to one. The policy does not stop a page navigation, so a script that does run,
such as one of the page's own files gone wrong, could still send the password out that way. Nor
does it protect the password from a person the ingress gateway admits: that person's browser is
given it by design.

The page as built today works under this policy when it connects the way the console server
sets it up: its script and stylesheet are files of its own origin, and `/config.json` and `/bus`
are connections to its own origin. One path needs a page change. On a port-forward the page
accepts a `ws` parameter, and the page's hint for the read-only view always names
`ws://localhost:8080/bus`. Loaded from `127.0.0.1:8080`, that target is another origin, and the
policy blocks it. The change therefore has the page build that hint from the address it was
loaded from, and a page served by the console server accepts a `ws` target only on its own
origin. See [What was tried before review](#what-was-tried-before-review). The web console is not part of
this: its key stays on the server, and it already sends `frame-ancestors 'none'`.

### 5. Requirements for the ingress gateway

The consoles have no login of their own. With the setting on, the install's ingress gateway
decides who gets in. That ingress gateway is the install's own: kube-agents does not configure it
and cannot see how it is configured. This part lists what the consoles require of it.

#### Who signs people in

**In short:** The consoles have no login. The ingress gateway must sign every person in and admit only those who should use the console, and the setting, the docs and the pages all say so.

With the setting on, everyone the ingress gateway lets through is the console. For the web console that
means driving the agent and changing repository and model settings; for the A2A console it means
holding the `console` bus credential. Without `identityToken`, neither console learns who the person is.

**What the install must guarantee** is wider than "the listed hosts require a login". A console
sees an admitted pod and a `Host` value; it cannot tell which of the ingress gateway's routes a request
came through. On an ingress gateway that several teams configure, anyone who can attach a route to it can
point that route at the console's Service and set the authority to a listed host. The requirement
is therefore: **no route on any admitted ingress gateway reaches the console's Service without
authentication, and each such route admits only the people who should use the console.** A login
that every employee passes is authentication and not a restriction: today the gate is a grant on
one namespace, and the ingress gateway's rule for these hosts should name a group as narrow. The docs
recommend an ingress gateway deployment used for the consoles alone, or one whose
routes only the platform team can change, and say that a multi-tenant ingress gateway does not meet the
requirement unless its own policy enforces it.

kube-agents cannot see how the install's ingress gateway is configured, so it cannot check that
requirement. What it does instead makes a mistake at the ingress gateway less likely, or easier to
notice. There are five things:

| What kube-agents does                                                               | What that means                                                                                                                                                                      | How it helps                                                                                                                                                         |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The setting is off by default, per console                                          | Nothing changes until the install turns the setting on, and it is turned on for each console separately                                                                              | No console ends up behind an ingress gateway by accident                                                                                                             |
| The docs state the requirement first                                                | The documentation page for the setting opens with the requirement in the words above, and adds that the ingress gateway must not be reachable from the internet                      | kube-agents can check neither of these, so it tells the reader before anything else                                                                                  |
| The setting is refused on a cluster that is recorded as not enforcing NetworkPolicy | The fact is recorded in one of two places: an annotation the Terraform module writes, or the install's own chart values. See [NetworkPolicy enforcement](#networkpolicy-enforcement) | The design depends on the network rule that lets only the ingress gateway's pods connect. On a cluster that ignores such rules, any pod could connect to the console |
| The consoles log requests on listed hosts                                           | Every request that arrives through the ingress gateway's address is logged. See [Logging](#logging)                                                                                  | If the wrong people get in, there is a record to find it in                                                                                                          |
| The install must write an acknowledgement in the setting                            | This is the `gatewayAuthenticates: true` line described in the next subsection. Without it the setting is refused                                                                    | The install states, in writing, that its ingress gateway signs people in                                                                                             |

What the product does not do: read a user header for authorisation, or render an
`AuthorizationPolicy`. Each would bind the product to one ingress gateway's conventions and would
still leave a console with no notion of a user to apply the result to. The one thing a console
can verify is a signed login token, where the install sets `identityToken`; see
[Checking the ingress gateway's signed login token (`identityToken`)](#checking-the-ingress-gateways-signed-login-token-identitytoken).

#### Stating that the ingress gateway has a login (`gatewayAuthenticates`)

**In short:** The setting is refused unless the install writes `gatewayAuthenticates: true`. That line is the install's own statement that its ingress gateway has a login; kube-agents cannot check it.

`gatewayAuthenticates: true` is required when the block is set; the render fails without it, with a
message that states what the installer is asserting: "every route on an ingress gateway named here that
reaches this console authenticates its users and admits only those who should use it".

It checks nothing. Its purpose is that the one thing the product cannot verify is written down in
the install's own values, where a reviewer of that install's change reads it, instead of in the
product's documentation, where they may not. The cost is one more required key and the risk that it
is set by rote. The proposal keeps it; a reviewer who finds it theatre can strike it without
touching the rest of the design.

#### What the consoles need from the ingress gateway's route

**In short:** The route needs a long enough request timeout, websocket support, no caching and no rewriting.

- **Request timeouts.** The web console's `POST /api/chat` holds its answer for a whole turn, and
  the server's own write timeout is sized to outlast one. An ingress gateway whose request timeout is
  shorter cuts the turn. The streaming route sends keepalives; the non-streaming one does not. The
  docs give the timeout the ingress gateway route needs.
- **Websocket.** The A2A page needs a websocket upgrade through the ingress gateway on `/bus`.
- **No caching.** Both consoles already answer with `Cache-Control: no-store` where it matters,
  `/config.json` included.
- **No rewriting** of the authority or of `Origin`.
- **The login token passed on**, where the install sets `identityToken`. An Istio ingress gateway
  removes the token after checking it unless its `forwardOriginalToken` option is on.

#### Encryption between the ingress gateway and the console

**In short:** Traffic from the ingress gateway to the console is plain HTTP inside the cluster unless the install's mesh encrypts it.

Both consoles serve plain HTTP on 8080. Today the only clients are a port-forward and the kubelet's probes. With
the setting on, the ingress gateway's pods connect to the console's Service over the pod network, and that
hop carries the web console's chat content and the A2A console's `/config.json` answer, which
contains the bus password.

The design does not add TLS to either console server. What protects the hop is whatever the
install's network gives it:

- In a mesh with sidecars on the console's pods, the mesh encrypts it. The install is
  responsible for the mesh admitting the ingress gateway's identity to the console and no other; the
  NetworkPolicy is a second fence, not a substitute.
- Outside a mesh the hop is plain text inside the cluster network. The docs say so.

Putting only the consoles in a mesh has no supported path today. Neither console's pod template
takes labels or annotations from the install, so sidecar injection means labelling the whole
namespace, which also injects the bus, the agent and every fenced pod, and nothing has validated
the product that way. Letting the consoles take pod labels and annotations for this is the
follow-up; until it exists, an install that needs this hop encrypted cannot use the setting.

Serving TLS from the console servers is left out of this design because it adds a certificate to
rotate to two servers and changes their probes.

With an Istio sidecar on a pod the NetworkPolicy still judged the calling pod: on Dataplane V2 the
ingress gateway pod was admitted and a pod the policy did not name was refused, and with the policy removed
that pod got through. Other dataplanes were not tried.

### 6. Running it

What the consoles log, what their pages say, how many pods run, and what an install that
leaves the setting off notices: almost nothing.

#### Logging

**In short:** Each console writes one log line for each request that came through the ingress gateway, and one for each refusal. Port-forward requests stay unlogged, as today.

Neither console logs requests today, so a console reached through an ingress gateway would leave its only
trace in the ingress gateway's logs.

For a request on a listed host, each console writes one structured line: the method, the path
without its query string, the matched host, the status, the connection's peer address, and, where `identityToken` is set, the token's subject. A
refusal on the `Host`, peer-address, scheme or cross-origin check is logged with the refused
value, bounded in length. The A2A console logs each `/config.json` hand-out on a listed host, since
that is the moment a credential leaves. Port-forward requests are not logged, as today.

The peer address is the ingress gateway pod's outside a mesh. With a sidecar on the console's pod it is the
sidecar's address and says nothing about the caller; the docs say so.

Without `identityToken` no user is logged, because the console does not know one; with it, the
line carries the token's subject. A user header the ingress gateway sets is not logged: it
would be useful for audit, and it is unverified input that a client can forge.

Neither console has a metrics endpoint or a rate limit, and this change adds neither. A console
open to more people is the ingress gateway's to rate-limit; the docs say so. The web console keeps its
in-flight turn state in memory for one replica, which bounds how much use it can take.

#### The pages' own text

**In short:** A page loaded through the ingress gateway stops telling the reader to check a port-forward. It says to ask the administrator to check the ingress gateway.

Both pages assume a port-forward when something fails. `a2a/web/src/NotConnected.tsx` prints the
port-forward command and `http://localhost:8080`; the web console's HTML page asks "Is the
port-forward still running?". Both do so wherever they were loaded from. The proposal is that a
page loaded from a name that is not loopback says instead that the console could not be reached
and that the install's administrator should check the ingress gateway and the console's host list,
without the command.

#### Replicas and availability

**In short:** Both consoles stay at one pod, so a rollout or a node drain disconnects the people using them until the pod is back.

Both consoles stay at one replica.

- The web console keeps which sessions have a turn in flight in memory, so a second replica behind
  an ingress gateway would lose that across requests. Sharing that state is a separate change.
- The A2A console uses `Recreate`. A rollout or a node drain drops the page's connection, and so
  does a bus rollout; the page reconnects, as it does today when a port-forward restarts.

An ingress gateway makes these gaps visible to more people than a port-forward did. The docs say what to
expect; the design does not change the replica counts.

#### Installs that leave the setting off

**In short:** For an install that leaves the setting off, two things change: the A2A console sends a content security policy, and a page loaded from an address that is not `localhost` behaves differently.

Nothing changes in what is rendered or in which requests the servers accept:

- the chart's render of the web console is byte-identical, and a test holds it;
- the operator's rendered Deployment, policy and bus configuration are identical, held by the
  existing goldens, so the bus does not restart on upgrade for this change's sake;
- the web console binary with the new env unset, and the A2A console with the operator's two
  hosts, accept and refuse exactly what they do today, held by their existing tests; the peer
  address is not consulted;
- no new log lines, since no host is listed;
- port-forward access and the CI probe that reaches the web console by port-forward are
  unaffected.

Two things do change for every install. The first is the A2A console's
[content security policy](#a-content-security-policy-on-the-a2a-consoles-responses): its server
sends the header on every response, and its page builds the read-only hint from its own address.
The second is keyed on where the page was loaded from and
not on the block: the pages' behaviour off loopback. A page loaded from a name that is not loopback
ignores connection parameters in its URL, shows the ingress gateway text when it cannot connect, and
reloads when its own server stops answering as the console. No install reaches a page that way
today except one running the report's workaround, and for that install these three are the
second change.

#### What stays the same with the setting on

- The Service types, the replica counts, and both servers' plain HTTP listeners.
- The web console's server-side hold on the agent's API key, its console-session scoping, and the
  admission policy on its writes to the `PlatformAgent`.
- The `console` bus user, its grants, and the bus's policy on the websocket port.
- Port-forward access, for anyone who holds `pods/portforward`, subject to the fallback named
  under `hosts`.
- The A2A console's tier: it still runs at `read` whatever a tier binding says, because everyone on
  it shares one principal.

## Questions and decisions

The items are in order, most important first. The first three are open and need a security approver's answer. The document assumes
"yes" to each, and says where a "no" stops the work. Item 5 is open too, and smaller: it concerns the A2A console only and is to be settled before that console's change is built. Every other
item is decided here, with what was considered and why it was not chosen.

| #   | Point                                                                                         | What the design does                                                                                                                                                                                                                                                                                                                                                                                     | What was considered, and why not                                                                                                                                                                                                                                                                                                                                                                                           |
| --- | --------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | May a console be reached through an ingress gateway at all, while it has no login of its own? | Yes, as an explicit opt-in, on the condition that the install's ingress gateway authenticates every request. The product then states plainly that the ingress gateway is the access control.                                                                                                                                                                                                             | A "no" ends the work with documentation only (alternative A).                                                                                                                                                                                                                                                                                                                                                              |
| 2   | Both consoles, or the web console only?                                                       | Both, in two changes, web console first.                                                                                                                                                                                                                                                                                                                                                                 | They hold different things. The web console keeps its key on the server. The A2A console hands the page a shared bus password, and turning its setting on or off restarts the bus. A reviewer may accept the first change and hold the second until the bus has per-user accounts.                                                                                                                                         |
| 3   | Is a required acknowledgement value worth its cost?                                           | The setting is refused without `gatewayAuthenticates: true`. See [Stating that the ingress gateway has a login (`gatewayAuthenticates`)](#stating-that-the-ingress-gateway-has-a-login-gatewayauthenticates).                                                                                                                                                                                            | Leaving it out: nothing in the install's own values would then record the one thing the product cannot check.                                                                                                                                                                                                                                                                                                              |
| 4   | Encrypting the traffic between the ingress gateway and the console                            | The traffic is plain HTTP inside the cluster. A mesh could encrypt it only by injecting the whole namespace, which nothing has validated. It carries chat content and the bus password, so this is a stated limit: an install that needs it encrypted cannot use the setting yet. See [Encryption between the ingress gateway and the console](#encryption-between-the-ingress-gateway-and-the-console). | TLS served by the console servers: a certificate to issue and rotate for two servers, and their probes change. Pod labels and annotations on the console pods, so that a mesh encrypts those pods alone: the console's pod templates take neither today. The second is the follow-up.                                                                                                                                      |
| 5   | The `console` bus password after the setting is turned off                                    | Nothing changes the password, so a page that kept it still holds a working one.                                                                                                                                                                                                                                                                                                                          | Changing the password when the setting is turned off, so a page that kept it holds nothing. Holding the `console` user to websocket connections, so the password works only through the console server. Neither is decided.                                                                                                                                                                                                |
| 6   | A content security policy on the A2A console's page                                           | The A2A console sends a policy that holds its page to scripts, styles and connections of its own origin. See [A content security policy on the A2A console's responses](#a-content-security-policy-on-the-a2a-consoles-responses).                                                                                                                                                                       | Leaving it out: the page holds the bus password, and the page works under the policy with one small change to its read-only link.                                                                                                                                                                                                                                                                                          |
| 7   | Where the A2A console's setting goes on the `PlatformAgent`                                   | `spec.a2aConsole.gateway`, beside the console it configures, as the web console's setting sits under the web console's chart values.                                                                                                                                                                                                                                                                     | `spec.security` or `spec.networkPolicy`: the block holds network fields (`ingressFrom`) and fields that are not (`hosts`, `identityToken`, `socketLifetime`), so either place would split one feature in two.                                                                                                                                                                                                              |
| 8   | Logging who used a console, from a header the ingress gateway sets                            | With `identityToken` set the console logs the token's verified subject. Without it no user is logged, and the ingress gateway's own access log is the record.                                                                                                                                                                                                                                            | Logging the header, marked unverified: the console cannot check it. A client can send the header itself, and an ingress gateway that does not strip it passes it on, so the log would show a name that looks like audit evidence and can be forged.                                                                                                                                                                        |
| 9   | The peer-address rule on every install                                                        | With the setting off the peer address is not consulted, and nothing changes for that install.                                                                                                                                                                                                                                                                                                            | Applying it always would close a gap that exists today: a host-network pod on the console's node, which NetworkPolicy does not govern, can send a loopback `Host`. It would change the default for every install, and it depends on the port-forward peer address being confirmed on every supported runtime. Creating such a pod already takes the right to run host-network pods on that node. It is separate hardening. |
| 10  | The bus's websocket login limit on every install                                              | The limit is rendered when the block is set. See [Which bus accounts work through the console's `/bus`](#which-bus-accounts-work-through-the-consoles-bus).                                                                                                                                                                                                                                              | Rendering it always would harden today's default, and would restart the bus once on upgrade for every install, for a feature that install has not turned on.                                                                                                                                                                                                                                                               |

## Upgrade and rollback

- **Upgrade with the setting unset:** no pod rolls for this change's sake beyond the image update
  any upgrade brings, and the bus configuration is unchanged. The A2A console's new image sends
  the content security policy.
- **Turning the web console's block on:** its Deployment is replaced (new env) and its policy gains
  a rule. The chart applies the two together, so a pod without the block could sit behind the open
  rule and answer a rewriting ingress gateway under a loopback name, unlogged, for as long as a rollout
  takes or stalls. With the block set the chart therefore gives the Deployment the `Recreate`
  strategy, so the old pod is gone before the new one starts, and a readiness probe on a path that
  only a binary from this change answers. The console's image can be older than the chart in more
  than one way, through its own tag or through the agent's, and an older image would ignore the
  setting; with the probe it never becomes ready and the Service gives the ingress gateway nothing. Two
  things remain and are accepted for the web console: the rule is in place for the moments the old
  pod takes to stop, and a pod that is not ready can still be reached by its address by a pod the
  rule admits. Switching an applied Deployment to `Recreate` must also clear the rolling-update
  settings the API server filled in, which the operator's own console already has to do.
- **Turning the A2A console's block on:** the bus servers and the auth callout roll once, then the
  console's Deployment rolls once (a new env), then its policy gains a rule. The operator keeps
  that order through the recorded step described under
  [Which bus accounts work through the console's `/bus`](#which-bus-accounts-work-through-the-consoles-bus). The A2A
  console and callout images can also be pinned apart; the readiness probes are what stop an older
  one from being opened.
- **Changing the hosts:** for the web console, its pod is replaced. For the A2A console the bus
  rolls with the new origins and the console's pod is replaced with the new hosts; the callout
  does not roll. The record keeps the console open on the old hosts until both are done and then
  takes the new ones, so a browser on a new host is refused until then and a browser on a removed
  host until its pod is replaced.
- **Turning a block off:** the same objects return to their closed form, the rule first; for the
  A2A console the bus and the callout roll again. With the rule gone the ingress gateway cannot connect,
  and a browser on the ingress gateway name sees the ingress gateway's own error. The `console` password a page
  already received is not changed by turning the setting off; see the security review and item 5 of
  [Questions and decisions](#questions-and-decisions).
- **Changing `socketLifetime` or `identityToken`** replaces the console's pod, which takes the new
  value from its environment. The bus does not roll for either.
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
  to remove the block before rolling back. Where that step was skipped and the status record
  survived the older operator, the roll forward does not trust it: the bus pods carry a digest the
  record does not name, so the operator clears the record and opens the console again only after
  the bus and the callout are back on the limit.

## Failure modes

| What goes wrong                                                                         | What the person sees                                                                               | What stops it being worse                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| --------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The install's ingress gateway has a route to the console that requires no login         | Anyone who can reach that route uses the console, with no login                                    | If the install set `identityToken`, the console refuses every request that carries no valid login token. That stops such a route when a client cannot get a token for the audience by itself: the issuer gives one out only after its own login for this application, or `requiredClaims` names what marks the install's people. With a general login system as issuer and no `requiredClaims`, anyone with an account there can get a token and is served. If it did not, nothing in kube-agents stops this: kube-agents cannot see how the install's ingress gateway is configured. It can only require the install to state in the setting that its ingress gateway signs people in (`gatewayAuthenticates`), and say so in the docs. Whether that is enough is question 1 for the reviewers |
| The install exposes its ingress gateway to the internet                                 | Anyone on the internet who can reach a route to the console uses the console                       | The same as the row above: the login in front of the route, or `identityToken`, is what stands between the internet and the console                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| A pod that is not the ingress gateway carries the product's label                       | That pod can use the console, whatever `Host` it sends                                             | Nothing after the NetworkPolicy unless `identityToken` is set. Put the label on the ingress gateway's pods only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| The ingress gateway rewrites the authority to a loopback name                           | A refusal, logged                                                                                  | The peer-address rule: a loopback name is refused from the pod network                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| The ingress gateway rewrites the authority to something else                            | A refusal, logged                                                                                  | The host list                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| The ingress gateway serves a listed host over plain `http`                              | A refusal on `X-Forwarded-Proto`, if the ingress gateway sets it truthfully                        | The header check; the docs' requirement on the ingress gateway; HSTS after a first visit                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| A page on another origin posts to the web console through the ingress gateway           | 403                                                                                                | `requireConsoleRequest`, plus the required `https` `Origin`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| A page on another origin opens the bus websocket through the ingress gateway            | The bus refuses the origin                                                                         | `allowed_origins`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| A listed name is spoofed in a victim's DNS                                              | The browser does not reach a server with a valid certificate for the name                          | The ingress gateway's TLS certificate, which is why `https` is required                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| The cluster does not enforce NetworkPolicy                                              | Every pod reaches the console's port                                                               | The refusal, for an install that recorded the absence through the installer or Terraform; otherwise nothing, and the docs' requirement                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| The namespace in a peer does not exist                                                  | No ingress; and whoever can create a namespace of that name, with a labelled pod, is admitted      | A condition on the `PlatformAgent` for the A2A console; for the web console nothing, and the docs' instruction to check the name                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| The bus rollout stalls after the A2A block is set                                       | The ingress gateway cannot connect: the console is not yet recorded as open, so the rule is absent | The recorded step; the operator's existing reporting of the bus rollout                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| The console pod is in a mesh with strict mTLS and the ingress gateway is not            | Connection reset                                                                                   | The mesh; the docs name the symptom                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| The ingress gateway's request timeout is shorter than a turn                            | A chat turn is cut                                                                                 | The docs' timeout for the route                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| The ingress gateway is one the setting cannot name                                      | No connection                                                                                      | The docs' statement of scope                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| A sidecar on the console's pod delivers inbound traffic from `127.0.0.1`                | The listed host is refused and a rewrite to a loopback name is accepted                            | Nothing detects it; the docs' statement that such a mesh is unsupported. An Istio sidecar was observed to deliver from `127.0.0.6`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| A person's ingress gateway session ends while their page is connected                   | The socket keeps working until `socketLifetime` ends, 15 minutes unless the install sets another   | The socket lifetime                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `identityToken` is set and the ingress gateway does not pass the token on               | Every request on the listed host is refused, with a message that names the setting                 | The refusal's message; the docs name the ingress gateway option to turn on                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `identityToken` is set and the keys cannot be fetched, or the login system rotated them | Requests are refused once no key the console holds matches; it never serves without a valid token  | The console keeps the last keys it fetched and logs the failed fetch                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Someone can create pods with the product's label in the named namespace                 | They reach the console as the ingress gateway does                                                 | The namespace's own access control; with `identityToken` set, the pod also needs a valid token                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

## Security review

What a reviewer should weigh, stated without softening:

1. **The access gate moves from Kubernetes RBAC to the install's ingress gateway.** Today "who can use the
   console" is "who holds `pods/portforward`", a grant the cluster audits. With the setting on it is
   "who any route on the admitted ingress gateway lets through", which the product neither sees nor logs
   beyond a peer address. Where the install sets `identityToken`, the console checks the ingress
   gateway's signed login token itself and logs who each request is from; where it does not, the
   ingress gateway's configuration is the whole gate.
2. **The web console's writes become reachable without cluster access.** Changing repositories and
   models, and submitting patches, are today behind a cluster grant. The admission policy still
   bounds what the console can write to the `PlatformAgent`. The console also has no notion of
   whose session is whose. Its list of recent sessions carries the titles, ids and sources of
   sessions of every origin, chat platforms included, and it opens the transcript of any console,
   event-triage or scheduled session. Everyone the ingress gateway admits sees all of that.
3. **The A2A console hands out a shared credential.** Every admitted browser receives the same
   `console` password, and the product cannot tell two people apart or revoke one. Through the
   console the password is usable while the ingress gateway admits its holder, and for up to the socket
   lifetime after. It is also a plain bus user, and the bus's client port, which the console server
   does not use, admits many pods: among others the auth callout, the agent's gateway pod, the A2A gateway, the verifier,
   the dispatcher, session pods, the bus's own Jobs, the operator's pod, the MCP server and the
   curator where they run, and every pod in the profile namespace. Someone who kept the password
   and has a foothold in one of those, or holds `pods/portforward` on the bus, can still use it.
   Turning the setting off does not change the password.
4. **An ingress peer that admits pods by label exists for the first time.** The label is the
   product's and the install names only the namespace. It is bounded to one named namespace on one
   port of one pod, and for the pods it admits it is the only control unless `identityToken` is set. Labels are set by whoever
   creates a pod, so anyone who can
   create or edit pods in the named namespace, or exec into an ingress gateway pod, can reach the console
   as the ingress gateway does: write access to the ingress gateway's namespace becomes access to the console.
5. **`/bus` is a relay to the bus's login.** Without the limit proposed above, anyone the ingress gateway
   admits could log in as any bus user whose password they hold.
6. **The rebinding defence is the same one.** A rebinding page sends its own name in `Host`, which
   is not listed, and carries no ingress gateway session, so it is refused as today. What is new is that a
   listed name can itself be spoofed in a victim's DNS; against that, the defence is the ingress gateway's
   TLS certificate for the name, which is why a listed host is held to `https`.
7. **Plain HTTP on the last hop**, unless the install's mesh covers it.
8. **A forwarded header is read**, `X-Forwarded-Proto`, only to refuse a request that does not
   say `https`; a peer that writes `https` passes. Where `identityToken` is
   set, each console also receives every person's login token, which it must never log or pass
   on, and makes a new outgoing call to fetch the issuer's keys; both are new for the consoles.
   **Amended 12/11 (#9208):** one recipient is allowed: the web console passes the token on to
   the platform gateway alone, over the TLS bus on its console read route and console turns,
   never logged or stored. The gateway checks it as the console does (signature, issuer,
   audience, expiry and the same `requiredClaims`) and prefers a gateway-audience token where
   the issuer can mint one. It is stricter in two ways: a fetched key set past its lifetime
   that can't be refetched checks nothing (the console keeps using it), and a token whose
   issuer gave it a longer life than `maxLifetimeSeconds` is refused.
   **Amended 12/15 (#9345):** the same route answers the console's report channels. `scheduled`
   lists a schedule's runs from `SCHEDULED_REPORTS`, and `alerts` lists an event trigger's runs
   from `EVENT_REPORTS`, newest first and only what the asker may read. Event runs, built-in
   schedules' runs and migrated schedules' runs (#9880, #10427) are readable by everyone the
   console admits. A user schedule's runs are
   readable by its creator and by people an explicit membership entry lists at the creator's
   tier; the default tier everyone unlisted gets doesn't count, on either side: an unlisted creator's run is recorded at it, so a report at the default tier matches no tier. No membership entry can list a
   console login until #9346, so until then only the creator sees them, and only signed in as the
   identity that made the schedule: a person who made one from a chat backend doesn't see its
   reports in the console until a console login is linked to that identity (#9555). A record
   from before the origin field is shown to no one. No answer names a creator or a tier. A page
   holds at most 20 reports, each cut to 6KiB, read newest first by when the record was last
   written (its KV revision), from at most 500 records; `more` says records were left unread.
   **Paging (#10223).** When `more` is set the answer carries `next`, an opaque cursor naming
   the last record the page read, and an ask with `before` set to it gets the page after. A
   cursor pages the two report asks only, and one that doesn't parse as a report cursor is `malformed`,
   never the first page; a well-formed cursor at any revision just pages below it. A page can be empty with a `next`, when its 500 records were all ones
   the asker may not read. A cursor grants nothing: every record is checked as before. Pages
   follow write order, not `finishedAt`, so a record rewritten while someone pages (its post
   settling, a late terminal) moves to the head: a later page never repeats it, and doesn't
   show it either. A console asking for an older page therefore also reads the head again (an
   ask with no `before`) and merges the two by `taskId`, so nothing drops out of view.
   Rollout is readers first: a gateway that accepts `before` ships a release before any
   console sends it, and a console sends `before` only after an answer that carried `next`,
   so a gateway that predates it is never sent one. A rollback mid-page is a `malformed` the
   console shows as "older reports can't be loaded right now".
   **Amended 12/17 (#10222):** the route answers one run's steps too. The `run` ask names the
   run as its page entry did, by channel (`scheduled` or `alerts`), job key and task id. The
   gateway reads the run's report record, applies the rule above to it (a run the asker may
   not read answers as one that isn't there), and reads the run's events from TASKS at the
   addressee the record names; the ask has no field to name one. The answer is the steps the
   run's executor published, in order: its progress prose and each tool call's tool and
   title, never its thinking (#10231 keeps it out of the stored steps, and a run reads the same
   while TASKS holds it). Nothing else of a call is passed on: an executor that also publishes a
   call's input shape or a result or error preview has them left out.
   Each step's text also passes the answer scrub's shape rules at the gateway, a second pass
   after the executor's that the report text doesn't get. A page holds at most 200 steps and
   128KiB of their text, each cut to 4KiB; `more` and `next` say there are more, and the next
   ask sends `next` back as `before`: a step cursor, which the run ask alone takes, as a report cursor pages the two report asks alone. TASKS keeps a task's events for 72 hours at most, less
   on a busy install, while reports stay 14 days (events) and 90 days (schedules): a run TASKS
   no longer holds answers `expired`, and its report is what remains. A page cursor counts steps
   as TASKS holds them, so if TASKS drops a run's oldest events between two pages the next page
   starts that many steps later, or, past the run's end, is empty and the run ends.
   **Amended 12/18 (#10231):** once TASKS no longer has the run, or has lost its first events,
   the gateway reads the record it kept of the run's steps at its end, by the report's key, from
   the run steps bucket of the ask's channel (`SCHEDULED_RUN_STEPS` for `scheduled`,
   `EVENT_RUN_STEPS` for `alerts`), after the rule above. The answer is not `expired`: it has
   the record's state and steps, each scrubbed again, paged as above by an index into the kept
   steps, which don't change. A run that has lost its first events and has no record is read
   from TASKS as before, with no gap marked. A kept run's cursor has its own prefix (`k1.`, a
   TASKS one `s1.`), and a cursor of the other kind restarts the run at its first page, marked `restarted` so the console redraws it. Both
   kinds page the run ask alone: the report and conversation asks refuse either as `malformed`, as the run ask refuses a report cursor. The
   first page also carries `result`, the task's result as kept, and its bytes come out of that
   page's 128KiB. When the record dropped steps from a long run's middle, `notKept` (`at`, an
   index into the kept steps, and `count`) comes once, on the page whose steps cover `at`, or
   the last page when `at` is the kept count. An answer from TASKS has neither field. No record,
   no bucket, a failed read, or a record that isn't a valid one for the asked task answers
   `expired` as before.
   **Amended 12/18 (#10221):** the route also answers `chats`, an install-wide metadata list of
   chat conversations. Anyone whose login token the gateway checks
   gets the install's Slack, Google Chat, Discord and Teams conversations, whoever's, most
   recently active first, at most 100 a page with `more` and no cursor yet (a chats ask with `before`
   is `malformed`). A channel conversation's row has a
   stable id (an HMAC of the conversation key under the install salt, so no channel, thread or
   space id), the platform, the kind and its exact last activity, and no title for now (below).
   Direct conversations (DMs, and group DMs an adapter placed as one) get no
   rows of their own by default: each platform gets one `dm` row with an id fixed per platform,
   their `count`, and the latest one's activity to the hour. Both are frozen once per UTC hour.
   The first read of the hour computes them: the count is of direct conversations whose record
   was created before the hour, and the time is the latest activity any of them had before it.
   The record keeps when it was created and, once any activity update (a turn, an executor's
   terminal relayed or healed, a trigger run) moves its last activity into a later hour, the
   activity before that, so a DM active again this hour still gives its earlier time.
   The gateway stores the result in the session-state bucket, keyed by platform and hour
   (`console.chats-direct.<platform>.<YYYYMMDDHH>`, outside the `sessions.` keys every session
   scan, watch and reap reads), with a create only the first writer wins. Every later read that
   hour, on any replica and after a restart, serves the stored values, whatever happens to the
   records: a DM deleted by `/new` or the idle prune, or a conversation a turn marks as a group
   DM, changes the row only once the hour turns. The bucket has no per-message expiry, so the
   hour's first write deletes that platform's keys older than the previous hour. A read that
   cannot read or store the hour's values omits that platform's row, logs it, and answers the
   rest; it never serves an unfrozen count. A poller learns nothing finer than the hour. A
   record without those times (from
   before this change, or rewritten by a gateway rolled back past it) counts, and gives no time;
   when no counted record has activity before the hour, the row's `lastActivity` is the zero time
   (`0001-01-01T00:00:00Z`). A conversation no adapter has placed, neither a channel nor known to be direct (one from before
   this change with no turn since, or a Slack thread the message shortcut could not place), is
   in no row and no count until a turn places it. The gateway's `aggregateDirectChats`
   switch, on until that is decided, can list them one by one instead, each with an id that
   changes daily and its time to the UTC day; such rows can still be followed from day to day by
   their times. No row carries a key, a requester, a turn count or any text, and none can be
   opened: `conversation` and `transcript` still take only a console conversation the
   asker owns.

   **Channel rows are listed without titles for now**, and no turn stores one: titles wait for a
   design that confirms a channel's openness at read time. The open state the gateway reads off
   its records rests on the newest evidence it holds, and evidence that is lost (a record deleted
   or reaped, a turn delivered late) can leave a channel made private reading open. A title an
   earlier build stored stays on its record, unlisted. The gateway's `titleOpenChannels` switch
   holds titles off; everything in the rest of this item is the title machinery behind it, kept
   and tested with titles on, and none of it runs while the switch is off. The places the
   adapters read (below) are still recorded on each turn.

   With titles on, the title is stored on the conversation's record from its first ask that started a task
   (not a click or a message action), through the Slack thread title's sanitizer. An ask that the
   answer scrubber touches gives no title, nor does one holding a long token of mixed case and
   digits, every combining mark (nonspacing, spacing and enclosing) taken out first; a later
   clean ask can title the conversation. Later
   asks don't change a title; a record `/new` or the idle prune removes is titled again by its
   next qualifying ask, and a conversation from before this change by its next qualifying ask
   after the upgrade. Each adapter reads the conversation's place off the platform. A Slack
   public channel and a Google Chat `SPACE` discoverable to the org-default audience
   (`accessState` `DISCOVERABLE`, `audience` `audiences/default`, the organization's default
   target audience, which an admin can narrow) are open, and titled. The Slack message shortcut
   reads the place from `conversations.info`: open only where Slack says the channel is public,
   dated when the gateway places the turn, since Slack answers for the time of the read; with no
   answer, a `C…` channel is taken as private, dated by the shortcut's `action_ts`, and a `G…` one,
   which may be a group DM, is left unplaced. A later turn's own placement replaces the
   shortcut's guess: a turn read as a group DM clears a record's channel marks, and one read as a
   channel clears its group DM mark. A Slack private channel,
   any other Google Chat space, and every Teams and Discord channel (neither platform gives a
   signal to build on) are untitled while the gateway's `titlePrivateChannels` switch is off, its
   default until that is decided. A channel made private after a thread was titled keeps the
   title on that thread's record, but it is not listed. A channel's state is the newest any of its threads' turns
   reported, by when the platform says the turn was sent (a Slack `ts`, a Google Chat
   `createTime`; the gateway's clock where there is none): a turn in a new thread of a channel
   made private hides every older thread's title, and a turn delivered late reopens nothing.
   `/new` on a thread whose last turn saw its channel private keeps that word and its time on a
   fresh record, with no title and the route the next message would get; one that saw it open is
   dropped as before, which can only close the channel. A thread that says
   private with no time keeps the channel closed. So does a thread of the channel with no channel
   mark that was active after the newest thread that saw it open: a gateway rolled back past this
   change rewrites a record without its marks, and that thread's turn may have seen the channel
   made private.
   A channel with no turns since keeps its last known state until its records are reaped. A Slack
   `im` or `mpim`, a Google Chat `DIRECT_MESSAGE` or `GROUP_CHAT`, a Teams personal or group chat,
   a Discord DM, and anything an adapter can't place (a legacy Google Chat `ROOM`) never get one.

9. **The agent's own tools and credentials do not change**, with one consequence to weigh. On an
   install whose role set lets the agent create pods on its own cluster, the agent could be
   steered into creating a pod with the product's label in the ingress gateway's namespace. That pod
   reaches the web console's writes and the `console` credential, which can publish confirmations.
   Today no pod reaches either. On the default read-only role set the agent cannot create one.
10. **The report's workaround keeps working where the block is not set.** An install with a
    hand-made policy and a rewrite to a loopback name passes every check after this change as it
    does today, unlogged, because the peer address is consulted only with the block set. And a
    hand-made policy left in place beside the block still admits whatever it admitted. Applying
    the peer-address rule on every install would end the first; it is decided against in item 9 of
    [Questions and decisions](#questions-and-decisions).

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
- `socketLifetime`: absent, the A2A console's Deployment carries the 15-minute default; a value
  below 1 minute or above 1 hour is refused; the key on the web console's block is refused.
- `identityToken`: both `jwksUri` and `jwks` set, or neither; an issuer or a `jwksUri` that is not `https`, an empty `audiences`, a header
  name that is not a header name, and a `requiredClaims` entry with an empty claim name or no value are each refused; absent, neither console's Deployment carries
  any of it.
- Schema refusals: hosts without peers and the reverse; a missing acknowledgement; a wildcard, an
  IP address, a scheme, a path or a trailing dot in a host; a loopback name; a `podLabels` key, which the setting does not take;
  a fifth entry. The release's own namespace is refused by the template, which can see it.
- The default render is byte-identical to the base chart.
- The literal Service type, the replica count and the document kinds keep their tests.

**Both consoles, the login token.** With `identityToken` set, on a listed host: a request with a
token signed by the configured keys, for the issuer and an audience, passes; a request with no
token, an expired one, one whose not-before time is more than 30 seconds ahead, one for another
audience or issuer, one signed by another key, one with the `none` algorithm, one with a
shared-secret algorithm signed with the public key's bytes, one whose algorithm does not fit its
key, and text that is no token are each refused; a token expired by less than 30 seconds passes;
with `requiredClaims` set, a token that lacks a named claim or carries another value is refused,
and one that carries a listed value, alone or as an entry of a list, passes; the websocket's opening request is
held to the same; a port-forward is not asked for a token; the subject is logged and the token
never is. With it unset, no request is asked for one.

**Web console, binary (`a2a/cmd/web-console/main_test.go`).**

- `TestNonLoopbackHostIsRefused` keeps its cases with the env unset.
- With a host listed: the listed host passes from a pod-network peer and fails from a loopback
  peer; a loopback name passes from `127.0.0.1` and `::1` and fails from a pod-network peer and
  from `127.0.0.6`, the mapped form of `127.0.0.1` counting as loopback; the listed host fails
  with any port; a suffix and a prefix of the listed host fail; case is ignored.
- The binary checks its list of ingress gateway hosts at start and refuses to run with an entry that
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
loopback and its changed not-connected text get unit tests. The content security policy header
gets a test on every response path, beside the existing header tests.

**Auth callout (`a2a/authcallout/`).** With the setting, every issued user is limited to standard
connections; without it, issued users are as today. Against a real bus server: a token presented
over the websocket listener is refused with the setting and admitted without it.

**Operator ordering.** The record is set only after the bus pods run the new template and the
callout and the console's pod are ready on the new probe; the fence builder renders the rule from
the record, on the normal path and on the refusal path; a refused or frozen resource never opens a
closed console and can always close an open one; a record whose digest no running bus pod
carries, or beside a callout without the setting, is cleared and the rule removed before any
render, and the console opens again only once the recorded step's conditions hold; during a
rollout between two configurations that both carry the limit the console stays open; turning off
removes the rule first; a pod whose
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

None of this design was built when these trials were made. What it says about the network, the ingress gateway and the bus server
was tried by hand first, on a throwaway GKE cluster with Dataplane V2, a stand-in server that
reports the peer address and headers it receives, Istio 1.30.9 installed with Helm, and the bus
server in a local container. The bus results were first recorded on NATS 2.10.29 and were repeated,
with the same outcome, on 2.11.17, the version an install ran when they were made. A new install
now runs 2.14.11, and an upgraded one is stepped to it through 2.11.17 and 2.12.15
([Changing a console's address restarts the bus](#changing-a-consoles-address-restarts-the-bus)).
The bus trials were not repeated on 2.12.15 or 2.14.11; the step that builds the A2A console's
part repeats them on the version an install runs then, before it relies on them.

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

- The server saw the ingress gateway pod's address, and the caller's in `X-Forwarded-For`, after a value
  the caller sent.
- `Host` arrived as sent, port included, on the plain and the TLS listener. A listed name was
  routed with each port tried, the listener's own and another; another name, `localhost` and `127.0.0.1:8080` got the
  ingress gateway's 404.
- `X-Forwarded-Proto` was `http` on the plain listener and `https` on the TLS listener, whatever
  the caller sent. `Origin` passed through.
- A pod the policy did not name could not reach the server directly.

**The same with an Istio sidecar on the server's pod.** The server saw `127.0.0.6` for traffic
through the ingress gateway and for a direct caller. On the TLS listener `Host` and `X-Forwarded-Proto: https` arrived
unchanged; the port and plain-listener cases were not repeated. The
policy still refused the pod it did not name. With strict mTLS on the pod the ingress gateway still got
through, and a pod outside the mesh, with the policy out of its way, had its connection reset.

**A websocket through the ingress gateway.** With the bus server (NATS 2.11.17) behind the ingress gateway's TLS
listener, no sidecar on its pod, its websocket listener without TLS and `https://` plus the listed name in its origin list, an upgrade
carrying that origin was accepted through the ingress gateway, one carrying another origin was refused by
the bus server, and one with no `Origin` was accepted.

**The bus server, in a local container, with password users.** A user limited to other connection types was refused over the websocket
listener. A handshake with no `Origin`, or with a listed one, was accepted; the `https` form of a
name listed as `http`, another origin and `null` were refused. A reload with a changed origin list
was refused as unsupported and the old list stayed in force; a restart applied it. A reload that
changed only users succeeded.

**A signed login token through the ingress gateway.** With the ingress gateway set to validate tokens of
one issuer and audience, it refused an expired token, a token for another audience and text that is
no token. A request with no token went through to the backend, and was refused only once a second
policy required a request principal. The backend did not receive the token by default; with
`forwardOriginalToken` it did. With the token's payload written to a header, a caller that sent
that header itself and no token had it dropped.

**A token a client gets for itself.** A service account asked Google's login system for an identity
token with an audience of its own choosing. Google signed one with `RS256`, with issuer
`https://accounts.google.com`, that audience, a one-hour lifetime, and no `hd` or `email` claim. So
a check of signature, issuer, audience and expiry alone passes it; `requiredClaims` is what
refuses it.

**A content security policy on the A2A page.** The page was built from this repository and served
by the console server with the policy header added by hand, against a local bus server (NATS
2.15.3) with the repository's development configuration. In Chromium, Firefox and WebKit, run
headless with Playwright 1.49.1, the page loaded, connected to the bus and sent a chat line, and
the browser reported no policy violation. That held over HTTP on a loopback name and over HTTPS
with a secure websocket, through a TLS front that rewrote `Host` and `Origin` to the loopback
name. In Chromium the page also showed seeded history with its styles applied. Under a control
policy that allows no connection, Chromium and WebKit blocked the page's request for
`/config.json`; Firefox was not run with the control. In Chromium the read-only view connected
with its `ws` target on the page's own origin, and was blocked, with the page showing its crash
text, when the page was loaded from `127.0.0.1:8080` and the target named `localhost:8080`, or
named the bus's own port.

Not tried: another container runtime or dataplane, an IPv6 peer, Istio ambient mode, an ingress gateway on
the host network, a managed load balancer, a TLS-terminating load balancer in front of the ingress gateway,
an ingress gateway with an interactive login step, a sidecar on the bus's pod, the bus's auth callout, and the
two consoles themselves behind an ingress gateway, which need the build.

## Live validation

On a throwaway GKE cluster with Dataplane V2, and on a full install for the chat turn and the bus
rollout:

1. With nothing set: both consoles answer through port-forward as today; a pod in another
   namespace cannot connect to either port. The peer address a port-forward arrives from is
   recorded.
2. A real Istio ingress gateway Deployment in its own namespace, with a certificate for two
   internal names and an authentication step in front. With the blocks set and no authority
   rewrite: the web console loads over `https`, a chat turn completes, including one longer than
   the ingress gateway's default timeout with the route's timeout raised, and a repository setting can be
   changed; the A2A console loads, receives its configuration, connects its websocket as `wss`, and
   shows bus traffic. Port-forward still works for both.
3. Each refusal, observed: a pod in the ingress gateway's namespace without the label cannot connect; a
   pod with the label and a loopback `Host` is refused; a pod with the label and a listed `Host`
   is admitted, which is the documented limit; the ingress gateway with the report's authority rewrite is
   refused; plain `http` on a listed host is refused; a cross-origin `POST` and a cross-origin
   websocket are refused; an unauthenticated request stops at the ingress gateway.
4. The mesh cases: the console's namespace with sidecar injection and strict mTLS, and without a
   mesh, recording which peer the NetworkPolicy sees, which peer address the console sees, and what
   the last hop looks like. Ambient mode, to record how it fails. A TLS-terminating load
   balancer in front of the ingress gateway, to record what `X-Forwarded-Proto` the console receives.
5. The bus rollout when the A2A block is set and when it is removed: how long it takes, and what a
   chat turn in flight sees.
6. Turning each block off: the ingress gateway can no longer connect. Changing the hosts: a browser on a
   new host is refused until the bus and the console's pod carry it. Removing a peer while it holds
   an open connection, to record what the dataplane does with it and that replacing the pod closes
   it. An image from before this change behind the block: it never becomes ready.
7. On the bus image an install runs: through the ingress gateway's `/bus`, a non-browser client cannot log
   in with another bus user's password or with a ServiceAccount token. A socket is closed at its
   lifetime and the page reconnects; with the ingress gateway session expired, the page reloads into the
   ingress gateway's login.
8. `helm upgrade` from the previous release with nothing set, then with the block, then back; and
   the same through a `HelmRelease`.
9. An older installed CRD: the upgrade fails with the guard's message.
10. A second dataplane (Calico) for the selector peer, if a cluster is available; if not, the pull
    request says it was not run.
11. With `identityToken` set and an ingress gateway that validates tokens: a signed-in person is
    served; a route with no login in front is refused by the console; with the ingress gateway's
    option to pass the token on turned off, every request is refused with the setting named; the
    websocket is closed at `socketLifetime` and reopens only with a valid token; the subject is in
    the log line and the token is not.

## Documentation to change

- `docs/site/src/content/docs/deploy/web-console.mdx`: the access section, which says never to
  expose the console through an unauthenticated front and that Kubernetes RBAC governs access; a
  new section for the ingress gateway setting that opens with the requirement on the ingress gateway.
- `docs/site/src/content/docs/reference/user-interfaces.md`: the rows and paragraphs that say the
  port-forward is the only way in and that the A2A console accepts no other host.
- `docs/site/src/content/docs/reference/credential-isolation.md`: "Reachable only through
  `kubectl port-forward`".
- `docs/site/src/content/docs/reference/security-and-iam.md`: the sentence that the browser's own
  leg is the port-forward tunnel.
- `docs/site/src/content/docs/operator/platformagent-crd.md` and the generated field reference: the
  new field, and that the operator also reads the enforcement annotation for this block. Both that
  page and `reference/security-and-iam.md` already say the operator reads it for the A2A console.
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

1. This document, reviewed, with a security approver's decision on the three questions.
2. The web console: schema, template, binary, page text, the `identityToken` check, tests,
   conformance rows, docs, live validation.
3. The A2A console: CRD field, operator rendering and the recorded step, bus origins and the bus
   login limit, the auth callout's change, server and page changes, the content security policy, `socketLifetime`, the
   `identityToken` check on its routes and on `/bus`, conformance rows, docs, live validation. Not started unless question 2 is answered "both"; the content security policy does not depend on the setting and then ships as a change of its own.

Steps 2 and 3 are each a pull request with its own live validation. Neither changes what an agent
does, and each says so in one line under Live validation.

## Rejected alternatives

**A. Keep port-forward only; document the workaround.** No product change, and the closed posture
stays absolute. Rejected as the proposal because the workaround is worse than a supported setting:
the authority rewrite defeats the `Host` check for everyone behind that ingress gateway, the hand-made
policy drifts, and the A2A console works only with a second rewrite, of `Origin`, that defeats
the bus's check as well. It remains the outcome if question 1 is answered "no", with the docs then
saying plainly that an ingress gateway in front of the consoles is unsupported and why.

**B. Ingress peers only; leave the `Host` check on loopback and have the ingress gateway rewrite.** Half
the work, and it keeps the consoles' code unchanged. Rejected: it makes the report's rewrite the
supported path, so the console can no longer tell which name the browser used, the web console's
cross-origin check compares values the ingress gateway wrote, and so does the bus's once the ingress gateway rewrites `Origin` for the A2A console.

**C. Ingress peers and an exact-host list** is the proposal, listed here to keep the letters in order.

**D. A login inside the consoles (OIDC).** The right end state for per-user identity. Rejected for
this change: neither console has a notion of a user to attach a session to; the web console calls
the agent with one shared key and the bus has one `console` user. It needs the bus account split
that `a2a/web/README.md` names, session storage, and a second replica story. It does not replace
the network setting either: a console with a login still needs its port opened to the ingress gateway.

**E. Reuse the A2A door's caller authentication** (Google tokens or Entra tokens with an
allow-list) in front of the consoles. It is the one per-user precedent in the product. Rejected for
now for the same reason as D, and because the door authenticates API callers with bearer tokens,
not browsers with sessions.

**F. Render an authenticating proxy beside each console** (for example an OAuth proxy sidecar).
Rejected: it puts an identity provider's configuration, a client secret and a cookie key in the
chart, duplicates what the install's ingress gateway already does, and still ends in a console that cannot
use the identity.

**G. A CIDR peer** as `spec.proxy.egress` uses. Not proposed; see
[Ingress gateways this version does not support](#ingress-gateways-this-version-does-not-support).

**H. Wildcard or suffix hosts.** Rejected: see `hosts` above.

**I. A `LoadBalancer` or `NodePort` Service type.** Rejected without discussion: it bypasses the
ingress gateway that is the whole premise, and the web console's tests exist to prevent it.

**J. Trust `X-Forwarded-Host`.** Rejected: any admitted pod can set it, and it would bring back
the rewrite's problem with a header instead of the authority.

**K. Open the peer with no host list**, as the Teams receiver's port is open to any source because
the front that reaches it has no label to name. Rejected: that receiver verifies a signed token on
every request; the consoles verify nothing unless `identityToken` is set.

**L. Check `Origin` in the console server and leave the bus's list alone**, by having the console
server refuse an unlisted origin itself and present a loopback origin to the bus. It would avoid
the bus restart. Rejected: today "The browser's Origin goes through unchanged, so the bus's
allowed_origins checks the page and not the proxy"; this would move the check out of the bus and
make the proxy's word what the bus trusts.

**M. Keep the loopback names for every connection.** Rejected: once
the port is open, a rewrite to `localhost:8080` or an admitted pod sending it passes every check,
so the report's workaround would keep working and nothing would log it.

# kube-proxy

The binary the `kube-proxy` image runs. It is the [`k8s-api-proxy`](../k8s-api-proxy/README.md)
server, with the same flags and environment variables, plus what that module cannot hold
because it is specific to kube-agents: the `kube-agents/<version>` outbound `User-Agent` suffix
and the task credential gate, with the workers the proxy admits and the limits it holds each of
them to.

`k8s-api-proxy/` stays generic and separately released. This module imports its server
(`pkg/proxyserver`) and the task credential verifier (`a2a/taskcred`) through `replace` directives,
and is built only into the image ([`deploy/kube-proxy/Dockerfile`](../deploy/kube-proxy/Dockerfile)).

With the gate off this is the same server with the same flags, and it differs from the generic
binary in these respects: it is built in this module, so a dependency both modules require resolves
to the higher of the two versions; the `a2a` credential libraries are linked in; the credential
header is stripped from every caller's request before it is forwarded; and `Options.UserAgentSuffix`
is set to `kube-agents/<version>` (with `dev` when the build carries no valid version token), so
forwarded Kubernetes API requests preserve the caller's leading `User-Agent` (such as `kubectl/v1.x`)
and append `kube-agents/<version>`, and the proxy's own Container API discovery, WIF/IAM token
exchange, and host-cluster API calls (TokenReview and pod lookups) carry the same product token.
Outbound `User-Agent` attribution is metrics-only and must not be used for authorization (callers
can send their own matching segment, which deduplication preserves).

## The task credential gate

An `AgentProfile` worker runs one task at a time, and the dispatcher signs a short-lived credential
for each task that names the cluster the task may read. The gate (`taskgate/`) holds a worker's
requests to that cluster. It is the proxy's `Authorize` hook, so it runs after authentication and
before the verb policy, the response cache and the upstream.

For a caller the identity map names as a worker, a request is forwarded only when all of this holds:

- it carries exactly one `X-Kube-Agents-Task-Credential` header;
- the credential verifies for the `credential-proxy` audience against a configured signing key, and
  is inside the lifetime ceiling;
- its pod name and pod UID are the ones the caller's TokenReview names, and its profile and tier are
  the caller's entry in the identity map;
- it names a target cluster, and that target, written `gke_<project>_<location>_<cluster>`, equals
  the cluster the request addresses. A request path with no `/clusters/<id>` prefix is refused: with
  a default cluster it never matches a task's target, without one it is an invalid route;
- it is not a read of a pod's `log` subresource in the profile namespace or the platform namespace
  (the log read rule, under Configuration);
- when the worker's tier has its own permissions, one of the tier's rules covers it (the tier
  permission rule, under Configuration).

The header is stripped before a request is forwarded, for every caller, whether the gate is on or
off.

### Who is gated

Only callers the identity map names. A caller the proxy admits whose username is not a key of the
map is not asked for a credential and is handled as `k8s-api-proxy` handles it; the
[caller contract](../k8s-api-proxy/README.md#what-the-proxy-holds-each-caller-to) sets the gated
and ungated callers side by side. An empty map (`{}`)
in the environment turns the gate off. A map read from a file keeps it on, with no workers (below).

### Who is admitted as a worker

A worker's ServiceAccount token is issued for the profile audience
(`CREDENTIAL_PROXY_PROFILE_AUDIENCE`), the audience the broker gives the profile role by. With the
gate on, the binary accepts that audience from exactly the usernames that are keys of the identity
map (`proxyserver.Options.AudienceCallers`), so a caller admitted for the profile audience is always
a caller the gate checks. A ServiceAccount with a valid profile-audience token and no map entry is
refused at authentication with `401`, as the broker refuses it. There is no separate list of worker
callers to keep in step with the map.

The map's usernames are admitted for the profile audience only. The server refuses to start when
one of them is also in `CREDENTIAL_PROXY_ALLOWED_CALLERS` or `CREDENTIAL_PROXY_SESSION_CALLERS`, or
when the profile audience equals the proxy's own audience or the session audience. A worker's pod
is held to its address like every TokenReview caller, so the proxy's ServiceAccount needs `get` on
`pods` in each namespace a worker runs in. With the map read from a file, its usernames change while
the proxy runs, so the overlap with the other caller lists is checked on every request instead: a
username another list admits is refused for the profile audience.

One caveat remains. A caller admitted through another audience, such as a ServiceAccount listed in
the proxy's own allowed callers, is not in the map and so is not gated: it reaches every cluster the
proxy serves. A worker ServiceAccount must be named in the map and in no other caller list.

The profile audience needs `token-review` in `--auth-mode`. With the gate on, any
`--auth-mode` without `token-review` stops the binary at startup. Each of these startup errors names
`CREDENTIAL_PROXY_PROFILE_AUDIENCE` and `CREDENTIAL_PROXY_PROFILE_IDENTITIES` (or
`CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE`, when the map comes from a file) and says what to change.

### When the credential is checked

Once, when a request starts. A watch, a log follow or an upgraded connection opened under one task
keeps streaming after its credential expires and after the pod moves on to another task. The
component that attaches the credential must close the worker's connections when a task ends.
There are two exceptions. A worker that leaves the identity map: when the map comes from a file, the
reload that drops it closes its streams ([below](#the-identity-map-from-a-file)). And a worker whose
tier's permissions change: the reload of the tier permissions file that changes them closes the
streams of that tier's workers (the tier permission rule, under Configuration).

### What answers before the gate

Route validation, exclusions and holds. A worker with no credential still receives those refusals,
a hold's reason text included: see the `Config.Authorize` paragraph of the
[`k8s-api-proxy` README](../k8s-api-proxy/README.md).

The credential broker applies the same rule to a worker's brokered `kubectl`
(`agents/platform/scripts/credential_proxy.py`), with one difference: the broker lets a worker with
no credential run commands that reach no cluster, and this gate refuses it, because every request
here reaches one.

## Worker limits

Every caller shares the proxy's in-flight cap (`--max-in-flight`, 24 requests per replica), and a
watch or a log request is outside it. So that workers can neither hold the shared slots nor open
streams without end, the binary limits the callers the identity map names
(`proxyserver.Options.CallerLimits`), each pod on its own and all of them together, per replica:

| Limit                                         | One worker pod                            | All worker pods together                         |
| --------------------------------------------- | ----------------------------------------- | ------------------------------------------------ |
| Requests in flight                            | 8 (`KUBE_PROXY_PROFILE_MAX_IN_FLIGHT`)    | 16 (`KUBE_PROXY_PROFILE_GROUP_MAX_IN_FLIGHT`)    |
| Watches, logs and other long-running requests | 8 (`KUBE_PROXY_PROFILE_MAX_LONG_RUNNING`) | 32 (`KUBE_PROXY_PROFILE_GROUP_MAX_LONG_RUNNING`) |

Against the shared cap of 24, with the defaults: one worker pod takes at most 8 slots, all worker
pods together at most 16, and 8 are always left to the shell and session pods, however many
workers are busy and whatever they send. Two pods at their limit fill the workers' share, and a
third then waits on the group. The group is what makes the reserve hold: per-pod limits alone
would let three busy pods fill the cap. It is also the shape of the broker's control, which is one
count for every profile caller (`CREDENTIAL_PROXY_PROFILE_SLOTS`, four commands). That variable is
not reused: it counts whole `kubectl` commands, and these count HTTP requests, of which a command
has several. Lowering `--max-in-flight` without lowering the group's limit shrinks the reserve, and at or below
the group's limit there is none: the binary then logs a warning, once, at the first worker request,
that names the group, its limit and the cap. `--max-in-flight=0`, no shared cap, is not warned
about.

Long-running requests take none of the shared slots; their limits bound the connections and
upstream watches workers keep open. Eight for a pod covers one `kubectl logs -f` over a selector,
which follows up to five pods, beside a few watches, and 32 is four pods at that limit. Every `log`
request counts as long-running, followed or not, as do `exec`, `attach`, `portforward` and `proxy`.

A pod's limits are counted under its ServiceAccount username and the pod name its TokenReview
carries, so pods of one profile and tier do not share them; a worker whose TokenReview names no
pod, which the proxy's pod check does not admit, would be counted under the username. Eight in
flight is less than a cold `kubectl` sends at once against an API server without aggregated
discovery, about thirty requests, one for each group version. That discovery completes through
client-go's retries of the `429`s. It is rare: aggregated discovery is two requests, and the
proxy's discovery cache answers repeats quickly.

A worker at a limit is answered `429 Too Many Requests` with `Retry-After: 1`, as the shared cap
answers, which `kubectl` waits out and retries. The audit record's `rejection_reason` is
`caller_in_flight_limit` or `caller_long_running_limit` for the pod's own limit, and
`caller_group_in_flight_limit` or `caller_group_long_running_limit` for the workers' together. The
in-flight and long-running counts are separate, a request the gate or the policy refuses counts
for neither, and a stream counts until it closes. The
[`k8s-api-proxy` README](../k8s-api-proxy/README.md) owns the mechanics.

Callers outside the map, the shell and session pods, get no limit from this binary;
`--max-in-flight-per-caller` and `--max-long-running-per-caller` set one for them. Those flags do
not apply to a worker: a worker limit set to `0` is no limit for workers, whatever the flags say.

## Configuration

The gate reads four environment variables, the ones the broker reads, in the same formats (the map can come from a file instead: [below](#the-identity-map-from-a-file)):

| Variable                              | Value                                                                                                                                                             |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CREDENTIAL_PROXY_PROFILE_IDENTITIES` | JSON object: worker ServiceAccount username (`system:serviceaccount:<namespace>:<name>`) to `{"profile": "<profile>", "tier": "<tier>"}`.                         |
| `CREDENTIAL_PROXY_PROFILE_AUDIENCE`   | The audience a worker's ServiceAccount token is issued for. Required when the identity map names a worker, and for a gate that reads the map from a file (below). |
| `A2A_TASK_SIGNING_PUBLIC_KEYS`        | The task-signing public keys, comma separated: one, or two during a key rotation.                                                                                 |
| `A2A_TASK_CREDENTIAL_MAX_LIFETIME`    | The longest lifetime a credential may have, as a Go duration (`6h` when unset, at most `168h`).                                                                   |

The operator renders the map as a file instead, so on `<agent>-kube-proxy` in an install with
`AgentProfile` identities it renders the audience, the signing keys, the lifetime,
`CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE` and `KUBE_PROXY_TIER_PERMISSIONS_FILE` (mounting the optional
tier permissions ConfigMap), with the values it gives the broker
([`docs/designs/kube-proxy.md`](../docs/designs/kube-proxy.md#11-deployment-topology-in-kube-agents)).
It renders `CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256` as well only on a proxy in rollout
fallback, one whose replicas can't report the map they loaded.

The worker limits are four more, which only this binary reads. Each is a non-negative integer;
unset or blank is the default shown, and `0` removes that limit:

| Variable                                    | Value                                                                       |
| ------------------------------------------- | --------------------------------------------------------------------------- |
| `KUBE_PROXY_PROFILE_MAX_IN_FLIGHT`          | Requests one worker pod may have in flight. Default `8`.                    |
| `KUBE_PROXY_PROFILE_MAX_LONG_RUNNING`       | Long-running requests one worker pod may have open. Default `8`.            |
| `KUBE_PROXY_PROFILE_GROUP_MAX_IN_FLIGHT`    | Requests all worker pods together may have in flight. Default `16`.         |
| `KUBE_PROXY_PROFILE_GROUP_MAX_LONG_RUNNING` | Long-running requests all worker pods together may have open. Default `32`. |

One more names the platform namespace, for the log read rule: `KUBE_DEFAULT_NAMESPACE`, the
variable the broker reads it from, which the operator sets to the agent's namespace. A worker's
read of the `log` subresource of `pods` is refused in the namespace of its own ServiceAccount (the profile
namespace) and in the platform namespace, as the broker refuses a worker's `kubectl logs` there.
A log read in another namespace passes, and so does every other read. With the variable unset,
blank or not a namespace name, the gate cannot name the platform namespace: it starts, logs a
warning once, and refuses every worker log read.

One more turns on the tier permission rule: `KUBE_PROXY_TIER_PERMISSIONS_FILE` names the
operator's `tier-permissions.json`, the Tier resources' read rules (`taskgate/tierrule.go`). A
request from a worker whose tier the file lists passes only if one of the tier's rules covers its
verb, API group, resource and, where the rule names objects, its object; a tier rendered deny-all
refuses every request. A tier the file doesn't list is unchanged. The file is checked every second.
A missing file narrows no tier. One that can't be read or parsed keeps the table last loaded, and
with none loaded yet every worker request is refused. The file is read strictly, as the broker reads
it: valid UTF-8, the operator's keys spelled exactly and none repeated, each value of its type and
none null, nothing after the object.

The gate is off by default: with `CREDENTIAL_PROXY_PROFILE_IDENTITIES` unset, blank or `{}` (and no
identity file, below), the binary behaves as `k8s-api-proxy` does and reads none of the other nine, so a profile audience set
on its own adds no audience and a worker limit set on its own limits nobody. A malformed identity
map, key list, lifetime or worker limit stops the binary at startup, and so does an identity map that names a worker with the profile audience unset or blank:
the proxy would admit none of the workers it is asked to gate. The broker starts in that state,
because there the audience confers the role and a broker without it has no profile callers. An
identity map with no signing key starts, logs a warning once, and refuses every worker.

### The identity map from a file

`CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE` names a file holding the identity map, in the format
above. It lets the map change without restarting the proxy. When it is set:

- The file is the only source of the map. `CREDENTIAL_PROXY_PROFILE_IDENTITIES` is not read, even if
  it is set.
- The gate is on, whatever the file holds. The keys, the lifetime, the worker limits, the platform
  namespace and the tier permissions file are read as above. `CREDENTIAL_PROXY_PROFILE_AUDIENCE` is required, but its absence does not stop the binary,
  since that would take every agent's `kubectl` down over a configuration slip. The proxy starts and
  serves every other caller. It admits no worker, since there is no profile audience to present,
  and doesn't read the file. It logs an error, and reports the generation below as
  `unconfigured`.
- The file is checked every second and reloaded when it changes. The profile audience's callers
  follow it, so a ServiceAccount the reload adds is admitted on its next request, and one the reload
  drops is refused at authentication. Mount the file as a whole volume or directory, not with
  `subPath`: a `subPath` mount is never updated, so the proxy would keep the map it started with.
- A reload that drops a worker, or gives it another profile or tier, closes that worker's open
  long-running requests: watches, log follows, and `exec`, `attach`, `port-forward` and `proxy`
  sessions. A request from a dropped worker that was already past authentication is refused by the
  gate (`caller.task-credential`). It is never passed as a caller outside the map.
- A file that can't be read or parsed keeps the map last loaded, and so does a blank one: a map with
  no workers is written `{}`. With `CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256` set, so does a file
  whose hex SHA-256 is not that value, unless it only narrows the map loaded: every worker it names
  is already one, with the same profile and tier. The operator renders the value, from the map it
  wrote, only on a proxy in rollout fallback. There a file edited in place of the operator's can
  take workers away but never add one or change one, and an unbind still takes effect on the
  reload. Elsewhere the variable is unset and the proxy loads any valid map the file holds.
- A pinned replica that starts on a file other than its pin's has no map to narrow, so it refuses
  the file, unless the file names no worker at all. This happens when a map change's Secret write
  lands before the roll and a pod of the old ReplicaSet starts after it, with the old pin. That
  replica answers every profile worker with a 401, and admits none, until the roll replaces it or
  the file holds its pinned map again. A roll that stalls leaves it there. Other callers are served
  as usual.
- Each failure above is logged and counted
  in `kubeagents_kube_proxy_profile_gate_reload_failures_total`, once per distinct failure. A file
  that is missing or bad at startup leaves the gate on with no workers. The proxy never exits over
  the file.
- `kubeagents_kube_proxy_profile_gate_info{generation="<sha256>"}` is `1` for the map the gate runs
  with. The label is the hex SHA-256 of the file's bytes as last loaded, empty before any map has
  loaded, or `unconfigured` without the profile audience. A bad file never changes it, so a reader can tell which map every replica has loaded by
  comparing the label with the hash of what it wrote.

## Refusals

A refused request gets `403 Forbidden` with a fixed message (the tier rule's names the tier). The audit record carries one of four
reasons in `rejection_reason`, and the cause in `error`:

| Reason                    | Cause                                                                                                                                                                                                      |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `caller.task-credential`  | No credential, more than one, one that does not verify, one for another pod, profile or tier, or one that names no cluster; or a former worker a reload of the identity file took out of the map.          |
| `caller.task-target`      | A valid credential for this caller that names a different cluster from the one the request addresses.                                                                                                      |
| `caller.profile-log-read` | A read of a pod's `log` subresource in the profile namespace or the platform namespace, or one the gate cannot place.                                                                                      |
| `caller.tier-permissions` | A request the worker's tier's permissions don't cover (`KUBE_PROXY_TIER_PERMISSIONS_FILE`), every request of a tier rendered deny-all, or every worker request while the file exists but has never loaded. |

The credential is never logged. An admitted request logs `task credential admitted` at `INFO` with
the task id and the credential's `jti`.

## Developing

```bash
cd kube-proxy
go build ./... && go vet ./... && go test ./...
```

`taskgate`'s tests read the fixtures `a2a/taskcred` shares with the broker's verifier
(`a2a/taskcred/testdata/credential_proxy_fixtures.json`).

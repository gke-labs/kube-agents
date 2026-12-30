# drift-detector

Pulls GKE audit records from the Pub/Sub subscription
[`terraform/modules/drift-pubsub`](../../../terraform/modules/drift-pubsub/) provisions, parses
them, and turns out-of-band cluster changes into `gitops-drift` injects.
[`docs/designs/drift-detection.md`](../../../docs/designs/drift-detection.md) is the design; this
file is how to work on the code.

Kubernetes audit is not served by the Kubernetes API on GKE. The control plane is managed, so the
audit stream surfaces only in Cloud Logging, and a Log Router sink exports it to a topic. That is
why this is a Pub/Sub consumer and not an informer like its sibling
[`k8s-event-watcher`](../k8s-event-watcher/README.md).

## What ships today

Ingestion, classification, the `managedFields` join, and the inject: pull, parse, assign a tier,
forward the records that represent a real human change, enrich each with what the live object says
owns the fields, and post the result to the core-agent daemon — `session_kv_server.py`, the Session
KV server, which the sibling event watcher posts to under the same name — as a `gitops-drift` inject.
The binary ships in the platform-agent and credential-proxy images and the credential proxy's
entrypoint launches it, but only where an install has asked for it: see
[Deployed](#deployed) below.

The inject is off unless `--daemon-url` is set, and off is the default. With it off the detector
does everything else and stops at the `DRIFT` log line, which is how it ran before T4 and is what a
local run against a real subscription wants. With it on, each surviving record opens a session and
posts one payload into it — except one from a cluster outside the install's scope, which is held (the
rule is a few paragraphs below), and most that arrived late and the install's own release writes, which go to the daemon's digest route
with no session when the daemon advertises one ([The backlog](#the-backlog)); `logDriftEvent` still runs first either way, so the `DRIFT` line is
emitted whether or not a daemon is configured and whether or not the inject lands.

Two things about that are worth knowing before relying on it. A record whose inject fails is
**acked anyway and never redelivered** — the handler signature returns nothing, so there is no way
to tell the subscriber to nack, and the `INJECT FAILED` log line naming the `insert_id` (`BACKLOG POST FAILED` for a
backlog record, `TRIAGE GATE FAILED` or `TRIAGE GATE REFUSED` on [the triage gate](#the-triage-gate)) is the only remaining trace of the change. And because Pub/Sub delivers at least once while the subscriber acks
after the handler returns, redelivery is ordinary rather than exceptional: the detector remembers
the last few thousand `insertId`s it has injected and suppresses a repeat before opening a second
session, so one redelivered batch does not page a human twice for one change. That set is in memory
and per-process, which leaves one case uncovered: a non-graceful exit leaves its batch unacked, and
the next instance starts with an empty set. Those records were published before its first pull, so
they come back as backlog, and the daemon drops each one that already has a drift row. A late
`kubectl` write is the exception: it is carded, not digested, so it is injected again, as every
record is against a daemon without the digest route. (A late `kubectl` write to one of the
product's CRDs is digested when `--own-release` is set: [The install's own release](#the-installs-own-release).) A climbing `duplicate=`
count in the shutdown tally is a sign the ack deadline is too tight, not that the cluster is busy.
Climbing alongside `failed=` means something else — a record is marked seen before its send, so a
failed inject is not retried on redelivery either.

What the daemon does with the payload is
[`session_kv_server.py`](../../../agents/platform/scripts/session_kv_server.py)'s half: it routes on
`kind`, so a `gitops-drift` payload gets its own chat alert and its own triage card — addressed to
the agent for the cluster the change was made on, which the fan-in means is not necessarily the one
the detector runs in — instead of being rendered through the event watcher's path, where the field
defaults would describe it as a Pod. Drift is recorded as a `Warning` in the daemon's ledger — the
chat line names no severity — but billed to a daily ceiling
of its own rather than to the event watcher's, because one `kubectl apply` over a directory is one
human action and several audit entries: sharing the bucket let routine use of this signal cap-drop
the watcher's for the rest of the day. The two ceilings therefore add up, which is the cost of the
split; what it does not fix is the fan-out itself, since the detector coalesces nothing live. Most records
that arrive late, and the install's own release writes, are the exception: they are digested instead ([The backlog](#the-backlog)). A record
the ceiling refuses is lost rather than deferred: the daemon answers
`suppressed`, the detector has already marked the `insertId` as seen, and the intercepted-events
ledger row the daemon writes is the only place that change survives. `GET /v1/alert-quota` is where
a spent budget shows up.

The join has two credential sources and they are additive. `--in-cluster` or `--kubeconfig` gives it
the one directly reachable cluster; `--profiles-dir` gives it every cluster that has a Cluster
Agent profile, whichever project it is in, reached through
[`internal/clusterprofiles`](../../internal/clusterprofiles/) with one credential, not one per
cluster: in the agent pod, the credential proxy's, through its watcher routes; without a broker
configured, as on a local run, the pod's own Google identity. With neither set the join reaches nothing and every record naming a live
object comes out `unreachable`. The subscription carries whatever the install's sinks export, so any
cluster they cover that neither source reaches still comes out `unreachable`, and two shutdown lines name those
clusters, split by what became of their records.

What happens to an `unreachable` record then depends on whether the install's scope names its
cluster, which the detector reads as: does a Cluster Agent profile under `--profiles-dir` carry that
identity? The reconcile writes one for every cluster it onboards, so a cluster with no profile is
one the install excluded or never onboarded. Its records are outside the install's
scope: each is logged as a `DRIFT` line carrying `inject=held_out_of_scope`, counted `out_of_scope=`
on both the join and inject tallies, and not escalated, and the second shutdown line names the
cluster as one to profile, exclude, or fix the profile of. A record from a cluster a profile _does_ name but the join could not read
— every profile skipped at discovery for a missing grant, or a profile the reconcile wrote after
discovery ran, since discovery runs once — is inside the scope, and is forwarded `unreachable` and
injected as before; so is every record when the scope is unknown, because `--profiles-dir` was not
given or the directory cannot be read. A profile that named a cluster on an earlier read and does
not on this one — its `config.yaml` removed, unreadable, unparsable, truncated or stripped of its
identity block — keeps that identity for as long as a directory is at its path, and the keep is
logged by name once per streak: the scaffold copies the template config in and stamps the identity
after it, in place, so a read landing between the two must not hold a cluster that was onboarded a
second earlier. A profile that has never named a cluster here
leaves its cluster held as outside the scope, with a line naming the profile and why it reads as
nothing — a config unreadable, unparsable or incomplete, or a `cluster-` entry whose config is absent
or carries no identity block or which is a symlink leading nowhere; silent, besides hidden entries
and plain files, are only the reserved `platform` and `default` profiles and an entry without the
prefix that has no config, a config with no block, or is a symlink leading nowhere, the shapes the
read cannot tell from a non-cluster profile or an entry that was never one. The match is the exact triple: a profile naming the record's project and cluster
under another location — a zone written for a regional cluster, which the scaffold admits and
discovery then skips because the GKE API finds nothing there — names nothing a record carries, and
that cluster's records are held until the profile is corrected; the startup skip line says so, and a
looser match would make a same-named excluded cluster loud again. The scope is re-read from the
directory at most once a minute, when an `unreachable` record arrives, and never addresses a
cluster. Startup logs which mode the hold is in — the directory and how many cluster profiles it
names; cluster profiles found and none readable; none yet (a fresh install holds every record off
the joined clusters until the first reconcile tick); or unknown — because nothing later says so but
the hold lines themselves.

The split is deliberate on both sides. Each out-of-scope card is thin by construction — no owners,
no lookup error — and spends a unit of the fleet-wide daily drift budget that the profiled clusters
then do not have, and past the ceiling the daemon suppresses silently. But a cluster the install
meant to reach must stay loud: holding its records would turn the missing grant described under
[Deployed](#deployed) into a detector that looks healthy and reports nothing, where the thin cards are
the symptom an operator acts on. The size of the join is not the test, because a deployed detector
always joins its own cluster and so always has one; what separates a scope boundary from a
misconfiguration is whether a profile names the cluster.

## Running it

```bash
go run ./k8s-operator/cmd/drift-detector --project "$PROJECT_ID"
```

With escalation on, which is off unless you ask for it:

```bash
# The token is passed by the *name* of the variable holding it, never by value:
# a flag is visible in the process table and in this binary's own startup line.
export SESSION_KV_API_KEY=$(kubectl get secret platform-agent-secrets \
  -n kubeagents-system -o jsonpath='{.data.SESSION_KV_API_KEY}' | base64 --decode)

go run ./k8s-operator/cmd/drift-detector \
  --project "$PROJECT_ID" \
  --kubeconfig "$HOME/.kube/config" \
  --cluster-name "$CLUSTER_NAME" \
  --cluster-location "$CLUSTER_LOCATION" \
  --daemon-url http://127.0.0.1:8699 \
  --token-env SESSION_KV_API_KEY \
  --owner drift-detector
```

`--kubeconfig` rather than `--in-cluster` because this is a `go run` on a workstation:
`--in-cluster` reads the ServiceAccount token a Pod is given and finds nothing outside one. Swap it
back for a run inside the agent Pod.

`--cluster-name` and `--cluster-location` are not optional here: `--in-cluster` and `--kubeconfig`
each give the join one cluster's credentials, and with `--project` these two are what name the
cluster those credentials reach. Omit either and startup refuses the flags rather than joining
against the wrong cluster.

Startup also tries to confirm that the credentials reach the cluster the flags name. With
`--in-cluster` it asks the metadata server for the node's project and cluster attributes. Inside the
gateway Pod that path is closed (the Pod holds no Google identity and its NetworkPolicy does not open
the metadata server), so the probe times out, the detector logs that the cluster is taken on trust,
and the join runs on the operator's triple. A kubeconfig run still confirms it from the context name.

**The daemon is loopback-only**, and that decides where this binary can run. `docker-entrypoint.sh`
starts it with `--host 127.0.0.1 --port 8699`, so `--daemon-url` has nothing to point at from
outside the agent Pod's network namespace. For a local run against a real install, forward the port
first — `kubectl port-forward -n kubeagents-system <agent-pod> 8699:8699`, which only works where the
install does not sandbox the pod. A deployed detector does not need the forward because it is
already inside that namespace, which is what the next section is about.

### Deployed

The detector runs where the daemon is: as a peer process inside the `agent-api-auth` sidecar of the
gateway pod, alongside the API authenticator and the event watcher. Not alongside Envoy or the
credential runtime — those moved to the credential pod, and `CREDENTIAL_PROXY_ROLE=api-proxy` is
what tells the shared entrypoint not to start them here. It is not a container of its own, and the
reason is not the paragraph above: containers in a Pod share one network namespace, so a sidecar
container beside this one would reach the loopback daemon exactly as this process does. What rules
it out is the wiring it would have to duplicate. A container of its own needs its own copy of the
`platform-agent-data-vol` mount and of the `SESSION_KV_API_KEY` reference the `agent-api-auth`
sidecar already carries, and it loses the supervision below — the backoff and the short-exit ALERT,
neither of which the kubelet's CrashLoopBackOff reproduces. It would not need a new image: the
binary is in both images already, as the build bullet below says.

Three pieces put it there — the same three that put the event watcher there, treating it slightly
differently at each:

- [`deploy/docker/Dockerfile`](../../../deploy/docker/Dockerfile) builds it in the
  `watcher-builder` stage and copies it into `agent-base` and into the credential proxy's
  `proxy-tools` stage, so it is in the platform agent and the credential proxy. No new image and
  no entry in `images.json`.
- [`deploy/shared/start-services.sh`](../../../deploy/shared/start-services.sh) supervises it,
  retried in place on the watcher's backoff curve so that a detector that cannot start never takes
  the credential path down with it. Before the first launch it waits for the Session KV server to
  start listening, which the watcher's launcher does not do: this sidecar is a native sidecar, so
  it starts before the container the daemon runs in, and the detector's startup check against the
  daemon is fatal by design. Without the wait it exits on connection-refused two or three times on
  every cold start, and the third short exit prints an ALERT saying out-of-band changes are not
  being detected when nothing is wrong yet. The watcher needs no equivalent because it negotiates
  with the daemon per request rather than at startup.
- The operator writes the `DRIFT_DETECTOR_*` environment into that sidecar and the entrypoint turns
  all but the memory limit into the flags above; the detector reads that one itself. Three of the eight come from `spec.harness.driftDetector` — the switch,
  the subscription and the GitOps manager list; the project, location and cluster name come from
  `spec.harness` itself, because this sidecar does not get the `GKE_*` triple the agent container
  has; the release (`DRIFT_DETECTOR_OWN_RELEASE`) comes from the Helm annotations on the
  `PlatformAgent`, and is empty when the CR carries none; the memory limit
  (`DRIFT_DETECTOR_MEMORY_LIMIT_BYTES`) is the container's `limits.memory` through the Downward API.
  Only the switch is written on every reconcile. The other seven appear when it is on, so that
  an install that will never run the detector does not carry the harness triple twice under a
  second set of names.
- The switch is written `false` when `enabled: true` is set but `spec.harness` lacks its
  `projectId`, `location` or `clusterName`, or gives the project as a number: the detector would
  exit on every start. The operator then writes a `DriftDetectorNotStarted` Warning Event on the
  `PlatformAgent` naming the fields to fix (`kubectl describe platformagent <name>`), because the
  entrypoint's disabled branch is silent for the ordinary off state and cannot tell the two apart.
- At startup the detector sets the Go runtime's soft memory limit to a quarter of
  `DRIFT_DETECTOR_MEMORY_LIMIT_BYTES`. The event watcher takes half of the same limit, and the API
  authenticator and the audit-report store listener share the remaining quarter. An explicit
  `GOMEMLIMIT` takes precedence, and an absent or unparseable value leaves the runtime default, with
  one log line saying which applied. The detector's working set is tens of megabytes, so this is a
  guard rather than a budget.
- `DRIFT_DETECTOR_LOG_DROPPED` is the one the operator does not write. The entrypoint reads it and
  turns it into `--log-dropped`; an install that wants it sets it under `spec.deployment.env`,
  which reaches this sidecar through `mergeCredentialProxyEnv` — a denylist, so a name the
  operator reserves nowhere passes through. The eight above are all reserved there, because the
  operator appends each after that merge and a duplicate would stall the apply; adding this one
  beside them for symmetry is what would quietly cut the route.

**The field is off unless something turns it on, where the watcher is on unless something switches
it off** — but through `install.sh` both end up on, because the installer sets this field by
default. `spec.harness.driftDetector.enabled` defaults to `false`, and the chart's
`platformAgent.harness.driftDetector.enabled` leaves the field out altogether until it is set. The
reason is the subscription: it exists only where
[`terraform/modules/drift-pubsub`](../../../terraform/modules/drift-pubsub/) was applied. The
subscription is not checked at startup, so a detector started without one does not fail loudly: it
comes up, retries a pull that will never succeed, and reports nothing. After `--first-pull-deadline`
(ten minutes) without one successful pull it exits with status 69, which the supervisor counts as a
failed start however long the run was, so the third such exit prints the ALERT. That is a log line,
not a failing probe: the pod stays Ready, which is why the default has to be off rather than merely
documented. A pull that succeeds and returns nothing is a success, so a subscription that exists but
that no sink feeds — a sink not wired, or a filter that matches nothing — is not caught by the
deadline; only the idle line every interval says so. The subscription has to exist before the field is set, and
[`terraform/examples/full-install`](../../../terraform/examples/full-install/README.md#drift-audit-log-ingress)
enforces that ordering rather than leaving it to you: `enable_drift_pubsub = true` instantiates the
module, `enable_drift_detector = true` writes the field, and a precondition refuses an apply asking
for the second without the first. Both come from one `ENABLE_DRIFT_DETECTOR` key through the
installer front doors, which defaults to `true`, so a front-door install gets the pair without
asking; `ENABLE_DRIFT_DETECTOR=false` in `install.env` is the opt-out. An install that does not use
the composition applies the module itself and sets the field by hand, in that order.

Enabling it is necessary and not sufficient: the operator also requires `spec.harness.projectId`,
`.location` and `.clusterName`, because `--cluster-name` is checked at startup against the cluster
the pod's credentials actually reach and a disagreement stops the process. A half-filled harness
leaves the detector off rather than looping.

Two flags reach `spec.harness.driftDetector`, `subscription` and `gitopsManagers`, and
`--log-dropped` reaches the CR a layer out through `spec.deployment.env`; `--own-release` is read
from the CR's Helm annotations; `--in-cluster` and `--profiles-dir` are always on, so a deployed detector
joins its own cluster and every Cluster Agent profile, whichever project it names, without being asked.
`--automation-principals` and `--human-domains` are not set by anything: the entrypoint never passes
them, and no CR field or environment variable reaches them. A deployed detector therefore runs with
both empty: every `*.gserviceaccount.com` account is still `automation` and every `system:` principal
`system` (see [Classification](#classification)), no further automation principal can be named, and
any principal carrying a domain counts as `human`. Only a detector run by hand sets them. Of the other
flags, the entrypoint fixes `--daemon-url`, `--token-env` and `--owner`, and the rest stay at their
defaults.

Inside the agent pod the detector reaches Pub/Sub through the credential proxy (`WATCHER_BROKER_URL`
and `WATCHER_BROKER_TOKEN_FILE`, set by the operator; the broker relays the four calls on the one
configured subscription, and fleet reads the same way as the event watcher's). The broker relays a
pull's answer up to 16 MiB (`PUBSUB_RELAY_MAX_RESPONSE_BYTES` in
`agents/platform/scripts/credential_proxy.py`) and answers 502 with the code `UPSTREAM_UNRELAYABLE`
beyond that, and a batch of audit entries can be larger: every refused pull halves the window the
next one asks for, down to one message, which always fits. The window goes back to `--max-messages`
on an empty pull once a hold has passed since the refusal: the subscription's ack deadline, as read
at startup, plus the longest retry backoff Pub/Sub allows (the API ceilings on both when the
deadline could not be read). The hold is time-keyed because an empty pull proves nothing sooner:
Pub/Sub holds the refused batch for its lease and then its retry backoff, the pulls in between
deliver whatever arrived meanwhile, and a window restored on one of them would ask for the same
oversize batch again when it is redelivered, at every deadline. On a profile cluster the join's
read goes through the same broker, which relays a named read only for the kinds in its table
(`WATCHER_NAMED_READS` in `agents/platform/scripts/watcher_policy.py`): built-in declarative kinds and
the six GitOps sync objects the agent can read itself, never a Secret. A named Pod is relayed only as its
[owner projection](../../../docs/site/src/content/docs/reference/credential-isolation.md#request-paths),
for the event watcher, so the join's full read of a Pod is refused under
`kubernetes.watcher.accept`. A Pod record, like a record of a kind outside the table,
comes out `failed`, with the broker's rule in the lookup error, and so without the `reconciled`
judgement: a GitOps-managed object of an unlisted kind (a Flux HelmRelease, say) is reported without
"since reconciled by" even when its controller has already put it back. The credential behind
those calls is then the broker's, which needs `roles/pubsub.subscriber` on the subscription; with
neither variable set, Application Default Credentials need it — the Workload Identity the
`drift-pubsub` module grants it to. Add `roles/pubsub.viewer`
for the startup ack-deadline check described under
[Before changing it](#before-changing-it): subscriber does
not carry `subscriptions.get`. The module grants both, so this is a note for a
hand-made subscription or a local run, where the check is skipped with a log line rather than
failing the process.

The join needs Kubernetes permissions on top of that, and they are not the same grant. With
`--in-cluster` the Pod's ServiceAccount has to be able to `get` every resource a human might change
— a cluster-wide `get` on `*` is the honest shape of it, since the audit stream names arbitrary
groups including CRDs. A resource it cannot read comes out `failed` with the RBAC error on the
line, not silently unenriched.

`--profiles-dir` needs two more grants, and they attach to a **Google** identity rather than to
the pod's ServiceAccount, because that is what a profile cluster is reached as: the credential
proxy's, in the agent pod, and the pod's own only without a broker. Addressing the
cluster at all takes `container.clusters.get` — `roles/container.viewer` is the usual shape — in
every project a profile names, which is the scope grant that let the reconcile write the profile
there. Without the grant every profile in that project is skipped at startup with
`asking the GKE API where … is: 403` and the detector joins nothing it did not already reach — with
one exception, and it is the cluster that matters most on a single-cluster install: the profile for
the cluster `--in-cluster`/`--kubeconfig` already reaches is declined before it is addressed, so
that cluster is still joined, through a credential that needs no Google grant at all. The skipped
clusters' records still come out `unreachable` and are still injected, thin: their profiles name
them, so they are inside the scope and the hold above does not apply, and the thin cards are how the
missing grant shows up in chat.
Reading the objects then takes the same cluster-wide `get` as above, bound to that Google identity
on every cluster in the fleet (through the broker, for the kinds its watcher route reads). A record
about a Secret comes out `failed` on every profile cluster whatever its RBAC: the broker's watcher
route never reads a Secret (`kubernetes.watcher.secrets`), so that refusal is the broker's policy,
and no grant on the cluster lifts it. A cluster where only the second is missing still starts: its records
come out `failed` with the RBAC error, which is the difference between a cluster that was not
addressed and one that was and refused.

| Flag                      | Default                          | Notes                                                                                                                                                                                                                                                                                                                                                                                                              |
| ------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `--project`               | —                                | Required. The project holding the subscription. With `--in-cluster` or `--kubeconfig` it must be the project **ID**, not the project number: a Pub/Sub path accepts either, but the join matches this against each record's `project_id` for the directly reached cluster, so a number matches nothing, and is refused at startup. On `--profiles-dir` alone it names only the subscription and either form works. |
| `--subscription`          | `platform-agent-drift-audit-sub` | A bare id, or the module's fully qualified `subscription_id` output. Both work.                                                                                                                                                                                                                                                                                                                                    |
| `--max-messages`          | `100`                            | Most messages per pull, 1 to 1000. The ceiling of a window that halves when the broker refuses a pull's answer as oversize and returns to the ceiling on an empty pull once the refused batch has had time to be redelivered.                                                                                                                                                                                      |
| `--automation-principals` | empty                            | Comma-separated principals to treat as automation. Applies to every cluster the subscription carries. Not passed by the deployed entrypoint, so empty on every install; only a hand run sets it.                                                                                                                                                                                                                   |
| `--human-domains`         | empty                            | Comma-separated domains whose accounts are human. Matched exactly, so subdomains are listed separately. Empty means any principal carrying a domain. Not passed by the deployed entrypoint, so empty on every install; only a hand run sets it.                                                                                                                                                                    |
| `--log-dropped`           | `false`                          | A log line per filtered record. On a live cluster that is nearly the whole stream.                                                                                                                                                                                                                                                                                                                                 |
| `--in-cluster`            | `false`                          | Read live objects with the Pod's own ServiceAccount. Mutually exclusive with `--kubeconfig`.                                                                                                                                                                                                                                                                                                                       |
| `--kubeconfig`            | empty                            | Read live objects through this kubeconfig. Mutually exclusive with `--in-cluster`; with no `--profiles-dir` either, the join is disabled.                                                                                                                                                                                                                                                                          |
| `--cluster-name`          | empty                            | The GKE cluster those credentials reach. Required with either of the two above, and an error without them. Checked at startup against the cluster they actually reach; a disagreement stops the process.                                                                                                                                                                                                           |
| `--cluster-location`      | empty                            | That cluster's region or zone. Required with `--cluster-name`: a name is unique only within a project and location.                                                                                                                                                                                                                                                                                                |
| `--profiles-dir`          | empty                            | Hermes profiles directory, normally `/opt/data/profiles`. Every Cluster Agent profile becomes a joinable cluster, whichever project its cluster is in, and the set of profiles is the install's scope for the `unreachable` hold. Combines with the two above; a profile naming the cluster they already reach is dropped in favour of them.                                                                       |
| `--gitops-managers`       | empty                            | Comma-separated `managedFields` managers that are the GitOps controller. Matched exactly, and only on writes to the object rather than through a subresource, in a second later than the audited change. Empty means no reconciliation claim is made.                                                                                                                                                              |
| `--own-release`           | empty                            | The Helm release this install was made by, as `<namespace>/<name>`. Its own writes on the directly reached cluster go to the digest instead of a card ([The install's own release](#the-installs-own-release)). Requires `--in-cluster` or `--kubeconfig`. Empty turns the rule off.                                                                                                                               |
| `--batch-join-budget`     | `30s`                            | Longest one batch may spend on lookups; 1ns to 5m. Startup warns if it exceeds half the subscription's real ack deadline.                                                                                                                                                                                                                                                                                          |
| `--first-pull-deadline`   | `10m`                            | Longest the detector runs without one successful pull before it exits with status 69, which the entrypoint counts as a failed start. A pull that returns nothing counts as success. `0` turns it off.                                                                                                                                                                                                              |
| `--daemon-url`            | empty                            | Core-agent daemon to post the `gitops-drift` inject to, without a trailing slash, query or fragment. Probed at startup and refused if it does not understand the kind. Empty disables the inject: records are still classified, joined and logged, and nothing is escalated.                                                                                                                                       |
| `--token-env`             | empty                            | **Name** of the environment variable holding the daemon's bearer token, not the token. Required with `--daemon-url`, and an error without it — a flag value is visible in the process table.                                                                                                                                                                                                                       |
| `--owner`                 | empty                            | `X-Asserted-Caller` for the session the inject opens. Sent, but not read: nothing in the daemon looks at the header today, and `POST /sessions` is guarded by the bearer token alone and stamps its own metadata. Set it anyway, so the value is on the wire before anything starts checking it.                                                                                                                   |

## Classification

Four tiers. `system` is a `system:` prefix; `automation` is any `*.gserviceaccount.com` account or
a principal named in `--automation-principals`; `human` is a positive test — the principal carries a
domain, and one of `--human-domains` when that is set; `unattributed` is everything else.

The CUJ 3 task breakdown ([#467](https://github.com/gke-labs/kube-agents/pull/467)) specifies three
of those. It drops `system:`, drops an allowlist, and calls the residual human.
Over 24 hours of live audit logs across three projects, that residual was 1230 calls and every one
was a machine: 1110 from `kubelet-nodepool-bootstrap`, which carries neither the prefix nor the
service-account suffix, and 120 unauthenticated requests with an empty principal. Public GKE
endpoints get crawled, and a rejected probe from Googlebot, Baiduspider, Amazonbot or any of the
others is an audit entry with a mutating `methodName`. An allowlist cannot close that, because it has to
anticipate every identity GKE invents. A positive human test plus a tier for the leftovers makes an
unknown principal loud rather than wrong, and the unattributed principals are logged by name so
there is something to write the next rule from.

The service-account match is the whole `.gserviceaccount.com` domain. The Google-managed accounts —
`<number>-compute@developer`, `@cloudbuild`, `@appspot`, `@cloudservices` — carry no `iam` label, so
matching `.iam.gserviceaccount.com` alone would send a Cloud Build pipeline to the human tier.

**Domains are folded, usernames are not.** Both domain tests — the service-account suffix and
`--human-domains` — are case-insensitive, because DNS is, and an unfolded suffix sends
`deployer@proj.iam.GSERVICEACCOUNT.COM` to the human tier on the strength of its `@`.
`--automation-principals` matches the whole principal and is deliberately exact: a Kubernetes
username is case-sensitive by specification.

`--human-domains` matches the exact domain rather than its subtree, so `example.com` does not cover
`ada@corp.example.com` and an organisation using subdomains lists them. Widening it would widen what
the detector reports as somebody's drift, and no fleet measured here spreads its accounts that way;
the misses are not silent either, since an unmatched principal lands in `unattributed` and is logged
by name. A leading `@` or `.` on a configured value is stripped before matching, so `.example.com` —
the conventional way to write a domain elsewhere, and therefore what an operator reaches for — is
the same configuration as `example.com` rather than one that quietly matches nothing at all.

**Two identities this cannot see through**, both of which fail closed — a real change classified as
a machine and dropped, rather than a false report. A person acting through a ServiceAccount token
arrives as `system:serviceaccount:<ns>:<name>`, indistinguishable in the audit record from the
controller that normally holds it. A person acting through an impersonated GCP service account
arrives as that account. Neither leaves an `unattributed` entry, so neither is visible in the
shutdown report the way a missing rule is. Separating them would need the user agent or
`serviceAccountDelegationInfo`, and the classifier consults neither — the user agent is parsed and
printed on the drift line, just never classified on. `serviceAccountDelegationInfo` is not the way
in it looks either: it is absent from every `k8s_cluster` audit record across seven days on three
projects, which leaves the user agent as the only lead. Worth knowing before reading a quiet human count
as an empty cluster.

**A mutating verb is not a mutating call.** `kubectl exec` is audited as
`io.k8s.core.v1.pods.exec.create` — which contains `create`, so it matches the sink's
`create|patch|update|delete` filter — and it names a real object (`.../pods/<name>/exec`), so the
parser's "named no object" drop does not catch it either. Left alone, a person exec-ing into a pod
is classified `human`, succeeds, and is reported as a change they never made. This is measured, not
theoretical: `pods.exec.create` is present in the Admin Activity log on a live project.
`nonDeclarativeSubresources` drops the six that arrive this way — `exec`, `attach`, `portforward`
and `proxy` (pod session subresources), `ephemeralcontainers` (`kubectl debug`) and `token`
(`kubectl create token`) — after classification, counted as `non_declarative` so the drop is
visible rather than silent. `ephemeralcontainers` is the one that really does mutate the stored
object, and it is still not drift: the Git-side object is the Deployment that owns the pod, which
is unchanged, so there is nothing to revert or codify. Subject access reviews get to the same place
by another route — they name no object, so the parser already discards them. `status`, `scale` and
`eviction` are deliberately not in the set: the first two are real declarative writes, and
`eviction` can destroy a Git-side object where the six above cannot. Evicting a Deployment-owned
pod changes nothing in Git, but evicting a pod applied from a manifest of its own removes the
object Git declares, and a subresource name cannot tell the two apart — only the live object's
owner references can. The join below reads `managedFields` and not `ownerReferences`, so it does not
close this: a `kubectl drain` still produces a line per pod.

A server-side dry run is the same category and is **not** handled. No `dryRun` marker appeared in
seven days of Admin Activity logs across three projects, which leaves it open whether GKE surfaces
one at all — so a dry-run write by a person would currently be reported as drift, and the first
step on it is establishing what the payload looks like rather than writing a rule for a shape
nobody has seen.

**Coordination objects are not drift.** Tools such as `scripts/live_test_lease.py`
([`docs/designs/live-test-lease.md`](../../../docs/designs/live-test-lease.md)) create and update the
`live-test-lease` ConfigMap in `kubeagents-system` under a contributor's own credential during live
testing. Even though the principal is human and the call mutates cluster state, the object is an
ephemeral developer mutex and not part of the cluster's declared GitOps state. `isCoordinationResource`
drops writes to the `live-test-lease` ConfigMap, counting them as `non_declarative` so they are not
flagged as out-of-band drift or offered for reversion.

**A failed call is not drift.** The audit log records attempts: writes rejected by RBAC, refused by
admission, or aborted after losing an optimistic-concurrency race. A 24-hour query for failed
mutating calls on one project returned its full 5000-row limit — a floor, not a total — with 4793 of
those status 10. (That 5000 and the 10,000 below are two different ceilings because the two queries
passed different `--limit` values, not because either number is a typo; both are floors.) Those
particular records are `system:` tier and the tier filter would drop them
anyway; the outcome filter earns its place on the human side, where 46 of the 879 human calls
measured over 30 days failed (5.2%), `PERMISSION_DENIED` among them. A change someone was stopped
from making is the clearest case of something that is not drift. `AuditRecord.Succeeded` gates the
forward, and classification still happens first: a cluster whose human changes are all being denied
has to look different from one with no human changes.

**On the tier ratios the breakdown predicts.** It expects roughly 78% system, 20% automation and 1%
human (its own rounding; the three do not sum to 100). Measured post-exclusion over a 15-minute
window on each of three projects — short enough that no query hit the 10,000-row cap, so these are
complete counts and not floors — the split is 97.4–98.5% system and 1.5–2.4% automation, with
`system:cluster-autoscaler` alone accounting for 48–62% of the whole post-exclusion stream. Humans
do not appear in those windows at all; a 30-day query found 879 human calls across the same three
projects, about 29 a day, from six principals. Six of one project's 3046 records fell to
`unattributed` — principals carrying neither a `system:` prefix, a service-account domain, nor an
`@` at all.

**Volume is per-project, and the row cap makes it easy to get wrong.** Every 24-hour volume query
here came back with exactly 10,000 rows, which is that query's cap rather than an answer. Counted
over windows short enough to avoid it, the post-exclusion stream ran 1 to 10 calls a second —
roughly 100k to 840k a day — and two windows twelve minutes apart on one project differed by 30%.
`drift-pubsub` measured 0.7 a second on a quieter two-cluster project. Take the order of magnitude
rather than the figure. The unfiltered stream hit the cap inside 15 minutes on all three projects,
so it is at least 11 a second, and the sink filter is what stands between the two. That range is
also why the progress line has a time bound as well as a record count: 10,000 records is seventeen
minutes at the top of it and close to four hours at the bottom.

The progress line covers a cluster nobody is changing; it cannot cover a subscription delivering
nothing, because it is emitted from the filter and a record that never arrives never reaches it. An
empty pull is not an error either, so a sink whose filter stopped matching produces no output of any
kind. `subscriber.Run` therefore reports an idle line on the same fifteen-minute bound, carrying the
running totals — zeroes since start-up mean the pipeline was never wired up, non-zero ones mean it
worked and has gone quiet. Between the two, the pod logs something every fifteen minutes in every
state it can be in.

The absolute human number is close to the spike's estimate of seven a day per cluster; the
denominator differs by orders of magnitude, which is what makes the filter worth building. Human
traffic is bursty, so a day with none is ordinary and says nothing about whether the human rule
still works — which is why `TierCounts.String` always prints every tier, including the zeroes.

Eight of the nine fixtures in `testdata/` are captured from live Cloud Audit Logs. Identifiers are
substituted, and a `request` or `response` body that ran long is replaced with a stub marked
`_trimmed`; nothing else is edited. `"authenticationInfo": {}` is the shape that justifies the
fourth tier. The ninth, `human_exec.json`, is **derived** rather than captured: the live query
established that `pods.exec.create` reaches the Admin Activity log but did not yield an entry that
could be shipped, so the method, permission and `resourceName` of a captured envelope were replaced
with the exec form. It is the only fixture that exercises a `resourceName` carrying a subresource,
which is what the subresource rule turns on, so replacing it with a real capture is worth doing.

## The join

Classification says a person changed something. The join says what, by fetching the live object and
decoding `metadata.managedFields` — the API server's record of which field manager owns which field.
One `GET` per forwarded record, which the tier filter has already cut to roughly ten a day per
project: the 879 human calls above are 29 a day across all three, and the outcome and
non-declarative filters take a further slice off that before the join sees anything.

`ResourceRef` already carries the group, version and plural resource, so the lookup goes straight to
a dynamic client with no RESTMapper: `resourcename.go` keeps the audit log's plural rather than
converting to a Kind precisely so that this stays a struct copy. The subresource is deliberately not
requested. A write to `status` changes the parent object, whose `managedFields` carries the status
claim as an entry of its own, so fetching the parent gets both; asking for the subresource returns a
body with no `managedFields` at all.

**Which cluster serves a record is decided on the full `project/location/cluster` triple**, not on
the cluster name. The join holds a map keyed on that triple, and a record is routed by the triple it
carries in `resource.labels` — the control plane's own account of which cluster served the call.
Keying on the name alone would read `prod/deployments/api` from `europe-west1`'s `prod` when the
audited change happened on `us-central1`'s, and that lookup does not fail: it returns a real object
and reports its ownership as though it were the audited one. The same reasoning drives
`targetCluster.identity` in `k8s-event-watcher`. A record whose triple is incomplete is refused
before the lookup rather than left to miss on its own, so a partially labelled record can never be
served by a cluster that happens to share the parts it does carry.

**Two sources fill that map, and the direct one wins an overlap.** `--profiles-dir` contributes one
entry per Cluster Agent profile; `--in-cluster`/`--kubeconfig` contributes the cluster the process
itself can reach. They overlap on every install, because reconcile gives the management cluster a
profile like any other cluster, and the direct credential is kept: it reaches
`kubernetes.default.svc` as the pod's Kubernetes service account and never leaves the cluster, where
a profile authenticates as a Google identity against the control-plane endpoint (the broker's,
from the broker's egress, in the agent pod; the pod's without a broker), which IAM without
`roles/container.viewer` or a master authorized network can refuse. That profile is declined
during the scan rather than dropped after it, because addressing it is not free: it costs a GKE
describe for a getter that is discarded, and on an install without
`container.clusters.get` the describe fails and the profile is reported as skipped — telling an
operator that a cluster this detector enriches normally will not be joined. The absorbed cluster is
named at startup, and separately from the skip count, so a profile count that does not match the
cluster count has its explanation in the same place as the counts without inflating the number that
reads as lost coverage.

**A profile for a cluster in another project is registered, not dropped.** `--project` names the
project holding the subscription, and which projects' records reach that subscription is decided by
the sinks feeding it, not by the flag; a record naming a cluster elsewhere — which the Platform Agent
writes a profile for, since an install's scope can span projects — can be joined only through that
profile. Addressing it costs a GKE describe in its own project, answered by the same scope grant that
let the reconcile write the profile, so a describe that fails there names a real gap: the profile is
skipped and reported with the API's answer like any other.

Profile discovery follows `internal/clusterprofiles`' failure policy, which the watcher shares at boot: a
`--profiles-dir` that was given and is not there is fatal, because discovery runs once and a restart
fixes it, and so is a credential proxy that cannot be reached or answers with an error about itself
(no credential yet, its hop to Google failed, or it refused this process's own token), for the same
reason. A Google error it relays for one cluster, a 5xx included, is that cluster's and is skipped; an unreadable one degrades to a
log line; and a single bad profile is skipped so one
unparseable `config.yaml` cannot cost the whole fleet. A profile whose dynamic client will not build
is skipped on the same grounds. Every skip is logged by profile name and counted, and the count is
reported at startup — a fan-in that silently reached six of seven clusters otherwise looks exactly
like a fleet of six.

The unreadable directory is the exception to that counting, and it is carried separately rather than
added to the total: the number of clusters behind a directory nobody can open is unknown, so calling
it one skipped profile would understate it. It is tracked at all so that the line naming why the
join has no clusters can tell it from an empty directory: both end the scan with no clusters and
nothing skipped, and reporting the first as the second sends an operator whose mount is broken, or
whose `fsGroup` is wrong, to wait on `cluster-agent-reconcile` for profiles it has already written.
Discovery runs once, so that line is the whole account of why the fan-in is off for the life of the
pod.

**Startup checks the direct cluster's triple against the cluster its credentials actually reach, and
refuses to run if they disagree.** The triple decides which records that cluster serves; the
credentials decide where it reads them from, and nothing else connects the two. A Pod in `us-east4`
started from the `us-central1` manifest, or a local run against the wrong `kubectl` context, would
otherwise pass every flag check and enrich one cluster's records from the other's objects — the
failure the triple exists to prevent, reached from the other end. It is the one startup check that
stops the process rather than logging, because it is the only one whose failure produces confident
wrong output: every lookup succeeds, so no outcome is counted `failed` or `unreachable` and the
shutdown counts read healthy. Where the ack-deadline check costs redelivery, this one costs
correctness.

The two credential modes are checked from different evidence. `--in-cluster` reads the node's
`cluster-name` and `cluster-location` metadata attributes, which is exact — the Pod reads its own
cluster, and that needs no IAM grant. `--kubeconfig` has no such channel, so the check parses the
`gke_<project>_<location>_<cluster>` context name `gcloud container clusters get-credentials`
writes. Either source failing is "not established", never "mismatch": a kind cluster publishes no
GKE attributes and a renamed or hand-written context parses as nothing, and both log a line saying
the identity went unverified and carry on, because refusing there would break the local runs
`--kubeconfig` exists for.

The profile clusters are not checked this way and need not be: a profile's identity is read from the
same `cluster_identity` that addressed its endpoint, so there are not two claims to disagree. The
flags are the only place a human states which cluster a credential reaches. The check runs before
the profile scan, so a run with both sources configured still refuses on a mismatch without first
minting a token per profile.

Six outcomes, all of them counted in the shutdown line. The table lists them by how a reader meets
them, not in the order `join` decides them — and one of those decisions is worth knowing on its own:
the `no_object` test runs before the cluster lookup, so a delete is `no_object` whether or not the
join has a cluster to read. "The join is off" therefore does not mean "everything is `unreachable`".

`unreachable` is the one whose count stopped being self-explanatory when the fan-in landed. With one
cluster the missing set was inferable — everything else in the project — and with a fan-in it is
not, so the shutdown report names each unreachable cluster with a count, on one of two lines: the
clusters whose records went out thin — a profile names them and the run could not join them, the
scope was unknown, or the record was a redelivery already sent — and the clusters no readable
profile names, whose records were held. Each list is capped at `maxUnreachableClusters` with the
rest collected under a label. Not every entry is a misconfiguration: a project holding a cluster
nobody intends to onboard sits on the second line every run, and the detector cannot tell that from
one whose profile failed to write.

| Outcome           | Means                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `enriched`        | The object was read and `owners=` carries its field ownership.                                                                                                                                                                                                                                                                                                                                                                                                   |
| `no_object`       | Nothing to fetch: a delete, or a create whose name the API server had not assigned when audited.                                                                                                                                                                                                                                                                                                                                                                 |
| `gone`            | The cluster served the path and answered `NotFound`. The object existed when the call was audited and does not now.                                                                                                                                                                                                                                                                                                                                              |
| `unreachable`     | The record names a live object this process cannot read: a cluster the join has no client for, or any cluster at all when neither source is configured. The shutdown lines name them. When no readable Cluster Agent profile names the cluster the record is outside the install's scope and is logged (`inject=held_out_of_scope`) and not escalated; when one does, or the scope is unknown, it is forwarded and injected as any other outcome.                |
| `failed`          | Any other lookup error: RBAC, a network fault, a timeout, an API group or version the cluster does not serve, or a kind the credential proxy does not read for a profile cluster (`SECURITY_POLICY_BLOCKED (kubernetes.watcher.kind)`, or `kubernetes.watcher.accept` for a Pod). Also a lookup not attempted because a slow one benched its cluster, counted `benched=` rather than `failed=` on the shutdown line ([Before changing it](#before-changing-it)). |
| `skipped_backlog` | A backlog record the join did not look up, because the daemon takes the digest route and nothing reads its ownership ([The backlog](#the-backlog)). Decided after the delete test and the cluster lookup, so a backlog delete is still `no_object` and a backlog record from an unread cluster is still `unreachable`.                                                                                                                                           |

A 404 answers both `gone` and `failed`, so they are told apart by what the error names rather than by
its status code: a genuine absence names the group, resource and object that were looked up, while
a refusal of the path names nothing. Without the distinction a CRD uninstalled — or a served
version retired — between the audited write and the lookup would be reported `gone`, which says the
object was deleted about an object still standing under another version.

**The join fails open, and that is the opposite of what classification does.** The tier filter drops
anything it cannot prove is a human change, because a false report costs an operator's attention.
The join forwards every outcome, because what it adds is detail: dropping a confirmed human change
on a lookup error would discard the finding to protect the annotation on it. An outcome other than
`enriched` is a `DRIFT` line without an `owners=` field, never a missing line. The one record the
inject then holds, an `unreachable` one from a cluster outside the install's scope, is held for
being nobody's finding rather than for being thin, and the `DRIFT` line is still written.

**`reconciled_by=` is a positive claim only.** With `--gitops-managers` set, a named manager whose
`managedFields` timestamp falls in a later second than the audited change marks the event
`Reconciled` — the GitOps controller has written since, so there may be nothing left to revert. A
missing time on _either_ side declines the claim rather than guessing at it: guessing "after" hides
real drift, guessing "before" invents a reconcile that never happened. Both sides matter because the
zero time sorts before every real one, so a record that arrived without a `timestamp` — an absent or
null key decodes to the zero time without error — would otherwise read as earlier than any
configured manager that had ever touched the object, and report that manager's last write as the
reconcile for a change the detector cannot place in time. With the flag unset the detector cannot
tell a GitOps controller from any other client, so `Reconciled` is false everywhere and means "not
shown to be reconciled", never "shown not to be".

**Both sides are floored to the second first, and the comparison is strict.** The two timestamps
come from different components and are not recorded at the same precision: `metav1.Time` marshals as
RFC 3339 with no fractional part, so every `managedFields` timestamp arrives floored to the whole
second, while the audit timestamp keeps its nanoseconds from Cloud Logging. Flooring the audit side
to match is what stops which of them sorts first turning on how much of the second had elapsed.

On that shared grid, a write in the change's own second does not claim — because it may _be_ the
change. A manager name is self-declared: the API server copies whatever the client passed in
`--field-manager` and verifies nothing, so `kubectl apply --server-side
--field-manager=kustomize-controller` run by a person produces a single entry carrying the
configured name, no subresource, and a time floored into the audited change's own second. Under an
at-or-after rule that entry satisfies the claim by construction, and the change goes out
`Reconciled` on the strength of being itself. It needs no intent: configure a manager name that
ordinary `kubectl` also emits and every human apply self-marks. The price of the strict comparison
is the reconcile that genuinely lands inside the same second, which is now missed — a false claim
suppresses the report, a missed one only leaves it noisy, and this is the direction every other
judgment here fails in. A reconcile that crosses the second boundary, which is the ordinary one,
still claims.

**A claim made through a subresource does not count.** `managedFields` records a write to `status`
as its own entry, and every GitOps controller writes `.status` on its own custom resources — a
`Kustomization`, a `HelmRelease`, an `Application` — under the same manager name, on every
reconcile loop. Counting those would make the wrong answer the systematic one rather than the rare
one: `flux suspend kustomization apps` patches `spec.suspend`, the controller writes its conditions
four seconds later, and the change goes out `Reconciled` while the suspension still stands. Entries
with a subresource are therefore skipped, and the manager's own write to the object — a separate
entry — is what can still make the claim.

The reverse case is the price: a person patching `/status` directly, answered by the controller's
own status write, is a reconcile this declines. Matching the entry's subresource against the
audited change's own would catch it, and is wrong for `kubectl scale` — the audit record carries
subresource `scale`, while the controller answers it by re-applying the object under no subresource
at all, so the two would never line up. Declining reports the drift, which is the direction every
other judgment here fails in.

It is also the weakest claim the data supports. `managedFields` keeps no previous value, so it
cannot say the person's change was reverted — the controller may have written an unrelated field.
The flag exists so the agent is told when there is reason to look.

Manager names are matched exactly and case-sensitively. A field manager is a free string the client
chooses rather than a DNS name, so there is no case-folding rule to appeal to here the way there is
for a service-account domain, and `argocd-controller` and `ArgoCD-Controller` really can be two
clients. The names your fleet uses are worth reading off a live object (`kubectl get <obj> -o
yaml --show-managed-fields`) rather than assumed.

**Attribution quality depends on Server-Side Apply.** A client that does `Update` rather than
`Apply` still gets an entry, but a coarser one. An entry whose `FieldsV1` blob is missing or does
not decode is kept with no paths rather than dropped: "nobody owns this field" is exactly the false
positive the join exists to avoid, and a manager rendered with an empty path list is visibly a gap
in the data instead.

Field paths are rendered from `FieldsV1` with the list selector intact —
`spec.containers[name=app].image`, not `spec.containers.image`, which does not say which container
drifted. A manager that owns a whole object owns hundreds of leaves, so `maxReportedPaths` truncates
the rendered list at twelve and appends `...` as a thirteenth entry — behind a comma, because a path
can itself end in a selector and `containers[name=app]...` would read as a path rather than as the
marker. The cap is on the output only, and the ownership decision reads every path.

**Those selectors put object field values in the log.** Two of the three `FieldsV1` list forms carry
data rather than structure: `k:` holds the merge key's value and `v:` holds a whole scalar entry, so
a rendered path can read `spec.ports[name=admin-postgres].port` or `spec.rules["10.1.2.3/32"]` —
the `v:` form keeps the entry's JSON quoting and carries no `v` marker into the output.
The drift line goes to this process's stdout and from there to Cloud Logging, which is a different
place from the cluster whose object it came out of. Merge keys are names, ports and protocols on
the resources this join reads, so nothing high-value has turned up in practice — but the join reads
whatever the audit stream names, CRDs included, and a CRD is free to pick a merge key that carries
something an operator would not put in a log. Worth knowing before pointing this at a fleet whose
CRDs you did not write; dropping the value half of a selector would cost the thing the selector is
for, which is saying which entry drifted.

## The startup handshake

With `--daemon-url` set, the binary probes `GET /healthz` before it touches the subscription and
refuses to start unless `gitops-drift` is on the `inject_kinds` the daemon advertises.

The daemon dispatches on the payload's `kind` with an equality test, and a daemon predating that
dispatch has no way to say so. The drift payload falls into its event path, where the defaults
render it as a `Warning` Pod alert named `default/` for reason `Unknown`: it bills the event
watcher's daily ceiling rather than drift's own, writes a ledger row the watcher's recap counts as
one of its events, and answers `200` — so `Inject` here reports success, the `insertId` is marked
seen, and the record is never re-offered. Silent at both ends, and one `kubectl apply` over six
objects is six such alerts.

The skew is an ordinary deployment window rather than a hypothetical. The daemon script is copied to
the shared PVC from the agent image while this binary ships in its own, so the two roll
independently — which is why the event watcher negotiates its own capabilities with
`X-Watcher-Features`. This is the same trade in the other direction: there the daemon has to know
what the producer can do, here the producer has to know what the daemon can.

It fails closed. An unreachable daemon, a non-200, a body that will not parse, and a reply carrying
no `inject_kinds` at all are all refusals, because treating any of them as permission is the
behaviour the check exists to prevent. A startup check rather than a per-record one because a
daemon that serves the drift kind keeps serving it (the triage gate's own feature is re-read on a
missing route, see [The triage gate](#the-triage-gate)), and a refusal rather than a fall back to log-only
because an operator who set `--daemon-url` asked for escalation and the two modes are
indistinguishable in every later line but the backlog marker. The error names dropping the flag as the way to get the
degraded mode deliberately.

The same reply's `features` is read too, and does not gate the start: without `drift-backlog` on it,
backlog records are sent as cards ([The backlog](#the-backlog)), and without `drift-own-release`
beside it no write is marked as the install's own ([The install's own release](#the-installs-own-release)).

## The triage gate

With `TRIAGE_SUBMIT=true` and `triage-gate` on the store's `features`, a live record goes to the
store's `POST /v1/triage-gate` instead of the inject
([session_management.md](../../../agents/platform/docs/session_management.md#the-triage-gate-post-v1triage-gate)).
Backlog records keep their own route. On an `allow`, the detector submits the record's triage run
itself, as the `drift-detector` source, on the A2A gateway's trigger ingress. Then it tells the
store the task id, or hands the row back to the store's own triage start when the gateway refuses
or never answers. It submits only into the alert's thread, or keeps the result local on a
headless install; an alert with no thread the gateway holds is handed back unsubmitted, since the
gateway posts an event trigger's run only into a thread (`deliversRunReport` in
`a2a/gateway/scheduled_reports.go`).
The prompt is built from this binary's payload alone, and every value in it the change's author
chose is quoted as data. The one-line fields (object, verb, method, time, audit entry, reconciler)
share one fenced block, each with line breaks, control characters and backticks replaced and cut at
1,024 characters; the field managers, principal and user agent each have a fence of their own. Every
value has the shared prompt-token list (`untrusted_text.py`) blunted.

The gate call has a 10-second bound of its own rather than `perRecordInjectBudget`, because the
store may spend 8 seconds posting the alert. A `5xx` or a transport fault is retried once with the
same payload, so the store matches the retry to the first call's row by `insert_id`. A `400`, a `413` and
"still deciding" are not retried: a row the store has already admitted is started by its own
15-minute expiry. The submission runs off the batch's goroutine and spends none of its join budget.
A `404` or `405` from the route on the first attempt may mean the store was rolled back under a running
detector. `/healthz` is read again, and the record is sent by the inject only if that read succeeds
and no longer lists `triage-gate`. A failed read, or a `404` after a `5xx` the store may already
have admitted, counts the record failed rather than risk a second alert or an unverified daemon.

## The backlog

A record that reached the detector late is backlog. The subscriber marks it (`subscriber.backlog`)
when its message's `publishTime` is earlier than this process's first successful pull, or when it
waited in the subscription longer than `backlogMaxWait` (30 minutes). The first rule catches
everything that queued while no detector was pulling: an install, a pod roll. The test is the publish time, so an install write that reaches
the topic after the first pull is live. The second catches a process that started and then could not
pull.

Against a daemon whose `/healthz` lists the `drift-backlog` feature, a backlog record skips the
live-object join and is posted to `POST /v1/drift-backlog` with no session. The daemon records it,
spends no alert quota, starts no triage turn, and posts one digest per burst that counts the records
by principal. The `DRIFT` line of such a record carries `backlog=true` and the publish time, and the
shutdown tally counts `skipped_backlog=` (join) and `backlog=` (inject). Against an older daemon, the
startup line says so and every record is sent as a card, as before.

A backlog record whose user agent starts with `kubectl/` is not sent to the digest: it is joined and
injected as a live record is, with no `backlog=true` marker. An install's own writes come from Helm's
Go client, so a late kubectl write is more likely a person's edit made just before a restart. The
user agent is self-declared; the rule only routes such a record the way a live one goes. One
exception, with `--own-release` set: a `kubectl` write to one of the product's CRDs, which the
installer itself makes with `kubectl`, goes to the digest route under the next section's rule.

An install's own Helm apply is the burst this exists for. It runs under the installer's account,
so the classifier sees a person, and before this route each object it wrote became a triage card
and spent the day's drift budget.

The cost: after every detector restart, records published before the new process's first pull are
backlog. That includes records nacked at shutdown and changes made within the sink's export lag
before the restart. Two rules keep a person's edit in that window carded: the kubectl rule above,
and the daemon's, which cards every late row of a principal with fewer than three rows in the
digest. What is left without a card of its own is the late non-kubectl changes of a principal
with three or more rows in the digest, late `kubectl` writes to the product's CRDs under the
next section's rule, and late writes to the release's objects made inside that principal's Helm
upgrade; the digest names them under that principal (a chat digest leaves out the Helm rows and
the CRD rows an upgrade of the same principal explains:
[The install's own release](#the-installs-own-release)). On an install with no chat platform enabled
the digest is one card on the
task board, unassigned and blocked, so no agent acts on it and it stays in view. The daily board
health report names it while it stays blocked; that report reaches a person once the install
has chat. One card per burst: the digest closes 60 seconds after its newest row or 10
minutes after its oldest, so while the detector lags more than 30 minutes, each burst of three or
more changes by one person, more than 60 seconds apart, files its own card. A Helm upgrade the old
detector is still running for is not late: its writes reach a running process, and the next section
has the rule that takes them.

### The install's own release

An upgrade writes kube-agents' own objects under the installer's account while the old detector is
still pulling, so those records are live, and a card each spent the day's drift budget on the
product's own upgrade. With `--own-release` set, the detector marks a record from the directly
reached cluster, late or not, when it is not a delete (of one object or of a collection) and names no subresource, and sends it to the
digest route. It does so only against a daemon whose `/healthz` lists the `drift-own-release`
feature beside `drift-backlog`: a daemon without it digests by count alone and words every row as
late, so the detector marks nothing for it, says so at startup, and each such write is a card as
before. The mark has two kinds.

`own_release: crd` is a CRD whose name ends in `.kubeagents.x-k8s.io`, with any client. The
installer applies those with `kubectl apply --server-side`, which is why this one does not test the
client.

`own_release: release` is a write by a client other than `kubectl` to one of these:

- an object in the release namespace or in `<release namespace>-profiles`, or either Namespace
  object itself;
- a cluster-scoped object in the `rbac.authorization.k8s.io` or `admissionregistration.k8s.io`
  group named `<release name>-...`;
- an object whose live copy carries the `meta.helm.sh/release-name` and
  `meta.helm.sh/release-namespace` annotations of that release.

Only the last test reads the live object, so it cannot match a late record, whose lookup is
skipped. The join's ServiceAccount has no read on RBAC or admission policies, which are about
half of what an upgrade writes, so the others read the record alone. The chart names its cluster roles, their bindings and its webhook
configurations after the release, and its admission policies and their bindings `kube-agents-...`
whatever the release is called. On a release named `kube-agents`, which is what the installer
makes, the name test therefore matches all of them, and
`tests/test_chart_cluster_scoped_names.py` holds every cluster-scoped RBAC and admission object
the chart renders under that name to the prefix. On a release of another name the admission
policies and their bindings do not match, and a write to one is carded as before.

Where a write lands does not show that an upgrade made it: a person can change those objects by
hand at any time. So the detector also marks the start and the end of an upgrade, and the daemon
decides. Helm creates a Secret `sh.helm.release.v1.<name>.v<revision>` in the release namespace
first in every upgrade and rollback, and updates it when the upgrade ends, deployed or failed. By a
client other than `kubectl`, the create carries `own_release_revision` on its payload and the
update `own_release_revision_end`.

The daemon digests a live `release` row only when its change was made inside an upgrade of its
own principal: from the time of that create to the time of that revision's first update after it,
two seconds either way, or for fifteen minutes when no update has been seen. It reads the two from
the same digest or from the ledger, and the board card names the principal, the release and the
revision. Outside an upgrade it cards each live `release` row, whatever the principal's count,
when the digest closes: about a minute later than a card sent straight away. So a hand fix after
an upgrade ended, failed or not, is carded. A late `release` row with no upgrade follows the rule
of three, as any late row does.

A `crd` row needs no upgrade to be digested, because the installer applies the CRDs before Helm
starts; the rule of three decides for it as for a late row.

The decision is the daemon's, and by the records' own times, because Pub/Sub delivers in no order:
on a measured upgrade the detector handled 13 of the first 20 Helm records before the Secret's
create. The window ends at the first update of the record after its create. Helm updates a
revision's record a second time when the next upgrade supersedes it, and that update is not the
end: taking it would stretch the window over what the principal did between the two upgrades.
This chart has no upgrade hooks; if it gains one, check whether Helm updates the record while the
hook runs, because the window would then end at that update and the rows made after it would be
carded.

A chat digest leaves out the rows digested inside an upgrade, and the `crd` rows of a principal
with an upgrade, read the same way, that started at most 15 minutes after the CRD was written and
had not ended when it was: the installer applies the CRDs just before Helm starts. Late `crd` rows
are matched the same way, since the detector often restarts during an upgrade. It posts nothing when no other row is left. A `crd` row
with no such upgrade, such as a person's burst of three or more by hand, is posted. The rows left
out are still marked digested, and the feed lists them. On an install with no chat platform enabled the board card keeps every row.
An upgrade is seldom one digest there: the installer applies the CRDs before Helm starts, and a
digest closes 60 seconds after its newest row, so the CRD rows and the Helm rows usually make a card
each, and a long upgrade can make more.

Everything else is carded as before. The `DRIFT` line carries `own_release=<kind>`, on the
start of an upgrade `release_revision=<n>` and on its end `release_revision_end=<n>`; the join tally counts `own_release=`; the inject
counts the post under `backlog=`. The operator sets the flag from the Helm annotations on the
PlatformAgent, so a kustomize or hand install runs without the rule.

What this takes from a person who edits by hand, on the cluster the install runs in. Nothing when
they use `kubectl` on anything but the product's CRDs. Nothing when they use another client and no
Helm upgrade of theirs is under way: each change is carded. Three or more `kubectl` writes to the
product's CRDs in one burst get no card each but one line in the digest, which is posted to chat
unless a Helm upgrade of theirs is seen that started at most 15 minutes after they were written and
had not ended when they were. A change they make by another
client while their own Helm upgrade runs goes to the digest with the upgrade's rows. And a person
who creates a Secret with the release record's name, by a client other than `kubectl`, opens a
window for their own changes to the install's objects until they update it, or for fifteen
minutes; the board card then names them as the one who started the upgrade, and on an install
with chat no message names them. Inside a window, real or
made that way, the annotation test also takes any object the join can read that the person
stamps with the release's two annotations, whatever its namespace. The user agent, a name and
the annotations are the writer's to choose, as the user agent in the kubectl rule above is.
Certainty that a write is the installer's needs an installer identity of its own, which the
install does not have.

The rule runs in the detector that is pulling during the upgrade, which is the release being
replaced. The upgrade that first installs a detector with this rule is therefore still carded.

## Before changing it

**The join happens before the ack, inside the batch's deadline.** Synchronous pull does not extend
the ack deadline while a handler runs, so every `GET` a batch makes has to finish inside the
subscription's deadline or the whole batch is redelivered — and a redelivered batch is re-enriched
and re-logged, not resumed. `--batch-join-budget` caps a batch's handling, defaulting to thirty
seconds against the sixty the `drift-pubsub` module sets on the subscription. It is a flag rather
than a constant because the deadline it is sized against is a Terraform variable: a hand-created
subscription carries Pub/Sub's own ten-second default, and `--batch-join-budget 4s` is how that
install stays inside it without rebuilding the image. The budget wraps the whole per-record
handler, classification included, not the lookup alone — classification is CPU-bound and the
lookup is the part that can hang, but the deadline covers both. Exceeding it fails open like any
other lookup error: the records that would have reached a `GET` come out `failed` and are still
acked, while a delete or a foreign-cluster record is unaffected, since both are settled before the
context is consulted. Adding retries, a second `GET`, or a per-record backoff means re-checking
that arithmetic.

**A slow cluster is benched so it cannot spend the other clusters' share of the budget.** The budget
is one pool for the batch, so on a fan-in a cluster that is slow to answer, or never answers, would
cost up to `joinRequestTimeout`, ten seconds, per record naming it: an overloaded control plane
answering late, or a master authorized network that drops the packets so the connection itself
hangs. Three such records exhaust a thirty-second batch for every cluster in it. On a join with more
than one cluster, a lookup that runs at least `slowLookupThreshold` (2s) and then ends on a deadline
benches its cluster for `slowClusterCooldown` at once. One that answers that slowly, with the object,
a `NotFound` or any other error, is a strike instead, and the second slow answer in a row from one
cluster (`slowAnswerStrikes`) benches it; a fast answer clears the streak, and a lookup a deadline ended before it answered leaves it alone. A slow answer keeps its
own result, so it is still `enriched`. The cluster's later records skip the lookup and come out
`failed` with a `lookup_error` naming the cluster and the slow lookup, counted `benched=` on the join
tally rather than `failed=`, and one log line says when a cluster is benched. A healthy control plane
answers in tens of milliseconds, error or not, so a two-second lookup was held up on its path: the
cluster, or for a profile cluster the credential-proxy broker in front of it, which a slow broker
therefore benches too — or this process's own, under a gVisor sandbox or on a cold first call, which
is why an answer gets a second chance before a bench costs a healthy cluster five minutes of
enrichment. Every record that was looked up carries `lookup_ms=` on its `DRIFT` line, so the latency
the threshold judges can be read from the logs. A budget that cuts a lookup off benches its cluster
only when that lookup had already run two seconds: a hung lookup started within two seconds of the
budget's end is cut sooner and benches nothing, and a `--batch-join-budget` below two seconds never
benches, which is why the threshold sits below the `4s` budget above. The cooldown is the flag's
five-minute ceiling, so a batch starts at most one lookup against a hung cluster, which costs the
rest of the batch at most ten seconds, and at most two against a cluster that keeps answering
slowly. A cluster whose slow answers alternate with fast ones never benches, and each slow answer
costs its own time; that is the price of the second chance. After the cooldown the next record probes: a hang benches again at once, a slow answer is
the first strike of a new streak. The price is that a cluster which recovers at once stays
unenriched for up to five minutes. The bound is per cluster, not on the sum: three hung clusters
still take thirty seconds between them. A single-cluster join never benches, because there is no
other cluster's budget to protect: every record keeps its lookup.

The bench was chosen over the two other ways to share the budget. A per-cluster share needs the
batch's cluster mix before the first lookup, which the joiner does not see, and splits the budget
whether or not anyone is slow. Ordering the batch so each cluster gets one lookup before any gets
a second only moves the slow cluster's records later: each still costs the full timeout, and the
healthy clusters' second records wait behind them.

**The inject spends that same budget, and it is the slowest thing in it.** With `--daemon-url` set,
a surviving record makes two more calls after the join — `POST /sessions` then
`POST /sessions/<id>/inject` — each with its own ten-second client timeout and one retry behind a
250ms delay. How much of the batch one hung daemon spends depends on where it hangs, and the second
call only adds to the bill if the first one leaves time for it. A daemon that never answers
`POST /sessions` costs two client timeouts plus the retry delay, about 20.25s, because the inject is
never reached; a daemon that answers the session instantly and then hangs the inject costs the same
20.25s, for the mirror-image reason. Around forty seconds needs both ceilings paid on both attempts,
which means a session answered just inside its own timeout and an inject that then hangs — the worst
case, not the ordinary one. So one hung daemon costs most of a thirty-second batch on record one and
can cost all of it, and every record behind it then fails its lookup on a context at or near expiry
and is acked anyway. So the escalation gets a sub-budget of its own,
`perRecordInjectBudget`, five seconds derived from the handler's context — small enough that a
batch survives several slow records, and derived rather than independent so a SIGTERM or an
exhausted batch still cuts it short.

That bounds the blast radius rather than removing it. Six consecutive unresponsive records still
exhaust a thirty-second budget between them (three on the triage gate, whose bound is ten seconds), and what the operator sees when they do is a batch of
`failed` **lookups** — every later record's `GET` returning a deadline error — which reads
identically to a slow control plane and is not. Those lookups fail at once on the spent context, so
they neither bench their clusters nor clear a slow cluster's strike, and `benched=` stays out of `failed=`. Check the inject tally on the shutdown line before
blaming the API server, and turn the inject off with an empty `--daemon-url` to tell the two apart.
Sizing the budget for an install with the inject on still means budgeting for the daemon's latency
as well as the control plane's; a per-record budget covering the whole handler, rather than the
escalation alone, is the fix that would remove the coupling and is tracked separately.

For the budget to be the bound, it has to be the only one, and client-go supplies a second by
default: a `rest.Config` that leaves `QPS` unset gets 5 requests a second with a burst of 10, and
every lookup waits on that token bucket before it touches the network. Against a batch of 100
human writes that is eighteen seconds of the thirty spent queueing on the client, and the
`--batch-join-budget 4s` above would stop enriching after about thirty records — while reporting
them as lookup failures, because a budget that runs out mid-throttle surfaces as a plain context
deadline, indistinguishable from a slow control plane. `cluster.go` therefore sets both to
`--max-messages`' own ceiling, so a full batch is issued without the client ever waiting. Raising
that ceiling raises the throttle with it; leaving them out of step puts part of the budget back out
of reach.

The flag's own validation cannot do that re-checking for you: it is bounded by a fixed ceiling of
5m — half Pub/Sub's 600-second maximum deadline — not by whatever this subscription is set to, so
`--batch-join-budget 120s` is accepted against a stock 60-second install. What closes the gap is one
`subscriptions.get` at startup, which reads the configured deadline and warns when the budget takes
more than half of it — half because the deadline starts at delivery and the batch is settled only
once its `Ack` returns, so the remainder is what that round trip runs in. Half is the margin rather
than the cliff: a budget past it has spent the room the `Ack` was meant to run in, which is why the
warning says Pub/Sub _may_ redeliver rather than that it will. The warning is advisory in both
directions. A budget that overruns costs redelivery rather than correctness, so it does not refuse
to start; and the probe needs `pubsub.subscriptions.get`, which `roles/pubsub.subscriber` does not
carry but `roles/pubsub.viewer` does, so a probe that fails says the budget went unchecked and the
detector pulls anyway. The `drift-pubsub` module grants viewer alongside subscriber, so the check is
live in an install built from it.

**Settling is three-way.** A record that parses is handled and acked. One that is understood and
not actionable — another service's audit entry, or a call that named no object, such as a subject
access review — is acked and dropped, with a per-batch count in the log so a sink whose filter
stopped matching does not read as a quiet cluster. Anything else is nacked, so a payload-shape
change on Google's side redelivers rather than silently acking drift away. A payload the parser
cannot recognise at all is a nack, not a drop: `json.Unmarshal` zeroes what it cannot match, so a
restructured payload arrives looking exactly like an empty one.

Shutdown is the fourth way, and the entrypoint has to cooperate with it. On SIGTERM the subscriber
stops pulling and spends `settleGracePeriod` nacking what it has not finished with, so those
records redeliver to the next pod rather than each costing a duplicate inject. `terminate()` in
`start-services.sh` therefore signals the detector and the subshell supervising it together, and
waits for that subshell to exit — the supervisor's own `trap 'exit 0' TERM` is deferred until the
detector returns, so the detector still gets its whole grace period and the supervisor then leaves
its retry loop rather than starting a replacement mid-drain. Signalling the supervisor first and
alone would reparent the detector and never reach it; signalling only the detector leaves the loop
free to go round again. The wait is not optional: that script is the container's PID 1, and
returning from the trap is the container going away.

**The `resourceName` grammar has two ambiguous shapes**, both handled explicitly in
`resourcename.go`: the namespace object itself (`core/v1/namespaces/foo`, where `namespaces/<ns>`
is the object rather than the scope), and a create, whose name the API server has not assigned when
the call is audited. The closed set of namespace subresources is the one rule in that file not read
off a specification — check it against live fixtures before trusting it.

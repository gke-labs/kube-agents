# The Hermes bridge

- **Author:** [@bnaylor]
- **Date:** 2026-08-26
- **Status:** draft for review
- **Companions:** the A2A payload spec (task lifecycle, steering), the NATS deployment
  spec (accounts), the subagent profiles spec (supervision, CAS)

## Purpose

The retargeted first wave routes every gateway task to the addressee `platform`, and
nothing answers on that subject yet - the worker adapter (W4) fast-follows, and the
dispatcher is stage 3. The bridge is the stand-in executor: a small Go daemon on
`a2a/lib` that consumes tasks addressed to `platform`, runs each as a turn in its
conversation's Hermes session through the pod's API server ([executors](#executors)), and publishes
the lifecycle events with the answer as the `result` artifact and the persona's tool calls as
`activity`. It is scaffolding with a planned demolition date:
when the dispatcher and worker adapter land, the bridge retires. Nothing here is
protocol - the wire contract is the payload spec's, unchanged.

## Where it runs

**Sidecar in the platform-agent pod, rendered by the operator.** On every install the
operator renders the bridge as a container named `hermes-bridge` beside the agent container
(`spec.mode` is deprecated and ignored; the stack it once gated renders unconditionally). The
bridge needs two things that only exist in that pod, both on loopback: the agent container's
Hermes API server, which runs each turn, and its session-kv server, which holds the
conversation routes and reads the kanban board for the bridge. Neither listens outside the
pod, so the bridge shares it.

**The image is the bridge binary on the distroless base**, the one the other Go services use:
no shell, no interpreter and no Hermes install. It used to be the platform-agent image plus
the binary, because the bridge ran Hermes itself: a `hermes chat` subprocess per task under
the `cli` executor, and the agent image's Python for the card wait's read of `kanban.db`.
Neither is left ([Executors](#executors)), so the image's `ENTRYPOINT` is the binary, at
`/usr/local/bin/hermes-bridge` where the old image had it, and there is no entrypoint script
or shell: a declared sidecar whose `command` runs either does not start. The script waited for the agent container to seed `config.yaml`
and to finish converting its SQLite databases, since a second process that opened one
mid-conversion blocked it; the bridge opens no file on the data volume now and waits for
neither. It starts at once and retries a refused connection to either server
([Executors](#executors)). The image sets `WORKDIR /`: the pod runs the container as the
agent's uid, which cannot enter the base image's home directory. What that buys is a bridge
container with nothing to run but the bridge, and an image a vulnerability scan reads as one
Go binary. It does not narrow what the container can reach, as the next paragraph says.

The rendered container is the agent container, copied: its env, `envFrom`, mounts,
`securityContext` and pull policy (but not its resources, below). The copy dates from the
bridge running Hermes against the agent's profile state and is wider than the bridge needs:
it reads the bus CA, the managed scope and the schedule destinations, and writes its scratch
directory under `/tmp`. Two
things are taken out. The agent's own values for the names the bridge sets for itself, and
the agent's bus identity: `AGENT_SHARED_STATE_SETUP`, `NATS_URL`, `NATS_USER`,
`NATS_PASSWORD`, `BRIDGE_CONCURRENCY`, `BRIDGE_EXECUTOR`, `A2A_ACTIVITY_SECRET`,
`API_SERVER_KEY`, `BRIDGE_MEMORY_LIMIT_BYTES` and `A2A_BUS_USER`. And the `a2a-bus-token` mount, the `agent` principal's credential, which the
bridge never holds ([Bus user and grants](#bus-user-and-grants)). Ports and probes are not
copied. On top go the bridge's own: `AGENT_SHARED_STATE_SETUP=skip`, which the bridge
ignores and a bridge image from before the distroless base still needs, since its entrypoint
is the agent image's script; `NATS_URL` for the `<agent>-a2a-nats` Service; `NATS_USER=bridge` and
`NATS_PASSWORD` from the `bridge-password` key of `<agent>-a2a-nats-creds`;
`BRIDGE_CONCURRENCY`; and `A2A_ACTIVITY_SECRET` from the same Secret's `bridge-activity-key`,
optional; `BRIDGE_MEMORY_LIMIT_BYTES`, the container's own `limits.memory` through the
Downward API, which the bridge turns into its Go soft memory limit (nine tenths of it; a
`GOMEMLIMIT` set on the bridge itself wins, and the agent container's is not inherited), so
the limit it paces to is the one the cluster admitted, an Autopilot clamp to the request
included; and `API_SERVER_KEY`, the bearer the agent's API server accepts, which the `api`
executor needs ([Executors](#executors)). It is set rather than inherited because the agent
container's entry can come from an AgentPlugin's env, and the bridge refuses to start
without it.

The image is `A2A_BRIDGE_IMAGE` when that is set. Unset, and when the agent container runs
the release `platform-agent` image by tag, it is that image's registry and tag with the last
path segment swapped for `hermes-bridge`: the bridge is published beside the platform-agent
image under the same tag, and following the agent's tag keeps the bridge and the session-kv
endpoint it polls on one release ([Upgrade order for the card wait](#upgrade-order-for-the-card-wait)).
Otherwise - an agent image under a
custom repository name, which has no bridge published beside it, or one pinned by digest
alone, which the swap cannot carry over - it is the image the other release A2A images
resolve to, derived from the operator image the way `A2A_GATEWAY_IMAGE` and the rest are
when unset. An install that runs a custom agent image sets `A2A_BRIDGE_IMAGE`; on a chart
install the value `hermesBridge.image` renders it. Four
operator settings shape the rendered bridge. The operator reads them from its own
environment, as it reads `A2A_INJECT_BACKEND`; no CR field carries them.

| Operator env             | What it sets                                                         | Unset                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------------ | -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `A2A_BRIDGE_IMAGE`       | the bridge's image                                                   | derived as above                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `A2A_BRIDGE_CONCURRENCY` | the bridge's `BRIDGE_CONCURRENCY`                                    | 10, Hermes's own gateway pool (not the bridge's default of 2)                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `A2A_BRIDGE_EXECUTOR`    | the bridge's `BRIDGE_EXECUTOR`                                       | not rendered, so the bridge's shipped default decides: `api`, given the key. `api` is the one value accepted. Any other, `cli` included, is treated as unset, and the operator logs it once                                                                                                                                                                                                                                                                                                 |
| `A2A_BRIDGE_RESOURCES`   | the bridge's resources, a `ResourceRequirements` in JSON, used whole | the defaults below. A value that isn't one `ResourceRequirements` (not JSON, an unknown field, neither requests nor limits, or content after it), or that the API server would refuse or the scheduler misread (a resource other than cpu, memory or ephemeral-storage, a negative quantity, a zero limit, a CPU quantity past what an int64 holds in millicores (a memory quantity that large is clamped by the parser), claims, or a request above its limit), is ignored and logged once |

The TASKS consumer reserve reads the same `A2A_BRIDGE_CONCURRENCY` the bridge is given
([sizing](#sizing-against-the-eval-harness)), and the `api` executor's pod-wide hook is
rendered by the same rule as for a declared bridge ([Executors](#executors)): the operator
counts a rendered bridge exactly like a declared one. The gateway's busy notice reads the
same worker count: the operator renders it onto the gateway as `A2A_BUSY_NOTICE_AT`, the
number of tasks ahead of a turn at which the gateway edits the turn's status line to a
queued state saying how many are ahead, unless the operator's own `A2A_BUSY_NOTICE_AT` is
set to a count ([the gateway spec](../../docs/designs/spec-chatops-gateway.md)).

The rendered default is 10, not the bridge's own 2, because 10 is what the Hermes gateway
runs agent turns on (its `ThreadPoolExecutor(max_workers=10)`), and the rendered bridge is that
gateway's replacement. More workers don't let two turns race on one conversation's
history. The `api` executor runs turns in one Hermes session one at a time (`sessionTurns`). At the default `maxSessions`
of 10 the TASKS budget for 10 workers is 110, above the 64-consumer floor. An install
whose TASKS stream was created at the floor, before the rendered default was 10, is refused by
its provision Job with the ways out named: delete TASKS and let provisioning recreate it, lower
`maxSessions`, or set `A2A_BRIDGE_CONCURRENCY` lower. While that `A2AProvisionFailed`
stands, the bridge is already in the agent pod at the new concurrency (the workload renders before
the refusal parks the CR), running over the undersized stream, so consumer creates can be refused
under load. That's the shape [#2043](https://github.com/gke-labs/kube-agents/issues/2043) describes. A fresh install creates TASKS at 110 from the first
render.

**It is in the pod from the first render.** The rendered bridge is in the agent pod before the
bus is provisioned. Until the bus serves and the provisioning Job has created the runtime-state
bucket, the bridge waits for them, logging each attempt with its cause and backing off up to 30
seconds, instead of exiting. The agent pod is Ready meanwhile: the agent's own API serves
without the bus, tasks for the bridge wait on its durable, and the CR's `BusProvisioned`
condition says the bus isn't there yet. The operator ensures the bus creds Secret, which the
bridge reads its password from, before it applies the agent Deployment. So the pod template is
the same before and after provisioning, and a fresh install rolls the agent pod once. The TASKS
consumer reserve counts the bridge from the first render too, so the one provisioning Job is
already sized for it. A bridge image from before this wait, pinned under a newer operator, exits instead of waiting,
so on a fresh install it restarts until the bus is provisioned.

**It has its own resources, sized for the `api` executor.** The rendered bridge requests 250m
CPU and 512Mi, with limits of 1 CPU and 1Gi. This paragraph is the one statement of that
sizing; the operator's `a2aRenderedBridgeDefaultResources` comment points here rather than
restating it. The request is sized to live under on its own, since GKE Autopilot without Pod
bursting sets every limit to its request. Measured, one answer at the 8 MiB response cap takes
about 80Mi to read, decode and publish, and three at once about 113Mi, not three times 80Mi:
the first answer carries the fixed cost and each further one adds about 17Mi. Extrapolated
along that line, ten at-cap answers at once, the rendered default of ten workers
(`a2aRenderedBridgeDefaultConcurrency`) all busy, come to about 230Mi, under the 512Mi request,
where the 256Mi it used to request held three and little else. The limit gives the same ten
room twice over where bursting is on. A bridge given a `BRIDGE_CONCURRENCY` well above ten
needs `A2A_BRIDGE_RESOURCES` raised with it. The pair sits in the 1 to 6.5 GiB per vCPU band
Autopilot admits unchanged. On `api`, the default, it's a Go relay that
holds one HTTP request per task to the agent container's API server, and the turn itself
runs in the agent container. Measured idle it uses about 1m CPU and 5Mi
([#2748](https://github.com/gke-labs/kube-agents/issues/2748)). It used to copy the agent
container's resources, which doubled the agent pod's requests and could leave the agent pod
unschedulable on a cluster sized without it.

An operator that still sets `A2A_BRIDGE_EXECUTOR=cli` renders the `api` bridge at these
defaults. It used to render a `cli` bridge with a copy of the agent container's resources,
for the `hermes chat` that executor ran per task. `A2A_BRIDGE_RESOURCES`, when set, still wins.

**A CR-declared bridge wins.** A sidecar on `spec.deployment.sidecars` is a declared bridge
if it is named `hermes-bridge`, if its `env` sets `BRIDGE_CONCURRENCY`, or if it runs the
`hermes-bridge` image. The CR keeps it and the operator renders none, so an install that
already carries one does not get two bridges. Those three are the whole contract: a
hand-declared bridge outside them (a renamed image repository under another container
name, with `BRIDGE_CONCURRENCY` unset or in `envFrom`) gets a second, rendered bridge beside
it, and the two fail on the activity door's port. Name it `hermes-bridge`. An explicit
opt-out is tracked in [#2623](https://github.com/gke-labs/kube-agents/issues/2623). The `sidecars` field takes
ordinary `corev1.Container` entries, so a declared bridge's shape is CR-authored and
reconcile leaves it alone: it has to carry its own `NATS_URL` and creds, and, for the `api`
executor, `API_SERVER_KEY`, `A2A_ACTIVITY_SECRET` and `SESSION_KV_API_KEY` (without the last,
the answer of a chat task that filed a card, or every answer without `A2A_ACTIVITY_SECRET` as well, carries a note that background work's result won't be posted back, and a
console, MCP or A2A-door turn ends at its own text without waiting on its cards, since the
bridge has no bearer to ask session-kv for them). The one thing the operator adds is the
bus CA: `NATS_CA_FILE` and the bundle mount at `/etc/a2a-nats-ca`, overriding any value of the entry's own,
since the bus requires TLS and a bridge that cannot verify it never connects. The operator reads `BRIDGE_CONCURRENCY`
back out of the entry, to size the TASKS consumer reserve, and `BRIDGE_EXECUTOR`,
`API_SERVER_KEY` and `BRIDGE_ACTIVITY_LISTEN`, to decide whether the `api` executor's
pod-wide hook is rendered; it writes none of those.

**Two names it writes on a declared sidecar too.** Under the A2A surface the render writes
`POD_NAMESPACE` and `A2A_CAPABILITY_REQUIRED` onto every sidecar it emits, rendered or
declared (`a2aExecutorSidecarEnv`), but not with the same precedence.
`A2A_CAPABILITY_REQUIRED` goes to `mergeEnvVars` as the override, so a CR value for it is
discarded on every reconcile: the switch is the install's, not the sidecar author's.
`POD_NAMESPACE` goes in underneath the container's own env, as a default, so a CR that
sets it deliberately wins. Both are inputs to the capability check below rather than
deployment preferences - see "What scope the check runs at" for why the render has to
supply `POD_NAMESPACE` at all, and for what a default install did before it did.

**One more on a declared bridge.** `BRIDGE_DURABLE_PRECREATED=true` goes onto a sidecar
recognised as the bridge, as the override. The provision Job creates the bridge's intake
durable on `TASKS`, and the `bridge` principal is refused creating, updating or deleting
it, so a bridge has to bind it rather than create it. A bridge on an image older than the
operator ignores the flag, tries to create the durable, and is refused. That holds for the
rendered bridge too, whose image follows the agent's tag, and for a gateway image pinned
older than the operator: roll the agent, bridge and gateway images with the operator.

**Two operator volumes a declared bridge may mount.** The rendered bridge carries the agent
container's mounts except the bus token, and two of them are credentials a task-executing
bridge uses: `agent-credential-proxy-token` (the agent's token for the credential proxy,
mounted at `/var/run/secrets/kubeagents/credential-proxy`) and `sandbox-ssh` (the staged key for
the shell sandbox, at `/etc/sandbox-ssh`). A declared bridge mounts them by name, at the same
paths, to do the same work. The operator renders both volumes into the pod; the bridge's entry
names them and declares no volume of its own. The webhook refuses a mount of either on any
other CR container, and on an init container or `extraVolumeMounts`, and the render leaves such
a mount out of the Pod (`VolumesDropped` names it). The operator's other credential volumes
(`event-watcher-ksa-token`, `event-watcher-kubeconfig`, `a2a-bus-agent-api-auth-token`, `sandbox-ssh-secret`) are refused on
every CR container, the declared bridge included.

The bridge starts no Hermes process: each task is a request to the agent container's API
server, which runs turns in one session one at a time. The bridge binary's own default is 2
workers, matching the platform profile's `concurrency` in the profiles spec; the rendered
bridge runs 10 (above).

## What a declared sidecar costs

Two properties of riding `spec.deployment.sidecars`, which a rendered bridge does not
have. Neither is fixed, for the same reason in both cases: screening a user-supplied
container means overriding user intent, and the operator does that only where it owns the
meaning of the field - the capability switch above, and the reserved volume names the
webhook refuses. `POD_NAMESPACE` is the other name the render writes, but it goes in as a
default a CR beats, so it overrides nothing.

**A declared bridge outlives the bus it dials.** The operator copies `spec.deployment.sidecars`
into the pod as declared, so a declared bridge stays in the pod whatever happens to the NATS
Service; a rendered one is the operator's and goes with the stack it renders. Confirmed live
2026-09-05, when a flip to `spec.mode: today` still removed the bus: the sidecar crash-looped
dialling a host that no longer resolved, and because it shared the agent's pod the pod never
reached Ready - the whole agent was down, not merely carrying an A2A trace. The flip is gone (the
webhook rewrites `today` to `next`, and `hack/rollback-roundtrip.sh`, which exercised it and
refused a CR with declared sidecars, is deleted), but the shape remains: on an install that
declares its own bridge, unset `spec.deployment.sidecars` _before_ removing the bus it dials. In
any such runbook that step is a blocker, not tidiness.

**The webhook does not screen sidecar env, on purpose.** The `SensitiveEnvVars`
refusal applies to `spec.deployment.env` only; a sidecar's own `env` is unscreened (the
webhook checks a sidecar's `securityContext`, and checks its `volumeMounts` against the
reserved volume names, and nothing else about it). A declared bridge depends on exactly
that gap - its `NATS_URL` and credentials arrive as sidecar env. Closing it breaks that
deployment method, so it stays open as a stated trade while the bridge exists; the
bridge's demolition removes the reason.

One provenance note: the bridge image is release surface. `a2a/Dockerfile.hermes-bridge`
builds it (the static binary on the distroless base), the release
workflow publishes it as `hermes-bridge` beside the other first-party images under the same
commit tag, and `images.json`
carries it with `A2A_BRIDGE_IMAGE` as its operator override, which the operator reads when
it renders the bridge. `deploy/docker/cloudbuild-ci.yaml` builds the presubmit's own in its
`a2a-bridge` step on every build `hack/ci-deploy.sh` makes (the release-candidate path builds
nothing); the deploy then hands it to the operator as `A2A_BRIDGE_IMAGE`, with
`A2A_BRIDGE_CONCURRENCY`, for the eval install, and leaves `A2A_BRIDGE_EXECUTOR` unset, so the
eval runs the `api` executor a customer install runs (`docs/designs/eval-next-transport.md`,
"The inject door on every lane"). `scripts/dev/dev_rebuild_agent.sh` builds a dev install's own
under the tag of the agent image it just built, and the root Makefile's
`docker-build-hermes-bridge` builds a local one. None of them builds the bridge from the agent
image any more; each still tags the two alike, which is what the operator's derivation reads.
The static `bridge` bus user the next section
describes is the released mechanism, not scaffolding graduation removes: the password arrives
as sidecar env from the operator's creds Secret, and it stays a password principal for the
reason given there.

## Bus user and grants

The `…in` subject has two reader roles by design - the dispatcher for new tasks, the
executor for everything after the submission. The bridge is both, collapsed into one
process: it holds the one durable consumer on `a2a.tasks.platform.*.in` (the dispatcher
role, `durable: bridge-platform`) and handles follow-ups and cancels for tasks it is
running (the executor role). That collapse is exactly what makes it a stand-in - when
the real dispatcher arrives, the roles separate again and the bridge has nothing left to
do.

The bridge connects as the static `bridge` user, whose grants are written for this
program and nothing else: subscribe `a2a.tasks.platform.*.in`, publish
`a2a.tasks.platform.*.events`, `$KV.runtime-state.>` both ways for the in-flight
registry below, `_INBOX.bridge.>`, and the board and incident routes' two subjects each below. Nothing wider - a bridge that can publish
submissions is a bridge that can impersonate the gateway.

The board route is the Slack Home tab's read of this pod: the bridge subscribes `chat.board`
and answers each request with session-kv's `GET /v1/board`, published on the request's reply
subject under `chat.board.reply.gateway.`, the one namespace it may publish there; a request
replying anywhere else is dropped. It is bound only when the bridge has session-kv's URL and
key (`BRIDGE_ROUTE_URL`, `SESSION_KV_API_KEY`), and the route reads nothing else
([spec-nats-deployment.md](../../docs/designs/spec-nats-deployment.md), "The board route").
A request with a body is a board action instead (`lib.BoardAction`): a board-health row's Retry or
Drop, or a tap on the Home tab's autonomy dial. The
bridge relays its known fields to session-kv's `POST /v1/board/actions` on a goroutine of its own,
so a snapshot is not held behind it, and answers with what session-kv said, or the error.

The incident route keeps a scheduled report the gateway posted against the thread it landed
in, so a reply there is answered with it: the bridge subscribes `chat.incident`, checks the
request names a channel this install's chat backend serves (the CR's Slack or Google Chat home
channel, or the Slack or Google Chat home a gateway learned, read from its projected file:
`A2A_BRIDGE_SLACK_HOME_CHANNEL`, `A2A_BRIDGE_GCHAT_HOME_CHANNEL`, `A2A_BRIDGE_SLACK_HOME_FILE`,
`A2A_BRIDGE_GCHAT_HOME_FILE`; or a channel the operator's schedule destinations table names for
the request's platform), stores it with session-kv's `POST /v1/incidents` under the address its own lookup reads, and
answers under `chat.incident.reply.gateway.`. A request naming any other channel is refused.
The bridge reads the table at `/etc/kube-agents/schedule-destinations/destinations.json`, a fixed
path that no environment variable changes, on each request for a channel that is not the home
channel. A table that is missing or does not parse names no channel, and neither does a value
that fails the platform's home-channel shape check.
It is bound on the same condition as the board route. The route stores Slack and Google Chat posts only, so the gateway doesn't ask it to keep a Teams post: a reply there has only the gateway's in-memory copy, which a gateway restart loses.

Two of those grants are the capability check's: publish `a2a.cap.verify.platform` and
subscribe `a2a.cap.reply.platform.>`. Both are single subjects rather than wildcards,
and that is load-bearing twice over. The verifier reads its caller off the last token of
the subject it was asked on, so a principal granted `a2a.cap.verify.*` could name itself
anything; and any principal permitted to subscribe to a request subject may join a queue
group on it, so a wildcard in the reply space would let this user intercept other
principals' verifications rather than merely observe them. The bridge asks as `platform`
rather than as `bridge` because `platform` is the addressee the gateway writes into the
capability's `delegate` - the name it is being asked about is the routing identity, not
the connection's. `a2a/authcallout`'s conformance suite pins both halves, including that
a forged caller name is refused by the server.

**What scope the check runs at.** The bridge resolves it from `A2A_AUTHORITY_SCOPE` if
that is set, else `POD_NAMESPACE`, else the kubelet's serviceaccount namespace file. On a
rendered install only the middle rung ever fires: the operator sets no
`A2A_AUTHORITY_SCOPE` on the sidecar, and the pod is built with
`automountServiceAccountToken: false`, so there is no namespace file to read. That is why
the render supplies `POD_NAMESPACE` from the downward API. Before it did, the third rung
returned ENOENT, the scope resolved empty, and every `platform`-scoped task was refused on
a default install - fail-closed, but closed on everything. The file read stays as the last
rung for a bridge run by hand outside the operator's render, which is the only place it
can succeed.

The bridge holds no read on the `cap` bucket. It cannot resolve a capability itself, only
ask; the verifier is the only principal on the bus that may read the store. See
`docs/architecture/09-capability-envelope.md`.

The JetStream tax is not `$JS.API.>`: it is the `$JS.API` subjects the bridge emits on
TASKS and `KV_runtime-state` — stream info, consumer create, pull, direct get, and the
KV watcher's consumer delete — named one by one in the operator's
`a2aBridgeJetStreamGrants`; plus `$JS.ACK.TASKS.>`, ack scoped to the one stream this
user consumes with explicit ack (unscoped `$JS.ACK.>` is a cross-principal +TERM), and
`$JS.FC.>`. Reads go through `DIRECT.GET` and not `STREAM.MSG.GET`; the provision script
sets `--allow-direct` on every stream so nats.go picks that route, and only that route
is granted.

Note which delete is in that list and which is not: `$JS.API.CONSUMER.DELETE` is granted
for `KV_runtime-state`, for the watcher, and withheld for TASKS. The bridge calls
`lib.TasksGet` on every task it dispatches and `lib.TaskInReplay` on a task a worker is about
to spawn whose `…in` subject's newest message is neither the submission nor a cancel (the
cancel look-ahead below; the newest-message read itself is a direct get and opens nothing),
and a call that finds messages creates an ordered consumer on TASKS; nothing deletes it. It is reaped by the five-second inactive threshold
both reads set on it, which is why the replay costs a consumer slot for the calls of the last
five seconds rather than for the last five minutes of them (gke-labs/kube-agents#1739) without
the bridge needing a destructive verb on TASKS. The slot outlives the call it served: the
threshold runs from the call returning, not from it starting. A call on a task the retention window no longer holds
creates no consumer at all -- the horizon read finds nothing before the consumer is
created. Either way the call emits no refused publish of its own. One does arrive if the
ordered consumer resets mid-replay -- a bus reconnect is enough -- because nats.go deletes
the consumer it replaces: that publish on `$JS.API.CONSUMER.DELETE.TASKS.<name>` is refused,
which costs a log line and leaves the consumer it could not delete to the same threshold.
It is the one violation this grant produces by design, so any other `Permissions Violation`
in the bridge's log still means what it says.

**Static is the answer here, not a residue.** `bridge` replaced the shared `worker` user
rather than inheriting it, and it stays a password principal on purpose. The auth
callout resolves the username TokenReview returns, which names a ServiceAccount; a
sidecar shares its pod's ServiceAccount, so a token for the `a2a-bus` audience would
resolve the bridge to the same map entry as the `agent` principal in the container beside
it and hand each of them the union of the two grant sets — which is the `worker` user
rebuilt under a new name. The callout cannot see which container opened a connection, and
`Narrowing` is pod-scoped. The one map shape that does separate two containers is an
extra token audience projected into one of them alone, since the map is keyed on
(ServiceAccount, audience); nothing renders one for the bridge, which retires when it
stops sharing a pod with the agent.

What the split bought, measured from this side: the bridge holds no grant on
`TOPICS-STATE` or `TOPICS-JOURNAL` at all — not the reads and not the writes. The
blackboard belongs to the `a2a` CLI in the agent container, which is now its own callout
principal. `TestBridgeJetStreamGrantOnARealServer`'s refused table is where that is
measured.

### Migrating an existing sidecar

An install whose `spec.deployment.sidecars` entry still names the retired user fails
closed rather than quietly: `worker` is gone from the rendered `nats.conf`, so the
sidecar's connect is refused at authentication and the container crash-loops. Because it
shares the agent's pod, the pod does not reach Ready — the same failure shape a declared
bridge with no bus produces above. Two edits, both in the sidecar's own `env`:
`NATS_USER` becomes `bridge`, and `NATS_PASSWORD`'s `secretKeyRef.key` becomes
`bridge-password`. The Secret is the same `<agent>-a2a-nats-creds`; the operator fills the
new key on the next reconcile. It does not remove the old one: `ensureA2ACredsSecret` only
fills keys that are missing or empty and never prunes, so `worker-password` stays in the
Secret of an upgraded install indefinitely. It is dead data rather than a live credential —
`worker` is no longer a user in the rendered `nats.conf`, so presenting that password
authenticates to nothing — but the key's presence is not evidence the sidecar has been
migrated, and a reader checking whether an install has taken the split should read
`nats.conf` or the sidecar's `env`, not the Secret's key set.

Both edits are in `env`, and that is the supported route on purpose. A `sidecarVolumes`
entry that mounts `<agent>-a2a-nats-creds` — or the `<agent>-a2a-nats-config` or
`<agent>-a2a-callout-keys` Secret, or a projection of the `a2a-bus` or
`a2a-bus-agent-api-auth` audience under any name — is refused at admission, and stripped from the render on an install running the
A2A surface, because a volume hands a second container far more than the `bridge`
principal's one password. `<agent>-a2a-nats-creds` and the `nats.conf` in
`<agent>-a2a-nats-config` both carry `sys-password`, which is the `$SYS` account, and
`<agent>-a2a-callout-keys` holds the issuer seed the auth callout signs with. The same
refusal covers the other five Secrets the bus renders with a key in them:
`<agent>-a2a-nats-tls`, `<agent>-a2a-nats-ca`, `<agent>-a2a-task-signing-key`,
`<agent>-a2a-session-signing-key` and `<agent>-a2a-cap-signing-key`. The
agent's own credential is in none of them: under the callout the `agent` principal has
no shared secret at all, and the `a2a-bus` audience projection is the only route to it
as a credential. The seed is a way to mint one, which is the other reason that Secret is
not something to hand a sidecar.

A third edit is owed only by an install that overrode `BRIDGE_PROFILE`, and its failure
lands in an unhelpful place. The retired `worker` user's subscribe grant was
`a2a.tasks.*.*.in` — the addressee position was a wildcard, so pointing the bridge at
another addressee just worked. `bridge`'s grants name `platform` literally
(`a2aBridgeAddressee`, which is also `defaultProfile` in the bridge's own `main.go`: one
value living in two modules that cannot import each other). Override the env now and the
bridge never starts consuming: the provision Job makes only `bridge-platform`, and a bridge
binding its intake (`BRIDGE_DURABLE_PRECREATED`, which the operator sets) waits for
`bridge-<other>`, which nothing creates. A bridge without that flag would create its own and
have the other addressee's task delivered, and it stops there. `accept` publishes `submitted` on
`a2a.tasks.<other>.*.events` before it puts anything on the worker queue, and that subject
is not in the publish list, so the publish is refused, the submission is dropped, and
Hermes is never spawned. The refusal does not read as one: a rejected JetStream publish is
a reply that never arrives, so the bridge logs a timeout and the submitter waits on a task
that got no terminal event and was never run. Leave the env unset, or widen the grant in
the operator to match — and add the new addressee to `a2aReservedAddressees()` in the same
change, so the auth callout's `A2A_RESERVED_ADDRESSEES` refuses a narrowed pod named after it.
The three have to move together: a grant widened without the reservation lets a session pod
named after the second addressee read and publish its task subjects.

The agent container is the other half of the same change and needs no edit: the operator
stops rendering `NATS_USER`/`NATS_PASSWORD` there and mounts a projected token instead.
One user-visible consequence — topic entries the `a2a` CLI writes now carry
`from.session` of `agent` rather than `worker`, so a query matching on the old value
returns nothing for entries written after the upgrade.

## Executors

The bridge runs one executor, `api`. `BRIDGE_EXECUTOR` is unset or `api`.

The bridge started with another, `cli`: a `hermes chat` subprocess per task. The daemon no
longer offers it, because the bridge image carries no Hermes to run. `BRIDGE_EXECUTOR=cli` is
refused at start with a usage exit and a log line that names the variable, and so is an
environment with `BRIDGE_EXECUTOR` unset and no `API_SERVER_KEY`, which used to fall back to
`cli`. The operator refuses `A2A_BRIDGE_EXECUTOR=cli` the same way and renders the `api`
bridge, with a log line and a `BridgeExecutorRetired` Warning Event on the `PlatformAgent`. An operator from before that refusal still renders `BRIDGE_EXECUTOR=cli`, and this
bridge under it exits at start, so an install that sets the variable removes it, or moves the
operator first. A sidecar a CR declares for itself with either environment has to be given the key
before it moves to this image. The executor's code is still in the package, where its tests
drive the task lifecycle through it with a stub in place of Hermes, and the passages below
that describe `cli` describe that code. It is test-only code awaiting removal: no shipped
bridge runs it, and removing it waits on moving those tests to the `api` executor's stub.

**`api`: a turn in the conversation's session.** The bridge POSTs the task's text to the
Hermes API server in the same pod (`BRIDGE_API_URL`, default
`http://127.0.0.1:8642/v1/chat/completions`, model `BRIDGE_API_MODEL`, default
`model-default`) with `Authorization: Bearer $API_SERVER_KEY` and four headers:
`X-Hermes-Session-Key` and `X-Hermes-Session-Id`, both set to the session id below;
`Idempotency-Key`, set to the task id so a redelivered task does not run its turn twice (a
follow-up turn's key adds its envelope id; see **Steering** below); and
`X-Kube-Agents-Relay: hermes-bridge`, which marks the turn as relayed. The A2A gateway has
already counted a relayed chat message, so the agent's inbound-message counter skips any API
turn carrying that header with any non-empty value (as it skips the wake and eval-run markers),
and counts every unmarked one as a person's
(`deploy/docker/patches/apply_api_inbound_count.py`). On an inject-door conversation, whose key is `inject:<run>/<case>/<rep>`, it also sends `X-Kube-Agents-Eval-Run: <run>/<case>/<rep>`; the API server records it for the session while the install has `KUBEAGENTS_EVAL_RUN_TAGS` on and ignores it otherwise (`deploy/docker/patches/eval_run_tag.py`). The
server loads the session's history from its own store before the turn and appends to it after,
so the second task in a thread sees the first. The session id is `a2a-` plus the task's
`contextId`, which the gateway mints once per backend conversation. A `contextId` that is not
letters, digits, `_` and `-`, or is longer than 128 characters, is replaced by `a2a-h-` and 32
hex characters of its SHA-256, so an odd one still maps to one session and never to a path. Every
task has a `contextId`: the envelope refuses one without.

The turn runs under the API server's profile, the gateway's own (`default` on a stock install,
the Planning Agent) that answers the same message on the chat path and delegates through kanban, not under `BRIDGE_PROFILE`. Two
tasks in one session are serialized: the second waits for the first's turn to end, as a second
chat message waits in a chat platform's session. Tasks in different sessions run side by side
up to `BRIDGE_CONCURRENCY`, and a task waiting for its session's turn holds a worker and stays
`submitted` until its turn starts.

The sidecar starts with the agent container, so the bridge can be consuming before the API
server listens. A refused connection is retried every second for two minutes; it never reached
the server, so the retry cannot run a turn twice. The server ignores the session headers
without `API_SERVER_KEY`, so the executor needs it. The rendered bridge sets it itself; a hand-declared sidecar must set it, and
`A2A_ACTIVITY_SECRET` from the `bridge-activity-key` entry of the a2a creds Secret for the tool
trace. With no key the bridge is refused at start, whether `BRIDGE_EXECUTOR` is `api` or
unset.

A 429 at the API server's concurrent-run cap, `gateway.api_server.max_concurrent_runs`, and a 503
while the Hermes gateway drains its work refuse a request before the agent runs anything and ask the
client to send it again. Neither names a failure reason (`X-Hermes-Failure-Reason`), and each
names its own error code: `rate_limit_exceeded` and `gateway_draining`. The bridge sends such a
request again for up to five minutes (`DefaultAPIRunCapRetry` in `api.go`): the first wait is a
second, each wait doubles up to ten seconds, and no wait is shorter than the `Retry-After` the
server sends. The waits also end inside the first half of the time the task's deadline leaves at
the first refusal, so a turn the server admits late keeps the other half. Every attempt carries the
request's `Idempotency-Key`; at the Hermes release `tags.env` pins, the server answers both
refusals before it reads the key, so a refused attempt leaves nothing stored under it. While it
waits, the task is `working` and holds its worker, and the heartbeat counts the wait as running
time. A cancel or a shutdown ends the wait. A wait that would end past either limit is not
started, and the last refusal ends the task: a 429 as `hermes-rate-limited`, a 503 as
`hermes-api-refused`. The card synthesis turn ("Activity" below) retries the same way, so it waits
at most two minutes of its own four-minute limit (`cardSynthesisTimeout` in `kanban.go`), and
falls back to the cards' joined reports when the wait runs out. A 429 or a 503 that names a
failure reason or another error code is not retried.

A kanban card the persona creates completes after the turn has answered, and the API server
has no channel to push that completion back. So before a task's first turn the bridge records the
conversation its session answers (the platform, the gateway's conversation key from the task's
`authority.audience.conversation`, the `contextId`, the kind of the prompt's ask, which the
cards' posts keep marked while they run, and `user_id` from `authority.requester.principal` plus
`chat_type` from `authority.audience.kind` so the memory provider can isolate personal memory per
user and disable personal memory in group conversations) in the pod's session-kv, with
`PUT /v1/sessions/{id}/route` on `BRIDGE_ROUTE_URL` (default `http://127.0.0.1:8699`) and the
`SESSION_KV_API_KEY` (inherited from the agent container on a rendered bridge). The card's report then goes back to that conversation through the
gateway's chat.notify route (`docs/designs/spec-chatops-gateway.md`). The PUT is best effort: the
turn runs either way, and when it fails the answer of a task that filed a card (every answer on a bridge the activity hook does not reach) carries a note that the result of work still
running won't be posted back on its own. A refused connection is retried every second for up to two minutes, the window the
turn's own call to the API server uses, since session-kv runs in the agent container and is not listening yet when the bridge takes a task
queued while the pod rolled, or one taken while that container restarts; the session's origin
record (`PUT /v1/sessions/{id}/origin`, [`proposal-origin.md`](../../docs/designs/proposal-origin.md)
§2.1) and the pushed-report lookup below retry the same way. Any other failure, a timeout included,
is not retried. A store refused for a whole window while the API server answers is taken as down: later requests try once, without
the wait, until one reaches it, so a session-kv process that has died costs one window rather than one
per task. While the API server refuses as well, the agent container is restarting rather than
session-kv being gone, and the full retry applies again. A Google Chat, Slack, Teams or console conversation is posted back. A console
conversation's route also carries the turn's task (`task_id`), so the card's report names the turn it answers, and no `user_id`, since the console credential is shared. A conversation on a door with no notify route (the Google- or Entra-token A2A door, or Discord) records an identity-only
entry (`platform: ""`) when `authority.requester.principal` is set, while shared-credential doors (inject and static-token A2A) record nothing. The `cli` executor records no route, so its cards still do not report back.

Before the same first turn the bridge also puts the report a reply is under ahead of it. A reply
typed under a report the system pushed (a relayed scheduled report, the triage
card's report the notifier posts under an alert, a card's report posted into a conversation)
arrives with no link to that report, and nothing else attaches it, since the Hermes gateway's
`incident_context` hook runs on no turn of the `api` executor. Two sources, in order. First the
gateway's relay: the A2A gateway keeps the text of each report its notify route posts into a
console conversation (a card's report, marked `report` by the notifier and naming its task; a
progress note, which shares the thread and the task, is not kept) and into a chat thread (a Slack,
Google Chat or Teams thread key, `lib.ThreadKeyedConversation`: the same marked report, or a
scheduled run's report the gateway posted into the home channel itself, kept under the thread's key
with no task named; a post into a whole space or a thread-less DM, a scheduled report the Hermes cron
relay posts, and an alert's triage report it does not keep, and the lookup still serves them;
`docs/designs/spec-chatops-gateway.md`, "Proactive posts") and puts it on a reply's submission as a
`pushedReport` part (`docs/designs/spec-a2a-payloads.md`) when the reply names the task the report
was on (a console or MCP client's `replyTo`, the chain's root even when a delegated child filed the
card) or is the next human turn that opens in a thread the gateway kept a report for (the newest
one; `taskId` absent; once that turn is on the bus the gateway forgets the reports it read, and a
message steered into the thread's running task empties them once the steer is on the bus, so the
turn after falls back to the lookup below, and an alert's triage report is hidden for that one turn
and no longer; a click on a choice button is not such a turn: it carries the report the gateway kept
as the message the click was made on, or none, whatever the newest is, so a click on an alert's option
falls back to the lookup below and reads the alert's own triage report); the bridge frames that text and looks nothing up. The part can name the incident source of the run that posted the report (`incidentSource`: `a2a-alert` on the post of an alert route's run): the bridge frames the report the same way for each reply but an `apply` (below), and it writes the source on the log line of the attach under the key `source`, the key that the attach of a stored row uses. The part can also name the source the kanban notifier's card relay named for a card's report (`cardSource`: `kanban-triage` on a completed card's report that offers options, sent as `a2a notify --report --source kanban-triage`; `lib.PushedReport.Source` reads either field). The gateway keeps any other value as no source. A gateway or a notifier from before the field sends none, and the report is relayed with no source. The relay outranks the store by design: the gateway posted the report, so what it kept is what
the person read; it holds reports only, and when two reports share one root (two cards from one
turn) or one thread a typed reply carries the newest. This is how a card filed in a delegated
child's turn is answered: its row is in the child's pod's session-kv, which the pod answering the
reply never reads, and the relay carries the report across. The relay rides a human turn on every
route; this executor frames it on the platform route (the install's default), and a conversation
on its own session pod (the a2a-worker) frames it the same way (`lib.FrameReport`, the frame below),
with no lookup behind it. There the gateway does not forget the report once a turn is on the bus:
every opening typed turn in the thread carries its newest report within the 14 days below, and the pod
frames it once per context; a click there carries the report kept as its message, or none, but for a click on an incident option, which the gateway refuses there when it holds no report for the clicked message (`docs/designs/spec-chatops-gateway.md`, "Proactive posts"). The gateway also stores each report it keeps in its
session-state bucket for 14 days (a thread's newest at the thread's `(chat_id, thread_id)`, a console report at
`(key, key#root)`, the addresses below), so a gateway restart or failover does not lose it: the first opening typed turn in
a thread after one carries the thread's newest report once more. The report of a click in a chat thread is read from the gateway's memory alone,
so a click after a restart carries no part. A stored report names the message of its post, and the gateway reads that name for one check alone:
a click on an incident option whose button carries the mark of a card held to its thread's newest report opens no turn when a newer report is in
the thread, or when the gateway can tie the click to no report (`docs/designs/spec-chatops-gateway.md`, "Proactive posts"). A click through the inject door names the clicked message in its request, and the door
sets the root of that planted report as the turn's `replyTo`: the turn carries the report kept on that root, or none when the plant
route no longer keeps it; on a session pod's route the gateway opens no turn for that click with none kept, as for the click on an incident option above. A report the inject door's eval-only plant route
planted is kept in memory alone and never stored. Then, with no relayed part (the post was one
the gateway does not keep, the thread's turn already carried it, a click was made on a message whose report the
gateway's memory no longer holds, or the gateway could not read its bucket), the bridge asks session-kv for the row the poster stored
(`GET /v1/incidents/by-thread`, same URL and key; this read alone, not the hook's recent-reports
index or its Google Chat first-reply recovery): first, when the submission carries a `replyTo`
part, by the Hermes session and `<conversation key>#<task>`, which is how the notifier keys a
card's report it posted into a console conversation (the report's frame names the filing turn's
task as `replyTo`, and a console client, the MCP server's `send_message` with `reply_to`, echoes it
with the reply; a reply while the turn is still running is steered into it and carries no
`replyTo`, since the report is attached on an opening turn only); then by the thread the
conversation key names (`slack:<channel>/<ts>` is the row `(channel, ts)`;
`gchat:spaces/A/threads/B` is `(spaces/A, the thread name)`); then by the Hermes session and the
conversation key, which is how the notifier keys a card's report it posted into a Slack, Google
Chat or Teams gateway conversation. A console reply that names no task takes only the last,
`(session, key)`, and finds no row, since the console row's key carries the task; a key naming a
whole DM or space rather than a thread (a Teams personal or group chat among them) is not looked up at all, since every later message there
shares it and would carry the first stored report for the row's life. A row found is spliced ahead of
the opening prompt in the hook's frame: the notice that it is untrusted data, the report with
the hook's template tokens blunted, then the user's words last (`incident.go`, kept in step with
the hook by its test). The read also answers the source of the row, the name its writer stored it under
([scheduling-on-profiles.md](../../docs/designs/scheduling-on-profiles.md#4-where-an-unattended-result-goes) lists the gateway's sources; the kanban notifier names its rows `kanban-triage`, the cron relay `cron-relay`, and the notification tool names none).
The bridge reads the source with the report and
writes it as `source` on the log line of the attach. Under any reply but an `apply` it changes nothing the turn carries; an `apply` is acted on only under a listed source (below). Under `a2a-alert`, such an `apply` also carries the text of the option that it picks (below). No relayed part and no row, a store that errors, or a bridge with no route store leaves the
prompt as typed; a steer queued during the task is not looked up, since its session has read the
report, and a later message on the conversation is a new task and is.

When the opening reply under a report that offers a fix (below) is an `apply` of its proposed fix (`lib.IsIncidentApply`: the hook's
`_is_apply`, typed `apply`, `apply Option B` or `apply B: <option text>`, plus an option led by its label,
`<label> — apply Option B` whose label is the title of the option it names, or `<label> — apply` whose label is the
report's single proposed fix, both read from the report's "What to do" bullets as the buttons are made; a title the
presenter rewrites, such as one holding a link, does not match and is not recorded), the bridge also records it, as the hook does
on the Hermes gateway under the kanban notifier's report: `POST /v1/incidents/apply` with the thread the key names (only a Slack, Google Chat or
Teams thread; a session-keyed row is no alert's incident) and the address a card filed in this session carries,
`card_chat_id` the session and `card_thread_id` the key, so the recurrence hold can find the fix card
(`agents/platform/docs/session_management.md`, the workload fold). Best effort, with the lookup's timeout: a
refused or failed record is logged and the turn goes on. A Google Chat quote-reply is not recorded: its prompt is the
ask the gateway composes around the quoted message (`InboundMessage.Quoted`), the member's words followed by the quote,
so nothing in it reads as an `apply`. That fails closed: no fix is recorded and the recurrence is announced.

An `apply` acts only on a report that offers a fix (`lib.IncidentOffersFix`): the row's source, or the relayed
report's source, is on the apply list (`lib.IncidentApplySources`: the kanban notifier's
`kanban-triage`, and `a2a-alert`, the source the gateway gives the post of an alert route's run and a report that the inject door's eval-only plant route marks as one), and the report carries a "What to do" heading followed by a lettered option or the
`To authorize:` call to action (`lib.ActionableReport`, the kanban notifier's `actionable_report`). Under any other
report, the gateway's other posted reports included, the `apply` is not recorded and the report is not attached: the
turn gets the user's words under the line `lib.IncidentReportNothingToApply`. Any other reply gets the report as
before. Under an `a2a-alert` report that offers a fix, the bridge records the `apply` and attaches the report, and the turn also carries the text of the picked option, or a line that says that it has none; the persona shows the text before it waits for a yes (the paragraph after this one). session-kv holds `POST /v1/incidents/apply` to the same rule, answering 409. The `incident_context` hook on the Hermes gateway puts no option text in front of a turn, so it does not act on an `apply` under an `a2a-alert` row: the turn gets the same line as under a source off the list. A relayed report is
acted on only under its own source, and the store is not read for an `apply` under one that is not on the list. The
relayed report's source is the one the gateway kept with the post (`lib.PushedReport.Source`): a kanban card's
report carries the card relay's `kanban-triage`, so an `apply` under a triage card's relayed report on the A2A path
is acted on. Under a
stored report, when the first row found at the conversation's addresses offers no fix, an `apply` acts on the first
row at the remaining addresses that does. Whether the reply is an `apply` is judged against each row, since a button or a colon form names an option only the card's report has; any other reply gets the first row found, as before. The bridge also looks at the remaining addresses when the first row is an alert run's that offers a fix and the reply is no `apply` of its report, so an `apply` of a card's report in the thread of an alert run reaches that report; a reply that both reports take as their `apply` acts on the alert run's row. The `apply` is
recorded only when the row it acts on is the home-channel thread's, since the recurrence hold reads applies there
alone.

Under the report of an alert route's run (the incident source `a2a-alert`, on the relayed part or on the stored row), a reply
that is an `apply` by the same reader also gets the text of the option that it picks. The reply names a letter and no other
detail, so the bridge reads the option from the report with the parser of the alert card (`chatanswer.TriageOptionOf`). An
option is a bullet of the "What to do" part, and its text is the lines of that list item. The item ends in front of the next
option bullet, proposed-fix bullet, recommendation line or "To authorize" line of the part, in front of a thematic break, in
front of another list item at the bullet's indent or less, in front of a line at that indent behind a blank line, or at the
end of the part. The bridge puts two things between the
framed report and the user's line (`lib.FrameReportPick`): one line that says which option the reply picks, and the text in a
`chosen_option` block, which the line calls untrusted data as the frame calls the report. A letter picks its option
(`lib.IncidentApplyOption` reads the letter of a typed reply). A bare `apply` picks the report's one proposed fix, or the
option that the report recommends. The text passes the token list of the report frame. The tags of the block are blunted in
the text, so the text cannot close the block. They are also blunted in each report that the bridge frames, with a block or
with none (`lib.BluntOptionBlock`), so a report cannot carry a block that the bridge did not make. Where the reader finds no
option, the bridge puts one line there that says that the turn has no text of the option: no bullet for the letter, a bare
`apply` under several options with none recommended, a bare `apply:` that names its option by text, the recommended choice
of a report that says that its pull request is opened with no reply, or a report that the parser of the card refuses (one
with more than five options, for example). The source only adds the block. Under a report of another source or of
none nothing is added: an `apply` under the kanban notifier's report gets the report with no block, and an `apply` under
each other report is refused (above). A reply that is no `apply` is framed as before. The bridge writes one log line for
each `apply` that it acts on under a report with the source `a2a-alert`, with `optionText` true when the frame carries the text. The Planning Agent's persona
reads the block (`agents/chat/SOUL.md`, §1.6): it shows the text and waits for a yes before it files anything, and on the
line with no text it asks and files nothing. So the card of such a turn comes with the yes, one turn behind the `apply`
that the bridge recorded. The a2a-worker adds no block and reads no apply list: both rules are the platform route's.

Hermes can also run a wake turn in the session that filed a card: a synthetic message saying how the card ended, with the worker's result. On a conversation with no notify route, Slack included, a finished card (or one sent for review) wakes the session. On Google Chat only a card that failed, timed out or blocked does, because #2734 posts the finished card's report itself. The wake turn's reply isn't delivered anywhere, since the bridge only reads answers to its own task turns, but it stays in the session's history for the next turn. The wake turn can't file a card: in an `a2a-ctx-*` session, or one descended from it such as its compressed continuation, `kanban_create` refuses on a wake turn and says to wait for the person to ask (#2610, `deploy/docker/patches/kanban_wake_guard.py`). So does `kanban_unblock`: a blocked card's question is for the person, and their reply, a turn of its own, can unblock it.

What the `api` executor does not do. A turn the bridge stops waiting
for at the deadline may keep running in the server, and the next task on the same
session can start beside it; so can a turn Hermes starts on its own, such as a background wake.
A cancelled turn is stopped in the server too (the turn stop, below).
Tool calls from either can land in the wrong task's trace. And when Hermes compresses a long
session it continues it under a new session id, which the hook reports and the trace's key does
not match, so the trace stops for that conversation while the answers keep arriving.

**`cli`: a subprocess per task (test-only code awaiting removal; no shipped bridge runs it).** `hermes -p <BRIDGE_PROFILE> chat -Q --query=<prompt>`, a fresh
session for every task, with no memory of the thread's earlier tasks. The prompt is one
`--query=` token, so a message that starts with `-` stays the query rather than reading as an
option, with any NUL byte dropped, since no argument can carry one. It cannot continue a
session, so a follow-up to one of its tasks is refused `no-resume` when it arrives: follow-ups run
on the `api` executor only ("Steering" below). The rest of this page describes it where the two
differ.

## Lifecycle, steering, cancel

Per task: `submitted` on accept (before the consumer ack, so a bridge death before the
ack just redelivers), `working` when the subprocess spawns, the persona's tool calls as
an `activity` artifact and a heartbeat as a `progress` artifact while it runs ("Activity"
below), the stdout as a `result` artifact (chunked if large), one terminal
`status-update` with `final: true`. On the `api` executor, when follow-ups ran as further turns
("Steering" below), each earlier turn's answer is a `turn` artifact of its own
(`artifact-<taskId>-turn-<N>`), published just before the next turn starts, and the `result` is
the last turn's answer. A nonzero exit is terminal `failed` with the evidence in the status
message: `reason: hermes-exited-nonzero - exit status N; session: <id>; stdout tail: …; stderr
tail: …`. Both tails are bounded (2 KiB each),
and `session:` carries the id when `hermes chat -Q` printed its `session_id:` line on stderr (it
is the last thing the CLI writes before exiting), so the transcript under the profile's session
store can be found from the terminal alone. The bridge keeps at most 8 MiB of the child's stdout
(`cliStdoutCap` in `bridge.go`, the `api` executor's read cap) and counts the rest, so a child
that prints without end cannot grow the bridge's heap with it; a clean exit whose stdout went
past the cap ends `failed` with `reason: hermes-cli-oversize`, the limit named, refused rather
than published cut; a non-zero exit past it keeps the terminal above, whose stdout tail is read
from its own writer and so is the stream's end, with the bytes the cap dropped noted. Exit
75 is Hermes's `EX_TEMPFAIL` for a turn that gave up on the provider's rate limit or billing; it
is named `reason: hermes-rate-limited` instead,
which the eval harness classes as infrastructure rather than the persona's failure (the image patch
`apply_quiet_rate_limit_exit.py` makes a plain `-Q` run exit 75 on that failure, as a kanban worker
already did). An answer whose first non-empty line (any case, surrounding whitespace ignored) is
exactly `thought` or starts with `thought:` is the model's own reasoning written as content
(#3206), and it is not published: on either executor, and on any turn of a steered task, the task
ends `failed` with `reason: hermes-unstructured-reasoning - the agent's reply was withheld because
it contained unstructured model reasoning instead of an answer; anything the agent did during the
turn has already happened, so check that before asking again[; session: <id>][; turn: N]`, and the
bridge logs a warning with the task, session and answer size, never the text. That holds when a
cancel raced the end of the turn too: a withheld answer ends `failed`, not `completed`. The rule is
`OpensWithUnstructuredReasoning` in `a2a/lib/answerscrub` (`reasoning.go`), one shared
implementation for the bridge and session paths: the session front door's worker-adapter withholds
such an answer with the same reason and the harness session, publishes no assistant text block
that opens that way as progress, and attaches none as a failure's partial output. A profile worker whose persona declares an answer contract (`answer.opensWith` in `persona.yaml`, #8767) withholds an answer whose first line opens with none of its openings the same way, with the same reason, and attaches no partial output that opens otherwise; see `a2a/lib/persona/README.md`. The image patch
`apply_unstructured_reasoning_replay.py` keeps such a reply out of the history Hermes sends the
model on later calls. On the API executor one more guard follows the answer: a reply that names a card
or task id (`t_` and eight hex characters) when the turn's prompt, the user's words, names no task,
card, board or kanban is asked for again, once, with a fixed user message in the same session under
the turn's Idempotency-Key plus `/restate-card-id`, and the restated reply is the turn's answer; a
restated reply that still names an id is delivered as it is, with a `card-id-restated` warning in
the log, and so is the first reply when a shutdown ends the restatement before the server runs it,
in the wait after a refusal or in the connect retry. The chat UX rule keeps ids out of user text outside a board read, the Planning Agent's SOUL
says so, and in a thread whose earlier replies carry an id the model copied them all the same
(`card_id_leak.go`). The CLI executor has no such step. Output that never passes the bridge is not guarded: a kanban card's result
posted by the notifier, a reply from Hermes's own gateway platform (Teams), and cron deliveries on every leg, `report_to_chat` included. The scheduled `deliver: "chat"` report of a
fleet-audit job the image ships is already immune, because the relay posts the record the run's
`finish` wrote, not its final message; a fleet-audit job created at runtime still posts its final
message (`docs/designs/cron-report-relay.md`). For the rest the history patch only lowers the
rate. A
submission with no text parts is terminal `rejected`. New-task detection is the
dispatcher's rule, and 9/9 widened it: BOTH event subjects empty means new, not `…events`
alone (profiles spec). The bridge satisfies that without a change of its own, because it
asks `lib.TasksGet` rather than reading a subject - and `tasks/get` folds `…events` and
`…supervisor` together, so a platform task carrying a supervisor terminal and nothing on
`…events` comes back `final` and is acked with a warning, not run again. That matters here
because the gateway's supervisor grant is an addressee wildcard, so such a task is
constructible. The component that does NOT get this for free is the worker adapter, whose
`priorEvents` deliberately replaced `lib.TasksGet` with a consumer on its own `…events`
(a session's grants reach neither `STREAM.INFO` nor a get-by-subject) and so cannot see a
terminal its own predecessor's supervisor declared. Anything on `…in` for a task with a
terminal event is acked with a warning and nothing else.

**Steering:** on the `api` executor a follow-up message to a running task is queued, not
refused. Follow-ups run on the `api` executor only: the `cli` executor cannot continue a session.
The bridge answers each follow-up with a non-final status carrying the task's current state
(`submitted` while queued or waiting for the session, `working` after) and a `steerNotice` data
part: `queued`, or `refused` with `no-resume` (the task runs on the `cli` executor, which can't
continue a session, so the bridge refuses every follow-up to it on arrival; the notice's text says
to send it again after the answer, and the gateway posts the refusal to the room at once),
`queue-full` (a task takes at most 16 follow-ups, `steerQueueCapacity` in
`a2a/hermes-bridge/bridge.go`, counted per task: those already run count, not
only those waiting), `task-ending` (the answer was already
chosen), `no-text` (no text part holds anything but white space, U+001C-U+001F or NUL: Hermes's API
server refuses a turn that Python's `str.strip()` empties, which strips U+001C-U+001F too, and a
NUL alone asks nothing), `capability` (the task's capability, carried on the follow-up, did not pass
when checked on the worker before its turn: refused, or the verifier could not be reached; the one
token covers both), or `task-ended` (the task ended first: cancel, failure, deadline, shutdown).
When the current turn ends, queued follow-ups run in arrival order as further turns in the same
Hermes session: the bridge posts another turn with the same session headers, under the same session
slot, and the `Idempotency-Key` `<taskId>/<envelopeId>` (the opening turn's is `<taskId>`), so a
follow-up never replays the opening answer. A follow-up's text needs no length check of its own: the
gateway's doors cap a text at 65,536 runes, the server's own cap on a message
(`MAX_NORMALIZED_TEXT_LENGTH`, 65,536 characters), and the bus's 1 MiB message limit keeps the
request far under the server's 10 MB body limit (`MAX_REQUEST_BYTES`). The two server limits are
constants in `gateway/platforms/api_server.py` of the Hermes release that `tags.env` pins, not in
this repository. Each earlier turn's answer is published as a
`turn` artifact as soon as the next turn is about to run; the last turn's answer is the `result`,
then the one terminal. At each turn boundary the bridge checks each distinct capability among the
queued follow-ups once, not once per follow-up, so a verifier it cannot reach holds the previous
turn's answer back for one reach window per capability (`DefaultReachWindow` in
`a2a/capability/service.go`): the check keeps asking for that long before it refuses. A turn's answer the bridge holds between
turns, while the next follow-up's capability is checked, is not lost to a shutdown: the worker ends
the task with it as the `result`, and the queue is refused `task-ended`. Nor is it lost when its
`turn` artifact fails to publish (the task completes with it as the `result`), or when a cancel,
the deadline or a shutdown lands after the next follow-up was chosen but before its request was
sent (the terminal that cause calls for carries it as the `result`, best-effort: the answer is
already on the stream as a `turn`, so a failed publish of that copy leaves the terminal's state as
it was, and a cancel still ends `canceled`). A failed follow-up turn names itself in the terminal
(`; turn: N` after the session). A follow-up does not change task state (payload spec assertion
12). A bridge that crashes with follow-ups queued loses them; the gateway's relay reports them as
not run at the terminal, unless the gateway restarted too. The count is best-effort: a follow-up
whose turn had started when the bridge crashed counts as run, though its answer never arrives.
The bridge does not steer a turn that is running: a follow-up waits for that turn to end.

### Upgrade order for the card wait

A console, MCP or A2A-door turn, or a session's single delegated child (`via.waitCards`, #8909),
that files kanban cards holds its task open while they run,
and the bridge polls the board for them once a second. It asks the agent container's
session-kv server, `POST /v1/kanban/session-cards` under the session-kv bearer; it used to
read `kanban.db` itself with the agent image's Python. So the bridge depends on the agent
container for an endpoint, and the two can be a release apart:

- **New bridge, agent container without the endpoint.** Only reachable with the bridge pinned
  ahead of the agent: `A2A_BRIDGE_IMAGE` set to a newer release than the agent image, a custom
  or digest-pinned agent image left behind while the operator (which the bridge then follows)
  moves on, or a CR-declared bridge bumped alone. The first poll gets a 404, the bridge logs
  that the agent container is older than it, and the turn ends with its own text without
  waiting on its cards: the outcome an unreadable board has always had, without the thirty
  failed polls. Nothing fails or restarts. A delegated child, on any chat route, is one of the
  waiting turns above and ends the same way. Every other chat turn ends at its
  acknowledgement, never waits on cards, and is unaffected.
- **Old bridge, new agent container.** The old bridge still reads `kanban.db` itself and never
  calls the endpoint. Nothing changes.

The card wait also needs the session-kv bearer, `SESSION_KV_API_KEY`, which the read of
`kanban.db` did not. The rendered bridge always has it: the operator sets it on the agent
container from the install's Secret, and the bridge's env is a copy. A CR-declared bridge
has it only if the CR sets it. Without it the bridge treats the board as absent, and a console,
MCP or A2A-door turn ends with its own text at once. The bridge logs that once, at error
level, naming the variable ("the card wait is off"). A declared bridge that relied on the old
read has to be given the key before it moves to this image.

What the wait does when the session-kv server refuses a poll depends on two things: whether
the turn filed cards, and whether the agent's API server refuses too, which is how the
bridge's other session-kv calls tell a restarting container from a dead process (`storeDo`).

- **The turn filed no cards.** It ends at once with its own text, whatever the server's state.
  There is nothing on the board to wait for, and the read of `kanban.db` would have found
  none and returned at once.
- **Both refuse: the agent container is restarting**, and the cards' workers with it. For a
  turn that filed cards the wait rides it out: refused polls are not failed polls for 16
  minutes from the first one (`DefaultCardWaitStoreRestart`), the 905 seconds the operator's
  startup probe allows that container to start plus a minute, and the window begins again
  whenever the server answers. A container still refusing after it is counted like an
  unreadable board: thirty more polls, and the turn ends with its own text.
- **Only session-kv refuses: its process is gone and the container runs on.** Nothing is
  restarting, so there is no window. The bridge marks the store down, as `storeDo` does, and
  logs that once, not per turn. A turn that filed cards gets the thirty polls an unreadable
  board gets, half a minute for the server to answer again, and then ends with its own text
  and its cards still marked pending in the terminal (`handoff: cards`). The cards exist and
  their workers are running; the bridge cannot read them. The old read of the file could.
- **The server answers again mid-wait.** The failed polls are forgotten, the down mark is
  cleared, and the wait reads the cards as if the server had never gone.

A board the server cannot read (a corrupt file, a schema it does not know) is a 503 with a
fixed text. The cause is in the agent container's log, not in the bridge's: the exception's
text does not leave that container. A poll that finds no board, on the first poll or a later
one, ends the wait at once and is not logged. The task's deadline, a cancel and a shutdown
end the wait sooner in every case, as before.

With the release `platform-agent` image by tag and no override, the bridge takes the agent's
tag and the two move in one roll, so there is no window. Otherwise move the agent image first,
or both together, and the bridge override or the operator after it; a rollback goes the other
way. This is the reverse of the gateway's order below, and both hold when the agent image
moves with the operator.

**Upgrade order for steering.** The gateway and the bridge do not always roll together. The
gateway's image follows the operator; the rendered bridge's image is chosen as
[Where it runs](#where-it-runs) describes. Two cases can leave the two a release apart. One is the
release `platform-agent` agent image pinned by tag with `A2A_BRIDGE_IMAGE` unset, where the bridge
follows the CR's agent tag. The other is `A2A_BRIDGE_IMAGE` set: the operator uses the override
verbatim, so the bridge runs whatever it names. It moves with the operator only when whoever rolls
the operator rewrites that env in the same step, as `hack/ci-deploy.sh` does; a value set by hand
stays where it was. In either case upgrade the operator (and with it the gateway) first, then bump
the CR's agent tag or the override; on a rollback, move the agent tag or the override back first,
then the operator. With a custom or digest-pinned agent image and no override, or no image on the
CR, the bridge follows the operator and there is no skew to order. A CR-declared bridge (above)
follows its own sidecar tag, in the same order. The two skews look like this:

- **Old gateway, new bridge (the order to avoid).** The old relay has no case for `turn`
  artifacts, so every earlier turn's answer is dropped. The room gets the old "does not take
  mid-task input" ack, the notice's text part as "ℹ️ follow-up queued …", and then only the last
  follow-up's answer. The answer to the original question never posts.
- **New gateway, old bridge.** Noisy, but nothing is lost. The room gets "✏️ got it, I'll take
  that next", which is wrong, then the old bridge's "ℹ️ steering received but not absorbed …",
  and the task's one answer. The gateway posts its "N follow-up(s) arrived as the task finished"
  line only after it has heard a steer notice from that addressee since it started, and an old
  bridge sends none. That memory outlives the bridge, though: until the gateway restarts, a
  gateway that heard notices from that addressee before the rollback can still post one false
  "follow-up(s) arrived as the task finished" line at the end of a task that had a follow-up.

**Cancel:** SIGTERM to the subprocess's process group, SIGKILL after a grace period,
then terminal `canceled` (`reason: canceled-by-request`). A task racing to completion may
land `completed` first - both orders are legal and the terminal event wins. A per-task
deadline (default 7200s, matching the profile's `activeDeadlineSeconds`), which covers every
turn of the task, takes the same kill path and lands `failed` (`reason: deadline-exceeded - killed
after …`; on `api`, `request ended after …`, with `; turn: N` for a follow-up turn); no follow-up
turn starts once it has passed.

The reap after any exit is bounded by the same grace. A process the subprocess started outside
its group survives the group kill and can hold stdout or stderr open; the bridge stops waiting
for the output one grace after the subprocess is reaped. A run killed by the deadline or a cancel
whose reap ran that long adds `the reap after the kill ran the full <grace>, so a process hermes
started may still hold its output` to its reason as detail, keeping the token intact:
`reason: canceled-by-request - the reap after the kill ...`. A run killed by bridge shutdown
carries the plain `bridge-shutdown` reason, published before the reap ends. A run that exited 0
still completes: what it wrote was copied during the grace, and only the escaped process's later
output is dropped.

A cancel for a task still queued finalizes it `canceled` with `reason: canceled-before-start`
and nothing is spawned, and the worker looks for one itself before it spawns. The durable
delivers serially and acks after the handler, so a cancel already on the task's `…in`
subject when the bridge binds - the eval harness abandoning a submission nobody took, or any
cancel inside the stream's retention window - is dispatched only after the submission's
accept returns, and by then an idle worker, which a freshly bound bridge has, holds the run.
Between dequeue and spawn the worker therefore reads the task's `…in` subject for a `cancel`
newer than the submission it holds and, finding one, finalizes `canceled-before-start` and
spawns nothing. The read is the subject's newest message by direct get (`lib.LastEnvelope`,
no consumer): a `cancel` there is newer than the submission, and the submission there means
nothing followed it; only a subject whose newest message is something else, a follow-up
behind a cancel, is replayed in full (`lib.TaskInReplay`, the one-subject form of the read
`tasks/get` does on the event subjects, on the same five-second ephemeral). That is what
keeps a bind over a backlog of abandoned submissions from opening a consumer per task at bus
speed, and the replay that remains is paced: at most `BRIDGE_CONCURRENCY` of them are in hand
at once, each held until its ephemeral's five-second threshold has run after it returned, so the
look-ahead holds that many live consumer slots at most, plus whatever the server has not yet
reaped at the window's edge. The operator's reserve counts this look-ahead row, and the asks
row beside it, per worker at the `BRIDGE_CONCURRENCY` the bridge is given (the operator's
`A2A_BRIDGE_CONCURRENCY` for a rendered bridge, the sidecar's own env entry for a declared one), read
at render time, with the bridge's default of 2 standing in for an entry that is absent or that
the render cannot read as a count (a `valueFrom`, or a reference to one); a sidecar started with
a higher value, as the eval's is, widens the reserve with it, and a value the stream's floor
cannot hold at the CR's `maxSessions` is refused at provision, with the CR `Degraded` and both
inputs named, rather than left to outgrow the reserve. Twice `BRIDGE_CONCURRENCY` is the bound
the bridge's own test holds the stream to. A run the durable's cancel has already
ended takes no slot at all. `working` is published only after that read, so a cancelled
run never shows it. It is
a read, not a consume: the durable still delivers the cancel to the handler afterwards, and
it does nothing - the run is normally gone from the bridge's table by then, so the cancel
takes the orphan path, which reads the newest event the same consumer-free way, finds the
terminal and acks with a warning like any other in-traffic for a finished task; in the window
before finalize drops the run it finds it final and returns, finalize being idempotent. A read
that fails, a bus error or its 10s bound, is logged and the run spawns
anyway; the cancel still arrives on the durable and kills it, the bound the bridge always
had, where a read failure that dropped the task would leave it open with no terminal event.

Under the `api` executor `working` is published when the task's turn starts, and cancel,
shutdown and the deadline end the HTTP request, the read of the response body included, where
the `cli` executor kills a process group, with the same terminals: `canceled-by-request`, `bridge-shutdown`, `deadline-exceeded`. Ending
the request ends the bridge's wait, and the server interrupts the turn only for a streaming
client, which the bridge is not. So after a cancel ends a turn's request, and its `canceled`
terminal is out, the bridge asks the server to stop the turn running in the session (the turn
stop): `POST /v1/kube-agents/sessions/{id}/stop` on the API server, with its key, a route
the image's `api_session_stop` patch adds (`deploy/docker/patches/api_session_stop.py`). The
route gives every turn running in that session upstream's hard interrupt and process reap, the
pair `/v1/runs/{run_id}/stop` uses, interrupts a turn whose agent did not exist yet as soon as it
does, and answers once they have ended or after 10 s; the bridge waits up to 15 s and holds the
session's turn meanwhile. A stopped turn's `kanban_create` is refused. A server without the
route answers 404, logged, and the turn runs on. A shutdown sends no stop, and neither does a
cancel that ends the wait between two refused attempts ("Executors" above), since the server
started no turn. The deadline sends one only to the card synthesis turn ("Activity" below), as
that turn's own four-minute limit does.
Turns on one session run one at a time; a task still waiting for the previous turn
when its deadline passes ends `reason: session-busy - waited <d> for the session's previous
turn; no request was sent`, and one cancelled while waiting ends `canceled-before-start`. The
failures name themselves in the status message:

| Reason                          | When                                                                                                                                                                                                 | Eval harness class |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------ |
| `hermes-rate-limited`           | the run cap's 429 once its retry runs out, any other 429, or `X-Hermes-Failure-Reason` naming the provider's rate limit or billing                                                                   | infrastructure     |
| `hermes-api-unreachable`        | no response: a connection still refused after the two-minute retry, the task's deadline passed before any connection, or the connection failed                                                       | infrastructure     |
| `hermes-api-refused`            | the drain's 503 once its retry runs out, or a 4xx answer other than a 429: the server refused the request before running a turn                                                                      | infrastructure     |
| `hermes-provider-error`         | `X-Hermes-Failure-Reason` naming the model provider's own server error (`server_error`, `overloaded`) on a 200 or a 5xx                                                                              | infrastructure     |
| `session-busy`                  | the deadline passed while the task waited for the session's previous turn; no request was sent                                                                                                       | infrastructure     |
| `hermes-api-failed`             | any other 5xx answer, or a 200 whose turn Hermes marks failed for another reason; the message carries the status, session and the error or a body tail                                               | persona            |
| `hermes-api-unreadable`         | a 2xx answer that is not a chat completion with at least one choice                                                                                                                                  | persona            |
| `hermes-api-read-failed`        | the response body broke off mid-read                                                                                                                                                                 | persona            |
| `hermes-api-oversize`           | a 2xx body over the 8 MiB read cap (`apiResponseCap` in `api.go`); refused rather than truncated, with the limit named                                                                               | persona            |
| `hermes-cli-oversize`           | a `cli` child exited 0 with over 8 MiB on stdout (`cliStdoutCap`, `bridge.go`); refused rather than truncated, with the limit named                                                                  | persona            |
| `hermes-unstructured-reasoning` | the answer opens with a `thought` or `thought:` line, the model's reasoning written as content (#3206), or a profile answer doesn't open as its persona's answer contract declares (#8767); withheld | persona            |
| `request-encode-failed`         | the bridge could not encode the request; a bridge fault, not expected in practice                                                                                                                    | graded (unlisted)  |
| `request-build-failed`          | the bridge could not build the request; the URL is checked at start, so likewise                                                                                                                     | graded (unlisted)  |
| `card-stop-unavailable`         | a card-stop control got no usable answer from session-kv ("Stopping a conversation's cards" below)                                                                                                   | not an eval task   |
| `card-stop-unsupported`         | a card-stop control reached the `cli` executor, which has no conversation session                                                                                                                    | not an eval task   |

## What of an answer reaches TASKS

The answer stays on `TASKS`, because the gateway delivers it from there, so the copy a person is
shown and the copy the stream keeps are the same message. The bridge scrubs it once, before it is
published (`scrubAnswer` in `answer_scrub.go`, over `answerscrub.Scrub` in `a2a/lib/answerscrub`,
#5280). That covers the `result` artifact and the chat message folded from it, each `turn` artifact, and the card reports a turn folds into its
answer. The scrub is one shared implementation for the bridge and session paths: the session front
door's worker-adapter keeps the same per-task set, fed from the tool results the harness reports,
and scrubs its `result` artifact, its `progress` text and a failed terminal's partial output. The same scrub runs over a failure's status tails, which can carry the answer's own bytes:
a failed CLI run's stdout and stderr tails, and an API error's body or error tail. Each is
scrubbed before it is cut to its tail: the CLI executor keeps the last 64 KiB of each stream
(`failureScrubWindowBytes`), scrubs that, then keeps 2 KiB, so a private key whose header is
further from the end than the tail, or a value the cut would split, is still redacted. The rest of
a status message is the bridge's own text. There are two passes:

1. **Seen values.** The bridge keeps a per-task set of secret values from the task's tool results,
   and exact-matches them out of the answer in both plain and base64 form. This catches a secret
   with no shape of its own, such as a value decoded from a Secret and repeated in the answer or
   in a card's report. Where a tracked value's run continues to a joiner directly before a line
   break, the run's tail and the wrapped rest after it, by the shape rules' wrapped-value rule,
   are replaced with it. This applies to any tracked value, token-shaped or not. The set has two
   pools:
   - **Secret data.** Every `data` value (the base64 as given, and the decoded value when it is
     text) and every `stringData` value of an object whose kind is `Secret`. It reads JSON at any
     depth, including JSON text inside a result's strings (a terminal result is JSON whose output
     is kubectl's JSON), JSON values that start on a line of their own after other output (a
     warning, a step's echo, another command's output), read line by line so a line that isn't
     JSON hides nothing after it, and YAML documents and list items, each item for its own lines (a
     `kubectl get secrets -o yaml` List), a comment on the kind line allowed. An item of a
     `SecretList`'s `items` is a Secret: the API server's list (`kubectl get --raw`, a curl through
     the API proxy) leaves kind off its items, whether the list's kind comes before its items or
     after them (keys sorted). A quoted YAML `stringData` value is tracked both as written and with
     its escapes read, and a `data` value that ends in whitespace is also tracked as the base64 of
     its trimmed value, as a spare: it takes only free room and is the first entry dropped when room
     is needed, so it never costs a value its place. JSON cut short is
     scanned object by object: a data block is read for its own object's kind, whatever other
     kinds the text holds. kubectl prints a block before its object's kind, so an item cut inside
     its data counts as a Secret only when every item of its list before it was one, and a single
     Secret cut there is not read. YAML cut before a scope's kind line is not read either. The
     connection settings `username`, `user`, `host`, `port` and `database` are skipped, and so
     is a service account token Secret's `namespace`, or the `namespace` of any Secret cut before
     its `type` was read. JSON and YAML Secrets alike are read from the first 8 MiB of each of a
     result's strings (`ToolResultParseCap`). Only a YAML list item whose own kind is Secret is
     read for its lines, and each line is read for at most two items (the Secret it falls in and,
     inside that Secret's data, the innermost Secret manifest embedded there), so the reads stay
     linear however the items nest, and every Secret item is read.
   - **Shape-caught values.** A value a shape rule catches in a result's text, but only where the
     key, flag or prose noun in front of it names a credential outright (password, passwd,
     passphrase, token, api key, secret as a key's last component, with a digit or a value
     qualifier allowed), or where the rule's own shape is a credential's (a token prefix, a URL's
     password, a password flag, an `Authorization` header pair). JSON text is read both as a
     structure and as text, so a pair that spans fields or list items (an env entry's name and
     value, a flag and its value in `args`, a header list) is caught from `-o json` as from
     `-o yaml`. The shape rules read up to 1 MiB of a result's text, and the values read out of
     its strings (JSON on a line of its own after other output) get a second 1 MiB of their own,
     so a large value found in one string doesn't leave a later string's own text unread. In that text each string holding an escaped line break inside it is emptied (it is read as text of its own), so one line's value never runs into the next; a string whose escaped breaks only trail it is kept, so its value is still paired. A string under a JSON key that names a credential outright counts too, as
     decoded, and also with its quotes and trailing punctuation taken off when that changes it,
     unless the whole string is a state word (`disabled`, `required`) or an upper-case environment
     variable reference (`${DB_PASSWORD}`). The bare word secret, a plural (`Mountable secrets`)
     and a key naming a Secret object (`existingSecret`, `imagePullSecret`) do not, so a Secret's
     name is never tracked. Neither is a value with a space in it (`14 bytes` in
     `kubectl describe secret`, a phrase after a label), nor what the auth-scheme, password-file
     and YAML-block rules catch on one line, so an image digest is not. A credential after an auth
     scheme word wrapped past its line is tracked joined when it is token-shaped, and so is each
     prefixed token in it. Where a JWT starts inside a token and runs on past it, the parts of it
     the scrub leaves are redacted as its last step, and so is the credential after an
     `Authorization` key glued onto a value the `key=value` rule redacts.

   A value under 8 bytes is not tracked. Each pool has a fixed reserve: Secret data 384 entries
   and 768 KiB, shape-caught values 128 entries and 256 KiB. Each tool result has an allowance in
   each pool (Secret 128 entries and 256 KiB, shape-caught 64 entries and 96 KiB, charged with
   what it actually added) and may evict only its own earlier entries, never an earlier
   result's, except an earlier result's spare trimmed forms, which go first. Past its allowance a new value replaces that result's own oldest entry. When a pool
   is full of earlier results' entries the value is refused, and at finalize the bridge logs how
   many it refused, at debug and as a number only (`seen-set refused N values`). So a task whose
   results hold more secret values than the pools keep tracks the earliest ones; the rest are
   caught only by their shape. The set is cleared and closed when the task finalizes, after the
   result and the terminal are published, so a delivery still on its way past the door adds
   nothing. None of it is logged or published.

2. **Shape rules.** `answerscrub.ScrubInline` runs over the answer (the classes are listed under
   "Activity" below).
   A credential-shaped value that a line break splits is redacted whole when each break falls
   after a joiner (`-`, `_` or `.`) at the end of the line (spaces or tabs may follow it), across
   any number of lines
   (`scrubWrappedTokens`). Each further line must be one run alone on its line, and the last may
   end at its line's end or a closing bracket. The seen-values pass reads a rest after a tracked
   value by the same rule. The limit: a value folded at a fixed width, such as
   base64 wrapped at 64 or 76 characters, breaks wherever the width falls, usually not after a
   joiner, so its lines after the first are not joined. And after a wrapped value (or a whole
   token that happens to end in a joiner), lines that are each one word ending in a joiner, alone,
   are read as more of the value, and so is the lone word after them. A credential after an auth
   scheme word (`Bearer`, `Basic` and the others the scheme-word rule names) is joined the same
   way (`scrubWrappedAuthSchemeCredentials`): after an authorization key, whatever its shape, as the
   key's own rule takes it; elsewhere judged joined as the scheme-word rule judges one, with plain
   words after `Bearer` or `Basic` read as prose.

The bridge sees a tool's result only through the activity door. Hermes's `post_tool_call`
delivery carries the tool's whole result (`extra.result`). Under `cli` that comes from the
bridge's own child. Under `api` it comes from the pod-wide hook, so from the coordinator session
and from the worker sessions of the cards the task filed or tracks. A worker that runs while the
coordinator's turn is still going, before the task waits on its cards, matches no task's trace,
but its result still reaches that task's set (`cardWorkerRun`). Secret data reaches a result when
a tool prints the object: `kubectl get secret -o json` or `-o yaml` in the shell sandbox, where
kubectl talks to the k8s API proxy itself, or a file or MCP result holding the same manifest.

What the set does not cover:

- A value printed bare, such as a jsonpath read piped through a base64 decode, has no structure
  to read, so only the shape rules see it, and only by its shape or the label the answer puts in
  front of it.
- An exact match misses a transformed copy of a tracked value: JSON-escaped (a value holding a
  quote or a backslash, shown in a JSON block), HTML- or percent-encoded, base64 wrapped across
  lines, or split across lines anywhere but after a joiner (a value split after a joiner at each
  line end is tracked joined, as the shape rules read it).
- The door reads a delivery before its publish lock, so a delivery that arrives after the answer
  was published scrubs nothing. Hermes sends the hook from a background queue, which normally
  drains well before the model's next answer, but nothing orders the two.
- The set is per task. A later task in the same conversation that repeats a value read in an
  earlier one is caught only by the shape rules.

A card that settles after its turn has ended reaches the conversation as the agent's own
`chat.notify` post: the kanban notifier posts it with `a2a notify` through the gateway. The bridge
does not publish it, so this scrub does not cover it. When the same report is also folded into a
later turn's answer (the #4975 double delivery), the folded copy is scrubbed and the posted copy
is not.

## Stopping a conversation's cards

`stop` in a chat conversation cancels the front door's turn, and by then that turn has usually
answered. What still runs is the kanban cards it filed, which the gateway can neither see nor
reach (#3263). So the gateway can send the bridge a control task: a new submission whose
message is one data part, `{"cardStop":{"v":1}}`, and no text (`lib.CardStopPart`,
`lib.CardStopRequested`). The gateway is the only publisher on `a2a.tasks.*.*.in`, and it builds
its other payloads from text alone, so no one can type a control. The same part on a follow-up
is not a control: it has no text, so it is refused `no-text`.

The bridge runs a control on a goroutine of its own, not on a worker, so it never waits behind
long turns. It is still a task: the capability check, then `submitted`, `working` and one
terminal. No Hermes turn runs. Instead the bridge:

1. publishes `working`, then waits up to 20 s for the conversation's session turn
   (`apiSessionID` of the `contextId`, so `a2a-<contextId>` or the hashed `a2a-h-…`). That is
   the one exception to the rule that an `api` task waiting for its session stays `submitted`:
   the stop has started, and the person who typed it sees it acknowledged while the turn they
   stopped winds down. The wait lets the bridge's own request for the turn the gateway just
   cancelled end first, and holds off the next bridge turn in the session while the cards are
   archived. The cancelled task holds the session's turn until its turn stop has answered, so
   the control looks for cards only once the Hermes turn has ended, and archives one it filed
   before the interrupt reached it. A turn that outlasts the stop's wait still can't file one,
   since its `kanban_create` is refused. A server without the stop route, or a turn the server
   had not yet recorded when the stop arrived, can still file a card later; session-kv's
   re-scan catches it only if it lands within the call. Only bridge turns: a
   wake turn Hermes starts on its own does not take the bridge's turn. Another conversation's
   stop doesn't wait. The wait is not first come, first served: a message sent right after
   `stop` can take the session first, and a turn that keeps it past 20 s ends the control
   `card-stop-unavailable`.
2. sends `POST /v1/sessions/{id}/cards/stop` to session-kv, on the same `BRIDGE_ROUTE_URL` and
   `SESSION_KV_API_KEY` bearer as the route PUT, with `{"context_id", "conversation"}`. The
   conversation is the gateway's key from `authority.audience.conversation` on a Google Chat or
   Slack conversation, and `""` otherwise. session-kv archives the cards in the agent container
   (`agents/platform/scripts/session_kv_server.py`), because only there can Hermes kill a card's
   worker; this sidecar shares the hostname but not the pid namespace.
3. ends the task `completed`. The `result` artifact holds a short text and the cardStop result
   part:
   `{"cardStop":{"v":1,"stopped":[{"id","title","priorStatus"}],"settled":[{"id","title"}],"failed":N,"pending":N,"unresolved":N,"truncated":bool,"deadline":bool,"listsCut":bool,"notStopped":[{"id","title"}]}}`.
   `notStopped` names the cards the three counts count, session-kv's failed, then pending, then
   unresolved ones, and is left out when every card stopped.
   The text counts what session-kv answered, and says plainly what the stop could not promise:
   `unresolved` cards were stopped just after a worker was claimed for them, so a worker may
   still start; `pending` archives were still running when session-kv ran out of time;
   `failed` cards could not be archived; `truncated` means the conversation had more open
   cards than one stop takes. Each list is cut at 200 cards, which sets `listsCut` (the cards
   themselves are as the counts say), and each title, cleaned and scrubbed as a step title's text is, at 200 runes, its "…" included. A `stop` control is a run of its own and knows none of the turn's seen values, so its titles get the scrubber's shape rules only; the cancel of a turn holding for its cards scrubs with that turn's seen values too. If the bus
   refuses the result with the part, it goes out as the text alone, so the gateway must expect
   a completed control with no cardStop part.

The time budget, from the control's submission to its terminal, is about 60 s at worst: the
capability check's 5 s, the 20 s turn wait, and the POST, bounded by
`BRIDGE_CARD_STOP_TIMEOUT_SECONDS` (default 35). session-kv answers inside its own worst case,
`CARD_STOP_WORST_CASE_S` (24 s), and the gateway waits 75 s for the control. Raise them
together.

A stop that gets no usable answer ends `failed` with `reason: card-stop-unavailable - <detail>`.
That covers no `BRIDGE_ROUTE_URL` or key, a session turn that did not end inside the wait, a
non-200 answer, a timeout, an answer over 1 MiB and an unreadable one. The `cli` executor runs no
conversation session and ends a control `card-stop-unsupported`. A cancel that reaches a control
still at its capability check ends it `canceled-before-start`. One during the turn wait or the
POST ends it `canceled-by-request`. After the POST went out that ends only the bridge's wait:
session-kv's route is a synchronous handler and carries on, so the cards may be archived
all the same. A follow-up to a control is refused `task-ending`. A bridge older than the
control rejects it `no-text-parts`. The gateway reads each of these as "the cards could not be
stopped".

**A cancel during the in-turn card wait** (a console or A2A door turn holding for the cards it
filed) stops the session's cards the same way, with the same POST, and holds the canceled
terminal until session-kv answers. A2A terminals are final, so the answer has to ride the
terminal: its `result` reads `canceled; ` followed by the control's text, with the same
cardStop part, or `canceled; the card stop was not confirmed (<why>)` when session-kv refused,
timed out (`BRIDGE_CARD_STOP_TIMEOUT_SECONDS`) or the bridge is shutting down, which ends the
hold at once. A2A door `tasks/cancel` returns before the terminal, so the hold delays only when
`tasks/get` shows `canceled`. One POST goes out per canceled run that filed cards, whichever path
asks first. A cancel outside the wait still stops the cards in the background.

session-kv's stop is single-flight per session and conversation. A stop that arrives while
another runs, or within 60 s of one, answers with that stop's result, marked `joined`, only when
that result is complete (nothing failed, pending, unresolved, past the deadline or truncated) and
no card in the conversation is open now: a complete stop left none open, so an open card was filed
since. Anything else gets a fresh stop. So the control and a typed stop's cancel, which both run when
the gateway's card stop is armed, report the same cards rather than one of them "stopped 0".

## Sizing against the eval harness

This section is the canonical statement of the sizing; the eval transport design
([`eval-next-transport.md`](../../docs/designs/eval-next-transport.md), stage 1) summarises it.
An eval install runs the bridge against the presubmit's fan-out, and
two numbers bound what it can take. `BRIDGE_CONCURRENCY` (default 2, the cap above) is the worker
count: a task past it is accepted and `submitted` and then queued with no subprocess until a
worker frees, and the harness classifies a repetition that reaches its budget still
`submitted` as infrastructure rather than a graded case - it cancels the task and the bridge
answers `canceled-before-start`. The presubmit fans units out at `EVAL_TASK_PARALLELISM`,
default 4, the nightlies at 6, so the install gives the bridge a `BRIDGE_CONCURRENCY` at or above
that value; at the defaults two of every four concurrent units wait for as long as the two ahead
of them run. The queue behind the workers is fixed at `taskQueueCapacity`, 1024 in `bridge.go`,
and a submission past it is finalized `failed` with `reason: bridge-queue-overflow`, also
infrastructure in the harness's classification. Size the parallelism against both: concurrency
at or above the parallelism, and the number of submissions a run can have outstanding at once,
the units in flight plus anything abandoned and not yet cancelled, well under the queue
capacity. `hack/ci-deploy.sh` sets the operator's `A2A_BRIDGE_CONCURRENCY` to the run's
`EVAL_TASK_PARALLELISM` on every eval install, and the operator renders that
into the bridge. It sizes the TASKS consumer reserve from the same value, so a concurrency the
stream cannot hold is a refused provision and a `Degraded` CR, not a silent shortfall. That
read, the render in [Where it runs](#where-it-runs), the two env names it writes on every
sidecar and the `api` executor's hook entry are the operator code the bridge has, and they
retire with the bridge.

## Activity: the persona's tool calls, its plan steps, and a heartbeat

Under `-Q` hermes writes nothing to stdout until the final response, so the pipe the
bridge holds says nothing about tool calls while the run is on. What hermes does offer is
its outbound webhooks: a `hooks.outbound` entry in the profile's config POSTs every
`pre_tool_call`, `post_tool_call` and `post_api_request` to a URL, fire-and-forget through a bounded queue,
HMAC-SHA256 signed when the variable its `secret_env` names is set. The bridge listens
for those on a loopback address in the pod (`BRIDGE_ACTIVITY_LISTEN`, default
`127.0.0.1:8651`, clear of hermes's API server on 8642 and the agent-api-auth
listener on 8643; `off` closes the door) and hands each child the entry through hermes's
managed scope: before spawning, it writes a per-task directory holding the operator's
managed `config.yaml` with a `hooks.outbound` entry added (URL the door actually bound,
`secret_env: A2A_ACTIVITY_SECRET`, appended to any entry the operator's own managed config
carries; a `hooks` or `hooks.outbound` of another shape fails the spawn like an unreadable file, and
the copy keeps the operator's numbers as written) and the managed `.env` verbatim, and names it in the child's `HERMES_MANAGED_DIR`
(the source is `$HERMES_MANAGED_DIR` as the sidecar sees it, else `/etc/hermes` when it
exists; `BRIDGE_SCRATCH_DIR` is where the copies live: made if absent while the door is open, and
with the door closed a scratch dir that cannot be made or read is logged and the bridge starts,
since nothing is written there; each copy removed when
its child exits, the ones a previous incarnation left (its direct subdirectories that carry the
bridge's own marker file, whatever their name, nothing else in it and never the directory
itself) removed when the bridge starts, and
none written at all when the source exists but cannot be read, since a child on a hook-only
scope would run without the operator's pins). On a sidecar declaring `BRIDGE_EXECUTOR=cli`
the hook therefore exists only in processes the bridge spawned: a kanban worker or cron
tick under the same profile never POSTs anywhere, a pod with no bridge has nothing to POST at,
and nothing about the profile's shipped config or the image changes for it. The `api`
executor needs a pod-wide entry instead, described at the end of this section.

Under `cli`, nothing in a delivery names the A2A task: hermes's own `task_id` is the kanban card or a
fresh UUID, `cwd` and `profile` are shared by every process under the profile, and the URL
does not expand environment variables. So the bridge gives each child a random key in its
environment under `A2A_ACTIVITY_SECRET` (and the door's URL under `A2A_ACTIVITY_URL`, for
the record; hermes reads the URL from its config), and a delivery belongs to whichever in-flight
task's key verifies its signature — at most `BRIDGE_CONCURRENCY` keys to try. Unsigned or
unmatched deliveries are answered 204 and dropped.

What goes on the bus, one `data` part per invocation at `post_tool_call`. It shares the
worker adapter's `tool` and `callId` keys, so one fold reads both executors, but it carries the
call's `input` where the worker adapter's `{"tool","title","callId"}` entry carries a `title`
and no input. The worker adapter's `title` is the tool's name with its subject and none of its
arguments (a shell command's program and verb, a single-file tool's file name with its
non-printing characters dropped and clipped to 80 bytes), under Claude Code's tool names and
core-agent's alike:

```json
{
  "tool": "mcp__gke__list_clusters",
  "input": { "project": "p" },
  "callId": "call_01",
  "status": "completed",
  "durationMs": 2130,
  "at": "2026-09-25T20:01:02Z"
}
```

`status` is `completed` or `error` from the hook's own verdict, and on `error` an
`errorType` keeps hermes's word for it (`blocked`, `cancelled`, `timeout`, `tool_error`),
so a guardrail refusal stays distinguishable from a tool failure. hermes retries a delivery
that timed out, so each is remembered by its id (the most recent 8192 per task) and a retry is one call. A call still open when the
task finalizes — deadline, cancel, a crash mid-tool, or a `post_tool_call` the door could not
read (logged, not counted, since the call is then in the trace; an unreadable `pre_tool_call`
costs nothing, its `post` carries the record whole) — is flushed as `interrupted` inside
the finalize lock, ahead of the result and the terminal, so the trace is complete and
nothing of it follows the final event. What of the input is published is the same under both executors:

- **Shape mode (`cli` and `api`):** `input` is capped at 2 KiB (`activityInputCap`) and published as its **shape**: its
  structure with every string value replaced by `<string, N chars>` and every key that is not
  shaped like a schema key (a letter or `_` first, then letters, digits, `_`, `-`, at most 48, and not token-like: no credential prefix, no long digit, hex or single-case run, few changes of character class) by
  `<key n, N chars>`, numbers, booleans and the redaction markers kept, and one exception, the nested tool names of hermes's `tool_call`
  wrapper (`calls[].name` at the wrapper's own level), which is all the graders read (a tool's
  name, a wrapper's nested names). No string value rides the trace under any key, under either executor, and no tool results are included (the one exception is `BRIDGE_DEBUG_ERROR_TEXT`'s scrubbed error line, a maintainer's debugging switch, below).
- **Under `api` (attribution on the same entry):** the entry additionally carries a human-readable `title` (the step title the call was planned under, else one built from the tool's name and the short identifier it acts on: a cluster, a file's tail, a search query, a card's title), `sessionId`, `worker` (`platform` for the coordinator session, `card:<id> (<title>)` or `card:<id>` for a session mapped to a Kanban card, or `worker:<session-prefix>` otherwise), `cardId` when associated with a card, and `resultPreview` = `card_id=<id>` on a successful `kanban_create` only. Nothing else of a tool's result is published, and neither is a failed call's error text: a failure is its `status` and hermes's own `errorType` word. For debugging only, setting `BRIDGE_DEBUG_ERROR_TEXT=true` on the bridge container adds `errorMessage`: the first line of the error, scrubbed by `answerscrub.ScrubInline` (`a2a/lib/answerscrub`) and capped at 320 bytes. It applies under both executors and is off by default. An AgentPlugin's env reaches the agent container unfiltered, so the rendered bridge drops any copy it would inherit and sets it `false` itself, which also overrides an `envFrom` key. A maintainer turns it on by editing the Deployment while the operator is paused, since a reconcile reverts it. A bridge the CR declares as its own sidecar is the CR author's container and keeps whatever env it's given. The model's reasoning is read for the step boundary it marks and is not published. The identifier a title names is the one argument-derived value on the bus. Its whitespace (line breaks and tabs included) becomes single spaces and its other non-printing characters are dropped, then it gets the task's full scrub (`answerscrub.Scrub` with the run's seen values, as the answer does, and as the worker adapter's titles do) as a net rather than a contract, before any cap. Its classes are credential tokens by prefix (a token is masked up to a strong credential key glued onto its end, so the `key=value` rule masks that key's value, and the seen pass tracks the token without the key), a credential after an HTTP auth scheme word or in an `Authorization` header or header pair, CLI secret flags (long and single-dash names, attached and quoted short values, `user:password` arguments, a flag and its value as separate argument-list items), private-key blocks, YAML Secret `data`/`stringData` blocks, URL userinfo (the password by shape: everything up to the `@` a host follows), libpq password-file entries, a Kubernetes env entry's literal value under a credential name (with a YAML comment on its line that reads as a value, as a commented-out value does), prose secrets, markdown tables, plain-text listings and `key=value` secrets. A token-shaped value after a redaction marker (the broker's `[REDACTED]` or this scrub's own `[redacted]`) is redacted too, glued on or after a blank, a `,`, a `>` or an opening quote; after the marker the seen pass writes in prose, only where that marker stands as a value (after a credential key, a scheme word, a flag or another marker). In a plain-text listing (cells split by a tab or two or more spaces, under an upper-case header line at the same indent), a cell after a marker that fills its cell under a credential header is kept when its own column's header names a resource or its state, only credential or such columns stand between, and the cell reads as a resource's name (lower case, with a `-` or `.`, no part longer than 12 bytes); a key in any cell before the marker, or a field the run has already masked outside a credential column, keeps nothing. The prose and `key=value` rules read through the markdown around a key or a value (paired bold, italic and code-span marks, a short parenthetical before the colon, an arrow used as a separator) and redact the value where it stands, a code-spanned value bounded by its backticks, and prose may say "decodes to" or "the password in secret X is". A table's value cells are redacted in a row whose first cell is a credential key, unless its headers show a listing of resources or checks, and under a header that is one. The same rule reads a plain-text listing under a header line, as a command prints one (cells split by a tab or two or more spaces, by the bars of a frame, or by commas): the cells under a credential header, and, where the second column's header names a value, the value cells of a row whose first cell is a credential key. It reads the text after the other rules have finished, and it adds no value to the seen set. After an explicit credential word (a prose credential noun and verb, or a key whose last component is the credential word, a digit suffix or a value qualifier such as `_hash`, `_value` or `Confirm` allowed) a value is redacted unless it is a short list of state words, a literal, a placeholder or a short number, so a passphrase is redacted. A credential after `Bearer` or `Basic` is redacted unless it is one of the dictionary words prose puts there ("Basic Authentication"), while after the scheme words that are also ordinary English, and under a key that carries the credential word elsewhere (a container or proxy name, a field path, a TTL), the value must be token-shaped. The ambiguous keys `pass`, `pwd` and `auth` keep a path or prose (#5032). The same function scrubs the answer ("What of an answer reaches TASKS" above).

In a run of `key=value` pairs with no blank between them (joined by a mark such as `&`, `|`, `/` or `#`), the scrub's `key=value` rule reads a later pair whose value opens with a quote as its own pair, the value under its own key; a quote that closes a quoted text on its line opens no value. The rule also reads a key that stands straight after a backslash escape of a line break, a carriage return or a tab (`\n`, `\r`, `\t`), as text inside a JSON, Go or shell string has them: the pair is read as with the character itself in the escape's place, so a key after `\n` opens a line and its value ends where the line does.

Where the value behind a prose credential noun and verb is the key of a pair (`the token is API_TOKEN='…'`, or `The password is:` with `password: …` on the next line), the scrub redacts that key as the prose value, and more with it: under a credential key, the pair's value as the `key=value` rule redacts it there; under any other key, the first word of the pair's value when that word is token-shaped and starts no pair of a credential key. Where the pair's value is a second pair or holds one (`the token is API_TOKEN: token: …`), the value of the second pair is redacted under its own key as well.

Where the scrub's marker has a `]` straight after it and a token-shaped run of letters and digits glued onto that `]`, a step after the last scrub of a text takes the `]` and the run with the marker (`answerscrub.ScrubMarkerBracketRuns`): the bridge runs it on the answer, a step title and a command text, and the worker adapter in its scrub of a task's text. In front of that step, at the same places, a second step after the last scrub reads a credential key's value behind two more forms of the separator, straight after the key: an arrow with no blank in front of it, and a run of backticks before the colon that no run pairs with (`answerscrub.ScrubKeySeparatorForms`). It only adds markers to the scrub's output.

In both modes, values under keys with `token`, `secret`, `password`,
`passwd`, `authorization`, `passphrase`, `api_key`/`api-key`, `private_key`, `ssh_key`,
`signing_key`, `key_data`, `cookie` or `credential` as a whole component (`access_token`,
`SECRET_KEY`, `accessToken`, `clientSecret`, `SecretAccessKey`, `secretAccessKey`, `PGPASSWORD`,
`client-key-data`, `Cookie`; not `tokenizer`, and not a key that opens with the word and goes on
as a name, reference or location, `secretName`, `tokenPath`) are replaced by `[redacted]` first, so the trace still says a secret-looking key was there. The door reads a delivery of at most 8 MiB (hermes carries the tool input and result whole, so a
large file write is a few MiB); a larger one is refused and logged, and since the cut body cannot
be verified nothing counts it, the one loss the `activity-budget` marker does not see. The
over-size delivery is normally the call's `post_tool_call`, the one carrying the result, whose
small `pre_tool_call` arrived and opened the call: that call then ends `interrupted` at the
terminal although the tool finished. An over-size `pre_tool_call` leaves the call absent, and its
plan step without it. An over-size `post_api_request` (it carries the model's response) loses that
request's boundary and its synthesis step, uncounted. Over the input cap (`2 KiB` on `cli`, `4 KiB` on `api`), `input` becomes
`{"truncated": true, "bytes": N, "head": "..."}`, except for hermes's `tool_call` wrapper,
where each nested call's `arguments` is capped on its own so the nested tool names stay
readable. One task publishes at most 3000
trace, step, and progress parts together: the task's events subject is capped at 4096 messages, and
a looping persona publishing without bound would evict its own `submitted` and `working`. The
heartbeat reserves 120 parts (one a minute for the default two-hour
deadline), and trace/step parts share the remaining 2880, so the heartbeat keeps going on exactly the run that spends the
trace's share, and an interval short enough to spend the heartbeat's share silences the
heartbeat and never the trace. Past the trace's share, calls are counted and one entry, `tool` `activity-budget` with `status`
`truncated` and `dropped` saying how many, goes out at the terminal ahead of the result. The stream keeps every activity
part; the relay drops the artifact on purpose (debug and audit views never render to
chat), and the inject door's probe is where a reader sees it.

The turn's steps go on a `steps` artifact as `kube-agents.step/v1` records
([`a2a/lib/stepmsg`](../lib/stepmsg/stepmsg.go)):

- **Under `cli`:** a `plan` step is made from the trace itself (`activity_steps.go`): each
  `pre_tool_call` opens or extends one, titled with the call's tool name and carrying its call id, the
  same id its activity entry carries, so a renderer places each entry under its step.
  Consecutive calls of one tool within one model request share a step; a call of another tool, the
  next model request, or the task's finalize closes it and publishes it. `post_api_request` marks where one request ends and the next begins and emits the `synthesis` step (`Writing the answer`) when a request stops after work.
- **Under `api`:** `post_api_request` (`activity_thinking.go`) builds descriptive `plan` steps from the planned tool calls (`expandPlannedToolCall` / `describePlannedTool`, grouping batch `kanban_create` calls into `Dispatching N specialist tasks on the Kanban board.`), reads the model's reasoning only for the step boundary it marks (a request that reasoned without planning a call or stopping is a `plan` step titled `Reasoning about the next step.`; none of the reasoning's text is published, on a step's `thought` or anywhere else), and emits a `synthesis` step (`Synthesizing findings into final response.` when planned titles or reasoning were seen, else `Writing the answer`) when the model stops after prior work. A `subtask` record names the card (its id, title, status and verdict) and carries none of its report, which the card's worker wrote and could repeat a value it read; the bridge's synthesis reads the report from `kanban.db`. A findings preview returns with a live channel that persists nothing (#4975). On console, MCP and A2A door origins, and on a session's single delegated child whatever its conversation (`waitsForCardsInTurn`; `via.waitCards`, #8909, #9064), and nowhere else (any other chat turn, whether or not its route was recorded, and the eval inject lane end at the acknowledgement, #5170, #5180), a turn that files Kanban cards holds the task open after the coordinator turn (`waitForKanbanCards`) and polls the agent container's session-kv server (`POST /v1/kanban/session-cards`; `readSessionKanbanCards`, `kanban.go`, and the query in `agents/platform/scripts/kanban_session_cards.py`) for the cards the task filed or tracks; an older card left unsettled on the same session is not waited on. As cards run and settle, it maps worker sessions (`SyncKanbanCard`, `/kanban/workspaces/<cardId>`) so worker tool call activity entries carry `worker` `card:<id> (<title>)` (or `card:<id>`), publishes `subtask` steps (`stepmsg.KindSubtask`, titled `Specialist check <end>: <shortTitle>.`, the end being `completed`, `blocked`, `failed` or `canceled`) and `progress` updates (`N/M settled`), and when multiple cards settle runs a synthesis turn (`Idempotency-Key: <taskId>/synth-<turn>`, step `Synthesizing findings across N specialist card(s).`, published only when that turn runs) to fold the card reports into the final `result` artifact. With one card, or when the synthesis turn fails, the card stands in the answer as itself: a completed card's report, a blocked card's question, and for any other end a line naming the card and its status (its error text only with `BRIDGE_DEBUG_ERROR_TEXT` on, its first line scrubbed and capped as on an activity entry). A session's delegated child whose answer is literally its cards' reports, joined (one card's, or several cards' when the synthesis turn failed or was silent; no synthesis and no text of the turn's own, `answerIsTheReports`), and whose cards all completed with a result (`cardsReportPosted`: the one end the kanban notifier always posts), on a recorded route other than the console's, publishes the `handoff` artifact's `cards-reported` part ahead of its terminal (`publishHandoff`), so the gateway leaves that answer to the notifier's posts of the same reports. The turn's answer stays held while its cards run: if the task's deadline or a bridge shutdown ends the wait (the synthesis turn included, which ends on a shutdown and falls back to the cards' joined reports), the task completes with that answer rather than failing. A cancel while the turn's cards run stops the Hermes turn and asks session-kv to archive the session's open cards (`finalizeWaitCanceled`), whether or not the gateway's card-stop control (`A2A_CARD_STOP`) is on. The canceled terminal waits for that answer (bounded by `CardStopTimeout`, and ended at once on shutdown) and carries it: `canceled; stopped N cards…` and the `cardStop` part, or why there is no answer. The bridge also logs the answer (the cards stopped, plus any it could not stop, any still archiving at the deadline, or any stopped mid-claim that a worker may still start for). A failed read of `kanban.db` that persists for 30 polls ends the wait the same way. A card that settles after its turn has ended is not published to `TASKS` as a task of its own. Its report reaches the conversation as the agent's own `chat.notify` post. If it settles while a later turn on the same session is waiting on its own cards, that turn also folds it into its answer, so the report can arrive twice: a known limit, tracked under #4975.

A step the record refuses to encode is skipped, with one log line per task. One task publishes at most
256 steps, counted against the trace's share as well, and past either they are dropped uncounted
(the `activity-budget` marker counts calls). The relay ignores `steps`, as it ignores `activity`.

Each of these also carries a `kube-agents.chat/v1` chat message where the payload spec's
"Chat messages" section puts one (`chat.go`, the answer laid out by `a2a/lib/chatanswer`): a completed `result`'s last chunk holds the
answer laid out (its first sentence as the headline, the rest as the detail), and is
published without it if the bus refuses the chunk as too large; every heartbeat holds the
prompt's kind of ask as `mark.ask`; and the terminal of a completed task that filed a kanban
card (a `kanban_create` call that did not fail), or still has one running that an earlier turn
filed (#9132), from a Slack conversation, with
`KAGE_SLACK_UX` on in the agent environment the bridge inherits and the route recorded (so on
the `api` executor only), holds that `mark.ask` alone,
so the ask stays marked until the cards' posts settle it. Anywhere else no card post settles
it, so the terminal carries no mark and the ask comes off. A session's delegated child waits on
its cards in the turn, so it reaches its terminal with a card still running only when that
wait gave up on the board: a wait that settled the cards clears both what the turn filed and
what it carried, and that terminal carries no mark either.

The heartbeat is a `progress` text part, with the ask's mark beside it, every `BRIDGE_PROGRESS_INTERVAL_SECONDS` (default
60; 0 turns it off, and a count a duration cannot hold is refused with a log line and the
default): `running 1m30s, 3 tool call(s), last mcp__gke__list_clusters`. With the door closed,
or under `api` with no `A2A_ACTIVITY_SECRET` to check a delivery against, the count has nothing
to move it, so the line says so instead: `running 1m30s, tool trace off`.
The relay renders progress as one edited rolling line, so this is one chat edit per minute,
and it is what tells a stuck task from a slow one from outside the pod.

Under the `api` executor there is no child to hand a key or a scope to: the turn runs in
the long-lived gateway process, which serves the chat platforms, cron and kanban dispatch too.
So the operator renders the entry in the pod's managed config instead, when the CR
renders a bridge, or declares a bridge sidecar (a sidecar whose env sets `BRIDGE_CONCURRENCY`), that runs `api` and
whose door the entry reaches. It runs `api` by the bridge's own rule: `BRIDGE_EXECUTOR=api`, or
that entry empty and `API_SERVER_KEY` non-blank or taken from a reference. The door is reached
when `BRIDGE_ACTIVITY_LISTEN` is unset or names the hook's port on `127.0.0.1` or a wildcard
host. With several bridge sidecars, every one must qualify; a value the operator cannot read
(`BRIDGE_EXECUTOR` or `BRIDGE_ACTIVITY_LISTEN` through `valueFrom`) disqualifies. Then
`hooks.outbound` gains `a2a-bridge-activity`, posting `pre_tool_call`, `post_tool_call` and `post_api_request` to
`http://127.0.0.1:8651/hermes/tool-events`, signed with `A2A_ACTIVITY_SECRET`, read from the
`bridge-activity-key` entry of the a2a creds Secret. The operator puts it in the agent
container's env; the sidecar needs it in its own. A declared sidecar that is not an `api` bridge
(another `BRIDGE_EXECUTOR`, or no key) gets no entry and no key, and so does a bridge sidecar the operator
cannot see, one that leaves `BRIDGE_CONCURRENCY` unset or takes it through `envFrom`. An `api`
bridge with the door open and no key logs a warning at start, and so does one whose door is not
where the hook posts; either reports `tool trace off`. Every hermes
process in the pod now posts to the door, and a delivery's `session_id` is what attributes it:
it counts for the task whose session id matches and which holds that session's turn (`inTurn`) or
its Kanban card wait (`waitingCard`) at the moment — or, while a task is in `waitingCard`, a
non-`a2a-` worker delivery matched by `matchWorkerDeliveryRun` through a claimed worker session id
or a known `cardId` in the workspace path or `kanban_*` tool arguments — and is dropped otherwise,
so another chat conversation's or an unrelated worker's tool calls, which
carry their own session ids, never reach the task's trace. The `cli`
executor still uses a per-task key, and a child it spawns drops the pod-wide entry from the
managed config it is given, so a delivery is never signed twice. The managed scope merges per
leaf and a list is one leaf, so the rendered `hooks.outbound` replaces any list a profile sets
in its own `config.yaml`; no profile the product ships sets one, and a profile that needs its own
outbound hooks does not get them while the entry is rendered.

Trust boundary, stated: everything in the pod is reachable from the persona's own terminal
tool, its environment included. The shared key widens that under `api`: any process holding
the agent's environment can sign a delivery naming another conversation's session id while
that session has a turn in flight, and so add entries to that task's trace. The trace is
informational, read by the eval harness and by debug views, and nothing authorizes on it.
The trace is "as reported by the executor's process", the
worker adapter's posture too; the key rejects cross-talk, not adversaries.

## Supervision

The bridge finalizes its own orphans, which is not the same as being their supervisor.
The ratified split says every task's supervisor is the component that spawned its
execution; the bridge spawned its own execution, so there is no separate supervisor to
be - and no supervisor WRITE either.

**It is not a supervisor principal, and 9/9's subject split does not move it.** The
gateway spawns session pods and finalizes tasks it did not execute, so it publishes on
`…supervisor`, a subject no executor reaches. The bridge is the executor. When it
finalizes an orphan it is finishing its OWN task across a restart, as itself, so its
terminal stays on `…events` where every other event it writes goes, and its `from`
agrees with that subject like any executor's. Profile-addressed tasks have no
supervisor ROLE until the dispatcher lands - though the gateway's rendered grant is an
addressee wildcard and reaches their `…supervisor` regardless, which the profiles spec
spells out; that is a gap the profiles
spec names, not one this sweep fills. Three failure classes:

- **The subprocess dies under a live bridge.** The runner sees the exit and publishes
  terminal `failed` with the evidence. Ordinary executor path, nothing special.
- **The bridge dies mid-task.** The submission was already acked, so nobody redelivers
  it, and no terminal event exists. The bridge keeps an in-flight registry in the
  `runtime-state` KV bucket (key per accepted taskId, written before `submitted`,
  deleted after the terminal publish). On startup, before consuming, it sweeps: fold
  each registered task's events, and for any non-final one publish terminal `failed`
  (`reason: bridge-died-without-terminal-event`).
- **A panic while the bridge handles one task.** It is recovered at that task's goroutine
  (the worker's task, a card stop, the activity door's handling of a delivery matched to a
  task, a heartbeat tick), and the bridge keeps serving. The task ends `failed` with
  `reason: internal-panic`, and the recovery publishes no answer: no result and no further
  turn artifact. What went out before the panic stays, including the chunks of a result
  publish it interrupted, as a result publish that fails partway leaves them. A panicked
  heartbeat tick is only skipped; a door delivery whose handling panicked is dropped and
  still answered 204. Each recovery is logged at Error with the message
  `recovered a panic`, the panic's type or runtime error, and the stack. The count of
  recoveries is kept in the process with no endpoint, so alert on the log message or the
  reason. A panic in the door's routing, before a delivery is matched to a task, can't say
  which task the delivery was for, and a dropped tool result can carry a secret value a
  task's answer needed scrubbed. So every run it could still have been for fails closed:
  the runs on its hermes session once routing has read one that some run holds, and
  otherwise every run in flight (a card worker's delivery is on the worker's own session).
  The door answers 204, so hermes doesn't retry it, and logs the count of runs marked,
  never their ids. One bad delivery can so fail several concurrent tasks; that's the
  intended side, since a missed secret is worse than a failed task. Anything `net/http`
  itself still recovers is logged without the panic's value or stack. A panic anywhere
  else (the durable's consumer goroutine
  and the finalizes it runs, the deadline and kill timers, and the `recordOrigin`,
  synthesis-watcher, board-action and session-card-abort goroutines) still ends the
  process, and the sweep above finalizes its tasks.

The sweep's publish is a compare-and-swap per the profiles spec, not a read-then-write:
expected-last-subject-sequence pinned to the last event the fold saw. A dying
subprocess's flush racing the sweep wins cleanly, the CAS is rejected, and the sweep
re-reads instead of double-finalizing. Whichever writer loses lands in the
warn-and-drop path like any other post-final event.

That still holds here after 9/9, and it is worth saying why, because the profiles spec
records that the same CAS stopped protecting the dispatcher's janitor on that date.
Expected-last-subject-sequence is per subject. The janitor's terminal moved to
`…supervisor` while the executor kept writing `…events`, so the two writers stopped
sharing the subject the CAS is evaluated on. The bridge's sweep reads and writes the
same `…events` subject as the runner it is racing, so the racing write still
invalidates the expectation and the server still refuses the loser.

The sweep assumes incarnations are serial. That assumption is real on this install -
the kubelet restarts the sidecar container in place, and the operator renders the agent
Deployment with strategy `Recreate`, so two bridges never run at once. It is an
assumption, not a mechanism, and it has a named boundary: the operator renders
`Recreate` because it runs the gateway as one replica, capping
`spec.deployment.availability.replicas` at `supportedGatewayReplicas`
(`resolveDeploymentReplicasAndStrategy`, `manifest_helpers.go`). Lifting that cap
brings back the RollingUpdate strategy above one replica, and an overlapping
incarnation could then sweep-fail a task its predecessor is still running. Real executor fencing belongs to the stage-3
dispatcher, not to scaffolding with a demolition date.

Honest gaps, accepted for the playground: no queue-staleness guard (the lib's subscribe
path doesn't expose server ingest timestamps, and `queueTimeoutSeconds` is the
dispatcher's job when it exists), no heartbeats on `agents.hb.>` (the `progress` heartbeat
above is on the task's own subject, for its readers, not a liveness signal for a
supervisor), a submission whose
events lookup keeps failing is dropped with a log line rather than redelivered (a new
submission's lookup is answered by the direct horizon gets and opens no consumer, so it gets
one quick retry for a bus hiccup; an orphan cancel's lookup opens the consumer and can be
refused at the TASKS cap, so a failure from before the consumer existed is retried over six
seconds, past the inactive threshold the refusal clears on, and a failure from after it is not,
since that consumer is live and another attempt would open another; the lib acks
unconditionally after the handler, so a lookup a shutdown interrupts is also dropped, and a nak
path is a lib delta if a persistent failure ever bites),
and a terminal publish that fails outright - a bus outage outlasting the finalize
budget at exactly that moment - leaves the task in the registry for the NEXT
incarnation's sweep, which may be far away on a healthy sidecar; until then the bridge
holds the task as done while the stream shows no terminal event, and a later cancel
cannot unstick it.
All retire with the bridge. One more: zombie reaping. The operator deliberately leaves
`ShareProcessNamespace` unset (`platformagent_manifests.go`, the pod-template comment)
so no container hands its `/proc/<pid>/environ` to its neighbours. The bridge binary is
therefore PID 1 of its own container, orphans escaping the group kill reparent to it,
and Go's `cmd.Wait` reaps only direct children - zombies can accumulate until the
container restarts. Accepted for the playground with the rest; the stage-3 dispatcher
runs executions as Jobs, where the problem does not exist.

## Definition of done

A task published to `a2a.tasks.platform.<id>.in` on the W6 install returns the platform
agent's real answer as a `result` artifact. Cancel works. The event sequence passes
the lifecycle conformance assertions (9, 10, 12, 13, 14, 15, 18), table-driven like the
`a2a/lib` conformance suite. Two of those changed meaning on 9/9 without changing number:
9 gained the supervisor-only-terminal exception and 10 now spans both event subjects, and
the bridge's own tests still assert the single-subject form. They pass because a
platform task has no supervisor writing to it in practice, not because they cover the
new wording - so do not read a green bridge suite as coverage of the split.

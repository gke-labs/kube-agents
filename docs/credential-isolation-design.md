# PlatformAgent Credential Isolation

## Summary

### Goal

The PlatformAgent sandbox container must not receive API keys, access tokens,
refresh tokens, or Kubernetes ServiceAccount tokens through its environment or
filesystem.

Credential values returned by an approved tool call are an accepted risk. For
example, an approved `gcloud auth print-access-token` response may expose a
token to the agent. Preventing that disclosure is not part of this design.

### Design

Each PlatformAgent runs as three Pods.

The **gateway Pod** holds the harness and nothing credentialed:

1. `platform-agent`: the untrusted agent sandbox.
2. `platform-agent-dashboard`: the optional local dashboard.
3. `fluent-bit`: log forwarding.
4. `agent-api-auth`: the PlatformAgent API authenticator, the
   `k8s-event-watcher`, which forwards cluster events using a non-secret
   internal key, and, where enabled, the drift detector. Neither calls Google
   on the pod's own identity: both make their Google calls through the
   broker's watcher routes with a token for the `watcher` audience, which is
   mounted here and in no other container. And the
   audit-report store listener on 8700, which renders with the A2A stack on every install.

The **shell sandbox Pod**, `<agent>-shell`, runs `sshd`, the agent's own tools, a
durable `/opt/data`, the shims that stand in for `gcloud` and `kubectl`, and a
`git` that holds no credential and reaches no forge. This is the Pod that executes anything the model wrote. Its ServiceAccount
carries no `iam.gke.io/gcp-service-account` annotation, so the metadata server hands it
an unbound principal that IAM grants nothing.

The **credential broker Pod**, `<agent>-credential-proxy`, runs Envoy, the real CLIs,
and the Slack and Google Chat relays, and is reached over a ClusterIP Service on port
8765 rather than loopback. Nothing in it executes anything the model wrote. The broker
is always its own Deployment; there is no configuration that puts it back in the gateway
Pod or in the sandbox Pod, and none that turns the sandbox off.
[`designs/agent-shell-sandboxing.md`](designs/agent-shell-sandboxing.md) is canonical for
why the three-Pod shape is what it is.

`agent-api-auth` is a **native sidecar** — an entry in `initContainers` carrying
`restartPolicy: Always` — and not an ordinary container, so
`kubectl get pod -o jsonpath='{.spec.containers[*].name}'` will not list it. It is shaped
that way because it owns port 8643, which the PlatformAgent API Service targets, and it
shares a network namespace with the sandbox container: as two ordinary containers they
started together and raced for the bind, and the sandbox could take the port external
callers reach. A native sidecar starts before any app container, which narrows that race
but does not close it: the kubelet waits for the sidecar to have **started**, plus its
`startupProbe` if it declares one, and this container declares only a `readinessProbe`.
So the ordering guaranteed is of process creation, not of the listener having bound 8643.
Giving the container a `startupProbe` on that port would close it; see
`buildPodTemplateSpec` in the operator.

Requires Kubernetes 1.29+, where `SidecarContainers` is beta and enabled by
default. It is alpha and off in 1.28, and GA in 1.33.

On 1.28 the install fails rather than degrading. The API server strips
`restartPolicy` from the init container, which leaves it declaring a readiness
probe that a non-restartable init container may not have, so the pod template is
rejected and the apply fails. The chart's `kubeVersion` refuses the install before
that point.

A shim in the sandbox sends a structured argument vector to Envoy at
`CREDENTIAL_PROXY_URL`. Envoy forwards it over a private Unix socket to the credential
runtime in the same Pod. Slack and Google Chat use the same relay.

Only trusted containers receive projected Kubernetes ServiceAccount (KSA) tokens. The
credential runtime receives secret environment variables, credential state, and its
identity token. The `agent-api-auth` sidecar receives a separately-audienced
Kubernetes-API token, CA, and namespace projection, which the event watcher it hosts uses
to reach the management cluster. Neither is mounted in the sandbox or dashboard. The
`platform-agent` container does hold one credential — a third, audience-bound projected
token it presents to the broker across the network, which buys nothing anywhere else.
`agent-api-auth` also authenticates callers of the PlatformAgent API before forwarding
requests with a non-secret internal sentinel. Pod-wide automatic KSA token mounting is
disabled.

### Guarantee

The operator does not place managed credentials in the sandbox Pod's:

- environment;
- root filesystem;
- persistent data volume; or
- Pod identity — its ServiceAccount is bound to no Google service account, so the
  metadata server has nothing to give it.

Two containers mount a projected ServiceAccount token on purpose, and both projections
carry a broker audience rather than the Kubernetes API's (one per pod, so the broker can
tell the two apart): the gateway's `platform-agent` container and the sandbox's `shell`
container. Each presents it to the
broker to be let past the listener's authentication, which is what
`CREDENTIAL_PROXY_TOKEN_FILE` names. The API server rejects a token minted for another
audience, so neither is a Kubernetes credential and neither undoes the Pod's
`automountServiceAccountToken: false`. The sandbox's is projected 0444 because uid 1000
reads it; `buildShellSandboxCredentialProxyTokenVolume` says why that gives away nothing
the container is not already holding.

The shared agent volume used to be the live gap here: a `core.fsmonitor` entry the
sandbox wrote under a workspace root ran in the credential holder on the next
`git status`, with no lease taken and no mutating verb, so neither the workspace-lease
floor nor the argument-level deny policy reached it. Separate Pods close it. There is no
writable volume both sides mount — the one object both Pods project is the
`<agent>-gitops-state` ConfigMap, read-only in each, a list of repository names rather
than a filesystem either can write into. And no skill that writes to a forge hands the
broker a directory: the version-control verbs hand it a bundle of revisions, which it
fetches into a scratch repository of its own, and `fleet-audit`, still on the older path,
hands it file content and a commit message. A checkout the caller wrote is never a
checkout the credential holder runs `git` in.

`spec.deployment.env` is applied to the credential runtime because it may
contain credentials. A short allowlist may also be copied to the sandbox — the
OpenTelemetry settings, `EOD_EXCLUDE_NAMESPACES`, the `ALERT_DAILY_LIMIT_*` alert ceilings, the
`FEEDBACK_PROMPT_*` switch and delay, the four findings pacing limits
(`FINDINGS_DAILY_CRITICALS`, `FINDINGS_FIRST_REPORT_CRITICALS`,
`FINDINGS_NONCRITICAL_AFTER_HOUR`, `FINDINGS_NONCRITICAL_MAX`), the five `leeway-watch` alert
thresholds (`LEEWAY_WATCH_MIN_SEVERITY`, `LEEWAY_WATCH_MIN_DRIFT`,
`LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE`, `LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR`,
`LEEWAY_WATCH_REFRESH_DAYS`), the `INCIDENT_WORKLOAD_DEDUP_SECONDS`
window, the `INCIDENT_TRIAGE_OPEN_PULL_REQUEST` switch and its `INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS` limit, the `BOOTSTRAP_MAX_CREATES_PER_TICK`
cap on the profiles one Cluster Agent reconcile run creates, the `KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD`
roster count, the `CRON_IDLE_THROTTLE_DAYS` and `CRON_IDLE_HIBERNATE_DAYS` thresholds of the
idle-install hold on model-run cron jobs, the `CRON_CATCH_UP_STAGGER_MINUTES` step of the
catch-up policy on the same jobs, the `POST_MERGE_READS_PER_TICK` cap on the post-merge check's reads,
the `PR_AGENT_SHARED_LISTING` switch of the pull-request sweep,
the `KUBE_AGENTS_AUTO_UPDATE_MODE` switch (also pinned unconditionally in the managed `.env`, empty when unset, and dropped from `AgentPlugin` entries),
and the `KAGE_SLACK_UX` flag — but only as literal values; all `valueFrom` sources
are rejected. Two names go to the shell Pod
instead: `KUBEAGENTS_AUDIT_AUTO_PROMOTE`, the fleet audits' auto-promotion switch, which the
operator normalises to `true` or `false`, and `KUBEAGENTS_KUBECTL_COST_TIER`, the column of the
kubectl cost table the shell's admission charges, which the operator passes only as a short
lowercase word, before either reaches that Pod. The tier also goes, normalised the same way, to
the A2A gateway, which sets it on the session Pods it starts under the cluster view, since their
kubectl runs the same admission, and to the credential broker (stateful and exec tiers), whose
kubectl admission charges the cluster-wide reads of profile workers whose kubectl it runs from the
same table (a worker routed through kube-proxy runs the admission in its own pod, at the default
tier: the operator sets the variable on no worker pod); it is reserved
there, so `spec.deployment.env` cannot pass a raw value through. Literal `HTTP_PROXY`,
`HTTPS_PROXY`, `NO_PROXY`, `http_proxy`, `https_proxy`, and `no_proxy` entries from
`spec.deployment.env` (`a2aGatewayProxyEnvNames` in
`k8s-operator/internal/controller/platformagent_a2a_manifests.go`, ignoring `valueFrom`) also
forward to `<name>-a2a-gateway`; its in-cluster Kubernetes API and Google Chat/Teams relay clients
bypass proxy resolution. With `spec.proxy` set, the operator sets the proxy variables itself
(`proxyEnv` in `k8s-operator/internal/controller/platformagent_proxy.go`) and none of those literal
entries reaches the gateway or the broker. The three
earned-autonomy switches (`KUBEAGENTS_POST_MERGE_CHECK`, `KUBEAGENTS_AUTOMERGE`,
`KUBEAGENTS_DIAL`) reach both: the shell Pod as variables normalised to a value
the switch knows or `off`, and the agent pinned in its managed `.env` rather than
through this list; the site's credential-isolation reference describes them. A name earns a
place on that list only if an arbitrary value for it cannot redirect state,
grant access, or run code the image does not already ship. The list is
`safeSandboxEnvOverrides` in
`k8s-operator/internal/controller/platformagent_manifests.go`. `KAGE_SLACK_UX`
is the nearest case: it switches between Slack code paths the image already
ships, adds no destination or credential, and writes only to Slack, in the
channels and threads the gateway already serves, apart from the title of an
event alert's thread, which it records on that alert's routing row in the local
Session KV database; its comment in
`safeSandboxEnvOverrides` lists each path.
Reserved proxy, runtime-loader, and shell-startup variables cannot override the
operator's managed values.

### Limitation

Closed: the gateway Pod no longer keeps a cloud identity. The broker runs as the
annotated ServiceAccount (`kubeagents-platform-agent` by default) and the gateway runs
as `<agent>-gateway-agent`, which carries no annotation; its NetworkPolicy opens no
metadata path, and everything in it that called Google goes through the broker.
`spec.security.workloadIdentityFederation` remains optional hardening for the broker's
own credential source.

`spec.security.egressPolicy: Allowlist` renders a default-deny egress NetworkPolicy on
the gateway Pod that leaves the metadata server's credential API off its allowlist — the
address itself is permitted on port 53, where under Cloud DNS for GKE it is the Pod's
resolver — and it does not close that path either. Adding a NetworkPolicy is monotone —
policies selecting one Pod are unioned and the API has no deny rule — and the gateway Pod
is already selected for egress
by the `<agent>-gateway-netpol` this same operator renders (unless
`spec.networkPolicy.enabled: false` withholds it, the one shape where the allowlist
stands alone and enforces), which permits TCP 443 to any
address outside the private, link-local and shared ranges. So enabling the allowlist widens what the Pod may send and narrows nothing; it is
an auditable object rather than a control until that gateway policy is narrowed. It would
in any case do nothing on a cluster whose CNI does not enforce NetworkPolicy. See
[Denying the sandbox the metadata server](site/src/content/docs/reference/credential-isolation.md#denying-the-sandbox-the-metadata-server).

The ServiceAccount does not tell the gateway from the sandbox. The broker authenticates
every caller of its credentialed listener with a `TokenReview` over an audience-bound
projected token (on port 8766, [Architecture](#architecture), `/metrics` serves counters
unauthenticated while `/control/*` requires bearer auth against `<name>-credential-proxy-control`
under `sizingProfile: auto` in-cluster, and returns `404` without standby, even when
`spec.security.tierIdentity` mounts that Secret), and
`CREDENTIAL_PROXY_ALLOWED_CALLERS` names every calling ServiceAccount without varying on
which one presented it; what does vary the policy is the audience the token was minted for
and the route table it feeds
([Caller authentication](designs/agent-shell-sandboxing.md#caller-authentication)).

## Scope

### In scope

- PlatformAgent only.
- Credentials managed by the operator.
- CLI forwarding for `gcloud` and `kubectl`.
- Read-only Google Cloud REST relay for the reads no CLI exposes
  ([`designs/gcp-api-relay.md`](designs/gcp-api-relay.md)).
- Slack and Google Chat credentialed relays.
- PlatformAgent API bearer-key termination in the `agent-api-auth` sidecar.
- GitHub installation tokens minted through Minty.
- Broker health, lifecycle, rollout, and migration from the former in-Pod sidecar.

### Out of scope

- Preventing credentials from appearing in approved command or tool output.
- Preventing an approved credentialed command from deliberately copying a
  credential into content it returns. Such credential disclosure and tool side
  effects require a separate approval/policy design.
- Arbitrary user-supplied init containers, sidecars, volumes, and mounts. These
  are trusted configuration and may intentionally weaken isolation.
- General data-exfiltration prevention.

## Architecture

```text
PlatformAgent gateway Pod

  platform-agent
    credential-free env and mounts
    CLI wrappers / chat adapters
              |
              | HTTP to the credential-proxy Service on :8765
              v
credential-proxy Pod

  envoy-credential-proxy
    Envoy listener :8765        Envoy health listener :8768 (readinessProbe)
              |                             |
              | private Unix socket         | same socket, /healthz only
              v
    credential runtime
    real CLIs, Slack/Chat clients, Minty client
    secret env, KSA token, private temporary state
```

Envoy is the only listener for credentialed tool and chat requests. The
credential runtime listens on a Unix socket mounted only in its own Pod, so no
caller can bypass Envoy by reaching the runtime directly. The runtime opens up
to two TCP listeners of its own. The health-only one, closed unless
`CREDENTIAL_PROXY_HEALTH_PORT` names a port, answers
`GET /healthz` and nothing else, unauthenticated like `/healthz` on 8765,
returning the same active/standby/draining status as that route (`200 {"status":"ok"}` while active or holding endpoints during active-standby handoff before `SIGTERM`, `503 {"status":"standby"}` in warm standby, `503 {"status":"draining"}` on exec drain or shutdown) under the same sixteen-connection cap and
ten-second deadline as the metrics listener, so that a probe an operator
points at the broker directly reads it as alive while the credentialed
listener is at its thread cap; the operator's readiness probe reads `/healthz`
through Envoy's health listener on 8768 instead (below), and the broker's
NetworkPolicy opens the port to no pod, so only a kubelet probe reaches it. The second listener on port 8766 (`CREDENTIAL_PROXY_METRICS_PORT`,
set by the operator) serves Prometheus series whose label values are
static enums and closed vocabularies on `/metrics` (unauthenticated) plus, under
`sizingProfile: auto` in-cluster, bearer-authenticated active-standby handoff endpoints (`/control/status`, `/control/activate`, `/control/drain`, authenticated against `CREDENTIAL_PROXY_CONTROL_FILE`; `404` without standby, even when `spec.security.tierIdentity` mounts that file), holds no workload route or upstream credential,
answers at most sixteen connections at a time and cuts each off ten seconds
after it opened whatever the peer sends (the credentialed handler shares the
process, so a peer that reaches the port cannot spend its threads), and is
the one port the broker's NetworkPolicy opens to the `gke-gmp-system`
namespace, where the managed-Prometheus collector runs, and to the operator's own
pods, which read the counters into the `PlatformAgent`'s `status.usage` and `status.sizing`, coordinate broker handoffs, and read each broker and exec-tier replica's loaded profile identity map (`kubeagents_credential_proxy_profile_gate_info`)
([usage counters](designs/usage-counters-producer.md)); no other peer reaches it by selector, and the site's security reference states the one residual above one replica, a shape the operator does not render today.
Envoy authenticates
every caller that is not asking for `/healthz`: the caller presents an
audience-bound projected ServiceAccount token (one hour; the audience is per
caller, `kubeagents-credential-proxy` for the sandbox, `kubeagents-credential-proxy-chat` for
the gateway, `kubeagents-credential-proxy-watcher` for the gateway's `agent-api-auth` container
alone (the event watcher and drift detector, whose fleet, Cloud Monitoring, and Pub/Sub calls go through the
broker's watcher routes), `kubeagents-credential-proxy-a2a-reports` for the A2A gateway's
audit-report reader on every install, when the A2A gateway serves Google Chat or Microsoft Teams, `kubeagents-credential-proxy-a2a-chat`
for the A2A gateway, and, when the Teams inbound receiver is enabled, `kubeagents-credential-proxy-teams-inbound`
for that receiver, which reaches two routes, both by POST) as a bearer header, and the
runtime verifies it with a `TokenReview` against `CREDENTIAL_PROXY_ALLOWED_CALLERS`, or, for the profile audience, against the profile identity map's keys.
That list names the gateway's ServiceAccount and the sandbox's, the A2A gateway's on every
install (bound to the `kubeagents-credential-proxy-a2a-reports` and `-a2a-chat` audiences), the Teams inbound receiver's while it runs (bound to `kubeagents-credential-proxy-teams-inbound` through `CREDENTIAL_PROXY_TEAMS_INBOUND_CALLERS`), and, under the session pods' cluster view (on by default on the session route; the operator's `A2A_SESSION_CLUSTER_VIEW` overrides it), the session pods' (bound to the audience `kubeagents-credential-proxy-session`; see
[spec-mode-switch.md](designs/spec-mode-switch.md#switches-inside-next)), and,
with an `AgentProfile` bound, each profile tier's (bound to the audience
`kubeagents-credential-proxy-profile`, and not listed there: that audience's callers are the identity map's keys, which the operator writes to the `<agent>-profile-identities` Secret; see
[spec-subagent-profiles.md](designs/spec-subagent-profiles.md)), and does not vary on
which one presented the token — the audience and the route table it feeds do — so the
allowlist itself keeps other workloads out rather than telling those callers apart. The token
crosses the cluster network in cleartext;
a NetworkPolicy is what keeps it off the wire elsewhere.

Each request is also held to the Pod its token was issued to. The `TokenReview` names that
Pod and its UID; the runtime reads the Pod (a `Role` named `<agent>-credential-proxy-pod-read`
grants `get` on pods in the agent's namespace and the profile namespace) and refuses the
request with the same 401 unless the connection's peer address is one of the Pod's
`status.podIPs`. Envoy passes that address to the runtime in `X-Kube-Agents-Peer-Address`,
set on every listener from the downstream connection itself and overwriting any value a
caller sends, and the runtime believes it only on a Unix-socket connection whose kernel-reported
peer is that Envoy process. A token used from anywhere but its own Pod is refused, and so is
`kubectl port-forward` to the broker Pod or its Service: the kubelet connects from inside
the broker Pod, so the peer is loopback, which is no caller's address. To call the broker by
hand, do it from a Pod whose token it is, for example `kubectl exec` into the shell sandbox
or a profile worker and run the command there.

Envoy opens a second listener, on port 8768 (`credentialProxyHealthPort` in the operator,
the container port `cred-health`), where the broker Pod's `readinessProbe` reads `/healthz`.
The credentialed listener sends every credentialed path through the `credential_runtime` cluster, and
every open cluster watch holds one of that cluster's connections, so routing general traffic there would starve probes with 503s once the fleet reaches the cluster's connection ceiling, and
three readiness refusals would remove the Pod from the Service. That ceiling is declared rather than
inherited: `circuit_breakers.thresholds` on both priorities, 4096 connections, 1024 pending
requests and 4096 requests, where Envoy's default is 1024 of each; the broker's listen
backlog (`LISTEN_BACKLOG`) is sized to the same 4096 so that the breaker, never the queue,
refuses first, and the runtime's thread cap is derived from the same thresholds at startup
(`CREDENTIAL_PROXY_MAX_THREADS`, below), so the breaker refuses before the cap too. Both the dedicated health listener (all requests) and exact `/healthz` on `:8765` route to the `credential_health` cluster
on the same Unix socket, behind a breaker of 64, so ready still means the broker answers and
no watch can starve readiness or warm-standby peer health probes; any other path on `:8768` is a 404. The Service and the
NetworkPolicy do not open the port, the kubelet probes it on the Pod IP, and
`start-services.sh` rebinds both listeners off loopback together, to the address the operator
passes (`0.0.0.0`, so the Pod IP answers), and refuses to start Envoy if a render leaves one
behind. There is no `livenessProbe`: the start script
supervises both processes and restarts the runtime in place, and a probe-driven restart
would drop every open watch. Envoy's admin interface stays
on its Unix socket, where nothing on the Pod network reaches it.

The `agent-api-auth` sidecar authenticates the existing PlatformAgent API on port
8643, answers `GET /api/scope` directly from `fleet_scope.json`, the Cluster
Agent profile directories on `/opt/data`, and `k8s-event-watcher`'s loopback
`/metrics` port, and forwards other paths to the agent on loopback using a
non-secret sentinel. It is a
native sidecar in the gateway Pod, so the kubelet starts it before every app
container and stops it after them, and an unready sidecar makes the Pod unready.
It also hosts the `k8s-event-watcher`, which is why splitting the broker out
strands nothing.

The broker has a lifecycle of its own now — a Deployment, its own rollout, and
its own readiness. A broker that is down does not hold the agent Pod in
`Init:CrashLoopBackOff`; it makes every proxied command report the credential
proxy as unavailable, which is a failure mode to read in the agent's logs rather
than in the Pod's status.

## Credential Placement

| Data                             | Sandbox                                                    | Credential runtime          |
| -------------------------------- | ---------------------------------------------------------- | --------------------------- |
| `spec.deployment.env`            | Five names only, which the operator normalises (see above) | Yes                         |
| Slack tokens                     | No                                                         | Yes, Secret-backed env      |
| PlatformAgent external API key   | No                                                         | Yes, Secret-backed env      |
| Session KV API key and HMAC salt | Yes, Secret-backed env                                     | Yes, API key only           |
| Automatic KSA token mount        | Disabled                                                   | Disabled                    |
| Explicit projected KSA token     | Broker audience only                                       | Read-only, one-hour token   |
| gcloud/kubectl configuration     | No                                                         | Private `emptyDir`          |
| GitHub installation token/cache  | No                                                         | Private `emptyDir`          |
| Agent workspace                  | Yes                                                        | No, the broker owns its own |

### The loopback-only exception

`SESSION_KV_API_KEY` and `SESSION_KV_SALT` are the only Secret-backed values the
sandbox receives, and they are the exception that proves the rule rather than a
relaxation of it. Both are pod-scoped: they authenticate and pseudonymise
nothing outside this Pod, and neither grants access to any external system, so
an agent that reads them out of its own environment gains nothing it did not
already have.

They cannot go behind the proxy, because the sandbox is not the client — it is
the server. `session_kv_server.py` runs in the sandbox and binds
`127.0.0.1:8699`; its callers are the event watcher and the drift detector in
`agent-api-auth`, the Platform MCP server, the `incident_context` plugin, the
gateway's kanban notifier, which keys a delivered triage report to the thread it
went into, the chat adapter's scheduled-report relay, the two findings
scripts, and the `stall-watch` cron script. Deliberately not stated as a total: the list keeps growing and a
count is the part that goes stale first. The key exists so
that the server can reject a request that did not come from one of them, which
means the server has to hold it. The salt is read by the Chat Agent plugins,
which also run in the sandbox, before any identity is written to disk; hashing
it anywhere else would mean shipping the plaintext address out of the sandbox
first, which is exactly what it exists to prevent.

The sandbox holds one more Secret-backed value, `A2A_ACTIVITY_SECRET`: the key
hermes signs its tool-call deliveries to the bridge sidecar's loopback door with.
It is pod-scoped like the two above, and hermes needs it in its own process. The
activity signing key is withheld from child processes: `_run_env` in
`agent_common_server.py` drops it from every child it spawns, so the gcloud,
kubectl and hermes CLI children see only the two Session KV values.

Deliberately _not_ `API_SERVER_KEY`: that value is the non-secret loopback
sentinel `cluster-internal-trusted`, so reusing it here would authenticate
nothing. Both keys are optional in the CRD, so a Secret without them yields
containers without the variables rather than a pod that will not start. What
that costs is worth stating precisely, because two of the consequences are
not degradations: the `k8s-event-watcher` in `agent-api-auth`
authenticates to the Session KV server with `SESSION_KV_API_KEY` and treats an
empty value as fatal, so it exits on every start and **no cluster events are
watched at all** — silently, since the container stays Ready and no probe covers
the watcher. The drift detector, in the same container and on the same key,
fails the same way and as quietly, where an install has enabled it. The rest are degradations: the Session KV server refuses every
authenticated request with a 503 and says why, and identity hashing falls back
to a per-process random salt with one warning.

The projected token uses the audience `kubeagents-credential-proxy`, expires
after one hour, and is mounted at
`/var/run/secrets/kubeagents/serviceaccount/token` in the stateful broker's credential
runtime (the exec tier does not mount it). A token
for the gateway's own broker audience, `kubeagents-credential-proxy-chat`, is mounted
read-only in the `platform-agent` container, because that is how the agent
authenticates to a broker that is not on loopback and how the broker knows it is the
gateway calling. The event watcher has a separate one-hour token with the Kubernetes
API's default audience, plus the cluster CA and Pod namespace, mounted at the
conventional in-cluster path in `agent-api-auth`, and a third, for the broker's
`kubeagents-credential-proxy-watcher` audience, mounted in `agent-api-auth` alone: the
event watcher and drift detector present it to the broker's watcher routes for their
Google calls. Three differently audienced tokens therefore sit in the gateway Pod: the
two broker-audience ones, which the Kubernetes API will not accept, and the event
watcher's Kubernetes token, which it will. None is shared with the sandbox or
dashboard, and the model's container holds only the chat one.
Deleting a default token during startup is intentionally not used: projected
tokens rotate, and mount-time exclusion is reliable.

## Request Paths

### CLI commands

The sandbox image contains wrapper binaries instead of credential-aware CLI
binaries. A wrapper sends the executable name and argument array to the local
proxy. The credential runtime directly executes the corresponding real CLI and
returns output and exit status. It never evaluates an agent-supplied shell
command.

The wrapper sends no environment, with one exception. On a `gcloud` call it
forwards `CLOUDSDK_METRICS_REQUEST_ATTRIBUTION` (or falls back to the worker's
`CREDENTIAL_PROXY_ACTIVE_SKILL_FILE`) as the `gcloudAttribution` request field
when the value matches `agent-skills/<ver> (skill:<name>)`. The proxy checks
the same grammar and logs and drops anything else so attribution never fails a
command. It sets `AI_AGENT=kube-agents` and any validated
`CLOUDSDK_METRICS_REQUEST_ATTRIBUTION` on the `gcloud` child only, so usage
attribution reaches Google Cloud and no other variable does.

Only `gcloud` and `kubectl` are forwarded from the sandbox. The proxy also
rejects known credential-disclosure, credential-replacement, and
self-modification operations, and the GitHub **write** path: merging a pull request
(`github.merge`), approving a review (`github.assent`), mutating through the
REST API (`github.api-mutation`), triggering workflows or releases
(`github.pipeline-trigger`), and repository administration — secrets,
variables, and repository deletion, archiving or editing
(`github.repo-administration`). Rulesets are not in that last list because
`gh ruleset` cannot change one: it has only `check`, `list` and `view`.
Reshaping a ruleset goes through `gh api`, so `github.api-mutation` is the
rule that refuses it and the id an operator will see.
Those five exist because the agent is the proposer: the review gate is only a
gate if the thing that opens a pull request cannot also merge it. Pipelines and redirections are interpreted by the sandbox shell
around an individual wrapper invocation, so they cannot execute inside the
credential broker. Requests that cannot be represented safely fail closed,
including:

- interactive TTY programs and password prompts;
- arbitrary binary or unbounded streaming input/output;
- file paths that refer to sandbox-only files;
- background processes or commands that outlive the request;
- commands exceeding request, output, or timeout limits;
- more commands at once than the broker admits: at most
  `CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS` (`8` on fixed/default profiles; `8` small, `12` `medium`, `16` `fleet` under `sizingProfile: auto`), and within that only as many
  as fit the child memory budget it derives from its container's memory limit (ten at
  the operator's 2Gi small default, so the slot cap of eight binds); a request waits up to 60 seconds for admission and is then
  refused with `503 CREDENTIAL_PROXY_BUSY`. At the broker's hard resource watermark (live
  cgroup memory, or a scratch volume near the sizeLimit it is evicted on) a background
  caller is refused at once with `429 CREDENTIAL_PROXY_RESOURCE_PRESSURE` and a
  `Retry-After`; the session role keeps one slot up to a higher ceiling; and
- more commands in one session than its budget allows. The wrapper sends the key of
  the run it belongs to as the request's `sessionId`: the kanban card, else the
  scheduled run, else the session (`HERMES_KANBAN_TASK`, `HERMES_CRON_RUN`,
  `HERMES_SESSION_ID`). No process environment crosses the SSH hop into the shell
  sandbox, so there the ForceCommand recovers the first two from the command's working
  directory, the card workspace or the run directory the cron workdir patch minted, and
  a chat turn, which runs from neither, sends no key; the session id reaches the wrapper
  where the terminal runs in its own pod, the profile and session pods. The broker counts
  per key: a shell or profile session past `BROKER_SESSION_MAX_TOOL_CALLS`
  commands is refused with `403 BROKER_SESSION_BUDGET_EXCEEDED` (the scope publisher is
  a script whose Job sets no key, so its calls are uncounted; a busy reply the wrapper
  re-sends is not charged, since the retries are one invocation), and any keyed session
  is refused the same command, on the same cluster, after it failed or was blocked
  `BROKER_SESSION_MAX_IDENTICAL_FAILURES` times with no success of the session's between
  (counted per command over the session's last eight failing ones, so a loop over two
  failing commands trips on each), with `403 BROKER_LOOP_BREAKER`;
  the site's [troubleshooting entries](site/src/content/docs/reference/credential-isolation.md#troubleshooting)
  carry the defaults and the operator's knobs. A key's counts last as long as the broker remembers it: a
  scheduled run's key names one execution, a card's names the card, so a card's ceiling
  and streak span its dispatches on a replica. The key is a loop guard, never an
  identity: it comes from the body, which the model composes, so no policy decision
  reads it, a request with no key is uncounted, and the authenticated principal stays
  the only input to who may do what. Each broker process counts alone, in a bounded
  LRU of sessions, so an exec tier of N replicas admits about N times the ceiling.

Standard input and full-duplex streaming require a future bounded protocol; the
wrapper does not silently consume an inherited protocol stream.

The current deny policy applies regular expressions to a normalised rendering of
the argument vector and permits flags before or between subcommands. Three
normalisations, and all of them matter for predicting what a rule will match:

- **Free-text flag values are dropped**, so prose the agent wrote is not searched
  as though it were a command path. Without this a pull request body containing
  the word "merge" tripped `github.merge`, which refused the product's own
  GitOps suggestions. The flag names remain, since a rule may key on one.
- **Attached shorthand values are split**, so `-XPUT` reads as `-X PUT`. gh,
  kubectl and gcloud are all Cobra/pflag, which accepts a shorthand's value with
  no separator, and a rule written for the separated spelling would otherwise
  miss it.
- **A shorthand buried in a cluster keeps its dash**, so `-iX PUT` reads as
  `-i -X PUT`. pflag also accepts a boolean shorthand and a value-taking one in
  the same token, and splitting only the first one off left the `-X` a rule
  matches on as a bare letter — enough for `gh api -iX PUT …/merge` and
  `gh auth status -at` to get through. Only the shorthands a shipped rule keys
  on are re-dashed, and the walk stops at the first non-letter, since
  everything from there is somebody's value rather than another flag.

A value that looks like a flag is never dropped: the free-text set is applied
without knowing the subcommand, and a name on it is not always value-taking.

The read-only policy (`command_policy.py`) reads the argument vector itself, not
that rendering, and matches each flag by name. kubectl looks a long flag up with
every `_` in its name read as `-`, so `--cache_dir=/x` is `--cache-dir=/x`. The
policy therefore judges a kubectl argument vector twice: with each long flag's
name in that spelling, and as written. A refusal of either reading refuses the
command, so a refused flag is refused in both spellings, and an underscore
spelling is allowed nowhere that it was refused before. Only the name before the
first `=` is read this way; the value after the `=` and bare words are not. The command runs with
the argument vector the caller sent. gcloud has no such alias and its flag names
are read as written.

This is an interim policy mechanism, not a general shell parser. If the policy grows
beyond these narrowly defined commands, it should use tool-specific argument
parsers over the structured argument vector.

### git configuration

A kubeconfig is not the only executable configuration the agent can author.
`git` selects both its transport and several helper programs from configuration
files, and it reads those from the working tree it runs in as well as from the
credential runtime's own home directory. Left at its defaults, a `git` the
sandbox requested can therefore name a program for the credential runtime to
execute, without the argument vector containing anything the deny policy would
match — the argv is only ever `git commit`.

The runtime consequently overrides those defaults for every command it runs,
through the environment rather than through a configuration file, so that the
settings cannot be edited by anything holding the volume:

- the transport allowlist is restricted to `https`, which git honors above the
  equivalent setting from every configuration file, including one supplied on
  the command line;
- the system configuration file is suppressed and the global configuration file
  is pinned to a path inside the runtime's private `emptyDir`. It is pinned
  rather than disabled because `gh auth setup-git` installs the GitHub
  credential helper by writing that file;
- the hooks directory is pinned to an empty, non-writable directory, which also
  neutralizes hooks installed into a fresh clone from a template directory;
- the filesystem monitor, which names a program and is invoked by a read-only
  verb, is disabled;
- commit and tag signing are disabled, and the signing program is set to a
  command that fails — for every signature format, not just the default one.
  Signing runs a program named in configuration, and the trigger is an ordinary
  `git commit`, so like the hooks pin above it its absence is reachable with no
  unusual argument at all. One pin is not enough here: git supports three
  signature formats, `gpg.format` is settable from the repository's own
  configuration, and each format reads its own program key, so pinning only the
  openpgp one leaves `[gpg] format = ssh` with `gpg.ssh.program` — and
  `gpg.ssh.defaultKeyCommand`, which needs no signing key configured at all —
  reaching a command through `git commit -S` and `git tag -s`. All four keys
  are pinned. The set is closed, which is what separates this from the
  arbitrary-name keys in the limitation below: three formats, three fixed key
  names. The `-S`/`-s` flags themselves are not refused, and need not be;
- subcommand autocorrection is disabled. This one is not defence in depth but a
  precondition for the refusal list below: with autocorrection enabled from a
  repository's configuration, a misspelled subcommand resolves to the real one,
  and a list that compares whole tokens matches nothing;
- a push stays in the repository the command names. A repository's own
  configuration can make a plain `git push` also push inside each submodule,
  to that submodule's own remote, and the check on the pushed branch reads only
  the repository the command names. The setting is pinned to `no`, which is
  git's default, and the flag that asks for the same on the command line is
  refused;
- a push sends no push option. A repository's own configuration can name push
  options that a plain `git push` sends to the remote, and the check on the
  push does not read them. The setting is pinned to an empty value, which
  clears the list, and the flag that sends one on the command line is refused;
  and
- both editors git launches — the message editor and the rebase sequence editor
  — are set to a command that does nothing and fails. They are set through the
  environment for the same reason as the transport allowlist: those two
  variables outrank the equivalent configuration setting from every file and
  from the command line. Nothing is lost, because the runtime has no terminal
  and so a command that needs an editor could never have succeeded.

Only settings whose disabled value is a working value are pinned this way. There
is no value of `diff.external` that means "no external diff" — git executes an
empty value — so pinning it replaces one code-execution setting with a `git diff`
that always fails, and it is deliberately not pinned.

The runtime additionally refuses, in the argument vector, the global options that
would undo the above: `-c` and `--config-env`, which set configuration ranking
above the pinned values; `--exec-path`, which selects the directory git executes
`git-<subcommand>` from; `--git-dir` and `--work-tree`, which identify a
repository directly and so bypass the containment check applied to the request's
working directory; and `--global`, `--system` and `--file`, which write the
configuration files being pinned. `--file` names its target explicitly and the
target is not a secret — `git config --list --show-origin` prints it — so
refusing the first two without the third would have closed nothing; it is also
an unrestricted write to any path, since the containment check inspects the
request's working directory and not this. Its short spelling `-f` is refused
only when `config` appears in the same argument vector, because on every other
subcommand `-f` is `--force`, which the skills issue. `-C` remains accepted
because the containment check resolves
it, and repository-local `git config` remains accepted because that is how a
clone's commit identity is set. Also refused are the subcommands whose function
is to execute a caller-named command — `bisect` (`bisect run`), `difftool`
(`--extcmd`), `mergetool`, `filter-branch` (`--tree-filter`), `send-email`
(`--smtp-server`), `instaweb`, `web--browse`, `help`, `fast-import`, the `p4`
and `svn` bridges, `interpret-trailers`, and `submodule foreach`.

The documentation viewer takes two entries rather than one, because it has two
triggers. `git help -m <page>` executes `man.<man.viewer>.cmd` through a shell
and `git help -w` does the same through `web.browser` and `browser.<tool>.cmd`,
which the `help` subcommand entry covers. But `git <any-verb> --help` is
dispatched to that same viewer with the verb still in the subcommand slot, so
`git status --help` reaches it while nothing in the argument vector is `help`.
The `--help` option is therefore refused as well, and both are needed: refusing
either alone leaves the other open. The keys carry an arbitrary name and so
cannot be pinned, and the cheapest sequence that reaches them is three ordinary
requests taking no lease at all — two repository-local `git config` writes and a
read verb. `-h` is not refused: git answers it from the subcommand's own option
table and prints usage without dispatching to a viewer. `web--browse` stays on
the subcommand list on its own account, because it is directly invocable and
runs the configured browser command; it never covered the `git help -w` route,
which reaches that code internally without the token appearing in the argument
vector.

The same category appears as options on subcommands the product has no reason to
refuse outright, so those options are refused instead: `--exec` and `-x`, which
run a caller-named command once per commit during a rebase; `-O` and
`--open-files-in-pager`, which run one over the matches of a search — reachable
by a read-only verb, needing neither a lease nor a file on the volume;
`--help`, described above; `--trailer`, which runs `trailer.<name>.cmd` to
compute a trailer's value and so puts a caller-named command on `git commit -m`,
the argument vector the skills already send; and
`--upload-pack` and `--receive-pack`, which name a program to run for the remote
end of a transfer. The last two are unreachable while the transport allowlist
excludes local paths, and are refused so that widening the allowlist does not
silently reintroduce them. `--upload-pack` has a short spelling and it is
deliberately not refused: `-u` means `--upload-pack` on `git clone`, but the
same two characters mean `--set-upstream`, `--update` and `--update-head-ok` on
other subcommands, and refusing it would refuse all four everywhere.
(`--receive-pack` has no short form.)

Every entry is matched against the whole argument vector rather than only the
region where git would honour it; against any abbreviation of it that git would
accept, since git's subcommand options take unambiguous prefixes; and, for short
options, anywhere inside a cluster, since git lets short options group into one
argument and carry a value attached to the last of them. Each of those three is
a spelling git honours, and a checker that recognises fewer spellings than the
executor accepts is the one defect this codebase keeps producing. Deciding where
a subcommand's options end, or which prefixes it leaves unambiguous, would mean
agreeing with git's parser indefinitely; the checker is instead strictly more
conservative than git. The cost is a refusal the argument's position would
otherwise excuse — a commit message that is the bare word `foreach` or `help`,
or `git clean -x` — which is the direction this is meant to fail in.

For the refused subcommand tokens and flags above, the check scans every
argument rather than only the global-option or subcommand slot so that a flag
or subcommand token cannot slip past a parser disagreement (`--attr-source`,
`--config-env`, and `--shallow-file` are also included in
`_GIT_GLOBAL_WITH_VALUE` and refused outright, so `_git_plan` and
`git_argument_violation` resolve the subcommand slot after global value options
and enforce `ALLOWED_GIT_SUBCOMMANDS` and `_git_config_violation` on that slot).

Refusals are reported as `SECURITY_POLICY_BLOCKED` with rule
`git.argument.refused`. No shipped skill uses any of them; every skill clone,
fetch and push uses an `https` URL built from a fixed prefix.

**Limitation.** Two gaps remain, and both are consequences of the same thing —
the runtime executing inside a tree whose contents the sandbox chooses.

The pins do not extend to configuration stored in a repository's own
`.git/config`. The sandbox no longer mounts that tree, so it cannot write the file
directly; what remains is the write routes, which is why they refuse every
spelling of `.git` a filesystem treats as `.git`. That refusal is a check rather
than a structural impossibility, and where every way of reaching such a key is
itself nameable the triggers are refused too — that is what the `help` and
`interpret-trailers` subcommand entries and the `--help` and `--trailer` option
entries above are for. This is weaker than a pin
and should be read that way. The key stays settable, so the refusals hold only
while the set of triggers is complete, and completeness is an empirical claim
about a program that changes: `man.<tool>.cmd` turned out to have two triggers
rather than one, and the second was found after the first had been closed and
documented as closed.

Measured against git 2.55 under the pinned environment, driving the runtime's own
executor, these repository-local keys still reach a command:

| Key                      | Reached by                                                          | Lease | Why it is not pinned            |
| ------------------------ | ------------------------------------------------------------------- | ----- | ------------------------------- |
| `diff.external`          | `git diff`, `git log --ext-diff`                                    | no    | no value disables it; see above |
| `diff.<driver>.command`  | `git diff`                                                          | no    | arbitrary name                  |
| `diff.<driver>.textconv` | `git diff`, `git log -p`, `git blame`, `git show`                   | no    | arbitrary name                  |
| `filter.<name>.clean`    | `git status`, `git diff`; also `git add`, `git stash`, `git commit` | no    | arbitrary name                  |
| `filter.<name>.process`  | `git status`, `git diff`; also `git add`, `git stash`               | no    | arbitrary name                  |
| `filter.<name>.smudge`   | `git checkout`                                                      | yes   | arbitrary name                  |
| `merge.<driver>.driver`  | `git merge`, `git cherry-pick`, `git rebase`                        | yes   | arbitrary name                  |
| `alias.<name>`           | `git <name>`                                                        | no    | arbitrary name                  |

Every key that needs `.gitattributes` is no harder to reach for it, because it is
an ordinary tracked file. The two `filter.*` rows need the tracked file
to be modified as well as the attribute to be set; with both in place a bare
`git status` runs the configured command.

The lease column is measured against the runtime's own check, not assumed. Six of
the eight are reachable without one, `git status` and `git diff` being the widest
of those routes; the two that do need a lease are only bounded by it in the weak
sense noted above, since the agent creates its own leases. Extending the pinned layer
does not close any of the eight: seven take an arbitrary name inside the key, so
there is nothing to enumerate, and the eighth has no value that means "off".
This is what separates them from the signature-format keys pinned earlier, where
the set of key names is fixed and finite and pinning therefore works.

The same measurement found several keys that do **not** reach a command here, and
each is worth knowing because it is a control rather than an accident, except the
last: `core.editor` and `sequence.editor` are outranked by `GIT_EDITOR` and
`GIT_SEQUENCE_EDITOR`; `core.sshCommand` is unreachable while the transport
allowlist is `https` only; `init.templateDir` installs hooks that the
`core.hooksPath` pin then ignores; and `core.hooksPath` and `core.fsmonitor` are
pinned directly.

`core.pager` is the exception, and it is closed by accident. It executes on a
read verb — `git log`, `git diff`, `git show`, `git branch` — whenever git has a
terminal on stdout. It does not execute here only because the runtime captures
output through a pipe, so git never starts a pager; `--paginate` does not change
that. Nothing declares this, so a change to how the runtime captures output would
turn a repository-local config value into arbitrary code execution. Pinning
`core.pager` would not help, because `pager.<command>` reaches the same place with
an arbitrary name in the key. The pipe is the control, and there is a test that
fails if it goes away.

`include.path` and `includeIf` are honoured from repository-local configuration,
so any of the keys above can be pulled in from an absolute path outside the
workspace rather than written into `.git/config` directly. That widens where the
value may sit; it adds no capability, and an included setting is still subject to
the pinned layer — an included `core.hooksPath` loses to the pin exactly as a
direct one does.

That file reaches the credential as well as the program search. A credential
helper configured there is itself a command, and it runs for any host the
installed GitHub helper declines to answer for — so it both executes and is
handed the credential being requested; a URL rewrite configured there changes
which host a fetch or push contacts, and the transport allowlist does not help
because the substituted host is `https` too. Neither is closed today. The
credential-helper half is closable — resetting the helper list in the pinned
layer and reinstating the runtime's own helper immediately after it discards a
repository's helper while leaving authenticated push working — but that couples
the runtime to the value `gh auth setup-git` writes, and it has not been done.

As a latent defence-in-depth layer behind `/v1/exec` (which currently refuses
`git` at `EXEC_ROUTE_EXECUTABLES`, while broker-internal git uses
`VCS_GIT_SUBCOMMANDS`), `git_argument_violation`
enforces an explicit allowlist of subcommands (`ALLOWED_GIT_SUBCOMMANDS`)
alongside the denylist, failing closed on unknown or custom verbs if `git` is
ever re-admitted to `/v1/exec`. Writing configuration via repository-local
`git config` on that path is restricted to author identity keys (`user.name`,
`user.email`), with non-query mutations to other keys refused.

Reducing both is the motivation for having the runtime receive file content from
the sandbox rather than operate inside a directory the sandbox controls. The
mechanism for that is described below; until the skills are moved onto it, a
cloned working tree is sandbox-controlled input and not a trust boundary.

### Broker-owned working trees

The controls above all work on the argument vector, and every one of them shares
a premise: the runtime executes inside a directory the sandbox owns. That premise
is what makes repository-local configuration reachable at all, and it is the
reason enumeration cannot finish — the dangerous keys carry an arbitrary name
inside the key, so there is no finite set to deny.

The alternative is to stop passing a directory. The version-control routes
(`/v1/vcs/*`) do that. The sandbox sends a git bundle, a branch and a message,
or names a repository to read. The runtime runs its own git in a scratch
directory on its own volume and deletes that directory before it answers. The
sandbox never names a path and never sees one come back. The content workspace
(`/v1/workspace/*`) kept `{path, bytes}` trees open across requests for the same
purpose. It is retired (#4243): its reads go through `POST /v1/vcs/snapshot`, and
its writes through `clone`, `publish` and `proposal-create`.

Four things hold it together, and they are not equally strong:

- **Disjoint roots, checked.** The scratch root is under the runtime's own state
  directory, and `assert_disjoint_roots` checks at construction that it does not
  overlap the agent-shared workspace root. A mount rearrangement that collapses
  the two is a runtime that refuses to start rather than one that starts without
  the property.
- **One path validator.** One function (`validate_path` in
  `agents/platform/scripts/workspace_paths.py`) decides what a path in a
  `snapshot` request may name, refuses rather than normalises, and refuses every
  spelling of `.git` that a filesystem treats as `.git`. A checker that disagrees
  with itself about what `manifests/../.git/config` means is the defect class
  this document keeps describing.
- **A separate door for the runtime's own git.** Broker-internal git does not go
  through `/v1/exec`. It accepts a literal allowlist of the subcommands the
  version-control broker issues (`VCS_GIT_SUBCOMMANDS` in
  `agents/platform/scripts/credential_proxy.py`), refuses `-C`, and is contained
  to the scratch root. Keeping the two apart is what lets the sandbox-facing
  answer stay "git is not reachable" rather than "git is reachable, narrowly".
- **Geometry, not checked here.** The scratch root is on
  the runtime's own volume, which the sandbox container does not mount. Nothing in
  the process can verify that; it is the same argument this document already makes
  about `$HOME/.gitconfig` and `KUBERC`, and it is exactly as weak. The
  structural form of it is the separate broker Pod, where there is no shared mount
  to name.

The scratch trees are on the runtime's own emptyDir, which is node ephemeral
storage rather than a disk of its own. Each tree lives for one request. A clone
over `CREDENTIAL_PROXY_MAX_CLONE_BYTES` (256 MiB by default) is refused, and the
resource watermark relief step (below) removes scratch that no request of this
process owns. [The seam](designs/version-control-support.md#3-the-seam) owns the
ceilings.

Be precise about what this does and does not do. It does not change what `git`
executes: a repository-local `.git/config` in the runtime's own tree would still
run what it names. What changes is who can write that file: the sandbox sends
file contents and names, never a `.git` path, so nothing it sends can define a
key in the scratch repository's configuration.

The listener is threaded, one connection per thread, up to
`CREDENTIAL_PROXY_MAX_THREADS`: by default the sum of Envoy's connection ceilings
to the broker's socket, read from the Envoy config shipped beside the broker
(4160 as shipped: the credentialed route's 4096 and the probe's 64, and 1024 for
a cluster that sets none). A connection past it is answered `503` with
`Retry-After` and closed.

### Agent-supplied kubeconfigs

A Cluster Agent profile pins itself to one cluster through `KUBECONFIG`, so the
sandbox names the document a credentialed `kubectl` would otherwise open. The two
no longer share a filesystem, but a name the broker resolves on the sandbox's
behalf raises the same question a shared volume did.

A kubeconfig is executable configuration rather than data. Left unconstrained it
offers the sandbox several ways past the boundary this design establishes:

- `users[].user.exec.command` and `users[].user.auth-provider.config.cmd-path`
  run a program inside the credential broker, next to the credentials;
- `clusters[].cluster.server` and `proxy-url` choose where the access token
  minted by `gke-gcloud-auth-plugin` is sent, with `certificate-authority-data`
  supplied by the same author so TLS still validates;
- `users[].user.tokenFile` reads a broker-side file of the author's choosing and
  sends its contents as the bearer token; and
- `insecure-skip-tls-verify` removes the remaining obstacle to the above.

None of this is visible to the deny policy described above, which matches
against the argument vector — the argv is only ever `kubectl get pods`.
Validating the document instead would mean maintaining a denylist over a format
that keeps growing, and would not hold regardless: the sandbox can rewrite the
file between the check and the open.

The proxy therefore treats an agent-supplied kubeconfig as a **name, not as
content**. This is possible because the sandbox never legitimately authors one.
Every kubeconfig the system uses is produced by `gcloud container clusters
get-credentials`, which already runs in the broker. The proxy reads exactly one
string out of the caller's file — `current-context` — accepts it only if it is a
well-formed `gke_<project>_<location>_<cluster>` name, and regenerates the
kubeconfig itself into a directory backed by a broker-only `emptyDir`. That
regenerated file is what every proxied `kubectl` command runs against. A gcloud
call gets an empty per-call file instead (get-credentials fetches into its own
scratch file). No field the
sandbox wrote is ever interpreted, and there is no check-then-open window,
because the sandbox never had a handle on the document that is opened.

The same substitution is applied to a `--kubeconfig` flag in the argument
vector, which `kubectl` prefers over the environment; covering only the
environment would leave the flag as an equivalent path. Shim and broker scan
only up to the `--` where kubectl's own flags end. `get-credentials` is
handled as the one command permitted to author a kubeconfig: gcloud writes into
the broker's own directory, the result is filed under the context it selects, and
the context name is what the caller gets back; the shim files the returned copy
on the sandbox side. The visible pin
that profile scaffolding records and the Cluster Agent preflight inspects
therefore still exists, without being what a later command opens.

With the kube-api proxy in use (`KUBE_PROXY_URL` set in the shell sandbox),
the shim answers a `get-credentials` that names its cluster, one location and
`--project` itself (#5447). One `/v1/gcp/` read of the cluster (the relay's
`gcp.api.container.clusters-get` route, on the broker's identity) checks that
the cluster exists and is running. Then the shim writes the same kube-proxy
kubeconfig it builds from a broker answer. No broker command runs, so there is
no command audit line (the relay's line names the principal and the path) and
no managed kubeconfig is filed for that cluster. Any other answer, any other
argv, and a profile task's call go to the broker as above. The read carries the
`X-Kube-Agents-Get-Credentials-Check` header, and the broker refuses it for a
cluster `spec.scope.exclude.clusters` names, so the call goes to the broker's
`get-credentials`, which refuses that cluster itself. The header only narrows:
without it the read is unchanged, so the reconcile's existence check of an
excluded cluster stays allowed.

Consequences:

- Naming a cluster is not additional authority. `get-credentials` is bound by
  the same Workload Identity the broker already holds, so the sandbox can only
  name clusters that identity could already reach. The relay read that answers
  a `get-credentials` in the shim runs on that identity too.
- Only GKE contexts are supported, because the context name is what makes
  regeneration possible. A pin the proxy cannot regenerate from — no
  `current-context`, a non-GKE context name, or a merged `path1:path2` list — is
  rejected with `400` rather than honored.
- A cache miss costs one `get-credentials`, preceded by one
  `clusters describe` to decide which control-plane endpoint to reach (DNS,
  private, or gcloud's default), plus a describe of the agent's own cluster
  when the private endpoint is a candidate. A caller's
  own `get-credentials` that names no endpoint flag, and names its cluster
  and location (the project may come from the broker's own), gets the same
  decision spliced in, since its output
  becomes the managed kubeconfig for that cluster;
  `docs/designs/private-endpoint-selection.md` has the rule. The common paths
  warm the cache themselves, since profile scaffolding and context switching
  both begin with that command. The target describe is memoised per cluster
  for a minute rather than for the life of the broker: the endpoint can be
  opened or closed on a running cluster, and the proxy is a daemon that would
  otherwise keep acting on the configuration it first saw. The own-cluster
  describe is kept for the life of the broker once it has answered, because
  the install's VPC does not move; a failed one is retried after a minute.
- `current-context` is read with a real YAML parser, so a valid kubeconfig in
  any legal spelling is recognized, but deliberately with PyYAML's pure-Python
  `safe_load`. The C loader recurses in C and terminates the broker with
  `SIGSEGV` on a deeply nested document, where the Python loader raises a
  catchable error. The input is chosen by the sandbox, so this is a
  denial-of-service boundary rather than a performance choice.
- `gcloud container clusters get-credentials` runs against an isolated scratch
  kubeconfig, and the result is filed under the context it names. It never writes
  the broker's own base kubeconfig. That base file is where a request naming no
  cluster resolves, and `bootstrap` sets its `current-context` — and its
  default namespace — to the host cluster once at startup. Leaving it alone is
  what keeps a context-less `kubectl` on the host cluster instead of following
  whichever cluster was fetched last, pod-wide. A caller names a different
  cluster in one of three ways, all resolved by the sandbox's shim
  (`credential_proxy_client.py`) to the context name the broker regenerates from:
  `KUBECONFIG` or `--kubeconfig` pointing at a per-target file, which keep
  precedence; a `--context` that is a GKE context name, forwarded as that name;
  or, later in the same command line, nothing at all — a context-less `kubectl`
  run after a `get-credentials` that was given no `KUBECONFIG` destination, as
  in `get-credentials seeded-a && kubectl get pods`, reaches that cluster, as
  `gcloud` would on a workstation. The pin is keyed on the nearest shell
  process above the `get-credentials` (its pid and start time), and a `kubectl`
  finds it by the same walk, after first checking its own pid for the case
  where bash exec'd it in the shell's place: both step over `timeout`, `xargs`
  or a helper script and key only processes whose `/proc` command name is a
  shell. So a `timeout 60 gcloud …`
  fetch pins the line and replaces an earlier fetch's pin in it. sshd, which
  outlives every command line on the Hermes connection, is never keyed, so no
  pin outlives the line. sshd is pid 1 in the sandbox and the walk stops
  there, so no shell above it can be keyed either. A pin counts only when it is
  a regular file, not a link or a FIFO, owned by the uid reading it, so the hermes
  principal, whose `HERMES_HOME` is the agent-owned `/opt/data`, is not steered
  or stalled by a file the agent planted. The pin lasts one command line and
  never becomes the pod's default: the next command and a resumed card have a
  different shell and read the host cluster. A backgrounded subshell of two or more
  commands, `( get-credentials a && … ) &`, pins that subshell alone, so
  parallel fetches written that way do not race; bash execs a one-command
  `( get-credentials a ) &`, so that fetch pins the line's own shell, as it
  would without the parentheses. Other parallel fetches in one line also share
  the line's pin, last writer wins: bare
  `get-credentials a & get-credentials b &`, `xargs -P`, and `#!/bin/bash`
  helper scripts run by path, whose command
  name is the script's rather than a shell's. Parallel work that needs
  different clusters exports `KUBECONFIG` per target. A fetch inside a forked
  stage of several commands, `{ get-credentials a; … } | tee log` or `$( … )`,
  pins that stage, and a `kubectl` after it reads the host. Bash also execs the last command of a bare
  `bash -c`, so a helper script run there holds the shell's pid under its own
  name and a `kubectl` it starts reads the host; the Hermes command wrapper
  runs the command inside an `eval` that is not its last line, so this does
  not arise there. A
  `get-credentials` given no `KUBECONFIG` destination also asks for its file
  back and lands it at
  `${HERMES_HOME:-/opt/data}/.kubeconfigs/kubeconfig_<project>_<cluster>_<location>.yaml`
  (in `$KUBE_AGENTS_KUBECONFIG_DIR` instead when that is set, as on a profile
  worker, #7462),
  and prints the `export KUBECONFIG=` and `--context` lines that reach that
  cluster from later commands. It writes the file and the pin only when its
  caller owns `.kubeconfigs`; another caller gets neither, and is told to name
  a file of its own
  ([`kube-proxy.md`](designs/kube-proxy.md#4-sandbox-kubectl-and-kubeconfig-setup)).
- A `kubectl` read that names no cluster that way and comes back empty or with
  a server NotFound says where it looked. For `get`, `describe`, `events`,
  `logs` and `top`, the broker appends one `[credential-proxy]` line to stderr
  naming the host cluster and saying `--context <name>` reads another one.
  Without it, a worker read a namespace on the host, got NotFound, and
  reported it missing from the fleet (#3375). stdout and the exit code are
  unchanged, any other result comes back as it was, and the line avoids the
  words the refusal stop reads, so it's never counted as a refusal.
- A `gcloud compute regions describe` that exits 0 and prints a `quotas` list
  with no `N4_CPUS` or `C4_CPUS` row gets one `[credential-proxy]` line on
  stderr on the same terms. The output has no per-family CPU row for N4, C4 and
  the newer families, so the line gives the `gcloud alpha services quota list`
  read of `compute.googleapis.com/cpus_per_vm_family` that has their limit,
  with the region and project from the argv when they are plain IDs and
  placeholders otherwise. It says how to read the value (`-1` is unlimited, an
  empty value is unconfirmed) and that the read carries no usage. A profile
  caller's confined call never gets it: the confined run does not add the line.
- Proxied `kubectl` reads get `--request-timeout=30s` and a 60-second deadline,
  so an unreachable control plane fails in seconds rather than holding a broker
  worker for `kubectl`'s 300-second client default. Commands that are meant to
  block are exempt and keep that default: `wait`, `rollout`, `delete`, the
  interactive verbs (`exec`, `attach`, `debug`, `port-forward`, `proxy`),
  `logs --follow`, anything watching with `-w`, and any command whose caller
  supplied its own `--timeout` or `--request-timeout`.
- A proxied `kubectl describe` runs with `--show-events=true`. `kubectl` 1.36
  prints no Events when a describe matches more than one object and the flag
  is absent, and the preferences file that restores the default in the shell
  and worker images cannot apply here, because the broker runs `kubectl` with
  preferences off (`KUBERC=off`). The broker adds the flag after
  command policy has admitted the caller's own argv, directly after the
  executable, where a `--` or a trailing name cannot change what it means. No
  other verb gets it, a help request (`-h`, `--help`) is left as written, and
  policy never evaluates the command the broker builds. A caller on this path
  cannot turn Events off: only the profile role runs `kubectl` here, and its
  flag allowlist and task confinement refuse `--show-events` in every
  spelling. The executor would leave a caller's own `--show-events` as
  written, but that branch is defence in depth that no route reaches today.
- The broker reads a command's output as it streams and keeps at most
  `CREDENTIAL_PROXY_MAX_OUTPUT_BYTES` of each stream (8 MiB as the operator
  deploys it); the rest is drained and dropped, so what a command prints past
  the cap costs the broker nothing. The same bound applies to the decoded
  text's UTF-8 size, so output that is not UTF-8, whose every byte becomes a
  three-byte replacement character, cannot cost more than text does. The reply
  says when it was cut: `truncated` is true when either stream was cut,
  `stdoutTruncated` when the cut fell on stdout, `bytesWritten` is the stdout
  the caller receives in UTF-8 bytes, and `limit` is the cap (all four are
  present on every completed reply). When stdout was cut the shim exits
  `EXIT_OUTPUT_TRUNCATED` (74, `EX_IOERR`) whatever the command exited, and
  prints the counts after its `credential proxy output truncated` stderr
  marker, so a cut `-o json` dump reads as a failure to the model's own
  `kubectl` and to a script alike, never as an exit 0 with a partial payload; a
  cut on stderr alone keeps the command's exit code, and the marker says stdout
  is complete.
- For a profile worker or a session pod (`REDACTED_OUTPUT_ROLES`), the broker
  replaces every credential shape in stdout and stderr with `[REDACTED]`
  before it answers (`exec_response`). The shapes are `credential_shapes.py`'s,
  the list `redact_credentials` applies to the broker's own log lines, in a
  tool-output form (`TOOL_OUTPUT_SHAPES`): a token right after a JSON escape
  (`\n`, `\"`, `\u0041`) in `-o json` output is matched, and no match opens
  on an escape's letter, so the escape stays whole and the JSON still parses;
  a password in a URL may hold JSON escapes (Go's encoder writes `&` as
  `\u0026`); an authorization header value needs a header's context
  (`Authorization:`, `authorization=`, with the `[`, `map[` or quote a
  printed header map puts after it, or a curl `-H`) or a `bearer` or `basic`
  in any case whose value holds a digit, one of `+/=_-` or an inner `.`, so
  prose about basic or bearer auth reaches the model as written; and a
  private key is its PEM block, failing closed: through its END line when one
  starts within 16 KiB of the BEGIN line, else to the first unescaped `"`,
  16 KiB, or the end of the text, with nothing between checked against a
  key's grammar, so up to 16 KiB of other text after a key header may go with
  it, and a BEGIN line inside such a block extends it by its own block
  (`_PrivateKeyBlocks`); a key the cap cut goes from its BEGIN line to the
  cut (`redact_cut_private_key`); and a token a tool wrapped past a line
  break goes whole (`redact_wrapped_tokens`): a Google API key or OAuth
  token, a fine-grained GitHub token, a prefixed provider key, a Slack token
  or a JWT whose first part ends in `-`, `_` or `.` (spaces or tabs may follow
  it before the break), when the next line holds
  only the rest, up to its end or closing brackets that a `:` or `=` doesn't
  follow, and the two parts joined are the token's shape, from where the
  token starts (a prefix glued to it by a joiner stays). A token wrapped
  across more lines goes on while each line ends in a joiner and the next
  holds only one run by the same rule, with no cap on the lines; a lone word
  ending in a joiner after a wrapped token goes with it, and so does the lone
  run on the line after that, failing closed. Whether it is a token is read
  from its first two lines, so one wrapped so narrowly that they fall short
  of its shape isn't taken. The output cap is applied while the command runs,
  so the bytes past a cut are never held; the redaction is carried across the
  cut instead: the characters just before it also get the shapes' leading
  literals matched, with their leading boundary and at least four characters
  of a body (`redact_cut_tail`), so a token the cap left shorter than its
  shape's minimum length is replaced too, and a word ending in `ghs_` or
  `ASIA` is not. A cut inside a wrapped token's next line takes the head, the
  break and what was kept, from the earliest lead whose alphabet runs to
  the break (a glued prefix goes with it, failing closed), with the same
  four characters after the lead counted across the break. A command killed mid-write, for a timeout or a stop (the
  drain, a caller's ceiling), is cut the same way, on both streams. On stderr
  the cut is where the output ended, before any `[credential-proxy]` line the
  broker appends. The exit code,
  the flags and `bytesWritten` (the command's own stdout bytes the cap kept)
  are the same as for any caller; the log records how many shapes were
  replaced and nothing of what they were. In the exec reply, a stream that
  holds a NUL character gets the note `EXEC_OUTPUT_WITHHELD` in the place of
  the command's output when a credential shape shows in a copy of the stream
  without its NUL characters (`_withheld_exec_stream`). A NUL character
  counts in three forms (`EXEC_OUTPUT_NUL_FORMS`): the character, the JSON
  escape `\u0000` and the YAML escape `\0`; no other escape is read. The cut
  is carried to its place in the copy, and an escape the cut left short at
  the end of the stream goes from the copy too. A line break with its indent
  directly before the escape `\0` counts in the copy as one space
  (`EXEC_OUTPUT_FOLD`). A `[credential-proxy]` line
  after the cut stays behind the note, and the copy's shapes are in the
  logged count. A stream in whose copy no shape shows keeps its NUL
  characters and is redacted as any other; a stream of plain text with a
  shape and one of the two escapes in it is the note, not the text with the
  shape replaced. The shell's output is returned as
  captured: the Hermes runtime behind it redacts tool results on its side,
  with its own redactor. Before that redactor's masking, and after its
  exact-match scrub of registered vault values and its own join of a token
  split over lines, the shared module's wrapped-token pass runs
  (`AuditRedactor._redact_wrapped_tokens`, applied by
  `deploy/docker/patches/credential_redaction.py` whenever Hermes masks). So a
  token wrapped past line breaks goes whole there too, across any number of
  lines. On a line where a `ya29.` token runs straight into `=` or `:`,
  Hermes's assignment pass runs before its masking too, so the token's mask can't take the
  credential key and leave its value (#8561). There each glued token is
  first masked up to its key with Hermes's own token mask, and the pass runs
  on the text from each key on, so the value is masked whatever the token's
  body (#8828).
  The same redaction, on every string value and object key of the JSON
  answer, applies to the MCP relay replies of these roles and of the
  gateway's `chat` role (`REDACTED_MCP_RELAY_ROLES`): Hermes's patch masks
  terminal output, but not an MCP tool's result. It applies to the Cloud API
  relay's answers for these roles, to these roles'
  audit-report reads and the `a2a-reports` role's (the A2A gateway's relay, which posts a report
  to chat; `REDACTED_REPORT_READ_ROLES`), and the version-control reads whose answer is a forge's text
  (`REDACTED_VCS_READ_VERBS`: proposal and issue views and lists, proposal
  commits, branch view), and to the A2A MCP server's one verb,
  `proposal-view`, which it answers to MCP clients outside the cluster
  (`REDACTED_VCS_READ_ROLES`). A JSON answer is redacted on its parsed
  strings; when that replaces nothing, its bytes are redacted as text too,
  since a parser keeps only the last of two equal keys and the first one's
  value would otherwise pass. A redacted object key that comes out equal to
  another key of the object takes an ordinal (`#2`, `#3`), so no value is
  dropped. A `clone` answer is not redacted: it is a git bundle in base64,
  which redaction would corrupt, and the files it carries reach the model
  through the worker's own file tools, which the broker does not see.
  Not redacted either: the `kubeconfig` field of a `get-credentials` answer,
  which is the file gcloud wrote (the cluster's endpoint, its public CA
  certificate and a `gke-gcloud-auth-plugin` exec stanza, with no token or
  client key). `audit_report.py finish` redacts a report's strings on the way
  into the store, but a profile worker's raw store `PUT` does not go through
  `finish`, so the read is redacted as well
  ([`fleet-audit-report-store.md`](designs/fleet-audit-report-store.md)). The
  listener checks the writer stamp's sha256 against the stored bytes before
  it answers; the broker redacts after that, passes `X-Report-Writer` on
  unchanged, and passes a UTF-8 report with nothing to replace byte for byte.
  The redaction of an MCP relay reply, of a Cloud API relay answer and of an
  audit-report read takes the
  body as UTF-8 text and decodes no other encoding: a body that is not valid
  UTF-8, or that has a zero byte, is the route's 502 with no content of the
  body.
  What the redaction is: a guard against a credential the model reads by
  accident in output. It is not an exfiltration control against a model that
  reshapes output on purpose; the broker's read-only gates and the
  absence of secret reads are the controls there. As in the log form, it
  does not match a token glued to a word character before it
  (`AWS_AKIA...`), PGP armour, or a value wrapped in base64.
- At most
  `CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS` requests that run commands are in
  flight at once (`8` on fixed/default profiles, stepping `8` small, `12` `medium`, and `16` `fleet` under `spec.deployment.sizingProfile: auto`; the operator sets it, as it sets the output cap, and
  reserves the name; the fixed-`2Gi` exec tier stays at 8). A slot is held from admission until the response is on
  the wire, because everything a request costs lives that long: a child
  process plus about six times the output cap of transient copies in the
  broker (the captured streams, their decoded text, the JSON body and its
  encoding).
  The children a request spawns are charged separately: every request that runs
  commands reserves 128 MiB for them at admission, and the sum of reservations plus
  the output allowance of the slots in use has to fit the budget the broker derives
  from its container's memory limit (`CREDENTIAL_PROXY_MEMORY_LIMIT_BYTES`, a Downward
  API `resourceFieldRef` the operator renders; the cgroup's `memory.max` when it is
  absent or not a positive integer; no budget when neither is readable) less 192 MiB for the broker and Envoy.
  At the operator's
  defaults (a 2Gi limit on `small`, raised from 1Gi when the kanban slot default rose to six) that admits ten
  requests at once, whatever executable fills them; the slot cap of eight is the upper
  bound on `small` and fixed profiles (`8` slots); under `sizingProfile: auto`, `4Gi` `medium` admits `22` (held to `12`, leaving `1792 MiB` headroom) and `8Gi` `fleet` admits `45` (held to `16`, leaving `5184 MiB` headroom). The container's limit moves through the CR,
  `spec.deployment.credentialProxy.resources`, which merges over the operator's
  defaults per key; raising it raises the budget ceiling. The slot cap still follows
  `spec.deployment.sizingProfile` alone, because an explicit `CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS` override is reserved by the operator. A limit under which the budget would admit fewer than two
  requests at once (544 MiB at the 8 MiB output cap) is treated as no budget, with a
  startup WARNING naming the limit read and that floor: GKE Autopilot without bursting
  sets limits equal to requests, so the proxy's limit there is its memory request, and a
  budget that serialised every command would cost more than the out-of-memory exposure
  it prevents. The operator declares that request at 2Gi on Autopilot (1Gi on Standard),
  above the floor, so that the budget engages there too, admitting ten on `small`, held to eight by
  the tier's slot cap; the floor remains for a CR override that sets a smaller request.
  The exec and vcs routes hold a slot and a reservation; the vcs route reads its
  body, which may carry a bundle of tens of MiB, only once admitted, while the
  exec route's body (at most 1 MiB) is read before.
  The Cloud API relay (a bounded read of its own) takes no
  slot and no reservation; the forge refresh takes no slot and reserves only when it
  will run its helper, which a coalesced refresh does not.
  A request that waits more than 60 seconds for admission is answered
  `503 CREDENTIAL_PROXY_BUSY`, naming the slot cap
  (`the credential proxy is at its limit of 8 concurrent commands …`) or the budget
  (`the credential proxy is at its child memory budget (… MiB in use of … MiB: … MiB reserved for children, … MiB of output allowance for … requests) …`),
  the background share (`the credential proxy keeps … of its … admissions for interactive work …`)
  or the interactive cap (`the credential proxy keeps one of its … admissions for background work …`),
  whichever held it, or, when the request itself fits and only requests ahead of it that
  are waiting for the budget kept it queued, the queue
  (`the credential proxy's admission queue is held by requests waiting for its child memory budget (…) …`).
  The queue is in arrival order inside each admission class, with interactive requests ahead
  of queued background ones (`designs/credential-broker-exec-tier.md` §4.2), except that a
  forge refresh that fits the budget passes requests only a slot cap holds (the full slot cap,
  or their own class's full cap), since it takes
  no slot.
  Beside the static budget sits the resource watermark gate, which reads what the container
  holds now: the working set (`memory.current` less `memory.stat`'s `inactive_file`, the
  kubelet's eviction signal) against `memory.max` on every admission, and the state and
  `/tmp` emptyDirs against the caps the operator passes
  (`CREDENTIAL_PROXY_STATE_LIMIT_BYTES`, `CREDENTIAL_PROXY_TMP_LIMIT_BYTES`: each volume's
  sizeLimit, or, when an override puts the container's ephemeral-storage limit under the
  two sizeLimits together, shares of that limit in the sizeLimits' proportion, summing to
  it, since the kubelet sums the volumes into that one limit; a volume with no cap is off,
  since statvfs on an emptyDir reads the node, not the cap) on the memory sampler's 30 s
  tick. From the soft watermark
  (`CREDENTIAL_PROXY_MEM_SOFT_PCT` 75, `CREDENTIAL_PROXY_DISK_SOFT_PCT` 70) admitted commands
  run one at a time and the first tick reclaims orphaned vcs
  scratch, collects and trims the allocator. From the hard watermark
  (`CREDENTIAL_PROXY_MEM_HARD_PCT` 85, `CREDENTIAL_PROXY_DISK_HARD_PCT` 80) a background
  caller is answered at once, before it queues, with
  `429 CREDENTIAL_PROXY_RESOURCE_PRESSURE`, `Retry-After: N` (5 to 30, drawn at random) and
  the same envelope plus `retry_after`, with `retry in N s` in the text the shim prints; one
  slot stays open to the session role, which is the one interactive class, up to a ceiling
  of 92% memory or 90% disk, past which it is refused too. A level is left only once the
  readings clear three points under the watermark it was entered at, so a reading that
  hovers at a watermark is one episode: one transition line, one relief. A vcs verb
  refused this way has its body drained before the 429, so a
  publish still sending its bundle reads the refusal rather than a reset. Under the clamp that reserve is a
  slot in the executor as well, one above the background commands running (those admitted
  before the clamp arrived keep their slots) and bounded by the configured cap alone, not by
  the interactive class cap of `designs/credential-broker-exec-tier.md` §4.2, which the
  shell's sweep can hold when the clamp arrives: a session's command runs beside them, and
  passes background requests the clamp holds. The class is the authenticated role, never a header. The gate covers
  `/v1/exec`, `/v1/vcs/*` and the feedback route; a `/v1/k8s` list without `watch=true`
  takes the hard check alone, and a
  watch passes. A missing or `max` `memory.max` turns the
  memory half off. The refusal counts under `bound="pressure"`, and
  `kubeagents_credential_proxy_resource_watermark_ratio` carries each resource's fill.
  A long-running command holds its slot and reservation for as long as it runs,
  and a caller that stops reading its response is given up on after 60 seconds
  so that it cannot keep them.
- An exec command whose caller disconnects while it runs is ended rather than
  left to run to its deadline for nobody: `SIGTERM`, then `SIGKILL` two
  seconds later, to the whole process group it started. The same two-step end
  applies at the deadline. On the exec, vcs and forge refresh routes, a caller
  that disconnects while queued for admission (a slot, the child memory budget,
  or both) is dropped without anything being started; a vcs verb's own git commands, once started, run to completion
  unwatched. Admission goes in arrival order inside each class, so the caller refused
  after the wait is the one of its class that waited longest. Disconnecting means the peer closed for good
  (`POLLHUP` on the broker's Unix socket); a peer that only shut its writing
  half is still answered, and a broker spoken to over TCP, where a closed peer
  and a half-closed one look alike, runs its commands unwatched.
- All the commands one request runs share one deadline,
  `CREDENTIAL_PROXY_TIMEOUT_SECONDS` (five minutes) counted from admission: a
  vcs publish's several network git commands, and a first kubectl's
  credential fetch (itself on the shorter kubectl deadline) followed by the
  kubectl, are each capped to what is left of it. A vcs body must also arrive
  within 60 seconds of admission. Envoy's stream idle timeout in front of the
  runtime is twenty minutes: the broker writes nothing to a stream until the
  request is answered, so the silent worst case is that deadline plus the
  slot wait, the kill grace and its settle after `SIGKILL`, and the drain, a
  little over six minutes at the defaults, and a silent request that reaches
  its deadline is still answered
  with its partial output and the timed-out notice rather than reset by Envoy
  first. An operator raising `CREDENTIAL_PROXY_TIMEOUT_SECONDS` keeps the
  Envoy timeout above it plus the minute.

### Cloud API reads

`GET /v1/gcp/<host>/<path>?<query>` relays one Google REST read the sandbox cannot
make itself. The credential runtime holds the request to normal form, checks the
host, method and path against the code allowlist in
`agents/platform/scripts/api_policy.py` (Cloud Monitoring, Managed Prometheus,
Cloud Trace, Cloud Billing Catalog public `services` and `skus` lists, Cluster Director ML Diagnostics `machineLearningRuns`, `monitoredEvents`, `profilerTargets`, and `profilerSessions` list and get reads, and GKE cluster reads), forwards it on its own identity with
only its own `Authorization` and `Accept` headers and the credential-substituting
query keys removed, and returns the upstream status, `Content-Type` and body
unchanged under a response cap and a deadline (a route with a projection, the GKE
cluster list and get, returns its 2xx body cut down to the fields it names; an answer to a
profile worker goes through the reply redaction above). One read is a
`POST`, Logging `entries:list`: its JSON body is read under a size cap, held to the
table's body check (one `projects/<project>`, no other resource), and forwarded as the
runtime's own serialisation. Two BigQuery entries are not forwarded: on an install that
sets `billingExport` the runtime builds and runs a named query over the billing export
itself ([`designs/billing-export-queries.md`](designs/billing-export-queries.md)). The shell role may call the relay, and a profile worker for six of the
reads on the project of its task (a refusal of such a read names a `caller.*` or `scope.*` rule);
token-issuing hosts are refused before the table, redirects are not followed, and
a refusal is a 403 naming a `gcp.api.*` rule. Widening the table is a pull request.
[`designs/gcp-api-relay.md`](designs/gcp-api-relay.md) is canonical.

### Remote MCP servers

`POST /v1/mcp/<server>` relays one JSON-RPC message to a remote MCP server on the credential
runtime's own identity. The code table in `agents/platform/scripts/mcp_policy.py` names each
server and the exact tools it may call; each server in the table today is a Google API host. A
proposal to add servers that are not Google's, with a credential that only this runtime mounts, is
in [`designs/external-mcp-servers.md`](designs/external-mcp-servers.md). Of it, `mcp_policy.py` has the
form of such an entry, and the operator part is built: `spec.integration.mcpServers` mounts one key
of a Secret into this runtime and gives it the list of the servers that are on. The gate for a
persona is built too: the operator gives each profile worker the names of the code entries that
are off for its profile (`A2A_PROFILE_MCP_SERVERS_OFF`), and the worker leaves a persona's server
with such a `broker` out of its turns.
`mcp_external_transport.py` has the transport pieces for such a host: the address check, the proxy
choice, the read of the key and the headers; no request path calls it yet. The table holds no
such entry. In this tree, no code outside the operator, the chart, the tests and the docs names the
variable `EXTERNAL_MCP_SERVERS_CONFIG` or the list key `external-mcp-servers.json`, and no code
that a request reaches reads the mount folder `/var/run/kube-agents/external-mcp-credentials`.

### Chat

Slack and Google Chat adapters send credential-free request payloads to Envoy.
The credential runtime owns platform tokens and performs the external API call.
Allowlisted users, payload size limits, and file size limits are enforced by the
relay.

### PlatformAgent API

The Kubernetes Service sends API traffic to port 8643 on `agent-api-auth`, the
native sidecar in the gateway Pod. It validates the configured external bearer
key, answers `GET /api/scope` directly from `fleet_scope.json`, the Cluster
Agent profile directories on the data volume, and `k8s-event-watcher`'s loopback
`/metrics` listener, and replaces the key with the fixed, non-secret sentinel
before forwarding other requests to port 8642 on loopback.
Existing API clients retain bearer-key authentication without placing the real
key in the sandbox.

A proposed route allowlist for this door, owned by kube-agents and part of the
harness contract, is in the draft
[`designs/agent-api-door-allowlist.md`](designs/agent-api-door-allowlist.md).

### GitHub and Minty

The credential broker obtains a Google OIDC identity token and calls Minty.
Minty validates CEL authorization rules for the authenticated agent identity and
requested repository, then brokers a repository-scoped GitHub installation
token with a maximum one-hour lifetime. The GitHub App private key remains in
Cloud KMS and signing uses `AsymmetricSign`.

The broker owns the only checkout. Proxied Git operations take file content and a
commit message rather than a directory both sides mount, so Git authentication,
CLI config, token caches, and the working tree all stay on the broker's own
volume. The sandbox receives only command output, never a mounted Git credential
file and never a `.git` it can write into.

## Kubernetes Details

- The broker Pod uses the configured PlatformAgent KSA — `spec.security.serviceAccountName`,
  defaulting to the agent's name — for its Workload Identity. The gateway Pod
  runs under `<agent>-gateway-agent` and the sandbox Pod under `<agent>-shell`,
  both annotated with nothing.
- `automountServiceAccountToken: false` applies to the Pod.
- The event watcher's projected ServiceAccount token is mounted only by
  `agent-api-auth`, and so is the watchers' broker token (audience
  `kubeagents-credential-proxy-watcher`). The `platform-agent` container mounts one of its own — the
  chat-audience token it presents to the broker Service — and the dashboard
  mounts none.
- Secret and credential-state volumes are mounted only in the broker Pod.
- Every container runs non-root, drops all Linux capabilities, disallows
  privilege escalation, and uses the runtime-default seccomp profile.
- No Pod sets `shareProcessNamespace`. The credential runtime is not in a Pod with
  anything that runs model-authored code, so the UID split that used to separate
  the sandbox from the credential runtime inside one Pod is no longer what holds
  the boundary: a Pod boundary does. The workspace PVC is likewise no longer
  shared with the credential runtime, which owns its own volume and takes file
  content rather than a directory.
- Every container the operator builds — the credential-cleanup init container,
  the agent, the dashboard, `agent-api-auth`, the log shipper — has a read-only
  root filesystem;
  writable state uses bounded `emptyDir` volumes, bar the log shipper's cursor
  directory on the `system-metadata` claim, described below. The sandbox and dashboard
  share a 2Gi `/tmp` scratch volume: the entrypoint runs several hermes
  invocations with `HOME=/tmp` before the agent starts, and those two
  containers already share the data PVC, so the shared volume is not a new
  channel between them. Note the lifetime this changes: `/tmp` used to be each
  container's own writable layer, discarded whenever that container restarted.
  An `emptyDir` is scoped to the Pod, so its contents now survive a container
  crash or restart and are visible to both containers' next boot. The log
  shipper gets no `/tmp`: it buffers in memory, and its one writable path is
  the directory below. Containers supplied through
  `spec.deployment.sidecars`/`initContainers` are appended to the Pod
  substantially as written; the webhook does not require a read-only root of
  them, so a CR can still add a writable container to this Pod. "As written"
  is not literal: the A2A render strips reserved-name
  volume mounts and bus-credential mounts from a sidecar, and writes two env
  names onto it because both feed the capability check rather than the
  container's own configuration - `A2A_CAPABILITY_REQUIRED` as an override
  that discards a CR value, `POD_NAMESPACE` as a default a CR value beats.
  Neither edit touches the container's filesystem posture, which is what this
  bullet is about.
- The log shipper's tail cursors, the two SQLite files that record how far it
  has read each log, live in a per-agent directory on the namespace's
  `system-metadata` claim, mounted into the shipper alone at a `subPath` of its
  own. A cursor on an `emptyDir` died with the Pod, and every replacement
  shipped each file again from its first line. The agent's data claim was not
  used for it because the agent and the dashboard mount that claim at its root,
  and a cursor file rewritten into something SQLite cannot open stops the
  shipper at every start; the `system-metadata` claim is reached by those two
  containers only through `subPath: session`, so no container the operator
  renders for model-authored code can write the cursors. Of the rendered
  containers the shipper is the only one with a mount under `fluent-bit-state/`;
  a CR's `spec.deployment.extraVolumeMounts` can still name the claim without a
  `subPath`, and the operator does not refuse it. The databases use the rollback
  journal rather than WAL: the claim is the gofer-backed mount under a runtime
  class, where WAL-mode SQLite corrupts, and a corrupt cursor on a claim
  outlives the Pod.
- A policy ConfigMap hash is placed on the Pod template to trigger rollout when
  command policy changes.
- The operator reports Ready only when every workload it renders is ready, with
  one deliberate exception: the capability verifier is not
  counted. It is a request-path workload, and a rollout of it should not flip a
  serving install to Provisioning. Because an install whose verifier is down
  refuses every submission, it reports itself through the `A2AVerifier`
  condition instead, which an install can be Ready and still carry.

## Deployment and Migration

The operator renders the `<agent>-gateway` Deployment, the `<agent>-shell`
StatefulSet, and the `<agent>-credential-proxy` Deployment and Service, and retains
the existing `<agent>-data` PVC. Before the agent starts, a
managed init container removes legacy gcloud, GitHub, Git, Kubernetes, AWS,
Azure, Docker, npm, and Python credential files from that PVC. This preserves
agent state without carrying credentials forward from an older deployment. It
deletes operator-owned resources from the abandoned two-Pod design:

- `<agent>-sandbox` Deployment; and
- `<agent>-sandbox` ServiceAccount.

Deletion refuses to remove resources not owned by the PlatformAgent.

Three names that used to be on that list are no longer deleted, and the
difference is load-bearing. The `<agent>-credential-proxy` Deployment and
Service are not legacy any more: they are exactly what the operator renders on
every reconcile, so deleting them each pass would tear down the Pod the same
reconcile applied.

The `<agent>-sandbox-metadata-deny` NetworkPolicy is left alone for a different
reason. It is a guardrail rather than a workload, and this controller does not
delete a guardrail it did not create, so a cluster operator who applies that
policy by hand can rely on it surviving a reconcile. A stale
NetworkPolicy fails closed; a stale Deployment does not. Leaving it on the list
was also a live bug: nothing owns a hand-applied copy, so the ownership check
above refused it and failed every reconcile before `updateStatusReady`, which
left the CR's status silently not tracking the agent.

The credential-proxy image contains Envoy, the real credential-aware CLIs,
and the credential runtime. The sandbox image contains only the wrappers for
those CLI names.

## Tradeoffs

Benefits:

- no managed credential env or files in the sandbox;
- a network and identity boundary between the sandbox and the credential runtime,
  not a container boundary;
- a single surface for CLI and chat policy; and
- credentials remain usable without adding real cloud CLIs to the sandbox.

Costs:

- three Pod lifecycles and cross-Pod availability to coordinate: a broker that is
  down is a broker the sandbox cannot reach, and the command fails rather than
  degrading;
- a custom command-forwarding protocol must be maintained;
- interactive, streaming, and file-based CLI behavior is limited;
- nothing crosses as a path, because no filesystem is common to caller and broker:
  a document travels on stdin, a kubeconfig as a GKE context name the broker
  regenerates, and a commit as file content plus a message; and
- each new service needs an explicit proxy integration and policy.

The gateway Pod's own cloud identity is the boundary still to be drawn; see
[Limitation](#limitation).

## Logging

Nothing in the `envoy-credential-proxy` container may log credential material. It is the one
place holding cluster credentials, GCP tokens, and chat secrets, and everything it writes to
stdout leaves the cluster through Cloud Logging. The same rule covers the event watcher in the
gateway Pod's `agent-api-auth` sidecar: it logs identifiers — cluster, namespace, pod, event
reason, profile directory — and never a token, a kubeconfig body, or a request header.

The broker's log is one JSON object per line (`JsonLineFormatter` in `credential_proxy.py`):
the envelope keys and, on the records of the exec route, the Cloud API relay, the feedback route,
the version-control route, the MCP relay, the audit-report store and the schedule tool's route,
and on the refusal line of a task credential's route list,
the `tool_execution_audit` fields the site's
[observability page](site/src/content/docs/concepts/observability.md#cloud-logging) lists, passed
as an `audit` mapping in `extra` and merged in at the top level. A new audit site passes the same
mapping; it never adds argv, a path, stdin or output to it, which is what keeps a `--token` on the
command line out of the record by construction rather than by scrubbing. The exec route, the
Cloud API relay, the version-control route, the MCP relay, the audit-report store and the
schedule tool's route add
the task keys to it (`task_audit_keys`), and so does that refusal line (`_route_policy_audit`):
each value is a claim of the caller's verified task
credential, never a value of the request. A caller with no task gets none: one with no
credential, and one whose credential is claims-only, which the broker admits as no task. A
request that the broker refuses before the route for another cause writes its refusal line and
no record. The
`message` beside the mapping is the ordinary log text, and keeps to the identifier-over-value
rule above; the `message` of the route list's refusal line also holds the method and the start
of the request target as the caller sent them. The version-control route also has one record with a mapping of its own, the
`profile_vcs_write` line for a profile task's write that succeeds (`profile_write_record`): the
verb, the task, the credential's id, the repository, and the branch or the proposal's number and
url, each cleaned for a log line. The line of a forge helper that failed (`_run_forge_helper`) has
one field of its own, `failure_class`: the step of the mint that failed, as one value of a closed
list that the broker takes from the helper's exit code and never from its text.

The exposure to watch when changing this code is **wrapped errors**, not deliberate logging. A
failure from parsing a profile's `kubeconfig.yaml`, minting a token, or an API server rejecting a
request can carry its input into the error string, and those inputs are credentials. When adding a
log line, prefer the identifier over the value: the profile name rather than the file's contents,
the cluster rather than the token, the status code rather than the response body.

Two places deliberately log a body. `bootstrap` in `credential_proxy.py` logs the stdout and
stderr of the start-up shell bootstrap when that command fails, truncated but not redacted, so
that the exception it raises can stay output-free. `_run_forge_helper` records the GitHub
refresh helper's stderr, because a broker that refuses a mint is otherwise recorded nowhere — the
caller gets a reason code with no detail, and the reason code is all a chat room ever sees. It
passes the text through `redact_credentials` before bounding it, which blanks GitHub token and
JWT shapes. Extend that function rather than the exception if another credentialed subprocess
needs the same treatment.

A proposal for a reason from a closed list beside that reason code, and for a `PlatformAgent`
condition for two setup causes of a failed token request, is
[`designs/token-request-failure-reason.md`](designs/token-request-failure-reason.md).

## Verification

CI and deployment tests should assert that:

1. the sandbox has no `spec.deployment.env` (bar `KUBEAGENTS_AUDIT_AUTO_PROMOTE`,
   normalised to `true` or `false`, `KUBEAGENTS_KUBECTL_COST_TIER`, a lowercase word, and the
   three earned-autonomy switches, normalised to a known value), secret volume, credential-state
   volume, and no Secret-backed env other than the two pod-scoped Session KV
   values named above — the assertion enumerates them, so a third one cannot
   be added without amending this list. The `platform-agent` container and the
   sandbox's `shell` container each mount exactly one ServiceAccount token, the
   broker-audience projection, and still none of the rest; no container in
   either Pod mounts a Kubernetes-API-audience token except `agent-api-auth`;
2. only the credential runtime mounts proxy identity/state, and only the event
   watcher mounts its Kubernetes-API token projection;
3. only the credential runtime receives Slack tokens and deployment env;
4. wrapper URLs resolve to
   `http://<agent>-credential-proxy.<namespace>.svc.cluster.local:8765`;
5. Envoy can reach the Unix-socket backend and `/healthz` reflects both;
6. unsupported executables, raw shell requests, and blocked disclosure commands
   fail closed;
7. a command given an agent-authored kubeconfig runs against a regenerated one,
   with no `exec`, `server`, `proxy-url`, or `tokenFile` value from the supplied
   document reaching it, whether it arrives through `KUBECONFIG` or
   `--kubeconfig`;
8. the `<agent>-credential-proxy` Deployment and Service are present after every
   reconciliation and are never on the legacy-cleanup list. The `<agent>-sandbox`
   Deployment and ServiceAccount are absent, and
   `<agent>-sandbox-metadata-deny` survives a reconcile that did not create
   it, whether or not it carries an owner reference;
9. `spec.harness.experimental.shellSandbox.enabled: false` is refused with
   `Degraded`/`ShellSandboxCannotBeDisabled` and changes nothing about the running
   workload;
10. the external PlatformAgent API key is accepted by `agent-api-auth` and replaced
    before forwarding to the loopback-only sandbox API; and
11. broker Pod readiness fails when either Envoy or the credential runtime fails.

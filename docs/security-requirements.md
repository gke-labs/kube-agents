# Kube-Agent Security Configuration

This document defines the provider-neutral security configuration model for kube-agent. It records the security decisions that apply across supported deployments and distinguishes current behavior from planned capabilities.

## Why It Is Needed

Kube-agent supports deployments with different security and collaboration requirements. An industrial production system may require strict access boundaries, complete attribution, and approval-controlled changes, while a personal deployment may use a simpler policy, allow agents to autonomously perform mutative actions. Requests may come from one developer or from multiple users, systems, events, and scheduled jobs.

## How It Is Configured

The security model defines permission, interaction, and authorization as independent dimensions:

- **Permission**
  - **Read-only:** The agent may inspect approved target resources and operational data but may not create, update, patch, or delete those resources.
  - **Mutation-enabled:** The agent may perform only the explicitly configured mutation actions and target resource scopes. Designated actions may also require approval.
- **Interaction**
  - **Chatroom:** The agent accepts instructions and facts from multiple users and systems, including other agents, events, repositories, and scheduled jobs. Each initiating source must remain attributable.
  - **Private chat:** The agent accepts chat requests from one authenticated developer. Private chat controls who may initiate a request; it does not create a separate runtime or filesystem for each chat session.
- **Authorization**
  - **AgentSA-only:** The agent executes under its assigned service account (`AgentSA`), and access is limited by that identity's permissions.
  - **User-constrained:** The agent still executes under its AgentSA, but a user-initiated action must also be permitted for the authenticated user's service identity (`UserSA`). User authorization can further restrict, but cannot expand, the AgentSA's access.

## Implementation Details

### 1. Platform and Configuration Boundary

- An administrator declares an agent deployment through a `PlatformAgent` custom resource.
- The operator reconciles the workload and its supporting Kubernetes resources to the declared state.
- A deployment composes its permission, interaction, authorization, integration, identity, and resource-scope settings. Selecting one configuration dimension must not implicitly select another.
- Kubernetes permissions are enforced through RBAC. Infrastructure-provider permissions are enforced through the configured workload identity, managed identity, role, or service account.
- Integrations and default target provider accounts, projects or subscriptions, clusters, and namespaces are explicitly configured. Identity policy remains the enforcement boundary for accessible resources.

### 2. Identity and Authorization

- Every agent has an AgentSA. Kubernetes and infrastructure-provider operations execute as that identity. Integrations such as GitHub may use a dedicated, brokered service identity.
- In AgentSA-only authorization, a non-mutating preflight check evaluates the requested action as the AgentSA before execution.
- In user-constrained authorization, a user-initiated action requires two non-mutating preflight checks: one as the AgentSA and one as the UserSA. Both checks must authorize the same requested action.
- Scheduled, event-driven, and other autonomous actions have no UserSA context and are authorized only as the AgentSA, subject to any configured autonomous-action restrictions.
- Preflight checks evaluate current policy and do not copy, merge, or persist AgentSA or UserSA permissions. The actual operation continues to execute as the AgentSA.

AgentSA execution is current behavior. AgentSA and UserSA preflight authorization are planned capabilities.

Preflight authorization requires an integration-specific implementation. Kubernetes authorization reviews and provider permission-test APIs can support this model, but arbitrary CLI commands do not share a reliable dry-run interface.

### 3. Permission Enforcement

- Read-only and mutation-enabled permissions are configured independently of interaction and authorization.
- Mutation permissions are limited by action and resource scope.
- Any configured approval requirement is enforced in addition to authorization.
- Audit records distinguish reads from mutations.

The install supports a read-only and a custom Google Cloud permission set; the GKE-administrator set was removed because an IAM grant of `roles/container.admin` authorizes the agent independently of its Kubernetes RBAC. Kubernetes target-resource inspection is read-only; the agent also has narrowly scoped write permissions for its own leader election. Provider-neutral permission profiles, mutation classification in audit records, and per-action approval policy remain deployment-specific.

### 4. Interaction and Shared State

- Chatroom and private-chat configurations control accepted instruction sources; they do not change the agent's permission or authorization model.
- A `PlatformAgent` is an agent-level isolation boundary. Sessions handled by the same agent share its sandbox, PVC-backed agent home, skills, scripts, configuration, workspace files, and file-based memory.
- Hermes built-in memory and user-profile features are disabled by default and may be enabled through `PlatformAgent` configuration. Enabling them does not create per-session filesystem isolation.
- Operator-managed storage is created per `PlatformAgent`. Administrator-supplied volumes may be shared intentionally and remain outside this isolation guarantee.
- Where multi-user access is supported, telemetry combines the PlatformAgent identity with the user identity stored for the session.

Google Chat and Slack currently support user allowlists. A one-user private-chat constraint can be expressed through those allowlists, but the operator does not expose a provider-neutral interaction-mode field.

### 5. Action Sources and Attribution

Required attribution depends on the source of an operation:

- **Autonomous action:** Records the trigger type, event or job identifier, trace ID, and session ID when one exists.
- **Direct user instruction:** Records the authenticated requester, chat or session ID, trace ID, and resulting tool call.
- **Skill-, script-, or repository-mediated action:** Records the initiating user or autonomous trigger, session and trace IDs, and the available automation identifier.

Google Chat session and requester attribution is implemented. Complete autonomous-trigger attribution, immutable skill, script, and workflow versions, and a version-controlled automation changelog are planned capabilities.

See [Google Chat Session Metadata Data Flow](designs/gchat-session-metadata-data-flow.md) for the implemented Google Chat session-to-requester correlation path.

### 6. Credential Isolation

- The operator-generated agent sandbox must not receive API keys, access tokens, refresh tokens, private keys, or Kubernetes ServiceAccount tokens through its environment or filesystem. Administrator-supplied containers, volumes, and mounts are outside this guarantee, with one operator-enforced carve-out inside it: an administrator-supplied volume whose source would deliver the A2A bus credential to a second container, or a volume or mount named `a2a-bus-token`, is refused at admission, and on an install running the A2A surface stripped from the render as well (the same Secrets read through `env` are not, which is the supported route for a CR-declared bridge sidecar). The operator-managed exceptions are the audience-bound projected ServiceAccount token the `platform-agent` container presents to the credential broker and a second one bound to the `a2a-bus` audience; see the discussion below. The operator also renders the Hermes bridge (`hermes-bridge`) into the agent Pod itself, unless the CR declares its own, and that container is operator-generated, so it is a further operator-managed exception: it receives the static `bridge` principal's NATS password (`NATS_PASSWORD`, a `secretKeyRef` to the `bridge-password` key of the A2A credentials Secret) and, optionally, the activity-hook signing key (`A2A_ACTIVITY_SECRET`, key `bridge-activity-key`), and it copies from the `platform-agent` container the `SESSION_KV_API_KEY` and `SESSION_KV_SALT` Secret references, the credential-broker projected token mount, and the shell sandbox SSH client key mount, along with `API_SERVER_KEY`, which is a loopback sentinel rather than a secret. It never receives the `a2a-bus` token. See [`a2a/docs/hermes-bridge.md`](../a2a/docs/hermes-bridge.md), "Where it runs".
- Credentialed commands execute in the credential broker Pod, not in the agent sandbox.
- The credential broker receives the AgentSA token and integration secrets required by configured services.
- Provider access uses workload identity or short-lived credentials rather than static keys in the sandbox.
- GitHub access uses short-lived, repository-scoped installation tokens.
- Chat and source-control credentials remain behind explicitly configured relay or command interfaces.
- The current command proxy supports `gcloud` and `kubectl`. Additional CLIs require explicit proxy support. The Google relays are the other non-CLI interfaces, each confined by a code table and bound to named caller roles: the read-only Google Cloud REST relay, `GET /v1/gcp/<host>/<path>` (Monitoring, Managed Prometheus, Cloud Trace, Cloud Billing Catalog public `services` and `skus` lists, Cluster Director ML Diagnostics `machineLearningRuns`, `monitoredEvents`, `profilerTargets`, and `profilerSessions` list and get reads, and GKE cluster reads) and one `POST` read whose body it checks (Logging `entries:list`), plus the billing export's named BigQuery queries, which the broker builds and runs itself where the install sets `billingExport` ([`designs/billing-export-queries.md`](designs/billing-export-queries.md)), admitted per host, method and path by `agents/platform/scripts/api_policy.py` and open to the shell role and, for the Monitoring, Managed Prometheus, Cloud Trace and Logging reads on the project of its task, to profile workers ([`designs/gcp-api-relay.md`](designs/gcp-api-relay.md)); the watchers' routes, the GKE read, the drift subscription, and the narrow read-only Cloud Monitoring `timeSeries` rule for ComputeClass stockout metrics under `/v1/watcher/gcp/` and, under `/v1/k8s/`, Kubernetes events, named reads, the event watcher's count lists (five cluster-scoped workload kinds, `limit=1`, a metadata-only `Accept`) and one named Pod's metadata (a JSON metadata-only `Accept` on every range, relayed only as its owner projection, [field by field](site/src/content/docs/reference/credential-isolation.md#request-paths)), open to the watcher role (`agents/platform/scripts/watcher_policy.py`); and the Pub/Sub platform adapter's four subscription calls under `/v1/pubsub/gcp/`, open to the chat role and confined to the subscriptions the operator renders from the AgentPlugin configs (same file). `ROUTE_ROLES` in `agents/platform/scripts/credential_proxy.py` is the full table of routes and roles, the chat relays, the remote MCP relay and the sandbox's command and version-control routes among them. The remote MCP relay admits the chat role and, for a task in hand, profile workers, whom it holds to the Developer Knowledge server's two document reads (`mcp_policy.PROFILE_SERVER_TOOLS`): the `gke` server's tools name any cluster in their arguments, and the relay has no per-task target check. The audit-report store's routes, `/v1/audit-reports`, admit the shell role, profile workers and the A2A gateway's relay alone: the shell reads every stream and writes only the install's publish key (`no_forge%2Flocal` when it has none) or a registered repository's key; a profile worker reads with a profile on the reports allowlist, or, with the allowlist set, reads only the stream its builtin schedule's trigger binds, and writes only that stream, to the publish key; and the A2A gateway's `a2a-reports` role, conferred by its own audience to the gateway's ServiceAccount alone and admitted to no other route, reads `GET .../publish/latest` and `GET .../publish/runs/{ts}` of any audit, the broker substituting the publish key for the reserved word `publish` (for this role alone; any real key from it is refused), and never lists, reads a run index, writes or deletes (`report_read_permitted`, `report_a2a_reports_read_permitted` and `report_write_permitted` in `credential_proxy.py`).
- A configuration file the sandbox supplies to a credentialed command selects a target; it does not supply content. The proxy must not run a credentialed command against a document the sandbox authored, because such a document can direct execution, redirect the minted token, or name a file to disclose — none of which the argument-vector deny policy can see. Kubeconfigs are regenerated in the broker for this reason.

The sandbox and the credential runtime must not share a process namespace, and must not run as the
same user, while the credential runtime holds credentials: either one exposes its environment
variables through `/proc`. They now share neither, because they no longer share a Pod. The
credential broker is a Deployment of its own behind a ClusterIP Service on TCP 8765, the shell
sandbox is a StatefulSet of its own, and the agent gateway is a third. `shareProcessNamespace` is
unset in every configuration.

The broker authenticates every caller. A caller presents an audience-bound projected ServiceAccount
token (one hour; the audience is per pod: `kubeagents-credential-proxy` for the sandbox,
`kubeagents-credential-proxy-chat` for the gateway, `kubeagents-credential-proxy-watcher` for the
watchers in the gateway Pod's `agent-api-auth` container, `kubeagents-credential-proxy-a2a-chat` for
the A2A gateway when it consumes Google Chat or Microsoft Teams, `kubeagents-credential-proxy-a2a-reports` for the A2A gateway on every install, `kubeagents-credential-proxy-mcp` for the A2A MCP server's pod unless `A2A_MCP_DOOR=false` (while the `PlatformAgent` controls its ServiceAccount), `kubeagents-credential-proxy-teams-inbound` for the Teams inbound receiver when it is enabled, and, under the session pods' cluster view (on by default on the session route; the operator's `A2A_SESSION_CLUSTER_VIEW` overrides it), `kubeagents-credential-proxy-session` for the session pods,
bound to their ServiceAccount as [spec-mode-switch.md](designs/spec-mode-switch.md#switches-inside-next) describes,
and, with an `AgentProfile` bound, `kubeagents-credential-proxy-profile`
for each profile tier's ServiceAccount, as [spec-subagent-profiles.md](designs/spec-subagent-profiles.md) describes)
as a bearer header, and the broker verifies
it with a `TokenReview` before serving any path on that listener but `/healthz`;
`CREDENTIAL_PROXY_ALLOWED_CALLERS` names the ServiceAccounts allowed to call, except the profile audience's, whose callers are the profile identity map's keys. Up to two other
TCP listeners in the pod are the runtime's own, both unauthenticated like `/healthz`, and Envoy
opens a third: its health listener on 8768 serves the Pod's readiness probe, routes `/healthz`
alone to the runtime through a cluster with its own small circuit breaker, and is opened to no
peer by the Service or the NetworkPolicy. The runtime's
health-only one, closed unless `CREDENTIAL_PROXY_HEALTH_PORT` names a port, answers `GET /healthz`
and nothing else with `healthz_response()` (`200 {"status":"ok"}` when active or holding Service endpoints during handoff before `SIGTERM`, `503 {"status":"standby"}` in warm standby, `503 {"status":"draining"}` on exec drain or shutdown), holds no route, credential or policy,
shares the metrics listener's connection cap and deadline, and is opened to no peer by the broker's
Service or NetworkPolicy.
The listener on 8766 serves unauthenticated Prometheus `/metrics` (whose label values are static enums and closed vocabularies). Under `sizingProfile: auto` in-cluster, it also serves operator-only active-standby handoff endpoints (`/control/status`, `/control/activate`, `/control/drain`) gated by a bearer token from `<name>-credential-proxy-control` (`404` without standby, including when `spec.security.tierIdentity` mounts that Secret). It holds no workload CLI/API route or upstream credential, answers at most sixteen connections at a time with a ten-second deadline on each, and is the one port the broker's NetworkPolicy opens to `gke-gmp-system` (Managed Prometheus collector) and to the operator's own pods (for `status.usage`, `status.sizing`, and `/control/*` handoffs). No other peer reaches it by selector; the site's security reference states the one residual above one replica, a shape the operator does not render today ([design](credential-isolation-design.md#architecture)). Three properties do not follow from that. The
allowlist names the gateway's ServiceAccount, the sandbox's, the A2A gateway's, and (unless
`A2A_MCP_DOOR=false` or unowned) the MCP server's (plus, under their conditions, the session
pods', profile tiers', and scope publisher's) and does not vary on which one
presented the token (the audience and the route table it feeds do), so the allowlist is a
multi-tenancy control rather than an agent-containment one.
The token crosses the cluster network in cleartext. And the sandbox holds that token, so it holds a
credential where the design would prefer it held none — short-lived, audience-bound and revocable,
but not non-exportable.

The gateway no longer shares the broker's cloud identity. The broker runs under
`spec.security.serviceAccountName`, defaulting to the PlatformAgent's own name, which is the
ServiceAccount the Workload Identity binding annotates. The gateway Pod runs under
`<agent>-gateway-agent`, which the operator mints with no annotation, and `<agent>-shell`, the Pod
that runs model-authored code, runs under a ServiceAccount bound to no Google service account
either.

`spec.security.egressPolicy: Allowlist` renders a default-deny egress NetworkPolicy over the gateway
Pod with the link-local metadata server's credential API left off the allowlist (port 53 to that
address stays, because under Cloud DNS for GKE it is the Pod's resolver). It no longer has a
prerequisite — the broker has left that Pod — and its one refusal, `EgressAllowlistRefused`, is
about the allowlist's own contents.

**It blocks nothing at all today.** Adding a NetworkPolicy is monotone: policies selecting one Pod
are unioned, the API has no deny rule, and the agent Pod is already selected for egress by
`<agent>-gateway-netpol`, which the operator renders whenever `spec.networkPolicy.enabled` is left at
its default (set it to `false` and the gateway policy is withheld instead; the allowlist is then the
Pod's only policy and really does default-deny on an enforcing CNI). So enabling
`egressPolicy: Allowlist` leaves the Pod's permitted egress a strict superset of what it was — wider
by the credential broker on TCP 8765, and wider also by the managed collector namespace on 4317/4318
when the agent is not exporting telemetry, since the gateway policy drops its own OTel rule in that
case. It cannot take a destination away. The gateway policy no longer opens the metadata path (it
names `169.254.169.254/32` on port 53 only, as the resolver), but it permits TCP 443 to `0.0.0.0/0`
minus the private and link-local ranges unless FQDNNetworkPolicy is enabled, so the exfiltration half
stays open.

The field is therefore a rendered, auditable statement of the destinations the agent is supposed to need, plus the refusal rules and the reconcile behaviour that a real control will need — not a control. Narrowing `<agent>-gateway-netpol`'s internet rule is what turns it into one. Two conditions the operator will not be able to enforce even then: the policy does nothing on a cluster whose CNI does not enforce NetworkPolicy, and any other policy an administrator adds re-opens whatever it permits. The capability cost — the agent's DuckDuckGo web search, the `browser` toolset where an image is built with a browser, and direct `github.com` access from the sandbox (the `gke` and `developer_knowledge` MCP servers go through the broker and are unaffected) — falls due at that point and not before; none of it is lost today, because the gateway policy still permits every one of those destinations.

The gateway Pod's ServiceAccount carries no `iam.gke.io/gcp-service-account` annotation (the broker's does), which is the complementary control: it takes the identity away rather than the route, and it does not depend on the CNI.

Credential values deliberately returned by an approved command or integration response are outside the filesystem and environment isolation scope.

See [Credential Isolation Design](credential-isolation-design.md) for the credential-proxy architecture, sandbox boundary, command paths, and known limitations.

### 7. Audit and Git Attribution

- Tool calls and approval decisions emit structured application audit records.
- Direct chat actions include the authenticated user and session context when the integration provides them.
- Autonomous actions identify their event, system, or scheduled trigger when that context is available.
- Kubernetes and infrastructure-provider audit logs remain authoritative for API activity.
- OpenTelemetry trace and session identifiers correlate application telemetry with platform audit records when both systems propagate those identifiers.
- Pull requests created through the GitHub integration identify the configured GitHub App as the authoring automation. Initiating-user, session, trace, and automation-version metadata are planned provenance capabilities.

Complete correlation from every proxied CLI operation to its corresponding provider audit record is a planned capability.

### 8. Acceptance Criteria

The selected configuration is accepted when:

1. the configured permission scope is enforced independently of the interaction and authorization choices;
2. Kubernetes and infrastructure-provider operations execute as the AgentSA;
3. the required AgentSA preflight, and optional UserSA preflight, authorize an operation before it executes;
4. operator-managed persisted state is scoped to its `PlatformAgent`;
5. the operator-generated agent sandbox receives no credentials or Kubernetes ServiceAccount tokens through environment variables or mounted filesystems. This holds fully for the `<agent>-shell` Pod, which runs model-authored code. The gateway's `platform-agent` container carries the exceptions: it mounts an audience-bound projected ServiceAccount token so it can authenticate to the broker across the network — a deliberate trade described in section 6 — and it also receives a second audience-bound projected ServiceAccount token for the A2A bus, which appears and disappears with the A2A stack. That second token replaced a shared static password: what the container now holds names only itself, and the bus's auth callout resolves it to one principal's grants;
6. direct, autonomous, and automation-mediated actions remain distinguishable in telemetry; and
7. the configured chat access policy accepts only authorized initiators.

Acceptance criterion 3 and the complete source-attribution portions of criterion 6 depend on planned capabilities. Implementation status for the remaining criteria is stated in the corresponding sections above.

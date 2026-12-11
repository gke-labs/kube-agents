# Mode switch: `spec.mode`

- **Author:** [@bnaylor]
- **Date:** 2026-08-24
- **Status:** merged design of record; the switch itself (enum, helper pair, skew path, managed-`.env` pin) is implemented in the operator, and the NATS/gateway render, the agent-side bus surface and session-pod spawning it gates are implemented; `next` is the default for a first `install.sh` install, and `today` is supported as a rollback for one release
- **Status (2026-11-18):** retired, 2026-11-14 to 2026-11-18, part by part (operator #5752 as 8b67a1e36 on 11-14, installer #5815 on 11-16, agent image #5753 on 11-17, eval lane #5755 on 11-18). Stage 4 is done: `today` is retired and every install runs the A2A stack. The installer and the chart pass no mode (#5815), the operator defaults `spec.mode` to `next`, migrates a stored `today` and renders the stack on every install (#5752), and the agent image no longer reads `KUBEAGENTS_MODE` (#5753). `spec.mode` stays on the CRD as a deprecated, ignored field (enum still `today;next`, so a stored object carrying `today` stays valid; `+kubebuilder:default=next`, so an absent field reads `next`). The migration has three legs: the CRD default for an absent field, the mutating webhook's rewrite of nil or `today` to `next` on create and update, and the operator's one-time patch of a stored `today` to `next` on its first pass (log line and an Event with reason `ModeMigrated`), so an object nobody writes again still agrees with what runs. The helper pair, the skew path, `ModeNotRecognized`, the agent-side reader (`runtime_mode.py`) and the installer's `--mode` / `PLATFORM_AGENT_MODE` / `platformAgent.mode` / `platform_agent_mode` surfaces are gone; the operator still pins `KUBEAGENTS_MODE=next` into the managed `.env` until no supported agent image predates the removal. The gateway holds Google Chat and Slack, either or both (nothing renders the Hermes Slack platform or a broker Slack relay, `a2aSlackArmed`); the user-facing account is [the ChatOps page](../site/src/content/docs/concepts/chatops.md). The body below is the history of the switch and stays as written.

## Purpose

Stage 1 lands the new stack dark: the NATS component, the A2A gateway skeleton, and the
client library all ship in the repo disabled. This spec defines the one switch that turns
them on. There is no feature-flag framework in this codebase, and this doc is not the
excuse to build one - the mechanism is one optional CRD field and one helper.

## The field

One optional enum on `PlatformAgentSpec`, next to `Harness` and `Integration`:

```go
// Mode selects which component stack the operator renders.  "today" is the
// current architecture.  "next" additionally renders the NATS and A2A
// gateway components, which are otherwise dark.  Absent means "today".
// +kubebuilder:validation:Enum=today;next
// +optional
Mode *string `json:"mode,omitempty"`
```

`mode: next` is what a first install through `install.sh` runs; `today` is supported as a
rollback for one release before stage 4 removes it. Same shape as the other opt-in toggles
on this CRD: optional pointer field, nil-safe helper. The field carries no CRD default and
absent stays `today`: the API server applies a structural-schema default whenever it reads a
stored object, not only on create, so a default of `next` would move every existing install
that never wrote the field. The new-install default lives in the install surfaces instead
("Choosing it at install", below). Naming note: the CRD already has a `mode` field on the
Google Chat integration spec (display verbosity, `spec.integration.googleChat.mode`).
Different path, no schema collision - named here so nobody conflates them.

## The helper

All reads go through one module. Nothing touches `Spec.Mode` outside it - not the rest
of the operator, and especially not agent-side code (below). The module exposes a pair:

```go
// resolveMode validates the spec's mode.  Absent is (ModeToday, nil).  A value
// this binary does not recognize returns an error - the reconciler's cue to go
// Degraded rather than silently render something else.
func resolveMode(agent *agentv1alpha1.PlatformAgent) (Mode, error)

// renderMode reports the mode for one component.  Nil-safe and fail-closed:
// absent or unrecognized is ModeToday.  For call sites past the reconciler's
// validation gate, which only need the answer.
func renderMode(agent *agentv1alpha1.PlatformAgent, component string) Mode
```

The reconciler calls `resolveMode` once at the top and handles the error (below);
everything downstream uses `renderMode`, with one deliberate carve-out defined with
the skew behavior below: the agent's A2A surface takes its skew answer from the
reconciler's error handling, not from `renderMode` - fail-closed rendering at those
call sites would tear down a live bus. Without the pair, fail-closed and
Degraded-on-skew are mutually exclusive - a single helper that maps unrecognized to
`ModeToday` leaves the reconciler no way to notice the skew without reading `Spec.Mode`
itself. Fail-closed here means the dark stack stays dark. The `component` argument is
ignored today - `renderMode` returns the global mode regardless. It exists so that
per-feature graduation (sketched below) changes the helper and not the call sites.

**An unrecognized value is refused, not swallowed.** Enum validation rejects bad values
at admission, so the only way `resolveMode` sees one is version skew - a newer CRD adds a
third mode, an older operator binary reads it. Silently rendering `today` at that point means
the cluster runs something other than what the spec asks, with nothing in
`kubectl describe` to say so. Instead the reconciler goes Degraded through the existing
`updateStatusDegraded` path with a named reason, `ModeNotRecognized`, keeps rendering
today's stack, and requeues. It reaches Degraded by a different route from
`RuntimeClassNotFound`, and the difference is the point: that check returns early, so
nothing downstream of it renders, while the mode check is evaluated at the top and its
error CARRIED - every render step still runs, including the workload, and Degraded is
reported at the end instead of Ready. A skew that returned early would neither pin the
managed `.env` nor move the config hash, leaving the running fleet on `next` behavior
with only a status message to say otherwise. And the
two layers the mode touches are split deliberately on skew. The mode DELIVERED to the
agent fails closed: the managed `.env` pins `today`, the config hash moves, and the
fleet rolls to today's behavior - the skill is withdrawn, which is what fail-closed
means. The RENDERED surface is preserved, and not by accident of the helper contract:
`renderMode`'s fail-closed answer would stop emitting the bus env and the egress
rule, and this operator deletes policies it stops rendering - so the reconciler, the
one place that sees the skew through `resolveMode`'s error, arms the preservation
carve-out named in the helper section, and the A2A objects and the agent's bus
surface (container-env credentials, the 4222 egress rule) render through the skew
rather than drop. The preservation matters most on the `next` side: "fail closed to
today" must not mean "clean up next," or a one-version operator rollback against a
live `next` install kills the bus while dutifully reporting Degraded. The behavior
rollout does replace the agent pods; what preservation guarantees is that the
replacements keep the credential and the route, so the bridge reconnects instead of
hanging at the dial. Found live during stage 1 bring-up (8/26).

A deliberate flip back to `today` is the other half, and it does clean up: the A2A stack
is torn down, with two objects kept so a later flip forward reuses them. The bus creds
Secret `<agent>-a2a-nats-creds` stays, because re-enabling `next` must not re-roll the
credentials. The JetStream PVCs `data-<agent>-a2a-nats-<n>`, one per bus server, stay, because flipping a mode
is not license to destroy the file store. `hack/rollback-roundtrip.sh` (retired with the
flip) checked both against a live install: it flipped `next` to `today` and back, asserted
the two kept their UIDs and the agent answered on each side. The eval run on `main` ran it after its
matrix, and the today lane ran it before its own with `ROLLBACK_END_MODE=today`, which flipped
back to `today` once more and graded `today`'s matrix on the rolled-back install; #5755 deleted the
script with the lane.

## What the operator renders

- `today`: exactly what it renders now. A normal install cannot tell this feature exists
  from what the operator RENDERS. Admission is the exception, and deliberately: the
  reservations that keep a user-authored volume from carrying the bus credential are not
  mode-gated, so a CR that names `a2a-bus-token` or sources the bus's audience or Secrets
  is refused under `today` too. The two source refusals name the bus in the message, and so does the
  reserved-name refusal on a container's `volumeMounts` -- it says the volume is rendered
  for a single container. The one on the volume itself only echoes the name back, which is
  thinner than it should be for an admin who has never heard of `a2a-bus-token`. Gating them would let an
  install store such a volume under `today` and then flip to `next`, where the render
  strips it silently and the author never hears anything. A reservation that only starts
  reserving once the thing exists is not a reservation.
- `next`: everything above, plus the NATS component and the gateway skeleton. Next is
  additive - today's path keeps running until stage 4 starts retiring pieces - with one
  exception: Google Chat, which `next` moves from the Hermes platform to the A2A gateway
  (`spec-chatops-gateway.md`, "Coexistence is by mode").

One thing `next` does not ship: long-term audit. The stream is a 72h ring buffer and
the audit exporter is stage 2 scope, so `next` has no archive - the NATS spec's audit
section describes the design, not what this toggle turns on. A `next` install keeps bus
traffic for 72 hours and no longer; that is a known limit of the new-install default until
the exporter lands.

The operator also writes the mode into the managed settings it already renders, as a
single key: `KUBEAGENTS_MODE`. (Amended 8/26: the draft said
`reconcileSettingsConfigMap`, but the surface with env semantics and agent-write
protection is the managed `.env` - `renderManagedEnv`, applied last, refused by
`save_env_value` - so the key rides that and the config-hash rollout annotation. The
agent cannot fake its own mode, which the draft's route would not have given.) That is
the only way the mode reaches the agent runtime.

A mode change is a rollout, not a hot reload. Kubernetes does not restart running pods
when a ConfigMap changes, so the operator stamps the rendered config's hash onto the
agent pod template (the `kubeagents.x-k8s.io/config-hash` annotation, which already
covers the ConfigMap carrying the managed `.env`) - flipping the mode rolls the Deployment,
and no agent keeps running in a mode the spec no longer asks for. Without the stamp,
`mode: next` would produce a silent split-brain: NATS up, the running fleet still on
today's path until something happens to kill its pods.

## Agent-side rule

Agent-side code asked one helper in the shared settings module, `runtime_mode.is_next()`,
which read the managed key. No component read its own env var, and a grep for
`KUBEAGENTS_MODE` hit exactly two places: the operator builder that writes it and the helper
that read it. The reader went with the switch: today a grep hits the operator writer alone,
which `tests/test_mode_grep.py` pins until the pin itself goes.

"What mode am I in" got one answer per agent, computed in one place, so the delivery
mechanism could have changed without touching call sites.

## Choosing it at install

Every install surface can set the mode. `install.sh` is the one whose first install
defaults to `next`; the chart and the composition default to rendering no field, so an
install made through them that never asks renders the CR it did before they knew the field.
Neither can tell a first install from an upgrade without reading the cluster, and the chart
rendered without one (`helm template`, Argo CD) would move an existing install:

- The chart's `platformAgent.mode`, `null` by default, which leaves `mode` out of the CR
  (`""` does the same). `today` and `next` render as themselves; the values schema refuses
  anything else.
- The Terraform composition's `platform_agent_mode`, `"today"` by default, which passes
  the chart nothing; `"next"` passes `platformAgent.mode: next`.
- `install.sh --mode=today|next`, recorded in `install.env` as `PLATFORM_AGENT_MODE`. When
  neither the flag nor the file names a mode (`install.env.example` leaves the line commented
  out), the target cluster decides: a live `PlatformAgent` keeps its mode (absent is `today`),
  a deleted one whose release is still installed keeps the release's, and only a cluster with
  neither is a first install, which records `next` (`DEFAULT_FIRST_INSTALL_PLATFORM_AGENT_MODE`),
  or `today` when it mirrors its third-party images, since nothing points `next`'s NATS images at the mirror. A
  cluster that cannot be described or read is never taken for a first install. `upgrade.sh`
  and the other front doors read a file with no key as `today` (`DEFAULT_PLATFORM_AGENT_MODE`), so
  `install.sh` records the mode it settled on there; under `-y` it refuses a switch that
  neither `--mode` nor the file asked for, and a full `upgrade.sh` over a file with no key is
  refused when the install may run `next`.

A mode switch on a running install is made by editing `PLATFORM_AGENT_MODE`, not by
passing `--mode`, which is refused when it disagrees with the file, and the run that
applies the edit says it is a mode switch first.
[`scripts/installer/README.md`](../../scripts/installer/README.md) is canonical for the
key's rules.

Flipping it with `kubectl patch` on the CR still works, and is how the dev installs that
predate the chart value run. Helm patches a custom resource from the difference between
its renders, so while the chart value stays `null` a patched mode survives chart
upgrades; a value set through the chart and later cleared removes the field again, which
is `today`. The eval deploy under `EVAL_MODE_NEXT=1` (`hack/ci-deploy.sh`) sets the mode
through the chart value, so the merge-blocking presubmit exercises that route.

## Switches inside `next`

The A2A gateway's inject door (`spec-chatops-gateway.md`, "The test backend") renders only
when the OPERATOR carries `A2A_INJECT_BACKEND=true`, on top of `spec.mode: next` (the same flag
renders the gateway's `A2A_INJECT_CONFIRM=true`, which lets the door take a confirm), and its A2A
door for agent callers (`spec-chatops-gateway.md`, "The A2A door") only under
`A2A_AGENT_DOOR=true`, the same way. That is not a
second mode mechanism and does not belong in the field this document defines. The door takes the
principal it acts as out of a request body, so a CRD field would put "render the eval door" in
the API a cluster's owner edits and the operator would be obliged to honour it. Whether an
install is an eval install is a property of who deployed the operator, which is where the A2A
image overrides are already decided. The operator's render tests check that the flag unset
renders no part of the door, and the conformance suite that every render site consults the flag
and that the flag is not a CRD field.

The session pods the gateway spawns get a temporary read-only view of the clusters: on by default when the install's route is `session` (since 2026-11-20, #6538 and #6987), and otherwise with `A2A_SESSION_CLUSTER_VIEW=true` on the operator, a switch of the same kind as the one above. The flag overrides the default either way: `"true"` turns the view on on any route, and `"false"` turns it off on the session route too. The operator binds the session ServiceAccount (`CREDENTIAL_PROXY_SESSION_CALLERS`) to the
session audience (`CREDENTIAL_PROXY_SESSION_AUDIENCE`) on both `<agent>-kube-proxy` and the
credential broker, where the broker's `session` role reaches `/v1/exec` for `gcloud` only and no
other caller may present that audience. It opens ingress and session egress to `<agent>-kube-proxy`
(`:8443`) and the credential broker (`:8765`), and tells the gateway, whose spawner mounts
`<agent>-kube-proxy-ca-bundle`, projects the audience-bound token, sets `KUBE_PROXY_*` and
`CREDENTIAL_PROXY_*`, and enables the worker's shell. The session ServiceAccount gains no RBAC in
either state; `kubectl` routes through `<agent>-kube-proxy` under its `read-only-dry-run` policy
(`get`, `list`, `watch`, and `?dryRun=All` validation) with `Secret` value redaction, as
[credential isolation](../site/src/content/docs/reference/credential-isolation.md#pod-anatomy)
describes. A session holds at most `CREDENTIAL_PROXY_SESSION_MAX_CONCURRENT_COMMANDS` broker commands at once (default 2; the operator's `spec.deployment.env` reaches it), so a conversation cannot take the whole command pool from the platform agent's shell. Who controls the view changed with the default. Before 2026-11-20 it was operator-level, for the reason above: the pod executes model output, and widening its fence was left to whoever deployed the operator. Now whoever can set `spec.harness.tuning.defaultRoute: session` on the PlatformAgent turns the view on with the route, and whoever runs the operator can still turn it off for every install with `A2A_SESSION_CLUSTER_VIEW=false`. bnaylor made that call on 2026-11-20 (#6538), so that the session route answers cluster questions as the platform route does.

Under the view a session reads clusters with the platform agent's broker scope, and the only gate between a person and that read is the gateway's ingress allowlist. That differs from the design of record ([architecture 02](../architecture/02-agent-personas.md) §2.4, [03](../architecture/03-security-model.md) §4a, and "Sessions by default" in `spec-chatops-gateway.md`), where a session reaches cluster data only through a gateway-minted child task and the gateway checks the target agent's `AllowedUsers` against the requester first. That is built now: a delegation to `platform` is checked against its `AllowedUsers`, but the view skips that check, so on an install whose CR narrows the platform agent's allowlist the two gates no longer admit the same people. With the view on, a person the gateway refuses a delegation to `platform` can still read its clusters through a session.

Skipping that check is accepted, for now, because what it opens is bounded:

- every `kubectl` call goes through `<agent>-kube-proxy`'s `read-only-dry-run` policy with `Secret` and Config Connector node metadata values redacted;
- `gcloud` goes through the broker's `session` role, reads only;
- the gateway's ingress allowlist still decides who reaches a session at all;
- where the CR sets no allowlist for the platform agent, which is the default, a chat requester the ingress admits is admitted to a `platform` delegation too, so the two gates already agree.

An install whose CR narrows the platform agent's allowlist below the gateway's ingress should set `A2A_SESSION_CLUSTER_VIEW=false` until the view is replaced by the profile path (#6483), which restores the per-agent check by reading clusters through a child task. The flag doesn't change the route: `defaultRoute: session` routes plain turns to session pods with the view on or off.

## Per-feature overrides - sketched, not built

If a component later needs to graduate separately, the shape is a sibling map consulted by
the same helper, override beats global:

```yaml
mode: next
modeOverrides:
  subagents: today
```

Keys are component names (`nats`, `gateway`, `subagents`, `cron`). We are not building
this now - no field, no CRD change. The sketch exists to justify `renderMode`'s component
argument, and to stop a second mechanism getting invented when the need shows up. If the
need never shows up, `mode` stays a single switch and the map never exists.

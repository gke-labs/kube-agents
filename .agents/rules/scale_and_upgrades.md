---
# Claude Code loads a rule without `paths` unconditionally; Antigravity uses `trigger` and `description`.
trigger: model_decision
description: "Project invariants for scale and for upgrades: a change adds no bottleneck that grows with the fleet, bounds what it holds, and keeps installs upgradable and rollback-safe across skipped releases and mixed versions."
---

# Scale and upgrade invariants

These hold for every change, in any language or chart. [`AGENTS.md`](../../AGENTS.md) states each
one in a line; this file says what each asks of a pull request. A change that can't meet one says
so in its body and why, the same as any other rule.

## Add no bottleneck that grows with the fleet

The example fleets in [`agent-harness-bottlenecks.md`](../../docs/designs/agent-harness-bottlenecks.md)
reach about 2,500 clusters, split across installs of a few dozen clusters each. Design so an
install's cost grows no faster than its own share of the fleet, and so nothing shared across
installs grows with the whole of it. Work that is fine for 4 clusters can stall an install at 40.

A change must not add, on a request, turn or reconcile path:

- a serial loop over clusters, conversations, profiles, schedules or tasks where the path's latency
  then grows with their count;
- a full list or scan of a store, API or bucket per request, where a watch, an index, a cache or a
  paged read would do;
- one Kubernetes or cloud API call per cluster per event, without a bound on how many run at once;
- a single process, lock, lease or queue that every install-wide action has to pass through, unless
  the design names its throughput and the fleet size it covers.

If the change touches one of these paths, the pull request body names the dimension it scales with
(clusters, conversations, profiles, tasks) and what bounds it.

## Bound what you hold, and say what happens at the bound

Every queue, cache, buffer, retry loop, fan-out and page size gets a named limit (see
[`core_engineering.md`](core_engineering.md)'s no-magic-constants rule) and a stated behaviour at
the limit. Past the limit, work is refused, deferred or reported, never dropped silently: a fleet
sweep that stops at its ceiling reports the rest as not checked.

## Keep every install upgradable and rollback-safe

We release daily, and an install doesn't take every release. It may move forward many releases at
once, and it may roll back to the release it ran before. So a change is correct only if it holds
across a multi-release jump in either direction and across the mixed versions a rollout passes
through: an operator, a gateway, workers, the broker and the bus on different releases at once.

**The support window.** From 1.0.0 on, an install on any release from the last 30 days upgrades
straight to the newest one, and can roll back to the release it upgraded from while that release is
still inside the window. An install older than the window upgrades through monthly stepping-stone
tags, which `upgrade.sh` names; they are not a public release tier. The window resets at each major
version. Before 1.0.0, the rules below still hold, the oldest release a change must talk to is the
previous GA release, and the 0.x to 1.0.0 upgrade is verified on its own.

- **Readers before writers.** A new field, message shape or stored record is first read (and
  ignored or defaulted when absent) in one release, and written only in a later one. Some readers
  are strict (`DisallowUnknownFields`, exact-key checks) even where the A2A envelope's contract
  says to ignore unknown fields; against a strict reader, writing first breaks every older one.
- **State stays readable backwards.** Anything persisted (CRD fields, ConfigMaps, KV buckets, files on
  a volume) is readable by the release an install would roll back to. Inside the window that always
  holds; a rollback floor may only sit outside the window or at a major version. Where that can't hold, the
  change declares a rollback floor in the `meets` cell of its upgrade-table fragment
  ([`docs/upgrade-pending/`](../../docs/upgrade-pending/README.md)), and the older code refuses
  cleanly rather than misreading. The bus move in
  [`spec-nats-deployment.md`](../../docs/designs/spec-nats-deployment.md) is the worked example,
  floor included.
- **No step that only runs on N to N+1.** A migration is idempotent and resumable, keyed on the state
  it finds rather than on the release it came from, so a jump from N to N+5 runs it the same way.
- **Removing something takes two releases:** stop depending on it, then stop producing it, with the
  rollback floor stated in the fragment if a rollback past the first would break.
- **A CRD field the operator persists is never removed from the schema.** The API server prunes a
  removed field, and the operator's next write (a status write is enough) drops the value for good,
  so a rollback finds it gone. Deprecate it, ignore it, and warn once instead.

The pull request body names the skew it was checked against: the oldest release in the window the
change still talks to, and what an install rolled back across it sees.

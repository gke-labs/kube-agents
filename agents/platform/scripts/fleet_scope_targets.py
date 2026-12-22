#!/usr/bin/env python3
"""The projects a fleet audit sweeps, read from the install's declared scope.

The fleet audits resolved their project scope as the host project plus every
project `gcloud projects list` returns: every project the agent's identity can
see, which is not the scope the install declared. A project the identity could
list but `spec.scope` never named was swept, and a declared project the
identity could not list was not, so the boundary the operator drew for
discovery (docs/designs/multi-project-scope.md) did not bound the audits.

This module hands an audit the resolved set instead: the reconcile's snapshot,
`fleet_scope.json`, rewritten at the data volume's root on every run, lists each
project the scope resolved to with the outcome the reconcile read it with. An
audit sweeps the projects read `ok` or `api-disabled` and the management
project whatever its row read (the collectors read it themselves), names the
ones the scope declares but the reconcile could not read, so the run accounts
for them rather than reading as a full sweep, and lists nothing. It also
hands over the clusters `spec.scope.exclude.clusters` names, which the collectors
that list clusters leave out (#3081): the scope is otherwise per project, so without them an
excluded cluster in a swept project is read like any other. An install that declares no scope has drawn
no boundary; the answer is None there, and the audit keeps the listing it had.
On a profile worker an unset render is not that answer: no worker is handed
one, so a task there that names none is refused (ScopeRequired) rather than
widened to the listing.
With no snapshot yet, or one that does not parse, the operator's render answers
instead: a present block is the management project alone, partial, until the
reconcile writes the resolved set.

Read in the agent pod, where the snapshot is, by the platform_control MCP
server's `fleet_scope` tool (platform_mcp_server.py), which hands the agent
the resolved set and the arguments to pass the collectors, and by the
`upgrade-readiness-watch` job (upgrade_readiness_watch.py), a `no_agent`
script on the same pod that hands the readiness report script
`collector_args`, less the cluster exclusion, beside each project it reads
(the `upgrade-readiness-weekly-review` job does the same through it), by the
`sa-role-watch` job (sa_role_watch.py), which reads the IAM policy of each
project in the resolved scope, and by the onboarding inventory scan
(agents/chat/scripts/bootstrap_scan_gate.py), which leaves the declaration's
excluded clusters out of the sweep it files, and by the front door's roster
(agents/chat/scripts/agent_roster.py), which lists the projects in scope in
the block injected into every chat turn and in `list_agents`. The collectors
themselves cannot read the file: they run in the shell sandbox, whose
/opt/data is a separate volume at the same path (deploy/sandbox/entrypoint.sh
says nothing is copied across), so the agent carries the scope from the tool
to the collector's `--scope-projects`, `--scope-unread` and
`--scope-exclude-clusters`. The watch scripts' cluster lists come from
`list_scope_clusters` below (#5621): the resolved scope under spec.mode: next,
the Cluster Agent profiles otherwise. Under next the Slack Home tab's board
(board_snapshot.py) reads it too (#3658). The reader is
deliberately independent of cluster_agent_reconcile.py, which writes the
snapshot and owns its shape: that module's import has side effects.
"""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import fleet_scope_args

# Where the reconcile writes the snapshot: the data volume's root, beside the
# profiles directory. PLATFORM_AGENT_HOME names it in every process on the
# agent pod (docker-entrypoint.sh), where HERMES_HOME does not: the gateway
# runs with HERMES_HOME at the root, but a platform worker and the governance
# jobs' ticks run with HERMES_HOME at the profile home beneath it
# (profile_cron_tick.py), which is where the MCP server that reads this module
# runs for a worker, so
# a snapshot path keyed on HERMES_HOME would look a level too deep and find
# nothing. gitops_workspace.agent_home() reads the same variable for the same
# reason.
AGENT_HOME_ENV = "PLATFORM_AGENT_HOME"
DEFAULT_AGENT_HOME = "/opt/data"
SNAPSHOT_FILE = "fleet_scope.json"

# The snapshot's vocabulary (cluster_agent_reconcile.py owns it; the design's
# §5 is its contract). A row read `ok` holds clusters the install can reach;
# any other outcome names a project the scope declares and this install could
# not read this run. A `retiring` row is a project the scope no longer names,
# kept only until its profiles are pruned, so it is not in the sweep; its id
# rides on `ScopeTargets.retiring` for a reader that meets the project under
# another name.
OUTCOME_OK = "ok"
# A declared project whose Kubernetes Engine API is off holds no GKE cluster
# and is swept: the GKE collectors count it empty rather than partial (the GCE
# and networking SOPs' "counts as empty, not skipped: recording it as a loss
# would pin every run partial"), and the Compute and networking audits read it
# like any other.
OUTCOME_API_DISABLED = "api-disabled"
# A folder or organisation whose search succeeded but whose members would
# cross `maxProjects`: the members all have rows at `over-cap`, so the lookup
# resolved and the gap is already in `unread` by name.
OUTCOME_OVER_CAP = "over-cap"
# A listing the reconcile could not finish: a timeout, a network or quota
# error, a gcloud failure it did not classify, or a project a carried tick did
# not resolve. Not an access failure; the row says the reconcile did not read
# the project this run, not that the install cannot.
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_UNKNOWN = "unknown"
# A declared project the reconcile has not resolved yet (the render answered).
OUTCOME_UNRESOLVED = "unresolved"
# The unread row every render answer and every carried container tick carries:
# the reconcile has not resolved the declaration yet, so the sweep is partial
# by construction, and `finish` resolves nothing on what the declaration names.
# fleet_scope_args owns the constant, because the collectors render it as its
# own sentence rather than as a project.
UNRESOLVED_SCOPE_ROW = fleet_scope_args.UNRESOLVED_SCOPE_ROW
RENDER_NOTE = "no reconcile snapshot answers; the render declares a scope, so the sweep is the management project alone, partial, until the next reconcile writes the resolved set"
RENDER_NUMERIC_HOST_NOTE = "no reconcile snapshot answers; the render declares a scope, and the management project is known here by number only, so nothing is swept until the next reconcile writes the resolved set by id"
# The lists under `declared` whose members get rows only on a readable tick:
# on a carried tick the reconcile resolves no container or selector, so a
# non-empty one is an unresolved part of the scope the sweep has to carry.
CONTAINER_AND_SELECTOR_KEYS = ("folders", "organizations", "sharedVpcHosts", "metricsScopes")
# The row the reconcile writes for the install's own project.
VIA_MANAGEMENT = "management"


class ScopeRenderUnreadable(Exception):
    """KUBEAGENTS_SCOPE_FILE names a render this process cannot read or parse.
    On the agent pod the operator always writes it, so this is a fault to
    report, not an install that declares no scope."""


class ScopeRequired(ScopeRenderUnreadable):
    """A task on a profile worker named no scope render. A script task's
    environment is cleared to the script runner's own
    (a2a/worker-adapter/script.go), and no profile worker is handed the render,
    so an unset KUBEAGENTS_SCOPE_FILE there says nothing about what the install
    declared; reading it as "no scope" would widen the run to every project
    and cluster. A ScopeRenderUnreadable, so callers that already stop on an
    unreadable render stop here too."""


# The collectors' scope flags, which `collector_args` spells with the
# constants the collectors parse them by, so the two cannot drift apart.
SCOPE_PROJECTS_FLAG = fleet_scope_args.SCOPE_PROJECTS_FLAG
SCOPE_UNREAD_FLAG = fleet_scope_args.SCOPE_UNREAD_FLAG
SCOPE_EXCLUDE_CLUSTERS_FLAG = fleet_scope_args.SCOPE_EXCLUDE_CLUSTERS_FLAG
# The keys of one spec.scope.exclude.clusters entry, as the operator renders it
# (ScopeClusterRef) and the reconcile copies it into `declared`.
CLUSTER_REF_KEYS = ("projectId", "location", "clusterName")
STATE_IN_SCOPE = "in-scope"
# The row's state for a project the declaration no longer names, whose profiles
# the reconcile keeps until its next clean run prunes them.
STATE_RETIRING = "retiring"
# Whether the CR carried a spec.scope block this run, which the reconcile records
# beside `declared`: a present block with every list empty is the host-only
# boundary, not the absence of one. A run that could not read the block carries
# the last declaration and records present: false beside it; that is still a
# boundary. A snapshot from a reconcile that predates the key is read by its
# lists alone.
PRESENT_KEY = "present"
# The explicit projects the reconcile dropped on an exclude entry, by id or by
# number (cluster_agent_reconcile.py, SCOPE_EXCLUDED_KEY): skipped here, so
# the by-number match is made in the one place that knows the numbers. The
# glob match below is for a snapshot from before the key.
EXCLUDED_KEY = "excludedProjects"
# The reconcile's record of every folder, organisation and selector lookup this
# run, with its outcome: a lookup that failed carried the last members it had,
# which on a first tick or a just-added container is none, so no row stands for
# the members and the sweep must say so itself.
CONTAINERS_KEY = "containers"
# The reconcile's own answer to the question this module asks (cluster_agent_reconcile.py,
# SCOPE_BOUNDARY_KEY): a declaration is in force this run, read or carried from a run
# that read one. Keyed on first; the two keys above and the lists are for a snapshot
# written before it.
BOUNDARY_KEY = "boundary"
# The operator's render of spec.scope, the file the reconcile reads (the same
# KUBEAGENTS_SCOPE_FILE the agent pod's env names). Read here when no snapshot
# answers that a boundary is in force: a fresh install before its first
# reconcile tick, a snapshot that does not parse, one from before every flag
# above that declared nothing, or one that says `boundary: false`, since the
# render may have gained a block since that tick. It says whether a block is
# present; the resolved set is the reconcile's to write.
SCOPE_FILE_ENV = "KUBEAGENTS_SCOPE_FILE"
# Set on every profile worker (k8s-operator/internal/controller/
# agentprofile_pool.go) and handed to its script tasks and its model tasks'
# tool children, never on the agent pod: where an unset render isn't evidence
# of an undeclared scope.
SCRIPT_MODE_ENV = "CREDENTIAL_PROXY_TASK_TOKEN_FILE"
RENDER_PRESENT_KEY = "present"
# Where the management project's id is read when the render alone answers: the
# sweep is then that project, until the next tick writes the resolved set. One
# name: it is what the platform_control env block forwards to the fleet_scope
# tool (agents/platform/config.yaml), and what the gateway pod's own
# environment carries for the upgrade-readiness-watch,
# upgrade-readiness-weekly-review and sa-role-watch jobs and the onboarding
# inventory scan (bootstrap_scan_gate.py), the other production readers.
MANAGEMENT_PROJECT_ENVS = ("GCP_PROJECT_ID",)

# The keys under `declared` whose presence means the install drew a boundary,
# for a snapshot without the present flag.
DECLARED_SCOPE_KEYS = ("projects", "folders", "organizations", "sharedVpcHosts", "metricsScopes")


@dataclass(frozen=True)
class ScopeTargets:
    """What the declared scope resolved to, for an audit's scope accounting."""

    # The projects to sweep, in the snapshot's order (the management project
    # first, then the explicit projects, the selectors' and the containers'
    # members, as the reconcile lists them): the rows read `ok`, and the rows
    # read `api-disabled`, which the collectors count empty or read as usual.
    projects: tuple[str, ...]
    # Declared projects this install could not read, with the outcome the
    # reconcile recorded: `denied`, `unreachable`, `over-cap`.
    unread: tuple[tuple[str, str], ...]
    resolved_at: str | None
    path: str
    # Set when the render answered instead of a snapshot.
    note: str | None = None
    # The (project, location, cluster) triples spec.scope.exclude.clusters
    # names: left out of fleet answers and the per-cluster audits, not
    # a coverage gap.
    excluded_clusters: tuple[tuple[str, str, str], ...] = ()
    # The `exclude.projects` entries the declaration carries (a project id or
    # a glob against ids), with the explicit projects the reconcile dropped on
    # one, by id or by number (`excludedProjects`): what `declared_scope_targets` skips
    # on the way into `unread`. Never in the sweep and never in the collector
    # flags; carried so a reader that meets a project with no row can say
    # whether an exclude entry matches its id (`excludes`), as the
    # upgrade-readiness watch does for a roster project the report refused;
    # whether that entry is why the row is missing only the reconcile knows.
    excluded: tuple[str, ...] = ()
    # The folders, organisations and selectors the declaration names, as the
    # reconcile keys their lookups (`folders/<id>`, `organizations/<id>`,
    # `sharedVpcHosts/<host>`, `metricsScopes/<scope>`), sorted. Never in the
    # sweep and never in the collector flags; carried so a reader that holds a
    # project's cause across a failed lookup can tell a container the
    # declaration had, whose failed lookup carries the members it had, from
    # one it has just gained, whose failed lookup carries none, as the
    # upgrade-readiness watch does.
    declared_containers: tuple[str, ...] = ()
    # The projects the snapshot holds at `state: retiring`: ones the declaration
    # no longer names, whose Cluster Agent profiles the reconcile keeps until
    # its next clean run prunes them. Never in the sweep and never in the
    # collector flags; carried so a reader that meets such a project under
    # another name can tell one the reconcile is about to prune from one the
    # declaration never named, as the upgrade-readiness watch does for a roster
    # project the report refused.
    retiring: tuple[str, ...] = ()
    # The declared Shared VPC hosts (`sharedVpcHosts`) that are not swept,
    # not unread and not excluded. `kube-agents-iam` binds only
    # `roles/compute.viewer` there, so they reach the collectors as
    # `--scope-network-hosts`: the networking audit reads their Compute
    # objects (a host holds the firewall rules its service projects' VMs
    # are measured against) and makes no cluster read.
    network_hosts: tuple[str, ...] = ()

    def excludes(self, project: str) -> bool:
        """Whether an exclude entry matches the project's id: the match the
        reader makes when it skips a declared project, so the two agree. Not
        whether the entry is why the project has no row, which only the
        reconcile knows: a project under no part of the declaration matches a
        glob the same way, and a member a Metrics Scope named by number is
        dropped on the number, which no id matches."""
        return any(fnmatch.fnmatchcase(project, entry) for entry in self.excluded)

    def collector_argv(self) -> tuple[str, ...]:
        """The arguments that hand this scope to a collector, as an argument
        list (each flag and its value one token each) for a caller that builds
        the collector's argv itself, as the upgrade-readiness watch does:
        `--scope-projects` with the sweep, `--scope-unread` naming each
        declared project the install could not read, as `project=outcome`, and
        `--scope-exclude-clusters` with the excluded clusters, and
        `--scope-network-hosts` with the declared Shared VPC hosts outside
        the sweep. With nothing readable the unread flag goes alone, so a collector handed
        it still knows a scope was declared and reports that rather than
        listing. Never empty: a declared scope with no row at all hands the
        collector the fixed unresolved row, so it reports "nothing readable"
        rather than telling the agent to call the tool it has just called."""
        argv: list[str] = []
        if self.projects:
            argv += [SCOPE_PROJECTS_FLAG, ",".join(self.projects)]
        unread = self.unread or ((UNRESOLVED_SCOPE_ROW, OUTCOME_UNRESOLVED),) if not self.projects else self.unread
        if unread:
            argv += [SCOPE_UNREAD_FLAG, ",".join(f"{project}={outcome}" for project, outcome in unread)]
        if self.excluded_clusters:
            argv += [SCOPE_EXCLUDE_CLUSTERS_FLAG, ",".join(fleet_scope_args.format_cluster_ref(*ref) for ref in self.excluded_clusters)]
        # Only beside a sweep: with nothing readable the run reports and
        # publishes nothing, so a host alone must not make it publish.
        if self.network_hosts and self.projects:
            argv += [fleet_scope_args.SCOPE_NETWORK_HOSTS_FLAG, ",".join(self.network_hosts)]
        return tuple(argv)

    def collector_args(self) -> str:
        """`collector_argv` as the one line the `fleet_scope` tool hands the
        agent to paste after a collector command."""
        return " ".join(self.collector_argv())


def _excluded_clusters(block: object) -> tuple[tuple[str, str, str], ...]:
    """The exclude.clusters entries of a render or a snapshot's `declared`, as
    sorted triples. An entry missing a part, or with a part the CRD would not
    admit, is skipped: it could not have come through admission, and spelled
    into collector_args it would make every collector refuse its arguments."""
    exclude = block.get("exclude") if isinstance(block, dict) else None
    entries = exclude.get("clusters") if isinstance(exclude, dict) else None
    triples = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        parts = tuple(entry.get(key) for key in CLUSTER_REF_KEYS)
        if all(isinstance(part, str) and fleet_scope_args.SCOPE_CLUSTER_PART.match(part) for part in parts):
            triples.add(parts)
    return tuple(sorted(triples))


def snapshot_path(agent_home: str | os.PathLike | None = None) -> Path:
    """Where the reconcile's snapshot lives: the data volume's root, as
    PLATFORM_AGENT_HOME names it, or the root given."""
    root = agent_home if agent_home is not None else (os.environ.get(AGENT_HOME_ENV) or DEFAULT_AGENT_HOME)
    return Path(root) / SNAPSHOT_FILE


def management_project_id(agent_home: str | os.PathLike | None = None) -> str | None:
    """The install's own project ID from the reconcile snapshot's management row, or None.

    When spec.harness.projectId is a project number, the reconcile resolves it to
    its project ID before writing the snapshot (cluster_agent_reconcile.py),
    whether or not spec.scope is declared. A digit-only value is refused so a
    corrupt file never hands on a project number as an ID.
    """
    path = snapshot_path(agent_home)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("projects"), list):
        return None
    for row in parsed["projects"]:
        if not isinstance(row, dict) or row.get("state", STATE_IN_SCOPE) != STATE_IN_SCOPE:
            continue
        via = row.get("via")
        project = row.get("id")
        if (
            isinstance(via, list)
            and VIA_MANAGEMENT in via
            and isinstance(project, str)
            and project
            and not project.isdigit()
        ):
            return project
    return None


def _require_scope_in_script_mode() -> None:
    """Raise ScopeRequired in a profile worker's task that names no render: the
    variable unset, empty or only whitespace. Elsewhere (the agent pod, a
    checkout) an unset render keeps its meaning."""
    if (os.environ.get(SCRIPT_MODE_ENV) or "").strip() and not (os.environ.get(SCOPE_FILE_ENV) or "").strip():
        raise ScopeRequired(f"a profile worker's task needs {SCOPE_FILE_ENV}; it names no scope render")


def _read_render() -> dict | None:
    """The operator's render of spec.scope; None when no render is named (a
    checkout, an image ahead of its operator). A named render that cannot be
    read or parsed raises: answering "no scope" there would send the SOPs'
    manual path to the listing on an install that may well declare one. A
    profile worker's task that names none raises ScopeRequired."""
    _require_scope_in_script_mode()
    render = os.environ.get(SCOPE_FILE_ENV)
    if not render:
        return None
    try:
        parsed = json.loads(Path(render).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ScopeRenderUnreadable(f"{SCOPE_FILE_ENV}={render} cannot be read: {e}") from e
    if not isinstance(parsed, dict):
        raise ScopeRenderUnreadable(f"{SCOPE_FILE_ENV}={render} is not a JSON object")
    return parsed


def _declared_containers(declared: dict) -> tuple[str, ...]:
    """The folders, organisations and selectors a declaration names, keyed as
    the reconcile keys their lookups, sorted."""
    return tuple(sorted(
        f"{key}/{entry}"
        for key in CONTAINER_AND_SELECTOR_KEYS
        for entry in (declared.get(key) if isinstance(declared.get(key), list) else [])
        if isinstance(entry, str) and entry
    ))


def _network_hosts(declared: dict, known: set[str], exclude_patterns: list[str], dropped: set[str] = frozenset()) -> tuple[str, ...]:
    """The declared `sharedVpcHosts` entries a sweep does not already cover:
    not in `known` (swept or unread), not excluded by pattern or dropped by
    the reconcile, each once, sorted."""
    hosts = declared.get("sharedVpcHosts") if isinstance(declared.get("sharedVpcHosts"), list) else []
    return tuple(sorted({
        host for host in hosts
        if isinstance(host, str) and host and host not in known and host not in dropped
        and not any(fnmatch.fnmatchcase(host, pattern) for pattern in exclude_patterns)
    }))


def _from_render(path: Path) -> ScopeTargets | None:
    """The answer when no snapshot answers: the render's boundary, the host
    swept and a fixed unresolved row plus every project the render declares
    carried as unread, so the run reads as partial rather than as a complete
    sweep of the host, until the reconcile writes the resolved set. None when
    no render is named or it declares nothing; a named render that cannot be
    read raises ScopeRenderUnreadable."""
    render = _read_render()
    if render is None or render.get(RENDER_PRESENT_KEY) is not True:
        return None
    host = next((os.environ.get(name) for name in MANAGEMENT_PROJECT_ENVS if os.environ.get(name)), None)
    note = RENDER_NOTE
    if host and host.isdigit():
        # The operator lets spec.harness.projectId be a project number; every
        # snapshot row and every --project check uses the id, so a number is
        # not handed on. Nothing is swept, and the row below keeps it partial.
        host = None
        note = RENDER_NUMERIC_HOST_NOTE
    exclude_patterns = [p for p in ((render.get("exclude") or {}).get("projects") or []) if isinstance(p, str)]
    declared = [str(p) for p in render.get("projects") or []
                if isinstance(p, str) and p != host and not any(fnmatch.fnmatchcase(p, pattern) for pattern in exclude_patterns)]
    # The fixed row first, so a render that names folders, organisations or
    # selectors alone is partial too; the explicit projects follow by name.
    return ScopeTargets(
        projects=(host,) if host else (),
        unread=((UNRESOLVED_SCOPE_ROW, OUTCOME_UNRESOLVED), *((p, OUTCOME_UNRESOLVED) for p in declared)),
        resolved_at=None,
        path=os.environ.get(SCOPE_FILE_ENV) or str(path),
        note=note,
        excluded_clusters=_excluded_clusters(render),
        excluded=tuple(exclude_patterns),
        declared_containers=_declared_containers(render),
        network_hosts=_network_hosts(render, {host, *declared} - {None}, exclude_patterns),
    )


def declared_scope_targets(agent_home: str | os.PathLike | None = None) -> ScopeTargets | None:
    """The declared scope's resolved projects, or None when the install declared
    no scope, in which case the caller enumerates as it did before this module
    existed. With no snapshot, or a file that is not one, the operator's render
    answers (see `_from_render`); a named render that cannot be read raises,
    and so does a profile worker's task that names none (ScopeRequired)."""
    _require_scope_in_script_mode()
    path = snapshot_path(agent_home)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _from_render(path)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("projects"), list):
        return _from_render(path)
    declared = parsed.get("declared")
    if not isinstance(declared, dict):
        return _from_render(path)
    # The reconcile's own answer first: `boundary` is true when the block was
    # read this run or carried from a run that read one, and false for a
    # readable render with no block and for an install that never declared one.
    boundary = parsed.get(BOUNDARY_KEY)
    if boundary is False:
        # The reconcile read a render with no block last tick. The render may
        # have gained one since (a hand-applied CR given a scope; the sandbox
        # already says so through the operator), so the render decides until
        # the next tick writes the resolved set.
        return _from_render(path)
    if boundary is not True and not any(isinstance(declared.get(key), list) and declared.get(key) for key in DECLARED_SCOPE_KEYS):
        # A snapshot from before `boundary` (a reconcile that shipped before
        # the key) is read by its lists: a declaration that names something
        # is a boundary, and empty lists ask the render.
        return _from_render(path)
    projects: list[str] = []
    unread: list[tuple[str, str]] = []
    retiring: list[str] = []
    for row in parsed["projects"]:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if row.get("state", STATE_IN_SCOPE) != STATE_IN_SCOPE:
            if row.get("state") == STATE_RETIRING:
                retiring.append(str(row["id"]))
            continue
        project = str(row["id"])
        # The install's own project is always swept: the collectors read it
        # themselves and record what they could not, so one failed listing at
        # the reconcile tick must not stop every audit for an hour.
        if row.get("outcome") in (OUTCOME_OK, OUTCOME_API_DISABLED) or VIA_MANAGEMENT in (row.get("via") or []):
            projects.append(project)
        else:
            unread.append((project, str(row.get("outcome") or OUTCOME_UNKNOWN)))
    # A declared project with no row at all: the carried tick writes rows for
    # the management project and the projects that hold a profile, so a
    # declared project with no cluster (the GCE and networking streams'
    # ordinary target) would otherwise vanish from a complete-looking sweep.
    # An explicit project an exclude pattern matches gets no row on any tick
    # and is not unread: the operator left it out on purpose. The entries ride
    # on `excluded` for a reader that meets such a project under another name.
    exclude_patterns = [p for p in ((declared.get("exclude") or {}).get("projects") or []) if isinstance(p, str)]
    dropped = {p for p in (parsed.get(EXCLUDED_KEY) or []) if isinstance(p, str)}
    seen = set(projects) | {project for project, _ in unread}
    for project in declared.get("projects") or []:
        if not isinstance(project, str) or not project or project in seen:
            continue
        if project in dropped or any(fnmatch.fnmatchcase(project, pattern) for pattern in exclude_patterns):
            continue
        unread.append((project, OUTCOME_UNRESOLVED))
        seen.add(project)
    # A carried tick resolves no folder, organisation or selector, so their
    # members have no rows; a declaration that names one is partial until the
    # next readable tick, whatever the explicit projects say. A readable tick
    # whose lookup of one failed is partial for the same reason: the members
    # it carried, if any, have rows under the lookup's outcome, and the ones it
    # never had have none, so the lookup's own record decides. An over-cap
    # lookup resolved: every member has a row, already named under `unread`.
    carried_containers = parsed.get(PRESENT_KEY) is not True and any(isinstance(declared.get(key), list) and declared.get(key) for key in CONTAINER_AND_SELECTOR_KEYS)
    failed_lookup = any(isinstance(entry, dict) and entry.get("outcome") not in (OUTCOME_OK, OUTCOME_OVER_CAP) for entry in (parsed.get(CONTAINERS_KEY) or []))
    if carried_containers or failed_lookup:
        unread.append((UNRESOLVED_SCOPE_ROW, OUTCOME_UNRESOLVED))
    resolved_at = parsed.get("resolvedAt")
    return ScopeTargets(
        projects=tuple(projects),
        unread=tuple(unread),
        resolved_at=str(resolved_at) if isinstance(resolved_at, str) else None,
        path=str(path),
        excluded_clusters=_excluded_clusters(declared),
        excluded=(*exclude_patterns, *(p for p in sorted(dropped) if p not in exclude_patterns)),
        declared_containers=_declared_containers(declared),
        retiring=tuple(retiring),
        network_hosts=_network_hosts(declared, seen, exclude_patterns, dropped),
    )


# --- cluster lists (#5621) ---------------------------------------------------
#
# The helper scripts' fleet cluster list. Under spec.mode: next the operator
# mounts the scope publisher's resolved scope read-only and names it in
# KUBEAGENTS_RESOLVED_SCOPE_FILE (pinned empty outside next); the listing the
# document points to (below) holds each member project's clusters as the
# publisher's probe listed them. Without it the list is what it was before: the Cluster Agent
# profiles' `cluster_identity` blocks, and this module is the one place that
# walks the profiles directory for them (the scripts used to walk it each on
# their own). `list_scope_clusters` is the narrow interface a later fleet read
# cache can stand behind.
RESOLVED_SCOPE_FILE_ENV = "KUBEAGENTS_RESOLVED_SCOPE_FILE"
# The cluster listings' own ConfigMap, mounted beside it (#9662): the gzip map the
# document's `clustersRef` points to, read when its sha256 and run match the pointer. The
# document carries no map of its own (#10680), so anything else (unset, unmounted, another
# run's bytes) reads each member as unread, never as "no clusters".
SCOPE_CLUSTERS_FILE_ENV = "KUBEAGENTS_SCOPE_CLUSTERS_FILE"
RESOLVED_CLUSTERS_REF_KEY = "clustersRef"
# What the listing file may inflate to: scope_publisher.LISTING_MAX_JSON_BYTES, the gateway's
# scopeClustersMaxBytes (not imported, for the reason below).
LISTING_MAX_JSON_BYTES = 16 * 1024 * 1024
# The document and the listing are two ConfigMap volumes, and the kubelet refreshes each on
# its own period (about a minute, plus jitter). For a while after each publisher run one file
# can be the new run's and the other the old one's, so the digest doesn't match. A reader
# whose pointer doesn't match its listing reads both files again every
# LISTING_SETTLE_POLL_SECONDS until they agree, for up to LISTING_SETTLE_SECONDS (past the
# kubelet's period), before it reads the members unread (#10680). A caller that can't wait
# (an interactive one) passes settle_seconds=0.
LISTING_SETTLE_SECONDS = 90
LISTING_SETTLE_POLL_SECONDS = 10
PROFILES_DIR = "profiles"
# The resolved scope's wire keys (scope_publisher.py owns them; it is not
# imported here, because it imports the reconcile, whose import has side effects).
RESOLVED_VERSION = 1
RESOLVED_STATE_OK = "ok"
RESOLVED_CLUSTERS_KEY = "clusters"  # a listing entry's clusters
RESOLVED_AT_KEY = "at"
# Which source answered `list_scope_clusters`.
SOURCE_RESOLVED_SCOPE = "resolved-scope"
SOURCE_PROFILES_WALK = "profiles-walk"
# One project's status in that answer. LISTED: `clusters` holds the clusters
# the source knows (possibly none). LIST_LIVE: the source does not list this
# project and the caller lists it itself, as it did before (the management
# project and the explicit projects: the publisher's `clusters` map may hold
# them too, but a reader lists them live, as before).
# UNREAD: nothing listed it and nothing should be invented; `reason` says why.
# `clusters` is None for both of the last two, so a caller that iterates it
# without checking the status fails rather than reading "no clusters".
STATUS_LISTED = "listed"
STATUS_LIST_LIVE = "list-live"
STATUS_UNREAD = "unread"
LIVE_MANAGEMENT_REASON = "the management project: list it live"
LIVE_EXPLICIT_REASON = "an explicit spec.scope project: list it live"
NO_ENTRY_REASON = "the resolved scope has no cluster list for this member project yet (row outcome {outcome})"
DOCUMENT_UNREAD_REASON = "the resolved scope at {path} {problem}, so no member project's clusters are known"


@dataclass(frozen=True)
class ProjectClusters:
    """One project's clusters, or why there is no list of them."""

    project: str
    status: str
    # (project, location, cluster) triples, sorted; None unless LISTED.
    clusters: tuple[tuple[str, str, str], ...] | None = None
    # When the source listed them (the publisher's `at`; a carried entry keeps
    # its old time), None for the profiles walk.
    at: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ScopeClusters:
    """The fleet's clusters by project, and which source answered."""

    source: str
    projects: tuple[ProjectClusters, ...]
    # spec.scope.exclude.clusters, already left out of every LISTED entry; a
    # caller that lists a LIST_LIVE project leaves these out itself.
    excluded_clusters: tuple[tuple[str, str, str], ...] = ()
    path: str | None = None
    # Set when the resolved scope could not be used as a whole.
    note: str | None = None
    # Profiles directories whose cluster_identity could not be read (profiles
    # walk only), in the order the walk met them.
    unidentified_profiles: tuple[str, ...] = ()

    @property
    def next_mode(self) -> bool:
        return self.source == SOURCE_RESOLVED_SCOPE

    def by_project(self) -> dict[str, ProjectClusters]:
        return {entry.project: entry for entry in self.projects}

    def admits(self, project: str, location: str, cluster: str) -> bool:
        """Whether the cluster is in scope: its project is in this answer
        (not as the unread placeholder) and no exclude entry names it."""
        if project == UNRESOLVED_SCOPE_ROW or (project, location, cluster) in self.excluded_clusters:
            return False
        return any(entry.project == project for entry in self.projects)


def resolved_scope_file() -> str | None:
    """The resolved scope's path when this pod is in spec.mode: next, else None.
    The operator pins the variable empty outside next; empty and unset alike
    mean "no resolved scope"."""
    return os.environ.get(RESOLVED_SCOPE_FILE_ENV, "").strip() or None


def profile_identities(agent_home: str | os.PathLike | None = None) -> list[tuple[str, dict[str, str] | None]]:
    """Every Cluster Agent profile's directory name and cluster_identity (None
    when it cannot be read), in directory order: reserved profiles, hidden
    entries and files are skipped. The one walk of the profiles directory the
    helper scripts make. The file is in the model-writable agent home, so a
    malformed one reads as absent rather than failing the caller."""
    from cluster_agent_profile import RESERVED_PROFILES, read_cluster_identity  # lazy: pulls the scaffold's imports

    root = agent_home if agent_home is not None else (os.environ.get(AGENT_HOME_ENV) or DEFAULT_AGENT_HOME)
    base = Path(root) / PROFILES_DIR
    if not base.is_dir():
        return []
    found: list[tuple[str, dict[str, str] | None]] = []
    for home in base.iterdir():
        if home.name in RESERVED_PROFILES or home.name.startswith(".") or not home.is_dir():
            continue
        try:
            identity = read_cluster_identity(home)
        except Exception:  # noqa: BLE001 - any unreadable file is an absent identity
            identity = None
        found.append((home.name, identity))
    return found


def _from_profiles(agent_home: str | os.PathLike | None) -> ScopeClusters:
    """Today's answer: the projects and clusters the profiles' identities name.
    A project only incomplete identities name is LIST_LIVE, as the scripts
    listed such a project live before."""
    triples: dict[str, set[tuple[str, str, str]]] = {}
    unidentified: list[str] = []
    for name, identity in profile_identities(agent_home):
        project = str((identity or {}).get("project") or "").strip()
        if not project:
            unidentified.append(name)
            continue
        location = str(identity.get("location") or "").strip()
        cluster = str(identity.get("cluster") or "").strip()
        triples.setdefault(project, set())
        if location and cluster:
            triples[project].add((project, location, cluster))
    entries = tuple(
        ProjectClusters(project, STATUS_LISTED, tuple(sorted(found))) if found else ProjectClusters(project, STATUS_LIST_LIVE)
        for project, found in sorted(triples.items())
    )
    return ScopeClusters(source=SOURCE_PROFILES_WALK, projects=entries, unidentified_profiles=tuple(unidentified))


def _read_resolved(path: str) -> tuple[dict | None, list, str | None]:
    """The usable resolved document, its rows whatever its state, and what is
    wrong with it when it cannot be used."""
    try:
        parsed = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        return None, [], f"cannot be read ({e.strerror or e})"
    except ValueError:
        return None, [], "is not JSON"
    if not isinstance(parsed, dict):
        return None, [], "is not a JSON object"
    rows = [row for row in (parsed.get("projects") if isinstance(parsed.get("projects"), list) else [])
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("id")]
    if parsed.get("v") != RESOLVED_VERSION:
        return None, [], f"has schema version {parsed.get('v')!r}, not {RESOLVED_VERSION}"
    if parsed.get("state") != RESOLVED_STATE_OK:
        return None, rows, f"is in state {parsed.get('state')!r}"
    if not isinstance(parsed.get("projects"), list):
        return None, [], "has no projects list"
    return parsed, rows, None


def _listing_map(document: dict) -> tuple[dict | None, str | None, bool]:
    """The clusters map from the listing file the document points to, with why there is
    none and whether that is a digest mismatch (the one case a later read can fix). None
    when there is none to read (each member then reads unread): no pointer, no file,
    another run's or another object's bytes, or bytes that aren't the gzip JSON object the
    publisher writes.

    `document` is already an ok document of this version (_read_resolved). The pointer's
    name isn't checked: the file is the operator's one listing ConfigMap, mounted, and the
    digest says whether its bytes are this document's. A pointer this reader can't follow
    (unreadable, another digest, not gzip, past the inflate bound) has a problem for the
    caller to say on stderr, as the gateway logs it; no file named (an older operator) or
    another run's pointer has none.
    """
    ref = document.get(RESOLVED_CLUSTERS_REF_KEY)
    path = os.environ.get(SCOPE_CLUSTERS_FILE_ENV, "").strip()
    at, digest = document.get("resolvedAt"), (ref or {}).get("sha256") if isinstance(ref, dict) else None
    # A pointer with no digest or no run can never match a file, so it is no pointer: it
    # neither waits nor reads as a mismatch (the Go readers require the same).
    if (not path or not isinstance(ref, dict) or not isinstance(at, str) or not at or ref.get("resolvedAt") != at
            or not isinstance(digest, str) or not digest):
        return None, None, False
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        return None, f"cannot be read ({e.strerror or e})", False
    if hashlib.sha256(data).hexdigest() != ref.get("sha256"):
        return None, "is not the resolved scope's (digest mismatch)", True
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            text = stream.read(LISTING_MAX_JSON_BYTES + 1)
        if len(text) > LISTING_MAX_JSON_BYTES:
            return None, "inflates past its bound", False
        value = json.loads(text.decode("utf-8"))
    except (OSError, ValueError, EOFError):
        return None, "is not gzip JSON", False
    return (value, None, False) if isinstance(value, dict) else (None, "is not a JSON object", False)


def _listing_unusable(problem: str) -> None:
    path = os.environ.get(SCOPE_CLUSTERS_FILE_ENV, "").strip()
    print(f"scope cluster listings at {path} {problem}; the members' clusters read unread", file=sys.stderr)


def _listed_entry(project: str, entry: object, excluded: set) -> ProjectClusters | None:
    """A member's LISTED entry from the `clusters` map, or None when the entry
    is missing or malformed (the member is then unread)."""
    if not isinstance(entry, dict) or not isinstance(entry.get(RESOLVED_AT_KEY), str):
        return None
    pairs = entry.get(RESOLVED_CLUSTERS_KEY)
    if not isinstance(pairs, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) and v for v in p) for p in pairs
    ):
        return None
    triples = {(project, location, name) for location, name in pairs} - excluded
    return ProjectClusters(project, STATUS_LISTED, tuple(sorted(triples)), at=entry[RESOLVED_AT_KEY])


def _stale_problem(document: dict, render: dict) -> str | None:
    """Why the document can't be used for this declaration, or None. The publisher
    stamps `memberHash` over the declaration's membership fields, and the gateway
    refuses a document whose hash isn't the current one; so does this reader, or a
    scope edit would be read through the old membership until the next publish.
    The hash is the publisher's own (imported here, not spelled twice)."""
    try:
        import scope_publisher  # beside this file; heavy, so only in next mode
    except ImportError as e:
        return f"can't be checked against the declaration ({e})"
    if document.get("memberHash") != scope_publisher.member_hash(render):
        return "was resolved for another declaration (its memberHash isn't the current scope.json's)"
    return None


def _from_resolved(path: str, management_project: str | None, settle_seconds: float = LISTING_SETTLE_SECONDS,
                   sleep=time.sleep, clock=time.monotonic) -> ScopeClusters:
    """Next mode's answer: the management project and the explicit projects to
    list live, and each member project's clusters from the listing the resolved
    scope points to, or unread."""
    render = _read_render() or {}
    exclude_patterns = [p for p in ((render.get("exclude") or {}).get("projects") or []) if isinstance(p, str)]
    excluded_clusters = _excluded_clusters(render)
    excluded = set(excluded_clusters)
    deadline = clock() + max(settle_seconds, 0)
    while True:
        document, rows, problem = _read_resolved(path)
        if document is not None and render:
            problem = _stale_problem(document, render)
            if problem:
                document = None
        listing, unusable, mismatch = _listing_map(document) if document else (None, None, False)
        # Only a mismatch waits: the lagging volume catches up within the kubelet's period.
        if not mismatch or clock() >= deadline:
            break
        sleep(min(LISTING_SETTLE_POLL_SECONDS, max(deadline - clock(), 0)))
    if unusable:
        _listing_unusable(unusable)
    dropped = {p for p in ((document or {}).get(EXCLUDED_KEY) or []) if isinstance(p, str)}

    def left_out(project: str) -> bool:
        return project in dropped or any(fnmatch.fnmatchcase(project, pattern) for pattern in exclude_patterns)

    host = management_project or next((os.environ.get(name) for name in MANAGEMENT_PROJECT_ENVS if os.environ.get(name)), None)
    entries: list[ProjectClusters] = []
    seen: set[str] = set()
    if host:
        entries.append(ProjectClusters(host, STATUS_LIST_LIVE, reason=LIVE_MANAGEMENT_REASON))
        seen.add(host)
    if render.get(RENDER_PRESENT_KEY) is True:
        for project in render.get("projects") or []:
            if isinstance(project, str) and project and project not in seen and not left_out(project):
                entries.append(ProjectClusters(project, STATUS_LIST_LIVE, reason=LIVE_EXPLICIT_REASON))
                seen.add(project)
    note = DOCUMENT_UNREAD_REASON.format(path=path, problem=problem) if problem else None
    # Only the listing object: a map left in a document from before #10680 is not read.
    clusters_map = listing or {}
    for row in sorted(rows, key=lambda r: r["id"]):
        project = row["id"]
        if project in seen or left_out(project):
            continue
        seen.add(project)
        if note:
            listed = None
        elif row.get("outcome") == OUTCOME_API_DISABLED:
            # The clusters API is off, so the project has no GKE clusters: an
            # empty list the publisher answered, not one invented here. Checked
            # before the map, where the publisher carries an older run's entry
            # for any outcome that is not ok, api-disabled included.
            listed = ProjectClusters(project, STATUS_LISTED, (), at=document.get("resolvedAt"))
        else:
            listed = _listed_entry(project, clusters_map.get(project), excluded)
        if listed is not None:
            entries.append(listed)
        else:
            reason = note or NO_ENTRY_REASON.format(outcome=row.get("outcome") or OUTCOME_UNKNOWN)
            entries.append(ProjectClusters(project, STATUS_UNREAD, reason=reason))
    if note and (not render or any(isinstance(render.get(key), list) and render.get(key) for key in CONTAINER_AND_SELECTOR_KEYS)):
        # Members no row names: a missing, too-large or unparseable document
        # carries none, so the gap is named once rather than read as no members.
        entries.append(ProjectClusters(UNRESOLVED_SCOPE_ROW, STATUS_UNREAD, reason=note))
    return ScopeClusters(source=SOURCE_RESOLVED_SCOPE, projects=tuple(entries), excluded_clusters=excluded_clusters,
                         path=path, note=note)


def list_scope_clusters(agent_home: str | os.PathLike | None = None, management_project: str | None = None,
                        settle_seconds: float = LISTING_SETTLE_SECONDS) -> ScopeClusters:
    """The fleet's clusters by project. Under spec.mode: next
    (KUBEAGENTS_RESOLVED_SCOPE_FILE set) the resolved scope answers: member
    projects LISTED from the cluster listing it points to or UNREAD with the
    reason (a listing that doesn't match its pointer yet is read again for up
    to `settle_seconds`; see LISTING_SETTLE_SECONDS), the
    management project (`management_project`, else GCP_PROJECT_ID) and the
    explicit projects LIST_LIVE, spec.scope.exclude.clusters left out. A
    named scope render that cannot be read raises ScopeRenderUnreadable.
    Otherwise the Cluster Agent profiles answer, as the scripts read them
    before (`profile_identities`). A profile worker's task that names no scope render
    raises ScopeRequired."""
    _require_scope_in_script_mode()
    path = resolved_scope_file()
    if path is None:
        return _from_profiles(agent_home)
    return _from_resolved(path, management_project, settle_seconds)

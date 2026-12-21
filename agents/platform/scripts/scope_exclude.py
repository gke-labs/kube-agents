#!/usr/bin/env python3
"""The clusters the credential broker refuses to reach: `spec.scope.exclude.clusters`.

The operator renders the PlatformAgent's scope into `scope.json` and mounts it on
the broker (`CREDENTIAL_PROXY_SCOPE_FILE`). An excluded cluster is one named there
by its full `projectId`, `location` and `clusterName`. The broker refuses every
route to that cluster's Kubernetes API, for every caller: a kubeconfig it would
mint or use, a `get-credentials`, the watcher's cluster relay. A metadata read
that names it (`clusters describe`, a node-pool read, the gke MCP tools that
read one cluster) is refused too, so is a serial port read of one of its nodes
or a describe of one's node, boot disk or node group by name,
and a logging read leaves out its entries, its nodes' own entries matched by
the node's name (cluster_metadata_scope). The project-wide reads (`clusters list`, the
operations list, the Compute node listings, the asset search, the relay's
existence check) stay allowed for every caller but sessions and profile tasks,
whose listings leave excluded clusters and their nodes out.

Matching is exact, field by field. A cluster's location is the one GKE gives it,
a zone or a region, so a zonal name never matches a regional entry. A project
named by its number can't be told apart from an excluded project's ID without a
lookup, so while any cluster is excluded a target whose project is all digits is
refused too, naming the project ID as the way through; and an entry spelled by
its project number refuses its location and cluster name in any project, which
over-refuses rather than miss the cluster. Spell entries by project ID.

Fail-closed: when the broker is told where the file is and can't read or parse
it, every cluster target is refused until it can. The variable unset is a broker
started outside the operator, and excludes nothing.

`spec.hold` is refused the same way, from a file of its own
(`CREDENTIAL_PROXY_HOLD_FILE`, the `<agent>-hold` ConfigMap's `hold.json`)
that no pod-template hash covers, so an operator's hold applies, and lifts,
without a restart. A held cluster keeps its Cluster Agent profile and its place in
fleet audits; only its Kubernetes API is refused, under `scope.held-cluster`, with the hold's
reason. `all` holds every cluster. `Exclusions` checks both, so every route to a
cluster's Kubernetes API that refuses an excluded cluster refuses a held one. A
metadata read checks the exclusions alone (`include_holds=False`), since a hold
leaves the cluster's metadata readable.

A project target's task (#6667) is checked against `exclude.projects` too
(`Exclusions.check_project`), by the gateway's match rules, and against
`spec.hold.all`; a hold on some clusters leaves it running, since a hold leaves
their metadata readable.

Standard library only. No refusal message repeats caller text beyond the three
name parts, each of which the caller's target already held to `[a-z0-9-]`; a
hold's reason is the operator's text, with control characters dropped and its
length capped.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
from typing import Callable

SCOPE_FILE_ENV = "CREDENTIAL_PROXY_SCOPE_FILE"
HOLD_FILE_ENV = "CREDENTIAL_PROXY_HOLD_FILE"

RULE_EXCLUDED_CLUSTER = "scope.excluded-cluster"
RULE_EXCLUDE_UNREADABLE = "scope.exclude-unreadable"
RULE_HELD_CLUSTER = "scope.held-cluster"
RULE_HOLD_UNREADABLE = "scope.hold-unreadable"

EXCLUDE_KEY = "exclude"
CLUSTERS_KEY = "clusters"
PROJECTS_KEY = "projects"
HOLD_ALL_KEY = "all"
HOLD_REASON_KEY = "reason"
# The CRD caps spec.hold.reason at 256; the broker holds it to that too.
HOLD_REASON_MAX_LENGTH = 256
HOLD_STOP_NOTICE = (
    "An operator paused agent access to it; report this and stop, do not retry or work around it"
)
CLUSTER_REF_KEYS = ("projectId", "location", "clusterName")

NAME_PART = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PROJECT_NUMBER = re.compile(r"^[0-9]+$")


class ExcludedCluster(Exception):
    """A cluster target the install's scope excludes, or one it can't vouch for."""

    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule


class HeldCluster(ExcludedCluster):
    """A cluster target an operator's spec.hold pauses, or one it can't vouch for.

    An ExcludedCluster, so every route that answers an exclusion answers a hold.
    """


def parse_exclusions(document: object) -> frozenset[tuple[str, str, str]]:
    """The `(project, location, cluster)` triples a rendered `scope.json` excludes.

    Raises ValueError on a document whose exclusion list isn't the shape the
    operator renders: a broker that skipped a malformed entry would let that
    cluster through, so the whole document is refused instead.
    """
    if not isinstance(document, dict):
        raise ValueError("scope.json is not an object")
    exclude = document.get(EXCLUDE_KEY)
    if exclude is None:
        return frozenset()
    if not isinstance(exclude, dict):
        raise ValueError("scope.json's exclude is not an object")
    entries = exclude.get(CLUSTERS_KEY)
    if entries is None:
        return frozenset()
    return _parse_cluster_refs(entries, "exclude.clusters")


def parse_project_exclusions(document: object) -> tuple[str, ...]:
    """The `exclude.projects` entries a rendered `scope.json` declares: project
    IDs, shell-style globs over IDs, or project numbers.

    Raises ValueError on a list that isn't the shape the operator renders. Only
    a project target's check reads it (Exclusions.check_project), so a
    malformed list refuses every project target and leaves the cluster checks
    as they were.
    """
    if not isinstance(document, dict):
        raise ValueError("scope.json is not an object")
    exclude = document.get(EXCLUDE_KEY)
    if exclude is None:
        return ()
    if not isinstance(exclude, dict):
        raise ValueError("scope.json's exclude is not an object")
    entries = exclude.get(PROJECTS_KEY)
    if entries is None:
        return ()
    if not isinstance(entries, list) or not all(isinstance(e, str) and e for e in entries):
        raise ValueError("exclude.projects is not a list of non-empty strings")
    return tuple(entries)


def project_excluded(project: str, patterns: tuple[str, ...]) -> bool:
    """Whether an `exclude.projects` entry drops ``project``, by the gateway's
    rule (projectExcluded in a2a/gateway/profiles.go, after the reconcile's
    _excluded_by): an entry is an ID or a shell-style glob over IDs, matched
    case-sensitively; a project named by its number matches only an equal
    entry. A number entry against an ID is check_project's to decide."""
    if PROJECT_NUMBER.match(project):
        return project in patterns
    return any(fnmatch.fnmatchcase(project, pattern) for pattern in patterns)


def _parse_cluster_refs(entries: object, label: str) -> frozenset[tuple[str, str, str]]:
    """The `(project, location, cluster)` triples of a list the operator renders."""
    if not isinstance(entries, list):
        raise ValueError(f"{label} is not a list")
    triples = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"a {label} entry is not an object")
        parts = tuple(entry.get(key) for key in CLUSTER_REF_KEYS)
        if not all(isinstance(part, str) and NAME_PART.match(part) for part in parts):
            raise ValueError(f"a {label} entry lacks a valid projectId, location or clusterName")
        triples.add(parts)
    return frozenset(triples)


def _matches(triples: frozenset[tuple[str, str, str]], project: str, location: str, cluster: str) -> bool:
    """Whether a target is one of triples, an entry spelled by project number matching
    its location and name in any project."""
    return (project, location, cluster) in triples or any(
        PROJECT_NUMBER.match(p) and (l, c) == (location, cluster) for p, l, c in triples
    )


def _name_matches(triples: frozenset[tuple[str, str, str]], project: str, cluster: str) -> list[str]:
    """The locations of the triples a cluster named without its location could be:
    its name in its project, or in an entry spelled by project number."""
    return sorted(
        {l for p, l, c in triples if c == cluster and (p == project or PROJECT_NUMBER.match(p))}
    )


# Cloud Logging's resource label for a GKE cluster's name (the k8s_*,
# gke_cluster and gke_nodepool resource types carry it).
LOG_CLUSTER_LABEL = "resource.labels.cluster_name"
# The clause's parts: entries whose cluster label matches none of the names.
LOG_CLAUSE_NOT = "NOT "
LOG_REGEX_MATCH = "=~"
LOG_REGEX_OR = "|"
LOG_REGEX_OPEN = "^("
LOG_REGEX_CLOSE = ")$"
LOG_CLAUSE_AND = " AND "

# A node's own log entries have the resource type gce_instance, whose labels
# are the instance id, the project and the zone: no cluster name, so the clause
# on LOG_CLUSTER_LABEL keeps them. Its serial console entries name the
# instance in an entry label, and the audit entries about it name it in their
# resource name (also its boot disk, instance group and template, which carry
# the same start). A GKE node's instance name carries its cluster's name:
# gke-<cluster>-<pool>-<hash>-<4 chars>, gk3- on Autopilot. GKE shortens the
# cluster and pool parts of a long name. In the node names read on three
# projects (2026-12-01), a cluster part was cut only when cluster and pool
# together passed 32 characters, and never below 16 characters: a pool part is
# cut to 16 at most, and the cluster part keeps the rest. No GKE page states
# the rule. An entry that names a node by its instance id alone (Shielded VM
# integrity) has nothing to match, and stays in.
LOG_INSTANCE_NAME_LABEL = 'labels."compute.googleapis.com/resource_name"'
LOG_RESOURCE_NAME_FIELD = "protoPayload.resourceName"
NODE_NAME_START = "^gk[e3]-("
NODE_NAME_END = ")"
# The same names as the node's own resource in a resource name
# (projects/P/zones/Z/instances/NAME), its boot disk, its group and its
# template, and the cluster's firewall rules, addresses and forwarding rules,
# which GKE names gke-<cluster>- or gk3-<cluster>- too. Only those Compute
# collections: a managed component's resource elsewhere can be named
# gke-<word>, as gke-managed-filestorecsi is in a cluster's own audit entries.
NODE_SEGMENT_START = "/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-("
# A node name alone can't tell cluster `prod` with pool `eu-x` from cluster
# `prod-eu` with pool `x`, so excluding `prod` also matches every node of a
# cluster whose name starts with `prod-`. A longer name is matched on the
# characters every node name keeps, which can match a node of another cluster
# whose name starts with them. More than the exclusion, never less.
NODE_NAME_CLUSTER_CHARS = 16
# `gcloud logging read --freshness` adds its time bound only to a filter that
# does not hold this word, and the broker adds its clause to the caller's
# filter before gcloud reads it. A cluster or a profile namespace named with
# the word would so take the bound off every read. In a regex the last letter as a class of one
# matches the same names.
FILTER_TIME_WORD = "timestamp"
FILTER_TIME_WORD_SPELLED = "timestam[p]"
# A Compute Engine instance's name: a lowercase letter first, so an all-digit
# instance id is not one.
INSTANCE_NAME = re.compile(r"^[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?$")
# What follows a cluster name that GKE did not shorten.
NODE_NAME_SEPARATOR = "-"


def _node_prefix(cluster: str) -> str:
    """The start of every node name of `cluster` after `gke-` or `gk3-`."""
    if len(cluster) <= NODE_NAME_CLUSTER_CHARS:
        return cluster + NODE_NAME_SEPARATOR
    return cluster[:NODE_NAME_CLUSTER_CHARS]


def spelled(name: str) -> str:
    """A name as a regex that matches it and does not hold FILTER_TIME_WORD."""
    return name.replace(FILTER_TIME_WORD, FILTER_TIME_WORD_SPELLED)


def _node_prefixes(triples: frozenset[tuple[str, str, str]]) -> str:
    return LOG_REGEX_OR.join(sorted({spelled(_node_prefix(cluster)) for _, _, cluster in triples}))


def _node_name_regex(triples: frozenset[tuple[str, str, str]]) -> str:
    """An anchored regex that matches the instance name of every node of every
    cluster named by triples, in any project and location."""
    return f"{NODE_NAME_START}{_node_prefixes(triples)}{NODE_NAME_END}"


def _log_clause(triples: frozenset[tuple[str, str, str]]) -> str:
    """The Logging query clause that drops the entries of every cluster named
    by triples: one anchored regex on the cluster label, one on the instance
    name label of the cluster's nodes, whose own entries carry no cluster
    label, and one on the resource name of an audit entry about one of those
    nodes. Three terms however many clusters are excluded, since Cloud Logging
    refuses a filter with too many AND/OR terms ("Filter is too complex"). It
    matches names alone, so an excluded name's entries are dropped in any
    project and location: more than the exclusion, never less. The names are
    held to the GKE name grammar by _parse_cluster_refs, so they need no
    escaping in the regex or the quotes. An entry with neither label passes
    both terms, as a negated comparison on a missing field does."""
    names = sorted({spelled(cluster) for _, _, cluster in triples})
    cluster_term = (
        f'{LOG_CLAUSE_NOT}{LOG_CLUSTER_LABEL}{LOG_REGEX_MATCH}"{LOG_REGEX_OPEN}{LOG_REGEX_OR.join(names)}{LOG_REGEX_CLOSE}"'
    )
    node_term = f'{LOG_CLAUSE_NOT}{LOG_INSTANCE_NAME_LABEL}{LOG_REGEX_MATCH}"{_node_name_regex(triples)}"'
    audit_term = (
        f'{LOG_CLAUSE_NOT}{LOG_RESOURCE_NAME_FIELD}{LOG_REGEX_MATCH}'
        f'"{NODE_SEGMENT_START}{_node_prefixes(triples)}{NODE_NAME_END}"'
    )
    return f"{cluster_term}{LOG_CLAUSE_AND}{node_term}{LOG_CLAUSE_AND}{audit_term}"


class HoldState:
    """A parsed hold.json: every cluster, these clusters, and the operator's reason."""

    def __init__(self, held_all: bool = False, triples: frozenset = frozenset(), reason: str = ""):
        self.held_all = held_all
        self.triples = triples
        self.reason = reason

    def reason_suffix(self) -> str:
        return f": {self.reason}" if self.reason else ""


def parse_holds(document: object) -> HoldState:
    """The hold a rendered `hold.json` declares. `{}` holds nothing.

    Raises ValueError on a document that isn't the shape the operator renders,
    so a malformed hold refuses every cluster rather than none.
    """
    if not isinstance(document, dict):
        raise ValueError("hold.json is not an object")
    held_all = document.get(HOLD_ALL_KEY, False)
    if not isinstance(held_all, bool):
        raise ValueError("hold.json's all is not a boolean")
    reason = document.get(HOLD_REASON_KEY, "")
    if not isinstance(reason, str):
        raise ValueError("hold.json's reason is not a string")
    entries = document.get(CLUSTERS_KEY)
    triples = frozenset() if entries is None else _parse_cluster_refs(entries, "hold.clusters")
    reason = "".join(ch for ch in reason if ch.isprintable()).strip()[:HOLD_REASON_MAX_LENGTH]
    return HoldState(held_all, triples, reason)


class Holds:
    """The broker's view of spec.hold, re-read when the file changes.

    The same identity check as Exclusions: the ConfigMap directory mount swaps
    the file in place, and the parse is redone only when it moves. Fail-closed
    on a configured file it can't read or parse; an unset variable holds nothing.
    """

    def __init__(self, path: Callable[[], str] = lambda: os.getenv(HOLD_FILE_ENV, "")):
        self._path = path
        self._lock = threading.Lock()
        self._seen: tuple | None = None
        self._state = HoldState()
        self._error: str | None = None

    def _load(self) -> tuple[HoldState, str | None]:
        path = self._path()
        if not path:
            return HoldState(), None
        try:
            stat = os.stat(path)
        except OSError:
            return HoldState(), "the install's hold file can't be read"
        identity = (path, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        with self._lock:
            if identity != self._seen:
                try:
                    with open(path, encoding="utf-8") as stream:
                        self._state, self._error = parse_holds(json.load(stream)), None
                except (OSError, ValueError):
                    self._state, self._error = HoldState(), "the install's hold file can't be parsed"
                self._seen = identity
            return self._state, self._error

    def check_unnamed(self) -> None:
        """Raise HeldCluster for a call that reaches a cluster this broker can't name."""
        state, error = self._load()
        if error is not None:
            raise HeldCluster(RULE_HOLD_UNREADABLE, f"{error}, so the broker reaches no cluster until it can")
        if state.held_all:
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                f"every cluster is on hold (spec.hold.all){state.reason_suffix()}. {HOLD_STOP_NOTICE}",
            )
        if state.triples:
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                "this install holds clusters, and this call doesn't name its cluster by"
                " projects/<project>/locations/<location>/clusters/<cluster>; name it that way",
            )

    def check_all(self) -> None:
        """Raise HeldCluster when every cluster is on hold, or the hold file
        can't be read: a project target's task (#6667) is refused then, and
        only then, since a hold on some clusters leaves their metadata
        readable."""
        state, error = self._load()
        if error is not None:
            raise HeldCluster(
                RULE_HOLD_UNREADABLE,
                f"{error}, so the broker can't tell whether every cluster is on hold and runs no project task until it can",
            )
        if state.held_all:
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                f"every cluster is on hold (spec.hold.all){state.reason_suffix()}. {HOLD_STOP_NOTICE}",
            )

    def check(self, project: str, location: str, cluster: str) -> None:
        """Raise HeldCluster when an operator's hold pauses this cluster."""
        state, error = self._load()
        if error is not None:
            raise HeldCluster(
                RULE_HOLD_UNREADABLE,
                f"{error}, so the broker can't tell whether this cluster is on hold"
                " and reaches no cluster until it can",
            )
        if state.held_all:
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                f"every cluster is on hold (spec.hold.all){state.reason_suffix()}. {HOLD_STOP_NOTICE}",
            )
        if _matches(state.triples, project, location, cluster):
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                f"cluster {cluster} ({project}, {location}) is on hold (spec.hold)"
                f"{state.reason_suffix()}. {HOLD_STOP_NOTICE}",
            )
        if state.triples and PROJECT_NUMBER.match(project):
            raise HeldCluster(
                RULE_HELD_CLUSTER,
                f"project {project} is named by its number while this install holds"
                " clusters by project ID; name the project by its ID",
            )


class Exclusions:
    """The broker's view of the excluded clusters, re-read when the file changes.

    The mount is a ConfigMap directory, so an edit lands in place; the file's
    identity (inode, size, mtime) is checked on every call and the parse is
    redone only when it moves. Each check also consults the holds (Holds), so a
    caller of check or check_unnamed refuses a held cluster too, unless it passes
    include_holds=False, as the metadata reads do.
    """

    def __init__(
        self,
        path: Callable[[], str] = lambda: os.getenv(SCOPE_FILE_ENV, ""),
        holds: "Holds | None" = None,
    ):
        self._path = path
        self.holds = holds if holds is not None else Holds()
        self._lock = threading.Lock()
        self._seen: tuple | None = None
        self._triples: frozenset[tuple[str, str, str]] = frozenset()
        self._error: str | None = None
        self._projects: tuple[str, ...] = ()
        self._projects_error: str | None = None

    def _load(self) -> tuple[frozenset[tuple[str, str, str]], str | None]:
        triples, error, _, _ = self._load_all()
        return triples, error

    def _load_all(self) -> tuple[frozenset[tuple[str, str, str]], str | None, tuple[str, ...], str | None]:
        """The excluded clusters and their error, and the `exclude.projects`
        entries and theirs, from one read of the file."""
        path = self._path()
        if not path:
            return frozenset(), None, (), None
        try:
            stat = os.stat(path)
        except OSError:
            unreadable = "the install's scope file can't be read"
            return frozenset(), unreadable, (), unreadable
        identity = (path, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        with self._lock:
            if identity != self._seen:
                document = None
                try:
                    with open(path, encoding="utf-8") as stream:
                        document = json.load(stream)
                    self._triples, self._error = parse_exclusions(document), None
                except (OSError, ValueError):
                    # json.JSONDecodeError and UnicodeDecodeError are ValueErrors.
                    self._triples, self._error = frozenset(), "the install's scope file can't be parsed"
                try:
                    self._projects, self._projects_error = parse_project_exclusions(document), None
                except ValueError:
                    self._projects, self._projects_error = (), "the install's scope file can't be parsed"
                self._seen = identity
            return self._triples, self._error, self._projects, self._projects_error

    def check_unnamed(self, include_holds: bool = True) -> None:
        """Raise ExcludedCluster for a call that reaches a cluster this broker can't name.

        Nothing is refused on an install that excludes no cluster; with one, a
        call that might be the excluded cluster is refused.
        """
        triples, error = self._load()
        if error is not None:
            raise ExcludedCluster(RULE_EXCLUDE_UNREADABLE, f"{error}, so the broker reaches no cluster until it can")
        if triples:
            raise ExcludedCluster(
                RULE_EXCLUDED_CLUSTER,
                "this install excludes clusters, and this call doesn't name its cluster by"
                " projects/<project>/locations/<location>/clusters/<cluster>; name it that way",
            )
        if include_holds:
            self.holds.check_unnamed()

    def check(self, project: str, location: str, cluster: str, include_holds: bool = True) -> None:
        """Raise ExcludedCluster when the broker must not reach this cluster.

        include_holds=False checks the exclusions alone: a GCP metadata read
        (cluster_metadata_scope) is held to spec.scope.exclude.clusters, while
        a hold pauses the agents' reach into the cluster and leaves its
        metadata readable."""
        triples, error = self._load()
        if error is not None:
            raise ExcludedCluster(
                RULE_EXCLUDE_UNREADABLE,
                f"{error}, so the broker can't tell whether this cluster is excluded"
                " and reaches no cluster until it can",
            )
        if _matches(triples, project, location, cluster):
            raise ExcludedCluster(
                RULE_EXCLUDED_CLUSTER,
                f"cluster {cluster} ({project}, {location}) is excluded by this install's"
                " spec.scope.exclude.clusters; the agents don't reach its Kubernetes API",
            )
        if triples and PROJECT_NUMBER.match(project):
            raise ExcludedCluster(
                RULE_EXCLUDED_CLUSTER,
                f"project {project} is named by its number while this install excludes"
                " clusters by project ID; name the project by its ID",
            )
        if include_holds:
            self.holds.check(project, location, cluster)

    def check_project(self, project: str, management: str) -> None:
        """Raise ExcludedCluster when a project target's task must not run (#6667,
        docs/designs/profile-reads-with-no-cluster.md row 8).

        The project is refused when an `exclude.projects` entry matches it by
        the gateway's rule (project_excluded). The management project, when the
        broker knows it, is never excluded that way. A number entry can't be
        tied to an ID without the resolved set, so while one is declared every
        project task but the management project's is refused. A project named
        by its number is refused while anything is excluded, as for a cluster
        target. A hold on every cluster refuses the task; a hold on some
        clusters leaves their metadata readable, so it doesn't. A scope or hold
        file the broker can't read refuses the task.
        """
        triples, error, patterns, projects_error = self._load_all()
        if error is not None or projects_error is not None:
            raise ExcludedCluster(
                RULE_EXCLUDE_UNREADABLE,
                f"{error or projects_error}, so the broker can't tell whether project {project} is excluded"
                " and runs no project task until it can",
            )
        if PROJECT_NUMBER.match(project) and (triples or patterns):
            raise ExcludedCluster(
                RULE_EXCLUDED_CLUSTER,
                f"project {project} is named by its number while this install excludes"
                " by project ID; name the project by its ID",
            )
        if not management or project != management:
            if project_excluded(project, patterns):
                raise ExcludedCluster(
                    RULE_EXCLUDED_CLUSTER,
                    f"project {project} is excluded by this install's spec.scope.exclude.projects;"
                    " a task doesn't read it",
                )
            if any(PROJECT_NUMBER.match(pattern) for pattern in patterns):
                raise ExcludedCluster(
                    RULE_EXCLUDED_CLUSTER,
                    f"this install excludes a project by its number, which the broker can't tie to"
                    f" project {project}, so it runs a project task only for the management project",
                )
        self.holds.check_all()

    def check_name(self, project: str, cluster: str) -> None:
        """Raise ExcludedCluster when a cluster named without its location (a
        metadata read that leaves the location to gcloud's defaults) could be an
        excluded one: any excluded cluster of that name in that project, whatever
        its location. Holds aren't consulted (check's include_holds)."""
        triples, error = self._load()
        if error is not None:
            self.check(project, "", cluster, include_holds=False)
        for location in _name_matches(triples, project, cluster):
            self.check(project, location, cluster, include_holds=False)
        if triples and PROJECT_NUMBER.match(project):
            self.check(project, "", cluster, include_holds=False)

    def log_exclusion_clause(self) -> str | None:
        """A Cloud Logging query clause that drops every excluded cluster's
        entries, to AND onto a `logging read` filter; None when nothing is
        excluded. Holds aren't consulted (check's include_holds). A scope file
        the broker can't read refuses the read."""
        triples, error = self._load()
        if error is not None:
            raise ExcludedCluster(
                RULE_EXCLUDE_UNREADABLE,
                f"{error}, so the broker can't tell which clusters' logs to leave out and reads none until it can",
            )
        if not triples:
            return None
        return _log_clause(triples)

    def node_name_pattern(self) -> str | None:
        """An anchored regex that matches the instance name of every node of an
        excluded cluster; None when nothing is excluded. A scope file the
        broker can't read refuses the read, as for log_exclusion_clause."""
        triples, error = self._load()
        if error is not None:
            raise ExcludedCluster(
                RULE_EXCLUDE_UNREADABLE,
                f"{error}, so the broker can't tell which instances are an excluded cluster's nodes",
            )
        if not triples:
            return None
        return _node_name_regex(triples)

    def excluded_names_pattern(self) -> str | None:
        """An anchored regex alternation of the excluded clusters' names, for a
        gcloud `--filter` that drops them from a project-wide listing; None when
        nothing is excluded. The names are held to NAME_PART when the scope file
        is parsed (a file with any other name is refused whole), so no regex
        metacharacter can reach the pattern. A scope file the broker can't read
        refuses the listing."""
        triples, error = self._load()
        if error is not None:
            raise ExcludedCluster(
                RULE_EXCLUDE_UNREADABLE,
                f"{error}, so the broker can't tell which clusters to leave out of the listing and lists none until it can",
            )
        if not triples:
            return None
        return LOG_REGEX_OPEN + LOG_REGEX_OR.join(sorted({c for _, _, c in triples})) + LOG_REGEX_CLOSE

"""cluster_set.py: the merges' reader of the scope's cluster set (#10284 step 4).

A split fleet audit's merge can only judge a check that wants every cluster of
a project (an orphaned load balancer, an idle address, a reservation no
cluster consumes) when it knows the project's whole cluster set for the run.
The gateway attaches that set to the parent's message as the scopeClusterSet
part (a2a/lib ScopeClusterSet, #10396), and the worker writes it to the file
named by KA_SCOPE_CLUSTER_SET_FILE. This module reads that file and answers,
per project, whether the set is complete and whether the parent collected a
valid record from every listed cluster.

Only the worker-written file counts: `load` takes a path (the collector's
--cluster-set) and reads it only when it is the path the environment names,
so a typed list or any other file is ignored. The file is held to the same
shape checks as the Go validator (validateScopeClusterSet), and anything else
reads as no set. Standard library only; it never raises on bad input.

The pattern each merge follows:

    cs = cluster_set.load(args.cluster_set)
    if cs is None:      # every cluster-set check unevaluated, REASON_NO_SET
        ...
    ok, why = cs.covers(project, collected)   # else unevaluated with `why`
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ENV_VAR = "KA_SCOPE_CLUSTER_SET_FILE"

# The Go lib's bounds (ScopeClusterSetMaxBytes, ScopeClusterSetMaxClusters).
MAX_BYTES = 256 * 1024
MAX_CLUSTERS = 1024

# Fixed reason texts for checks_unevaluated, shared so the merges word them the same.
REASON_NO_SET = "no confirmed cluster set for this run (#10284)"
REASON_NOT_LISTED = "the scope's cluster list doesn't include this project"
REASON_NOT_CARRIED = "this project didn't fit the cluster set's cap"
REASON_INCOMPLETE = "this project's cluster listing is incomplete"
REASON_STALE = "this project's cluster listing is older than this check allows"
REASON_NOT_DELEGATED = "not every listed cluster of this project returned a record"
REASON_TOO_NEW = "created after the cluster list was read, so too new to judge against it"

# An entry's `at`: the publisher's SNAPSHOT_TIME_FORMAT, %Y-%m-%dT%H:%M:%SZ
# (Go's ScopeClusterSetTimeFormat, "2006-01-02T15:04:05Z"), exactly.
_AT_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z")

# RFC 3339 as GCE returns it (2026-12-18T02:00:00.123-08:00), or the set's Z form.
_RFC3339_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:([Zz])|([+-])(\d{2}):(\d{2}))"
)


def _dns1123_label(s: object) -> bool:
    """Go's validDNS1123Label: 1 to 63 of [a-z0-9-], no dash first or last."""
    if not isinstance(s, str) or not 0 < len(s) <= 63 or s[0] == "-" or s[-1] == "-":
        return False
    return all("a" <= c <= "z" or "0" <= c <= "9" or c == "-" for c in s)


def _parse_at(at: str) -> datetime | None:
    m = _AT_RE.fullmatch(at)
    if not m:
        return None
    try:
        return datetime(*(int(g) for g in m.groups()), tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_rfc3339(s: object) -> datetime | None:
    if not isinstance(s, str):
        return None
    m = _RFC3339_RE.fullmatch(s)
    if not m:
        return None
    year, month, day, hour, minute, second, frac, z, sign, oh, om = m.groups()
    try:
        # Fractions past microseconds are truncated: that can only move a time
        # earlier by under a microsecond, never across a whole-second `at`.
        micro = int((frac or "0")[:6].ljust(6, "0"))
        offset = timedelta(0) if z else (1 if sign == "+" else -1) * timedelta(hours=int(oh), minutes=int(om))
        tz = timezone(offset)
        return datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), micro, tzinfo=tz)
    except ValueError:
        return None


@dataclass(frozen=True)
class ProjectStatus:
    complete: bool
    clusters: frozenset[tuple[str, str]]  # (location, name)
    at: str | None
    reason: str  # "" when complete; else a fixed REASON_* text


@dataclass(frozen=True)
class _Entry:
    at: str | None
    complete: bool
    clusters: frozenset[tuple[str, str]]


class ClusterSet:
    """A validated scopeClusterSet. Build one with `load`."""

    def __init__(self, *, unknown: bool, projects: Mapping[str, _Entry], not_carried: frozenset[str]):
        self._unknown = unknown
        self._projects = dict(projects)
        self._not_carried = not_carried

    def status(self, project: str, *, now: datetime | None = None, max_age: timedelta | None = None) -> ProjectStatus:
        """complete only when the set lists the project with complete true (and,
        when max_age is given, its `at` is no older than now - max_age).
        Not complete, with its REASON_*: the whole set unknown (REASON_NO_SET),
        on notCarried, absent (REASON_NOT_LISTED), complete false, or older
        than max_age (REASON_STALE). max_age None adds no bound beyond the
        gateway's own freshness guarantee."""
        e = self._projects.get(project)
        clusters = e.clusters if e else frozenset()
        at = e.at if e else None
        if self._unknown:
            return ProjectStatus(False, clusters, at, REASON_NO_SET)
        if project in self._not_carried:
            return ProjectStatus(False, frozenset(), None, REASON_NOT_CARRIED)
        if e is None:
            return ProjectStatus(False, frozenset(), None, REASON_NOT_LISTED)
        if not e.complete:
            return ProjectStatus(False, clusters, at, REASON_INCOMPLETE)
        if max_age is not None:
            if now is None:
                now = datetime.now(timezone.utc)
            elif now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            if _parse_at(at) < now - max_age:
                return ProjectStatus(False, clusters, at, REASON_STALE)
        return ProjectStatus(True, clusters, at, "")

    def covers(
        self,
        project: str,
        collected: Iterable[tuple[str, str]],
        *,
        now: datetime | None = None,
        max_age: timedelta | None = None,
    ) -> tuple[bool, str]:
        """True only when status(project) is complete and every listed cluster
        is in `collected`: the (location, name) of each cluster whose record
        is valid and was collected (a gate-failed, refused or entry-less
        record doesn't count). Collected clusters the list doesn't name are
        allowed: they only add evidence. Otherwise False and the reason: the
        status's REASON_* (REASON_NOT_LISTED for an absent project), or
        REASON_NOT_DELEGATED followed by "(N of M missing)"."""
        st = self.status(project, now=now, max_age=max_age)
        if not st.complete:
            return False, st.reason
        have = {tuple(c) for c in collected}
        missing = len(st.clusters - have)
        if missing:
            return False, f"{REASON_NOT_DELEGATED} ({missing} of {len(st.clusters)} missing)"
        return True, ""

    def covers_all(
        self,
        collected_by_project: Mapping[str, Iterable[tuple[str, str]]],
        *,
        projects: Iterable[str],
        now: datetime | None = None,
        max_age: timedelta | None = None,
    ) -> tuple[bool, str]:
        """covers() for every project, for the fleet-wide checks: True only
        when each is covered. Otherwise False and "{project}: {reason}" for the
        first failing project in sorted order. A project missing from
        collected_by_project has nothing collected."""
        for project in sorted(set(projects)):
            ok, why = self.covers(project, collected_by_project.get(project, ()), now=now, max_age=max_age)
            if not ok:
                return False, f"{project}: {why}"
        return True, ""

    def locations_named(self, project: str, name: str) -> frozenset[str]:
        """The locations of the listed clusters of `project` named `name`.
        Empty when the project is absent or not complete: a resource can only
        be attributed against a complete list."""
        st = self.status(project)
        if not st.complete:
            return frozenset()
        return frozenset(loc for loc, n in st.clusters if n == name)

    def judgeable(self, project: str, created: str) -> bool:
        """The creation-time rule (#10284 option C): a resource is judged
        against the list only when created strictly before the project's `at`.
        `created` is RFC 3339, with fractional seconds and any offset as GCE
        returns it, or the set's own Z form; the two compare in UTC. False
        when `created` doesn't parse or the project has no `at`."""
        e = self._projects.get(project)
        if e is None or e.at is None:
            return False
        t = _parse_rfc3339(created)
        return t is not None and t < _parse_at(e.at)


def add_argument(parser: argparse.ArgumentParser) -> None:
    """Adds --cluster-set PATH (default: unset)."""
    parser.add_argument(
        "--cluster-set",
        metavar="PATH",
        default=None,
        help=f"the scope's cluster set file; read only when it is ${ENV_VAR}, the file the worker writes (#10284)",
    )


def load(path: str | None, *, environ: Mapping[str, str] = os.environ) -> ClusterSet | None:
    """The set at path, or None.
    None when: path is unset; path != environ[ENV_VAR] (only the worker-written
    file counts, so a typed list or another file is ignored); the file is
    unreadable, over 256 KiB, not JSON, or fails the same shape checks as the
    Go validator (DNS-1123 names, unique projects in increasing order, no
    duplicate cluster in a project, `at` exactly %Y-%m-%dT%H:%M:%SZ,
    `complete`/clusters need `at`, notCarried valid, unique and disjoint, at
    most 1024 clusters). Never raises."""
    try:
        if not isinstance(path, str) or not path or path != environ.get(ENV_VAR):
            return None
        with open(path, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        return _validated(json.loads(raw.decode("utf-8"), parse_constant=_not_json))
    except Exception:  # noqa: BLE001 - any failure reads as no set
        return None


def _not_json(token: str) -> object:
    """NaN and Infinity, which Python's json reads and Go's (and JSON) don't."""
    raise ValueError(f"{token} is not JSON")


def _validated(doc: object) -> ClusterSet | None:
    """doc as a ClusterSet when it passes the Go validator's checks (and the
    Go reader's: a projects list, and a clusters list on each entry)."""
    if not isinstance(doc, dict):
        return None
    unknown = doc.get("unknown")
    if unknown is None:
        unknown = False
    if not isinstance(unknown, bool):
        return None
    entries = doc.get("projects")
    if not isinstance(entries, list):
        return None
    projects: dict[str, _Entry] = {}
    previous = None
    total = 0
    for p in entries:
        if not isinstance(p, dict):
            return None
        name = p.get("project")
        if not _dns1123_label(name) or name in projects:
            return None
        if previous is not None and name < previous:
            return None
        previous = name
        at = p.get("at")
        if at is None or at == "":
            at = None
        elif not isinstance(at, str) or _parse_at(at) is None:
            return None
        complete = p.get("complete")
        if complete is None:
            complete = False
        if not isinstance(complete, bool):
            return None
        clusters = p.get("clusters")
        if not isinstance(clusters, list):
            return None
        if at is None and (complete or clusters):
            return None
        total += len(clusters)
        if total > MAX_CLUSTERS:
            return None
        seen: set[tuple[str, str]] = set()
        for c in clusters:
            if not isinstance(c, list) or len(c) != 2 or not _dns1123_label(c[0]) or not _dns1123_label(c[1]):
                return None
            pair = (c[0], c[1])
            if pair in seen:
                return None
            seen.add(pair)
        projects[name] = _Entry(at=at, complete=complete, clusters=frozenset(seen))
    not_carried = doc.get("notCarried")
    if not_carried is None:
        not_carried = []
    if not isinstance(not_carried, list):
        return None
    left_out: set[str] = set()
    for name in not_carried:
        if not _dns1123_label(name) or name in left_out or name in projects:
            return None
        left_out.add(name)
    return ClusterSet(unknown=unknown, projects=projects, not_carried=frozenset(left_out))

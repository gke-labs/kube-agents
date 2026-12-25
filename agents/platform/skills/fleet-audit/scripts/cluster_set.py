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
--cluster-set) and reads it only when it is the absolute path the environment
names, so a typed list or any other file is ignored. The file is held to the
same shape checks as the Go validator (validateScopeClusterSet), and anything
else reads as no set. Standard library only; it never raises on bad input.

That env-path check guards against accidents (a typed list, a wrong file),
not integrity. The merge runs in the agent's own shell as the same user, so
the agent can set KA_SCOPE_CLUSTER_SET_FILE itself, and no owner or mode
check on the file can tell the worker's file from the agent's. A forged set
could turn unevaluated checks into evaluated ones; but the same agent could
equally fabricate the merge's manifest, so this adds no power beyond that.
#10400's threat scope applies.

The pattern each merge follows:

    cs = cluster_set.load(args.cluster_set)
    if cs is None:      # every cluster-set check unevaluated, REASON_NO_SET
        ...
    ok, why = cs.covers(project, collected)   # else unevaluated with `why`

A project whose clusters the install's exclude.clusters dropped is not
complete by default (REASON_EXCLUDED): its project-level objects may belong
to an excluded cluster. Nor is any project of a set without the
`excludedNamed` marker (REASON_EXCLUSIONS_UNKNOWN): an older gateway names no
exclusions, and an older worker re-marshals the set without them, so its
silence isn't "none". A merge whose sweep drops the same clusters passes
excluded_ok=True to status, covers, covers_all, locations_named and judgeable,
and the marker doesn't matter to it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ENV_VAR = "KA_SCOPE_CLUSTER_SET_FILE"

# The Go lib's bounds (ScopeClusterSetMaxBytes, ScopeClusterSetMaxClusters,
# ScopeClusterSetMaxExcluded).
MAX_BYTES = 256 * 1024
MAX_CLUSTERS = 1024
MAX_EXCLUDED = MAX_CLUSTERS

# Fixed reason texts for checks_unevaluated, shared so the merges word them the same.
REASON_NO_SET = "no confirmed cluster set for this run (#10284)"
REASON_NOT_LISTED = "the scope's cluster list doesn't include this project"
REASON_NOT_CARRIED = "this project didn't fit the cluster set's cap"
REASON_INCOMPLETE = "this project's cluster listing is incomplete"
REASON_STALE = "this project's cluster listing is older than this check allows"
# `{cluster}` is the smallest excluded cluster, as location/name.
REASON_EXCLUDED = "{cluster} is excluded from the scope, so this project's clusters aren't all here"
REASON_EXCLUSIONS_UNKNOWN = (
    "the cluster set doesn't say which of this project's clusters the scope excludes (an older gateway or worker wrote it)"
)
# An `at` this far past the caller's `now` reads as stale: a publisher clock
# ahead of ours can't make a listing look fresher than it is.
CLOCK_SKEW_ALLOWANCE = timedelta(minutes=5)

REASON_NO_PROJECTS = "no projects to judge the fleet over"
REASON_NOT_DELEGATED = "not every listed cluster of this project returned a record"
REASON_TOO_NEW = "created after the cluster list was read, so too new to judge against it"

# An entry's `at`: the publisher's SNAPSHOT_TIME_FORMAT, %Y-%m-%dT%H:%M:%SZ
# (Go's ScopeClusterSetTimeFormat, "2006-01-02T15:04:05Z"), exactly.
_AT_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z")

# Both patterns take ASCII digits only: Python's \d and int() also take other
# scripts' digits, which Go's parsers don't.

# The only keys the gateway writes. Go matches keys case-insensitively (with
# Unicode folding, the last match winning), so a variant spelling could read
# one way there and another here: any other key refuses the set.
_SET_KEYS = frozenset({"projects", "notCarried", "unknown", "excludedNamed"})
_ENTRY_KEYS = frozenset({"project", "at", "complete", "clusters", "excluded"})

# RFC 3339 as GCE returns it (2026-12-18T02:00:00.123-08:00), or the set's Z form.
_RFC3339_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(?:([Zz])|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))"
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


def _require_aware(now: datetime | None) -> None:
    """A naive `now` is a caller bug, refused before any early return."""
    if now is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise TypeError("now must be timezone-aware")


def _parse_rfc3339(s: object) -> datetime | None:
    if not isinstance(s, str):
        return None
    m = _RFC3339_RE.fullmatch(s)
    if not m:
        return None
    year, month, day, hour, minute, second, _frac, z, sign, oh, om = m.groups()
    try:
        # Fractions are matched and dropped: that moves a time earlier by under
        # a second, never across the whole-second `at` it is compared with.
        offset = timedelta(0) if z else (1 if sign == "+" else -1) * timedelta(hours=int(oh), minutes=int(om))
        tz = timezone(offset)
        return datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=tz)
    except ValueError:
        return None


def _after(t: datetime, now: datetime, allowance: timedelta) -> bool:
    """t later than now + allowance; a sum past the calendar is no bound."""
    try:
        return t > now + allowance
    except OverflowError:
        return False


def _pairs(collected: Iterable[Sequence[str]]) -> frozenset[tuple[str, str]]:
    """collected as (location, name) tuples; TypeError for anything but
    2-sequences of str (a string, None, a 3-tuple, a set)."""
    out = set()
    for c in collected:
        if isinstance(c, (str, bytes)) or not isinstance(c, Sequence) or len(c) != 2:
            raise TypeError(f"collected cluster {c!r} is not a (location, name) pair")
        if not isinstance(c[0], str) or not isinstance(c[1], str):
            raise TypeError(f"collected cluster {c!r} is not a pair of strings")
        out.add((c[0], c[1]))
    return frozenset(out)


@dataclass(frozen=True)
class ProjectStatus:
    complete: bool
    clusters: frozenset[tuple[str, str]]  # (location, name)
    at: str | None
    reason: str  # "" when complete; else a REASON_* text
    # The clusters exclude.clusters dropped from the project's listing,
    # (location, name); empty for a set from a gateway that names none.
    excluded: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class _Entry:
    at: str | None
    complete: bool
    clusters: frozenset[tuple[str, str]]
    excluded: frozenset[tuple[str, str]] = frozenset()


class ClusterSet:
    """A validated scopeClusterSet. Build one with `load`."""

    def __init__(
        self,
        *,
        unknown: bool,
        projects: Mapping[str, _Entry],
        not_carried: frozenset[str],
        excluded_named: bool = False,
    ):
        self._unknown = unknown
        # The gateway's `excludedNamed`: each entry's excluded pairs are all
        # of them. Without it, an entry's lack of them says nothing.
        self._excluded_named = excluded_named
        self._projects = dict(projects)
        self._not_carried = not_carried

    @property
    def projects(self) -> frozenset[str]:
        """Every project the set names: each listed one, complete or not, and
        each on notCarried. Read-only. A fleet-wide caller refuses a run that
        leaves any of them out, since covers_all judges only the projects it
        is given."""
        return frozenset(self._projects) | self._not_carried

    @property
    def excluded_named(self) -> bool:
        """The set's `excludedNamed` marker: True when it names every
        project's excluded clusters, so a project without any has none.
        Read-only. Without it, an older gateway or worker may have dropped
        them, and a caller weighing them itself must refuse the set."""
        return self._excluded_named

    def _marshalled_size(self) -> int:
        """The set's size as Go's json.Marshal writes it: compact, `complete`
        on every entry, `at` only when set, `unknown`, `excludedNamed`,
        `excluded` and `notCarried` only when true or non-empty. Names are DNS-1123 and `at` is ASCII, so
        nothing needs Go's HTML escaping."""
        doc: dict[str, object] = {}
        if self._unknown:
            doc["unknown"] = True
        if self._excluded_named:
            doc["excludedNamed"] = True
        entries = []
        for name, e in self._projects.items():
            entry: dict[str, object] = {"project": name}
            if e.at is not None:
                entry["at"] = e.at
            entry["complete"] = e.complete
            entry["clusters"] = [list(c) for c in e.clusters]
            if e.excluded:
                entry["excluded"] = [list(c) for c in e.excluded]
            entries.append(entry)
        doc["projects"] = entries
        if self._not_carried:
            doc["notCarried"] = list(self._not_carried)
        return len(json.dumps(doc, separators=(",", ":")))

    def status(
        self,
        project: str,
        *,
        now: datetime | None = None,
        max_age: timedelta | None = None,
        excluded_ok: bool = False,
    ) -> ProjectStatus:
        """complete only when the set lists the project with complete true (and,
        when max_age is given, its `at` is no older than now - max_age; and,
        when now is given, its `at` is no later than now +
        CLOCK_SKEW_ALLOWANCE).
        Not complete, with its REASON_*: the whole set unknown (REASON_NO_SET),
        on notCarried, absent (REASON_NOT_LISTED), complete false, or older
        than max_age or too far in the future (REASON_STALE), or otherwise
        complete but, with excluded_ok False, from a set without the
        `excludedNamed` marker (REASON_EXCLUSIONS_UNKNOWN) or with clusters
        exclude.clusters dropped (`excluded`; REASON_EXCLUDED, naming the
        smallest): a caller that judges objects any cluster of the project
        may own can't tell an excluded cluster's from an orphan. A caller
        whose own run drops the same clusters passes excluded_ok=True, and
        the marker doesn't matter to it. max_age None
        adds no bound beyond the gateway's own freshness guarantee; a bound
        that overflows the calendar (timedelta.max, say) is no bound. A naive
        `now` is a caller bug: TypeError."""
        _require_aware(now)
        e = self._projects.get(project)
        clusters = e.clusters if e else frozenset()
        excluded = e.excluded if e else frozenset()
        at = e.at if e else None
        if self._unknown:
            return ProjectStatus(False, clusters, at, REASON_NO_SET, excluded)
        if project in self._not_carried:
            return ProjectStatus(False, frozenset(), None, REASON_NOT_CARRIED)
        if e is None:
            return ProjectStatus(False, frozenset(), None, REASON_NOT_LISTED)
        if not e.complete:
            return ProjectStatus(False, clusters, at, REASON_INCOMPLETE, excluded)
        listed = _parse_at(at)
        if now is not None and _after(listed, now, CLOCK_SKEW_ALLOWANCE):
            return ProjectStatus(False, clusters, at, REASON_STALE, excluded)
        if max_age is not None:
            if now is None:
                now = datetime.now(timezone.utc)
            try:
                stale = listed < now - max_age
            except OverflowError:
                stale = False
            if stale:
                return ProjectStatus(False, clusters, at, REASON_STALE, excluded)
        if not excluded_ok and not self._excluded_named:
            return ProjectStatus(False, clusters, at, REASON_EXCLUSIONS_UNKNOWN, excluded)
        if excluded and not excluded_ok:
            location, name = min(excluded)
            return ProjectStatus(False, clusters, at, REASON_EXCLUDED.format(cluster=f"{location}/{name}"), excluded)
        return ProjectStatus(True, clusters, at, "", excluded)

    def covers(
        self,
        project: str,
        collected: Iterable[tuple[str, str]],
        *,
        now: datetime | None = None,
        max_age: timedelta | None = None,
        excluded_ok: bool = False,
    ) -> tuple[bool, str]:
        """True only when status(project, excluded_ok=excluded_ok) is complete and every listed cluster
        is in `collected`: the (location, name) of each cluster whose record
        is valid (collected, or out of scope where the check leaves such a
        cluster out; a gate-failed, refused or entry-less record doesn't
        count), each a 2-sequence of str; anything else is a
        caller bug: TypeError. Collected clusters the list doesn't name are
        allowed: they only add evidence. Otherwise False and the reason: the
        status's REASON_* (REASON_NOT_LISTED for an absent project), or
        REASON_NOT_DELEGATED followed by "(N of M missing)"."""
        have = _pairs(collected)
        st = self.status(project, now=now, max_age=max_age, excluded_ok=excluded_ok)
        if not st.complete:
            return False, st.reason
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
        excluded_ok: bool = False,
    ) -> tuple[bool, str]:
        """covers() for every project (excluded_ok passed through), for the
        fleet-wide checks: True only
        when the set is known, carries every project the scope admits (none
        on notCarried), `projects` is not empty, and each is covered.
        Otherwise False and the reason: REASON_NO_SET for an unknown set,
        REASON_NO_PROJECTS for no projects, or "{project}: {reason}" for the
        first notCarried project, else the first failing project, in sorted
        order. A project missing from collected_by_project has nothing
        collected. A malformed collected entry raises TypeError, as in covers().
        """
        _require_aware(now)
        wanted = sorted(set(projects))
        collected = {p: _pairs(collected_by_project.get(p, ())) for p in wanted}
        if self._unknown:
            return False, REASON_NO_SET
        if not wanted:
            return False, REASON_NO_PROJECTS
        if self._not_carried:
            return False, f"{min(self._not_carried)}: {REASON_NOT_CARRIED}"
        for project in wanted:
            ok, why = self.covers(project, collected[project], now=now, max_age=max_age, excluded_ok=excluded_ok)
            if not ok:
                return False, f"{project}: {why}"
        return True, ""

    def locations_named(self, project: str, name: str, *, excluded_ok: bool = False) -> frozenset[str]:
        """The locations of the listed clusters of `project` named `name`.
        Empty when the project is absent or not complete (status(project,
        excluded_ok=excluded_ok)): a resource can only be attributed against
        a complete list."""
        st = self.status(project, excluded_ok=excluded_ok)
        if not st.complete:
            return frozenset()
        return frozenset(loc for loc, n in st.clusters if n == name)

    def judgeable(self, project: str, created: str, *, now: datetime | None = None, excluded_ok: bool = False) -> bool:
        """The creation-time rule (#10284 option C): a resource is judged
        against the list only when created strictly before the project's `at`.
        `created` is RFC 3339, with fractional seconds and any offset as GCE
        returns it, or the set's own Z form; the two compare in UTC. False
        unless the set is known and status(project, now=now,
        excluded_ok=excluded_ok) is complete (so,
        with `now`, False when the project's `at` is past now +
        CLOCK_SKEW_ALLOWANCE), and False when `created` doesn't parse."""
        st = self.status(project, now=now, excluded_ok=excluded_ok)
        if not st.complete:
            return False
        e = self._projects[project]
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
    None when: path is unset or relative; path != environ[ENV_VAR] (only the
    worker-written file counts, so a typed list or another file is ignored:
    a guard against accidents, not integrity, since the agent's shell can set
    the variable itself; see the module docstring); the file is
    unreadable, over 256 KiB, not JSON, or fails the same shape checks as the
    Go validator (DNS-1123 names, unique projects in increasing order, no
    duplicate cluster in a project, `at` exactly %Y-%m-%dT%H:%M:%SZ,
    `complete`/clusters/excluded need `at`, excluded pairs unique and none
    listed, `unknown` and `excludedNamed` bools when present, notCarried
    valid, unique and disjoint, at most 1024 clusters and
    1024 excluded pairs, at most 256 KiB as Go re-marshals it), or has any
    key but the ones the gateway writes. A FIFO, a symlink or anything but a
    regular file is not read. Never raises."""
    try:
        if not isinstance(path, str) or not os.path.isabs(path) or path != environ.get(ENV_VAR):
            return None
        # Non-blocking, so a FIFO can't hold the open; no symlink as the last
        # component; and only a regular file is read.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        cs = _validated(json.loads(raw.decode("utf-8")))
        if cs is None or cs._marshalled_size() > MAX_BYTES:
            return None
        return cs
    except Exception:  # noqa: BLE001 - any failure reads as no set
        return None


def _validated(doc: object) -> ClusterSet | None:
    """doc as a ClusterSet when it passes the Go validator's checks (and the
    Go reader's: a projects list, and a clusters list on each entry)."""
    if not isinstance(doc, dict) or not doc.keys() <= _SET_KEYS:
        return None
    unknown = doc.get("unknown")
    if unknown is None:
        unknown = False
    if not isinstance(unknown, bool):
        return None
    excluded_named = doc.get("excludedNamed")
    if excluded_named is None:
        excluded_named = False
    if not isinstance(excluded_named, bool):
        return None
    entries = doc.get("projects")
    if not isinstance(entries, list):
        return None
    projects: dict[str, _Entry] = {}
    previous = None
    total = 0
    total_excluded = 0
    for p in entries:
        if not isinstance(p, dict) or not p.keys() <= _ENTRY_KEYS:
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
        excluded = p.get("excluded")
        if excluded is None:
            excluded = []
        if not isinstance(excluded, list):
            return None
        if at is None and excluded:
            return None
        total_excluded += len(excluded)
        if total_excluded > MAX_EXCLUDED:
            return None
        dropped: set[tuple[str, str]] = set()
        for c in excluded:
            if not isinstance(c, list) or len(c) != 2 or not _dns1123_label(c[0]) or not _dns1123_label(c[1]):
                return None
            pair = (c[0], c[1])
            if pair in dropped or pair in seen:
                return None
            dropped.add(pair)
        projects[name] = _Entry(at=at, complete=complete, clusters=frozenset(seen), excluded=frozenset(dropped))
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
    return ClusterSet(unknown=unknown, projects=projects, not_carried=frozenset(left_out), excluded_named=excluded_named)

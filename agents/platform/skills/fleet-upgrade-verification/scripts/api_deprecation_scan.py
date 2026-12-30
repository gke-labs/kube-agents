#!/usr/bin/env python3
"""
api_deprecation_scan.py — Kubernetes API removals between the fleet and a target version,
read from the manifests the linked GitOps repositories declare.

An upgrade to a version that removes an API breaks every workload still declaring it.
This script reads what Git declares before the target is chosen: every `*.yaml`, `*.yml`
and `*.json` in each repository it reads, the top-level `apiVersion`/`kind`/`metadata.name`
of every document in it, matched against `removed_apis.json` beside this file. A hit is an
apiVersion removed after the fleet's current version and no later than the target.

The fleet's current version comes from Phase 1's table (`fleet_upgrade_report.py --output`)
or from `--current-version`; the floor is the lowest control-plane minor, because the API
server is what stops serving a removed version — node pools do not enter into it.

Read-only against every repository. It reads one revision of each through the credential
broker's `/v1/vcs/snapshot` into a temporary directory of its own, with no history, and
deletes it after the read. The broker chooses the credential by the repository's role, so
a managed, a context and a public repository are all read. A tree over the broker's
snapshot ceiling is read in parts: the refusal names the entries below it, and the scan
takes those that hold manifests, in at most NARROW_SNAPSHOT_CAP snapshots after the refused
one; a part it could not read is listed as not read and sets exit code 1. When
CREDENTIAL_PROXY_URL is not set (a run outside the pod), it reads GitHub repositories
through a leased checkout on the shared volume, under a lease of its own, so the reset
that positions that checkout on the base branch never touches the session's working tree,
the one `submit_suggestion.py prepare` hands the agent to edit. It runs no `gcloud`. Live
client usage of deprecated APIs is a different question, answered by GKE Deprecation
Insights; the footer says where.

A file that does not parse (a Helm template, a Kustomize patch with anchors the loader
refuses) is listed as skipped with the reason, never a crash, and a section reads clean
only alongside the count of what it did not read. A repository the broker or git cannot
serve is listed under errors and sets exit code 1: no repo, no false clean.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

# The shared helpers, in the pod (`/opt/defaults/scripts`, the operator's copy;
# `/opt/data/scripts`, the profile's) and in a source checkout, where nothing is
# staged into /opt. Same three entries as inspect_repository.py.
sys.path.append("/opt/defaults/scripts")
sys.path.append("/opt/data/scripts")
sys.path.append(str(Path(__file__).resolve().parents[3] / "scripts"))

import gitops_workspace  # noqa: E402
import vcs_client  # noqa: E402
import workspace_paths  # noqa: E402

# The lease owner name written beside a directory-mode checkout, so a stale
# lease names the skill that took it, and the prefix that makes the scan's lease
# its own. `ensure_workspace(reset=True)` runs `git reset --hard` and `git clean`
# in the lease's clone; under the session lease that clone is the tree
# submit-suggestion's `prepare` opened for the agent to edit, and a scan asked
# for mid-edit would delete the edits. A prefix rather than a suffix, because
# `sanitize_lease` keeps the first 64 characters.
OWNER = "fleet-upgrade-verification"
SCAN_LEASE_PREFIX = "api-deprecation-scan-"

# The removal table, beside this script so a skill copy carries its data.
TABLE_PATH = Path(__file__).resolve().parent / "removed_apis.json"
TABLE_NAME = TABLE_PATH.name

# What a manifest looks like from the outside. Kustomize and Helm chart
# metadata files share these suffixes and are read too; they simply carry no
# apiVersion the table names.
MANIFEST_SUFFIXES = (".yaml", ".yml", ".json")
JSON_SUFFIX = ".json"

# Directories never walked in a checkout or a local tree.
SKIPPED_DIRS = frozenset({".git"})

# The temporary directory a broker read goes into, under the copies root that
# `vcs_client` already uses: the agent volume, not the size-limited `/tmp`. The
# reaper there acts only on copies with a session record, and this one has none,
# so a run that was killed before its cleanup leaves the directory behind. The
# next run deletes such directories once they are older than the reaper's TTL.
# The snapshot unpacks into a subdirectory, because it stages its files beside
# the directory it is given: inside this one, the sweep removes those too.
CLONE_DIR_PREFIX = ".api-deprecation-scan-"
SNAPSHOT_TREE_NAME = "tree"
SECONDS_PER_HOUR = 3600.0

# Bounds on what the scan reads from one repository, so a repository nobody sized
# cannot fill its context. Both are reported when they bite; a capped scan is a
# partial scan and the section says so.
DEFAULT_MAX_FILES = 5000
DEFAULT_MAX_BYTES = 64 << 20
STOPPED_MAX_FILES = "maxFiles"
STOPPED_MAX_BYTES = "maxBytes"

# A tree over the broker's snapshot ceiling is read in parts. The refusal names
# the entries one level down, each with what a snapshot of it measures and its
# count of manifest files; the scan asks for the entries that hold manifests,
# as many to a snapshot as fit under the ceiling, and asks for an entry over
# the ceiling alone, so its own refusal names the entries below it. Each
# snapshot is a broker clone of a large revision, so one repository takes at
# most NARROW_SNAPSHOT_CAP of them after the refused whole-tree one; what is
# left is listed as not read and the exit code is 1. The two path bounds are
# the broker's MAX_SNAPSHOT_PATHS and MAX_SNAPSHOT_PATHS_BYTES (each path and
# its separator), and CEILING_ENV and MANIFEST_SUFFIXES are its names too;
# test_api_deprecation_scan holds them equal.
NARROW_SNAPSHOT_CAP = 16
NARROW_PATHS_PER_SNAPSHOT = 256
NARROW_PATH_BYTES_PER_SNAPSHOT = 64 << 10
# A name the broker refuses in `paths` (its `validate_path`, or longer than
# its MAX_SNAPSHOT_PATH_BYTES) refuses the whole request, so such an entry is
# listed as not read on its own and never put in a batch.
NARROW_PATH_BYTES = 4096
UNREAD_NAME_TOO_LONG = "its name is longer than the {limit} bytes the broker takes in `paths`"
ENTRY_TREE = "tree"
NARROW_PART_NAME = "part-{index}"
CEILING_ENV = "CREDENTIAL_PROXY_MAX_SNAPSHOT_BYTES"
# A part is sized to the lower of the broker's ceiling and vcs_client's own
# unpack bound (SNAPSHOT_MAX_UNPACKED_BYTES). vcs_client sends that bound with
# each snapshot, so the broker refuses past it with entries; a broker too old
# to read it serves the part, and the client then refuses it with none.
UNREAD_OVER_CEILING = (
    "a file over the {limit}-byte snapshot bound on its own "
    "(the lower of the broker's {env} and the client's unpack bound)"
)
UNREAD_PAST_CAP = "past the cap of {cap} snapshots for one repository"
UNREAD_NO_LISTING = "refused as too large, and the refusal named no entries below it: {refusal}"
# The broker decodes its listing with replacement, so a name that is not UTF-8
# comes back with U+FFFD and names nothing when it is asked for.
REPLACEMENT_CHARACTER = "\ufffd"
UNREAD_NOT_UTF8 = "its name is not UTF-8, so the broker's listing could not name it to ask for"
UNREAD_NO_MEASURE = "the broker's refusal gave no size for it, so it could not be put in a part"
# The broker marks an entry whose name its listing could not decode as UTF-8
# with this field, holding why; the scan lists it as not read and never asks
# for it. The scan's own U+FFFD check stays for a broker too old to mark it.
ENTRY_UNNAMED = "unnamed"
# A batch the broker refuses as a whole with PATH_NOT_FOUND (the branch moved
# and one of its paths is gone), or as too large with no entries to continue
# from, is asked for again in two halves, each a snapshot inside
# NARROW_SNAPSHOT_CAP. The halves wait until no other batch or listed subtree
# is left to ask for, so one bad name costs the cap's last snapshots and not
# the rest of the tree.
# A refused entry that stands alone is listed with its own refusal, and what
# the cap leaves is listed as past it. Any other refusal (authentication, an
# unavailable broker, a timeout) is not about one entry, and the batch is
# listed as not read.
PATH_NOT_FOUND = "PATH_NOT_FOUND"
UNREAD_PART_ERROR = "its part could not be unpacked: {error}"

# `[v]MAJOR.MINOR[.PATCH][-gke.BUILD]`: the GKE form Phase 1 prints, and the bare
# minor the removal table and a human's `--target-version 1.27` use. Only the
# major and minor matter here; a removal happens at a minor.
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.\d+)?(?:-gke\.\d+)?$")

# One `git` runs per directory-mode repository, to name the sha the section
# reports; the same budget the Phase 1 script gives gcloud.
GIT_TIMEOUT_SECONDS = 60
GIT_HEAD_CMD = ("git", "rev-parse", "HEAD")

# Manifest document keys, and the kind whose `items` are manifests of their own.
API_VERSION_KEY = "apiVersion"
KIND_KEY = "kind"
METADATA_KEY = "metadata"
NAME_KEY = "name"
ITEMS_KEY = "items"
LIST_KIND = "List"

# Skip reasons. A Go-template marker in a file that fails to parse is the
# commonest cause, and the reason says what to do about it.
TEMPLATE_MARKER = "{{"
REASON_TEMPLATE = "Go template (Helm chart?); render it and scan the output"
REASON_YAML = "YAML did not parse: {error}"
REASON_JSON = "JSON did not parse: {error}"
REASON_ENCODING = "not UTF-8 text"
REASON_SYMLINK = "symlink"

# Source lines. The clean section states its source; the issue's acceptance
# criterion quotes the first form verbatim.
SOURCE_REPO = "repo manifests as of {sha}"
SOURCE_LOCAL = "local directory {path}"
SHA_UNKNOWN = "unknown sha"

# Where live usage of deprecated APIs is read, which this script does not do:
# GKE builds Deprecation Insights from audit logs of what clients actually call.
# `fleet_upgrade_report.py --readiness` and `patch_readiness.py` run this
# read-only command once per `(project, location)` when `roles/recommender.viewer`
# is granted; this script stays focused on static manifest scanning.
DEPRECATION_INSIGHTS_URL = (
    "https://cloud.google.com/kubernetes-engine/docs/deprecations/"
    "viewing-deprecation-insights-and-recommendations"
)
DEPRECATION_INSIGHTS_COMMAND = (
    "gcloud recommender insights list --insight-type=google.container.DiagnosisInsight "
    "--project=<project> --location=<location>"
)

# The table lists what is known through `as_of`; a target beyond it needs the
# agent to confirm newer removals elsewhere, and the report says so.
TABLE_STALE_NOTE = (
    "target {target} is newer than {table} (as of Kubernetes {as_of}); confirm removals "
    "after {as_of} through mcp-developer_knowledge before trusting a clean section"
)

# Rendering.
EMPTY_CELL = "-"
TABLE_SEPARATOR_CELL = "---"
MEMBER_SEPARATOR = ", "
HIT_COLUMNS = (
    "path",
    "kind",
    "name",
    "apiVersion used",
    "removed in",
    "replacement",
    "members affected",
)
JSON_INDENT = 2
NO_REPOS_HEADING = "## No managed repositories configured"
# A report over this many sources or fewer prints one section for each, as it
# always has. Over it, the printed report keeps the section of every source
# that needs attention and counts the clean ones: at 2,000 repositories the
# clean sections were about 339 KB of the report. The --output file is not
# shortened.
FULL_LIST_MOST = 50
ALL_REPOSITORIES_FLAG = "--all-repositories"
# A clean section with nothing else to say is this many lines: the heading, a
# blank, the `Clean:` line, a blank. A partial read, a skipped file or a moved
# branch adds a line, and that section then needs attention. So does a source
# in which no manifest was read, whether it holds no file or only files with
# no Kubernetes document: "clean" would say nothing about it.
CLEAN_SECTION_LINES = 4
SOURCES_HEADING = "## Sources"
SOURCES_SUMMARY = (
    "{scanned:,} sources scanned, {attention}; {quiet}. Clean here means that at least one "
    "Kubernetes document was read, none declares an apiVersion removed after {floor} up to {target}, and "
    "no file was skipped or left unread. Every source that needs attention has its section below. "
    "The clean ones are counted, not listed: --output writes a file that names each with the "
    "commit it was read at, and " + ALL_REPOSITORIES_FLAG + " prints a section for each."
)
# Each pair is the form for a count of one, then for any other count.
SOURCES_ATTENTION = ("{count:,} needs attention", "{count:,} need attention")
SOURCES_QUIET = ("{count:,} source scanned and clean", "{count:,} sources scanned and clean")

# Exit codes: the Phase 1 contract. A repository that could not be read is
# reported and does not abort the others; the exit code says whether every
# requested read succeeded.
EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_USAGE = 2
# The version report marks a `--cluster` run under this key with the specs it
# was narrowed to (`null` on a full run). Such a file is refused as `--versions`:
# its lowest control-plane minor is one cluster's, not the fleet's, and a floor
# read from it drops every removal the clusters it left out still serve.
REPORT_NARROWED_KEY = "narrowed_to"
# The remedy names the one change that works: `--current-version` beside
# `--versions` is refused before the file is opened, so the flag replaces it.
NARROWED_VERSIONS_FORMAT = "--versions {path}: the report was narrowed by --cluster to {specs}, so its floor is one cluster's and not the fleet's; rerun fleet_upgrade_report.py without --cluster, or replace --versions with --current-version <version>"


Version = tuple[int, int]


def parse_version(text) -> Version | None:
    """`1.30.5-gke.1355000` -> (1, 30); `1.27` -> (1, 27); None when it does not parse."""
    if not isinstance(text, str):
        return None
    m = VERSION_RE.match(text.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def format_version(version: Version) -> str:
    return f"{version[0]}.{version[1]}"


# --- the table ---------------------------------------------------------------


@dataclass(frozen=True)
class Removal:
    api_version: str
    kind: str
    removed_in: Version
    replacement: str


@dataclass
class Table:
    source_url: str
    as_of: Version
    removals: list[Removal]

    def by_key(self) -> dict[tuple[str, str], Removal]:
        return {(r.api_version, r.kind): r for r in self.removals}


def load_table(path: Path = TABLE_PATH) -> Table:
    """Reads and validates the removal table; a malformed entry is a usage error."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    as_of = parse_version(raw.get("as_of"))
    if as_of is None:
        raise ValueError(f"{path}: as_of {raw.get('as_of')!r} is not MAJOR.MINOR")
    removals: list[Removal] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw.get("removed", []):
        removed_in = parse_version(entry.get("removed_in"))
        api_version = entry.get("api_version")
        kind = entry.get("kind")
        replacement = entry.get("replacement")
        if not api_version or not kind or removed_in is None or not replacement:
            raise ValueError(f"{path}: malformed entry {entry!r}")
        key = (api_version, kind)
        if key in seen:
            raise ValueError(f"{path}: duplicate entry for {api_version} {kind}")
        seen.add(key)
        removals.append(Removal(api_version, kind, removed_in, replacement))
    return Table(source_url=raw.get("source_url", ""), as_of=as_of, removals=removals)


def removals_in_range(table: Table, floor: Version, target: Version) -> list[Removal]:
    """Removals the upgrade crosses: floor < removed_in <= target.

    A removal at or below the floor has already happened on every member; one
    above the target is not this upgrade's concern.
    """
    return [r for r in table.removals if floor < r.removed_in <= target]


# --- the fleet's current versions -------------------------------------------


@dataclass
class Member:
    label: str
    version: Version | None
    note: str = ""


def members_from_fleet_json(report: dict) -> list[Member]:
    """Phase 1's `members[]`, reduced to a label and the control-plane minor.

    A member whose control-plane version did not parse (Phase 1's `unknown`) is
    kept, with the note, so the report can say it was not measured rather than
    silently narrowing the fleet.
    """
    members: list[Member] = []
    for m in report.get("members", []) or []:
        if not isinstance(m, dict):
            continue
        label = "/".join(str(m.get(k) or "") for k in ("project", "cluster") if m.get(k)) or "?"
        raw = m.get("control_plane_version")
        version = parse_version(raw)
        note = "" if version is not None else f"control plane version unparsable: {raw!r}"
        members.append(Member(label=label, version=version, note=note))
    return members


def fleet_floor(members: list[Member]) -> Version | None:
    """The lowest control-plane minor among the members that parsed."""
    versions = [m.version for m in members if m.version is not None]
    return min(versions) if versions else None


def affected_members(members: list[Member], removed_in: Version) -> list[Member]:
    """Members whose API server still serves the version: current < removed_in."""
    return [m for m in members if m.version is not None and m.version < removed_in]


# --- reading manifests -------------------------------------------------------


@dataclass
class Snapshot:
    """What a reader got from one source: the files, and what it did not get."""

    source: str
    sha: str | None
    files: dict[str, bytes] = field(default_factory=dict)
    skipped: list[dict] = field(default_factory=list)
    stopped: str | None = None
    # A tree read in parts: that it was, the commit the whole tree was refused
    # at, how many snapshots, the revisions the parts were read from (more than
    # one when the branch moved between them), and the parts not read.
    in_parts: bool = False
    refused_revision: str | None = None
    parts: int = 0
    revisions: list[str] = field(default_factory=list)
    unread: list[dict] = field(default_factory=list)


def is_manifest_path(path: str) -> bool:
    return path.lower().endswith(MANIFEST_SUFFIXES)


def proxy_endpoint() -> str:
    return os.environ.get("CREDENTIAL_PROXY_URL", "").strip()


def remove_stale_scan_copies() -> None:
    """Delete scan directories under the copies root that are older than the reaper's TTL.

    Best effort, and only directories with this script's prefix, never through
    a link. A TTL of zero or less turns this off, as it turns off the reaper, and
    so does one that is not a finite number, which no cutoff can be taken from.
    """
    ttl = vcs_client.COPY_TTL_HOURS
    if not (math.isfinite(ttl) and ttl > 0):
        return
    cutoff = time.time() - ttl * SECONDS_PER_HOUR
    for path in vcs_client.ROOT.glob(CLONE_DIR_PREFIX + "*"):
        try:
            if path.is_symlink() or not path.is_dir() or path.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)


def read_repo_content(
    repo: str,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    snapshot: Callable | None = None,
) -> Snapshot:
    """Broker mode: one revision from the broker's snapshot, read as a local tree.

    Every entry the snapshot left out (a link out of the tree, a bare
    repository layout) is listed as skipped with its reason. The snapshot does
    not say whether a link was to a file or to a directory of manifests, and
    a dotted name proves neither, so none is hidden.
    """
    snapshot = snapshot or vcs_client.snapshot
    vcs_client.ROOT.mkdir(parents=True, exist_ok=True)
    remove_stale_scan_copies()
    with tempfile.TemporaryDirectory(prefix=CLONE_DIR_PREFIX, dir=vcs_client.ROOT) as scratch:
        tree = Path(scratch) / SNAPSHOT_TREE_NAME
        try:
            answer = snapshot(repo, into=tree)
        except vcs_client.VcsError as refused:
            if refused.code != vcs_client.SNAPSHOT_TOO_LARGE or refused.entries is None or refused.ceiling is None:
                raise
            return read_repo_in_parts(
                repo, refused.entries, refused.ceiling, Path(scratch), snapshot, max_files, max_bytes,
                revision=refused.revision,
            )
        sha = answer.get("revision") or None
        # A tree that is gone would read as a clean section with nothing in it.
        if not tree.is_dir():
            raise FileNotFoundError(f"the snapshot of {repo} is not at {tree}")
        read = read_tree(tree, SOURCE_REPO.format(sha=sha or SHA_UNKNOWN), sha, max_files, max_bytes, skip_links=True)
    read.skipped = list(answer.get("skipped") or []) + read.skipped
    return read


def _holds_manifests(entry: dict) -> bool:
    """An entry the broker counted no manifest files under is left out; one it did not count is not."""
    return entry.get("manifests") != 0


def _name_refusal(path: str) -> str | None:
    """Why the broker would refuse ``path`` in `paths`, or None when it takes it."""
    if len(path.encode()) > NARROW_PATH_BYTES:
        return UNREAD_NAME_TOO_LONG.format(limit=NARROW_PATH_BYTES)
    if REPLACEMENT_CHARACTER in path:
        return UNREAD_NOT_UTF8
    try:
        workspace_paths.validate_path(path)
    except workspace_paths.WorkspaceError as refused:
        return str(refused)
    return None


def _batches(entries: list[dict], ceiling: int) -> list[list[dict]]:
    """Entries that fit under ``ceiling``, in path order, as few snapshots as their measures allow.

    Each entry's measure counts the tar's start and end, so the sum is never
    under the measure of the snapshot that asks for them together.
    """
    batches: list[list[dict]] = []
    total = names = 0
    for entry in sorted(entries, key=lambda e: e["path"]):
        name = len(entry["path"].encode()) + 1
        if (
            not batches
            or total + entry["bytes"] > ceiling
            or len(batches[-1]) >= NARROW_PATHS_PER_SNAPSHOT
            or names + name > NARROW_PATH_BYTES_PER_SNAPSHOT
        ):
            batches.append([])
            total = names = 0
        batches[-1].append(entry)
        total += entry["bytes"]
        names += name
    return batches


def read_repo_in_parts(
    repo: str,
    entries: list[dict],
    ceiling: int,
    scratch: Path,
    snapshot: Callable,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    revision: str | None = None,
) -> Snapshot:
    """Broker mode, for a tree over the snapshot ceiling: the parts that hold manifests.

    ``entries``, ``ceiling`` and ``revision`` are the refusal's. Every part the
    scan could not read is listed under ``unread`` with its reason: never a
    section that reads as whole when it is not.
    """
    read = Snapshot(source="", sha=None, in_parts=True, refused_revision=revision or None)
    limit = min(ceiling, vcs_client.SNAPSHOT_MAX_UNPACKED_BYTES)
    pending = [entry for entry in entries if _holds_manifests(entry)]
    total_bytes = 0
    # Halves of a refused batch, asked for only in a pass that has nothing
    # else to ask for, so every batch and every subtree a refusal lists is
    # read first.
    halves: list[list[dict]] = []
    requests: list[list[dict]] = []
    # Each split entry's refusal, so one still queued when the scan stops is
    # listed with it: the broker refused it once already.
    refused_with: dict[str, str] = {}
    while (pending or halves) and not read.stopped:
        for entry in list(pending):
            reason = entry.get(ENTRY_UNNAMED) or _name_refusal(entry["path"])
            if reason is None and (isinstance(entry.get("bytes"), bool) or not isinstance(entry.get("bytes"), int)):
                reason = UNREAD_NO_MEASURE
            if reason is not None:
                pending.remove(entry)
                read.unread.append({"path": entry["path"], "reason": reason})
        alone = [entry for entry in pending if entry["bytes"] > limit]
        requests = _batches([entry for entry in pending if entry["bytes"] <= limit], limit)
        pending = []
        for entry in alone:
            if entry.get("type") == ENTRY_TREE:
                requests.append([entry])
            else:
                read.unread.append(
                    {"path": entry["path"], "reason": UNREAD_OVER_CEILING.format(limit=limit, env=CEILING_ENV)}
                )
        if not requests:
            requests, halves = halves, []
        while requests:
            batch = requests.pop(0)
            # Checked before the next clone, not only inside `read_tree` after it.
            if len(read.files) >= max_files:
                read.stopped = STOPPED_MAX_FILES
            elif total_bytes >= max_bytes:
                read.stopped = STOPPED_MAX_BYTES
            if read.stopped:
                requests.insert(0, batch)
                break
            if read.parts >= NARROW_SNAPSHOT_CAP:
                read.unread.extend(
                    {"path": entry["path"], "reason": UNREAD_PAST_CAP.format(cap=NARROW_SNAPSHOT_CAP)} for entry in batch
                )
                continue
            read.parts += 1
            part = scratch / NARROW_PART_NAME.format(index=read.parts)
            try:
                answer = snapshot(repo, paths=[entry["path"] for entry in batch], into=part)
            except vcs_client.VcsError as refused:
                if refused.code == vcs_client.SNAPSHOT_TOO_LARGE and refused.entries is not None:
                    # The entries below every asked path, whatever the batch's size
                    # (a part can grow past the ceiling when the branch moves).
                    pending.extend(entry for entry in refused.entries if _holds_manifests(entry))
                elif len(batch) > 1 and refused.code in (PATH_NOT_FOUND, vcs_client.SNAPSHOT_TOO_LARGE):
                    half = len(batch) // 2
                    halves.extend([batch[:half], batch[half:]])
                    refused_with.update((entry["path"], str(refused)) for entry in batch)
                elif refused.code == vcs_client.SNAPSHOT_TOO_LARGE and len(batch) == 1:
                    read.unread.append(
                        {"path": batch[0]["path"], "reason": UNREAD_NO_LISTING.format(refusal=refused)}
                    )
                else:
                    read.unread.extend({"path": entry["path"], "reason": str(refused)} for entry in batch)
                continue
            except OSError as e:
                # One part's unpack failing (a full scratch volume, say) loses
                # that part, not the parts already read.
                shutil.rmtree(part, ignore_errors=True)
                read.unread.extend(
                    {"path": entry["path"], "reason": UNREAD_PART_ERROR.format(error=e)} for entry in batch
                )
                continue
            if answer.get("revision") and answer["revision"] not in read.revisions:
                read.revisions.append(answer["revision"])
            got = read_tree(
                part, "", None, max_files - len(read.files), max_bytes - total_bytes, skip_links=True
            )
            shutil.rmtree(part, ignore_errors=True)
            read.files.update(got.files)
            total_bytes += sum(len(data) for data in got.files.values())
            read.skipped.extend(list(answer.get("skipped") or []) + got.skipped)
            read.stopped = got.stopped
    if read.stopped:
        read.unread.extend(
            {"path": entry["path"], "reason": refused_with[entry["path"]]}
            for batch in requests + halves
            for entry in batch
            if entry["path"] in refused_with
        )
    # The section names a commit its files came from; the refused one only
    # when no part was read.
    read.sha = read.revisions[0] if read.revisions else read.refused_revision
    read.source = SOURCE_REPO.format(sha=read.sha or SHA_UNKNOWN)
    return read


def _runner(cmd: list, *, cwd=None, check: bool = True):
    return subprocess.run(
        cmd, cwd=cwd, check=check, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS
    )


def read_tree(
    root: Path,
    source: str,
    sha: str | None,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    skip_links: bool = False,
) -> Snapshot:
    """Every manifest-shaped file under `root`, in sorted order, within the caps.

    `skip_links` lists a symbolic link as skipped instead of reading its target.
    The broker read sets it: a link in the repository can point at any file in
    the sandbox.
    """
    snapshot = Snapshot(source=source, sha=sha)
    total_bytes = 0
    paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIPPED_DIRS)
        for name in filenames:
            if is_manifest_path(name):
                paths.append(Path(dirpath) / name)
    for path in sorted(paths):
        if len(snapshot.files) >= max_files:
            snapshot.stopped = STOPPED_MAX_FILES
            break
        relative = str(path.relative_to(root))
        if skip_links and path.is_symlink():
            snapshot.skipped.append({"path": relative, "reason": REASON_SYMLINK})
            continue
        try:
            size = path.stat().st_size
        except OSError as e:
            snapshot.skipped.append({"path": relative, "reason": str(e)})
            continue
        if total_bytes + size > max_bytes:
            snapshot.stopped = STOPPED_MAX_BYTES
            break
        try:
            snapshot.files[relative] = path.read_bytes()
        except OSError as e:
            snapshot.skipped.append({"path": relative, "reason": str(e)})
            continue
        total_bytes += size
    return snapshot


def read_repo_directory(
    repo: str,
    lease: str,
    runner=_runner,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> Snapshot:
    """Directory mode: a leased checkout on the shared volume, then `git rev-parse HEAD`."""
    workspace = gitops_workspace.ensure_workspace(repo, runner, lease=lease, reset=True, owner=OWNER)
    head = runner(list(GIT_HEAD_CMD), cwd=str(workspace), check=False)
    sha = (getattr(head, "stdout", "") or "").strip() or None
    return read_tree(Path(workspace), SOURCE_REPO.format(sha=sha or SHA_UNKNOWN), sha, max_files, max_bytes)


def read_local_directory(
    path: str, max_files: int = DEFAULT_MAX_FILES, max_bytes: int = DEFAULT_MAX_BYTES
) -> Snapshot:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not a directory")
    return read_tree(root, SOURCE_LOCAL.format(path=root), None, max_files, max_bytes)


# --- parsing manifests -------------------------------------------------------


@dataclass
class Document:
    path: str
    api_version: str
    kind: str
    name: str


def _documents_of(node, path: str, out: list[Document]) -> None:
    """Collects the manifests in one parsed value, expanding `kind: List` items."""
    if isinstance(node, list):
        for item in node:
            _documents_of(item, path, out)
        return
    if not isinstance(node, dict):
        return
    api_version = node.get(API_VERSION_KEY)
    kind = node.get(KIND_KEY)
    if not isinstance(api_version, str) or not isinstance(kind, str):
        return
    if kind == LIST_KIND and isinstance(node.get(ITEMS_KEY), list):
        for item in node[ITEMS_KEY]:
            _documents_of(item, path, out)
        return
    metadata = node.get(METADATA_KEY)
    name = metadata.get(NAME_KEY) if isinstance(metadata, dict) else None
    out.append(Document(path=path, api_version=api_version, kind=kind, name=str(name) if name else ""))


def parse_manifests(path: str, data: bytes) -> tuple[list[Document], str | None]:
    """(documents, skip_reason). A file that does not parse yields no documents and a reason."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [], REASON_ENCODING
    docs: list[Document] = []
    is_json = path.lower().endswith(JSON_SUFFIX)
    # Anything the loader or the walk raises is this file's problem, not the
    # repository's. PyYAML's YAMLError is not the whole set: its timestamp
    # constructor raises a bare ValueError for a date that does not exist, and a
    # pathologically nested document raises RecursionError, from the loader or,
    # where the loader accepts the depth, from the walk below it.
    try:
        if is_json:
            parsed = [json.loads(text)] if text.strip() else []
        else:
            parsed = list(yaml.safe_load_all(text))
        for node in parsed:
            _documents_of(node, path, docs)
    except Exception as e:  # noqa: BLE001 - a file that does not parse is listed, never fatal
        if is_json:
            return [], REASON_JSON.format(error=e)
        if TEMPLATE_MARKER in text:
            return [], REASON_TEMPLATE
        first_line = str(e).splitlines()[0] if str(e) else ""
        return [], REASON_YAML.format(error=f"{type(e).__name__}: {first_line}" if first_line else type(e).__name__)
    return docs, None


# --- scanning ----------------------------------------------------------------


def scan_snapshot(snapshot: Snapshot, in_range: list[Removal], members: list[Member]) -> dict:
    """Every hit in one source, plus the counts a clean verdict has to be read with."""
    lookup = {(r.api_version, r.kind): r for r in in_range}
    hits: list[dict] = []
    skipped = list(snapshot.skipped)
    documents = 0
    files_read = 0
    for path in sorted(snapshot.files):
        docs, reason = parse_manifests(path, snapshot.files[path])
        if reason is not None:
            skipped.append({"path": path, "reason": reason})
            continue
        files_read += 1
        documents += len(docs)
        for doc in docs:
            removal = lookup.get((doc.api_version, doc.kind))
            if removal is None:
                continue
            hits.append(
                {
                    "path": doc.path,
                    "kind": doc.kind,
                    "name": doc.name,
                    "api_version": doc.api_version,
                    "removed_in": format_version(removal.removed_in),
                    "replacement": removal.replacement,
                    "members_affected": [m.label for m in affected_members(members, removal.removed_in)],
                }
            )
    return {
        "source": snapshot.source,
        "sha": snapshot.sha,
        "files_read": files_read,
        "files_listed": len(snapshot.files) + len(snapshot.skipped),
        "documents": documents,
        "hits": hits,
        "skipped": skipped,
        "stopped": snapshot.stopped,
        "in_parts": snapshot.in_parts,
        "refused_revision": snapshot.refused_revision,
        "parts": snapshot.parts,
        "revisions": list(snapshot.revisions),
        "unread": list(snapshot.unread),
        "error": None,
    }


def error_section(message: str) -> dict:
    return {
        "source": None,
        "sha": None,
        "files_read": 0,
        "files_listed": 0,
        "documents": 0,
        "hits": [],
        "skipped": [],
        "stopped": None,
        "in_parts": False,
        "refused_revision": None,
        "parts": 0,
        "revisions": [],
        "unread": [],
        "error": message,
    }


# --- rendering ---------------------------------------------------------------


def _cell(value) -> str:
    if value is None or value == "" or value == []:
        return EMPTY_CELL
    if isinstance(value, list):
        value = MEMBER_SEPARATOR.join(str(v) for v in value)
    return str(value).replace("|", "\\|")


def render_section(name: str, section: dict, floor: Version, target: Version) -> list[str]:
    if section["error"]:
        return [f"## {name} — not scanned", "", f"- read failed: {section['error']}", ""]
    lines = [f"## {name} — {section['source']}", ""]
    if section["hits"]:
        lines.append("| " + " | ".join(HIT_COLUMNS) + " |")
        lines.append("| " + " | ".join(TABLE_SEPARATOR_CELL for _ in HIT_COLUMNS) + " |")
        for hit in section["hits"]:
            row = (
                hit["path"],
                hit["kind"],
                hit["name"],
                hit["api_version"],
                hit["removed_in"],
                hit["replacement"],
                hit["members_affected"],
            )
            lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
        lines.append("")
        lines.append(
            f"{len(section['hits'])} manifest(s) declare an apiVersion removed after "
            f"{format_version(floor)} up to {format_version(target)}; "
            f"{section['files_read']} file(s), {section['documents']} document(s) read."
        )
    else:
        lines.append(
            f"Clean: no manifest declares an apiVersion removed after {format_version(floor)} "
            f"up to {format_version(target)}; {section['files_read']} file(s), "
            f"{section['documents']} document(s) read."
        )
    if section["in_parts"]:
        lines.append(
            f"- read in parts ({section['parts']} snapshot(s)): the whole tree is over the broker's "
            "snapshot ceiling, so the scan took the parts that hold manifests"
            + ("" if section["parts"] or section["unread"] else "; no part of it holds one")
        )
    refused = section["refused_revision"]
    if len(section["revisions"]) > 1 or (refused and section["revisions"] and section["revisions"] != [refused]):
        lines.append(
            "- the branch moved during the read: "
            + (f"the whole tree was measured at {refused} and refused; " if refused else "")
            + "the parts were read from "
            + MEMBER_SEPARATOR.join(section["revisions"])
        )
    for unread in section["unread"]:
        lines.append(f"- partial: {unread['path']} was not read: {unread['reason']}")
    if section["stopped"]:
        lines.append(
            f"- partial: the scan stopped at the {section['stopped']} cap; "
            "files past it were not read"
        )
    for skip in section["skipped"]:
        lines.append(f"- skipped {skip['path']}: {skip.get('reason', '')}")
    lines.append("")
    return lines


def section_is_quiet(section: dict, rendered: list[str]) -> bool:
    """Whether a source's section plainly says "read whole, nothing found".

    Not one that failed to read, has a hit, read no Kubernetes document at
    all (no manifest file, or only files that hold none), or
    carries any line beyond the clean verdict (read in parts, the branch
    moved, a part unread, a cap reached, a file skipped).
    """
    return (
        not section["error"]
        and not section["hits"]
        and section["documents"] > 0
        and len(rendered) == CLEAN_SECTION_LINES
    )


def render_report(report: dict, all_repositories: bool = False) -> str:
    """The report as text. Over `FULL_LIST_MOST` sources the clean ones are counted, not listed,
    unless `all_repositories` asks for every section."""
    floor = tuple(report["floor_version"])
    target = tuple(report["target_version"])
    table = report["table"]
    lines = [
        f"# API deprecation scan: {format_version(floor)} -> {format_version(target)}",
        "",
        f"{len(report['removals_in_range'])} API version(s) removed after {format_version(floor)} "
        f"up to {format_version(target)}, from {TABLE_NAME} (as of Kubernetes {table['as_of']}).",
    ]
    measured = [m for m in report["members"] if m["version"]]
    unmeasured = [m for m in report["members"] if not m["version"]]
    if measured:
        lines.append(
            "Members: "
            + MEMBER_SEPARATOR.join(f"{m['label']} ({format_version(tuple(m['version']))})" for m in measured)
        )
    if unmeasured:
        lines.append(
            "Not measured: " + MEMBER_SEPARATOR.join(f"{m['label']} ({m['note']})" for m in unmeasured)
        )
    for note in report["notes"]:
        lines.append(f"Note: {note}")
    lines.append("")
    if not report["sources"]:
        lines.extend(
            [
                NO_REPOS_HEADING,
                "",
                "No repository on any forge is registered under managed_repos, so there are no "
                "manifests to scan. Name one with --repo, or a local tree with --manifests-dir.",
                "",
            ]
        )
    sections = [(section, render_section(name, section, floor, target)) for name, section in report["sources"].items()]
    if len(sections) > FULL_LIST_MOST and not all_repositories:
        attention = [rendered for section, rendered in sections if not section_is_quiet(section, rendered)]
        lines.extend(
            [
                SOURCES_HEADING,
                "",
                SOURCES_SUMMARY.format(
                    scanned=len(sections),
                    attention=SOURCES_ATTENTION[0 if len(attention) == 1 else 1].format(count=len(attention)),
                    quiet=SOURCES_QUIET[0 if len(sections) - len(attention) == 1 else 1].format(
                        count=len(sections) - len(attention)
                    ),
                    floor=format_version(floor),
                    target=format_version(target),
                ),
                "",
            ]
        )
    else:
        attention = [rendered for _section, rendered in sections]
    for rendered in attention:
        lines.extend(rendered)
    lines.extend(
        [
            "---",
            "",
            f"Scope: apiVersions declared in Git, matched against {TABLE_NAME} "
            f"(as of Kubernetes {table['as_of']}, source {table['source_url']}). "
            "Files that did not parse are listed as skipped above and were not scanned. "
            "Live client usage of deprecated APIs is read from the audit log, not from Git: "
            "`fleet_upgrade_report.py --readiness` reads seven days of it per member and also "
            f"reads GKE Diagnosis Insights (`{DEPRECATION_INSIGHTS_COMMAND}`), which read thirty "
            f"days ({DEPRECATION_INSIGHTS_URL} in the console); this script scans Git manifests only.",
        ]
    )
    return "\n".join(lines)


# --- assembly ----------------------------------------------------------------


def build_report(
    table: Table,
    floor: Version,
    target: Version,
    members: list[Member],
    readers: list[tuple[str, Callable[[], Snapshot]]],
) -> dict:
    """Runs every reader and grades what it returned; one failure never aborts the rest."""
    in_range = removals_in_range(table, floor, target)
    sources: dict[str, dict] = {}
    for name, reader in readers:
        try:
            sources[name] = scan_snapshot(reader(), in_range, members)
        except Exception as e:  # noqa: BLE001 - a broker or git failure is a report, not a crash
            sources[name] = error_section(f"{type(e).__name__}: {e}")
    notes: list[str] = []
    if target > table.as_of:
        notes.append(
            TABLE_STALE_NOTE.format(target=format_version(target), table=TABLE_NAME, as_of=format_version(table.as_of))
        )
    if target <= floor:
        notes.append(
            f"target {format_version(target)} is not above the fleet's current floor "
            f"{format_version(floor)}; no removal lies in range"
        )
    return {
        "floor_version": list(floor),
        "target_version": list(target),
        "table": {"as_of": format_version(table.as_of), "source_url": table.source_url, "path": str(TABLE_PATH)},
        "removals_in_range": [
            {
                "api_version": r.api_version,
                "kind": r.kind,
                "removed_in": format_version(r.removed_in),
                "replacement": r.replacement,
            }
            for r in in_range
        ],
        "members": [{"label": m.label, "version": list(m.version) if m.version else None, "note": m.note} for m in members],
        "notes": notes,
        "sources": sources,
        "summary": {
            "sources": len(sources),
            "hits": sum(len(s["hits"]) for s in sources.values()),
            "skipped": sum(len(s["skipped"]) for s in sources.values()),
            "errors": sum(1 for s in sources.values() if s["error"]),
            "unread": sum(len(s["unread"]) for s in sources.values()),
        },
    }


def scan_lease(explicit: str | None) -> str:
    """The directory-mode lease: `--lease` as given, else the session's with the scan prefix."""
    if explicit and str(explicit).strip():
        return gitops_workspace.lease_id(explicit)
    return gitops_workspace.sanitize_lease(SCAN_LEASE_PREFIX + gitops_workspace.lease_id(None))


def build_readers(args, broker_mode: bool) -> list[tuple[str, Callable[[], Snapshot]]]:
    """One (name, reader) per source: local trees, then repositories through the broker, or leased checkouts without one."""
    readers: list[tuple[str, Callable[[], Snapshot]]] = []
    for path in args.manifests_dir or []:
        readers.append((path, lambda p=path: read_local_directory(p, args.max_files, args.max_bytes)))
    repos = list(args.repo or [])
    if not repos and not args.manifests_dir:
        # Every forge's repositories, not GitHub's alone: a GitLab repository
        # skipped here would report "no removals" for manifests never read.
        # Directory mode cannot clone one (`ensure_workspace` refuses it up
        # front), so there it lands under errors rather than out of the report.
        repos = gitops_workspace.get_managed_repos()
    lease = scan_lease(args.lease) if repos and not broker_mode else None
    for repo in repos:
        if broker_mode:
            readers.append((repo, lambda r=repo: read_repo_content(r, args.max_files, args.max_bytes)))
        else:
            readers.append((repo, lambda r=repo: read_repo_directory(r, lease, _runner, args.max_files, args.max_bytes)))
    return readers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Kubernetes API removals between the fleet's current version and a target, read from GitOps manifests.",
        allow_abbrev=False,
    )
    parser.add_argument("--target-version", help="Target GKE version, e.g. 1.27.3-gke.100 or 1.27. Defaults to the --versions file's target_version.")
    parser.add_argument("--versions", help="fleet_upgrade_report.py --output JSON; the floor is its lowest control-plane minor.")
    parser.add_argument("--current-version", help="The fleet's current version when there is no --versions file.")
    parser.add_argument("--repo", action="append", help="Repository to scan: owner/name, or host/path on another forge; a managed or context repository, or a public one. Repeatable. Default: every managed_repos entry.")
    parser.add_argument("--manifests-dir", action="append", help="Local directory to scan instead of, or as well as, repositories; repeatable.")
    parser.add_argument("--lease", help="Directory mode only: the workspace lease to check the repository out under. Default: a scan-private lease derived from the session's.")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES, help="Manifest files read per source before the scan stops and says so.")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Bytes read per source before the scan stops and says so.")
    parser.add_argument("--output", help="Path to write the report as JSON.")
    parser.add_argument(
        ALL_REPOSITORIES_FLAG,
        action="store_true",
        help=f"Print a section for every source when more than {FULL_LIST_MOST} were scanned (the default counts the clean ones).",
    )
    args = parser.parse_args(argv)

    try:
        table = load_table()
    except (OSError, ValueError) as e:
        sys.stderr.write(f"removal table unusable: {e}\n")
        return EXIT_USAGE

    members: list[Member] = []
    fleet_target = None
    if args.versions and args.current_version:
        sys.stderr.write("pass --versions or --current-version, not both\n")
        return EXIT_USAGE
    if args.versions:
        try:
            with open(args.versions, encoding="utf-8") as f:
                fleet = json.load(f)
        except (OSError, ValueError) as e:
            sys.stderr.write(f"--versions {args.versions}: {e}\n")
            return EXIT_USAGE
        narrowed_to = fleet.get(REPORT_NARROWED_KEY) if isinstance(fleet, dict) else None
        # The reporter writes a list of specs or null, and `--versions` is any
        # file the operator points at. Null is a full run; a non-empty list is
        # the reporter's mark; anything else is not a full run's file either
        # and is refused the same way, with the value as written rather than
        # iterated (a bool or a number would raise, a string would be spelled
        # out letter by letter).
        if narrowed_to is not None and (not isinstance(narrowed_to, list) or narrowed_to):
            specs = ", ".join(str(s) for s in narrowed_to) if isinstance(narrowed_to, list) else json.dumps(narrowed_to)
            sys.stderr.write(NARROWED_VERSIONS_FORMAT.format(path=args.versions, specs=specs) + "\n")
            return EXIT_USAGE
        members = members_from_fleet_json(fleet if isinstance(fleet, dict) else {})
        fleet_target = fleet.get("target_version") if isinstance(fleet, dict) else None
        floor = fleet_floor(members)
        if floor is None:
            sys.stderr.write(f"--versions {args.versions}: no member's control-plane version parsed; pass --current-version\n")
            return EXIT_USAGE
    elif args.current_version:
        floor = parse_version(args.current_version)
        if floor is None:
            sys.stderr.write(f"--current-version {args.current_version!r} is not MAJOR.MINOR[.PATCH][-gke.BUILD]\n")
            return EXIT_USAGE
    else:
        sys.stderr.write("pass --versions <fleet_upgrade_report.py --output JSON> or --current-version\n")
        return EXIT_USAGE

    target_text = args.target_version or fleet_target
    if not target_text:
        sys.stderr.write("pass --target-version (the --versions file carries none)\n")
        return EXIT_USAGE
    target = parse_version(target_text)
    if target is None:
        sys.stderr.write(f"--target-version {target_text!r} is not MAJOR.MINOR[.PATCH][-gke.BUILD]\n")
        return EXIT_USAGE

    # A --repo that is not a repository name is refused before anything reads
    # it. The managed_repos default is built by the list's own parser and can
    # only yield a name, but --repo reaches workspace_path as typed, which joins the
    # name under the lease directory after checking only that owner and name
    # are non-empty: a name carrying `..` would point ensure_workspace(reset=True)
    # at a tree outside the scan's lease. The same guard the sibling scripts apply.
    for repo in args.repo or []:
        if not gitops_workspace.is_valid_repo_slug(repo):
            sys.stderr.write(f"--repo {repo!r} is not a repository name (owner/name, or host/path on another forge)\n")
            return EXIT_USAGE

    # The mode follows CREDENTIAL_PROXY_URL: no request goes to the broker to
    # choose it. A --manifests-dir run on a workstation has no broker at all.
    reads_repos = bool(args.repo) or not args.manifests_dir
    broker_mode = reads_repos and bool(proxy_endpoint())
    readers = build_readers(args, broker_mode)
    report = build_report(table, floor, target, members, readers)
    print(render_report(report, all_repositories=args.all_repositories))

    if args.output:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=JSON_INDENT)
            print(f"\nWrote {report['summary']['sources']} source(s) to {args.output}")
        except OSError as e:
            sys.stderr.write(f"failed to write {args.output}: {e}\n")
            return EXIT_PARTIAL

    return EXIT_PARTIAL if report["summary"]["errors"] or report["summary"]["unread"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

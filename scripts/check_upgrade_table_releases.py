#!/usr/bin/env python3
"""Fail when a row of the upgrade page's breaking-changes table names a release that lacks its change.

    python3 scripts/check_upgrade_table_releases.py

The "Breaking changes in recent releases" table labels each row with the release an operator
first meets the change in. A label a pull request writes for the release its author expects next
is often wrong, because a release can be cut from an earlier commit, so a change that has not
shipped is a fragment, FRAGMENT_DIR/<slug>.yaml, not a table row (#8356), and the release job's
relabel (scripts/release/open_upgrade_relabel_pr.sh) moves it into the table once a release
contains it. A table row labelled `pending` fails. Once a release is tagged, this check finds the
commit that added each row labelled with it (the oldest commit whose diff adds a release row, or one
an older table labelled `pending`, whose change cell is the change text, after the last commit that
removed such a row) and requires the tag to contain that commit, or the tag's own copy of the table
to hold the row (a change and its row cherry-picked to the release branch). A row whose release has
no tag yet is not checked. Nor is a row for a release tagged before the table itself was added:
those rows were written afterwards, about releases that had already shipped. A row no commit can be
found for is reported, not passed. The change text is the row's key: a cell that keeps its text and
loses a `#<number>: ` prefix still traces to the row's first commit, and a cell reworded after its
release traces to the rewording commit.

Two kinds of row cannot be traced to a commit their release contains: a shipped row whose change cell
was reworded, and a row added after its release was tagged (a fragment the relabel moved, or a missing
or wrong row of a shipped change added by hand). TRACES_FILE names, for such a row, the full commit that
shipped its change (on main, or the cherry-pick on a release branch); the check then requires the
release to contain that commit instead. A row whose entry a change adds, edits or removes counts as a
row that change touched. A broken entry (not `<40-character commit> <change text>`, a second entry for
the same row, a commit in neither HEAD's history nor a release's, or text that matches no row) fails a
push to main and a change that edits the page or the file, and is a warning on any other change.

A Release cell that is neither a release number nor `pending` fails, so a misspelt label is not
skipped, and so does one that is `pending`, on every run: a breaking change that has not shipped goes
in a fragment. The table's rows must run newest first: a row labelled a newer release than a row above
it is reported, since a reader upgrading reads the top of the table.

A fragment holds the row's `change` and `meets` cells; the site build renders each as a `pending` row on
top of the table (scripts/render_upgrade_pending.py). A fragment's commit is the commit that added the
file (fragment_commit). A fragment fails once a release contains it (fragment_release: the release's tag
contains that commit, or its own tree holds the change text, as a fragment or a table row), naming the
release the relabel moves it under. On a push to main, or a local run with no base to compare with, a
fragment whose first such release was tagged less than PENDING_GRACE_HOURS ago is a warning instead,
while the release job's relabel pull request is in review; once the window passes it fails. A change
that leaves the fragment alone only warns. A change that removes the text of a fragment a release
already contains fails (removed_fragment_problems): to reword it, add the new text as a row labelled
with the release and name its shipped commit in TRACES_FILE, which excuses one removed fragment of that
release; to drop it, let the relabel move it and remove the row in a later change. The rule also reads
open release candidates (the pipeline's `staging_*` tags on main that the newest release does not
contain): a change that removes a fragment such a candidate contains fails until that release is
tagged, since the release will ship the old text, and no trace entry excuses it. A push to main has no
base to compare with, so this part runs on pull requests, merge groups and local runs only. A fragment
whose change text is also a table row's or another fragment's fails, and so does one that is malformed
(parse_fragment): a name that is not `<slug>.yaml`, a key other than `change` and `meets` (an
`origin` key included: a fragment's adding commit is its origin), or a cell over CELL_WORD_LIMIT words or
with a `|`.

The check needs the history and the release tags, so it fails on a shallow clone or one with no
release tag rather than pass with nothing to compare.

A wrong label fails only where it can be fixed: on a push to main, and on a pull request or
merge-queue group that adds the row or changes its label or change text. A wrong label on a row the
change did not touch is printed as a warning and the check passes, so a release cut that leaves out a
labelled row does not turn every open pull request red, nor one that edits another part of the page;
main's push run stays red until a pull request relabels the row. Rows out of order are treated the same
way: they fail a push to main and a change that edits the page, and warn on any other. Run locally, the
check compares the page with upstream/main or origin/main, whichever exists; with neither it checks the
page as a push to main does, with no base. A local run also notes the releases its rows name that have
no local tag, which it cannot check.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any

UPGRADE_PAGE = "docs/site/src/content/docs/install/upgrade.md"
TABLE_HEADING = "### Breaking changes in recent releases"
# A table row: `| <release> | <change> | ...`. The change cell is the row's stable name.
# A change that has not shipped is a fragment, rendered as a `pending` row on the site. A table row labelled
# `pending` fails; the label is still read, since older tables and older releases' trees hold such rows.
PENDING = "pending"
ROW = re.compile(rf"^\| (?P<release>\d+\.\d+\.\d+|{PENDING})\s*\| (?P<change>[^|]+?)\s*\|", re.MULTILINE)
# A commit counts as adding a row only when one of its added lines is a release row (or one an older table
# labelled `pending`) whose change cell is the change text, after an optional `#<number>: ` prefix that later
# cells dropped. So the same words in prose, in another table or inside a longer cell do not stand in for
# the row, and a row whose cell later lost the prefix still traces to its start.
# A change cell's optional `#<number>: ` prefix, which older cells carried and later ones dropped. Every
# reader of a cell drops it, and surrounding spaces, so one row reads the same everywhere.
CHANGE_PREFIX = re.compile(r"^#\d+:\s*")
TABLE_LINE = re.compile(rf"^\| (?:{PENDING}|\d+\.\d+\.\d+)\s*\|\s*(?:#\d+:\s*)?(?P<change>[^|]+?)\s*\|")
ADDED = "+"
REMOVED = "-"
RELEASE_TAG = re.compile(r"^\d+\.\d+\.\d+$")
# A release candidate: a release is cut from one of these commits on main a day or so before its tag. The
# shape is the release pipeline's own (STAGING_TAG_SHAPE_REGEX in scripts/release/common.sh).
CANDIDATE_TAG = re.compile(r"^staging_[0-9]{10}_[0-9a-f]{7}$")
CANDIDATE_GLOB = "staging_*"
# The table's lines start with this; its first two are the header (first cells RELEASE_HEADER) and the
# separator. The first line after it that does not start with this ends it, and so does a heading.
RELEASE_HEADER = ("Release", "Change")
TABLE_CELL_SEPARATOR = "|"
CELL_PREFIX = "| "
TABLE_HEADER_LINES = 2
HEADING_PREFIX = "#"
EXIT_OK = 0
EXIT_FAILED = 1
# The GitHub Actions events this check reads, and the base each one is compared with.
EVENT_NAME_ENV = "GITHUB_EVENT_NAME"
EVENT_PATH_ENV = "GITHUB_EVENT_PATH"
PULL_REQUEST_EVENT = "pull_request"
MERGE_GROUP_EVENT = "merge_group"
PUSH_EVENT = "push"
# Run outside CI, the page is compared with the first of these that exists.
LOCAL_BASE_REFS = ("upstream/main", "origin/main")
WARNING_PREFIX = "warning: "
# One entry per line, `<full commit> <change text>`; a line whose first non-blank character is `#` is
# a comment. Only a full commit is accepted: a tag name or `HEAD~1` would pass any label, and a short
# hash can turn ambiguous.
TRACES_FILE = "docs/upgrade-table-traces.txt"
TRACE_COMMENT = "#"
TRACE_COMMIT = re.compile(r"^[0-9a-f]{40}$")
TRACE_HINT = (f" If this row was reworded after its release shipped, or added after its release was tagged, "
              f"name the commit that shipped it in {TRACES_FILE} instead.")
# A release's relabel pull request needs /ok-to-test, CLA and a reviewer, so a fragment a release tagged
# this recently warns a run with no base rather than failing it. The window covers a full review day and the
# next daily release.
PENDING_GRACE_HOURS = 48
SECONDS_PER_HOUR = 3600
GRACE_NOTE = (f"warning: a release tagged under {PENDING_GRACE_HOURS} hours ago contains these fragments; "
              "the release job's relabel pull request is expected to move them into the table, and they fail "
              "once that window passes.")
WARNING_NOTE = ("warning: this change does not add or relabel these rows, so they do not fail it; "
                "main's push run fails until a pull request relabels them.")
FRAGMENT_WARNING_NOTE = ("warning: this change does not edit these fragments, so they do not fail it; main's push "
                         f"run fails on them once their release is {PENDING_GRACE_HOURS} hours old.")
UNTAGGED_NOTE = ("note: rows labelled {releases} are not checked: no such tag is here. If a release is out, "
                 "run `git fetch --tags` and check again.")
# One file per unshipped change, so two pull requests never edit the same lines (#8356). A fragment holds
# the row's two text cells; its Release cell is `pending` until the relabel moves it into the table.
FRAGMENT_DIR = "docs/upgrade-pending"
FRAGMENT_SUFFIX = ".yaml"
FRAGMENT_README = "README.md"
FRAGMENT_SLUG = re.compile(r"^[a-z0-9-]+$")
FRAGMENT_PATH = f"{FRAGMENT_DIR}/<slug>{FRAGMENT_SUFFIX}"
FRAGMENT_CHANGE = "change"
FRAGMENT_MEETS = "meets"
FRAGMENT_CELLS = (FRAGMENT_CHANGE, FRAGMENT_MEETS)
# The one-time move of `pending` table rows into fragments gave each an `origin`, the commit that added the
# row; every such fragment has shipped and moved, so a fragment's adding commit is its origin and the key is
# refused, with its own message.
RETIRED_ORIGIN = "origin"
# Batched git query settings used by _RunCache so a single check run does not spawn a subprocess per row,
# tag, or historical commit.
GIT_BIN = "git"
GIT_CMD_CAT_FILE = "cat-file"
GIT_CMD_FOR_EACH_REF = "for-each-ref"
GIT_CMD_LOG = "log"
GIT_CMD_LS_TREE = "ls-tree"
GIT_CMD_MERGE_BASE = "merge-base"
GIT_CMD_REV_LIST = "rev-list"
GIT_CMD_REV_PARSE = "rev-parse"
GIT_CMD_SHOW = "show"
GIT_CMD_TAG = "tag"
GIT_BATCH_FLAG = "--batch"
GIT_CONTAINS_FLAG = "--contains"
GIT_DIFF_FILTER_ADDED = "--diff-filter=A"
GIT_FORMAT_EMPTY_FLAG = "--format="
GIT_IS_ANCESTOR_FLAG = "--is-ancestor"
GIT_LIMIT_FLAG = "-n"
GIT_LIST_FLAG = "--list"
GIT_NAME_ONLY_FLAG = "--name-only"
GIT_NO_RENAMES_FLAG = "--no-renames"
GIT_PARENTS_FLAG = "--parents"
GIT_PATCH_FLAG = "-p"
GIT_PATH_SEPARATOR = "--"
GIT_QUIET_FLAG = "-q"
GIT_REVERSE_FLAG = "--reverse"
GIT_SHOW_TOPLEVEL_FLAG = "--show-toplevel"
GIT_STDIN_FLAG = "--stdin"
GIT_TOPO_ORDER_FLAG = "--topo-order"
GIT_VERIFY_FLAG = "--verify"
HEAD_REF = "HEAD"
TAG_REFS_PREFIX = "refs/tags"
# Strip `refs/tags/` unconditionally instead of using `refname:short`, which prepends `tags/` when a branch
# shares a tag's name. Include peeled and raw types/object IDs so non-commit tags are skipped safely.
TAG_REF_FORMAT = (
    "--format=%(refname:strip=2)%09%(creatordate:unix)%09%(*objecttype)%09%(objecttype)%09%(*objectname)%09%(objectname)"
)
LOG_COMMIT_FORMAT = "--format=%x00%H%x09%ct"
# Lookbehind keeps back-to-back empty commit headers (`\x00<sha>\t<ts>\n\x00...`) distinct; _load_row_history
# reads git log stdout in binary mode without universal-newline translation, so diff lines never begin with
# NUL at column zero and a bare `\r\x00` inside a file cannot turn into `\n\x00`.
LOG_COMMIT_RE = re.compile(r"(?:^|(?<=\n))\x00([0-9a-f]+)\t(-?\d+)(?:\n|\Z)")
GIT_COMMIT_HASH_FORMAT = "--format=%H"
DIFF_HEADER_PREFIX = "diff --git "
HUNK_HEADER_PREFIX = "@@ "
ROW_RELEASE_GROUP = "release"
LOG_TIMESTAMP_GROUP = 2
COMMIT_PEEL_SUFFIX = "^{commit}"
TREE_PEEL_SUFFIX = "^{tree}"
REF_PATH_SEPARATOR = ":"
FIELD_SEPARATOR = "\t"
COMMIT_OBJECT_TYPE = "commit"
BLOB_OBJECT_TYPE = "blob"
TREE_OBJECT_TYPE = "tree"
TAG_OBJECT_TYPE = "tag"
GIT_OBJECT_TYPES = frozenset({BLOB_OBJECT_TYPE, TREE_OBJECT_TYPE, COMMIT_OBJECT_TYPE, TAG_OBJECT_TYPE})
BATCH_HEADER_FIELDS = 3
SPECS_PER_TAG = 2
# Git raw tree modes whose objects hold text blobs (regular, executable, symlink); subtrees (40000) and
# gitlinks (160000) fall back to git show / ls-tree so behaviour stays unchanged.
BLOB_TREE_MODES = frozenset({b"100644", b"100755", b"120000"})
# Names git `ls-tree --name-only` prints verbatim without C-style quoting under default `core.quotePath`.
UNQUOTED_ENTRY_NAME = re.compile(r"^[A-Za-z0-9._-]+\Z")
CACHE_CONTEXT_NAME = "upgrade_table_run_cache"
HEX_CHARS_PER_BYTE = 2
MERGE_PARENT_COUNT_THRESHOLD = 2
FIRST_PARENT_INDEX = 1
SINGLE_COMMIT_LIMIT = "1"
TEXT_ENCODING = "utf-8"
LINE_FEED = "\n"
CARRIAGE_RETURN = "\r"
CRLF = "\r\n"
SPACE = " "
SPACE_BYTE = b" "
NUL_BYTE = b"\x00"
LINE_FEED_BYTE = b"\n"
try:
    from check_docs_prose import CELL_WORD_LIMIT, word_count
except ImportError:  # a copy of this script on its own, as the relabel's tests run it
    CELL_WORD_LIMIT = 120

    def word_count(text: str) -> int:
        return len(re.findall(r"[\w][\w'’./:-]*", text))


@dataclass(frozen=True)
class Row:
    line: int
    release: str
    change: str


@dataclass(frozen=True)
class Fragment:
    """A fragment's cells as written, each with its whitespace collapsed to single spaces so it fits on one
    table line; compared by text_key()."""
    path: str
    change: str
    meets: str


@dataclass(frozen=True)
class _TagInfo:
    created_at: str
    commit: str


@dataclass(frozen=True)
class _AncestryIndex:
    ordered_tags: tuple[str, ...]
    tag_bits: dict[str, int]
    release_mask: int
    masks: dict[str, int]


@dataclass
class _RunCache:
    """Per-run git and working-tree cache, scoped to one call tree and one working directory."""
    cwd: str
    use_ancestry: bool = False
    root: Path | None = None
    tags: dict[str, _TagInfo] | None = None
    ancestry: _AncestryIndex | None = None
    resolved_commits: dict[str, str | None] = field(default_factory=dict)
    tags_containing: dict[tuple[str, str | None], frozenset[str]] = field(default_factory=dict)
    row_commits: dict[str, tuple[str, ...]] = field(default_factory=dict)
    row_origins: dict[str, dict[str, str]] = field(default_factory=dict)
    page_diffs: dict[str, tuple[str, ...]] = field(default_factory=dict)
    files: dict[tuple[str, str], str] = field(default_factory=dict)
    working_files: dict[str, str | None] = field(default_factory=dict)
    fragment_files: dict[str | None, dict[str, str]] = field(default_factory=dict)
    tag_changes: dict[str, frozenset[str]] = field(default_factory=dict)
    adding_commits: dict[tuple[str, str], str | None] = field(default_factory=dict)
    table_added_time: int | None = None


_ACTIVE_CACHE: ContextVar[_RunCache | None] = ContextVar(CACHE_CONTEXT_NAME, default=None)


@contextmanager
def run_cache(*, use_ancestry: bool = False, fresh: bool = False) -> Iterator[_RunCache]:
    """Reuse one cache across nested calls in the same run and discard it on exit so subsequent calls in the
    same process never observe stale state after a repository edit or directory change."""
    cwd = os.getcwd()
    previous = _ACTIVE_CACHE.get()
    if not fresh and previous is not None and previous.cwd == cwd:
        if use_ancestry and not previous.use_ancestry:
            previous.use_ancestry = True
        yield previous
        return
    cache = _RunCache(cwd=cwd, use_ancestry=use_ancestry)
    token = _ACTIVE_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_CACHE.reset(token)


def _current_cache() -> _RunCache:
    cache = _ACTIVE_CACHE.get()
    assert cache is not None
    return cache


def _scoped(*, use_ancestry: bool = False, fresh: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with run_cache(use_ancestry=use_ancestry, fresh=fresh):
                return fn(*args, **kwargs)
        return wrapper
    return decorate


def _decode_text(raw: bytes) -> str:
    return raw.decode(TEXT_ENCODING).replace(CRLF, LINE_FEED).replace(CARRIAGE_RETURN, LINE_FEED)


def _cat_file_batch(specs: list[str]) -> list[tuple[str, str, bytes] | None]:
    """Read each object spec in one `git cat-file --batch` call; return `(oid, type, payload)` or None."""
    if not specs:
        return []
    payload_in = (LINE_FEED.join(specs) + LINE_FEED).encode(TEXT_ENCODING)
    raw = subprocess.run(
        [GIT_BIN, GIT_CMD_CAT_FILE, GIT_BATCH_FLAG],
        input=payload_in,
        check=True,
        capture_output=True,
    ).stdout
    results: list[tuple[str, str, bytes] | None] = []
    pos = 0
    for _ in specs:
        end = raw.index(LINE_FEED_BYTE, pos)
        header = raw[pos:end].decode(TEXT_ENCODING)
        pos = end + 1
        parts = header.rsplit(SPACE, BATCH_HEADER_FIELDS - 1)
        if len(parts) == BATCH_HEADER_FIELDS and parts[1] in GIT_OBJECT_TYPES and parts[BATCH_HEADER_FIELDS - 1].isdigit():
            oid, obj_type, size_text = parts
            size = int(size_text)
            results.append((oid, obj_type, raw[pos:pos + size]))
            pos += size + 1
        else:
            results.append(None)
    return results


def _parse_tree(tree_oid: str, raw: bytes) -> list[tuple[bytes, bytes, str]]:
    """Parse a raw git tree payload into `(mode, raw_name, hex_oid)` entries."""
    digest_len = len(tree_oid) // HEX_CHARS_PER_BYTE
    entries: list[tuple[bytes, bytes, str]] = []
    pos = 0
    length = len(raw)
    while pos < length:
        space = raw.index(SPACE_BYTE, pos)
        mode = raw[pos:space]
        nul = raw.index(NUL_BYTE, space + 1)
        raw_name = raw[space + 1:nul]
        oid_end = nul + 1 + digest_len
        entries.append((mode, raw_name, raw[nul + 1:oid_end].hex()))
        pos = oid_end
    return entries


def _repo_root(cache: _RunCache) -> Path:
    if cache.root is None:
        cache.root = Path(git(GIT_CMD_REV_PARSE, GIT_SHOW_TOPLEVEL_FLAG).strip())
    return cache.root


def _read_working_file(cache: _RunCache, path: str) -> str | None:
    if path not in cache.working_files:
        file = _repo_root(cache) / path
        cache.working_files[path] = file.read_text(encoding=TEXT_ENCODING) if file.exists() else None
    return cache.working_files[path]


def _all_tags(cache: _RunCache) -> dict[str, _TagInfo]:
    if cache.tags is None:
        tags: dict[str, _TagInfo] = {}
        for line in git(GIT_CMD_FOR_EACH_REF, TAG_REF_FORMAT, TAG_REFS_PREFIX).splitlines():
            name, created_at, peeled_type, object_type, peeled_oid, object_oid = line.split(FIELD_SEPARATOR)
            target_commit = (peeled_oid or object_oid) if (peeled_type or object_type) == COMMIT_OBJECT_TYPE else ""
            tags[name] = _TagInfo(created_at, target_commit)
        cache.tags = tags
    return cache.tags


def _ancestry_index(cache: _RunCache) -> _AncestryIndex:
    """Walk commits reachable from `HEAD` and all release tags once in topological order, recording a bitmask
    of reaching tips on each commit so ancestry and first-release queries run in O(1) without spawning git."""
    if cache.ancestry is not None:
        return cache.ancestry
    all_tags = _all_tags(cache)
    ordered = tuple(sorted(
        (name for name, info in all_tags.items() if RELEASE_TAG.match(name) and info.commit),
        key=version_key,
    ))
    tag_bits: dict[str, int] = {}
    masks: dict[str, int] = {}
    tips: set[str] = set()
    for bit_index, name in enumerate(ordered):
        bit = 1 << bit_index
        tag_bits[name] = bit
        commit = all_tags[name].commit
        masks[commit] = masks.get(commit, 0) | bit
        tips.add(commit)
    release_mask = (1 << len(ordered)) - 1
    head_result = subprocess.run(
        [GIT_BIN, GIT_CMD_REV_PARSE, GIT_VERIFY_FLAG, GIT_QUIET_FLAG, f"{HEAD_REF}{COMMIT_PEEL_SUFFIX}"],
        capture_output=True,
        text=True,
    )
    if head_result.returncode == 0 and (head := head_result.stdout.strip()):
        masks[head] = masks.get(head, 0) | (1 << len(ordered))
        tips.add(head)
    if tips:
        rev_input = LINE_FEED.join(sorted(tips)) + LINE_FEED
        out = subprocess.run(
            [GIT_BIN, GIT_CMD_REV_LIST, GIT_TOPO_ORDER_FLAG, GIT_PARENTS_FLAG, GIT_STDIN_FLAG],
            input=rev_input,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            bits = masks.get(parts[0], 0)
            if bits:
                for parent in parts[1:]:
                    masks[parent] = masks.get(parent, 0) | bits
    cache.ancestry = _AncestryIndex(ordered, tag_bits, release_mask, masks)
    return cache.ancestry


def _resolve_commit(cache: _RunCache, ref: str, index: _AncestryIndex) -> str | None:
    if ref in index.masks:
        return ref
    if ref not in cache.resolved_commits:
        result = subprocess.run(
            [GIT_BIN, GIT_CMD_REV_PARSE, GIT_VERIFY_FLAG, GIT_QUIET_FLAG, f"{ref}{COMMIT_PEEL_SUFFIX}"],
            capture_output=True,
            text=True,
        )
        cache.resolved_commits[ref] = result.stdout.strip() if result.returncode == 0 else None
    return cache.resolved_commits[ref]


def _is_ancestor_of_head_or_release(cache: _RunCache, commit: str) -> bool:
    index = _ancestry_index(cache)
    resolved = _resolve_commit(cache, commit, index)
    return resolved is not None and resolved in index.masks


def _is_ancestor_of_tag(cache: _RunCache, commit: str, tag: str) -> bool:
    if cache.use_ancestry:
        info = _all_tags(cache).get(tag)
        if info is None or not info.commit:
            return False
        index = _ancestry_index(cache)
        if (bit := index.tag_bits.get(tag)) is not None:
            resolved = _resolve_commit(cache, commit, index)
            return resolved is not None and bool(index.masks.get(resolved, 0) & bit)
    return git_ok(GIT_CMD_MERGE_BASE, GIT_IS_ANCESTOR_FLAG, commit, f"{TAG_REFS_PREFIX}/{tag}")


def _tags_containing_commit(cache: _RunCache, commit: str, glob: str | None = None) -> frozenset[str]:
    key = (commit, glob)
    if key not in cache.tags_containing:
        args = [GIT_CMD_TAG, GIT_LIST_FLAG, GIT_CONTAINS_FLAG, commit]
        if glob is not None:
            args.append(glob)
        result = subprocess.run([GIT_BIN, *args], capture_output=True, text=True)
        cache.tags_containing[key] = frozenset(result.stdout.split()) if result.returncode == 0 else frozenset()
    return cache.tags_containing[key]


def _tags_containing_set(cache: _RunCache, commit: str, tags: set[str]) -> frozenset[str]:
    if cache.use_ancestry:
        all_tags = _all_tags(cache)
        index = _ancestry_index(cache)
        if all(tag in index.tag_bits or tag not in all_tags or not all_tags[tag].commit for tag in tags):
            resolved = _resolve_commit(cache, commit, index)
            bits = index.masks.get(resolved, 0) if resolved is not None else 0
            if not bits:
                return frozenset()
            return frozenset(tag for tag in tags if bits & index.tag_bits.get(tag, 0))
    return _tags_containing_commit(cache, commit) & tags


def _load_row_history(cache: _RunCache, ref: str) -> None:
    """Walk `ref`'s patches of `UPGRADE_PAGE` once, oldest first, collecting table-touching commits, each
    row's oldest adding commit since the last commit that removed it, and (for `HEAD`) the timestamp of the
    first commit that changed the count of `TABLE_HEADING`."""
    if ref in cache.row_commits:
        return
    # Read stdout as raw bytes so Python's universal-newline decoding cannot convert a bare `\r\x00` past
    # git's 8 KB binary-sniff window into a `\n\x00` commit header delimiter.
    raw = subprocess.run(
        [GIT_BIN, GIT_CMD_LOG, LOG_COMMIT_FORMAT, GIT_REVERSE_FLAG, GIT_PATCH_FLAG,
         ref, GIT_PATH_SEPARATOR, UPGRADE_PAGE],
        check=True,
        capture_output=True,
    ).stdout.decode(TEXT_ENCODING)
    matches = list(LOG_COMMIT_RE.finditer(raw))
    commits: list[str] = []
    origins: dict[str, str] = {}
    table_time: int | None = None
    for index, match in enumerate(matches):
        commit = match.group(1)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(raw)
        body = raw[match.end():end]
        if body.startswith(LINE_FEED):
            body = body[1:]
        added: set[str] = set()
        removed: set[str] = set()
        has_table_diff = False
        added_heading = 0
        removed_heading = 0
        in_hunk = False
        for raw_line in body.split(LINE_FEED):
            line = raw_line.rstrip(CARRIAGE_RETURN)
            if line.startswith(DIFF_HEADER_PREFIX):
                in_hunk = False
                continue
            if not in_hunk:
                if line.startswith(HUNK_HEADER_PREFIX):
                    in_hunk = True
                continue
            if line.startswith(ADDED):
                content = line[1:]
                if content.startswith(CELL_PREFIX):
                    has_table_diff = True
                    if row_match := TABLE_LINE.match(content):
                        added.add(row_match[FRAGMENT_CHANGE])
                if table_time is None and TABLE_HEADING in content:
                    added_heading += content.count(TABLE_HEADING)
            elif line.startswith(REMOVED):
                content = line[1:]
                if content.startswith(CELL_PREFIX):
                    has_table_diff = True
                    if row_match := TABLE_LINE.match(content):
                        removed.add(row_match[FRAGMENT_CHANGE])
                if table_time is None and TABLE_HEADING in content:
                    removed_heading += content.count(TABLE_HEADING)
        if table_time is None and added_heading != removed_heading:
            table_time = int(match.group(LOG_TIMESTAMP_GROUP))
        if has_table_diff:
            commits.append(commit)
            for change in added:
                origins.setdefault(change, commit)
            for change in removed - added:
                origins.pop(change, None)
    cache.row_commits[ref] = tuple(commits)
    cache.row_origins[ref] = origins
    if ref == HEAD_REF and cache.table_added_time is None:
        cache.table_added_time = 0 if table_time is None else table_time


def _preload_base(cache: _RunCache, base: str) -> None:
    """Batch-read the base revision's upgrade page, trace file, and fragment directory."""
    if LINE_FEED in base:
        return
    tree_obj, page_obj, trace_obj, frag_tree_obj = _cat_file_batch([
        f"{base}{TREE_PEEL_SUFFIX}",
        f"{base}{REF_PATH_SEPARATOR}{UPGRADE_PAGE}",
        f"{base}{REF_PATH_SEPARATOR}{TRACES_FILE}",
        f"{base}{REF_PATH_SEPARATOR}{FRAGMENT_DIR}",
    ])
    if tree_obj is None:
        return
    for path, obj in ((UPGRADE_PAGE, page_obj), (TRACES_FILE, trace_obj)):
        if obj is None:
            cache.files[(base, path)] = ""
        elif obj[1] == BLOB_OBJECT_TYPE:
            cache.files[(base, path)] = _decode_text(obj[2])
    if frag_tree_obj is None or frag_tree_obj[1] != TREE_OBJECT_TYPE:
        cache.fragment_files[base] = {}
        return
    parsed: list[tuple[bytes, str, str]] = []
    for mode, raw_name, oid in _parse_tree(frag_tree_obj[0], frag_tree_obj[2]):
        try:
            name = raw_name.decode(TEXT_ENCODING)
        except UnicodeDecodeError:
            return
        if mode not in BLOB_TREE_MODES or not UNQUOTED_ENTRY_NAME.match(name):
            return
        parsed.append((mode, name, oid))
    oids = list(dict.fromkeys(oid for _, _, oid in parsed))
    blob_map = {
        oid: _decode_text(obj[2])
        for oid, obj in zip(oids, _cat_file_batch(oids))
        if obj is not None and obj[1] == BLOB_OBJECT_TYPE
    }
    if len(blob_map) != len(oids):
        return
    files: dict[str, str] = {}
    for _, name, oid in sorted(parsed, key=lambda item: item[1]):
        path = f"{FRAGMENT_DIR}/{name}"
        files[path] = blob_map[oid]
        cache.files[(base, path)] = blob_map[oid]
    cache.fragment_files[base] = files


def _preload_tag_changes(cache: _RunCache, tags: Iterable[str]) -> None:
    """Batch-read `tag_changes()` for uncached commit-pointing tags in at most two `cat-file --batch` calls."""
    all_tags = _all_tags(cache)
    missing = [tag for tag in dict.fromkeys(tags)
               if tag not in cache.tag_changes and tag in all_tags and all_tags[tag].commit]
    if not missing:
        return
    specs: list[str] = []
    for tag in missing:
        specs.append(f"{TAG_REFS_PREFIX}/{tag}{REF_PATH_SEPARATOR}{UPGRADE_PAGE}")
        specs.append(f"{TAG_REFS_PREFIX}/{tag}{REF_PATH_SEPARATOR}{FRAGMENT_DIR}")
    fetched = _cat_file_batch(specs)
    page_entries: dict[str, tuple[str, bytes] | None] = {}
    frag_entries: dict[str, list[tuple[str, str]]] = {}
    needed_blobs: dict[str, None] = {}
    skipped: set[str] = set()
    for index, tag in enumerate(missing):
        page_obj = fetched[index * SPECS_PER_TAG]
        tree_obj = fetched[index * SPECS_PER_TAG + 1]
        if page_obj is None:
            page_entries[tag] = None
        elif page_obj[1] == BLOB_OBJECT_TYPE:
            page_entries[tag] = (page_obj[0], page_obj[2])
        else:
            skipped.add(tag)
            continue
        if tree_obj is None or tree_obj[1] != TREE_OBJECT_TYPE:
            frag_entries[tag] = []
            continue
        entries: list[tuple[str, str]] = []
        for mode, raw_name, oid in _parse_tree(tree_obj[0], tree_obj[2]):
            try:
                name = raw_name.decode(TEXT_ENCODING)
            except UnicodeDecodeError:
                skipped.add(tag)
                break
            if name == FRAGMENT_README:
                continue
            slug = name[:-len(FRAGMENT_SUFFIX)] if name.endswith(FRAGMENT_SUFFIX) else ""
            if not FRAGMENT_SLUG.match(slug):
                continue
            if mode not in BLOB_TREE_MODES:
                skipped.add(tag)
                break
            entries.append((f"{FRAGMENT_DIR}/{name}", oid))
            needed_blobs.setdefault(oid, None)
        if tag not in skipped:
            frag_entries[tag] = entries
    blob_list = list(needed_blobs)
    blob_bytes = {
        oid: obj[2]
        for oid, obj in zip(blob_list, _cat_file_batch(blob_list))
        if obj is not None and obj[1] == BLOB_OBJECT_TYPE
    }
    if len(blob_bytes) != len(blob_list):
        return
    # Decode per tag and defer any tag with invalid UTF-8 to `tag_changes()` so an unreadable later tag cannot
    # block an earlier tag match in `fragment_release()`.
    page_changes_by_oid: dict[str, frozenset[str]] = {}
    failed_page_oids: set[str] = set()
    blob_texts: dict[str, str] = {}
    failed_blob_oids: set[str] = set()
    frag_change_by_pair: dict[tuple[str, str], str | None] = {}
    for tag in missing:
        if tag in skipped:
            continue
        changes: set[str] = set()
        page_entry = page_entries[tag]
        if page_entry is not None:
            oid, raw = page_entry
            if oid in failed_page_oids:
                skipped.add(tag)
                continue
            if oid not in page_changes_by_oid:
                try:
                    page_changes_by_oid[oid] = frozenset(text_key(row.change) for row in rows(_decode_text(raw)))
                except UnicodeDecodeError:
                    failed_page_oids.add(oid)
                    skipped.add(tag)
                    continue
            changes.update(page_changes_by_oid[oid])
        for path, oid in frag_entries[tag]:
            pair = (path, oid)
            if pair not in frag_change_by_pair:
                if oid in failed_blob_oids:
                    skipped.add(tag)
                    break
                if oid not in blob_texts:
                    try:
                        blob_texts[oid] = _decode_text(blob_bytes[oid])
                    except UnicodeDecodeError:
                        failed_blob_oids.add(oid)
                        skipped.add(tag)
                        break
                fragment = parse_fragment(path, blob_texts[oid])[0]
                frag_change_by_pair[pair] = text_key(fragment.change) if fragment is not None else None
            if (change := frag_change_by_pair[pair]) is not None:
                changes.add(change)
        if tag not in skipped:
            cache.tag_changes[tag] = frozenset(changes)


def _table_added_time(cache: _RunCache) -> int:
    if cache.table_added_time is None:
        _load_row_history(cache, HEAD_REF)
    assert cache.table_added_time is not None
    return cache.table_added_time


def git(*args: str) -> str:
    return subprocess.run([GIT_BIN, *args], check=True, capture_output=True, text=True).stdout


def git_ok(*args: str) -> bool:
    return subprocess.run([GIT_BIN, *args], capture_output=True).returncode == 0


def rows(text: str) -> list[Row]:
    """The table's rows, each change normalized by change_key() so every reader compares the same text."""
    found: list[Row] = []
    line = 1
    pos = 0
    for match in ROW.finditer(text):
        start = match.start()
        line += text.count(LINE_FEED, pos, start)
        pos = start
        found.append(Row(line, match[ROW_RELEASE_GROUP], change_key(match[FRAGMENT_CHANGE])))
    return found


def release_tags() -> set[str]:
    with run_cache() as cache:
        return {tag for tag in _all_tags(cache) if RELEASE_TAG.match(tag)}


def open_candidates(tags: set[str]) -> list[str]:
    """The release candidates on this history that the newest release does not contain, oldest first.

    The pipeline tags candidates on main and cuts each release from one, so the newest release contains
    every earlier candidate on main. A candidate tag off main is not one the pipeline made, and is not read.
    """
    newest = max(tags, key=version_key)
    listed = git("tag", "--list", "--merged", "HEAD", "--no-merged", f"refs/tags/{newest}", CANDIDATE_GLOB).split()
    return sorted(tag for tag in listed if CANDIDATE_TAG.match(tag))


def row_commits(ref: str = HEAD_REF) -> list[str]:
    """The commits in `ref`'s history whose diff of the page adds or removes a table line, oldest first."""
    with run_cache() as cache:
        _load_row_history(cache, ref)
        return list(cache.row_commits[ref])


def page_diff(commit: str) -> list[str]:
    with run_cache() as cache:
        if commit not in cache.page_diffs:
            cache.page_diffs[commit] = tuple(
                git(GIT_CMD_SHOW, GIT_FORMAT_EMPTY_FLAG, commit, GIT_PATH_SEPARATOR, UPGRADE_PAGE).splitlines()
            )
        return list(cache.page_diffs[commit])


def row_commit(change: str, ref: str = HEAD_REF) -> str | None:
    """The oldest commit that adds a table row holding `change` since the last commit that removed it."""
    with run_cache() as cache:
        _load_row_history(cache, ref)
        return cache.row_origins[ref].get(change)


def first_release_containing(commit: str) -> str | None:
    with run_cache() as cache:
        if cache.use_ancestry:
            index = _ancestry_index(cache)
            if commit in index.masks:
                bits = index.masks[commit] & index.release_mask
                return index.ordered_tags[(bits & -bits).bit_length() - 1] if bits else None
    tags = [tag for tag in git(GIT_CMD_TAG, GIT_CONTAINS_FLAG, commit).split() if RELEASE_TAG.match(tag)]
    return min(tags, key=version_key) if tags else None


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.split("."))


def change_key(change: str) -> str:
    """A change cell's text as the diff reader matches it: no surrounding spaces, no `#<number>: ` prefix."""
    return CHANGE_PREFIX.sub("", change.strip())


def text_key(change: str) -> str:
    """change_key() with runs of whitespace as one space: how a fragment's change text is compared with a
    table row's or another fragment's. A fragment's cells are written with their whitespace collapsed and a
    row's are not, so only this key matches them either way. For comparison only: rows and fragments are
    written as they are."""
    return " ".join(change_key(change).split())


@_scoped()
def recorded_rewords(base: str, traced: dict[str, str]) -> list[Row]:
    """The rows this change adds to the table with a TRACES_FILE entry: each is a recorded reword, and excuses
    one removed fragment of its release (removed_fragment_problems), since the check cannot tell which new
    row an old fragment became.

    A row whose text a fragment of the base holds is that fragment moved into the table, not a reword,
    and excuses nothing."""
    base_texts = {row.change for row in rows(page_at(base))}
    moved = {text_key(fragment.change) for fragment in fragments(base)[0]}
    return [row for row in page_rows()
            if row.change not in base_texts and row.change in traced and text_key(row.change) not in moved]


def table_lines(lines: list[str]) -> tuple[int | None, list[int]]:
    """The breaking-changes table's heading line and its lines (header rows first), as indexes into `lines`;
    (None, []) with no heading."""
    start = next((i for i, line in enumerate(lines) if line.strip() == TABLE_HEADING), None)
    if start is None:
        return None, []
    # The table starts at its header row (first cells "Release" and "Change") and ends at the first line
    # after it that does not start with `|`, so another table or `|` line under the same heading, before
    # or after it, is not read. A heading with no such table is reported, so a renamed header is not skipped.
    table = []
    for number in range(start + 1, len(lines)):
        line = lines[number]
        if line.startswith(HEADING_PREFIX):
            break
        if not table:
            cells = tuple(cell.strip() for cell in line.split(TABLE_CELL_SEPARATOR)[1:len(RELEASE_HEADER) + 1])
            if line.startswith(TABLE_CELL_SEPARATOR) and cells == RELEASE_HEADER:
                table.append(number)
        elif line.startswith(TABLE_CELL_SEPARATOR):
            table.append(number)
        else:
            break
    return start, table


def table_rows(text: str) -> list[Row]:
    """rows() of the breaking-changes table alone: a `| x.y.z |` line in another table on the page is not one."""
    _, table = table_lines(text.split("\n"))
    body = {number + 1 for number in table[TABLE_HEADER_LINES:]}
    return [row for row in rows(text) if row.line in body]


def pending_row_problem(line: int, change: str) -> str:
    """Why a row labelled `pending` fails, in the table (release_cell_problems) or anywhere else on the page
    (problems): a change that has not shipped is a fragment."""
    return (f"{UPGRADE_PAGE}:{line}: the row \"{change}\" is labelled {PENDING} in the table; a breaking change that "
            f"hasn't shipped goes in {FRAGMENT_PATH} (see {FRAGMENT_DIR}/{FRAGMENT_README}), and the release job's "
            "relabel moves it into the table once a release contains it")


def release_cell_problems() -> list[str]:
    """The rows of the breaking-changes table whose Release cell is not a release number: a `pending` one, which
    belongs in a fragment, or any other text."""
    found = []
    lines = working_file_lines()
    start, table = table_lines(lines)
    if start is None:
        return found
    if len(table) < TABLE_HEADER_LINES:
        header = " | ".join(RELEASE_HEADER)
        return [f"{UPGRADE_PAGE}:{start + 1}: no table under \"{TABLE_HEADING}\" starts with the header "
                f"\"| {header} |\", so its Release cells cannot be checked"]
    for number in table[TABLE_HEADER_LINES:]:
        cells = lines[number].split(TABLE_CELL_SEPARATOR)
        cell = cells[1].strip()
        if cell == PENDING:
            found.append(pending_row_problem(number + 1, change_key(cells[2]) if len(cells) > 2 else ""))
        elif not RELEASE_TAG.match(cell):
            found.append(f"{UPGRADE_PAGE}:{number + 1}: the Release cell \"{cell}\" is not a release number, so "
                         "the row cannot be checked")
        elif not ROW.match(lines[number]):
            # The table is out of Prettier (#6286), so its spacing isn't normalised: a row ROW can't read would
            # skip every check, so it is reported rather than passed.
            found.append(f"{UPGRADE_PAGE}:{number + 1}: the row is not written as \"| <release> | <change> | ... |\" "
                         f"with one space after each \"|\", so the check cannot read it")
    # The table ends at the first line that doesn't start with "|" (table_lines). A row indented before its
    # "|" ends it there, and it and every row below it would skip every check, the relabel included (#6429).
    after = table[-1] + 1
    if after < len(lines) and lines[after][:1].isspace() and lines[after].lstrip().startswith(TABLE_CELL_SEPARATOR):
        found.append(f"{UPGRADE_PAGE}:{after + 1}: the row starts with a space before its \"|\", which ends the "
                     f"table there, so the check cannot read it or any row below it")
    return found


def pending_key(change: str) -> str:
    """The order the site shows fragments in as `pending` rows (scripts/render_upgrade_pending.py), and the
    relabel adds one release's moved rows in: their change text without a `#<number>: ` prefix or backticks,
    case-folded."""
    return CHANGE_PREFIX.sub("", change).replace("`", "").casefold()


def order_problems(text: str) -> list[str]:
    """Where the table's rows are out of order: each row labelled a newer release than a row above it, since a
    reader upgrading to the newest release reads the top of the table and a newer row below an older one is
    one they miss. A row that is not labelled with a release fails release_cell_problems and is not placed."""
    found = []
    above: Row | None = None
    for row in table_rows(text):
        if not RELEASE_TAG.match(row.release):
            continue
        if above is not None and version_key(row.release) > version_key(above.release):
            found.append(f"{UPGRADE_PAGE}:{row.line}: the row \"{row.change}\" is labelled {row.release} but sits "
                         f"below a {above.release} row (line {above.line}); the table runs newest first, so move it up")
        if above is None or version_key(row.release) <= version_key(above.release):
            above = row
    return found


def tag_time(tag: str) -> int:
    with run_cache() as cache:
        info = _all_tags(cache).get(tag)
        return int(info.created_at if info is not None else "")


def file_at(ref: str, path: str) -> str:
    with run_cache() as cache:
        key = (ref, path)
        if key not in cache.files:
            result = subprocess.run(
                [GIT_BIN, GIT_CMD_SHOW, f"{ref}{REF_PATH_SEPARATOR}{path}"],
                capture_output=True,
                text=True,
            )
            cache.files[key] = result.stdout if result.returncode == 0 else ""
        return cache.files[key]


def page_at(tag: str) -> str:
    return file_at(tag, UPGRADE_PAGE)


def working_file(path: str) -> str:
    with run_cache() as cache:
        text = _read_working_file(cache, path)
        return "" if text is None else text


def trace_entries(text: str) -> tuple[dict[str, tuple[int, str]], list[str]]:
    """The well-formed entries of a TRACES_FILE text (change text -> (line, commit)), and the malformed."""
    entries: dict[str, tuple[int, str]] = {}
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(TRACE_COMMENT):
            continue
        where = f"{TRACES_FILE}:{number}"
        parts = stripped.split(None, 1)
        if len(parts) < 2 or not TRACE_COMMIT.match(parts[0]):
            found.append(f"{where}: an entry is `<full 40-character commit> <change text>`")
        elif change_key(parts[1]) in entries:
            found.append(f"{where}: a second entry for \"{change_key(parts[1])}\"; keep one")
        else:
            entries[change_key(parts[1])] = (number, parts[0])
    return entries, found


@_scoped(use_ancestry=True)
def traces() -> tuple[dict[str, str], list[str]]:
    """TRACES_FILE's usable entries (a row's change text -> commit), and what is wrong with the file."""
    entries, found = trace_entries(working_file(TRACES_FILE))
    if not entries:
        return {}, found
    changes = {row.change.strip(): row.change for row in page_rows()}
    cache = _current_cache()
    usable: dict[str, str] = {}
    for change, (number, commit) in entries.items():
        where = f"{TRACES_FILE}:{number}"
        if not _is_ancestor_of_head_or_release(cache, commit):
            found.append(f"{where}: {commit} is not a commit in this history or in a release's")
        elif change not in changes:
            found.append(f"{where}: no row of the table has the change text \"{change}\"; remove the entry")
        else:
            usable[changes[change]] = commit
    return usable, found


@_scoped()
def clone_problem() -> str | None:
    """Why this clone cannot check anything, or None: it fails the run on every event."""
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        return ("the clone is shallow: fetch the full history (fetch-depth: 0) so the commits that added "
                "the rows can be found")
    if not release_tags():
        return ("no release tag (<major>.<minor>.<patch>) is present: fetch the tags so the rows can be "
                "checked against the releases they name")
    return None


def working_file_lines() -> list[str]:
    with run_cache() as cache:
        text = _read_working_file(cache, UPGRADE_PAGE)
        if text is None:
            return (_repo_root(cache) / UPGRADE_PAGE).read_text(encoding=TEXT_ENCODING).splitlines()
        return text.splitlines()


def page_rows() -> list[Row]:
    # The page as it is in the working tree, so the check reads an edit before it is committed.
    return rows(working_file(UPGRADE_PAGE))


@_scoped(use_ancestry=True)
def problems(traced: dict[str, str]) -> list[tuple[Row, str]]:
    tags = release_tags()
    found = []
    table_time = _table_added_time(_current_cache())
    # A `pending` row in the table fails release_cell_problems; one anywhere else on the page (after the
    # table's end, say) is reported here, so no `pending` row escapes, and main() fails it on every run too.
    in_table = {row.line for row in table_rows(working_file(UPGRADE_PAGE))}
    for row in page_rows():
        if row.release == PENDING:
            if row.line not in in_table:
                found.append((row, pending_row_problem(row.line, row.change)))
            continue
        if row.release not in tags or tag_time(row.release) < table_time:
            continue
        if problem := labelled_row_problem(row, traced):
            found.append((row, problem))
    return found


@_scoped()
def labelled_row_problem(row: Row, traced: dict[str, str]) -> str | None:
    """Why a row labelled with a tagged release is wrong, or None when that release contains it.

    The release job's relabel (relabel_upgrade_table_pending.py) asks this of each row it would move into
    the table, and leaves the fragment in place rather than write one this rejects.
    """
    cache = _current_cache()
    where = f"{UPGRADE_PAGE}:{row.line}"
    if row.change in traced:
        if _is_ancestor_of_tag(cache, traced[row.change], row.release):
            return None
        return (f"{where}: the row \"{row.change}\" is labelled {row.release}, but {row.release} "
                f"does not contain {traced[row.change][:12]}, the commit {TRACES_FILE} names for it")
    commit = row_commit(row.change)
    if commit is None:
        return (f"{where}: no commit in this history adds the row \"{row.change}\", so its "
                f"{row.release} label cannot be checked")
    if _is_ancestor_of_tag(cache, commit, row.release):
        return None
    if any(tagged.change == row.change for tagged in rows(page_at(row.release))):
        return None
    first = first_release_containing(commit)
    fix = (f"Relabel it as {first}, the first release that contains it." if first else
           f"No release contains it yet: move it to {FRAGMENT_PATH}, which the release job's relabel moves into "
           "the table once a release does.")
    return (f"{where}: the row \"{row.change}\" is labelled {row.release}, but {row.release} "
            f"does not contain {commit[:12]}, the commit that added it. {fix}"
            + TRACE_HINT)


def fragment_files(ref: str | None = None) -> dict[str, str]:
    """The entries of FRAGMENT_DIR (path from the top of the repository -> text), in the working tree, or at
    `ref`; {} with no such directory. A directory in it reads as empty text."""
    with run_cache() as cache:
        if ref in cache.fragment_files:
            return dict(cache.fragment_files[ref])
        if ref is None:
            folder = _repo_root(cache) / FRAGMENT_DIR
            files: dict[str, str] = {}
            if folder.is_dir():
                for entry in sorted(folder.iterdir()):
                    path = f"{FRAGMENT_DIR}/{entry.name}"
                    if entry.is_file():
                        text = entry.read_text(encoding=TEXT_ENCODING)
                        cache.working_files.setdefault(path, text)
                        files[path] = text
                    else:
                        files[path] = ""
            cache.fragment_files[None] = files
            return dict(files)
        listed = git(GIT_CMD_LS_TREE, GIT_NAME_ONLY_FLAG, ref, GIT_PATH_SEPARATOR, f"{FRAGMENT_DIR}/").splitlines()
        files = {path: file_at(ref, path) for path in sorted(listed)}
        cache.fragment_files[ref] = files
        return dict(files)


def fragment_row(release: str, fragment: Fragment) -> str:
    """A fragment as a line of the table, labelled `release` (`pending` on the site, a release once moved)."""
    return f"{CELL_PREFIX}{release} {CELL_PREFIX}{fragment.change} {CELL_PREFIX}{fragment.meets} {TABLE_CELL_SEPARATOR}"


def parse_fragment(path: str, text: str) -> tuple[Fragment | None, list[str]]:
    """The fragment a file holds, or None and what is wrong with it."""
    name = Path(path).name
    slug = name[:-len(FRAGMENT_SUFFIX)] if name.endswith(FRAGMENT_SUFFIX) else ""
    if not FRAGMENT_SLUG.match(slug):
        return None, [f"{path}: a fragment is named <slug>{FRAGMENT_SUFFIX}, its slug lowercase letters, digits "
                      f"and hyphens; only fragments and {FRAGMENT_README} belong in {FRAGMENT_DIR}"]
    import yaml  # only a tree with a fragment needs PyYAML

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        return None, [f"{path}: not valid YAML: {' '.join(str(error).split())}"]
    keys = " and ".join(FRAGMENT_CELLS)
    if not isinstance(data, dict):
        return None, [f"{path}: a fragment is a YAML mapping of the keys {keys}"]
    found = []
    if RETIRED_ORIGIN in data:
        found.append(f"{path}: `{RETIRED_ORIGIN}` is no longer used; a fragment's adding commit is its origin, so "
                     "remove the key")
    unknown = sorted(str(key) for key in data if key not in FRAGMENT_CELLS and key != RETIRED_ORIGIN)
    if unknown:
        found.append(f"{path}: unknown key {', '.join(unknown)}; a fragment holds {keys} only")
    cells = {}
    for key in FRAGMENT_CELLS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            found.append(f"{path}: `{key}` is missing or not text; it is the row's {key} cell")
            continue
        cells[key] = " ".join(value.split())
        if TABLE_CELL_SEPARATOR in cells[key]:
            found.append(f"{path}: `{key}` holds a `{TABLE_CELL_SEPARATOR}`, which would split the table cell; "
                         "reword it")
        if (words := word_count(cells[key])) > CELL_WORD_LIMIT:
            found.append(f"{path}: `{key}` is {words} words; a table cell holds at most {CELL_WORD_LIMIT}")
    if found:
        return None, found
    return Fragment(path, cells[FRAGMENT_CHANGE], cells[FRAGMENT_MEETS]), []


def fragments(ref: str | None = None) -> tuple[list[Fragment], list[tuple[str, str]]]:
    """The well-formed fragments of the working tree (or of `ref`), and (path, problem) for each malformed one."""
    found, malformed = [], []
    for path, text in fragment_files(ref).items():
        if Path(path).name == FRAGMENT_README:
            continue
        fragment, wrong = parse_fragment(path, text)
        if fragment is not None:
            found.append(fragment)
        malformed.extend((path, problem) for problem in wrong)
    return found, malformed


def adding_commit(path: str, ref: str = HEAD_REF) -> str | None:
    """The newest commit in `ref`'s history that added `path`; None when none did.

    The newest, not the oldest: the relabel deletes a fragment it moves, so a later change can use the
    same slug again, and the commit that added the earlier file is not this one's. Renames are not
    followed: git guesses them by similarity, and two short fragments look alike, so a new fragment
    added beside a deleted one would take the deleted one's commit."""
    with run_cache() as cache:
        key = (ref, path)
        if key not in cache.adding_commits:
            commits = git(
                GIT_CMD_LOG, GIT_LIMIT_FLAG, SINGLE_COMMIT_LIMIT, GIT_COMMIT_HASH_FORMAT,
                GIT_DIFF_FILTER_ADDED, GIT_NO_RENAMES_FLAG, ref, GIT_PATH_SEPARATOR, path,
            ).split()
            cache.adding_commits[key] = commits[0] if commits else None
        return cache.adding_commits[key]


def fragment_commit(fragment: Fragment, ref: str = HEAD_REF) -> str | None:
    """The commit a fragment's change shipped in: the commit that added it (adding_commit)."""
    return adding_commit(fragment.path, ref)


def tag_changes(tag: str) -> frozenset[str]:
    """The change texts a release's own tree holds, its table's rows and its fragments, by text_key()."""
    with run_cache() as cache:
        if tag not in cache.tag_changes:
            cache.tag_changes[tag] = frozenset(
                {text_key(row.change) for row in rows(page_at(tag))}
                | {text_key(f.change) for f in fragments(tag)[0]}
            )
        return cache.tag_changes[tag]


def fragment_release(fragment: Fragment, tags: set[str], ref: str = HEAD_REF) -> tuple[str, bool] | None:
    """The first release, in version order, that contains a fragment, and whether by its commit
    (fragment_commit); None while no release does.

    A release contains it when its tag contains the fragment's commit, or when its own tree holds the
    change text, as a fragment or a table row (a change cherry-picked to the release branch). The relabel
    (relabel_upgrade_table_pending.py) calls this too, so it moves what this check fails on."""
    with run_cache() as cache:
        ordered = sorted(tags, key=version_key)
        if not ordered:
            return None
        commit = fragment_commit(fragment, ref)
        containing = _tags_containing_set(cache, commit, tags) if commit else frozenset()
        first_by_commit = next((i for i, tag in enumerate(ordered) if tag in containing), len(ordered))
        _preload_tag_changes(cache, ordered[:first_by_commit])
        wanted = text_key(fragment.change)
        for tag in ordered:
            if tag in containing:
                return tag, True
            if wanted in tag_changes(tag):
                return tag, False
        return None


@_scoped()
def fragment_problem(fragment: Fragment, tags: set[str]) -> str | None:
    """Why a fragment must be moved into the table (fragment_release names the release), or None."""
    shipping = fragment_release(fragment, tags)
    if shipping is None:
        return None
    tag, by_commit = shipping
    commit = fragment_commit(fragment) or ""
    shipped = f"{commit[:12]}, the commit that added it" if by_commit else "its change text in its own tree"
    return (f"{fragment.path}: the fragment \"{fragment.change}\" is still pending, but {tag} contains {shipped}. "
            f"The release job's relabel pull request moves it into the table as a {tag} row; if that pull "
            "request is stuck, whoever owns the release workflow re-runs scripts/release/open_upgrade_relabel_pr.sh.")


@_scoped()
def fragment_in_grace(fragment: Fragment, tags: set[str]) -> bool:
    """Whether the first release containing a fragment was tagged under PENDING_GRACE_HOURS ago."""
    shipping = fragment_release(fragment, tags)
    return shipping is not None and time.time() - tag_time(shipping[0]) < PENDING_GRACE_HOURS * SECONDS_PER_HOUR


def duplicate_fragment_problems(found: list[Fragment]) -> list[tuple[tuple[str, ...], str]]:
    """(paths, problem) for each fragment whose change text a table row or an earlier fragment already has: a
    change has one row, and the change text is its key. The paths are every fragment in the collision, so
    a change that edits either one is charged with it."""
    table = {text_key(row.change) for row in table_rows(working_file(UPGRADE_PAGE))}
    seen: dict[str, str] = {}
    problems_ = []
    for fragment in found:
        key = text_key(fragment.change)
        if key in table:
            problems_.append(((fragment.path,), f"{fragment.path}: the change text \"{fragment.change}\" is also a "
                                                f"row of the table in {UPGRADE_PAGE}; a change has one row"))
        elif key in seen:
            problems_.append(((fragment.path, seen[key]), f"{fragment.path}: the change text \"{fragment.change}\" "
                                                          f"is also {seen[key]}'s; a change has one row"))
        else:
            seen[key] = fragment.path
    return problems_


@_scoped(use_ancestry=True)
def fragment_findings(base: str | None, tags: set[str]) -> tuple[list[str], list[str], list[str]]:
    """The fragment problems that fail this run, those that only warn it, and those a fresh release graces.

    As for a table row's label, a problem fails only where it can be fixed: on a push to main (no base), and on a
    change that edits the fragment (or, for a change text the table also has, the page). On a push, a
    fragment a release tagged under PENDING_GRACE_HOURS ago contains warns while the relabel is in review."""
    found, malformed = fragments()
    page_changed = base is None or page_at(base) != working_file(UPGRADE_PAGE)
    failed: list[str] = []
    warned: list[str] = []
    graced: list[str] = []

    def changed(path: str) -> bool:
        return base is None or file_at(base, path) != working_file(path)

    def sort(path: str, problem: str, touched: bool = False) -> None:
        (failed if touched or changed(path) else warned).append(problem)

    for path, problem in malformed:
        sort(path, problem)
    for paths, problem in duplicate_fragment_problems(found):
        sort(paths[0], problem, page_changed or any(changed(path) for path in paths))
    for fragment in found:
        if problem := fragment_problem(fragment, tags):
            if base is None and fragment_in_grace(fragment, tags):
                graced.append(problem)
            else:
                sort(fragment.path, problem)
    return failed, warned, graced


@_scoped()
def removed_fragment_problems(base: str, tags: set[str], traced: dict[str, str],
                              recorded: list[Row] | None = None) -> list[str]:
    """The fragments of the base that a release, or an open release candidate, already contains and whose
    change text this change removes.

    A reword of such a fragment would otherwise pass, since the new text is a new fragment no release
    contains. The text counts as kept while a fragment or a table row still has it, so the relabel's own move
    passes. A row this change adds labelled with that release, with a TRACES_FILE entry, excuses one such
    fragment, which is how a reword is recorded; the release-row check then requires the release to contain
    the entry's commit. `recorded` (recorded_rewords) is used up as fragments are excused."""
    base_fragments, _ = fragments(base)
    if not base_fragments:
        return []
    cache = _current_cache()
    current = page_rows()
    texts = {text_key(fragment.change) for fragment in fragments()[0]} | {text_key(row.change) for row in current}
    recorded = recorded_rewords(base, traced) if recorded is None else recorded
    candidates = None  # read once, and only if a removed fragment is in no release
    found = []
    for fragment in base_fragments:
        if text_key(fragment.change) in texts:
            continue
        shipping = fragment_release(fragment, tags, base)
        if shipping is None:
            candidates = open_candidates(tags) if candidates is None else candidates
            commit = fragment_commit(fragment, base)
            containing = (
                _tags_containing_commit(cache, commit, CANDIDATE_GLOB)
                if commit and candidates else frozenset()
            )
            first_by_commit = next((i for i, tag in enumerate(candidates) if tag in containing), len(candidates))
            _preload_tag_changes(cache, candidates[:first_by_commit])
            wanted = text_key(fragment.change)
            candidate = next((tag for tag in candidates
                              if tag in containing or wanted in tag_changes(tag)), None)
            if candidate is not None:
                found.append(f"{fragment.path}: this change removes the fragment \"{fragment.change}\", which the "
                             f"release candidate {candidate} already contains, so its release ships the old text. "
                             "Keep it until that release is tagged and the release job's relabel moves it into "
                             "the table.")
            continue
        tag, _ = shipping
        match = next((new for new in recorded if new.release == tag), None)
        if match is not None:
            recorded.remove(match)
            continue
        found.append(f"{fragment.path}: this change removes the fragment \"{fragment.change}\", which {tag} already "
                     f"contains. Leave it for the release job's relabel, which moves it into the table as a {tag} "
                     f"row, and reword or drop the row in a later change; or reword it now as a {tag} row of the "
                     f"table, with its shipped commit for the new text in {TRACES_FILE}.")
    return found


def comparison_base() -> str | None:
    """The commit this run's page is compared with, or None when every wrong label fails the run (a
    fragment a release tagged under PENDING_GRACE_HOURS ago contains only warns)."""
    event = os.environ.get(EVENT_NAME_ENV, "")
    if event == PUSH_EVENT:
        return None
    if event in (PULL_REQUEST_EVENT, MERGE_GROUP_EVENT):
        # A pull request runs on its merge commit, whose first parent is the base it merges into.
        if event == PULL_REQUEST_EVENT:
            parents = git(GIT_CMD_REV_LIST, GIT_PARENTS_FLAG, GIT_LIMIT_FLAG, SINGLE_COMMIT_LIMIT, HEAD_REF).split()
            if len(parents) > MERGE_PARENT_COUNT_THRESHOLD:
                return parents[FIRST_PARENT_INDEX]
        payload = json.loads(Path(os.environ.get(EVENT_PATH_ENV, "")).read_text(encoding="utf-8"))
        if event == MERGE_GROUP_EVENT:
            return payload["merge_group"]["base_sha"]
        return payload["pull_request"]["base"]["sha"]
    for ref in LOCAL_BASE_REFS:
        if git_ok("rev-parse", "--verify", "-q", ref):
            return git("merge-base", "HEAD", ref).strip()
    return None


@_scoped(use_ancestry=True, fresh=True)
def main() -> int:
    unusable = clone_problem()
    if unusable:
        print(unusable, file=sys.stderr)
        return EXIT_FAILED
    if not os.environ.get(EVENT_NAME_ENV):
        untagged = sorted({row.release for row in page_rows()} - release_tags() - {PENDING})
        if untagged:
            print(UNTAGGED_NOTE.format(releases=", ".join(untagged)), file=sys.stderr)
    traced, trace_problems = traces()
    found = problems(traced)
    cells = release_cell_problems()
    base = comparison_base()
    if base is not None:
        _preload_base(_current_cache(), base)
    # Rows out of newest-first order fail a push to main and a change that edits the page, and warn on any
    # other: a disorder that reached main some other way doesn't turn every open pull request red.
    order = order_problems(working_file(UPGRADE_PAGE))
    if base is not None and page_at(base) == working_file(UPGRADE_PAGE):
        warned_order, order = order, []
    else:
        warned_order = []
    # The rows the base already had, with the same label, change text and trace entry: this change did not
    # touch them.
    untouched = {(row.release, row.change) for row in rows(page_at(base))} if base is not None else set()
    base_entries = trace_entries(file_at(base, TRACES_FILE))[0] if base is not None else {}
    entries = trace_entries(working_file(TRACES_FILE))[0]
    for row, _ in found:
        if base_entries.get(row.change.strip(), (0, ""))[1] != entries.get(row.change.strip(), (0, ""))[1]:
            untouched.discard((row.release, row.change))
    # A `pending` row fails every run, as one in the table does (release_cell_problems).
    warned = [problem for row, problem in found if (row.release, row.change) in untouched and row.release != PENDING]
    failed = [problem for row, problem in found if (row.release, row.change) not in untouched or row.release == PENDING]
    for problem in warned:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    if warned:
        print(WARNING_NOTE, file=sys.stderr)
    # A broken entry fails a push to main and a change that edits the page or the file, and warns on any other.
    if base is not None and (page_at(base), file_at(base, TRACES_FILE)) == (working_file(UPGRADE_PAGE),
                                                                             working_file(TRACES_FILE)):
        warned_traces, failed_traces = trace_problems, []
    else:
        warned_traces, failed_traces = [], trace_problems
    for problem in warned_traces + warned_order:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    fragment_failed, fragment_warned, fragment_graced = fragment_findings(base, release_tags())
    # A change that removes the text of a fragment a release or an open candidate already contains fails; a
    # push has no base, so it is not read there.
    removed_fragments = removed_fragment_problems(base, release_tags(), traced) if base is not None else []
    for problem in fragment_warned + fragment_graced:
        print(WARNING_PREFIX + problem, file=sys.stderr)
    if fragment_warned:
        print(FRAGMENT_WARNING_NOTE, file=sys.stderr)
    if fragment_graced:
        print(GRACE_NOTE, file=sys.stderr)
    fragment_failed += removed_fragments
    for problem in failed + failed_traces + cells + order + fragment_failed:
        print(problem, file=sys.stderr)
    return EXIT_FAILED if failed or failed_traces or cells or order or fragment_failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

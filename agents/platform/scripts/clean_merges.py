"""The track record: clean merges of each kind of fix, per repository and environment, from the post-merge records.

The post-merge check (designed in gke-labs/kube-agents#5054) keeps one
row per fix pull request in Session KV's ``post_merge_records`` table. This
module only reads that table; the writers own its schema. A merge is clean
when all of these hold for its row:

- ``outcome`` is ``verified_fixed`` for recipe kinds (applied, healthy, and the
  finding gone) or ``verified_healthy`` for ``risk:`` kinds (applied and healthy
  through the check window);
- ``human_edited`` is ``0``: no commit but the agent's and no change request
  before the merge. A row that has not recorded it yet does not count;
- ``reverted_at`` is empty, or more than :data:`REVERT_WINDOW` after
  ``merged_at``.

DECIDED (alternative: count only merges whose window has closed): a clean merge
counts as soon as it is verified, and stops counting if it is reverted inside
the window; stepping down a kind that was already offered is the revert path's
job. That keeps the loop testable in days rather than weeks. ``settled`` is the
subset whose window has already closed at ``now``, for a reader that wants to
wait it out.

Merges are counted per ``(repository, kind, environment)``: a customer keeps a
workload repository, a cluster repository and many more per business group, and
trust earned in one of them says nothing about another. Repositories are compared
by :func:`repo_key`, so ``https://github.com/org/infra.git``,
``git@github.com:org/infra`` and ``https://github.com/org/infra`` are one. A record without a repository or a kind
is not counted; one without an environment counts under ``""``. Environments
are compared lower-case and stripped, as the post-merge check stores them.

A ``(repository, kind, environment)`` is ``ready`` with :data:`CLEAN_MERGES_NEEDED`
clean merges on at least :data:`DAYS_NEEDED` different UTC days, so a single burst
does not earn it.

``session_kv_server.py`` serves :func:`track_record` as
``GET /v1/post-merge/clean-merges``. No HTTP here. It reads and never writes,
and nothing user-visible depends on it until a caller does.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import repo_ref

RECORDS_TABLE = "post_merge_records"
VERIFIED_FIXED = "verified_fixed"
VERIFIED_HEALTHY = "verified_healthy"
RISK_KIND_PREFIX = "risk:"
REVERT_WINDOW = timedelta(days=7)
CLEAN_MERGES_NEEDED = 5
DAYS_NEEDED = 2

# The columns this reader needs. A table without one of them cannot say which
# merges are clean, so it is an error rather than a count of zero.
REQUIRED_COLUMNS = ("repo", "kind", "environment", "outcome", "merged_at", "human_edited", "reverted_at")

#: Hidden marker on the broker-stamped track-record line in a fix pull request body.
TRACK_RECORD_MARKER = "<!-- kube-agents-track-record -->"
_AUTOMERGE_SAFETY_MARKER_RE = re.compile(r"<!-- automerge-safety: (?:eligible|ineligible) -->")
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_MD_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_MD_BLOCK_PREFIX_RE = re.compile(r"^(?:[ \t]*(?:>|#+|[-\*\+]|\d+[.)]))+[ \t]*")
_MD_INLINE_DELIMS_RE = re.compile(r"[*_~`]+")
_SPOOFED_TRACK_RECORD_RE = re.compile(r"^\s*track\s+record\b.*:", re.IGNORECASE)
TRACK_RECORD_FIRST_TEMPLATE = "**Track record ({kind} in this repo):** no merged `{kind}` fix PRs recorded in this repo yet {marker}"
TRACK_RECORD_PRIOR_ZERO_TEMPLATE = (
    "**Track record ({kind} in this repo):** 0 merged and verified after rollout, 0 reverted "
    "({total} prior recorded) {marker}"
)
TRACK_RECORD_COUNTS_TEMPLATE = (
    "**Track record ({kind} in this repo):** {clean} merged and verified after rollout, {reverted} reverted {marker}"
)


class SchemaIncomplete(RuntimeError):
    """The records table exists but lacks a column the count needs."""


def repo_key(url: Any) -> str:
    """A repository url as one comparable key: host and path, lower-case, as :mod:`repo_ref` parses it.

    No scheme, user, port, ``.git`` or trailing slash; scp remotes read as urls do, and GitHub's
    host aliases fold to ``github.com``. A value with no host, fewer than two path segments, a
    traversal segment, or that is not a string is ``""``, which :func:`count` skips.
    """
    ref = repo_ref.try_parse(url)
    if ref is None or not ref.host or len(ref.segments) < 2:
        return ""
    host = repo_ref.GITHUB_CANONICAL_HOST if ref.is_github else ref.host
    return f"{host}/{ref.path}".lower()


def _environment(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _empty() -> dict[str, Any]:
    return {"clean": 0, "days": 0, "settled": 0, "ready": False}


def _parse_time(value: Any) -> datetime | None:
    """An ISO 8601 timestamp as an aware UTC datetime; None when absent or unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_clean(row: dict[str, Any], now: datetime) -> bool:
    """Whether one record is a clean merge at ``now``."""
    kind = row.get("kind")
    outcome = row.get("outcome")
    if isinstance(kind, str) and kind.startswith(RISK_KIND_PREFIX):
        if outcome != VERIFIED_HEALTHY:
            return False
    elif outcome != VERIFIED_FIXED:
        return False
    if row.get("human_edited") not in (0, "0", False):
        return False
    merged = _parse_time(row.get("merged_at"))
    if merged is None or merged > now:
        return False
    reverted = row.get("reverted_at")
    if reverted in (None, ""):
        return True
    reverted_at = _parse_time(reverted)
    # A revert time nobody can read is still a revert, and so is one stamped
    # before the merge (a revert commit's author date can predate it).
    return reverted_at is not None and reverted_at - merged > REVERT_WINDOW


def count(rows: list[dict[str, Any]], now: datetime) -> dict[tuple[str, str, str], dict[str, Any]]:
    """``{(repo_key, kind, environment): {repo, clean, days, settled, ready}}`` for every one with a record.

    ``repo`` is the first url seen for the key, for display.
    """
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    days: dict[tuple[str, str, str], set] = {}
    for row in rows:
        kind, key = row.get("kind"), repo_key(row.get("repo"))
        if not isinstance(kind, str) or not kind or not key:
            continue
        group = (key, kind, _environment(row.get("environment")))
        entry = groups.setdefault(group, {"repo": str(row.get("repo")).strip(), **_empty()})
        days.setdefault(group, set())
        if not is_clean(row, now):
            continue
        merged = _parse_time(row["merged_at"])
        entry["clean"] += 1
        days[group].add(merged.date())
        if now - merged > REVERT_WINDOW:
            entry["settled"] += 1
    for group, entry in groups.items():
        entry["days"] = len(days[group])
        entry["ready"] = entry["clean"] >= CLEAN_MERGES_NEEDED and entry["days"] >= DAYS_NEEDED
    return groups


def read_rows(conn: sqlite3.Connection, repo: str | None = None) -> list[dict[str, Any]]:
    """Every record's counted columns; an empty list when the table does not exist yet.

    With ``repo``, only the records of fixes in that repository (by :func:`repo_key`).
    Raises :class:`SchemaIncomplete` when the table lacks a :data:`REQUIRED_COLUMNS` column.
    """
    present = {row[1] for row in conn.execute(f"PRAGMA table_info({RECORDS_TABLE})")}
    if not present:
        return []
    missing = [column for column in REQUIRED_COLUMNS if column not in present]
    if missing:
        raise SchemaIncomplete(f"{RECORDS_TABLE} has no column {', '.join(missing)}")
    cursor = conn.execute(f"SELECT {', '.join(REQUIRED_COLUMNS)} FROM {RECORDS_TABLE}")
    rows = [dict(zip(REQUIRED_COLUMNS, values)) for values in cursor.fetchall()]
    if repo is not None:
        wanted = repo_key(repo)
        rows = [row for row in rows if repo_key(row.get("repo")) == wanted]
    return rows


def ready_in(
    conn: sqlite3.Connection, *, repo: str, kind: str, environment: str, now: datetime | None = None
) -> dict[str, Any]:
    """``count``'s entry for one kind of fix in one repository and environment.

    The auto-merge offer is made per repository and environment, so five clean
    merges spread across two repositories, or across dev and prod, have earned
    it in neither. ``repo`` is the fix's repository; a key with no records is 0.
    Keyword-only, so a caller written for an older signature fails loudly
    rather than counting the wrong key.
    """
    now = now or datetime.now(timezone.utc)
    entry = count(read_rows(conn, repo), now).get((repo_key(repo), kind, _environment(environment)))
    return {key: value for key, value in entry.items() if key != "repo"} if entry else _empty()


def track_record(conn: sqlite3.Connection, now: datetime | None = None, repo: str | None = None) -> dict[str, Any]:
    """Clean merges per repository, kind of fix and environment, with the thresholds they are measured against.

    ``counts`` is a list sorted by ``(repo_key, kind, environment)``; ``repo``
    narrows it to one repository.
    """
    now = now or datetime.now(timezone.utc)
    counts = [
        {"repo_key": key, "kind": kind, "environment": environment, **entry}
        for (key, kind, environment), entry in sorted(count(read_rows(conn, repo), now).items())
    ]
    return {
        "counts": counts,
        "clean_merges_needed": CLEAN_MERGES_NEEDED,
        "days_needed": DAYS_NEEDED,
        "revert_window_days": REVERT_WINDOW.days,
    }


def is_reverted(row: dict[str, Any]) -> bool:
    """Whether one record carries a revert timestamp (any non-empty ``reverted_at``)."""
    return row.get("reverted_at") not in (None, "")


def repo_kind_summary(rows: list[dict[str, Any]], now: datetime) -> dict[tuple[str, str], dict[str, int]]:
    """``{(repo_key, kind): {clean, reverted, total}}`` aggregated across environments for each fix kind in a repo.

    ``total`` counts merged rows only (``merged_at`` present and parseable), so open or declined fix PRs
    do not inflate prior-record counts.
    """
    groups: dict[tuple[str, str], dict[str, int]] = {}
    for row in rows:
        kind, key = row.get("kind"), repo_key(row.get("repo"))
        if not isinstance(kind, str) or not kind or not key:
            continue
        merged = _parse_time(row.get("merged_at")) is not None
        reverted = is_reverted(row)
        if not merged and not reverted:
            continue
        entry = groups.setdefault((key, kind), {"clean": 0, "reverted": 0, "total": 0})
        if merged:
            entry["total"] += 1
        if reverted:
            entry["reverted"] += 1
        elif is_clean(row, now):
            entry["clean"] += 1
    return groups


def format_pr_track_record(kind: str, clean: int, reverted: int, total: int | None = None) -> str:
    """One-line pull-request track record for ``kind`` in a repository, carrying :data:`TRACK_RECORD_MARKER`."""
    if not isinstance(kind, str) or not kind or type(clean) is not int or type(reverted) is not int:
        return ""
    if clean < 0 or reverted < 0:
        return ""
    if total is not None and (type(total) is not int or total < 0):
        return ""
    prior = total if total is not None else max(clean, reverted)
    if clean == 0 and reverted == 0:
        if prior == 0:
            return TRACK_RECORD_FIRST_TEMPLATE.format(kind=kind, marker=TRACK_RECORD_MARKER)
        return TRACK_RECORD_PRIOR_ZERO_TEMPLATE.format(
            kind=kind, total=prior, marker=TRACK_RECORD_MARKER
        )
    return TRACK_RECORD_COUNTS_TEMPLATE.format(
        kind=kind, clean=clean, reverted=reverted, marker=TRACK_RECORD_MARKER
    )


def _split_markdown_lines(text: str) -> list[str]:
    """Split ``text`` only on CommonMark line endings (``\\r\\n``, ``\\r``, ``\\n``), keeping line endings."""
    return _MD_LINE_RE.findall(text)


def _is_track_record_line(line: str) -> bool:
    if TRACK_RECORD_MARKER in line:
        return True
    cleaned = _HTML_TAG_RE.sub("", line)
    cleaned = _MD_BLOCK_PREFIX_RE.sub("", cleaned)
    cleaned = _MD_INLINE_DELIMS_RE.sub("", cleaned)
    cleaned = _MD_BLOCK_PREFIX_RE.sub("", cleaned)
    return bool(_SPOOFED_TRACK_RECORD_RE.match(cleaned))


def strip_track_record_lines(body: str) -> str:
    """Remove any line carrying :data:`TRACK_RECORD_MARKER` or a spoofed track-record prefix."""
    if not isinstance(body, str) or not body:
        return body if isinstance(body, str) else ""
    lines = _split_markdown_lines(body)
    is_tr = [_is_track_record_line(line.rstrip("\r\n")) for line in lines]
    if not any(is_tr):
        return body
    kept: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if not is_tr[i]:
            kept.append(lines[i])
            i += 1
            continue
        j = i + 1
        while j < n and is_tr[j]:
            j += 1
        if not kept:
            if j < n and lines[j].strip() == "":
                j += 1
        elif j == n:
            if kept and kept[-1].strip() == "":
                kept.pop()
            if kept and not lines[-1].endswith(("\n", "\r")):
                kept[-1] = kept[-1].rstrip("\r\n")
        elif kept[-1].strip() == "" and lines[j].strip() == "":
            j += 1
        i = j
    return "".join(kept)


def _last_footer_divider_offset(text: str) -> int | None:
    """Return the character offset of the newline preceding the last ``---`` line outside fenced code blocks."""
    offset = 0
    in_fence_char = ""
    in_fence_len = 0
    last_divider: int | None = None
    lines = _split_markdown_lines(text)
    for idx, raw in enumerate(lines):
        stripped = raw.rstrip("\r\n")
        fence = _FENCE_RE.match(stripped)
        if fence:
            marker = fence.group(1)
            if not in_fence_char:
                in_fence_char, in_fence_len = marker[0], len(marker)
            elif (
                marker[0] == in_fence_char
                and len(marker) >= in_fence_len
                and stripped[fence.end():].strip() == ""
            ):
                in_fence_char, in_fence_len = "", 0
        elif not in_fence_char and stripped == "---" and 0 < idx < len(lines) - 1:
            prev = lines[idx - 1]
            nl_len = 2 if prev.endswith("\r\n") else (1 if prev.endswith(("\n", "\r")) else 0)
            if nl_len:
                last_divider = offset - nl_len
        offset += len(raw)
    return last_divider


def inject_track_record_line(body: str, line: str) -> str:
    """Place ``line`` beside the safety checks (or before the footer divider) in ``body``, idempotently."""
    cleaned = strip_track_record_lines(body)
    if not line:
        return cleaned
    safety = _AUTOMERGE_SAFETY_MARKER_RE.search(cleaned)
    if safety is not None:
        return f"{cleaned[:safety.end()]}\n\n{line}{cleaned[safety.end():]}"
    divider_offset = _last_footer_divider_offset(cleaned)
    if divider_offset is not None:
        return f"{cleaned[:divider_offset].rstrip()}\n\n{line}\n{cleaned[divider_offset:]}"
    if not cleaned.strip():
        return line
    return f"{cleaned.rstrip()}\n\n{line}"

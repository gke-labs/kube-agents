#!/usr/bin/env python3
"""The weekly project review's memory between runs, and the rules its digest keeps.

The project planner's built-in schedule (its canary, `project-review-canary`) runs
once a week at the Unattended tier. Between runs it keeps one state record in
the audit-report store, under its own trigger's stream, through the credential
broker's report routes. Nothing else writes that stream.

    planner_state.py load
        Prints the current state (the newest published run's, else the
        shell's one-time seed), or {} on a first run.
    planner_state.py window [--config planner.yaml]
        Prints the stall window in days and, when the file's value was refused,
        the one note the state keeps about it.
    planner_state.py fingerprint --items items.json
        Prints the digest's fingerprint: a hash of its items' refs and
        standings, never its text.
    planner_state.py save --file state.json [--digest digest.md]
        Checks the state and the digest against the rules below, prunes
        `named`, and writes `state-<task>`, the ring entry and `latest`. With
        --digest it writes `report-<task>` too. A silent run passes no --digest.
    planner_state.py proposal --type lesson --id LES-2026-014 --title ... \
            --source pr:acme/infra#12 --managed acme/infra --project-repo acme/records \
            --scope-resource Deployment/shop/checkout-api --body-file body.md
        For a person who asked in chat: prints a proposed record's file, its
        path and a GitHub new-file link on the project repository. Writes
        nothing anywhere. Refuses a record that wouldn't pass the source check.
    planner_state.py plan-proposal --id PLN-2026-014 --title ... --intent ... \
            --source pr:acme/gitops#297 --managed acme/gitops --phases-file phases.json \
            --project-repo acme/records --body-file body.md
        The same for a plan: its file (status active, the first phase
        approved, the rest not), path and new-file link. Writes nothing.
        Refuses a plan the curator would drop.

The rules `save` holds, so a run can't break them by wording:

- At most CANDIDATE_CAP candidates newly named per run, and none while
  UNRECORDED_CAP or more named candidates are still unrecorded.
- Each candidate the digest names is one line,
  `- candidate (<label>): <link> <link> ...`, with a label from
  CANDIDATE_LABELS and full https links. The candidates the digest names are
  exactly the state's new `named` keys.
- No proposed record text in the digest.
- `named` drops an entry when a record now covers it (the run lists its key
  in `recorded`), or when it's older than NAMED_MAX_AGE_DAYS. A closed link
  says nothing: a candidate's merged fix is closed when it's first named.
- `reported` drops an entry when its item is closed or merged (the run lists
  its ref in `closed`), or when it's older than REPORTED_MAX_AGE_DAYS.

Every subcommand prints one JSON object on stdout. Exit 0 on success, 2 on a
refusal (the object's `error` says why), 1 on a store that can't answer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# The worker image's fleet-audit scripts (a2a/Dockerfile.worker): the report
# store's client and the install's store-key rule. Last, so a test's own path
# comes first.
WORKER_REPORT_SCRIPTS = "/opt/kube-agents/scripts/fleet-audit"

STATE_VERSION = 1
# The labels a candidate fact is named by. Neutral on purpose: a label says
# what kind of evidence there is, never what the proposed record would claim.
CANDIDATE_LABELS = (
    "repeated incident with a merged fix",
    "review comment stating a rule",
)
CANDIDATE_CAP = 3
UNRECORDED_CAP = 5
NAMED_MAX_AGE_DAYS = 90
REPORTED_MAX_AGE_DAYS = 90

# The stall window: an item counts as stalled after this many days with no
# activity. planner.yaml at the project repository's root may set it.
STALL_DAYS_DEFAULT = 30
STALL_DAYS_MAX = 365
CONFIG_KEY = "stall_days"
CONFIG_NOTE = "planner.yaml's stall_days was not an integer from 0 to 365; the review used 30"

# The digest stays a chat message.
DIGEST_MAX_BYTES = 4096
STATE_MAX_BYTES = 1 << 20
SILENT = "[SILENT]"

LINK_RE = re.compile(r"\Ahttps://[^\s/]+/[^\s]+\Z")
CANDIDATE_LINE_RE = re.compile(r"^- candidate \((?P<label>[^)]*)\):(?P<links>.*)$")
TIME_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\Z")
FINGERPRINT_RE = re.compile(r"\A[0-9a-f]{64}\Z")
# Text only a proposed record carries: its frontmatter's status and type lines,
# also inside a blockquote. A bare `---` is a Markdown rule too, so it isn't one.
PROPOSED_TEXT_RE = re.compile(r"(?im)^[\s>]*(?:status:\s*proposed\b|type:\s*(?:decision|lesson|incident)\b)")
# A line that starts as a candidate line would, which must then be one
# ("Candidates: none" and "Candidate facts: none" aren't).
CANDIDATE_START_RE = re.compile(r"(?i)\Acandidate\s*[(:]")
# Any other line naming a candidate beside a link is a candidate line reworded.
CANDIDATE_WORD_RE = re.compile(r"(?i)\bcandidates?\b")
LINK_IN_TEXT_RE = re.compile(r"https?://")
# The digest's header line opens with this, one of persona.yaml's answer.opensWith entries.
DIGEST_OPENING = "Project review, "

RING_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"
STATE_KEYS = {"v", "window_end", "digest_fingerprint", "reported", "named", "config_note", "recorded", "closed"}
# What the run tells `save` to prune; never kept in the saved state.
PRUNE_KEYS = ("recorded", "closed")


# The worker exports a task's parameters as PROFILE_TASK_<NAME>; a canary's
# schedule sets dry_run. As in audit_report.py: only an explicit false is live.
SHADOW_TASK_ENV = "PROFILE_TASK_DRY_RUN"
SHADOW_TASK_FALSE = frozenset({"false", "0", "no", "off"})
# The envelope key the report store's readers mark a shadow stream by (report_status.SHADOW_KEY).
SHADOW_KEY = "shadow"


def task_is_shadow() -> bool:
    raw = os.environ.get(SHADOW_TASK_ENV, "").strip()
    return bool(raw) and raw.lower() not in SHADOW_TASK_FALSE


class Refused(Exception):
    """The run asked for something the rules don't allow. Exit 2."""


class StoreError(Exception):
    """The store couldn't answer. Exit 1."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fmt_time(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text: Any) -> datetime | None:
    if not isinstance(text, str) or not TIME_RE.match(text):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


# --- the stall window ---------------------------------------------------------


def stall_days(config_text: str | None) -> tuple[int, str | None]:
    """The window from planner.yaml's text (None: no file, or no project repo), and the note when refused.

    Only `stall_days: <integer 0-365>` on a line of its own is read; the file
    is otherwise free. Anything else is the default, with a note.
    """
    if config_text is None:
        return STALL_DAYS_DEFAULT, None
    values = [m.group(1) for m in re.finditer(rf"(?m)^{CONFIG_KEY}:[ \t]*(\S*)[ \t]*(?:#.*)?$", config_text)]
    if not values:
        return STALL_DAYS_DEFAULT, None
    if len(values) == 1 and re.fullmatch(r"\d{1,3}", values[0]) and int(values[0]) <= STALL_DAYS_MAX:
        return int(values[0]), None
    return STALL_DAYS_DEFAULT, CONFIG_NOTE


def is_stalled(last_activity: datetime, now: datetime, days: int) -> bool:
    """Whether an item quiet since ``last_activity`` is stalled at ``now``: ``days`` full days or more."""
    return now - last_activity >= timedelta(days=days)


# --- the digest -----------------------------------------------------------------


def fingerprint(items: list[dict]) -> str:
    """A hash of the items' refs and standings, in no particular order."""
    lines = sorted(f"{item.get('ref', '')}\t{item.get('standing', '')}" for item in items)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def candidate_key(links: list[str]) -> str:
    return " ".join(sorted(links))


def digest_candidates(digest: str) -> list[tuple[str, str]]:
    """Each candidate line's (label, key). Refuses a malformed line, an unknown label or a bad link."""
    found = []
    for line in digest.splitlines():
        match = CANDIDATE_LINE_RE.match(line)
        if not match:
            if CANDIDATE_START_RE.match(line.lstrip("-* ")) or (
                CANDIDATE_WORD_RE.search(line) and LINK_IN_TEXT_RE.search(line)
            ):
                raise Refused(f"a candidate line must read `- candidate (<label>): <links>`: {line[:120]!r}")
            continue
        label = match.group("label")
        if label not in CANDIDATE_LABELS:
            raise Refused(f"candidate label {label!r} is not one of {list(CANDIDATE_LABELS)}")
        links = match.group("links").split()
        if not links or not all(LINK_RE.match(link) for link in links):
            raise Refused(f"a candidate is named by full https links only: {line[:120]!r}")
        if len(set(links)) != len(links):
            raise Refused(f"a candidate names a link twice: {line[:120]!r}")
        found.append((label, candidate_key(links)))
    return found


def check_digest(digest: str) -> None:
    if digest.strip() == SILENT:
        raise Refused("a silent run passes no --digest")
    if not digest.strip():
        raise Refused("the digest is empty")
    if len(digest.encode("utf-8")) > DIGEST_MAX_BYTES:
        raise Refused(f"the digest is over {DIGEST_MAX_BYTES} bytes; it's a chat message")
    if PROPOSED_TEXT_RE.search(digest):
        raise Refused("the digest carries proposed record text; name a candidate by its links and label only")
    if not digest.startswith(DIGEST_OPENING):
        # The persona's answer contract (persona.yaml answer.opensWith) withholds any other opening,
        # and a saved digest nobody sees would still mark its items reported and its candidates named.
        raise Refused(f"the digest starts with its header line, {DIGEST_OPENING!r}: {digest.splitlines()[0][:80]!r}")


# --- the state --------------------------------------------------------------------


def check_state(state: Any) -> dict:
    """The state as `save` was given it, checked. Refuses any other shape."""
    if not isinstance(state, dict):
        raise Refused("the state is not a JSON object")
    unknown = set(state) - STATE_KEYS
    if unknown:
        raise Refused(f"unknown state keys: {sorted(unknown)}")
    if state.get("v") != STATE_VERSION:
        raise Refused(f"the state's v must be {STATE_VERSION}")
    if parse_time(state.get("window_end")) is None:
        raise Refused("window_end must be an RFC 3339 UTC time ending in Z")
    if not isinstance(state.get("digest_fingerprint"), str) or not FINGERPRINT_RE.match(state["digest_fingerprint"]):
        raise Refused("digest_fingerprint must be the fingerprint subcommand's hex")
    for field in ("reported", "named"):
        table = state.get(field, {})
        if not isinstance(table, dict) or not all(isinstance(k, str) and parse_time(v) for k, v in table.items()):
            raise Refused(f"{field} maps each ref to an RFC 3339 UTC time ending in Z")
    for key in state.get("named", {}):
        links = key.split(" ")
        if not all(LINK_RE.match(link) for link in links) or key != candidate_key(links) or len(set(links)) != len(links):
            raise Refused(f"a named key is its links, sorted, joined by one space: {key[:120]!r}")
    recorded = state.get("recorded", [])
    if not isinstance(recorded, list) or not all(isinstance(key, str) for key in recorded):
        raise Refused("recorded is a list of named keys a record now covers")
    closed = state.get("closed", [])
    if not isinstance(closed, list) or not all(isinstance(ref, str) for ref in closed):
        raise Refused("closed is a list of reported refs now closed or merged")
    note = state.get("config_note")
    if note is not None and note != CONFIG_NOTE:
        raise Refused("config_note is only ever the window subcommand's note")
    return state


def prune(table: dict, done: set[str], now: datetime, max_age_days: int) -> dict:
    """``table`` without the keys in ``done`` and the entries older than ``max_age_days``."""
    kept = {}
    for key, when in table.items():
        first = parse_time(when)
        if first is None or now - first > timedelta(days=max_age_days) or key in done:
            continue
        kept[key] = when
    return kept


def next_state(previous: dict, given: dict, digest: str | None, now: datetime) -> dict:
    """The state to save: ``given`` checked against ``previous`` and the digest, pruned. Refuses on a broken rule."""
    given = check_state(given)
    recorded = set(given.get("recorded", []))
    previous_named = previous.get("named", {}) if isinstance(previous.get("named"), dict) else {}
    for key in recorded:
        if key not in previous_named:
            raise Refused(f"only a candidate an earlier review named can be recorded: {key[:120]!r}")
    before = prune(previous_named, recorded, now, NAMED_MAX_AGE_DAYS)
    for key, when in before.items():
        if given.get("named", {}).get(key) != when:
            raise Refused(f"a named candidate keeps its first time until a record covers it or it ages out: {key[:120]!r}")
    for field in ("named", "reported"):
        for key, when in given.get(field, {}).items():
            if parse_time(when) - now > timedelta(days=1):
                raise Refused(f"a {field} entry is stamped in the future: {key[:120]!r}")
    named = prune(given.get("named", {}), recorded, now, NAMED_MAX_AGE_DAYS)
    new = sorted(set(named) - set(before))
    if new and len(before) >= UNRECORDED_CAP:
        raise Refused(f"{len(before)} named candidates are still unrecorded; none may be named until fewer than {UNRECORDED_CAP} are")
    if len(new) > CANDIDATE_CAP:
        raise Refused(f"{len(new)} candidates newly named; at most {CANDIDATE_CAP} per run")
    for key in new:
        if parse_time(named[key]) is None or abs(parse_time(named[key]) - now) > timedelta(days=1):
            raise Refused(f"a newly named candidate is stamped with this run's time: {key[:120]!r}")
    if digest is None:
        if new:
            raise Refused("a silent run names no candidate")
    else:
        check_digest(digest)
        in_digest = digest_candidates(digest)
        keys = [key for _, key in in_digest]
        if len(set(keys)) != len(keys):
            raise Refused("the digest names a candidate twice")
        if sorted(keys) != new:
            raise Refused("the candidates the digest names must be exactly the state's newly named ones")
    out = {key: value for key, value in given.items() if key not in PRUNE_KEYS}
    out["named"] = named
    out["reported"] = prune(given.get("reported", {}), set(given.get("closed", [])), now, REPORTED_MAX_AGE_DAYS)
    data = record_bytes(out)
    if len(data) > STATE_MAX_BYTES:
        raise Refused(f"the state is over {STATE_MAX_BYTES} bytes")
    return out


def record_bytes(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


# --- a proposed record, for a person to commit ------------------------------------
#
# The chat path writes nothing: asked in chat, the
# planner replies with the ready-to-commit record file, its path, and a link to
# GitHub's new-file page on the project repository. The person opens the pull
# request, and a person merges it.

# The record source grammar, as a2a/memory/types.go and decision_memory.py read
# it (a2a/memory/testdata/record_sources.json holds the three to the same
# cases): a closed set of types, each ref parsed whole.
SOURCE_TYPES = ("pr", "issue", "incident")
SOURCE_FORGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*#[1-9][0-9]*")
SOURCE_INCIDENT_REF = re.compile(
    r"[a-z][a-z0-9-]{4,28}[a-z0-9]/[a-z0-9-]{1,63}/[a-z]([a-z0-9-]{0,38}[a-z0-9])?/"
    r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?@[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}"
)
# Go's strings.TrimSpace: str.strip() also strips \x1c-\x1f, which Go keeps.
_GO_EDGE_SPACE = re.compile(r"^[^\S\x1c-\x1f]+|[^\S\x1c-\x1f]+$")
REFUSAL_NO_SOURCE = "no-source"
REFUSAL_UNKNOWN_TYPE = "unknown-source-type"
REFUSAL_UNPARSEABLE = "unparseable-ref"
REFUSAL_NOT_MANAGED = "repo-not-managed"

RECORD_KINDS = {"lesson": "LES", "decision": "DEC"}
RECORD_ID_RE = re.compile(r"\A(?P<prefix>LES|DEC)-(?P<year>[0-9]{4})-[0-9]{3,}\Z")
REPO_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
BRANCH_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\Z")
TITLE_MAX = 120
BODY_MAX_BYTES = 8192
# Browsers and GitHub take URLs well past this; past it, the person pastes the file.
NEW_FILE_URL_MAX = 8000
# The record format's scope (decision_memory.py: an unscoped record never matches).
SCOPE_KEYS = ("resources", "paths", "checks")
SCOPE_VALUE_RE = re.compile(r"\A[^\s\x00-\x1f]{1,200}\Z")


def source_refusal(source: Any, managed: frozenset[str]) -> str:
    """The named refusal for one `{type, ref}` source, or "" when it stands."""
    if not isinstance(source, dict):
        return REFUSAL_UNKNOWN_TYPE
    kind = _GO_EDGE_SPACE.sub("", source.get("type")) if isinstance(source.get("type"), str) else ""
    ref = _GO_EDGE_SPACE.sub("", source.get("ref")) if isinstance(source.get("ref"), str) else ""
    if kind not in SOURCE_TYPES:
        return REFUSAL_UNKNOWN_TYPE
    if kind == "incident":
        return "" if SOURCE_INCIDENT_REF.fullmatch(ref) else REFUSAL_UNPARSEABLE
    if not SOURCE_FORGE_REF.fullmatch(ref):
        return REFUSAL_UNPARSEABLE
    return "" if ref.split("#", 1)[0].lower() in managed else REFUSAL_NOT_MANAGED


def sources_refusal(sources: list, managed: frozenset[str]) -> str:
    if not sources:
        return REFUSAL_NO_SOURCE
    for source in sources:
        refusal = source_refusal(source, managed)
        if refusal:
            return refusal
    return ""


def parse_source_arg(text: str) -> dict:
    kind, sep, ref = text.partition(":")
    if not sep:
        raise Refused(f"--source is <type>:<ref>, e.g. pr:acme/infra#12: {text!r}")
    return {"type": kind, "ref": ref}


def proposal(kind: str, record_id: str, title: str, sources: list[dict], managed: list[str], project_repo: str,
             branch: str, body: str, today: str, scope: dict[str, list[str]] | None = None) -> dict:
    """The record file, its path and the new-file link. Refuses a record that wouldn't pass the source check."""
    if kind not in RECORD_KINDS:
        raise Refused(f"--type is one of {sorted(RECORD_KINDS)}")
    match = RECORD_ID_RE.match(record_id)
    if not match or match.group("prefix") != RECORD_KINDS[kind]:
        raise Refused(f"a {kind} record's id is {RECORD_KINDS[kind]}-YYYY-NNN: {record_id!r}")
    if not title.strip() or len(title) > TITLE_MAX or "\n" in title or "\r" in title:
        raise Refused(f"the title is one line of at most {TITLE_MAX} characters")
    if _unreadable_char(title):
        raise Refused(f"the title carries {_unreadable_char(title)}, which the record readers don't read alike")
    if not REPO_RE.match(project_repo):
        raise Refused(f"--project-repo is owner/name: {project_repo!r}")
    if not BRANCH_RE.match(branch) or ".." in branch:
        raise Refused(f"--branch is a branch name: {branch!r}")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", today):
        raise Refused("--date is YYYY-MM-DD")
    if match.group("year") != today[:4]:
        raise Refused(f"a record's id carries the year of its date, {today[:4]}: {record_id!r}")
    allowed = frozenset(repo.lower() for repo in managed)
    refusal = sources_refusal(sources, allowed)
    if refusal:
        raise Refused(f"the record would fail the source check ({refusal}); every source must be a pr, issue or incident this install can see")
    if len(body.encode("utf-8")) > BODY_MAX_BYTES:
        raise Refused(f"the body is over {BODY_MAX_BYTES} bytes")
    if re.search(r"(?m)^---\s*$", body):
        raise Refused("the body carries a frontmatter fence; the script writes the frontmatter")
    scope = {key: [v for v in values if v] for key, values in (scope or {}).items() if key in SCOPE_KEYS}
    if not any(scope.values()):
        raise Refused("a record needs a scope: at least one --scope-resource, --scope-path or --scope-check")
    for values in scope.values():
        for value in values:
            if not SCOPE_VALUE_RE.match(value) or _unreadable_char(value):
                raise Refused(f"a scope entry is one token of at most 200 characters: {value[:80]!r}")
    lines = ["---", f"type: {kind}", f"id: {record_id}", f"title: {_yaml_text(title.strip())}", "status: proposed",
             f"date: {today}", "scope:"]
    for key in SCOPE_KEYS:
        if scope.get(key):
            lines.append(f"  {key}:")
            lines += [f"    - {_yaml_text(value)}" for value in scope[key]]
    lines.append("sources:")
    for source in sources:
        lines += [f"  - type: {_GO_EDGE_SPACE.sub('', source['type'])}", f"    ref: {_GO_EDGE_SPACE.sub('', source['ref'])}"]
    text = "\n".join(lines) + "\n---\n\n" + body.strip() + "\n"
    path = f"knowledge/{kind}/{record_id}.md"
    from urllib.parse import quote  # noqa: PLC0415 -- only this subcommand needs it

    base = f"https://github.com/{project_repo}/new/{quote(branch, safe='/')}?filename={quote(path, safe='/')}"
    link = f"{base}&value={quote(text, safe='')}"
    with_file = len(link) <= NEW_FILE_URL_MAX
    return {"path": path, "file": text, "link": link if with_file else base, "link_has_file": with_file}


# --- a drafted plan, for a person to commit ------------------------------------------
#
# A plan is a project record at knowledge/plan/PLN-YYYY-NNN.md (a2a/memory/plan.go).
# Asked in chat, the planner replies with the drafted file, its path and a
# new-file link, as for a record: merging it approves the plan and its first
# phase. plan_refusals is plan.go's validatePlan and decision_memory.py's
# validate_plan for the frontmatter this script writes;
# tests/data/plan_records.json holds the three to the same rows.

PLAN_ID_RE = re.compile(r"\APLN-(?P<year>[0-9]{4})-[0-9]{3,6}\Z")
PLAN_STATUSES = ("proposed", "active", "done", "abandoned")
PLAN_GATE_KINDS = ("pr-merged", "issue-closed", "record-active", "quiet-for")
PLAN_GATE_READS = {"pr-merged": ("ref",), "issue-closed": ("ref",), "record-active": ("ref",), "quiet-for": ("days", "cites")}
PLAN_PHASE_KEYS = frozenset({"name", "approved", "gate"})
PLAN_GATE_KEYS = frozenset({"kind", "ref", "days", "cites"})
PLAN_MAX_PHASES = 6
PLAN_MAX_GATE_ITEMS = 8
PLAN_MAX_QUIET_DAYS = 365
PLAN_RECORD_REF_RE = re.compile(r"(DEC|LES)-[0-9]{4}-[0-9]{3,}")
PLAN_INTENT_MAX = 600


def _yaml_text(value: str) -> str:
    """A string as a double-quoted YAML scalar both readers take as written.

    json.dumps escapes a character outside the BMP as a surrogate pair, which
    the curator's YAML reader refuses (the file is dropped) and PyYAML reads as
    two lone surrogates; written as itself, it reads the same in both."""
    return json.dumps(value, ensure_ascii=False)


def _unreadable_char(value: str) -> str:
    """The first character the two YAML readers don't read the same way, or "".

    Control characters but tab, which json.dumps escapes (DEL and C1 among
    them: the curator drops DEL), lone surrogates, line and paragraph
    separators, the byte-order mark, and U+FFFE and U+FFFF, which YAML leaves
    out of its printable set, so both readers refuse a file that carries
    them raw."""
    for char in value:
        if char != "\t" and unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") or char in ("\ufeff", "\ufffe", "\uffff"):
            return f"U+{ord(char):04X}"
    return ""


def _go_trim(value: Any) -> str:
    return _GO_EDGE_SPACE.sub("", value) if isinstance(value, str) else ""


def _whole_number_in(value: Any, lo: int, hi: int) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        # Exact, and no float() of an integer too large for one.
        return lo <= value <= hi
    return value.is_integer() and lo <= value <= hi


def _gate_refusals(at: str, item: Any) -> list[str]:
    if not isinstance(item, dict):
        return [f"{at} must be a mapping"]
    errs = [f"{at}.{key} is not a gate item key" for key in item if key not in PLAN_GATE_KEYS]
    kind = _go_trim(item.get("kind"))
    reads = PLAN_GATE_READS.get(kind)
    if reads is None:
        errs.append(f"{at}.kind must be one of {', '.join(PLAN_GATE_KINDS)}")
        return sorted(errs)
    for key in PLAN_GATE_KEYS:
        if key in item and key != "kind" and key not in reads:
            errs.append(f"{at}.{key} is not read by {kind}")
    if kind in ("pr-merged", "issue-closed"):
        if not SOURCE_FORGE_REF.fullmatch(_go_trim(item.get("ref"))):
            errs.append(f"{at}.ref must be owner/repo#N")
    elif kind == "record-active":
        if not PLAN_RECORD_REF_RE.fullmatch(_go_trim(item.get("ref"))):
            errs.append(f"{at}.ref must be a DEC- or LES- record id")
    else:
        if not _whole_number_in(item.get("days"), 1, PLAN_MAX_QUIET_DAYS):
            errs.append(f"{at}.days must be a whole number from 1 to {PLAN_MAX_QUIET_DAYS}")
        if not SOURCE_FORGE_REF.fullmatch(_go_trim(item.get("cites"))):
            errs.append(f"{at}.cites must be owner/repo#N")
    return sorted(errs)


def plan_refusals(meta: dict, managed: frozenset[str] | None = None) -> list[str]:
    """A plan's frontmatter problems, as the curator and decision_memory.py validate find them.

    With `managed`, each source must also be on a repository this install can see, as a record
    proposal's must; without it, sources are checked for shape alone, as the validators do."""
    errs: list[str] = []
    if not re.fullmatch(r"PLN-[0-9]{4}-[0-9]{3,6}", str(meta.get("id") or "")):
        errs.append("id must look like PLN-2026-001")
    # As the curator reads it: absent, null or empty is active, and a value
    # that isn't text is no status a plan takes.
    raw_status = meta.get("status")
    status = "active" if raw_status in (None, "") else (raw_status if isinstance(raw_status, str) else "")
    if status not in PLAN_STATUSES:
        errs.append(f"a plan's status must be one of {PLAN_STATUSES}")
    title = meta.get("title")
    if not (_go_trim(title) if isinstance(title, str) else isinstance(title, (int, float, bool))):
        errs.append("title is required")
    if not _go_trim(meta.get("intent")):
        errs.append("intent is required text")
    sources = meta.get("sources")
    refusal = REFUSAL_NO_SOURCE if not isinstance(sources, list) or not sources else ""
    for source in sources if not refusal else []:
        refusal = source_refusal(source, managed if managed is not None else frozenset())
        if managed is None and refusal == REFUSAL_NOT_MANAGED:
            refusal = ""
        if refusal:
            break
    if refusal:
        errs.append(f"sources: {refusal}")
    phases = meta.get("phases")
    if not isinstance(phases, list) or not phases or len(phases) > PLAN_MAX_PHASES:
        errs.append(f"phases must be a list of 1 to {PLAN_MAX_PHASES} phases")
        return errs
    names: set[str] = set()
    approved: list[bool] = []
    for i, phase in enumerate(phases):
        at = f"phases[{i}]"
        if not isinstance(phase, dict):
            errs.append(f"{at} must be a mapping")
            continue
        errs.extend(sorted(f"{at}.{key} is not a phase key" for key in phase if key not in PLAN_PHASE_KEYS))
        name = _go_trim(phase.get("name"))
        if not name:
            errs.append(f"{at}.name is required text")
        elif name in names:
            errs.append(f"{at}.name {name!r} repeats an earlier phase")
        names.add(name)
        ok = phase.get("approved")
        if not isinstance(ok, bool):
            errs.append(f"{at}.approved must be true or false")
        approved.append(ok is True)
        gate = phase.get("gate")
        if not isinstance(gate, list) or not gate or len(gate) > PLAN_MAX_GATE_ITEMS:
            errs.append(f"{at}.gate must be a list of 1 to {PLAN_MAX_GATE_ITEMS} items")
            continue
        for j, item in enumerate(gate):
            errs.extend(_gate_refusals(f"{at}.gate[{j}]", item))
    for i in range(1, len(approved)):
        if approved[i] and not approved[i - 1]:
            errs.append(f"phases[{i}] is approved after an unapproved phase")
            break
    if status in ("active", "done") and approved and not approved[0]:
        errs.append("an active or done plan needs its first phase approved")
    return errs


def load_plan_frontmatter(frontmatter: str) -> Any:
    """A plan's frontmatter as the record readers take it.

    YAML's timestamp resolver is off, so an unquoted date in a title, intent or
    phase name stays the text written: the curator reads it through JSON as
    that string, and decision_memory.py's parse_record reads it the same way.
    """
    import yaml  # noqa: PLC0415 -- the worker ships python3-yaml; only the plan readers need it

    class TextTimestampLoader(yaml.SafeLoader):
        pass

    TextTimestampLoader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
        for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    return yaml.load(frontmatter, Loader=TextTimestampLoader)  # noqa: S506 -- a SafeLoader subclass


def plan_proposal(plan_id: str, title: str, intent: str, sources: list[dict], phases: Any, managed: list[str],
                  project_repo: str, branch: str, body: str, today: str) -> dict:
    """The drafted plan file, its path and the new-file link.

    The file is `status: active` with the first phase approved and the rest not: merging it
    approves the plan and that phase. The default branch is the approved state, so the file
    is written as approved; an unmerged pull request is the proposed one. A merged plan left
    `proposed` would never be recalled: the project query reads active plans. Refuses a plan the curator would drop, or one whose
    sources this install can't see."""
    match = PLAN_ID_RE.match(plan_id)
    if not match:
        raise Refused(f"a plan's id is PLN-YYYY-NNN: {plan_id!r}")
    if not title.strip() or len(title) > TITLE_MAX or "\n" in title or "\r" in title:
        raise Refused(f"the title is one line of at most {TITLE_MAX} characters")
    if not intent.strip() or len(intent.strip()) > PLAN_INTENT_MAX:
        raise Refused(f"the intent is the plan's goal in at most {PLAN_INTENT_MAX} characters")
    if not REPO_RE.match(project_repo):
        raise Refused(f"--project-repo is owner/name: {project_repo!r}")
    if not BRANCH_RE.match(branch) or ".." in branch:
        raise Refused(f"--branch is a branch name: {branch!r}")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", today):
        raise Refused("--date is YYYY-MM-DD")
    if match.group("year") != today[:4]:
        raise Refused(f"a plan's id carries the year of its date, {today[:4]}: {plan_id!r}")
    if not isinstance(phases, list) or not all(isinstance(p, dict) for p in phases):
        raise Refused("--phases-file is a JSON list of {name, gate} phases")
    for field, value in [("title", title), ("intent", intent)] + [("a phase name", p.get("name")) for p in phases]:
        char = _unreadable_char(value) if isinstance(value, str) else ""
        if char:
            raise Refused(f"{field} carries {char}, which the record readers don't read alike")
    for phase in phases:
        if "approved" in phase:
            raise Refused("a phase carries no `approved`: the first is approved on merge, the rest by a later edit")
    drafted = [{"name": p.get("name"), "approved": i == 0, "gate": p.get("gate")} | {k: v for k, v in p.items() if k not in ("name", "gate")}
               for i, p in enumerate(phases)]
    meta = {"type": "plan", "id": plan_id, "title": title.strip(), "status": "active", "date": today,
            "intent": intent.strip(), "sources": sources, "phases": drafted}
    errs = plan_refusals(meta, frozenset(repo.lower() for repo in managed))
    if errs:
        raise Refused("the plan would not be accepted: " + "; ".join(errs))
    if len(body.encode("utf-8")) > BODY_MAX_BYTES:
        raise Refused(f"the body is over {BODY_MAX_BYTES} bytes")
    if re.search(r"(?m)^---\s*$", body):
        raise Refused("the body carries a frontmatter fence; the script writes the frontmatter")
    lines = ["---", "type: plan", f"id: {plan_id}", f"title: {_yaml_text(title.strip())}", "status: active",
             f"date: \"{today}\"", f"intent: {_yaml_text(intent.strip())}", "sources:"]
    for source in sources:
        lines += [f"  - type: {_GO_EDGE_SPACE.sub('', source['type'])}", f"    ref: {_GO_EDGE_SPACE.sub('', source['ref'])}"]
    lines.append("phases:")
    for phase in drafted:
        lines += [f"  - name: {_yaml_text(_go_trim(phase['name']))}", f"    approved: {'true' if phase['approved'] else 'false'}", "    gate:"]
        for item in phase["gate"]:
            first = True
            for key in ("kind", "ref", "days", "cites"):
                if key in item:
                    value = item[key] if key == "days" else _yaml_text(_go_trim(item[key]))
                    lines.append(f"      {'- ' if first else '  '}{key}: {value}")
                    first = False
    text = "\n".join(lines) + "\n---\n\n" + body.strip() + "\n"
    path = f"knowledge/plan/{plan_id}.md"
    from urllib.parse import quote  # noqa: PLC0415 -- only this subcommand needs it

    base = f"https://github.com/{project_repo}/new/{quote(branch, safe='/')}?filename={quote(path, safe='/')}"
    link = f"{base}&value={quote(text, safe='')}"
    with_file = len(link) <= NEW_FILE_URL_MAX
    return {"path": path, "file": text, "link": link if with_file else base, "link_has_file": with_file}


# --- the store --------------------------------------------------------------------


def _report_status():
    if WORKER_REPORT_SCRIPTS not in sys.path:
        sys.path.append(WORKER_REPORT_SCRIPTS)
    import report_status  # noqa: PLC0415 -- the worker image's, found above

    return report_status


class Store:
    """This run's stream in the broker's audit-report store."""

    def __init__(self, client: Any, stream: str, repo: str, run: str | None, errors: tuple = ()):
        self.client, self.stream, self.repo, self.run, self.errors = client, stream, repo, run, errors

    def current(self) -> dict:
        rs = _report_status()
        try:
            found = rs.current_run_record(self.client, rs.STATE_RECORD_PREFIX, self.stream, self.repo)
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the review's state could not be read: {exc}") from None
        if found is None:
            return {}
        run, data = found
        try:
            state = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise StoreError(f"state-{run} is not JSON") from None
        if not isinstance(state, dict) or state.get("v") != STATE_VERSION:
            raise StoreError(f"state-{run} is not a version-{STATE_VERSION} state")
        # The store's own field (every run record names its run), not the review's.
        state.pop("run_id", None)
        return state

    def save(self, state: dict, digest: str | None, now: datetime) -> list[str]:
        rs = _report_status()
        if not self.run:
            raise StoreError("this run has no task id to name its records by")
        # The ring's name for a run (audit_report_store.py: REPORT_STAMP_FORMAT); the store refuses any other.
        stamp = now.strftime(RING_STAMP_FORMAT)
        envelope = {
            "audit_id": self.stream,
            "repo": self.repo,
            # To the microsecond, as the store's own writer stamps it: its status view takes a ring
            # entry named later than finished_at for a run the latest record is missing.
            "finished_at": now.astimezone(timezone.utc).isoformat(),
            "status": "ok",
            "silent_ok": digest is None,
            "digest_fingerprint": state["digest_fingerprint"],
        }
        # A canary's run (dry_run) is a shadow stream, which the store's default views leave out.
        if task_is_shadow():
            envelope[SHADOW_KEY] = True
        # The store takes a run record only when its run_id is the record's run.
        writes = [(rs.STATE_RECORD_PREFIX, record_bytes({**state, "run_id": self.run}))]
        if digest is not None:
            writes.append(
                (rs.REPORT_RECORD_PREFIX, record_bytes({"version": STATE_VERSION, "run_id": self.run, "digest": digest}))
            )
        written = []
        try:
            for prefix, data in writes:
                self.client.write_run_record(prefix, self.stream, self.repo, self.run, data)
                written.append(prefix + self.run)
            text = json.dumps(envelope, indent=2, sort_keys=True) + "\n"
            # The ring entry publishes the run: only then does the next run read this state.
            self.client.write_run(self.stream, self.repo, f"{stamp}.json", text.encode("utf-8"))
            written.append(f"{stamp}.json")
            self.client.write_latest(self.stream, self.repo, text.encode("utf-8"))
            written.append("latest")
        except (*self.errors, ValueError) as exc:
            raise StoreError(f"the store refused a write after {written or 'none'}: {exc}") from None
        return written


def open_store() -> Store:
    """This pod's run in the broker store: its task, its trigger's stream, the install's key."""
    rs = _report_status()
    run = rs.task_id_from_credential()
    stream = rs.task_trigger_stream()
    if not run or not stream:
        raise StoreError("no scheduled task: the review's state is kept only by its built-in schedule's run")
    store, _ = rs.select_report_store(None)
    if not isinstance(store, rs.BrokerReportStore):
        raise StoreError("the audit-report store is not the broker's on this worker")
    import audit_report  # noqa: PLC0415 -- the worker image's, beside report_status

    try:
        repo = audit_report.shadow_store_repo(stream)
    except Exception as exc:  # noqa: BLE001 -- any refusal to name the key stops the save with one line
        raise StoreError(f"the install's report-store key could not be read: {exc}") from None
    return Store(store, stream, repo, run, (rs.ReportStoreError,))


# --- the command line -------------------------------------------------------------


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"{path} could not be read: {exc}") from None


def run(argv: list[str] | None = None, store_factory=open_store, now=utc_now) -> tuple[int, dict]:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("load")
    window = commands.add_parser("window")
    window.add_argument("--config")
    fp = commands.add_parser("fingerprint")
    fp.add_argument("--items", required=True)
    save = commands.add_parser("save")
    save.add_argument("--file", required=True)
    save.add_argument("--digest")
    prop = commands.add_parser("proposal")
    prop.add_argument("--type", required=True, dest="kind")
    prop.add_argument("--id", required=True, dest="record_id")
    prop.add_argument("--title", required=True)
    prop.add_argument("--source", action="append", default=[])
    prop.add_argument("--managed", action="append", default=[])
    prop.add_argument("--project-repo", required=True)
    prop.add_argument("--branch", default="main")
    prop.add_argument("--body-file", required=True)
    prop.add_argument("--date")
    prop.add_argument("--scope-resource", action="append", default=[])
    prop.add_argument("--scope-path", action="append", default=[])
    prop.add_argument("--scope-check", action="append", default=[])
    plan = commands.add_parser("plan-proposal")
    plan.add_argument("--id", required=True, dest="plan_id")
    plan.add_argument("--title", required=True)
    plan.add_argument("--intent", required=True)
    plan.add_argument("--source", action="append", default=[])
    plan.add_argument("--managed", action="append", default=[])
    plan.add_argument("--phases-file", required=True)
    plan.add_argument("--project-repo", required=True)
    plan.add_argument("--branch", default="main")
    plan.add_argument("--body-file", required=True)
    plan.add_argument("--date")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan-proposal":
            try:
                phases = json.loads(_read(args.phases_file))
            except ValueError:
                raise Refused(f"{args.phases_file} is not JSON") from None
            sources = [parse_source_arg(text) for text in args.source]
            return 0, plan_proposal(args.plan_id, args.title, args.intent, sources, phases, args.managed,
                                    args.project_repo, args.branch, _read(args.body_file),
                                    args.date or now().strftime("%Y-%m-%d"))
        if args.command == "proposal":
            sources = [parse_source_arg(text) for text in args.source]
            return 0, proposal(args.kind, args.record_id, args.title, sources, args.managed, args.project_repo,
                               args.branch, _read(args.body_file), args.date or now().strftime("%Y-%m-%d"),
                               {"resources": args.scope_resource, "paths": args.scope_path, "checks": args.scope_check})
        if args.command == "window":
            text = _read(args.config) if args.config and os.path.exists(args.config) else None
            days, note = stall_days(text)
            return 0, {"stall_days": days, "config_note": note}
        if args.command == "fingerprint":
            try:
                items = json.loads(_read(args.items))
            except ValueError:
                raise Refused(f"{args.items} is not JSON") from None
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise Refused("--items is a JSON list of {ref, standing} objects")
            return 0, {"digest_fingerprint": fingerprint(items)}
        store = store_factory()
        if args.command == "load":
            return 0, store.current()
        try:
            given = json.loads(_read(args.file))
        except ValueError:
            raise Refused(f"{args.file} is not JSON") from None
        digest = _read(args.digest) if args.digest else None
        when = now()
        state = next_state(store.current(), given, digest, when)
        return 0, {"saved": store.save(state, digest, when), "named": len(state["named"])}
    except Refused as exc:
        return 2, {"error": str(exc)}
    except StoreError as exc:
        return 1, {"error": str(exc)}


def main() -> int:
    code, out = run()
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

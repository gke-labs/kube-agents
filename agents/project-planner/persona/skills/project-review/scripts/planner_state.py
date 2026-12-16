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
    planner_state.py save --file state.json [--digest digest.md] [--repo <project repo clone> --rev HEAD]
        Checks the state and the digest against the rules below, prunes
        `named`, reads the plans again as `plans` does, and writes `state-<task>`, the ring entry and `latest`. With
        --digest it writes `report-<task>` too. A silent run passes no --digest.
    planner_state.py plans [--repo <project repo clone>] [--rev HEAD] [--last last.json]
        Prints each active plan's open phase and gate result (the state's
        `plans`), the plans whose result changed since the last review, and
        each changed plan's digest line, read from the clone's revision.
        The managed repositories come from vcs.py identity, never an argument;
        unreadable, it exits 1.
        No project repository: no plans.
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
- `save` reads the plans itself, and the saved `plans` is what it read. A
  silent run has no plan whose phase or gate result changed from the last
  saved state's `plans`. The digest's lines aren't checked against the plans
  (#9937). Without --repo, `save` reads no plans.

Every subcommand prints one JSON object on stdout. Exit 0 on success, 2 on a
refusal (the object's `error` says why), 1 on a store that can't answer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import sys
import time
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
STATE_KEYS = {"v", "window_end", "digest_fingerprint", "reported", "named", "config_note", "recorded", "closed", "plans"}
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
    check_plan_results(state.get("plans", {}))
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


def next_state(previous: dict, given: dict, digest: str | None, now: datetime, plans: dict | None = None) -> dict:
    """The state to save: ``given`` checked against ``previous`` and the digest, pruned. Refuses on a broken rule.

    ``plans`` is plan_results' answer for this run, computed by `save` itself
    (none without a project repository): the saved `plans` and the digest's
    plan lines come from it, never from what the run wrote."""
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
    previous_plans = previous.get("plans") if isinstance(previous.get("plans"), dict) else {}
    report = plans_report(plans or {}, previous_plans)
    changed = report["changed"]
    if "plans" in given and given["plans"] != report["plans"]:
        raise Refused("the state's plans differ from what the plans check reads now; run plans again and use its answer")
    if digest is None:
        if new:
            raise Refused("a silent run names no candidate")
        if changed:
            raise Refused(f"a silent run reports no plan, and these plans' gate results changed: {changed}")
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
    out["plans"] = report["plans"]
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


def source_refusal(source: Any, managed: frozenset[str] | None) -> str:
    """The named refusal for one `{type, ref}` source, or "" when it stands.
    With ``managed`` None, only whether it parses: a plan's sources as the curator checks them."""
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
    return "" if managed is None or ref.split("#", 1)[0].lower() in managed else REFUSAL_NOT_MANAGED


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


# --- plans and their gates ----------------------------------------------------------
#
# A plan is a reviewed record in the project repository (knowledge/plan/PLN-*.md,
# a2a/memory/plan.go). Each weekly run takes every active plan's open phase,
# the last approved one, and reads its gate: every item holds (met), one is
# known not to hold (not met), or one can't be read here (unknown, never met).
# The digest reports a plan only when that result changed since the last run,
# by id, phase and gate items' refs: never the plan's own text.
#
# This version reads pr-merged, issue-closed and record-active items. A
# record-active item reads the decisions and lessons the curator indexes from
# the same revision (record_set). A quiet-for item is unknown: the project
# repository's history isn't read here yet, so nothing it says can make a gate
# read met.
#
# Everything is read from git objects at one revision of the clone (the
# default branch the review cloned), never from its working tree: a link in
# the tree is a blob like any other and is skipped, and uncommitted edits
# count for nothing.

PLAN_LEAVES = ("plan", "plans")
KNOWLEDGE_LEAF_SUFFIXES = ("/decision", "/decisions", "/lesson", "/lessons")
# The curator's isSkippedRootKnowledgeFile (a2a/memory/types.go): files in a record directory that are no record.
SKIP_RECORD_FILES = frozenset({"index.md", "log.md", "readme.md", "state_of_being.md"})
# Bounds, so a large knowledge tree can't stall the weekly run. A plan file
# past them is skipped and counted; a gate item past them is unknown.
PLAN_FILES_MAX = 100
RECORD_FILE_MAX_BYTES = 4 << 20  # the curator's maxRecordFileBytes
# Every git read one run makes, and every pull request or issue it reads.
GIT_CALLS_MAX = 1000
FORGE_READS_MAX = 50
# The digest stays a chat message: at most this many plan lines, then one line
# counting the rest, and a line lists its unknown refs only while they're short.
PLAN_LINES_MAX = 5
PLAN_LINES_MAX_BYTES = 1024
PLAN_LINE_MAX_BYTES = 300
LINE_REFS_MAX_CHARS = 200
# A record's frontmatter past this isn't loaded; the pure-Python loader is slow on big ones.
FRONTMATTER_MAX_BYTES = 64 << 10
# One run's plan check stops reading here, and what's left is skipped or unknown.
RUN_SECONDS_MAX = 300
# The curator's rePlanID: at most six digits after the year, so no plan's line outgrows the digest.
PLAN_ID_RE = re.compile(r"\APLN-(?P<year>[0-9]{4})-[0-9]{3,6}\Z")
GATE_RECORD_ID_RE = re.compile(r"(?:DEC|LES)-[0-9]{4}-[0-9]{3,}")
PLAN_STATUSES = ("proposed", "active", "done", "abandoned")
PLAN_ACTIVE = "active"
PLAN_MAX_PHASES = 6
PLAN_MAX_GATE_ITEMS = 8
PLAN_MAX_QUIET_DAYS = 365
GATE_PR_MERGED = "pr-merged"
GATE_ISSUE_CLOSED = "issue-closed"
GATE_RECORD_ACTIVE = "record-active"
GATE_QUIET_FOR = "quiet-for"
# Each gate kind and the keys it reads (plan.go's closed set).
GATE_READS = {
    GATE_PR_MERGED: ("ref",),
    GATE_ISSUE_CLOSED: ("ref",),
    GATE_RECORD_ACTIVE: ("ref",),
    GATE_QUIET_FOR: ("days", "cites"),
}
PLAN_PHASE_KEYS = frozenset({"name", "approved", "gate"})
PLAN_GATE_KEYS = frozenset({"kind", "ref", "days", "cites"})

GATE_MET = "met"
GATE_NOT_MET = "not-met"
GATE_UNKNOWN = "unknown"
GATE_RESULTS = (GATE_MET, GATE_NOT_MET, GATE_UNKNOWN)
def _plain(value: Any) -> str:
    """A string field as the curator reads and trims it, else ""."""
    return _GO_EDGE_SPACE.sub("", value) if isinstance(value, str) else ""


def _whole_number_in(value: Any, lo: int, hi: int) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    # The range first: float() of an int past about 1.8e308 raises.
    return lo <= value <= hi and float(value).is_integer()


def plan_problems(meta: dict) -> list[str]:
    """A plan's frontmatter problems, as the curator's validatePlan finds them
    for a project record (decision_memory.py's validate_plan; a test holds the
    two to tests/data/plan_records.json). A plan with any is never indexed, so
    the review leaves it alone."""
    errs = []
    if not PLAN_ID_RE.fullmatch(record_id(meta)):
        errs.append("id")
    raw_status = meta.get("status")
    status = PLAN_ACTIVE if raw_status in (None, "") else (raw_status if isinstance(raw_status, str) else "")
    if status not in PLAN_STATUSES:
        errs.append("status")
    title = meta.get("title")
    if not (_plain(title) if isinstance(title, str) else isinstance(title, (int, float, bool))):
        errs.append("title")
    if not _plain(meta.get("intent")):
        errs.append("intent")
    sources = meta.get("sources")
    if not isinstance(sources, list) or not sources or any(source_refusal(s, None) for s in sources):
        errs.append("sources")
    phases = meta.get("phases")
    if not isinstance(phases, list) or not phases or len(phases) > PLAN_MAX_PHASES:
        return [*errs, "phases"]
    names, approved = set(), []
    for i, phase in enumerate(phases):
        if not isinstance(phase, dict):
            errs.append(f"phases[{i}]")
            continue
        name = _plain(phase.get("name"))
        if set(phase) - PLAN_PHASE_KEYS or not name or name in names or not isinstance(phase.get("approved"), bool):
            errs.append(f"phases[{i}]")
        names.add(name)
        approved.append(phase.get("approved") is True)
        gate = phase.get("gate")
        if not isinstance(gate, list) or not gate or len(gate) > PLAN_MAX_GATE_ITEMS:
            errs.append(f"phases[{i}].gate")
            continue
        for j, item in enumerate(gate):
            if gate_item_problem(item):
                errs.append(f"phases[{i}].gate[{j}]")
    if any(approved[i] and not approved[i - 1] for i in range(1, len(approved))):
        errs.append("approved order")
    if status in (PLAN_ACTIVE, "done") and approved and not approved[0]:
        errs.append("first phase")
    return errs


def gate_item_problem(item: Any) -> bool:
    if not isinstance(item, dict) or set(item) - PLAN_GATE_KEYS:
        return True
    kind = _plain(item.get("kind"))
    reads = GATE_READS.get(kind)
    if reads is None or any(key in item for key in PLAN_GATE_KEYS - {"kind", *reads}):
        return True
    if kind in (GATE_PR_MERGED, GATE_ISSUE_CLOSED):
        return not SOURCE_FORGE_REF.fullmatch(_plain(item.get("ref")))
    if kind == GATE_RECORD_ACTIVE:
        return not GATE_RECORD_ID_RE.fullmatch(_plain(item.get("ref")))
    return not (_whole_number_in(item.get("days"), 1, PLAN_MAX_QUIET_DAYS) and SOURCE_FORGE_REF.fullmatch(_plain(item.get("cites"))))


def _no_alias_loader():
    """yaml.SafeLoader that refuses any alias: plans and records never need one,
    and refusing them outright is simpler than bounding what they expand to."""
    import yaml  # noqa: PLC0415 -- the worker image's python3-yaml; only the plan reads need it

    class NoAliasLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.events.AliasEvent):
                raise yaml.composer.ComposerError(None, None, "an alias is refused here", self.peek_event().start_mark)
            return super().compose_node(parent, index)

    # A timestamp reads as the string written, as the curator's string fields
    # and the validator's loader (decision_memory._TextTimestampLoader) read it.
    NoAliasLoader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
        for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    return NoAliasLoader


def load_mapping(text: str | None) -> dict | None:
    """YAML text as a mapping, or None when it isn't one, is too big, or won't
    load. Safe and alias-free: the files are repository content the review
    didn't write, so nothing in them constructs anything but plain data, and
    nothing that doesn't load can stop the run."""
    import yaml  # noqa: PLC0415 -- the worker image's python3-yaml; only the plan reads need it

    if text is None or len(text) > FRONTMATTER_MAX_BYTES:
        return None
    try:
        loaded = yaml.load(text, Loader=_no_alias_loader())  # noqa: S506 -- a SafeLoader subclass
    except Exception:  # noqa: BLE001 -- safe_load also raises ValueError (a bad date) and RecursionError (deep nesting)
        return None
    return loaded if isinstance(loaded, dict) else None


# What a record file's text is to the review.
NO_FRONTMATTER = "no-frontmatter"   # the curator skips it too
UNREADABLE = "unreadable"           # it has frontmatter the review couldn't load: maybe a record the curator reads


def record_meta(text: str | None, strict: bool = False) -> dict | str:
    """A record file's frontmatter as the curator's ParseRecord finds it
    (a2a/memory/types.go: a leading BOM dropped, `---` and a newline first,
    the frontmatter up to the next newline-`---`), else NO_FRONTMATTER or UNREADABLE."""
    if text is None:
        return UNREADABLE
    trimmed = text[1:] if text.startswith("\ufeff") else text
    if not (trimmed.startswith("---\n") or trimmed.startswith("---\r\n")):
        return NO_FRONTMATTER
    rest = trimmed[4:]
    end = rest.find("\n---")
    if end < 0:
        return NO_FRONTMATTER
    # Nothing between the fences decodes to an empty record for the curator, which validation then refuses.
    meta = {} if not rest[:end].strip() else load_mapping(rest[:end])
    if meta is None:
        return UNREADABLE
    if strict and (record_keys_merge(meta) or not _plain_frontmatter(rest[:end], meta)):
        return MERGED
    return as_curator_keys(meta)


def _frontmatter_head(text: str) -> str:
    """The frontmatter record_meta loads, as text ("" when there's none)."""
    trimmed = text[1:] if text.startswith("\ufeff") else text
    return trimmed[4:].split("\n---", 1)[0] if trimmed.startswith("---") else ""


MERGED = "merged"  # frontmatter outside the plain form the review reads as the curator does (_plain_frontmatter)
RECORD_ID_TEXT_MAX = 80  # reSafeDocRecordID: a longer id is renamed by the loaders
_MAPPING_FIELDS = ("scope", "guard", "evidence")


def _plain_frontmatter(head: str, meta: dict) -> bool:
    """Whether a record's frontmatter is in the plain form whose reading here matches the curator's.
    Outside it the two YAML readers part ways in ways not worth mirroring one by one: a merge key
    (sigs.k8s.io/yaml lets it override earlier keys), a tag, a null key or an infinite or NaN
    number (no JSON form, so the curator's decode fails), a top-level field in another case (the
    external doc fallback matches keys exactly), and an id too long for the loaders to keep."""
    if not _untagged_and_unmerged(head):
        return False
    for key in meta:
        folded = go_fold(key)
        if folded in RECORD_META_KEYS and key != folded:
            return False
    if isinstance(meta.get("id"), str) and len(meta["id"]) > RECORD_ID_TEXT_MAX:
        return False
    return _json_shaped(meta)


def _untagged_and_unmerged(head: str) -> bool:
    """No explicit tag and no plain << merge key, read from the YAML events: a "!" or "<<" inside
    quoted text is text."""
    return _yaml_marks(head) == (False, False)


def _yaml_marks(head: str) -> tuple[bool, bool]:
    """(an explicit tag, a plain << key) in the YAML events; (True, True) when it won't parse."""
    import yaml  # noqa: PLC0415

    tagged = merged = False
    try:
        for event in yaml.parse(head, Loader=_no_alias_loader()):
            tagged = tagged or getattr(event, "tag", None) is not None
            merged = merged or (isinstance(event, yaml.ScalarEvent) and event.style is None and event.value == "<<")
    except Exception:  # noqa: BLE001 -- what won't parse is neither plain nor settled
        return True, True
    return tagged, merged


def _json_shaped(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return False
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if isinstance(value, dict):
        return all(key is not None and _json_shaped(v, depth + 1) for key, v in value.items())
    if isinstance(value, list):
        return all(_json_shaped(v, depth + 1) for v in value)
    return True


def record_keys_merge(meta: dict) -> bool:
    """Whether two top-level keys fold to one of RecordMeta's mapping fields (Scope and scope)."""
    folded = [go_fold(key) for key in meta]
    return any(folded.count(name) > 1 for name in _MAPPING_FIELDS)


# RecordMeta's json tags (a2a/memory/types.go; a test holds the two equal).
RECORD_META_KEYS = ("type", "id", "title", "status", "date", "repo", "role", "untrusted", "declares", "scope",
                    "guard", "evidence", "supersedes", "superseded_by", "sources", "intent", "phases")


def as_curator_keys(meta: dict) -> dict:
    """The frontmatter's top-level keys as the curator matches them. sigs.k8s.io/yaml goes through JSON,
    which matches a struct field by case-folded name, and its keys arrive sorted, so of `status`,
    `Status` and `STATUS` the last in byte order wins. Nested keys (a phase's, a gate's) are matched
    exactly there, and here."""
    view = {key: value for key, value in meta.items() if go_fold(key) not in RECORD_META_KEYS}
    named = sorted((key for key in meta if go_fold(key) in RECORD_META_KEYS), key=lambda key: key.encode("utf-8", "surrogatepass"))
    for key in named:
        view[go_fold(key)] = meta[key]
    return view


# The only code points outside ASCII that Go's simple case folding takes to an ASCII letter.
_GO_FOLDS_TO_ASCII = str.maketrans({"\u212a": "k", "\u017f": "s"})


def go_fold(key: Any) -> str | None:
    """A key folded as encoding/json matches a field name (bytes.EqualFold, one code point at a time),
    for comparing with the ASCII field names: str.casefold would also fold a ligature such as U+FB06
    to "st", which Go never matches."""
    if not isinstance(key, str):
        return None
    return "".join(ch.lower() if ch.isascii() else ch for ch in key.translate(_GO_FOLDS_TO_ASCII))


def record_id(meta: dict) -> str:
    """A record's id as text; never str() of a container, which an alias-built one could make huge."""
    value = meta.get("id")
    if isinstance(value, str):
        return value
    return str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else ""


def is_active(meta: dict) -> bool:
    return meta.get("status") in (None, "", PLAN_ACTIVE)


def _log(text: str) -> None:
    print(f"planner_state: {text}", file=sys.stderr)


class TooMany(Exception):
    """A bound was reached: the evidence behind it can't be read in full."""


LINK_MODE = "120000"
FILE_MODES = ("100644", "100755")


class Git:
    """One revision of the project repository clone, read from git objects."""

    def __init__(self, repo: Path, rev: str = "HEAD", deadline: float | None = None):
        self.repo, self.calls = repo, 0
        self._entry_cache: dict[str, tuple[str, int | None]] = {}
        self.deadline = deadline if deadline is not None else time.monotonic() + RUN_SECONDS_MAX
        resolved = self._run("rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
        # Resolved once, after --end-of-options so no value reads as an option; every later read names the commit.
        if not resolved or not re.fullmatch(r"[0-9a-f]{40,64}", resolved.strip()):
            raise Refused(f"--rev {rev!r} is not a revision of the project repository clone")
        self.rev = resolved.strip()

    def _run(self, *args: str) -> str | None:
        import subprocess  # noqa: PLC0415 -- only the plan reads run git

        self.calls += 1
        if self.calls > GIT_CALLS_MAX:
            raise TooMany(f"the plan check reached its bound of {GIT_CALLS_MAX} git reads")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TooMany(f"the plan check reached its bound of {RUN_SECONDS_MAX} seconds")
        # The clone named by -C, not one a GIT_DIR or GIT_WORK_TREE in the environment points at.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        try:
            done = subprocess.run(["git", "--literal-pathspecs", "-C", str(self.repo), *args], capture_output=True,
                                  stdin=subprocess.DEVNULL, env=env, check=False, timeout=min(60, left))
        except (OSError, subprocess.SubprocessError, ValueError):
            # ValueError: a path from the clone's own files with a NUL or a lone surrogate, which no argv
            # can carry. git couldn't say, so the path is left out, as an unreadable one is.
            return None
        # Decoded from bytes, as the curator reads the snapshot's: text mode would turn CR and CRLF into LF,
        # and a fence the curator refuses into one it takes.
        return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else None

    def _entries(self, spec: str) -> list[tuple[str, str, int | None]] | None:
        out = self._run("ls-tree", "-z", "--long", self.rev, "--", spec)
        if out is None:
            return None
        found = []
        for entry in out.split("\0"):
            meta, _, path = entry.partition("\t")
            fields = meta.split()
            if len(fields) == 4 and path:
                found.append((fields[0], path, int(fields[3]) if fields[3].isdigit() else None))
        return found

    def entry(self, path: str) -> tuple[str, int | None] | None:
        """The entry's mode and size at the revision, ("", None) when there's none, None when git couldn't say.
        Answers are kept, as one revision never changes, and a path under a missing directory is missing
        without asking git; an answer git couldn't give is asked again."""
        if path in self._entry_cache:
            return self._entry_cache[path]
        parts = path.split("/")
        if any(self._entry_cache.get("/".join(parts[:i])) == ("", None) for i in range(1, len(parts))):
            return ("", None)
        entries = self._entries(path)
        if entries is None:
            return None
        found = next(((mode, size) for mode, name, size in entries if name == path), ("", None))
        self._entry_cache[path] = found
        return found

    def mode(self, path: str) -> str | None:
        found = self.entry(path)
        return None if found is None else found[0]

    def files(self, folder: str) -> tuple[list[tuple[str, int]], int] | None:
        """The regular files directly in ``folder`` at the revision with their sizes, and how many links."""
        entries = self._entries(f"{folder}/")
        if entries is None:
            return None
        files = [(name, size) for mode, name, size in entries if mode in FILE_MODES and size is not None]
        links = sum(1 for mode, name, _ in entries if mode == LINK_MODE)
        return files, links

    def read(self, path: str) -> str | None:
        return self._run("show", f"{self.rev}:{path}")


def linked_on_the_way(git: Git, path: str) -> bool | None:
    """Whether any directory on ``path``'s way, or ``path`` itself, is a link (None: git couldn't say).
    The curator reads a broker snapshot, whose unpack drops every link, so a path behind one holds nothing."""
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        mode = git.mode("/".join(parts[:i]))
        if mode is None:
            return None
        if mode == LINK_MODE:
            return True
        if mode == "":
            return False
    return False


def record_roots(git: Git) -> tuple[list[str], bool]:
    """The knowledge roots the curator reads (a2a/memory/types.go intentRoots):
    the paths .kube-agents/intent.yaml names, else knowledge; and whether that
    couldn't be told for sure."""
    intent_path = ".kube-agents/intent.yaml"
    linked = linked_on_the_way(git, intent_path)
    if linked is None:
        return ["knowledge"], True
    if linked:
        return ["knowledge"], False  # the snapshot drops it
    found = git.entry(intent_path)
    if found is None:
        return ["knowledge"], True
    mode, size = found
    if mode in FILE_MODES and size is None:
        return ["knowledge"], True
    if mode in FILE_MODES and size > RECORD_FILE_MAX_BYTES:
        return ["knowledge"], False  # the snapshot drops it
    text = git.read(intent_path) if mode in FILE_MODES else None
    if mode in FILE_MODES and text is None:
        return ["knowledge"], True
    roots = []
    intent = load_mapping(text)
    if text is not None and intent is None and text.strip():
        # The curator falls back to knowledge on a file it can't read too; this one may be one it can.
        return ["knowledge"], True
    if intent is not None and ("\ufffd" in text or not _untagged_and_unmerged(text) or not _json_shaped(intent)):
        # Bytes that aren't UTF-8, a tag, a merge key (the curator lets it override paths), or a value with no
        # JSON form (its decode fails, so it reads knowledge): the two readers may not agree on the roots.
        return ["knowledge"], True
    # intentRootsFromYAML's struct field has no json tag, so its JSON decode takes any case of "paths",
    # the last spelling in byte order winning.
    spellings = sorted((key for key in (intent or {}) if go_fold(key) == "paths"), key=lambda key: key.encode("utf-8", "surrogatepass"))
    paths = intent[spellings[-1]] if spellings else None
    # The curator decodes paths into []string through JSON: an entry that is a list or a mapping
    # fails the whole file, which reads as knowledge, and a plain scalar YAML 1.1 reads as a number,
    # a bool or a null becomes Go's spelling of it (0x10 is "16", yes is "true"). That spelling isn't
    # mirrored here, so such an entry makes the roots uncertain.
    if not isinstance(paths, list) or any(isinstance(raw, (list, dict)) for raw in paths):
        return ["knowledge"], False
    uncertain = False
    for raw in paths:
        if raw is not None and not (isinstance(raw, str) and not _GO_YAML_NON_STRING.fullmatch(raw.strip())):
            uncertain = True
            continue
        clean = _plain(raw).strip("/") if isinstance(raw, str) else ""
        if clean and clean != "." and ".." not in clean and clean not in roots:
            roots.append(clean)
    return roots or ["knowledge"], uncertain


# Plain scalar text that sigs.k8s.io/yaml may read as something other than that text: anything
# number-led, .inf and .nan, and YAML 1.1's bool and null words. A quoted one is text to both, but the loader
# here can't tell them apart, so either counts as uncertain.
_GO_YAML_NON_STRING = re.compile(r"(?i)[-+0-9].*|\.[0-9].*|[-+]?\.(inf|nan)|y|n|yes|no|on|off|true|false|null|~")


def strip_knowledge_leaf(root: str) -> str:
    for leaf in KNOWLEDGE_LEAF_SUFFIXES:
        if root.endswith(leaf):
            return root[: -len(leaf)]
    return root


def plan_folders(roots: list[str]) -> list[str]:
    """Where the curator reads plans (plan.go LoadPlanRecords): each root's base, plan and plans.

    Each directory is cleaned as filepath.Join cleans it, so one root spelled two ways is read
    once, and one with a dot-led segment (.kube-agents, or the snapshot's own .repos and
    .staging) is left out, as the curator leaves it out. tests/data/plan_record_dirs.json holds
    this to the curator's planRecordDirs and decision_memory.py's _plan_record_dirs.
    """
    folders = []
    for root in roots:
        base = strip_knowledge_leaf(root)
        for leaf in PLAN_LEAVES:
            folder = posixpath.normpath(f"{base}/{leaf}")
            if folder not in folders and not any(part.startswith(".") for part in folder.split("/")):
                folders.append(folder)
    return folders


def plan_files(git: Git) -> tuple[list[str], int]:
    """The plan files the curator reads, at most PLAN_FILES_MAX of them, and how
    many the review left out: past the file count, or unreadable. A link or a file over 4 MiB holds
    nothing: the snapshot drops it."""
    roots, uncertain = record_roots(git)
    found, left_out = [], int(uncertain)
    for folder in plan_folders(roots):
        linked = linked_on_the_way(git, folder)
        if linked is None:
            left_out += 1
            continue
        if linked or git.entry(folder) == ("", None):
            continue  # no such folder in the snapshot: nothing to list
        listed = git.files(folder)
        if listed is None:
            left_out += 1
            continue
        files, _links = listed
        for path, size in files:
            name = path.rsplit("/", 1)[-1]
            if not name.endswith(".md") or name.lower() in SKIP_RECORD_FILES or path in found:
                continue
            if size > RECORD_FILE_MAX_BYTES:
                continue  # the snapshot drops it
            if len(found) >= PLAN_FILES_MAX:
                left_out += 1
                continue
            found.append(path)
    return found, left_out


class ManagedUnreadable(Exception):
    """The install's managed repositories couldn't be read, so no gate ref can be judged managed."""


class Forge:
    """Pull request and issue states, and the managed repositories, read through the version-control skill's vcs.py."""

    def __init__(self, vcs: str):
        self.vcs = vcs

    def managed(self, timeout: float = 60) -> list[str]:
        """The managed repositories as `host/owner/name`, from `vcs.py identity --managed`'s `managedRepositories`.

        `--managed`, because the review has cloned by now: a plain `identity` with a clone present
        names that clone's repository, and the broker answers its identity, not the managed list.

        The broker answers each as `host/owner/name`, the name a forge read takes, kept as listed
        (managed_names matches gate refs to them); a name of any other shape can't be a gate
        ref's repository. The model never
        passes this list: it is the scope check for which refs are read. Anything unreadable raises
        ManagedUnreadable, never an empty list, so the review fails closed rather than reading
        every gate as unknown.
        """
        import subprocess  # noqa: PLC0415 -- only the plan reads call the forge

        try:
            done = subprocess.run([sys.executable, self.vcs, "identity", "--managed"], capture_output=True,
                                  stdin=subprocess.DEVNULL, text=True, check=False, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ManagedUnreadable(f"vcs.py identity didn't run: {type(exc).__name__}") from None
        if done.returncode != 0:
            raise ManagedUnreadable(f"vcs.py identity exited {done.returncode}")
        try:
            names = json.loads(done.stdout).get(MANAGED_KEY)
        except (ValueError, AttributeError):
            raise ManagedUnreadable("vcs.py identity didn't answer a JSON object") from None
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ManagedUnreadable(f"vcs.py identity's answer has no {MANAGED_KEY} list")
        return [name for name in names if name.partition("/")[0] and MANAGED_NAME_RE.fullmatch(name.partition("/")[2])]

    def state(self, kind: str, repo: str, number: int, timeout: float = 120) -> str | None:
        import subprocess  # noqa: PLC0415 -- only the plan reads call the forge

        noun = "proposal" if kind == GATE_PR_MERGED else "issue"
        try:
            done = subprocess.run([sys.executable, self.vcs, noun, "view", str(number), "--repo", repo],
                                  capture_output=True, stdin=subprocess.DEVNULL, text=True, check=False, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        try:
            found = json.loads(done.stdout).get(noun)
        except (ValueError, AttributeError):
            return None
        state = found.get("state") if isinstance(found, dict) else None
        return state.lower() if isinstance(state, str) else None


# The key the broker's `identity` answers the install's managed repositories under
# (credential_proxy.PROFILE_IDENTITY_MANAGED_KEY), and the `owner/name` after each
# `host/` that a gate ref is matched by.
MANAGED_KEY = "managedRepositories"
MANAGED_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# The version-control skill beside this one, whose vcs.py reads the forge through the broker.
VCS_SCRIPT = str(Path(__file__).resolve().parents[2] / "version-control" / "scripts" / "vcs.py")


def managed_names(names: list[str]) -> dict[str, str]:
    """Each managed `owner/name`, case folded, to the `host/owner/name` the broker listed.

    A gate ref names no host, so it's matched by `owner/name`, and read by the full name:
    the broker refuses a name with no host when the install serves more than one forge.
    A name two hosts share is left out, as a ref can't say which host it means.
    """
    found: dict[str, dict[str, str]] = {}
    for name in names:
        host, _, path = name.partition("/")
        if host and MANAGED_NAME_RE.fullmatch(path):
            found.setdefault(path.lower(), {}).setdefault(name.lower(), name)
    return {slug: next(iter(full.values())) for slug, full in found.items() if len(full) == 1}


class Evidence:
    """What one run reads, each once: each pull request's or issue's state, up to FORGE_READS_MAX of them."""

    def __init__(self, managed: dict[str, str], forge: Forge, deadline: float):
        self.managed, self.forge, self.deadline = managed, forge, deadline
        self._states: dict[tuple[str, str], str | None] = {}
        self.git: Git | None = None
        self._records: RecordSet | None = None

    def records(self) -> RecordSet:
        """The indexed decisions and lessons, read once a run and only when a record-active item asks."""
        if self._records is None:
            try:
                self._records = record_set(self.git) if self.git is not None else None
            except TooMany as exc:
                _log(f"{exc}; record-active items are unknown")
            if self._records is None:
                self._records = RecordSet()
                self._records.unknown = True
        return self._records

    def state(self, kind: str, ref: str, repo: str) -> str | None:
        if (kind, ref) not in self._states:
            if len(self._states) >= FORGE_READS_MAX:
                _log(f"the plan check reached its bound of {FORGE_READS_MAX} pull request and issue reads; {ref} is unknown")
                return None
            left = self.deadline - time.monotonic()
            if left <= 0:
                _log(f"the plan check reached its bound of {RUN_SECONDS_MAX} seconds; {ref} is unknown")
                return None
            number = ref.partition("#")[2]
            self._states[(kind, ref)] = self.forge.state(kind, repo, int(number), timeout=min(120, left))
        return self._states[(kind, ref)]

    def item(self, item: dict) -> tuple[str, str]:
        """One gate item's result and the ref the digest names it by."""
        kind = _plain(item.get("kind"))
        ref = _plain(item.get("cites") if kind == GATE_QUIET_FOR else item.get("ref"))
        if kind == GATE_RECORD_ACTIVE:
            return self.records().active(ref), ref
        # quiet-for is not read here yet: the history it needs comes in its own change.
        repo = self.managed.get(ref.partition("#")[0].lower())
        if kind not in (GATE_PR_MERGED, GATE_ISSUE_CLOSED) or repo is None:
            return GATE_UNKNOWN, ref
        state = self.state(kind, ref, repo)
        if state is None:
            return GATE_UNKNOWN, ref
        return (GATE_MET if state == ("merged" if kind == GATE_PR_MERGED else "closed") else GATE_NOT_MET), ref


def plan_line(plan_id: str, result: dict) -> str:
    """The plan's digest line: its id, the open phase, the gate's result, and gate refs only."""
    head = f"- plan: {plan_id} phase {result['shown']}: gate "
    if result["gate"] == GATE_MET:
        tail = f"Phase {result['next']} awaits approval: ask me to approve it." if result["next"] else "That was its last phase."
        return head + f"met ({result['of']}/{result['of']}). " + tail
    if result["gate"] == GATE_NOT_MET:
        return head + f"not met ({result['met']}/{result['of']})."
    refs = " ".join(result["unknown"])
    if len(refs) > LINE_REFS_MAX_CHARS:
        refs = f"{len(result['unknown'])} items"
    return head + "unknown: " + refs + " can't be read here."


# --- the project records the curator indexes (record-active) -------------------------
#
# The curator indexes a project repository from a broker snapshot (curator.go indexProjectRepo):
# links and files past 4 MiB dropped, only the paths isAllowedVerifiedArchivePath admits, then
# LoadRecords and the external doc folders, each record checked by ValidateRecord and, as a project
# record, SourcesRefusal (projectRecords). tests/data/project_record_set.json holds this reading
# and the curator's to the same rows.

# types.go externalDocDirs, in its order.
EXTERNAL_DOC_DIRS = (
    "knowledge/runbook", "knowledge/runbooks", "knowledge/cluster-blueprint", "knowledge/cluster-blueprints",
    "knowledge/blueprints", "knowledge/tenancy-model", "knowledge/tenancy-models", "knowledge/tenancy",
    "knowledge/metric-definition", "knowledge/metric-definitions", "knowledge/metrics", "knowledge/escalation",
    "knowledge/escalations", "knowledge/observation", "knowledge/observations", "docs/adr", "docs/adrs",
    "docs/decisions", "docs/rfcs", "docs/runbooks", "docs/playbooks", "adr", "decisions", "rfcs", "runbooks",
    "playbooks",
)
RECORD_ID_IN_TEXT_RE = re.compile(r"(?:DEC|LES)-[0-9]{4}-[0-9]{3,}")
RECORD_STATUSES = ("proposed", "active", "rejected", "superseded", "retired")
# Below the snapshot's 32 MiB, with room for what else it carries: past it, nothing is certain.
RECORD_BYTES_MAX = 24 << 20
# RecordMeta's text fields, which a value of another type fails to decode, dropping the file.
_RECORD_TEXT_KEYS = ("type", "id", "title", "status", "date", "repo", "role", "superseded_by")


def _go_ext(path: str) -> str:
    """filepath.Ext: from the last dot in the last segment, so ".md" and "..md" end in ".md"."""
    name = path.rsplit("/", 1)[-1]
    return name[name.rfind("."):] if "." in name else ""


def snapshot_admits(path: str, plan_dirs: frozenset = frozenset()) -> bool:
    """Whether the snapshot unpack keeps this file (curator.go isAllowedVerifiedArchivePath, then
    isAllowedVerifiedPlanPath): .kube-agents/intent.yaml, a .md, .yaml or .yml under knowledge/, a .md
    under an external doc folder, or a .md directly in a plan folder with no dot-led segment."""
    segs = path.split("/")
    if any(seg in ("..", ".git") for seg in segs):
        return False
    if path == ".kube-agents/intent.yaml":
        return True
    ext = _go_ext(path).lower()
    if path.startswith("knowledge/") and ext in (".md", ".yaml", ".yml"):
        return True
    if ext != ".md":
        return False
    if any(path.startswith(d + "/") for d in EXTERNAL_DOC_DIRS):
        return True
    return posixpath.dirname(path) in plan_dirs and not any(seg.startswith(".") for seg in segs)


SNAPSHOT_BYTES_MAX = 32 << 20  # maxBrokerSnapshotBytes, and the broker's default ceiling on the tar
_SNAPSHOT_JSON_BYTES = 4096  # the snapshot answer's JSON around archiveBase64, generously
# vcs_broker.py's tar measure (_tar_bytes), mirrored; a test holds the two equal.
_TAR_BLOCK = 512
_TAR_NAME_FIELD = 100
_TAR_PAX_RECORD_OVERHEAD = 32
_TAR_RECORD = 20 * _TAR_BLOCK
_GIT_DIRECTORY_MODES = ("040000", "160000")


def _tar_padded(size: int, unit: int) -> int:
    return -(-size // unit) * unit


def _tar_pax(length: int) -> int:
    return 0 if length <= _TAR_NAME_FIELD else _TAR_BLOCK + _tar_padded(length + _TAR_PAX_RECORD_OVERHEAD, _TAR_BLOCK)


def snapshot_measure(listing: str) -> tuple[int, int]:
    """(the tar's bytes, the regular files' bytes) for `ls-tree -r -t -z` in the broker's listing format,
    as vcs_broker.py's _tar_bytes and _unpacked_bytes count them."""
    tar, unpacked = 2 * _TAR_BLOCK, 0
    for entry in listing.split("\0"):
        if not entry:
            continue
        mode, size, path = entry.split(" ", 2)
        name_bytes = len(path.encode("utf-8", "surrogateescape")) + (mode in _GIT_DIRECTORY_MODES)
        tar += _TAR_BLOCK + _tar_pax(name_bytes)
        if mode == LINK_MODE:
            tar += _tar_pax(int(size))
        elif mode not in _GIT_DIRECTORY_MODES:
            tar += _tar_padded(int(size), _TAR_BLOCK)
            unpacked += int(size)
    return _tar_padded(tar + 2 * _TAR_BLOCK, _TAR_RECORD), unpacked


def tree_fits_snapshot(git: Git) -> bool | None:
    """Whether the whole tree surely comes back as one snapshot the curator unpacks whole: the broker
    serves it (its tar within the default ceiling, its files within the curator's maxBytes) and the
    answer, the tar as base64 text in JSON, is within the curator's read bound. Past any of those the
    curator narrows the snapshot or fails, which isn't mirrored. None when git couldn't say."""
    listing = git._run("ls-tree", "-r", "-t", "-z", "--format=%(objectmode) %(objectsize) %(path)", git.rev)
    if listing is None:
        return None
    try:
        tar, _ = snapshot_measure(listing)
    except ValueError:
        return None
    # The answer is the bound that binds: it is longer than the tar, which is longer than its files, so within
    # it the broker's ceiling and the curator's maxBytes hold too.
    return -(-tar // 3) * 4 + _SNAPSHOT_JSON_BYTES <= SNAPSHOT_BYTES_MAX


class RecordSet:
    """Each indexed record id's statuses (a duplicated id keeps every copy), the ids a file the review
    couldn't settle may carry, and whether nothing at all can be told."""

    def __init__(self):
        self.statuses: dict[str, list[str]] = {}
        self.uncertain: set[str] = set()
        self.unknown = False

    def unsure(self, text: str | None, path: str = "") -> None:
        """A file the review can't read as the curator does: the ids its frontmatter and its file name
        name are uncertain (a loader may give it either), and if it could spell one some other way (an
        escape), every id is."""
        self.uncertain.update(id_.upper() for id_ in re.findall(RECORD_ID_IN_TEXT_RE.pattern, path.rsplit("/", 1)[-1], re.I))
        parsed = record_meta(text)
        if isinstance(parsed, dict) and not _yaml_marks(_frontmatter_head(text))[0]:
            # It loads: the ids are in its scalars as the parser decodes them (escapes and all), read from
            # the events so a value a merge key brings in counts too, though the loader drops it.
            scalars = _yaml_scalars(_frontmatter_head(text))
            if scalars is not None:
                self.uncertain.update(RECORD_ID_IN_TEXT_RE.findall("\n".join(scalars)))
                self.uncertain.update(RECORD_ID_IN_TEXT_RE.findall(_frontmatter_head(text)))
                return
        head = None if text is None else text.split("\n---", 1)[0]
        # It doesn't load, or it is tagged (a tag such as !!binary spells an id the loader shows otherwise):
        # with an escape or a tag, any id may be in it.
        if head is None or "\\" in head or "!" in head or "\ufffd" in head:
            self.unknown = True
            return
        self.uncertain.update(RECORD_ID_IN_TEXT_RE.findall(head))

    def active(self, ref: str) -> str:
        """record-active for ref: met while every copy is active, not met while none is or there's none."""
        if self.unknown or ref in self.uncertain:
            return GATE_UNKNOWN
        found = self.statuses.get(ref, [])
        if found and all(status == "active" for status in found):
            return GATE_MET
        if any(status == "active" for status in found):
            return GATE_UNKNOWN  # the curator keeps one copy, and which one isn't fixed
        return GATE_NOT_MET


def _yaml_scalars(head: str) -> list[str] | None:
    """Every scalar in the YAML events, decoded, keys and merged-in values included; None when it won't parse."""
    import yaml  # noqa: PLC0415

    try:
        return [event.value for event in yaml.parse(head, Loader=_no_alias_loader()) if isinstance(event, yaml.ScalarEvent)]
    except Exception:  # noqa: BLE001
        return None


# RecordEvidence's one []string field. Its other fields, and RecordGuard's rule and severity, are strings;
# RecordScope's four are []string, and a key a struct doesn't name is ignored (a2a/memory/types.go).
_STRING_LIST_FIELDS = (("evidence", "rejected_proposals"),)


def _record_text_problem(meta: dict) -> str:
    """Why the curator's decode would drop this frontmatter, or "": a text field that isn't text, or a
    nested field of a type its struct doesn't take. "?" when the review can't tell."""
    for key in _RECORD_TEXT_KEYS:
        if isinstance(meta.get(key), (list, dict)):
            return "type"  # a scalar decodes as its text (sigs.k8s.io/yaml reads the target type), a list or mapping doesn't
    if isinstance(meta.get("untrusted"), str):
        return "?"  # y, n and their capitals are bools to the curator's YAML 1.1, text to this loader
    if meta.get("untrusted") is not None and not isinstance(meta.get("untrusted"), bool):
        return "type"
    for key, fields in (("scope", ("paths", "resources", "clusters", "checks")), ("evidence", None), ("guard", None)):
        value = meta.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            return "type"
        for name, item in value.items():
            if item is None or (key == "guard" and name == "expect"):
                continue  # guard.expect is a struct, which record_problems leaves unsettled
            if (key, name) in _STRING_LIST_FIELDS or (key == "scope" and name in fields):
                if not (isinstance(item, list) and not any(isinstance(v, (list, dict)) for v in item)):
                    return "type"  # a []string field: a list of scalars decodes, anything else fails
            elif isinstance(item, (list, dict)) and key != "scope":
                return "type"  # a string field takes a scalar as its text, never a list or mapping
    if meta.get("supersedes") is not None and not (isinstance(meta["supersedes"], list) and not any(isinstance(v, (list, dict)) for v in meta["supersedes"])):
        return "type"
    if meta.get("declares") is not None and not isinstance(meta["declares"], list):
        return "type"
    if meta.get("declares"):
        return "?"  # normalizeDeclaresIntoMeta turns declares into scope and a guard, which isn't mirrored
    for key in ("scope", "guard", "evidence", "sources"):
        value = meta.get(key)
        for item in (value if isinstance(value, list) else [value]):
            # The curator's JSON decode matches a nested key by case-folded name; only the exact one is read here.
            if isinstance(item, dict) and any(go_fold(name) != name for name in item):
                return "?"
    if _holds_tagged(meta):
        return "?"  # binary, set or ordered-map tags load as values the curator's decode reads otherwise
    return ""


def _holds_tagged(value: Any, depth: int = 0) -> bool:
    if isinstance(value, (bytes, bytearray, set, frozenset, tuple)) or depth > 32:
        return True
    if isinstance(value, dict):
        return any(_holds_tagged(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return any(_holds_tagged(v, depth + 1) for v in value)
    return False


def _go_has_text(value: Any, trim: bool = True) -> bool:
    """Whether a string field the curator decodes value into is non-empty: a number, bool or date
    becomes its text, which never is."""
    if value is None:
        return False
    if not isinstance(value, str):
        return True
    return bool(_go_trim(value) if trim else value)


def record_problems(meta: dict) -> list[str]:
    """ValidateRecord for a decision or lesson as a project record (types.go), the source check included.
    "?" means a check the review doesn't mirror."""
    errs = []
    raw_status = meta.get("status")
    status = "active" if raw_status in (None, "") else raw_status
    if meta.get("type") not in ("decision", "lesson"):
        errs.append("type")
    if not (isinstance(meta.get("id"), str) and RECORD_ID_RE.fullmatch(meta["id"])):
        errs.append("id")
    if status not in RECORD_STATUSES:
        errs.append("status")
    if not _go_has_text(meta.get("title")):
        errs.append("title")
    scope = meta.get("scope") or {}
    if not any(scope.get(k) for k in ("paths", "resources", "checks")):
        errs.append("scope")
    guard = meta.get("guard") or {}
    if guard.get("severity") not in (None, "", "block", "warn", "info"):
        errs.append("guard")
    if guard.get("expect") is not None:
        errs.append("?")
    if meta.get("type") == "lesson" and status == "active" and not _go_has_text((meta.get("evidence") or {}).get("pull_request")):
        errs.append("evidence")
    if status == "superseded" and not _go_has_text(meta.get("superseded_by"), trim=False):
        errs.append("superseded_by")
    sources = meta.get("sources")
    # A single source not in a list reads as a bare one (RecordSources), which the project check refuses.
    if not isinstance(sources, list) or not sources or any(source_refusal(src, None) for src in sources):
        errs.append("sources")
    return errs


# reExternalDocID, the id a doc's file name gives it when its frontmatter gives none.
_EXTERNAL_DOC_ID_RE = re.compile(r"(?i)\b(DEC-[0-9]{4}-[0-9]{3,}|LES-[0-9]{4}-[0-9]{3,}|ADR-[0-9]{1,5}|RFC-[0-9]{1,5}|RUN-[0-9]{1,5}"
                                 r"|BP-[0-9]{1,5}|TEN-[0-9]{1,5}|MET-[0-9]{1,5}|ESC-[0-9]{1,5}|OBS-[0-9]{1,5})\b", re.ASCII)
_SAFE_DOC_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}")


def _external_doc_claim(meta: dict | None, path: str) -> str:
    """The id parseExternalDocRecord gives a doc that isn't a full record: its frontmatter's, else
    the decision or lesson id in its file name."""
    # isValidDocRecordID: the safe pattern, and never "." or "..".
    if meta and isinstance(meta.get("id"), str) and _go_trim(meta["id"]) not in (".", "..") and _SAFE_DOC_ID_RE.fullmatch(_go_trim(meta["id"])):
        return _go_trim(meta["id"])
    found = _EXTERNAL_DOC_ID_RE.search(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    return found.group(1).upper() if found else ""


def record_set(git: Git) -> RecordSet:
    """The decisions and lessons the curator indexes from this revision, by id."""
    found = RecordSet()
    roots, uncertain = record_roots(git)
    # LoadRecords reads a root through filepath.Join, which cleans it (./knowledge is knowledge); not mirrored.
    if uncertain or any(posixpath.normpath(root) != root for root in roots):
        found.unknown = True
        return found
    dirs: list[str] = []
    for root in roots:
        base = strip_knowledge_leaf(root)
        for d in (root, base, *(f"{base}/{leaf}" for leaf in ("decision", "lesson", "decisions", "lessons"))):
            d = d.strip("/")
            if d and d not in dirs:
                dirs.append(d)
    plan_dirs = frozenset(plan_folders(roots))
    if not tree_fits_snapshot(git):
        found.unknown = True
        return found
    loaded_ids: set[str] = set()
    total = 0

    def read_dir(folder: str, external: bool) -> list[tuple[str, str]]:
        nonlocal total
        linked = linked_on_the_way(git, folder)
        if linked is None:
            found.unknown = True
            return []
        if linked or git.entry(folder) == ("", None):
            return []  # a link is dropped from the snapshot, as a missing folder holds nothing
        listed = git.files(folder)
        if listed is None:
            found.unknown = True
            return []
        out = []
        for path, size in sorted(listed[0]):
            name = path.rsplit("/", 1)[-1].lower()
            # LoadRecords and the doc loader take a ".md" suffix as written: a.MD is admitted, never loaded.
            if not path.endswith(".md") or name in SKIP_RECORD_FILES or not snapshot_admits(path, plan_dirs):
                continue
            if external and (name == "template.md" or name.startswith("0000-")):
                continue
            if size > RECORD_FILE_MAX_BYTES:
                continue  # the snapshot drops it
            total += size
            if total > RECORD_BYTES_MAX:
                found.unknown = True
                return []
            text = git.read(path)
            if text is None:
                found.unknown = True
                return []
            out.append((path, text))
        return out

    def index(meta: dict) -> None:
        status = "active" if meta.get("status") in (None, "") else meta["status"]
        found.statuses.setdefault(meta["id"], []).append(status)

    for folder in dirs:
        for path, text in read_dir(folder, False):
            meta = record_meta(text, strict=True)
            if isinstance(meta, dict) and "\ufffd" in _frontmatter_head(text):
                meta = UNREADABLE  # git's bytes weren't UTF-8 (read with replacement), which the curator's decode refuses
            if meta == NO_FRONTMATTER:
                continue  # ParseRecord refuses it
            if not isinstance(meta, dict):
                found.unsure(text, path)
                continue
            problem = _record_text_problem(meta)
            if problem == "type":
                continue  # the curator's decode fails, and LoadRecords skips the file
            if isinstance(meta.get("id"), str):
                loaded_ids.add(meta["id"])
            errs = record_problems(meta) if not problem else ["?"]
            if "?" in errs:
                found.unsure(text, path)
            elif not errs:
                index(meta)
    # loadExternalDocRecordsFromRoots: a doc that reads as a full record keeps its id, and is skipped
    # when an earlier record or doc has it; any other doc takes an id from its frontmatter or file
    # name and is never indexed (it has no sources), but it still holds that id against later docs.
    for folder in EXTERNAL_DOC_DIRS:
        for path, text in read_dir(folder, True):
            meta = record_meta(text, strict=True)
            if isinstance(meta, dict) and "\ufffd" in _frontmatter_head(text):
                meta = UNREADABLE
            if text.startswith("\ufeff") and not (isinstance(meta, dict) and not _record_text_problem(meta) and not record_problems(meta)):
                # parseExternalDocRecord's fallback for a doc that isn't a full record keeps the BOM, so its
                # frontmatter isn't read there: whichever id the doc claims can't be told.
                for candidate in (_external_doc_claim(meta if isinstance(meta, dict) else None, path), _external_doc_claim(None, path)):
                    if candidate:
                        found.uncertain.add(candidate)
                        loaded_ids.add(candidate)
                continue
            if meta in (UNREADABLE, MERGED) or (isinstance(meta, dict) and _record_text_problem(meta) == "?"):
                found.unsure(text, path)
                continue
            full = isinstance(meta, dict) and not _record_text_problem(meta)
            errs = record_problems(meta) if full else ["not a record"]
            if "?" in errs:
                found.unsure(text, path)
                continue
            project = full and isinstance(meta.get("role"), str) and meta["role"] == "project"
            if full and not [e for e in errs if e != "sources" or project]:
                if meta["id"] in loaded_ids:
                    continue
                loaded_ids.add(meta["id"])
                if not errs:
                    index(meta)
                continue
            claimed = _external_doc_claim(meta if isinstance(meta, dict) else None, path)
            if claimed and isinstance(meta, dict) and meta.get("id") is not None and not isinstance(meta["id"], str):
                found.uncertain.add(claimed)  # the curator claims the id's text, which the review doesn't spell
            if claimed:
                loaded_ids.add(claimed)  # a frontmatter id already held is skipped, which holds it all the same
    return found


def plan_results(repo: Path | None, managed: list[str], forge: Forge, rev: str = "HEAD", git_for=Git) -> dict:
    """Each active, valid plan's open phase and gate result, by plan id. No project repository: no plans."""
    if repo is None or not repo.is_dir():
        return {}
    deadline = time.monotonic() + RUN_SECONDS_MAX
    evidence = Evidence(managed_names(managed), forge, deadline)
    try:
        git = git_for(repo, rev, deadline)
        evidence.git = git
        paths, left_out = plan_files(git)
    except TooMany as exc:
        _log(f"{exc}; no plan was read")
        return {}
    seen: dict[str, int] = {}
    found = {}
    for path in paths:
        try:
            meta = record_meta(git.read(path))
        except TooMany as exc:
            _log(f"{exc}; the plans left were not read")
            break
        if meta == UNREADABLE:
            left_out += 1
            continue
        if not isinstance(meta, dict) or meta.get("type") != "plan" or plan_problems(meta):
            continue
        plan_id = record_id(meta)
        seen[plan_id] = seen.get(plan_id, 0) + 1
        if not is_active(meta):
            continue
        phases = meta["phases"]
        index = max(i for i, phase in enumerate(phases) if phase["approved"] is True)
        items = [evidence.item(item) for item in phases[index]["gate"]]
        results = [result for result, _ in items]
        gate = GATE_NOT_MET if GATE_NOT_MET in results else GATE_UNKNOWN if GATE_UNKNOWN in results else GATE_MET
        following = phases[index + 1] if index + 1 < len(phases) else None
        found[plan_id] = {
            "phase": index + 1,
            "gate": gate,
            # By number only: a phase's name is author text.
            "shown": str(index + 1),
            "next": str(index + 2) if following else None,
            "met": results.count(GATE_MET),
            "of": len(results),
            "unknown": sorted({ref for result, ref in items if result == GATE_UNKNOWN}),
        }
    if left_out:
        _log(f"{left_out} plan files or folders past the bound of {PLAN_FILES_MAX} files, or unreadable, were not read")
    # Two files claiming one id: the review can't tell which the curator kept, so it reports neither.
    return {plan_id: result for plan_id, result in found.items() if seen[plan_id] == 1}


def changed_plans(previous: dict, current: dict) -> list[str]:
    """The plans whose phase or gate result differs from the last review's, sorted."""
    return sorted(plan_id for plan_id, now in current.items() if previous.get(plan_id) != now)


def plans_report(results: dict, previous: dict) -> dict:
    state = {plan_id: {"phase": r["phase"], "gate": r["gate"]} for plan_id, r in results.items()}
    changed = changed_plans(previous, state)
    # The plan lines stay a small part of the digest, whatever the plans hold: past
    # the bounds, a changed plan is counted in one last line instead of named.
    lines, size, more = [], 0, 0
    for plan_id in changed:
        line = plan_line(plan_id, results[plan_id])
        cost = len(line.encode("utf-8")) + 1
        if len(lines) < PLAN_LINES_MAX and cost <= PLAN_LINE_MAX_BYTES and size + cost <= PLAN_LINES_MAX_BYTES:
            lines.append(line)
            size += cost
        else:
            more += 1
    if more:
        lines.append(f"- plan: {more} more plans changed since the last review; ask me about them.")
    return {"plans": state, "changed": changed, "lines": lines}


def check_plan_results(plans: Any) -> None:
    if not isinstance(plans, dict):
        raise Refused("plans maps each plan id to its open phase and gate result")
    for plan_id, entry in plans.items():
        if not (isinstance(plan_id, str) and PLAN_ID_RE.fullmatch(plan_id)):
            raise Refused(f"plans is keyed by plan id: {str(plan_id)[:40]!r}")
        if (not isinstance(entry, dict) or set(entry) != {"phase", "gate"} or entry["gate"] not in GATE_RESULTS
                or not _whole_number_in(entry["phase"], 1, PLAN_MAX_PHASES)):
            raise Refused(f"{plan_id} in plans is {{\"phase\": 1-{PLAN_MAX_PHASES}, \"gate\": one of {list(GATE_RESULTS)}}}, as the plans subcommand prints it")


# --- a drafted plan, for a person to commit ------------------------------------------
#
# A plan is a project record at knowledge/plan/PLN-YYYY-NNN.md (a2a/memory/plan.go).
# Asked in chat, the planner replies with the drafted file, its path and a
# new-file link, as for a record: merging it approves the plan and its first
# phase. plan_refusals is plan.go's validatePlan and decision_memory.py's
# validate_plan for the frontmatter this script writes;
# tests/data/plan_records.json holds the three to the same rows.

PLAN_GATE_KINDS = ("pr-merged", "issue-closed", "record-active", "quiet-for")
PLAN_GATE_READS = {"pr-merged": ("ref",), "issue-closed": ("ref",), "record-active": ("ref",), "quiet-for": ("days", "cites")}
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


def run(argv: list[str] | None = None, store_factory=open_store, now=utc_now,
        forge_factory=lambda: Forge(VCS_SCRIPT)) -> tuple[int, dict]:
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
    plans = commands.add_parser("plans")
    plans.add_argument("--last")
    for sub in (plans, save):
        sub.add_argument("--repo")
        sub.add_argument("--rev", default="HEAD")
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
        if args.command == "plans":
            last = {}
            if args.last:
                try:
                    last = json.loads(_read(args.last))
                except ValueError:
                    raise Refused(f"{args.last} is not JSON") from None
            previous = last.get("plans") if isinstance(last, dict) and isinstance(last.get("plans"), dict) else {}
            return 0, plans_report(read_plans(args, forge_factory), previous)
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
        previous = store.current()
        found = read_plans(args, forge_factory) if args.repo else None
        state = next_state(previous, given, digest, when, found)
        return 0, {"saved": store.save(state, digest, when), "named": len(state["named"])}
    except Refused as exc:
        return 2, {"error": str(exc)}
    except (StoreError, ManagedUnreadable) as exc:
        return 1, {"error": str(exc)}


def read_plans(args: argparse.Namespace, forge_factory) -> dict:
    """plan_results for --repo at --rev, with the managed repositories the broker answers.

    No --repo: no plans, and no forge call at all.
    """
    if not args.repo:
        return {}
    forge = forge_factory()
    return plan_results(Path(args.repo), forge.managed(), forge, args.rev)


def main() -> int:
    code, out = run()
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

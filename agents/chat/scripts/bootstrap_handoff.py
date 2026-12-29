"""The onboarding sweep's hand-off to ranking, run by ``bootstrap_scan_gate.py``.

After the gate files the sweep card, this module runs once a minute on the
gate's tick: it files one ``bootstrap-inventory-cluster-*`` card per carded
Cluster Agent (up to the first-run cap), waits for those cards and the sweep to settle, writes
``INVENTORY.raw.md`` from their structured ``metadata``, and files the
``bootstrap-inventory-prioritize`` card that ranks it into the report the user
receives — or, when no cluster's audit reached the raw file, writes that report
itself, saying so, and files no ranking card. The sweep's worker only lists the fleet and audits any cluster with
no Cluster Agent, and the clusters past the first-run cap (#3702).

It is code rather than SOP text because each of these steps is mechanical
and the worker could not do them reliably: it has no tool that waits
(``execute_code`` is blocked in single-query mode, and ``sleep`` in the shell
sandbox returns early, #1981), so it closed or blocked its card over running
children; it typed the raw file by hand and left out the ```findings block
``inventory_findings.py extract`` needs; and it filed the ranking card without
its idempotency key.

Once-only, like the sweep: ``.bootstrap_handoff_filed`` records which sweep was
handed off and which ranking card it got (``none`` when it filed none). It names the sweep so that a re-armed
discovery, which deletes ``.bootstrap_scan_filed`` but may not know this marker,
still gets its own hand-off.
"""

import dataclasses
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from pathlib import Path

# bootstrap_scan_gate.py's, which imports this module; test_bootstrap_handoff.py
# holds the two copies equal.
CLUSTER_KEY_PREFIX = "bootstrap-inventory-cluster-"
PRIORITIZE_KEY = "bootstrap-inventory-prioritize"
ASSIGNEE = "platform"
# The board stamp the onboarding cards carry (docs/designs/proposal-origin.md
# §2.1): the chat bootstrap is chat work. Passed to the board as a one-time stamp
# ticket minted for the create (hermes_cli/kanban_origin.py), never as an
# argument of the create command.
CARD_ORIGIN = "chat"
RAW_PATH = "/opt/data/INVENTORY.raw.md"
REPORT_PATH = "/opt/data/INVENTORY.md"
# Where the sweep worker's collector leaves each audited cluster's Step 5
# object (cluster_inventory_collect.py writes it, under the sandbox's
# /opt/data): one file per cluster, named by the identity the hand-off can
# predict, so the object never travels through the worker's completion call,
# which has relayed it partial (gemini-4-argon) and as booleans
# (gemini-3.8-flash, #4115). The two copies of the format are held equal by
# test_cluster_inventory_collect.py.
SWEEP_DIR = "/opt/data/INVENTORY.sweep"
SWEEP_FILE_FORMAT = "{project}__{location}__{cluster}.json"
# Above the largest object seen (a 46-workload cluster is about 30 KB); a
# file over this is a gap, never a partial object.
SWEEP_FILE_MAX_BYTES = 1 << 20
# The fields the file must carry for the hand-off to take it over the card's
# copy: the collector's two stamps, both required (a file with no sweep id
# could be any login's write at the predicted path), and the identity it was
# asked for.
SWEEP_FILE_STAMP_AT = "collected_at"
SWEEP_FILE_STAMP_SWEEP = "sweep_id"
# A file is read only for an identity whose every component is a bare name: a
# project id, a location and a GKE cluster name hold these characters, and a
# `/` or an empty field would move the path out of SWEEP_DIR. The collector
# refuses the same shapes before it writes.
IDENTITY_FIELDS = ("project", "location", "cluster")
IDENTITY_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
# inventory_findings.py's DEFAULT_LIMITS_PATH, which its `select` reads;
# test_bootstrap_handoff.py holds the two copies equal.
LIMITS_PATH = "/opt/data/INVENTORY.limits.json"
PRIORITIZE_INSTRUCTIONS_PATHS = (
    "/opt/data/profiles/platform/governance/inventory_prioritize_sop.md",
    "/opt/platform-template/governance/inventory_prioritize_sop.md",
)
PRIORITIZE_TITLE = "Prioritize the onboarding inventory report"
CLUSTER_AUDIT_INSTRUCTIONS_PATHS = (
    "/opt/data/profiles/platform/governance/cluster_inventory_audit_sop.md",
    "/opt/platform-template/governance/cluster_inventory_audit_sop.md",
)

HANDOFF_MARKER = ".bootstrap_handoff_filed"
MARKER_FIELD = re.compile(r"^(\w+)=(\S+)$")
MARKER_LINE = re.compile(r"^\s*(\w+)\s*=\s*(\S+)\s*$")
# A Cluster Agent card's key as the gate builds it: the prefix and a profile
# name, which cluster_agent_profile._validate holds to these characters. No
# comma, so the marker's `carded=` list splits on one.
CLUSTER_KEY = re.compile(rf"^{re.escape(CLUSTER_KEY_PREFIX)}[a-zA-Z0-9._-]+$")
BOARD_FILE = "kanban.db"
SQLITE_BUSY_TIMEOUT_SECONDS = 10

# Settled: nothing more will come from the card without someone acting on it.
DONE = "done"
BLOCKED = "blocked"
# Hermes routes a card blocked twice for one cause to triage, which waits for a
# person; for the hand-off it has given what it will.
TRIAGE = "triage"
# Hermes's other terminal statuses (kanban_workspace_gc.py): a card a person
# cancelled or one that failed outright will not report either.
FAILED = "failed"
CANCELLED = "cancelled"
SETTLED = (DONE, BLOCKED, TRIAGE, FAILED, CANCELLED)
# A blocked sweep is not finished: unblocked, it may still list the fleet.
SWEEP_FINISHED = (DONE, FAILED, CANCELLED)
ARCHIVED = "archived"
# How long after the sweep was filed the hand-off stops waiting for unsettled
# cards and writes what it has, naming the rest as gaps. Seven clusters on two
# dispatcher slots took about seven minutes on a live install; a card that has
# not settled in an hour is stuck, and onboarding runs once, so a report with a
# gap beats no report.
DEADLINE_SECONDS = 3600
# Added per cluster card on top, so a fleet larger than the dispatcher clears in
# an hour is not cut off while its cards are only queued.
DEADLINE_PER_CARD_SECONDS = 300
SECONDS_PER_MINUTE = 60

# How many per-cluster audit cards one first-run sweep files (#3702). Each card
# is a model turn before the user has asked anything: 200 Cluster Agents filed
# 200 turns in 44 minutes (c1913-20261021). Past the cap, a cluster is not on
# the sweep card's roster, so the sweep's worker audits it the way it audits a
# cluster with no ready Cluster Agent. Six is the board's worker concurrency in
# that run, so the cards finish in one wave. The long-term value comes from the
# sizing budget function (#3753); until then an operator can set it in this file
# under the data dir. It is read when the sweep is filed, which records it in its
# marker, and that value holds for the sweep (marker_cap). No model tool can write it: the file tools run in the
# shell sandbox, which has its own volume, and it is read here in the agent pod. Absent, malformed, zero or negative means the default,
# and the value is clamped to FIRST_RUN_CLUSTER_CARDS_MAX, so the file cannot
# uncap the scan.
FIRST_RUN_CLUSTER_CARDS = 6
FIRST_RUN_CLUSTER_CARDS_MAX = 24
FIRST_RUN_CLUSTER_CARDS_FILE = ".first_run_cluster_cards"
# How much of a malformed cap file the log line quotes.
MAX_LOGGED_CHARS = 40
# The most uncarded agents the deadline will budget for: it bounds how much
# time a hand-edited marker can add to the hand-off's wait. A larger count is
# read as this many.
FIRST_RUN_UNCARDED_MAX = 1000

SANDBOX_TIMEOUT_SECONDS = 30
# Absolute paths, so nothing the model left in the sandbox shadows them.
REMOTE_SH = "/bin/sh"
REMOTE_WRITE = 'umask 022 && /bin/cat > "$1.tmp" && /bin/mv -f -- "$1.tmp" "$1"'
TMP_SUFFIX = ".tmp"

# What the findings block's provider_managed means: an object the platform
# provider runs, which the ranking stage scores apart from the user's own.
PROVIDER_NAMESPACES = ("kube-system", "kube-public", "kube-node-lease")
PROVIDER_NAMESPACE_PREFIXES = ("gke-", "gmp-")
SEVERITIES = ("high", "medium", "low")
# Where the raw file's remediation plan puts each audit area: security first,
# then reliability, then observability.
AREA_HEADINGS = (
    ("security", "Priority 1 — Security & Identity Hardening"),
    ("reliability", "Priority 2 — Workload Reliability & Probes"),
    ("observability", "Priority 3 — Observability & Telemetry"),
)
OTHER_AREA_HEADING = "Other"
NOT_APPLICABLE = "n/a"
UNRATED = "unrated"
NO_REASON = "no reason given"
# GKE's status for a cluster serving normally; anything else is worth naming.
HEALTHY_CLUSTER_STATUSES = ("RUNNING",)
DEFAULT_CHECK = "finding"
STAMP_FORMAT = "%Y-%m-%d %H:%M UTC"
# A check slug derived from the issue text when the Cluster Agent gave none.
CHECK_SLUG_WORDS = 6
# A short digest of the whole title, so two findings whose titles share their
# first words keep separate identities in the findings queue.
CHECK_DIGEST_CHARS = 6
# cluster_inventory_audit_sop.md: the metadata fields that hold one entry each.
LIST_FIELDS = ("findings", "workloads")
# Recorded as the ranking card when no cluster was audited and none was filed.
NO_RANKING = "none"
GAPS_HEADING = "## Gaps"
# The no-coverage report goes to chat as written; the rest stay in the raw file.
MAX_REPORT_GAPS = 10
# Placeholders a Cluster Agent writes where a field names more than one object.
NOT_AN_OBJECT = ("", "multiple", "multiple workloads", "various", "n/a", "none")
# Where a cluster card sorts in the raw file (#5610): by the identity its audit
# reported, and a card with none (unfinished, blocked, or reported without a
# project and cluster) after them, by key. Never by creation time or task id:
# cards filed in one second sorted by their random id, so one fleet came out in
# a different order on every run.
IDENTIFIED_FIRST = 0
UNIDENTIFIED_LAST = 1
NO_IDENTITY = ("", "", "")
# Where an audit sorts among audits of the same cluster: a Cluster Agent card's
# before the sweep's own.
CARD_AUDIT = 0
SWEEP_AUDIT = 1


def _log(msg: str) -> None:
    sys.stderr.write(f"bootstrap_handoff: {msg}\n")


def _board_path(data_dir: Path) -> Path:
    try:
        from hermes_cli.kanban_db import kanban_db_path

        return Path(kanban_db_path())
    except Exception:  # noqa: BLE001 - outside the pod, or an older board
        return data_dir / BOARD_FILE


def _read_marker(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    fields = {}
    for line in text.splitlines():
        for part in line.split():
            # Tolerates `key = value` as a person types it into a marker by hand.
            match = MARKER_FIELD.match(part) if "=" in part else None
            if match:
                fields[match.group(1)] = match.group(2)
        match = MARKER_LINE.match(line)
        if match and match.group(2):
            fields.setdefault(match.group(1), match.group(2))
    return fields


def read_scan_marker(marker: Path, now: float | None = None) -> tuple[str, float] | None:
    """The sweep card's id and when it was filed, from the gate's marker; None without an id.

    The one reader of its id and time, for the hand-off and the oobe stage alike. A ``filed_at`` that
    is missing, hand-written, truncated or not epoch seconds (milliseconds, nan, inf) would stop
    every clock that counts from it, so the marker's own age stands in.
    """
    fields = _read_marker(marker)
    sweep_id = fields.get("task_id", "")
    if not sweep_id:
        return None
    now = time.time() if now is None else now
    try:
        filed_at = float(fields.get("filed_at", ""))
    except ValueError:
        filed_at = float("nan")
    if not 0 < filed_at <= now:
        try:
            filed_at = marker.stat().st_mtime
        except OSError:
            return None
    return sweep_id, filed_at


def uncarded_agents(marker: Path) -> int:
    """How many ready Cluster Agents the first-run cap left without a card (#3702), from the marker.

    The gate records it when it files the sweep, so the hand-off's time limit
    still budgets for those clusters, which the sweep's worker now audits
    itself. Zero when the marker does not say, or says something that is not
    a positive whole number; never more than FIRST_RUN_UNCARDED_MAX.
    """
    try:
        value = int(_read_marker(marker).get("uncarded", "0"))
    except ValueError:
        return 0
    return min(value, FIRST_RUN_UNCARDED_MAX) if value > 0 else 0


def marker_cap(marker: Path) -> int | None:
    """The first-run cap the sweep was filed under (#3702), from the marker; None when it records none.

    The gate records it when it files the sweep, and the hand-off holds to it
    for that sweep: the sweep card already told its worker to audit the
    clusters past it, so a cap raised mid-sweep would card them as well and
    they would be audited twice. None for a sweep filed by an older build,
    whose caller falls back to the file, or a marker that cannot be read. A
    value is read the way the file's is: not a whole number or below one is
    the default, and it is never more than FIRST_RUN_CLUSTER_CARDS_MAX.
    """
    try:
        raw = _read_marker(marker).get("cap")
    except ValueError:  # not UTF-8
        return None
    return None if raw is None else _clamp_cap(raw, f"{marker}'s cap=")


def carded_keys(marker: Path) -> frozenset[str] | None:
    """The keys of the Cluster Agents the sweep card listed for cards (#3702), from the marker; None when it records none.

    The gate records them when it files the sweep, and the hand-off files cards
    for those agents only: the card told its worker to audit every other
    cluster, so a profile that became ready since, or one that sorts into a
    slot a failed or archived card left, must not get a card as well. None for
    a sweep filed by an older build, one whose roster listing came back empty
    when it was filed (the gate pins nothing then), or a marker that cannot be
    read, which keeps the cap as the only bound. An entry that is not a cluster card key
    is dropped rather than read as no list, so a damaged ``carded=`` narrows
    the set and never widens it; at most FIRST_RUN_CLUSTER_CARDS_MAX are kept.
    """
    try:
        raw = _read_marker(marker).get("carded")
    except ValueError:  # not UTF-8
        return None
    if raw is None:
        return None
    keys = [k for k in raw.split(",") if CLUSTER_KEY.match(k)]
    return frozenset(keys[:FIRST_RUN_CLUSTER_CARDS_MAX])


def uncarded_budget(scan_marker: Path, cap: int, full_roster=None) -> int:
    """How many uncarded clusters the hand-off's time limit budgets for (#3702).

    The marker's ``uncarded=`` when the gate pinned the sweep (it recorded
    ``uncarded=`` or ``carded=``). A sweep it did not pin, because the listing
    came back empty when it was filed (failed, or no Cluster Agent yet), or an
    older build filed it, has no count, yet its worker was told to audit every
    cluster without a card, including those past the cap on the live roster;
    the deadline must still cover them. So the count is read from
    ``full_roster``, the ready Cluster Agents uncapped (a list, or a callable
    that returns one): how many exceed ``cap``, at most FIRST_RUN_UNCARDED_MAX.
    Zero without it, or when the callable raises.
    """
    pinned = uncarded_agents(scan_marker)
    if pinned > 0 or carded_keys(scan_marker) is not None:
        return pinned
    if callable(full_roster):
        try:
            full_roster = full_roster()
        except Exception as e:  # noqa: BLE001 - no live budget rather than no hand-off
            _log(f"could not list the Cluster Agents for the time limit: {e!r}")
            return 0
    if full_roster is None:
        return 0
    return min(max(0, len(full_roster) - cap), FIRST_RUN_UNCARDED_MAX)


def sweep_cluster_cards(data_dir: Path, marker: Path) -> int:
    """The per-cluster card cap for a filed sweep: its marker's, else the data dir's file."""
    cap = marker_cap(marker)
    return first_run_cluster_cards(data_dir) if cap is None else cap


def _metadata(conn: sqlite3.Connection, task_id: str) -> dict:
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? AND outcome = 'completed' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    try:
        meta = json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _block_reason(conn: sqlite3.Connection, task_id: str) -> str:
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    try:
        return str(json.loads(row[0]).get("reason") or "") if row and row[0] else ""
    except (ValueError, AttributeError):
        return ""


def read_board(board: Path, sweep_id: str) -> dict | None:
    """The sweep card and its cluster cards, or None when the board cannot say."""
    try:
        conn = sqlite3.connect(f"file:{board}?mode=ro", uri=True, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    except sqlite3.Error as e:
        _log(f"cannot open the board: {e}")
        return None
    try:
        row = conn.execute("SELECT status, created_at FROM tasks WHERE id = ?", (sweep_id,)).fetchone()
        if row is None:
            _log(f"sweep card {sweep_id} is not on the board")
            return None
        status, created_at = row
        sweep = {"id": sweep_id, "status": status, "created_at": created_at, "metadata": _metadata(conn, sweep_id),
                 "block_reason": _block_reason(conn, sweep_id) if status in (BLOCKED, TRIAGE) else ""}
        clusters = []
        archived = 0
        archived_keys = set()
        for tid, cstatus, key, title in conn.execute(
            "SELECT id, status, idempotency_key, title FROM tasks WHERE idempotency_key LIKE ? "
            "AND created_at >= ?",
            (CLUSTER_KEY_PREFIX + "%", created_at),
        ).fetchall():
            if cstatus == ARCHIVED:
                archived += 1
                archived_keys.add(key)
                continue
            clusters.append({
                "id": tid, "status": cstatus, "key": key, "title": title or "",
                "metadata": _metadata(conn, tid) if cstatus == DONE else {},
                "block_reason": _block_reason(conn, tid) if cstatus in (BLOCKED, TRIAGE) else "",
            })
        # In Python, not SQL: the order reads the cards' metadata (#5610).
        clusters.sort(key=card_order)
        # Open onboarding cards the board would answer a create with instead of
        # filing a new one: an earlier run's, and a ranking card this hand-off
        # did not file, such as one a sweep worker filed before the raw file
        # existed. The body tells the hand-off's own card apart, so a tick that
        # filed it but failed to record it still finds it.
        stale = {
            key: tid for tid, key, body, at in conn.execute(
                "SELECT id, idempotency_key, body, created_at FROM tasks WHERE status != ? "
                "AND (idempotency_key LIKE ? OR idempotency_key = ?)",
                (ARCHIVED, CLUSTER_KEY_PREFIX + "%", PRIORITIZE_KEY),
            ).fetchall()
            if at < created_at or (key == PRIORITIZE_KEY and (body or "") != _prioritize_body())
        }
        return {"sweep": sweep, "clusters": clusters, "archived_clusters": archived, "archived_keys": archived_keys,
                "stale_keys": stale}
    except sqlite3.Error as e:
        _log(f"cannot read the board: {e}")
        return None
    finally:
        conn.close()


def settled(state: dict) -> bool:
    """True once the sweep is done and no cluster card has more to give.

    A blocked sweep is not settled: it may still list the fleet or audit a
    cluster with no Cluster Agent once unblocked. The deadline hands off what
    there is, which leaves a person time to unblock it first. A failed or
    cancelled sweep will not, so it settles.
    """
    return state["sweep"]["status"] in SWEEP_FINISHED and all(c["status"] in SETTLED for c in state["clusters"])


def deadline(state: dict) -> int:
    """Seconds after the sweep was filed that the hand-off stops waiting.

    Per cluster, card or not: a cluster the first-run cap left to the sweep
    (``state["uncarded"]``) still has to be audited before the hand-off can
    write a complete report.
    """
    return DEADLINE_SECONDS + DEADLINE_PER_CARD_SECONDS * (len(state["clusters"]) + state.get("uncarded", 0))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _list(value) -> list:
    """A list from model-written metadata, or empty when it is anything else."""
    return value if isinstance(value, list) else []


def _slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    digest = hashlib.sha1(" ".join(text.lower().split()).encode()).hexdigest()[:CHECK_DIGEST_CHARS]
    return "-".join((words[:CHECK_SLUG_WORDS] or [DEFAULT_CHECK]) + [digest])


def _provider_managed(namespace: str) -> bool:
    return namespace in PROVIDER_NAMESPACES or namespace.startswith(PROVIDER_NAMESPACE_PREFIXES)


def _names_an_object(value: str) -> bool:
    """Whether a finding's workload or namespace field names one object.

    A placeholder word, or a value with no letter or digit in it ("-", "—"), names none: written as
    the object, it would give the finding an id the ranking stage refuses.
    """
    return value.lower() not in NOT_AN_OBJECT and any(ch.isalnum() for ch in value)


def finding_lines(meta: dict) -> list[dict]:
    """The ```findings block lines for one cluster's audit ``metadata``.

    One line per finding the Cluster Agent reported. A finding that names no
    single workload is filed against its namespace, or against the cluster when
    it names no single namespace either, rather than dropped: the user can still
    act on it.
    """
    project, location, cluster = cluster_identity(meta)
    if not project or not cluster:
        return []
    lines = []
    for finding in _list(meta.get("findings")):
        if not isinstance(finding, dict):
            continue
        title = _text(finding.get("issue")) or _text(finding.get("title"))
        if not title:
            continue
        workload = _text(finding.get("workload"))
        namespace = _text(finding.get("namespace"))
        scoped = _names_an_object(namespace)
        named = _names_an_object(workload)
        if named:
            obj = workload
        elif scoped:
            obj = namespace
        else:
            obj = cluster
        line = {
            "check": _text(finding.get("check")) or _slug(f"{_text(finding.get('area'))} {title}"),
            "project": project,
            "location": location,
            "cluster": cluster,
            "object": obj,
            "title": title,
        }
        if scoped:
            line["namespace"] = namespace
        detail = _text(finding.get("recommendation"))
        if detail:
            line["detail"] = detail
        severity = _text(finding.get("severity")).lower()
        if severity in SEVERITIES:
            line["severity_hint"] = severity
        if scoped and _provider_managed(namespace):
            line["provider_managed"] = True
        lines.append(line)
    return lines


def _cell(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None or value == "":
        return NOT_APPLICABLE
    return str(value).replace("|", "/").replace("\n", " ")


def _workload_rows(meta: dict) -> list[dict]:
    """The workloads an audit listed as objects: what the Coverage cell counts and the
    inventory table shows. A list of booleans (a relayed list one level down) counts none."""
    return [w for w in _list(meta.get("workloads")) if isinstance(w, dict)]


def cluster_identity(obj: dict) -> tuple[str, str, str]:
    """The (project, location, cluster) triple that names one cluster everywhere
    this module keys on one: the collector's file, the merge, the fleet check,
    the Coverage rows and the finding lines. Two clusters of one name in two
    locations of one project are two clusters."""
    return tuple(_text(obj.get(f)) for f in IDENTITY_FIELDS)  # type: ignore[return-value]


def _named(meta) -> bool:
    """An audit the report can list: it names its project and cluster."""
    return isinstance(meta, dict) and bool(_text(meta.get("cluster")) and _text(meta.get("project")))


def _canonical(obj) -> str:
    """The last tie-break between two entries naming one cluster: their content, never their arrival order."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, default=str)


def card_order(card: dict) -> tuple:
    """A cluster card's place in the raw file: by the identity its audit reported, then by key and id.

    A card the report cannot list (still open, blocked, failed, or done
    without a project and cluster) has no identity of its own and sorts after
    the rest by key, which the gate builds from the profile name, itself a
    function of the cluster's identity.
    """
    meta = card.get("metadata")
    if card.get("status") == DONE and _named(meta):
        return (IDENTIFIED_FIRST, cluster_identity(meta), card["key"] or "", card["id"])
    return (UNIDENTIFIED_LAST, NO_IDENTITY, card["key"] or "", card["id"])


def _entry_order(entry: dict) -> tuple:
    """A sweep audit's or fleet entry's place: by identity, then by content."""
    return (cluster_identity(entry), _canonical(entry))


def _audited_by_hand(entry: dict) -> bool:
    """A card entry carrying the SOP's object: the by-hand walk the card
    prescribes where the collector cannot run. A names-only entry has no
    topology; the relayed-boolean shape has no workload list."""
    workloads = entry.get("workloads")
    return (
        isinstance(entry.get("topology"), dict)
        and isinstance(workloads, list)
        and all(isinstance(w, dict) for w in workloads)
    )


def _sweep_audits(sweep: dict) -> list:
    """The sweep's own audits; one object where the SOP asks for a list is one audit."""
    clusters = sweep["metadata"].get("clusters")
    return [clusters] if isinstance(clusters, dict) else _list(clusters)


def _malformed(meta: dict) -> list[tuple[str, str]]:
    """The list fields the audit SOP prescribes that a card set to something else.

    An empty value of the wrong type (``{}``, ``""``, ``0``) says "none" and
    loses nothing, so it is not reported. A boolean is reported even when it is
    ``False``: a worker that relays a list as ``false`` has lost the list, and
    an audit read as complete with no workloads would stand as a clean cluster.
    """
    bad = [
        (f, type(meta[f]).__name__)
        for f in LIST_FIELDS
        if (meta.get(f) or isinstance(meta.get(f), bool)) and not isinstance(meta[f], list)
    ]
    gaps = meta.get("gaps")
    if (gaps or isinstance(gaps, bool)) and not isinstance(gaps, (list, str)):
        bad.append(("gaps", type(gaps).__name__))
    return bad


def _gap_list(meta: dict) -> list:
    gaps = meta.get("gaps")
    if isinstance(gaps, str):
        gaps = [gaps]
    return [g for g in gaps if g] if isinstance(gaps, list) else []


def _node_pools(topology: dict) -> str:
    pools = _list(topology.get("node_pools"))
    return ", ".join(
        f"{_text(p.get('name'))} ({_text(p.get('machine_type')) or NOT_APPLICABLE})" for p in pools if isinstance(p, dict)
    ) or NOT_APPLICABLE


def _flag(block: dict, *keys: str) -> str:
    return "/".join(_cell(block.get(k)) for k in keys) if isinstance(block, dict) else NOT_APPLICABLE


def compose(state: dict, timed_out: bool, now: float | None = None) -> str:
    """``INVENTORY.raw.md`` for one sweep, from its cards' metadata.

    The sweep reports the clusters it audited itself (those with no Cluster
    Agent, and those past the first-run cap) under ``metadata.clusters`` and the fleet it enumerated under
    ``metadata.fleet``; a fleet cluster nobody reported on is a gap, because a
    silent gap reads as a clean cluster.

    Coverage, the fleet and workload tables, the remediation plan and the
    findings block list clusters by (project, location, cluster); Gaps groups
    its lines by kind, each group in a fixed order. One fleet gives one file
    however the board ordered its cards (#5610).
    """
    sweep = state["sweep"]
    # (order, metadata, source card): the order every per-cluster section lists audits in.
    ranked: list[tuple[tuple, dict, str]] = []
    gaps: list[str] = []
    for card in sorted(state["clusters"], key=card_order):
        meta = card["metadata"]
        if card["status"] == DONE and _named(meta):
            ranked.append(((cluster_identity(meta), CARD_AUDIT, card["key"] or "", card["id"]), meta, card["id"]))
        elif card["status"] == DONE:
            own = "; ".join(_cell(g) for g in _gap_list(meta))
            gaps.append(
                f"{_cell(card['title'] or card['key'])} ({card['id']}): completed without the `project` and `cluster` "
                "its findings need, so none of them are listed" + (f" — it reported: {own}" if own else "")
            )
        elif card["status"] in (BLOCKED, TRIAGE):
            gaps.append(
                f"{_cell(card['title'] or card['key'])} ({card['id']}): {card['status']} — "
                f"{_cell(card['block_reason'] or NO_REASON)}"
            )
        elif card["status"] in (FAILED, CANCELLED):
            gaps.append(f"{_cell(card['title'] or card['key'])} ({card['id']}): {card['status']} before it reported")
        else:
            gaps.append(f"{_cell(card['title'] or card['key'])} ({card['id']}): still {_cell(card['status'])} when the hand-off ran")
    for meta in sorted((m for m in _sweep_audits(sweep) if isinstance(m, dict)), key=_entry_order):
        if _named(meta):
            ranked.append(((cluster_identity(meta), SWEEP_AUDIT, "", _canonical(meta)), meta, sweep["id"]))
            gaps.append(
                f"{_cell(meta.get('cluster'))} ({_cell(meta.get('project'))}, {_cell(meta.get('location'))}): "
                "no Cluster Agent card, so the sweep audited it itself"
            )
        else:
            gaps.append(f"sweep {sweep['id']}: an audit it reported has no `project` and `cluster`, so it is not listed")
    audits = [(meta, card_id) for _, meta, card_id in sorted(ranked, key=lambda r: r[0])]
    for meta, card_id in audits:
        for gap in _gap_list(meta):
            gaps.append(f"{_cell(meta.get('cluster'))} ({card_id}): {_cell(gap)}")
        for field, kind in _malformed(meta):
            gaps.append(
                f"{_cell(meta.get('cluster'))} ({card_id}): `{field}` was a {kind}, not a list, so nothing "
                "from it is listed"
            )
        dropped = len(_list(meta.get("findings"))) - len(finding_lines(meta))
        if dropped:
            gaps.append(
                f"{_cell(meta.get('cluster'))} ({card_id}): {dropped} reported finding(s) had no `issue` "
                "or `title` to list, so they are not in the plan or the findings block"
            )
        unlisted = len(_list(meta.get("workloads"))) - len(_workload_rows(meta))
        if unlisted:
            gaps.append(
                f"{_cell(meta.get('cluster'))} ({card_id}): {unlisted} reported workload(s) were not objects, "
                "so they are neither counted nor listed"
            )
    for gap in _gap_list(sweep["metadata"]):
        gaps.append(f"sweep {sweep['id']}: {_cell(gap)}")
    if sweep["status"] in (BLOCKED, TRIAGE):
        gaps.append(f"sweep {sweep['id']} {sweep['status']} — {_cell(sweep['block_reason'] or NO_REASON)}")
    elif sweep["status"] in (FAILED, CANCELLED):
        gaps.append(f"sweep {sweep['id']} {sweep['status']}: the fleet list and any agent-less audits are missing")
    elif sweep["status"] != DONE:
        gaps.append(
            f"sweep {sweep['id']} was still {_cell(sweep['status'])}: discovery did not finish, so clusters "
            "it would have listed or audited may be missing"
        )
    reported = {cluster_identity(m) for m, _ in audits}
    fleet = sorted((f for f in _list(sweep["metadata"].get("fleet")) if isinstance(f, dict)), key=_entry_order)
    for entry in fleet:
        status = _text(entry.get("status"))
        if status and status.upper() not in HEALTHY_CLUSTER_STATUSES:
            gaps.append(f"{_cell(entry.get('cluster'))} ({_cell(entry.get('project'))}): cluster status {_cell(status)}")
        if cluster_identity(entry) not in reported:
            gaps.append(
                f"{_cell(entry.get('cluster'))} ({_cell(entry.get('project'))}, {_cell(entry.get('location'))}): "
                "listed in the fleet but no audit reported on it"
            )
    if not fleet:
        gaps.append("the sweep reported no fleet list, so clusters with no Cluster Agent may be missing")
    for agent in state.get("unfiled", []):
        if agent.get("stale_card"):
            gaps.append(
                f"{_cell(agent['title'])}: an earlier run's card {agent['stale_card']} holds this Cluster "
                "Agent's key and could not be archived, so no card was filed for this sweep"
            )
        else:
            gaps.append(f"{_cell(agent['title'])}: the gate could not file this Cluster Agent's card")
    if state.get("archived_clusters"):
        gaps.append(f"{state['archived_clusters']} cluster card(s) were archived before they reported")
    if timed_out:
        gaps.append(f"the hand-off stopped waiting {deadline(state) // SECONDS_PER_MINUTE} minutes after the sweep was filed")

    stamp = time.strftime(STAMP_FORMAT, time.gmtime(now if now is not None else time.time()))
    import inventory_findings  # beside this script in the pod

    owned = f"{inventory_findings.SCAN_SCOPE_LINE} {inventory_findings.SCAN_CHECKS_SENTENCE}"
    out = [
        "# GKE Environment Discovery Report — raw findings",
        "",
        (
            f"First-time environment scan, compiled at {stamp} from the per-cluster audit cards of "
            f"sweep `{sweep['id']}`. It carries every entry the audits filed under `findings`, and the delivered "
            "report is ranked from those alone; a condition an audit recorded only in a structured field (startup "
            "probe, read-only root filesystem, namespace governance, node autoscaling) is not carried forward. "
            f"{owned}"
        ),
        "",
        "## Coverage",
        "",
        "| Cluster | Project | Location | Card | Workloads audited | Scanned in full |",
        "| :------ | :------ | :------- | :--- | ----------------: | :-------------- |",
    ]
    for meta, card_id in audits:
        complete = (
            not _gap_list(meta)
            and not _malformed(meta)
            and len(_workload_rows(meta)) == len(_list(meta.get("workloads")))
        )
        out.append(
            f"| {_cell(meta.get('cluster'))} | {_cell(meta.get('project'))} | {_cell(meta.get('location'))} "
            f"| {card_id} | {len(_workload_rows(meta))} | {'yes' if complete else 'no — see Gaps'} |"
        )
    out += [
        "",
        "## GKE Fleet Discovery",
        "",
        ("| Cluster Name | GCP Region / Zone | K8s Version | Node Pools / Machine Types | Workload Identity "
        "| Dataplane V2 | Observability Stack | Deployment Toolchain |"),
        ("| :----------- | :---------------- | :---------- | :------------------------- | :---------------- "
        "| :----------- | :------------------ | :------------------- |"),
    ]
    for meta, _ in audits:
        topo = meta.get("topology") if isinstance(meta.get("topology"), dict) else {}
        out.append(
            f"| {_cell(meta.get('cluster'))} | {_cell(meta.get('location'))} | {_cell(topo.get('k8s_version'))} "
            f"| {_cell(_node_pools(topo))} | {_cell(topo.get('workload_identity'))} | {_cell(topo.get('dataplane_v2'))} "
            f"| {_cell(topo.get('observability'))} | {_cell(topo.get('deployment_toolchain'))} |"
        )
    telemetry = _text(sweep["metadata"].get("telemetry"))
    if telemetry:
        out += [
            "",
            (
                f"Agent telemetry (the PlatformAgent's `.status.telemetry`, as the sweep read it): {_cell(telemetry)}. "
                "A Cluster Agent cannot see this resource, so an observability finding below may be contradicted by it."
            ),
        ]
    out += [
        "",
        "## Workloads Inventory",
        "",
    ]
    out += [
        "| Cluster | Namespace | Workload Name | Kind | Replicas | Startup Probe | Telemetry | ReadOnlyFS |",
        "| :------ | :-------- | :------------ | :--- | :------- | :------------ | :-------- | :--------- |",
    ]
    for meta, _ in audits:
        for w in _workload_rows(meta):
            row = f"| {_cell(meta.get('cluster'))} | {_cell(w.get('namespace'))} | {_cell(w.get('name'))} "
            row += f"| {_cell(w.get('kind'))} | {_cell(w.get('replicas'))} "
            row += (
                f"| {_flag(w.get('probes'), 'startup')} | {_cell(w.get('telemetry'))} "
                f"| {_flag(w.get('security_context'), 'read_only_root_fs')} |"
            )
            out.append(row)
    lines: list[dict] = []
    out += ["", "## Prioritized SRE Remediation Plan", ""]
    by_area: dict[str, list[str]] = {}
    for meta, _ in audits:
        for finding, line in zip(
            [f for f in _list(meta.get("findings")) if isinstance(f, dict) and (_text(f.get("issue")) or _text(f.get("title")))],
            finding_lines(meta),
        ):
            lines.append(line)
            area = _text(finding.get("area")).lower()
            where = "/".join(p for p in (line["cluster"], line.get("namespace"), line["object"]) if p)
            sev = line.get("severity_hint", UNRATED).upper()
            rec = f" Recommended: {_cell(line['detail'])}" if line.get("detail") else ""
            by_area.setdefault(area, []).append(f"- **[{sev}]** `{_cell(where)}`: {_cell(line['title'])}.{rec}")
    known = [a for a, _ in AREA_HEADINGS]
    for area, heading in AREA_HEADINGS + ((None, OTHER_AREA_HEADING),):
        items = by_area.get(area, []) if area else [i for a, v in by_area.items() if a not in known for i in v]
        out += [f"### {heading}", ""] + (items or ["- None reported."]) + [""]
    out += ["## Gaps", ""] + ([f"- {g}" for g in gaps] or ["- None."]) + [""]
    out += ["## Machine-Readable Findings", "", "```findings"]
    out += [json.dumps(line, ensure_ascii=True) for line in lines]
    out += ["```", ""]
    return "\n".join(out)


def _sandbox():
    import sandbox_exec  # beside this script in the pod

    return sandbox_exec


def report_written(data_dir: Path) -> bool | None:
    """Whether ``INVENTORY.md`` is already where delivery reads it; None when unknown."""
    try:
        sx = _sandbox()
        if not sx.sandbox_enabled():
            return (data_dir / Path(REPORT_PATH).name).exists()
        return sx.read_bytes(
            REPORT_PATH, max_bytes=1, principal=sx.TERMINAL_PRINCIPAL, timeout=SANDBOX_TIMEOUT_SECONDS
        ) is not None
    except Exception as e:  # noqa: BLE001 - retry next tick
        _log(f"cannot tell whether {REPORT_PATH} exists: {e}")
        return None


def covered(state: dict) -> bool:
    """True when at least one cluster's audit reached the report."""
    return any(c["status"] == DONE and _named(c["metadata"]) for c in state["clusters"]) or any(
        _named(m) for m in _sweep_audits(state["sweep"])
    )


def no_coverage_report(raw: str) -> str:
    """The delivered report when no cluster was audited: what went wrong, never a clean result."""
    # A heading on its own line: _cell keeps table and list values on one line.
    heading = f"\n{GAPS_HEADING}\n"
    start = raw.find(heading)
    body = start + len(heading)
    end = raw.find("\n## ", body) if start >= 0 else -1
    section = raw[body:end if end >= 0 else None] if start >= 0 else ""
    lines = [line for line in section.splitlines() if line.strip()]
    shown = "\n".join(lines[:MAX_REPORT_GAPS])
    more = len(lines) - MAX_REPORT_GAPS
    tail = f"\n\n{more} more in the full record." if more > 0 else ""
    return (
        "## Onboarding scan: no cluster was audited\n\n"
        "The first-time scan finished without an audit of any cluster, so this is not a clean result. "
        f"What it recorded:\n\n{shown}{tail}\n\nThe full record is `{RAW_PATH}`.\n"
    )


def write_raw(data_dir: Path, text: str, path: str = RAW_PATH) -> bool:
    """Write the raw file (or ``path``) where the ranking card's terminal reads it."""
    try:
        sx = _sandbox()
        in_sandbox = sx.sandbox_enabled()
    except Exception as e:  # noqa: BLE001 - retry next tick
        _log(f"cannot tell where {path} goes: {e}")
        return False
    if not in_sandbox:
        target = data_dir / Path(path).name
        tmp = target.with_suffix(TMP_SUFFIX)
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(target)
            return True
        except OSError as e:
            _log(f"could not write {target}: {e}")
            return False
    # As the terminal's login, which owns the sandbox's /opt/data; the ranking
    # card's worker writes its own files beside this one.
    try:
        done = sx.run(
            [REMOTE_SH, "-c", REMOTE_WRITE, "sh", path],
            stdin=text, principal=sx.TERMINAL_PRINCIPAL, timeout=SANDBOX_TIMEOUT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 - retry next tick
        _log(f"could not write {path} in the sandbox: {e}")
        return False
    if done.returncode != 0:
        _log(f"could not write {path} in the sandbox: {(done.stderr or '').strip()}")
        return False
    return True


def limits_text() -> str:
    """The findings pacing limits as this pod's environment sets them, as JSON.

    The ranking card's terminal is the shell sandbox, which gets none of this
    pod's environment, so ``inventory_findings.py select`` reads how many
    criticals the first report lists from this file. Not from the card body:
    the body is the card's identity, and a changed limit would archive a live card.
    """
    import findings_queue  # beside this script in the pod

    return json.dumps(dataclasses.asdict(findings_queue.pacing_limits(os.environ))) + "\n"


def _prioritize_body() -> str:
    paths = "\n".join(f"  - {p}" for p in PRIORITIZE_INSTRUCTIONS_PATHS)
    return (
        "Rank the onboarding inventory into the report the user receives. Follow the prioritization "
        f"SOP, reading whichever of these exists:\n{paths}\n\n"
        f"Your only input is `{RAW_PATH}`; write the ranked report to `{REPORT_PATH}`. A separate "
        "delivery job posts that file to the user with no further model editing: as written, followed by a "
        "short note on the first-run audits, or on "
        "Slack laid out again by a fixed script. Do not message the user yourself."
    )


def _cluster_body(agent: dict) -> str:
    paths = "\n".join(f"  - {p}" for p in CLUSTER_AUDIT_INSTRUCTIONS_PATHS)
    return (
        f"Audit {agent['cluster_label']}, the cluster you are pinned to, for first-time onboarding. Follow "
        f"the single-cluster audit SOP, reading whichever of these exists:\n{paths}\n\n"
        "Complete this card with the structured `metadata` that SOP specifies; the onboarding gate reads "
        "it into the inventory report. Never block this card: record anything you could not do in `gaps` "
        "and complete."
    )


def _create(parse_task_id, assignee: str, key: str, title: str, body: str) -> str | None:
    try:
        from hermes_cli.kanban import run_slash
    except Exception as e:  # noqa: BLE001 - kanban unavailable; retry next tick
        _log(f"kanban API unavailable: {e}")
        return None
    try:
        from hermes_cli import kanban_origin
    except Exception as e:  # noqa: BLE001 - file the card unstamped
        _log(f"card origin unavailable: {e}")
        kanban_origin = None
    cmd = (
        f"create --json --assignee {shlex.quote(assignee)} --idempotency-key {shlex.quote(key)} "
        f"--body {shlex.quote(body)} {shlex.quote(title)}"
    )
    try:
        if kanban_origin is not None:
            # The board redeems the ticket and stamps CARD_ORIGIN at insert.
            with kanban_origin.writer_ticket(CARD_ORIGIN):
                out = str(run_slash(cmd)).strip()
        else:
            out = str(run_slash(cmd)).strip()
    except Exception as e:  # noqa: BLE001 - never fail the cron run
        _log(f"could not file {key}: {e}")
        return None
    task_id = parse_task_id(out)
    if not task_id:
        _log(f"could not read a task id from the board response for {key}: {out}")
    return task_id


def _archive(task_id: str) -> bool:
    """Archive an earlier run's onboarding card so its key can be filed again."""
    try:
        from hermes_cli.kanban import run_slash

        out = str(run_slash(f"archive {shlex.quote(task_id)}")).strip()
    except Exception as e:  # noqa: BLE001 - retry next tick
        _log(f"could not archive {task_id}: {e}")
        return False
    _log(f"asked the board to archive {task_id}, a card holding an onboarding key: {out}")
    return True


def first_run_cluster_cards(data_dir: Path) -> int:
    """The per-cluster card cap for one first-run sweep, from the data dir's file.

    The default when the file is absent, unreadable, not an integer, or below
    one; never more than FIRST_RUN_CLUSTER_CARDS_MAX.
    """
    path = data_dir / FIRST_RUN_CLUSTER_CARDS_FILE
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return FIRST_RUN_CLUSTER_CARDS
    except OSError as e:
        _log(f"could not read {path}: {e}; using {FIRST_RUN_CLUSTER_CARDS}")
        return FIRST_RUN_CLUSTER_CARDS
    except UnicodeDecodeError as e:
        # A ValueError, not an OSError, so it needs its own branch.
        _log(f"{path} is not UTF-8 ({e}); using {FIRST_RUN_CLUSTER_CARDS}")
        return FIRST_RUN_CLUSTER_CARDS
    return _clamp_cap(raw, str(path))


def _clamp_cap(raw: str, source: str) -> int:
    """A cap as written in ``source``: the default unless a whole number from one, at most the maximum."""
    try:
        value = int(raw)
    except ValueError:
        _log(f"{source} holds {raw[:MAX_LOGGED_CHARS]!r}, not a number; using {FIRST_RUN_CLUSTER_CARDS}")
        return FIRST_RUN_CLUSTER_CARDS
    if value < 1:
        _log(f"{source} holds {value}; using {FIRST_RUN_CLUSTER_CARDS}")
        return FIRST_RUN_CLUSTER_CARDS
    if value > FIRST_RUN_CLUSTER_CARDS_MAX:
        _log(f"{source} holds {value}; capped at {FIRST_RUN_CLUSTER_CARDS_MAX}")
        return FIRST_RUN_CLUSTER_CARDS_MAX
    return value


def file_cluster_cards(
    state: dict, roster: list, parse_task_id, cap: int | None = None, carded: frozenset[str] | None = None
) -> tuple[int, list]:
    """File a card for each Cluster Agent on the roster that has none for this sweep, up to its cap.

    The gate, not the sweep's worker, is the one creator of these cards: asked
    to make the calls itself, the worker once completed saying it had fanned out
    to seven clusters having filed none, and the report that followed called
    the fleet clean. Re-run every tick until the hand-off, so a create that
    failed is retried; the idempotency key keeps a retry from filing twice, and
    a card someone archived is not filed again. With ``cap``, it stops once the
    sweep has that many cluster cards, so a roster that changes between ticks
    cannot file past the first-run cap the sweep was filed under (#3702); an agent it skips for the cap
    is left to the sweep and is not counted as unfiled. With ``carded``, the
    keys the sweep card listed, it files for those agents only, and skips any
    other the same way: a retry after a failed create, or a slot an archived
    card left, goes to no profile the card already gave its worker. Returns how
    many it filed and the agents still without a card.
    """
    have = {c["key"] for c in state["clusters"]} | state.get("archived_keys", set())
    stale = state.get("stale_keys", {})
    filed, unfiled = 0, []
    # With ``carded``, only the carded agents' cards count against the cap: a
    # stray cluster card on the board (one someone filed by hand, or a key the
    # card never listed) must not take the slot of a carded agent whose create
    # failed. Without it, every cluster card of the sweep counts, as before.
    counted = len(state["clusters"]) if carded is None else sum(1 for c in state["clusters"] if c["key"] in carded)
    for agent in roster:
        if agent["key"] in have or (carded is not None and agent["key"] not in carded):
            continue
        if cap is not None and counted + filed >= cap:
            break
        old = stale.get(agent["key"])
        if old and not _archive(old):
            unfiled.append(dict(agent, stale_card=old))
            continue
        task_id = _create(parse_task_id, agent["name"], agent["key"], agent["title"], _cluster_body(agent))
        if old and task_id == old:
            # run_slash reports a failed archive as text rather than raising;
            # the board handing back the old card is the sign it failed.
            unfiled.append(dict(agent, stale_card=old))
        elif task_id:
            filed += 1
        else:
            unfiled.append(agent)
    return filed, unfiled


def file_prioritize(parse_task_id, stale: dict | None = None) -> str | None:
    old = (stale or {}).get(PRIORITIZE_KEY)
    if old and not _archive(old):
        return None
    task_id = _create(parse_task_id, ASSIGNEE, PRIORITIZE_KEY, PRIORITIZE_TITLE, _prioritize_body())
    if old and task_id == old:
        _log(f"the board handed back {old}, a ranking card the hand-off did not file and the archive did not remove")
        return None
    return task_id


def _record(marker: Path, sweep_id: str, task_id: str, now: float) -> None:
    marker.write_text(f"sweep={sweep_id}\ntask_id={task_id}\nfiled_at={int(now)}\n", encoding="utf-8")


def sweep_file_path(project: str, location: str, cluster: str) -> str:
    """The collector's file for one cluster, under the sandbox's data root."""
    return f"{SWEEP_DIR}/{SWEEP_FILE_FORMAT.format(project=project, location=location, cluster=cluster)}"


def _read_sweep_file(data_dir: Path, path: str) -> bytes | None:
    """The file's bytes (at most one over the cap), None when absent.

    Raises what ``sandbox_exec.read_bytes`` raises: a sandbox that could not be
    reached is the caller's signal to retry next tick; a read that ran and
    failed is a gap for that cluster.
    """
    sx = _sandbox()
    if not sx.sandbox_enabled():
        local = data_dir / Path(SWEEP_DIR).name / Path(path).name
        if not local.is_file():
            return None
        with local.open("rb") as fh:
            return fh.read(SWEEP_FILE_MAX_BYTES + 1)
    return sx.read_bytes(
        path, max_bytes=SWEEP_FILE_MAX_BYTES + 1, principal=sx.TERMINAL_PRINCIPAL, timeout=SANDBOX_TIMEOUT_SECONDS
    )


def _collected_audit(raw: bytes, ident: dict, sweep_id: str, filed_at: float) -> tuple[dict | None, str]:
    """The file's object when it is this sweep's audit of ``ident``, else why not."""
    if len(raw) > SWEEP_FILE_MAX_BYTES:
        return None, f"over {SWEEP_FILE_MAX_BYTES} bytes"
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "not JSON"
    if not isinstance(obj, dict):
        return None, "not a JSON object"
    for field in IDENTITY_FIELDS:
        if _text(obj.get(field)) != ident[field]:
            return None, f"names {field} {_text(obj.get(field))!r}, not {ident[field]!r}"
    stamped_sweep = _text(obj.get(SWEEP_FILE_STAMP_SWEEP))
    if not stamped_sweep:
        return None, f"carries no {SWEEP_FILE_STAMP_SWEEP}"
    if stamped_sweep != sweep_id:
        return None, f"from sweep {stamped_sweep}, not {sweep_id}"
    stamped_at = obj.get(SWEEP_FILE_STAMP_AT)
    if not isinstance(stamped_at, (int, float)) or isinstance(stamped_at, bool) or stamped_at != stamped_at:
        return None, f"carries no {SWEEP_FILE_STAMP_AT}"
    if stamped_at < filed_at:
        return None, f"collected at {int(stamped_at)}, before this sweep was filed at {int(filed_at)}"
    return obj, ""


def _identity_ok(ident: dict) -> bool:
    """Every component is a bare name: no empty field and nothing that moves the path."""
    return all(IDENTITY_COMPONENT_RE.fullmatch(_text(ident.get(f)) or "") for f in IDENTITY_FIELDS)


def merge_collected_audits(state: dict, data_dir: Path, sweep_id: str, filed_at: float, past_cap: list[dict]) -> bool:
    """Replace the sweep's relayed audits with the collector's files.

    The clusters read are the ones the sweep card named under ``clusters``
    and ``past_cap``, the roster identities the first-run cap left to the
    sweep, keyed by (project, location, cluster) as the files are named: a
    GKE cluster name is unique only within a project and location. A named
    entry without a location takes the roster's when exactly one roster
    cluster has its project and name. For each, the file at
    :func:`sweep_file_path` replaces the card's entry when it is this sweep's
    audit of that cluster, with the worker's own gaps for it kept; a cluster
    the card named whose file is missing or wrong keeps its entry with a gap
    naming the file, so its Coverage row reads "no, see Gaps"; so does one
    named twice, or without a location anywhere (or with two roster matches),
    or with a component that is not a bare name. A cluster the card did not
    name takes its file as its entry, nothing when there is none, and a gap
    line under the sweep when a file is there but wrong. Cluster Agent cards
    are never touched. Returns False when the sandbox could not be read at
    all, which the caller takes as "retry next tick".
    """
    meta = state["sweep"]["metadata"]
    entries = [c for c in _sweep_audits(state["sweep"]) if isinstance(c, dict)]
    roster: dict[tuple[str, str, str], None] = {}
    for agent in past_cap:
        identity = agent.get("identity") if isinstance(agent, dict) else None
        if isinstance(identity, dict):
            ident = cluster_identity(identity)
            if all(ident):
                roster.setdefault(ident, None)
    # The one key without a location, on purpose: it resolves a named entry
    # that carries none to the roster's location when exactly one matches.
    locations_by_name: dict[tuple[str, str], list[str]] = {}
    for project, location, cluster in roster:
        locations_by_name.setdefault((project, cluster), []).append(location)
    named: dict[tuple[str, str, str], dict] = {}
    order: list[tuple[str, str, str]] = []
    problems: dict[tuple[str, str, str], str] = {}
    unresolved: list[dict] = []  # entries kept as they are, each with a gap already appended
    unnamed: list[dict] = []
    for entry in entries:
        project, location, cluster = cluster_identity(entry)
        if not (project and cluster):
            unnamed.append(entry)  # compose reports an audit with no project or cluster as such
            continue
        if not location:
            candidates = locations_by_name.get((project, cluster), [])
            if len(candidates) == 1:
                location = candidates[0]
            else:
                why = (
                    "the card names no location for it and the roster has none"
                    if not candidates
                    else f"the card names no location for it and the roster has {len(candidates)} clusters of that name"
                )
                unresolved.append({**entry, "gaps": _gap_list(entry) + [f"{why}, so its file cannot be found; this entry is the card's own copy"]})
                continue
        key = (project, location, cluster)
        if key in named:
            problems[key] = "the card names this cluster twice; the first entry stands"
            continue
        named[key] = {**entry, "location": location}
        order.append(key)
    for key in roster:
        if key not in named:
            named[key] = {}
            order.append(key)
    merged: list[dict] = []
    sweep_gaps: list[str] = []
    sx = _sandbox()
    for key in order:
        project, location, cluster = key
        card_entry = named[key]
        ident = {"project": project, "location": location, "cluster": cluster}
        why = problems.get(key, "")
        raw = None
        if not why and not _identity_ok(ident):
            why = "its project, location or cluster is not a bare name, so its file is not read"
        elif not why:
            path = sweep_file_path(project, location, cluster)
            try:
                raw = _read_sweep_file(data_dir, path)
            except sx.SandboxReadFailed as e:
                why = f"the collector's file {path} could not be read: {e}"
            except sx.SandboxUnavailable as e:
                _log(f"cannot read {path}, the sandbox was not reached: {e}")
                return False
            except OSError as e:
                why = f"the collector's file {path} could not be read: {e}"
            except Exception as e:  # noqa: BLE001 - nothing is known about the file; retry next tick
                _log(f"cannot read {path}: {e}")
                return False
            else:
                if raw is None and _audited_by_hand(card_entry):
                    merged.append(card_entry)
                    continue
                if raw is None:
                    why = f"the collector's file {path} is missing"
                else:
                    obj, bad = _collected_audit(raw, ident, sweep_id, filed_at)
                    if obj is None:
                        why = f"the collector's file {path} {bad}"
                    else:
                        merged.append({**obj, "gaps": _gap_list(obj) + _gap_list(card_entry)})
                        continue
        if card_entry:
            merged.append({**card_entry, "gaps": _gap_list(card_entry) + [f"{why}; this entry is the card's own copy"]})
        elif raw is not None or "could not be read" in why:
            # A roster cluster the card never named, with a file that is not this
            # sweep's audit: no row for it, but the reason is not thrown away.
            sweep_gaps.append(f"{cluster} ({project}, {location}): {why}; the card did not name this cluster")
    merged.extend(unresolved)
    merged.extend(unnamed)
    meta["clusters"] = merged
    if sweep_gaps:
        meta["gaps"] = _gap_list(meta) + sweep_gaps
    return True


def hand_off(
    data_dir: Path, scan_marker: Path, parse_task_id, roster=None, now: float | None = None, full_roster=None
) -> str | None:
    """Advance the hand-off one tick. Returns the ranking card id once filed.

    ``roster`` is the gate's list of ready Cluster Agents (or a callable that
    returns it), each ``{name, key, title, cluster_label}``; their cards are
    filed here, once per sweep. ``full_roster``, the same uncapped, budgets the
    time limit for the clusters past the cap when the marker pinned nothing
    (``uncarded_budget``).
    """
    now = time.time() if now is None else now
    filed = read_scan_marker(scan_marker, now)
    if filed is None:
        _log(f"{scan_marker} names no task_id; nothing to hand off")
        return None
    sweep_id, filed_at = filed
    marker = data_dir / HANDOFF_MARKER
    done = _read_marker(marker)
    if done.get("sweep") == sweep_id:
        return None
    state = read_board(_board_path(data_dir), sweep_id)
    if state is None:
        return None
    state["uncarded"] = uncarded_budget(scan_marker, sweep_cluster_cards(data_dir, scan_marker), full_roster)
    # Archiving the sweep, or every one of its cards, is how a person, the
    # re-arm runbook or a bench stack cancels it, often to plant a raw file of
    # their own; writing over that file once the deadline passed would undo
    # them. The runbook archives the sweep first for this reason: one archived
    # card among live ones only skips that cluster.
    if state["sweep"]["status"] == ARCHIVED or (state["archived_clusters"] and not state["clusters"]):
        _log(f"sweep {sweep_id} or all of its cluster cards are archived; not handing off")
        return None
    agents = (roster() if callable(roster) else roster) or []
    filed_now, unfiled = file_cluster_cards(
        state, agents, parse_task_id, cap=sweep_cluster_cards(data_dir, scan_marker), carded=carded_keys(scan_marker)
    )
    if filed_now:
        # The cards just filed have not run; nothing is settled this tick.
        return None
    state["unfiled"] = unfiled
    ready = settled(state) and not unfiled
    timed_out = not ready and now - filed_at >= deadline(state)
    if not ready and not timed_out:
        return None
    # An install upgraded mid-delivery: the previous design's ranking card has
    # already written the report the user is waiting for, and this sweep has no
    # hand-off marker. Handing off would replace that report.
    written = report_written(data_dir)
    if written is None:
        return None
    if written:
        _log(f"{REPORT_PATH} is already written and sweep {sweep_id} has no hand-off; leaving it for delivery")
        return None
    carded = carded_keys(scan_marker) or frozenset()
    try:
        everyone = (full_roster() if callable(full_roster) else full_roster) or []
    except Exception as e:  # noqa: BLE001 - as uncarded_budget reads it: no live roster, the named clusters still read
        _log(f"could not list the roster for the collector's files: {e}")
        everyone = []
    past_cap = [a for a in everyone if isinstance(a, dict) and a.get("key") not in carded]
    if not merge_collected_audits(state, data_dir, sweep_id, filed_at, past_cap):
        return None
    raw = compose(state, timed_out, now)
    if not write_raw(data_dir, raw):
        return None
    if not covered(state):
        # Ranked, an empty raw file reads as a clean environment; the user gets
        # what went wrong instead, through the same delivery job.
        if not write_raw(data_dir, no_coverage_report(raw), REPORT_PATH):
            return None
        try:
            _record(marker, sweep_id, NO_RANKING, now)
        except OSError as e:
            _log(f"wrote {REPORT_PATH} but could not write {marker}: {e}")
        _log(f"no cluster was audited for sweep {sweep_id}; wrote {REPORT_PATH} without ranking")
        return None
    if not write_raw(data_dir, limits_text(), LIMITS_PATH):
        return None
    task_id = file_prioritize(parse_task_id, state.get("stale_keys"))
    if not task_id:
        return None
    try:
        _record(marker, sweep_id, task_id, now)
    except OSError as e:
        # The board's idempotency key stops a second ranking card; the raw file is
        # rewritten from the same cards on the next tick.
        _log(f"filed {task_id} but could not write {marker}: {e}")
    _log(f"wrote {RAW_PATH} for sweep {sweep_id} and filed ranking card {task_id}")
    return task_id

"""The board snapshot behind the Slack Home tab: rows this pod already wrote, read in one pass.

``session_kv_server.py`` serves it as ``GET /v1/board``; the Hermes bridge relays
it to the A2A gateway over the bus (``a2a/lib/board.go`` is the wire shape and
holds the field names this module writes). No model is in the loop:

- clusters: every Cluster Agent profile's ``cluster_identity`` (the managed
  fleet), each with the open findings the findings queue holds for it, ranked
  by the queue's own order (``findings_queue.ranked_findings``). Under
  ``spec.mode: next`` the fleet is the resolved scope's instead
  (``fleet_scope_targets.list_scope_clusters``, #3658): a member project's
  clusters as the scope publisher listed them, never from a profile. The
  projects the watch scripts list live (the management and explicit
  projects; the board runs no ``gcloud``) keep their Cluster Agent
  profiles' clusters until those profiles retire, the profiles walk
  filtered to those projects. One row each stands for the live projects no
  profile names yet and for the unread members, so neither draws as a
  project with no clusters;
- running: the kanban cards whose status is ``running``, the cluster their
  assignee profile is scoped to beside each (under next, for a member
  project, the profile name derived from each cluster the resolved scope
  lists, for a card still filed to one);
- prs: the newest ``pr_opened`` events (``agents/platform/plugins/pr_opened``);
- audit: the most recent fleet-audit run to finish, from the report store
  (``skills/fleet-audit/scripts/report_status.py``);
- first_report_pending: onboarding has filed its sweep, its first report is
  not out yet (the findings nudge's own marker pair,
  ``findings_nudge.first_report_markers``), and delivery has not yet put the
  sweep's findings in the queue (``.bootstrap_findings_registered``), so a
  cluster with no open finding has not been checked yet; first_message_pending
  adds that no message has primed onboarding yet (no ``.bootstrap_greeted``)
  and that the sweep is young enough for a message to prime it.

Every list is capped here, so the answer stays a few kilobytes. A source that
cannot be read is an error on the whole snapshot, never an empty list: an
unreadable findings table must not draw as a healthy fleet.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import findings_nudge
import findings_queue
import fleet_scope_targets

logger = logging.getLogger(__name__)

HERMES_HOME = os.environ.get("HERMES_HOME") or "/opt/data"
PROFILES_DIR = Path(HERMES_HOME) / "profiles"
# The onboarding plugin's marker for a message that primed onboarding, in the
# same home as the nudge's pair. Past FIRST_MESSAGE_MAX_AGE_SECONDS after the
# sweep was filed, the plugin primes nothing (its SCAN_MAX_AGE_SECONDS), so
# the tab stops asking for a message then.
FIRST_MESSAGE_MARKER = ".bootstrap_greeted"
FIRST_MESSAGE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
# Delivery's record that the sweep's findings are in the queue
# (agents/chat/scripts/bootstrap_delivery.py, FINDINGS_REGISTERED_MARKER),
# written before its claim: from then on the fleet was checked, whether or not
# the report's post ever lands.
FINDINGS_REGISTERED_MARKER = ".bootstrap_findings_registered"
# The fleet-audit skill's scripts, scaffolded into the platform profile; the
# report store's reader (report_status) and the stream titles (audit_report)
# live there.
FLEET_AUDIT_SCRIPTS = PROFILES_DIR / "platform" / "skills" / "fleet-audit" / "scripts"

CLUSTERS_MAX = 15
RUNNING_MAX = 5
PRS_MAX = 5
STATUS_RUNNING = "running"
PR_OPENED_KIND = "pr_opened"
# What a malformed row (a hand-written payload, a text timestamp) raises on the
# way into the wire shape; that row is skipped. OSError is gmtime() refusing a
# year past a C int, which datetime.fromtimestamp documents alongside the rest.
ROW_ERRORS = (TypeError, ValueError, OverflowError, OSError)
# The range of the Go ints the wire shape decodes into (a2a/lib/board.go); a
# number outside it would fail the gateway's decode of the whole board.
WIRE_INT_MIN = -(1 << 63)
WIRE_INT_MAX = (1 << 63) - 1
# Joins a project and a cluster when a cluster name repeats across projects.
PROJECT_CLUSTER_SEP = "/"
CONFIG_NAME = "config.yaml"
IDENTITY_KEY = "cluster_identity"
# Under spec.mode: next, the rows for the projects the resolved scope holds no
# cluster list for. The wire shape has no field for "not listed" (a2a/lib/board.go),
# so the row's name says it; each kind is one row, naming the first few projects,
# and carries `unlisted`, which the gateway draws neutral rather than healthy.
LIVE_ROW = "{projects} (clusters not listed here)"
UNREAD_ROW = "{projects} (clusters unread)"
UNLISTED_NAMED_MAX = 3
UNLISTED_MORE = "{named} and {more} more project{s}"
# The placeholder fleet_scope_targets names the members of an unusable resolved scope by.
SCOPE_MEMBERS = "scope members"


class BoardError(Exception):
    """A source the snapshot needs could not be read."""


def _iso(epoch: float | None) -> str | None:
    """A board timestamp (Unix seconds) as RFC 3339, or None."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _wire_int(value: Any) -> int:
    """``value`` as an int the wire shape's Go int holds; raises ValueError otherwise.

    None (a field the row leaves out) is 0. Anything else must already be an
    integer, or a float with no fraction: a string, a list or ``41.9`` is not
    coerced into some other number.
    """
    if value is None:
        return 0
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{value!r} is not an integer")
    if not WIRE_INT_MIN <= value <= WIRE_INT_MAX:
        raise ValueError(f"{value} is outside the wire int range")
    return value


def _rfc3339(value: Any) -> str:
    """An ISO timestamp with its zone, re-emitted in UTC; raises ValueError for anything else."""
    stamp = datetime.fromisoformat(str(value))
    if stamp.tzinfo is None:
        raise ValueError(f"{value!r} names no zone")
    return stamp.astimezone(timezone.utc).isoformat()


def cluster_identities(profiles_dir: Path | None = None, projects: set[str] | None = None) -> dict[str, tuple[str, str]]:
    """Profile name -> (project, cluster), for every profile stamped with a ``cluster_identity``.

    ``projects``, when given, keeps only the profiles in those projects (under
    next, the projects the scope lists live).
    """
    import yaml  # lazy, like cluster_agent_profile's reader

    profiles_dir = profiles_dir or PROFILES_DIR
    out: dict[str, tuple[str, str]] = {}
    if not profiles_dir.is_dir():
        return out
    for home in sorted(profiles_dir.iterdir()):
        config = home / CONFIG_NAME
        if not config.is_file():
            continue
        try:
            data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        identity = data.get(IDENTITY_KEY) if isinstance(data, dict) else None
        if isinstance(identity, dict) and identity.get("cluster"):
            project = str(identity.get("project") or "")
            if projects is None or project in projects:
                out[home.name] = (project, str(identity["cluster"]))
    return out


def scope_clusters(profiles_dir: Path | None = None) -> fleet_scope_targets.ScopeClusters | None:
    """The resolved scope's clusters under spec.mode: next; None outside it, where the profiles answer.

    The scope render is the operator's, always written, so one that cannot be
    read is an error on the board, not a fleet of none.
    """
    if fleet_scope_targets.resolved_scope_file() is None:
        return None
    home = (profiles_dir or PROFILES_DIR).parent
    # spec.harness.projectId may be a project number, which no Cluster Agent
    # profile names. Then, as agent_roster does, take the project's ID from
    # the reconcile snapshot's management row; an ID is used as it is, and
    # with no snapshot row list_scope_clusters falls back to the same variable
    # this reads (fleet_scope_targets.MANAGEMENT_PROJECT_ENVS).
    fallback = next(
        (os.environ[name] for name in fleet_scope_targets.MANAGEMENT_PROJECT_ENVS if os.environ.get(name)), ""
    )
    management = fleet_scope_targets.management_project_id(home) if fallback.strip().isdigit() else None
    try:
        # The Home tab is built inside a request, so it never waits for the two mounted
        # files to agree: just after a publisher run it can show members unread for up to
        # the kubelet's sync period, and the next open reads them (#10680).
        return fleet_scope_targets.list_scope_clusters(home, management_project=management, settle_seconds=0)
    except fleet_scope_targets.ScopeRenderUnreadable as exc:
        raise BoardError(f"the scope render could not be read: {exc}") from None


def scope_identities(scope: fleet_scope_targets.ScopeClusters) -> dict[str, tuple[str, str]]:
    """Profile name -> (project, cluster) for each listed cluster, derived rather than read.

    A card may still be filed to a cluster's per-cluster profile until routing
    moves to the `cluster` profile; its name is derived from the triple, so its
    card keeps its cluster without a profile being read. Only LISTED projects
    have triples; the projects listed live take theirs from their profiles
    (``live_identities``).
    """
    from cluster_agent_profile import profile_name  # lazy: next mode only

    return {
        profile_name(project, cluster, location): (project, cluster)
        for entry in scope.projects
        if entry.status == fleet_scope_targets.STATUS_LISTED
        for project, location, cluster in entry.clusters or ()
    }


def live_projects(scope: fleet_scope_targets.ScopeClusters) -> set[str]:
    """The projects the scope lists live: the management and explicit projects."""
    return {e.project for e in scope.projects if e.status == fleet_scope_targets.STATUS_LIST_LIVE}


def live_identities(scope: fleet_scope_targets.ScopeClusters, profiles_dir: Path | None) -> dict[str, tuple[str, str]]:
    """Profile name -> (project, cluster) for the clusters of the projects listed live.

    The board reads no cluster list for them here (the helper scripts list
    these projects live, whatever the scope publisher's map holds) and runs no
    ``gcloud``, so their Cluster Agent profiles (which exist under next until
    they retire, #3658 4d) name their clusters, as outside next. The walk is
    filtered to those projects: a member project's clusters come from the
    scope alone. No project listed live, no walk.
    """
    live = live_projects(scope)
    return cluster_identities(profiles_dir, live) if live else {}


def _named(projects: list[str]) -> str:
    named = ", ".join(projects[:UNLISTED_NAMED_MAX])
    more = len(projects) - UNLISTED_NAMED_MAX
    return UNLISTED_MORE.format(named=named, more=more, s="" if more == 1 else "s") if more > 0 else named


def unlisted_rows(scope: fleet_scope_targets.ScopeClusters, profiled: Collection[str] = ()) -> list[dict]:
    """A row for the projects listed live that no profile in ``profiled`` names,
    and one for the unread ones, each only when there are some."""
    live = [e.project for e in scope.projects if e.status == fleet_scope_targets.STATUS_LIST_LIVE and e.project not in profiled]
    unread = [
        SCOPE_MEMBERS if e.project == fleet_scope_targets.UNRESOLVED_SCOPE_ROW else e.project
        for e in scope.projects
        if e.status == fleet_scope_targets.STATUS_UNREAD
    ]
    return [
        {"name": template.format(projects=_named(projects)), "findings": 0, "unlisted": True}
        for projects, template in ((live, LIVE_ROW), (unread, UNREAD_ROW))
        if projects
    ]


def cluster_labels(keys: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Each (project, cluster) as the board names it: the cluster, or project/cluster where the name repeats."""
    projects: dict[str, set[str]] = {}
    for project, cluster in keys:
        projects.setdefault(cluster, set()).add(project)
    return {
        (project, cluster): f"{project}{PROJECT_CLUSTER_SEP}{cluster}" if len(projects[cluster]) > 1 else cluster
        for project, cluster in keys
    }


def clusters(
    findings: list[dict],
    roster: set[tuple[str, str]],
    labels: dict[tuple[str, str], str],
    unlisted: list[dict] | None = None,
) -> tuple[list[dict], int]:
    """The rows the board shows, worst first, and how many clusters there are in all.

    The clusters are the managed fleet plus any cluster a finding names.
    ``findings`` is the open queue in rank order, so the first finding seen for
    a cluster is its top one. Clusters with findings sort by their top
    finding's rank; clean ones follow by name; CLUSTERS_MAX of them are shown.
    ``unlisted`` (the rows for projects with no cluster list, under next) is
    no cluster: it rides past the cap, after the shown clusters with findings
    and ahead of the clean ones, and the count leaves it out, so the cap never
    hides it. A cluster is its (project, cluster) pair, the findings queue's
    own key, so two projects' ``prod`` are two rows.
    """
    rows: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for f in findings:
        key = (str(f.get("project") or ""), str(f.get("cluster") or ""))
        if not key[1]:
            continue
        if key not in rows:
            rows[key] = {"name": labels[key], "findings": 0, "severity": f.get("severity") or "", "top": f.get("title") or ""}
            order.append(key)
        rows[key]["findings"] += 1
    for key in sorted(roster - set(rows), key=lambda k: labels[k]):
        rows[key] = {"name": labels[key], "findings": 0}
        order.append(key)
    shown = [rows[key] for key in order[:CLUSTERS_MAX]]
    found = sum(1 for row in shown if row["findings"])
    return [*shown[:found], *(unlisted or []), *shown[found:]], len(order)


def running(kanban: sqlite3.Connection, identities: dict[str, tuple[str, str]], labels: dict[tuple[str, str], str]) -> list[dict]:
    rows = kanban.execute(
        "SELECT title, assignee, started_at, created_at FROM tasks WHERE status = ? "
        "ORDER BY COALESCE(started_at, created_at) DESC LIMIT ?",
        (STATUS_RUNNING, RUNNING_MAX),
    ).fetchall()
    out = []
    for title, assignee, started, created in rows:
        try:
            card = {"title": str(title or ""), "started_at": _iso(started if started is not None else created)}
        except ROW_ERRORS:
            continue  # a malformed row costs its own line, not the board
        if assignee in identities:
            card["cluster"] = labels[identities[assignee]]
        out.append(card)
    return out


def prs(kanban: sqlite3.Connection) -> list[dict]:
    """The newest pull requests cards opened, one row per URL."""
    rows = kanban.execute(
        "SELECT payload, created_at FROM task_events WHERE kind = ? ORDER BY created_at DESC, id DESC",
        (PR_OPENED_KIND,),
    ).fetchall()
    out: list[dict] = []
    seen: set[str] = set()
    for payload, created in rows:
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("url"), str) or not data["url"] or data["url"] in seen:
            continue
        try:
            row = {
                "url": data["url"],
                "number": _wire_int(data.get("number")),
                "title": str(data.get("title") or ""),
                "opened_at": _iso(created),
            }
        except ROW_ERRORS:
            continue  # a malformed row costs its own line, not the board
        seen.add(data["url"])
        out.append(row)
        if len(out) == PRS_MAX:
            break
    return out


def last_audit(projection: dict, name_of: Callable[[str], str]) -> dict | None:
    """The newest finished run across every stream and repository in report_status's projection.

    Each run is normalised to the wire shape first; one whose fields will not
    (a zoneless or unparsable ``finished_at``, a non-numeric issue) is skipped.
    A run that stored a failure (``outcome: "failed"``) is not a finished
    audit, so it is skipped too, whatever counts it carries.
    """
    best: dict | None = None
    for audit_id, stream in (projection.get("streams") or {}).items():
        for repo in (stream.get("repos") or {}).values():
            latest = repo.get("latest")
            if not isinstance(latest, dict) or not latest.get("finished_at") or latest.get("findings") is None:
                continue
            if latest.get("outcome") == "failed":
                continue
            try:
                run = {
                    "name": str(name_of(audit_id)),
                    "findings": _wire_int(latest["findings"]),
                    "critical": _wire_int(latest.get("critical")),
                    "issue_url": str(latest.get("issue_url") or ""),
                    "issue": _wire_int(latest.get("issue_number")),
                    "finished_at": _rfc3339(latest["finished_at"]),
                }
            except ROW_ERRORS:
                continue
            if best is None or run["finished_at"] > best["finished_at"]:
                best = run
    return best


def _fleet_audit_modules() -> tuple[Any, Callable[[str], str]]:
    """report_status, and the stream-title lookup (audit_id itself when audit_report will not load)."""
    scripts = str(FLEET_AUDIT_SCRIPTS)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import report_status

    try:
        import audit_report

        def name_of(audit_id: str) -> str:
            spec = audit_report.AUDITS.get(audit_id)
            return spec.title if spec else audit_id

    except Exception:  # noqa: BLE001 — a title is cosmetic; the id still names the stream
        def name_of(audit_id: str) -> str:
            return audit_id

    return report_status, name_of


def snapshot(
    session_db: sqlite3.Connection,
    kanban: sqlite3.Connection | None,
    now: datetime,
    profiles_dir: Path | None = None,
    audit: Callable[[], dict | None] | None = None,
    dial: Callable[[sqlite3.Connection], dict] | None = None,
) -> dict:
    """The whole board. ``kanban`` is None before the board's first card, which is an empty board."""
    try:
        findings = findings_queue.ranked_findings(session_db)
    except sqlite3.Error as exc:
        raise BoardError(f"the findings queue could not be read: {exc}") from None
    scope = scope_clusters(profiles_dir)
    unlisted = None
    if scope is None:
        identities = cluster_identities(profiles_dir)
    else:
        identities = {**live_identities(scope, profiles_dir), **scope_identities(scope)}
        unlisted = unlisted_rows(scope, {project for project, _ in identities.values()})
    roster = set(identities.values())
    labels = cluster_labels(roster | {(str(f.get("project") or ""), str(f.get("cluster") or "")) for f in findings})
    fleet, count = clusters(findings, roster, labels, unlisted)
    board: dict[str, Any] = {
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "clusters": fleet,
        "cluster_count": count,
        "running": [],
        "prs": [],
    }
    if kanban is not None:
        try:
            board["running"] = running(kanban, identities, labels)
            board["prs"] = prs(kanban)
        except sqlite3.Error as exc:
            raise BoardError(f"the kanban board could not be read: {exc}") from None
    home = (profiles_dir or PROFILES_DIR).parent
    filed, out = findings_nudge.first_report_markers(home)
    if filed.exists() and not out.exists() and not (home / FINDINGS_REGISTERED_MARKER).exists():
        board["first_report_pending"] = True
        stamp = findings_nudge._filed_at(filed)
        young = stamp is not None and (now - stamp[0]).total_seconds() <= FIRST_MESSAGE_MAX_AGE_SECONDS
        if young and not (home / FIRST_MESSAGE_MARKER).exists():
            board["first_message_pending"] = True
    if audit is None:
        audit = default_audit
    last = audit()
    if last is not None:
        board["audit"] = last
    board["dial"] = (dial or default_dial)(session_db)
    return board


def default_dial(session_db: sqlite3.Connection) -> dict:
    """The autonomy dial's section (`dial_state.snapshot_section`); off rather than no board."""
    try:
        import dial_state

        return dial_state.snapshot_section(session_db)
    except Exception:  # noqa: BLE001 — no dial panel rather than no board
        logger.exception("board: the dial section could not be built")
        return {"enabled": False}


def default_audit() -> dict | None:
    """The last audit from the report store; None when no stream has finished or the store will not load."""
    try:
        report_status, name_of = _fleet_audit_modules()
        return last_audit(report_status.project(), name_of)
    except Exception:  # noqa: BLE001 — no audit panel rather than no board
        return None

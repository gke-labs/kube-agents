#!/usr/bin/env python3
"""Deterministic watcher for PR merges and post-merge cluster deployments.

Polls tracked open pull requests (backfilled from kanban ``pr_opened`` task
events) via the forge broker, detects merges/closures, verifies post-merge
reconciler sync and workload pod health in the target cluster via the
read-only sandbox, and records deterministic ``[pr-lifecycle]`` updates into
the originating Hermes session store (``state.db``) so chat and the Web
Console stay current without spending LLM turns.

Usage::

    python3 pr_deploy_watch.py
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

DEFAULT_HERMES_HOME = "/opt/data"
DEFAULT_KANBAN_DB_PATH = "/opt/data/kanban.db"
DEFAULT_SESSION_KV_DB_PATH = "/var/lib/kube-agents/session/session_kv.db"
DEFAULT_STATE_DB_PATH = "/opt/data/state.db"

STATE_OPEN = "open"
STATE_CLOSED_UNMERGED = "closed_unmerged"
STATE_MERGED = "merged"
STATE_MERGED_VERIFYING = "merged_verifying"
STATE_VERIFIED_DEPLOYED = "verified_deployed"
STATE_DEPLOY_FAILED = "deploy_failed"

FORGE_STATE_MERGED = "MERGED"
FORGE_STATE_CLOSED = "CLOSED"
FORGE_STATE_OPEN = "OPEN"

SECONDS_PER_MINUTE = 60.0
DEFAULT_VERIFY_TIMEOUT_MINUTES = 15
HEALTHY_CHECKS_REQUIRED = 2
MAX_OPEN_PRS_PER_TICK = 20
FORGE_VIEW_TIMEOUT_SECONDS = 10.0
MAX_TICK_SECONDS = 90.0
KUBECTL_REQUEST_TIMEOUT_SECONDS = 15
KUBECTL_HOP_TIMEOUT_SECONDS = 25
SHORT_SHA_LEN = 8
MAX_DETAIL_CHARS = 180
MAX_BAD_PODS_REPORTED = 3
CLUSTER_COORDINATE_PARTS = 3
SQLITE_BUSY_TIMEOUT_SECONDS = 10.0

PR_LIFECYCLE_PREFIX = "[pr-lifecycle]"
WARNING_SEVERITY = "Warning"
POD_PHASE_SUCCEEDED = "Succeeded"
POD_PHASE_RUNNING = "Running"
BAD_WAITING_REASONS = (
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "CreateContainerConfigError",
)
FLUX_KUSTOMIZATIONS = "kustomizations.kustomize.toolkit.fluxcd.io"
CONFIG_SYNC_ROOTSYNCS = "rootsyncs.configsync.gke.io"

PR_URL_PATTERNS = (
    re.compile(r"^/([^/]+/[^/]+)/pull/(\d+)(?:/.*)?$"),
    re.compile(r"^/([^/]+/[^/]+)/pulls/(\d+)(?:/.*)?$"),
    re.compile(r"^/([^/]+/[^/]+)/-/merge_requests/(\d+)(?:/.*)?$"),
    re.compile(r"^/([^/]+/[^/]+)/pull-requests/(\d+)(?:/.*)?$"),
)
STALL_TITLE_WORKLOAD_RE = re.compile(
    r"([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)/([A-Z][A-Za-z0-9]+)/([A-Za-z0-9._-]+)"
)
STALL_TITLE_CLUSTER_RE = re.compile(r"\bon\s+([a-z0-9](?:[a-z0-9._/-]*[a-z0-9])?)\b")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pr_deployments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    pr_url TEXT NOT NULL,
    cluster TEXT DEFAULT '',
    workload_key TEXT DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    merge_sha TEXT DEFAULT '',
    merged_at REAL DEFAULT 0,
    last_checked_at REAL DEFAULT 0,
    consecutive_healthy INTEGER DEFAULT 0,
    detail TEXT DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(repo, pr_number)
);
CREATE INDEX IF NOT EXISTS idx_pr_deployments_state ON pr_deployments(state);
"""


def _verify_timeout_seconds() -> float:
    raw = os.environ.get("PR_VERIFY_TIMEOUT_MINUTES", str(DEFAULT_VERIFY_TIMEOUT_MINUTES))
    try:
        minutes = max(1, int(raw))
    except (TypeError, ValueError):
        minutes = DEFAULT_VERIFY_TIMEOUT_MINUTES
    return float(minutes) * SECONDS_PER_MINUTE


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def parse_pr_url(url: str) -> tuple[str, int] | None:
    """Return ``(repo_slug, pr_number)`` from a GitHub/Gitea/GitLab/Bitbucket PR URL."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    path = parsed.path.rstrip("/")
    for pattern in PR_URL_PATTERNS:
        match = pattern.match(path)
        if match:
            return match.group(1), int(match.group(2))
    return None


def _extract_workload_and_cluster(title: str) -> tuple[str, str]:
    workload = ""
    cluster = ""
    wmatch = STALL_TITLE_WORKLOAD_RE.search(title or "")
    if wmatch:
        workload = f"{wmatch.group(1)}/{wmatch.group(2)}/{wmatch.group(3)}"
    cmatch = STALL_TITLE_CLUSTER_RE.search(title or "")
    if cmatch:
        cluster = cmatch.group(1)
    return workload, cluster


def upsert_tracked_pr(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    repo: str,
    pr_number: int,
    pr_url: str,
    cluster: str = "",
    workload_key: str = "",
    now: Optional[float] = None,
) -> None:
    ts = time.time() if now is None else now
    conn.execute(
        """
        INSERT INTO pr_deployments (
            session_id, repo, pr_number, pr_url, cluster, workload_key,
            state, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo, pr_number) DO UPDATE SET
            session_id = CASE WHEN pr_deployments.session_id = '' THEN excluded.session_id ELSE pr_deployments.session_id END,
            pr_url = CASE WHEN excluded.pr_url != '' THEN excluded.pr_url ELSE pr_deployments.pr_url END,
            cluster = CASE WHEN pr_deployments.cluster = '' THEN excluded.cluster ELSE pr_deployments.cluster END,
            workload_key = CASE WHEN pr_deployments.workload_key = '' THEN excluded.workload_key ELSE pr_deployments.workload_key END,
            updated_at = excluded.updated_at
        """,
        (session_id, repo, pr_number, pr_url, cluster, workload_key, STATE_OPEN, ts, ts),
    )
    conn.commit()


def backfill_from_board(
    kv_conn: sqlite3.Connection,
    board_db_path: str,
    *,
    now: Optional[float] = None,
) -> int:
    """Import any ``pr_opened`` task events from ``kanban.db`` into ``pr_deployments``."""
    if not board_db_path or not os.path.exists(board_db_path):
        return 0
    added = 0
    bconn = sqlite3.connect(board_db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    try:
        rows = bconn.execute(
            """
            SELECT e.task_id, e.payload, t.session_id, t.title
            FROM task_events e
            JOIN tasks t ON t.id = e.task_id
            WHERE e.kind = 'pr_opened'
            ORDER BY e.id DESC
            LIMIT ?
            """,
            (MAX_OPEN_PRS_PER_TICK * 2,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("pr_deploy_watch: board backfill skipped: %r", exc)
        return 0
    finally:
        bconn.close()

    for _tid, raw_payload, session_id, title in rows:
        try:
            payload = json.loads(raw_payload or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        pr_url = str(payload.get("pr_url") or payload.get("url") or "").strip()
        parsed = parse_pr_url(pr_url)
        if not parsed:
            continue
        repo_slug, pr_number = parsed
        repo = str(payload.get("repo") or repo_slug).strip()
        cluster = str(payload.get("cluster") or "").strip()
        workload_key = str(payload.get("workload_key") or payload.get("workload") or "").strip()
        if not workload_key or not cluster:
            title_wl, title_cl = _extract_workload_and_cluster(str(title or ""))
            workload_key = workload_key or title_wl
            cluster = cluster or title_cl
        upsert_tracked_pr(
            kv_conn,
            session_id=str(session_id or "").strip(),
            repo=repo,
            pr_number=pr_number,
            pr_url=pr_url,
            cluster=cluster,
            workload_key=workload_key,
            now=now,
        )
        added += 1
    return added


def _resolve_broker_repo(repo: str, pr_url: str) -> str:
    """Resolve an owner/repo slug to the unique managed broker repo spelling."""
    try:
        import gitops_workspace

        managed = gitops_workspace.get_managed_repos()
    except Exception:  # noqa: BLE001
        return repo
    if repo in managed:
        return repo
    parsed = parse_pr_url(pr_url)
    suffix = f"/{parsed[0]}" if parsed else f"/{repo.lstrip('/')}"
    matches = [m for m in managed if m == repo or m.endswith(suffix)]
    if len(matches) == 1:
        return matches[0]
    return repo


def default_fetch_pr_status(repo: str, pr_number: int, pr_url: str = "") -> dict[str, Any]:
    """Query the forge broker for a PR's current state and merge SHA."""
    import forge

    broker_repo = _resolve_broker_repo(repo, pr_url)
    resp = forge.call(
        "proposal-view",
        {"repo": broker_repo, "number": int(pr_number)},
        retry_transient=True,
        timeout_s=FORGE_VIEW_TIMEOUT_SECONDS,
    )
    if not isinstance(resp, dict):
        return {"state": FORGE_STATE_OPEN, "merge_sha": ""}
    raw_state = str(resp.get("state") or "").upper()
    merged = bool(resp.get("merged")) or raw_state == FORGE_STATE_MERGED
    if merged:
        state = FORGE_STATE_MERGED
    elif raw_state == FORGE_STATE_CLOSED:
        state = FORGE_STATE_CLOSED
    else:
        state = FORGE_STATE_OPEN
    merge_sha = str(
        resp.get("merge_commit_sha")
        or resp.get("mergeCommit", {}).get("oid", "")
        or resp.get("merge_sha")
        or ""
    ).strip()
    return {"state": state, "merge_sha": merge_sha}


def _resolve_cluster_coordinates(cluster: str) -> tuple[str, str, str] | None:
    """Resolve ``cluster`` to ``(project, name, location)`` for credential fetch."""
    parts = [p for p in (cluster or "").split("/") if p]
    if len(parts) == CLUSTER_COORDINATE_PARTS:
        return parts[0], parts[2], parts[1]
    try:
        import stall_watch

        for entry in stall_watch.load_cluster_inventory():
            name = str(entry.get("name") or entry.get("cluster") or "")
            if name == cluster:
                proj = str(entry.get("project") or "")
                loc = str(entry.get("location") or "")
                if proj and loc:
                    return proj, name, loc
    except Exception:  # noqa: BLE001
        pass
    return None


def _parse_rfc3339(ts_str: str) -> float:
    if not ts_str:
        return 0.0
    try:
        cleaned = ts_str.replace("Z", "+00:00")
        return dt.datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return 0.0


def _pod_matches_workload(pod_name: str, workload: str) -> bool:
    return pod_name == workload or pod_name.startswith(f"{workload}-")


def _reconciler_matches_scope(item: dict[str, Any], namespace: str, repo: str, workload: str) -> bool:
    meta = item.get("metadata") or {}
    name = str(meta.get("name") or "").lower()
    ns = str(meta.get("namespace") or "").lower()
    spec = item.get("spec") or {}
    git_repo = str((spec.get("git") or {}).get("repo") or "").lower()
    target_ns = str(spec.get("targetNamespace") or "").lower()
    repo_tail = repo.rstrip("/").split("/")[-1].lower() if repo else ""
    ns_l = namespace.lower()
    wl_l = workload.lower()
    if target_ns and ns_l and target_ns == ns_l:
        return True
    if ns and ns_l and ns == ns_l:
        return True
    if repo_tail and (repo_tail in git_repo or repo_tail in name):
        return True
    if wl_l and wl_l in name:
        return True
    return False


def default_verify_cluster(
    cluster: str,
    workload_key: str,
    merge_sha: str,
    *,
    repo: str = "",
    merged_at: float = 0.0,
) -> dict[str, Any]:
    """Verify scoped reconciler sync and workload pod health via read-only sandbox."""
    import stall_watch

    coords = _resolve_cluster_coordinates(cluster)
    if coords is None:
        return {
            "healthy": False,
            "fatal": False,
            "reconciler_synced": False,
            "post_merge_rollout": False,
            "detail": f"unable to resolve cluster coordinates for {cluster}",
        }
    parts = (workload_key or "").split("/")
    namespace = parts[0] if len(parts) >= CLUSTER_COORDINATE_PARTS else "default"
    workload = parts[2] if len(parts) >= CLUSTER_COORDINATE_PARTS else (parts[-1] if parts else "")

    try:
        kubeconfig = stall_watch.fetch_credentials(*coords)
    except Exception as exc:  # noqa: BLE001
        return {
            "healthy": False,
            "fatal": False,
            "reconciler_synced": False,
            "post_merge_rollout": False,
            "detail": f"credential fetch failed: {str(exc)[:MAX_DETAIL_CHARS]}",
        }

    def _kubectl_json(argv: list[str]) -> dict[str, Any]:
        done = stall_watch.run_sandbox(
            ["kubectl", *argv, f"--request-timeout={KUBECTL_REQUEST_TIMEOUT_SECONDS}s"],
            timeout=KUBECTL_HOP_TIMEOUT_SECONDS,
            kubeconfig=kubeconfig,
        )
        if done.returncode != 0:
            return {}
        try:
            return json.loads(done.stdout or "{}")
        except ValueError:
            return {}

    reconciler_synced = False
    reconciler_error = ""
    short_sha = (merge_sha or "")[:SHORT_SHA_LEN]

    for resource in (FLUX_KUSTOMIZATIONS, CONFIG_SYNC_ROOTSYNCS):
        data = _kubectl_json(["get", resource, "-A", "-o", "json"])
        for item in data.get("items") or []:
            if not _reconciler_matches_scope(item, namespace, repo, workload):
                continue
            status = item.get("status") or {}
            rev = str(
                status.get("lastAppliedRevision")
                or (status.get("sync") or {}).get("commit")
                or ""
            )
            if short_sha and short_sha in rev:
                reconciler_synced = True
            for cond in status.get("conditions") or []:
                if cond.get("type") in ("Ready", "Synced") and cond.get("status") == "False":
                    msg = str(cond.get("message") or cond.get("reason") or "")[:MAX_DETAIL_CHARS]
                    reconciler_error = f"{resource}/{item.get('metadata', {}).get('name', '')}: {msg}"

    pods_data = _kubectl_json(["get", "pods", "-n", namespace, "-o", "json"])
    matched_pods = 0
    ready_pods = 0
    post_merge_rollout = False
    bad_reasons: list[str] = []

    for pod in pods_data.get("items") or []:
        pname = str((pod.get("metadata") or {}).get("name") or "")
        if workload and not _pod_matches_workload(pname, workload):
            continue
        pstatus = pod.get("status") or {}
        phase = str(pstatus.get("phase") or "")
        if phase == POD_PHASE_SUCCEEDED:
            continue
        matched_pods += 1
        start_ts = _parse_rfc3339(str(pstatus.get("startTime") or ""))
        if merged_at > 0 and start_ts >= merged_at:
            post_merge_rollout = True
        conds = {c.get("type"): c.get("status") for c in (pstatus.get("conditions") or [])}
        if phase == POD_PHASE_RUNNING and conds.get("Ready") == "True":
            ready_pods += 1
        for cs in pstatus.get("containerStatuses") or []:
            waiting = (cs.get("state") or {}).get("waiting") or {}
            reason = str(waiting.get("reason") or "")
            if reason in BAD_WAITING_REASONS:
                bad_reasons.append(f"{pname}:{reason}")

    if reconciler_error:
        return {
            "healthy": False,
            "fatal": True,
            "reconciler_synced": reconciler_synced,
            "post_merge_rollout": post_merge_rollout,
            "detail": reconciler_error,
        }
    if bad_reasons:
        return {
            "healthy": False,
            "fatal": True,
            "reconciler_synced": reconciler_synced,
            "post_merge_rollout": post_merge_rollout,
            "detail": ", ".join(bad_reasons[:MAX_BAD_PODS_REPORTED]),
        }
    healthy = matched_pods > 0 and ready_pods == matched_pods
    detail = f"{ready_pods}/{matched_pods} pods Ready in {namespace}"
    if reconciler_synced:
        detail = f"reconciler synced ({short_sha}); {detail}"
    return {
        "healthy": healthy,
        "fatal": False,
        "reconciler_synced": reconciler_synced,
        "post_merge_rollout": post_merge_rollout,
        "detail": detail,
    }


def has_new_warnings_since(
    kv_conn: sqlite3.Connection,
    cluster: str,
    workload_key: str,
    since_ts: float,
) -> bool:
    """Return True if ``intercepted_events`` recorded new Warning events since ``since_ts``."""
    if not cluster or not workload_key:
        return False
    since_utc = dt.datetime.fromtimestamp(since_ts, tz=dt.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    try:
        row = kv_conn.execute(
            """
            SELECT COUNT(*) FROM intercepted_events
            WHERE cluster = ? AND workload_key = ? AND severity = ? AND created_at > ?
            """,
            (cluster, workload_key, WARNING_SEVERITY, since_utc),
        ).fetchone()
        return bool(row and int(row[0]) > 0)
    except sqlite3.Error as exc:
        logger.debug("pr_deploy_watch: intercepted_events check skipped: %r", exc)
        return False


def format_lifecycle_message(
    *,
    state: str,
    pr_number: int,
    pr_url: str,
    merge_sha: str = "",
    cluster: str = "",
    detail: str = "",
) -> str:
    short_sha = f" ({merge_sha[:SHORT_SHA_LEN]})" if merge_sha else ""
    cluster_part = f" on {cluster}" if cluster else ""
    header = (
        f"{PR_LIFECYCLE_PREFIX} state={state} pr=#{pr_number} "
        f"url={pr_url}{short_sha}{cluster_part}"
    )
    if detail:
        return f"{header}\n{detail}"
    return header


def default_emit_session_message(
    session_id: str,
    content: str,
    *,
    state_db_path: str = DEFAULT_STATE_DB_PATH,
) -> bool:
    """Append a deterministic ``[pr-lifecycle]`` message into Hermes' ``state.db``."""
    if not session_id or not state_db_path or not os.path.exists(state_db_path):
        return False
    now = time.time()
    conn = sqlite3.connect(state_db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not exists:
            return False
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'assistant', ?, ?)",
            (session_id, content, now),
        )
        conn.execute(
            "UPDATE sessions SET message_count = COALESCE(message_count, 0) + 1, "
            "last_activity_at = ? WHERE id = ?",
            (now, session_id),
        )
        conn.commit()
        return True
    except sqlite3.Error as exc:
        logger.warning("pr_deploy_watch: failed writing state.db for %s: %r", session_id, exc)
        return False
    finally:
        conn.close()


def run_tick(
    kv_conn: sqlite3.Connection,
    *,
    board_db_path: str = DEFAULT_KANBAN_DB_PATH,
    fetch_pr_status: Callable[[str, int, str], dict[str, Any]] = default_fetch_pr_status,
    verify_cluster: Callable[..., dict[str, Any]] = default_verify_cluster,
    emit_session_message: Callable[[str, str], bool] = default_emit_session_message,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, int]:
    """Run one deterministic watch tick: backfill, check open PRs, verify merged PRs."""
    init_db(kv_conn)
    started = now_fn()
    stats = {
        "backfilled": backfill_from_board(kv_conn, board_db_path, now=started),
        "merged": 0,
        "closed": 0,
        "verified": 0,
        "failed": 0,
    }

    just_merged_ids: set[int] = set()

    # Phase 1: check open PRs
    open_rows = kv_conn.execute(
        """
        SELECT id, session_id, repo, pr_number, pr_url, cluster, workload_key
        FROM pr_deployments
        WHERE state = ?
        ORDER BY last_checked_at ASC, id ASC
        LIMIT ?
        """,
        (STATE_OPEN, MAX_OPEN_PRS_PER_TICK),
    ).fetchall()

    for row_id, session_id, repo, pr_number, pr_url, cluster, workload_key in open_rows:
        if now_fn() - started >= MAX_TICK_SECONDS:
            break
        ts = now_fn()
        try:
            info = fetch_pr_status(repo, int(pr_number), pr_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pr_deploy_watch: forge check failed for %s#%s: %r", repo, pr_number, exc)
            kv_conn.execute(
                "UPDATE pr_deployments SET last_checked_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, row_id),
            )
            kv_conn.commit()
            continue

        state = str(info.get("state") or FORGE_STATE_OPEN).upper()
        merge_sha = str(info.get("merge_sha") or "").strip()

        if state == FORGE_STATE_MERGED:
            next_state = STATE_MERGED_VERIFYING if (cluster and workload_key) else STATE_MERGED
            kv_conn.execute(
                """
                UPDATE pr_deployments
                SET state = ?, merge_sha = ?, merged_at = ?, last_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_state, merge_sha, ts, ts, ts, row_id),
            )
            kv_conn.commit()
            just_merged_ids.add(row_id)
            stats["merged"] += 1
            detail = (
                f"PR #{pr_number} merged. Verifying deployment of {workload_key} on {cluster}."
                if next_state == STATE_MERGED_VERIFYING
                else f"PR #{pr_number} merged."
            )
            emit_session_message(
                session_id,
                format_lifecycle_message(
                    state=STATE_MERGED,
                    pr_number=int(pr_number),
                    pr_url=pr_url,
                    merge_sha=merge_sha,
                    cluster=cluster,
                    detail=detail,
                ),
            )
        elif state == FORGE_STATE_CLOSED:
            kv_conn.execute(
                "UPDATE pr_deployments SET state = ?, last_checked_at = ?, updated_at = ? WHERE id = ?",
                (STATE_CLOSED_UNMERGED, ts, ts, row_id),
            )
            kv_conn.commit()
            stats["closed"] += 1
            emit_session_message(
                session_id,
                format_lifecycle_message(
                    state=STATE_CLOSED_UNMERGED,
                    pr_number=int(pr_number),
                    pr_url=pr_url,
                    cluster=cluster,
                    detail=f"PR #{pr_number} was closed without merging.",
                ),
            )
        else:
            kv_conn.execute(
                "UPDATE pr_deployments SET last_checked_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, row_id),
            )
            kv_conn.commit()

    # Phase 2: verify merged PRs (excluding PRs that just merged in Phase 1 of this tick)
    timeout_seconds = _verify_timeout_seconds()
    verifying_rows = kv_conn.execute(
        """
        SELECT id, session_id, repo, pr_number, pr_url, cluster, workload_key,
               merge_sha, merged_at, consecutive_healthy
        FROM pr_deployments
        WHERE state = ?
        ORDER BY merged_at ASC, id ASC
        """,
        (STATE_MERGED_VERIFYING,),
    ).fetchall()

    for (
        row_id,
        session_id,
        repo,
        pr_number,
        pr_url,
        cluster,
        workload_key,
        merge_sha,
        merged_at,
        consecutive_healthy,
    ) in verifying_rows:
        if row_id in just_merged_ids:
            continue
        if now_fn() - started >= MAX_TICK_SECONDS:
            break
        ts = now_fn()
        elapsed = ts - float(merged_at or ts)
        try:
            verdict = verify_cluster(
                cluster,
                workload_key,
                merge_sha,
                repo=repo,
                merged_at=float(merged_at or 0.0),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("pr_deploy_watch: cluster verify failed for %s: %r", cluster, exc)
            verdict = {"healthy": False, "fatal": False, "detail": str(exc)[:MAX_DETAIL_CHARS]}

        new_warnings = has_new_warnings_since(kv_conn, cluster, workload_key, float(merged_at or ts))
        detail = str(verdict.get("detail") or "").strip()
        synced_or_rolled = bool(verdict.get("reconciler_synced")) or bool(
            verdict.get("post_merge_rollout")
        )

        if verdict.get("fatal") or (elapsed >= timeout_seconds and not verdict.get("healthy")):
            reason = detail or (
                f"deployment did not reach healthy state within "
                f"{int(timeout_seconds // SECONDS_PER_MINUTE)} minutes"
            )
            kv_conn.execute(
                """
                UPDATE pr_deployments
                SET state = ?, detail = ?, last_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (STATE_DEPLOY_FAILED, reason, ts, ts, row_id),
            )
            kv_conn.commit()
            stats["failed"] += 1
            emit_session_message(
                session_id,
                format_lifecycle_message(
                    state=STATE_DEPLOY_FAILED,
                    pr_number=int(pr_number),
                    pr_url=pr_url,
                    merge_sha=merge_sha,
                    cluster=cluster,
                    detail=f"Post-merge verification failed for {workload_key} on {cluster}: {reason}",
                ),
            )
            continue

        if verdict.get("healthy") and synced_or_rolled and not new_warnings:
            streak = int(consecutive_healthy or 0) + 1
            if streak >= HEALTHY_CHECKS_REQUIRED:
                kv_conn.execute(
                    """
                    UPDATE pr_deployments
                    SET state = ?, consecutive_healthy = ?, detail = ?,
                        last_checked_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (STATE_VERIFIED_DEPLOYED, streak, detail, ts, ts, row_id),
                )
                kv_conn.commit()
                stats["verified"] += 1
                emit_session_message(
                    session_id,
                    format_lifecycle_message(
                        state=STATE_VERIFIED_DEPLOYED,
                        pr_number=int(pr_number),
                        pr_url=pr_url,
                        merge_sha=merge_sha,
                        cluster=cluster,
                        detail=f"Deployment verified healthy for {workload_key} on {cluster}: {detail}",
                    ),
                )
            else:
                kv_conn.execute(
                    """
                    UPDATE pr_deployments
                    SET consecutive_healthy = ?, detail = ?, last_checked_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (streak, detail, ts, ts, row_id),
                )
                kv_conn.commit()
        else:
            kv_conn.execute(
                """
                UPDATE pr_deployments
                SET consecutive_healthy = 0, detail = ?, last_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (detail, ts, ts, row_id),
            )
            kv_conn.commit()

    return stats


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    kv_path = os.environ.get("SESSION_KV_DB_PATH", DEFAULT_SESSION_KV_DB_PATH)
    board_path = os.environ.get("HERMES_KANBAN_DB", DEFAULT_KANBAN_DB_PATH)
    state_path = os.environ.get("HERMES_STATE_DB", DEFAULT_STATE_DB_PATH)

    Path(kv_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(kv_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    try:
        stats = run_tick(
            conn,
            board_db_path=board_path,
            emit_session_message=lambda sid, text: default_emit_session_message(
                sid, text, state_db_path=state_path
            ),
        )
        logger.info("pr_deploy_watch tick complete: %s", json.dumps(stats, sort_keys=True))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""The post-merge check's steps over Session KV's ``post_merge_records`` (design gke-labs/kube-agents#5054).

Step 2, notice the merge: :func:`notice_merges` reads each waiting record's
pull request from the forge, one read per record per tick and at most
:func:`reads_per_tick` records (:data:`READS_PER_TICK` unless the install sets
:data:`READS_PER_TICK_ENV`), and writes what it found back to the row:

- merged: ``merged_at`` (the forge's close time, else now) and ``merge_commit``,
  the commit the merge became (the forge's ``mergeCommit``). The later steps
  ask the GitOps tool whether that commit is live.
- closed without a merge: ``closed_at``. It is read again for
  :data:`CLOSED_GRACE`, since closing and reopening is how some teams re-run
  CI: a reopen clears ``closed_at`` and a later merge is noticed. Past the
  grace the record ends, with no outcome and nothing said: a fix someone
  declined is not a failed fix.
- still open, or a read that failed: ``merge_checked_at`` only, which moves
  the record to the back of the queue so every waiting record is read in turn.

A record waits while it has no outcome, no ``merged_at`` and no ``closed_at``
older than the grace. It reads the forge per record rather than sharing the
pull-request sweep, whose list is not exposed to other callers; at the MVP's
scale (a handful of fixes, :data:`READS_PER_TICK` reads a tick) that costs
little. No model is involved, and nothing here posts: the reporter (a later
step) decides what to say, under ``KUBEAGENTS_POST_MERGE_CHECK``. Nothing
schedules it yet; ``post_merge_check.py notice`` is one tick.

Steps 3 and 4, wait until applied and watch health (``post_merge_check.py
health``, one tick, also unscheduled): :func:`watch_health` reads each merged
record's cluster through the shell sandbox. The GitOps reconcilers that deliver the repository into the
record's namespace are read against the merge commit (``reconciler_sync``),
asking the broker (``revision-contains``) whether a later applied commit
contains it; with none, or when the broker cannot say, the object the fix adds
is observed directly. Once applied, the pods' restart counts are the baseline,
and every run reads the workload again until :data:`HEALTH_SAMPLES` healthy
readings, the last past the window; any reading that is not healthy fails it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fix_recipes import probes

logger = logging.getLogger("post_merge_check")

RECORDS_TABLE = "post_merge_records"
#: The most records one tick reads, per step, unless :data:`READS_PER_TICK_ENV`
#: says otherwise.
READS_PER_TICK = 20
#: The agent container's variable (``spec.deployment.env``) that sets the per-step
#: limit: a whole number from 1 to :data:`READS_PER_TICK_MAX`; anything else is the default.
READS_PER_TICK_ENV = "POST_MERGE_READS_PER_TICK"
#: The ceiling fits a run inside the five-minute tick the step is scheduled at: 25
#: forge reads at :data:`VIEW_TIMEOUT_SECONDS` each is under 4.5 minutes even when
#: every read times out.
READS_PER_TICK_MAX = 25
#: The forge read's ceiling, per record, on the agent pod's hop to the sandbox
#: (``forge.call``); a run with no sandbox reaches the broker without one.
VIEW_TIMEOUT_SECONDS = 10.0
#: How long a pull request closed without a merge is still read, for a reopen.
CLOSED_GRACE = timedelta(days=1)

STATE_MERGED = "merged"
STATE_CLOSED = "closed"
RISK_PENDING_KIND = "risk:pending"
CLASSIFY_RISK_VERB = "proposal-classify-risk"
CLASSIFY_TIMEOUT_MULTIPLIER = 3
QUALIFIED_CLUSTER_PARTS = 3
DEFAULT_NAMESPACE = "default"
# Broker `proposal-classify-risk` reason codes that represent transient git
# fetch / workspace / eventual-consistency faults rather than a permanent
# non-trackable verdict: keep the `risk:pending` row and retry next tick.
TRANSIENT_CLASSIFY_REASON_CODES = frozenset({
    "GIT_CLASSIFICATION_ERROR",
    "MERGED_PARENT_UNAVAILABLE",
    "HEAD_REVISION_UNAVAILABLE",
    "MERGE_BASE_UNAVAILABLE",
    "PROPOSAL_BRANCH_MOVED",
})

CANDIDATES_SQL = (
    f"SELECT url, repo, number, closed_at, merge_checked_at, opened_at FROM {RECORDS_TABLE} "
    "WHERE outcome IS NULL AND merged_at IS NULL"
)

#: Reads one pull request: ``view(repo_url, number)`` -> the forge's proposal dict.
View = Callable[[str, int], dict]
#: Classifies one merged pull request from broker-verified git state: ``classify_risk(repo, number, proposal)`` -> dict | None.
ClassifyRisk = Callable[[str, int, dict], "dict | None"]
#: Resolves a cluster short name or qualified name to ``(project, location)``.
ResolveCluster = Callable[[str], tuple[str, str]]


def _is_transient_risk_classification(classification: dict | None) -> bool:
    """Whether ``classification`` reflects a transient broker/git read fault that should be retried."""
    if not isinstance(classification, dict):
        return True
    if classification.get("supported") is True:
        return False
    reasons = classification.get("reasons") or []
    return any(
        isinstance(r, dict) and r.get("code") in TRANSIENT_CLASSIFY_REASON_CODES
        for r in reasons
    )


def forge_classify_risk(repo: str, number: int, proposal: dict) -> dict | None:
    """Broker-verified ``proposal-classify-risk`` for ``repo`` ``number``."""
    import forge

    answer = forge.call(
        CLASSIFY_RISK_VERB,
        {"number": number},
        repo,
        retry_transient=True,
        timeout_s=VIEW_TIMEOUT_SECONDS * CLASSIFY_TIMEOUT_MULTIPLIER,
    )
    return answer if isinstance(answer, dict) else None


def _resolve_cluster_coordinates(cluster: str) -> tuple[str, str]:
    """``(project, location)`` of ``cluster`` from Cluster Agent profiles, else ``("", "")``."""
    if not cluster:
        return "", ""
    try:
        import cluster_agent_profile
        import gitops_workspace
        import profile_scaffold
    except ImportError:
        return "", ""
    # The data root's profiles, not HERMES_HOME's: the cron ticker runs this
    # job with HERMES_HOME set to its own profile's home.
    profiles = profile_scaffold.profiles_base(Path(gitops_workspace.agent_home()))
    if not profiles.is_dir():
        return "", ""
    parts = cluster.split("/")
    if len(parts) == QUALIFIED_CLUSTER_PARTS and all(parts):
        want = {"project": parts[0], "location": parts[1], "cluster": parts[2]}
    elif len(parts) == 1:
        want = {"cluster": cluster}
    else:
        return "", ""
    found: set[tuple[str, str]] = set()
    for home in sorted(profiles.iterdir()):
        try:
            identity = cluster_agent_profile.read_cluster_identity(home)
        except Exception:  # noqa: BLE001
            continue
        if identity and all(identity.get(k) == v for k, v in want.items()):
            found.add((identity["project"], identity["location"]))
    return found.pop() if len(found) == 1 else ("", "")


def _extract_risk_record_fields(
    classification: dict | None,
    proposal: dict,
    resolve_cluster: ResolveCluster,
) -> dict[str, object] | None:
    """Derive post-merge record columns from broker-verified classification, or None if not trackable."""
    import automation_rules
    import automerge_edit

    if not isinstance(classification, dict):
        return None
    verdict = classification

    earnable = automation_rules.extract_earnable_reason_codes(verdict.get("reasons"))
    primary = automation_rules.primary_risk_reason_code(earnable)
    risk_level = str(verdict.get("risk_level") or "").strip().lower()
    supported = verdict.get("supported") is True
    effective = verdict.get("effective_changes") is True
    labels = proposal.get("labels") or []
    auto_merged = automation_rules.AUTOMERGE_LABEL in labels
    # Require supported + effective even when auto-merged so internal error codes
    # (e.g. MERGED_PR_NO_MERGE_COMMIT) can never be stored as `risk:<ERROR_CODE>`.
    eligible = bool(primary) and supported and effective and (
        risk_level in automation_rules.ALLOWABLE_RISK_LEVELS or auto_merged
    )
    if not eligible:
        return None

    resources = [r for r in (verdict.get("resources") or []) if isinstance(r, dict) and r.get("kind") and r.get("name")]
    chosen = next((r for r in resources if r.get("kind") in WORKLOAD_RESOURCES), resources[0] if resources else None)
    if chosen is None:
        return None

    # Derive the cluster from resource-bearing manifest paths so a PR touching
    # README.md or other docs alongside a cluster manifest still resolves.
    resource_paths = [str(r["file"]) for r in resources if isinstance(r.get("file"), str) and r["file"]]
    if resource_paths:
        cluster_paths = resource_paths
    else:
        files = verdict.get("files") or []
        cluster_paths = [
            str(item["path"])
            for item in files
            if isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and item["path"]
            and item.get("category") != "documentation"
        ]
    cluster = ""
    raw_cluster = verdict.get("cluster")
    if isinstance(raw_cluster, str) and raw_cluster.strip():
        cluster = raw_cluster.strip()
    elif cluster_paths:
        clusters = {automerge_edit.cluster_of(p) for p in cluster_paths}
        if len(clusters) == 1 and None not in clusters:
            cluster = next(iter(clusters)) or ""
    if not cluster:
        return None
    project, location = resolve_cluster(cluster)
    if not (project and location):
        return None

    namespace = str(chosen.get("namespace") or DEFAULT_NAMESPACE)
    obj = f"{chosen['kind']}/{chosen['name']}"

    # Populate `changed_paths` from the classifier's parsed `file` entries for the
    # chosen target so RootSync matching works even when an edit leaves metadata.name
    # on unchanged context lines; leave unset to fall back to diff matching if absent.
    target_paths = list(
        dict.fromkeys(
            str(r["file"])
            for r in resources
            if r.get("kind") == chosen["kind"]
            and r.get("name") == chosen["name"]
            and str(r.get("namespace") or DEFAULT_NAMESPACE) == namespace
            and isinstance(r.get("file"), str)
            and r["file"]
        )
    )

    updates: dict[str, object] = {
        "kind": f"{automation_rules.RISK_KIND_PREFIX}{primary}",
        "risk_level": risk_level or None,
        "reason_codes": json.dumps(earnable),
        "cluster": cluster,
        "project": project,
        "location": location,
        "namespace": namespace,
        "object": obj,
    }
    if target_paths:
        updates["changed_paths"] = json.dumps(target_paths)
    env = verdict.get("environment")
    if isinstance(env, str) and env.strip():
        updates["environment"] = env.strip().lower()
    return updates


def forge_view(repo: str, number: int) -> dict:
    """The forge's proposal for ``repo`` ``number``, through the broker (``forge.call``)."""
    import forge

    answer = forge.call(
        "proposal-view", {"number": number}, repo, retry_transient=True, timeout_s=VIEW_TIMEOUT_SECONDS
    )
    proposal = answer.get("proposal") if isinstance(answer, dict) else None
    if not isinstance(proposal, dict):
        raise TypeError("the forge answered without a proposal")
    return proposal


def _now_text(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def waiting(conn: sqlite3.Connection, now: datetime, limit: int = READS_PER_TICK) -> list[tuple[str, str, int]]:
    """``(url, repo, number)`` of the records to read this tick, least recently read first.

    A record closed within :data:`CLOSED_GRACE` still waits; one whose close
    time cannot be read is ended, as a close past the grace is.
    """
    picked = []
    for url, repo, number, closed_at, checked_at, opened_at in conn.execute(CANDIDATES_SQL):
        if closed_at is not None:
            closed = _parse_time(closed_at)
            if closed is None or now - closed > CLOSED_GRACE:
                continue
        if not repo or not isinstance(number, int):
            continue
        picked.append((checked_at is not None, checked_at or "", opened_at or "", url, repo, number))
    picked.sort()
    return [(url, repo, number) for _, _, _, url, repo, number in picked[:limit]]


def notice_merges(
    conn: sqlite3.Connection,
    view: View = forge_view,
    now: datetime | None = None,
    limit: int = READS_PER_TICK,
    *,
    classify_risk: ClassifyRisk = forge_classify_risk,
    resolve_cluster: ResolveCluster = _resolve_cluster_coordinates,
) -> dict[str, list[str]]:
    """Read each waiting record's pull request once and record a merge or a close.

    For pending risk-gated proposals (``kind == "risk:pending"``), a merge is
    classified from broker-verified ``proposal-classify-risk``, never from
    opener self-reports. Transient git fetch or workspace failures keep the
    ``risk:pending`` row for retry on the next tick.
    Returns the urls under ``merged``, ``closed``, ``open`` and ``failed``.
    One record's failed read is logged and does not stop the others.
    """
    now = now or datetime.now(timezone.utc)
    stamp = _now_text(now)
    seen: dict[str, list[str]] = {"merged": [], "closed": [], "open": [], "failed": []}
    candidates = waiting(conn, now, limit)
    kinds = (
        dict(
            conn.execute(
                f"SELECT url, kind FROM {RECORDS_TABLE} WHERE url IN ({','.join('?' for _ in candidates)})",
                [u for u, _, _ in candidates],
            ).fetchall()
        )
        if candidates
        else {}
    )
    for url, repo, number in candidates:
        try:
            proposal = view(repo, number)
            state = proposal.get("state")
        except Exception as exc:  # noqa: BLE001 — one unreadable pull request must not stop the tick
            logger.warning("post-merge check: could not read %s: %r", url, exc)
            state, proposal = None, {}
        if state == STATE_MERGED and kinds.get(url) == RISK_PENDING_KIND:
            try:
                classification = classify_risk(repo, number, proposal)
            except Exception as exc:  # noqa: BLE001 — transient broker fault retried next tick
                logger.warning("post-merge check: could not classify merged risk PR %s: %r", url, exc)
                classification = None
                state = None
            if state == STATE_MERGED and _is_transient_risk_classification(classification):
                logger.warning(
                    "post-merge check: transient risk classification fault for %s, retrying next tick: %r",
                    url,
                    (classification or {}).get("reasons") if isinstance(classification, dict) else classification,
                )
                state = None
            if state == STATE_MERGED:
                try:
                    risk_fields = _extract_risk_record_fields(classification, proposal, resolve_cluster)
                except Exception as exc:  # noqa: BLE001 — transient helper fault retried next tick
                    logger.warning("post-merge check: could not extract risk fields for %s: %r", url, exc)
                    risk_fields = None
                    state = None
            if state == STATE_MERGED:
                if risk_fields is None:
                    try:
                        with conn:
                            conn.execute(f"DELETE FROM {RECORDS_TABLE} WHERE url = ?", (url,))
                        seen["closed"].append(url)
                    except sqlite3.Error as exc:
                        logger.warning("post-merge check: could not drop non-risk record %s: %r", url, exc)
                        seen["failed"].append(url)
                    continue
                merge_commit = proposal.get("mergeCommit")
                risk_updates = {
                    **risk_fields,
                    "merged_at": str(proposal.get("closed") or stamp),
                    "merge_commit": merge_commit if isinstance(merge_commit, str) and merge_commit else None,
                    "closed_at": None,
                    "merge_checked_at": stamp,
                }
                try:
                    with conn:
                        conn.execute(
                            f"UPDATE {RECORDS_TABLE} SET {', '.join(f'{k} = ?' for k in risk_updates)} WHERE url = ?",
                            (*risk_updates.values(), url),
                        )
                    seen["merged"].append(url)
                except sqlite3.Error as exc:
                    logger.warning("post-merge check: could not record merged risk PR %s: %r", url, exc)
                    seen["failed"].append(url)
                continue
        if state == STATE_MERGED:
            merge_commit = proposal.get("mergeCommit")
            update = (
                "merged_at = ?, merge_commit = ?, closed_at = NULL",
                (str(proposal.get("closed") or stamp), merge_commit if isinstance(merge_commit, str) and merge_commit else None),
                "merged",
            )
        elif state == STATE_CLOSED:
            update = ("closed_at = COALESCE(closed_at, ?)", (str(proposal.get("closed") or stamp),), "closed")
        elif state is not None:
            # Open, or reopened after a close: it waits again.
            update = ("closed_at = NULL", (), "open")
        else:
            update = (None, (), "failed")
        sets, values, bucket = update
        try:
            with conn:
                conn.execute(
                    f"UPDATE {RECORDS_TABLE} SET {sets + ', ' if sets else ''}merge_checked_at = ? WHERE url = ?",
                    (*values, stamp, url),
                )
        except sqlite3.Error as exc:
            logger.warning("post-merge check: could not record what %s is: %r", url, exc)
            bucket = "failed"
        seen[bucket].append(url)
    return seen


# --------------------------------------------------------------------------
# Steps 3 and 4: wait until applied, then the health window
# --------------------------------------------------------------------------

#: The health window after the GitOps tool applies the merge, per kind of fix
#: (design gke-labs/kube-agents#5054, "Settings per fix").
HEALTH_WINDOW = {"no-pdb": timedelta(minutes=5)}
#: However short a kind's window, the workload must stay healthy at least this
#: long after the GitOps tool reported the fix applied: Argo CD can read synced
#: and healthy, then a pod fails a minute later.
HEALTHY_AFTER_SYNC = timedelta(seconds=60)
#: Healthy readings needed before a pass, each on its own run, the last one
#: after the window: one reading at the end would miss a pod that went red and
#: recovered inside the window. Nothing else spaces them; how far apart they
#: fall is the schedule's cadence.
HEALTH_SAMPLES = 2
#: How long past the window a record may go without a healthy reading (reads
#: failing, or a rollout or scale still under way) before it fails as not settled.
HEALTH_SETTLE_LIMIT = timedelta(minutes=30)
#: ``health_detail``'s prefix while the workload is still rolling out or scaling.
NOT_SETTLED = "not settled: "
#: ``health_detail``'s prefix while the window is being sampled.
SAMPLED = "healthy samples: "
HEALTH_PASSED = "passed"
HEALTH_FAILED = "failed"
OOM_KILLED = "OOMKilled"
#: The reconciler objects that can deliver a merge, as kubectl names them.
ARGO_APPLICATIONS = "applications.argoproj.io"
FLUX_KUSTOMIZATIONS = "kustomizations.kustomize.toolkit.fluxcd.io"
FLUX_HELM_RELEASES = "helmreleases.helm.toolkit.fluxcd.io"
FLUX_GIT_REPOSITORIES = "gitrepositories.source.toolkit.fluxcd.io"
FLUX_GIT_SOURCE_KIND = "GitRepository"
FLUX_HELM_RELEASE_KIND = "HelmRelease"
#: Counted only when its source is the fix's repository and its dir holds a changed file.
CONFIGSYNC_ROOTSYNCS = "rootsyncs.configsync.gke.io"
CONFIGSYNC_REPOSYNCS = "reposyncs.configsync.gke.io"
#: The lists one tick reads per cluster.
RECONCILER_RESOURCES = (
    ARGO_APPLICATIONS,
    FLUX_KUSTOMIZATIONS,
    FLUX_HELM_RELEASES,
    FLUX_GIT_REPOSITORIES,
    CONFIGSYNC_ROOTSYNCS,
    CONFIGSYNC_REPOSYNCS,
)
#: An Argo CD Application deploys to the cluster it runs on when its
#: destination names this server or this name (or none).
ARGO_IN_CLUSTER = ({"", "https://kubernetes.default.svc"}, {"", "in-cluster"})
#: kubectl's answers for a resource type the cluster does not serve, an object that is gone, and denied RBAC.
NOT_SERVED = "doesn't have a resource type"
NOT_FOUND = "NotFound"
FORBIDDEN = "Forbidden"
KUBECTL_REQUEST_TIMEOUT_SECONDS = 20
KUBECTL_HOP_TIMEOUT_SECONDS = 45
#: The workload kinds a disruption-budget fix covers.
WORKLOAD_RESOURCES = {"Deployment": "deployments.apps", "StatefulSet": "statefulsets.apps"}
#: ``sync_state``'s reading for a fix observed directly.
OBSERVED = "observed"

#: Merged records the step has not judged, least recently read first.
HEALTH_SQL = (
    f"SELECT url, repo, number, kind, project, location, cluster, namespace, object, budget, merge_commit, applied_at, "
    f"health_baseline, health_detail, changed_paths FROM {RECORDS_TABLE} WHERE outcome IS NULL "
    "AND merged_at IS NOT NULL AND merge_commit IS NOT NULL AND health_result IS NULL "
    "ORDER BY health_checked_at IS NOT NULL, health_checked_at, merged_at LIMIT ?"
)
HEALTH_COLUMNS = ("url", "repo", "number", "kind", "project", "location", "cluster", "namespace", "object",
                  "budget", "merge_commit", "applied_at", "health_baseline", "health_detail", "changed_paths")


class ClusterReadError(RuntimeError):
    """A cluster read that did not answer."""


class ScopeRefused(Exception):
    """The install's declared scope leaves the record's cluster out, or cannot say: nothing is read."""


#: ``post_merge_scope.UNKNOWN_PREFIX``, repeated so this module does not import it.
SCOPE_UNKNOWN_PREFIX = "unknown: "


class _Judged(Exception):
    """A record :func:`watch_health` reached a result for before reading the workload; ``bucket`` is where it goes."""

    def __init__(self, bucket: str):
        super().__init__(bucket)
        self.bucket = bucket


class WorkloadGone(ClusterReadError):
    """The workload the fix is for no longer exists, or cannot be judged."""


#: Reads one cluster: ``kubectl_json(record, argv)`` -> the parsed ``-o json`` answer,
#: ``{"items": []}`` for a resource type the cluster does not serve. Raises
#: :class:`WorkloadGone` for an object kubectl reports NotFound.
KubectlJson = Callable[[dict, list], dict]
#: ``contains(repo, ancestor, revision)`` -> whether ``revision`` contains ``ancestor``; None when unknown.
Contains = Callable[[str, str, str], "bool | None"]


def forge_contains(repo: str, ancestor: str, revision: str) -> bool | None:
    """The broker's ``revision-contains`` answer; None when it cannot say."""
    try:
        import forge

        answer = forge.call(
            "revision-contains", {"ancestor": ancestor, "revision": revision}, repo,
            retry_transient=True, timeout_s=VIEW_TIMEOUT_SECONDS * 3,
        )
    except Exception as exc:  # noqa: BLE001 — unknown ancestry reads as unconfirmed
        logger.warning("post-merge check: could not ask whether %s contains %s: %r", revision, ancestor, exc)
        return None
    contains = answer.get("contains") if isinstance(answer, dict) else None
    return contains if isinstance(contains, bool) else None


#: ``paths(repo, number)`` -> the files the pull request changed; None when unknown.
Paths = Callable[[str, int, "str | None"], "list[str] | None"] | None
DIFF_GIT_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
DIFF_RENAME_RE = re.compile(r"^rename (?:from|to) (.+)$")
DIFF_PATH_RE = re.compile(r'^(?:\+\+\+|---) (?:"([ab]/(?:[^"\\]|\\.)*)"|([ab]/.*?))\t?$')


#: How a forge adapter says the diff it returned is not the whole change (GitLab's fallback).
DIFF_CUT_RE = re.compile(r"^# diff (?:may be )?cut short", re.MULTILINE)
C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
C_QUOTED_RE = re.compile(r"\\([0-7]{3}|.)")


def _unquote(text: str) -> str:
    """git's C-quoted path body as text: each escape is one byte (or its own text when it names none),
    and everything else, raw UTF-8 included, is kept as it is."""
    out = bytearray()
    position = 0
    for match in C_QUOTED_RE.finditer(text):
        out += text[position:match.start()].encode("utf-8")
        code = match.group(1)
        value = int(code, 8) if len(code) == 3 else C_ESCAPES.get(code)
        out += bytes([value]) if value is not None and value <= 0xFF else match.group(0).encode("utf-8")
        position = match.end()
    out += text[position:].encode("utf-8")
    return out.decode("utf-8", "replace")


def _names(text: str, name: str) -> bool:
    """Whether ``text`` holds ``name`` as a whole word (``checkout`` in ``app: checkout`` or ``checkout-pdb``)."""
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text) is not None


def diff_paths(diff: str, name: str | None = None) -> list[str]:
    """The files a unified diff changes, old and new names both, in order of appearance.

    With ``name``, only the files whose section of the diff (its paths or its
    changed lines) holds ``name`` as a whole word: the files that carry the
    workload, so a reconciler that delivers some other file of the same pull
    request is not taken to deliver the fix.

    Only a file's header is read (from ``diff --git`` to its first ``@@``), so
    a content line that happens to start ``--- a/`` is not taken for a path:
    its ``---``/``+++`` names (C-quoted ones unquoted), a rename's names, and
    the ``diff --git`` names when they hold no space, which covers a binary
    file or a forge's collapsed entry with no ``---``/``+++`` lines.
    """
    found: list[str] = []
    section: list[str] = []
    mentioned = name is None
    in_header = False

    def add(path: str) -> None:
        if path and path not in section:
            section.append(path)

    def close() -> None:
        if mentioned or any(_names(path, name) for path in section):
            found.extend(path for path in section if path not in found)
        section.clear()

    # Split on "\n" alone, as git does: splitlines() also breaks on a bare "\r" or U+2028
    # inside a changed line, which could start a header that is not one.
    for line in (raw.removesuffix("\r") for raw in diff.split("\n")):
        if line.startswith("diff --git "):
            close()
            mentioned = name is None
            in_header = True
            simple = DIFF_GIT_RE.match(line)
            if simple:
                add(simple.group(1))
                add(simple.group(2))
            continue
        if line.startswith("@@"):
            in_header = False
            continue
        if not in_header:
            if not mentioned and line[:1] in "+-" and _names(line[1:], name):
                mentioned = True
            continue
        match = DIFF_PATH_RE.match(line)
        if match:
            add((_unquote(match.group(1)) if match.group(1) is not None else match.group(2))[2:])
            continue
        renamed = DIFF_RENAME_RE.match(line)
        if renamed:
            renamed_to = renamed.group(1)
            add(_unquote(renamed_to[1:-1]) if renamed_to.startswith('"') and renamed_to.endswith('"') else renamed_to)
    close()
    return found


def forge_paths(repo: str, number: int, name: str | None = None) -> list[str] | None:
    """The files pull request ``number`` changed that name ``name`` (:func:`diff_paths`), from the
    forge's diff; None when it cannot say or no file names it."""
    try:
        import forge

        answer = forge.call(
            "proposal-view", {"number": number, "diff": True}, repo, retry_transient=True,
            timeout_s=VIEW_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — unknown paths read as unknown, never as none
        logger.warning("post-merge check: could not read the files of %s#%s: %r", repo, number, exc)
        return None
    diff = answer.get("diff") if isinstance(answer, dict) else None
    if not isinstance(diff, str) or DIFF_CUT_RE.search(diff):
        # A cut diff lists only some of the files, and kept as the whole list it would
        # narrow the match to the reconcilers of those files for good.
        return None
    try:
        return diff_paths(diff, name) or None
    except ValueError as exc:  # an escape no path decodes (\\400): unknown, never a crash
        logger.warning("post-merge check: could not read the files of %s#%s: %r", repo, number, exc)
        return None


def _dir_key(value: object) -> str:
    """A repository directory as a prefix, its empty and ``.`` segments dropped (``/./a//b/.`` is ``a/b``);
    ``""`` is the root."""
    return "/".join(part for part in str(value or "").strip().split("/") if part not in ("", "."))


def _holds(directory: object, paths: list[str]) -> bool:
    """Whether any of ``paths`` lies in ``directory`` (the root holds every path)."""
    prefix = _dir_key(directory)
    return not prefix or any(path == prefix or path.startswith(prefix + "/") for path in paths)


def _git_repositories(lists: dict[str, dict]) -> dict[tuple[object, object], dict]:
    return {
        ((r.get("metadata") or {}).get("namespace"), (r.get("metadata") or {}).get("name")): r
        for r in lists.get(FLUX_GIT_REPOSITORIES, {}).get("items", [])
    }


def _argo_is_git_source(source: dict) -> bool:
    """Whether an Argo CD ApplicationSource is a Git repository (not a Helm chart or OCI source)."""
    repo_url = str(source.get("repoURL") or "").strip()
    if not repo_url or repo_url.lower().startswith("oci://") or str(source.get("chart") or "").strip():
        return False
    return True


def _argo_source_paths(source: dict, all_sources: list[dict]) -> list[object]:
    """Paths in ``source``'s repository that this Argo CD Application consumes.

    Covers ``source.path`` and, for a multi-source ``ref`` source (such as a Git
    values repository referenced via ``$values/clusters/prod/values.yaml``), any
    ``$<ref>/...`` entries in sibling sources' ``helm.valueFiles`` or
    ``helm.fileParameters``. Falls back to ``[""]`` (repository root) when
    neither names a path.
    """
    found: list[object] = []
    if str(source.get("path") or "").strip():
        found.append(source["path"])
    ref = str(source.get("ref") or "").strip()
    if ref:
        prefix = f"${ref}/"
        for other in all_sources:
            helm = other.get("helm") if isinstance(other, dict) else None
            if not isinstance(helm, dict):
                continue
            value_files = helm.get("valueFiles")
            if isinstance(value_files, list):
                for value_file in value_files:
                    if isinstance(value_file, str) and value_file.startswith(prefix):
                        found.append(value_file[len(prefix):])
            file_params = helm.get("fileParameters")
            if isinstance(file_params, list):
                for param in file_params:
                    path = param.get("path") if isinstance(param, dict) else None
                    if isinstance(path, str) and path.startswith(prefix):
                        found.append(path[len(prefix):])
    return found or [""]


def reconcilers_for(repo: str, namespace: str, lists: dict[str, dict],
                    paths: list[str] | Callable[[], list[str] | None] | None = None) -> list[dict]:
    """The reconciler objects on this cluster that deliver the fix in ``repo`` to ``namespace``.

    An Argo CD Application (standalone or ``ApplicationSet``-generated) counts
    when one of its Git sources is ``repo`` (excluding non-Git Helm chart and
    OCI sources), it deploys to this cluster and its destination namespace is
    ``namespace``; a Flux Kustomization when its GitRepository is ``repo`` and
    its ``targetNamespace`` is ``namespace``; a Flux HelmRelease when its
    GitRepository is ``repo`` and its ``targetNamespace`` (or its own
    namespace) is ``namespace``; a Config Sync RepoSync in ``namespace`` with
    ``repo`` as its source. With ``paths`` (the files the fix changed), those
    whose path (the Argo source's ``path`` or ``$<ref>/...`` Helm
    ``valueFiles`` / ``fileParameters``, the Kustomization's ``path``, the
    HelmRelease's ``spec.chart.spec.chart``, the RepoSync's ``dir``) holds one
    of them are preferred; when none does, all of them still count, since a
    kustomization can reach files outside its own directory. So a path narrows
    the match and never empties it.
    The cost: a match that reaches a changed file only through a ``../base``
    is dropped when another match holds it directly, so the record can read
    applied once that one has synced.

    A Config Sync RootSync names no namespace: it counts when its source is a
    git ``repo`` and its ``dir`` holds one of ``paths``, which ``watch_health``
    narrows to the files that name the record's workload, so a RootSync that
    delivers some other file of the pull request never counts. Without ``paths`` no
    RootSync counts, and with nothing else delivering the fix it is observed
    directly. ``lists`` maps the resource names above to their ``kubectl get
    -A -o json`` answers. ``paths`` may be a function, called only when they
    can change the answer (a RootSync of ``repo``, or more than one namespace
    match), so a fix delivered by one Application costs no diff read.
    """
    import clean_merges
    import reconciler_sync

    repo_key = clean_merges.repo_key
    key = repo_key(repo)
    if not key:
        return []
    scoped: list[tuple[dict, list[object]]] = []
    helm_scoped: list[tuple[dict, list[object]]] = []
    for app in lists.get(ARGO_APPLICATIONS, {}).get("items", []):
        spec = app.get("spec") or {}
        destination = spec.get("destination") or {}
        if (str(destination.get("server") or "").rstrip("/") not in ARGO_IN_CLUSTER[0]
                or str(destination.get("name") or "") not in ARGO_IN_CLUSTER[1]):
            continue
        raw_sources = spec.get("sources") if isinstance(spec.get("sources"), list) and spec.get("sources") else (
            [spec["source"]] if isinstance(spec.get("source"), dict) else []
        )
        sources = [source for source in raw_sources if isinstance(source, dict)]
        matching = [source for source in sources if _argo_is_git_source(source) and repo_key(source.get("repoURL")) == key]
        if destination.get("namespace") == namespace and matching:
            dirs = [path for source in matching for path in _argo_source_paths(source, sources)]
            scoped.append((app, dirs))
    repositories = _git_repositories(lists)
    for kustomization in lists.get(FLUX_KUSTOMIZATIONS, {}).get("items", []):
        meta, spec = kustomization.get("metadata") or {}, kustomization.get("spec") or {}
        ref = spec.get("sourceRef") or {}
        source = repositories.get((ref.get("namespace") or meta.get("namespace"), ref.get("name")))
        if (ref.get("kind") == FLUX_GIT_SOURCE_KIND and source and spec.get("targetNamespace") == namespace
                and repo_key((source.get("spec") or {}).get("url")) == key):
            scoped.append((kustomization, [spec.get("path")]))
    for release in lists.get(FLUX_HELM_RELEASES, {}).get("items", []):
        meta = release.get("metadata") or {}
        spec = release.get("spec") or {}
        if spec.get("kubeConfig"):
            continue
        ref, chart_path = reconciler_sync.flux_helm_source_ref(release)
        source = repositories.get((ref.get("namespace") or meta.get("namespace"), ref.get("name")))
        target_ns = spec.get("targetNamespace") or meta.get("namespace")
        if (ref.get("kind") == FLUX_GIT_SOURCE_KIND and source and target_ns == namespace
                and repo_key((source.get("spec") or {}).get("url")) == key):
            helm_scoped.append((release, [chart_path]))
    for sync in lists.get(CONFIGSYNC_REPOSYNCS, {}).get("items", []):
        git = (sync.get("spec") or {}).get("git") or {}
        if (sync.get("metadata") or {}).get("namespace") == namespace and repo_key(git.get("repo")) == key:
            scoped.append((sync, [git.get("dir")]))
    # When another reconciler (e.g. Flux Kustomization) already matches this
    # namespace and repo, include a HelmRelease only when changed paths lie
    # inside its chart directory — otherwise an unrelated ChartVersion
    # HelmRelease would hold combined_sync pending/unknown.
    roots = [
        sync for sync in lists.get(CONFIGSYNC_ROOTSYNCS, {}).get("items", [])
        if str((sync.get("spec") or {}).get("sourceType") or "git") == "git"
        and repo_key(((sync.get("spec") or {}).get("git") or {}).get("repo")) == key
    ]
    if callable(paths):
        paths = paths() if roots or len(scoped) + len(helm_scoped) > 1 else None
    if paths:
        within_other = [obj for obj, directories in scoped if any(_holds(d, paths) for d in directories)]
        within_helm = [obj for obj, directories in helm_scoped if any(_holds(d, paths) for d in directories)]
        if within_other or within_helm:
            found = within_other + within_helm
        else:
            found = [obj for obj, _ in scoped] if scoped else [obj for obj, _ in helm_scoped]
        found = found + [
            sync for sync in roots if _holds(((sync.get("spec") or {}).get("git") or {}).get("dir"), paths)
        ]
    else:
        found = [obj for obj, _ in scoped] if scoped else [obj for obj, _ in helm_scoped]
    return found


def combined_sync(
    objects: list[dict],
    merge_commit: str,
    contains: Callable[[str, str], bool | None] | None = None,
    sources: dict[tuple[object, object], dict] | None = None,
    repo: str | None = None,
) -> tuple[str, str]:
    """``(state, detail)`` over the reconcilers that deliver the fix: applied only when every one is."""
    import reconciler_sync

    if not objects:
        return reconciler_sync.UNKNOWN, "no reconciler delivers the fix"
    readings = []
    for obj in objects:
        source = None
        if sources is not None and isinstance(obj, dict) and obj.get("kind") == FLUX_HELM_RELEASE_KIND:
            meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            ref, _ = reconciler_sync.flux_helm_source_ref(obj)
            if ref.get("kind") == FLUX_GIT_SOURCE_KIND:
                source = sources.get((ref.get("namespace") or meta.get("namespace"), ref.get("name")))
        try:
            readings.append(reconciler_sync.read_sync(obj, merge_commit, contains, source=source, repo=repo))
        except (TypeError, ValueError) as exc:
            readings.append(reconciler_sync.SyncReading(reconciler_sync.UNKNOWN, "", "", str(exc)))
    for state in (reconciler_sync.ERROR, reconciler_sync.UNKNOWN, reconciler_sync.UNCONFIRMED, reconciler_sync.PENDING):
        for reading in readings:
            if reading.state == state:
                return state, reading.detail
    return reconciler_sync.APPLIED, readings[0].detail


SELECTOR_OPERATORS = {"In": "in", "NotIn": "notin"}


def label_selector(selector: dict) -> str:
    """A Kubernetes LabelSelector as kubectl's ``-l`` text, ``matchExpressions`` included."""
    parts = [f"{key}={value}" for key, value in sorted((selector.get("matchLabels") or {}).items())]
    for expression in selector.get("matchExpressions") or []:
        key, operator, values = expression.get("key"), expression.get("operator"), expression.get("values") or []
        if operator in SELECTOR_OPERATORS:
            parts.append(f"{key} {SELECTOR_OPERATORS[operator]} ({','.join(values)})")
        elif operator == "Exists":
            parts.append(str(key))
        elif operator == "DoesNotExist":
            parts.append(f"!{key}")
        else:
            raise WorkloadGone(f"the selector operator {operator!r} is not one the health window reads")
    return ",".join(parts)


def selects(selector: dict, labels: dict) -> bool:
    """Whether a LabelSelector matches ``labels`` (a pod template's)."""
    if any(labels.get(key) != value for key, value in (selector.get("matchLabels") or {}).items()):
        return False
    for expression in selector.get("matchExpressions") or []:
        key, operator, values = expression.get("key"), expression.get("operator"), expression.get("values") or []
        if (operator == "In" and labels.get(key) not in values) or (operator == "NotIn" and labels.get(key) in values) \
                or (operator == "Exists" and key not in labels) or (operator == "DoesNotExist" and key in labels):
            return False
    return bool(selector.get("matchLabels") or selector.get("matchExpressions"))


def restart_baseline(pods: dict) -> dict[str, int]:
    """``{"<pod uid>/<container>": restartCount}`` for every container of every pod, sidecars and init containers included."""
    out = {}
    for pod in pods.get("items", []):
        uid = (pod.get("metadata") or {}).get("uid") or (pod.get("metadata") or {}).get("name") or ""
        for status in _container_statuses(pod):
            out[f"{uid}/{status.get('name')}"] = int(status.get("restartCount") or 0)
    return out


def _container_statuses(pod: dict) -> list[dict]:
    """Every container's status: the app containers, and the init containers, where a native sidecar reports."""
    status = pod.get("status") or {}
    return list(status.get("containerStatuses") or []) + list(status.get("initContainerStatuses") or [])


def _rolled_out(workload: dict) -> bool:
    """Whether the controller has finished changing the pod set: the spec is observed, every pod is at the
    current template or revision, and the count matches the spec. Readiness is not part of it; the pods are
    judged one by one (:func:`judge_health`), so a pod that goes NotReady is red rather than "rolling out"."""
    spec, status, meta = workload.get("spec") or {}, workload.get("status") or {}, workload.get("metadata") or {}
    replicas = int(spec.get("replicas", 1) or 0)
    if int(status.get("observedGeneration") or 0) < int(meta.get("generation") or 0):
        return False
    if int(status.get("replicas", replicas) or 0) != replicas:
        return False
    if workload.get("kind") == "StatefulSet":
        return not (status.get("updateRevision") and status.get("currentRevision") != status.get("updateRevision"))
    return int(status.get("updatedReplicas") or 0) == replicas


#: Pod phases the workload's controller no longer counts (its active-pod filter): an evicted pod, or one a
#: Spot or node shutdown ended, stays listed until garbage collection but can never be Ready again.
ENDED_PHASES = ("Failed", "Succeeded")


def _owned_pods(workload: dict, pods: dict) -> list[dict]:
    # A pod being deleted (a drain, a scale-down), or one that has ended, is no longer the workload's to judge.
    return [pod for pod in pods.get("items", [])
            if _owned_by(pod, workload) and not (pod.get("metadata") or {}).get("deletionTimestamp")
            and (pod.get("status") or {}).get("phase") not in ENDED_PHASES]


def _is_ready(pod: dict) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in (pod.get("status") or {}).get("conditions") or [])


def _owned_by(pod: dict, workload: dict) -> bool:
    """Whether ``pod`` belongs to ``workload``: directly (a StatefulSet) or through a ReplicaSet named after it."""
    name = (workload.get("metadata") or {}).get("name") or ""
    for owner in (pod.get("metadata") or {}).get("ownerReferences") or []:
        if owner.get("kind") == workload.get("kind") and owner.get("name") == name:
            return True
        template_hash = ((pod.get("metadata") or {}).get("labels") or {}).get("pod-template-hash")
        if owner.get("kind") == "ReplicaSet" and template_hash and owner.get("name") == f"{name}-{template_hash}":
            return True
    return False


def _healthy_samples(detail: object) -> int:
    """How many healthy readings ``health_detail`` records so far; 0 after a failed read reset it."""
    text = str(detail or "")
    if not text.startswith(SAMPLED):
        return 0
    count = text[len(SAMPLED):].split(",", 1)[0]
    return int(count) if count.isdigit() else 0


#: :func:`assess_health`'s verdicts for one reading.
HEALTHY, UNSETTLED, RED = "healthy", "unsettled", "red"


#: ``health_baseline`` keys with this prefix hold the restart counts of a pod that was not Ready at the
#: apply: its restarts from before the apply are not counted, but it is not a known pod, so it may still
#: be starting (NotReady) without failing the window.
STARTING_PREFIX = "~"


def _known_pods(baseline: dict[str, int]) -> set[str]:
    """The pods the baseline holds as Ready: there at the apply, or seen Ready on a later reading."""
    return {key.split("/", 1)[0] for key in baseline if not key.startswith(STARTING_PREFIX)}


def _restarts_before(baseline: dict[str, int], key: str) -> int:
    """A container's restart count at the apply (or when it joined), whether its pod was Ready then or not."""
    return max(baseline.get(key, 0), baseline.get(STARTING_PREFIX + key, 0))


def assess_health(workload: dict, pods: dict, baseline: dict[str, int], since: datetime) -> tuple[str, str]:
    """``(verdict, detail)`` for one reading: :data:`RED`, :data:`UNSETTLED` or :data:`HEALTHY`.

    Red comes first, so nothing settling can hide it: a known pod (in the
    baseline) that is not Ready, or any container, sidecars and init
    containers included, that restarted past the baseline or was OOMKilled
    since ``since``. Then unsettled: a rollout or scale under way, or a pod not
    yet known that is still starting (not Ready, nothing restarted). Healthy
    needs every owned pod Ready.
    """
    items = _owned_pods(workload, pods)
    known = _known_pods(baseline)
    for pod in items:
        meta = pod.get("metadata") or {}
        name = meta.get("name") or ""
        if (meta.get("uid") or name) in known and not _is_ready(pod):
            return RED, f"pod {name} is not Ready"
        for container in _container_statuses(pod):
            key = f"{meta.get('uid') or name}/{container.get('name')}"
            if int(container.get("restartCount") or 0) > _restarts_before(baseline, key):
                return RED, f"container {container.get('name')} in pod {name} restarted"
            for current, state in ((False, container.get("lastState") or {}), (True, container.get("state") or {})):
                ended = state.get("terminated") or {}
                finished = _parse_time(ended.get("finishedAt"))
                # A past termination with no time cannot be placed after the apply; a current one is red now.
                if ended.get("reason") == OOM_KILLED and (current if finished is None else finished >= since):
                    return RED, f"container {container.get('name')} in pod {name} was OOMKilled"
    if not _rolled_out(workload):
        return UNSETTLED, "the rollout is not complete"
    for pod in items:
        if not _is_ready(pod):
            return UNSETTLED, f"pod {(pod.get('metadata') or {}).get('name') or ''} is starting"
    if not items:
        if int(((workload.get("spec") or {}).get("replicas", 1)) or 0) == 0:
            # Scaled to zero, by a person or a scaler: no pods is the state asked for.
            return HEALTHY, "scaled to zero replicas"
        return RED, "no pods belong to the workload"
    return HEALTHY, "rolled out, every pod Ready, no restarts"


def judge_health(workload: dict, pods: dict, baseline: dict[str, int], since: datetime) -> tuple[bool, str]:
    """``(passed, detail)``: :func:`assess_health` as a pass or not; unsettled is not a pass."""
    verdict, detail = assess_health(workload, pods, baseline, since)
    return verdict == HEALTHY, detail


def _join_baseline(baseline: dict[str, int], workload: dict, pods: dict) -> dict[str, int]:
    """``baseline`` plus every owned pod now Ready that it did not hold, at its current restart counts: once
    seen Ready, a pod that came after the apply is judged like one that was there (NotReady is red)."""
    known = _known_pods(baseline)
    joined = dict(baseline)
    for pod in _owned_pods(workload, pods):
        meta = pod.get("metadata") or {}
        if (meta.get("uid") or meta.get("name")) not in known and _is_ready(pod):
            joined.update(restart_baseline({"items": [pod]}))
    return joined


def _read_workload(kubectl_json: KubectlJson, record: dict) -> tuple[dict, dict]:
    kind, _, name = str(record["object"]).partition("/")
    resource = WORKLOAD_RESOURCES.get(kind)
    if resource is None or not name:
        raise WorkloadGone(f"{record['object']} is not a workload the health window reads")
    namespace = record["namespace"] or "default"
    workload = kubectl_json(record, ["get", resource, name, "-n", namespace, "-o", "json"])
    selector = label_selector((workload.get("spec") or {}).get("selector") or {})
    if not selector:
        raise WorkloadGone(f"{record['object']} has an empty selector")
    pods = kubectl_json(record, ["get", "pods", "-n", namespace, "-l", selector, "-o", "json"])
    return workload, pods


def _recipe(record: dict):
    """The registry's recipe for the record's kind, or None."""
    from fix_recipes import registry

    return registry.recipe(record["kind"] or "")


def _names_workload(record: dict) -> bool:
    return str(record["object"] or "").partition("/")[0] in WORKLOAD_RESOURCES


def _holds_health_window(record: dict) -> bool:
    """Whether ``watch_health`` holds a pod-health window for ``record``.

    Risk-gated records hold a health window when they target a Deployment or
    StatefulSet; non-workload risk changes pass once reconciler sync confirms apply.
    """
    import automation_rules

    if automation_rules.is_risk_kind(record["kind"] or ""):
        return _names_workload(record)
    return probes.holds_health_window(_recipe(record))


def observed_directly(kubectl_json: KubectlJson, record: dict, workload: dict | None) -> tuple[bool, str]:
    """Whether the fix is on the cluster, by the recipe's ``applied`` probe (``fix_recipes/probes.py``):
    for ``no-pdb``, a PodDisruptionBudget selecting the workload (design: "the driver observes the object
    directly")."""
    return probes.applied(_recipe(record), kubectl_json, record, workload, selects)
def cluster_coordinates(record: dict) -> tuple[str, str, str]:
    """``(project, name, location)`` for ``gcloud``: the fleet audit names a cluster
    ``<project>/<location>/<name>``, so a qualified ``cluster`` gives the bare name, and its parts
    fill a ``project`` or ``location`` the record left empty."""
    cluster = str(record.get("cluster") or "")
    project, location = record.get("project") or "", record.get("location") or ""
    parts = cluster.split("/")
    if len(parts) == 3 and all(parts):
        project, location, cluster = project or parts[0], location or parts[1], parts[2]
    return project, cluster, location


class SandboxKubectl:
    """``kubectl ... -o json`` in the shell sandbox, against the record's cluster.

    The agent pod carries no kubectl (``sandbox_exec``). Credentials are the
    stall watch's per-cluster kubeconfig in the hermes-owned directory, fetched
    once per cluster per run.
    """

    def __init__(self, kubeconfigs: dict[tuple[str, str, str], str] | None = None) -> None:
        # Shareable with post_merge_scope.sandbox_recheck, so a cluster's credentials are fetched once per run.
        self.kubeconfigs: dict[tuple[str, str, str], str] = {} if kubeconfigs is None else kubeconfigs

    def __call__(self, record: dict, argv: list) -> dict:
        import stall_watch

        key = cluster_coordinates(record)
        if key not in self.kubeconfigs:
            self.kubeconfigs[key] = stall_watch.fetch_credentials(*key)
        done = stall_watch.run_sandbox(
            ["kubectl", *argv, f"--request-timeout={KUBECTL_REQUEST_TIMEOUT_SECONDS}s"],
            timeout=KUBECTL_HOP_TIMEOUT_SECONDS,
            kubeconfig=self.kubeconfigs[key],
        )
        if done.returncode != 0:
            stderr = done.stderr or ""
            if NOT_SERVED in stderr:
                return {"items": []}
            if NOT_FOUND in stderr and "-A" in argv:
                return {"items": []}  # a list that 404s is a kind this cluster no longer serves, not a gone workload
            if NOT_FOUND in stderr:
                raise WorkloadGone(stall_watch.stderr_excerpt(stderr))
            raise ClusterReadError(stall_watch.stderr_excerpt(stderr))
        return json.loads(done.stdout or "{}")


def _list_reconciler(kubectl_json: KubectlJson, record: dict, resource: str) -> dict:
    try:
        return kubectl_json(record, ["get", resource, "-A", "-o", "json", "--chunk-size=500"])
    except ClusterReadError as exc:
        if resource == FLUX_HELM_RELEASES and FORBIDDEN in str(exc):
            logger.info("post-merge check: skipping %s (RBAC denied): %s", resource, exc)
            return {"items": []}
        raise


def watch_health(
    conn: sqlite3.Connection,
    kubectl_json: KubectlJson | None = None,
    now: datetime | None = None,
    limit: int = READS_PER_TICK,
    contains: Contains = forge_contains,
    paths: Paths = None,
    scope_refusal: Callable[[dict], str | None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> dict[str, list[str]]:
    """Steps 3 and 4 for each merged record: wait for the apply, then hold the health window.

    ``stop()`` true (the cron run's time budget, ``post_merge_outcome.RUN_BUDGET``)
    starts no further record: the rest wait for the next run, least recently read
    first as always, and the count of them goes under ``not_reached``.

    ``scope_refusal(record)`` (``post_merge_scope.scope_refusal_for``) names
    why the install's declared scope leaves the record's cluster out, or None.
    A refused record is not read at all, only stamped, and is returned under
    ``out_of_scope``, or under ``scope_unknown`` when the scope cannot say
    (``post_merge_scope.UNKNOWN_PREFIX``, also used when judging it failed).

    Not yet applied: read the reconcilers on the record's cluster that deliver
    its repository into its namespace (:func:`reconcilers_for`) against the
    merge commit, asking the broker whether a later applied commit contains it
    (``contains``); with none, observe the fix's object directly
    (:func:`observed_directly`). The reading goes in ``sync_state``. Applied:
    ``applied_at`` and the pods' restart counts (``health_baseline``). Each
    later run: read the workload (:func:`judge_health`); not healthy fails it
    at once, a rollout or scale under way waits with the count reset, and :data:`HEALTH_SAMPLES` healthy readings with the last past the
    window (:data:`HEALTH_WINDOW`, at least :data:`HEALTHY_AFTER_SYNC`) pass
    it, into ``health_result`` and ``health_detail``. A workload that is gone or cannot be judged fails
    with the reason; any other read failure is kept in ``health_detail`` (or
    ``sync_state`` before the apply), resets the count and is retried, until
    :data:`HEALTH_SETTLE_LIMIT` past the window, when a run's own reading that is not healthy fails it. Every read stamps
    ``health_checked_at``, which orders the next tick, so no record starves the
    rest. Everything lives on the row, so a restart loses nothing. ``paths``
    (default :func:`forge_paths`) reads the files the pull request changed,
    only when :func:`reconcilers_for` needs them; a list is kept in
    ``changed_paths`` and never read again, and an unknown one is said in
    ``sync_state`` and read again next tick. Returns urls under ``applied``,
    ``waiting``, ``passed``, ``failed``, ``unreadable``, ``out_of_scope`` and
    ``scope_unknown``.
    """
    paths = paths or forge_paths
    import reconciler_sync

    kubectl_json = kubectl_json or SandboxKubectl()
    now = now or datetime.now(timezone.utc)
    stamp = _now_text(now)
    seen: dict[str, list[str]] = {
        "applied": [], "waiting": [], "passed": [], "failed": [], "unreadable": [], "out_of_scope": [],
        "scope_unknown": [],
    }
    # A cluster's reconciler lists, or the error reading them, so a failed read is not repeated per record.
    lists_by_cluster: dict[tuple, dict | Exception] = {}
    answers: dict[tuple, bool | None] = {}
    reads = 0
    # Every candidate, since a refused record costs no read: only records that are read count
    # toward ``limit``, so refused ones never hold a tick's slots, however many there are.
    for values in conn.execute(HEALTH_SQL, (-1,)).fetchall():
        if reads >= limit:
            break
        if stop is not None and stop():
            seen["not_reached"] = seen.get("not_reached", []) + [values[0]]
            continue
        record = dict(zip(HEALTH_COLUMNS, values))
        url = record["url"]
        updates: dict[str, object] = {"health_checked_at": stamp}
        refused = None
        if scope_refusal is not None and all(cluster_coordinates(record)) and record["object"]:
            try:
                refused = scope_refusal(record)
            except Exception as exc:  # noqa: BLE001 — a record whose scope cannot be judged is not read
                logger.warning("post-merge check: could not judge the scope of %s: %r", url, exc)
                refused = f"{SCOPE_UNKNOWN_PREFIX}the scope could not be judged: {exc!r}"
        try:
            if refused:
                raise ScopeRefused(refused)
            cluster = cluster_coordinates(record)
            if not (all(cluster) and record["object"]):
                raise ClusterReadError("the record names no cluster or workload to read")
            reads += 1
            if record["applied_at"] is None:
                if cluster not in lists_by_cluster:
                    try:
                        lists_by_cluster[cluster] = {
                            resource: _list_reconciler(kubectl_json, record, resource)
                            for resource in RECONCILER_RESOURCES
                        }
                    except Exception as exc:
                        lists_by_cluster[cluster] = exc
                lists = lists_by_cluster[cluster]
                if isinstance(lists, Exception):
                    raise lists

                def asked(ancestor: str, revision: str, repo: str = record["repo"]) -> bool | None:
                    if (repo, ancestor, revision) not in answers:
                        answers[(repo, ancestor, revision)] = contains(repo, ancestor, revision)
                    return answers[(repo, ancestor, revision)]

                unknown: list[bool] = []

                def changed(record: dict = record, updates: dict = updates, unknown: list = unknown) -> list[str] | None:
                    # A merged pull request's files never change: read them once and keep them on the row.
                    if record["changed_paths"]:
                        return json.loads(record["changed_paths"])
                    workload_name = str(record["object"] or "").rpartition("/")[2]
                    found = paths(record["repo"], record["number"], workload_name) if workload_name else None
                    if found:
                        updates["changed_paths"] = json.dumps(found)
                    else:
                        unknown.append(True)
                    return found

                objects = reconcilers_for(record["repo"], record["namespace"] or "default", lists, changed)
                watched = _holds_health_window(record)
                # A kind with no health window reads a workload only when the record names one, for
                # an ``object_present`` probe that matches on its selector.
                if watched or _names_workload(record):
                    workload, pods = _read_workload(kubectl_json, record)
                else:
                    workload, pods = None, {"items": []}
                if objects:
                    state, detail = combined_sync(
                        objects, record["merge_commit"], asked, sources=_git_repositories(lists), repo=record["repo"]
                    )
                    applied = state == reconciler_sync.APPLIED
                    if state == reconciler_sync.UNCONFIRMED:
                        # The broker could not say whether the applied commit contains the merge (an
                        # abbreviated or SHA-256 merge commit, a fetch it refused): look for the fix itself.
                        applied, direct = observed_directly(kubectl_json, record, workload)
                        if applied:
                            state, detail = OBSERVED, f"the reconcilers' commit could not be confirmed; {direct}"
                else:
                    applied, direct = observed_directly(kubectl_json, record, workload)
                    state = OBSERVED if applied else reconciler_sync.PENDING
                    detail = f"no reconciler targets {record['namespace'] or 'default'}; {direct}"
                if unknown:
                    detail = f"the workload's files unknown: no RootSync counts and no path narrows the match; {detail}"
                updates["sync_state"] = f"{state}: {detail}"[:500]
                if applied:
                    updates["applied_at"] = stamp
                    # Ready pods as known pods, as _join_baseline adds later ones: a pod still starting at the
                    # apply (a scale-up, a drain) is waited for rather than judged NotReady on the next reading.
                    # Its restart counts are kept too, under STARTING_PREFIX, so a restart from before the
                    # apply never reads as one after it.
                    owned = _owned_pods(workload, pods) if watched else []
                    baseline = restart_baseline({"items": [pod for pod in owned if _is_ready(pod)]})
                    starting = restart_baseline({"items": [pod for pod in owned if not _is_ready(pod)]})
                    baseline.update({STARTING_PREFIX + key: count for key, count in starting.items()})
                    updates["health_baseline"] = json.dumps(baseline, sort_keys=True)
                    bucket = "applied"
                else:
                    bucket = "waiting"
            else:
                applied_at = _parse_time(record["applied_at"])
                if applied_at is None:
                    raise WorkloadGone("the apply time is unreadable")
                if not _holds_health_window(record):
                    # ``health: none`` recipe or non-workload risk change: applied is the whole check.
                    detail = (
                        f"no workload health window: {record['object']} is not a Deployment or StatefulSet"
                        if not _recipe(record)
                        else f"no health window: {record['kind']} declares health: none"
                    )
                    updates.update(health_result=HEALTH_PASSED, health_at=stamp, health_detail=detail)
                    raise _Judged("passed")
                window = max(HEALTH_WINDOW.get(record["kind"] or "", max(HEALTH_WINDOW.values())), HEALTHY_AFTER_SYNC)
                last = record["health_detail"]
                # The limit is weighed after this tick's reading, never on the last one alone: a record that
                # read healthy before one failed read is read again rather than ended unread.
                past_limit = now - applied_at >= window + HEALTH_SETTLE_LIMIT
                limit_text = f"not healthy {int((window + HEALTH_SETTLE_LIMIT).total_seconds() // 60)} minutes after the apply"
                try:
                    workload, pods = _read_workload(kubectl_json, record)
                except WorkloadGone:
                    raise
                except Exception as exc:
                    if past_limit:
                        raise WorkloadGone(f"{limit_text}; this read failed: {exc!r}; before it: {last}") from exc
                    raise
                try:
                    baseline = json.loads(record["health_baseline"] or "{}")
                except ValueError:
                    baseline = None
                if not isinstance(baseline, dict) or not all(isinstance(v, int) for v in baseline.values()):
                    raise WorkloadGone("the restart baseline is unreadable")
                verdict, detail = assess_health(workload, pods, baseline, applied_at)
                samples = _healthy_samples(last) + 1
                if verdict != RED:
                    joined = _join_baseline(baseline, workload, pods)
                    if joined != baseline:
                        updates["health_baseline"] = json.dumps(joined, sort_keys=True)
                if verdict == UNSETTLED and past_limit:
                    raise WorkloadGone(f"{limit_text}; last: {NOT_SETTLED}{detail}")
                if verdict == UNSETTLED:
                    # A rollout or scale under way (an HPA, someone else's change) is not settled yet, not red;
                    # it resets the count, and HEALTH_SETTLE_LIMIT ends a wait that never settles.
                    updates["health_detail"] = f"{NOT_SETTLED}{detail}"
                    bucket = "waiting"
                elif verdict == RED:
                    # Any red reading after the apply fails the window, even one that would recover.
                    updates.update(health_result=HEALTH_FAILED, health_detail=detail, health_at=stamp)
                    bucket = "failed"
                elif now - applied_at >= window and samples >= HEALTH_SAMPLES:
                    updates.update(health_result=HEALTH_PASSED, health_detail=f"{detail} ({samples} readings)",
                                   health_at=stamp)
                    bucket = "passed"
                else:
                    updates["health_detail"] = f"{SAMPLED}{samples}, last {stamp}"
                    bucket = "waiting"
        except _Judged as judged:
            bucket = judged.bucket
        except ScopeRefused as exc:
            # Not read; the reason goes on the row, and the stamp moves it to the back of the queue.
            unknown = str(exc).startswith(SCOPE_UNKNOWN_PREFIX)
            bucket = "scope_unknown" if unknown else "out_of_scope"
            reason = str(exc)[len(SCOPE_UNKNOWN_PREFIX):] if unknown else str(exc)
            updates["sync_state"] = f"{'scope unknown' if unknown else 'out of scope'}: {reason}"[:500]
        except WorkloadGone as exc:
            logger.warning("post-merge check: %s cannot be judged: %s", url, exc)
            updates.update(health_result=HEALTH_FAILED, health_detail=f"cannot judge: {exc}"[:500], health_at=stamp)
            bucket = "failed"
        except Exception as exc:  # noqa: BLE001 — one unreadable cluster must not stop the tick
            logger.warning("post-merge check: could not read the cluster for %s: %r", url, exc)
            updates["sync_state" if record["applied_at"] is None else "health_detail"] = f"unreadable: {exc}"[:500]
            bucket = "unreadable"
        try:
            with conn:
                conn.execute(
                    f"UPDATE {RECORDS_TABLE} SET {', '.join(f'{key} = ?' for key in updates)} WHERE url = ?",
                    (*updates.values(), url),
                )
        except sqlite3.Error as exc:
            # Nothing was written, so the tick reports what the row still says: not read.
            logger.warning("post-merge check: could not record the health step for %s: %r", url, exc)
            bucket = "unreadable"
        seen[bucket].append(url)
    return seen


#: Session KV's database, as ``session_kv_server.py`` reads the same variable.
SESSION_KV_DB_ENV = "SESSION_KV_DB_PATH"
SESSION_KV_DB_DEFAULT = "/var/lib/kube-agents/session/session_kv.db"
SWITCH = "POST_MERGE_CHECK"


def reads_per_tick() -> int:
    """:data:`READS_PER_TICK_ENV` as a whole number from 1 to :data:`READS_PER_TICK_MAX`, else :data:`READS_PER_TICK`."""
    raw = os.environ.get(READS_PER_TICK_ENV, "").strip()
    if not raw:
        return READS_PER_TICK
    # At most four digits before int(): Python refuses a digit string past
    # 4300 characters with a ValueError, and no valid value needs more than three.
    value = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 4 else 0
    if not 1 <= value <= READS_PER_TICK_MAX:
        logger.warning("post-merge check: %s=%r is not a whole number from 1 to %d; using %d",
                       READS_PER_TICK_ENV, raw, READS_PER_TICK_MAX, READS_PER_TICK)
        return READS_PER_TICK
    return value


#: The cron run's summary, in the agent's shipped logs (``script_log``).
LOG_FILE = "post_merge_check.log"


def main(argv: list[str] | None = None, view: View = forge_view, kubectl_json: KubectlJson | None = None,
         **tick_overrides) -> int:
    """With no arguments, the ``post-merge-check`` cron job: one ``post_merge_outcome.tick``, printing
    nothing to stdout. The summary goes to ``logs/post_merge_check.log``. A run in which any record or
    step errored prints one line on stdout naming them, which chat posts, and still exits 0, since the
    scheduler's own line for a non-zero exit says the check did not run; a failure already reported in
    the last day (``post_merge_outcome.failures_to_report``) is not said again. A clean run prints
    nothing and the scheduler relays nothing. A run that cannot start (an unreadable database) raises. ``notice``, ``health`` and ``report``
    run one step by hand (``report`` in the switch's mode, through ``post_merge_report``) and print
    what it saw as JSON.

    Reads nothing while the install's ``KUBEAGENTS_POST_MERGE_CHECK`` is ``off``.

    ``report`` is one tick of the report step (``post_merge_report``), in the switch's mode.
    """
    import sys
    from contextlib import closing

    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["notice"], ["health"], ["report"]):
        print("usage: post_merge_check.py [notice|health|report]", file=sys.stderr)
        return 2
    import kubeagents_switches

    mode = kubeagents_switches.switch(SWITCH)
    if mode == kubeagents_switches.OFF:
        if argv:
            print(json.dumps({"switch": kubeagents_switches.OFF}))
        return 0
    path = os.environ.get(SESSION_KV_DB_ENV) or SESSION_KV_DB_DEFAULT
    with closing(sqlite3.connect(path, timeout=5.0)) as conn:
        if argv == ["notice"]:
            print(json.dumps(notice_merges(conn, view, limit=reads_per_tick())))
        elif argv == ["health"]:
            import post_merge_scope

            try:
                refusal = post_merge_scope.scope_refusal_for(post_merge_scope.install_scope())
            except Exception as exc:  # noqa: BLE001 — an unknown scope reads no cluster
                print(json.dumps({"scope": "unreadable", "error": str(exc)[:300]}))
                return 1
            print(json.dumps(watch_health(conn, kubectl_json, limit=reads_per_tick(), scope_refusal=refusal)))
        elif argv == ["report"]:
            import post_merge_report

            print(json.dumps(post_merge_report.report_outcomes(conn, mode, limit=reads_per_tick())))
        else:
            import post_merge_outcome

            seen = post_merge_outcome.tick(conn, mode, view=view, kubectl_json=kubectl_json, **tick_overrides)
            summary = f"post-merge check ({mode}): {json.dumps(seen)}"
            early = post_merge_outcome.stopped_early(seen)
            try:
                import script_log

                script_log.append(LOG_FILE, [summary] + ([early] if early else []))
            except Exception as exc:  # noqa: BLE001 — the log is best effort
                print(f"post-merge check: could not write {LOG_FILE}: {exc!r}", file=sys.stderr)
            failures = post_merge_outcome.failures_to_report(post_merge_outcome.errored(seen),
                                                             datetime.now(timezone.utc))
            if failures:
                # One line on stdout, which chat posts, and exit 0: a non-zero exit makes the scheduler post
                # that the check "didn't run" and will retry, where it did run and did the other records.
                print(f"I checked merged fixes, but this failed: {'; '.join(failures)[:1500]}. "
                      "If it keeps failing, I'll say so again tomorrow.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

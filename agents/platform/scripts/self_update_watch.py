#!/usr/bin/env python3
"""self_update_watch.py - check for newer kube-agents releases and maintain one update PR.

Runs daily as a ``no_agent`` script on the Platform Agent's cron roster (and
can be triggered on demand via ``hermes cron run self-update-watch`` or invoked
directly with ``--force`` / ``--dry-run``).

The gateway container holds no ``kubectl`` or ``git`` binary, so this script
forwards one invocation of ``/opt/vcs/libexec/platform/self_update_worker.py``
into the paired shell sandbox through ``sandbox_exec.run`` and persists a small
ledger under ``<HERMES_HOME>/self-update/ledger.json``:

- ``etag`` for conditional ``If-None-Match`` lookups (cached only for
  ``up_to_date`` and ``not_modified`` results so pending releases are
  re-evaluated if mode or repository settings change);
- ``last_notified_version`` / ``last_pr_version`` / ``last_pr_url`` so repeat
  runs stay silent when nothing changed;
- ``declined_version`` so closing a PR unmerged suppresses reopening the same
  version until a newer release lands (or ``--force`` is passed);
- ``retry_after_until`` so a rate-limited run backs off quietly until reset;
- ``last_error_key`` so a persistent outage posts one chat line instead of one
  every run.

Stdout is the chat message (``deliver: "chat"``). A quiet tick prints nothing.
Exits 0 on every handled path so the cron scheduler does not substitute a
generic failure banner for the script's own message.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import credential_shapes  # noqa: E402
import release_broker  # noqa: E402
import sandbox_exec  # noqa: E402
import self_update_worker  # noqa: E402

HOME_OVERRIDE_ENV = "KUBE_AGENTS_AUTO_UPDATE_HOME"
HERMES_HOME_ENV = "HERMES_HOME"
DEFAULT_HERMES_HOME = "/opt/data/profiles/platform"
STATE_SUBDIR = "self-update"
LEDGER_FILENAME = "ledger.json"
NOTES_FILENAME = "latest-notes.md"
LOCK_FILENAME = "self-update.lock"
SANDBOX_WORKER_PATH = self_update_worker.SANDBOX_SELF_UPDATE_WORKER
SANDBOX_VCS_ROOT_ENV = "KUBE_AGENTS_VCS_ROOT"
# `sandbox_exec.run` logs in as `hermes` (uid 1001), while `/opt/data/scratch/vcs`
# is owned by the model's `agent` user (uid 1000). Keep self-update clones inside
# `hermes`'s own `0700` home directory.
SANDBOX_VCS_ROOT = "/home/hermes/.cache/kube-agents-self-update-vcs"
SANDBOX_TIMEOUT_SECONDS = 300
MAX_ERROR_CHARS = 240
MAX_ERROR_KEY_CHARS = 120
MAX_URL_CHARS = 512
ELLIPSIS = "..."
ELLIPSIS_LEN = len(ELLIPSIS)
LOCK_FILE_MODE = 0o600
STATE_FILE_MODE = 0o600
RELEASES_URL = "https://github.com/gke-labs/kube-agents/releases"
UPGRADE_DOC_URL = "https://kubeagents.dev/install/upgrade/"
ROLLBACK_DOC_URL = "https://kubeagents.dev/deploy/rollback/"
HTTPS_PREFIX = "https://"
_MENTION_RE = re.compile(r"<!(?:channel|here|everyone|subteam\^[^>|]+)>|<users/all>|@(?:channel|here|everyone)\b", re.IGNORECASE)
_TASK_LABELS = {
    "post-reconciler-synced": "GitOps reconciler sync",
    "post-version-live": "installed version rollout",
    "post-workloads-ready": "core pod readiness",
    "post-conditions-healthy": "PlatformAgent health conditions",
    "post-dev-override-cleared": "dev image tag override cleanup",
}
_NOTIFY_REASON_MAP: tuple[tuple[str, str], ...] = (
    ("mode is notify", "auto-update is set to notify-only"),
    ("write mode", "automated pull requests are disabled"),
    ("write_mode_none", "automated pull requests are disabled"),
    ("refused pull request write", "automated pull requests are disabled"),
    ("no managed gitops", "no GitOps repository is attached"),
    ("applicationset", "the deployment is managed by an ApplicationSet"),
    ("templated", "the manifest uses templating"),
    ("terraform", "the deployment is managed by Terraform"),
    ("multiple candidate", "multiple matching manifests were found"),
    ("ambiguous", "multiple matching manifests were found"),
    ("non-semver version", "the manifest uses a version range or non-SemVer pin"),
    ("non-scalar", "the manifest does not pin a plain version"),
    ("digest", "the Flux source is pinned by digest or version range"),
    ("semver", "the manifest uses a version range"),
    ("rootsync", "the Config Sync layout is not a chart pin"),
    ("reposync", "the Config Sync layout is not a chart pin"),
    ("config sync", "the Config Sync layout is not a chart pin"),
    ("non-bot", "the update branch has manual commits"),
    ("human", "the update branch has manual commits"),
)

WorkerRunner = Callable[[list[str]], dict[str, Any]]


def state_dir() -> Path:
    override = os.environ.get(HOME_OVERRIDE_ENV, "").strip()
    if override:
        return Path(override)
    hermes_home = os.environ.get(HERMES_HOME_ENV, "").strip() or DEFAULT_HERMES_HOME
    return Path(hermes_home) / STATE_SUBDIR


def load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise OSError(f"refusing to replace symlink {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, STATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_ledger(path: Path, ledger: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(ledger, indent=2, sort_keys=True) + "\n")


@contextlib.contextmanager
def _acquire_watch_lock(base_dir: Path) -> Iterator[bool]:
    lock_path = base_dir / LOCK_FILENAME
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, LOCK_FILE_MODE)
    except OSError:
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


def _iso_now(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if parsed == parsed else 0.0


def _sanitize_chat_text(text: Any, *, max_chars: int = MAX_ERROR_CHARS) -> str:
    cleaned = release_broker.sanitize_untrusted_line(str(text or ""))
    cleaned = _MENTION_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    if credential_shapes.find_credential_shape(cleaned) is not None:
        cleaned = "redacted detail (matched credential pattern)"
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - ELLIPSIS_LEN].rstrip() + ELLIPSIS
    return cleaned


def _safe_https_url(raw: Any, fallback: str = "") -> str:
    val = _sanitize_chat_text(raw, max_chars=MAX_URL_CHARS)
    if val.startswith(HTTPS_PREFIX) and not any(ch.isspace() for ch in val):
        return val
    return fallback


def _parse_worker_stdout(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    marker = self_update_worker.RESULT_SENTINEL
    lines = stdout.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip() == marker and idx + 1 < len(lines):
            candidate = lines[idx + 1].strip()
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                return {"status": self_update_worker.STATUS_ERROR, "error": "worker returned malformed status JSON"}
    raw_lines = [ln.strip() for ln in (stderr or stdout or "").splitlines() if ln.strip()]
    detail = _sanitize_chat_text(raw_lines[-1]) if raw_lines else (
        "worker finished without a status line" if returncode == 0 else "worker command did not complete"
    )
    return {"status": self_update_worker.STATUS_ERROR, "error": detail}


def _run_worker_in_sandbox(worker_args: list[str]) -> dict[str, Any]:
    try:
        use_sandbox = bool(sandbox_exec.sandbox_enabled())
    except (
        sandbox_exec.SandboxUnavailable,
        sandbox_exec.SandboxMisconfigured,
        OSError,
    ) as exc:
        return {
            "status": self_update_worker.STATUS_ERROR,
            "error": _sanitize_chat_text(f"sandbox configuration check failed ({type(exc).__name__})"),
        }
    if use_sandbox:
        cmd = ["python3", "-I", SANDBOX_WORKER_PATH, *worker_args]
        try:
            done = sandbox_exec.run(
                cmd,
                remote_env={SANDBOX_VCS_ROOT_ENV: SANDBOX_VCS_ROOT},
                timeout=SANDBOX_TIMEOUT_SECONDS,
            )
        except (
            sandbox_exec.SandboxUnavailable,
            sandbox_exec.SandboxMisconfigured,
            subprocess.TimeoutExpired,
            OSError,
        ) as exc:
            return {
                "status": self_update_worker.STATUS_ERROR,
                "error": _sanitize_chat_text(f"sandbox execution failed ({type(exc).__name__})"),
            }
        return _parse_worker_stdout(done.stdout or "", done.stderr or "", int(done.returncode))

    try:
        parsed_args = self_update_worker.parse_args(worker_args)
    except SystemExit:
        return {"status": self_update_worker.STATUS_ERROR, "error": "invalid self-update worker arguments"}
    tracked_pr: dict[str, Any] | None = None
    if parsed_args.tracked_pr_json:
        try:
            loaded = json.loads(parsed_args.tracked_pr_json)
            if isinstance(loaded, dict):
                tracked_pr = loaded
        except json.JSONDecodeError:
            tracked_pr = None
    try:
        return self_update_worker.run_worker(
            mode=parsed_args.mode,
            etag=parsed_args.etag,
            force=parsed_args.force,
            dry_run=parsed_args.dry_run,
            target_version=parsed_args.target_version,
            current_version=parsed_args.current_version,
            repo_override=parsed_args.repo,
            allow_dev=parsed_args.allow_dev,
            namespace=parsed_args.namespace,
            agent_name=parsed_args.agent_name,
            tracked_pr=tracked_pr,
            verify_only=parsed_args.verify_only,
            last_post_merge_state=parsed_args.last_post_merge_state,
            declined_version=parsed_args.declined_version,
        )
    except self_update_worker.WorkerError as exc:
        out: dict[str, Any] = {"status": self_update_worker.STATUS_ERROR, "error": _sanitize_chat_text(exc)}
        if exc.retry_after is not None:
            out["retry_after"] = release_broker.clamp_retry_after(exc.retry_after)
        return out
    except Exception as exc:  # noqa: BLE001 -- preserve exit-0 contract and error dedup
        return {"status": self_update_worker.STATUS_ERROR, "error": _sanitize_chat_text(f"unexpected error ({type(exc).__name__})")}


def _human_notify_reason(raw: Any) -> str:
    folded = _sanitize_chat_text(raw).casefold()
    for needle, label in _NOTIFY_REASON_MAP:
        if needle in folded:
            return label
    return "automatic pull requests are skipped for this setup"


def _human_error_message(result: dict[str, Any]) -> str:
    retry_after = result.get("retry_after")
    folded = _sanitize_chat_text(result.get("error")).casefold()
    if type(retry_after) is int and retry_after > 0:
        return f"Could not check for kube-agents updates right now because GitHub rate-limited the request; it can be retried after {retry_after}s, or view releases at {RELEASES_URL}."
    if "rate limit" in folded or "429" in folded:
        return f"Could not check for kube-agents updates right now due to rate limiting; view releases at {RELEASES_URL}."
    if "sandbox" in folded:
        return f"Could not run the kube-agents update check because the shell sandbox was unavailable; check {RELEASES_URL}."
    if "timed out" in folded or "timeout" in folded or "unavailable" in folded or "502" in folded or "503" in folded:
        return f"Could not reach the release check service for kube-agents; check {RELEASES_URL} or retry later."
    if "non-bot" in folded or "human" in folded:
        return f"Could not update the kube-agents pull request because its branch has manual commits; review the branch or check {RELEASES_URL}."
    if "stale branch" in folded:
        return f"Could not update the kube-agents pull request because an existing update branch could not be removed or reused; review the branch or check {RELEASES_URL}."
    return f"Could not check for kube-agents updates; inspect the release page at {RELEASES_URL} or run a manual check."


def format_chat_message(result: dict[str, Any], *, is_new_pr: bool = False) -> str:
    status = str(result.get("status") or "")
    current = _sanitize_chat_text(result.get("current_version"))
    target = _sanitize_chat_text(result.get("target_version"))
    cluster = _sanitize_chat_text(result.get("cluster"))
    where = f" on `{cluster}`" if cluster else ""
    pr_url = _safe_https_url(result.get("pr_url"))
    action = str(result.get("action") or "")

    if status == self_update_worker.STATUS_PR_OPENED or (status == self_update_worker.STATUS_PR_UPDATED and is_new_pr):
        if action == self_update_worker.ACTION_BOOTSTRAP:
            return (
                f"**kube-agents {target} is available; opened a GitOps adoption PR{where}.** "
                f"Installed version is {current}: {pr_url}"
            )
        return (
            f"**kube-agents {target} is available; opened an update PR{where}.** "
            f"Updating from {current}: {pr_url}"
        )

    if status == self_update_worker.STATUS_PR_UPDATED:
        return f"**Updated the open kube-agents PR{where} to {target}.** Updating from {current}: {pr_url}"

    if status == self_update_worker.STATUS_POST_MERGE_VERIFIED:
        return f"**Verified kube-agents {target}{where} after merge.** All post-merge checks passed: {pr_url}"

    if status == self_update_worker.STATUS_POST_MERGE_STALLED:
        tasks = [t for t in (result.get("tasks") or []) if isinstance(t, dict) and not t.get("checked")]
        labels = [_TASK_LABELS.get(str(t.get("id") or ""), "a rollout check") for t in tasks]
        summary = ", ".join(labels) if labels else "see the pull request"
        return (
            f"**Post-merge rollout for kube-agents {target}{where} needs attention.** "
            f"Waiting on {summary}: {pr_url} | Rollback guide: {ROLLBACK_DOC_URL}"
        )

    if status == self_update_worker.STATUS_NOTIFY_ONLY:
        links = result.get("links") if isinstance(result.get("links"), dict) else {}
        rel_url = _safe_https_url(links.get("release"), RELEASES_URL)
        reason = _human_notify_reason(result.get("reason"))
        return (
            f"**kube-agents {target} is available{where} (installed: {current}).** "
            f"No PR was opened ({reason}). Release notes: {rel_url} | Upgrade guide: {UPGRADE_DOC_URL}"
        )

    if status == self_update_worker.STATUS_ERROR:
        return _human_error_message(result)

    return ""


def _tracked_pr_from_ledger(ledger: dict[str, Any]) -> dict[str, Any] | None:
    if ledger.get("last_pr_verified") or ledger.get("last_pr_number") is None:
        return None
    return {
        "number": ledger.get("last_pr_number"),
        "url": ledger.get("last_pr_url") or "",
        "version": ledger.get("last_pr_version") or "",
        "repo": ledger.get("last_pr_repo") or "",
        "action": ledger.get("last_pr_action") or "",
        "reconciler": ledger.get("last_pr_reconciler") or "",
        "rel_path": ledger.get("last_pr_rel_path") or "",
        "had_dev_override": bool(ledger.get("last_pr_had_dev_override")),
    }


def _record_pr_fields(ledger: dict[str, Any], result: dict[str, Any], target: str, *, reset_verified: bool) -> None:
    if result.get("pr_url"):
        ledger["last_pr_url"] = str(result["pr_url"])
    if result.get("pr_number") is not None:
        ledger["last_pr_number"] = result["pr_number"]
    if target:
        ledger["last_pr_version"] = target
    for src_key, dst_key in (
        ("repository", "last_pr_repo"),
        ("action", "last_pr_action"),
        ("reconciler", "last_pr_reconciler"),
        ("rel_path", "last_pr_rel_path"),
    ):
        if result.get(src_key):
            ledger[dst_key] = str(result[src_key])
    if "had_dev_override" in result:
        ledger["last_pr_had_dev_override"] = bool(result["had_dev_override"])
    if reset_verified:
        ledger["last_pr_verified"] = False
        ledger.pop("last_post_merge_state", None)
        ledger.pop("declined_version", None)
        ledger.pop("declined_pr_number", None)


def _clear_tracked_pr(ledger: dict[str, Any]) -> None:
    for key in (
        "last_pr_number",
        "last_pr_url",
        "last_pr_version",
        "last_pr_repo",
        "last_pr_action",
        "last_pr_reconciler",
        "last_pr_rel_path",
        "last_pr_had_dev_override",
        "last_pr_verified",
        "last_post_merge_state",
    ):
        ledger.pop(key, None)


def _record_declined(ledger: dict[str, Any], result: dict[str, Any]) -> None:
    declined_ver = str(result.get("declined_version") or "").strip()
    if declined_ver and release_broker.parse_semver(declined_ver) is not None:
        ledger["declined_version"] = declined_ver
    declined_num = result.get("declined_pr_number")
    if type(declined_num) is int:
        ledger["declined_pr_number"] = declined_num


def run_watch(
    *,
    mode: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    target_version: str = "",
    current_version: str = "",
    repo: str = "",
    namespace: str = "",
    agent_name: str = "",
    allow_dev: bool = False,
    verify_only: bool = False,
    verify_pr: int | None = None,
    ledger_dir: Path | None = None,
    runner: WorkerRunner = _run_worker_in_sandbox,
    clock: Callable[[], float] = time.time,
) -> tuple[str, dict[str, Any]]:
    """Run one watch tick and return ``(chat_message_or_empty, result_dict)``."""
    resolved_mode = self_update_worker.normalize_mode(
        mode if mode is not None else os.environ.get(self_update_worker.MODE_ENV, self_update_worker.DEFAULT_MODE)
    )
    effective_verify_only = verify_only or verify_pr is not None
    if resolved_mode == self_update_worker.MODE_OFF and not effective_verify_only:
        return "", {"status": self_update_worker.STATUS_DISABLED}

    now = clock()
    base_dir = ledger_dir if ledger_dir is not None else state_dir()

    with _acquire_watch_lock(base_dir) as acquired:
        if not acquired and not dry_run:
            return "", {"status": self_update_worker.STATUS_NOT_MODIFIED, "reason": "another run is in progress"}

        ledger_path = base_dir / LEDGER_FILENAME
        ledger = load_ledger(ledger_path)

        tracked = _tracked_pr_from_ledger(ledger)
        ad_hoc_verify = verify_pr is not None and verify_pr != ledger.get("last_pr_number")
        if verify_pr is not None:
            if ad_hoc_verify:
                tracked = {
                    "number": verify_pr,
                    "version": target_version,
                    "repo": repo,
                }
            else:
                tracked = {
                    "number": verify_pr,
                    "version": target_version or str(ledger.get("last_pr_version") or ""),
                    "repo": repo or str(ledger.get("last_pr_repo") or ""),
                    "reconciler": str(ledger.get("last_pr_reconciler") or ""),
                    "had_dev_override": bool(ledger.get("last_pr_had_dev_override")),
                }

        retry_after_until = _safe_float(ledger.get("retry_after_until"))
        backing_off = not force and not dry_run and retry_after_until > now
        if backing_off:
            if not effective_verify_only and tracked is None:
                return "", {"status": self_update_worker.STATUS_NOT_MODIFIED, "reason": "backing off until retry_after"}
            # Post-merge verification reads only the user's forge and cluster,
            # so allow it during GitHub Releases backoff.
            effective_verify_only = True

        worker_args = [f"--mode={resolved_mode}"]
        saved_etag = str(ledger.get("etag") or "")
        if saved_etag and not force and not target_version and not effective_verify_only:
            try:
                release_broker._normalize_etag(saved_etag)
                worker_args.append(f"--etag={saved_etag}")
            except release_broker.ReleaseBrokerError:
                pass
        if force:
            worker_args.append("--force")
        if dry_run:
            worker_args.append("--dry-run")
        if target_version:
            worker_args.append(f"--target-version={target_version}")
        if current_version:
            worker_args.append(f"--current-version={current_version}")
        if repo:
            worker_args.append(f"--repo={repo}")
        resolved_ns = namespace.strip()
        if resolved_ns:
            worker_args.append(f"--namespace={resolved_ns}")
        resolved_agent = agent_name.strip()
        if resolved_agent:
            worker_args.append(f"--agent-name={resolved_agent}")
        if allow_dev:
            worker_args.append("--allow-dev")
        if tracked is not None and (not dry_run or effective_verify_only):
            worker_args.append(f"--tracked-pr-json={json.dumps(tracked, separators=(',', ':'))}")
        if effective_verify_only:
            worker_args.append("--verify-only")
        if ledger.get("last_post_merge_state") and not ad_hoc_verify:
            worker_args.append(f"--last-post-merge-state={ledger['last_post_merge_state']}")
        if ledger.get("declined_version") and not force:
            worker_args.append(f"--declined-version={ledger['declined_version']}")

        result = runner(worker_args)
        if dry_run:
            return json.dumps(result, indent=2, sort_keys=True), result

        status = str(result.get("status") or self_update_worker.STATUS_ERROR)
        if ad_hoc_verify:
            ad_hoc_msg = (
                format_chat_message(result)
                if status in (
                    self_update_worker.STATUS_POST_MERGE_VERIFIED,
                    self_update_worker.STATUS_POST_MERGE_STALLED,
                    self_update_worker.STATUS_ERROR,
                )
                else ""
            )
            return ad_hoc_msg, result

        ledger["last_checked_at"] = _iso_now(now)
        ledger["last_status"] = status

        is_latest_query = not target_version and not effective_verify_only and status != self_update_worker.STATUS_ERROR
        raw_etag = str(result.get("etag") or "")
        if is_latest_query:
            if status == self_update_worker.STATUS_NOT_MODIFIED:
                if raw_etag:
                    safe_etag = release_broker._safe_response_etag(raw_etag)
                    if safe_etag:
                        ledger["etag"] = safe_etag
            elif status == self_update_worker.STATUS_UP_TO_DATE:
                safe_etag = release_broker._safe_response_etag(raw_etag) if raw_etag else None
                if safe_etag:
                    ledger["etag"] = safe_etag
                else:
                    ledger.pop("etag", None)
            else:
                ledger.pop("etag", None)

        message = ""
        if status == self_update_worker.STATUS_ERROR:
            retry_after = result.get("retry_after")
            if type(retry_after) is int and retry_after > 0:
                ledger["retry_after_until"] = int(now) + release_broker.clamp_retry_after(retry_after)
            err_key = _sanitize_chat_text(result.get("error") or "unknown", max_chars=MAX_ERROR_KEY_CHARS)
            if force or ledger.get("last_error_key") != err_key:
                message = format_chat_message(result)
                ledger["last_error_key"] = err_key
        else:
            if not backing_off:
                ledger.pop("retry_after_until", None)
            ledger.pop("last_error_key", None)
            target = str(result.get("target_version") or "")
            if is_latest_query and target and status != self_update_worker.STATUS_NOT_MODIFIED:
                ledger["latest_version"] = target
            if result.get("markdown"):
                try:
                    _atomic_write_text(base_dir / NOTES_FILENAME, str(result["markdown"]))
                except OSError as exc:
                    print(f"warning: could not save {NOTES_FILENAME}: {exc}", file=sys.stderr)

            if result.get("tracked_pr_closed"):
                _clear_tracked_pr(ledger)
                _record_declined(ledger, result)
            elif result.get("tracked_pr_superseded"):
                ledger["last_pr_verified"] = True

            if status == self_update_worker.STATUS_PR_OPENED:
                _record_pr_fields(ledger, result, target, reset_verified=True)
                ledger["last_notified_version"] = target
                message = format_chat_message(result, is_new_pr=True)
            elif status == self_update_worker.STATUS_PR_UPDATED:
                prev_ver = str(ledger.get("last_pr_version") or "")
                _record_pr_fields(ledger, result, target, reset_verified=True)
                ledger["last_notified_version"] = target
                if force or prev_ver != target:
                    message = format_chat_message(result)
            elif status == self_update_worker.STATUS_PR_UNCHANGED:
                _record_pr_fields(ledger, result, target, reset_verified=False)
            elif status == self_update_worker.STATUS_POST_MERGE_VERIFIED:
                _record_pr_fields(ledger, result, target, reset_verified=False)
                pm_state = str(result.get("post_merge_state") or "")
                notified_key = str(ledger.get("last_notified_post_merge_state") or "")
                if not pm_state or (notified_key != pm_state and ledger.get("last_post_merge_state") != pm_state) or force:
                    message = format_chat_message(result)
                    if pm_state:
                        ledger["last_notified_post_merge_state"] = pm_state
                comment_saved = bool(result.get("comment_posted") or result.get("comment_present"))
                if comment_saved:
                    ledger["last_pr_verified"] = True
                    if pm_state:
                        ledger["last_post_merge_state"] = pm_state
            elif status == self_update_worker.STATUS_POST_MERGE_STALLED:
                _record_pr_fields(ledger, result, target, reset_verified=False)
                pm_state = str(result.get("post_merge_state") or "")
                notified_key = str(ledger.get("last_notified_post_merge_state") or "")
                if not pm_state or (notified_key != pm_state and ledger.get("last_post_merge_state") != pm_state) or force:
                    message = format_chat_message(result)
                    if pm_state:
                        ledger["last_notified_post_merge_state"] = pm_state
                if pm_state and (result.get("comment_posted") or result.get("comment_present")):
                    ledger["last_post_merge_state"] = pm_state
            elif status == self_update_worker.STATUS_POST_MERGE_PENDING:
                _record_pr_fields(ledger, result, target, reset_verified=False)
            elif status == self_update_worker.STATUS_PR_CLOSED:
                _clear_tracked_pr(ledger)
                _record_declined(ledger, result)
            elif status == self_update_worker.STATUS_NOTIFY_ONLY:
                if force or ledger.get("last_notified_version") != target:
                    message = format_chat_message(result)
                    ledger["last_notified_version"] = target

        try:
            save_ledger(ledger_path, ledger)
        except OSError as exc:
            print(f"warning: could not save ledger {ledger_path}: {exc}", file=sys.stderr)
        return message, result


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Daily self-update watch for kube-agents.")
    parser.add_argument("--mode", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target-version", default="")
    parser.add_argument("--current-version", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--namespace", default="")
    parser.add_argument("--agent-name", default="")
    parser.add_argument("--allow-dev", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--verify-pr", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    message, _ = run_watch(
        mode=args.mode,
        force=args.force,
        dry_run=args.dry_run,
        target_version=args.target_version,
        current_version=args.current_version,
        repo=args.repo,
        namespace=args.namespace,
        agent_name=args.agent_name,
        allow_dev=args.allow_dev,
        verify_only=args.verify_only,
        verify_pr=args.verify_pr,
    )
    if message:
        print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

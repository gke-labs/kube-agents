"""What a scheduled (cron) job's runs printed, read back from the run documents the scheduler saves.

The scheduler saves every run's document under the profile's home, ``cron/output/<job-id>/
<YYYY-MM-DD_HH-MM-SS>.md``, and logs ``Output saved to: …`` and ``Job '<id>': delivered to …`` in
the profile's ``logs/agent.log``. Both live on the agent pod's data volume; the shell sandbox,
where the agent's terminal and file tools run, does not carry them (``HERMES_RUNTIME`` in
``deploy/shared/sandbox_mirror.py``), so without this read the agent answered "what did that run
post" from a script's own log, which records failures only, and said the run printed nothing
(#7228). ``read_cron_runs`` is that read; the ``platform_control`` MCP child serves it as
``get_cron_runs``.

A run's status (completed, failed) is the execution ledger's word (``cronjob(action='runs')``), not
this module's: a failed run may write no document at all. This module says what a saved document
holds: ``printed`` with its text, or ``silent`` (the scheduler recognised the response as silence;
``chat_delivery_watch.is_silent_document`` is the one reading of that).

No environment is read here: the caller names the profile home, as for ``first_run_report``.
"""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from chat_delivery_watch import RESPONSE_HEADING, is_silent_document

# Where the scheduler keeps a profile's roster, run documents and log.
CRON_DIR = "cron"
OUTPUT_DIR = "output"
JOBS_FILE = "jobs.json"
OUTPUT_SUFFIX = ".md"
LOGS_DIR = "logs"
AGENT_LOGS = ("agent.log", "agent.log.1")
# A job id as the roster spells it: no separator, so it cannot name a path outside its own folder.
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# A run document's name is its run time; `on` is any leading part of one (a day, an hour, a minute).
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")
ON_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(_\d{2}(-\d{2}){0,2})?$")
STAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"
# A no_agent job's document: the header, a separator line, then the script's stdout. An agent
# job's document carries the whole prompt (skill text included) before its last `## Response`.
NO_AGENT_MARKER = "**Mode:** no_agent"
SEPARATOR_LINE = "---"
KIND_PRINTED = "printed"
KIND_SILENT = "silent"
# The roster fields an answer about a job needs.
JOB_FIELDS = (
    "name",
    "schedule",
    "deliver",
    "no_agent",
    "enabled",
    "last_run_at",
    "last_status",
    "last_error",
    "last_delivery_error",
)
SCHEDULE_DISPLAY_KEY = "display"
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
# When `on` matches nothing, the newest stamps the job does have, so the answer can name them.
RECENT_WHEN_NONE = 3
# A run's text is read by the model whole: a report past this is cut.
TEXT_MAX_CHARS = 16 * 1024
# The log lines about one run: within this of its stamp, at most this many, from the log's tail.
DELIVERY_WINDOW = timedelta(minutes=10)
DELIVERY_MAX_LINES = 5
LOG_TAIL_BYTES = 4 * 1024 * 1024
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
LOG_TIME_CHARS = len("2026-01-01 00:00:00")
DELIVERY_UNKNOWN = "unknown"


class InvalidArgument(ValueError):
    """An argument the read refuses before touching the disk."""


def response_text(document: str) -> str:
    """The part of a run document the run printed: a no_agent job's stdout, an agent job's response."""
    if NO_AGENT_MARKER in document:
        lines = document.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == SEPARATOR_LINE:
                return "\n".join(lines[i + 1 :]).strip()
        return ""
    if RESPONSE_HEADING in document:
        return document.rsplit(RESPONSE_HEADING, 1)[-1].strip()
    return document.strip()


def run_kind(document: str) -> str:
    """`silent` when the scheduler treated the run's response as silence, else `printed`."""
    return KIND_SILENT if is_silent_document(document) else KIND_PRINTED


def _job_entry(cron_dir: Path, job_id: str) -> dict | None:
    try:
        roster = json.loads((cron_dir / JOBS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        return None
    jobs = roster.get("jobs") if isinstance(roster, dict) else roster
    for job in jobs or []:
        if isinstance(job, dict) and job.get("id") == job_id:
            entry = {field: job.get(field) for field in JOB_FIELDS}
            schedule = entry.get("schedule")
            if isinstance(schedule, dict):
                entry["schedule"] = schedule.get(SCHEDULE_DISPLAY_KEY)
            return entry
    return None


def _stamps(output_dir: Path) -> list[str]:
    """The job's run stamps, newest first."""
    if not output_dir.is_dir():
        return []
    stamps = [p.stem for p in output_dir.iterdir() if p.is_file() and p.suffix == OUTPUT_SUFFIX and STAMP_RE.match(p.stem)]
    return sorted(stamps, reverse=True)


def _log_tail(path: Path) -> list[str]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - LOG_TAIL_BYTES))
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def _delivery_lines(logs_dir: Path, job_id: str, stamp: str) -> list[str] | str:
    """The log lines about the run: its saved document and what the scheduler did with it."""
    run_at = datetime.strptime(stamp, STAMP_FORMAT)
    job_marker = f"Job '{job_id}'"
    saved_marker = f"/{job_id}/{stamp}{OUTPUT_SUFFIX}"
    found: list[tuple[datetime, str]] = []
    for name in AGENT_LOGS:
        for line in _log_tail(logs_dir / name):
            if job_marker not in line and saved_marker not in line:
                continue
            try:
                logged_at = datetime.strptime(line[:LOG_TIME_CHARS], LOG_TIME_FORMAT)
            except ValueError:
                continue
            if abs(logged_at - run_at) <= DELIVERY_WINDOW:
                found.append((logged_at, line.strip()))
    if not found:
        return DELIVERY_UNKNOWN
    found.sort(key=lambda item: item[0])
    return [line for _, line in found[:DELIVERY_MAX_LINES]]


def read_cron_runs(home: Path, job_id: str, on: str = "", limit: int = DEFAULT_LIMIT) -> dict:
    """What `job_id`'s runs printed: its roster entry, its run stamps, and the newest run matching `on`.

    `home` is the profile's home (the platform profile's, for the governance roster). `on` is a
    leading part of a run stamp (`2026-11-24`, `2026-11-24_08`, `2026-11-24_08-31`); empty means
    any run. Raises InvalidArgument on a malformed `job_id`, `on` or `limit`, and OSError when a
    run document exists but cannot be read.
    """
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise InvalidArgument(f"job_id must be a job id as the roster spells it, not {job_id!r}")
    if not isinstance(on, str) or (on and not ON_RE.match(on)):
        raise InvalidArgument(f"on must be a date or date and time like 2026-11-24 or 2026-11-24_08-31, not {on!r}")
    try:
        page = max(1, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError) as exc:
        raise InvalidArgument(f"limit must be a whole number: {exc}") from exc

    cron_dir = home / CRON_DIR
    job = _job_entry(cron_dir, job_id)
    output_dir = cron_dir / OUTPUT_DIR / job_id
    every = _stamps(output_dir)
    matching = [s for s in every if s.startswith(on)]
    result: dict = {
        "job_id": job_id,
        "on_roster": job is not None,
        "job": job,
        "on": on,
        "runs": matching[:page],
        "total": len(matching),
        "run": None,
    }
    if not matching:
        result["recent"] = every[:RECENT_WHEN_NONE]
        return result
    stamp = matching[0]
    document = (output_dir / f"{stamp}{OUTPUT_SUFFIX}").read_text(encoding="utf-8", errors="replace")
    kind = run_kind(document)
    text = "" if kind == KIND_SILENT else response_text(document)
    result["run"] = {
        "stamp": stamp,
        "kind": kind,
        "text": text[:TEXT_MAX_CHARS],
        "truncated": len(text) > TEXT_MAX_CHARS,
    }
    result["delivery"] = _delivery_lines(home / LOGS_DIR, job_id, stamp)
    return result

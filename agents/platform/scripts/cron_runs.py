"""What a scheduled (cron) job's runs printed, read back from the run documents the scheduler saves.

The scheduler saves every run's document under the profile's home, ``cron/output/<job-id>/
<YYYY-MM-DD_HH-MM-SS>.md``, and logs ``Output saved to: …`` and ``Job '<id>': delivered to …`` in
the profile's ``logs/agent.log``. Both live on the agent pod's data volume; the shell sandbox,
where the agent's terminal and file tools run, does not carry them (``HERMES_RUNTIME`` in
``deploy/shared/sandbox_mirror.py``), so without this read the agent answered "what did that run
post" from a script's own log, which records failures only, and said the run printed nothing
(#7228). ``read_cron_runs`` is that read; the ``platform_control`` MCP child serves it as
``get_cron_runs``.

A run's status (completed, failed) is the execution ledger's word (``cronjob(action='runs')``):
a run that fails before it saves anything leaves no document. This module says what a saved
document holds (``read_document``): ``printed`` with its text, ``silent`` (the scheduler treated the
run as silence; ``chat_delivery_watch.is_silent_response`` is that reading for an agent's answer and for a
no_agent script's output),
``failed`` with the scheduler's status, or ``no_response``.

No environment is read here: the caller names the profile home, as for ``first_run_report``.
"""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from chat_delivery_watch import RESPONSE_HEADING, is_silent_response

# Where the scheduler keeps a profile's roster, run documents and log.
CRON_DIR = "cron"
OUTPUT_DIR = "output"
JOBS_FILE = "jobs.json"
OUTPUT_SUFFIX = ".md"
LOGS_DIR = "logs"
# Oldest first, so the lines read in the order they were written.
AGENT_LOGS = ("agent.log.1", "agent.log")
# A job id as the roster spells it: no separator, so it cannot name a path outside its own folder.
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
# A run document's name is its run time; `on` is any leading part of one (a day, an hour, a minute).
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\Z")
ON_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(_\d{2}(-\d{2}){0,2})?\Z")
# A no_agent job's document: the header, a separator line, then the script's stdout. An agent
# job's document carries the whole prompt (skill text included) before its last `## Response`.
NO_AGENT_MARKER = "**Mode:** no_agent"
SEPARATOR_LINE = "---"
# The scheduler's own status line on a run that did not end in a printed answer
# (hermes cron/scheduler.py: `silent (…)`, `no_change (…)`, `script failed`,
# `monitor source failed`, `BLOCKED`, `BLOCKED (configuration)`), and the title
# suffix of an agent run that raised (`# Cron Job: <name> (FAILED)`).
STATUS_PREFIX = "**Status:** "
QUIET_STATUSES = ("silent", "no_change")
FAILED_TITLE_SUFFIX = "(FAILED)"
TITLE_PREFIX = "# Cron Job:"
# Where the scheduler's header ends: the line before a no_agent script's output, an agent run's
# prompt or its response. A status line is read above it only; below it is the run's own text.
HEADER_ENDS = ("---", "## Prompt", "## Response")
# What the scheduler writes under `## Response` when the agent answered nothing (nothing is
# delivered), and the line a run refused before it started carries instead of a header.
NO_RESPONSE_PLACEHOLDER = "(No response generated)"
REFUSAL_PREFIX = "Error:"
REFUSED_STATUS = "refused"
# The line an agent job's pre-run script writes when it decides the agent need not run
# (`wakeAgent=false`): the scheduler delivers nothing, on purpose.
WAKE_GATE_MARKER = "wakeAgent=false"
KIND_PRINTED = "printed"
KIND_SILENT = "silent"
KIND_FAILED = "failed"
KIND_NO_RESPONSE = "no_response"
# Where `text` came from: what a no_agent script printed (the scheduler posts it
# as it is), or an agent run's final message (which a skill can replace with a
# report of its own before posting: fleet-audit posts its audit record).
SOURCE_SCRIPT = "script_output"
SOURCE_FINAL_MESSAGE = "final_message"
SOURCE_STATUS = "status"
# The roster fields an answer about a job needs.
JOB_FIELDS = (
    "name",
    "schedule",
    "skills",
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
# The log lines about one run: the scheduler's line saving its document, then the job's lines after
# it, until the job's next saved document or this long after, at most this many. Each log is read
# from its tail, which past this size is the whole of a rotated file.
SAVED_LINE_MARKER = "Output saved to: "
DELIVERY_WINDOW = timedelta(minutes=5)
DELIVERY_MAX_LINES = 5
LOG_TAIL_BYTES = 8 * 1024 * 1024
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
LOG_TIME_CHARS = len("2026-01-01 00:00:00")
DELIVERY_UNKNOWN = "unknown"


class InvalidArgument(ValueError):
    """An argument the read refuses before touching the disk."""


def _header(document: str) -> list[str]:
    """The scheduler's header lines, above the first of HEADER_ENDS. Markers are read here only: a
    run's output or prompt (skill text included) can hold a line that looks like one."""
    lines = []
    for line in document.splitlines():
        if line.strip() in HEADER_ENDS:
            break
        lines.append(line)
    return lines


def _status(header: list[str]) -> str | None:
    """The scheduler's status line value, when its header carries one."""
    for line in header:
        if line.startswith(STATUS_PREFIX):
            return line[len(STATUS_PREFIX) :].strip()
    return None


def _after_line(document: str, predicate) -> str:
    lines = document.splitlines()
    for i, line in enumerate(lines):
        if predicate(line):
            return "\n".join(lines[i + 1 :]).strip()
    return ""


def read_document(document: str) -> dict:
    """What a run document says: `kind`, `source`, `text` and, on a failure, `status`.

    `printed`: a no_agent script's output, or an agent run's final message. `silent`: the scheduler
    treated the run as silence, so nothing was posted (a script that printed only `[SILENT]` too). `failed`: a status the scheduler writes for a
    run that did not finish (a script that failed, a blocked prompt), with the text after it; or an
    agent run that raised, whose document is its prompt and an error: neither is returned, since the
    prompt is not output and the execution ledger has the error; or a run refused before it started
    (`Error:` under the title). `no_response`: an agent run that answered nothing (the scheduler's
    `(No response generated)`), so nothing was delivered; a run its pre-run script kept from waking
    (`wakeAgent=false`) is `silent`. An agent run's prompt is never returned.
    """
    header = _header(document)
    status = _status(header)
    title = document.splitlines()[0] if document else ""
    if status is not None:
        if status.startswith(QUIET_STATUSES):
            return {"kind": KIND_SILENT, "source": SOURCE_STATUS, "text": "", "status": status}
        return {
            "kind": KIND_FAILED,
            "source": SOURCE_STATUS,
            "text": _after_line(document, lambda line: line.startswith(STATUS_PREFIX)),
            "status": status,
        }
    if any(line.startswith(NO_AGENT_MARKER) for line in header):
        text = _after_line(document, lambda line: line.strip() == SEPARATOR_LINE)
        if is_silent_response(text):
            # A script that prints [SILENT] is saved as printed output, but the scheduler delivers nothing.
            return {"kind": KIND_SILENT, "source": SOURCE_SCRIPT, "text": ""}
        return {"kind": KIND_PRINTED, "source": SOURCE_SCRIPT, "text": text}
    if title.startswith(TITLE_PREFIX) and title.rstrip().endswith(FAILED_TITLE_SUFFIX):
        return {"kind": KIND_FAILED, "source": SOURCE_FINAL_MESSAGE, "text": "", "status": FAILED_TITLE_SUFFIX.strip("()").lower()}
    if RESPONSE_HEADING not in document:
        refusal = _after_line(document, lambda line: line.startswith(TITLE_PREFIX))
        if refusal.startswith(REFUSAL_PREFIX):
            return {"kind": KIND_FAILED, "source": SOURCE_STATUS, "text": refusal, "status": REFUSED_STATUS}
        if any(WAKE_GATE_MARKER in line for line in header):
            return {"kind": KIND_SILENT, "source": SOURCE_STATUS, "text": "", "status": WAKE_GATE_MARKER}
        return {"kind": KIND_NO_RESPONSE, "source": SOURCE_FINAL_MESSAGE, "text": ""}
    text = document.rsplit(RESPONSE_HEADING, 1)[-1].strip()
    if is_silent_response(text):
        return {"kind": KIND_SILENT, "source": SOURCE_FINAL_MESSAGE, "text": ""}
    if text == NO_RESPONSE_PLACEHOLDER:
        return {"kind": KIND_NO_RESPONSE, "source": SOURCE_FINAL_MESSAGE, "text": ""}
    return {"kind": KIND_PRINTED, "source": SOURCE_FINAL_MESSAGE, "text": text}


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


def _logged_at(line: str) -> datetime | None:
    try:
        return datetime.strptime(line[:LOG_TIME_CHARS], LOG_TIME_FORMAT)
    except ValueError:
        return None


def _delivery_lines(logs_dir: Path, job_id: str, stamp: str) -> list[str] | str:
    """The scheduler's lines about the run: the one saving its document, then the job's lines after
    it, until the job's next saved document or DELIVERY_WINDOW after the save.

    Anchored on the saved document's own path, which names this run alone, rather than on clock
    time: a job that runs every few minutes has neighbours inside any window, and the document's
    name and the log's timestamps can be in different time zones.
    """
    job_marker = f"Job '{job_id}'"
    this_saved = f"/{job_id}/{stamp}{OUTPUT_SUFFIX}"
    other_saved = f"/{job_id}/"
    lines: list[str] = []
    for name in AGENT_LOGS:
        lines.extend(_log_tail(logs_dir / name))
    for i, line in enumerate(lines):
        if SAVED_LINE_MARKER in line and this_saved in line:
            saved_at = _logged_at(line)
            found = [line.strip()]
            for later in lines[i + 1 :]:
                if SAVED_LINE_MARKER in later and other_saved in later:
                    break
                logged = _logged_at(later)
                # A log only moves forward: a line dated before the save, or past the window, is
                # another run's.
                if saved_at is not None and logged is not None and not timedelta(0) <= logged - saved_at <= DELIVERY_WINDOW:
                    break
                if job_marker in later:
                    found.append(later.strip())
                    if len(found) >= DELIVERY_MAX_LINES:
                        break
            return found
    return DELIVERY_UNKNOWN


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
    run = {"stamp": stamp, **read_document(document)}
    text = run["text"]
    run["text"] = text[:TEXT_MAX_CHARS]
    run["truncated"] = len(text) > TEXT_MAX_CHARS
    result["run"] = run
    result["delivery"] = _delivery_lines(home / LOGS_DIR, job_id, stamp)
    return result

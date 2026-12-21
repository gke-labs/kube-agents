"""How many Hermes cron jobs still run on Hermes cron, read from every profile's job store at scrape time.

Retiring Hermes cron (#5625) gates on nothing still running there: the
release that removes it must not drop a person's jobs. The operator reads this
gauge from the chat metrics port it already polls and takes ``remaining`` as
the larger of its running count and its own:

- ``kubeagents_hermes_cron_jobs{state="running"}``: enabled jobs the
  operator's yield list doesn't name, across the front door's roster, the
  Platform Agent's and every profile's own ``cron/jobs.json``;
- ``kubeagents_hermes_cron_jobs{state="yielded"}``: jobs the yield list names
  for their store (their built-in AgentSchedule runs them), enabled or turned
  off by the entrypoint's mark. A top-level id names its job in every store; a
  profile's (the list's ``profiles``) only in that profile's, so the same id
  elsewhere counts as running;
- ``kubeagents_hermes_cron_jobs{state="paused"}``: jobs a person turned off
  (disabled, not shipped by the image, not finished, not off by our mark).
  They are still on Hermes cron, and the release that removes it would drop
  them, so the operator counts them with ``running``;
- ``kubeagents_hermes_cron_jobs{state="yield_unreadable"}``: 1 while the
  operator's yield list is mounted but can't be read or parsed, so nothing
  yields and a job whose replacement runs may run twice; 0 otherwise.

A job our mark turned off that the list doesn't (or can't be read to) mark
counts as ``running``: the gate turns it back on, or the entrypoint does at
start, and a count that errs high only holds the removal back.

No job names: the counts are all the operator needs, and a name in a label is
a person's job title in a metrics backend.

``profile-cron-tick`` is not counted. It carries no work of its own: it runs
the profiles' jobs, which are counted themselves, and it retires with them.

A store that exists and can't be read or parsed means the count is unknown,
and the gauge's running, yielded and paused series are left out of the scrape: a
missing series reads as "can't tell", a wrong zero would read as "safe to
remove". ``yield_unreadable`` is still rendered.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Callable, Optional

from chat_metrics.volume import hermes_root, profile_homes
from common import audit_sink

logger = logging.getLogger("hermes.plugin.chat_metrics")

HERMES_CRON_JOBS_METRIC = "kubeagents_hermes_cron_jobs"
HERMES_CRON_JOBS_HELP = (
    "Hermes cron jobs by state: running (enabled, not yielded), yielded (their built-in "
    "AgentSchedule runs them), paused (turned off by a person) and yield_unreadable (1 while "
    "the operator's yield list can't be read). No job names."
)
STATE_LABEL = "state"
STATE_RUNNING = "running"
STATE_YIELDED = "yielded"
STATE_YIELD_UNREADABLE = "yield_unreadable"
STATE_PAUSED = "paused"

#: The Hermes cron off-switch's persistent mark (MARK_FIELD/MARK_VALUE in
#: deploy/docker/patches/cron_off_gate.py; a test holds the copies equal).
YIELD_MARK_FIELD = "disabled_by"
YIELD_MARK_VALUE = "kube-agents-hermes-cron"
#: Where the image ships the two rosters (deploy/docker/Dockerfile): a job they
#: ship that is off was turned off by the image, not by a person.
IMAGE_ROSTERS = (Path("/opt/defaults/cron/jobs.json"), Path("/opt/platform-template/cron/jobs.json"))
#: Hermes' terminal states (cron/jobs.py is_terminal_job).
TERMINAL_STATES = frozenset({"completed", "error"})

#: The directory the named profiles' homes sit in (audit_sink.PROFILES_DIR_NAME,
#: which profile_homes lists them from).
PROFILES_DIR_NAME = audit_sink.PROFILES_DIR_NAME
#: The tick that runs the profiles' own jobs (agents/chat/defaults/cron/jobs.json).
TICK_JOB_ID = "profile-cron-tick"
#: The store under each profile home.
JOBS_RELATIVE = Path("cron") / "jobs.json"
#: The largest store read; a larger one is not a store this counts.
MAX_STORE_BYTES = 16 * 1024 * 1024


def _profile_of(home: Path) -> Optional[str]:
    """The profile a named profile's home belongs to once resolved; None when the
    resolved home isn't under a ``profiles`` directory (top-level ids alone)."""
    resolved = Path(os.path.realpath(home))
    return resolved.name if resolved.parent.name == PROFILES_DIR_NAME else None


def _gate_reader() -> Callable[[], Any]:
    """The image's yield-list reader (tools/cron_off_gate.py), or one that reads nothing."""
    try:
        from tools.cron_off_gate import read_yield_list  # installed by deploy/docker/Dockerfile
    except Exception:  # noqa: BLE001 - outside the image: no gate, nothing yields
        return lambda: None
    return read_yield_list


def _store_jobs(path: Path) -> Optional[list]:
    """The jobs in one store; [] when there is none; None when it can't be read.

    The store is on the agent-writable volume, so what sits at its name is
    checked on the open descriptor before a byte is read: a FIFO would block
    the gateway's scrape thread and a symlink could point anywhere, so either
    reads as unreadable (the count is unknown), as does a file past the cap.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_STORE_BYTES:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_STORE_BYTES + 1)
        if len(raw) > MAX_STORE_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    jobs = doc.get("jobs") if isinstance(doc, dict) else doc
    return jobs if isinstance(jobs, list) else None


class HermesCronJobsGauge:
    """Counts the job stores at scrape time; holds no state between scrapes."""

    def __init__(
        self,
        root: Callable[[], Path] = hermes_root,
        yield_list: Optional[Callable[[], Any]] = None,
        image_rosters: tuple = IMAGE_ROSTERS,
    ) -> None:
        self._root = root
        self._yield_list = yield_list or _gate_reader()
        self._image_rosters = image_rosters
        self._shipped: Optional[frozenset] = None

    def _shipped_ids(self) -> frozenset:
        """The ids the image's rosters ship, read once: they don't change while the image runs."""
        if self._shipped is None:
            ids = set()
            for path in self._image_rosters:
                for job in _store_jobs(Path(path)) or []:
                    if isinstance(job, dict) and isinstance(job.get("id"), str):
                        ids.add(job["id"])
            self._shipped = frozenset(ids)
        return self._shipped

    def counts(self) -> dict[str, int]:
        """The gauge's series; running, yielded and paused are left out when a store can't be read."""
        listed = None
        try:
            listed = self._yield_list()
        except Exception:  # noqa: BLE001 - the reader never raises; a scrape must not either
            logger.debug("chat metrics: the Hermes cron yield list could not be read", exc_info=True)
        unreadable = getattr(listed, "state", "") == "unreadable"
        active = getattr(listed, "active", False)
        out = {STATE_YIELD_UNREADABLE: 1 if unreadable else 0}
        running = yielded = paused = 0
        shipped = self._shipped_ids()
        try:
            homes = profile_homes(self._root())
        except OSError:
            return out
        root = homes[0] if homes else None
        for home in homes:
            jobs = _store_jobs(home / JOBS_RELATIVE)
            if jobs is None:
                logger.debug("chat metrics: %s can't be read; the Hermes cron job count is unknown", home / JOBS_RELATIVE)
                return out
            # The front door's store (profile_homes lists it first) takes the
            # top-level ids alone; profiles/<name>'s takes its own as well,
            # named as Hermes names it: by the resolved home, so a symlinked
            # profile home counts under its target's profile.
            if active:
                try:
                    ids = listed.ids_for(None if home == root else _profile_of(home))
                except Exception:  # noqa: BLE001 - the count is unknown rather than wrong
                    logger.debug("chat metrics: the Hermes cron yield list could not be applied", exc_info=True)
                    return out
                yield_ids, mark_ids = ids.yield_ids, ids.mark_ids
            else:
                yield_ids = mark_ids = frozenset()
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                job_id = job.get("id")
                if not isinstance(job_id, str) or job_id == TICK_JOB_ID:
                    continue
                if job_id in yield_ids:
                    yielded += 1
                elif job.get("enabled", True) is not False:
                    running += 1
                elif job.get(YIELD_MARK_FIELD) == YIELD_MARK_VALUE:
                    if job_id not in mark_ids:
                        running += 1
                elif job_id not in shipped and not (isinstance(job.get("state"), str) and job["state"] in TERMINAL_STATES):
                    # A state that isn't a string (a hand edit) can't be hashed
                    # into the set; it counts as paused, erring high, and never
                    # fails the scrape.
                    paused += 1
        out[STATE_RUNNING] = running
        out[STATE_YIELDED] = yielded
        out[STATE_PAUSED] = paused
        return out

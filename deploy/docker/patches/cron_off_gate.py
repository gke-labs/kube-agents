"""Skip the Hermes cron jobs the operator says yield to a built-in AgentSchedule.

Installed into the image at ``/opt/hermes/tools/cron_off_gate.py`` and wired
into ``cron/scheduler.py`` by ``deploy/docker/Dockerfile``
(``apply_cron_off_gate.py``). Retiring Hermes cron (#5625) moves an agent's
jobs onto built-in AgentSchedules one at a time; this is the image's half of
the per-agent switch, ``PlatformAgent`` ``spec.schedules.hermesCron``.

**What the operator renders.** While ``Disabled`` has taken effect, the
platform agent container gets ``KUBE_AGENTS_HERMES_CRON=off`` and
``KUBE_AGENTS_HERMES_CRON_YIELD_FILE``, the path of a JSON document mounted
read-only from the ``<agent>-hermes-cron-yield`` ConfigMap::

    {"yield": ["compliance-audit", ...], "mark": ["compliance-audit", ...]}

``yield`` names the jobs whose replacement runs; ``mark`` is the subset the
entrypoint also turns off persistently (``hermes_cron_yield_mark.py``), so a
rollback to a release without this gate keeps them off. Everything else keeps
running on Hermes cron: no job runs nowhere.

**What the tick does.** ``tick`` advances every due job's ``next_run_at``
first, as it always has, and then drops the yielded ones before submitting
any: a yielded job does not run, its ``last_run_at`` is left as it was, and
the occurrence is recorded in the execution ledger as ``skipped`` with the
content-free reason ``yielded`` (``tools/cron_skip_ledger.py``), so it reads
as a choice, not as a watchdog that stopped firing. Each yielded job is logged
once per change of the list.

**Trust.** The list comes only from the operator's mounted file. The jobs'
own records live on the agent-writable volume, and a ``disabled_by`` mark
there is never read here: a planted mark can at most turn a job off, which the
agent can already do with ``enabled``, and never make this gate skip a job the
operator didn't list.

**Failure posture.** Nothing here raises into the tick. The switch not
``off`` or no file named: nothing yields, silently, which is the normal case.
A file that is named but missing reads the same way: the mount is optional
and the pod may start before the ConfigMap exists. A file that is present but
can't be read or parsed also yields nothing, so every job runs, but it logs a
warning once per process and reports ``unreadable``: once rows are live that
means double runs for jobs not yet marked, and the gauge
(``kubeagents_hermes_cron_jobs{state="yield_unreadable"}``) lets the operator's
``HermesCron`` condition say so.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

#: The operator's switch, rendered only while ``Disabled`` has taken effect
#: (hermesCronEnvVar in k8s-operator/internal/controller/platformagent_hermes_cron.go).
SWITCH_ENV = "KUBE_AGENTS_HERMES_CRON"
SWITCH_OFF = "off"
#: The path of the mounted yield list (hermesCronYieldFileEnvVar).
YIELD_FILE_ENV = "KUBE_AGENTS_HERMES_CRON_YIELD_FILE"

#: The key and value the entrypoint writes on a job it turns off persistently,
#: and that the image's cron syncs honour (cron_jobs_sync.merge_job,
#: profile_scaffold.merge_cron_store).
MARK_FIELD = "disabled_by"
MARK_VALUE = "kube-agents-hermes-cron"

#: The ledger reason for a yielded occurrence (SKIP_YIELDED in
#: tools/cron_skip_ledger.py, restated so this module imports nothing from
#: cron and can be loaded by the gauge and the entrypoint script too).
SKIP_YIELDED = "yielded"

#: The states ``read_yield_list`` reports.
STATE_INACTIVE = "inactive"  # the switch isn't off, or no file is named
STATE_MISSING = "missing"  # named, not there (yet)
STATE_UNREADABLE = "unreadable"  # there, but not a list this module accepts
STATE_OK = "ok"

#: Bounds on what a list may hold. The rosters hold a few dozen ids; anything
#: far past that, or an id no Hermes job could carry, is a file this module
#: does not trust, and it reads as unreadable rather than half-applied.
MAX_IDS = 1000
MAX_ID_LEN = 253
#: The largest file read at all.
MAX_FILE_BYTES = 256 * 1024


@dataclass(frozen=True)
class YieldList:
    """What the operator's file says, and whether it could be read."""

    state: str
    yield_ids: frozenset = field(default_factory=frozenset)
    mark_ids: frozenset = field(default_factory=frozenset)
    error: str = ""

    @property
    def active(self) -> bool:
        return self.state == STATE_OK


_INACTIVE = YieldList(STATE_INACTIVE)

_lock = threading.Lock()
# (path, mtime_ns, size) -> YieldList: the kubelet swaps a ConfigMap mount's
# files in place, so a changed stat is a changed list.
_cache: dict = {}
_warned_unreadable = False
# The list a job was last logged as yielding under, so each is logged once per
# change rather than once per tick.
_logged: dict = {}


def _ids(value: Any, key: str) -> frozenset:
    if not isinstance(value, list):
        raise ValueError(f"{key} is not a list")
    if len(value) > MAX_IDS:
        raise ValueError(f"{key} holds more than {MAX_IDS} ids")
    out = set()
    for item in value:
        if not isinstance(item, str) or not item or len(item) > MAX_ID_LEN:
            raise ValueError(f"{key} holds an entry that is not a job id")
        out.add(item)
    return frozenset(out)


def parse_yield_document(raw: bytes) -> YieldList:
    """Parse the file's bytes. ``mark`` is optional and kept within ``yield``."""
    try:
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("the document is not an object")
        yield_ids = _ids(doc.get("yield"), "yield")
        mark_ids = _ids(doc.get("mark", []), "mark")
    except (ValueError, UnicodeDecodeError) as exc:
        return YieldList(STATE_UNREADABLE, error=str(exc))
    # A mark outside the yield list would turn off a job that is not yielding:
    # the operator never renders one, and one in the file is not honoured.
    return YieldList(STATE_OK, yield_ids, mark_ids & yield_ids)


def read_yield_list(environ: Optional[Mapping[str, str]] = None) -> YieldList:
    """The operator's yield list, as this process can read it now. Never raises."""
    global _warned_unreadable
    env = os.environ if environ is None else environ
    path = env.get(YIELD_FILE_ENV, "")
    if env.get(SWITCH_ENV, "") != SWITCH_OFF or not path:
        return _INACTIVE
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return YieldList(STATE_MISSING)
    except OSError as exc:
        result = YieldList(STATE_UNREADABLE, error=f"can't stat the file: {exc.strerror}")
    else:
        key = (path, st.st_mtime_ns, st.st_size)
        with _lock:
            cached = _cache.get(key)
        if cached is not None:
            return cached
        try:
            if st.st_size > MAX_FILE_BYTES:
                raise ValueError(f"the file is larger than {MAX_FILE_BYTES} bytes")
            with open(path, "rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                raise ValueError(f"the file is larger than {MAX_FILE_BYTES} bytes")
            result = parse_yield_document(raw)
        except (OSError, ValueError) as exc:
            result = YieldList(STATE_UNREADABLE, error=str(exc))
        with _lock:
            _cache.clear()
            _cache[key] = result
    if result.state == STATE_UNREADABLE:
        with _lock:
            warn = not _warned_unreadable
            _warned_unreadable = True
        if warn:
            logger.warning(
                "Hermes cron off-switch: the yield list at %s can't be read (%s); "
                "no job yields, so a job whose built-in AgentSchedule runs may run twice",
                path,
                result.error,
            )
    return result


def filter_due(
    due_jobs: Iterable[Any],
    record: Callable[[Any], Any],
    environ: Optional[Mapping[str, str]] = None,
) -> List[Any]:
    """The due jobs that still run. ``record(job_id)`` is called for each yielded one.

    Never raises: a failure here returns ``due_jobs`` unchanged, so the tick
    runs every job, as it does without this gate.
    """
    jobs = list(due_jobs)
    try:
        listed = read_yield_list(environ)
        if not listed.active or not listed.yield_ids:
            return jobs
        kept = []
        for job in jobs:
            job_id = job.get("id") if isinstance(job, dict) else None
            if not isinstance(job_id, str) or job_id not in listed.yield_ids:
                kept.append(job)
                continue
            with _lock:
                first = _logged.get(job_id) is not listed
                _logged[job_id] = listed
            if first:
                logger.info(
                    "Hermes cron off-switch: job %s yields to its built-in AgentSchedule; "
                    "skipped until the operator's list changes",
                    job_id,
                )
            try:
                record(job_id)
            except Exception:  # the ledger write is best-effort, as every skip's is
                logger.debug("Hermes cron off-switch: recording a yielded occurrence failed", exc_info=True)
        return kept
    except Exception:
        logger.warning("Hermes cron off-switch: the gate failed; every due job runs", exc_info=True)
        return jobs


def _reset_for_tests() -> None:
    global _warned_unreadable
    with _lock:
        _cache.clear()
        _logged.clear()
        _warned_unreadable = False

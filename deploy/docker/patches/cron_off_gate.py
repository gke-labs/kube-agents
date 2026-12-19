"""Skip the Hermes cron jobs the operator says yield to a built-in AgentSchedule.

Installed into the image at ``/opt/hermes/tools/cron_off_gate.py`` and wired
into ``cron/jobs.py`` by ``deploy/docker/Dockerfile``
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
rollback to a release without this gate keeps them off. ``version`` is
optional (1). ``sweeps`` is optional: a job id to the names of its sweeps
that stand down, for a job whose work moves piece by piece (read by that
job's own script through ``sweeps_standing_down``; the scan ignores it).
Everything else keeps running on Hermes cron: no job runs nowhere.

**What the due scan does** (``scan_job``, called by ``cron/jobs.py``'s
``_get_due_jobs_locked`` for each job before it is evaluated). A yielded job is
not evaluated, so it is never dispatched and nothing is stamped on it: a job
dropped after the scan would carry a ``pending_slot`` only a fire claim
clears, and the next scan would read that as a refused dispatch and restore
the slot, so the job would come back due every tick. A recurring yielded job
that is due is moved to its next slot after now, marked off or not, and the
occurrence is recorded once in the execution ledger as ``skipped`` with the
content-free reason ``yielded`` (``tools/cron_skip_ledger.py``): a choice, not
a watchdog that stopped firing. Its ``last_run_at`` stays as it was. Each
yielded job is logged once per change of the list in a process; the profile
ticks are a process each.

**A replacement lost.** When the operator drops a job from the list, it runs
on Hermes cron again. One it had also marked is turned off on the volume, and
only the entrypoint clears marks, at start; so the scan turns a job carrying
our mark that a readable list no longer marks back on (``_reenable_unmarked``),
moving it to its next slot. An unreadable list never turns anything on.

**Run now.** The direct run paths (the ``cronjob`` tool's run actions, the
dashboard's trigger, ``fire_due``) end in ``claim_job_for_fire`` without the
scan, and ``claim_refused``, called first there, refuses a yielded job. The
trigger path (``trigger_job``, behind ``hermes cron run`` and a resume) only
stamps the job due for the next scan, which swallows it, drops the stamps and
puts a marked job back off. Either way its built-in AgentSchedule's run-now is
the way to run it.

**Trust.** The list comes only from the operator's mounted file. The jobs'
own records live on the agent-writable volume. The gate never skips a job
because of a mark there; the one thing a mark does here is let a readable
list that no longer names the job turn it back on, which clears a planted
mark rather than honouring it.

**Failure posture.** Nothing here raises into the scan or the claim. The switch not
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
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional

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
#: Beside the mark: the job's ``enabled`` before the mark set it false, so
#: lifting the mark gives back what was there (a job the image, a suspension
#: or a person had turned off stays off) rather than turning it on.
MARK_PRIOR_FIELD = "enabled_before_yield_mark"
#: Hermes' run-now stamps (cron/jobs.py trigger_job); a yielded scan consumes them.
MANUAL_RUN_FIELDS = ("manual_run_at", "manual_run_prompt")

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
#: A sweep name, as github_scan_gate.py's SWEEPS spells them. A well-formed
#: name the job's script doesn't know matches nothing there, so a newer
#: operator naming a sweep an older image lacks leaves the list readable.
SWEEP_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
#: The document's keys and the one version this module applies.
KNOWN_KEYS = frozenset({"version", "yield", "mark", "sweeps"})
SUPPORTED_VERSION = 1
#: Recurring schedule kinds, whose next slot the scan moves a yielded job to.
RECURRING_KINDS = frozenset({"cron", "interval"})


@dataclass(frozen=True)
class YieldList:
    """What the operator's file says, and whether it could be read."""

    state: str
    yield_ids: frozenset = field(default_factory=frozenset)
    mark_ids: frozenset = field(default_factory=frozenset)
    error: str = ""
    #: Job id to the names of its sweeps that stand down (a job whose work is
    #: split, such as github-repo-watcher's, yields sweep by sweep). Read by the
    #: job's own script through this reader; the scan never skips a job for it.
    sweeps: Mapping[str, frozenset] = field(default_factory=lambda: MappingProxyType({}))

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
    if value is None:  # Go's encoding/json writes a nil slice as null
        return frozenset()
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


def _sweeps(value: Any) -> Mapping[str, frozenset]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, dict):
        raise ValueError("sweeps is not an object")
    if len(value) > MAX_IDS:
        raise ValueError(f"sweeps names more than {MAX_IDS} jobs")
    out = {}
    for job_id, names in value.items():
        if not isinstance(job_id, str) or not job_id or len(job_id) > MAX_ID_LEN:
            raise ValueError("sweeps has a key that is not a job id")
        named = _ids(names, f"sweeps[{job_id[:40]}]")
        bad = sorted(n for n in named if not SWEEP_NAME.fullmatch(n))
        if bad:
            raise ValueError(f"sweeps[{job_id[:40]}] holds a name not shaped like a sweep: {bad[0][:40]!r}")
        out[job_id] = named
    return MappingProxyType(out)


def sweeps_standing_down(job_id: str, environ: Optional[Mapping[str, str]] = None) -> frozenset:
    """The sweeps of ``job_id`` the operator's readable list stands down; empty
    otherwise (no list, unreadable, or none named), so the job runs them all.
    Never raises."""
    try:
        listed = read_yield_list(environ)
        if not listed.active:
            return frozenset()
        return listed.sweeps.get(job_id, frozenset())
    except Exception:
        return frozenset()


def parse_yield_document(raw: bytes) -> YieldList:
    """Parse the file's bytes. ``mark`` is optional and kept within ``yield``.

    ``version`` is optional and reads as 1 when absent (the operator's first
    rendering carries none). A later version, or any key this module doesn't
    know, is a list it can't apply correctly (piece 3's adopted jobs are scoped
    by profile, for one): it reads as unreadable, so the gauge flags it, rather
    than as a list that silently skips the wrong jobs or none.
    """
    try:
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("the document is not an object")
        unknown = sorted(set(doc) - KNOWN_KEYS)
        if unknown:
            raise ValueError(f"unknown key(s) {', '.join(unknown)[:200]}")
        version = doc.get("version", SUPPORTED_VERSION)
        # Exactly the integer: JSON true and 1.0 compare equal to 1 in Python.
        if type(version) is not int or version != SUPPORTED_VERSION:
            raise ValueError(f"version {str(version)[:20]} is not {SUPPORTED_VERSION}")
        yield_ids = _ids(doc.get("yield"), "yield")
        mark_ids = _ids(doc.get("mark", []), "mark")
        sweeps = _sweeps(doc.get("sweeps"))
    except (ValueError, UnicodeDecodeError) as exc:
        return YieldList(STATE_UNREADABLE, error=str(exc))
    # A mark outside the yield list would turn off a job that is not yielding:
    # the operator never renders one, and one in the file is not honoured.
    return YieldList(STATE_OK, yield_ids, mark_ids & yield_ids, sweeps=sweeps)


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
    except (OSError, ValueError) as exc:  # ValueError: a path os.stat can't take (a NUL byte)
        result = YieldList(STATE_UNREADABLE, error=f"can't stat the file: {getattr(exc, 'strerror', None) or exc}")
    else:
        key = (path, st.st_mtime_ns, st.st_size)
        with _lock:
            cached = _cache.get(key)
        if cached is not None:
            return cached
        # Only what the file's bytes decide is cached under its stat key: a
        # read that failed for another reason (fd pressure, an I/O error) is
        # tried again on the next call rather than held for the pod's life.
        cacheable = True
        try:
            if st.st_size > MAX_FILE_BYTES:
                raise ValueError(f"the file is larger than {MAX_FILE_BYTES} bytes")
            with open(path, "rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                raise ValueError(f"the file is larger than {MAX_FILE_BYTES} bytes")
            result = parse_yield_document(raw)
        except FileNotFoundError:
            return YieldList(STATE_MISSING)  # gone between the stat and the open
        except OSError as exc:
            cacheable = False
            result = YieldList(STATE_UNREADABLE, error=f"can't read the file: {exc.strerror or exc}")
        except ValueError as exc:
            result = YieldList(STATE_UNREADABLE, error=str(exc))
        if cacheable:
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


def _log_yielding_once(job_id: str, listed: YieldList) -> None:
    with _lock:
        first = _logged.get(job_id) is not listed
        _logged[job_id] = listed
    if first:
        logger.info(
            "Hermes cron off-switch: job %s yields to its built-in AgentSchedule; "
            "skipped until the operator's list changes",
            job_id,
        )


def yielded(job: Any, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the operator's list names this job. Never raises."""
    try:
        listed = read_yield_list(environ)
        job_id = job.get("id") if isinstance(job, dict) else None
        return listed.active and isinstance(job_id, str) and job_id in listed.yield_ids
    except Exception:
        return False


def scan_job(
    job: Any,
    scan: Any,
    next_run: Callable[[dict], Optional[str]],
    ensure_aware: Callable[[datetime], datetime],
    record: Callable[[str], Any],
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    """Called by ``cron/jobs.py``'s due scan for each job before it is evaluated.

    A job carrying our mark that the readable list no longer marks is turned
    back on first (``_reenable_unmarked``) and then evaluated as usual.

    True means the job yields: the scan neither evaluates nor stamps it, so it
    is never dispatched, and no ``pending_slot`` or one-shot ``run_claim`` is
    left for Hermes to read as a refused dispatch and restore. A recurring job
    that is due has its ``next_run_at`` moved to its next slot after now (marked
    off or not, so it is current whenever it runs again) and the occurrence is
    recorded once, as ``yielded``. ``scan`` is the scan's ``_DueScan``: the raw
    record is found and written through it, and saved with the scan.

    Never raises: a failure here returns False, and the job is evaluated as it
    would be without this gate.
    """
    try:
        listed = read_yield_list(environ)
        job_id = job.get("id") if isinstance(job, dict) else None
        if not listed.active or not isinstance(job_id, str):
            return False
        if job_id not in listed.yield_ids:
            if job.get(MARK_FIELD) == MARK_VALUE and job_id not in listed.mark_ids:
                _reenable_unmarked(job, scan, next_run)
            return False
        _log_yielding_once(job_id, listed)
        raw = scan.find(job_id)
        if raw is None:
            return True
        if raw.get("pending_slot") is not None:
            raw["pending_slot"] = None
            scan.needs_save = True
        # A run now (trigger_job, behind `hermes cron run` and the cronjob
        # tool's resume) stamps the job due and enabled; the scan swallows it,
        # so its stamps go, and a job the list marks is put back off: the mark
        # is what keeps it off across a rollback.
        for stamp in MANUAL_RUN_FIELDS:
            if raw.get(stamp) is not None:
                raw.pop(stamp, None)
                scan.needs_save = True
        if job_id in listed.mark_ids and raw.get(MARK_FIELD) == MARK_VALUE and raw.get("enabled") is not False:
            raw["enabled"] = False
            scan.needs_save = True
        if (job.get("schedule") or {}).get("kind") not in RECURRING_KINDS:
            return True
        stored = job.get("next_run_at")
        due = True
        if isinstance(stored, str) and stored:
            try:
                due = ensure_aware(datetime.fromisoformat(stored)) <= scan.now
            except ValueError:
                due = True
        if due:
            following = next_run(job)
            if not following:
                # No next slot (a schedule Hermes can't compute): the slot isn't
                # consumed, so it isn't recorded, or it would be every scan.
                return True
            raw["next_run_at"] = following
            job["next_run_at"] = following
            scan.needs_save = True
            if isinstance(stored, str) and stored:
                try:
                    record(job_id)
                except Exception:  # the ledger write is best-effort, as every skip's is
                    logger.debug("Hermes cron off-switch: recording a yielded occurrence failed", exc_info=True)
        return True
    except Exception:
        logger.warning("Hermes cron off-switch: the scan gate failed; the job is evaluated as usual", exc_info=True)
        return False


def _reenable_unmarked(job: dict, scan: Any, next_run: Callable[[dict], Optional[str]]) -> None:
    """Lift our mark from a job the operator's readable list no longer marks
    (its replacement was lost), without waiting for a restart: the mark step
    only runs at start, and until then the job would run nowhere. ``enabled``
    goes back to what the mark replaced (MARK_PRIOR_FIELD; true when absent),
    so a job something else had turned off stays off, and a paused one is
    never resumed.

    Only a job carrying our mark is touched, and only on a list that could be
    read, so a planted mark can at most be cleared here and an unreadable list
    never turns anything on. ``next_run_at`` is moved to the next slot after
    now: a disabled job's stays where it was, and weeks of catch-up are not what
    a lost replacement calls for.
    """
    raw = scan.find(job["id"])
    if raw is None:
        return
    prior = raw.get(MARK_PRIOR_FIELD)
    enabled = prior if isinstance(prior, bool) else True
    if raw.get("state") == "paused" or raw.get("paused_at"):
        enabled = False  # a person paused it: lifting our mark doesn't resume it
    following = next_run(job) if enabled else None
    for record in (raw, job):
        record["enabled"] = enabled
        record.pop(MARK_FIELD, None)
        record.pop(MARK_PRIOR_FIELD, None)
        if following:
            record["next_run_at"] = following
    scan.needs_save = True
    logger.warning(
        "Hermes cron off-switch: job %s is no longer marked to yield; mark lifted, enabled %s as before it",
        job["id"],
        enabled,
    )


def claim_refused(job: Any, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether ``claim_job_for_fire`` refuses this job: a run now, manual or by
    callback, of a job the operator's list yields would run beside its built-in
    AgentSchedule. Never raises."""
    if not yielded(job, environ):
        return False
    logger.info(
        "Hermes cron off-switch: refused to run job %s now; its built-in AgentSchedule runs it "
        "(run that schedule now instead)",
        job.get("id"),
    )
    return True


def _reset_for_tests() -> None:
    global _warned_unreadable
    with _lock:
        _cache.clear()
        _logged.clear()
        _warned_unreadable = False

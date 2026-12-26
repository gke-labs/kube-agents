#!/usr/bin/env python3
# profile_scaffold.py - Shared helper to create + overlay a Hermes profile from a baked template.
#
# Used at two points:
#   - Container startup (deploy/shared/docker-entrypoint.sh) scaffolds the static
#     `platform` specialist profile from /opt/platform-template.
#   - Runtime (cluster_agent_profile.py) scaffolds per-cluster profiles from
#     /opt/cluster-template.
#
# Personas are separated by profile identity, persona (SOUL.md), and scoped
# toolset (config.yaml) — all shipped in the template and overlaid here onto the
# profile home under $HERMES_HOME/profiles/<name>. Executable scripts are NOT
# part of a template: they live in the shared /opt/data/scripts and are reachable
# by every profile.

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:
    fcntl = None

# Paths inside the template that hold runtime state as well as image-owned
# configuration, and so must be merged rather than replaced. Relative to the
# profile home, POSIX-separated; each one needs a merge rule below.
MERGE_PATHS: tuple[str, ...] = ("cron/jobs.json",)
DEFAULT_LEGACY_CRON_RISK: str = "low"
# The keys of the suspend setting the operator renders from PlatformAgent
# spec.schedules into KUBE_AGENTS_BUILTIN_SCHEDULES (imageCronPolicy in
# k8s-operator/internal/controller/platformagent_image_cron.go).
CRON_SUSPEND_ALL_KEY = "suspendAll"
CRON_SUSPEND_OVERRIDES_KEY = "overrides"
DEFAULT_JOBS_LOCK_TIMEOUT_SECONDS: float = 15.0
DEFAULT_HERMES_HOME = "/opt/data"

# npm keeps its cache in ~/.npm, and a profile's processes run with HOME at
# <profile>/home (Hermes' _PROFILE_DIRS), so each profile kept its own ~100 MiB
# copy (gke-labs#3376). A ~/.npm symlink to one directory on the data volume gives
# them one cache. It is a symlink and not a cache line in .npmrc or the environment:
# Hermes starts MCP stdio servers with a filtered environment, and it looks for an
# installed npx package only at $npm_config_cache or ~/.npm (_npx_cached_bin in
# tools/mcp_tool_config.py). The link is relative, so it resolves after agentHome moves.
PROCESS_HOME = "home"
NPM_HOME_CACHE = ".npm"
NPM_SHARED_CACHE = Path(".cache", "npm")
# The start-up sweep moves an old per-profile cache to a directory it names itself,
# this stem and a random UUID's 32 hex digits, before it deletes it. It deletes every
# such directory an earlier start-up left, and the bare prefix, the fixed name an
# older image used, and nothing else under the prefix: a name a person picks, such as
# ~/.npm.reclaimed or ~/.npm.reclaim.previous, does not have that shape.
NPM_RECLAIM_PREFIX = ".npm.reclaim"
NPM_RECLAIM_STEM = NPM_RECLAIM_PREFIX + "."
NPM_RECLAIM_GLOB = NPM_RECLAIM_PREFIX + "*"
NPM_RECLAIM_MOVED_RE = re.compile(re.escape(NPM_RECLAIM_STEM) + r"[0-9a-f]{32}")

_jobs_lock_state = threading.local()


@contextlib.contextmanager
def cron_jobs_lock(cron_dir: Path, timeout: float | None = None, *, warn: Callable[[str], None] | None = None):
    """Serialize reads and writes to jobs.json against Hermes' own cron calls.

    Hermes (cron/jobs.py) protects load_jobs -> modify -> save_jobs with a
    cross-process advisory lock on <cron_dir>/.jobs.lock. Taking the same
    flock around the startup merge prevents racing with an in-pod `hermes cron`
    command (such as `hermes cron pause` on restart). `warn` is where the
    fail-open messages go; a caller in another script passes its own logger.
    """
    if timeout is None:
        timeout = DEFAULT_JOBS_LOCK_TIMEOUT_SECONDS
    emit = warn or log
    held = getattr(_jobs_lock_state, "held", None)
    if held is None:
        held = {}
        _jobs_lock_state.held = held

    lock_dir = cron_dir.resolve()
    if lock_dir in held:
        held[lock_dir] += 1
        try:
            yield
        finally:
            held[lock_dir] -= 1
            if held[lock_dir] == 0:
                del held[lock_dir]
        return

    cron_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cron_dir / ".jobs.lock"
    try:
        lock_fd = open(lock_path, "a+", encoding="utf-8-sig")
    except OSError as exc:
        emit(f"WARN: could not open cron jobs lock {lock_path} ({exc}); proceeding without lock")
        yield
        return

    acquired = False
    try:
        if fcntl is not None:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        emit(f"WARN: timed out after {timeout}s waiting for {lock_path}; proceeding without lock")
                        break
                    time.sleep(0.05)
                except OSError as exc:
                    emit(f"WARN: could not acquire cron jobs lock {lock_path} ({exc}); proceeding without lock")
                    break
        else:
            acquired = True

        held[lock_dir] = 1
        try:
            yield
        finally:
            del held[lock_dir]
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except (OSError, IOError):
                pass
        try:
            lock_fd.close()
        except (OSError, IOError):
            pass



def make_log(prefix: str):
    """Build a stderr logger tagged with a component prefix (shared across the profile scripts)."""

    def _log(msg: str) -> None:
        print(f"[{prefix}] {msg}", file=sys.stderr)

    return _log


log = make_log("PROFILE-SCAFFOLD")

# `hermes profile create` writes profiles/<name>/profile.yaml, and no template ships one.
# It is therefore the only thing that proves a profile was scaffolded. Directory existence
# does not: the kubelet creates a targeted plugin's mount point inside the data PVC before
# the entrypoint runs, so an unbuilt profile can already have a directory (see
# deploy/shared/profile_plugins.py for the whole failure mode).
PROFILE_MARKER = "profile.yaml"
# One lock file per profile name, under the data root beside profiles/, held by
# whatever creates, deletes or removes a profile's homes (#4389): create_profile,
# delete_profile, and kanban_workspace_gc's stale-home sweep. A dot-directory, so
# no lister takes it for a profile.
PROFILE_LOCKS_DIRNAME = ".profile-locks"
# Longer names get a hashed lock-file name, the same for every caller, so a name
# the filesystem can hold as a directory (up to 255 bytes) can always be locked:
# the name's first PROFILE_LOCK_NAME_KEEP characters, then PROFILE_LOCK_HASH_CHARS
# of its sha256.
PROFILE_LOCK_NAME_MAX = 200
PROFILE_LOCK_NAME_KEEP = 64
PROFILE_LOCK_HASH_CHARS = 16


def profiles_base(hermes_home: Path) -> Path:
    # Hermes stores each named profile at $HERMES_HOME/profiles/<name>.
    return hermes_home / "profiles"


def profile_lock_file(data_root: Path, name: str) -> Path:
    """Where profile *name*'s lock lives under *data_root*."""
    if len(name.encode("utf-8", "surrogateescape")) > PROFILE_LOCK_NAME_MAX:
        import hashlib

        digest = hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:PROFILE_LOCK_HASH_CHARS]
        name = f"{name[:PROFILE_LOCK_NAME_KEEP]}-{digest}"
    return data_root / PROFILE_LOCKS_DIRNAME / f"{name}.lock"


@contextlib.contextmanager
def profile_lock(data_root: Path, name: str, blocking: bool = True, on_error=None):
    """Hold profile *name*'s lock under *data_root*; yield whether it is held.

    *data_root* is the agent pod's data volume, the directory holding profiles/,
    which every holder must pass alike for the lock to mean anything. Under the
    chat roster that is HERMES_HOME; under the platform roster HERMES_HOME is
    profiles/platform, and the data root is PLATFORM_AGENT_HOME (the entrypoint
    sets the machine HERMES_HOME from it). An unopenable lock yields False, with
    the error passed to *on_error*; so does a held one when *blocking* is False.
    """
    path = profile_lock_file(data_root, name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "w")  # noqa: SIM115 - closed below
    except OSError as e:
        if on_error is not None:
            on_error(e)
        yield False
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def is_scaffolded(home: Path) -> bool:
    """True when Hermes has registered this profile, not merely that a directory exists."""
    return (home / PROFILE_MARKER).is_file()


def _clear_mount_skeleton(home: Path) -> bool:
    """Remove an unregistered profile home that holds nothing but empty directories.

    That shape is the kubelet's: profiles/<name>/plugins/<plugin>/ and nothing else, left
    from an older layout that mounted plugin image volumes inside the PVC. `hermes profile
    create` can refuse a home that already exists, so clear it — but only when there is
    provably nothing in it. Never deletes a file, so a real profile (including one whose
    Hermes predates profile.yaml) is never touched. Returns True if the home is now gone.
    """
    if not home.exists():
        return True
    if any(p.is_file() or p.is_symlink() for p in home.rglob("*")):
        return False
    shutil.rmtree(home, ignore_errors=True)
    return not home.exists()


# Absolute, because a kanban worker's terminal runs with a stripped environment in
# which /opt/hermes/.venv/bin is not on PATH — a bare `hermes` raises ENOENT there
# while working fine from an interactive shell.
HERMES_BIN = os.environ.get("HERMES_BIN") or "/opt/hermes/.venv/bin/hermes"


def run_env(hermes_home: Path | str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Base env for Hermes/gcloud subprocesses (shared across the profile scripts).

    Always redirects HOME -> /tmp: under RunAsNonRoot the real home is not writable
    and gcloud/hermes must write credentials/state to the scratch disk. When
    ``hermes_home`` is given it pins HERMES_HOME so the subprocess targets that data
    root regardless of the caller's own (possibly rewritten) HERMES_HOME. ``extra``
    overlays additional vars (e.g. KUBECONFIG).
    """
    env = {**os.environ, "HOME": "/tmp"}
    if hermes_home is not None:
        env["HERMES_HOME"] = str(hermes_home)
    if extra:
        env.update(extra)
    return env


def ensure_profile(name: str, description: str, hermes_home: Path) -> Path:
    """Register a Hermes profile (idempotent) and return its home path.

    Gated on the scaffold marker rather than on the directory: a home that exists but was
    never registered is exactly what the old plugin mount layout produced, and skipping
    the create for it left a profile Hermes had never heard of.
    """
    home = profiles_base(hermes_home) / name
    if not is_scaffolded(home):
        _clear_mount_skeleton(home)
        pre_existing = home.exists()
        try:
            subprocess.run(
                [HERMES_BIN, "profile", "create", name, "--no-skills", "--description", description],
                check=True, capture_output=True, text=True, timeout=60, env=run_env(hermes_home),
            )
        except subprocess.CalledProcessError as e:
            detail = e.stderr.strip() or e.stdout.strip()
            if not pre_existing and not is_scaffolded(home):
                raise SystemExit(f"ERROR: '{HERMES_BIN} profile create {name}' failed: {detail}")
            # The home was already on disk, so an "already exists" refusal is expected and
            # harmless — the caller overlays the template onto it either way, which is what
            # happened before this gate existed. Still worth a line: a home Hermes has not
            # registered may not be selectable as `hermes -p <name>`.
            log(f"'{HERMES_BIN} profile create {name}' failed against an existing home ({detail}); continuing")
        except subprocess.TimeoutExpired:
            raise SystemExit(f"ERROR: 'hermes profile create {name}' timed out after 60s")
        except OSError as e:
            # `hermes` not on PATH or not executable. The entrypoint calls this
            # script with `|| echo WARN ...`, so an uncaught traceback here is
            # noise in the container log rather than a clear cause; SystemExit
            # keeps the failure to one actionable line.
            raise SystemExit(f"ERROR: could not execute 'hermes' to create profile {name}: {e}")
    if not home.is_dir():
        raise SystemExit(f"ERROR: expected profile home not found after create: {home}")
    share_npm_cache(home / PROCESS_HOME, hermes_home)
    return home


def share_npm_cache(process_home: Path, hermes_home: Path, reclaim: bool = False) -> None:
    """Make `process_home`/.npm a symlink to the one npm cache under `hermes_home`.

    Never creates `process_home`: Hermes gives a subprocess that HOME only when the
    directory exists, so creating it would move where the profile keeps its gcloud
    and kube state. An existing ~/.npm symlink stays, and a cache line in .npmrc wins
    over ~/.npm. A real ~/.npm directory is the old per-profile cache. With `reclaim`,
    it is moved aside, the link takes its place, and then the moved copy is deleted,
    so a delete that fails leaves an orphan directory, never a home with no link.
    Each move goes to a new name (NPM_RECLAIM_STEM and a random UUID), so an orphan,
    or a file something else put at the old fixed name, never sits where the next
    move lands. The next run with `reclaim` deletes every orphan directory with the
    prefix, before anything else. One that another start-up is still moving into is
    deleted too, which is harmless: that copy is deleted anyway, and a rename onto
    a missing name still succeeds. With `reclaim`, a home left without the link
    gets one log line naming what is at ~/.npm. Only the start-up sweep sets `reclaim`, because a process of the
    profile can be using the directory at any other time. On an install with more
    than one replica, a pod that has not restarted yet can still be using it during
    the sweep; no shipped agent runs an npx MCP server. The platform-agent image has
    no npm or npx, so such a server starts only from a package already in this cache,
    which Hermes runs directly for an unpinned `npx -y <pkg>`, without a new integrity
    check. A package changed in the shared cache stays for every profile: after a
    suspected compromise, clear `<agentHome>/.cache/npm`, not only the profile.
    """
    if not process_home.is_dir():
        return
    link = process_home / NPM_HOME_CACHE
    shared = hermes_home / NPM_SHARED_CACHE
    try:
        # Also when the link exists: npm fails on every command when its cache is a dangling link.
        shared.mkdir(parents=True, exist_ok=True)
        if reclaim:
            for orphan in sorted(process_home.glob(NPM_RECLAIM_GLOB)):
                # Left by an earlier start-up whose delete failed or that stopped
                # before the link. A file or symlink with the prefix is not ours
                # and no longer blocks anything, so it stays.
                if _is_reclaim_dir(orphan):
                    _delete_reclaimed_npm_cache(orphan)
        if link.is_symlink():
            if reclaim and not _points_at(link, shared):
                log(f"WARN: left npm in {process_home} as it is: ~/.npm is {_symlink_shape(link)} "
                    f"({os.readlink(link)}), not the shared cache {shared}")
            return
        if link.exists():
            if not (reclaim and link.is_dir()):
                if reclaim:
                    log(f"WARN: left npm in {process_home} as it is: ~/.npm is not a directory, so it is not replaced by the shared cache {shared}")
                return
            aside = process_home / f"{NPM_RECLAIM_STEM}{uuid.uuid4().hex}"
            link.rename(aside)
            link.symlink_to(os.path.relpath(shared.resolve(), process_home.resolve()), target_is_directory=True)
            log(f"pointed npm in {process_home} at the shared cache {shared}")
            _delete_reclaimed_npm_cache(aside)
            return
        link.symlink_to(os.path.relpath(shared.resolve(), process_home.resolve()), target_is_directory=True)
        log(f"pointed npm in {process_home} at the shared cache {shared}")
    except OSError as exc:
        log(f"WARN: could not point npm in {process_home} at the shared cache {shared} ({exc})")


def _points_at(link: Path, target: Path) -> bool:
    """Whether the symlink `link` resolves to `target`, which exists.

    RuntimeError too: before Python 3.13, resolve(strict=True) raises it, not
    OSError, for a symlink loop, and the sweep must not stop at one home.
    """
    try:
        return link.resolve(strict=True) == target.resolve(strict=True)
    except (OSError, RuntimeError):
        return False


def _symlink_shape(link: Path) -> str:
    """How a ~/.npm symlink that is not the shared cache looks, for the sweep's log line."""
    try:
        link.stat()
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "a symlink loop"
        if exc.errno == errno.ENOENT:
            return "a dangling symlink"
        # ENOTDIR, EACCES and the rest: the target is there but cannot be reached.
        return f"a symlink whose target cannot be reached ({exc.strerror})"
    return "a symlink to somewhere other than the shared cache"


def _is_reclaim_dir(path: Path) -> bool:
    """Whether `path` is a directory the sweep named, or an older image's fixed name."""
    name = path.name
    if name != NPM_RECLAIM_PREFIX and not NPM_RECLAIM_MOVED_RE.fullmatch(name):
        return False
    return path.is_dir() and not path.is_symlink()


def _delete_reclaimed_npm_cache(aside: Path) -> None:
    """Delete an old per-profile npm cache that share_npm_cache moved to `aside`.

    A failure is logged with the directory and left for the next start-up sweep.
    """
    try:
        size = sum((Path(root) / name).lstat().st_size for root, _, names in os.walk(aside) for name in names)
        shutil.rmtree(aside)
    except OSError as exc:
        log(f"WARN: could not delete the old per-profile npm cache {aside} ({exc}); the next start-up tries again")
        return
    log(f"reclaimed the per-profile npm cache {aside} ({size} bytes)")


def read_json(path: Path) -> object | None:
    """Parse `path` as JSON, or None if it is absent, unreadable, or malformed.

    None is "no usable prior state", and every caller treats that as "let the
    image's copy stand". A half-written jobs.json must not take the profile's
    whole cron roster down with it.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# The Hermes cron off-switch's persistent mark (#5625), as the entrypoint's
# hermes_cron_yield_mark.py writes it on a job whose built-in AgentSchedule
# runs it (MARK_FIELD/MARK_VALUE in deploy/docker/patches/cron_off_gate.py;
# tests hold the copies equal). merge_cron_store and suspend_cron_jobs keep a
# job that carries it off, whatever the image ships, while the operator's list
# still marks it (yield_mark_holds), so a rollback to an image without the
# off-switch's gate doesn't run it beside its schedule. It only ever holds a
# job off; clearing it returns the job to the image's value.
YIELD_MARK_FIELD = "disabled_by"
YIELD_MARK_VALUE = "kube-agents-hermes-cron"
# Beside the mark: the job's enabled before the mark set it false, which the
# lift gives back (MARK_PRIOR_FIELD in cron_off_gate.py). While a shipped job
# stays marked, each sync refreshes it to the enabled it would write without
# the mark, so a lift gives back today's value, not the one at first mark
# (#10537).
YIELD_MARK_PRIOR_FIELD = "enabled_before_yield_mark"

# Where deploy/docker/Dockerfile installs the off-switch's gate, whose reader is
# the one way the operator's yield list is read; the variable is for tests.
YIELD_GATE_ENV = "KUBE_AGENTS_HERMES_CRON_GATE"
DEFAULT_YIELD_GATE = "/opt/hermes/tools/cron_off_gate.py"
_yield_gates: dict = {}


def load_yield_gate(path: str | None = None):
    """The installed tools/cron_off_gate.py as a module, or None when there is none."""
    path = path or os.environ.get(YIELD_GATE_ENV) or DEFAULT_YIELD_GATE
    if path not in _yield_gates:
        module = None
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location("cron_off_gate", path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = module  # its dataclass looks the module up while it is defined
                spec.loader.exec_module(module)
        except Exception:  # noqa: BLE001 - no gate: nothing yields, so no mark holds
            module = None
        _yield_gates[path] = module
    return _yield_gates[path]


def yield_profile_for_home(home: Path | str | None, gate=None) -> str | None:
    """The profile whose ids apply to the cron store under ``home``, by the gate's
    own rule (cron_off_gate.profile_for_home): a named profile's home
    ($HERMES_HOME/profiles/<name>) is that profile; the front door's home, or
    any other, is None, which takes the operator's top-level ids alone. The
    home is resolved first, as Hermes resolves its own before the gate reads
    it, so a symlinked profile home is named by its target here too. ``gate``
    is the gate module a caller already loaded (the mark step's ``--gate``);
    without one, the image's own is loaded."""
    if gate is None:
        gate = load_yield_gate()
    if gate is None or home is None:
        return None
    try:
        return gate.profile_for_home(os.path.realpath(home))
    except Exception:  # noqa: BLE001 - an older gate without profiles: top-level ids alone
        return None


def yield_profile_for_store(store: Path | str | None) -> str | None:
    """As yield_profile_for_home, for the store's own path (<home>/cron/jobs.json)."""
    if store is None:
        return None
    return yield_profile_for_home(Path(store).parent.parent)


def yield_mark_holds(job_id: str, profile: str | None = None) -> bool:
    """Whether a mark on ``job_id`` in ``profile``'s store still holds a job off.

    ``profile`` is the store's profile (yield_profile_for_home); None is the
    front door's store, which takes the operator's top-level ids alone, never
    a profile's. Only while the operator's mounted list marks that id for that
    store, or can't be read (an unreadable list fails towards no double run,
    and is loud: the gate warns and the gauge reports it). With no list, or one
    that doesn't mark the id there, a mark is not honoured: a ``disabled_by``
    planted on the agent-writable volume then turns nothing off, and the
    image's ``enabled`` stands.
    """
    gate = load_yield_gate()
    if gate is None:
        return False
    try:
        listed = gate.read_yield_list()
        if listed.state == gate.STATE_UNREADABLE:
            return True
        return listed.active and job_id in listed.ids_for(profile).mark_ids
    except Exception:  # noqa: BLE001 - the reader never raises; a sync must not either
        return False


def yield_mark_lift_pending(job_id: str, profile: str | None = None) -> bool:
    """Whether a job carrying the mark in ``profile``'s store is due to have it
    lifted in the running pod: the operator's list can be read and, for that
    store, neither yields nor marks it. Exactly when the due scan's lift
    (cron_off_gate._reenable_unmarked) acts, which only a job the list doesn't
    yield reaches, so a tick spawned for it has work to do; an unreadable or
    absent list never lifts, and a job still yielded keeps its mark until the
    entrypoint's lift at the next start."""
    gate = load_yield_gate()
    if gate is None:
        return False
    try:
        listed = gate.read_yield_list()
        ids = listed.ids_for(profile)
        return listed.active and job_id not in ids.yield_ids and job_id not in ids.mark_ids
    except Exception:  # noqa: BLE001 - the reader never raises; a spawn filter must not either
        return False


def _yield_marked(job: object, profile: str | None = None) -> bool:
    return (
        isinstance(job, dict)
        and job.get(YIELD_MARK_FIELD) == YIELD_MARK_VALUE
        and yield_mark_holds(str(job.get("id", "")), profile)
    )


def merge_cron_store(
    image: object, live: object, only_ids: tuple[str, ...] | None = None, profile: str | None = None
) -> object:
    """Overlay the image's cron definitions onto the volume's cron store.

    `cron/jobs.json` is two things in one file. The job definitions —
    schedule, prompt, skills, `enabled` — are image-owned, and an upgrade has
    to be able to change them; that is the whole reason the entrypoint force-
    syncs this directory. But the same file is where the scheduler records
    runtime state (`last_run` and friends), and where an operator's own jobs
    live. A straight copytree took all three, on every pod restart: a job
    added through the operator vanished, and every run's history went with
    it. Losing `last_run_at` is the sharp edge — for a one-shot that field
    *is* the already-ran guard (`_recoverable_oneshot_run_at` returns None
    once it is set), so erasing it makes the job eligible all over again and
    it runs a second time. Recurring jobs fail the other way: a wiped
    `next_run_at` is recomputed from *now*, always landing on a future
    occurrence, which throws away the stale past timestamp the scheduler's
    catch-up window needs. A merely-late daily audit is then skipped rather
    than caught up.

    The rule is per key, which needs no list of "state" fields to keep in step
    with Hermes: **the image wins every key it ships, and every key it does not
    ship is left as the volume had it.** `enabled: false` in the image
    therefore disables a job (the documented way to turn a watchdog off), while
    `last_run`, which no shipped entry carries, survives. Jobs on the volume
    with no counterpart in the image are kept as they are.

    That last rule is also the limit: nothing here can tell an operator's own
    job from one this release deleted, so *removing* an entry from the shipped
    roster does not stop it firing on a cluster that already has it — it only
    ends the image's ability to hold it off. Retire a watchdog by shipping
    `enabled: false` and leaving the entry in place; an id is safe to drop from
    the roster only once every live cluster has merged that disabled form,
    because from then on the volume's copy stays off on its own. The five
    unrunnable watchdogs were retired that way before being deleted here.

    `only_ids` narrows the image side to the ids it names; every other shipped
    job is treated as if the image did not carry it, so the volume's copy — or
    its deliberate absence — stands. The default profile needs that, because
    two of the jobs it ships **delete themselves**: `bootstrap_delivery.py`
    calls `remove_job` on the onboarding pair on a run after the one that
    delivers the report. Merging that roster unfiltered would resurrect both
    on every pod restart, only for the delivery job to find the old
    `.bootstrap_completed` marker and remove both again on its first tick.
    Naming the ids keeps the force-merge to the entries whose definition the
    image genuinely owns; the platform profile passes nothing here and merges
    its whole roster as before.

    `profile` is the store's profile for the Hermes cron off-switch's mark
    (yield_profile_for_home; None for the front door's store).
    """
    if not isinstance(image, dict) or not isinstance(live, dict):
        return image
    merged = {**live, **{k: v for k, v in image.items() if k != "jobs"}}
    image_jobs = image.get("jobs")
    if not isinstance(image_jobs, list):
        return merged
    if only_ids is not None:
        allowed = set(only_ids)
        image_jobs = [
            j for j in image_jobs if isinstance(j, dict) and str(j.get("id", "")) in allowed
        ]

    raw_live = live.get("jobs")
    live_jobs = [j for j in raw_live if isinstance(j, dict)] if isinstance(raw_live, list) else []
    live_by_id = {str(j["id"]): j for j in live_jobs if j.get("id")}

    out: list[object] = []
    for job in image_jobs:
        existing = live_by_id.get(str(job.get("id", ""))) if isinstance(job, dict) else None
        if existing is None:
            out.append(job)
            continue
        # Image fields first so the file still reads in the shipped order; the
        # volume contributes only the keys the image is silent about.
        refreshed = {**job, **{k: v for k, v in existing.items() if k not in job}}
        if _yield_marked(existing, profile):
            # What this merge would write without the mark: the image's value
            # (suspend_cron_jobs, which runs next, applies the suspensions).
            refreshed[YIELD_MARK_PRIOR_FIELD] = bool(job.get("enabled", True))
            refreshed["enabled"] = False
        out.append(refreshed)

    shipped = {str(j.get("id", "")) for j in image_jobs if isinstance(j, dict)}
    for j in live_jobs:
        if str(j.get("id", "")) not in shipped:
            if isinstance(j, dict) and "risk" not in j:
                out.append({**j, "risk": DEFAULT_LEGACY_CRON_RISK})
            else:
                out.append(j)
    merged["jobs"] = out
    return merged


def backfill_cron_store(store: object) -> object:
    """Backfill DEFAULT_LEGACY_CRON_RISK onto unannotated jobs in a cron store.

    Pure transform: returns a fresh dict when changes are needed, without
    mutating the caller's input.
    """
    if not isinstance(store, dict):
        return store
    raw_jobs = store.get("jobs")
    if not isinstance(raw_jobs, list):
        return store
    out: list[object] = []
    changed = False
    for j in raw_jobs:
        if isinstance(j, dict) and "risk" not in j:
            out.append({**j, "risk": DEFAULT_LEGACY_CRON_RISK})
            changed = True
        else:
            out.append(j)
    if not changed:
        return store
    return {**store, "jobs": out}


def backfill_cron_file(path: Path) -> bool | None:
    """Backfill DEFAULT_LEGACY_CRON_RISK into a cron/jobs.json file if present.

    Atomic rewrite using a .tmp sibling and os.replace, matching _merge_after_overlay.
    Returns True if the file was modified, False if it needed nothing, and None when
    the store could not be read or rewritten: the entrypoint runs this on a pass it
    stamps as finished only when every step finished, so "nothing to do" and "could
    not" have to be told apart.
    """
    with cron_jobs_lock(path.parent):
        data = read_json(path)
        if data is None:
            if path.exists():
                log(f"WARN: could not read cron store {path}; its jobs were not backfilled")
                return None
            return False
        backfilled = backfill_cron_store(data)
        if backfilled == data:
            return False
        try:
            scratch = path.with_name(path.name + ".tmp")
            scratch.write_text(json.dumps(backfilled, indent=2) + "\n", encoding="utf-8")
            os.replace(scratch, path)
            return True
        except OSError as exc:
            log(f"WARN: could not backfill cron store {path}: {exc}")
            return None


def retire_cron_jobs(store: object, retire_ids: tuple[str, ...]) -> object:
    """Delete the named ids from a cron store outright.

    `merge_cron_store` can only ever *hold a job off* — it has no way to tell an
    operator's own job from one this release dropped, so it keeps every entry the
    image is silent about. That is the right default, and it is also why retiring
    a watchdog normally takes two releases: ship `enabled: false`, wait for every
    live volume to merge it, then delete the entry.

    This is the escape hatch for the case that rule cannot cover: an id that has
    to stop firing on volumes that already have it *enabled*, in one release,
    because something else has taken over its work. Deleting the shipped entry
    alone would strand the volume's copy at `enabled: true` — still firing, and
    now with the image unable to reach it. That is how the same audit ends up
    running twice: once from the roster it moved to, once from the copy nobody
    can turn off.

    Naming an id here asserts the image owns it. An operator's job that happens
    to share the name goes with it, which is why the entrypoint's list is
    hand-maintained and short rather than derived from what the image stopped
    shipping.
    """
    if not retire_ids or not isinstance(store, dict):
        return store
    jobs = store.get("jobs")
    if not isinstance(jobs, list):
        return store
    doomed = set(retire_ids)
    kept = [
        j for j in jobs if not (isinstance(j, dict) and str(j.get("id", "")) in doomed)
    ]
    if len(kept) == len(jobs):
        return store
    return {**store, "jobs": kept}


def parse_cron_suspend(text: str) -> dict | None:
    """Read the operator's suspend setting; None when `text` is empty.

    Exits on a document it cannot read, before anything is overlaid: the caller's
    whole overlay is skipped for this start (the entrypoint warns), so the
    volume's roster stays as the last start wrote it, and a profile not yet
    scaffolded is not created. Guessing "nothing suspended" instead would start
    every job an operator turned off. The operator always writes a readable
    document; this guards a hand-set variable.
    """
    if not text.strip():
        return None
    try:
        setting = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"ERROR: --cron-suspend is not JSON: {exc}")
    overrides = setting.get(CRON_SUSPEND_OVERRIDES_KEY, {}) if isinstance(setting, dict) else None
    if (
        not isinstance(overrides, dict)
        # A key this does not know is a misspelled one: read as absent, it would be
        # the "nothing suspended" guess.
        or not set(setting).issubset({CRON_SUSPEND_ALL_KEY, CRON_SUSPEND_OVERRIDES_KEY})
        or not isinstance(setting.get(CRON_SUSPEND_ALL_KEY, False), bool)
        or not all(isinstance(v, bool) for v in overrides.values())
    ):
        raise SystemExit(
            f"ERROR: --cron-suspend must be an object with only a boolean {CRON_SUSPEND_ALL_KEY} "
            f"and a {CRON_SUSPEND_OVERRIDES_KEY} object of booleans"
        )
    return {
        CRON_SUSPEND_ALL_KEY: setting.get(CRON_SUSPEND_ALL_KEY, False),
        CRON_SUSPEND_OVERRIDES_KEY: overrides,
    }


def suspend_cron_jobs(
    store: object, image: object, setting: dict | None, profile: str | None = None
) -> object:
    """Apply the operator's schedule setting to the image's cron jobs.

    The image decides `enabled` (`merge_cron_store`); this is the one thing an
    install may say on top of it. For ordinary jobs, a job runs only when the
    image enables it and the setting doesn't suspend it: an override naming its
    id decides, and with none, `suspendAll` does. A retired tombstone (`enabled:
    false` without `opt_in: true`) can never be started by an override. An opt-in
    job (`enabled: false`, `opt_in: true`) stays disabled by default (including
    under `suspendAll: false`) and runs only when an override explicitly sets
    `suspend: false` for its id. Lifting an override returns the job to the
    image's value on the next start. Jobs the image doesn't ship (an operator's
    own) are left alone, as is every key but `enabled`. A job carrying the
    Hermes cron off-switch's mark (YIELD_MARK_FIELD) that the operator's list
    still marks for this store (`profile`, as merge_cron_store takes it) stays
    off, and the enabled the mark replaced (YIELD_MARK_PRIOR_FIELD) is set to
    what this computes, so the lift gives back today's value.
    """
    if setting is None or not isinstance(store, dict) or not isinstance(image, dict):
        return store
    jobs, image_jobs = store.get("jobs"), image.get("jobs")
    if not isinstance(jobs, list) or not isinstance(image_jobs, list):
        return store
    shipped = {str(j.get("id", "")): j for j in image_jobs if isinstance(j, dict) and j.get("id")}
    overrides = setting[CRON_SUSPEND_OVERRIDES_KEY]
    out: list[object] = []
    for job in jobs:
        image_job = shipped.get(str(job.get("id", ""))) if isinstance(job, dict) else None
        if image_job is None:
            out.append(job)
            continue
        job_id = str(job["id"])
        if image_job.get("opt_in") is True:
            enabled = job_id in overrides and overrides[job_id] is False
        else:
            suspended = overrides.get(job_id, setting[CRON_SUSPEND_ALL_KEY])
            enabled = bool(image_job.get("enabled", True)) and not suspended
        if _yield_marked(job, profile):
            # Held off by the mark: refresh what it replaced to what this
            # would write without it, the image's value with the setting
            # applied, so the lift gives back today's value (#10537).
            out.append({**job, YIELD_MARK_PRIOR_FIELD: enabled, "enabled": False})
        else:
            out.append({**job, "enabled": enabled})
    return {**store, "jobs": out}


def _suspend_after_overlay(home: Path, template_dir: Path, setting: dict | None) -> None:
    """Apply `suspend_cron_jobs` to the roster the overlay left on the volume.

    The merge already applies it in its one write, so this pass changes a file
    only where the merge did not run: on a first scaffold the volume had no
    roster, the image's copy lands as shipped, and it has to be held off just
    the same.
    """
    if setting is None:
        return
    profile = yield_profile_for_home(home)
    for relative in MERGE_PATHS:
        parts = relative.split("/")
        destination = home.joinpath(*parts)
        current = read_json(destination)
        suspended = suspend_cron_jobs(current, read_json(template_dir.joinpath(*parts)), setting, profile)
        if current is None or suspended == current:
            continue
        try:
            scratch = destination.with_name(destination.name + ".tmp")
            scratch.write_text(json.dumps(suspended, indent=2) + "\n", encoding="utf-8")
            os.replace(scratch, destination)
        except OSError as exc:
            # Loud, and not raised, as in _merge_after_overlay: the rest of the
            # overlay is still worth having. What is lost is the suspension.
            log(f"WARN: could not suspend jobs in {relative}; they run as the image ships them ({exc})")


def _merge_after_overlay(
    home: Path,
    template_dir: Path,
    names: tuple[str, ...],
    prior: dict[str, object],
    cron_job_ids: tuple[str, ...] | None = None,
    cron_retire_ids: tuple[str, ...] = (),
    cron_suspend: dict | None = None,
) -> None:
    """Restore the merged form of every MERGE_PATHS entry the copy just replaced.

    Done after the copy rather than instead of it: the copy is what creates the
    file on a first scaffold, and re-deriving the merge from contents read
    *before* the copy keeps this a pure add-on to the existing behaviour.

    The retire pass runs last, on the merged result, because the ids it deletes
    are by definition ones the image no longer ships — `merge_cron_store` will
    have carried the volume's copies through untouched, which is exactly what
    has to be undone. The operator's suspend setting goes on in the same write
    (`suspend_cron_jobs`), so no file ever holds the merge without it.
    """
    profile = yield_profile_for_home(home)
    for relative, previous in prior.items():
        parts = relative.split("/")
        if parts[0] not in names:
            continue
        source = template_dir.joinpath(*parts)
        if not source.is_file():
            continue
        destination = home.joinpath(*parts)
        with cron_jobs_lock(destination.parent) if parts[0] == "cron" else contextlib.nullcontext():
            image = read_json(source)
            merged = suspend_cron_jobs(
                retire_cron_jobs(merge_cron_store(image, previous, cron_job_ids, profile), cron_retire_ids),
                image,
                cron_suspend,
                profile,
            )
            try:
                # Temp file and os.replace, not a plain write: a torn jobs.json is
                # a profile with no cron roster at all, and this runs during
                # start-up on a volume that may be mid-restart.
                scratch = destination.with_name(destination.name + ".tmp")
                scratch.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
                os.replace(scratch, destination)
            except OSError as exc:
                # The image's copy is already in place, so the profile still runs;
                # what is lost is the run history. Say so rather than fail the
                # whole start-up over it.
                log(f"WARN: could not merge {relative}; image copy stands ({exc})")


def overlay_template(
    home: Path,
    template_dir: Path,
    plugins_dir: Path | None = None,
    items: tuple[str, ...] | None = None,
    cron_job_ids: tuple[str, ...] | None = None,
    cron_retire_ids: tuple[str, ...] = (),
    cron_suspend: dict | None = None,
) -> None:
    """Copy a baked template onto a profile home (overwrites).

    If `items` is given, only those top-level names are overlaid; otherwise the
    entire template directory content is copied. Optionally overlays shared
    plugins (otel, etc.) into <home>/plugins for observability parity.

    Everything named in `MERGE_PATHS` is the exception: it is read first,
    overwritten with the rest, and then rewritten as a merge of the two. See
    `merge_cron_store` for why a file can be both image-owned and runtime state,
    and what `cron_job_ids` narrows that merge to; `cron_retire_ids` names the
    ids to delete from the volume outright (see `retire_cron_jobs`), and
    `cron_suspend` the operator's setting that holds shipped jobs off (see
    `suspend_cron_jobs`).
    """
    if not template_dir.is_dir():
        raise SystemExit(f"ERROR: template dir not found: {template_dir}")
    names = tuple(items) if items is not None else tuple(p.name for p in template_dir.iterdir())
    for item_name in names:
        if item_name == "cron":
            continue
        src = template_dir / item_name
        if not src.exists():
            continue
        dest = home / item_name
        if src.is_dir():
            shutil.copytree(src, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dest)

    if "cron" in names:
        with cron_jobs_lock(home / "cron"):
            prior = {
                relative: contents
                for relative in MERGE_PATHS
                if (contents := read_json(home.joinpath(*relative.split("/")))) is not None
            }
            src = template_dir / "cron"
            if src.exists():
                dest = home / "cron"
                if src.is_dir():
                    shutil.copytree(src, dest, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dest)
            _merge_after_overlay(home, template_dir, names, prior, cron_job_ids, cron_retire_ids, cron_suspend)
            _suspend_after_overlay(home, template_dir, cron_suspend)
    if plugins_dir and plugins_dir.is_dir():
        try:
            shutil.copytree(plugins_dir, home / "plugins", dirs_exist_ok=True)
        except (shutil.Error, OSError) as exc:
            # Reported, not raised, for the reason _merge_after_overlay gives.
            # The plugins are observability parity — hermes_otel and friends —
            # and they are the LAST thing this function does, but an exception
            # here still leaves the caller's `|| echo WARN` as the only handler,
            # and the entrypoint reads that as "the whole scaffold failed". It
            # did not: the persona, config, skills, cron and governance above
            # all landed. shutil.Error in particular is a *collection* of
            # per-file failures that copytree accumulates and raises at the end,
            # so the tree is as complete as it was going to get either way.
            # The entrypoint re-runs this copy on every start, so a transient
            # failure self-heals on the next boot.
            log(f"WARN: could not overlay plugins into {home / 'plugins'}; "
                f"this profile may be missing observability plugins ({exc})")


def main() -> None:
    ap = argparse.ArgumentParser(description="Create and overlay a Hermes profile from a template.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--name", help="Named profile under $HERMES_HOME/profiles to create and overlay.")
    # The `default` profile IS $HERMES_HOME — it has no entry under profiles/ and
    # `hermes profile create` does not make it — so the only way to give it the
    # same image-tracking overlay the named profiles get is to name its home
    # directly and skip registration. The entrypoint uses this to merge the Chat
    # Agent's cron/jobs.json, which `cp -ru` can never refresh: the ticker
    # rewrites that file constantly, so the volume's copy always looks newer than
    # the image's and a newly shipped job would never land on an existing PVC.
    group.add_argument("--home", help="Overlay directly onto this home; skips profile registration.")
    group.add_argument(
        "--backfill-cron",
        help="Backfill default risk tier onto a cron/jobs.json file directly without overlaying.",
    )
    group.add_argument(
        "--share-npm-cache",
        action="store_true",
        help=(
            "Point npm in $HERMES_HOME/home and every profile's home at one shared cache, "
            "and remove each old per-profile cache (see share_npm_cache)."
        ),
    )
    ap.add_argument("--template", default="", help="Baked template dir to overlay onto the profile home.")
    ap.add_argument("--description", default="", help="Profile description (surfaced in discovery).")
    ap.add_argument("--plugins", default="", help="Optional shared plugins dir to overlay for observability.")
    ap.add_argument(
        "--items",
        default="",
        help="Space-separated template entries (files or dirs) to overlay; default overlays the whole template.",
    )
    ap.add_argument(
        "--cron-jobs",
        default="",
        help=(
            "Space-separated cron job ids the image may force onto the volume's roster; "
            "default merges every job the image ships (see merge_cron_store)."
        ),
    )
    ap.add_argument(
        "--cron-retire",
        default="",
        help=(
            "Space-separated cron job ids to delete from the volume's roster outright, "
            "for jobs this release moved elsewhere (see retire_cron_jobs)."
        ),
    )
    ap.add_argument(
        "--cron-suspend",
        default="",
        help=(
            "The operator's suspend setting for the image's cron jobs, as the JSON document "
            "in KUBE_AGENTS_BUILTIN_SCHEDULES; empty applies none (see suspend_cron_jobs)."
        ),
    )
    args = ap.parse_args()
    cron_suspend = parse_cron_suspend(args.cron_suspend)
    hermes_home = Path(os.environ.get("HERMES_HOME", DEFAULT_HERMES_HOME))

    if args.share_npm_cache:
        for process_home in (hermes_home / PROCESS_HOME, *profiles_base(hermes_home).glob(f"*/{PROCESS_HOME}")):
            share_npm_cache(process_home, hermes_home, reclaim=True)
        return

    if args.backfill_cron:
        target = Path(args.backfill_cron)
        if not target.is_file():
            raise SystemExit(f"ERROR: --backfill-cron target not found: {target}")
        if backfill_cron_file(target) is None:
            raise SystemExit(f"ERROR: --backfill-cron could not read or rewrite {target}")
        return

    if not args.template:
        raise SystemExit("ERROR: --template is required when scaffolding or overlaying a profile.")

    if args.home:
        home = Path(args.home)
        if not home.is_dir():
            raise SystemExit(f"ERROR: --home is not a directory: {home}")
    else:
        home = ensure_profile(args.name, args.description, hermes_home)
    overlay_template(
        home,
        Path(args.template),
        Path(args.plugins) if args.plugins else None,
        tuple(args.items.split()) or None,
        tuple(args.cron_jobs.split()) or None,
        tuple(args.cron_retire.split()),
        cron_suspend,
    )
    print(str(home))


if __name__ == "__main__":
    main()

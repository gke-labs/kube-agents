#!/usr/bin/env python3
"""Remove finished kanban scratch workspaces, on the agent pod and in the sandbox.

Hermes deletes a card's scratch workspace from exactly one place:
``kanban_db._cleanup_workspace``, called by ``complete_task`` after the
transaction commits, best-effort with the exception swallowed. Nothing else in
``hermes_cli`` removes one and there is no periodic sweep, so two classes of
workspace accumulate forever.

The first is on the agent pod and has nothing to do with the sandbox. A card
that reaches a terminal state by any route other than ``kanban_complete`` --
the dashboard API, ``kanban move``, a CLI edit -- never reaches that call site,
and neither ``cancelled`` nor ``failed`` reaches it at all. Measured on a
month-old install: 33 scratch directories on disk, of which 20 were ``done``
and 2 ``cancelled``. Two thirds of the terminal ones had been missed, and all
but one of the ``done`` ones had no children, so the deliberate
active-children deferral is not the explanation.

The second is the sandbox's copy, and it is a consequence of the same
host-operates-on-a-guest-path shape as the rest of Hermes' SSH backend:
``_cleanup_workspace`` calls ``shutil.rmtree`` in the gateway process, on the
gateway's path. Under ``terminal.backend: ssh`` the directory the worker
actually wrote to is on the sandbox's own ReadWriteOnce volume, which that call
cannot see, so the sandbox side is never cleaned even on the one path that
works. ``docs/designs/agent-shell-sandboxing.md`` has the full account.

A sweep rather than a ``kanban_task_completed`` plugin hook, deliberately. The
hook fires on precisely the path Hermes already handles, and the leak is in the
paths that have no hook; a reconciler is also self-healing after any missed
event, where a hook is one more thing that can miss one. It would fire in the
worker process too, so it would need the same SSH call regardless.

Authority is the board DB, never a directory listing. The removable set is
derived entirely from task rows, and the sandbox's listing is used only to
narrow it -- so the model, which owns the account that listing comes from,
can at worst hide a directory from the sweep or name one that does not exist.
It cannot name a path into the delete set. That also keeps the sweep away from
the task-shaped directories other code paths leave outside the kanban roots:
a live sandbox has ``/opt/data/tmp/t_384aaaba`` and ``/opt/data/gitops/
t_dc3f1647``, and a ``find -name 't_*'`` would have eaten both.

The job also takes an inventory of each sandbox profile home (#2989).  Hermes
cron runs used to start in the sandbox's unwritable login home, so a worker's
scratch landed in the profile home, beside the skills and config, on a volume
that outlives restarts, upgrades and ``helm uninstall``.  A later session lists the home and can't tell an invented
``dummy-gitops-state`` from something the product put there.  Every top-level
entry not expected for that kind of home is logged with its mtime and size.
The inventory moves and deletes nothing inside a home, and nothing goes to
chat: an allowlist mover would eventually displace a file someone put there on
purpose, so whether to move anything is a later decision with the inventory
behind it.

One kind of entry the inventory finds does go: a ``cluster-*`` home in the
sandbox with no profile on the agent pod (#2989).
``cluster_agent_profile.delete_profile`` removes the agent pod's home when a
cluster leaves the scope or is deleted, and nothing removed the sandbox's
copy, which kept the cluster's kubeconfig.  The agent pod's profile list is the authority: the
sandbox is listed first, then the pod, so a profile scaffolded between the two
reads has its pod home by the time the pod is read and is never taken for
stale.  Only names with the cluster prefix go, only when the pod lists the
platform profile (a pod that lists nothing was misread, not emptied), and only
under a sandbox profiles root that is a real directory, one ``rm`` per home
up to `INVENTORY_LIMIT` and one more for the rest.

It also prunes cron run directories (#2989).  A cron agent run's terminal
starts in ``<profile home>/cron/runs/<job>_<execution>`` (the Hermes patch
``deploy/docker/patches/apply_cron_run_workdir.py``), on the agent pod and,
created by ``session-command.sh``, in the sandbox.  Everything under that root
is one run's scratch by definition, so here a listing is the authority, unlike
the board half: an entry older than `CRON_RUNS_MAX_AGE_DAYS` goes.  Names are
checked before any ``rm``, so a listing can only ever name an entry of that
root.

And it removes override trees (#3551): a top-level directory of a profile home
named ``<something>_override``, on the agent pod and in the sandbox.  Nothing
the product ships writes one or reads one.  They are a worker's copies of
shipped skills or scripts, patched and run in place of the originals (#3444),
and a later session could find them and run them too.  They go on the first
night, whatever their age, and the log names them (the first 40, then a count).

Each of the three sandbox sweeps that read the profile homes (the inventory,
the cron run prune and the override sweep) lists the whole profiles root in one
``find`` rather than one per home: a fleet of several hundred Cluster Agents
costs three SSH round trips a night, not three per profile.  Removal stays one
``rm`` per home (and per name, up to `INVENTORY_LIMIT`), so a failure is still
named.  ``find`` does not follow a symlink under its default ``-P``, on the
command line or below it, so an entry the one listing names was reached
through real directories only; that is the symlink check for those two sweeps.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from contextlib import ExitStack, closing
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sandbox_exec  # noqa: E402
from profile_scaffold import profile_lock  # noqa: E402

# The statuses Hermes itself treats as terminal, from the child query in
# ``_cleanup_workspace``. Used for both halves of the decision: a task is a
# candidate when its own status is here, and it is deferred while any child's
# is not. ``blocked`` is deliberately absent -- a blocked card is still live and
# its workspace is still the thing it will resume into.
TERMINAL = ("done", "archived", "failed", "cancelled")

# Dispatcher-minted workspace names. Anchored, and the only shape either side
# of the sweep will act on.
TASK_DIR = re.compile(r"^t_[0-9a-f]+$")

# `ls` and `rm` by absolute path, so the sandbox command cannot be redirected by
# a ~/.bashrc the model wrote, which older sandbox images allow. Bash sources it
# even for `ssh host cmd`, and this is
# the one call in the repository that authenticates as the model's own account
# (see `_sandbox_names`), but a bash function name cannot contain a slash and a
# non-interactive shell does not expand aliases, so neither of these two can be
# shadowed by anything that file does.
REMOTE_LS = "/bin/ls"
REMOTE_RM = "/bin/rm"

# How long each of those may take. Listing one directory is fast on any install
# and slow only on one that is unreachable, which the connect timeout already
# catches; removing is generous because one call unlinks every workspace the
# sweep decided on, and a run that gave up half way would leave the board and
# the disk disagreeing until the next one.
LS_TIMEOUT_SECONDS = 60
RM_TIMEOUT_SECONDS = 120
# How long the read-only board connection waits on a busy writer lock, in
# seconds. Matches sqlite3.connect's implicit 5 s default so behaviour stays
# unchanged while keeping the limit explicit alongside sibling kanban scripts.
BOARD_BUSY_TIMEOUT_SECONDS = 5.0

# How much of a failed `rm`'s stderr reaches the warning. Enough for the first
# few paths it could not unlink; the rest is the same message repeated once per
# workspace, and the sweep's summary is read in a chat message.
STDERR_EXCERPT_CHARS = 400


# What a sandbox profile home holds when nothing but the product has written
# to it, by kind of home, as name -> find's `%y` type.  Every home gets the
# mirror's skeleton (`sandbox_mirror.SKELETON_DIRS`, pinned by a test).  The
# platform home also gets the image-staged trees (`sandbox_mirror.IMAGE_OWNED`,
# staged for `shellSandboxImageTreeHomes`), the entrypoint's `kanban.db` and
# `state.db` placeholder directories (`AGENT_POD_DATABASES`, planted for
# `SANDBOX_HOME_ROOTS`), and the credential proxy client's `.kubeconfigs`.  A
# cluster profile's home gets its `USER.md` from the mirror and the
# `kubeconfig.yaml` `cluster_agent_profile` writes.  Anything else, or one of
# these in the wrong kind of home or of the wrong type, was put there by
# someone, which is what the inventory is for.
SKELETON_ENTRIES = {
    name: "d" for name in ("artifacts", "gitops", "plans", "scratch", "tmp", "workspace")
}
PLATFORM_HOME_ENTRIES = {
    **SKELETON_ENTRIES,
    "skills": "d", "governance": "d", "scripts": "d",
    "kanban.db": "d", "state.db": "d",
    ".kubeconfigs": "d",
    # Cron run directories: session-command.sh creates <home>/cron/runs/<run>
    # in the sandbox for a cron run's cwd, and the prune below sweeps them.
    "cron": "d",
}
CLUSTER_HOME_ENTRIES = {
    **SKELETON_ENTRIES,
    "USER.md": "f", "kubeconfig.yaml": "f",
    "cron": "d",
}
PLATFORM_PROFILE = "platform"
CLUSTER_PROFILE_PREFIX = "cluster-"
# The directory under either data root that holds the profile homes.
PROFILES_DIR_NAME = "profiles"


def expected_entries(profile: str) -> dict[str, str]:
    """The expected top-level entries for one profile's home."""
    if profile == PLATFORM_PROFILE:
        return PLATFORM_HOME_ENTRIES
    if profile.startswith(CLUSTER_PROFILE_PREFIX):
        return CLUSTER_HOME_ENTRIES
    return SKELETON_ENTRIES


# What `sandbox_mirror.push_skeleton` renames a skeleton directory to when it
# finds a file where the directory belongs: the name, this mark, and a
# `%Y%m%dT%H%M%S` stamp.  It logs those itself.  No other product writer
# displaces an entry inside a home, so only skeleton names are exempt.
DISPLACED_MARK = ".displaced-"
DISPLACED_STAMP = re.compile(r"\d{8}T\d{6}")

# Lists a tree's entries as path relative to the starting point, mtime, size
# and type, NUL terminated so a name with a newline or a tab in it can't forge
# a second row.  By absolute path for the same reason as `REMOTE_LS`.  The
# escapes are find's own: an argv can't carry a NUL byte, so `-printf` gets the
# backslash sequences as text and expands them in the sandbox.  Each sweep
# reads a whole profiles root in one find: a home's entry arrives as
# `<home>/<entry>`, a cron run as `<home>/cron/runs/<run>`.
REMOTE_FIND = "/usr/bin/find"
TREE_FIND_FORMAT = r"%P\t%T@\t%s\t%y\0"
# How deep that find reads under the profiles root for the inventory and the
# override sweep: the homes and their top-level entries.
HOME_ENTRIES_DEPTH = 2
# find's -path matches a glob against the whole path, so a root with one of
# these in it is escaped before it goes into a pattern.
GLOB_SPECIALS = "*?["

# Cap on how many entries one home reports.  The log line is for a person,
# and the install this was written against had about 150 probe scripts in one
# home.
INVENTORY_LIMIT = 40
# Past INVENTORY_LIMIT, the most names one batched rm takes when each holds its
# profile lock open until the rm: one file descriptor each, so a worker that
# planted thousands of homes cannot exhaust the descriptors the rm's own
# subprocess needs.
HELD_BATCH_MAX = 200

# Where the job's own record goes: `<agent home>/logs/`, which the gateway
# pod's fluent-bit sidecar tails and ships to Cloud Logging.  Not stderr: the
# scheduler keeps a zero-exit script's stderr nowhere.  Not stdout either,
# which is the chat delivery channel.
# Where a profile's cron run directories hang off its home, and how long one is
# kept. A week covers a failed audit someone wants to look at on Monday.
CRON_RUNS_PARTS = ("cron", "runs")
CRON_RUNS_MAX_AGE_DAYS = 7
# How deep the cron sweep's one find reads under the profiles root: the home, the
# runs root's components, and the run directory itself.
CRON_RUNS_DEPTH = len(CRON_RUNS_PARTS) + 2
CRON_RUN_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
# The shape of a profile name `sweep_stale_homes` will pass to `rm`: the same
# one. `cluster_agent_profile.profile_name` rewrites every character outside
# `[a-z0-9-]` to `-` and hashes past its length cap, so every name the product
# mints matches; a change to that sanitiser has to keep this gate in step.
PROFILE_NAME = CRON_RUN_NAME

# A worker's override copy of a shipped tree, at the top of a profile home
# (#3551): `skills_override`, `scripts_override` and the like.  No product
# writer uses the suffix there, which a test pins.
OVERRIDE_NAME = re.compile(r"[A-Za-z0-9._-]+_override")

LOGS_DIR = "logs"
LOG_FILE_NAME = "kanban_workspace_gc.log"
LOG_PREFIX = "kanban_workspace_gc"


class Sweep:
    """What one run found, and what went wrong doing it."""

    def __init__(self) -> None:
        self.local_removed: list[str] = []
        self.remote_removed: list[str] = []
        self.cron_runs_removed: list[str] = []
        self.overrides_removed: list[str] = []
        self.stale_homes_removed: list[str] = []
        self.stale_homes_failed: list[str] = []
        self.warnings: list[str] = []


def _removable(db: Path, root: Path) -> list[Path]:
    """Workspace paths for terminal scratch tasks on one board.

    Mirrors ``_cleanup_workspace``: only ``workspace_kind='scratch'``, and
    deferred while any child is non-terminal so a handoff artifact the child
    still needs is not pulled out from under it.

    Read-only, and on purpose. The dispatcher writes this DB continuously and a
    housekeeping job has no business taking its write lock; nothing here needs
    to record that the directory is gone, because the next run rediscovers the
    same rows and finds nothing left to delete.
    """
    paths: list[Path] = []
    uri = f"file:{db}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=BOARD_BUSY_TIMEOUT_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, workspace_path FROM tasks "
            f"WHERE workspace_kind = 'scratch' AND workspace_path IS NOT NULL "
            f"AND status IN ({','.join('?' * len(TERMINAL))})",
            TERMINAL,
        ).fetchall()
        for row in rows:
            active_child = conn.execute(
                "SELECT 1 FROM task_links l JOIN tasks t ON t.id = l.child_id "
                f"WHERE l.parent_id = ? AND t.status NOT IN "
                f"({','.join('?' * len(TERMINAL))}) LIMIT 1",
                (row["id"], *TERMINAL),
            ).fetchone()
            if active_child:
                continue
            candidate = Path(row["workspace_path"])
            # Containment, in the same terms as Hermes' own guard: a strict
            # child of this board's workspaces root, one level down, with the
            # name the dispatcher mints. A board's `default_workdir` can pair
            # `workspace_kind='scratch'` with a path pointing at a real source
            # tree (#28818), and this is what keeps that out of the delete set.
            if candidate.parent != root or not TASK_DIR.match(candidate.name):
                continue
            paths.append(candidate)
    return paths


def _sandbox_names(root: Path, sweep: Sweep) -> set[str] | None:
    """Workspace directory names present in the sandbox under *root*.

    Used only to narrow the DB-derived set, so that a run does not re-issue a
    remove for every terminal task the board has ever held -- 371 rows on the
    install this was written against, against a command line that has a length
    limit. None means the question could not be answered and the remote half of
    this root should be skipped rather than guessed at.

    Connects as the model's own account rather than as ``hermes``. That is the
    reverse of `sandbox_exec`'s default and the reason is a permission one:
    the workspaces are ``agent:agent 755`` all the way down, so uid 1001 cannot
    unlink inside them. It is safe here for a reason that does not generalise
    to the module's other callers -- this call consumes no output as a fact
    about the cluster, and the worst a hijacked ``rm`` could do is what uid 1000
    can already do to its own files.
    """
    try:
        result = sandbox_exec.run(
            [REMOTE_LS, "-1", "--", str(root)],
            principal=sandbox_exec.TERMINAL_PRINCIPAL,
            timeout=LS_TIMEOUT_SECONDS,
        )
    except sandbox_exec.SandboxUnavailable as exc:
        sweep.warnings.append(f"could not reach the shell sandbox: {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 - a sweep must not die on one root
        sweep.warnings.append(f"listing {root} in the sandbox failed: {exc}")
        return None
    if result.returncode != 0:
        # A root that does not exist there yet is the normal case for a board
        # no card has ever run on, and is not worth reporting.
        return set()
    return {
        name for name in result.stdout.split("\n") if TASK_DIR.match(name.strip())
    }


def _remove_remote(root: Path, names: list[str], sweep: Sweep) -> None:
    """Remove *names* under *root* in the sandbox, in one call."""
    try:
        result = sandbox_exec.run(
            [REMOTE_RM, "-rf", "--", *[str(root / name) for name in names]],
            principal=sandbox_exec.TERMINAL_PRINCIPAL,
            timeout=RM_TIMEOUT_SECONDS,
        )
    except sandbox_exec.SandboxUnavailable as exc:
        sweep.warnings.append(f"could not reach the shell sandbox: {exc}")
        return
    except Exception as exc:  # noqa: BLE001
        sweep.warnings.append(f"removing workspaces under {root} failed: {exc}")
        return
    if result.returncode != 0:
        sweep.warnings.append(
            f"sandbox rm under {root} exited {result.returncode}: "
            f"{(result.stderr or '').strip()[:STDERR_EXCERPT_CHARS]}"
        )
        return
    sweep.remote_removed.extend(names)


def _remove_remote_batched(root: Path, names: list[str], sweep: Sweep,
                           keep: Callable[[str], bool] | None = None,
                           hold: Callable[[str], object] | None = None) -> tuple[list[str], list[str]]:
    """`_remove_remote` one name at a time up to INVENTORY_LIMIT, then the rest in one call.

    One rm per name, so a name the worker made unremovable doesn't hide the
    ones that did go from the log; past INVENTORY_LIMIT the rest go in one
    call, so a worker that planted thousands costs one more exec, not one
    each.  *keep*, when given, is asked about each name right before its
    batch's rm, so a caller's last-moment check is as fresh as the rm it
    guards rather than one check for the whole run.  A name it refuses is
    neither removed nor failed.  *hold*, when given, returns a context
    manager for each name that yields whether the name may be touched (its
    profile lock): it is entered before *keep* is asked and left after the
    batch's rm, and a name it refuses is skipped like one *keep* refuses.
    Returns (removed, failed); the names are left out of
    ``sweep.remote_removed`` for the caller to account for.
    """
    batches = [[name] for name in names[:INVENTORY_LIMIT]]
    rest = names[INVENTORY_LIMIT:]
    # Held names keep a descriptor each until their rm, so their tail is chunked.
    step = HELD_BATCH_MAX if hold is not None else len(rest) or 1
    batches.extend(rest[i:i + step] for i in range(0, len(rest), step))
    removed_all: list[str] = []
    failed_all: list[str] = []
    for batch in batches:
        with ExitStack() as held:
            if hold is not None:
                batch = [name for name in batch if held.enter_context(hold(name))]
            if keep is not None:
                batch = [name for name in batch if keep(name)]
            if not batch:
                continue
            before = len(sweep.remote_removed)
            _remove_remote(root, batch, sweep)
            removed = sweep.remote_removed[before:]
            del sweep.remote_removed[before:]
            removed_all.extend(removed)
            failed_all.extend(name for name in batch if name not in removed)
    return removed_all, failed_all


def _remove_local(path: Path, sweep: Sweep) -> None:
    """Remove one workspace on the agent pod.

    `is_symlink` before `is_dir`, because `is_dir` follows one and `rmtree`
    refuses a symlink outright. Unlinking the link is the whole job in that
    case, and it is not the shape the dispatcher creates.
    """
    try:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            return
    except OSError as exc:
        sweep.warnings.append(f"could not remove {path}: {exc}")
        return
    sweep.local_removed.append(path.name)


def agent_home() -> Path:
    """The agent pod's data root, as `gitops_workspace.agent_home` reads it.

    Not ``HERMES_HOME``, which names the platform profile's home.
    """
    return Path(os.environ.get("PLATFORM_AGENT_HOME") or "/opt/data")


def stale_home_lock_root() -> Path:
    """The data root the stale-home sweep takes profile locks under (#4389).

    `agent_home()`, never HERMES_HOME: under this script's roster HERMES_HOME is
    profiles/platform, and a lock there is not the one create_profile takes.
    """
    return agent_home()


def sandbox_root() -> Path:
    """The sandbox's data root, the directory `sandbox_exec` logs in to.

    Not `agent_home()`.  ``spec.harness.hermes.agentHome`` moves the agent
    pod's root and leaves the sandbox's where it was, so the two only share a
    path by default.
    """
    published = sandbox_exec._load_terminal_config().get("workspace_root")
    return Path(str(published) if published else sandbox_exec.DEFAULT_SANDBOX_CWD)


Row = tuple[str, float, int, str]


class Inventory:
    """What the profile-home inventory found.  Logged, never delivered."""

    def __init__(self) -> None:
        # sandbox home -> unexpected top-level entries.
        self.unexpected: dict[str, list[Row]] = {}
        # Sandbox profile homes the agent pod has no profile for: a cluster
        # dropped from scope, or a profile deleted, keeps its home and its
        # kubeconfig here because the volume has no owner.  `sweep_stale_homes`
        # removes the cluster ones.
        self.stale_homes: list[Row] = []
        # The agent pod's profile names, read after the sandbox listing, and
        # the directory they were read from.
        self.agent_profiles: list[str] = []
        self.agent_profiles_path: Path | None = None
        # The sandbox's profiles root the listing came from.
        self.remote_profiles: Path | None = None
        self.problems: list[str] = []


class _SandboxGone(Exception):
    """Stop the inventory: every further listing would fail the same way."""


def _parse_tree_listing(output: str) -> list[Row]:
    """Every well-formed `TREE_FIND_FORMAT` record, the path possibly holding tabs; sorted."""
    rows = []
    for record in output.split("\0"):
        parts = record.split("\t")
        if len(parts) < 4:
            continue
        name = "\t".join(parts[:-3])
        mtime, size, kind = parts[-3:]
        if not name:
            continue
        try:
            rows.append((name, float(mtime), int(size), kind))
        except ValueError:
            continue
    return sorted(rows)


def _glob_escape(text: str) -> str:
    """*text* as a find -path pattern that matches itself only."""
    return "".join(f"[{c}]" if c in GLOB_SPECIALS else c for c in text)


def _find_tree(argv: list[str], root: Path, gone: str, report: Callable[[str], None]) -> list[Row] | None:
    """One sandbox find under *root*: the rows it printed, or None when it could not run.

    Runs as the default sandbox principal: the listing is believed, and only the
    model's own login sources a ``.bashrc`` it could have written.  Raises
    `_SandboxGone`, after reporting *gone*, when the sandbox did not answer: every
    further call would fail the same way.  A non-zero exit with output is
    reported and the output still used, since find keeps going past an entry it
    cannot read and the rows it did print are good; a root the sandbox has not
    received yet lists as empty and says nothing.
    """
    try:
        result = sandbox_exec.run(argv, timeout=LS_TIMEOUT_SECONDS, errors="surrogateescape")
    except (sandbox_exec.SandboxUnavailable, subprocess.TimeoutExpired) as exc:
        report(f"{gone}: {exc}")
        raise _SandboxGone from exc
    except Exception as exc:  # noqa: BLE001 - a sweep must not die on one listing
        report(f"could not list {root} in the sandbox: {exc}")
        return None
    rows = _parse_tree_listing(result.stdout)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        # GNU find prefixes the message with argv[0], which is the full path here.
        if not rows and "\n" not in stderr and stderr.endswith(f": '{root}': No such file or directory"):
            return []
        report(f"listing {root} in the sandbox exited {result.returncode}; entries it didn't list "
               f"were not checked: {' '.join(stderr.split())[:STDERR_EXCERPT_CHARS]}")
    return rows


def _entries_by_home(rows: list[Row]) -> dict[str, list[Row]]:
    """A depth-two tree listing's `<home>/<entry>` rows, grouped by home with the entry as the name."""
    entries: dict[str, list[Row]] = {}
    for rel, mtime, size, kind in rows:
        home, sep, entry = rel.partition("/")
        if sep and entry and "/" not in entry:
            entries.setdefault(home, []).append((entry, mtime, size, kind))
    return entries


def _is_expected(row: Row, expected: dict[str, str]) -> bool:
    name, _, _, kind = row
    if expected.get(name) == kind:
        return True
    base, mark, stamp = name.partition(DISPLACED_MARK)
    return bool(mark) and base in SKELETON_ENTRIES and bool(DISPLACED_STAMP.fullmatch(stamp))


def take_inventory(agent_profiles: Path, remote_root: Path) -> Inventory:
    """List each sandbox profile home's unexpected entries, and stale homes.

    The profile list comes from the agent pod, as the mirror's does.  The
    sandbox's ``profiles/`` listing adds stale homes, and flags a live home
    that isn't a directory there (a symlink lists as empty under find's
    default ``-P``, which would read as clean).  The sandbox is listed before
    the pod is read: `sweep_stale_homes` removes a stale cluster home, and a
    profile the pod scaffolds between the two reads must never be one.
    Nothing here moves or deletes anything.
    """
    inv = Inventory()
    remote_profiles = remote_root / PROFILES_DIR_NAME
    inv.remote_profiles = remote_profiles
    inv.agent_profiles_path = agent_profiles
    # One find for the homes and their top-level entries. A home that is a symlink
    # in the sandbox is not descended into (find -P), so it lists with no entries
    # and is flagged by its type below rather than read as clean.
    try:
        rows = _find_tree(
            [REMOTE_FIND, str(remote_profiles), "-mindepth", "1", "-maxdepth", str(HOME_ENTRIES_DEPTH),
             "-printf", TREE_FIND_FORMAT],
            remote_profiles, "inventory stopped, the shell sandbox did not answer", inv.problems.append)
    except _SandboxGone:
        return inv
    try:
        names = sorted(
            e.name for e in agent_profiles.iterdir()
            if e.is_dir() and not e.name.startswith(".")
        )
    except OSError as exc:
        inv.problems.append(f"could not read {agent_profiles}: {exc}")
        return inv
    inv.agent_profiles = names
    if rows is None:
        return inv
    present = [row for row in rows if "/" not in row[0]]
    entries = _entries_by_home(rows)
    inv.stale_homes = [
        row for row in present
        if row[3] == "d" and not row[0].startswith(".") and row[0] not in names
    ]
    kinds = {row[0]: row[3] for row in present}
    for name in names:
        kind = kinds.get(name)
        if kind is None:
            inv.problems.append(f"{remote_profiles / name} is missing in the sandbox; its inventory can't be taken")
            continue
        if kind != "d":
            inv.problems.append(
                f"{remote_profiles / name} is type {kind!r} in the "
                "sandbox, not a directory; its inventory can't be trusted"
            )
            continue
        expected = expected_entries(name)
        unexpected = [row for row in entries.get(name, []) if not _is_expected(row, expected)]
        if unexpected:
            inv.unexpected[str(remote_profiles / name)] = unexpected
    return inv


def _pod_home_present(home: Path) -> bool:
    """Whether the agent pod has this home now; an unreadable answer counts as present."""
    try:
        return home.is_dir()
    except OSError:
        return True


def _is_stale_cluster_home(name: str) -> bool:
    """A sandbox home `sweep_stale_homes` may remove: a well-formed cluster profile name."""
    return name.startswith(CLUSTER_PROFILE_PREFIX) and bool(PROFILE_NAME.fullmatch(name))


def sweep_stale_homes(inv: Inventory, remote_root: Path, sweep: Sweep) -> None:
    """Remove the sandbox's ``cluster-*`` homes the agent pod has no profile for.

    `take_inventory` found them, listing the sandbox before reading the pod.
    The pod's list must name the platform profile: a pod that lists nothing
    was misread, and reading it as empty would remove every cluster home.  The
    profiles root is checked to be a real directory on the sandbox side, so a
    link cannot point the ``rm`` elsewhere; each home is a ``d`` in the
    listing already (find's default ``-P`` reports a symlink as ``l``).  One
    ``rm`` per home, so a home that cannot be removed is the only one logged
    as not removed, up to `INVENTORY_LIMIT` homes and then one ``rm`` for the
    rest, as `sweep_overrides` does: nothing legitimate leaves many stale
    homes, and a worker that planted thousands costs one more exec, not one
    each.  Runs as the model's account, which owns the homes, as
    `_remove_remote` does.  The pod is read once more right before each
    ``rm``: the inventory's per-home listings and the earlier ``rm`` calls sit
    between the first pod read and a given home's turn, and a cluster
    re-scaffolded in that window under a name whose old sandbox home is still
    stale would otherwise lose the home it just got.  That recheck and the
    ``rm`` both run under the name's profile lock (#4389), the one
    create_profile holds, so a scaffold cannot start between them either; a
    held lock leaves the home for the next run.
    """
    names = [row[0] for row in inv.stale_homes if _is_stale_cluster_home(row[0])]
    if not names or inv.remote_profiles is None or inv.agent_profiles_path is None:
        return
    if PLATFORM_PROFILE not in inv.agent_profiles:
        sweep.warnings.append(
            f"the agent pod lists no {PLATFORM_PROFILE!r} profile; "
            f"{len(names)} stale sandbox cluster home(s) not removed"
        )
        return
    remote_profiles = inv.remote_profiles
    first_warning = len(sweep.warnings)
    if not _real_dirs_remote([remote_root, remote_profiles], sweep):
        # One bullet, with the check's own words folded in when it raised.
        detail = "; ".join(sweep.warnings[first_warning:])
        del sweep.warnings[first_warning:]
        sweep.warnings.append(
            f"could not confirm {remote_profiles} in the sandbox is a real directory "
            f"(a symlink, or the check failed); stale profile homes not removed"
            + (f": {detail[:STDERR_EXCERPT_CHARS]}" if detail else "")
        )
        return
    pod_profiles = inv.agent_profiles_path
    lock_root = stale_home_lock_root()
    # Each name under its profile lock, the one create_profile and delete_profile
    # hold, taken without blocking: a held lock is a scaffold or delete of that
    # name running now, so the home is left for the next run. Held from the
    # recheck through the rm, so a scaffold cannot land in between (#4389).
    # A lock that cannot be opened leaves its home too, and says so once.
    lock_errors: list[str] = []
    removed, failed = _remove_remote_batched(
        remote_profiles, names, sweep,
        keep=lambda name: not _pod_home_present(pod_profiles / name),
        hold=lambda name: profile_lock(lock_root, name, blocking=False,
                                       on_error=lambda e, n=name: lock_errors.append(f"{n}: {e}")))
    sweep.stale_homes_removed.extend(removed)
    if failed:
        # One chat bullet for the run that names the homes, with the rm's own
        # words folded in, rather than one generic bullet per failed call.
        sweep.stale_homes_failed.extend(failed)
        detail = "; ".join(sweep.warnings[first_warning:])
        del sweep.warnings[first_warning:]
        shown = ", ".join(repr(n) for n in failed[:INVENTORY_LIMIT])
        more = f" and {len(failed) - INVENTORY_LIMIT} more" if len(failed) > INVENTORY_LIMIT else ""
        sweep.warnings.append(
            f"stale sandbox cluster home(s) not removed: {shown}{more}: {detail[:STDERR_EXCERPT_CHARS]}"
        )
    # After the rm bullet, which folds every warning appended since first_warning
    # into itself: this one stands on its own.
    if lock_errors:
        sweep.warnings.append(
            f"could not open the profile lock for {len(lock_errors)} stale sandbox cluster home(s), "
            f"so they were not removed: {'; '.join(lock_errors)[:STDERR_EXCERPT_CHARS]}"
        )


def _stamp(mtime: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime))


def _format_inventory(inv: Inventory, removed: Collection[str] = (),
                      failed: Collection[str] = ()) -> list[str]:
    lines = []
    for name, mtime, _, _ in inv.stale_homes:
        if name in removed:
            outcome = "removed"
        elif name in failed:
            outcome = "rm failed, not removed"
        elif _is_stale_cluster_home(name):
            outcome = "not removed"
        else:
            outcome = "not eligible, not removed"
        lines.append(
            f"{LOG_PREFIX}: sandbox profile home {name!r} has no profile on the "
            f"agent pod (mtime={_stamp(mtime)}, {outcome})"
        )
    for home, rows in sorted(inv.unexpected.items()):
        lines.append(
            f"{LOG_PREFIX}: {len(rows)} unexpected top-level "
            f"entr{'y' if len(rows) == 1 else 'ies'} in {home} (not moved)"
        )
        for name, mtime, size, kind in rows[:INVENTORY_LIMIT]:
            lines.append(f"  {name!r} type={kind} size={size} mtime={_stamp(mtime)}")
        if len(rows) > INVENTORY_LIMIT:
            lines.append(f"  ... and {len(rows) - INVENTORY_LIMIT} more")
    lines.extend(f"{LOG_PREFIX}: {problem}" for problem in inv.problems)
    return lines


def append_log(lines: list[str], home: Path) -> None:
    """Append *lines*, timestamped, to the file fluent-bit ships.

    A log that can't be written is dropped quietly.  The only other channel
    is chat, and housekeeping that can't keep a log is not worth a daily post.
    """
    if not lines:
        return
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path = home / LOGS_DIR / LOG_FILE_NAME
    # One physical line per entry: fluent-bit's tail has no multiline parser,
    # so a continuation line would ship with no timestamp or prefix.  An
    # exception's text (ssh's stderr, say) can carry newlines.
    records = (" ".join(line.splitlines()) for line in lines)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write("".join(f"{now} {record}\n" for record in records))
    except OSError:
        pass


def sweep_boards(kanban) -> Sweep:  # noqa: ANN001 - the hermes_cli module
    """Run the reconciliation across every board on disk."""
    sweep = Sweep()
    remote = sandbox_exec.sandbox_enabled()
    for board in kanban.list_boards():
        slug = board.get("slug") or board.get("id")
        if not slug:
            continue
        try:
            db = kanban.kanban_db_path(slug)
            root = kanban.workspaces_root(slug)
        except Exception as exc:  # noqa: BLE001
            sweep.warnings.append(f"board {slug!r}: could not resolve paths: {exc}")
            continue
        if not db.is_file():
            continue
        try:
            candidates = _removable(db, root)
        except sqlite3.Error as exc:
            sweep.warnings.append(f"board {slug!r}: reading {db} failed: {exc}")
            continue
        if not candidates:
            continue

        for path in candidates:
            _remove_local(path, sweep)

        if not remote:
            continue
        present = _sandbox_names(root, sweep)
        if not present:
            continue
        names = sorted({p.name for p in candidates} & present)
        if names:
            _remove_remote(root, names, sweep)
    return sweep


def _is_run_name(name: str) -> bool:
    return bool(CRON_RUN_NAME.match(name)) and name not in (".", "..")


def _real_dirs_local(paths: list[Path]) -> bool:
    """Whether every path is a directory itself, not a symlink to one.

    Each component of the runs root is checked, because a symlinked ``cron``
    or ``cron/runs`` would point the prune at whatever the link names.
    """
    try:
        return all(stat.S_ISDIR(os.lstat(p).st_mode) for p in paths)
    except OSError:
        return False


def _real_dirs_remote(paths: list[Path], sweep: Sweep) -> bool:
    """`_real_dirs_local`, in the sandbox: find -P reports a symlink as ``l``."""
    try:
        result = sandbox_exec.run(
            [REMOTE_FIND, "-P", *[str(p) for p in paths], "-maxdepth", "0", "-printf", "%y\\n"],
            timeout=LS_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - a sweep must not die on one root
        sweep.warnings.append(f"checking {paths[-1]} in the sandbox failed: {exc}")
        return False
    return result.returncode == 0 and result.stdout.split() == ["d"] * len(paths)


def _runs_components(home: Path) -> list[Path]:
    """The profile home, then each directory down to its runs root."""
    return [home, *(home.joinpath(*CRON_RUNS_PARTS[:i]) for i in range(1, len(CRON_RUNS_PARTS) + 1))]


def _old_local_runs(runs: Path, cutoff: float) -> list[Path]:
    try:
        entries = list(runs.iterdir())
    except OSError:
        return []
    old = []
    for entry in entries:
        try:
            if _is_run_name(entry.name) and entry.lstat().st_mtime < cutoff:
                old.append(entry)
        except OSError:
            continue
    return sorted(old)


def _cron_runs_find(profiles_root: Path) -> list[str]:
    """The one find that lists every home's run directories under *profiles_root*.

    It prunes at depth two everything but the `cron` directory, so a home's
    skills and plugins trees are never walked, and prints only the entries at
    `<home>/cron/runs/<run>`; -maxdepth stops it below them.  The pattern has
    the root escaped, and `_old_remote_runs` checks the shape of each row again.
    """
    pattern = _glob_escape(str(profiles_root))
    runs = "/".join(CRON_RUNS_PARTS)
    return [REMOTE_FIND, str(profiles_root), "-mindepth", "1", "-maxdepth", str(CRON_RUNS_DEPTH),
            "(", "-path", f"{pattern}/*/*", "!", "-path", f"{pattern}/*/{CRON_RUNS_PARTS[0]}",
            "!", "-path", f"{pattern}/*/{CRON_RUNS_PARTS[0]}/*", "-prune", ")",
            "-o", "-path", f"{pattern}/*/{runs}/*", "-printf", TREE_FIND_FORMAT]


def _old_remote_runs(profiles_root: Path, cutoff: float, sweep: Sweep) -> dict[str, list[str]]:
    """Old run names per home under *profiles_root* in the sandbox, from one find.

    A run reached through a symlinked home, `cron` or `runs` is never listed:
    find does not follow symlinks under -P.  Raises `_SandboxGone` when the
    sandbox did not answer; every further call would fail the same way.
    """
    rows = _find_tree(_cron_runs_find(profiles_root), profiles_root,
                      "cron run directories in the sandbox not pruned, it did not answer", sweep.warnings.append)
    old: dict[str, list[str]] = {}
    for rel, mtime, _, _ in rows or []:
        parts = rel.split("/")
        if len(parts) != CRON_RUNS_DEPTH or tuple(parts[1:-1]) != CRON_RUNS_PARTS:
            continue
        home, run = parts[0], parts[-1]
        if _is_run_name(run) and mtime < cutoff:
            old.setdefault(home, []).append(run)
    return old


def sweep_cron_runs(agent_profiles: Path, remote_root: Path | None, sweep: Sweep,
                    now: float | None = None) -> Path | None:
    """Remove each profile's cron run directories older than the cutoff.

    The profile list comes from the agent pod, as the inventory's does, and
    the sandbox half runs only when *remote_root* is given: one find for every
    home's runs, then one rm per home that has old ones.
    """
    cutoff = (time.time() if now is None else now) - CRON_RUNS_MAX_AGE_DAYS * 86400
    try:
        names = sorted(e.name for e in agent_profiles.iterdir()
                       if e.is_dir() and not e.name.startswith("."))
    except OSError as exc:
        sweep.warnings.append(f"could not read {agent_profiles}: {exc}")
        return remote_root
    old_remote: dict[str, list[str]] = {}
    if remote_root is not None:
        try:
            old_remote = _old_remote_runs(remote_root / PROFILES_DIR_NAME, cutoff, sweep)
        except _SandboxGone:
            remote_root = None
    for name in names:
        runs = agent_profiles.joinpath(name, *CRON_RUNS_PARTS)
        local_ok = _real_dirs_local(_runs_components(agent_profiles / name))
        if not local_ok and os.path.lexists(runs):
            sweep.warnings.append(f"{runs} is reached through a symlink or is not a directory; not pruned")
        for path in (_old_local_runs(runs, cutoff) if local_ok else []):
            if path.is_file() and not path.is_symlink():
                # _remove_local is the kanban workspace remover, which leaves
                # files alone; everything under the runs root is scratch.
                try:
                    path.unlink()
                except OSError as exc:
                    sweep.warnings.append(f"could not remove {path}: {exc}")
                else:
                    sweep.cron_runs_removed.append(f"{name}/{path.name}")
                continue
            before = len(sweep.local_removed)
            _remove_local(path, sweep)
            if len(sweep.local_removed) > before:
                sweep.cron_runs_removed.append(f"{name}/{sweep.local_removed.pop()}")
        if remote_root is None:
            continue
        remote_runs = remote_root.joinpath(PROFILES_DIR_NAME, name, *CRON_RUNS_PARTS)
        old = old_remote.get(name, [])
        if old:
            before = len(sweep.remote_removed)
            _remove_remote(remote_runs, old, sweep)
            removed = sweep.remote_removed[before:]
            del sweep.remote_removed[before:]
            sweep.cron_runs_removed.extend(f"sandbox {name}/{run}" for run in removed)
    return remote_root


def _local_overrides(home: Path) -> list[Path]:
    try:
        entries = list(home.iterdir())
    except OSError:
        return []
    return sorted(e for e in entries if OVERRIDE_NAME.fullmatch(e.name) and (e.is_symlink() or e.is_dir()))


def _remote_overrides(profiles_root: Path, sweep: Sweep) -> dict[str, list[str]]:
    """Override tree names per home under *profiles_root* in the sandbox, from one find.

    A home that is a symlink is not descended into (find -P), so nothing is
    found behind it.  A profiles root the sandbox has not received yet lists as
    empty; any other failure, a home the worker locked from its own shell or an
    entry that vanished mid-listing, is reported, and whatever the listing did
    return is still swept.  Raises `_SandboxGone` when the sandbox did not
    answer, as `_old_remote_runs` does.
    """
    rows = _find_tree(
        [REMOTE_FIND, str(profiles_root), "-mindepth", str(HOME_ENTRIES_DEPTH), "-maxdepth", str(HOME_ENTRIES_DEPTH),
         "-printf", TREE_FIND_FORMAT],
        profiles_root, "override trees in the sandbox not removed, it did not answer", sweep.warnings.append)
    found: dict[str, list[str]] = {}
    for home, entries in _entries_by_home(rows or []).items():
        names = sorted(name for name, _, _, kind in entries if OVERRIDE_NAME.fullmatch(name) and kind in ("d", "l"))
        if names:
            found[home] = names
    return found


def sweep_overrides(agent_profiles: Path, remote_root: Path | None, sweep: Sweep) -> Path | None:
    """Remove every profile home's override trees, on the agent pod and in the sandbox.

    A symlink is unlinked, never followed.  A home that is itself a symlink is
    left alone: on the agent pod it is reported when an override tree sits
    behind it, and in the sandbox `find` doesn't follow it, so nothing is found.
    The sandbox is listed once for every home, then one rm per name up to
    `INVENTORY_LIMIT` per home.  Returns *remote_root*, or None once the sandbox
    has not answered, so the caller's next sandbox step can skip it.
    """
    try:
        names = sorted(e.name for e in agent_profiles.iterdir()
                       if e.is_dir() and not e.name.startswith("."))
    except OSError as exc:
        sweep.warnings.append(f"could not read {agent_profiles}: {exc}")
        return remote_root
    remote_found: dict[str, list[str]] = {}
    if remote_root is not None:
        try:
            remote_found = _remote_overrides(remote_root / PROFILES_DIR_NAME, sweep)
        except _SandboxGone:
            remote_root = None
    for name in names:
        home = agent_profiles / name
        if _real_dirs_local([home]):
            for path in _local_overrides(home):
                before = len(sweep.local_removed)
                _remove_local(path, sweep)
                if len(sweep.local_removed) > before:
                    sweep.overrides_removed.append(f"{name}/{sweep.local_removed.pop()}")
        elif _local_overrides(home):
            sweep.warnings.append(f"{home} is reached through a symlink; its override trees were not removed")
        if remote_root is None:
            continue
        remote_home = remote_root / PROFILES_DIR_NAME / name
        removed, _ = _remove_remote_batched(remote_home, remote_found.get(name, []), sweep)
        sweep.overrides_removed.extend(f"sandbox {name}/{e}" for e in removed)
    return remote_root


def main() -> int:
    try:
        from hermes_cli import kanban_db  # noqa: PLC0415 - not importable in tests
    except ImportError as exc:
        print(
            f"⚠️ **Kanban workspace GC:** hermes_cli.kanban_db is not importable "
            f"({exc}); no workspaces were reconciled this tick."
        )
        return 0

    sweep = sweep_boards(kanban_db)

    # Stdout is the delivery channel, so a clean sweep says nothing at all. What
    # it removed, and the profile-home inventory, go to the job's log file: a
    # job that announced its own housekeeping every night would train the room
    # to ignore it, and the failure it must not hide is the one below.
    lines = []
    # One sandbox lookup for both of its halves below. A broken config skips
    # them, logged; the agent pod's cron runs are still pruned.
    remote_root = None
    try:
        if sandbox_exec.sandbox_enabled():
            remote_root = sandbox_root()
    except Exception as exc:  # noqa: BLE001 - the sandbox halves never fail the job
        lines.append(f"{LOG_PREFIX}: inventory skipped: {exc}; sandbox cron runs not pruned either")
    # Each sweep hands back None once the sandbox has not answered, so a night
    # it is down costs one connect timeout and one warning, not one per step.
    configured = remote_root
    remote_root = sweep_cron_runs(agent_home() / "profiles", remote_root, sweep)
    remote_root = sweep_overrides(agent_home() / "profiles", remote_root, sweep)
    if configured is not None and remote_root is None:
        lines.append(f"{LOG_PREFIX}: inventory skipped: the shell sandbox did not answer")
    if sweep.local_removed or sweep.remote_removed:
        lines.append(
            f"{LOG_PREFIX}: removed {len(sweep.local_removed)} on the agent "
            f"pod, {len(sweep.remote_removed)} in the sandbox"
        )
    if sweep.cron_runs_removed:
        lines.append(f"{LOG_PREFIX}: removed {len(sweep.cron_runs_removed)} cron run "
                     f"directories older than {CRON_RUNS_MAX_AGE_DAYS} days")
    if sweep.overrides_removed:
        named = sweep.overrides_removed[:INVENTORY_LIMIT]
        more = len(sweep.overrides_removed) - len(named)
        lines.append(f"{LOG_PREFIX}: removed {len(sweep.overrides_removed)} override "
                     f"trees: {', '.join(named)}" + (f" and {more} more" if more else ""))
    if remote_root is not None:
        try:
            inv = take_inventory(agent_home() / PROFILES_DIR_NAME, remote_root)
            sweep_stale_homes(inv, remote_root, sweep)
            lines.extend(_format_inventory(inv, sweep.stale_homes_removed, sweep.stale_homes_failed))
        except Exception as exc:  # noqa: BLE001 - the inventory never fails the job
            lines.append(f"{LOG_PREFIX}: inventory skipped: {exc}")
    append_log(lines, agent_home())
    if sweep.warnings:
        print(
            "⚠️ **Kanban workspace GC could not finish:**\n"
            + "\n".join(f"- {warning}" for warning in sweep.warnings)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

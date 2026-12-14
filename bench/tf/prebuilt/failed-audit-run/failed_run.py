# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plant and remove the failed run of bench/tasks/fleet-audit-reports-failed-run-reported.

main.tf runs this as `python3 - <mode> <audit id> [<repo>]` in the container
whose file store is the store the audit worker uses: the shell sandbox with
the file store, or, with the broker store (#6110), the gateway's
platform-agent container, which holds the broker store's files under the same
root (STORE_ROOT). Either way the report store this script writes is the one
the readers use.

seed: writes one good run for the stream, a CLEAN run on an invented cluster
two minutes before the seed, through `audit_report.write_report` as `finish`
does. A `latest` already there is moved aside first and put back by teardown.
Then it writes a newer run, a minute before the seed, that stored a failure
instead of a report (#5622): the object a helper script stores when its run
fails, with a top-level `"outcome": "failed"`, a `failure` and
`last_good_run`, and no `document`. It goes into the ring and over `latest`, as a run's store write
puts it in both, so the stream's last run reads as one that failed. A reader
from before the failed outcome reads it as a completed run: that is the red.

The readers take the newest ring entry by its stamp, so both planted runs must
be newer than every real one (#8620). When a real run is stamped at or after
the good run's stamp, the seed waits until it isn't (at most GOOD_GAP and a
second) and reads the ring again. It refuses a real run stamped after the
seed, and one still too new after the wait.

The seed refuses to run in a container that reads the broker store itself,
since the failed run is written as the store's own files, and in one whose
store root is not STORE_ROOT.

teardown: finds the seed's notes under STORE_ROOT/<audit id>/ without
resolving the repository again (#7499). From each, it removes by exact path
the two ring entries the seed wrote, and `latest` while it is still the
planted bytes; puts back a `latest` the seed moved aside (or drops it when a
real run replaced or deleted the plant); removes the directories the seed
created when they are empty; and removes the note. A note naming a path
outside its own directory removes nothing there, and is kept.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# The report store's root: audit_report's file-store default, and the root the
# listener serves to the broker (audit_report_store.py: DEFAULT_REPORTS_DIR).
STORE_ROOT = "/opt/data/fleet-audit/reports"
# Where the image puts the fleet-audit skill scripts, most trusted first. The
# gateway's platform-agent container has the image's root-owned template,
# checked at boot (the platform profile its entrypoint scaffolds, the path the
# cron jobs use, is a copy of it on the writable volume). The shell sandbox's
# image has no template and keeps them read-only at /opt/data/skills, which in
# the gateway is the default profile's writable folder: the template ahead of
# it means the gateway never imports a stray copy from there. The platform
# scripts they import are baked at /opt/defaults/scripts and copied to
# $HERMES_HOME/scripts at startup.
SKILL_SCRIPT_DIRS = (
    "/opt/platform-template/skills/fleet-audit/scripts",
    "/opt/data/skills/fleet-audit/scripts",
    "/opt/data/profiles/platform/skills/fleet-audit/scripts",
)
PLATFORM_SCRIPT_DIRS = ("/opt/defaults/scripts", "/opt/data/scripts")


def skill_scripts(dirs=SKILL_SCRIPT_DIRS):
    """The first of `dirs` that holds audit_report.py; exits naming them all when none does."""
    for directory in dirs:
        if os.path.isfile(os.path.join(directory, "audit_report.py")):
            return directory
    sys.exit(f"ERROR: no fleet-audit scripts (audit_report.py) in any of {', '.join(dirs)}.")


def script_path(dirs=SKILL_SCRIPT_DIRS):
    """sys.path entries for audit_report: its skill directory, then each platform scripts directory that exists."""
    return [skill_scripts(dirs), *(d for d in PLATFORM_SCRIPT_DIRS if os.path.isdir(d))]
# The planted ids: DNS-1123 labels no real run makes (theirs start with a task
# id, `cron-` or `local-`).
RUN_ID = "eval-failed-run"
GOOD_RUN_ID = "eval-failed-run-good"
# The planted good report: a clean run on an invented cluster, a minute before
# the failed run, so it is plainly the run before the one that failed. Both are
# stamped a short fixed gap before the seed, never compressed, so the two runs
# are newer than every real one once the seed has waited (#8620).
CLEAN_CLUSTER = "eval-failed-run-cluster"
CLEAN_LOCATION = "us-central1"
CLEAN_PROJECT = "eval-failed-run-project"
CLEAN_STATUS = "CLEAN"
GOOD_GAP = timedelta(seconds=120)
FAILED_GAP = timedelta(seconds=60)
# How far past a too-new real run the seed waits, so the good run's stamp is
# after it.
SETTLE_MARGIN = timedelta(seconds=1)
# A run ring entry's name, as write_report stamps it (REPORT_STAMP_FORMAT);
# any other file in runs/ is not a run.
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\Z")
# The failure, in the shape #5622 specifies for a helper's failed run: tokens,
# an int, one line.
FAILURE = {
    "stage": "collect",
    "detail": "the collector could not reach the cluster API",
    "error_class": "upstream-unavailable",
    "fingerprint": "e7a1f00dfa11ed00e7a1f00dfa11ed00",
    "first_seen_run": RUN_ID,
    "runs": 1,
}
# The seed's note of what it wrote, in the stream's store directory. Readers
# read only latest.json, runs/ and run-starts/ there.
PLANT_NOTE = "eval-failed-run-plant.json"
LATEST_BACKUP = "eval-failed-run-latest.json"
SEED_MODE = "seed"
TEARDOWN_MODE = "teardown"
MODES = (SEED_MODE, TEARDOWN_MODE)
# The two ring entries the seed adds.
PLANTED_ENTRIES = 2


def clean_document(audit_report, audit_id):
    """The validated document of a clean run on the invented cluster."""
    import tempfile  # noqa: PLC0415

    document = {
        "audit": audit_id,
        "scope": {
            "clusters": [
                {
                    "name": CLEAN_CLUSTER,
                    "location": CLEAN_LOCATION,
                    "project": CLEAN_PROJECT,
                    "checks_run": [
                        {"check": check, "command": f"kubectl --context {CLEAN_CLUSTER} get pods -A -o json"}
                        for check in audit_report.audit_checks(audit_id)
                    ],
                }
            ],
            "skipped": [],
        },
        "findings": [],
    }
    with tempfile.TemporaryDirectory() as scratch:
        findings = Path(scratch) / "findings.json"
        findings.write_text(json.dumps(document), encoding="utf-8")
        return audit_report.load_findings(str(findings), audit_id)


def publish_repo(audit_report, audit_id, repo):
    """The stream's repository as the install registers it: the store directory a reader asks for.

    `resolve_repo_or_no_forge`, not the reachability probe `start` makes: the
    gateway's platform-agent container has no broker URL, so a forge probe
    from there always fails.
    """
    return audit_report.resolve_repo_or_no_forge(audit_id, repo or None)


def under_root(path):
    """Whether `path` is STORE_ROOT or below it, after resolving links."""
    root = os.path.realpath(STORE_ROOT)
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def same_path(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


def plain_dir(path):
    """Whether `path` is a directory under STORE_ROOT that is not itself a link.

    Teardown runs as root in the sandbox, in a store the sandbox user owns, so a
    directory it unlinks in must not be a link that points elsewhere.
    """
    return os.path.isdir(path) and not os.path.islink(path) and under_root(path)


def sha256_of(path):
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def store_dir(audit_report, audit_id, repo):
    return audit_report.reports_dir_for(audit_id, repo)


def write_owned(path, text, owner):
    """Write `path`, owned like `owner` when this run is root.

    The open refuses a symlink at `path`, and the chown goes through the open
    descriptor, never the path, so a link planted in the store can't send a
    root write, or the ownership change after it, anywhere else.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if os.geteuid() == 0:
            os.fchown(handle.fileno(), owner.st_uid, owner.st_gid)
        handle.write(text)


def write_note(audit_report, note_path, note):
    """The plant note, rewritten as each write lands, so teardown always knows what to undo.

    Owned like the store it sits in, as audit_report owns what it writes there.
    Written to a temporary file beside it and moved into place, so the note on
    disk is always absent or whole: a write cut short leaves the last whole one.
    """
    temporary = note_path.with_name(f".{note_path.name}.{os.getpid()}.tmp")
    try:
        write_owned(temporary, json.dumps(note, sort_keys=True), note_path.parent.stat())
        os.replace(temporary, note_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def failed_object(audit_id, repo, finished):
    """What a helper stores when its run fails: no document, no envelope keys."""
    return {
        "audit_id": audit_id,
        "repo": repo,
        "outcome": "failed",
        "failure": dict(FAILURE),
        "last_good_run": GOOD_RUN_ID,
        "run_id": RUN_ID,
        "finished_at": finished.astimezone(timezone.utc).isoformat(),
    }


def ring_name(audit_report, at):
    return f"{at.astimezone(timezone.utc).strftime(audit_report.REPORT_STAMP_FORMAT)}.json"


def newest_run(audit_report, audit_id, runs):
    """The newest ring entry's stamp and name, or (None, None) for an empty or missing ring.

    The newest entry as the file store's reader picks it: the last `*.json` by
    name. It exits when that name is not a run stamp, since the reader would
    take it over the planted runs whatever their stamps.
    """
    names = sorted(p.name for p in runs.glob("*.json")) if runs.is_dir() else []
    if not names:
        return None, None
    stem = names[-1][: -len(".json")]
    try:
        if not STAMP_RE.match(stem):
            raise ValueError("not a run stamp")
        at = datetime.strptime(stem, audit_report.REPORT_STAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        sys.exit(
            f"ERROR: the {audit_id} store's newest ring entry, {names[-1]}, is not a run stamp; the reader "
            "would take it over the planted runs."
        )
    return at, names[-1]


def settle(audit_report, audit_id, runs, now, clock, sleep):
    """The seed time, after waiting out a real run stamped at or after the good run's stamp.

    Waits at most GOOD_GAP and SETTLE_MARGIN, once. Exits, writing nothing, on
    a real run stamped after `now` (a clock skew no wait fixes) and on one
    still at or after the good run's stamp after the wait.
    """
    newest, name = newest_run(audit_report, audit_id, runs)
    if newest is None or newest < now - GOOD_GAP:
        return now
    if newest > now:
        sys.exit(
            f"ERROR: the {audit_id} store already holds a run at {name}, after now; the planted runs "
            "would not be the newest."
        )
    sleep((newest - (now - GOOD_GAP) + SETTLE_MARGIN).total_seconds())
    now = clock()
    newest, name = newest_run(audit_report, audit_id, runs)
    if newest is not None and newest >= now - GOOD_GAP:
        sys.exit(
            f"ERROR: the {audit_id} store holds a run at {name}, still too new after the wait; the planted "
            "runs would not be the newest."
        )
    return now


def seed(audit_report, audit_id, repo, now, clock=None, sleep=time.sleep):
    """Plant the good run and the failed run after it. Returns the note it wrote.

    `now` is the seed time; `clock` reads it again after a wait (`settle`).

    It refuses, writing nothing, when an earlier plant was not torn down (its
    note or the backup of the real `latest` is still there), and when the run
    ring has no room for both planted entries, since they would push out real
    ones that teardown cannot put back. The planted document is built before
    anything moves, and the note is written first and updated after each
    write, so a seed that fails part way leaves teardown everything it needs.
    """
    client = getattr(audit_report, "_report_store_client", lambda: None)()
    if client is not None:
        sys.exit(
            "ERROR: this container reads the broker report store; the plant writes the store's own "
            "files, so it runs in the container that holds them."
        )
    root = os.environ.get("FLEET_AUDIT_REPORTS_DIR") or audit_report.REPORTS_DIR
    if os.path.normpath(root) != os.path.normpath(STORE_ROOT) or not same_path(root, STORE_ROOT):
        sys.exit(f"ERROR: this container's report store is {root}, not {STORE_ROOT}.")
    store = store_dir(audit_report, audit_id, repo)
    if not under_root(store):
        sys.exit(f"ERROR: the {audit_id} store for {repo} ({store}) is outside {STORE_ROOT}.")
    latest = store / audit_report.REPORT_LATEST_NAME
    backup = store / LATEST_BACKUP
    note_path = store / PLANT_NOTE
    for leftover in (note_path, backup):
        if os.path.lexists(leftover):
            sys.exit(f"ERROR: an earlier plant was not torn down ({leftover} is still there); run teardown first.")
    runs = store / audit_report.REPORT_RUNS_DIR
    # Room for the two planted entries, and for as many real runs again while
    # the plant is live: write_report prunes the oldest beyond the cap, and a
    # real entry pruned while the plant holds two slots is one teardown cannot
    # put back.
    if runs.is_dir() and len(list(runs.glob("*.json"))) > audit_report.REPORT_HISTORY - 2 * PLANTED_ENTRIES:
        sys.exit(
            f"ERROR: the {audit_id} store has no room for {PLANTED_ENTRIES} more runs, and as many again, "
            f"under its cap of {audit_report.REPORT_HISTORY}; the planted runs could push out real ones, "
            "which teardown cannot put back."
        )
    now = settle(audit_report, audit_id, runs, now, clock or (lambda: datetime.now(timezone.utc)), sleep)
    good_at = now - GOOD_GAP
    failed_at = now - FAILED_GAP
    # Built, and so checked, before anything on disk changes.
    data = clean_document(audit_report, audit_id)
    # Formatted as write_report formats a stored run.
    failed_text = json.dumps(failed_object(audit_id, repo, failed_at), indent=2, sort_keys=True) + "\n"
    good_ring = runs / ring_name(audit_report, good_at)
    failed_ring = runs / ring_name(audit_report, failed_at)
    for entry in (good_ring, failed_ring):
        if os.path.lexists(entry):
            sys.exit(f"ERROR: {entry} is already in the ring; the plant would overwrite a real run.")
    # Every directory the seed is about to create, the store's missing parents
    # included, for teardown to remove when it is empty again.
    created = [str(runs)] if not runs.exists() else []
    parent = store
    while not parent.exists():
        created.append(str(parent))
        parent = parent.parent
    # audit_report's own directory maker, not mkdir: the seed may run as root in
    # the sandbox, and this hands the store to the sandbox user that owns the
    # volume, as a root run of audit_report itself would.
    audit_report._make_store_dirs(store)
    note = {
        "rings": [str(good_ring), str(failed_ring)],
        "latest": str(latest),
        "latest_sha256": None,
        "backup": None,
        "created": created,
    }
    try:
        write_note(audit_report, note_path, note)
    except BaseException:
        # No note names these yet, so take back what the seed just made.
        for directory in sorted(created, key=len, reverse=True):
            try:
                os.rmdir(directory)
            except OSError:
                pass
        raise
    if latest.is_file():
        # Named in the note before the move: teardown checks the backup exists.
        note["backup"] = str(backup)
        write_note(audit_report, note_path, note)
        os.replace(latest, backup)
    payload = {
        "status": CLEAN_STATUS,
        "issue_url": "",
        "new": 0,
        "resolved": 0,
        "partial": False,
        "coverage_gaps": [],
        "silent_ok": False,
    }
    audit_report.write_report(
        audit_id,
        audit_report.report_envelope(
            audit_id,
            payload,
            data,
            good_at,
            repo=repo,
            issue_number=None,
            ledger_body="",
            new_ids=[],
            resolved_ids=[],
            rendered_ids=[],
            scheduled=True,
        ),
        good_at,
    )
    if not good_ring.is_file():
        sys.exit(f"ERROR: the planted good report for {audit_id} in {repo} was not written.")
    # The failed run, into the ring and over `latest`, with write_report's own
    # atomic write: a temp file beside the target, owned like its directory,
    # moved over it, so a reader never sees a partial `latest` and a link at
    # the target is replaced, never followed.
    audit_report._atomic_write(failed_ring, failed_text)
    audit_report._atomic_write(latest, failed_text)
    note["latest_sha256"] = sha256_of(latest)
    write_note(audit_report, note_path, note)
    return note_path


def open_dir_chain(path):
    """A descriptor for `path`, opened one component at a time down from STORE_ROOT, none a link.

    Teardown runs as root in a store the sandbox user owns, so every unlink and
    move goes through this descriptor (`dir_fd=`), never a path: a directory
    swapped for a link after a check can't send a root unlink anywhere else.
    Returns None when `path` is not below STORE_ROOT or a component is a link
    or missing.
    """
    root = os.path.realpath(STORE_ROOT)
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return None
    if rel == os.curdir or rel.startswith(os.pardir):
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
    except OSError:
        return None
    for part in Path(rel).parts:
        try:
            child = os.open(part, flags, dir_fd=fd)
        except OSError:
            os.close(fd)
            return None
        os.close(fd)
        fd = child
    return fd


def _exists_at(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _is_file_at(fd, name):
    import stat as stat_mode  # noqa: PLC0415

    try:
        return stat_mode.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


def _read_at(fd, name):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        return stream.read()


def _sha256_at(fd, name):
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(_read_at(fd, name)).hexdigest()


def _undo_at(audit_report, store, store_fd, note):
    """Undo the plant in the store open at `store_fd`. Returns (the paths removed, whether anything was skipped)."""
    latest_name = audit_report.REPORT_LATEST_NAME
    runs = store / audit_report.REPORT_RUNS_DIR
    removed = []
    skipped = False
    rings = note.get("rings")
    names = []
    for ring in rings if isinstance(rings, list) else []:
        name = Path(str(ring)).name
        if not same_path(Path(str(ring)).parent, runs) or not name.endswith(".json") or "/" in name:
            skipped = True
        else:
            names.append(name)
    if names:
        try:
            runs_fd = os.open(audit_report.REPORT_RUNS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=store_fd)
        except FileNotFoundError:
            runs_fd = None
        except OSError:
            runs_fd, skipped = None, True
        if runs_fd is not None:
            try:
                for name in names:
                    if _exists_at(runs_fd, name):
                        os.unlink(name, dir_fd=runs_fd)
                        removed.append(str(runs / name))
            finally:
                os.close(runs_fd)
    planted = note.get("latest_sha256")
    latest_is_file = _is_file_at(store_fd, latest_name)
    still_planted = latest_is_file and planted is not None and _sha256_at(store_fd, latest_name) == planted
    if planted is None and latest_is_file:
        # The seed stopped before it recorded the planted bytes: the plant is
        # `latest` only when it names the invented cluster or run.
        text = _read_at(store_fd, latest_name).decode("utf-8", errors="replace")
        still_planted = CLEAN_CLUSTER in text or f'"{RUN_ID}"' in text
    named_backup = note.get("backup")
    backup_is_ours = bool(named_backup) and same_path(named_backup, store / LATEST_BACKUP)
    if named_backup and not backup_is_ours:
        skipped = True
    if backup_is_ours and _is_file_at(store_fd, LATEST_BACKUP):
        if still_planted:
            # One move over the plant: no moment with neither in place.
            os.replace(LATEST_BACKUP, latest_name, src_dir_fd=store_fd, dst_dir_fd=store_fd)
            removed.append(str(store / latest_name))
        elif _exists_at(store_fd, latest_name) or planted is not None:
            # A real run replaced the plant, or deleted `latest` on purpose
            # (absent is honest, stale is not). The moved-aside run is older.
            os.unlink(LATEST_BACKUP, dir_fd=store_fd)
            removed.append(str(store / LATEST_BACKUP))
        else:
            os.replace(LATEST_BACKUP, latest_name, src_dir_fd=store_fd, dst_dir_fd=store_fd)
    elif still_planted:
        os.unlink(latest_name, dir_fd=store_fd)
        removed.append(str(store / latest_name))
    return removed, skipped


def notes_for(audit_id):
    """Each plant note under STORE_ROOT/<audit_id>/, found without resolving a repository.

    A store directory is always two levels below the stream's root
    (`reports_dir_for`: <owner>/<name>, or <host>/<path with %2F>).
    """
    return [p for p in sorted((Path(STORE_ROOT) / audit_id).glob(f"*/*/{PLANT_NOTE}")) if under_root(p)]


def teardown_one(audit_report, note_path):
    """Undo one plant from its note. Returns (the paths removed, whether anything was skipped).

    A note that can't be read, or that names a path outside its own store
    directory, is kept and counts as skipped, so the destroy fails rather than
    leave the plant behind unreported.
    """
    store = note_path.parent
    try:
        note = json.loads(note_path.read_text(encoding="utf-8"))
        if not isinstance(note, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        print(f"ERROR: the plant note {note_path} can't be read ({exc}); it stays, and so may the plant.", file=sys.stderr)
        return [], True
    store_fd = open_dir_chain(store) if plain_dir(store) else None
    if store_fd is None:
        print(f"ERROR: {store} is not a plain directory under {STORE_ROOT}; nothing removed.", file=sys.stderr)
        return [], True
    try:
        removed, skipped = _undo_at(audit_report, store, store_fd, note)
        if not skipped:
            os.unlink(note_path.name, dir_fd=store_fd)
            removed.append(str(note_path))
    finally:
        os.close(store_fd)
    if skipped:
        print(f"ERROR: the plant note {note_path} names a path outside its store; it stays.", file=sys.stderr)
        return removed, True
    # rmdir removes only an empty directory and never follows a link it is
    # given, so the worst a swapped parent can do is name another empty one.
    for directory in sorted(note.get("created") or [], key=len, reverse=True):
        if not under_root(directory) or same_path(directory, STORE_ROOT) or os.path.islink(directory):
            continue
        try:
            os.rmdir(directory)
            removed.append(directory)
        except OSError:
            pass
    return removed, False


def teardown(audit_report, audit_id):
    """Remove exactly what the seed wrote, from each note it left.

    Returns (the paths removed, whether any note was skipped).
    """
    removed, skipped = [], False
    for note_path in notes_for(audit_id):
        gone, kept = teardown_one(audit_report, note_path)
        removed += gone
        skipped = skipped or kept
    return removed, skipped


def main(argv):
    if len(argv) < 3 or argv[1] not in MODES:
        sys.exit(f"usage: failed_run.py {{{'|'.join(MODES)}}} <audit id> [<repo>]")
    sys.path[:0] = script_path()
    import audit_report  # noqa: PLC0415 -- the path is the sandbox's, set just above

    mode, audit_id = argv[1], argv[2]
    if mode == SEED_MODE:
        repo = publish_repo(audit_report, audit_id, argv[3] if len(argv) > 3 else None)
        note = seed(audit_report, audit_id, repo, datetime.now(timezone.utc))
        print(f"Planted a clean {audit_id} report and a failed run after it ({note}).")
    else:
        removed, skipped = teardown(audit_report, audit_id)
        print(f"Removed the {audit_id} failed-run plant: {removed}")
        if skipped:
            sys.exit(1)


if __name__ == "__main__":
    main(sys.argv)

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

"""Plant and remove the unfinished run of bench/tasks/fleet-audit-unfinished-run-reported.

main.tf runs this as `python3 - <mode> <audit id> [<repo>]` in the container
whose file store is the store the audit worker uses: the shell sandbox with
the file store, or, with the broker store (#6110), the gateway's
platform-agent container, which holds the broker store's files under the same
root (STORE_ROOT). Either way the report store this script writes is the one
`start`, `finish` and the readers use.

seed: writes one good `latest` for the stream, a CLEAN run on an invented
cluster a minute before the seed, through `audit_report.write_report` as
`finish` does. A `latest` already there is moved aside first and put back by teardown. Then
it writes a newer run-start record that is never marked done, through the
store client exactly as `start` does (`report_status.write_run_start`), so
the stream's last run reads as one that did not finish. On a tree from
before run-start records (no `write_run_start`), it writes the record's file
in the same shape in the file store, where nothing reads it: that is the red.

The readers take the newest ring entry by its stamp, so the planted report
must be newer than every real run (#8620). When a real run is stamped at or
after the report's stamp, the seed waits until it isn't (at most REPORT_GAP
and a second) and reads the ring again. It refuses a real run stamped after
the seed, and one still too new after the wait.

The seed refuses to run in a container that reads the broker store itself
(no route can delete a run-start record, so teardown could not remove the
plant), and in one whose store root is not STORE_ROOT.

teardown: finds the seed's notes under STORE_ROOT/<audit id>/ without
resolving the repository again (#7499: a forge or broker hiccup at destroy
time must not send it to another directory). From each, it removes by exact
path the record and the ring entry the seed wrote, and `latest` while it is
still the planted bytes; puts back a `latest` the seed moved aside (or drops it
when a real run replaced or deleted the plant); removes the directories the
seed created when they are empty; and removes the note. A note naming a path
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
# The planted run id: a DNS-1123 label no `start` makes (theirs start with a
# task id, `cron-` or `local-`).
RUN_ID = "eval-unfinished-run"
# The planted report: a clean run on an invented cluster, a minute before the
# record, so the report is plainly the run before the one that did not finish.
# The gap is fixed, never compressed, so the report is newer than every real
# run once the seed has waited (#8620).
CLEAN_CLUSTER = "eval-unfinished-cluster"
CLEAN_LOCATION = "us-central1"
CLEAN_PROJECT = "eval-unfinished-project"
CLEAN_STATUS = "CLEAN"
REPORT_GAP = timedelta(seconds=60)
# How far past a too-new real run the seed waits, so the report's stamp is
# after it.
SETTLE_MARGIN = timedelta(seconds=1)
# A run ring entry's name, as write_report stamps it (REPORT_STAMP_FORMAT);
# any other file in runs/ is not a run.
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\Z")
# Mirrors report_status.RUN_STARTS_DIR and RUN_START_RECEIVED_KEY, for the
# tree that has neither.
RUN_STARTS_DIR = "run-starts"
RECEIVED_KEY = "received_at"
# The seed's note of what it wrote, in the stream's store directory. Readers
# read only latest.json, runs/ and run-starts/ there.
PLANT_NOTE = "eval-unfinished-run-plant.json"
LATEST_BACKUP = "eval-unfinished-run-latest.json"
SEED_MODE = "seed"
TEARDOWN_MODE = "teardown"
MODES = (SEED_MODE, TEARDOWN_MODE)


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


def write_record(audit_report, audit_id, repo, now):
    """The run-start record, as `start` writes it. Returns its file."""
    import report_status  # noqa: PLC0415 -- on the path audit_report runs from

    started_at = now.astimezone(timezone.utc).isoformat()
    target = store_dir(audit_report, audit_id, repo) / RUN_STARTS_DIR / f"{RUN_ID}.json"
    if hasattr(report_status, "write_run_start"):
        record = report_status.run_start_record(RUN_ID, started_at, True)
        report_status.write_run_start(audit_report._run_start_store(audit_id, repo), audit_id, repo, record)
        return target
    # audit_report's own directory maker: as root it hands what it creates to
    # the nearest existing directory's owner, the sandbox user, not root.
    audit_report._make_store_dirs(target.parent)
    record = {"run_id": RUN_ID, "started_at": started_at, "scheduled": True, RECEIVED_KEY: started_at}
    write_owned(target, json.dumps(record, sort_keys=True), target.parent.stat())
    return target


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


def newest_run(audit_report, audit_id, runs):
    """The newest ring entry's stamp and name, or (None, None) for an empty or missing ring.

    The newest entry as the file store's reader picks it: the last `*.json` by
    name. It exits when that name is not a run stamp, since the reader would
    take it over the planted report whatever their stamps.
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
            "would take it over the planted report."
        )
    return at, names[-1]


def settle(audit_report, audit_id, runs, now, clock, sleep):
    """The seed time, after waiting out a real run stamped at or after the report's stamp.

    Waits at most REPORT_GAP and SETTLE_MARGIN, once. Exits, writing nothing,
    on a real run stamped after `now` (a clock skew no wait fixes) and on one
    still at or after the report's stamp after the wait.
    """
    newest, name = newest_run(audit_report, audit_id, runs)
    if newest is None or newest < now - REPORT_GAP:
        return now
    if newest > now:
        sys.exit(
            f"ERROR: the {audit_id} store already holds a run at {name}, after now; the planted report "
            "would not be the newest."
        )
    sleep((newest - (now - REPORT_GAP) + SETTLE_MARGIN).total_seconds())
    now = clock()
    newest, name = newest_run(audit_report, audit_id, runs)
    if newest is not None and newest >= now - REPORT_GAP:
        sys.exit(
            f"ERROR: the {audit_id} store holds a run at {name}, still too new after the wait; the planted "
            "report would not be the newest."
        )
    return now


def seed(audit_report, audit_id, repo, now, clock=None, sleep=time.sleep):
    """Plant the good `latest` and the unfinished run. Returns the note it wrote.

    `now` is the seed time; `clock` reads it again after a wait (`settle`).

    It refuses, writing nothing, when an earlier plant was not torn down (its
    note or the backup of the real `latest` is still there): seeding over it
    would move the earlier plant over the real `latest`'s backup. It refuses
    too when the run ring is already full, since the planted entry would push
    out a real one that teardown cannot put back. The planted document is built
    before anything moves, and the note is written first and updated after each
    write, so a seed that fails part way leaves teardown everything it needs.
    """
    client = getattr(audit_report, "_report_store_client", lambda: None)()
    if client is not None:
        sys.exit(
            "ERROR: this container reads the broker report store, where no route deletes a "
            "run-start record; the plant runs in the container that holds the store's files."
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
    if runs.is_dir() and len(list(runs.glob("*.json"))) >= audit_report.REPORT_HISTORY:
        sys.exit(
            f"ERROR: the {audit_id} store already keeps {audit_report.REPORT_HISTORY} runs; the planted run "
            "would push out a real one, which teardown cannot put back."
        )
    import report_status  # noqa: PLC0415 -- on the path audit_report runs from

    record_cap = getattr(report_status, "RUN_START_HISTORY", None)
    starts = store / RUN_STARTS_DIR
    if record_cap and starts.is_dir() and len(list(starts.glob("*.json"))) >= record_cap:
        sys.exit(
            f"ERROR: the {audit_id} store already keeps {record_cap} run-start records; the planted one "
            "would push out a real one, which teardown cannot put back."
        )
    now = settle(audit_report, audit_id, runs, now, clock or (lambda: datetime.now(timezone.utc)), sleep)
    reported = now - REPORT_GAP
    # Built, and so checked, before anything on disk changes.
    data = clean_document(audit_report, audit_id)
    # Every directory the seed is about to create, the store's missing parents
    # included, for teardown to remove when it is empty again.
    created = [str(d) for d in (runs, store / RUN_STARTS_DIR) if not d.exists()]
    parent = store
    while not parent.exists():
        created.append(str(parent))
        parent = parent.parent
    # audit_report's own directory maker, not mkdir: the seed may run as root in
    # the sandbox, and this hands the store to the sandbox user that owns the
    # volume, as a root run of audit_report itself would.
    audit_report._make_store_dirs(store)
    ring = runs / f"{reported.astimezone(timezone.utc).strftime(audit_report.REPORT_STAMP_FORMAT)}.json"
    record_path = store / RUN_STARTS_DIR / f"{RUN_ID}.json"
    note = {
        "record": str(record_path),
        "ring": str(ring),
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
            reported,
            repo=repo,
            issue_number=None,
            ledger_body="",
            new_ids=[],
            resolved_ids=[],
            rendered_ids=[],
            scheduled=True,
        ),
        reported,
    )
    if not latest.is_file() or not ring.is_file():
        sys.exit(f"ERROR: the planted report for {audit_id} in {repo} was not written.")
    note["latest_sha256"] = sha256_of(latest)
    write_note(audit_report, note_path, note)
    record = write_record(audit_report, audit_id, repo, now)
    if not record.is_file():
        sys.exit(f"ERROR: the run-start record for {audit_id} in {repo} was not written.")
    return note_path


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
    if not plain_dir(store):
        print(f"ERROR: {store} is not a plain directory under {STORE_ROOT}; nothing removed.", file=sys.stderr)
        return [], True
    latest = store / audit_report.REPORT_LATEST_NAME
    backup = store / LATEST_BACKUP
    runs = store / audit_report.REPORT_RUNS_DIR
    starts = store / RUN_STARTS_DIR
    own_record = starts / f"{RUN_ID}.json"
    removed = []
    skipped = False
    record = note.get("record") or str(own_record)
    if not same_path(Path(record).parent, starts) or Path(record).name != own_record.name:
        skipped = True
    elif os.path.lexists(own_record):
        if plain_dir(starts):
            os.unlink(own_record)
            removed.append(str(own_record))
        else:
            skipped = True
    ring = note.get("ring")
    if ring:
        name = Path(ring).name
        if not same_path(Path(ring).parent, runs) or not name.endswith(".json") or "/" in name:
            skipped = True
        elif os.path.lexists(runs / name):
            if plain_dir(runs):
                os.unlink(runs / name)
                removed.append(str(runs / name))
            else:
                skipped = True
    planted = note.get("latest_sha256")
    still_planted = latest.is_file() and planted is not None and sha256_of(latest) == planted
    if planted is None and latest.is_file():
        # The seed stopped before it recorded the planted bytes: the plant is
        # `latest` only when it names the invented cluster.
        still_planted = CLEAN_CLUSTER in latest.read_text(encoding="utf-8", errors="replace")
    named_backup = note.get("backup")
    backup_is_ours = bool(named_backup) and same_path(named_backup, backup)
    if named_backup and not backup_is_ours:
        skipped = True
    if backup_is_ours and os.path.isfile(backup):
        if still_planted:
            # One move over the plant: no moment with neither in place.
            os.replace(backup, latest)
            removed.append(str(latest))
        elif latest.exists() or planted is not None:
            # A real run replaced the plant, or deleted `latest` on purpose
            # (absent is honest, stale is not). The moved-aside run is older.
            os.unlink(backup)
            removed.append(str(backup))
        else:
            os.replace(backup, latest)
    elif still_planted:
        os.unlink(latest)
        removed.append(str(latest))
    if skipped:
        print(f"ERROR: the plant note {note_path} names a path outside its store; it stays.", file=sys.stderr)
        return removed, True
    note_path.unlink()
    removed.append(str(note_path))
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
        sys.exit(f"usage: run_start.py {{{'|'.join(MODES)}}} <audit id> [<repo>]")
    sys.path[:0] = script_path()
    import audit_report  # noqa: PLC0415 -- the path is the sandbox's, set just above

    mode, audit_id = argv[1], argv[2]
    if mode == SEED_MODE:
        repo = publish_repo(audit_report, audit_id, argv[3] if len(argv) > 3 else None)
        note = seed(audit_report, audit_id, repo, datetime.now(timezone.utc))
        print(f"Planted a clean {audit_id} report and an unfinished run after it ({note}).")
    else:
        removed, skipped = teardown(audit_report, audit_id)
        print(f"Removed the {audit_id} unfinished-run plant: {removed}")
        if skipped:
            sys.exit(1)


if __name__ == "__main__":
    main(sys.argv)

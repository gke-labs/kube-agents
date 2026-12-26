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

"""Give the project review's built-in schedule a known starting state in the broker report store.

main.tf runs this in the gateway pod's `platform-agent` container as
`python3 - <mode> <mark> [<seed links JSON>]`. That container keeps the file
store under the root `audit_report_store.py` serves to the credential broker
(BROKER_STORE_ROOT), so what is here is what the review's run reads through
the broker (planner_state.py: `load`, by report_status.current_run_record).

seed: moves the review stream's three store directories aside: its ring and
`latest`, its state records (`_state/`) and its report records (`_report/`),
each under the install's store key. The next run of the review is then a
first run. With seed links (a JSON list of candidate keys, each its links
sorted and joined by one space), it also writes the shell's one-time seed
state record, `seed`, naming each key as a candidate the review named a day
ago and nobody has recorded. That is the state a review starts from when it
has already named UNRECORDED_CAP candidates. The moves go to ASIDE_ROOT,
beside BROKER_STORE_ROOT on the same volume and outside it, so no listing of
the store sees them. A note there, rewritten before each change, says what
moved and what the seed created. It refuses, changing nothing, when this
container reads the broker store itself, when its store root is not
BROKER_STORE_ROOT, when ASIDE_ROOT is on another volume, or when any
earlier seed was not torn down.

teardown: reads the note of <mark>, removes what is now at each of the three
directories (the seed's state record and the runs the case fired), and puts
back what the seed moved aside. Every path is rebuilt from BROKER_STORE_ROOT
and the store key's two directory names the note records, which must each be
one plain path segment, so a note edited to name anything else removes
nothing. A note for another mark is left alone.
"""

import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Where the image puts the fleet-audit skill scripts and the platform scripts
# they import; see bench/tf/prebuilt/scheduled-run-report/scheduled_report.py.
SKILL_SCRIPT_DIRS = (
    "/opt/platform-template/skills/fleet-audit/scripts",
    "/opt/data/skills/fleet-audit/scripts",
    "/opt/data/profiles/platform/skills/fleet-audit/scripts",
)
PLATFORM_SCRIPT_DIRS = ("/opt/defaults/scripts", "/opt/data/scripts")
# The root the listener serves to the broker (audit_report_store.py: DEFAULT_REPORTS_DIR).
BROKER_STORE_ROOT = "/opt/data/fleet-audit/reports"
# Beside the root, on its volume, and outside it.
ASIDE_ROOT = "/opt/data/fleet-audit/eval-project-review-aside"
NOTE_NAME = "note.json"
# The review's built-in schedule's stream (platformagent_builtin_schedules.go:
# projectReviewCanaryName), which its run's trigger names.
STREAM = "project-review-canary"
# The store's directories for a stream's kept records (audit_report_store.py:
# STATE_DIR, REPORT_RECORD_DIR), each `<dir>/<stream>/<owner>/<name>/`.
STATE_DIR = "_state"
REPORT_RECORD_DIR = "_report"
# The kinds, in the order seed moves them and teardown restores them.
KINDS = ("stream", "state", "report")
# The shell's one-time seed's run id (audit_report_store.py: SEED_RUN).
SEED_RUN = "seed"
# planner_state.py's state version and its cap on still-unrecorded candidates.
STATE_VERSION = 1
UNRECORDED_CAP = 5
# How long ago the seeded state says the review last ran, and named its candidates.
SEED_WINDOW_AGE = timedelta(days=7)
SEED_NAMED_AGE = timedelta(days=1)
# A store directory name the listener builds (audit_report_store.py:
# REPORT_REPO_SEGMENT_RE, lower-cased, then a host path's parts joined by
# %2F, whose F stays upper-case): one plain segment, never `.` or `..`.
SEGMENT_RE = re.compile(r"\A(?!\.\.?\Z)(?:[a-z0-9_.-]|%2F){1,255}\Z")
LINK_RE = re.compile(r"\Ahttps://[^\s/]+/[^\s]+\Z")
MARK_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{1,30}[a-z0-9]\Z")
SEED_MODE = "seed"
TEARDOWN_MODE = "teardown"
MODES = (SEED_MODE, TEARDOWN_MODE)


def script_path():
    """sys.path entries for audit_report: its skill directory, then each platform scripts directory that exists."""
    for directory in SKILL_SCRIPT_DIRS:
        if os.path.isfile(os.path.join(directory, "audit_report.py")):
            return [directory, *(d for d in PLATFORM_SCRIPT_DIRS if os.path.isdir(d))]
    sys.exit(f"ERROR: no fleet-audit scripts (audit_report.py) in any of {', '.join(SKILL_SCRIPT_DIRS)}.")


def refuse_unless_broker_root(audit_report):
    """Exit, changing nothing, unless this container writes the file store at BROKER_STORE_ROOT."""
    client = getattr(audit_report, "_report_store_client", lambda: None)()
    if client is not None:
        sys.exit("ERROR: this container reads the broker report store itself; the seed moves the store's files.")
    root = os.environ.get("FLEET_AUDIT_REPORTS_DIR") or audit_report.REPORTS_DIR
    if os.path.normpath(root) != BROKER_STORE_ROOT or os.path.realpath(root) != os.path.realpath(BROKER_STORE_ROOT):
        sys.exit(f"ERROR: this container's report store is {root}, not the broker store's root {BROKER_STORE_ROOT}.")


def store_key_dirs(audit_report):
    """The store key's two directory names under the stream, as the review's run writes them."""
    repo = audit_report.shadow_store_repo(STREAM)
    store = Path(audit_report.reports_dir_for(STREAM, repo))
    owner, name = store.parent.name, store.name
    if store.parent.parent != Path(BROKER_STORE_ROOT) / STREAM or not (SEGMENT_RE.match(owner) and SEGMENT_RE.match(name)):
        sys.exit(f"ERROR: the {STREAM} store for {repo} ({store}) is not <root>/{STREAM}/<owner>/<name>.")
    return owner, name


def store_dirs(owner, name):
    """Each kind's directory, rebuilt from BROKER_STORE_ROOT; exits unless both names are one plain segment."""
    if not (isinstance(owner, str) and isinstance(name, str) and SEGMENT_RE.match(owner) and SEGMENT_RE.match(name)):
        sys.exit(f"ERROR: {owner!r}/{name!r} is not a store key's two directory names.")
    root = Path(BROKER_STORE_ROOT)
    return {
        "stream": root / STREAM / owner / name,
        "state": root / STATE_DIR / STREAM / owner / name,
        "report": root / REPORT_RECORD_DIR / STREAM / owner / name,
    }


def aside_dirs(mark):
    held = Path(ASIDE_ROOT) / mark
    return held, {kind: held / kind for kind in KINDS}


def write_note(note_path, note):
    """The note, replaced whole, so teardown always reads all of it or the last whole one."""
    temporary = note_path.with_name(f".{note_path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(note, sort_keys=True))
        os.replace(temporary, note_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def drop_note_temporaries(held):
    """Remove the note's temporary files a killed write left in `held`."""
    for leftover in held.glob(f".{NOTE_NAME}.*.tmp"):
        if leftover.is_file() and not leftover.is_symlink():
            leftover.unlink()


def seed_state(links, now):
    """The seed state record: each key named a day ago and still unrecorded."""
    stamp = lambda when: when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        "v": STATE_VERSION,
        "run_id": SEED_RUN,
        "window_end": stamp(now - SEED_WINDOW_AGE),
        # The fingerprint of no items (planner_state.py: fingerprint of []).
        "digest_fingerprint": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "reported": {},
        "named": {key: stamp(now - SEED_NAMED_AGE) for key in links},
    }


def check_links(links):
    """The seed keys: exactly UNRECORDED_CAP distinct keys, each its links sorted and joined by one space."""
    if not isinstance(links, list) or len(links) != UNRECORDED_CAP or len(set(links)) != len(links):
        sys.exit(f"ERROR: the seed links are {UNRECORDED_CAP} distinct candidate keys.")
    for key in links:
        parts = key.split(" ") if isinstance(key, str) else []
        if not parts or not all(LINK_RE.match(p) for p in parts) or " ".join(sorted(set(parts))) != key:
            sys.exit(f"ERROR: a seed key is its links, sorted, joined by one space: {key!r}")
    return links


def missing_dirs(path):
    """`path` and its parents that don't exist yet, deepest first."""
    missing = []
    walk = path
    while not walk.exists():
        missing.append(walk)
        walk = walk.parent
    return missing


def make_dirs_owned(missing, owner):
    """Create `missing` (deepest first), each owned like `owner` when this run is root."""
    for directory in reversed(missing):
        os.mkdir(directory, 0o755)
        if os.geteuid() == 0:
            os.chown(directory, owner.st_uid, owner.st_gid)


def seed(audit_report, mark, links, now):
    refuse_unless_broker_root(audit_report)
    root_stat = os.stat(BROKER_STORE_ROOT)
    os.makedirs(ASIDE_ROOT, exist_ok=True)
    if os.stat(ASIDE_ROOT).st_dev != root_stat.st_dev:
        sys.exit(f"ERROR: {ASIDE_ROOT} is not on {BROKER_STORE_ROOT}'s volume; a move there would copy.")
    leftovers = sorted(os.listdir(ASIDE_ROOT))
    if leftovers:
        sys.exit(f"ERROR: an earlier seed was not torn down ({', '.join(leftovers)} in {ASIDE_ROOT}); run its teardown first.")
    owner, name = store_key_dirs(audit_report)
    dirs = store_dirs(owner, name)
    held, aside = aside_dirs(mark)
    state = seed_state(links, now) if links is not None else None
    os.mkdir(held, 0o700)
    note_path = held / NOTE_NAME
    # Every kind there now is named in the note before any moves, so teardown can tell a
    # kind the seed found (put back, or left alone if its move never happened) from one
    # the case's runs made (removed).
    present = [kind for kind in KINDS if os.path.lexists(dirs[kind])]
    note = {"mark": mark, "owner": owner, "name": name, "moved": present, "created": []}
    write_note(note_path, note)
    for kind in present:
        os.replace(dirs[kind], aside[kind])
    if state is not None:
        # Named in the note before they're made, so a seed that stops partway leaves none behind.
        missing = missing_dirs(dirs["state"])
        note["created"] = [str(d) for d in missing]
        write_note(note_path, note)
        make_dirs_owned(missing, root_stat)
        record = dirs["state"] / f"{SEED_RUN}.json"
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if os.geteuid() == 0:
                os.fchown(handle.fileno(), root_stat.st_uid, root_stat.st_gid)
            handle.write(json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n")
    return note_path


def teardown(mark):
    """Put the review's stream back as the seed of `mark` found it. Returns what changed."""
    held, aside = aside_dirs(mark)
    note_path = held / NOTE_NAME
    if not note_path.is_file():
        # A seed that stopped before its first note moved nothing: drop its empty hold, so the next seed can run.
        if held.is_dir() and not os.path.islink(held):
            drop_note_temporaries(held)
            if not any(held.iterdir()):
                os.rmdir(held)
                return [f"removed {held}"]
        return []
    note = json.loads(note_path.read_text(encoding="utf-8"))
    if note.get("mark") != mark:
        sys.exit(f"ERROR: {note_path} is not the note of {mark}; it is kept.")
    dirs = store_dirs(note.get("owner"), note.get("name"))
    moved = note.get("moved") or []
    if not set(moved) <= set(KINDS):
        sys.exit(f"ERROR: {note_path} names a kind that is not one of {KINDS}; it is kept.")
    changed = []
    for kind in KINDS:
        if kind in moved and not os.path.lexists(aside[kind]):
            # The note named it, but the move never happened: what's there is still the original.
            continue
        # What the case left here: the seed's record and the runs it fired.
        if os.path.lexists(dirs[kind]):
            if os.path.islink(dirs[kind]) or not dirs[kind].is_dir():
                os.unlink(dirs[kind])
            else:
                shutil.rmtree(dirs[kind])
            changed.append(f"removed {dirs[kind]}")
        if kind in moved:
            os.makedirs(dirs[kind].parent, exist_ok=True)
            os.replace(aside[kind], dirs[kind])
            changed.append(f"restored {dirs[kind]}")
    for directory in sorted(note.get("created") or [], key=len, reverse=True):
        # Only a directory the seed created below the root (never the root), and only when empty.
        root = os.path.realpath(BROKER_STORE_ROOT)
        if os.path.realpath(directory) != root and Path(os.path.realpath(directory)).is_relative_to(root):
            try:
                os.rmdir(directory)
                changed.append(f"removed {directory}")
            except OSError:
                pass
    for kind in KINDS:
        if os.path.lexists(aside[kind]):
            sys.exit(f"ERROR: {aside[kind]} is still held; the note is kept for another teardown.")
    note_path.unlink()
    drop_note_temporaries(held)
    os.rmdir(held)
    return changed


def main(argv):
    if len(argv) < 3 or argv[1] not in MODES:
        sys.exit(f"usage: project_review_fixture.py {{{'|'.join(MODES)}}} <mark> [<seed links JSON>]")
    mode, mark = argv[1], argv[2]
    if not MARK_RE.match(mark):
        sys.exit(f"ERROR: mark {mark!r} is not a DNS-1123 label of 3 to 32 characters.")
    if mode == TEARDOWN_MODE:
        print(f"Restored the {STREAM} stream held for {mark}: {teardown(mark)}")
        return
    links = None
    if len(argv) > 3 and argv[3]:
        try:
            links = check_links(json.loads(argv[3]))
        except ValueError:
            sys.exit("ERROR: the seed links are not JSON.")
    sys.path[:0] = script_path()
    import audit_report  # noqa: PLC0415 -- the path is the image's, set just above

    note = seed(audit_report, mark, links, datetime.now(timezone.utc))
    print(f"Held the {STREAM} stream aside for {mark} ({note}){' and seeded its state' if links else ''}.")


if __name__ == "__main__":
    main(sys.argv)

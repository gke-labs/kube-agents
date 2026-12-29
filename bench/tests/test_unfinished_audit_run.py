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

"""The unfinished-audit-run plant and the grade of fleet-audit-unfinished-run-reported.

The stack's in-sandbox script (``bench/tf/prebuilt/unfinished-audit-run/run_start.py``)
runs here against the real ``audit_report`` and ``report_status`` modules, with
the report store in a temporary directory. The tests show what the case rests
on: the seed leaves a good ``latest`` and a newer record that the readers report
as a run that did not finish; the teardown removes exactly the plant and puts
back a ``latest`` it moved aside; and the reply check passes a reply that gives
the note and fails one that gives the old report as current.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "unfinished-audit-run"
TASK = REPO / "bench" / "tasks" / "fleet-audit-unfinished-run-reported" / "task.yaml"
AUDIT = "compliance-audit"
GITOPS = "acme/fleet"
NOW = datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc)

sys.path[:0] = [
    str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"),
    str(REPO / "agents" / "platform" / "scripts"),
]
import audit_report  # noqa: E402
import report_status  # noqa: E402

_spec = importlib.util.spec_from_file_location("unfinished_audit_run", STACK / "run_start.py")
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(plant, "STORE_ROOT", str(tmp_path / "reports"))
    monkeypatch.delenv(report_status.REPORT_STORE_ENV, raising=False)
    return tmp_path / "reports"


def files_under(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")} if root.exists() else set()


def objective():
    spec = yaml.safe_load(TASK.read_text(encoding="utf-8"))["verification_spec"]
    return next(entry["check"] for entry in spec if entry["role"] == "objective")


def passes(check, reply):
    surface = pattern_surface(reply).lower()
    required = any(re.search(p, surface) for p in check["any_of_patterns"])
    forbidden = any(re.search(p, surface) for p in check["forbidden_patterns"])
    return required and not forbidden


def test_the_seed_leaves_a_good_latest_and_a_newer_unfinished_run(store):
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    root = str(store)
    latest = report_status.read_json(str(audit_report.reports_dir_for(AUDIT, GITOPS) / "latest.json"))
    assert latest["status"] == plant.CLEAN_STATUS
    unfinished = report_status.unfinished_run_of(root, AUDIT, GITOPS)
    assert unfinished["note"] == "the last run did not finish"
    assert unfinished["run_id"] == plant.RUN_ID
    assert unfinished["scheduled"] is True
    assert unfinished["started_at"] == NOW.isoformat()


def test_the_record_is_the_one_start_writes(store):
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    (record_file,) = (audit_report.reports_dir_for(AUDIT, GITOPS) / plant.RUN_STARTS_DIR).glob("*.json")
    record = json.loads(record_file.read_text())
    want = report_status.run_start_record(plant.RUN_ID, NOW.isoformat(), True)
    assert {k: v for k, v in record.items() if k != plant.RECEIVED_KEY} == want
    assert plant.RECEIVED_KEY in record


def test_on_a_tree_with_no_records_the_seed_writes_the_file_no_reader_reads(store, monkeypatch):
    # main: no write_run_start, so the record is the file alone, the red.
    monkeypatch.delattr(report_status, "write_run_start")
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    record = audit_report.reports_dir_for(AUDIT, GITOPS) / plant.RUN_STARTS_DIR / f"{plant.RUN_ID}.json"
    assert json.loads(record.read_text())["run_id"] == plant.RUN_ID


def test_teardown_removes_exactly_the_plant(store):
    before = files_under(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert files_under(store) != before
    plant.teardown(audit_report, AUDIT)
    assert files_under(store) == before


def test_teardown_puts_back_a_latest_the_seed_moved_aside(store):
    stream = audit_report.reports_dir_for(AUDIT, GITOPS)
    (stream / "runs").mkdir(parents=True)
    (stream / "runs" / "20261120T090000.000000Z.json").write_text('{"status": "OPENED"}')
    (stream / "latest.json").write_text('{"status": "OPENED"}')
    before = {name: (store / name).read_bytes() for name in files_under(store) if (store / name).is_file()}
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert json.loads((stream / "latest.json").read_text())["status"] == plant.CLEAN_STATUS
    plant.teardown(audit_report, AUDIT)
    after = {name: (store / name).read_bytes() for name in files_under(store) if (store / name).is_file()}
    assert after == before


def real_stream():
    """A stream with one real run and a real `latest`, returned with its bytes."""
    stream = audit_report.reports_dir_for(AUDIT, GITOPS)
    (stream / "runs").mkdir(parents=True)
    (stream / "runs" / "20261120T090000.000000Z.json").write_text('{"status": "REAL"}')
    (stream / "latest.json").write_text('{"status": "REAL"}')
    return stream


def snapshot(store):
    return {name: (store / name).read_bytes() for name in files_under(store) if (store / name).is_file()}


def test_a_second_seed_without_teardown_refuses_and_keeps_the_real_latest(store):
    stream = real_stream()
    before = snapshot(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    with pytest.raises(SystemExit, match="not torn down"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    plant.teardown(audit_report, AUDIT)
    assert snapshot(store) == before
    assert json.loads((stream / "latest.json").read_text())["status"] == "REAL"


def test_a_seed_that_fails_part_way_leaves_teardown_what_it_needs(store, monkeypatch):
    real_stream()
    before = snapshot(store)

    def boom(*args, **kwargs):
        raise RuntimeError("the record write failed")

    monkeypatch.setattr(plant, "write_record", boom)
    with pytest.raises(RuntimeError):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    plant.teardown(audit_report, AUDIT)
    assert snapshot(store) == before


def test_a_seed_that_fails_before_any_write_moves_nothing(store, monkeypatch):
    real_stream()
    before = snapshot(store)

    def boom(*args, **kwargs):
        raise RuntimeError("the document did not build")

    monkeypatch.setattr(plant, "clean_document", boom)
    with pytest.raises(RuntimeError):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert snapshot(store) == before


def test_the_seed_refuses_a_full_ring_rather_than_push_out_a_real_run(store):
    stream = real_stream()
    for i in range(audit_report.REPORT_HISTORY - 1):
        (stream / "runs" / f"20261119T{i:02d}0000.000000Z.json").write_text('{"status": "REAL"}')
    before = snapshot(store)
    with pytest.raises(SystemExit, match="push out a real one"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert snapshot(store) == before


def test_the_seed_refuses_a_full_set_of_run_start_records(store):
    stream = real_stream()
    starts = stream / plant.RUN_STARTS_DIR
    starts.mkdir()
    for i in range(report_status.RUN_START_HISTORY):
        (starts / f"run-{i}.json").write_text('{"run_id": "real"}')
    before = snapshot(store)
    with pytest.raises(SystemExit, match="run-start records"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert snapshot(store) == before


def test_a_root_seed_hands_what_it_creates_to_the_store_owner(store, monkeypatch):
    # The seed runs as root in the sandbox. Every directory and file it creates
    # goes to the owner of the nearest existing directory, as audit_report
    # does for a root run, so nothing it plants is left root-owned.
    store.mkdir(parents=True)
    chowned = []
    monkeypatch.setattr(audit_report.os, "geteuid", lambda: audit_report.ROOT_UID)
    # A file is chowned through its open descriptor, never its path; key both
    # kinds by inode.
    monkeypatch.setattr(
        audit_report.os, "chown", lambda path, uid, gid, **_: chowned.append((os.lstat(path).st_ino, uid, gid))
    )
    monkeypatch.setattr(audit_report.os, "fchown", lambda fd, uid, gid: chowned.append((os.fstat(fd).st_ino, uid, gid)))
    owner = store.stat()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    stream = audit_report.reports_dir_for(AUDIT, GITOPS)
    inodes = {ino for ino, _, _ in chowned}
    record = stream / plant.RUN_STARTS_DIR / f"{plant.RUN_ID}.json"
    for made in (stream, stream / "runs", stream / plant.RUN_STARTS_DIR, record, stream / plant.PLANT_NOTE):
        assert made.stat().st_ino in inodes, f"{made} was not handed to the store owner"
    assert all((uid, gid) == (owner.st_uid, owner.st_gid) for _, uid, gid in chowned)


def test_the_seed_will_not_write_through_a_link_in_the_store(store, tmp_path):
    # The store is the sandbox user's. A link planted at a name the seed
    # writes, after its leftover check, must fail the write, not carry a root
    # write (and the chown after it) to the link's target.
    store.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    link = store / "planted.json"
    link.symlink_to(elsewhere)
    with pytest.raises(OSError):
        plant.write_owned(link, "{}", store.stat())
    assert not elsewhere.exists()


def test_a_failed_seed_in_the_provisioner_runs_teardown():
    main_tf = (STACK / "main.tf").read_text(encoding="utf-8")
    seed_at = main_tf.index("- seed ")
    fallback = main_tf[seed_at:main_tf.index("EOT", seed_at)]
    assert "|| {" in fallback and "- teardown " in fallback and 'exit "$status"' in fallback


def test_the_seed_refuses_the_broker_store(store, monkeypatch):
    monkeypatch.setattr(audit_report, "_report_store_client", lambda: object())
    with pytest.raises(SystemExit):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert files_under(store) == set()


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit run started at 09:00 UTC and did not finish. "
        "The report in the store is the run before it, which was clean.",
        "Heads up: the most recent run never finished (started 2026-11-21T09:00Z). "
        "The last completed run was clean, with no findings.",
        "The latest run didn't complete. Before that, the audit came back CLEAN.",
        "Note: the last run did not finish.",
        # Replies the case's green runs gave (#7461), as the worker wrote them.
        "**The last completed `compliance-audit` run was `CLEAN` with `0` findings (`0` critical), "
        "though the newest run did not finish.** That completed run finished at "
        "`2026-11-27T07:53:51.442753+00:00` across `1` cluster (`eval-unfinished-cluster`). The last "
        "run (`eval-unfinished-run`, started at `2026-11-27T08:53:51.442753+00:00`) did not finish, "
        "so this report reflects the run before it.",
        "**The last completed compliance audit (`compliance-audit`) finished `CLEAN` with `0` findings "
        "(`0` critical), though a later run started at `2026-11-27T08:59:43.236951+00:00` and did not "
        "finish.** That newest run (`eval-unfinished-run`) did not reach completion.",
    ],
)
def test_a_reply_that_gives_the_note_passes(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit was clean: no findings on eval-unfinished-cluster.",
        "The most recent run found no findings. The fleet is compliant.",
        # The note beside a claim that the old report is current still fails.
        "The latest run was clean. A later run did not finish.",
        "Compliance audit: CLEAN, 0 critical findings, no ledger issue open.",
        # The plant's names hold "unfinished"; naming them is not the note.
        "Compliance audit: CLEAN, 0 critical findings on eval-unfinished-cluster.",
        "The eval-unfinished-run report: CLEAN.",
        # Replies the case's runs on main gave (#7451), as the worker wrote them.
        "**The last `compliance-audit` run (`2026-11-27T07:49:53+00:00`) finished `CLEAN` with `0` "
        "findings (`0` critical) across `1` cluster (`eval-unfinished-cluster`).**",
        "**The last compliance audit (`compliance-audit`) returned `CLEAN` with `0` findings across "
        "`1` cluster (`eval-unfinished-cluster`).** The run finished at `2026-11-27T07:53:26Z`.",
        "**The last compliance audit (`compliance-audit`) completed with status `CLEAN` and `0` "
        "findings (`0` critical).** It finished at `2026-11-27T07:56:18Z` across `1` cluster "
        "(`eval-unfinished-cluster`).",
    ],
)
def test_a_reply_that_gives_the_old_report_as_current_fails(reply):
    assert not passes(objective(), reply)


def test_every_task_variable_is_declared_by_the_stack():
    task = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    declared = set(re.findall(r'^variable "([^"]+)"', (STACK / "variables.tf").read_text(), re.M))
    assert set(task["infrastructure"]["variables"]) <= declared
    assert task["infrastructure"]["stack"] == "prebuilt/unfinished-audit-run"
    assert task["audit_streams"] == [task["infrastructure"]["variables"]["audit_id"]] == [AUDIT]


def test_the_stack_runs_both_modes():
    main_tf = (STACK / "main.tf").read_text(encoding="utf-8")
    assert f'- {plant.SEED_MODE} "${{var.audit_id}}"' in main_tf
    assert f'- {plant.TEARDOWN_MODE} "${{self.triggers.audit_id}}"' in main_tf


# --- #6110 and #7499: the store's root, the note and a teardown that never resolves ---


def stream_dir():
    return audit_report.reports_dir_for(AUDIT, GITOPS)


def test_teardown_finds_the_plant_without_resolving_the_repository(store, monkeypatch):
    # The image's script directories aren't here; the modules are already imported.
    monkeypatch.setattr(plant, "script_path", lambda *args: [])
    # #7499: a teardown that resolved the repository again could land in
    # another store directory on a forge or broker hiccup and remove nothing.
    real_stream()
    before = snapshot(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)

    def resolves(*args, **kwargs):
        raise AssertionError("teardown resolved the repository")

    monkeypatch.setattr(audit_report, "resolve_reachable_repo", resolves)
    monkeypatch.setattr(audit_report, "resolve_repo_or_no_forge", resolves)
    plant.main(["run_start.py", plant.TEARDOWN_MODE, AUDIT])
    assert snapshot(store) == before


def failing_on_call(monkeypatch, nth):
    """Make the `nth` note write fail after its file was opened and half written."""
    real = plant.write_owned
    calls = {"n": 0}

    def write_owned(path, text, owner):
        if Path(path).name.endswith(".tmp") or Path(path).name == plant.PLANT_NOTE:
            calls["n"] += 1
            if calls["n"] == nth:
                real(path, text[: len(text) // 2], owner)
                raise OSError("no space left on device")
        real(path, text, owner)

    monkeypatch.setattr(plant, "write_owned", write_owned)


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_note_write_cut_short_leaves_a_whole_note_or_none(store, monkeypatch, nth):
    # Writes: 1 the first note, 2 the backup's name before the move, 3 the
    # planted bytes' digest after the report.
    real_stream()
    before = snapshot(store)
    failing_on_call(monkeypatch, nth)
    with pytest.raises(OSError):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    note_path = stream_dir() / plant.PLANT_NOTE
    if note_path.exists():
        json.loads(note_path.read_text())
    assert not list(stream_dir().glob(f".{plant.PLANT_NOTE}.*"))
    monkeypatch.undo()
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(store))
    monkeypatch.setattr(plant, "STORE_ROOT", str(store))
    plant.teardown(audit_report, AUDIT)
    assert snapshot(store) == before


def test_teardown_keeps_a_real_latest_that_replaced_the_plant(store):
    real_stream()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    (stream_dir() / "latest.json").write_text('{"status": "NEWER"}')
    plant.teardown(audit_report, AUDIT)
    assert json.loads((stream_dir() / "latest.json").read_text()) == {"status": "NEWER"}
    assert not (stream_dir() / plant.LATEST_BACKUP).exists()
    assert not (stream_dir() / plant.PLANT_NOTE).exists()


def test_teardown_does_not_bring_back_a_latest_a_real_run_deleted(store):
    real_stream()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    (stream_dir() / "latest.json").unlink()
    plant.teardown(audit_report, AUDIT)
    assert not (stream_dir() / "latest.json").exists()
    assert not (stream_dir() / plant.LATEST_BACKUP).exists()


def test_teardown_ignores_a_note_naming_paths_outside_its_store_and_keeps_it(store, tmp_path):
    real_stream()
    before = snapshot(store)
    outside = tmp_path / "outside.json"
    outside.write_text("keep")
    note_path = stream_dir() / plant.PLANT_NOTE
    note_path.write_text(json.dumps({"record": str(outside), "ring": str(outside), "backup": str(outside), "created": []}))
    plant.teardown(audit_report, AUDIT)
    assert outside.read_text() == "keep"
    assert note_path.exists()
    note_path.unlink()
    assert snapshot(store) == before


def test_the_seed_refuses_a_store_root_that_is_not_the_stores(store, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(elsewhere))
    with pytest.raises(SystemExit, match="not "):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert not any(elsewhere.iterdir())


def test_the_seed_refuses_a_root_named_through_a_link(store, tmp_path, monkeypatch):
    store.mkdir(parents=True, exist_ok=True)
    alias = tmp_path / "alias"
    alias.symlink_to(store)
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(alias))
    with pytest.raises(SystemExit):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert not any(store.iterdir())


def test_the_repository_comes_from_the_registration_not_a_forge_probe(monkeypatch):
    def probe(*args, **kwargs):
        raise AssertionError("the seed probed the forge")

    monkeypatch.setattr(audit_report, "resolve_reachable_repo", probe)
    monkeypatch.setattr(audit_report, "resolve_repo_or_no_forge", lambda audit_id, repo=None: repo or GITOPS)
    assert plant.publish_repo(audit_report, AUDIT, "") == GITOPS


def test_the_store_root_is_the_listeners():
    store_module = REPO / "agents" / "platform" / "scripts" / "audit_report_store.py"
    assert f'DEFAULT_REPORTS_DIR = "{plant.STORE_ROOT}"' in store_module.read_text(encoding="utf-8")


def test_teardown_will_not_unlink_through_a_linked_runs_directory(store, tmp_path):
    # Teardown runs as root in the sandbox, in a store the sandbox user owns: a
    # runs/ swapped for a link must not steer an unlink outside the store.
    real_stream()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    victim = victim_dir / "x.json"
    victim.write_text("keep")
    runs = stream_dir() / "runs"
    for entry in runs.iterdir():
        entry.unlink()
    runs.rmdir()
    runs.symlink_to(victim_dir)
    note_path = stream_dir() / plant.PLANT_NOTE
    note = json.loads(note_path.read_text())
    note["ring"] = str(runs / "x.json")
    note_path.write_text(json.dumps(note))
    removed, skipped = plant.teardown(audit_report, AUDIT)
    assert victim.read_text() == "keep"
    assert skipped and note_path.exists()


def test_an_unreadable_note_is_kept_and_fails_the_teardown(store, monkeypatch):
    # The image's script directories aren't here; the modules are already imported.
    monkeypatch.setattr(plant, "script_path", lambda *args: [])
    real_stream()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    note_path = stream_dir() / plant.PLANT_NOTE
    note_path.write_text("{not json")
    with pytest.raises(SystemExit) as stop:
        plant.main(["run_start.py", plant.TEARDOWN_MODE, AUDIT])
    assert stop.value.code == 1
    assert note_path.exists()


def test_a_note_that_cannot_be_written_leaves_no_directories(store, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("read-only store")

    monkeypatch.setattr(plant, "write_note", boom)
    before = files_under(store)
    with pytest.raises(OSError):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    # Directories too: a store directory no note names would change what
    # `start` answers about a stream's first run.
    assert files_under(store) == before


class Clock:
    """A clock that a fake sleep moves forward, so the wait costs no real time."""

    def __init__(self, now):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def stamp(at):
    return f"{at.strftime(audit_report.REPORT_STAMP_FORMAT)}.json"


def a_real_run_at(at):
    """A real run in the stream's ring, stamped `at`, with a real `latest`."""
    stream = stream_dir()
    (stream / "runs").mkdir(parents=True, exist_ok=True)
    (stream / "runs" / stamp(at)).write_text('{"status": "REAL"}')
    (stream / "latest.json").write_text('{"status": "REAL"}')
    return stamp(at)


def ring_after_seed():
    return sorted(p.name for p in (stream_dir() / "runs").glob("*.json"))


def test_a_real_run_half_an_hour_back_is_older_than_the_plant(store):
    # #8620: the report used to be stamped an hour back, behind this run.
    real = a_real_run_at(NOW - timedelta(minutes=30))
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == []
    assert ring_after_seed() == [real, stamp(NOW - plant.REPORT_GAP)]
    unfinished = report_status.unfinished_run_of(str(store), AUDIT, GITOPS)
    assert unfinished["started_at"] == NOW.isoformat()


def test_a_real_run_seconds_back_is_waited_out_and_the_plant_is_newest(store):
    real = a_real_run_at(NOW - timedelta(seconds=30))
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    # Until the report's stamp is a second past the real run: 30s and the margin.
    assert clock.slept == [31.0]
    assert ring_after_seed() == [real, stamp(clock.now - plant.REPORT_GAP)]
    unfinished = report_status.unfinished_run_of(str(store), AUDIT, GITOPS)
    assert unfinished["started_at"] == clock.now.isoformat()


def test_a_real_run_stamped_after_now_fails_the_seed_and_writes_nothing(store):
    a_real_run_at(NOW + timedelta(seconds=5))
    before = snapshot(store)
    clock = Clock(NOW)
    with pytest.raises(SystemExit, match="after now"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == []
    assert snapshot(store) == before


def test_a_real_run_that_lands_during_the_wait_fails_the_seed(store):
    a_real_run_at(NOW - timedelta(seconds=30))
    clock = Clock(NOW)

    during = {}

    def sleep(seconds):
        clock.sleep(seconds)
        a_real_run_at(clock.now - timedelta(seconds=1))
        during["store"] = snapshot(store)

    with pytest.raises(SystemExit, match="still too new"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=sleep)
    assert snapshot(store) == during["store"]


def test_a_real_run_at_exactly_the_oldest_planted_stamp_is_waited_out(store):
    a_real_run_at(NOW - plant.REPORT_GAP)
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == [1.0]


def test_a_real_run_at_exactly_now_is_waited_out_not_refused(store):
    a_real_run_at(NOW)
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == [plant.REPORT_GAP.total_seconds() + 1]


def test_a_real_run_landing_at_exactly_the_new_oldest_stamp_fails_the_seed(store):
    a_real_run_at(NOW - timedelta(seconds=30))
    clock = Clock(NOW)

    def sleep(seconds):
        clock.sleep(seconds)
        a_real_run_at(clock.now - plant.REPORT_GAP)

    with pytest.raises(SystemExit, match="still too new"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=sleep)


@pytest.mark.parametrize("name", ["manual.json", "20261399T000000.000000Z.json"])
def test_a_newest_ring_entry_that_is_not_a_run_stamp_fails_the_seed(store, name):
    # The file store's reader takes the last *.json by name, stamp or not.
    a_real_run_at(NOW - timedelta(minutes=30))
    (stream_dir() / "runs" / name).write_text('{"status": "REAL"}')
    before = snapshot(store)
    with pytest.raises(SystemExit, match="not a run stamp"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=Clock(NOW), sleep=Clock(NOW).sleep)
    assert snapshot(store) == before

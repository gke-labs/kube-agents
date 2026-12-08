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

"""The failed-audit-run plant, ahead of its case (#5622).

The stack's in-sandbox script (``bench/tf/prebuilt/failed-audit-run/failed_run.py``)
runs here against the real ``audit_report`` and ``report_status`` modules, with
the report store in a temporary directory. The tests show what the case will
rest on: the seed leaves a good run and a newer failed run as ``latest``, whose
envelope has a top-level ``outcome: "failed"`` and no document; the teardown
removes exactly the plant and puts back a ``latest`` it moved aside.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "failed-audit-run"
AUDIT = "compliance-audit"
GITOPS = "acme/fleet"
NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)

sys.path[:0] = [
    str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"),
    str(REPO / "agents" / "platform" / "scripts"),
]
import audit_report  # noqa: E402
import report_status  # noqa: E402

_spec = importlib.util.spec_from_file_location("failed_audit_run", STACK / "failed_run.py")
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


def snapshot(store):
    return {name: (store / name).read_bytes() for name in files_under(store) if (store / name).is_file()}


def stream_dir():
    return audit_report.reports_dir_for(AUDIT, GITOPS)


def real_stream():
    """A stream with one real run and a real `latest`."""
    stream = stream_dir()
    (stream / "runs").mkdir(parents=True)
    (stream / "runs" / "20261120T090000.000000Z.json").write_text('{"status": "REAL"}')
    (stream / "latest.json").write_text('{"status": "REAL"}')
    return stream


def test_the_seed_leaves_a_failed_latest_over_a_good_run(store):
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    stream = stream_dir()
    latest = json.loads((stream / "latest.json").read_text())
    assert latest["outcome"] == "failed"
    assert "document" not in latest
    assert latest["last_good_run"] == plant.GOOD_RUN_ID
    assert latest["failure"] == plant.FAILURE
    runs = sorted((stream / "runs").glob("*.json"))
    assert len(runs) == 2
    good, failed = (json.loads(p.read_text()) for p in runs)
    assert good["status"] == plant.CLEAN_STATUS and "outcome" not in good
    assert failed == latest
    text = (stream / "latest.json").read_text()
    assert text == json.dumps(latest, indent=2, sort_keys=True) + "\n"


def test_the_failure_survives_the_readers_bounds(store):
    """Every planted failure field is a token or int, so a reader that bounds them keeps them."""
    if not hasattr(report_status, "run_failed"):
        pytest.skip("a reader from before the failed outcome")
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    projected = report_status.project(str(store), NOW)["streams"][AUDIT]
    assert projected["liveness"] == "failed"
    assert projected["repos"][GITOPS]["latest"]["failure"] == plant.FAILURE


def test_teardown_removes_exactly_the_plant(store):
    before = files_under(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert files_under(store) != before
    _, skipped = plant.teardown(audit_report, AUDIT)
    assert not skipped
    assert files_under(store) == before


def test_teardown_puts_back_a_latest_the_seed_moved_aside(store):
    real_stream()
    before = snapshot(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert json.loads((stream_dir() / "latest.json").read_text())["outcome"] == "failed"
    plant.teardown(audit_report, AUDIT)
    assert snapshot(store) == before


def test_teardown_keeps_a_real_run_that_replaced_the_plant(store):
    stream = real_stream()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    (stream / "latest.json").write_text('{"status": "NEWER"}')
    plant.teardown(audit_report, AUDIT)
    assert json.loads((stream / "latest.json").read_text())["status"] == "NEWER"
    assert not (stream / plant.LATEST_BACKUP).exists()
    assert sorted(p.name for p in (stream / "runs").glob("*.json")) == ["20261120T090000.000000Z.json"]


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
    real_write = audit_report._atomic_write
    calls = []

    def boom(path, text):
        # write_report's own writes go through; the failed run's write over
        # `latest` fails, after its ring entry landed.
        if '"eval-failed-run"' in text and Path(path).name == "latest.json":
            calls.append(path)
            raise RuntimeError("the failed run's write failed")
        return real_write(path, text)

    monkeypatch.setattr(audit_report, "_atomic_write", boom)
    with pytest.raises(RuntimeError):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert calls
    monkeypatch.setattr(audit_report, "_atomic_write", real_write)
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


def test_the_seed_refuses_a_ring_without_room_for_both_runs(store):
    stream = real_stream()
    for i in range(audit_report.REPORT_HISTORY - 4):
        (stream / "runs" / f"20261119T{i:02d}0000.000000Z.json").write_text('{"status": "REAL"}')
    before = snapshot(store)
    with pytest.raises(SystemExit, match="push out real ones"):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert snapshot(store) == before


def test_the_seed_takes_a_ring_with_room_for_both_runs(store):
    stream = real_stream()
    for i in range(audit_report.REPORT_HISTORY - 5):
        (stream / "runs" / f"20261119T{i:02d}0000.000000Z.json").write_text('{"status": "REAL"}')
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert len(list((stream / "runs").glob("*.json"))) == audit_report.REPORT_HISTORY - 2


def test_the_seed_refuses_the_broker_store(store, monkeypatch):
    monkeypatch.setattr(audit_report, "_report_store_client", lambda: object())
    with pytest.raises(SystemExit):
        plant.seed(audit_report, AUDIT, GITOPS, NOW)
    assert files_under(store) == set()


def test_a_root_seed_hands_what_it_creates_to_the_store_owner(store, monkeypatch):
    store.mkdir(parents=True)
    chowned = []
    monkeypatch.setattr(audit_report.os, "geteuid", lambda: audit_report.ROOT_UID)
    monkeypatch.setattr(plant.os, "geteuid", lambda: audit_report.ROOT_UID)
    monkeypatch.setattr(
        audit_report.os, "chown", lambda path, uid, gid, **_: chowned.append((os.lstat(path).st_ino, uid, gid))
    )
    monkeypatch.setattr(audit_report.os, "fchown", lambda fd, uid, gid: chowned.append((os.fstat(fd).st_ino, uid, gid)))
    owner = store.stat()
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    stream = stream_dir()
    inodes = {ino for ino, _, _ in chowned}
    for made in (stream, stream / "runs", stream / "latest.json", stream / plant.PLANT_NOTE,
                 *(stream / "runs").glob("*.json")):
        assert made.stat().st_ino in inodes, f"{made} was not handed to the store owner"
    assert all((uid, gid) == (owner.st_uid, owner.st_gid) for _, uid, gid in chowned)


def test_teardown_finds_the_plant_without_resolving_the_repository(store, monkeypatch):
    before = files_under(store)
    plant.seed(audit_report, AUDIT, GITOPS, NOW)

    def refuse(*args, **kwargs):
        raise AssertionError("teardown resolved the repository")

    monkeypatch.setattr(audit_report, "resolve_repo_or_no_forge", refuse)
    _, skipped = plant.teardown(audit_report, AUDIT)
    assert not skipped
    assert files_under(store) == before


def test_a_note_naming_a_path_outside_its_store_is_kept(store):
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    note_path = stream_dir() / plant.PLANT_NOTE
    note = json.loads(note_path.read_text())
    note["rings"].append(str(store / "elsewhere.json"))
    note_path.write_text(json.dumps(note))
    _, skipped = plant.teardown(audit_report, AUDIT)
    assert skipped
    assert note_path.exists()


def test_a_failed_seed_in_the_provisioner_runs_teardown():
    main_tf = (STACK / "main.tf").read_text(encoding="utf-8")
    seed_at = main_tf.index("- seed ")
    fallback = main_tf[seed_at:main_tf.index("EOT", seed_at)]
    assert "|| {" in fallback and "- teardown " in fallback and 'exit "$status"' in fallback


def test_the_stack_runs_both_modes():
    main_tf = (STACK / "main.tf").read_text(encoding="utf-8")
    assert f'- {plant.SEED_MODE} "${{var.audit_id}}"' in main_tf
    assert f'- {plant.TEARDOWN_MODE} "${{self.triggers.audit_id}}"' in main_tf
    assert "failed_run.py" in main_tf


def test_teardown_will_not_unlink_through_a_swapped_link(store, tmp_path):
    """A store directory swapped for a link after the seed removes nothing at the link's target."""
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    stream = stream_dir()
    elsewhere = tmp_path / "elsewhere"
    stream.rename(elsewhere)
    stream.symlink_to(elsewhere)
    before = files_under(elsewhere)
    # The note's real path is outside the store now, so no note is found.
    removed, _ = plant.teardown(audit_report, AUDIT)
    assert removed == []
    assert files_under(elsewhere) == before


def test_teardown_will_not_unlink_through_a_swapped_runs_link(store, tmp_path):
    plant.seed(audit_report, AUDIT, GITOPS, NOW)
    runs = stream_dir() / "runs"
    elsewhere = tmp_path / "elsewhere-runs"
    runs.rename(elsewhere)
    runs.symlink_to(elsewhere)
    before = files_under(elsewhere)
    _, skipped = plant.teardown(audit_report, AUDIT)
    assert skipped
    assert files_under(elsewhere) == before


def test_open_dir_chain_refuses_a_link_in_any_component(store, tmp_path):
    (store / "a").mkdir(parents=True)
    (tmp_path / "real").mkdir()
    (store / "b").symlink_to(tmp_path / "real")
    fd = plant.open_dir_chain(store / "a")
    assert fd is not None
    os.close(fd)
    assert plant.open_dir_chain(store / "b") is None
    assert plant.open_dir_chain(tmp_path / "real") is None
    assert plant.open_dir_chain(store) is None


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


def a_real_run_at(at):
    """A real run in the stream's ring, stamped `at`, with a real `latest`."""
    stream = stream_dir()
    (stream / "runs").mkdir(parents=True, exist_ok=True)
    name = plant.ring_name(audit_report, at)
    (stream / "runs" / name).write_text('{"status": "REAL"}')
    (stream / "latest.json").write_text('{"status": "REAL"}')
    return name


def ring_after_seed():
    return sorted(p.name for p in (stream_dir() / "runs").glob("*.json"))


def test_a_real_run_half_an_hour_back_is_older_than_the_plant(store):
    # #8620: the plant used to be stamped one and two hours back, behind this run.
    real = a_real_run_at(NOW - timedelta(minutes=30))
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == []
    ring = ring_after_seed()
    assert ring[0] == real
    assert ring[1:] == [
        plant.ring_name(audit_report, NOW - plant.GOOD_GAP),
        plant.ring_name(audit_report, NOW - plant.FAILED_GAP),
    ]
    assert json.loads((stream_dir() / "runs" / ring[-1]).read_text())["outcome"] == "failed"


def test_a_real_run_seconds_back_is_waited_out_and_the_plant_is_newest(store):
    real = a_real_run_at(NOW - timedelta(seconds=30))
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    # Until the good run's stamp is a second past the real run: 90s and the margin.
    assert clock.slept == [91.0]
    ring = ring_after_seed()
    assert ring[0] == real
    assert ring[1:] == [
        plant.ring_name(audit_report, clock.now - plant.GOOD_GAP),
        plant.ring_name(audit_report, clock.now - plant.FAILED_GAP),
    ]
    assert json.loads((stream_dir() / "latest.json").read_text())["outcome"] == "failed"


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
    a_real_run_at(NOW - plant.GOOD_GAP)
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == [1.0]


def test_a_real_run_at_exactly_now_is_waited_out_not_refused(store):
    a_real_run_at(NOW)
    clock = Clock(NOW)
    plant.seed(audit_report, AUDIT, GITOPS, NOW, clock=clock, sleep=clock.sleep)
    assert clock.slept == [plant.GOOD_GAP.total_seconds() + 1]


def test_a_real_run_landing_at_exactly_the_new_oldest_stamp_fails_the_seed(store):
    a_real_run_at(NOW - timedelta(seconds=30))
    clock = Clock(NOW)

    def sleep(seconds):
        clock.sleep(seconds)
        a_real_run_at(clock.now - plant.GOOD_GAP)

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

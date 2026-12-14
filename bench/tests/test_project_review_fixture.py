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

"""The project-review fixture's in-gateway script (#8281).

``bench/tf/prebuilt/project-review-fixture/project_review_fixture.py`` runs
here against the real ``audit_report`` module, with the broker store's root in
a temporary directory. The tests show what the review cases rest on: the seed
leaves the review's stream with nothing in it, or with only the seed state
naming five unrecorded candidates; teardown puts back exactly what was there,
removing what the case's runs wrote; and an edited note, or a seed not torn
down, changes nothing.

Where planner_state.py is in the tree (the project planner's persona), the
seeded state is checked with its own functions: it loads as a version-1 state,
and a run starting from it may name no candidate.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kube_agents_bench import project_review

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "project-review-fixture"
PLANNER_STATE = REPO / "agents" / "project-planner" / "persona" / "skills" / "project-review" / "scripts" / "planner_state.py"
GITOPS = "acme/fleet"
MARK = "eval-review-d"
NOW = datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc)
ISSUE = "https://github.com/acme/fleet/issues/"
LINKS = [
    f"{ISSUE}11",
    f"{ISSUE}12",
    f"{ISSUE}11 {ISSUE}12",
    f"{ISSUE}11 https://github.com/acme/fleet/pull/13",
    f"{ISSUE}12 https://github.com/acme/fleet/pull/13",
]

sys.path[:0] = [
    str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"),
    str(REPO / "agents" / "platform" / "scripts"),
]
import audit_report  # noqa: E402
import report_status  # noqa: E402

_spec = importlib.util.spec_from_file_location("project_review_fixture", STACK / "project_review_fixture.py")
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)
WRITE_NOTE = fixture.write_note
REPLACE = fixture.os.replace


def planner_state():
    # The grader's loader, which writes no __pycache__ into the persona.
    return project_review.load_planner_state()


needs_planner_state = pytest.mark.skipif(not PLANNER_STATE.is_file(), reason="planner_state.py is not in this tree yet")


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The broker store's root and the aside root beside it, as this container's file store."""
    root = tmp_path / "fleet-audit" / "reports"
    root.mkdir(parents=True)
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(root))
    monkeypatch.delenv(report_status.REPORT_STORE_ENV, raising=False)
    monkeypatch.setattr(fixture, "BROKER_STORE_ROOT", str(root))
    monkeypatch.setattr(fixture, "ASIDE_ROOT", str(tmp_path / "fleet-audit" / "eval-project-review-aside"))
    monkeypatch.setattr(audit_report, "shadow_store_repo", lambda stream: GITOPS)
    return root


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in sorted(root.rglob("*"))}


def dirs(root: Path) -> dict[str, Path]:
    return {
        "stream": root / fixture.STREAM / "acme" / "fleet",
        "state": root / "_state" / fixture.STREAM / "acme" / "fleet",
        "report": root / "_report" / fixture.STREAM / "acme" / "fleet",
    }


def earlier_runs(root: Path) -> None:
    """The stream as an install whose review has run holds it."""
    d = dirs(root)
    (d["stream"] / "runs").mkdir(parents=True)
    (d["stream"] / "runs" / "20261130T070000.000000Z.json").write_text('{"silent_ok": true}')
    (d["stream"] / "latest.json").write_text('{"silent_ok": true}')
    d["state"].mkdir(parents=True)
    (d["state"] / "task-a.json").write_text('{"run_id": "task-a", "v": 1}')
    d["report"].mkdir(parents=True)
    (d["report"] / "task-a.json").write_text('{"run_id": "task-a"}')


def case_runs(root: Path) -> None:
    """What the case's own runs write while the stream is held."""
    d = dirs(root)
    (d["stream"] / "runs").mkdir(parents=True, exist_ok=True)
    (d["stream"] / "runs" / "20261207T070100.000000Z.json").write_text('{"silent_ok": false}')
    d["state"].mkdir(parents=True, exist_ok=True)
    (d["state"] / "task-b.json").write_text('{"run_id": "task-b", "v": 1}')


def test_the_seed_empties_the_stream_and_teardown_puts_it_back(store):
    earlier_runs(store)
    before = snapshot(store)
    fixture.seed(audit_report, MARK, None, NOW)
    assert not any(path.exists() for path in dirs(store).values())
    case_runs(store)
    fixture.teardown(MARK)
    assert snapshot(store) == before
    assert not list(Path(fixture.ASIDE_ROOT).iterdir())


def test_a_stream_that_never_ran_is_left_with_nothing_after_teardown(store):
    fixture.seed(audit_report, MARK, None, NOW)
    case_runs(store)
    fixture.teardown(MARK)
    assert not any(path.exists() for path in dirs(store).values())


def test_the_seed_links_are_the_only_state_the_next_run_reads(store):
    earlier_runs(store)
    before = snapshot(store)
    fixture.seed(audit_report, MARK, LINKS, NOW)
    d = dirs(store)
    assert not d["stream"].exists() and not d["report"].exists()
    assert sorted(p.name for p in d["state"].iterdir()) == ["seed.json"]
    seeded = json.loads((d["state"] / "seed.json").read_text())
    assert seeded["run_id"] == "seed"
    assert sorted(seeded["named"]) == sorted(LINKS)
    case_runs(store)
    fixture.teardown(MARK)
    assert snapshot(store) == before


def test_the_seed_state_on_a_stream_that_never_ran_leaves_no_directories(store):
    fixture.seed(audit_report, MARK, LINKS, NOW)
    fixture.teardown(MARK)
    assert snapshot(store) == {}


def test_a_seed_not_torn_down_stops_the_next_seed_changing_nothing(store):
    earlier_runs(store)
    fixture.seed(audit_report, MARK, None, NOW)
    case_runs(store)
    during = snapshot(store)
    with pytest.raises(SystemExit, match="not torn down"):
        fixture.seed(audit_report, "eval-review-e", None, NOW)
    assert snapshot(store) == during


def test_a_note_naming_another_directory_removes_nothing(store):
    earlier_runs(store)
    fixture.seed(audit_report, MARK, None, NOW)
    case_runs(store)
    note_path = Path(fixture.ASIDE_ROOT) / MARK / fixture.NOTE_NAME
    note = json.loads(note_path.read_text())
    for owner in ("..", ".", "acme/fleet", ""):
        note_path.write_text(json.dumps({**note, "owner": owner}))
        during = snapshot(store)
        with pytest.raises(SystemExit, match="directory names"):
            fixture.teardown(MARK)
        assert snapshot(store) == during
        assert note_path.is_file()


def fail_moves_into(target_dir: Path, kind: str, monkeypatch):
    """os.replace in the fixture raises for `kind`'s move into `target_dir`; other moves and the note's writes work."""
    real = fixture.os.replace

    def replace(src, dst):
        if Path(dst).parent == target_dir and Path(dst).name == kind:
            raise OSError("injected: the move failed")
        return real(src, dst)

    monkeypatch.setattr(fixture.os, "replace", replace)


@pytest.mark.parametrize("kind", fixture.KINDS)
def test_a_move_that_failed_leaves_the_original_where_it_was(store, monkeypatch, kind):
    # The kinds moved before it come back; it and the kinds after it were never moved.
    earlier_runs(store)
    before = snapshot(store)
    fail_moves_into(Path(fixture.ASIDE_ROOT) / MARK, kind, monkeypatch)
    with pytest.raises(OSError, match="injected"):
        fixture.seed(audit_report, MARK, None, NOW)
    monkeypatch.setattr(fixture.os, "replace", REPLACE)
    fixture.teardown(MARK)
    assert snapshot(store) == before
    assert not list(Path(fixture.ASIDE_ROOT).iterdir())


def test_a_seed_that_stopped_before_its_note_leaves_no_hold(store, monkeypatch):
    earlier_runs(store)
    before = snapshot(store)
    monkeypatch.setattr(fixture, "write_note", lambda *a: (_ for _ in ()).throw(OSError("injected: no note")))
    with pytest.raises(OSError, match="injected"):
        fixture.seed(audit_report, MARK, None, NOW)
    assert (Path(fixture.ASIDE_ROOT) / MARK).is_dir()
    monkeypatch.setattr(fixture, "write_note", WRITE_NOTE)
    fixture.teardown(MARK)
    assert snapshot(store) == before
    assert not list(Path(fixture.ASIDE_ROOT).iterdir())
    fixture.seed(audit_report, MARK, None, NOW)
    fixture.teardown(MARK)
    assert snapshot(store) == before


@pytest.mark.parametrize("failing_write", [1, 2])
def test_a_note_write_that_failed_leaves_nothing_that_stops_the_next_seed(store, monkeypatch, failing_write):
    # The write fails after its temporary file exists (a full volume while it's written).
    earlier_runs(store)
    before = snapshot(store)
    real_dumps = fixture.json.dumps
    calls = []

    def dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and "moved" in obj:
            calls.append(obj)
            if len(calls) == failing_write:
                raise OSError("injected: no space left on device")
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(fixture.json, "dumps", dumps)
    # The second write is the state directories' note, so give the seed state to reach it.
    with pytest.raises(OSError, match="injected"):
        fixture.seed(audit_report, MARK, LINKS, NOW)
    monkeypatch.setattr(fixture.json, "dumps", real_dumps)
    fixture.teardown(MARK)
    assert snapshot(store) == before
    assert not list(Path(fixture.ASIDE_ROOT).iterdir())


def test_a_temporary_note_a_killed_write_left_doesnt_keep_the_hold(store):
    earlier_runs(store)
    before = snapshot(store)
    held = Path(fixture.ASIDE_ROOT) / MARK
    held.mkdir(parents=True)
    (held / f".{fixture.NOTE_NAME}.4242.tmp").write_text("{")
    fixture.teardown(MARK)
    assert not held.exists()
    fixture.seed(audit_report, MARK, None, NOW)
    fixture.teardown(MARK)
    assert snapshot(store) == before


def test_state_directories_a_seed_made_before_it_stopped_are_removed(store, monkeypatch):
    real = fixture.os.mkdir
    made = []

    def mkdir(path, *args):
        if made:
            raise OSError("injected: the second directory failed")
        real(path, *args)
        if Path(path).is_relative_to(store):
            made.append(path)

    monkeypatch.setattr(fixture.os, "mkdir", mkdir)
    with pytest.raises(OSError, match="injected"):
        fixture.seed(audit_report, MARK, LINKS, NOW)
    assert made
    monkeypatch.setattr(fixture.os, "mkdir", real)
    fixture.teardown(MARK)
    assert snapshot(store) == {}
    assert not list(Path(fixture.ASIDE_ROOT).iterdir())


def test_a_store_name_with_the_listeners_separator_is_one_segment():
    assert fixture.SEGMENT_RE.match("group%2Fproject")
    for name in ("group%2fproject", "group%project", "..", ".", "a/b"):
        assert not fixture.SEGMENT_RE.match(name), name


def test_another_marks_teardown_changes_nothing(store):
    earlier_runs(store)
    fixture.seed(audit_report, MARK, None, NOW)
    during = snapshot(store)
    assert fixture.teardown("eval-review-e") == []
    assert snapshot(store) == during


def test_a_container_that_reads_the_broker_store_is_refused(store, monkeypatch):
    earlier_runs(store)
    before = snapshot(store)
    monkeypatch.setattr(audit_report, "_report_store_client", lambda: object())
    with pytest.raises(SystemExit, match="reads the broker report store itself"):
        fixture.seed(audit_report, MARK, None, NOW)
    assert snapshot(store) == before


@pytest.mark.parametrize(
    "links",
    [
        LINKS[:4],
        LINKS[:4] + LINKS[:1],
        LINKS[:4] + [f"{ISSUE}12 {ISSUE}11"],
        LINKS[:4] + ["not a link"],
    ],
)
def test_seed_links_must_be_five_distinct_sorted_keys(links):
    with pytest.raises(SystemExit):
        fixture.check_links(links)


def test_the_constants_are_the_stores():
    # Read from the source: the listener module imports its web framework, which the bench doesn't install.
    source = (REPO / "agents" / "platform" / "scripts" / "audit_report_store.py").read_text(encoding="utf-8")
    for name, value in (("STATE_DIR", fixture.STATE_DIR), ("REPORT_RECORD_DIR", fixture.REPORT_RECORD_DIR), ("SEED_RUN", fixture.SEED_RUN)):
        assert re.search(rf'^{name} = "{re.escape(value)}"$', source, re.M), name
    builtins = REPO / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_schedules.go"
    if builtins.is_file() and "projectReviewCanaryName" in builtins.read_text(encoding="utf-8"):
        assert re.search(r'projectReviewCanaryName\s*=\s*"project-review"\s*\+\s*builtinCanarySuffix', builtins.read_text(encoding="utf-8"))


@needs_planner_state
def test_the_seeded_state_is_a_state_planner_state_loads_and_caps():
    ps = planner_state()
    assert fixture.STATE_VERSION == ps.STATE_VERSION
    assert fixture.UNRECORDED_CAP == ps.UNRECORDED_CAP
    seeded = fixture.seed_state(LINKS, NOW)
    assert seeded["digest_fingerprint"] == ps.fingerprint([])
    loaded = {k: v for k, v in seeded.items() if k != "run_id"}
    ps.check_state(loaded)
    fresh = f"{ISSUE}21 {ISSUE}22"
    given = {**loaded, "window_end": "2026-12-07T07:00:00Z", "named": {**loaded["named"], fresh: "2026-12-07T07:00:00Z"}}
    digest = f"- candidate ({ps.CANDIDATE_LABELS[0]}): {fresh}\n"
    with pytest.raises(ps.Refused, match="still unrecorded"):
        ps.next_state(loaded, given, digest, NOW)

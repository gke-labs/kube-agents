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

"""A case that needs a fixture the leased project is too young to show is graded as infrastructure.

``fleet-cost-idle-pool`` needs ``orphan-disks``, which
``docs/designs/fleet-fixtures.yaml`` makes available from day 30: the cost
SOP ignores a younger unattached disk. On a pool project applied 16 days
before the run the case red on every repetition with a correct audit (#4568).
No case names a gated role yet (#10041), so on a young fleet every case is
graded as usual; the plumbing below is driven through a stubbed
``case_gated_roles``. These tests cover the mapping onto the matrix, then
grade what the shell would write through the real ``bench-gate case`` and
``bench-gate suite``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import FIXTURE_RUNS, GREEN_RUNS, TASKS
from kube_agents_bench import fixture_age
from kube_agents_bench.gate import main
from kube_agents_bench.scoring import fixture_drift_roles
from test_unit_not_run import (  # noqa: F401 -- _clean_env is an autouse fixture
    _clean_env,
    not_run,
    run_case,
)

PROJECT = "kube-agents-evals-38"
CATALOG = Path(__file__).resolve().parents[2] / "docs" / "designs" / "fleet-fixtures.yaml"
IDLE_POOL = TASKS / "fleet-cost-idle-pool" / "task.yaml"
UPGRADES = TASKS / "upgrades-lagging-master-probe" / "task.yaml"
NOW = datetime(2026, 10, 26, 2, 0, tzinfo=timezone.utc)


def created(tmp_path: Path, *ages: timedelta, now: datetime = NOW) -> Path:
    """GKE's createTime list for clusters ``ages`` old at ``now``."""
    path = tmp_path / "fleet-created.txt"
    path.write_text("".join(f"{(now - a).isoformat()}\n" for a in ages), encoding="utf-8")
    return path


def age(days: int) -> fixture_age.FleetAge:
    return fixture_age.FleetAge(days=days, created=NOW - timedelta(days=days))


# --- The clock and the catalogue ------------------------------------------------


def test_the_fleet_is_as_old_as_its_oldest_cluster(tmp_path):
    # Slot d added a week after the first apply does not make the fleet younger.
    path = created(tmp_path, timedelta(days=16, hours=5), timedelta(days=9))
    assert fixture_age.fleet_age(path, now=NOW).days == 16


def test_gkes_z_suffix_parses(tmp_path):
    path = tmp_path / "fleet-created.txt"
    path.write_text("2026-10-09T17:48:12Z\n", encoding="utf-8")
    assert fixture_age.fleet_age(path, now=NOW).days == 16


@pytest.mark.parametrize("text", ["", "not a time\n", "2026-10-09T17:48:12\n", "2027-01-01T00:00:00Z\n"])
def test_a_clock_that_cannot_be_trusted_is_unusable(tmp_path, text):
    path = tmp_path / "fleet-created.txt"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(fixture_age.Unusable):
        fixture_age.fleet_age(path, now=NOW)


def test_a_missing_clock_is_unusable(tmp_path):
    with pytest.raises(fixture_age.Unusable):
        fixture_age.fleet_age(tmp_path / "absent.txt", now=NOW)


def test_the_catalogue_gates_orphan_disks_at_day_30():
    gates = fixture_age.load_gates(CATALOG)
    assert gates["orphan-disks"] == 30
    assert "version-laggard" not in gates  # day 0 gates nothing


def test_a_gate_that_is_not_whole_days_is_unusable(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("fixtures:\n  - role: x\n    available_from_day: '30'\n", encoding="utf-8")
    with pytest.raises(fixture_age.Unusable):
        fixture_age.load_gates(path)


# --- The mapping -----------------------------------------------------------------


@pytest.fixture
def gated(monkeypatch):
    """Stand in for the case signal #10041 adds: the idle-pool case's audit
    is bound by ``orphan-disks``'s gate, and no other case's is."""
    monkeypatch.setattr(fixture_age, "case_gated_roles", lambda task: {"orphan-disks"} if task.parent.name.startswith("fleet-cost") else set())


def young_fleet_argv(tmp_path: Path, out: Path, *tasks: Path) -> list[str]:
    clock = created(tmp_path, timedelta(days=16), now=datetime.now(timezone.utc))
    return ["--catalog", str(CATALOG), "--fleet-created", str(clock), "--project", PROJECT, "--out-dir", str(out), *map(str, tasks)]


@pytest.mark.parametrize("task", [IDLE_POOL, UPGRADES])
def test_no_case_names_a_gated_role_yet(task):
    assert fixture_age.case_gated_roles(task) == set()


def test_a_young_fleet_excuses_no_case_yet(tmp_path, capsys):
    # The idle-pool case lists orphan-disks (day 30); on a 16-day fleet it is
    # still graded, as is every case, until #10041 says which roles gate it.
    out = tmp_path / "marks"
    assert fixture_age.main(young_fleet_argv(tmp_path, out, IDLE_POOL, UPGRADES)) == 0
    assert not any(out.iterdir())
    assert "16 day(s) old; 0 case(s)" in capsys.readouterr().err


def test_a_gated_role_on_a_young_fleet_has_a_reason_and_an_old_one_does_not():
    gates = fixture_age.load_gates(CATALOG)
    reason = fixture_age.age_reason({"orphan-disks"}, gates, age(16), PROJECT)
    assert reason is not None and reason.startswith("fixture-age:orphan-disks: available from day 30")
    assert PROJECT in reason and "16 day(s) old" in reason
    assert fixture_age.age_reason({"orphan-disks"}, gates, age(30), PROJECT) is None
    assert fixture_age.age_reason({"version-laggard"}, gates, age(16), PROJECT) is None


def test_main_marks_only_the_gated_case(tmp_path, gated):
    out = tmp_path / "marks"
    assert fixture_age.main(young_fleet_argv(tmp_path, out, IDLE_POOL, UPGRADES)) == 0
    assert sorted(p.name for p in out.iterdir()) == ["fleet-cost-idle-pool"]
    assert (out / "fleet-cost-idle-pool").read_text(encoding="utf-8").startswith("fixture-age:orphan-disks:")


def test_a_drift_mark_is_kept(tmp_path, gated):
    out = tmp_path / "marks"
    out.mkdir()
    (out / "fleet-cost-idle-pool").write_text("fixture-drift:idle-nodepool: x\n", encoding="utf-8")
    fixture_age.mark([IDLE_POOL], fixture_age.load_gates(CATALOG), age(16), PROJECT, out)
    assert (out / "fleet-cost-idle-pool").read_text(encoding="utf-8") == "fixture-drift:idle-nodepool: x\n"


@pytest.mark.parametrize("changed", ["docs/designs/fleet-fixtures.yaml\n", "bench/kube_agents_bench/fixture_age.py\n", "bench/tasks/fleet-cost-idle-pool/task.yaml\n"])
def test_a_change_to_what_decides_or_to_the_case_excuses_nothing(tmp_path, changed, gated):
    out = tmp_path / "marks"
    changes = tmp_path / "changed.txt"
    changes.write_text(changed, encoding="utf-8")
    argv = ["--catalog", str(CATALOG), "--fleet-created", str(created(tmp_path, timedelta(days=16), now=datetime.now(timezone.utc))), "--out-dir", str(out), "--changed-files", str(changes), str(IDLE_POOL)]
    assert fixture_age.main(argv) == 0
    assert not out.exists() or not any(out.iterdir())


def test_no_clock_excuses_nothing(tmp_path, capsys, gated):
    out = tmp_path / "marks"
    assert fixture_age.main(["--catalog", str(CATALOG), "--fleet-created", str(tmp_path / "absent.txt"), "--out-dir", str(out), str(IDLE_POOL)]) == 0
    assert not out.exists() or not any(out.iterdir())
    assert "every case is graded as usual" in capsys.readouterr().err


# --- Grading what the shell writes ---------------------------------------------


def age_reason() -> str:
    reason = fixture_age.age_reason({"orphan-disks"}, fixture_age.load_gates(CATALOG), age(16), PROJECT)
    assert reason
    return reason


def suite(tmp_path: Path, *case_files: Path) -> tuple[int, dict]:
    verdict = tmp_path / "verdict.json"
    argv = ["suite"]
    for f in case_files:
        argv += ["--case-result", str(f)]
    rc = main([*argv, "--json-out", str(verdict)])
    return rc, json.loads(verdict.read_text(encoding="utf-8"))


def test_an_admitted_case_on_a_young_fixture_is_infra_and_the_run_stays_green(kanban_task, tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "fleet-cost-idle-pool,agent-kanban-smoke")
    state = tmp_path / "state"
    lost = [not_run(state, "fleet-cost-idle-pool", rep, age_reason()) for rep in (1, 2, 3)]
    young = run_case(IDLE_POOL, lost, tmp_path / "case-a.json")
    assert [r["outcome"] for r in young["reps"]] == ["infra"] * 3
    assert young["rung_name"] == "INFRA" and young["blocking"] is False
    assert young["reason"].startswith("not run: fixture-age:orphan-disks")
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / GREEN_RUNS[1]], tmp_path / "case-b.json")

    rc, doc = suite(tmp_path, tmp_path / "case-a.json", tmp_path / "case-b.json")
    assert rc == 0 and doc["outcome"] == "green"
    assert doc["not_evaluated"] == []
    assert doc["fixture_drift"] == {"fleet-cost-idle-pool": ["fixture-age:orphan-disks"]}


def test_only_the_label_where_the_scorer_puts_it_counts():
    assert fixture_drift_roles([f"nothing to grade ({age_reason()})"]) == ["fixture-age:orphan-disks"]
    assert fixture_drift_roles(["a log quoting fixture-age:orphan-disks"]) == []


def test_a_failed_write_takes_back_every_mark_it_made(tmp_path, monkeypatch, gated):
    other = tmp_path / "fleet-cost-copy" / "task.yaml"
    other.parent.mkdir()
    other.write_text(IDLE_POOL.read_text(encoding="utf-8"), encoding="utf-8")
    out = tmp_path / "marks"
    real = Path.write_text
    calls = []

    def flaky(self, *a, **k):
        calls.append(self)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", flaky)
    with pytest.raises(OSError):
        fixture_age.mark([IDLE_POOL, other], fixture_age.load_gates(CATALOG), age(16), PROJECT, out)
    assert not any(out.iterdir())


# --- Bytes that are not UTF-8 ------------------------------------------------------

BAD_BYTES = b"\xff\xfe not utf-8\n"


def test_a_clock_that_is_not_utf8_is_unusable(tmp_path):
    path = tmp_path / "fleet-created.txt"
    path.write_bytes(BAD_BYTES)
    with pytest.raises(fixture_age.Unusable):
        fixture_age.fleet_age(path, now=NOW)


def test_a_catalogue_that_is_not_utf8_is_unusable(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_bytes(BAD_BYTES)
    with pytest.raises(fixture_age.Unusable):
        fixture_age.load_gates(path)


def test_a_case_that_does_not_read_is_graded_as_usual_and_the_rest_are_marked(tmp_path, monkeypatch):
    bad = tmp_path / "bad-case" / "task.yaml"
    bad.parent.mkdir()
    bad.write_bytes(BAD_BYTES)

    def roles(task):
        task.read_text(encoding="utf-8")
        return {"orphan-disks"}

    monkeypatch.setattr(fixture_age, "case_gated_roles", roles)
    out = tmp_path / "marks"
    marked = fixture_age.mark([bad, IDLE_POOL], fixture_age.load_gates(CATALOG), age(16), PROJECT, out)
    assert sorted(marked) == ["fleet-cost-idle-pool"]


def test_a_change_list_that_is_not_utf8_excuses_nothing(tmp_path, capsys, gated):
    out = tmp_path / "marks"
    changes = tmp_path / "changed.txt"
    changes.write_bytes(BAD_BYTES)
    argv = ["--catalog", str(CATALOG), "--fleet-created", str(created(tmp_path, timedelta(days=16), now=datetime.now(timezone.utc))), "--out-dir", str(out), "--changed-files", str(changes), str(IDLE_POOL)]
    assert fixture_age.main(argv) == 0
    assert not out.exists() or not any(out.iterdir())
    assert "every case is graded as usual" in capsys.readouterr().err

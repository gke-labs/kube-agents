"""The run record names the seeded-fleet tree the leased project was on.

At lease hack/ci-eval-pr.sh copies the reconciler's applied.json for the
project and runs `kube_agents_bench.fleet_stamp`; `bench-gate case` and
`suite` carry the stamp it wrote as `lease_fleet`. gke-labs/kube-agents#5611.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FIXTURE_RUNS, GREEN_RUNS
from kube_agents_bench import fleet_stamp
from kube_agents_bench.fleet_stamp import LEASE_FLEET_ENV, LEASE_FLEET_KEY, build_stamp, from_env
from kube_agents_bench.gate import main as gate_main

PROJECT = "kube-agents-evals-7"
TREE = "a" * 64
OTHER_TREE = "b" * 64
COMMIT = "734b26f9" + "0" * 32
GRADED_REV = "b21060fc" + "0" * 32


def _applied(**fields) -> str:
    doc = {
        "schema_version": 1, "project": PROJECT, "commit": COMMIT, "fleet_tree": TREE,
        "outcome": "applied", "finished_at": "2026-11-11T01:35:00Z", "build": "2120274241738772480",
        "job": "periodic-kube-agents-fleet-reconcile",
    }
    doc.update(fields)
    return json.dumps(doc)


class TestBuildStamp:
    def test_a_marker_on_the_graded_tree_matches(self) -> None:
        stamp = build_stamp(PROJECT, _applied(), GRADED_REV, TREE)
        assert stamp == {
            "version": 1, "project": PROJECT, "source": "applied.json", "fleet_tree": TREE,
            "commit": COMMIT, "finished_at": "2026-11-11T01:35:00Z", "build": "2120274241738772480",
            "graded_rev": GRADED_REV, "graded_fleet_tree": TREE, "matches_graded": True,
        }

    def test_a_marker_on_an_older_tree_differs(self) -> None:
        stamp = build_stamp(PROJECT, _applied(), GRADED_REV, OTHER_TREE)
        assert stamp["source"] == "applied.json"
        assert stamp["fleet_tree"] == TREE
        assert stamp["matches_graded"] is False

    @pytest.mark.parametrize("graded_tree", ["", None, "not-a-tree"])
    def test_without_a_graded_tree_nothing_is_compared(self, graded_tree) -> None:
        stamp = build_stamp(PROJECT, _applied(), GRADED_REV, graded_tree)
        assert stamp["fleet_tree"] == TREE
        assert stamp["graded_fleet_tree"] is None
        assert stamp["matches_graded"] is None

    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            (None, "no applied.json"),
            ("not json", "not a JSON object"),
            ("[1, 2]", "not a JSON object"),
            (_applied(schema_version=2), "schema_version 2"),
            (_applied(schema_version=True), "schema_version True"),
            (_applied(project="kube-agents-evals-9"), "kube-agents-evals-9"),
            (_applied(fleet_tree="abc"), "no fleet tree"),
            (_applied(fleet_tree=None), "no fleet tree"),
        ],
    )
    def test_an_unreadable_marker_is_unknown_with_the_reason(self, text, reason) -> None:
        stamp = build_stamp(PROJECT, text, GRADED_REV, TREE)
        assert stamp["source"] == "unknown"
        assert reason in stamp["reason"]
        assert stamp["fleet_tree"] is None
        assert stamp["matches_graded"] is None
        assert stamp["graded_fleet_tree"] == TREE


class TestFromEnv:
    def test_unset_is_no_stamp(self) -> None:
        assert from_env({}) is None
        assert from_env({LEASE_FLEET_ENV: " "}) is None

    def test_a_written_stamp_is_read_back(self, tmp_path: Path) -> None:
        path = tmp_path / "stamp.json"
        stamp = build_stamp(PROJECT, _applied(), GRADED_REV, TREE)
        path.write_text(json.dumps(stamp), encoding="utf-8")
        assert from_env({LEASE_FLEET_ENV: str(path)}) == stamp

    @pytest.mark.parametrize("content", [None, "{", "{}", '{"source": "guess"}'])
    def test_set_but_unreadable_is_unknown(self, tmp_path: Path, content) -> None:
        path = tmp_path / "stamp.json"
        if content is not None:
            path.write_text(content, encoding="utf-8")
        stamp = from_env({LEASE_FLEET_ENV: str(path)})
        assert stamp["source"] == "unknown"
        assert str(path) in stamp["reason"]


class TestMain:
    def test_writes_the_stamp_and_logs_one_line(self, tmp_path: Path, capsys) -> None:
        applied, out = tmp_path / "applied.json", tmp_path / "out" / "stamp.json"
        applied.write_text(_applied(), encoding="utf-8")
        rc = fleet_stamp.main([
            "--project", PROJECT, "--applied", str(applied), "--out", str(out),
            "--graded-rev", GRADED_REV, "--graded-tree", OTHER_TREE,
        ])
        assert rc == 0
        assert json.loads(out.read_text(encoding="utf-8"))["matches_graded"] is False
        line = capsys.readouterr().out.strip()
        assert line.startswith(f"Leased project {PROJECT}: fleet tree {TREE[:12]}")
        assert "differs from the graded tree" in line

    def test_a_missing_marker_still_writes_an_unknown_stamp(self, tmp_path: Path, capsys) -> None:
        out = tmp_path / "stamp.json"
        rc = fleet_stamp.main(["--project", PROJECT, "--applied", str(tmp_path / "absent.json"), "--out", str(out)])
        assert rc == 0
        assert json.loads(out.read_text(encoding="utf-8"))["source"] == "unknown"
        assert "fleet tree unknown" in capsys.readouterr().out


def _case_doc(tmp_path: Path, kanban_task: Path) -> dict:
    shipped = tmp_path / "baselines"
    shipped.mkdir(exist_ok=True)
    (shipped / "VERSIONS.json").write_text(json.dumps({"fleet": 1, "verifiers": 1}), encoding="utf-8")
    out = tmp_path / "case.json"
    rc = gate_main([
        "case", "--task", str(kanban_task), "--baseline-dir", str(shipped),
        "--result", str(FIXTURE_RUNS / GREEN_RUNS[0]), "--json-out", str(out),
    ])
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


def _suite_doc(tmp_path: Path) -> dict:
    case = tmp_path / "case-a.json"
    case.write_text(json.dumps({
        "case": "a", "name": "a", "domain": "obtainability", "rung": 7, "rung_name": "GREEN",
        "blocking": False, "reason": "passed", "admitted": True, "expected_fail": False,
        "passes": 3, "scored": 3, "pass_rate": 1.0, "reps": [],
    }), encoding="utf-8")
    out = tmp_path / "suite.json"
    gate_main(["suite", "--case-result", str(case), "--json-out", str(out)])
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.fixture
def gate_env(monkeypatch):
    for name in ("BOOTSTRAP_ADMITTED", "EVAL_BASELINE_STORE", "PULL_NUMBER", "MODEL_PROVIDER", "EVAL_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUDGE_MODEL", "model-x")
    return monkeypatch


class TestGateDocuments:
    def test_case_and_verdict_carry_the_stamp(self, tmp_path: Path, gate_env, kanban_task: Path) -> None:
        path = tmp_path / "stamp.json"
        stamp = build_stamp(PROJECT, _applied(), GRADED_REV, OTHER_TREE)
        path.write_text(json.dumps(stamp), encoding="utf-8")
        gate_env.setenv(LEASE_FLEET_ENV, str(path))
        assert _case_doc(tmp_path, kanban_task)[LEASE_FLEET_KEY] == stamp
        assert _suite_doc(tmp_path)[LEASE_FLEET_KEY] == stamp

    def test_an_unreadable_stamp_is_recorded_as_unknown(self, tmp_path: Path, gate_env, kanban_task: Path) -> None:
        gate_env.setenv(LEASE_FLEET_ENV, str(tmp_path / "absent.json"))
        assert _case_doc(tmp_path, kanban_task)[LEASE_FLEET_KEY]["source"] == "unknown"
        assert _suite_doc(tmp_path)[LEASE_FLEET_KEY]["source"] == "unknown"

    def test_a_run_without_a_stamp_writes_no_key(self, tmp_path: Path, gate_env, kanban_task: Path) -> None:
        assert LEASE_FLEET_KEY not in _case_doc(tmp_path, kanban_task)
        assert LEASE_FLEET_KEY not in _suite_doc(tmp_path)

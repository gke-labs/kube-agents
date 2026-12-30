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

"""The ``triage_route`` verifier: its switch read, its in-pod read against a local SQLite file,
and its grading.

The read command runs here through a local shell against a temporary Session KV store with the
route columns the store adds (``session_kv_server.py``), so the SQL is what the pod runs.
``verdict`` is pure and is driven directly.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from devops_bench.verification.base import VERIFIERS
from devops_bench.verification.spec import parse_node
from kube_agents_bench import triage_route, triage_starts
from kube_agents_bench.triage_route import TriageRouteVerifier, read_routes, verdict

REPO = Path(__file__).resolve().parents[2]
TASK = REPO / "bench" / "tasks" / "triage-watcher-submit" / "task.yaml"
NAMESPACE = "eval-triage-watcher"
PODS = {"uid-1": "eval-watcher-workload-abc"}
# The namespace's creation, in the store's form, and a row written during and before this run.
SINCE = "2026-01-02 03:00:00"
RUN_ROW = "2026-01-02 03:04:05"
EARLIER_RUN_ROW = "2026-01-02 02:10:00"
STORE_SCRIPT = REPO / "agents" / "platform" / "scripts" / "session_kv_server.py"


def _local_shell(command: str, timeout: float) -> str:
    return subprocess.run(
        ["sh", "-c", command],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    ).stdout


def _store(path: Path, *, routes: bool = True, gate_record: bool = False) -> Path:
    route_cols = (
        ", triage_route TEXT NOT NULL DEFAULT '', triage_task_id TEXT NOT NULL DEFAULT ''"
        if routes
        else ""
    )
    if gate_record:
        route_cols += ", gate_record TEXT NOT NULL DEFAULT ''"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE intercepted_events (id INTEGER PRIMARY KEY, namespace TEXT, workload TEXT, "
            "object_uid TEXT, reason TEXT, severity TEXT, notified INTEGER, delivery_error TEXT DEFAULT '', "
            f"session_id TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP{route_cols})"
        )
    return path


def _row(
    path: Path,
    uid: str,
    route: str = "",
    task: str = "",
    notified: int = 1,
    namespace: str = NAMESPACE,
    created_at: str = RUN_ROW,
    reason: str = "BackOff",
) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO intercepted_events (namespace, workload, object_uid, reason, severity, notified, "
            "session_id, triage_route, triage_task_id, created_at) "
            "VALUES (?, 'w', ?, ?, 'warning', ?, 'k8s-evt-1', ?, ?, ?)",
            (namespace, uid, reason, notified, route, task, created_at),
        )


@pytest.fixture(autouse=True)
def _no_host_store(monkeypatch: pytest.MonkeyPatch) -> None:
    # The read prefers SESSION_KV_DB_PATH over its argument, as in the pod; a host value must
    # not stand in for each test's own store.
    monkeypatch.delenv("SESSION_KV_DB_PATH", raising=False)
    # read_switch names the gateway from these; a host value must not rename it under a test.
    monkeypatch.delenv("AGENT_DEPLOYMENT", raising=False)
    monkeypatch.delenv("AGENT_NAMESPACE", raising=False)


@pytest.fixture
def kv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _store(tmp_path / "session_kv.db")
    monkeypatch.setattr(triage_route, "SESSION_KV_DB", str(path))
    return path


def _grade(kv: Path) -> tuple[str, str, dict[str, Any]]:
    read = read_routes(_local_shell, NAMESPACE, SINCE, sorted(PODS), 30)
    assert read is not None and read["error"] is None, read
    return verdict(PODS, read, NAMESPACE, 1)


def test_the_watchers_own_start_passes(kv: Path) -> None:
    _row(kv, "uid-1", "watcher", "task-7")
    status, reason, raw = _grade(kv)
    assert status == "pass", reason
    assert raw["task_ids"] == ["task-7"]


def test_the_inject_path_is_the_red(kv: Path) -> None:
    # What main does: the store starts the triage from /inject and records no route.
    _row(kv, "uid-1")
    status, reason, _ = _grade(kv)
    assert status == "fail"
    assert "/inject" in reason


def test_a_row_handed_back_with_legacy_fails(kv: Path) -> None:
    _row(kv, "uid-1", "legacy")
    status, reason, _ = _grade(kv)
    assert status == "fail"
    assert "/legacy" in reason


def test_a_watcher_route_without_a_task_id_fails(kv: Path) -> None:
    # Gate-allowed, start not reported yet; the verifier converges, so a late /started still passes.
    _row(kv, "uid-1", "watcher", "")
    assert _grade(kv)[0] == "fail"


@pytest.fixture
def gated_kv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _store(tmp_path / "session_kv.db", gate_record=True)
    monkeypatch.setattr(triage_route, "SESSION_KV_DB", str(path))
    return path


def _gate_record(path: Path, record: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE intercepted_events SET gate_record = ?", (record,))


def test_a_row_handed_back_while_its_post_runs_fails_as_handed_back(
    gated_kv: Path,
) -> None:
    # The store keeps a handed-back row on route watcher, with no task id, until
    # its queued post ends (#10634): it is not a watcher-route run.
    _row(gated_kv, "uid-1", "watcher", "")
    _gate_record(
        gated_kv, '{"handed_back": true, "notice": ["slack", "1700.1", "SECRET-TEXT"]}'
    )
    status, reason, raw = _grade(gated_kv)
    assert status == "fail"
    assert "handed back" in reason
    assert raw["other_routes"][0]["handed_back"] is True
    # Only the flag leaves the pod, never the rest of the record.
    read = read_routes(_local_shell, NAMESPACE, SINCE, sorted(PODS), 30)
    assert read is not None and "SECRET-TEXT" not in str(read)


def test_a_handed_back_row_the_store_has_started_fails_as_legacy(
    gated_kv: Path,
) -> None:
    # The flag is never cleared: once the post ends the row reads legacy.
    _row(gated_kv, "uid-1", "legacy", "")
    _gate_record(gated_kv, '{"handed_back": true}')
    status, reason, _ = _grade(gated_kv)
    assert status == "fail"
    assert reason.count("legacy") and "handed back:" not in reason


def test_a_handed_back_flag_fails_even_beside_a_task_id(gated_kv: Path) -> None:
    _row(gated_kv, "uid-1", "watcher", "task-7")
    _gate_record(gated_kv, '{"handed_back": true}')
    assert _grade(gated_kv)[0] == "fail"


@pytest.mark.parametrize(
    "record",
    ["", "{}", '{"handed_back": false}', '{"handed_back": "yes"}', "not json", "[1]"],
)
def test_a_watcher_start_without_the_flag_passes_on_a_gated_store(
    gated_kv: Path, record: str
) -> None:
    _row(gated_kv, "uid-1", "watcher", "task-7")
    _gate_record(gated_kv, record)
    assert _grade(gated_kv)[0] == "pass"


def test_one_old_route_beside_a_watcher_start_fails(kv: Path) -> None:
    _row(kv, "uid-1", "watcher", "task-7")
    _row(kv, "uid-1")
    assert _grade(kv)[0] == "fail"


def test_an_earlier_runs_rows_and_other_namespaces_are_not_graded(kv: Path) -> None:
    _row(kv, "uid-1", "watcher", "task-7")
    _row(kv, "uid-old", created_at=EARLIER_RUN_ROW)
    _row(kv, "uid-1", namespace="elsewhere")
    assert _grade(kv)[0] == "pass"


def test_a_replaced_pods_old_way_row_still_fails_the_run(kv: Path) -> None:
    # The planted pod's first alert went the old way; the pod was then replaced, and its
    # replacement's alert was started by the watcher. Only the replacement is live.
    _row(kv, "uid-replaced")
    _row(kv, "uid-1", "watcher", "task-7")
    status, reason, raw = _grade(kv)
    assert status == "fail", reason
    assert raw["other_routes"] and raw["other_routes"][0]["route"] == ""


def test_a_gone_pods_or_another_objects_start_does_not_count_for_a_live_pod(
    kv: Path,
) -> None:
    # The live pod never alerted; a replaced pod's and a Deployment's rows were started by the
    # watcher. Nothing stands in for the live pod's alert.
    _row(kv, "uid-replaced", "watcher", "task-7")
    _row(kv, "uid-deployment", "watcher", "task-8")
    status, reason, _ = _grade(kv)
    assert status == "error", reason
    assert "admitted" in reason


@pytest.mark.parametrize("reason", triage_route.LEDGER_ONLY_REASONS)
def test_the_stall_watchs_and_drift_detectors_rows_are_not_graded(
    kv: Path, reason: str
) -> None:
    # Their rows sit in the same table and namespace, keyed by a session id, always from /inject.
    _row(kv, "uid-1", "watcher", "task-7")
    _row(kv, "k8s-stall-1", reason=reason)
    status, reason_text, raw = _grade(kv)
    assert status == "pass", reason_text
    assert not raw["other_routes"]


def test_the_ledger_only_reasons_are_the_stores() -> None:
    text = STORE_SCRIPT.read_text()
    stall, drift = triage_route.LEDGER_ONLY_REASONS
    assert f'STALL_LEDGER_REASON = "{stall}"' in text
    assert f'DRIFT_LEDGER_REASON = "{drift}"' in text
    # The pod-side script carries its own copy of the tuple.
    quoted = ", ".join(f'"{r}"' for r in triage_route.LEDGER_ONLY_REASONS)
    assert f"LEDGER_ONLY_REASONS = ({quoted})" in triage_route._READ_SCRIPT


def test_a_live_pods_row_is_graded_whenever_it_was_written(kv: Path) -> None:
    _row(kv, "uid-1", created_at=EARLIER_RUN_ROW)
    _row(kv, "uid-1", "watcher", "task-7")
    assert _grade(kv)[0] == "fail"


@pytest.mark.parametrize(
    ("stamp", "want"),
    [
        ("2026-01-02T03:00:00Z", SINCE),
        ("2026-01-02T03:00:00+00:00", None),
        ("", None),
    ],
)
def test_store_time_reads_the_api_servers_timestamp(
    stamp: str, want: str | None
) -> None:
    assert triage_route.store_time(stamp) == want


def test_the_store_writes_created_at_in_the_form_since_is_compared_in(
    tmp_path: Path,
) -> None:
    with sqlite3.connect(tmp_path / "t.db") as conn:
        (now,) = conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()
    assert triage_route.store_time(now.replace(" ", "T") + "Z") == now


def test_no_admitted_alert_is_an_error(kv: Path) -> None:
    _row(kv, "uid-1", notified=0)
    status, reason, _ = _grade(kv)
    assert status == "error"
    assert "admitted" in reason


def test_no_pods_is_an_error() -> None:
    assert verdict({}, {"rows": []}, NAMESPACE, 1)[0] == "error"


def test_a_store_without_the_route_columns_is_reported_not_graded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _store(tmp_path / "old.db", routes=False)
    monkeypatch.setattr(triage_route, "SESSION_KV_DB", str(path))
    read = read_routes(_local_shell, NAMESPACE, SINCE, sorted(PODS), 30)
    assert read is not None and "triage_route" in (read["error"] or "")


def test_a_missing_store_is_reported_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(triage_route, "SESSION_KV_DB", str(tmp_path / "absent.db"))
    read = read_routes(_local_shell, NAMESPACE, SINCE, sorted(PODS), 30)
    assert read is not None and "no such store" in (read["error"] or "")


def test_the_route_names_are_the_stores() -> None:
    # The store's own constants, read from its source rather than imported (it is a server script).
    text = STORE_SCRIPT.read_text()
    assert f'TRIAGE_ROUTE_WATCHER = "{triage_route.ROUTE_WATCHER}"' in text
    assert f'TRIAGE_ROUTE_LEGACY = "{triage_route.ROUTE_LEGACY}"' in text
    assert '("triage_route", ' in text and '("triage_task_id", ' in text


def test_the_switch_name_is_the_operators() -> None:
    src = (
        REPO
        / "k8s-operator"
        / "internal"
        / "controller"
        / "platformagent_triage_watchers.go"
    ).read_text()
    assert f'triageSubmitEnvVar = "{triage_route.SWITCH_ENV}"' in src


def _verifier() -> TriageRouteVerifier:
    return TriageRouteVerifier(name="t", type="triage_route", namespace=NAMESPACE)


@pytest.mark.parametrize(
    ("switch", "words"),
    [
        ("", "unset"),
        ("false", "watcherSubmit off"),
        (triage_route.SWITCH_INDIRECT, "indirectly"),
        (None, "could not be read"),
    ],
)
def test_the_switch_off_is_an_error_not_a_fail(
    monkeypatch: pytest.MonkeyPatch, switch: str | None, words: str
) -> None:
    monkeypatch.setattr(triage_route, "read_switch", lambda t: switch)

    def boom(*a: Any) -> Any:
        raise AssertionError("read past an off switch")

    monkeypatch.setattr(triage_route, "read_planted_pods", boom)
    status, reason, _ = _verifier()._check(5)
    assert status == "error"
    assert words in reason


def test_the_check_reads_the_pods_and_the_store(
    kv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(kv, "uid-1", "watcher", "task-7")
    monkeypatch.setattr(triage_route, "read_switch", lambda t: "true")
    monkeypatch.setattr(triage_route, "read_planted_pods", lambda ns, t: PODS)
    monkeypatch.setattr(triage_route, "read_namespace_created", lambda ns, t: SINCE)
    monkeypatch.setattr(triage_route, "agent_shell", _local_shell)
    assert _verifier()._check(30)[0] == "pass"


def test_an_unreadable_namespace_creation_is_an_error(
    kv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(kv, "uid-1", "watcher", "task-7")
    monkeypatch.setattr(triage_route, "read_switch", lambda t: "true")
    monkeypatch.setattr(triage_route, "read_planted_pods", lambda ns, t: PODS)
    monkeypatch.setattr(triage_route, "read_namespace_created", lambda ns, t: None)
    monkeypatch.setattr(triage_route, "agent_shell", _local_shell)
    status, reason, _ = _verifier()._check(5)
    assert status == "error"
    assert "created" in reason


def test_an_unreadable_pod_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(triage_route, "read_switch", lambda t: "true")
    monkeypatch.setattr(triage_route, "read_planted_pods", lambda ns, t: PODS)
    monkeypatch.setattr(triage_route, "read_namespace_created", lambda ns, t: SINCE)
    monkeypatch.setattr(triage_route, "agent_shell", lambda c, t: "")
    assert _verifier()._check(5)[0] == "error"


def _deployment(container: dict[str, Any], *, init: bool = True) -> dict[str, Any]:
    # The operator renders agent-api-auth as a native sidecar, under initContainers.
    key = "initContainers" if init else "containers"
    return {
        "spec": {
            "template": {
                "spec": {
                    key: [{"name": "other"}, {"name": "agent-api-auth", **container}],
                    **({"containers": [{"name": "platform-agent"}]} if init else {}),
                }
            }
        }
    }


def test_read_switch_reads_the_watchers_init_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []
    dep = _deployment({"env": [{"name": "TRIAGE_SUBMIT", "value": "true"}]})

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dep), stderr="")

    monkeypatch.setattr(triage_starts.subprocess, "run", fake_run)
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "ctx")
    assert triage_route.read_switch(5) == "true"
    cmd = seen[0]
    assert cmd[:3] == ["kubectl", "get", "deployment/platform-agent-gateway"]
    assert "json" in cmd
    assert cmd[-2:] == ["--context", "ctx"]


@pytest.mark.parametrize(
    ("container", "init", "want"),
    [
        ({"env": [{"name": "TRIAGE_SUBMIT", "value": "true"}]}, True, "true"),
        ({"env": [{"name": "TRIAGE_SUBMIT", "value": "true"}]}, False, "true"),
        ({"env": [{"name": "TRIAGE_SUBMIT", "value": "false"}]}, True, "false"),
        ({"env": [{"name": "OTHER", "value": "x"}]}, True, ""),
        ({}, True, ""),
        # EnvVar.Value is omitempty: a literal "" reads back as a bare name, and an explicit
        # entry still wins over envFrom.
        ({"env": [{"name": "TRIAGE_SUBMIT"}]}, True, ""),
        (
            {
                "env": [{"name": "TRIAGE_SUBMIT"}],
                "envFrom": [{"configMapRef": {"name": "c"}}],
            },
            True,
            "",
        ),
        (
            {
                "env": [
                    {
                        "name": "TRIAGE_SUBMIT",
                        "value": None,
                        "valueFrom": {"configMapKeyRef": {}},
                    }
                ]
            },
            True,
            triage_route.SWITCH_INDIRECT,
        ),
        (
            {"env": [{"name": "TRIAGE_SUBMIT", "valueFrom": {"configMapKeyRef": {}}}]},
            True,
            triage_route.SWITCH_INDIRECT,
        ),
        (
            {"envFrom": [{"configMapRef": {"name": "c"}}]},
            True,
            triage_route.SWITCH_INDIRECT,
        ),
        (
            {
                "env": [{"name": "TRIAGE_SUBMIT", "value": "true"}],
                "envFrom": [{"configMapRef": {"name": "c"}}],
            },
            True,
            "true",
        ),
    ],
)
def test_switch_value_reads_the_watchers_entry(
    container: dict[str, Any], init: bool, want: str
) -> None:
    assert triage_route.switch_value(_deployment(container, init=init)) == want


def test_a_deployment_without_the_watchers_container_reads_unset() -> None:
    dep = {"spec": {"template": {"spec": {"containers": [{"name": "platform-agent"}]}}}}
    assert triage_route.switch_value(dep) == ""


def test_an_unparseable_deployment_is_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        triage_starts.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout="not json", stderr=""
        ),
    )
    assert triage_route.read_switch(5) is None


def test_the_verifier_is_published_as_an_entry_point() -> None:
    with (REPO / "bench" / "pyproject.toml").open("rb") as fh:
        eps = tomllib.load(fh)["project"]["entry-points"]["devops_bench.verifiers"]
    assert eps["triage_route"] == "kube_agents_bench.triage_route:TriageRouteVerifier"
    assert VERIFIERS.get("triage_route") is TriageRouteVerifier


# The case lands after its verifier: the eval presubmit grades with the base branch's bench, so the
# verifier merges first and this test skips until the case is in the tree.
@pytest.mark.skipif(
    not TASK.exists(), reason="the triage-watcher-submit case is not in this tree"
)
def test_parse_node_builds_the_case_check() -> None:
    spec = yaml.safe_load(TASK.read_text())["verification_spec"]
    check = next(n["check"] for n in spec if n["check"]["type"] == "triage_route")
    assert isinstance(parse_node(check), TriageRouteVerifier)
    assert (
        check["namespace"]
        == yaml.safe_load(TASK.read_text())["infrastructure"]["variables"][
            "incident_namespace"
        ]
    )


@pytest.mark.parametrize(
    "check",
    [
        {"type": "triage_route"},
        {"type": "triage_route", "namespace": NAMESPACE, "min_alerts": 0},
    ],
)
def test_a_malformed_check_is_rejected_at_load(check: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_node(check)

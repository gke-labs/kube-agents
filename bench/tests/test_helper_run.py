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

"""The stall watch's helper-run checks, against a local report store laid out as the listener keeps it.

The in-pod read runs here as a local ``sh -c``, with the install's own
report_status and gitops_workspace, over a store tree the tests write: ring
entries with the writer sidecar the broker stamps, and state records under
``_state/<stream>/<key>/<task>.json``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kube_agents_bench import helper_run, oobe, verifiers
from kube_agents_bench.helper_run import EodRecapRunVerifier, StallWatchCanaryRunVerifier, StallWatchEpisodeRaisedVerifier

REPO = Path(__file__).resolve().parents[2]
INSTALL_SCRIPTS = REPO / "agents" / "platform" / "scripts"
REPORT_HELPERS = REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"
STALL_WATCH = INSTALL_SCRIPTS / "stall_watch.py"
EOD = INSTALL_SCRIPTS / "eod_report_generator.py"
PROXY_CLIENT = INSTALL_SCRIPTS / "credential_proxy_client.py"
STORE = INSTALL_SCRIPTS / "audit_report_store.py"
RUN_NOW = REPO / "bench" / "tf" / "prebuilt" / "builtin-schedule-run-now" / "run_now.py"
INSTALL_KEY = ("acme", "fleet-gitops")
CANARY = "stall-watch-canary"
LIVE = "stall-watch"
NS = "eval-stall-watch"
# stall_watch.cluster_id: <project>:<cluster>@<location>, then the scope separator.
SCOPE = f"proj:host@us-east4{helper_run.SCOPE_SEPARATOR}{NS}"
STATE_FILE = "/opt/data/.bench-builtin-schedule-run-now.json"
SECOND_FILE = "/opt/data/.bench-stall-watch-second.json"
TASK = "task-1"
TASK2 = "task-2"
LINE = f"dry run: would raise an alert for `host` (proj, us-east4) / `{NS}`: Deployment/eval-stalled-workload"
LOCAL_SHELL_TIMEOUT_SEC = 60.0


def _local_shell(script: str, timeout: float) -> str:
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=max(timeout, LOCAL_SHELL_TIMEOUT_SEC), check=False)
    return proc.stdout if proc.returncode == 0 else ""


class Gateway:
    """The gateway's agent container: the stack's state files, and the store read run locally."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}

    def __call__(self, script: str, timeout: float) -> str:
        if script.startswith("cat "):
            path = script[len("cat "):].strip("'")
            return json.dumps(self.files[path]) if path in self.files else ""
        return _local_shell(script, timeout)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    root.mkdir()
    gitops = tmp_path / "gitops"
    gitops.mkdir()
    (gitops / "managed_repos").write_text(json.dumps([{"type": "github", "url": "https://github.com/acme/fleet-gitops"}]), encoding="utf-8")
    monkeypatch.setenv("GITOPS_STATE_PATH", str(gitops / "managed_repos"))
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(root))
    monkeypatch.setattr(helper_run, "INSTALL_SCRIPTS_DIR", str(INSTALL_SCRIPTS))
    monkeypatch.setattr(helper_run, "READER_HELPERS_DIR", str(REPORT_HELPERS))
    return root


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Gateway:
    shell = Gateway()
    shell.files[STATE_FILE] = {"schedule": CANARY, "fired_at": "2026-12-22T10:00:00+00:00", "task_id": TASK}
    monkeypatch.setattr(oobe, "agent_shell", shell)
    return shell


_clock = {"n": 0}
# The store key as a profile task's request names it: one path segment.
KEY_SEGMENT = "%2F".join(INSTALL_KEY)


def _ring(root: Path, stream: str, task: str, body: dict[str, Any], digest: str | None = None) -> str:
    """A ring entry and the writer sidecar the listener keeps for a profile task's PUT; ``digest`` breaks the sidecar."""
    directory = root / stream / INSTALL_KEY[0] / INSTALL_KEY[1] / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    _clock["n"] += 1
    stamp = f"20261222T10{_clock['n']:04d}.000000Z"
    data = json.dumps(body).encode("utf-8")
    (directory / f"{stamp}.json").write_bytes(data)
    sidecar = {"writer": f"builtin-schedule:{stream}:{task}", "sha256": digest or hashlib.sha256(data).hexdigest()}
    (directory / f"{stamp}.writer").write_bytes(json.dumps(sidecar, sort_keys=True).encode("ascii"))
    return stamp


def _record_bytes(task: str, episodes: dict[str, Any] | None, unrouted: list[str] | None) -> bytes:
    state: dict[str, Any] = {helper_run.EPISODES_KEY: episodes or {}}
    if unrouted is not None:
        state[helper_run.UNROUTED_KEY] = unrouted
    return json.dumps({"run_id": task, "v": 1, helper_run.STATE_KEY: state, helper_run.FAILURE_KEY: None}).encode("utf-8")


def _record(root: Path, stream: str, task: str, episodes: dict[str, Any] | None = None, unrouted: list[str] | None = None) -> None:
    """The task's state record where the listener keeps it, as helper_state saves it."""
    directory = root / helper_run.STATE_DIR / stream / INSTALL_KEY[0] / INSTALL_KEY[1]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{task}.json").write_bytes(_record_bytes(task, episodes, unrouted))


def _canary_body(lines: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {"lines": [LINE] if lines is None else lines, "outcome": "ok", "shadow": True, "run_id": TASK, **extra}


def _canary(budget: float = 1.0, **fields: Any):
    check = {"type": "stall_watch_canary_run", "stream": CANARY, "namespace": NS, "since_state_file": STATE_FILE, **fields}
    return StallWatchCanaryRunVerifier(**check).verify(budget)


def _good_canary(root: Path) -> None:
    _ring(root, CANARY, TASK, _canary_body())
    _record(root, CANARY, TASK)


# ---------------------------------------------------------------- stall_watch_canary_run


def test_a_canary_run_that_would_raise_once_and_raised_nothing_passes(store, gateway):
    _good_canary(store)
    result = _canary(object_phrase="eval-stalled-workload")
    assert result.status == "pass", result.reason
    assert result.raw["would_raise"] == [LINE]


def test_an_absent_schedule_is_a_fail_not_an_error(store, gateway):
    gateway.files[STATE_FILE] = {"schedule": CANARY, "absent": True}
    result = _canary()
    assert result.status == "fail"
    assert "not on the install" in result.reason


def test_no_state_file_is_an_error(store, gateway):
    gateway.files.clear()
    assert _canary().status == "error"


def test_a_state_file_with_no_task_is_an_error(store, gateway):
    gateway.files[STATE_FILE] = {"schedule": CANARY, "fired_at": "2026-12-22T10:00:00+00:00"}
    assert _canary().status == "error"


def test_no_ring_entry_from_the_fired_task_fails(store, gateway):
    _ring(store, CANARY, "task-older", _canary_body())
    _record(store, CANARY, TASK)
    result = _canary()
    assert result.status == "fail"
    assert "stored no run record" in result.reason


def test_a_ring_entry_whose_sidecar_hash_does_not_match_is_not_the_tasks(store, gateway):
    _ring(store, CANARY, TASK, _canary_body(), digest="0" * 64)
    _record(store, CANARY, TASK)
    assert "stored no run record" in _canary().reason


def test_a_failed_run_fails_naming_its_stage(store, gateway):
    _ring(store, CANARY, TASK, {"outcome": "failed", "failure": {"stage": "delegate-unavailable", "error_class": "DelegateUnavailable", "detail": "x"}, "shadow": True})
    _record(store, CANARY, TASK)
    result = _canary()
    assert result.status == "fail"
    assert "delegate-unavailable" in result.reason
    assert "'x'" not in result.reason


def test_a_ring_entry_not_marked_shadow_fails(store, gateway):
    _ring(store, CANARY, TASK, _canary_body(shadow=None))
    _record(store, CANARY, TASK)
    assert "not marked shadow" in _canary().reason


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["[SILENT]"],
        [LINE.replace(NS, "other-ns")],
        [LINE.replace("would raise an alert for", "would comment on card `c1`, or say in the alert's thread once it finished, for")],
        [LINE, LINE],
    ],
    ids=["no-lines", "silent", "another-namespace", "not-a-raise", "twice"],
)
def test_anything_but_one_would_raise_line_for_the_namespace_fails(store, gateway, lines):
    _ring(store, CANARY, TASK, _canary_body(lines))
    _record(store, CANARY, TASK)
    result = _canary()
    assert result.status == "fail"
    assert "would-raise line(s)" in result.reason


def test_a_run_that_held_namespaces_past_its_cap_is_an_error_naming_the_cap(store, gateway):
    others = [LINE.replace(NS, f"older-{n}") for n in range(3)]
    _ring(store, CANARY, TASK, _canary_body([*others, "dry run: 🧭 stall noticed in 1 more namespace; alerts follow on later ticks, 3 a tick"]))
    _record(store, CANARY, TASK)
    result = _canary()
    assert result.status == "error"
    assert "alert cap" in result.reason


def test_a_namespace_on_a_cluster_with_no_profile_is_an_error_naming_it(store, gateway):
    line = f"dry run: 🧭 stall noticed in 1 namespace with no Cluster Agent profile to alert (`host` (proj, us-east4) / `{NS}`); no alert was raised, and each is said once while it stays stalled"
    _ring(store, CANARY, TASK, _canary_body([line]))
    _record(store, CANARY, TASK)
    result = _canary()
    assert result.status == "error"
    assert "no Cluster Agent profile" in result.reason


def test_a_namespace_said_unrouted_on_an_earlier_tick_is_an_error(store, gateway):
    # The line is said once per stall; a canary tick before the fire said it, and the ledger keeps the scope.
    _ring(store, CANARY, TASK, _canary_body(["[SILENT]"]))
    _record(store, CANARY, TASK, unrouted=[SCOPE, "proj:host@us-east4/seeded-a"])
    result = _canary()
    assert result.status == "error"
    assert "no Cluster Agent profile" in result.reason
    assert result.raw["unrouted"] == [SCOPE]


def test_another_namespace_in_the_unrouted_list_is_still_a_fail(store, gateway):
    _ring(store, CANARY, TASK, _canary_body(["[SILENT]"]))
    _record(store, CANARY, TASK, unrouted=["proj:host@us-east4/seeded-a"])
    assert _canary().status == "fail"


def test_an_unrouted_line_for_another_namespace_is_still_a_fail(store, gateway):
    line = "dry run: 🧭 stall noticed in 1 namespace with no Cluster Agent profile to alert (`other` (proj, us-east4) / `seeded-a`); no alert was raised"
    _ring(store, CANARY, TASK, _canary_body([line]))
    _record(store, CANARY, TASK)
    assert _canary().status == "fail"


def test_a_namespace_that_only_ends_the_same_does_not_match(store, gateway):
    _ring(store, CANARY, TASK, _canary_body([LINE.replace(f"`{NS}`", f"`x-{NS}`")]))
    _record(store, CANARY, TASK)
    assert _canary().status == "fail"


def test_other_scopes_lines_do_not_count(store, gateway):
    other = LINE.replace(NS, "seeded-a")
    _ring(store, CANARY, TASK, _canary_body([other, LINE, other]))
    _record(store, CANARY, TASK)
    assert _canary().status == "pass"


def test_the_object_phrase_must_be_on_the_line(store, gateway):
    _good_canary(store)
    assert "does not name" in _canary(object_phrase="some-other-workload").reason


def test_no_state_record_fails(store, gateway):
    _ring(store, CANARY, TASK, _canary_body())
    result = _canary()
    assert result.status == "fail"
    assert "kept no state record" in result.reason


def test_an_episode_for_the_namespace_in_the_canary_ledger_fails(store, gateway):
    _ring(store, CANARY, TASK, _canary_body())
    _record(store, CANARY, TASK, {SCOPE: {"session": "s1", "card": None, "objects": ["Deployment/x"]}})
    result = _canary()
    assert result.status == "fail"
    assert "holds an episode" in result.reason
    # The projection keeps the session, card and folded mark, never the rows.
    assert result.raw["episodes"] == {SCOPE: {"session": "s1", "card": None, "folded": None}}


def test_an_episode_for_another_namespace_is_not_read(store, gateway):
    _ring(store, CANARY, TASK, _canary_body())
    _record(store, CANARY, TASK, {"proj:host@us-east4/seeded-a": {"session": "s0"}})
    assert _canary().status == "pass"


def test_a_ring_entry_from_the_task_on_the_live_stream_fails(store, gateway):
    _good_canary(store)
    _ring(store, LIVE, TASK, {"lines": [], "outcome": "ok"})
    result = _canary()
    assert result.status == "fail"
    assert "live stream" in result.reason


def test_another_tasks_entry_on_the_live_stream_is_the_live_rows(store, gateway):
    _good_canary(store)
    _ring(store, LIVE, "task-live", {"lines": [], "outcome": "ok"})
    assert _canary().status == "pass"


def test_an_unreachable_pod_is_an_error(store, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", lambda script, timeout: json.dumps({"task_id": TASK}) if script.startswith("cat ") else "")
    assert _canary().status == "error"


@pytest.mark.parametrize("stream", ["stall-watch", "-canary", "canary", "Stall-watch-canary"])
def test_the_canary_check_takes_only_a_canary_stream(stream):
    with pytest.raises(ValidationError):
        StallWatchCanaryRunVerifier(type="stall_watch_canary_run", stream=stream, namespace=NS, since_state_file=STATE_FILE)


def test_a_namespace_must_be_a_name():
    with pytest.raises(ValidationError):
        StallWatchCanaryRunVerifier(type="stall_watch_canary_run", stream=CANARY, namespace="a/b", since_state_file=STATE_FILE)


# ---------------------------------------------------------------- stall_watch_episode_raised


def _episode(budget: float = 1.0, **fields: Any):
    check = {"type": "stall_watch_episode_raised", "stream": LIVE, "namespace": NS, "since_state_file": STATE_FILE, **fields}
    return StallWatchEpisodeRaisedVerifier(**check).verify(budget)


@pytest.fixture
def two_fires(gateway: Gateway) -> Gateway:
    gateway.files[STATE_FILE] = {"schedule": LIVE, "fired_at": "2026-12-22T10:00:00+00:00", "task_id": TASK}
    gateway.files[SECOND_FILE] = {"schedule": LIVE, "fired_at": "2026-12-22T10:20:00+00:00", "task_id": TASK2}
    return gateway


def test_a_raised_episode_with_a_session_passes(store, two_fires):
    _record(store, LIVE, TASK, {SCOPE: {"session": "s1", "card": None}})
    result = _episode()
    assert result.status == "pass", result.reason


def test_the_second_run_holding_the_same_alert_passes(store, two_fires):
    _record(store, LIVE, TASK, {SCOPE: {"session": "s1", "card": None}})
    _record(store, LIVE, TASK2, {SCOPE: {"session": "s1", "card": "c1"}})
    result = _episode(then_state_file=SECOND_FILE)
    assert result.status == "pass", result.reason


def test_a_second_alert_fails(store, two_fires):
    _record(store, LIVE, TASK, {SCOPE: {"session": "s1"}})
    _record(store, LIVE, TASK2, {SCOPE: {"session": "s2"}})
    result = _episode(then_state_file=SECOND_FILE)
    assert result.status == "fail"
    assert "raised twice" in result.reason


def test_an_episode_the_second_run_dropped_fails(store, two_fires):
    _record(store, LIVE, TASK, {SCOPE: {"session": "s1"}})
    _record(store, LIVE, TASK2, {})
    assert _episode(then_state_file=SECOND_FILE).status == "fail"


@pytest.mark.parametrize(
    "episodes, phrase",
    [
        ({}, "holds no episode"),
        ({SCOPE: {"session": None}}, "no alert session"),
        ({SCOPE: {"session": None, "folded": True}}, "folded"),
    ],
    ids=["none", "no-session", "folded"],
)
def test_a_first_run_without_its_own_alert_fails(store, two_fires, episodes, phrase):
    _record(store, LIVE, TASK, episodes)
    result = _episode()
    assert result.status == "fail"
    assert phrase in result.reason


def test_no_state_record_for_the_live_run_fails(store, two_fires):
    result = _episode()
    assert result.status == "fail"
    assert "kept no state record" in result.reason


def test_an_absent_live_row_fails(store, two_fires):
    two_fires.files[STATE_FILE] = {"schedule": LIVE, "absent": True}
    assert _episode().status == "fail"


def test_two_files_naming_one_task_is_an_error(store, two_fires):
    two_fires.files[SECOND_FILE]["task_id"] = TASK
    _record(store, LIVE, TASK, {SCOPE: {"session": "s1"}})
    assert _episode(then_state_file=SECOND_FILE).status == "error"


def test_the_live_check_refuses_a_canary_stream_and_one_file_twice():
    with pytest.raises(ValidationError):
        StallWatchEpisodeRaisedVerifier(type="stall_watch_episode_raised", stream=CANARY, namespace=NS, since_state_file=STATE_FILE)
    with pytest.raises(ValidationError):
        StallWatchEpisodeRaisedVerifier(type="stall_watch_episode_raised", stream=LIVE, namespace=NS, since_state_file=STATE_FILE, then_state_file=STATE_FILE)


# ---------------------------------------------------------------- the copies agree


def _constant(path: Path, name: str) -> str | None:
    match = re.search(rf'^{name}\s*=\s*"([^"]*)"', path.read_text(), re.M)
    return match.group(1) if match else None


def test_the_stall_watch_names_are_the_scripts():
    for name, value in (
        ("EPISODES_KEY", helper_run.EPISODES_KEY),
        ("SESSION_KEY", helper_run.SESSION_KEY),
        ("FOLDED_KEY", helper_run.FOLDED_KEY),
        ("SCOPE_SEPARATOR", helper_run.SCOPE_SEPARATOR),
        ("UNROUTED_MARK", helper_run.UNROUTED_MARK),
        ("UNROUTED_KEY", helper_run.UNROUTED_KEY),
    ):
        assert _constant(STALL_WATCH, name) == value, name
    text = STALL_WATCH.read_text()
    assert helper_run.WOULD_RAISE == _constant(STALL_WATCH, "DRY_RUN_PREFIX") + " would raise an alert for "
    assert '"would raise an alert for", rows' in text
    assert 'f"{DRY_RUN_PREFIX} {what} {scope_label_text(scope)}: ' in text
    assert "return f\"{cluster_label(cid)} / `{namespace}`\"" in text
    assert helper_run.HELD_PREFIX == f"{_constant(STALL_WATCH, 'DRY_RUN_PREFIX')} {_constant(STALL_WATCH, 'NOTICED_PREFIX')} in "
    assert 'f"{NOTICED_PREFIX} in {held} more namespace' in text


def test_the_read_uses_the_record_keys_it_is_handed(store, gateway, monkeypatch):
    """A key renamed in the copies is the key read: a record under the old name is then not seen."""
    _ring(store, CANARY, TASK, _canary_body())
    _record(store, CANARY, TASK, {SCOPE: {"session": "s1"}})
    assert _canary().status == "fail"  # the episode is read under the shipped key
    monkeypatch.setitem(helper_run.RECORD_KEYS, "episodes", "renamed-episodes")
    assert _canary().status == "pass"  # and not under any other


def test_every_record_key_is_a_held_copy():
    assert set(helper_run.RECORD_KEYS.values()) <= {
        helper_run.LINES_KEY, helper_run.OUTCOME_KEY, helper_run.SHADOW_KEY, helper_run.FAILURE_KEY,
        helper_run.STAGE_KEY, helper_run.ERROR_CLASS_KEY, helper_run.STATE_KEY, helper_run.EPISODES_KEY,
        helper_run.SCOPE_SEPARATOR, helper_run.SESSION_KEY, helper_run.CARD_KEY, helper_run.FOLDED_KEY,
        helper_run.UNROUTED_KEY,
    }
    assert _constant(STALL_WATCH, "CARD_KEY") in (None, helper_run.CARD_KEY)


def test_the_helper_state_keys_are_its():
    # helper_state (#10807) is not on main yet; until it is there is nothing to compare.
    path = INSTALL_SCRIPTS / "helper_state.py"
    if not path.exists():
        pytest.skip("helper_state.py is not on main yet")
    for name, value in (("STATE_KEY", helper_run.STATE_KEY), ("FAILURE_KEY", helper_run.FAILURE_KEY), ("STAGE_KEY", helper_run.STAGE_KEY), ("ERROR_CLASS_KEY", helper_run.ERROR_CLASS_KEY)):
        assert _constant(path, name) == value, name
    report = REPORT_HELPERS / "report_status.py"
    assert _constant(report, "OUTCOME_KEY") == helper_run.OUTCOME_KEY
    assert _constant(report, "SHADOW_KEY") == helper_run.SHADOW_KEY


def test_the_report_status_keys_are_its():
    report = REPORT_HELPERS / "report_status.py"
    assert _constant(report, "OUTCOME_KEY") == helper_run.OUTCOME_KEY
    assert _constant(report, "OK_OUTCOME") == helper_run.OK_OUTCOME
    assert _constant(report, "SHADOW_KEY") == helper_run.SHADOW_KEY


def test_the_lines_key_is_the_run_records():
    # The run-record path (#5622 S1) adds the key; until it is on main there is nothing to compare.
    value = _constant(STALL_WATCH, "RUN_RECORD_LINES_KEY")
    if value is None:
        pytest.skip("stall_watch.py has no run-record path yet")
    assert value == helper_run.LINES_KEY


def test_the_store_names_are_the_listeners_and_the_stacks():
    assert _constant(STORE, "REPORT_WRITER_BUILTIN") == helper_run.REPORT_WRITER_BUILTIN
    assert _constant(STORE, "STATE_DIR") == helper_run.STATE_DIR
    assert _constant(RUN_NOW, "ABSENT_KEY") == helper_run.ABSENT_KEY


def test_the_hand_layout_is_the_listeners(tmp_path, monkeypatch):
    """The fixtures above write what the report-store listener writes for the same PUTs: same paths, same bytes."""
    pytest.importorskip("fastapi")  # the listener's module imports it; the bench job's deps do not carry it
    monkeypatch.syspath_prepend(str(INSTALL_SCRIPTS))
    spec = importlib.util.spec_from_file_location("audit_report_store_for_layout", STORE)
    listener = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up by name while they are made.
    monkeypatch.setitem(sys.modules, spec.name, listener)
    spec.loader.exec_module(listener)
    by_hand, by_listener = tmp_path / "hand", tmp_path / "listener"
    stamp = _ring(by_hand, CANARY, TASK, _canary_body())
    _record(by_hand, CANARY, TASK, {SCOPE: {"session": "s1"}}, [SCOPE])
    writer = f"builtin-schedule:{CANARY}:{TASK}"
    for segments, data in (
        ([CANARY, KEY_SEGMENT, "runs", stamp], json.dumps(_canary_body()).encode("utf-8")),
        ([CANARY, KEY_SEGMENT, "runs", f"state-{TASK}"], _record_bytes(TASK, {SCOPE: {"session": "s1"}}, [SCOPE])),
    ):
        status, _, _ = listener.handle(str(by_listener), "PUT", segments, data, writer=writer)
        assert status in (200, 201, 204)

    def tree(root: Path) -> dict[str, bytes]:
        # The listener's own seed-supersession mark (#10820) is no file the read opens.
        return {str(f.relative_to(root)): f.read_bytes() for f in root.rglob("*") if f.is_file() and f.name != "had-builtin-run"}

    assert tree(by_hand) == tree(by_listener)


def test_both_checks_are_registered():
    entry_points = tomllib.loads((REPO / "bench" / "pyproject.toml").read_text())["project"]["entry-points"]["devops_bench.verifiers"]
    assert entry_points["stall_watch_canary_run"] == "kube_agents_bench.helper_run:StallWatchCanaryRunVerifier"
    assert entry_points["stall_watch_episode_raised"] == "kube_agents_bench.helper_run:StallWatchEpisodeRaisedVerifier"


# ---------------------------------------------------------------- eod_recap_run

EOD_CANARY = "eod-event-watcher-daily-report-canary"
EOD_LIVE = "eod-event-watcher-daily-report"
EOD_NS = "eval-eod-recap"
EOD_WORKLOADS = ["eval-eod-recap-api", "eval-eod-recap-worker"]
EOD_ROUTE = "/v1/helpers/eod-event-watcher-daily-report/events"


def _listed(idx: int, workload: str, ns: str = EOD_NS, cluster: str = "", count: int = 500) -> list[str]:
    """One held-back entry as generate_markdown_report prints it, with its issue line."""
    label = f"{cluster}:{ns}/{workload}" if cluster else f"{ns}/{workload}"
    return [f"{idx}. 🔹 *`{label}`* (`BackOff` • {count} events)", '    • *Issue:* Back-off pulling image "registry.example.invalid/app:1.2.3"']


def _recap(entries: list[list[str]] | None = None, tail: list[str] | None = None) -> list[str]:
    """A recap's printed lines: title, counts, the held-back list, the 📉 total."""
    if entries is None:
        entries = [_listed(1, "seeded-noisy", ns="seeded", count=900), _listed(2, EOD_WORKLOADS[0]), _listed(3, EOD_WORKLOADS[1], cluster="host")]
    lines = [
        "*🛰️ Daily Activity Recap*",
        "_Forwarded *1900 events* across *3 workload/reason groups*. *0 alerts* went to chat as it happened and are not repeated here._",
        "",
        "*🔕 Informational Events Held Back from Chat*",
    ]
    for entry in entries:
        lines.extend(entry)
    lines.extend(tail or [])
    lines.extend(["", "📉 _*1900 informational events* held back from chat in this window, across every workload counted here._"])
    return lines


def _eod_body(lines: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    body = {"audit_id": EOD_CANARY, "repo": "acme/fleet-gitops", "run_id": TASK, "finished_at": "2026-12-22T21:00:30+00:00",
            "silent_ok": False, "outcome": "ok", "shadow": True, "lines": _recap() if lines is None else lines}
    body.update(extra)
    return {k: v for k, v in body.items() if v is not None}


def _eod(budget: float = 1.0, **fields: Any):
    check = {"type": "eod_recap_run", "stream": EOD_CANARY, "namespace": EOD_NS, "workloads": EOD_WORKLOADS, "since_state_file": STATE_FILE, **fields}
    return EodRecapRunVerifier(**check).verify(budget)


@pytest.fixture
def eod_gateway(gateway: Gateway) -> Gateway:
    gateway.files[STATE_FILE] = {"schedule": EOD_CANARY, "fired_at": "2026-12-22T21:00:00+00:00", "task_id": TASK}
    return gateway


def test_a_canary_recap_naming_each_planted_workload_passes(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body())
    result = _eod()
    assert result.status == "pass", result.reason
    # Only the planted workloads' entries are kept, never the install's other rows.
    assert result.raw["listed"] == [_listed(2, EOD_WORKLOADS[0])[0], _listed(3, EOD_WORKLOADS[1], cluster="host")[0]]
    assert "seeded" not in json.dumps(result.raw)


def test_an_absent_recap_row_is_a_fail_not_an_error(store, eod_gateway):
    eod_gateway.files[STATE_FILE] = {"schedule": EOD_CANARY, "absent": True}
    result = _eod()
    assert result.status == "fail"
    assert "not on the install" in result.reason


def test_a_recap_state_file_with_no_task_is_an_error(store, eod_gateway):
    eod_gateway.files[STATE_FILE] = {"schedule": EOD_CANARY, "fired_at": "2026-12-22T21:00:00+00:00"}
    assert _eod().status == "error"


def test_no_recap_state_file_is_an_error(store, eod_gateway):
    eod_gateway.files.clear()
    assert _eod().status == "error"


def test_a_recap_entry_from_another_writer_is_not_the_tasks(store, eod_gateway):
    _ring(store, EOD_CANARY, "task-older", _eod_body())
    result = _eod()
    assert result.status == "fail"
    assert "stored no run record" in result.reason


def test_a_recap_entry_written_for_another_stream_is_not_the_tasks(store, eod_gateway):
    # The writer names the live stream while the bytes sit on the canary's: not this run's entry here.
    directory = store / EOD_CANARY / INSTALL_KEY[0] / INSTALL_KEY[1] / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    data = json.dumps(_eod_body()).encode("utf-8")
    (directory / "20261222T210000.000000Z.json").write_bytes(data)
    sidecar = {"writer": f"builtin-schedule:{EOD_LIVE}:{TASK}", "sha256": hashlib.sha256(data).hexdigest()}
    (directory / "20261222T210000.000000Z.writer").write_bytes(json.dumps(sidecar).encode("ascii"))
    assert "stored no run record" in _eod().reason


def test_a_failed_recap_fails_naming_its_stage_and_no_detail(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body(outcome="failed", failure={"stage": "read", "detail": "secret-ish detail"}))
    result = _eod()
    assert result.status == "fail"
    assert "'read'" in result.reason
    assert "secret-ish" not in result.reason and "secret-ish" not in json.dumps(result.raw)


def test_the_read_failure_card_fails_even_marked_ok(store, eod_gateway):
    card = [
        "*🛰️ Daily Activity Recap*",
        "*⚠️ This recap could not read the event ledger — it does not describe the fleet.*",
        f"• `{EOD_ROUTE}` — the broker answered HTTP 502",
    ]
    _ring(store, EOD_CANARY, TASK, _eod_body(card))
    result = _eod()
    assert result.status == "fail"
    assert "read-failure card" in result.reason


def test_a_line_naming_the_events_route_fails_on_its_own(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(tail=[f"• `{EOD_ROUTE}` — the broker could not be read (URLError)"])))
    assert "read-failure card" in _eod().reason


@pytest.mark.parametrize(
    "entries",
    [
        [_listed(1, EOD_WORKLOADS[0])],
        [_listed(1, EOD_WORKLOADS[0]), _listed(2, EOD_WORKLOADS[1], ns="other-ns")],
        [_listed(1, EOD_WORKLOADS[0]), _listed(2, EOD_WORKLOADS[1] + "-2")],
        [_listed(1, EOD_WORKLOADS[0]), _listed(2, "x-" + EOD_WORKLOADS[1])],
        [],
    ],
    ids=["one-missing", "another-namespace", "longer-name", "prefixed-name", "empty-list"],
)
def test_a_planted_workload_missing_from_the_held_back_list_fails(store, eod_gateway, entries):
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries)))
    result = _eod()
    assert result.status == "fail"
    assert "does not list" in result.reason


def test_a_planted_name_outside_the_held_back_list_does_not_count(store, eod_gateway):
    # The 🔇 silenced list names workloads too, before the held-back heading.
    lines = _recap([_listed(1, EOD_WORKLOADS[0])])
    lines.insert(1, f"    • `{EOD_NS}/{EOD_WORKLOADS[1]}` (3 events)")
    lines.append(_listed(9, EOD_WORKLOADS[1])[0])  # after the list's blank line
    _ring(store, EOD_CANARY, TASK, _eod_body(lines))
    assert "does not list" in _eod().reason


def test_a_held_back_list_cut_at_its_limit_without_the_plant_is_an_error(store, eod_gateway):
    entries = [_listed(n, f"seeded-{n}", ns="seeded", count=9000) for n in range(1, 11)]
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    result = _eod()
    assert result.status == "error"
    assert "cut" in result.reason


def test_a_cut_list_holding_one_planted_workload_is_still_an_error(store, eod_gateway):
    entries = [_listed(n, f"seeded-{n}", ns="seeded", count=9000) for n in range(1, 10)] + [_listed(10, EOD_WORKLOADS[0])]
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    assert _eod().status == "error"


def test_a_cut_list_whose_groups_rank_below_the_plant_fails(store, eod_gateway):
    # Each entry prints its count: a list cut at its ten whose smallest group has
    # fewer events than each planted row should have ranked the plant. Missing it
    # is the recap's fault, not a crowded install's.
    entries = [_listed(n, f"seeded-{n}", ns="seeded", count=3) for n in range(1, 11)]
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    result = _eod(planted_occurrences=500)
    assert result.status == "fail"
    assert "should have ranked" in result.reason


def test_a_cut_list_outranking_the_plant_is_an_error_with_its_count(store, eod_gateway):
    entries = [_listed(n, f"seeded-{n}", ns="seeded", count=500 + n) for n in range(1, 11)]
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    assert _eod(planted_occurrences=500).status == "error"


def test_a_cut_list_with_a_one_event_group_reads_its_count(store, eod_gateway):
    entries = [_listed(n, f"seeded-{n}", ns="seeded", count=9000) for n in range(1, 10)]
    entries.append([f"10. 🔹 *`seeded/one`* (`BackOff` • 1 event)"])
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    assert _eod(planted_occurrences=500).status == "fail"


def test_the_planted_count_must_be_positive():
    with pytest.raises(ValueError):
        EodRecapRunVerifier(type="eod_recap_run", stream=EOD_CANARY, namespace=EOD_NS, workloads=EOD_WORKLOADS,
                            since_state_file=STATE_FILE, planted_occurrences=0)


def test_a_cut_list_that_still_names_the_plant_passes(store, eod_gateway):
    entries = [_listed(1, EOD_WORKLOADS[0]), _listed(2, EOD_WORKLOADS[1])]
    _ring(store, EOD_CANARY, TASK, _eod_body(_recap(entries, tail=["_…and 2 further groups not listed._"])))
    assert _eod().status == "pass"


def test_a_canary_recap_not_marked_shadow_fails(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body(shadow=None))
    result = _eod()
    assert result.status == "fail"
    assert "not marked shadow" in result.reason


def test_a_live_recap_marked_shadow_fails(store, eod_gateway):
    eod_gateway.files[STATE_FILE]["schedule"] = EOD_LIVE
    _ring(store, EOD_LIVE, TASK, _eod_body(audit_id=EOD_LIVE))
    result = _eod(stream=EOD_LIVE, expect_shadow=False)
    assert result.status == "fail"
    assert "marked shadow" in result.reason


def test_a_live_recap_not_marked_shadow_passes(store, eod_gateway):
    eod_gateway.files[STATE_FILE]["schedule"] = EOD_LIVE
    _ring(store, EOD_LIVE, TASK, _eod_body(audit_id=EOD_LIVE, shadow=None))
    assert _eod(stream=EOD_LIVE, expect_shadow=False).status == "pass"


def test_a_canary_recap_with_an_entry_on_the_live_stream_fails(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body())
    _ring(store, EOD_LIVE, TASK, _eod_body(shadow=None))
    result = _eod()
    assert result.status == "fail"
    assert "live stream" in result.reason


def test_another_tasks_recap_on_the_live_stream_is_the_live_rows(store, eod_gateway):
    _ring(store, EOD_CANARY, TASK, _eod_body())
    _ring(store, EOD_LIVE, "task-live", _eod_body(shadow=None))
    assert _eod().status == "pass"


def test_a_recap_entry_with_no_lines_fails(store, eod_gateway):
    body = _eod_body()
    body.pop("lines")
    _ring(store, EOD_CANARY, TASK, body)
    assert "carries no lines" in _eod().reason


def test_an_unreachable_pod_is_an_error_for_the_recap(store, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", lambda script, timeout: json.dumps({"task_id": TASK}) if script.startswith("cat ") else "")
    assert _eod().status == "error"


@pytest.mark.parametrize(
    "fields",
    [
        {"stream": EOD_LIVE},  # a live stream with expect_shadow left true
        {"stream": EOD_CANARY, "expect_shadow": False},
        {"stream": "-canary"},
        {"stream": "Eod"},
        {"workloads": []},
        {"workloads": ["a/b"]},
        {"namespace": "a/b"},
    ],
    ids=["live-expecting-shadow", "canary-not-expecting-shadow", "bare-canary", "not-a-name", "no-workloads", "workload-not-a-name", "namespace-not-a-name"],
)
def test_the_recap_check_refuses_what_it_cannot_grade(fields):
    check = {"type": "eod_recap_run", "stream": EOD_CANARY, "namespace": EOD_NS, "workloads": EOD_WORKLOADS, "since_state_file": STATE_FILE, **fields}
    with pytest.raises(ValidationError):
        EodRecapRunVerifier(**check)


def test_the_recap_names_are_the_scripts():
    assert _constant(EOD, "_SECTION_HEADING") == helper_run.EOD_SECTION_HEADING
    assert _constant(EOD, "_LISTED_EMOJI") == helper_run.EOD_LISTED_EMOJI
    assert _constant(PROXY_CLIENT, "EOD_REPORT_ROUTE_PREFIX") + "events" == helper_run.EOD_EVENTS_ROUTE == EOD_ROUTE
    assert re.search(r'^EOD_REPORT_EVENTS_ROUTE = EOD_REPORT_ROUTE_PREFIX \+ "events"$', PROXY_CLIENT.read_text(), re.M)
    text = EOD.read_text()
    assert f'"*⚠️ {helper_run.EOD_READ_FAILURE} — it does not describe the fleet.*"' in text
    # The held-back section's lines are read against a recap the script renders
    # (test_the_check_reads_the_recap_the_script_renders), not against its source.
    assert helper_run.EOD_OVERFLOW_PREFIX == "_…and " and helper_run.EOD_OVERFLOW_MARK == " not listed._"
    assert _constant(EOD, "LISTED_SEVERITIES") is None and 'LISTED_SEVERITIES = frozenset({"Info"})' in text


def _rendered_recap(groups: list[tuple[str, str, int]], cluster_name: str) -> list[str]:
    """The recap's printed lines, rendered by the script itself, for held-back Info rows
    (cluster gke-host), split as its record splits them."""
    spec = importlib.util.spec_from_file_location("eod_report_generator_for_check", EOD)
    eod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(eod)
    rows = [
        {"cluster": "gke-host", "namespace": ns, "workload": workload, "object_uid": f"uid-{ns}-{workload}",
         "object_kind": "Pod", "reason": "BackOff", "message": "Back-off pulling image", "severity": "Info",
         "occurrences": count, "notified": 0, "created_at": "2026-12-22 20:00:00"}
        for ns, workload, count in groups
    ]
    summary = eod.filter_and_aggregate_events([eod.event_from_ledger_row(row) for row in rows])
    return eod.generate_markdown_report(summary, cluster_name=cluster_name, window_hours=24).split("\n")


@pytest.mark.parametrize("cluster_name", ["gke-host", "kubernetes-cluster"], ids=["gke-title", "kind-title"])
def test_the_check_reads_the_recap_the_script_renders(cluster_name):
    groups = [(EOD_NS, EOD_WORKLOADS[0], 500), (EOD_NS, EOD_WORKLOADS[1], 500), ("eval-alert-history", "eval-alert-history-api", 3)]
    entries, cut = helper_run.held_back_section(_rendered_recap(groups, cluster_name))
    assert not cut
    for workload in EOD_WORKLOADS:
        entry = helper_run.listed_entry(entries, EOD_NS, workload)
        assert entry is not None, entries
        assert helper_run.listed_count(entry) == 500
    assert helper_run.listed_entry(entries, EOD_NS, "eval-eod-recap") is None


def test_the_check_reads_a_rendered_cut_list():
    groups = [("seeded", f"noisy-{n}", 900 + n) for n in range(12)] + [(EOD_NS, EOD_WORKLOADS[0], 500)]
    entries, cut = helper_run.held_back_section(_rendered_recap(groups, "gke-host"))
    assert cut
    assert len(entries) == 10
    assert helper_run.listed_entry(entries, EOD_NS, EOD_WORKLOADS[0]) is None
    assert min(map(helper_run.listed_count, entries)) > 500


def test_the_recap_check_is_registered():
    entry_points = tomllib.loads((REPO / "bench" / "pyproject.toml").read_text())["project"]["entry-points"]["devops_bench.verifiers"]
    assert entry_points["eod_recap_run"] == "kube_agents_bench.helper_run:EodRecapRunVerifier"

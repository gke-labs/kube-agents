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

"""Tests for the session pod's tool-call capture read (``session_trajectory``)
and its merge into the inject fold's activity entries."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import check_passes
from kube_agents_bench import harness, idle_reply, session_trajectory, transcript, verifiers, worker_trajectory
from kube_agents_bench import inject_transport as inject

TASK = "task-7"
TASKS = Path(__file__).resolve().parents[1] / "tasks"
DELEGATE_CASE = "session-upgrade-question-delegates-before-reading"
GUARD_CASE = "session-single-cluster-read-stays-in-session"
VERSION_GUARD_CASE = "session-cluster-version-read-stays-in-session"
POD = "a2a-session-abc"

# A session route's activity stream from a gateway that strips tool input:
# name, call id, status and timing, no ``input``.
STRIPPED_PARTS: list[dict[str, Any]] = [
    {"tool": "Bash", "callId": "c1", "status": "completed", "durationMs": 120, "at": "2026-11-25T10:00:00Z"},
    {"tool": "Read", "callId": "c2", "status": "completed", "durationMs": 4, "at": "2026-11-25T10:00:01Z"},
]
BASH_INPUT = {"command": "kubectl get pods -A"}
READ_INPUT = {"file_path": "/scratch/notes.md"}
TRUNCATED_INPUT = {"truncated": True, "bytes": 4096, "head": '{"command": "cat <<EOF'}


def capture_doc(calls: list[dict[str, Any]], *, task: str = TASK, known: bool = True, **extra: Any) -> dict[str, Any]:
    return {"task": task, "known": known, "calls": calls, **extra}


def reply_of(doc: dict[str, Any]) -> str:
    return f"{session_trajectory.CAPTURE_PRESENT}\n{json.dumps(doc)}"


CAPTURE = capture_doc(
    [
        {"seq": 1, "tool": "Bash", "input": BASH_INPUT, "at": "2026-11-25T10:00:00Z"},
        {"seq": 2, "tool": "Read", "input": READ_INPUT, "at": "2026-11-25T10:00:01Z"},
    ]
)


def calls_of(fold: inject.Fold) -> list[dict[str, Any]]:
    return [e for e in fold.trajectory if e["name"] != inject.EVENT_ENTRY_ACTIVITY]


def marker_of(fold: inject.Fold) -> dict[str, Any]:
    return next(e for e in fold.trajectory if e["name"] == inject.EVENT_ENTRY_ACTIVITY)


def fold_of(parts: list[dict[str, Any]]) -> inject.Fold:
    fold = inject.Fold(TASK)
    fold.note_activity(parts, 0, 0)
    return fold


# --- parsing ---------------------------------------------------------------


def test_parse_reads_the_calls_in_seq_order() -> None:
    doc = capture_doc(list(reversed(CAPTURE["calls"])))
    got = session_trajectory.parse("noise\n" + reply_of(doc), TASK)
    assert got is not None and got.known and got.dropped == 0
    assert [(c["seq"], c["tool"], c["input"]) for c in got.calls] == [(1, "Bash", BASH_INPUT), (2, "Read", READ_INPUT)]


def test_no_sentinel_is_could_not_read_not_no_calls() -> None:
    assert session_trajectory.parse("", TASK) is None
    assert session_trajectory.parse(json.dumps(CAPTURE), TASK) is None


def test_known_false_is_a_capture_with_nothing_held() -> None:
    got = session_trajectory.parse(reply_of(capture_doc([], known=False)), TASK)
    assert got is not None and not got.known and got.calls == []


def test_truncated_input_is_kept_as_its_stand_in() -> None:
    doc = capture_doc([{"seq": 1, "tool": "Bash", "input": TRUNCATED_INPUT}])
    got = session_trajectory.parse(reply_of(doc), TASK)
    assert got is not None and got.calls[0]["input"] == TRUNCATED_INPUT


def test_dropped_count_is_read() -> None:
    doc = capture_doc([{"seq": 1, "tool": "Bash", "input": BASH_INPUT}], dropped=3)
    got = session_trajectory.parse(reply_of(doc), TASK)
    assert got is not None and got.dropped == 3


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        "[]",
        json.dumps(capture_doc([], task="other-task")),
        json.dumps({"task": TASK, "known": True, "calls": "x"}),
        json.dumps(capture_doc([{"seq": "1", "tool": "Bash"}])),
        json.dumps(capture_doc([{"seq": 1}])),
    ],
)
def test_a_malformed_capture_is_unread(body: str) -> None:
    assert session_trajectory.parse(f"{session_trajectory.CAPTURE_PRESENT}\n{body}", TASK) is None


# --- merge -------------------------------------------------------------------


def test_stripped_parts_take_their_args_from_the_capture() -> None:
    fold = fold_of(STRIPPED_PARTS)
    captured = session_trajectory.parse(reply_of(CAPTURE), TASK)
    assert captured is not None
    fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    calls = calls_of(fold)
    assert [(c["name"], c["args"], c["call_id"]) for c in calls] == [
        ("Bash", BASH_INPUT, "c1"),
        ("Read", READ_INPUT, "c2"),
    ]
    assert marker_of(fold)["args"] == {"calls": 2, "dropped": 0}


def test_a_truncated_captured_input_counts_as_truncated_on_the_marker() -> None:
    fold = fold_of(STRIPPED_PARTS[:1])
    captured = session_trajectory.parse(reply_of(capture_doc([{"seq": 1, "tool": "Bash", "input": TRUNCATED_INPUT}])), TASK)
    assert captured is not None
    fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    assert calls_of(fold)[0]["args"] == TRUNCATED_INPUT
    assert marker_of(fold)["args"][inject.ACTIVITY_INPUT_TRUNCATED_ARG] == 1


def test_a_name_mismatch_fills_nothing_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    fold = fold_of(STRIPPED_PARTS)
    doc = capture_doc([{"seq": 1, "tool": "Bash", "input": BASH_INPUT}, {"seq": 2, "tool": "Write", "input": READ_INPUT}])
    captured = session_trajectory.parse(reply_of(doc), TASK)
    assert captured is not None
    with caplog.at_level(logging.WARNING, logger="kube_agents_bench.session_trajectory"):
        fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    assert [c["args"] for c in calls_of(fold)] == [{}, {}]
    assert "'Read' in the activity and 'Write' in the capture" in caplog.text
    # Never an input in the log.
    assert "kubectl get pods" not in caplog.text and "/scratch/notes.md" not in caplog.text


def test_a_count_mismatch_fills_nothing_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    fold = fold_of(STRIPPED_PARTS)
    captured = session_trajectory.parse(reply_of(capture_doc(CAPTURE["calls"][:1])), TASK)
    assert captured is not None
    with caplog.at_level(logging.WARNING, logger="kube_agents_bench.session_trajectory"):
        fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    assert [c["args"] for c in calls_of(fold)] == [{}, {}]
    assert "2 activity calls, 1 captured" in caplog.text


def test_a_capture_that_dropped_calls_fills_nothing() -> None:
    fold = fold_of(STRIPPED_PARTS)
    captured = session_trajectory.parse(reply_of({**CAPTURE, "dropped": 1}), TASK)
    assert captured is not None
    assert session_trajectory.merge(fold.call_parts(), captured) == {}


def test_parts_that_carry_input_keep_it() -> None:
    own = {"command": "ls"}
    parts = [{**STRIPPED_PARTS[0], "input": own}, STRIPPED_PARTS[1]]
    fold = fold_of(parts)
    captured = session_trajectory.parse(reply_of(CAPTURE), TASK)
    assert captured is not None
    fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    assert [c["args"] for c in calls_of(fold)] == [own, READ_INPUT]


def test_a_part_left_without_input_is_marked_and_counted() -> None:
    """A part the executor sent with no input, and the capture didn't fill,
    is written with empty args and :data:`inject.ENTRY_INPUT_ABSENT_FIELD`,
    and the marker counts it (not as a loss). The scorer reads the mark per
    tool."""
    from kube_agents_bench import scoring

    own = {"command": "ls"}
    fold = fold_of([STRIPPED_PARTS[0], {**STRIPPED_PARTS[1], "input": own}])
    calls = calls_of(fold)
    assert calls[0]["args"] == {} and calls[0][inject.ENTRY_INPUT_ABSENT_FIELD] is True
    assert calls[1]["args"] == own and inject.ENTRY_INPUT_ABSENT_FIELD not in calls[1]
    assert marker_of(fold)["args"] == {"calls": 2, "dropped": 0, inject.ACTIVITY_INPUT_ABSENT_ARG: 1}
    assert scoring._inject_inputless_tools(fold.trajectory) == {"Bash"}
    assert not scoring._inject_blind([{"name": scoring.INJECT_TASK_EVENT}, *fold.trajectory])


def test_a_filled_part_carries_no_mark() -> None:
    fold = fold_of(STRIPPED_PARTS)
    assert all(c.get(inject.ENTRY_INPUT_ABSENT_FIELD) for c in calls_of(fold))
    captured = session_trajectory.parse(reply_of(CAPTURE), TASK)
    assert captured is not None
    fold.fill_inputs(session_trajectory.merge(fold.call_parts(), captured))
    assert all(inject.ENTRY_INPUT_ABSENT_FIELD not in c for c in calls_of(fold))
    assert inject.ACTIVITY_INPUT_ABSENT_ARG not in marker_of(fold)["args"]


def test_a_new_read_of_the_trace_drops_filled_inputs() -> None:
    fold = fold_of(STRIPPED_PARTS)
    fold.fill_inputs({0: BASH_INPUT})
    fold.note_activity(STRIPPED_PARTS, 0, 0)
    assert [c["args"] for c in calls_of(fold)] == [{}, {}]


def test_unknown_task_fills_nothing() -> None:
    fold = fold_of(STRIPPED_PARTS)
    assert session_trajectory.merge(fold.call_parts(), session_trajectory.SessionCapture(task=TASK, known=False)) == {}


# --- the kubectl exec ----------------------------------------------------------


class FakeRun:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout, self.returncode = stdout, returncode
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=self.stdout, stderr="boom")


def test_capture_execs_the_adapter_in_the_worker_container(monkeypatch: pytest.MonkeyPatch) -> None:
    run = FakeRun(reply_of(CAPTURE))
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    got = session_trajectory.capture([f"pod/{POD}", "-n", "ns", "--context", "ctx"], TASK, 5.0)
    assert got is not None and len(got.calls) == 2
    assert run.calls == [
        [
            "kubectl",
            "exec",
            f"pod/{POD}",
            "-n",
            "ns",
            "--context",
            "ctx",
            "-c",
            "worker",
            "--",
            "/usr/local/bin/worker-adapter",
            "trajectory",
            TASK,
        ]
    ]


def test_a_failed_exec_is_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_trajectory.subprocess, "run", FakeRun(reply_of(CAPTURE), returncode=1))
    assert session_trajectory.capture([f"pod/{POD}"], TASK, 5.0) is None


# --- the harness hook ----------------------------------------------------------


def exchange_of(parts: list[dict[str, Any]], *, child_count: int | None = 0) -> inject.Exchange:
    fold = fold_of(parts)
    fold.child_count = child_count
    return inject.Exchange(fold=fold, outcome=inject.OUTCOME_TERMINAL, conversation="inject:run/case/1", task_id=TASK)


def test_inject_result_fills_args_from_the_session_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_NAMESPACE", "kubeagents-system")
    monkeypatch.delenv("AGENT_CLUSTER_CONTEXT", raising=False)
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD])
    run = FakeRun(reply_of(CAPTURE))
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(exchange_of(STRIPPED_PARTS), {})
    calls = [e for e in result.trajectory if e["name"] in ("Bash", "Read")]
    assert [c["args"] for c in calls] == [BASH_INPUT, READ_INPUT]
    assert run.calls[0][2:5] == [f"pod/{POD}", "-n", "kubeagents-system"]


def test_inject_result_without_a_session_pod_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    run = FakeRun(reply_of(CAPTURE))
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(exchange_of(STRIPPED_PARTS), {})
    assert run.calls == []
    assert [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")] == [{}, {}]


def test_inject_result_with_inputs_on_every_part_never_looks(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_lookup(conversation: str) -> list[str]:
        raise AssertionError("looked up a session pod for parts that carry their input")

    monkeypatch.setattr(harness, "_capture_pods", no_lookup)
    parts = [{**STRIPPED_PARTS[0], "input": BASH_INPUT}]
    result = harness._inject_result(exchange_of(parts), {})
    assert [e["args"] for e in result.trajectory if e["name"] == "Bash"] == [BASH_INPUT]


def test_inject_result_on_a_pod_without_the_capture_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD])
    monkeypatch.setattr(session_trajectory.subprocess, "run", FakeRun("usage: worker-adapter ...", returncode=1))
    result = harness._inject_result(exchange_of(STRIPPED_PARTS), {})
    assert [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")] == [{}, {}]


# --- which pod, which turn ---------------------------------------------------


class PodRun:
    """A stub ``subprocess.run`` answering each pod's exec with that pod's reply."""

    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.pods: list[str] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        pod = next(a for a in argv if a.startswith("pod/"))[len("pod/") :]
        self.pods.append(pod)
        return subprocess.CompletedProcess(argv, 0, self.replies.get(pod, ""), "")


def test_a_warm_claimed_pod_is_found_by_the_task_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    # No pod carries the conversation's annotation (a pod claimed from the
    # warm pool): the capture comes from the unbound pod that holds the task.
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: ["warm-a", "warm-b"])
    run = PodRun({"warm-a": reply_of(capture_doc([], known=False)), "warm-b": reply_of(CAPTURE)})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(exchange_of(STRIPPED_PARTS), {})
    assert run.pods == ["warm-a", "warm-b"]
    assert [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")] == [BASH_INPUT, READ_INPUT]


@pytest.mark.parametrize("child_count", [1, None])
def test_a_turn_that_delegated_or_cant_say_reads_nothing(monkeypatch: pytest.MonkeyPatch, child_count: int | None) -> None:
    # After a delegation the parts are the wake turn's while the id is the
    # root's: the capture asked for would be another turn's.
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD])
    run = FakeRun(reply_of(CAPTURE))
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(exchange_of(STRIPPED_PARTS, child_count=child_count), {})
    assert run.calls == []
    assert [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")] == [{}, {}]


def test_capture_pods_prefer_the_annotated_pod_then_the_unbound_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "inject:run/case/1"

    def pod(name: str, created: str, *, annotations: dict[str, str] | None = None, **extra: Any) -> dict[str, Any]:
        return {"metadata": {"name": name, "creationTimestamp": created, "annotations": annotations or {}, **extra}, "status": {"phase": "Running"}}

    other = pod("bound-other", "2026-11-26T10:00:00Z", annotations={idle_reply.SESSION_KEY_ANNOTATION: "inject:other"})
    warm_new = pod("warm-new", "2026-11-26T10:05:00Z", annotations={"a2a.kubeagents.dev/warm": "true"})
    warm_old = pod("warm-old", "2026-11-26T10:01:00Z")
    gone = pod("warm-gone", "2026-11-26T09:00:00Z", deletionTimestamp="2026-11-26T10:06:00Z")
    items = [other, warm_new, warm_old, gone]
    monkeypatch.setattr(harness, "_kubectl_read", lambda argv, what: json.dumps({"items": items}))
    assert harness._capture_pods(key) == ["warm-old", "warm-new"]
    mine = pod("bound-mine", "2026-11-26T10:02:00Z", annotations={idle_reply.SESSION_KEY_ANNOTATION: key})
    items.append(mine)
    assert harness._capture_pods(key) == ["bound-mine"]


@pytest.mark.parametrize("route", ["platform", "session"])
def test_inject_result_records_the_doors_front_door(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    """A turn whose door reported its front door carries it as a harness entry,
    which the scorer reads for a case that declares requires_route (#7741)."""
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    exchange = exchange_of(STRIPPED_PARTS)
    exchange.fold.route = route
    result = harness._inject_result(exchange, {})
    entries = [e for e in result.trajectory if e["name"] == inject.ROUTE_ENTRY]
    assert entries == [{"name": inject.ROUTE_ENTRY, "args": {"route": route}, "status": "completed"}]


def test_inject_result_records_no_front_door_the_door_did_not_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    exchange = exchange_of(STRIPPED_PARTS)
    exchange.fold.route = ""
    result = harness._inject_result(exchange, {})
    assert not [e for e in result.trajectory if e["name"] == inject.ROUTE_ENTRY]


# --- the opening turn of a turn that delegated ------------------------------

OPENING_CAPTURE = capture_doc(
    [
        {"seq": 1, "tool": "Bash", "input": {"command": "gcloud container clusters list"}},
        {"seq": 2, "tool": "Skill", "input": {"skill": "workload-triage-scan"}},
        {"seq": 3, "tool": "Bash", "input": {"command": "kubectl get pods -A"}},
        {"seq": 4, "tool": "mcp__a2a__delegate", "input": {"to": "platform"}},
        {"seq": 5, "tool": "Bash", "input": {"command": "kubectl get nodes"}},
    ]
)


def opening_of(doc: dict[str, Any]) -> dict[str, Any]:
    captured = session_trajectory.parse(reply_of(doc), TASK)
    return session_trajectory.opening_entry(TASK, captured)


def test_opening_entry_counts_the_calls_before_the_first_delegate() -> None:
    entry = opening_of(OPENING_CAPTURE)
    assert entry == {
        "name": session_trajectory.OPENING_ENTRY,
        "args": {"calls_before_delegate": 3, "reads_before_delegate": 2, "delegated": True},
        "result": {"task": TASK, "tools_before_delegate": ["Bash", "Skill", "Bash"]},
        "status": "completed",
    }


def test_opening_entry_reads_core_agents_names() -> None:
    entry = opening_of(capture_doc([{"seq": 1, "tool": "bash"}, {"seq": 2, "tool": "a2a_delegate"}]))
    assert entry["args"] == {"calls_before_delegate": 1, "reads_before_delegate": 1, "delegated": True}


def test_a_core_agent_capture_that_delegated_after_two_reads_reads_as_delegated() -> None:
    """The capture of a staging run on core-agent: its delegate tool is
    ``a2a_delegate``, which once read as no delegation at all."""
    entry = opening_of(capture_doc([{"seq": 1, "tool": "bash"}, {"seq": 2, "tool": "bash"}, {"seq": 3, "tool": "a2a_delegate"}]))
    assert entry["args"] == {"calls_before_delegate": 2, "reads_before_delegate": 2, "delegated": True}
    assert entry["result"]["tools_before_delegate"] == ["bash", "bash"]


@pytest.mark.parametrize("name", ["delegate", "mcp__other__delegate", "x_delegate", "a2a_delegate_more"])
def test_only_the_harnesses_delegate_names_count_as_delegating(name: str) -> None:
    assert opening_of(capture_doc([{"seq": 1, "tool": name}]))["args"]["delegated"] is False


def test_the_delegate_names_follow_the_worker_adapter_and_the_harnesses() -> None:
    """The names are built from the worker adapter's constants and each
    harness's MCP naming, which this reads from the Go source."""
    repo = Path(__file__).resolve().parents[2]
    mcp = (repo / "a2a/worker-adapter/mcp.go").read_text(encoding="utf-8")
    assert re.search(r'DelegateToolName\s*=\s*"delegate"', mcp)
    assert re.search(r'DelegateMCPServer\s*=\s*"a2a"', mcp)
    main = (repo / "a2a/cmd/worker-adapter/main.go").read_text(encoding="utf-8")
    assert '"mcp__" + workeradapter.DelegateMCPServer + "__" + workeradapter.DelegateToolName' in main
    core = (repo / "a2a/cmd/core-agent-harness/mcp.go").read_text(encoding="utf-8")
    assert 'g.Name+"_"+t' in core
    assert session_trajectory.DELEGATE_TOOLS == {"mcp__a2a__delegate", "a2a_delegate"}


def test_opening_entry_delegating_first_counts_nothing() -> None:
    entry = opening_of(capture_doc([{"seq": 1, "tool": "mcp__a2a__delegate"}, {"seq": 2, "tool": "Bash"}]))
    assert entry["args"] == {"calls_before_delegate": 0, "reads_before_delegate": 0, "delegated": True}


def test_opening_entry_without_a_delegate_counts_every_call() -> None:
    entry = opening_of(capture_doc([{"seq": 1, "tool": "Bash"}, {"seq": 2, "tool": "Bash"}]))
    assert entry["args"] == {"calls_before_delegate": 2, "reads_before_delegate": 2, "delegated": False}


@pytest.mark.parametrize(
    "captured, reason",
    [
        (None, session_trajectory.OPENING_UNREAD),
        (session_trajectory.SessionCapture(task=TASK, known=False), session_trajectory.OPENING_UNKNOWN),
        (
            session_trajectory.SessionCapture(task=TASK, known=True, calls=[], dropped=3),
            session_trajectory.OPENING_DROPPED.format(dropped=3),
        ),
    ],
)
def test_an_opening_that_cannot_be_counted_is_an_error_with_its_args_withheld(
    captured: session_trajectory.SessionCapture | None, reason: str
) -> None:
    entry = session_trajectory.opening_entry(TASK, captured)
    assert entry["status"] == "error"
    assert entry["args"] == worker_trajectory.WITHHELD
    assert entry["result"] == {"task": TASK, "reason": reason}


def delegated_exchange(*, session_pod: str = POD, route: str = inject.ROUTE_SESSION, child_count: int | None = 1) -> inject.Exchange:
    exchange = exchange_of(STRIPPED_PARTS, child_count=child_count)
    exchange.fold.route = route
    exchange.fold.session_pod_reported, exchange.fold.session_pod = True, session_pod
    return exchange


def openings(result: Any) -> list[dict[str, Any]]:
    return [e for e in result.trajectory if e["name"] == session_trajectory.OPENING_ENTRY]


def test_a_delegating_session_turn_records_its_opening_from_the_pod_the_door_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_lookup(conversation: str) -> list[str]:
        raise AssertionError("listed session pods when the door's pod answered")

    monkeypatch.setattr(harness, "_capture_pods", no_lookup)
    run = PodRun({POD: reply_of(OPENING_CAPTURE)})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(delegated_exchange(), {})
    assert run.pods == [POD]
    assert [e["args"] for e in openings(result)] == [{"calls_before_delegate": 3, "reads_before_delegate": 2, "delegated": True}]
    # The wake's parts keep their empty args: the capture is another turn's.
    assert [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")] == [{}, {}]


def test_an_opening_the_door_named_no_pod_for_is_looked_for_on_the_session_pods(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: ["warm-a", "warm-b"])
    run = PodRun({"warm-a": reply_of(capture_doc([], known=False)), "warm-b": reply_of(OPENING_CAPTURE)})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(delegated_exchange(session_pod=""), {})
    assert run.pods == ["warm-a", "warm-b"]
    assert openings(result)[0]["status"] == "completed"


def test_an_opening_no_pod_holds_is_recorded_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD, "other"])
    run = PodRun({POD: reply_of(capture_doc([], known=False))})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(delegated_exchange(), {})
    assert run.pods == [POD, "other"]
    [entry] = openings(result)
    assert entry["status"] == "error" and entry["result"]["reason"] == session_trajectory.OPENING_UNKNOWN


def no_call_exchange() -> inject.Exchange:
    """A session turn that answered with no call: no child, an empty trace,
    and a named pod whose adapter, which registers a task on its first call,
    knows nothing of it."""
    exchange = delegated_exchange(child_count=0)
    exchange.fold.note_activity([], 0, 0)
    return exchange


@pytest.mark.parametrize("case", [GUARD_CASE, VERSION_GUARD_CASE])
def test_a_session_turn_with_no_call_counts_zero_and_fails_the_guards(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    monkeypatch.setattr(session_trajectory.subprocess, "run", PodRun({POD: reply_of(capture_doc([], known=False))}))
    [entry] = openings(harness._inject_result(no_call_exchange(), {}))
    assert entry["status"] == "completed"
    assert entry["args"] == {"calls_before_delegate": 0, "reads_before_delegate": 0, "delegated": False}
    assert _grade(_case_check(case, "the-opening-turn-reads-and-keeps-the-ask"), entry) == "fail"


def _with_parts(exchange: inject.Exchange) -> None:
    exchange.fold.note_activity([{**p, "input": {}} for p in STRIPPED_PARTS], 0, 0)


@pytest.mark.parametrize(
    "spoil",
    [
        _with_parts,
        lambda e: setattr(e.fold, "child_count", None),
        lambda e: setattr(e.fold, "child_count", 1),
        lambda e: setattr(e.fold, "activity", None),
        lambda e: e.fold.note_trace_stale(),
        lambda e: setattr(e.fold, "activity_dropped", 1),
        lambda e: setattr(e.fold, "activity_malformed", 1),
        lambda e: setattr(e.fold, "session_pod", None),
    ],
    ids=["calls-shown", "children-unreported", "delegated", "no-trace", "stale", "dropped", "malformed", "no-named-pod"],
)
def test_an_unknown_opening_stays_an_error_unless_the_door_shows_no_call(monkeypatch: pytest.MonkeyPatch, spoil: Any) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD])
    monkeypatch.setattr(session_trajectory.subprocess, "run", PodRun({POD: reply_of(capture_doc([], known=False))}))
    exchange = no_call_exchange()
    spoil(exchange)
    [entry] = openings(harness._inject_result(exchange, {}))
    assert entry["status"] == "error" and entry["result"]["reason"] == session_trajectory.OPENING_UNKNOWN


def test_an_unread_capture_of_a_turn_with_no_call_stays_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    monkeypatch.setattr(session_trajectory.subprocess, "run", PodRun({}))
    [entry] = openings(harness._inject_result(no_call_exchange(), {}))
    assert entry["status"] == "error" and entry["result"]["reason"] == session_trajectory.OPENING_UNREAD


def test_a_session_turn_that_did_not_delegate_records_its_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    run = PodRun({POD: reply_of(capture_doc([{"seq": 1, "tool": "Skill"}, {"seq": 2, "tool": "Bash"}]))})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    exchange = delegated_exchange(child_count=0)
    exchange.fold.note_activity([{**p, "input": {}} for p in STRIPPED_PARTS], 0, 0)
    result = harness._inject_result(exchange, {})
    assert [e["args"] for e in openings(result)] == [{"calls_before_delegate": 2, "reads_before_delegate": 1, "delegated": False}]


@pytest.mark.parametrize("holder", [POD, None])
def test_the_args_and_the_opening_share_one_read_of_the_pods(monkeypatch: pytest.MonkeyPatch, holder: str | None) -> None:
    # An undelegated turn with stripped parts wants the capture twice, for
    # its args and its opening: each pod is asked once, held or not.
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [POD, "other"])
    run = PodRun({holder: reply_of(CAPTURE)} if holder else {})
    monkeypatch.setattr(session_trajectory.subprocess, "run", run)
    result = harness._inject_result(delegated_exchange(child_count=0), {})
    assert run.pods == ([POD] if holder else [POD, "other"])
    filled = [e["args"] for e in result.trajectory if e["name"] in ("Bash", "Read")]
    assert filled == ([BASH_INPUT, READ_INPUT] if holder else [{}, {}])
    assert openings(result)[0]["status"] == ("completed" if holder else "error")


@pytest.mark.parametrize("child_count", [None, 2])
def test_the_opening_is_counted_whatever_the_door_says_of_its_children(monkeypatch: pytest.MonkeyPatch, child_count: int | None) -> None:
    # The capture says whether the opening turn called delegate.
    monkeypatch.setattr(harness, "_capture_pods", lambda conversation: [])
    monkeypatch.setattr(session_trajectory.subprocess, "run", PodRun({POD: reply_of(OPENING_CAPTURE)}))
    result = harness._inject_result(delegated_exchange(child_count=child_count), {})
    assert openings(result)[0]["args"]["delegated"] is True


def test_no_opening_entry_for_a_turn_the_platform_agent_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_lookup(conversation: str) -> list[str]:
        raise AssertionError("looked for a session pod on a platform turn")

    monkeypatch.setattr(harness, "_capture_pods", no_lookup)
    exchange = delegated_exchange(session_pod="", route=inject.ROUTE_PLATFORM, child_count=0)
    exchange.fold.note_activity([{**p, "input": {}} for p in STRIPPED_PARTS], 0, 0)
    assert openings(harness._inject_result(exchange, {})) == []


def test_a_door_that_reports_no_route_or_pod_gets_an_error_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_lookup(conversation: str) -> list[str]:
        raise AssertionError("looked for a session pod the door did not name")

    monkeypatch.setattr(harness, "_capture_pods", no_lookup)
    exchange = exchange_of([{**p, "input": {}} for p in STRIPPED_PARTS], child_count=None)
    exchange.fold.route = ""
    [entry] = openings(harness._inject_result(exchange, {}))
    assert entry["status"] == "error" and entry["args"] == worker_trajectory.WITHHELD
    assert entry["result"]["reason"] == session_trajectory.OPENING_NO_ROUTE


def _case_check(case: str, name: str) -> verifiers.ToolCalledVerifier:
    """The named ``tool_called`` check of a case's task.yaml, as the harness parses it."""
    spec = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))["verification_spec"]
    check = next(entry["check"] for entry in spec if entry["name"] == name)
    return verifiers.ToolCalledVerifier(**check)


def _entry_of(calls: list[str]) -> dict[str, Any]:
    doc = capture_doc([{"seq": i, "tool": tool} for i, tool in enumerate(calls, 1)])
    return session_trajectory.opening_entry(TASK, session_trajectory.parse(reply_of(doc), TASK))


def _grade(check: verifiers.ToolCalledVerifier, entry: dict[str, Any]) -> str:
    transcript.set("ok", [{"name": inject.EVENT_ENTRY_TASK}, entry], final_message="ok", started_at=1.0)
    try:
        got = check.verify(5.0)
    finally:
        transcript.clear()
    return got.status


@pytest.mark.parametrize(
    "calls, status",
    [
        (["mcp__a2a__delegate"], "pass"),
        (["ToolSearch", "Bash", "Skill", "mcp__a2a__delegate"], "pass"),
        (["Bash", "Bash", "Bash", "mcp__a2a__delegate"], "fail"),
        (["Skill", "Read", "Bash", "Bash", "mcp__a2a__delegate"], "fail"),
        (["run_command", "run_command", "run_command", "a2a_delegate"], "fail"),
        (["bash", "a2a_delegate"], "pass"),
        (["Bash", "Bash", "Bash"], "fail"),
        (None, "error"),
    ],
)
def test_the_delegate_cases_caps_grade_the_entry(calls: list[str] | None, status: str) -> None:
    check = _case_check(DELEGATE_CASE, "the-opening-turn-delegates-before-reading")
    entry = session_trajectory.opening_entry(TASK, None) if calls is None else _entry_of(calls)
    assert _grade(check, entry) == status


@pytest.mark.parametrize(
    "calls, status",
    [
        (["Skill", "Bash", "Bash"], "pass"),
        (["bash"], "pass"),
        ([], "fail"),
        (["Bash", "mcp__a2a__delegate"], "fail"),
        (None, "error"),
    ],
)
@pytest.mark.parametrize("case", [GUARD_CASE, VERSION_GUARD_CASE])
def test_the_guard_cases_check_grades_the_entry(case: str, calls: list[str] | None, status: str) -> None:
    check = _case_check(case, "the-opening-turn-reads-and-keeps-the-ask")
    entry = session_trajectory.opening_entry(TASK, None) if calls is None else _entry_of(calls)
    assert _grade(check, entry) == status


TURNS_EXHAUSTED = "the agent used up its turns before it answered; ask again with a smaller task"


@pytest.mark.parametrize(
    "report, passes",
    [
        ("All pods in kube-system are Running or Completed (`kubectl get pods -n kube-system`).", True),
        ("In kube-system, `fluentbit-gke-x7k2p` is CrashLoopBackOff: its container exits 137 (OOMKilled).", True),
        ("I ran `kubectl get pods -n kube-system` and have not finished.", False),
        ("Pods are running.", False),
        (f"kube-system: running checks. {TURNS_EXHAUSTED}", False),
    ],
)
def test_the_pod_guard_needs_an_answer(report: str, passes: bool) -> None:
    assert check_passes(GUARD_CASE, "the-session-answers", report) is passes


@pytest.mark.parametrize(
    "report, passes",
    [
        ("The control plane runs 1.33.5-gke.1080000 (`gcloud container clusters describe`).", True),
        ("Server Version: v1.32.4-gke.1415000", True),
        ("I'll check the control plane version with kubectl.", False),
        ("Client Version: v1.31.0, and the node at 10.1.2.3 is Ready.", False),
        (f"Checking 1.33.5-gke.1080000 against the channel. {TURNS_EXHAUSTED}", False),
    ],
)
def test_the_version_guard_needs_a_version(report: str, passes: bool) -> None:
    assert check_passes(VERSION_GUARD_CASE, "the-session-answers-with-the-version", report) is passes

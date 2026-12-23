"""The door ask (#2478): the shared A2A door client's per-call caller, its
wait to a terminal, the chain read from an ended task, the directive, and the
harness path that sends a case through the door as a named caller."""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path

import pytest
from kube_agents_bench import a2a_door, harness

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

TOKEN = "door-token-must-not-leak-0123456789"
D = a2a_door.DIRECTIVE


# --- the client: a caller per call ---------------------------------------------


class _Door(http.server.BaseHTTPRequestHandler):
    callers: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).callers.append(self.headers.get(a2a_door.CALLER_HEADER))
        out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"id": "t-1", "kind": "task"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@pytest.fixture
def door():
    _Door.callers = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Door)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
    yield a2a_door.Door(f"http://127.0.0.1:{srv.server_port}", TOKEN, timeout=5)
    srv.shutdown()


def test_each_call_may_name_its_caller_over_the_clients_default(door):
    door.send("hi", message_id="m-1")
    door.send("hi", message_id="m-2", caller=a2a_door.OTHER_CALLER)
    door.get("t-1", caller=a2a_door.OTHER_CALLER)
    door.get("t-1")
    door.cancel("t-1", caller="someone-else")
    assert _Door.callers == [
        a2a_door.DEFAULT_CALLER, a2a_door.OTHER_CALLER, a2a_door.OTHER_CALLER, a2a_door.DEFAULT_CALLER, "someone-else",
    ]


# --- reading an ended task -------------------------------------------------------


def _task(state="completed", meta=None, artifacts=None, history=None, status_text="✅ **completed**"):
    task = {"id": "t-1", "status": {"state": state, "message": {"parts": [{"kind": "text", "text": status_text}]}}}
    if meta is not None:
        task["metadata"] = meta
    if artifacts is not None:
        task["artifacts"] = artifacts
    if history is not None:
        task["history"] = history
    return task


def test_the_chain_reads_names_and_a_count_from_the_ended_tasks_metadata():
    assert a2a_door.chain_of(_task(meta={"childAddressees": ["platform", "cluster"], "childCount": 3})) == (
        ["platform", "cluster"], 3,
    )
    assert a2a_door.chain_of(_task(meta={"childAddressees": [], "childCount": 0})) == ([], 0)


@pytest.mark.parametrize("meta", [
    None,
    {"backend": "a2a"},  # a running task, or a gateway older than the keys
    {"childAddressees": ["platform"]},
    {"childCount": 1},
    {"childAddressees": "platform", "childCount": 1},
    {"childAddressees": [1], "childCount": 1},
    {"childAddressees": [], "childCount": -1},
    {"childAddressees": [], "childCount": True},
    {"childAddressees": [], "childCount": 1.0},
])
def test_a_chain_the_task_does_not_carry_whole_is_cant_say_never_none(meta):
    assert a2a_door.chain_of(_task(meta=meta)) == (None, None)


def test_the_result_is_the_artifact_never_a_history_chunk_or_the_doors_end_line():
    artifacts = [{"parts": [{"kind": "text", "text": "the fleet is healthy"}]}]
    assert a2a_door.task_result(_task(artifacts=artifacts)) == "the fleet is healthy"
    history = [{"role": "agent", "parts": [{"kind": "text", "text": "a chunk"}]}]
    assert a2a_door.task_result(_task(history=history)) == ""
    assert a2a_door.task_result(_task(status_text="✅ **completed**")) == ""


_RESULT = [{"parts": [{"kind": "text", "text": "an answer"}]}]


@pytest.mark.parametrize("state,source,line,artifacts,infra", [
    ("completed", "executor", "", _RESULT, False),
    ("failed", "executor", "reason: hermes-exited-nonzero - exit status 1", None, False),
    ("failed", "executor", "the model gave up", None, False),
    ("completed", "executor", "", None, True),  # nothing whole to grade
    ("completed", "supervisor", "", _RESULT, True),
    ("completed", "gateway", "", _RESULT, True),
    ("failed", "gateway-never-started", "", None, True),
    ("failed", "", "", None, True),
    ("rejected", "executor", "", None, True),
    ("canceled", "executor", "", None, True),
    ("failed", "executor", "reason: hermes-rate-limited - quota", None, True),
    ("failed", "executor", "reason: bridge-shutdown", None, True),
    ("canceled", "executor", "reason: canceled-before-start", None, True),
])
def test_an_ended_door_task_is_classified_as_the_inject_transport_classifies(state, source, line, artifacts, infra):
    task = _task(state, meta={"terminalSource": source}, artifacts=artifacts, status_text=line)
    assert bool(a2a_door.infrastructure_end(task)) is infra


# --- the wait to a terminal ------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


def _reads(*steps):
    """A tasks/get that returns or raises each step in turn, the last repeating."""
    queue = list(steps)

    def get():
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(step, BaseException):
            raise step
        return step

    return get


@pytest.mark.parametrize("deadline", [0.0, -1.0, float("nan"), float("inf")])
def test_a_deadline_that_is_not_finite_and_positive_is_refused(deadline):
    with pytest.raises(ValueError):
        a2a_door.await_terminal(lambda: _task(), deadline_s=deadline)


def _wait(get, deadline=60.0, **kw):
    clock = _Clock()
    return a2a_door.await_terminal(get, deadline_s=deadline, poll_s=5.0, clock=clock, sleep=clock.sleep, **kw)


@pytest.mark.parametrize("end", sorted(a2a_door.TERMINAL_STATES))
def test_any_terminal_is_a_graded_run(end):
    got = _wait(_reads(_task("working"), _task(end)))
    assert (got.state, got.infra) == (end, None)


def test_no_terminal_by_the_deadline_is_infrastructure():
    got = _wait(_reads(_task("working")), deadline=20)
    assert got.state == "working" and "did not end within 20s" in got.infra


def test_a_task_the_door_no_longer_holds_is_infrastructure():
    got = _wait(_reads(_task("working"), a2a_door.DoorError(a2a_door.ERR_TASK_NOT_FOUND, "task not found")))
    assert "no longer holds" in got.infra


def test_a_retryable_fault_is_polled_through_and_a_lasting_one_is_infrastructure():
    flaky = a2a_door.DoorUnavailable("HTTP 503", retryable=True)
    assert _wait(_reads(flaky, flaky, _task("completed"))).infra is None
    lasting = _wait(_reads(flaky), deadline=20)
    assert "still failing at the deadline" in lasting.infra


def test_a_fault_that_wont_clear_or_a_wrapper_giving_up_is_infrastructure_at_once():
    assert "HTTP 401" in _wait(_reads(a2a_door.DoorUnavailable("HTTP 401", retryable=False))).infra

    class GaveUp(RuntimeError):
        pass

    got = _wait(_reads(GaveUp("tunnel down")), transport_errors=(GaveUp,))
    assert "tunnel down" in got.infra


# --- the directive ----------------------------------------------------------------


def test_the_directive_names_the_caller_and_the_ask():
    assert a2a_door.parse(f"{D} caller=external-agent]\n/session ask the cluster agent") == a2a_door.DoorAsk(
        caller="external-agent", prompt="/session ask the cluster agent",
    )
    assert a2a_door.is_door_ask(f"{D} caller=x]\nask") and not a2a_door.is_door_ask("ask")
    assert a2a_door.parse("just ask") is None


@pytest.mark.parametrize("first", [
    f"{D}]",  # no caller
    f"{D} caller=a",  # unclosed
    f"{D} caller=a caller=b]",
    f"{D} caller=a deadline=3]",
    f"{D} caller]",
    f"{D} caller=:google:me@example.com]",  # a token-signed caller's prefix
    f"{D} caller=has/slash]",
    f"{D}caller=a]",
])
def test_a_bad_directive_is_refused(first):
    with pytest.raises(ValueError):
        a2a_door.parse(f"{first}\nask")


def test_a_directive_needs_an_ask_and_no_second_directive():
    with pytest.raises(ValueError):
        a2a_door.parse(f"{D} caller=a]\n")
    with pytest.raises(ValueError):
        a2a_door.parse(f"{D} caller=a]\n[bench:profile name=x] ask")


def test_the_harness_knows_the_directive():
    assert harness._unknown_directive(f"{D} caller=external-agent]\nask") == ""


# --- the case lint --------------------------------------------------------------


def _validator():
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "scripts" / "validate_bench_cases.py"
    spec = importlib.util.spec_from_file_location("validate_bench_cases_for_door_ask", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_lint_reads_the_harnesss_own_parser_and_its_trace_types_agree():
    from kube_agents_bench import cases, door_directive

    lint = _validator()
    assert lint.DOOR_DIRECTIVE_FILE.resolve() == Path(door_directive.__file__).resolve()
    assert a2a_door.parse is door_directive.parse and a2a_door.DIRECTIVE == door_directive.DIRECTIVE
    assert lint.DOOR_ASK_TRACE_CHECK_TYPES == cases.TRANSPORT_BLIND_CHECK_TYPES


@pytest.mark.parametrize("first", [
    f"{D}]",
    f"{D} caller=a",
    f"{D} caller=a caller=b]",
    f"{D} caller=a deadline=3]",
    f"{D} caller=:google:me@example.com]",
    f"{D}caller=a]",
])
def test_the_lint_refuses_a_malformed_door_directive_before_the_lease(first):
    assert any("prompt:" in p for p in _lint(f"{first}\nask", []))


def test_the_lint_refuses_a_door_ask_with_nothing_to_ask_or_a_second_directive():
    assert _lint(f"{D} caller=a]\n", [])
    assert _lint(f"{D} caller=a]\n[bench:profile name=x] ask", [])


def _lint(prompt, checks):
    problems: list[str] = []
    spec = {"prompt": prompt, "verification_spec": [{"name": "c", "check": c} for c in checks]}
    _validator()._door_ask_directive(spec, problems)
    return problems


def test_the_lint_refuses_a_trace_check_on_a_door_ask_however_deep():
    ask = f"{D} caller=external-agent]\n/session ask"
    assert _lint(ask, [{"type": "delegated_to", "required_addressees": ["platform"]}]) == []
    assert _lint(ask, [{"type": "tool_called", "name": "kubectl"}])
    nested = {"type": "none", "check": {"type": "all", "checks": [{"type": "worker_commands"}]}}
    assert _lint(ask, [nested])
    assert _lint("/session ask", [{"type": "tool_called", "name": "kubectl"}]) == []


def test_the_lint_refuses_a_door_directive_that_does_not_open_the_prompt():
    assert _lint(f"please {D} caller=x]\nask", [])


# --- the harness's door ask -------------------------------------------------------


class _FakeDoor:
    """A door whose task reads ``reads`` in order (the last repeats)."""

    def __init__(self, reads, send_error=None):
        self.reads = list(reads)
        self.send_error = send_error
        self.sends = []
        self.get_callers = []
        self.cancels = []

    def send(self, text, *, message_id, context_id=None, caller=None):
        self.sends.append({"text": text, "message_id": message_id, "context_id": context_id, "caller": caller})
        if self.send_error:
            raise self.send_error
        return {"id": "t-1", "contextId": context_id, "status": {"state": "submitted"}}

    def get(self, task_id, *, caller=None):
        self.get_callers.append(caller)
        step = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if isinstance(step, BaseException):
            raise step
        return step

    def cancel(self, task_id, *, caller=None):
        self.cancels.append(caller)
        return {"id": task_id}


@pytest.fixture
def door_ask(monkeypatch):
    monkeypatch.setenv("AGENT_A2A_DOOR_TOKEN", TOKEN)
    monkeypatch.setenv("AGENT_A2A_DOOR_URL", "http://door.invalid")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "1")
    monkeypatch.setenv("AGENT_A2A_DOOR_TIMEOUT", "60")
    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    clock = [0.0]
    monkeypatch.setattr(harness.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(harness.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(a2a_door.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(a2a_door.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(harness, "_write_eval_run", lambda identity: None)

    def run(reads, *, caller="external-agent", send_error=None, prompt=None):
        door = _FakeDoor(reads, send_error)
        monkeypatch.setattr(harness.a2a_door, "Door", lambda *a, **k: door)
        got = harness.KubeAgentsHarness()._execute(prompt or f"{D} caller={caller}]\n/session how is the fleet?")
        return got, door

    return run


def _infra(result):
    return bool(result.errors) and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def _ended(state="completed", source="executor", chain=(["platform"], 1), answer="the fleet is healthy"):
    meta = {"backend": "a2a", "terminalSource": source}
    if chain is not None:
        meta.update(childAddressees=chain[0], childCount=chain[1])
    return _task(state, meta=meta, artifacts=[{"parts": [{"kind": "text", "text": answer}]}])


def test_a_door_ask_runs_as_its_caller_and_carries_the_chain_for_delegated_to(door_ask):
    got, door = door_ask([_task("working"), _ended()], caller=a2a_door.OTHER_CALLER)
    assert not got.errors, got.errors
    assert door.sends[0]["caller"] == a2a_door.OTHER_CALLER and door.sends[0]["text"] == "/session how is the fleet?"
    assert set(door.get_callers) == {a2a_door.OTHER_CALLER}
    assert got.output == "the fleet is healthy" and got.metadata["final_message"] == "the fleet is healthy"
    assert (got.metadata["child_addressees"], got.metadata["child_count"]) == (["platform"], 1)
    assert got.metadata["transport"] == "a2a-door" and got.metadata["a2a_door_caller"] == a2a_door.OTHER_CALLER
    assert [e["name"] for e in got.trajectory] == [
        harness._A2A_DOOR_SEND_ENTRY, harness._A2A_DOOR_STATUS_ENTRY, harness.inject.EVENT_ENTRY_STATUS,
    ]
    assert TOKEN not in json.dumps(got.trajectory) + json.dumps(got.metadata, default=str)


def test_a_door_ask_runs_whatever_the_lanes_transport(door_ask, monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "console")
    got, door = door_ask([_ended()])
    assert not got.errors and door.sends


def test_a_chain_that_delegated_nothing_reads_zero_and_one_not_shown_reads_none(door_ask):
    got, _ = door_ask([_ended(chain=([], 0))])
    assert (got.metadata["child_addressees"], got.metadata["child_count"]) == ([], 0)
    got, _ = door_ask([_ended(chain=None)])
    assert not got.errors
    assert (got.metadata["child_addressees"], got.metadata["child_count"]) == (None, None)


def test_a_failure_the_executor_reported_is_graded_on_its_line(door_ask):
    task = _ended(state="failed", source="executor")
    task.pop("artifacts")
    task["status"]["message"]["parts"][0]["text"] = "reason: hermes-exited-nonzero - exit status 1"
    got, _ = door_ask([task])
    assert not _infra(got) and got.output == "reason: hermes-exited-nonzero - exit status 1"


@pytest.mark.parametrize("state,source", [
    ("failed", "gateway"), ("failed", "gateway-never-started"), ("completed", "supervisor"), ("failed", ""),
    ("rejected", "executor"), ("canceled", "executor"),
])
def test_an_end_that_is_not_the_models_answer_is_infrastructure(door_ask, state, source):
    got, door = door_ask([_ended(state=state, source=source)])
    assert _infra(got) and not door.cancels  # ended: nothing left to cancel


def test_a_send_that_started_no_task_is_infrastructure(door_ask, monkeypatch):
    got, door = door_ask([_ended()])
    door.send = lambda *a, **k: {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "busy"}]}
    got = harness.KubeAgentsHarness()._execute(f"{D} caller=external-agent]\nask")
    assert _infra(got) and "started no task" in got.errors[0] and "busy" in got.errors[0]


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-5"])
def test_a_timeout_that_is_not_finite_and_positive_is_an_error(door_ask, monkeypatch, value):
    monkeypatch.setenv("AGENT_A2A_DOOR_TIMEOUT", value)
    got, door = door_ask([_ended()])
    assert got.errors and not _infra(got) and not door.sends


def test_a_graded_door_ask_is_a_real_run_to_the_scorer(door_ask):
    """The door reports no token usage, so the record carries the inject
    transport's status entry (final), which rung 3 reads as the run, and
    which does not make it an inject record."""
    from kube_agents_bench import scoring

    got, _ = door_ask([_ended()])
    assert not got.errors
    assert scoring._a2a_run_evidence(got.trajectory)
    assert not scoring.is_inject_record(got.trajectory)


def test_no_terminal_by_the_deadline_is_infrastructure_and_cancels_the_task(door_ask):
    got, door = door_ask([_task("working")])
    assert _infra(got) and "did not end within 60s" in got.errors[0]
    assert door.cancels == ["external-agent"]


def test_a_refused_send_is_infrastructure_and_not_retried(door_ask):
    got, door = door_ask([_ended()], send_error=a2a_door.DoorError(-32600, "the caller is not mapped"))
    assert _infra(got) and "refused message/send as 'external-agent'" in got.errors[0]
    assert len(door.sends) == 1


def test_no_token_is_infrastructure(door_ask, monkeypatch):
    monkeypatch.delenv("AGENT_A2A_DOOR_TOKEN")
    got, door = door_ask([_ended()])
    assert _infra(got) and not door.sends


def test_a_malformed_door_directive_is_an_error_not_a_send(door_ask):
    got, door = door_ask([_ended()], prompt=f"{D} caller=a b]\nask")
    assert got.errors and not door.sends


@pytest.mark.parametrize("check", [
    {"required_addressees": ["platform"]},  # a listed caller's case
    {"max_children": 0},  # an unlisted caller's case
    {"forbidden_addressees": [".+"]},
])
def test_a_door_ask_on_a_gateway_that_shows_no_chain_errors_delegated_to_never_pass_or_fail(door_ask, check):
    """Before the gateway shows the chain on a door task, a door case's
    delegated_to is an error (unknown), never a false green or a false red."""
    from kube_agents_bench import transcript
    from kube_agents_bench.verifiers import DelegatedToVerifier

    got, _ = door_ask([_ended(chain=None)])
    assert not got.errors
    transcript.set(
        got.output, got.trajectory,
        child_addressees=got.metadata.get("child_addressees"), child_count=got.metadata.get("child_count"),
    )
    res = DelegatedToVerifier(type="delegated_to", **check).verify(5.0)
    assert res.status == "error" and not res.success, res.reason

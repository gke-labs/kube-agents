"""The reply-under-pushed-report replay: its prompt, its in-pod plant, and how the turns become one result."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import cases, harness, pushed_report, scoring
from kube_agents_bench.worker_trajectory import HERMES_PYTHON

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

DIRECTIVE = pushed_report.DIRECTIVE
PROMPT = f"""{DIRECTIVE}
opening: Say OK and nothing else.
report: Capacity watch: node pool np-quartz-7 in seeded-a is at 92% allocatable CPU.
reply: Which pool did that report say was close to full?
"""


def test_an_ordinary_ask_is_not_a_replay():
    assert pushed_report.parse("check the pods on x") is None
    assert pushed_report.parse("check\n" + DIRECTIVE) is None
    assert not pushed_report.is_reply_under_pushed_report("check the pods")


def test_the_three_fields_parse():
    assert pushed_report.parse(PROMPT) == pushed_report.Replay(
        "Say OK and nothing else.",
        "Capacity watch: node pool np-quartz-7 in seeded-a is at 92% allocatable CPU.",
        "Which pool did that report say was close to full?",
    )


def test_a_report_of_several_lines_writes_its_line_breaks_as_backslash_n():
    replay = pushed_report.parse(f"{DIRECTIVE}\nopening: a\nreport: first line\\n\\n- a row\\n[a block]\nreply: c \\n d")
    assert replay.report == "first line\n\n- a row\n[a block]"
    # Only the report: a reply is what a person typed, on one line.
    assert replay.reply == "c \\n d"


@pytest.mark.parametrize("report", ["\\n", "\\n\\n", " \\n \\n "])
def test_a_report_of_only_line_breaks_is_a_missing_report(report):
    """The empty check runs on the report as it will be stored: written as
    escapes, a report of nothing but line breaks got past it and was planted."""
    with pytest.raises(ValueError, match="missing report"):
        pushed_report.parse(f"{DIRECTIVE}\nopening: a\nreport: {report}\nreply: c")


@pytest.mark.parametrize(
    "body",
    [
        "opening: a\nreport: b",
        "opening: a\nreport: b\nreply:",
        "opening: a\nreport: b\nreply: c\nextra: d",
        "opening: a\nreport: b\nreply: c\nnot a field",
        "opening: a\nopening: a2\nreport: b\nreply: c",
    ],
)
def test_a_bad_prompt_is_refused(body):
    with pytest.raises(ValueError):
        pushed_report.parse(f"{DIRECTIVE}\n{body}")


def test_a_near_miss_directive_is_refused_not_sent():
    """A folded or one-line prompt glues the fields onto the directive line."""
    glued = f"{DIRECTIVE} opening: Say OK. report: np-quartz-7 at 92%. reply: which pool?"
    assert pushed_report.is_reply_under_pushed_report(glued)
    with pytest.raises(ValueError):
        pushed_report.parse(glued)
    with pytest.raises(ValueError):
        pushed_report.parse(f"{DIRECTIVE} extra\nopening: a\nreport: b\nreply: c")


def test_another_transport_refuses_the_replay(monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "console")
    got = harness.KubeAgentsHarness()._execute(PROMPT)
    assert DIRECTIVE in " ".join(got.errors)
    glued = harness.KubeAgentsHarness()._execute(f"{DIRECTIVE} opening: a report: b reply: c")
    assert DIRECTIVE in " ".join(glued.errors)


def test_the_module_imports_without_devops_bench():
    """scripts/test_eval_rosters.py imports it into the scripts test sweep, which installs no devops_bench."""
    code = (
        "import sys; sys.modules['devops_bench'] = None; sys.modules['devops_bench.agents'] = None; "
        "import kube_agents_bench.pushed_report; print('ok')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr


def test_the_plant_entry_is_harness_written():
    assert pushed_report.PLANT_ENTRY in cases.HARNESS_WRITTEN_ENTRIES


class _Incidents(BaseHTTPRequestHandler):
    rows: list[dict] = []
    auths: list[str] = []
    status = 200

    def do_POST(self):  # noqa: N802 - http.server's name
        length = int(self.headers.get("Content-Length") or 0)
        _Incidents.rows.append(json.loads(self.rfile.read(length)))
        _Incidents.auths.append(self.headers.get("Authorization") or "")
        self.send_response(_Incidents.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"stored"}')

    def log_message(self, *_):
        return


@pytest.fixture
def incidents_server():
    _Incidents.rows, _Incidents.auths, _Incidents.status = [], [], 200
    server = HTTPServer(("127.0.0.1", 0), _Incidents)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _run_plant(url: str, session: str, conversation: str, report: str, key: str = "kv-key") -> str:
    """Run the in-pod script under this interpreter against a local stand-in server."""
    command = pushed_report.plant_command(session, conversation, report)
    command = command.replace(shlex.quote(pushed_report.SESSION_KV_DEFAULT_URL), shlex.quote(url))
    command = command.replace(shlex.quote(HERMES_PYTHON), shlex.quote(sys.executable))
    env = {"PATH": "/usr/bin:/bin", "SESSION_KV_API_KEY": key}
    proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=env, timeout=30, check=False)
    return proc.stdout


def test_the_plant_posts_the_row_the_notifier_would(incidents_server):
    out = _run_plant(incidents_server, "a2a-ctx-1", "inject:devops-bench-1/chat-reply-under-pushed-report/1", "the report")
    payload = pushed_report.plant(lambda cmd, timeout: out, "a2a-ctx-1", "x", "the report", 1.0)
    assert payload["stored"] is True
    assert _Incidents.rows == [
        {
            "chat_id": "a2a-ctx-1",
            "thread_id": "inject:devops-bench-1/chat-reply-under-pushed-report/1",
            "report": "the report",
        }
    ]
    assert _Incidents.auths == ["Bearer kv-key"]


def test_a_refused_post_is_a_broken_plant(incidents_server):
    _Incidents.status = 401
    out = _run_plant(incidents_server, "a2a-ctx-1", "c", "r")
    with pytest.raises(pushed_report.PlantBroken):
        pushed_report.plant(lambda cmd, timeout: out, "a2a-ctx-1", "c", "r", 1.0)


def test_a_script_that_never_ran_is_unavailable():
    with pytest.raises(pushed_report.PlantUnavailable):
        pushed_report.plant(lambda cmd, timeout: "", "a2a-ctx-1", "c", "r", 1.0)
    with pytest.raises(pushed_report.PlantUnavailable):
        pushed_report.plant(lambda cmd, timeout: "error: unable to upgrade connection", "a2a-ctx-1", "c", "r", 1.0)


def test_a_reply_that_is_not_json_is_broken():
    with pytest.raises(pushed_report.PlantBroken):
        pushed_report.plant(lambda cmd, timeout: f"{pushed_report.SENTINEL}\nTraceback", "a2a-ctx-1", "c", "r", 1.0)


def test_merge_grades_the_reply_turn_and_keeps_both_trajectories():
    opening = AgentResult(
        output="OK",
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=["first"],
        metadata={"final_message": "OK", "task_id": "task-1", "conversation": "c"},
    )
    reply = AgentResult(
        output="np-quartz-7, at 92%.",
        trajectory=[{"name": "a2a.status-update", "args": {"state": "working"}}],
        tokens={"total": 1},
        errors=["second"],
        metadata={"final_message": "np-quartz-7, at 92%.", "task_id": "task-2", "conversation": "c"},
    )
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True, "status": 200})
    merged = pushed_report.merge(opening, reply, entry)
    assert merged.output == "np-quartz-7, at 92%."
    assert merged.metadata["final_message"] == "np-quartz-7, at 92%."
    assert merged.metadata["task_id"] == "task-2"
    assert merged.metadata["pushed_report"]["opening_final_message"] == "OK"
    assert merged.metadata["pushed_report"]["opening_task_id"] == "task-1"
    assert [e["name"] for e in merged.trajectory] == ["a2a.status-update", pushed_report.PLANT_ENTRY, "a2a.status-update"]
    assert merged.trajectory[1]["status"] == "completed"
    assert merged.trajectory[1]["args"] == {"session": "a2a-ctx-1", "conversation": "inject:c"}
    assert type(merged) is AgentResult
    assert merged.errors == ["first", "second"]
    assert merged.tokens == {"total": 1}


@pytest.mark.parametrize("opening_marked, reply_marked", [(True, False), (False, True), (True, True)])
def test_merge_keeps_a_no_worker_calls_entry_only_when_both_turns_carry_one(opening_marked, reply_marked):
    """#5371: the entry speaks for the cards of the turn that wrote it, so a
    merge beside a turn without one drops it rather than grading that turn's
    cards as zero worker calls."""
    from kube_agents_bench import worker_trajectory

    def turn(marked: bool, card: str) -> AgentResult:
        trajectory = [{"name": "kanban_create"}]
        if marked:
            trajectory.append(worker_trajectory.no_worker_calls_entry([card]))
        return AgentResult(output="x", trajectory=trajectory, tokens={}, errors=[], metadata={"final_message": "x"})

    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True, "status": 200})
    merged = pushed_report.merge(turn(opening_marked, "t_1"), turn(reply_marked, "t_2"), entry)
    kept = [e for e in merged.trajectory if e["name"] == worker_trajectory.NO_WORKER_CALLS_ENTRY]
    assert len(kept) == (2 if opening_marked and reply_marked else 0)


def test_merge_leads_with_a_reply_the_card_wait_marked_as_infrastructure():
    """The card wait runs on the reply before the merge and can mark it in place (a
    worker's card that died on a rate limit). Behind the opening turn's warning the
    marker would not be the first error."""
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True, "status": 200})

    def turns():
        opening = AgentResult(output="OK", trajectory=[], tokens={}, errors=["skipped an item"], metadata={})
        reply = AgentResult(output="x", trajectory=[], tokens={}, errors=["a reply warning"], metadata={"final_message": "x"})
        return opening, reply

    opening, reply = turns()
    harness._mark_result_infra_failure(reply, "a worker's card ended on a rate limit")
    marked = pushed_report.merge(opening, reply, entry, reply_wait_covered_session=True)
    assert marked.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert marked.errors[1:] == ["a reply warning", "skipped an item"]
    assert reply.metadata[pushed_report.INFRA_FAILURE_KEY] == "a worker's card ended on a rate limit"
    # A reply with no such mark keeps the opening's errors first.
    opening, reply = turns()
    assert pushed_report.merge(opening, reply, entry).errors == ["skipped an item", "a reply warning"]


def test_merge_keeps_the_replys_no_worker_calls_entry_when_its_wait_covered_the_session():
    """The reply turn's card wait reads the whole session's cards, the opening
    turn's with them, and the opening turn never waits. So the reply's entry
    speaks for both turns when that wait ran, and a `workers` check grades
    zero worker calls rather than setting the record aside."""
    from kube_agents_bench import worker_trajectory

    opening = AgentResult(output="OK", trajectory=[{"name": "a2a.status-update"}], tokens={}, errors=[], metadata={})
    reply = AgentResult(
        output="x",
        trajectory=[{"name": "kanban_create"}, worker_trajectory.no_worker_calls_entry(["t_1"])],
        tokens={},
        errors=[],
        metadata={"final_message": "x"},
    )
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True, "status": 200})

    covered = pushed_report.merge(opening, reply, entry, reply_wait_covered_session=True)
    assert [e["name"] for e in covered.trajectory].count(worker_trajectory.NO_WORKER_CALLS_ENTRY) == 1
    # Without that wait the entry speaks for the reply's cards only, and is dropped as before.
    uncovered = pushed_report.merge(opening, reply, entry)
    assert worker_trajectory.NO_WORKER_CALLS_ENTRY not in [e["name"] for e in uncovered.trajectory]


def test_merge_sums_both_turns_tokens_bucket_by_bucket():
    """An inject record's tokens are the chain's usage; the run's are both turns'."""
    opening = AgentResult(
        output="OK", trajectory=[], tokens={"input": 10, "output": 2, "total": 12, "cached": None,
                                              "children": {"input": 3, "output": 1, "total": 4}},
        errors=[], metadata={},
    )
    reply = AgentResult(
        output="np-quartz-7", trajectory=[], tokens={"input": 100, "output": 20, "total": 120, "cached": None,
                                                     "children": {"input": 30, "output": 10, "total": 40}, "usage_partial": True},
        errors=[], metadata={},
    )
    merged = pushed_report.merge(opening, reply, pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True}))
    assert merged.tokens == {"input": 110, "output": 22, "total": 132, "cached": None,
                             "children": {"input": 33, "output": 11, "total": 44}, "usage_partial": True}
    assert opening.tokens["total"] == 12 and reply.tokens["total"] == 120


# The two-turn orchestration in the harness: the opening turn's conversation
# and identity are what the reply is sent on, the plant is keyed to the
# conversation's Hermes session, and the run is graded on the reply.
from kube_agents_bench import inject_transport as inject  # noqa: E402


def _completed_exchange(conversation: str, context_id: str) -> inject.Exchange:
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    probe = inject.Probe(context_id=context_id)
    return inject.Exchange(fold, inject.OUTCOME_TERMINAL, conversation, "task-1", probe)


def _opening(conversation: str) -> AgentResult:
    return AgentResult(
        output="OK",
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={
            "final_message": "OK",
            "task_id": "task-1",
            "conversation": conversation,
            "run_id": "devops-bench-abc",
            "case_id": "chat-reply-under-pushed-report",
            "repetition": "2",
            "message_id": "devops-bench-abc/chat-reply-under-pushed-report/2",
        },
    )


def _stored(cmd: str, timeout: float) -> str:
    return f"{pushed_report.SENTINEL}\n" + json.dumps({"stored": True, "status": 200})


def test_the_reply_goes_on_the_openings_conversation_with_its_identity(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    shells: list[str] = []
    follow_ups: list = []

    def shell(cmd: str, timeout: float) -> str:
        shells.append(cmd)
        return _stored(cmd, timeout)

    reply_result = AgentResult(
        output="np-quartz-7, at 92%.", trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={}, errors=[], metadata={"final_message": "np-quartz-7, at 92%.", "task_id": "task-2"},
    )

    def fake_inject(self, prompt, *, follow_up=None):
        follow_ups.append((prompt, follow_up))
        return reply_result

    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    replay = pushed_report.parse(PROMPT)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), replay
    )

    assert len(shells) == 1
    assert shlex.quote("a2a-ctx-77") in shells[0] or "a2a-ctx-77" in shells[0]
    assert conversation in shells[0]
    assert replay.report in shells[0]
    assert follow_ups == [
        (
            replay.reply,
            harness._InjectFollowUp(
                conversation=conversation,
                run_id="devops-bench-abc",
                case_id="chat-reply-under-pushed-report",
                repetition="2",
                suffix=pushed_report.REPLY_SUFFIX,
            ),
        )
    ]
    assert got.output == "np-quartz-7, at 92%."
    assert got.metadata["final_message"] == "np-quartz-7, at 92%."
    assert [e["name"] for e in got.trajectory] == ["a2a.status-update", pushed_report.PLANT_ENTRY, "a2a.status-update"]
    assert got.trajectory[1]["args"] == {"session": "a2a-ctx-77", "conversation": conversation}
    assert got.metadata["pushed_report"]["opening_final_message"] == "OK"


def test_an_opening_turn_that_did_not_complete_sends_nothing(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    monkeypatch.setattr(harness, "_agent_shell", lambda cmd, timeout: pytest.fail("the plant ran"))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_FAILED, inject.TERMINAL_SOURCE_EXECUTOR, "reason: hermes-api-refused")
    exchange = inject.Exchange(fold, inject.OUTCOME_TERMINAL, conversation, "task-1", inject.Probe(context_id="ctx-77"))
    opening = _opening(conversation)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(opening, exchange, pushed_report.parse(PROMPT))
    assert got is opening
    assert any(pushed_report.DIRECTIVE in e and "failed" in e for e in got.errors)


def test_a_door_with_no_context_id_is_infrastructure(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    monkeypatch.setattr(harness, "_agent_shell", lambda cmd, timeout: pytest.fail("the plant ran"))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, ""), pushed_report.parse(PROMPT)
    )
    assert got.errors and "contextId" in " ".join(got.errors)
    assert got.metadata.get("final_message") is None


def test_a_broken_plant_is_an_errored_run_and_sends_no_reply(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    monkeypatch.setattr(
        harness, "_agent_shell",
        lambda cmd, timeout: f"{pushed_report.SENTINEL}\n" + json.dumps({"stored": False, "error": "HTTPError: 401"}),
    )
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT)
    )
    assert got.errors and "401" in " ".join(got.errors)


def test_a_follow_up_reuses_the_conversation_and_suffixes_the_message_id(monkeypatch):
    """The inject path itself, driven to its POST: a follow-up mints nothing anew."""
    seen: dict = {}

    class FakeTask:
        """Records what the POST would carry, then fails the exchange before any request."""

        def __init__(self, *, base_url, conversation, prompt, token, author=None, message_id=""):
            seen.update(conversation=conversation, prompt=prompt, message_id=message_id)
            self.conversation = conversation
            self.task_id = ""
            self.first_event_grace = 0.0
            self.unanswered_post = False
            self.inject_only = False
            self.backend = ""
            self.refusal = ""

        def preflight(self):
            raise inject.InjectUnavailable("stop here", retryable=False)

        def recover_task_id(self):
            return ""

    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "tok")
    monkeypatch.setenv("AGENT_INJECT_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(harness.inject, "InjectTask", FakeTask)
    monkeypatch.setattr(harness, "_inject_identity", lambda: pytest.fail("a follow-up minted a new identity"))
    follow_up = harness._InjectFollowUp(
        conversation="inject:devops-bench-abc/chat-reply-under-pushed-report/2",
        run_id="devops-bench-abc",
        case_id="chat-reply-under-pushed-report",
        repetition="2",
        suffix=pushed_report.REPLY_SUFFIX,
    )
    got = harness.KubeAgentsHarness()._execute_inject("which pool?", follow_up=follow_up)
    assert got.errors
    assert seen == {
        "conversation": "inject:devops-bench-abc/chat-reply-under-pushed-report/2",
        "prompt": "which pool?",
        "message_id": "devops-bench-abc/chat-reply-under-pushed-report/2/reply",
    }


def test_a_completed_opening_read_off_the_stream_is_infrastructure(monkeypatch):
    """The deliverable is the reply turn, which cannot be sent on a record the relay still holds."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    monkeypatch.setattr(harness, "_agent_shell", lambda cmd, timeout: pytest.fail("the plant ran"))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    exchange = inject.Exchange(fold, inject.OUTCOME_STREAM_TERMINAL, conversation, "task-1", inject.Probe(context_id="ctx-77"))
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(_opening(conversation), exchange, pushed_report.parse(PROMPT))
    assert got.errors and inject.OUTCOME_STREAM_TERMINAL in " ".join(got.errors)
    assert got.metadata.get("final_message") is None


def _absorbed(conversation: str) -> AgentResult:
    return AgentResult(
        output="", trajectory=[], tokens={}, errors=["no-task"],
        metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED, "refusal": inject.REFUSAL_NO_TASK, "conversation": conversation},
    )


def test_a_reply_absorbed_as_a_steer_is_sent_again_under_a_fresh_id(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    suffixes: list[str] = []
    slept: list[float] = []
    answered = AgentResult(
        output="np-quartz-7, at 92%.", trajectory=[], tokens={}, errors=[],
        metadata={"final_message": "np-quartz-7, at 92%.", "task_id": "task-2", "outcome": inject.OUTCOME_TERMINAL},
    )

    def fake_inject(self, prompt, *, follow_up=None):
        suffixes.append(follow_up.suffix)
        return _absorbed(conversation) if len(suffixes) == 1 else answered

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: slept.append(s))
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT), retry_seconds=7.0
    )
    assert suffixes == ["/reply", "/reply-2"]
    assert slept == [7.0]
    assert got.output == "np-quartz-7, at 92%."


def test_a_reply_absorbed_three_times_is_infrastructure(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    suffixes: list[str] = []

    def fake_inject(self, prompt, *, follow_up=None):
        suffixes.append(follow_up.suffix)
        return _absorbed(conversation)

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT)
    )
    assert suffixes == ["/reply", "/reply-2", "/reply-3"]
    assert got.errors and "absorbed" in " ".join(got.errors)
    assert got.metadata.get("final_message") is None


def test_an_infra_failed_reply_is_the_runs_infra_failure_not_a_merge(monkeypatch):
    """A reply turn lost in transport keeps _infra_failure's shape: no output, no
    trajectory, the marker alone; the opening's completed task is not merged in."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    infra = harness._infra_failure("the inject exchange failed: tunnel died")
    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: infra)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT)
    )
    assert got is infra
    assert got.output == "" and got.trajectory == []
    assert "task_id" not in got.metadata and "pushed_report" not in got.metadata
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


DELEGATION_BUDGET = 600.0
DELEGATION_POLL = 5.0
CARD_RESULT_ENTRY = {"name": "kanban_show", "args": {"task_id": "t_1"}, "result": "dismissed three rows"}
CARD_RESULT_TEXT = "\n\nResult of delegated task t_1: dismissed three rows"


def _delegating_reply() -> AgentResult:
    return AgentResult(
        output="dismissing it.", trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={}, errors=[], metadata={"final_message": "dismissing it.", "task_id": "task-2"},
    )


def test_a_reply_that_files_cards_is_waited_out_before_the_merge(monkeypatch):
    """A follow-up turn returns before the card wait, so the replay runs the wait for its
    reply: a case that grades what the cards did must not read it while they still run."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    reply = _delegating_reply()
    waits: list = []

    def fake_wait(self, result, session_id, *, delegation_timeout, poll_interval):
        waits.append((result, session_id, delegation_timeout, poll_interval))
        result.trajectory.append(CARD_RESULT_ENTRY)
        result.output += CARD_RESULT_TEXT
        return True

    merges: list = []
    real_merge = pushed_report.merge

    def recording_merge(opening, reply, entry, *, reply_wait_covered_session=False):
        merges.append(reply_wait_covered_session)
        return real_merge(opening, reply, entry, reply_wait_covered_session=reply_wait_covered_session)

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: reply)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", fake_wait)
    monkeypatch.setattr(harness.pushed_report, "merge", recording_merge)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT),
        delegation_timeout=DELEGATION_BUDGET, poll_interval=DELEGATION_POLL,
    )

    # The session the report was stored under is the one whose cards are awaited.
    assert waits == [(reply, "a2a-ctx-77", DELEGATION_BUDGET, DELEGATION_POLL)]
    assert got.output == "dismissing it." + CARD_RESULT_TEXT
    assert got.trajectory[-1] == CARD_RESULT_ENTRY
    assert got.trajectory[1]["name"] == pushed_report.PLANT_ENTRY

    # The wait ran and covered the session, so the merge is told so.
    assert merges == [True]

    # A replay driven with no delegation budget waits for nothing.
    unbudgeted = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT)
    )
    assert len(waits) == 1
    assert merges == [True, False]
    assert unbudgeted.metadata["pushed_report"]["opening_final_message"] == "OK"


def test_an_infra_failed_reply_waits_for_no_card(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    infra = harness._infra_failure("the inject exchange failed: tunnel died")
    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: infra)
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_await_delegated_cards", lambda self, *a, **kw: pytest.fail("the reply waited")
    )
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT),
        delegation_timeout=DELEGATION_BUDGET, poll_interval=DELEGATION_POLL,
    )
    assert got is infra


def test_a_board_lost_during_the_replys_card_wait_is_infrastructure(monkeypatch):
    """The board went away after the wait began: nothing the cards did can be graded, so the
    run is infrastructure, as a first turn's wait makes it, and not a merged record."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"

    def lost(self, result, session_id, *, delegation_timeout, poll_interval):
        raise harness._DelegationTransportExhausted("the kanban board could not be read 3 times running")

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _delegating_reply())
    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", lost)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT),
        delegation_timeout=DELEGATION_BUDGET, poll_interval=DELEGATION_POLL,
    )
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "the kanban board could not be read" in got.errors[0]
    assert "pushed_report" not in got.metadata


def test_every_activity_marker_must_vouch_on_a_two_turn_record():
    clean = {"name": scoring.INJECT_ACTIVITY_EVENT, "args": {"dropped": 0}}
    lossy = {"name": scoring.INJECT_ACTIVITY_EVENT, "args": {"dropped": 2}}
    done = {"name": scoring.A2A_STATUS_EVENT, "args": {"state": "completed", "final": True}}
    working = {"name": scoring.A2A_STATUS_EVENT, "args": {"state": "working", "final": False}}
    assert scoring._inject_trace_vouched([working, done, clean, done, clean])
    assert not scoring._inject_trace_vouched([done, clean, done, lossy])
    assert not scoring._inject_trace_vouched([done, lossy, done, clean])
    # A task whose reads never carried the trace writes no marker: one marker
    # for two tasks vouches for neither.
    assert not scoring._inject_trace_vouched([done, done, clean])
    assert scoring._inject_trace_vouched([done, clean])
    assert not scoring._inject_trace_vouched([done])
    assert not scoring._inject_trace_vouched([])


def test_a_two_turn_record_with_no_marker_is_blind():
    """The plant entry is the harness's, not a call the door showed: a merged
    record whose door carried no trace is blind like a single-turn one."""
    task = {"name": scoring.INJECT_TASK_EVENT, "args": {}}
    done = {"name": scoring.A2A_STATUS_EVENT, "args": {"state": "completed", "final": True}}
    plant = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True})
    assert scoring._inject_blind([task, done, plant, task, done])
    clean = {"name": scoring.INJECT_ACTIVITY_EVENT, "args": {"dropped": 0}}
    assert not scoring._inject_blind([task, done, clean, plant, task, done, clean])
    assert scoring._inject_blind([task, done, clean, plant, task, done])


def test_a_follow_up_the_door_absorbed_records_the_refusal(monkeypatch):
    """The inject path itself: a follow-up the door answers no-task to is a not-accepted
    result carrying the refusal the retry keys on, not a transport error."""

    class AbsorbedTask:
        def __init__(self, *, base_url, conversation, prompt, token, author=None, message_id=""):
            self.conversation = conversation
            self.task_id = ""
            self.first_event_grace = 1.0
            self.unanswered_post = False
            self.inject_only = False
            self.backend = "inject"
            self.refusal = ""
            self.note = ""
            self.cancel_sent = False
            self.answer_entries: list = []

        @property
        def refusal_text(self):
            # InjectTask.refusal_text with no queued line to quote.
            return inject.refusal_detail(self.refusal)

        def preflight(self):
            return inject.Probe(grace_seconds=1.0)

        def submit(self):
            self.refusal = inject.REFUSAL_NO_TASK
            self.note = "steered the active task"
            return ""

    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "tok")
    monkeypatch.setenv("AGENT_INJECT_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(harness.inject, "InjectTask", AbsorbedTask)
    monkeypatch.setattr(harness, "_inject_identity", lambda: pytest.fail("a follow-up minted a new identity"))
    follow_up = harness._InjectFollowUp(
        conversation="inject:devops-bench-abc/chat-reply-under-pushed-report/2",
        run_id="devops-bench-abc", case_id="chat-reply-under-pushed-report", repetition="2",
        suffix=pushed_report.REPLY_SUFFIX,
    )
    got = harness.KubeAgentsHarness()._execute_inject("which pool?", follow_up=follow_up)
    assert got.metadata["outcome"] == inject.OUTCOME_NOT_ACCEPTED
    assert got.metadata["refusal"] == inject.REFUSAL_NO_TASK
    assert got.errors and "steered the active task" in got.errors[0]
    assert "final_message" in got.metadata


def test_the_plant_speaks_the_kv_servers_contract():
    """The row's route, keys and default address are the notifier's and the handler's,
    read from their source rather than from a stand-in."""
    repo = Path(__file__).resolve().parents[2]
    server = (repo / "agents" / "platform" / "scripts" / "session_kv_server.py").read_text(encoding="utf-8")
    notifier = (repo / "deploy" / "docker" / "patches" / "kanban_notifier.py").read_text(encoding="utf-8")
    import re

    decorator = f'@app.post("{pushed_report.INCIDENTS_PATH}"'
    assert decorator in server
    handler = server[server.index(decorator) + len(decorator):]
    handler = handler[: handler.index("\n@app.")]
    for key in ("chat_id", "thread_id", "report"):
        assert re.search(r'body\.get\("%s"\)' % key, handler), f"the handler no longer reads {key}"
    assert '{"chat_id": SESSION, "thread_id": CONVERSATION, "report": REPORT}' in pushed_report._PLANT_SCRIPT
    assert f'SESSION_KV_URL = "{pushed_report.SESSION_KV_DEFAULT_URL}"' in notifier
    assert f'f"{{SESSION_KV_URL}}{pushed_report.INCIDENTS_PATH}"' in notifier
    # The optional key of the plant is one that the handler reads.
    assert re.search(r'body\.get\("source"', handler), "the handler no longer reads source"
    assert 'row["source"] = SOURCE' in pushed_report._PLANT_SCRIPT
    # The harness holds no rule for the word of a source: the handler's refusal is the rule.
    assert 'status_code=400, detail="source must be 1-32 of a-z, 0-9 and -"' in handler


# --- the two optional fields: confirm and source ---------------------------

CONFIRM = "yes"
SOURCE = "a2a-bench-row"
PROMPT_WITH_CONFIRM = PROMPT + f"confirm: {CONFIRM}\n"


def test_the_two_optional_fields_parse_and_are_empty_by_default():
    plain = pushed_report.parse(PROMPT)
    assert (plain.confirm, plain.source) == ("", "")
    both = pushed_report.parse(PROMPT + f"confirm: {CONFIRM}\nsource: {SOURCE}\n")
    assert (both.confirm, both.source) == (CONFIRM, SOURCE)
    assert (both.opening, both.report, both.reply) == (plain.opening, plain.report, plain.reply)


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ("confirm:", "gives confirm with no value"),
        ("confirm:   ", "gives confirm with no value"),
        ("source:", "gives source with no value"),
        ("confirm: yes\nconfirm: yes", "repeats confirm"),
        ("source: a\nsource: b", "repeats source"),
    ],
)
def test_an_optional_field_with_no_value_or_given_twice_is_refused(extra, why):
    """A line that is there says something: an empty one is an authoring error,
    not a replay with no confirm. Without this refusal the case would run as
    today's and its checks would grade a turn that the author did not mean."""
    with pytest.raises(ValueError, match=why):
        pushed_report.parse(PROMPT + extra + "\n")


def test_the_plant_sends_the_source_only_when_the_case_gives_one(incidents_server):
    """With a source the body has the key, with the case's word as it is.
    Without one the body is the notifier's three keys: the row of today."""
    command = pushed_report.plant_command("a2a-ctx-1", "inject:c", "the report", SOURCE)
    command = command.replace(shlex.quote(pushed_report.SESSION_KV_DEFAULT_URL), shlex.quote(incidents_server))
    command = command.replace(shlex.quote(HERMES_PYTHON), shlex.quote(sys.executable))
    env = {"PATH": "/usr/bin:/bin", "SESSION_KV_API_KEY": "kv-key"}
    proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=env, timeout=30, check=False)
    assert pushed_report.plant(lambda cmd, timeout: proc.stdout, "a2a-ctx-1", "inject:c", "the report", 1.0)["stored"]
    _run_plant(incidents_server, "a2a-ctx-1", "inject:c", "the report")
    assert _Incidents.rows == [
        {"chat_id": "a2a-ctx-1", "thread_id": "inject:c", "report": "the report", "source": SOURCE},
        {"chat_id": "a2a-ctx-1", "thread_id": "inject:c", "report": "the report"},
    ]


def test_the_plant_entry_names_the_source_only_when_there_is_one():
    assert pushed_report.plant_entry("s", "c", {"stored": True}, SOURCE)["args"] == {
        "session": "s", "conversation": "c", "source": SOURCE,
    }
    assert pushed_report.plant_entry("s", "c", {"stored": True})["args"] == {"session": "s", "conversation": "c"}


def _turn(output: str, task_id: str, **metadata) -> AgentResult:
    """A completed turn as the inject path returns it, with the keys that the confirm gates read."""
    return AgentResult(
        output=output,
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed", "task": task_id}}],
        tokens={"total": 1},
        errors=[],
        metadata={
            "final_message": output,
            "task_id": task_id,
            "terminal_state": inject.STATE_COMPLETED,
            "outcome": inject.OUTCOME_TERMINAL,
            **metadata,
        },
    )


def test_merge_with_a_confirm_turn_grades_that_turn_and_keeps_three_trajectories():
    opening = _turn("OK", "task-1")
    opening.errors.append("first")
    reply = _turn("Option B does this. Shall I open that pull request?", "task-2")
    reply.errors.append("second")
    confirm = _turn("Opened the pull request.", "task-3")
    confirm.errors.append("third")
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True})
    step = pushed_report.confirm_entry("inject:c", "task-2")
    merged = pushed_report.merge(opening, reply, entry, confirm=confirm, confirm_step=step)
    assert merged.output == "Opened the pull request."
    assert merged.metadata["final_message"] == "Opened the pull request."
    assert merged.metadata["task_id"] == "task-3"
    # The entry of the confirm stands between the turn that it answers and its own turn.
    assert [(e["name"], e["args"].get("task")) for e in merged.trajectory] == [
        ("a2a.status-update", "task-1"),
        (pushed_report.PLANT_ENTRY, None),
        ("a2a.status-update", "task-2"),
        (pushed_report.CONFIRM_ENTRY, None),
        ("a2a.status-update", "task-3"),
    ]
    assert step == {
        "name": pushed_report.CONFIRM_ENTRY,
        "args": {"conversation": "inject:c", "after_task": "task-2"},
        "status": "completed",
        "result": pushed_report.CONFIRM_SENT,
    }
    assert merged.metadata["pushed_report"] == {
        "opening_final_message": "OK",
        "opening_task_id": "task-1",
        "plant": {"session": "a2a-ctx-1", "conversation": "inject:c"},
        "reply_final_message": "Option B does this. Shall I open that pull request?",
        "reply_task_id": "task-2",
    }
    assert merged.errors == ["first", "second", "third"]
    assert merged.tokens == {"total": 3}
    # Without the confirm turn the record has no reply keys: the record of today.
    assert set(pushed_report.merge(opening, reply, entry).metadata["pushed_report"]) == {
        "opening_final_message", "opening_task_id", "plant",
    }


def test_merge_with_a_confirm_turn_keeps_a_no_worker_calls_entry_only_when_the_last_wait_covered_the_session():
    from kube_agents_bench import worker_trajectory

    marker = {"name": worker_trajectory.NO_WORKER_CALLS_ENTRY, "args": {}}
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True})

    def names(covered: bool) -> list[str]:
        confirm = _turn("done", "task-3")
        confirm.trajectory.append(marker)
        merged = pushed_report.merge(
            _turn("OK", "task-1"), _turn("ask", "task-2"), entry, reply_wait_covered_session=covered, confirm=confirm
        )
        return [e["name"] for e in merged.trajectory]

    # The wait after the last turn read the session's cards: its entry speaks for each turn.
    assert names(True).count(worker_trajectory.NO_WORKER_CALLS_ENTRY) == 1
    # No such wait: the entry would vouch for two turns that it did not read, so it goes.
    assert worker_trajectory.NO_WORKER_CALLS_ENTRY not in names(False)


#: The context ids whose session cards the harness cleaned in the last :func:`_run_with_confirm`.
CLEANED: list[str] = []


def _run_with_confirm(monkeypatch, turns: list[AgentResult], **kwargs):
    """Drive the replay with ``confirm:``; ``turns`` are what the door gives for each message, in order."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    sent: list = []
    answers = iter(turns)
    CLEANED.clear()

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append((prompt, follow_up.suffix, follow_up.conversation, follow_up.run_id, follow_up.case_id, follow_up.repetition))
        return next(answers)

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_clean_session_cards", lambda self, context_id: CLEANED.append(context_id))
    monkeypatch.setattr(harness.time, "sleep", lambda seconds: None)
    replay = pushed_report.parse(PROMPT_WITH_CONFIRM)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), replay, **kwargs
    )
    return got, sent, conversation, replay


def test_the_confirm_is_one_more_message_after_the_answer_to_the_reply(monkeypatch):
    """Exactly one more message, after the reply turn ended, on the same
    conversation and with the run's identity. A harness that sends it before
    the reply, twice, or on another conversation fails here."""
    reply = _turn("Option B does this. Shall I open that pull request?", "task-2")
    confirm = _turn("Opened the pull request.", "task-3")
    got, sent, conversation, replay = _run_with_confirm(monkeypatch, [reply, confirm])
    identity = (conversation, "devops-bench-abc", "chat-reply-under-pushed-report", "2")
    assert sent == [
        (replay.reply, pushed_report.REPLY_SUFFIX, *identity),
        (CONFIRM, pushed_report.CONFIRM_SUFFIX, *identity),
    ]
    assert got.output == "Opened the pull request."
    assert [e["args"].get("task") for e in got.trajectory if e["name"] == "a2a.status-update"] == [
        None, "task-2", "task-3",
    ]
    # The record says that the confirm went, after the reply turn and before its own turn.
    names = [e["name"] for e in got.trajectory]
    assert names.count(pushed_report.CONFIRM_ENTRY) == 1
    step = got.trajectory[names.index(pushed_report.CONFIRM_ENTRY)]
    assert (step["status"], step["args"]) == ("completed", {"conversation": conversation, "after_task": "task-2"})
    assert got.trajectory[names.index(pushed_report.CONFIRM_ENTRY) + 1]["args"]["task"] == "task-3"
    assert got.metadata["pushed_report"]["reply_task_id"] == "task-2"
    assert not got.errors
    assert CLEANED == []


def test_the_confirm_entry_is_harness_written():
    assert pushed_report.CONFIRM_ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def test_a_replay_with_no_confirm_line_sends_the_reply_alone(monkeypatch):
    """The control of the test above, with a reply turn that completed: no
    ``confirm:`` line, no later message, no error and no reply keys."""
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    sent: list = []

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append((prompt, follow_up.suffix))
        return _turn("np-quartz-7, at 92%.", "task-2")

    monkeypatch.setattr(harness, "_agent_shell", _stored)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    replay = pushed_report.parse(PROMPT)
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), replay
    )
    assert sent == [(replay.reply, pushed_report.REPLY_SUFFIX)]
    assert not got.errors
    assert got.output == "np-quartz-7, at 92%."
    assert "reply_task_id" not in got.metadata["pushed_report"]


@pytest.mark.parametrize("terminal", [inject.STATE_FAILED, inject.STATE_CANCELED, None])
def test_a_reply_turn_that_did_not_complete_gets_no_confirm(monkeypatch, terminal):
    """The confirm answers the reply turn's answer. With no such answer the
    run is the two turns of today, and an error says that no confirm went."""
    reply = _turn("", "task-2", terminal_state=terminal)
    waits: list = []

    def fake_wait(self, result, session_id, *, delegation_timeout, poll_interval):
        waits.append(result)
        return True

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", fake_wait)
    got, sent, _, replay = _run_with_confirm(
        monkeypatch, [reply], delegation_timeout=DELEGATION_BUDGET, poll_interval=DELEGATION_POLL
    )
    assert [message for message, *_ in sent] == [replay.reply]
    assert any(pushed_report.DIRECTIVE in e and "no confirm was sent" in e for e in got.errors)
    assert "reply_task_id" not in got.metadata["pushed_report"]
    assert got.metadata["task_id"] == "task-2"
    # The entry is the last one and in error, so a case that requires the confirm fails.
    assert (got.trajectory[-1]["name"], got.trajectory[-1]["status"]) == (pushed_report.CONFIRM_ENTRY, "error")
    assert "no confirm was sent" in got.trajectory[-1]["result"]
    # The run is the two turns of today: the reply turn still gets the card wait.
    assert waits == [reply]


@pytest.mark.parametrize("outcome", [inject.OUTCOME_STREAM_TERMINAL, inject.OUTCOME_DEADLINE])
def test_a_completed_reply_not_read_to_its_terminal_is_infrastructure_and_gets_no_confirm(monkeypatch, outcome):
    """Read off the stream, or at its budget: the relay can still hold the record."""
    reply = _turn("ask", "task-2", outcome=outcome)
    got, sent, _, replay = _run_with_confirm(monkeypatch, [reply])
    assert [message for message, *_ in sent] == [replay.reply]
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "the confirm could not be sent" in got.errors[0]
    # The reply turn got no card wait, so its session's cards are cleaned before the run ends.
    assert CLEANED == ["ctx-77"]


def test_an_infra_failed_confirm_is_the_runs_infra_failure_not_a_merge(monkeypatch):
    infra = harness._infra_failure("the inject exchange failed: tunnel died")
    got, sent, _, _ = _run_with_confirm(monkeypatch, [_turn("ask", "task-2"), infra])
    assert len(sent) == 2
    assert got is infra
    assert CLEANED == ["ctx-77"]


def test_a_confirm_absorbed_three_times_is_infrastructure_and_its_text_names_the_confirm(monkeypatch):
    """The failure text names the message that the door absorbed and the turn
    whose record the relay held. A reply's text keeps its words of before."""
    got, sent, conversation, _ = _run_with_confirm(
        monkeypatch, [_turn("ask", "task-2"), _absorbed("c"), _absorbed("c"), _absorbed("c")]
    )
    assert len(sent) == 4
    assert got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert f"the confirm on {conversation} was absorbed as a steer 3 times" in got.errors[0]
    assert "the relay never released the reply task's record" in got.errors[0]
    assert CLEANED == ["ctx-77"]
    # The reply itself, absorbed three times: the text of before this change.
    got, sent, conversation, _ = _run_with_confirm(monkeypatch, [_absorbed("c"), _absorbed("c"), _absorbed("c")])
    assert f"the reply on {conversation} was absorbed as a steer 3 times" in got.errors[0]
    assert "the relay never released the opening task's record" in got.errors[0]
    assert CLEANED == []


def test_merge_leads_with_a_confirm_turn_the_card_wait_marked_as_infrastructure():
    opening, reply, confirm = _turn("OK", "task-1"), _turn("ask", "task-2"), _turn("", "task-3")
    opening.errors.append("an opening warning")
    confirm.metadata[pushed_report.INFRA_FAILURE_KEY] = "the board was lost"
    confirm.errors.append("infra: the board was lost")
    entry = pushed_report.plant_entry("a2a-ctx-1", "inject:c", {"stored": True})
    merged = pushed_report.merge(opening, reply, entry, confirm=confirm)
    assert merged.errors == ["infra: the board was lost", "an opening warning"]


def test_a_source_that_the_server_refuses_is_a_broken_plant_with_the_servers_reason():
    """The harness holds no rule for the word: the server's refusal is the
    answer, and the error gives its reason."""

    class _Refusing(_Incidents):
        def do_POST(self):  # noqa: N802 - http.server's name
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"detail":"source must be 1-32 of a-z, 0-9 and -"}')

    server = HTTPServer(("127.0.0.1", 0), _Refusing)
    Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
    try:
        command = pushed_report.plant_command("a2a-ctx-1", "inject:c", "r", "Not A Word")
        command = command.replace(
            shlex.quote(pushed_report.SESSION_KV_DEFAULT_URL), shlex.quote(f"http://127.0.0.1:{server.server_port}")
        )
        command = command.replace(shlex.quote(HERMES_PYTHON), shlex.quote(sys.executable))
        proc = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, timeout=30, check=False
        )
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(pushed_report.PlantBroken, match="source must be 1-32"):
        pushed_report.plant(lambda cmd, timeout: proc.stdout, "a2a-ctx-1", "inject:c", "r", 1.0, "Not A Word")


def test_a_confirm_absorbed_as_a_steer_is_sent_again_under_a_fresh_id(monkeypatch):
    got, sent, conversation, _ = _run_with_confirm(
        monkeypatch, [_turn("ask", "task-2"), _absorbed("c"), _turn("Opened the pull request.", "task-3")]
    )
    assert [(message, suffix) for message, suffix, *_ in sent] == [
        (pushed_report.parse(PROMPT).reply, pushed_report.REPLY_SUFFIX),
        (CONFIRM, pushed_report.CONFIRM_SUFFIX),
        (CONFIRM, pushed_report.CONFIRM_SUFFIX + "-2"),
    ]
    assert got.output == "Opened the pull request."


def test_with_a_confirm_the_card_wait_runs_once_and_after_the_last_turn(monkeypatch):
    """The yes is what starts the work, so the cards are waited on after the
    confirm turn and on its result. A wait on the reply turn would return
    before the confirm filed a card."""
    reply = _turn("ask", "task-2")
    confirm = _turn("Opened the pull request.", "task-3")
    waits: list = []

    def fake_wait(self, result, session_id, *, delegation_timeout, poll_interval):
        waits.append((result, session_id))
        return True

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", fake_wait)
    got, sent, _, _ = _run_with_confirm(
        monkeypatch, [reply, confirm], delegation_timeout=DELEGATION_BUDGET, poll_interval=DELEGATION_POLL
    )
    assert len(sent) == 2
    assert waits == [(confirm, "a2a-ctx-77")]
    assert got.output == "Opened the pull request."


@pytest.mark.parametrize("covered", [True, False])
def test_with_a_confirm_the_merge_learns_whether_the_last_wait_covered_the_session(monkeypatch, covered):
    """The wait after the confirm turn says whether it read the cards of the
    session, and the merge of the three turns gets that word. The record keeps
    a no-worker-calls entry of the confirm turn only when the wait covered the
    session. A replay that drops the word, or passes a fixed one, fails in one
    of the two cases."""
    from kube_agents_bench import worker_trajectory

    marker = {"name": worker_trajectory.NO_WORKER_CALLS_ENTRY, "args": {}}

    def fake_wait(self, result, session_id, *, delegation_timeout, poll_interval):
        result.trajectory.append(marker)
        return covered

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", fake_wait)
    got, sent, _, _ = _run_with_confirm(
        monkeypatch,
        [_turn("ask", "task-2"), _turn("Opened the pull request.", "task-3")],
        delegation_timeout=DELEGATION_BUDGET,
        poll_interval=DELEGATION_POLL,
    )
    assert len(sent) == 2
    assert not got.errors, got.errors
    assert got.metadata["task_id"] == "task-3"
    names = [e["name"] for e in got.trajectory]
    assert names.count(worker_trajectory.NO_WORKER_CALLS_ENTRY) == (1 if covered else 0)


def _refused(*reasons: str) -> AgentResult:
    """A message that the door did not accept, for another cause than a steer."""
    return AgentResult(
        output="", trajectory=[], tokens={}, errors=list(reasons),
        metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED, "refusal": inject.REFUSAL_PUBLISH_FAILED},
    )


def test_a_refused_message_with_no_reason_is_infrastructure_and_its_text_names_the_message(monkeypatch):
    """A refusal that is no steer is the door's, so the run is infrastructure
    and the message is not sent again. With no reason from the door, the text
    names the message that was refused: the reply, or the confirm."""
    got, sent, _, _ = _run_with_confirm(monkeypatch, [_refused()])
    assert len(sent) == 1
    assert got.errors == [f"{harness.INFRA_FAILURE_MARKER}: {DIRECTIVE}: the reply was refused"]
    assert CLEANED == []
    got, sent, _, _ = _run_with_confirm(monkeypatch, [_turn("ask", "task-2"), _refused()])
    assert len(sent) == 2
    assert got.errors == [f"{harness.INFRA_FAILURE_MARKER}: {DIRECTIVE}: the confirm was refused"]
    # The reply turn got no card wait, so the cards of its session are cleaned.
    assert CLEANED == ["ctx-77"]


def test_a_refused_message_with_reasons_gives_the_reasons_of_the_door(monkeypatch):
    """The control of the test above: the reasons of the door are the text,
    joined, and the words for a refusal with no reason are not added."""
    got, sent, _, _ = _run_with_confirm(monkeypatch, [_turn("ask", "task-2"), _refused("the publish failed", "no lease")])
    assert len(sent) == 2
    assert got.errors == [f"{harness.INFRA_FAILURE_MARKER}: {DIRECTIVE}: the publish failed; no lease"]


def test_the_replay_passes_the_source_of_the_case_to_the_plant(monkeypatch):
    conversation = "inject:devops-bench-abc/chat-reply-under-pushed-report/2"
    shells: list[str] = []

    def shell(cmd: str, timeout: float) -> str:
        shells.append(cmd)
        return _stored(cmd, timeout)

    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _turn("np-quartz-7", "task-2"))
    got = harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT + f"source: {SOURCE}\n")
    )
    assert shells == [pushed_report.plant_command("a2a-ctx-77", conversation, pushed_report.parse(PROMPT).report, SOURCE)]
    assert got.trajectory[1]["args"]["source"] == SOURCE
    # With no source line, the command is the one for a plant with no source.
    shells.clear()
    harness.KubeAgentsHarness()._reply_under_pushed_report(
        _opening(conversation), _completed_exchange(conversation, "ctx-77"), pushed_report.parse(PROMPT)
    )
    assert shells == [pushed_report.plant_command("a2a-ctx-77", conversation, pushed_report.parse(PROMPT).report)]

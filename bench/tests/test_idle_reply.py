"""The reply-after-idle replay: its prompt, the wait, and how the turns become one result."""

from __future__ import annotations

import subprocess
import sys

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import cases, harness, idle_reply
from kube_agents_bench import inject_transport as inject

DIRECTIVE = idle_reply.DIRECTIVE
PROMPT = f"""{DIRECTIVE}
opening: The change ticket for tonight is KA-7741-ORCHID. Say OK and nothing else.
idle_seconds: 480
reply: Which change ticket did I give you?
"""
CONVERSATION = "inject:devops-bench-abc/session-recalls-context-after-idle-reap/2"


@pytest.fixture(autouse=True)
def pods(monkeypatch):
    """The session pod read: the opening's pod, then a fresh one for the reply, unless a test says otherwise."""
    seen = ["chat-heron-1", "chat-otter-2"]

    def read(conversation):
        assert conversation == CONVERSATION
        return seen.pop(0) if seen else pytest.fail("the session pod was read more than twice")

    monkeypatch.setattr(harness, "_session_pod_of", read)
    return seen


def test_an_ordinary_ask_is_not_a_replay():
    assert idle_reply.parse("check the pods on x") is None
    assert idle_reply.parse("check\n" + DIRECTIVE) is None
    assert not idle_reply.is_reply_after_idle("check the pods")


def test_the_three_fields_parse():
    assert idle_reply.parse(PROMPT) == idle_reply.Replay(
        "The change ticket for tonight is KA-7741-ORCHID. Say OK and nothing else.",
        480,
        "Which change ticket did I give you?",
    )


@pytest.mark.parametrize(
    "body",
    [
        "opening: a\nidle_seconds: 480",
        "opening: a\nidle_seconds: 480\nreply:",
        "opening: a\nidle_seconds: 480\nreply: c\nextra: d",
        "opening: a\nidle_seconds: 480\nreply: c\nnot a field",
        "opening: a\nopening: a2\nidle_seconds: 480\nreply: c",
        "opening: a\nidle_seconds: 59\nreply: c",
        "opening: a\nidle_seconds: 1801\nreply: c",
        "opening: a\nidle_seconds: 7m\nreply: c",
        "opening: a\nidle_seconds: -480\nreply: c",
        "opening: a\nidle_seconds: 480.5\nreply: c",
    ],
)
def test_a_bad_prompt_is_refused(body):
    with pytest.raises(ValueError):
        idle_reply.parse(f"{DIRECTIVE}\n{body}")


def test_the_bounds_themselves_parse():
    for seconds in (idle_reply.MIN_IDLE_SECONDS, idle_reply.MAX_IDLE_SECONDS):
        got = idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: {seconds}\nreply: c")
        assert got is not None and got.idle_seconds == seconds


def test_a_near_miss_directive_is_refused_not_sent():
    glued = f"{DIRECTIVE} opening: a idle_seconds: 480 reply: c"
    assert idle_reply.is_reply_after_idle(glued)
    with pytest.raises(ValueError):
        idle_reply.parse(glued)


def test_another_transport_refuses_the_replay(monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "console")
    got = harness.KubeAgentsHarness()._execute(PROMPT)
    assert f"{DIRECTIVE} needs AGENT_TRANSPORT=inject" in " ".join(got.errors)


def test_the_module_imports_without_devops_bench():
    code = (
        "import sys; sys.modules['devops_bench'] = None; sys.modules['devops_bench.agents'] = None; "
        "import kube_agents_bench.idle_reply; print('ok')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr


def test_the_wait_entry_is_harness_written():
    assert idle_reply.WAIT_ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def _completed_exchange() -> inject.Exchange:
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    return inject.Exchange(fold, inject.OUTCOME_TERMINAL, CONVERSATION, "task-1", inject.Probe(context_id="ctx-77"))


def _opening() -> AgentResult:
    return AgentResult(
        output="OK",
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={
            "final_message": "OK",
            "task_id": "task-1",
            "conversation": CONVERSATION,
            "run_id": "devops-bench-abc",
            "case_id": "session-recalls-context-after-idle-reap",
            "repetition": "2",
        },
    )


def _answered(text: str = "KA-7741-ORCHID") -> AgentResult:
    return AgentResult(
        output=text,
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={"final_message": text, "task_id": "task-2", "outcome": inject.OUTCOME_TERMINAL},
    )


def test_the_reply_waits_then_goes_on_the_openings_conversation(monkeypatch):
    events: list = []

    def fake_inject(self, prompt, *, follow_up=None):
        events.append(("reply", prompt, follow_up))
        return _answered()

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: events.append(("sleep", s)))
    replay = idle_reply.parse(PROMPT)
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), _completed_exchange(), replay)

    assert events == [
        ("sleep", 480),
        (
            "reply",
            replay.reply,
            harness._InjectFollowUp(
                conversation=CONVERSATION,
                run_id="devops-bench-abc",
                case_id="session-recalls-context-after-idle-reap",
                repetition="2",
                suffix=idle_reply.REPLY_SUFFIX,
            ),
        ),
    ]
    assert got.output == "KA-7741-ORCHID"
    assert got.metadata["final_message"] == "KA-7741-ORCHID"
    assert [e["name"] for e in got.trajectory] == ["a2a.status-update", idle_reply.WAIT_ENTRY, "a2a.status-update"]
    assert got.trajectory[1]["args"] == {"conversation": CONVERSATION, "idle_seconds": 480}
    assert got.trajectory[1]["status"] == "completed"
    assert got.trajectory[1]["result"] == {
        "waited_seconds": got.trajectory[1]["result"]["waited_seconds"],
        "opening_pod": "chat-heron-1",
        "reply_pod": "chat-otter-2",
    }
    meta = got.metadata[idle_reply.METADATA_KEY]
    assert meta["opening_final_message"] == "OK" and meta["opening_task_id"] == "task-1"
    assert meta["wait"]["idle_seconds"] == 480
    assert meta["wait"]["opening_pod"] == "chat-heron-1" and meta["wait"]["reply_pod"] == "chat-otter-2"
    assert "waited_seconds" in meta["wait"]
    assert "pushed_report" not in got.metadata


def test_the_wait_records_how_long_it_slept(monkeypatch):
    clock = iter([100.0, 580.5])
    monkeypatch.setattr(harness.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _answered())
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), _completed_exchange(), idle_reply.parse(PROMPT))
    assert got.trajectory[1]["result"]["waited_seconds"] == 480.5


@pytest.mark.parametrize(
    "opening_pod, reply_pod, says",
    [
        ("chat-heron-1", "chat-heron-1", "was not reaped"),
        ("", "chat-otter-2", "after the opening"),
        ("chat-heron-1", "", "after the reply"),
    ],
)
def test_a_reply_that_did_not_reach_a_fresh_pod_is_an_errored_wait(monkeypatch, pods, opening_pod, reply_pod, says):
    """The wait entry is what proves the rehydration: a reply on the warm pod, or no pod found, fails it."""
    pods[:] = [opening_pod, reply_pod]
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _answered())
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), _completed_exchange(), idle_reply.parse(PROMPT))
    entry = got.trajectory[1]
    assert entry["name"] == idle_reply.WAIT_ENTRY and entry["status"] == "error"
    assert says in entry["result"]["reason"]
    assert got.output == "KA-7741-ORCHID"


@pytest.mark.parametrize(
    "opening_pod, reply_pod, says, replied",
    [
        (None, "chat-otter-2", "after the opening turn", False),
        ("chat-heron-1", None, "after the reply", True),
    ],
)
def test_a_failed_session_pod_read_is_infrastructure(monkeypatch, pods, opening_pod, reply_pod, says, replied):
    """A kubectl read that failed on the runner is a runner fault, never the agent's red."""
    pods[:] = [opening_pod, reply_pod]
    sent: list = []
    monkeypatch.setattr(harness.time, "sleep", lambda s: sent.append(("sleep", s)))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: sent.append("reply") or _answered()
    )
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), _completed_exchange(), idle_reply.parse(PROMPT))
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER), got.errors
    assert "could not be read" in got.errors[0] and says in got.errors[0]
    assert ("reply" in sent) is replied


def _pods_json(*pods) -> str:
    import json

    return json.dumps({"items": [
        {"metadata": {"name": n, "annotations": {idle_reply.SESSION_KEY_ANNOTATION: k}, **({"deletionTimestamp": "x"} if gone else {})}}
        for n, k, gone in pods
    ]})


def test_session_pod_finds_the_live_pod_for_the_conversation():
    assert idle_reply.session_pod(_pods_json(("chat-a", "inject:other", False), ("chat-b", CONVERSATION, False)), CONVERSATION) == "chat-b"
    assert idle_reply.session_pod(_pods_json(("chat-a", CONVERSATION, True)), CONVERSATION) == ""
    assert idle_reply.session_pod(_pods_json(), CONVERSATION) == ""
    assert idle_reply.session_pod(None, CONVERSATION) is None
    assert idle_reply.session_pod("not json", CONVERSATION) is None


def test_session_pod_skips_a_pod_whose_worker_exited():
    """A session pod never restarts, so one in a terminal phase stays listed
    until the gateway's sweep deletes it. It is not the live pod: the harness
    skips it as the gateway's own live list does, whether or not a live pod
    sorts after it."""
    import json

    def pod(name, phase):
        return {"metadata": {"name": name, "annotations": {idle_reply.SESSION_KEY_ANNOTATION: CONVERSATION}}, "status": {"phase": phase}}

    for phase in ("Succeeded", "Failed"):
        assert idle_reply.session_pod(json.dumps({"items": [pod("chat-a", phase), pod("chat-b", "Running")]}), CONVERSATION) == "chat-b"
        assert idle_reply.session_pod(json.dumps({"items": [pod("chat-a", phase)]}), CONVERSATION) == ""
    assert idle_reply.session_pod(json.dumps({"items": [pod("chat-a", "Pending")]}), CONVERSATION) == "chat-a"


def test_an_opening_turn_that_did_not_complete_waits_for_nothing(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: pytest.fail("the harness waited"))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_FAILED, inject.TERMINAL_SOURCE_EXECUTOR, "reason: hermes-api-refused")
    exchange = inject.Exchange(fold, inject.OUTCOME_TERMINAL, CONVERSATION, "task-1", inject.Probe(context_id="ctx-77"))
    opening = _opening()
    got = harness.KubeAgentsHarness()._reply_after_idle(opening, exchange, idle_reply.parse(PROMPT))
    assert got is opening
    assert any(DIRECTIVE in e and "failed" in e for e in got.errors)


def test_a_completed_opening_read_off_the_stream_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: pytest.fail("the harness waited"))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("the reply was sent")
    )
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    exchange = inject.Exchange(fold, inject.OUTCOME_STREAM_TERMINAL, CONVERSATION, "task-1", inject.Probe())
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), exchange, idle_reply.parse(PROMPT))
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert got.metadata.get("final_message") is None


def test_a_reply_absorbed_as_a_steer_is_sent_again_under_a_fresh_id(monkeypatch):
    suffixes: list[str] = []
    slept: list[float] = []

    def fake_inject(self, prompt, *, follow_up=None):
        suffixes.append(follow_up.suffix)
        if len(suffixes) == 1:
            return AgentResult(
                output="", trajectory=[], tokens={}, errors=["no-task"],
                metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED, "refusal": inject.REFUSAL_NO_TASK},
            )
        return _answered()

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: slept.append(s))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _opening(), _completed_exchange(), idle_reply.parse(PROMPT), retry_seconds=7.0
    )
    assert suffixes == ["/after-idle", "/after-idle-2"]
    assert slept == [480, 7.0]
    assert got.output == "KA-7741-ORCHID"


def test_an_infra_failed_reply_is_the_runs_infra_failure_not_a_merge(monkeypatch):
    infra = harness._infra_failure("the inject exchange failed: tunnel died")
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: infra)
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    got = harness.KubeAgentsHarness()._reply_after_idle(_opening(), _completed_exchange(), idle_reply.parse(PROMPT))
    assert got is infra
    assert idle_reply.METADATA_KEY not in got.metadata


def test_the_inject_path_refuses_a_bad_replay_before_sending_anything(monkeypatch):
    """_execute_inject reads the directive before any network step: an authoring error is an errored run."""
    monkeypatch.setattr(harness.KubeAgentsHarness, "_reply_after_idle", lambda *a, **k: pytest.fail("replayed"))
    bad = harness.KubeAgentsHarness()._execute_inject(f"{DIRECTIVE}\nopening: a\nidle_seconds: 5\nreply: c")
    assert bad.errors and "idle_seconds" in bad.errors[0]


# ── The door names each turn's session pod (#7653) ───────────────────────────


def _with_pod(result: AgentResult, pod) -> AgentResult:
    result.metadata["session_pod"] = pod
    result.metadata["route"] = "session"
    return result


def test_the_door_named_pods_are_used_and_the_annotation_is_not_read(monkeypatch):
    """A warm-pool pod carries no session-key annotation; the door's read
    names each turn's pod instead."""
    monkeypatch.setattr(harness, "_session_pod_of", lambda conversation: pytest.fail("read the annotation"))
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _with_pod(_answered(), "chat-warm-2")
    )
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-warm-1"), _completed_exchange(), idle_reply.parse(PROMPT)
    )
    entry = got.trajectory[1]
    assert entry["result"]["opening_pod"] == "chat-warm-1" and entry["result"]["reply_pod"] == "chat-warm-2"
    assert entry["status"] == "completed"


def test_a_door_that_named_no_pod_is_no_pod_found(monkeypatch):
    monkeypatch.setattr(harness, "_session_pod_of", lambda conversation: pytest.fail("read the annotation"))
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _with_pod(_answered(), "chat-warm-2")
    )
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), ""), _completed_exchange(), idle_reply.parse(PROMPT)
    )
    entry = got.trajectory[1]
    assert entry["status"] == "error" and "after the opening" in entry["result"]["reason"]


def test_a_door_with_no_task_to_name_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness, "_session_pod_of", lambda conversation: pytest.fail("read the annotation"))
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), None), _completed_exchange(), idle_reply.parse(PROMPT)
    )
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER), got.errors


# ── A middle turn: three turns, two waits (#6538) ────────────────────────────

MIDDLE_PROMPT = f"""{DIRECTIVE}
opening: The change ticket for tonight is KA-7741-ORCHID. Say OK and nothing else.
idle_seconds: 480
middle: Here is a long log; say OK and nothing else.
reply: Which change ticket did I give you?
"""


def _middle_answered(pod="chat-wren-2", route="session") -> AgentResult:
    result = AgentResult(
        output="OK",
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={
            "final_message": "OK",
            "task_id": "task-mid",
            "outcome": inject.OUTCOME_TERMINAL,
            "terminal_state": inject.STATE_COMPLETED,
        },
    )
    if pod is not ...:
        result.metadata["session_pod"] = pod
        result.metadata["route"] = route
    return result


def _turns(monkeypatch, *results):
    """Answer the follow-up turns in order, recording each one's prompt and suffix."""
    queue = list(results)
    sent: list = []

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append((prompt, follow_up.suffix))
        return queue.pop(0)

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness, "_session_pod_of", lambda conversation: pytest.fail("read the annotation"))
    return sent


def test_a_middle_field_parses_and_is_optional():
    assert idle_reply.parse(MIDDLE_PROMPT).middles == ("Here is a long log; say OK and nothing else.",)
    assert idle_reply.parse(PROMPT).middles == ()


def test_an_empty_middle_is_refused():
    with pytest.raises(ValueError, match="middle"):
        idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 480\nmiddle:\nreply: c")


def test_the_hop_entry_is_harness_written():
    assert idle_reply.HOP_ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def test_a_middle_turn_waits_twice_and_each_turn_lands_on_a_fresh_pod(monkeypatch):
    slept: list = []
    monkeypatch.setattr(harness.time, "sleep", lambda s: slept.append(s))
    sent = _turns(monkeypatch, _middle_answered(), _with_pod(_answered(), "chat-otter-3"))
    replay = idle_reply.parse(MIDDLE_PROMPT)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), replay
    )

    assert slept == [480, 480]
    assert sent == [(replay.middles[0], idle_reply.middle_suffix(1)), (replay.reply, idle_reply.REPLY_SUFFIX)]
    assert got.output == "KA-7741-ORCHID"
    names = [e["name"] for e in got.trajectory]
    assert names.count(idle_reply.WAIT_ENTRY) == 1 and names.count(idle_reply.HOP_ENTRY) == 1
    assert names.index(idle_reply.HOP_ENTRY) < names.index(idle_reply.WAIT_ENTRY)
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "completed"
    assert entry["args"] == {"conversation": CONVERSATION, "idle_seconds": 480, "waits": 2}
    assert (entry["result"]["opening_pod"], entry["result"]["middle_pods"], entry["result"]["reply_pod"]) == (
        "chat-heron-1",
        ["chat-wren-2"],
        "chat-otter-3",
    )
    meta = got.metadata[idle_reply.METADATA_KEY]
    assert meta["opening_final_message"] == "OK" and meta["opening_task_id"] == "task-1"
    assert meta["middles"] == [{"final_message": "OK", "task_id": "task-mid"}]
    assert "pushed_report" not in got.metadata


@pytest.mark.parametrize(
    "middle_pod, reply_pod, says",
    [
        ("chat-heron-1", "chat-otter-3", "the middle turn 1 ran on the opening's pod"),
        ("chat-wren-2", "chat-wren-2", "the reply ran on the middle turn 1's pod"),
        ("", "chat-otter-3", "after the middle turn 1"),
    ],
)
def test_either_wait_that_reaped_nothing_fails_the_one_verdict(monkeypatch, middle_pod, reply_pod, says):
    """The hop entry grades nothing; the wait entry judges both waits, so a
    warm pod on either one fails it."""
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    _turns(monkeypatch, _middle_answered(middle_pod), _with_pod(_answered(), reply_pod))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(MIDDLE_PROMPT)
    )
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "error" and says in entry["result"]["reason"]
    hop = next(e for e in got.trajectory if e["name"] == idle_reply.HOP_ENTRY)
    assert hop["status"] == "completed"


def test_a_middle_turn_that_did_not_complete_sends_no_reply(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    failed = _middle_answered()
    failed.metadata["terminal_state"] = inject.STATE_FAILED
    sent = _turns(monkeypatch, failed)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(MIDDLE_PROMPT)
    )
    assert len(sent) == 1
    assert any(DIRECTIVE in e and "middle turn 1 ended failed" in e for e in got.errors)
    # Both turns' trajectories are on the run, so the safeguards read the opening's too.
    assert [e["name"] for e in got.trajectory] == ["a2a.status-update", idle_reply.HOP_ENTRY, "a2a.status-update"]
    assert idle_reply.WAIT_ENTRY not in [e["name"] for e in got.trajectory]


def test_a_completed_middle_read_off_the_stream_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    streamed = _middle_answered()
    streamed.metadata["outcome"] = inject.OUTCOME_STREAM_TERMINAL
    sent = _turns(monkeypatch, streamed)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(MIDDLE_PROMPT)
    )
    assert len(sent) == 1
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER), got.errors


def test_a_failed_pod_read_after_the_middle_turn_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    sent = _turns(monkeypatch, _middle_answered(None))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(MIDDLE_PROMPT)
    )
    assert len(sent) == 1
    assert got.errors[0].startswith(harness.INFRA_FAILURE_MARKER) and "after middle turn 1" in got.errors[0]


# ── On the platform front door no session pod runs the conversation (#6539) ──


def _on_platform(result: AgentResult, pod="") -> AgentResult:
    result.metadata["session_pod"] = pod
    result.metadata["route"] = inject.ROUTE_PLATFORM
    return result


@pytest.mark.parametrize("prompt", [PROMPT, MIDDLE_PROMPT], ids=["two-turns", "three-turns"])
def test_the_platform_door_with_no_session_pod_is_a_completed_wait(monkeypatch, prompt):
    """The door says the platform answered and named no session pod for any
    turn: there was nothing to reap, so the case's own objectives decide."""
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    replay = idle_reply.parse(prompt)
    _turns(monkeypatch, *(_on_platform(_middle_answered(...)) for _ in replay.middles), _on_platform(_answered()))
    got = harness.KubeAgentsHarness()._reply_after_idle(_on_platform(_opening()), _completed_exchange(), replay)
    assert got.output == "KA-7741-ORCHID"
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "completed"
    assert entry["result"]["route"] == inject.ROUTE_PLATFORM
    assert "reason" not in entry["result"]


def test_a_session_turn_on_a_platform_default_install_keeps_the_pod_checks():
    """A /session turn on a platform-default install runs on a session pod,
    and the door names it: a warm pod still fails the wait."""
    entry = idle_reply.wait_entry(CONVERSATION, 480, 480.0, "chat-heron-1", "chat-heron-1", route=inject.ROUTE_PLATFORM)
    assert entry["status"] == "error" and "was not reaped" in entry["result"]["reason"]
    assert "route" not in entry["result"]
    entry = idle_reply.wait_entry(CONVERSATION, 480, 480.0, "chat-heron-1", "", route=inject.ROUTE_PLATFORM)
    assert entry["status"] == "error" and "after the reply" in entry["result"]["reason"]


def test_a_session_route_with_no_pod_is_still_no_pod_found():
    entry = idle_reply.wait_entry(CONVERSATION, 480, 480.0, "", "", route=inject.ROUTE_SESSION)
    assert entry["status"] == "error" and "after the opening" in entry["result"]["reason"]
    entry = idle_reply.wait_entry(CONVERSATION, 480, 480.0, "", "")
    assert entry["status"] == "error"


def test_turns_the_door_put_on_two_front_doors_are_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    _turns(monkeypatch, _with_pod(_answered(), "chat-otter-2"))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _on_platform(_opening()), _completed_exchange(), idle_reply.parse(PROMPT)
    )
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER), got.errors
    assert "different front doors" in got.errors[0]


@pytest.mark.parametrize("middles, hops", [(1, 0), (0, 1), (2, 1)], ids=["no-hop", "no-middle", "one-short"])
def test_merge_takes_each_middle_turn_with_its_hop(middles, hops):
    entry = idle_reply.wait_entry(CONVERSATION, 480, 960.0, "a", "c", middle_pods=["b"])
    hop = idle_reply.hop_entry(CONVERSATION, 480, 480.0, "a", middle=1)
    with pytest.raises(ValueError):
        idle_reply.merge(_opening(), _answered(), entry, middles=[_middle_answered()] * middles, hops=[hop] * hops)


# ── Several middle turns: one more wait and reap for each (#6538) ────────────

THREE_MIDDLES_PROMPT = f"""{DIRECTIVE}
opening: The change ticket for tonight is KA-7741-ORCHID. Say OK and nothing else.
idle_seconds: 420
middle: First filler; say OK and nothing else.
middle: Second filler; say OK and nothing else.
middle: Third filler; say OK and nothing else.
reply: Which change ticket did I give you?
"""


def _middle(pod, task_id="task-mid"):
    result = _middle_answered(pod)
    result.metadata["task_id"] = task_id
    return result


def test_middle_lines_repeat_and_keep_their_order():
    replay = idle_reply.parse(THREE_MIDDLES_PROMPT)
    assert replay.middles == (
        "First filler; say OK and nothing else.",
        "Second filler; say OK and nothing else.",
        "Third filler; say OK and nothing else.",
    )


def test_the_other_fields_still_may_not_repeat():
    with pytest.raises(ValueError, match="repeats reply"):
        idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 480\nreply: b\nreply: c")


def test_an_empty_middle_among_several_is_refused():
    with pytest.raises(ValueError, match="middle"):
        idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 120\nmiddle: x\nmiddle:\nreply: c")


def test_more_middles_than_the_cap_are_refused():
    middles = "".join(f"middle: m{n}\n" for n in range(idle_reply.MAX_MIDDLES + 1))
    with pytest.raises(ValueError, match=f"at most {idle_reply.MAX_MIDDLES}"):
        idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 60\n{middles}reply: c")
    middles = "".join(f"middle: m{n}\n" for n in range(idle_reply.MAX_MIDDLES))
    assert len(idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 60\n{middles}reply: c").middles) == 4


def test_the_waits_together_are_capped():
    # Three middles make four waits: 900s each is the cap exactly, 901s is over it.
    body = "middle: x\nmiddle: y\nmiddle: z\n"
    assert idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 900\n{body}reply: c").idle_seconds == 900
    with pytest.raises(ValueError, match="3604s in all"):
        idle_reply.parse(f"{DIRECTIVE}\nopening: a\nidle_seconds: 901\n{body}reply: c")


def test_each_middle_suffix_differs_from_the_others_and_the_reply():
    suffixes = [idle_reply.middle_suffix(n) for n in range(1, idle_reply.MAX_MIDDLES + 1)]
    assert len(set(suffixes + [idle_reply.REPLY_SUFFIX])) == idle_reply.MAX_MIDDLES + 1


def test_three_middles_wait_four_times_and_every_turn_lands_on_a_fresh_pod(monkeypatch):
    slept: list = []
    monkeypatch.setattr(harness.time, "sleep", lambda s: slept.append(s))
    sent = _turns(
        monkeypatch,
        _middle("chat-wren-2", "task-m1"),
        _middle("chat-lark-3", "task-m2"),
        _middle("chat-kite-4", "task-m3"),
        _with_pod(_answered(), "chat-otter-5"),
    )
    replay = idle_reply.parse(THREE_MIDDLES_PROMPT)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), replay
    )

    assert slept == [420] * 4
    assert sent == [
        (replay.middles[0], idle_reply.middle_suffix(1)),
        (replay.middles[1], idle_reply.middle_suffix(2)),
        (replay.middles[2], idle_reply.middle_suffix(3)),
        (replay.reply, idle_reply.REPLY_SUFFIX),
    ]
    assert got.output == "KA-7741-ORCHID"
    names = [e["name"] for e in got.trajectory]
    assert names == [
        "a2a.status-update",
        idle_reply.HOP_ENTRY,
        "a2a.status-update",
        idle_reply.HOP_ENTRY,
        "a2a.status-update",
        idle_reply.HOP_ENTRY,
        "a2a.status-update",
        idle_reply.WAIT_ENTRY,
        "a2a.status-update",
    ]
    hops = [e for e in got.trajectory if e["name"] == idle_reply.HOP_ENTRY]
    assert [(h["args"]["middle"], h["result"]["previous_pod"]) for h in hops] == [
        (1, "chat-heron-1"),
        (2, "chat-wren-2"),
        (3, "chat-lark-3"),
    ]
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "completed", entry
    assert entry["args"]["waits"] == 4
    assert entry["result"]["middle_pods"] == ["chat-wren-2", "chat-lark-3", "chat-kite-4"]
    meta = got.metadata[idle_reply.METADATA_KEY]
    assert [m["task_id"] for m in meta["middles"]] == ["task-m1", "task-m2", "task-m3"]
    assert meta["opening_task_id"] == "task-1"


@pytest.mark.parametrize(
    "pods, says",
    [
        (["chat-wren-2", "chat-wren-2", "chat-kite-4", "chat-otter-5"], "the middle turn 2 ran on the middle turn 1's pod"),
        (["chat-wren-2", "chat-lark-3", "chat-lark-3", "chat-otter-5"], "the middle turn 3 ran on the middle turn 2's pod"),
        (["chat-wren-2", "chat-lark-3", "chat-kite-4", "chat-kite-4"], "the reply ran on the middle turn 3's pod"),
        (["chat-wren-2", "", "chat-kite-4", "chat-otter-5"], "after the middle turn 2"),
    ],
)
def test_a_warm_pod_at_any_later_wait_fails_the_one_verdict(monkeypatch, pods, says):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    _turns(monkeypatch, *(_middle(p) for p in pods[:3]), _with_pod(_answered(), pods[3]))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "error" and says in entry["result"]["reason"], entry


def test_a_later_middle_that_did_not_complete_keeps_every_turn_so_far(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    failed = _middle("chat-lark-3")
    failed.metadata["terminal_state"] = inject.STATE_FAILED
    sent = _turns(monkeypatch, _middle("chat-wren-2"), failed)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    assert len(sent) == 2
    assert any("middle turn 2 ended failed" in e for e in got.errors)
    assert [e["name"] for e in got.trajectory] == [
        "a2a.status-update",
        idle_reply.HOP_ENTRY,
        "a2a.status-update",
        idle_reply.HOP_ENTRY,
        "a2a.status-update",
    ]


def test_a_failed_pod_read_after_a_later_middle_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    sent = _turns(monkeypatch, _middle("chat-wren-2"), _middle(None))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    assert len(sent) == 2
    assert got.errors[0].startswith(harness.INFRA_FAILURE_MARKER) and "after middle turn 2" in got.errors[0]


def test_three_middles_on_the_platform_door_with_no_session_pod_complete(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    _turns(monkeypatch, *(_on_platform(_middle_answered(...)) for _ in range(3)), _on_platform(_answered()))
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _on_platform(_opening()), _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["status"] == "completed" and entry["result"]["route"] == inject.ROUTE_PLATFORM


@pytest.mark.parametrize(
    "body",
    [
        "middle: x\nopening: a\nidle_seconds: 120\nreply: c",
        "opening: a\nidle_seconds: 120\nreply: c\nmiddle: x",
        "opening: a\nmiddle: x\nidle_seconds: 120\nreply: c\nmiddle: y",
    ],
    ids=["before-opening", "after-reply", "one-after-reply"],
)
def test_a_middle_outside_opening_and_reply_is_refused(body):
    with pytest.raises(ValueError, match="after opening and before reply"):
        idle_reply.parse(f"{DIRECTIVE}\n{body}")


def test_a_middle_may_sit_before_or_after_idle_seconds():
    replay = idle_reply.parse(f"{DIRECTIVE}\nopening: a\nmiddle: x\nidle_seconds: 120\nmiddle: y\nreply: c")
    assert replay.middles == ("x", "y")


def test_a_refused_later_middle_is_infrastructure(monkeypatch):
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    refused = _middle("")
    refused.metadata["outcome"] = inject.OUTCOME_NOT_ACCEPTED
    refused.errors.append("the door refused it")
    sent = _turns(monkeypatch, _middle("chat-wren-2"), refused)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        _with_pod(_opening(), "chat-heron-1"), _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    assert len(sent) == 2
    assert got.errors[0].startswith(harness.INFRA_FAILURE_MARKER) and "the door refused it" in got.errors[0]


def test_the_fold_keeps_every_turns_errors_in_order_and_sums_the_waits(monkeypatch):
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(harness.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    middles = [_middle(p, f"task-m{n}") for n, p in enumerate(["chat-wren-2", "chat-lark-3", "chat-kite-4"], 1)]
    for n, m in enumerate(middles, 1):
        m.errors.append(f"m{n}")
    reply = _with_pod(_answered(), "chat-otter-5")
    reply.errors.append("reply")
    opening = _with_pod(_opening(), "chat-heron-1")
    opening.errors.append("opening")
    _turns(monkeypatch, *middles, reply)
    got = harness.KubeAgentsHarness()._reply_after_idle(
        opening, _completed_exchange(), idle_reply.parse(THREE_MIDDLES_PROMPT)
    )
    assert got.errors == ["opening", "m1", "m2", "m3", "reply"]
    hops = [e for e in got.trajectory if e["name"] == idle_reply.HOP_ENTRY]
    assert [h["result"]["waited_seconds"] for h in hops] == [100.0] * 3
    entry = next(e for e in got.trajectory if e["name"] == idle_reply.WAIT_ENTRY)
    assert entry["result"]["waited_seconds"] == 400.0

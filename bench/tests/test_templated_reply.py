"""The templated-reply replay: its prompt, the match on the opening turn, and the reply it sends."""

from __future__ import annotations

import subprocess
import sys

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import cases, harness, templated_reply
from kube_agents_bench import inject_transport as inject

DIRECTIVE = templated_reply.DIRECTIVE
PROMPT = f"""{DIRECTIVE}
opening: Create a schedule named nightly-nodes that checks node health at 02:00 every day.
match: reply "Confirm proposal ([0-9A-Fa-f]{{6}})"
reply: Confirm proposal {{1}}
"""
CONVERSATION = "inject:devops-bench-abc/schedule-create-through-confirm/1"
CARD = 'Create this schedule?\nName: nightly-nodes\nTo confirm, reply "Confirm proposal 3F9A0C"'


def _exchange(*posts: str, terminal: str = inject.STATE_COMPLETED, outcome: str = inject.OUTCOME_TERMINAL) -> inject.Exchange:
    fold = inject.Fold("task-1")
    fold.mark_terminal(terminal, inject.TERMINAL_SOURCE_EXECUTOR, "")
    fold.posts = [{"messageId": f"m{i}", "text": text, "inWindow": True} for i, text in enumerate(posts)]
    return inject.Exchange(fold, outcome, CONVERSATION, "task-1", inject.Probe(context_id="ctx-77"))


def _opening(answer: str = "I've proposed the schedule; confirm it on the card.") -> AgentResult:
    return AgentResult(
        output=answer,
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={
            "final_message": answer,
            "task_id": "task-1",
            "conversation": CONVERSATION,
            "run_id": "devops-bench-abc",
            "case_id": "schedule-create-through-confirm",
            "repetition": "1",
        },
    )


def _answered(text: str = "Created schedule nightly-nodes.") -> AgentResult:
    return AgentResult(
        output=text,
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed"}}],
        tokens={},
        errors=[],
        metadata={"final_message": text, "task_id": "task-2", "outcome": inject.OUTCOME_TERMINAL},
    )


def test_an_ordinary_ask_is_not_a_replay():
    assert templated_reply.parse("Create a schedule named nightly-nodes.") is None


def test_the_three_fields_parse():
    replay = templated_reply.parse(PROMPT)
    assert replay.opening.startswith("Create a schedule named nightly-nodes")
    assert replay.match.pattern == 'reply "Confirm proposal ([0-9A-Fa-f]{6})"'
    assert replay.reply == "Confirm proposal {1}"


@pytest.mark.parametrize(
    "body, says",
    [
        ("opening: a\nmatch: (x)", "missing reply"),
        ("opening: a\nreply: {1}", "missing match"),
        ("opening: a\nmatch: x\nreply: {1}", "exactly one capture group"),
        ("opening: a\nmatch: (x)(y)\nreply: {1}", "exactly one capture group"),
        ("opening: a\nmatch: (x\nreply: {1}", "not a regular expression"),
        ("opening: a\nmatch: (x)\nreply: no placeholder", "must use {1}"),
        ("opening: a\nopening: b\nmatch: (x)\nreply: {1}", "repeats opening"),
        ("opening: a\nmatch: (x)\nreply: {1}\nstray line", "not a field"),
    ],
)
def test_a_bad_prompt_is_refused(body, says):
    with pytest.raises(ValueError, match=says.replace("{", r"\{").replace("}", r"\}")):
        templated_reply.parse(f"{DIRECTIVE}\n{body}\n")


def test_a_near_miss_directive_is_refused_not_sent():
    with pytest.raises(ValueError, match="stand alone"):
        templated_reply.parse(f"{DIRECTIVE} opening: a\nmatch: (x)\nreply: {{1}}")


def test_the_first_match_is_used():
    replay = templated_reply.parse(PROMPT)
    two = 'reply "Confirm proposal AAAAAA" then later reply "Confirm proposal BBBBBB"'
    assert templated_reply.render(replay, two) == "Confirm proposal AAAAAA"


def test_no_match_or_an_empty_capture_renders_nothing():
    replay = templated_reply.parse(PROMPT)
    assert templated_reply.render(replay, "no card here") is None
    empty = templated_reply.parse(f"{DIRECTIVE}\nopening: a\nmatch: code=(\\w*);\nreply: use {{1}}\n")
    assert templated_reply.render(empty, "code=;") is None


def test_the_api_transport_refuses_the_replay(monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "api")
    got = harness.KubeAgentsHarness()._execute(PROMPT)
    assert f"{DIRECTIVE} needs AGENT_TRANSPORT=inject" in " ".join(got.errors)


def test_the_directive_is_known():
    assert DIRECTIVE in harness._KNOWN_DIRECTIVES


def test_the_module_imports_without_devops_bench():
    code = (
        "import sys; sys.modules['devops_bench'] = None; sys.modules['devops_bench.agents'] = None; "
        "import kube_agents_bench.templated_reply; print('ok')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr


def test_the_entry_is_harness_written():
    assert templated_reply.ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def test_a_match_sends_the_reply_on_the_openings_conversation(monkeypatch):
    sent: list = []

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append((prompt, follow_up))
        return _answered()

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    got = harness.KubeAgentsHarness()._templated_reply(_opening(), _exchange(CARD), templated_reply.parse(PROMPT))

    assert sent == [
        (
            "Confirm proposal 3F9A0C",
            harness._InjectFollowUp(
                conversation=CONVERSATION,
                run_id="devops-bench-abc",
                case_id="schedule-create-through-confirm",
                repetition="1",
                suffix=templated_reply.REPLY_SUFFIX,
            ),
        )
    ]
    assert got.output == "Created schedule nightly-nodes."
    assert [e["name"] for e in got.trajectory] == ["a2a.status-update", templated_reply.ENTRY, "a2a.status-update"]
    step = got.trajectory[1]
    assert step["status"] == "completed" and step["result"] == {"sent": "Confirm proposal 3F9A0C"}
    meta = got.metadata[templated_reply.METADATA_KEY]
    assert meta["opening_task_id"] == "task-1" and meta["sent"] == "Confirm proposal 3F9A0C"
    assert "pushed_report" not in got.metadata


def test_the_match_also_reads_the_openings_answer(monkeypatch):
    sent: list = []
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: sent.append(prompt) or _answered()
    )
    opening = _opening('Reply "Confirm proposal 0b1c2d" to create it.'.replace("Reply", "reply"))
    harness.KubeAgentsHarness()._templated_reply(opening, _exchange("an unrelated post"), templated_reply.parse(PROMPT))
    assert sent == ["Confirm proposal 0b1c2d"]


def test_no_match_fails_the_run_and_sends_nothing(monkeypatch):
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    opening = _opening("I can't create schedules yet.")
    got = harness.KubeAgentsHarness()._templated_reply(opening, _exchange("no card"), templated_reply.parse(PROMPT))

    assert got is opening
    step = got.trajectory[-1]
    assert step["name"] == templated_reply.ENTRY and step["status"] == "error"
    assert "no match for" in step["result"]["reason"]
    assert any(e.startswith(f"{DIRECTIVE}: no match for") and "no reply was sent" in e for e in got.errors)


def test_an_opening_that_did_not_complete_sends_nothing(monkeypatch):
    """The reply waits on the opening's end: one an executor ended other than completed sends no reply."""
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    opening = _opening()
    got = harness.KubeAgentsHarness()._templated_reply(
        opening, _exchange(CARD, terminal=inject.STATE_FAILED), templated_reply.parse(PROMPT)
    )
    assert got is opening
    assert any(DIRECTIVE in e and "failed" in e for e in got.errors)


def test_a_completed_opening_read_off_the_stream_is_infrastructure(monkeypatch):
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    got = harness.KubeAgentsHarness()._templated_reply(
        _opening(), _exchange(CARD, outcome=inject.OUTCOME_STREAM_TERMINAL), templated_reply.parse(PROMPT)
    )
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def test_a_reply_absorbed_as_a_steer_is_sent_again_under_a_fresh_id(monkeypatch):
    suffixes: list[str] = []

    def fake_inject(self, prompt, *, follow_up=None):
        suffixes.append(follow_up.suffix)
        if len(suffixes) == 1:
            return AgentResult(
                output="", trajectory=[], tokens={}, errors=["no-task"],
                metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED, "refusal": inject.REFUSAL_NO_TASK},
            )
        return _answered()

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    got = harness.KubeAgentsHarness()._templated_reply(
        _opening(), _exchange(CARD), templated_reply.parse(PROMPT), retry_seconds=0.0
    )
    assert suffixes == ["/templated-reply", "/templated-reply-2"]
    assert got.output == "Created schedule nightly-nodes."


def test_the_inject_path_refuses_a_bad_replay_before_sending_anything(monkeypatch):
    monkeypatch.setattr(harness.KubeAgentsHarness, "_templated_reply", lambda *a, **k: pytest.fail("replayed"))
    bad = harness.KubeAgentsHarness()._execute_inject(f"{DIRECTIVE}\nopening: a\nmatch: x\nreply: {{1}}")
    assert bad.errors and "capture group" in bad.errors[0]


def test_an_ordinary_inject_prompt_is_not_a_templated_replay():
    """A single-turn case reads as no replay, so its run is unchanged."""
    assert templated_reply.parse("Which nodes are NotReady?") is None
    assert not templated_reply.is_templated_reply("Which nodes are NotReady?")

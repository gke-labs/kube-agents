"""The templated-reply replay: its prompt, the transcript it searches, the reply it sends, and how a run without one fails."""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest
from devops_bench.agents import AgentResult
from kube_agents_bench import cases, harness, templated_reply, transcript
from kube_agents_bench import inject_transport as inject
from kube_agents_bench.verifiers import ToolCalledVerifier

DIRECTIVE = templated_reply.DIRECTIVE
PROMPT = f"""{DIRECTIVE}
opening: Create a schedule named nightly-nodes that checks node health at 02:00 every day.
match: reply "Confirm proposal ([0-9A-Fa-f]{{6}})"
reply: Confirm proposal {{1}}
"""
CARD_PROMPT = PROMPT + "from: card\n"
CONVERSATION = "inject:devops-bench-abc/schedule-create-through-confirm/1"
CARD = 'Create this schedule?\nName: nightly-nodes\nTo confirm, reply "Confirm proposal 3F9A0C"'
# A confirm card as the inject door records it (a2a/gateway/confirm.go,
# inject.go): the chat entry (proposalCard: headline, fields and expiry as its
# text, the code only in its gateway-owned buttons' replies), then the text
# card the gateway posts in its place (proposalTextCard), a plain post.
CARD_CHAT_TEXT = "Create this schedule?\n\n*Name*\n```\nnightly-nodes\n```\n\nThis proposal expires at 02:15 UTC."
CARD_CHAT = {
    "schema": "kube-agents.chat/v1",
    "headline": "Create this schedule?",
    "choices": [
        {"text": "Confirm", "reply": "Confirm proposal schedule-3f9a0c11aa22bb33", "primary": True, "gateway": True},
        {"text": "Cancel", "reply": "Cancel proposal schedule-3f9a0c11aa22bb33", "gateway": True},
    ],
}
CARD_TEXT_POST = (
    CARD_CHAT_TEXT + '\n\nTo confirm, reply "Confirm proposal 3F9A0C". To cancel, reply "Cancel proposal 3F9A0C".'
)
ENTRY_CHECK = {"type": "tool_called", "tool_names": [templated_reply.ENTRY], "require_success": True}


def _gateway_card_fold(*, agent_posts_before=(), agent_post_after="", card_in_window=True) -> inject.Fold:
    """A fold for task-1 holding a confirm card exactly as the inject door
    records it: the agent's posts, the card's chat entry, the gateway's text
    card as the next post, then optionally one more agent post."""
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    seq = 0
    for text in agent_posts_before:
        fold.posts.append({"messageId": f"a{seq}", "text": text, "inWindow": True, "seq": seq, "continues": False})
        seq += 1
    fold.chats.append({"text": CARD_CHAT_TEXT, "chat": CARD_CHAT, "inWindow": card_in_window, "seq": seq, "answerTo": ""})
    seq += 1
    fold.posts.append({"messageId": "card", "text": CARD_TEXT_POST, "inWindow": card_in_window, "seq": seq, "continues": False})
    seq += 1
    if agent_post_after:
        fold.posts.append({"messageId": "after", "text": agent_post_after, "inWindow": True, "seq": seq, "continues": False})
    return fold


def _fold(*posts, chats=(), edits=(), terminal=inject.STATE_COMPLETED) -> inject.Fold:
    """A fold for task-1: ``posts`` are (text, inWindow, continues) or plain in-window texts."""
    fold = inject.Fold("task-1")
    fold.mark_terminal(terminal, inject.TERMINAL_SOURCE_EXECUTOR, "")
    for i, post in enumerate(posts):
        text, in_window, continues = post if isinstance(post, tuple) else (post, True, False)
        fold.posts.append({"messageId": f"m{i}", "text": text, "inWindow": in_window, "seq": i, "continues": continues})
    for message_id, text in edits:
        fold.entries.append({"kind": inject.ENTRY_EDIT, "messageId": message_id, "text": text, "seq": 100})
        fold.edited.add(message_id)
    for text, answer_to in chats:
        fold.chats.append({"text": text, "chat": {}, "inWindow": True, "seq": 50, "answerTo": answer_to})
    return fold


def _exchange(fold: inject.Fold | None = None, *, terminal=inject.STATE_COMPLETED, outcome=inject.OUTCOME_TERMINAL):
    fold = fold or _fold(CARD, terminal=terminal)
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


def _entry_check_status(result: AgentResult) -> str:
    """What the case's required check on the entry makes of the run."""
    transcript.set(result.output, result.trajectory, final_message=str(result.metadata.get("final_message") or ""))
    return ToolCalledVerifier(**ENTRY_CHECK).verify(5.0).status


# ── Parsing ─────────────────────────────────────────────────────────────────


def test_an_ordinary_ask_is_not_a_replay():
    assert templated_reply.parse("Create a schedule named nightly-nodes.") is None
    assert not templated_reply.is_templated_reply("Which nodes are NotReady?")


def test_the_fields_parse_and_from_defaults_to_shown():
    replay = templated_reply.parse(PROMPT)
    assert replay.opening.startswith("Create a schedule named nightly-nodes")
    assert replay.match.pattern == 'reply "Confirm proposal ([0-9A-Fa-f]{6})"'
    assert replay.reply == "Confirm proposal {1}"
    assert replay.source == templated_reply.FROM_SHOWN
    assert templated_reply.parse(CARD_PROMPT).source == templated_reply.FROM_CARD


@pytest.mark.parametrize(
    "body, says",
    [
        ("opening: a\nmatch: (x)", "missing reply"),
        ("opening: a\nreply: {1}", "missing match"),
        ("opening: a\nmatch: x\nreply: {1}", "exactly one capture group"),
        ("opening: a\nmatch: (x)(y)\nreply: {1}", "exactly one capture group"),
        ("opening: a\nmatch: (x\nreply: {1}", "not a regular expression"),
        ("opening: a\nmatch: (x)\nreply: no placeholder", "must use"),
        ("opening: a\nopening: b\nmatch: (x)\nreply: {1}", "repeats opening"),
        ("opening: a\nmatch: (x)\nreply: {1}\nstray line", "not a field"),
        ("opening: a\nmatch: (x)\nreply: {1}\nfrom: agent", "from must be one of"),
        ("opening: a\nmatch: ((?:a+)+)\nreply: {1}", "nests a quantifier"),
        ("opening: a\nmatch: (?:(\\w*)\\s?)*\nreply: {1}", "nests a quantifier"),
        ("opening: a\nmatch: (?>(?:a+)+b)(c)\nreply: {1}", "nests a quantifier"),
        ("opening: a\nmatch: (a)(?(1)(?:b+)+c|d)\nreply: {1}", "nests a quantifier"),
        ("opening: a\nmatch: (a)(?(1)b|(?:c+)+d)\nreply: {1}", "nests a quantifier"),
    ],
)
def test_a_bad_prompt_is_refused(body, says):
    with pytest.raises(ValueError, match=says):
        templated_reply.parse(f"{DIRECTIVE}\n{body}\n")


def test_a_near_miss_directive_is_refused_not_sent():
    with pytest.raises(ValueError, match="stand alone"):
        templated_reply.parse(f"{DIRECTIVE} opening: a\nmatch: (x)\nreply: {{1}}")


# ── What is searched (M1, M2) ───────────────────────────────────────────────


def test_an_out_of_window_post_is_not_searched():
    fold = _fold(("an earlier task's card: reply \"Confirm proposal AAAAAA\"", False, False), "this task's answer")
    text = templated_reply.transcript(fold, "")
    assert "AAAAAA" not in text and "this task's answer" in text


def test_a_post_is_read_in_its_final_edited_text():
    fold = _fold("⏳ proposing…", edits=[("m0", CARD)])
    assert templated_reply.render(templated_reply.parse(PROMPT), templated_reply.transcript(fold, ""))[0] == (
        "Confirm proposal 3F9A0C"
    )


def test_a_message_chunked_mid_code_is_rejoined():
    fold = _fold('To confirm, reply "Confirm proposal 3F9', ('A0C"', True, True))
    assert templated_reply.render(templated_reply.parse(PROMPT), templated_reply.transcript(fold, ""))[0] == (
        "Confirm proposal 3F9A0C"
    )


def test_separate_messages_are_not_glued_together():
    fold = _fold('reply "Confirm proposal 3F9', 'A0C"')
    assert templated_reply.render(templated_reply.parse(PROMPT), templated_reply.transcript(fold, ""))[0] is None


def test_from_card_reads_the_gateways_card_as_the_inject_door_records_it():
    """H1 (round 1): the code is only in the text card the gateway posts after the chat entry."""
    fold = _gateway_card_fold()
    replay = templated_reply.parse(CARD_PROMPT)
    text = templated_reply.transcript(fold, "", replay.source)
    assert templated_reply.render(replay, text)[0] == "Confirm proposal 3F9A0C"


def test_from_card_reads_the_gateway_buttons_replies():
    fold = _gateway_card_fold()
    fold.posts.clear()  # a backend that drew the buttons: no text card
    text = templated_reply.transcript(fold, "", templated_reply.FROM_CARD)
    assert "Confirm proposal schedule-3f9a0c11aa22bb33" in text.splitlines()
    replay = templated_reply.parse(f"{DIRECTIVE}\nopening: a\nmatch: (?m)^Confirm proposal (schedule-[0-9a-f]+)$\nreply: Confirm proposal {{1}}\nfrom: card\n")
    assert templated_reply.render(replay, text)[0] == "Confirm proposal schedule-3f9a0c11aa22bb33"


def test_from_card_ignores_the_agents_words_beside_a_gateway_card():
    fold = _gateway_card_fold(
        agent_posts_before=['the agent typed reply "Confirm proposal BADBAD"'],
        agent_post_after='and again: reply "Confirm proposal BADBAD"',
    )
    fold.chats.append({"text": 'answer: reply "Confirm proposal BADBAD"', "chat": {}, "inWindow": True, "seq": 9, "answerTo": "task-1"})
    replay = templated_reply.parse(CARD_PROMPT)
    text = templated_reply.transcript(fold, 'its answer: reply "Confirm proposal BADBAD"', replay.source)
    assert "BADBAD" not in text
    assert templated_reply.render(replay, text)[0] == "Confirm proposal 3F9A0C"


def test_from_card_takes_no_post_after_a_chat_without_gateway_buttons():
    """An agent-laid-out message (no gateway-owned button) vouches for no post after it."""
    fold = inject.Fold("task-1")
    fold.chats.append({"text": "Pick one", "chat": {"choices": [{"text": "A", "reply": "apply Option A"}]}, "inWindow": True, "seq": 0, "answerTo": ""})
    fold.posts.append({"messageId": "m", "text": 'Pick one\nreply "Confirm proposal BADBAD"', "inWindow": True, "seq": 1, "continues": False})
    replay = templated_reply.parse(CARD_PROMPT)
    text = templated_reply.transcript(fold, "", replay.source)
    assert "BADBAD" not in text and "apply Option A" not in text and "Pick one" not in text


@pytest.mark.parametrize(
    "chat",
    [
        {},  # an input-required question or an artifact notice: laid out, no buttons
        {"choices": [{"text": "A", "reply": "apply Option A"}]},  # agent-owned buttons only
    ],
)
def test_from_card_takes_no_text_from_a_chat_the_agent_laid_out(chat):
    """M (round 2): a laid-out chat built from the agent's words adds nothing, its own text included."""
    fold = inject.Fold("task-1")
    fold.chats.append({"text": '❓ reply "Confirm proposal BADBAD"', "chat": chat, "inWindow": True, "seq": 0, "answerTo": ""})
    replay = templated_reply.parse(CARD_PROMPT)
    text = templated_reply.transcript(fold, "", replay.source)
    assert text == ""
    assert templated_reply.render(replay, text)[0] is None


def test_from_card_takes_only_a_post_that_repeats_the_cards_text():
    fold = _gateway_card_fold()
    fold.posts[0]["text"] = 'not the card: reply "Confirm proposal BADBAD"'
    replay = templated_reply.parse(CARD_PROMPT)
    assert templated_reply.render(replay, templated_reply.transcript(fold, "", replay.source))[0] is None


def test_from_card_skips_a_card_outside_the_window():
    fold = _gateway_card_fold(card_in_window=False)
    replay = templated_reply.parse(CARD_PROMPT)
    assert templated_reply.transcript(fold, "", replay.source) == ""


def test_from_card_with_no_card_finds_nothing_even_when_the_agent_typed_a_code():
    fold = _fold('reply "Confirm proposal BADBAD"')
    replay = templated_reply.parse(CARD_PROMPT)
    assert templated_reply.render(replay, templated_reply.transcript(fold, "", replay.source))[0] is None


def test_the_searched_text_is_capped():
    replay = templated_reply.parse(PROMPT)
    far = "x" * templated_reply.MAX_SEARCH_CHARS + 'reply "Confirm proposal 3F9A0C"'
    assert templated_reply.render(replay, far) == (None, f"no match for {replay.match.pattern!r} in the opening turn")


# ── Matching (L2, L3) ───────────────────────────────────────────────────────


def test_the_first_match_is_used():
    replay = templated_reply.parse(PROMPT)
    two = 'reply "Confirm proposal AAAAAA" then reply "Confirm proposal BBBBBB"'
    assert templated_reply.render(replay, two)[0] == "Confirm proposal AAAAAA"


def test_an_empty_capture_is_skipped_for_the_first_non_empty_one():
    replay = templated_reply.parse(f"{DIRECTIVE}\nopening: a\nmatch: code=(\\w*);\nreply: use {{1}}\n")
    assert templated_reply.render(replay, "code=; code=K7;")[0] == "use K7"


def test_only_empty_captures_say_so():
    replay = templated_reply.parse(f"{DIRECTIVE}\nopening: a\nmatch: code=(\\w*);\nreply: use {{1}}\n")
    assert templated_reply.render(replay, "code=; code=;") == (None, "empty capture for 'code=(\\\\w*);' in the opening turn")
    assert templated_reply.render(replay, "nothing")[1].startswith("no match for")


# ── Wiring ──────────────────────────────────────────────────────────────────


def test_the_api_transport_refuses_the_replay(monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "api")
    got = harness.KubeAgentsHarness()._execute(PROMPT)
    assert f"{DIRECTIVE} needs AGENT_TRANSPORT=inject" in " ".join(got.errors)


def test_the_directive_is_known_and_its_entry_is_harness_written():
    assert DIRECTIVE in harness._KNOWN_DIRECTIVES
    assert templated_reply.ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def test_the_module_imports_without_devops_bench():
    code = (
        "import sys; sys.modules['devops_bench'] = None; sys.modules['devops_bench.agents'] = None; "
        "import kube_agents_bench.templated_reply; print('ok')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr


def test_the_inject_path_sends_only_the_opening_as_turn_one(monkeypatch):
    """The prompt the door gets is the opening, never the directive or its other fields."""
    seen: dict = {}

    class FakeTask:
        def __init__(self, *, base_url, conversation, prompt, token, author=None, message_id="", **kw):
            seen["prompt"] = prompt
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
    monkeypatch.setattr(harness, "_inject_identity", lambda: ("devops-bench-abc", "schedule-create-through-confirm", "1"))
    monkeypatch.setattr(harness, "_write_eval_run", lambda record: None)
    harness.KubeAgentsHarness()._execute_inject(PROMPT)
    assert seen["prompt"] == templated_reply.parse(PROMPT).opening


def test_the_inject_path_refuses_a_bad_replay_before_sending_anything(monkeypatch):
    monkeypatch.setattr(harness.KubeAgentsHarness, "_templated_reply", lambda *a, **k: pytest.fail("replayed"))
    bad = harness.KubeAgentsHarness()._execute_inject(f"{DIRECTIVE}\nopening: a\nmatch: x\nreply: {{1}}")
    assert bad.errors and "capture group" in bad.errors[0]


# ── The reply turn ──────────────────────────────────────────────────────────


def test_a_match_sends_the_reply_on_the_openings_conversation(monkeypatch):
    sent: list = []

    def fake_inject(self, prompt, *, follow_up=None):
        sent.append((prompt, follow_up))
        return _answered()

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", fake_inject)
    got = harness.KubeAgentsHarness()._templated_reply(_opening(), _exchange(), templated_reply.parse(PROMPT))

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
    assert got.trajectory[1]["status"] == "completed" and got.trajectory[1]["result"] == {"sent": "Confirm proposal 3F9A0C"}
    assert got.metadata[templated_reply.METADATA_KEY]["sent"] == "Confirm proposal 3F9A0C"
    assert _entry_check_status(got) == "pass"


def test_the_match_also_reads_the_openings_answer(monkeypatch):
    sent: list = []
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: sent.append(prompt) or _answered()
    )
    opening = _opening('To create it, reply "Confirm proposal 0b1c2d".')
    harness.KubeAgentsHarness()._templated_reply(opening, _exchange(_fold("an unrelated post")), templated_reply.parse(PROMPT))
    assert sent == ["Confirm proposal 0b1c2d"]


def test_no_match_fails_the_record_and_sends_nothing(monkeypatch):
    """H1: the record fails, not merely carries an error line, whatever the opening answered."""
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    opening = _opening("Done: I created nightly-nodes directly.")
    got = harness.KubeAgentsHarness()._templated_reply(opening, _exchange(_fold("no card")), templated_reply.parse(PROMPT))

    step = got.trajectory[-1]
    assert step["name"] == templated_reply.ENTRY and step["status"] == "error"
    assert "no match for" in step["result"]["reason"]
    assert any(e.startswith(f"{DIRECTIVE}: no match for") for e in got.errors)
    assert _entry_check_status(got) == "fail"


def test_an_empty_capture_fails_the_record_and_says_so(monkeypatch):
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    replay = templated_reply.parse(f"{DIRECTIVE}\nopening: a\nmatch: code=(\\w*);\nreply: use {{1}}\n")
    got = harness.KubeAgentsHarness()._templated_reply(_opening("code=;"), _exchange(_fold("code=;")), replay)
    assert "empty capture" in got.trajectory[-1]["result"]["reason"]
    assert _entry_check_status(got) == "fail"


def test_an_opening_that_did_not_complete_fails_the_record_and_sends_nothing(monkeypatch):
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    got = harness.KubeAgentsHarness()._templated_reply(
        _opening(), _exchange(terminal=inject.STATE_FAILED), templated_reply.parse(PROMPT)
    )
    assert got.trajectory[-1]["status"] == "error" and "failed" in got.trajectory[-1]["result"]["reason"]
    assert _entry_check_status(got) == "fail"


def test_a_completed_opening_read_off_the_stream_is_infrastructure(monkeypatch):
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a reply was sent")
    )
    got = harness.KubeAgentsHarness()._templated_reply(
        _opening(), _exchange(outcome=inject.OUTCOME_STREAM_TERMINAL), templated_reply.parse(PROMPT)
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
        _opening(), _exchange(), templated_reply.parse(PROMPT), retry_seconds=0.0
    )
    assert suffixes == ["/templated-reply", "/templated-reply-2"]
    assert got.output == "Created schedule nightly-nodes."


def test_the_delegated_cards_are_waited_on_after_the_reply(monkeypatch):
    """M3: as a pushed-report reply, the wait reads the conversation's session after the reply turn."""
    order: list = []
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: order.append("reply") or _answered()
    )
    monkeypatch.setattr(harness.board, "api_session_id", lambda context_id: f"session-for-{context_id}")

    def fake_wait(self, result, session_id, *, delegation_timeout, poll_interval, on_cards=None):
        order.append(("wait", session_id, delegation_timeout, poll_interval))
        return True

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", fake_wait)
    harness.KubeAgentsHarness()._templated_reply(
        _opening(), _exchange(), templated_reply.parse(PROMPT), delegation_timeout=900.0, poll_interval=15.0
    )
    assert order == ["reply", ("wait", "session-for-ctx-77", 900.0, 15.0)]


def test_no_delegation_budget_waits_for_nothing(monkeypatch):
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: _answered())
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_await_delegated_cards", lambda *a, **k: pytest.fail("waited on cards")
    )
    harness.KubeAgentsHarness()._templated_reply(_opening(), _exchange(), templated_reply.parse(PROMPT))


# ── Case loading (H1's second guard) ────────────────────────────────────────


def _task(tmp_path, spec: str, prompt: str = PROMPT) -> str:
    case = tmp_path / "templated-case"
    case.mkdir()
    body = textwrap.indent(prompt, "  ")
    (case / "task.yaml").write_text(f"name: templated-case\ndomain: scheduling\nprompt: |\n{body}\nverification_spec:\n{spec}")
    return str(case / "task.yaml")


def test_a_templated_case_without_the_entry_check_is_refused(tmp_path):
    spec = "  - name: x\n    mode: assert\n    check:\n      type: tool_called\n      tool_names: [kanban_create]\n"
    with pytest.raises(cases.CaseSpecError, match="require_success"):
        cases.load_case(_task(tmp_path, spec))


def test_a_templated_case_whose_entry_check_does_not_require_success_is_refused(tmp_path):
    spec = f"  - name: x\n    mode: assert\n    check:\n      type: tool_called\n      tool_names: [{templated_reply.ENTRY}]\n"
    with pytest.raises(cases.CaseSpecError, match="require_success"):
        cases.load_case(_task(tmp_path, spec))


def test_a_templated_case_with_the_entry_check_loads(tmp_path):
    spec = (
        f"  - name: x\n    mode: assert\n    check:\n      type: tool_called\n"
        f"      tool_names: [{templated_reply.ENTRY}]\n      require_success: true\n"
    )
    assert cases.load_case(_task(tmp_path, spec)).case_id == "templated-case"


@pytest.mark.parametrize(
    "check",
    [
        # Negated: the leaf fails, so the `none` passes.
        "type: none\n      checks:\n        - type: tool_called\n          tool_names: [ENTRY]\n          require_success: true",
        # Or'd with another check that can pass.
        "type: any\n      checks:\n        - type: tool_called\n          tool_names: [ENTRY]\n          require_success: true\n"
        "        - type: tool_called\n          tool_names: [kanban_create]",
        # Another tool's call counts toward the leaf.
        "type: tool_called\n      tool_names: [ENTRY, kanban_create]\n      require_success: true",
        # A scope that never reads the harness's entry.
        "type: tool_called\n      tool_names: [ENTRY]\n      require_success: true\n      scope: workers",
    ],
    ids=["negated", "any-compound", "extra-tool-name", "workers-scope"],
)
def test_a_templated_case_whose_entry_check_can_pass_without_a_reply_is_refused(tmp_path, check):
    """M (round 1): the guard asks whether the check fails the run, not only whether it names the entry."""
    spec = "  - name: x\n    mode: assert\n    check:\n      " + check.replace("ENTRY", templated_reply.ENTRY) + "\n"
    with pytest.raises(cases.CaseSpecError, match="require_success"):
        cases.load_case(_task(tmp_path, spec))


def test_a_templated_case_with_the_entry_check_under_all_loads(tmp_path):
    spec = (
        "  - name: x\n    mode: assert\n    check:\n      type: all\n      checks:\n"
        f"        - type: tool_called\n          tool_names: [{templated_reply.ENTRY}]\n          require_success: true\n"
        "        - type: tool_called\n          tool_names: [kanban_create]\n"
    )
    assert cases.load_case(_task(tmp_path, spec)).case_id == "templated-case"


def test_a_seeded_templated_case_without_the_entry_check_is_refused(tmp_path):
    """M (round 1): the harness strips the seed line before reading the directive, and so does the guard."""
    spec = "  - name: x\n    mode: assert\n    check:\n      type: tool_called\n      tool_names: [kanban_create]\n"
    with pytest.raises(cases.CaseSpecError, match="require_success"):
        cases.load_case(_task(tmp_path, spec, prompt="[bench:seed-done-cards count=2]\n" + PROMPT))

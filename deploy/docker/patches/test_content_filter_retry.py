"""Unit tests for content_filter_retry.py, its applier and its verifier.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The rule on its own; then the applier against miniatures of the Hermes
v2026.9.14 sites (the anchor lines copied verbatim, the rest cut down), driven
through a miniature of ``_run_api_retry_loop`` with a provider that answers
from a script; then the verifier against the same tree patched, unpatched and
drifted.
"""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import apply_reasoning_not_reply
import content_filter_retry
import patchlib
import verify_content_filter_retry as verify
from apply_content_filter_retry import (
    MARKER,
    REFUSAL_ANCHOR,
    RESPONSE_CHECK_RELATIVE,
    TRUNCATION_RELATIVE,
    VERDICT_ANCHOR,
    apply,
)
from content_filter_retry import RETRIED_ATTRIBUTE, retry_due

LOOP_RELATIVE = "agent/conversation_loop.py"
RETRY_STATE_RELATIVE = "agent/turn_retry_state.py"
RULE_RELATIVE = "hermes_cli/content_filter_retry.py"
BLOCKED_ERROR = "content_policy_blocked: model declined (content_filter)"

TRUNCATION_STUB = '''from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class RefusalVerdict:
    action: str
    result: Optional[dict]
    active_system_prompt: Any


def handle_content_policy_refusal(agent, response, _retry, *, active_system_prompt):
    _refusal_result = response
    _refusal_text = (getattr(_refusal_result, "content", None) or "").strip()
    if not _refusal_text:
        _refusal_text = (agent._extract_reasoning(_refusal_result) or "").strip()

    agent.hooks.append(_refusal_text or "model declined to respond (content_filter)")

    if agent._has_pending_fallback():
        agent._buffer_status("⚠️ Model declined to respond (safety refusal) — trying fallback...")
    if agent._try_activate_fallback():
        return RefusalVerdict("break", None, active_system_prompt)

    return RefusalVerdict("return", {
        "failed": True, "completed": False,
        "error": f"content_policy_blocked: {_refusal_text or 'model declined (content_filter)'}",
    }, active_system_prompt)
'''

RESPONSE_CHECK_STUB = '''from dataclasses import dataclass
from typing import Any, Optional

from agent.turn_truncation import handle_content_policy_refusal


@dataclass
class ResponseCheckVerdict:
    action: str
    result: Optional[dict] = None


def check_api_response(agent, *, response, _retry, active_system_prompt):
    def _verdict(action, result=None):
        return ResponseCheckVerdict(action=action, result=result)

    finish_reason = response.finish_reason
    if finish_reason == "content_filter":
        _rv = handle_content_policy_refusal(agent, response, _retry, active_system_prompt=active_system_prompt)
        active_system_prompt = _rv.active_system_prompt
        if _rv.action == "return":
            return _verdict("return", _rv.result)
        return _verdict("break")
    return _verdict("break")  # an answer the turn goes on with
'''

LOOP_STUB = '''from dataclasses import dataclass
from typing import Any

from agent.turn_response_check import check_api_response
from agent.turn_retry_state import TurnRetryState


@dataclass
class _LoopState:
    retry_count: int = 0
    max_retries: int = 3
    _retry: Any = None
    response: Any = None


def _run_api_retry_loop(agent, s):
    while s.retry_count < s.max_retries:
        s.response = agent.call()
        _rc = check_api_response(
            agent, response=s.response, _retry=s._retry, active_system_prompt=None)
        if _rc.action == "return":
            return _rc.result
        if _rc.action == "break":
            return None
    return None


def _run_conversation_turn(agent):
    s = _LoopState()
    while True:
        s.retry_count, s._retry = 0, TurnRetryState()
        early_result = _run_api_retry_loop(agent, s)
        return early_result, s
'''

RETRY_STATE_STUB = '''from dataclasses import dataclass


@dataclass
class TurnRetryState:
    primary_recovery_attempted: bool = False
'''

SLOTTED_RETRY_STATE_STUB = RETRY_STATE_STUB.replace("@dataclass\n", "@dataclass(slots=True)\n")
FROZEN_RETRY_STATE_STUB = RETRY_STATE_STUB.replace("@dataclass\n", "@dataclass(frozen=True)\n")
UNSLOTTED_RETRY_STATE_STUB = RETRY_STATE_STUB.replace("@dataclass\n", "@dataclass(slots=False)\n")


class _Response:
    def __init__(self, finish_reason="content_filter", content=None):
        self.finish_reason = finish_reason
        self.content = content


class _Agent:
    log_prefix = ""
    model = "a-model"
    provider = "a-provider"

    def __init__(self, answers=(), fallbacks=0, reasoning=None):
        self.answers = list(answers)
        self.fallbacks = fallbacks
        self.reasoning = reasoning
        self.calls = 0
        self.hooks = []

    def call(self):
        self.calls += 1
        # A provider that never stops blocking: past the script, the last answer repeats.
        return self.answers[min(self.calls, len(self.answers)) - 1]

    def _has_pending_fallback(self):
        return self.fallbacks > 0

    def _try_activate_fallback(self):
        if self.fallbacks > 0:
            self.fallbacks -= 1
            return True
        return False

    def _buffer_status(self, _text):
        pass

    def _extract_reasoning(self, _message):
        return self.reasoning


class _State:
    def __init__(self):
        self.retry_count = 0
        self.max_retries = 3
        self._retry = types.SimpleNamespace()
        self.response = None


def stage(*, patched=True, retry_state=RETRY_STATE_STUB, truncation=TRUNCATION_STUB, check=RESPONSE_CHECK_STUB):
    root = Path(tempfile.mkdtemp())
    (root / "agent").mkdir()
    (root / "hermes_cli").mkdir()
    (root / TRUNCATION_RELATIVE).write_text(truncation)
    (root / RESPONSE_CHECK_RELATIVE).write_text(check)
    (root / LOOP_RELATIVE).write_text(LOOP_STUB)
    (root / RETRY_STATE_RELATIVE).write_text(retry_state)
    if patched:
        apply(root)
        (root / RULE_RELATIVE).write_text(Path(content_filter_retry.__file__).read_text())
    return root


def run_turn(root, agent):
    """Run one model call's retry loop from the staged tree.

    Returns the turn result when the loop ended the turn, else the text of the
    answer the turn goes on with (None after a fallback restart).
    """
    saved = {name: sys.modules.get(name) for name in list(sys.modules) if name.split(".")[0] in ("agent", "hermes_cli")}
    for name in saved:
        del sys.modules[name]
    sys.path.insert(0, str(root))
    try:
        import agent.conversation_loop as loop  # the staged miniature

        state = _State()
        result = loop._run_api_retry_loop(agent, state)
        if result is not None:
            return result
        return state.response.content if state.response.finish_reason == "stop" else None
    finally:
        sys.path.remove(str(root))
        for name in [n for n in sys.modules if n.split(".")[0] in ("agent", "hermes_cli")]:
            del sys.modules[name]
        sys.modules.update({name: module for name, module in saved.items() if module is not None})


def run_verifier(root):
    with mock.patch.object(verify, "HERMES", root), mock.patch.object(verify, "FAILURES", []):
        rc = verify.main()
        return rc, list(verify.FAILURES)


class RetryDueTest(unittest.TestCase):
    def test_a_block_with_no_text_is_due_once(self):
        state = types.SimpleNamespace()
        with self.assertLogs(content_filter_retry.logger, "WARNING") as logs:
            self.assertTrue(retry_due(_Agent(), _Response(), state))
        self.assertTrue(getattr(state, RETRIED_ATTRIBUTE))
        self.assertIn("finish_reason=content_filter", logs.output[0])
        self.assertIn("model=a-model provider=a-provider", logs.output[0])
        self.assertFalse(retry_due(_Agent(), _Response(), state))

    def test_blank_text_counts_as_no_text(self):
        for content in (None, "", "  \n", []):
            self.assertTrue(retry_due(_Agent(), _Response(content=content), types.SimpleNamespace()), repr(content))

    def test_a_block_with_text_is_final(self):
        state = types.SimpleNamespace()
        self.assertFalse(retry_due(_Agent(), _Response(content="I cannot help with that"), state))
        self.assertFalse(hasattr(state, RETRIED_ATTRIBUTE))

    def test_a_pending_fallback_keeps_its_turn(self):
        state = types.SimpleNamespace()
        self.assertFalse(retry_due(_Agent(fallbacks=1), _Response(), state))
        self.assertFalse(hasattr(state, RETRIED_ATTRIBUTE))

    def test_no_retry_state_means_no_retry(self):
        self.assertFalse(retry_due(_Agent(), _Response(), None))

    def test_the_reasoning_is_not_reply_text(self):
        self.assertTrue(retry_due(_Agent(reasoning="thinking"), _Response(), types.SimpleNamespace()))


class PatchedLoopTest(unittest.TestCase):
    def test_the_stub_anchors_are_the_appliers(self):
        # Guards the stubs: an anchor edit that the stubs did not follow would
        # make every test below vacuous.
        self.assertIn(REFUSAL_ANCHOR, TRUNCATION_STUB)
        self.assertIn(VERDICT_ANCHOR, RESPONSE_CHECK_STUB)

    def test_unpatched_one_block_fails_the_turn(self):
        agent = _Agent([_Response(), _Response("stop", "the report")])
        result = run_turn(stage(patched=False), agent)
        self.assertEqual((agent.calls, result["failed"], result["error"]), (1, True, BLOCKED_ERROR))

    def test_patched_one_block_gets_the_second_call(self):
        agent = _Agent([_Response(), _Response("stop", "the report")])
        with self.assertLogs("hermes_cli.content_filter_retry", "WARNING"):
            result = run_turn(stage(), agent)
        self.assertEqual((agent.calls, result), (2, "the report"))
        # The stock hook recorded the block before the retry.
        self.assertEqual(agent.hooks, ["model declined to respond (content_filter)"])

    def test_a_block_that_repeats_fails_as_before_after_two_calls(self):
        agent = _Agent([_Response()])
        with self.assertLogs("hermes_cli.content_filter_retry", "WARNING") as logs:
            result = run_turn(stage(), agent)
        unpatched = run_turn(stage(patched=False), _Agent([_Response()]))
        self.assertEqual(agent.calls, 2)
        self.assertEqual(result, unpatched)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(len(agent.hooks), 2)

    def test_a_block_with_text_is_not_retried(self):
        agent = _Agent([_Response(content="I cannot help with that"), _Response("stop", "the report")])
        result = run_turn(stage(), agent)
        self.assertEqual((agent.calls, result["error"]), (1, "content_policy_blocked: I cannot help with that"))

    def test_a_pending_fallback_is_tried_and_not_the_retry(self):
        agent = _Agent([_Response()], fallbacks=1)
        self.assertIsNone(run_turn(stage(), agent))
        self.assertEqual((agent.calls, agent.fallbacks), (1, 0))

    def test_either_order_with_reasoning_not_reply(self):
        for first in ("retry", "reasoning"):
            root = stage(patched=False)
            steps = {
                "retry": lambda: apply(root),
                "reasoning": lambda: _apply_refusal_edit_of_reasoning_not_reply(root),
            }
            steps[first]()
            steps["reasoning" if first == "retry" else "retry"]()
            (root / RULE_RELATIVE).write_text(Path(content_filter_retry.__file__).read_text())
            agent = _Agent([_Response(), _Response("stop", "the report")], reasoning="thinking about the fleet")
            with self.assertLogs("hermes_cli.content_filter_retry", "WARNING"):
                result = run_turn(root, agent)
            self.assertEqual((agent.calls, result), (2, "the report"), first)

    def test_a_block_explained_only_in_reasoning_is_retried_before_reasoning_not_reply_too(self):
        # Without reasoning_not_reply upstream takes the reasoning as the refusal's text; the rule reads the content.
        agent = _Agent([_Response(), _Response("stop", "the report")], reasoning="thinking about the fleet")
        with self.assertLogs("hermes_cli.content_filter_retry", "WARNING"):
            result = run_turn(stage(), agent)
        self.assertEqual((agent.calls, result), (2, "the report"))


def _apply_refusal_edit_of_reasoning_not_reply(root):
    """The one edit apply_reasoning_not_reply.py makes to the refusal handler."""
    module = apply_reasoning_not_reply
    patch = patchlib.Patch(root, module.TRUNCATION_RELATIVE, prefix="reasoning-not-reply")
    patch.refuse_if_patched(module.MARKER)
    patch.substitute(module.REFUSAL_ANCHOR, module.REFUSAL_REPLACEMENT, label="refusal explanation")
    patch.commit("the refusal edit alone")


class ApplierTest(unittest.TestCase):
    def test_a_second_apply_is_refused(self):
        root = stage()
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_moved_anchor_leaves_both_files_untouched(self):
        root = stage(patched=False, check=RESPONSE_CHECK_STUB.replace('_rv.action == "return"', '_rv.action == "end"'))
        with self.assertRaises(SystemExit):
            apply(root)
        for relative in (TRUNCATION_RELATIVE, RESPONSE_CHECK_RELATIVE):
            self.assertNotIn(MARKER, (root / relative).read_text())


class VerifierTest(unittest.TestCase):
    def test_a_patched_tree_passes(self):
        self.assertEqual(run_verifier(stage()), (0, []))

    def test_an_unpatched_tree_fails(self):
        rc, failures = run_verifier(stage(patched=False))
        self.assertEqual(rc, 1)
        self.assertTrue(any("the patch did not run" in f for f in failures), failures)
        self.assertTrue(any(RULE_RELATIVE in f for f in failures), failures)

    def test_a_renamed_local_fails(self):
        root = stage()
        path = root / TRUNCATION_RELATIVE
        path.write_text(path.read_text().replace("_refusal_result = response", "_normalized = response", 1))
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("reads unbound ['_refusal_result']" in f for f in failures), failures)

    def test_a_loop_that_acts_on_another_verdict_fails(self):
        root = stage()
        path = root / LOOP_RELATIVE
        path.write_text(path.read_text().replace('_rc.action == "break"', '_rc.action == "continue"'))
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("re-derive what a 'continue' verdict does" in f for f in failures), failures)

    def test_a_loop_with_another_shape_of_verdict_read_fails(self):
        shapes = {
            "an else": ('            return None\n    return None\n', '            return None\n        else:\n            break\n    return None\n'),
            "a compound test": ('if _rc.action == "break":', 'if _rc.action == "break" or _rc.action == "continue":'),
            "a membership test": ('if _rc.action == "break":', 'if _rc.action in ("break", "continue"):'),
            "an extra reversed test": (
                '        if _rc.action == "break":',
                '        if "continue" == _rc.action:\n            return None\n        if _rc.action == "break":',
            ),
        }
        for name, (old, new) in shapes.items():
            root = stage()
            path = root / LOOP_RELATIVE
            self.assertIn(old, path.read_text(), name)
            path.write_text(path.read_text().replace(old, new))
            rc, failures = run_verifier(root)
            self.assertEqual(rc, 1, name)
            self.assertTrue(any("re-derive what a 'continue' verdict does" in f for f in failures), (name, failures))

    def test_a_retry_state_made_inside_the_retry_loop_fails(self):
        root = stage()
        path = root / LOOP_RELATIVE
        source = path.read_text()
        source = source.replace("s.retry_count, s._retry = 0, TurnRetryState()", "s.retry_count = 0")
        source = source.replace(
            "    while s.retry_count < s.max_retries:\n",
            "    while s.retry_count < s.max_retries:\n        s._retry = TurnRetryState()\n",
        )
        path.write_text(source)
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("a state made inside the retry loop does not bound the retry" in f for f in failures), failures)

    def test_a_second_place_that_makes_or_stores_the_retry_state_fails(self):
        for name, addition, expected in (
            ("a second constructor call", "\n\ndef _restart(s):\n    return TurnRetryState()\n", "expected one TurnRetryState() call"),
            ("a second store", "\n\ndef _restart(s, other):\n    s._retry = other\n", "stores _retry"),
        ):
            root = stage()
            path = root / LOOP_RELATIVE
            path.write_text(path.read_text() + addition)
            rc, failures = run_verifier(root)
            self.assertEqual(rc, 1, name)
            self.assertTrue(any(expected in f for f in failures), (name, failures))

    def test_a_verdict_that_carries_a_retry_state_fails(self):
        root = stage()
        path = root / RESPONSE_CHECK_RELATIVE
        path.write_text(path.read_text().replace("    result: Optional[dict] = None\n", "    result: Optional[dict] = None\n    _retry: Any = None\n"))
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("class ResponseCheckVerdict has a _retry field" in f for f in failures), failures)

    def test_a_retry_state_that_refuses_the_mark_fails(self):
        for name, stub in (("slots", SLOTTED_RETRY_STATE_STUB), ("frozen", FROZEN_RETRY_STATE_STUB)):
            rc, failures = run_verifier(stage(retry_state=stub))
            self.assertEqual(rc, 1, name)
            self.assertTrue(any("does not take the one-shot mark" in f for f in failures), (name, failures))

    def test_a_retry_state_that_says_no_slots_passes(self):
        self.assertEqual(run_verifier(stage(retry_state=UNSLOTTED_RETRY_STATE_STUB)), (0, []))


if __name__ == "__main__":
    unittest.main()

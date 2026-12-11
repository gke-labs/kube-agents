"""Unit tests for the guardrail-exit fix installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The scenario under test is card ``t_d3efabef`` on 2026-08-07: four runs, 38
minutes, 208 web searches, no output. Each run ended ``⚠️ Tool guardrail halted
web_search: loop_web_search_cap`` and the worker exited rc=0 without ever
touching the board.
"""

import ast
import contextlib
import importlib
import importlib.util
import io
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from apply_kanban_guardrail_exit import (
    API_ERROR_RELATIVE,
    CHAT_ANCHOR,
    CHAT_RELATIVE,
    CLASSIFY_ANCHOR,
    CLI_ANCHOR,
    CLI_RELATIVE,
    DISPATCH_RELATIVE,
    FINALIZER_ANCHOR,
    FINALIZER_RELATIVE,
    HALT_ANCHOR,
    INIT_ERROR_ANCHOR,
    RECORD_RUN_ANCHOR,
    SETUP_RELATIVE,
    TOOL_ROUND_RELATIVE,
    apply,
)
from kanban_guardrail_exit import (
    BLOCK_REASON_MAX_CHARS,
    DETECTOR,
    LAST_API_FAILURE_ATTR,
    OUTCOME,
    RATE_LIMIT_BLOCK_KIND,
    RATE_LIMIT_REASON_PREFIX,
    RETRIES_EXHAUSTED_EXIT_REASON,
    block_rate_limited_worker,
    guardrail_halt_nudge,
    is_rate_limit_exhaustion,
    missing_terminal_error,
    rate_limit_block_reason,
    record_missing_terminal_call,
    record_rate_limit_block,
    should_block_rate_limited,
    should_record_missing_terminal,
    task_is_still_running,
    worker_run_id,
)

SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    current_run_id INTEGER
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    outcome TEXT,
    error TEXT,
    summary TEXT
);
"""


class Decision:
    """Stands in for ``ToolGuardrailDecision``."""

    def __init__(self, tool_name="web_search", code="loop_web_search_cap"):
        self.tool_name = tool_name
        self.code = code


STOCK_NUDGE = "[System: You are a Hermes kanban worker. …]"


def nudge_returning(value):
    def build(*, messages, attempts):
        return value

    return build


def board(rows):
    """``rows`` are ``(id, status)`` or ``(id, status, current_run_id)``."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for tid, status, *run in rows:
        run_id = run[0] if run else None
        conn.execute(
            "INSERT INTO tasks (id, status, current_run_id) VALUES (?, ?, ?)",
            (tid, status, run_id),
        )
        if run_id is not None:
            conn.execute("INSERT INTO task_runs (id, task_id) VALUES (?, ?)", (run_id, tid))
    return conn


class GuardrailHaltNudgeTest(unittest.TestCase):
    def test_the_stock_nudge_gains_the_tool_is_gone_instruction(self):
        """Without it the model retries the blocked tool and burns the budget."""
        out = guardrail_halt_nudge(
            nudge_returning(STOCK_NUDGE),
            messages=[],
            attempts=0,
            decision=Decision(),
        )
        self.assertTrue(out.startswith(STOCK_NUDGE))
        self.assertIn("web_search", out)
        self.assertIn("loop_web_search_cap", out)
        self.assertIn("do not try again", out)
        self.assertIn("kanban_complete", out)
        self.assertIn("kanban_block", out)

    def test_no_nudge_means_no_nudge(self):
        """Upstream returns None for non-workers and for a spent budget."""
        self.assertIsNone(
            guardrail_halt_nudge(
                nudge_returning(None), messages=[], attempts=0, decision=Decision()
            )
        )

    def test_an_empty_nudge_is_not_extended_into_a_real_one(self):
        self.assertIsNone(
            guardrail_halt_nudge(
                nudge_returning(""), messages=[], attempts=0, decision=Decision()
            )
        )

    def test_a_raising_helper_falls_through_to_the_old_exit(self):
        """A broken nudge must never wedge a worker."""

        def boom(*, messages, attempts):
            raise RuntimeError("no")

        self.assertIsNone(
            guardrail_halt_nudge(boom, messages=[], attempts=0, decision=Decision())
        )

    def test_a_decision_missing_its_fields_still_produces_text(self):
        out = guardrail_halt_nudge(
            nudge_returning(STOCK_NUDGE),
            messages=[],
            attempts=0,
            decision=Decision(tool_name=None, code=None),
        )
        self.assertIn("that tool", out)
        self.assertIn("tool guardrail", out)

    def test_attempts_and_messages_reach_the_upstream_helper(self):
        seen = {}

        def build(*, messages, attempts):
            seen["messages"] = messages
            seen["attempts"] = attempts
            return STOCK_NUDGE

        msgs = [{"role": "user", "content": "hi"}]
        guardrail_halt_nudge(build, messages=msgs, attempts=1, decision=Decision())
        self.assertIs(seen["messages"], msgs)
        self.assertEqual(seen["attempts"], 1)


def leaked(**overrides):
    kwargs = dict(
        task_id="t_d3efabef",
        interrupted=False,
        failed=False,
        iteration_limit_fallback=False,
        goal_mode=False,
        delegated_child=False,
    )
    kwargs.update(overrides)
    return should_record_missing_terminal(**kwargs)


class ShouldRecordTest(unittest.TestCase):
    def test_the_incident_shape_is_a_leak(self):
        self.assertTrue(leaked())

    def test_the_transcript_is_not_consulted(self):
        """A terminal tool call in `messages` must not suppress the check.

        It used to. A REJECTED kanban_complete still lands as a tool message
        named kanban_complete, and session_called_kanban_terminal matches on the
        name alone, so one refusal from kanban_result_required silenced this
        backstop for the rest of the run and the card leaked. The board says
        whether the card moved; the transcript only says what was attempted.
        """
        self.assertTrue(leaked())
        with self.assertRaises(TypeError):
            should_record_missing_terminal(
                task_id="t_d3efabef",
                interrupted=False,
                failed=False,
                iteration_limit_fallback=False,
                session_called_terminal=lambda messages: True,
            )

    def test_a_non_worker_is_never_touched(self):
        self.assertFalse(leaked(task_id=None))
        self.assertFalse(leaked(task_id=""))

    def test_goal_mode_is_excluded(self):
        """Its intermediate turns end without a terminal call by design.

        ``_run_kanban_goal_loop_q`` calls ``run_conversation`` once per turn, so
        recording a failure on turn 1 of N would release the claim and close the
        run underneath a loop that is working correctly.
        """
        self.assertFalse(leaked(goal_mode=True))

    def test_goal_mode_defaults_to_the_environment(self):
        import os

        prior = os.environ.get("HERMES_KANBAN_GOAL_MODE")
        try:
            os.environ["HERMES_KANBAN_GOAL_MODE"] = "1"
            self.assertFalse(leaked(goal_mode=None))
            os.environ["HERMES_KANBAN_GOAL_MODE"] = "0"
            self.assertTrue(leaked(goal_mode=None))
            del os.environ["HERMES_KANBAN_GOAL_MODE"]
            self.assertTrue(leaked(goal_mode=None))
        finally:
            os.environ.pop("HERMES_KANBAN_GOAL_MODE", None)
            if prior is not None:
                os.environ["HERMES_KANBAN_GOAL_MODE"] = prior

    def test_the_budget_path_records_its_own_failure(self):
        self.assertFalse(leaked(iteration_limit_fallback=True))

    def test_a_failed_turn_is_left_to_the_single_query_sites(self):
        """Most failed results never reach finalize_turn; the chat-render
        site gives the ones that do their exit code (FailedChatTurnTest)."""
        self.assertFalse(leaked(failed=True))

    def test_an_interrupt_is_the_callers_business(self):
        self.assertFalse(leaked(interrupted=True))


class DelegatedChildExclusionTest(unittest.TestCase):
    """A delegate_task child inherits its parent's card and owns none of its own.

    The child runs ``run_conversation`` in the parent's process, so it reaches
    ``finalize_turn`` with the parent's ``HERMES_KANBAN_TASK`` set. Recording
    there charges the PARENT a ``timed_out`` and releases its claim mid-run —
    twice, if it delegates twice — after which the parent completes a card it no
    longer holds. Upstream draws the same line: ``_reject_delegated_child_mutation``
    refuses every board mutation from a child for exactly this reason.
    """

    def test_a_delegated_child_is_not_a_leak(self):
        self.assertFalse(leaked(delegated_child=True))

    def test_an_explicit_false_still_leaks(self):
        self.assertTrue(leaked(delegated_child=False))

    def test_it_defaults_to_the_real_delegation_context(self):
        """None must reach ``agent.delegation_context``, not silently pass.

        The parameter exists for the tests; the runtime never passes it, so a
        default that did not consult the real module would leave the fix inert
        in the only place it matters.
        """
        module = importlib.import_module("kanban_guardrail_exit")
        fake = types.ModuleType("agent.delegation_context")
        fake.is_delegated_child_context = lambda: True
        agent_pkg = types.ModuleType("agent")
        agent_pkg.delegation_context = fake
        with mock.patch.dict(
            sys.modules,
            {"agent": agent_pkg, "agent.delegation_context": fake},
        ):
            self.assertTrue(module.is_delegated_child(on_unknown=True))
            self.assertFalse(
                module.should_record_missing_terminal(
                    task_id="t_d3efabef",
                    interrupted=False,
                    failed=False,
                    iteration_limit_fallback=False,
                    goal_mode=False,
                    cron_run=False,
                )
            )

    def test_a_host_without_hermes_is_not_a_delegated_child(self):
        """An absent module is a structural fact, not uncertainty.

        ``on_unknown`` covers a reader that raises; it deliberately does not
        cover a reader that is not there. Answering True for an absent module
        would disable the backstop everywhere this code is importable but Hermes
        is not — including these tests.
        """
        module = importlib.import_module("kanban_guardrail_exit")
        with mock.patch.dict(sys.modules, {"agent.delegation_context": None}):
            self.assertFalse(module.is_delegated_child(on_unknown=True))

    def test_a_raising_reader_withholds_the_write(self):
        """Uncertainty must not charge a failure to a card someone is working.

        This is the ``on_unknown=True`` half of the asymmetry: the same reader,
        raising the same way, leaves ``kanban_worker_tools`` answering False.
        """
        module = importlib.import_module("kanban_guardrail_exit")

        def boom():
            raise RuntimeError("no delegation context")

        fake = types.ModuleType("agent.delegation_context")
        fake.is_delegated_child_context = boom
        agent_pkg = types.ModuleType("agent")
        agent_pkg.delegation_context = fake
        with mock.patch.dict(
            sys.modules,
            {"agent": agent_pkg, "agent.delegation_context": fake},
        ):
            self.assertTrue(module.is_delegated_child(on_unknown=True))
            self.assertFalse(leaked(delegated_child=None, cron_run=False))


class CronRunExclusionTest(unittest.TestCase):
    """A dispatched cron run has no card of its own, so it cannot leak one.

    ``cronjob(action='run')`` executes in-process inside the dispatching worker
    and inherits ``HERMES_KANBAN_TASK`` — cron_run_scope leaves it set on purpose,
    to keep the dispatcher's claim heart-beating through a long audit. That id is
    the caller's card, and the run is barred from terminating it. Charging the
    caller a ``timed_out`` for that would release its claim while it is still
    blocked on the run.
    """

    def test_a_cron_run_is_not_a_leak(self):
        self.assertFalse(leaked(cron_run=True))

    def test_an_explicit_false_still_leaks(self):
        # The caller can overrule the ambient marker; nothing does today, but
        # the parameter is what makes the rest of these tests hermetic.
        self.assertTrue(leaked(cron_run=False))

    def test_it_defaults_to_the_real_cron_run_scope(self):
        from cron_run_scope import cron_run_scope

        self.assertTrue(leaked(cron_run=None))
        with cron_run_scope("fleet-audit"):
            self.assertFalse(leaked(cron_run=None))
        self.assertTrue(leaked(cron_run=None))

    def test_a_forked_run_is_recognised_from_the_environment_alone(self):
        # current_cron_job falls back to the environment, which is the one
        # thing a ContextVar cannot do — cross a fork. Nothing in the image
        # writes the marker there today (cron_run_scope deliberately does not;
        # see its docstring), so this covers a process launched with it already
        # set rather than anything the scope produces.
        import os

        prior = os.environ.get("HERMES_KANBAN_CRON_RUN")
        try:
            os.environ["HERMES_KANBAN_CRON_RUN"] = "fleet-audit"
            self.assertFalse(leaked(cron_run=None))
        finally:
            os.environ.pop("HERMES_KANBAN_CRON_RUN", None)
            if prior is not None:
                os.environ["HERMES_KANBAN_CRON_RUN"] = prior
        self.assertTrue(leaked(cron_run=None))

    def test_an_unreadable_marker_withholds_the_write(self):
        # Same rule as the transcript check above, stated from the other side:
        # this function writes to a live board, so it does nothing it cannot
        # justify — hence in_cron_run(on_unknown=True). kanban_ownership
        # re-imports the reader per call, so replacing the module attribute is
        # enough.
        import cron_run_scope

        def boom(environ=None):
            raise RuntimeError("no")

        original = cron_run_scope.current_cron_job
        cron_run_scope.current_cron_job = boom
        try:
            self.assertFalse(leaked(cron_run=None))
        finally:
            cron_run_scope.current_cron_job = original
        self.assertTrue(leaked(cron_run=None))

    def test_the_nudge_is_deliberately_left_alone(self):
        # The exclusion is scoped to the board write. in_cron_run can only
        # over-report — the env half of the marker is process-wide, so a worker
        # running alongside somebody else's dispatch reads it as its own — and
        # silencing the nudge on that worker would undo the fix. Wasting two
        # turns on a cron run that gets refused is the cheaper error.
        from cron_run_scope import cron_run_scope

        with cron_run_scope("fleet-audit"):
            self.assertIn(
                "do not try again",
                guardrail_halt_nudge(
                    nudge_returning(STOCK_NUDGE),
                    messages=[],
                    attempts=0,
                    decision=Decision(),
                ),
            )


class TaskIsStillRunningTest(unittest.TestCase):
    def test_running_is_running(self):
        self.assertTrue(task_is_still_running(board([("t1", "running")]), "t1"))

    def test_done_and_blocked_are_terminal(self):
        """The board outranks the transcript: compaction can drop a tool call."""
        self.assertFalse(task_is_still_running(board([("t1", "done")]), "t1"))
        self.assertFalse(task_is_still_running(board([("t1", "blocked")]), "t1"))

    def test_a_missing_card_is_not_running(self):
        self.assertFalse(task_is_still_running(board([]), "t1"))

    def test_a_broken_connection_is_not_running(self):
        class Boom:
            def execute(self, *a):
                raise sqlite3.OperationalError("no such table: tasks")

        self.assertFalse(task_is_still_running(Boom(), "t1"))

    def test_a_plain_tuple_row_factory_works(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO tasks (id, status, current_run_id) VALUES ('t1', 'running', 7)")
        self.assertTrue(task_is_still_running(conn, "t1"))
        self.assertTrue(task_is_still_running(conn, "t1", 7))
        self.assertFalse(task_is_still_running(conn, "t1", 6))

    def test_the_workers_own_run_is_running(self):
        self.assertTrue(task_is_still_running(board([("t1", "running", 7)]), "t1", 7))

    def test_a_newer_workers_run_is_not_this_workers(self):
        """The card was blocked, re-dispatched, and is running again for someone else."""
        self.assertFalse(task_is_still_running(board([("t1", "running", 8)]), "t1", 7))
        self.assertFalse(task_is_still_running(board([("t1", "running")]), "t1", 7))

    def test_no_run_id_asks_nothing_about_the_run(self):
        self.assertTrue(task_is_still_running(board([("t1", "running", 8)]), "t1"))


class Recorder:
    """Stands in for ``_record_task_failure``: a charge closes the current run
    with its outcome and error, moves the card off ``running`` and clears its
    run, as the real one does."""

    def __init__(self, writes=True):
        self.calls = []
        self.writes = writes

    def __call__(self, conn, task_id, **kwargs):
        self.calls.append((task_id, kwargs))
        if self.writes:
            conn.execute(
                "UPDATE task_runs SET outcome = ?, error = ? WHERE id = "
                "(SELECT current_run_id FROM tasks WHERE id = ?)",
                (kwargs["outcome"], kwargs["error"][:500], task_id),
            )
            conn.execute(
                "UPDATE tasks SET status = 'ready', current_run_id = NULL WHERE id = ?",
                (task_id,),
            )
        return False


class ClosableConn:
    def __init__(self, conn):
        self._conn = conn
        self.closed = False

    def execute(self, *a, **kw):
        return self._conn.execute(*a, **kw)

    def close(self):
        self.closed = True


class RecordMissingTerminalTest(unittest.TestCase):
    def _record(self, status, reason="guardrail_halt", current_run=None, **kwargs):
        conn = ClosableConn(board([("t1", status, current_run)]))
        rec = Recorder()
        did = record_missing_terminal_call(
            task_id="t1",
            turn_exit_reason=reason,
            connect=lambda: conn,
            record_failure=rec,
            **kwargs,
        )
        return did, rec, conn

    def test_a_running_card_is_charged_a_timed_out_failure(self):
        did, rec, conn = self._record("running")
        self.assertTrue(did)
        self.assertEqual(len(rec.calls), 1)
        task_id, kwargs = rec.calls[0]
        self.assertEqual(task_id, "t1")
        self.assertEqual(kwargs["outcome"], OUTCOME)
        self.assertTrue(kwargs["release_claim"])
        self.assertTrue(kwargs["end_run"])
        self.assertTrue(conn.closed)

    def test_the_exit_reason_is_carried_into_the_error_and_the_payload(self):
        """An unexplained protocol_violation is what this replaces."""
        did, rec, _ = self._record("running", reason="empty_response_exhausted")
        _, kwargs = rec.calls[0]
        self.assertIn("empty_response_exhausted", kwargs["error"])
        self.assertEqual(
            kwargs["event_payload_extra"],
            {
                "turn_exit_reason": "empty_response_exhausted",
                "detector": DETECTOR,
            },
        )

    def test_a_card_a_terminal_tool_already_moved_is_left_alone(self):
        for status in ("done", "blocked", "ready", "todo"):
            did, rec, conn = self._record(status)
            self.assertFalse(did, status)
            self.assertEqual(rec.calls, [], status)
            self.assertTrue(conn.closed, status)

    def test_the_connection_is_closed_even_when_recording_raises(self):
        conn = ClosableConn(board([("t1", "running")]))

        def boom(*a, **kw):
            raise RuntimeError("db locked")

        with self.assertRaises(RuntimeError):
            record_missing_terminal_call(
                task_id="t1",
                turn_exit_reason="guardrail_halt",
                connect=lambda: conn,
                record_failure=boom,
            )
        self.assertTrue(conn.closed)

    def test_the_error_text_names_the_contract_that_was_broken(self):
        text = missing_terminal_error("guardrail_halt")
        self.assertIn("terminal kanban call", text)
        self.assertIn("guardrail_halt", text)

    def test_a_worker_whose_run_already_ended_charges_nobody(self):
        """t_46c49c08: a worker blocked, kept going, and ended in text after the
        card was running again under the next worker's run."""
        did, rec, conn = self._record(
            "running", reason=TEXT_EXIT, current_run=204, run_id=197
        )
        self.assertFalse(did)
        self.assertEqual(rec.calls, [])
        self.assertTrue(conn.closed)

    def test_the_workers_own_run_is_still_charged(self):
        did, rec, _ = self._record("running", reason=TEXT_EXIT, current_run=197, run_id=197)
        self.assertTrue(did)
        self.assertEqual(rec.calls[0][1]["outcome"], OUTCOME)

    def test_the_charge_carries_the_run_into_the_write(self):
        """The read is not enough on its own: the card can change hands before
        record_failure opens its transaction, so the run travels with it."""
        _, rec, _ = self._record("running", reason=TEXT_EXIT, current_run=197, run_id=197)
        self.assertEqual(rec.calls[0][1]["expected_run_id"], 197)
        _, rec, _ = self._record("running", reason=TEXT_EXIT)
        self.assertIsNone(rec.calls[0][1]["expected_run_id"])

    def test_a_charge_refused_inside_the_write_is_not_reported_as_recorded(self):
        """The card changed hands between the read and the write: the patched
        _record_task_failure writes nothing, and this must not say it did."""
        conn = ClosableConn(board([("t1", "running", 197)]))
        did = record_missing_terminal_call(
            task_id="t1",
            turn_exit_reason=TEXT_EXIT,
            connect=lambda: conn,
            record_failure=Recorder(writes=False),
            run_id=197,
        )
        self.assertFalse(did)

    def test_a_refused_charge_is_not_recorded_when_the_new_worker_then_closes_the_card(self):
        """The card changed hands, the write was refused, and the new worker
        completed the card before the read-back: the card is not running, but
        this worker's run was not closed by this charge."""

        def refuse_then_new_worker_completes(conn, task_id, **kwargs):
            conn.execute("UPDATE tasks SET status = 'done', current_run_id = NULL WHERE id = ?", (task_id,))
            return False

        conn = ClosableConn(board([("t1", "running", 197)]))
        did = record_missing_terminal_call(
            task_id="t1",
            turn_exit_reason=TEXT_EXIT,
            connect=lambda: conn,
            record_failure=refuse_then_new_worker_completes,
            run_id=197,
        )
        self.assertFalse(did)

    def test_a_charge_that_trips_the_breaker_is_recorded(self):
        """The trip path closes the run gave_up, not timed_out."""

        def trip(conn, task_id, **kwargs):
            conn.execute(
                "UPDATE task_runs SET outcome = 'gave_up', error = ? WHERE id = 197",
                (kwargs["error"][:500],),
            )
            conn.execute("UPDATE tasks SET status = 'blocked', current_run_id = NULL WHERE id = ?", (task_id,))
            return True

        conn = ClosableConn(board([("t1", "running", 197)]))
        self.assertTrue(
            record_missing_terminal_call(
                task_id="t1", turn_exit_reason=TEXT_EXIT, connect=lambda: conn,
                record_failure=trip, run_id=197,
            )
        )

    def test_the_nudge_count_reaches_the_error(self):
        _, rec, _ = self._record("running", reason=TEXT_EXIT, stop_nudges=1)
        self.assertIn("kanban nudges sent: 1", rec.calls[0][1]["error"])


TEXT_EXIT = "text_response(finish_reason=stop)"


class MissingTerminalErrorTest(unittest.TestCase):
    def test_a_text_reply_says_so_first(self):
        text = missing_terminal_error(TEXT_EXIT, 2)
        self.assertTrue(text.startswith("model replied in text"), text)
        self.assertIn("terminal kanban call", text)
        self.assertIn(f"turn_exit_reason={TEXT_EXIT}", text)
        self.assertIn("kanban nudges sent: 2", text)
        self.assertIn("reply was not saved as its result", text)

    def test_the_operator_reads_what_happened_within_the_cli_cut(self):
        """`hermes kanban show` prints the first 160 characters of a run error."""
        head = missing_terminal_error(TEXT_EXIT, 2)[:160]
        self.assertIn("replied in text", head)
        self.assertIn("kanban nudges sent: 2", head)

    def test_the_text_describes_and_does_not_instruct(self):
        """The retry worker reads this; an instruction in it would be a prompt
        change, which needs its own eval case."""
        self.assertTrue(
            missing_terminal_error(TEXT_EXIT, 2).endswith("was not saved as its result.")
        )
        for reason in (TEXT_EXIT, "guardrail_halt", RETRIES_EXHAUSTED_EXIT_REASON,
                       "partial_stream_recovery", "fallback_prior_turn_content",
                       "empty_response_exhausted", "local_processing_error",
                       "error_near_max_iterations"):
            self.assertNotIn("kanban_complete", missing_terminal_error(reason, 2), reason)

    def test_other_exits_keep_the_generic_lead(self):
        text = missing_terminal_error("guardrail_halt", 0)
        self.assertTrue(text.startswith("worker ended without a terminal kanban call"))
        self.assertNotIn("replied in text", text)

    def test_an_unknown_count_is_left_out_rather_than_guessed(self):
        self.assertNotIn("nudges", missing_terminal_error(TEXT_EXIT))

    def test_the_text_avoids_the_phrases_upstream_parses(self):
        """"protocol violation" feeds upstream's clean-exit streak; auth/quota words
        park the card as a respawn blocker (verified against the real regex in the image)."""
        for reason in (TEXT_EXIT, "guardrail_halt"):
            text = missing_terminal_error(reason, 2).lower()
            self.assertNotIn("protocol violation", text)
            for word in ("auth", "quota", "429", "403", "forbidden", "permission"):
                self.assertNotIn(word, text)


STORM_ERROR = (
    "Error code: 429 - {'error': {'message': 'litellm.RateLimitError: "
    'VertexAIException - {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", '
    '"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", '
    "\"retryDelay\": \"54s\"}]}}', 'type': None, 'code': '429'}}"
)

STORM_FAILURE = ("rate_limit", STORM_ERROR)


class Blocker:
    """Stands in for ``hermes_cli.kanban_db.block_task``."""

    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, conn, task_id, **kwargs):
        self.calls.append((task_id, kwargs))
        return self.ok


class RateLimitPredicateTest(unittest.TestCase):
    def test_the_storm_exit_is_a_rate_limit_exhaustion(self):
        self.assertTrue(
            is_rate_limit_exhaustion(RETRIES_EXHAUSTED_EXIT_REASON, STORM_FAILURE)
        )

    def test_the_other_leaking_exits_are_not(self):
        for reason in (
            "guardrail_halt",
            "partial_stream_recovery",
            "empty_response_exhausted",
            "local_processing_error",
        ):
            self.assertFalse(is_rate_limit_exhaustion(reason, STORM_FAILURE), reason)

    def test_a_retries_exhaustion_on_something_else_keeps_timed_out(self):
        for failure in (
            ("context_overflow", "too long"),
            ("server_error", "500"),
            ("billing", "credits exhausted"),
            None,
            ("rate_limit",),
            "rate_limit",
        ):
            self.assertFalse(
                is_rate_limit_exhaustion(RETRIES_EXHAUSTED_EXIT_REASON, failure),
                repr(failure),
            )

    def test_the_reason_opens_with_the_prefix_and_carries_the_text(self):
        reason = rate_limit_block_reason("rate_limit", STORM_ERROR)
        self.assertTrue(reason.startswith(RATE_LIMIT_REASON_PREFIX))
        self.assertIn("failure_reason=rate_limit", reason)
        self.assertIn("RESOURCE_EXHAUSTED", reason)
        self.assertIn('"retryDelay": "54s"', reason)

    def test_the_reason_is_bounded_and_single_line(self):
        reason = rate_limit_block_reason("rate_limit", "x\n" * 5000)
        self.assertNotIn("\n", reason)
        self.assertLessEqual(
            len(reason), BLOCK_REASON_MAX_CHARS + len(RATE_LIMIT_REASON_PREFIX) + 40
        )

    def test_missing_text_is_said_rather_than_left_blank(self):
        reason = rate_limit_block_reason("rate_limit", None)
        self.assertIn("no provider error text", reason)

    def test_the_run_id_is_read_from_the_dispatchers_environment(self):
        self.assertEqual(worker_run_id({"HERMES_KANBAN_RUN_ID": "42"}), 42)
        self.assertIsNone(worker_run_id({}))
        self.assertIsNone(worker_run_id({"HERMES_KANBAN_RUN_ID": ""}))
        self.assertIsNone(worker_run_id({"HERMES_KANBAN_RUN_ID": "abc"}))


def blockable(**overrides):
    kwargs = dict(
        task_id="t_storm",
        failure_reason="rate_limit",
        goal_mode=False,
        cron_run=False,
        delegated_child=False,
    )
    kwargs.update(overrides)
    return should_block_rate_limited(**kwargs)


class ShouldBlockRateLimitedTest(unittest.TestCase):
    def test_the_storm_shape_is_blockable(self):
        self.assertTrue(blockable())

    def test_a_non_worker_is_never_touched(self):
        self.assertFalse(blockable(task_id=None))
        self.assertFalse(blockable(task_id=""))

    def test_only_a_rate_limit_qualifies(self):
        """billing keeps the stock exit-75 path: a credit wall does not clear."""
        for reason in ("billing", "context_overflow", "server_error", None, ""):
            self.assertFalse(blockable(failure_reason=reason), repr(reason))

    def test_the_backstops_exclusions_apply(self):
        self.assertFalse(blockable(goal_mode=True))
        self.assertFalse(blockable(cron_run=True))
        self.assertFalse(blockable(delegated_child=True))

    def test_goal_mode_defaults_to_the_environment(self):
        import os

        prior = os.environ.get("HERMES_KANBAN_GOAL_MODE")
        try:
            os.environ["HERMES_KANBAN_GOAL_MODE"] = "1"
            self.assertFalse(blockable(goal_mode=None))
            del os.environ["HERMES_KANBAN_GOAL_MODE"]
            self.assertTrue(blockable(goal_mode=None))
        finally:
            os.environ.pop("HERMES_KANBAN_GOAL_MODE", None)
            if prior is not None:
                os.environ["HERMES_KANBAN_GOAL_MODE"] = prior

    def test_the_cron_and_delegation_defaults_are_the_real_readers(self):
        from cron_run_scope import cron_run_scope

        self.assertTrue(blockable(cron_run=None, delegated_child=None))
        with cron_run_scope("fleet-audit"):
            self.assertFalse(blockable(cron_run=None, delegated_child=None))
        self.assertTrue(blockable(cron_run=None, delegated_child=None))


class RecordRateLimitBlockTest(unittest.TestCase):
    def _block(self, status, run_id=7, ok=True):
        conn = ClosableConn(board([("t_storm", status)]))
        blocker = Blocker(ok=ok)
        did = record_rate_limit_block(
            task_id="t_storm",
            failure_reason="rate_limit",
            error_text=STORM_ERROR,
            connect=lambda: conn,
            block_task=blocker,
            run_id=run_id,
        )
        return did, blocker, conn

    def test_a_running_card_is_blocked_transient_with_the_provider_text(self):
        did, blocker, conn = self._block("running")
        self.assertTrue(did)
        self.assertEqual(len(blocker.calls), 1)
        task_id, kwargs = blocker.calls[0]
        self.assertEqual(task_id, "t_storm")
        self.assertEqual(kwargs["kind"], RATE_LIMIT_BLOCK_KIND)
        self.assertEqual(kwargs["expected_run_id"], 7)
        self.assertIn("RESOURCE_EXHAUSTED", kwargs["reason"])
        self.assertTrue(kwargs["reason"].startswith(RATE_LIMIT_REASON_PREFIX))
        self.assertTrue(conn.closed)

    def test_a_card_a_terminal_tool_already_moved_is_left_alone(self):
        for status in ("done", "blocked", "ready", "todo"):
            did, blocker, conn = self._block(status)
            self.assertFalse(did, status)
            self.assertEqual(blocker.calls, [], status)
            self.assertTrue(conn.closed, status)

    def test_a_refused_block_is_reported_as_not_done(self):
        """block_task returns False when the run moved under its transaction."""
        did, blocker, _ = self._block("running", ok=False)
        self.assertFalse(did)
        self.assertEqual(len(blocker.calls), 1)

    def test_no_run_id_means_no_run_pin(self):
        _, blocker, _ = self._block("running", run_id=None)
        self.assertIsNone(blocker.calls[0][1]["expected_run_id"])

    def test_the_connection_is_closed_even_when_blocking_raises(self):
        conn = ClosableConn(board([("t_storm", "running")]))

        def boom(*a, **kw):
            raise RuntimeError("db locked")

        with self.assertRaises(RuntimeError):
            record_rate_limit_block(
                task_id="t_storm",
                failure_reason="rate_limit",
                error_text=STORM_ERROR,
                connect=lambda: conn,
                block_task=boom,
            )
        self.assertTrue(conn.closed)


class FinalizerRateLimitBranchTest(unittest.TestCase):
    """The finalize_turn site: retries exhausted with no response after a 429."""

    def _record(self, reason, last_api_failure, block_task=None):
        conn = ClosableConn(board([("t_storm", "running", 7)]))
        rec = Recorder()
        did = record_missing_terminal_call(
            task_id="t_storm",
            turn_exit_reason=reason,
            connect=lambda: conn,
            record_failure=rec,
            block_task=block_task,
            last_api_failure=last_api_failure,
            run_id=7,
        )
        return did, rec

    def test_a_429_exhaustion_blocks_instead_of_charging_timed_out(self):
        blocker = Blocker()
        did, rec = self._record(
            RETRIES_EXHAUSTED_EXIT_REASON, STORM_FAILURE, block_task=blocker
        )
        self.assertTrue(did)
        self.assertEqual(rec.calls, [])
        self.assertEqual(len(blocker.calls), 1)
        _, kwargs = blocker.calls[0]
        self.assertEqual(kwargs["kind"], RATE_LIMIT_BLOCK_KIND)
        self.assertEqual(kwargs["expected_run_id"], 7)
        self.assertIn("RESOURCE_EXHAUSTED", kwargs["reason"])

    def test_a_non_429_exhaustion_keeps_timed_out(self):
        blocker = Blocker()
        did, rec = self._record(
            RETRIES_EXHAUSTED_EXIT_REASON,
            ("context_overflow", "too long"),
            block_task=blocker,
        )
        self.assertTrue(did)
        self.assertEqual(blocker.calls, [])
        self.assertEqual(rec.calls[0][1]["outcome"], OUTCOME)

    def test_the_other_exits_keep_timed_out_whatever_was_stashed(self):
        blocker = Blocker()
        did, rec = self._record("guardrail_halt", STORM_FAILURE, block_task=blocker)
        self.assertTrue(did)
        self.assertEqual(blocker.calls, [])
        self.assertEqual(rec.calls[0][1]["outcome"], OUTCOME)

    def test_without_block_task_the_old_contract_holds(self):
        """A caller that does not inject block_task gets the timed_out path."""
        did, rec = self._record(RETRIES_EXHAUSTED_EXIT_REASON, STORM_FAILURE)
        self.assertTrue(did)
        self.assertEqual(rec.calls[0][1]["outcome"], OUTCOME)


class BlockRateLimitedWorkerTest(unittest.TestCase):
    """The cli.py site: the failed result run_conversation returns on a 429."""

    ENV = {"HERMES_KANBAN_TASK": "t_storm", "HERMES_KANBAN_RUN_ID": "7"}

    def _run(self, result, status="running", environ=None, **overrides):
        conn = ClosableConn(board([("t_storm", status)]))
        blocker = Blocker()
        kwargs = dict(
            connect=lambda: conn,
            block_task=blocker,
            environ=self.ENV if environ is None else environ,
            cron_run=False,
            delegated_child=False,
        )
        kwargs.update(overrides)
        return block_rate_limited_worker(result, **kwargs), blocker

    def test_the_storm_result_blocks_the_card(self):
        did, blocker = self._run(
            {"failed": True, "failure_reason": "rate_limit", "error": STORM_ERROR}
        )
        self.assertTrue(did)
        task_id, kwargs = blocker.calls[0]
        self.assertEqual(task_id, "t_storm")
        self.assertEqual(kwargs["kind"], RATE_LIMIT_BLOCK_KIND)
        self.assertEqual(kwargs["expected_run_id"], 7)
        self.assertIn("RESOURCE_EXHAUSTED", kwargs["reason"])

    def test_a_result_that_did_not_fail_is_not_this_sites_business(self):
        for result in (
            {"failed": False, "failure_reason": "rate_limit"},
            {"completed": True},
            None,
            "not a dict",
        ):
            did, blocker = self._run(result)
            self.assertFalse(did, repr(result))
            self.assertEqual(blocker.calls, [], repr(result))

    def test_billing_and_real_failures_keep_the_stock_exit(self):
        for reason in ("billing", "server_error", "context_overflow", None):
            did, blocker = self._run({"failed": True, "failure_reason": reason})
            self.assertFalse(did, repr(reason))
            self.assertEqual(blocker.calls, [], repr(reason))

    def test_a_non_worker_process_is_untouched(self):
        did, blocker = self._run(
            {"failed": True, "failure_reason": "rate_limit"}, environ={}
        )
        self.assertFalse(did)
        self.assertEqual(blocker.calls, [])

    def test_goal_mode_is_read_from_the_environment_given(self):
        env = dict(self.ENV, HERMES_KANBAN_GOAL_MODE="1")
        did, blocker = self._run(
            {"failed": True, "failure_reason": "rate_limit"}, environ=env
        )
        self.assertFalse(did)
        self.assertEqual(blocker.calls, [])

    def test_a_card_already_moved_is_left_alone(self):
        did, blocker = self._run(
            {"failed": True, "failure_reason": "rate_limit"}, status="blocked"
        )
        self.assertFalse(did)
        self.assertEqual(blocker.calls, [])

    def test_missing_error_text_still_blocks_with_a_legible_reason(self):
        did, blocker = self._run({"failed": True, "failure_reason": "rate_limit"})
        self.assertTrue(did)
        self.assertIn("no provider error text", blocker.calls[0][1]["reason"])


# The failed chat-path turn (t_80ff98c9 on ka-next-4, 2026-10-13): a 401 the
# loop gave up on, returned as failed=True with failure_reason="auth", and a
# worker that exited 0. Reached through the module object rather than imported
# by name, so the classes below fail one by one, not as an import error, on a
# tree without the fix.
kge = importlib.import_module("kanban_guardrail_exit")

AUTH_ERROR = (
    "HTTP 401: litellm.AuthenticationError: Vertex_aiException - "
    '{"error": {"code": 401, "message": "Rejected by RpcSecurityPolicy: mint '
    'used too late"}}'
)
AUTH_RESULT = {
    "final_response": AUTH_ERROR,
    "failed": True,
    "completed": False,
    "error": AUTH_ERROR,
    "failure_reason": "auth",
    "failure_retryable": False,
}
WORKER_ENV = {
    "HERMES_KANBAN_TASK": "t_80ff98c9",
    "HERMES_KANBAN_RUN_ID": "28",
    "HERMES_PROFILE": "platform",
}


def exit_code(result, environ=None, **overrides):
    kwargs = dict(environ=WORKER_ENV if environ is None else environ, cron_run=False, delegated_child=False)
    kwargs.update(overrides)
    return kge.failed_turn_exit_code(result, **kwargs)


class FailedTurnExitCodeTest(unittest.TestCase):
    """The chat path exits the way _run_quiet_single_query does, billing aside."""

    def test_the_incident_result_exits_1(self):
        self.assertEqual(exit_code(AUTH_RESULT), 1)

    def test_a_rate_limit_mirrors_the_quiet_paths_75(self):
        self.assertEqual(exit_code({"failed": True, "failure_reason": "rate_limit"}), 75)

    def test_billing_exits_1_not_75(self):
        """75 respawns the card every cooldown with no limit; a credit wall does not clear."""
        self.assertEqual(exit_code({"failed": True, "failure_reason": "billing"}), 1)

    def test_every_other_failed_result_exits_1(self):
        for reason in ("server_error", "content_policy_blocked", "format_error", None):
            self.assertEqual(exit_code({"failed": True, "failure_reason": reason}), 1, repr(reason))

    def test_a_result_that_did_not_fail_keeps_its_exit(self):
        for result in ({"completed": True}, {"failed": False}, None, "text"):
            self.assertIsNone(exit_code(result), repr(result))

    def test_a_non_worker_keeps_its_exit(self):
        self.assertIsNone(exit_code(AUTH_RESULT, environ={}))

    def test_the_board_writes_exclusions_apply(self):
        self.assertIsNone(exit_code(AUTH_RESULT, delegated_child=True))
        self.assertIsNone(exit_code(AUTH_RESULT, cron_run=True))
        self.assertIsNone(exit_code(AUTH_RESULT, environ=dict(WORKER_ENV, HERMES_KANBAN_GOAL_MODE="1")))


class FailedTurnCommentTest(unittest.TestCase):
    def _comment(self, **over):
        kwargs = dict(run_id=28, failure_reason="auth", error_text=AUTH_ERROR, exit_code=1)
        kwargs.update(over)
        return kge.failed_turn_comment(**kwargs)

    def test_it_names_the_run_the_reason_the_exit_and_the_error(self):
        body = self._comment()
        self.assertIn("Run 28 ", body)
        self.assertIn("failure_reason=auth", body)
        self.assertIn("exited with code 1", body)
        self.assertIn("mint used too late", body)

    def test_a_result_without_a_reason_says_so(self):
        self.assertIn("failure_reason=unclassified", self._comment(failure_reason=None))

    def test_the_error_is_bounded_and_single_line(self):
        body = self._comment(error_text="x\n" * 5000)
        self.assertNotIn("\n", body)
        self.assertLess(len(body), kge.FAILED_TURN_COMMENT_MAX_CHARS + 300)

    def test_missing_error_text_is_said_rather_than_left_blank(self):
        self.assertIn("no provider error text", self._comment(error_text=None))


class CommentRecorder:
    def __init__(self, raises=False):
        self.calls = []
        self.raises = raises

    def __call__(self, conn, task_id, author, body):
        if self.raises:
            raise sqlite3.OperationalError("database is locked")
        self.calls.append((task_id, author, body))
        return 1


# A copy of upstream's ``_RESPAWN_BLOCKER_RE`` (hermes_cli/kanban_db_dispatch.py,
# v2026.9.14). A copy drifts, so the build gate checks the charged text against
# the pinned tree's own pattern; this is the early warning on a host.
RESPAWN_BLOCKER_COPY = re.compile(
    r"\b(quota|rate[\s_\-]?limit|429|403|auth\w*|"
    r"unauthorized|forbidden|billing|subscription|"
    r"access[\s_]denied|permission[\s_]denied|"
    r"invalid[\s_]api[\s_]key)\b",
    re.IGNORECASE,
)


class FailedTurnErrorTextTest(unittest.TestCase):
    def test_the_charged_text_is_not_a_respawn_blocker(self):
        """A match parks the card in ready for good (check_respawn_guard)."""
        self.assertIsNone(RESPAWN_BLOCKER_COPY.search(kge.FAILED_TURN_ERROR))

    def test_the_no_turn_error_text_is_not_a_respawn_blocker(self):
        """No-turn error text must not match _RESPAWN_BLOCKER_RE either."""
        self.assertIsNone(RESPAWN_BLOCKER_COPY.search(kge.NO_TURN_ERROR))

    def test_the_copy_does_match_the_incident_text(self):
        """Proves the copy is live: the provider text the charge must not carry."""
        self.assertIsNotNone(RESPAWN_BLOCKER_COPY.search(AUTH_ERROR))

    def test_the_charged_text_does_not_promise_a_comment(self):
        """The comment is written after the charge and can fail on its own."""
        self.assertIn("any comment", kge.FAILED_TURN_ERROR)

    def test_the_charged_text_does_not_count_as_a_protocol_violation(self):
        self.assertNotIn("protocol violation", kge.FAILED_TURN_ERROR)

    def test_the_no_turn_error_text_does_not_count_as_a_protocol_violation(self):
        self.assertNotIn("protocol violation", kge.NO_TURN_ERROR)

    def test_the_charged_text_fits_what_the_board_keeps(self):
        self.assertLessEqual(len(kge.FAILED_TURN_ERROR), kge.RECORDED_ERROR_MAX_CHARS)

    def test_the_no_turn_error_text_fits_what_the_board_keeps(self):
        self.assertLessEqual(len(kge.NO_TURN_ERROR), kge.RECORDED_ERROR_MAX_CHARS)


class RecordFailedTurnTest(unittest.TestCase):
    def _record(self, rows, run_id=28, comments=None, record=None):
        conn = ClosableConn(board(rows))
        com = comments or CommentRecorder()
        rec = record or Recorder()
        did = kge.record_failed_turn(
            task_id="t_80ff98c9", run_id=run_id, comment="the reason", author="platform",
            failure_reason="auth", failure_retryable=False,
            connect=lambda: conn, add_comment=com, record_failure=rec,
        )
        return did, com, rec, conn

    def test_a_card_running_on_this_run_is_commented_then_charged(self):
        did, com, rec, conn = self._record([("t_80ff98c9", "running", 28)])
        self.assertTrue(did)
        self.assertEqual(com.calls, [("t_80ff98c9", "platform", "the reason")])
        task_id, kwargs = rec.calls[0]
        self.assertEqual(task_id, "t_80ff98c9")
        self.assertEqual(kwargs["outcome"], kge.FAILED_TURN_OUTCOME)
        self.assertEqual(kwargs["error"], kge.FAILED_TURN_ERROR)
        self.assertTrue(kwargs["release_claim"] and kwargs["end_run"])
        self.assertEqual(kwargs["expected_run_id"], 28)
        self.assertEqual(kwargs["event_payload_extra"]["failure_reason"], "auth")
        self.assertTrue(conn.closed)

    def test_record_no_turn_charges_card_and_adds_comment(self):
        conn = ClosableConn(board([("t_80ff98c9", "running", 28)]))
        com = CommentRecorder()
        rec = Recorder()
        did = kge.record_no_turn(
            task_id="t_80ff98c9",
            run_id=28,
            comment="no turn ran",
            author="platform",
            connect=lambda: conn,
            add_comment=com,
            record_failure=rec,
        )
        self.assertTrue(did)
        self.assertEqual(com.calls, [("t_80ff98c9", "platform", "no turn ran")])
        task_id, kwargs = rec.calls[0]
        self.assertEqual(task_id, "t_80ff98c9")
        self.assertEqual(kwargs["outcome"], kge.NO_TURN_OUTCOME)
        self.assertEqual(kwargs["error"], kge.NO_TURN_ERROR)
        self.assertEqual(kwargs["expected_run_id"], 28)
        self.assertEqual(kwargs["event_payload_extra"]["failure_reason"], kge.NO_TURN_FAILURE_REASON)
        self.assertTrue(conn.closed)

    def test_record_no_turn_with_no_run_id_charges_nothing(self):
        conn = ClosableConn(board([("t_80ff98c9", "running", 28)]))
        com = CommentRecorder()
        rec = Recorder()
        did = kge.record_no_turn(
            task_id="t_80ff98c9",
            run_id=None,
            comment="no turn ran",
            author="platform",
            connect=lambda: conn,
            add_comment=com,
            record_failure=rec,
        )
        self.assertFalse(did)
        self.assertEqual(len(rec.calls), 0)
        self.assertEqual(len(com.calls), 0)

    def test_no_turn_comment_formats_run_and_exit_code(self):
        comment = kge.no_turn_comment(run_id=28, exit_code=1)
        self.assertIn("Run 28 ended before any turn ran", comment)
        self.assertIn("exited with code 1", comment)

    def test_no_turn_comment_names_the_init_error_not_credentials(self):
        error = ValueError(
            "Model model-default has a context window of 32,768\ntokens, which is below "
            "the minimum 64,000 required by Hermes Agent."
        )
        comment = kge.no_turn_comment(run_id=28, exit_code=1, init_error=error, redact=lambda t: t)
        self.assertIn("Run 28 ended before any turn ran: the agent failed to initialize: Model model-default", comment)
        self.assertIn("32,768 tokens, which is below the minimum 64,000", comment)
        self.assertNotIn("credentials", comment)
        self.assertIn("exited with code 1", comment)

    def test_no_turn_comment_redacts_a_secret_in_the_init_error(self):
        """The default redactor is upstream's, forced on; a stand-in that masks
        the key proves the comment takes the redacted text, never the raw one."""
        key = "sk-ant-api03-" + "A" * 40
        token = "ghp_" + "b" * 36
        error = RuntimeError(f"auth failed with api_key={key} and token {token}")

        def redact(text):
            return text.replace(key, "sk-ant...AAAA").replace(token, "ghp_...bbbb")

        comment = kge.no_turn_comment(run_id=3, exit_code=1, init_error=error, redact=redact)
        self.assertNotIn(key, comment)
        self.assertNotIn(token, comment)
        self.assertIn("sk-ant...AAAA", comment)

    def test_no_turn_comment_drops_the_reason_when_redaction_fails(self):
        def broken(text):
            raise ImportError("agent.redact")

        error = RuntimeError("token ghp_" + "c" * 36)
        comment = kge.no_turn_comment(run_id=3, exit_code=1, init_error=error, redact=broken)
        self.assertNotIn("ghp_", comment)
        self.assertEqual(comment, kge.no_turn_comment(run_id=3, exit_code=1))

    def test_no_turn_comment_clips_a_long_init_error(self):
        error = RuntimeError("x" * (kge.INIT_ERROR_MAX_CHARS * 3))
        reason = kge.init_error_text(error, redact=lambda t: t)
        self.assertEqual(len(reason), kge.INIT_ERROR_MAX_CHARS)
        self.assertTrue(reason.endswith(kge.INIT_ERROR_ELLIPSIS))

    def test_no_turn_comment_without_an_init_error_keeps_the_generic_text(self):
        for error in (None, RuntimeError(""), RuntimeError("  \n ")):
            self.assertEqual(
                kge.no_turn_comment(run_id=5, exit_code=1, init_error=error, redact=lambda t: t),
                kge.no_turn_comment(run_id=5, exit_code=1),
            )

    def test_close_no_turn_chat_comments_the_init_error(self):
        conn = ClosableConn(board([("t_80ff98c9", "running", 28)]))
        com, rec = CommentRecorder(), Recorder()
        code = kge.close_no_turn_chat(
            connect=lambda: conn,
            add_comment=com,
            record_failure=rec,
            environ={"HERMES_KANBAN_TASK": "t_80ff98c9", "HERMES_KANBAN_RUN_ID": "28"},
            goal_mode=False,
            cron_run=False,
            delegated_child=False,
            init_error=ValueError("context window of 32,768 tokens"),
            redact=lambda t: t,
        )
        self.assertEqual(code, kge.NO_TURN_EXIT_CODE)
        self.assertIn("context window of 32,768 tokens", com.calls[0][2])

    def test_close_no_turn_chat_non_kanban_returns_none(self):
        code = kge.close_no_turn_chat(environ={"HERMES_KANBAN_TASK": ""})
        self.assertIsNone(code)

    def test_close_no_turn_chat_goal_or_cron_returns_none(self):
        self.assertIsNone(kge.close_no_turn_chat(environ={"HERMES_KANBAN_TASK": "t_1"}, goal_mode=True))
        self.assertIsNone(kge.close_no_turn_chat(environ={"HERMES_KANBAN_TASK": "t_1"}, cron_run=True))
        self.assertIsNone(kge.close_no_turn_chat(environ={"HERMES_KANBAN_TASK": "t_1"}, delegated_child=True))

    def test_the_comment_is_written_after_the_charge_lands(self):
        """The comment says the run counted; it must not precede the charge."""
        order = []

        class OrderedComments(CommentRecorder):
            def __call__(self, *a):
                order.append("comment")
                return super().__call__(*a)

        class OrderedCharges(Recorder):
            def __call__(self, *a, **k):
                order.append("charge")
                return super().__call__(*a, **k)

        self._record([("t_80ff98c9", "running", 28)], comments=OrderedComments(), record=OrderedCharges())
        self.assertEqual(order, ["charge", "comment"])

    def test_a_card_that_changed_hands_is_left_alone(self):
        did, com, rec, _ = self._record([("t_80ff98c9", "running", 29)])
        self.assertFalse(did)
        self.assertEqual((com.calls, rec.calls), ([], []))

    def test_a_card_no_longer_running_is_left_alone(self):
        did, com, rec, _ = self._record([("t_80ff98c9", "done", 28)])
        self.assertFalse(did)
        self.assertEqual((com.calls, rec.calls), ([], []))

    def test_a_failed_comment_leaves_the_charge_standing(self):
        """The charge is what hands the card back with the failure counted,
        which is why FAILED_TURN_ERROR does not promise a comment."""
        did, _, rec, _ = self._record([("t_80ff98c9", "running", 28)], comments=CommentRecorder(raises=True))
        self.assertTrue(did)
        self.assertEqual(len(rec.calls), 1)

    def test_a_charge_refused_inside_its_transaction_leaves_no_comment(self):
        """The run id moved between the read and the charge: the card is a
        newer run's, and a comment saying this run counted would be false."""
        did, com, rec, _ = self._record([("t_80ff98c9", "running", 28)], record=Recorder(writes=False))
        self.assertFalse(did)
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(com.calls, [])


class CloseFailedChatTurnTest(unittest.TestCase):
    """The chat-render site: comment, charge, exit code."""

    def _close(self, result, rows=(("t_80ff98c9", "running", 28),), recorder=None, record=None, **over):
        conn = ClosableConn(board(list(rows)))
        com = recorder or CommentRecorder()
        rec = record or Recorder()
        kwargs = dict(
            connect=lambda: conn, add_comment=com, record_failure=rec, environ=WORKER_ENV,
            cron_run=False, delegated_child=False,
        )
        kwargs.update(over)
        return kge.close_failed_chat_turn(result, **kwargs), com, rec

    def test_the_incident_is_charged_with_the_reason_in_a_comment_and_exits_1(self):
        code, com, rec = self._close(AUTH_RESULT)
        self.assertEqual(code, 1)
        task_id, author, body = com.calls[0]
        self.assertEqual((task_id, author), ("t_80ff98c9", "platform"))
        self.assertIn("failure_reason=auth", body)
        self.assertIn("AuthenticationError", body)
        self.assertEqual(rec.calls[0][1]["error"], kge.FAILED_TURN_ERROR)

    def test_a_worker_with_no_run_id_charges_nothing_and_leaves_the_run_alone(self):
        # Round 3 of review: with no run id the charge could not tell this
        # worker's run from another's, and would book another worker's
        # running card as crashed and release its claim.
        no_run = {k: v for k, v in WORKER_ENV.items() if k != "HERMES_KANBAN_RUN_ID"}
        for env in (no_run, dict(WORKER_ENV, HERMES_KANBAN_RUN_ID="not-a-number")):
            with self.subTest(run_id=env.get("HERMES_KANBAN_RUN_ID")):
                connected = []
                code, com, rec = self._close(
                    AUTH_RESULT, environ=env,
                    rows=(("t_80ff98c9", "running", 61),),  # another worker's run
                    connect=lambda: connected.append(True),
                )
                self.assertEqual(code, 1, "the exit still falls back to the reaper")
                self.assertEqual((com.calls, rec.calls, connected), ([], [], []))

    def test_billing_is_charged_and_exits_1(self):
        code, _, rec = self._close({"failed": True, "failure_reason": "billing", "error": "402"})
        self.assertEqual(code, 1)
        self.assertEqual(len(rec.calls), 1)

    def test_a_rate_limit_exits_75_and_writes_nothing(self):
        code, com, rec = self._close({"failed": True, "failure_reason": "rate_limit", "error": "429"})
        self.assertEqual(code, 75)
        self.assertEqual((com.calls, rec.calls), ([], []))

    def test_a_charge_that_raises_still_exits_nonzero(self):
        """Then the reaper counts the exit, as it would without this patch."""
        class Boom(Recorder):
            def __call__(self, *a, **k):
                raise sqlite3.OperationalError("database is locked")

        code, _, _ = self._close(AUTH_RESULT, record=Boom())
        self.assertEqual(code, 1)

    def test_a_card_that_changed_hands_still_exits_nonzero_but_is_not_touched(self):
        code, com, rec = self._close(AUTH_RESULT, rows=(("t_80ff98c9", "running", 29),))
        self.assertEqual(code, 1)
        self.assertEqual((com.calls, rec.calls), ([], []))

    def test_a_charge_that_did_not_land_is_logged_with_the_task_and_run(self):
        with self.assertLogs(kge.logger, level="INFO") as logs:
            self._close(AUTH_RESULT, rows=(("t_80ff98c9", "running", 29),))
        self.assertTrue(
            any("t_80ff98c9" in line and "run 28" in line and "not confirmed" in line for line in logs.output),
            logs.output,
        )

    def test_a_charge_that_landed_logs_nothing_at_info(self):
        with mock.patch.object(kge.logger, "info") as info:
            self._close(AUTH_RESULT)
        info.assert_not_called()

    def test_a_non_worker_is_untouched(self):
        code, com, rec = self._close(AUTH_RESULT, environ={})
        self.assertIsNone(code)
        self.assertEqual((com.calls, rec.calls), ([], []))

    def test_the_author_falls_back_when_no_profile_is_set(self):
        env = {k: v for k, v in WORKER_ENV.items() if k != "HERMES_PROFILE"}
        _, com, _ = self._close(AUTH_RESULT, environ=env)
        self.assertEqual(com.calls[0][1], kge.FAILED_TURN_COMMENT_AUTHOR)


class CloseNoTurnChatTest(unittest.TestCase):
    """The single-query exit site when no turn ran: comment, charge, exit 1."""

    def _close(self, rows=(("t_80ff98c9", "running", 28),), recorder=None, record=None, **over):
        conn = ClosableConn(board(list(rows)))
        com = recorder or CommentRecorder()
        rec = record or Recorder()
        kwargs = dict(
            connect=lambda: conn, add_comment=com, record_failure=rec, environ=WORKER_ENV,
            cron_run=False, delegated_child=False,
        )
        kwargs.update(over)
        return kge.close_no_turn_chat(**kwargs), com, rec

    def test_no_turn_worker_charges_crashed_and_comments_before_exit_1(self):
        code, com, rec = self._close()
        self.assertEqual(code, 1)
        task_id, author, body = com.calls[0]
        self.assertEqual((task_id, author), ("t_80ff98c9", "platform"))
        self.assertIn("ended before any turn ran", body)
        self.assertIn("Run 28 ", body)
        self.assertEqual(rec.calls[0][1]["error"], kge.NO_TURN_ERROR)
        self.assertEqual(rec.calls[0][1]["outcome"], kge.NO_TURN_OUTCOME)

    def test_default_connect_binds_hermes_kanban_db(self):
        opened = []
        with mock.patch.dict(sys.modules, {"hermes_cli.kanban_db_connect": types.SimpleNamespace(connect=lambda path: opened.append(path))}):
            fn = kge._default_connect("/custom/path.db")
            fn()
            import pathlib
            self.assertEqual(opened, [pathlib.Path("/custom/path.db")])


# --- The fifth fix: the budget hand-off (gke-labs/kube-agents#4902) ----------
# Upstream's _resolve_budget_fallback asks the model for a closing summary and
# charges the card timed_out; the summary went nowhere. These drive the module
# functions the finalize_turn insert calls to persist it.

SUMMARY = "Checked the CronJob spec and the last three jobs.\n\nStill to do: read the pod logs."


def closed_by_budget(rows, outcome="timed_out", summary=None):
    """A board after upstream's budget charge: ``rows`` are
    ``(id, status, run_id)``; the card carries no current run any more and the
    worker's run row is closed ``outcome``."""
    conn = board([(tid, status) for tid, status, *_ in rows])
    for tid, _status, *run in rows:
        if run:
            conn.execute(
                "INSERT INTO task_runs (id, task_id, outcome, summary) VALUES (?, ?, ?, ?)",
                (run[0], tid, outcome, summary),
            )
    return conn


class BudgetHandoffTextTest(unittest.TestCase):
    def test_the_models_closing_summary_is_the_handoff(self):
        self.assertEqual(kge.budget_handoff_text(SUMMARY, []), SUMMARY)

    def test_newlines_survive_but_padding_does_not(self):
        self.assertEqual(kge.budget_handoff_text("  " + SUMMARY + "\n\n", None), SUMMARY)

    def test_without_a_summary_the_last_assistant_text_stands_in(self):
        messages = [
            {"role": "assistant", "content": "Looking at the CronJob."},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "spec..."},
            {"role": "assistant", "content": [{"type": "text", "text": "The schedule is wrong."}]},
            {"role": "user", "content": "nudge", "_kanban_stop_synthetic": True},
        ]
        self.assertEqual(kge.budget_handoff_text(None, messages), "The schedule is wrong.")
        self.assertEqual(kge.budget_handoff_text("", messages), "The schedule is wrong.")

    def test_with_nothing_to_persist_the_text_says_so(self):
        self.assertEqual(kge.budget_handoff_text(None, []), kge.BUDGET_HANDOFF_NO_TEXT)
        self.assertEqual(kge.budget_handoff_text(None, None), kge.BUDGET_HANDOFF_NO_TEXT)
        self.assertEqual(
            kge.budget_handoff_text(None, [{"role": "assistant", "content": "   "}]),
            kge.BUDGET_HANDOFF_NO_TEXT,
        )

    def test_the_text_is_bounded_on_a_word_so_a_trailing_url_stays_whole(self):
        long = ("word " * 900) + "https://github.com/gke-labs/kube-agents/pull/5100"
        clipped = kge.budget_handoff_text(long, [])
        self.assertLessEqual(len(clipped), kge.BUDGET_HANDOFF_MAX_CHARS)
        self.assertNotIn("https://github.com/gke-labs/kube-agents/pull/51", clipped[:-10])
        self.assertTrue(clipped.endswith("[…]"), clipped[-20:])
        self.assertNotRegex(clipped, r"wor\s*\[…\]$")

    def test_a_malformed_transcript_is_not_fatal(self):
        self.assertEqual(kge.budget_handoff_text(None, ["not a dict", None, 3]), kge.BUDGET_HANDOFF_NO_TEXT)

    # handle_max_iterations never returns an empty string: a failed call
    # returns its own "couldn't summarize" line and leaves the request as the
    # newest row. The request text is what tells the two apart.
    REQUEST = "You've reached the maximum number of tool-calling iterations allowed. Summarise."
    CANNED = "I reached the iteration limit and couldn't generate a summary."

    def test_a_summary_the_call_produced_is_the_handoff(self):
        messages = [
            {"role": "assistant", "content": "Looking at the CronJob."},
            {"role": "user", "content": self.REQUEST},
            {"role": "assistant", "content": SUMMARY},
        ]
        self.assertEqual(
            kge.budget_handoff(SUMMARY, messages, self.REQUEST),
            (SUMMARY, kge.HANDOFF_SOURCE_SUMMARY),
        )

    def test_a_failed_summary_call_hands_off_the_last_real_answer_instead(self):
        messages = [
            {"role": "assistant", "content": "Looking at the CronJob."},
            {"role": "assistant", "content": [{"type": "text", "text": "The schedule is wrong."}]},
            {"role": "tool", "tool_call_id": "c1", "content": "spec..."},
            {"role": "user", "content": self.REQUEST},
        ]
        for canned in (self.CANNED, "I reached the maximum iterations (3) but couldn't summarize. Error: 429"):
            with self.subTest(canned=canned):
                self.assertEqual(
                    kge.budget_handoff(canned, messages, self.REQUEST),
                    ("The schedule is wrong.", kge.HANDOFF_SOURCE_TRANSCRIPT),
                )

    def test_a_failed_summary_call_with_no_earlier_answer_says_so(self):
        messages = [{"role": "user", "content": "task"}, {"role": "user", "content": self.REQUEST}]
        self.assertEqual(
            kge.budget_handoff(self.CANNED, messages, self.REQUEST),
            (kge.BUDGET_HANDOFF_NO_TEXT, kge.HANDOFF_SOURCE_NONE),
        )

    def test_without_the_request_text_nothing_is_judged_failed(self):
        messages = [{"role": "user", "content": self.REQUEST}]
        self.assertEqual(kge.budget_handoff(self.CANNED, messages, None), (self.CANNED, kge.HANDOFF_SOURCE_SUMMARY))
        self.assertFalse(kge.summary_call_failed(messages, ""))

    def test_the_sources_are_reported(self):
        self.assertEqual(kge.budget_handoff(SUMMARY, [], None)[1], kge.HANDOFF_SOURCE_SUMMARY)
        self.assertEqual(
            kge.budget_handoff(None, [{"role": "assistant", "content": "partial"}], None),
            ("partial", kge.HANDOFF_SOURCE_TRANSCRIPT),
        )
        self.assertEqual(kge.budget_handoff(None, [], None)[1], kge.HANDOFF_SOURCE_NONE)


class BudgetHandoffCommentTest(unittest.TestCase):
    def test_it_names_the_run_the_budget_and_carries_the_text(self):
        body = kge.budget_handoff_comment(run_id=28, api_call_count=150, max_iterations=150, text=SUMMARY)
        self.assertIn("Run 28", body)
        self.assertIn("150/150", body)
        self.assertTrue(body.endswith(SUMMARY))

    def test_it_describes_and_does_not_instruct(self):
        """The retry worker reads it under the card's comments."""
        body = kge.budget_handoff_comment(run_id=28, api_call_count=3, max_iterations=3, text="t")
        framing = body[: body.rindex("t")].lower()
        for verb in ("you must", "you should", "do not", "call kanban"):
            self.assertNotIn(verb, framing)

    def test_it_avoids_the_phrases_upstream_parses(self):
        body = kge.budget_handoff_comment(run_id=None, api_call_count=3, max_iterations=3, text="t")
        self.assertNotIn("protocol violation", body)
        self.assertIn("Run ?", body)

    def test_it_says_what_the_charge_did_to_the_card(self):
        """A counted failure retries; the one that tripped the limit blocked
        the card, and the comment must not promise a retry there."""
        counted = kge.budget_handoff_comment(run_id=28, api_call_count=3, max_iterations=3, text="t")
        self.assertIn(kge.HANDOFF_CONSEQUENCES[kge.OUTCOME], counted)
        self.assertNotIn("blocked", counted)
        tripped = kge.budget_handoff_comment(
            run_id=28, api_call_count=3, max_iterations=3, text="t", outcome=kge.TRIPPED_OUTCOME
        )
        self.assertIn(kge.HANDOFF_CONSEQUENCES[kge.TRIPPED_OUTCOME], tripped)
        self.assertIn("blocked", tripped)
        self.assertNotIn("retry limit", tripped)
        for body in (counted, tripped):
            self.assertNotIn("next attempt", body)
            self.assertIn("next worker on this card", body)

    def test_it_says_where_the_text_came_from(self):
        for source, lead in kge.HANDOFF_ORIGINS.items():
            with self.subTest(source=source):
                body = kge.budget_handoff_comment(
                    run_id=28, api_call_count=3, max_iterations=3, text="t", source=source
                )
                self.assertIn(lead, body)
        default = kge.budget_handoff_comment(run_id=28, api_call_count=3, max_iterations=3, text="t")
        self.assertIn(kge.HANDOFF_ORIGINS[kge.HANDOFF_SOURCE_SUMMARY], default)
        unknown = kge.budget_handoff_comment(run_id=28, api_call_count=3, max_iterations=3, text="t", source="?")
        self.assertIn(kge.HANDOFF_ORIGINS[kge.HANDOFF_SOURCE_SUMMARY], unknown)


def persistable(**overrides):
    kwargs = dict(
        task_id="t_80ff98c9",
        iteration_limit_fallback=True,
        interrupted=False,
        failed=False,
        goal_mode=False,
        cron_run=False,
        delegated_child=False,
    )
    kwargs.update(overrides)
    return kge.should_persist_budget_handoff(**kwargs)


class ShouldPersistBudgetHandoffTest(unittest.TestCase):
    def test_the_customer_shape_is_persisted(self):
        self.assertTrue(persistable())

    def test_only_the_budget_path_is_this_functions_business(self):
        """The other exits are the backstop's; they carry no summary."""
        self.assertFalse(persistable(iteration_limit_fallback=False))

    def test_an_interrupt_and_a_failed_turn_are_not(self):
        self.assertFalse(persistable(interrupted=True))
        self.assertFalse(persistable(failed=True))

    def test_a_non_worker_is_never_touched(self):
        self.assertFalse(persistable(task_id=None))
        self.assertFalse(persistable(task_id=""))

    def test_the_board_writes_exclusions_apply(self):
        self.assertFalse(persistable(goal_mode=True))
        self.assertFalse(persistable(cron_run=True))
        self.assertFalse(persistable(delegated_child=True))

    def test_goal_mode_defaults_to_the_environment(self):
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_GOAL_MODE": "1"}):
            self.assertFalse(persistable(goal_mode=None))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_KANBAN_GOAL_MODE", None)
            self.assertTrue(persistable(goal_mode=None))


class PersistBudgetHandoffTest(unittest.TestCase):
    def _persist(self, conn, run_id=28, comments=None, text=SUMMARY, author="platform"):
        closable = ClosableConn(conn)
        com = comments or CommentRecorder()
        did = kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=run_id, api_call_count=150, max_iterations=150,
            text=text, author=author, connect=lambda: closable, add_comment=com,
        )
        return did, com, closable

    def _summary(self, conn, run_id=28):
        return conn.execute("SELECT summary FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0]

    def test_the_summary_lands_on_the_run_upstream_closed_and_a_comment_follows(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        did, com, closable = self._persist(conn)
        self.assertTrue(did)
        self.assertEqual(self._summary(conn), SUMMARY)
        task_id, author, body = com.calls[0]
        self.assertEqual((task_id, author), ("t_80ff98c9", "platform"))
        self.assertIn("150/150", body)
        self.assertTrue(body.endswith(SUMMARY))
        self.assertTrue(closable.closed)

    def test_a_charge_that_tripped_the_breaker_still_gets_the_handoff(self):
        """gave_up is the outcome upstream books on the attempt that trips the
        breaker; the card is blocked and the hand-off is what the operator reads."""
        conn = closed_by_budget([("t_80ff98c9", "blocked", 28)], outcome="gave_up")
        did, com, _ = self._persist(conn)
        self.assertTrue(did)
        self.assertEqual(self._summary(conn), SUMMARY)
        body = com.calls[0][2]
        self.assertIn(kge.HANDOFF_CONSEQUENCES[kge.TRIPPED_OUTCOME], body)
        self.assertNotIn("retry limit", body)
        # And the counted outcome keeps its own framing.
        _, com, _ = self._persist(closed_by_budget([("t_80ff98c9", "ready", 28)]))
        self.assertIn(kge.HANDOFF_CONSEQUENCES[kge.OUTCOME], com.calls[0][2])

    def test_a_run_closed_by_something_else_is_left_alone(self):
        """The worker blocked its card, carried on, and only then exhausted the
        budget: upstream's charge closed the newer run, not this one, and the
        hand-off would describe a run that ended on its own terms."""
        conn = closed_by_budget([("t_80ff98c9", "running", 28)], outcome="blocked")
        did, com, _ = self._persist(conn)
        self.assertFalse(did)
        self.assertIsNone(self._summary(conn))
        self.assertEqual(com.calls, [])

    def test_a_run_still_open_is_left_alone(self):
        """Upstream's charge did not land (it logs and continues); a summary on
        an open run would hand off a run that has not ended."""
        conn = closed_by_budget([("t_80ff98c9", "running", 28)], outcome=None)
        did, com, _ = self._persist(conn)
        self.assertFalse(did)
        self.assertEqual(com.calls, [])

    def test_a_run_that_already_carries_a_summary_is_not_overwritten(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)], summary="earlier hand-off")
        did, com, _ = self._persist(conn)
        self.assertFalse(did)
        self.assertEqual(self._summary(conn), "earlier hand-off")
        self.assertEqual(com.calls, [])

    def test_no_run_id_means_no_write(self):
        did, com, closable = self._persist(closed_by_budget([("t_80ff98c9", "ready", 28)]), run_id=None)
        self.assertFalse(did)
        self.assertEqual(com.calls, [])
        self.assertFalse(closable.closed, "the board is not even opened")

    def test_a_missing_run_row_means_no_write(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        did, com, _ = self._persist(conn, run_id=99)
        self.assertFalse(did)
        self.assertEqual(com.calls, [])

    def test_a_failed_comment_leaves_the_summary_standing(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        did, _, _ = self._persist(conn, comments=CommentRecorder(raises=True))
        self.assertTrue(did)
        self.assertEqual(self._summary(conn), SUMMARY)

    def test_the_comment_is_written_after_the_summary(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        seen = []

        class OrderedComments(CommentRecorder):
            def __call__(self, c, *a):
                seen.append(c.execute("SELECT summary FROM task_runs WHERE id = 28").fetchone()[0])
                return super().__call__(c, *a)

        self._persist(conn, comments=OrderedComments())
        self.assertEqual(seen, [SUMMARY])

    def test_the_connection_is_closed_even_when_the_write_raises(self):
        closable = ClosableConn(closed_by_budget([("t_80ff98c9", "ready", 28)]))
        closable.execute = mock.Mock(side_effect=sqlite3.OperationalError("database is locked"))
        did = kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=28, api_call_count=1, max_iterations=1, text="t",
            author="platform", connect=lambda: closable, add_comment=CommentRecorder(),
        )
        self.assertFalse(did)
        self.assertTrue(closable.closed)

    def test_the_author_falls_back_when_no_profile_is_set(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_PROFILE", None)
            did, com, _ = self._persist(closed_by_budget([("t_80ff98c9", "ready", 28)]), author=None)
        self.assertTrue(did)
        self.assertEqual(com.calls[0][1], kge.BUDGET_HANDOFF_COMMENT_AUTHOR)
        with mock.patch.dict(os.environ, {"HERMES_PROFILE": "platform"}):
            _, com, _ = self._persist(closed_by_budget([("t_80ff98c9", "ready", 28)]), author=None)
        self.assertEqual(com.calls[0][1], "platform")

    def test_a_summary_naming_a_pull_request_url_is_saved_without_a_comment(self):
        """check_respawn_guard holds a card whose recent comments name a PR
        URL (active_pr) for a day; the run summary is not read by it."""
        pr_text = "I was reviewing https://github.com/gke-labs/kube-agents/pull/5100 and had read the diff."
        pattern = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+")
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        com = CommentRecorder()
        did = kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=28, api_call_count=150, max_iterations=150,
            text=pr_text, author="platform", connect=lambda: ClosableConn(conn), add_comment=com,
            withhold_comment=lambda t: bool(pattern.search(t)),
        )
        self.assertTrue(did)
        self.assertEqual(self._summary(conn), pr_text)
        self.assertEqual(com.calls, [])
        # A text without one still gets its comment through the same predicate.
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        com = CommentRecorder()
        kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=28, api_call_count=150, max_iterations=150,
            text=SUMMARY, author="platform", connect=lambda: ClosableConn(conn), add_comment=com,
            withhold_comment=lambda t: bool(pattern.search(t)),
        )
        self.assertEqual(len(com.calls), 1)

    def test_the_source_reaches_the_comment(self):
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        com = CommentRecorder()
        kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=28, api_call_count=150, max_iterations=150,
            text="partial", author="platform", connect=lambda: ClosableConn(conn), add_comment=com,
            source=kge.HANDOFF_SOURCE_TRANSCRIPT,
        )
        self.assertIn(kge.HANDOFF_ORIGINS[kge.HANDOFF_SOURCE_TRANSCRIPT], com.calls[0][2])

    def test_the_text_goes_through_the_board_redactor_before_the_run_write(self):
        """complete_task's summary and add_comment's body are redacted by the
        prologue apply_credential_redaction gives them; the run summary this
        module writes with its own UPDATE is a board writer too."""
        token_text = "Read the secret: ya29.A0ARrdaM-token; the CronJob image tag is wrong."
        conn = closed_by_budget([("t_80ff98c9", "ready", 28)])
        com = CommentRecorder()
        seen = []

        def redact(text):
            seen.append(text)
            return text.replace("ya29.A0ARrdaM-token", "[REDACTED]")

        did = kge.persist_budget_handoff(
            task_id="t_80ff98c9", run_id=28, api_call_count=150, max_iterations=150,
            text=token_text, author="platform", connect=lambda: ClosableConn(conn), add_comment=com,
            redact=redact,
        )
        self.assertTrue(did)
        self.assertEqual(seen, [token_text])
        self.assertEqual(self._summary(conn), token_text.replace("ya29.A0ARrdaM-token", "[REDACTED]"))
        self.assertNotIn("ya29.", self._summary(conn))
        self.assertNotIn("ya29.", com.calls[0][2])

    def test_a_write_that_fails_is_logged_at_warning(self):
        closable = ClosableConn(closed_by_budget([("t_80ff98c9", "ready", 28)]))
        closable.execute = mock.Mock(side_effect=sqlite3.OperationalError("database is locked"))
        with self.assertLogs(kge.logger, level="WARNING") as logs:
            did = kge.persist_budget_handoff(
                task_id="t_80ff98c9", run_id=28, api_call_count=1, max_iterations=1, text="t",
                author="platform", connect=lambda: closable, add_comment=CommentRecorder(),
            )
        self.assertFalse(did)
        self.assertTrue(any("budget hand-off" in line for line in logs.output), logs.output)


# The applier is exercised against a miniature of the five real files, in the
# shape v2026.9.14 gives them: the turn loop's phases are helpers that return a
# verdict, and the loop copies the verdict's fields back into its locals. The
# real anchors are asserted against the shipped image by
# verify_kanban_guardrail_exit.py.
TOOL_ROUND_STUB = '''import logging

logger = logging.getLogger("agent.conversation_loop")

# The real one (agent/message_metadata.py) stamps a timestamp on the way past,
# so the nudge this patch inserts has to go through it too.
def append_message(messages, message):
    message.setdefault("timestamp", 0.0)
    messages.append(message)


class ToolRoundVerdict:
    def __init__(self, action, messages, final_response, _turn_exit_reason):
        self.action = action
        self.messages = messages
        self.final_response = final_response
        self._turn_exit_reason = _turn_exit_reason


def run_tool_round(agent, *, messages, final_response, _turn_exit_reason):
    def _verdict(action):
        return ToolRoundVerdict(action, messages, final_response, _turn_exit_reason)

    agent._execute_tool_calls(messages)

    if agent._tool_guardrail_halt_decision is not None:
        decision = agent._tool_guardrail_halt_decision
        _turn_exit_reason = "guardrail_halt"
        final_response = agent._toolguard_controlled_halt_response(decision)
        agent._emit_status(f"⚠️ Tool guardrail halted {decision.tool_name}: {decision.code}")
        append_message(messages, {"role": "assistant", "content": final_response})
        # Emit the halt so it isn't mistaken for a crash.
        if final_response:
            agent._safe_print(f"\\n{final_response}\\n")
        return _verdict("break")

    return _verdict("continue")
'''

API_ERROR_STUB = '''import logging

logger = logging.getLogger("agent.conversation_loop")


def handle_api_error(agent, *, api_error, api_messages, approx_tokens, retry_count):
    _ctx_len = 200000
    classified = classify_api_error(
        api_error, provider=getattr(agent, "provider", "") or "",
        model=getattr(agent, "model", "") or "", approx_tokens=approx_tokens,
        context_length=_ctx_len, num_messages=len(api_messages) if api_messages else 0,
    )
    logger.debug("Error classified: reason=%s", classified.reason.value)
    return retry_count + 1
'''

CLI_STUB = '''import os
import sys

logger = None


def _run_quiet_single_query(cli, effective_query):
    result = cli.agent.run_conversation(effective_query)
    _exit_code = 0
    if isinstance(result, dict) and result.get("failed"):
        _exit_code = 1
        if os.environ.get("HERMES_KANBAN_TASK") and result.get("failure_reason") in ("rate_limit", "billing"):
            _exit_code = 75
    sys.exit(_exit_code)


def _finalize_single_query(cli):
    cli.finalized = True


def _run_single_query_mode(cli, query, image, quiet, oneshot):
    single_query_images = None
    try:
        cli.chat(query, images=single_query_images or None)
        cli._print_exit_summary(clear_screen=False)
    finally:
        _finalize_single_query(cli)
'''

CHAT_STUB = '''import logging
import os


class CLIChatTurnMixin:
    def _chat_render_turn(self, turn, agent_thread, interrupt_msg):
        response = turn.result.get("final_response", "") if turn.result else ""
        self._chat_print_reasoning_box(turn)
        self._chat_print_response_panel(turn, response)
        return response

    def _chat_print_response_panel(self, turn, response):
        if turn.result and turn.result.get("failure_reason") == "billing":
            print("billing")
'''

SETUP_STUB = '''class ChatConsole:
    def print(self, text):
        print(text)


class CLIAgentSetupMixin:
    def _init_agent(self):
        try:
            self.agent = self._build()
            return True
        except Exception as e:
            console = ChatConsole()
            console.print(f"[bold red]Failed to initialize agent: {e}[/]")
            return False
'''

FINALIZER_STUB = '''import os


def _resolve_budget_fallback(agent, final_response, api_call_count):
    budget_exhausted = (
        api_call_count >= agent.max_iterations or agent.iteration_budget.remaining <= 0
    )
    if final_response is None and budget_exhausted:
        return final_response, "budget_exhausted", False
    return final_response, "unknown", False


def finalize_turn(agent, *, final_response, api_call_count, interrupted, failed, messages, _turn_exit_reason):
    from agent.conversation_loop import logger

    final_response, _turn_exit_reason, preserved = _resolve_budget_fallback(
        agent, final_response, api_call_count,
    )

    completed = (
        final_response is not None
        and not failed
        and api_call_count < agent.max_iterations
    )
    return {"completed": completed}
'''


# Upstream's _record_task_failure, cut to the lines the two dispatch edits
# anchor on and one write the run check has to precede.
DISPATCH_STUB = '''from typing import Optional


def _record_task_failure(
    conn,
    task_id: str,
    error: str,
    *,
    outcome: str,
    failure_limit: int = None,
    force_trip: bool = False,
    release_claim: bool = False,
    end_run: bool = False,
    event_payload_extra: Optional[dict] = None,
) -> bool:
    """Record a non-success outcome."""
    with _kb.write_txn(conn):
        row = conn.execute(
            "SELECT consecutive_failures, status, max_retries, current_run_id "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if row is None:
            return False
        retry_status = (
            "ready"
        )
        conn.execute(
            "UPDATE tasks SET status = ?, current_run_id = NULL WHERE id = ? AND status = 'running'",
            (retry_status, task_id),
        )
        return False
'''


def stage_tree():
    root = Path(tempfile.mkdtemp())
    (root / "agent").mkdir()
    (root / "hermes_cli").mkdir()
    (root / TOOL_ROUND_RELATIVE).write_text(TOOL_ROUND_STUB)
    (root / API_ERROR_RELATIVE).write_text(API_ERROR_STUB)
    (root / FINALIZER_RELATIVE).write_text(FINALIZER_STUB)
    (root / CLI_RELATIVE).write_text(CLI_STUB)
    (root / CHAT_RELATIVE).write_text(CHAT_STUB)
    (root / DISPATCH_RELATIVE).write_text(DISPATCH_STUB)
    (root / SETUP_RELATIVE).write_text(SETUP_STUB)
    return root


def _assigned_value(fn, name):
    for n in ast.walk(fn):
        if (
            isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == name
        ):
            return ast.unparse(n.value)
    return None


def budget_predicates(finalizer_source, call="_kanban_should_record_missing"):
    """``(upstream, inserted)``: upstream's ``budget_exhausted`` value in
    ``_resolve_budget_fallback`` and the ``iteration_limit_fallback=`` the
    inserted ``call`` passes, both unparsed so layout does not count."""
    tree = ast.parse(finalizer_source)
    defs = {
        n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    upstream = _assigned_value(defs["_resolve_budget_fallback"], "budget_exhausted")
    inserted = None
    for n in ast.walk(defs["finalize_turn"]):
        if isinstance(n, ast.Call) and ast.unparse(n.func) == call:
            for k in n.keywords:
                if k.arg == "iteration_limit_fallback":
                    inserted = ast.unparse(k.value)
    return upstream, inserted


class ApplierTest(unittest.TestCase):
    def _apply_all(self):
        root = stage_tree()
        apply(root)
        return {
            "round": (root / TOOL_ROUND_RELATIVE).read_text(),
            "finalizer": (root / FINALIZER_RELATIVE).read_text(),
            "api_error": (root / API_ERROR_RELATIVE).read_text(),
            "cli": (root / CLI_RELATIVE).read_text(),
            "chat": (root / CHAT_RELATIVE).read_text(),
            "dispatch": (root / DISPATCH_RELATIVE).read_text(),
            "setup": (root / SETUP_RELATIVE).read_text(),
        }

    def test_all_files_are_patched_and_stay_parseable(self):
        files = self._apply_all()
        for source in files.values():
            ast.parse(source)
        self.assertIn("if _kanban_halt_nudge:", files["round"])
        self.assertIn("_kanban_should_record_missing(", files["finalizer"])
        self.assertIn("agent._kube_last_api_failure = (", files["api_error"])
        self.assertIn("_kube_block_rate_limited(result)", files["cli"])
        self.assertIn("_kube_block_rate_limited_chat(turn.result)", files["chat"])

    def test_the_run_check_runs_inside_the_transaction_before_any_write(self):
        dispatch = self._apply_all()["dispatch"]
        ast.parse(dispatch)
        self.assertIn("    expected_run_id: Optional[int] = None,\n) -> bool:", dispatch)
        self.assertEqual(dispatch.count(RECORD_RUN_ANCHOR), 0)
        check = dispatch.index('row["current_run_id"] != expected_run_id')
        self.assertLess(dispatch.index("with _kb.write_txn(conn):"), check)
        self.assertLess(dispatch.index("if row is None:"), check)
        self.assertLess(check, dispatch.index("UPDATE tasks"))

    def test_the_patched_failure_record_leaves_another_run_alone(self):
        """Run the miniature: a mismatched run writes nothing; a matching run or
        no run at all writes as upstream did."""
        import contextlib

        root = stage_tree()
        apply(root)
        spec = importlib.util.spec_from_file_location("patched_dispatch", root / DISPATCH_RELATIVE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._kb = types.SimpleNamespace(write_txn=lambda conn: contextlib.nullcontext())

        def card(run):
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.execute(
                "CREATE TABLE tasks (id TEXT, status TEXT, current_run_id INTEGER, "
                "consecutive_failures INTEGER DEFAULT 0, max_retries INTEGER)"
            )
            conn.execute("INSERT INTO tasks (id, status, current_run_id) VALUES ('t1', 'running', ?)", (run,))
            return conn

        def status(conn):
            return conn.execute("SELECT status, current_run_id FROM tasks").fetchone()[:]

        conn = card(204)
        module._record_task_failure(conn, "t1", "x", outcome="timed_out", expected_run_id=197)
        self.assertEqual(status(conn), ("running", 204))
        for expected in (204, None):
            conn = card(204)
            module._record_task_failure(conn, "t1", "x", outcome="timed_out", expected_run_id=expected)
            self.assertEqual(status(conn), ("ready", None), expected)

    def test_the_stash_follows_the_classification(self):
        api_error = self._apply_all()["api_error"]
        self.assertLess(
            api_error.index("classified = classify_api_error("),
            api_error.index("agent._kube_last_api_failure = ("),
        )
        self.assertLess(
            api_error.index("agent._kube_last_api_failure = ("),
            api_error.index("Error classified"),
        )

    def test_the_stash_and_the_finalizer_agree_on_the_attribute(self):
        """The applier spells the name twice; the module owns it."""
        files = self._apply_all()
        self.assertIn(f"agent.{LAST_API_FAILURE_ATTR} = (", files["api_error"])
        self.assertIn(f'getattr(agent, "{LAST_API_FAILURE_ATTR}", None)', files["finalizer"])

    def test_the_stash_cannot_raise_out_of_the_error_handler(self):
        api_error = self._apply_all()["api_error"]
        body = api_error[api_error.index("agent._kube_last_api_failure = (") :]
        self.assertIn("except Exception:", body[: body.index("logger.debug")])
        self.assertIn("agent._kube_last_api_failure = None", body)

    def test_the_finalizer_passes_the_block_path_and_the_stash(self):
        finalizer = self._apply_all()["finalizer"]
        call = finalizer[finalizer.index("_kanban_record_missing_terminal(") :]
        call = call[: call.index("):")]
        self.assertIn("block_task=_kb.block_task", call)
        self.assertIn("connect=_kube_kanban_connect", call)
        self.assertIn("record_failure=_kube_record_task_failure", call)
        self.assertIn(
            'last_api_failure=getattr(agent, "_kube_last_api_failure", None)', call
        )
        self.assertIn("run_id=_kube_worker_run_id()", call)
        self.assertIn('stop_nudges=getattr(agent, "_kanban_stop_nudges", 0)', call)

    def test_the_finalizer_reads_the_split_kanban_modules(self):
        """hermes_cli.kanban_db no longer defines connect or _record_task_failure."""
        finalizer = self._apply_all()["finalizer"]
        self.assertIn("from hermes_cli.kanban_db_connect import connect as _kube_kanban_connect", finalizer)
        self.assertIn("from hermes_cli.kanban_db_dispatch import (", finalizer)
        self.assertIn("_record_task_failure as _kube_record_task_failure", finalizer)
        self.assertNotIn("_kb.connect", finalizer)
        self.assertNotIn("_kb._record_task_failure", finalizer)

    def test_the_backstop_runs_after_the_budget_fallback_and_before_completed(self):
        finalizer = self._apply_all()["finalizer"]
        self.assertLess(
            finalizer.index("_resolve_budget_fallback(\n"),
            finalizer.index("_kanban_should_record_missing("),
        )
        self.assertLess(
            finalizer.index("_kanban_should_record_missing("),
            finalizer.index("completed = ("),
        )
        self.assertEqual(finalizer.count(FINALIZER_ANCHOR), 1)

    def test_the_budget_exclusion_mirrors_upstreams_predicate(self):
        # Compared the way the verifier compares them in the image: the value
        # upstream's _resolve_budget_fallback binds to budget_exhausted against
        # the iteration_limit_fallback= the insert passes, both unparsed.
        upstream, inserted = budget_predicates(self._apply_all()["finalizer"])
        self.assertIsNotNone(upstream)
        self.assertEqual(inserted, upstream)

    def test_the_budget_handoff_runs_after_the_fallback_and_before_the_leak_check(self):
        """The hand-off needs the run upstream's charge just closed and the
        summary _resolve_budget_fallback just obtained; the leak check after
        it excludes the budget path and must stay independent of it."""
        finalizer = self._apply_all()["finalizer"]
        self.assertLess(
            finalizer.index("_resolve_budget_fallback(\n"),
            finalizer.index("_kanban_should_persist_handoff("),
        )
        self.assertLess(
            finalizer.index("_kanban_should_persist_handoff("),
            finalizer.index("_kanban_should_record_missing("),
        )
        self.assertLess(
            finalizer.index("_kanban_persist_budget_handoff("),
            finalizer.index("_kanban_should_record_missing("),
        )

    def test_the_budget_handoff_passes_the_summary_the_transcript_and_the_run(self):
        finalizer = self._apply_all()["finalizer"]
        block = finalizer[finalizer.index("if _kanban_budget_handoff:") :]
        self.assertIn(
            "_kanban_budget_handoff_of(\n                final_response, messages, _kube_summary_request\n            )",
            block,
        )
        self.assertIn("MAX_ITERATIONS_SUMMARY_REQUEST as _kube_summary_request", block)
        self.assertIn("_RESPAWN_GUARD_PR_URL_RE as _kube_respawn_guard_pr_url_re", block)
        call = block[block.index("_kanban_persist_budget_handoff(") :]
        call = call[: call.index("):")]
        self.assertIn("text=_kanban_handoff_text", call)
        self.assertIn("source=_kanban_handoff_source", call)
        self.assertIn("withhold_comment=lambda _t: bool(_kube_respawn_guard_pr_url_re.search(_t))", call)
        self.assertIn("redact=_kube_redact_store_text", call)
        self.assertIn("run_id=_kube_worker_run_id()", call)
        self.assertIn("api_call_count=api_call_count", call)
        self.assertIn("max_iterations=agent.max_iterations", call)
        self.assertIn("connect=_kube_kanban_connect", call)
        self.assertIn("add_comment=_kb.add_comment", call)

    def test_the_board_redactor_is_imported_but_its_absence_is_not_fatal(self):
        """agent/credential_redaction.py is installed by a later Dockerfile
        step than this patch's build gate, so the import is guarded."""
        block = self._apply_all()["finalizer"]
        block = block[block.index("if _kanban_budget_handoff:") :]
        block = block[: block.index("_kanban_persist_budget_handoff(")]
        self.assertIn("from agent.credential_redaction import (", block)
        self.assertIn("redact_store_text as _kube_redact_store_text", block)
        guard = block[block.index("from agent.credential_redaction import (") :]
        self.assertIn("except ImportError:", guard)
        self.assertIn("_kube_redact_store_text = None", guard)

    def test_a_handoff_that_did_not_land_is_logged_not_silent(self):
        block = self._apply_all()["finalizer"]
        block = block[block.index("if _kanban_budget_handoff:") :]
        block = block[: block.index("_kanban_should_record_missing")]
        self.assertIn("budget hand-off not saved", block)
        # A worker that completed or blocked on its last iteration reaches the
        # same line; it must not announce a retry that does not happen.
        self.assertNotIn("retry starts cold", block)
        self.assertIn("logger.warning(", block)

    def test_the_handoff_predicate_mirrors_upstreams_too(self):
        upstream, inserted = budget_predicates(
            self._apply_all()["finalizer"], call="_kanban_should_persist_handoff"
        )
        self.assertIsNotNone(upstream)
        self.assertEqual(inserted, upstream)

    def test_the_predicate_comparison_sees_an_upstream_rewording(self):
        # The check has teeth only if a drifted upstream predicate reads as a
        # mismatch rather than being satisfied by the insert alone.
        root = stage_tree()
        drifted = FINALIZER_STUB.replace(
            "api_call_count >= agent.max_iterations or", "api_call_count > agent.max_iterations or"
        )
        self.assertNotEqual(drifted, FINALIZER_STUB)
        (root / FINALIZER_RELATIVE).write_text(drifted)
        apply(root)
        upstream, inserted = budget_predicates((root / FINALIZER_RELATIVE).read_text())
        self.assertIsNotNone(upstream)
        self.assertNotEqual(inserted, upstream)

    def test_the_cli_block_runs_before_the_exit_code_is_decided(self):
        cli = self._apply_all()["cli"]
        self.assertLess(
            cli.index("_kube_block_rate_limited(result)"),
            cli.index("_exit_code = 0"),
        )
        self.assertEqual(cli.count(CLI_ANCHOR), 1)

    def test_the_chat_render_path_blocks_before_the_response_panel(self):
        """Normal workers end in chat(); only -Q workers reach the exit block."""
        chat = self._apply_all()["chat"]
        self.assertLess(
            chat.index("_kube_block_rate_limited_chat(turn.result)"),
            chat.index("self._chat_print_response_panel(turn, response)"),
        )
        self.assertEqual(chat.count(CHAT_ANCHOR), 1)
        render = chat[chat.index("def _chat_render_turn(") : chat.index("def _chat_print_response_panel(")]
        self.assertIn("_kube_block_rate_limited_chat(turn.result)", render)
        self.assertIn('os.environ.get("HERMES_KANBAN_TASK")', render)
        self.assertIn("except Exception:", render)
        self.assertIn("logging.getLogger(__name__)", render, "the mixin has no module logger")

    def test_a_missing_chat_anchor_is_fatal_too(self):
        root = stage_tree()
        (root / CHAT_RELATIVE).write_text(CHAT_STUB.replace(
            "self._chat_print_response_panel(turn, response)",
            "self._chat_print_answer_panel(turn, response)",
        ))
        with self.assertRaises(SystemExit) as ctx:
            apply(root)
        self.assertIn("found 0", str(ctx.exception))

    def test_the_cli_block_cannot_change_the_exit_code(self):
        """Exit 75 is the reaper's contract; the block is additive."""
        cli = self._apply_all()["cli"]
        block = cli[cli.index("kube-agents patch: a worker") : cli.index("_exit_code = 0")]
        self.assertNotIn("_exit_code", block)
        self.assertNotIn("sys.exit", block)
        self.assertIn("except Exception:", block)

    def test_the_nudge_runs_before_the_break_verdict_it_replaces(self):
        loop = self._apply_all()["round"]
        # The indented code line, not the insert's own comment naming it.
        self.assertLess(
            loop.index("if _kanban_halt_nudge:"),
            loop.index('\n        return _verdict("break")\n'),
        )

    def test_the_nudge_hands_back_a_continue_verdict(self):
        """The phase helper returns; the loop copies final_response and the exit reason back."""
        loop = self._apply_all()["round"]
        body = loop[loop.index("if _kanban_halt_nudge:") :]
        nudge_body = body[: body.index('return _verdict("break")')]
        self.assertIn('return _verdict("continue")', nudge_body)
        self.assertNotIn("\n            continue\n", nudge_body)

    def test_the_halt_decision_is_cleared_before_continuing(self):
        """reset_for_turn clears it per turn, not per round."""
        loop = self._apply_all()["round"]
        body = loop[loop.index("if _kanban_halt_nudge:") :]
        self.assertLess(
            body.index("agent._tool_guardrail_halt_decision = None"),
            body.index('return _verdict("continue")'),
        )
        self.assertLess(
            body.index("final_response = None"),
            body.index('return _verdict("continue")'),
        )

    def test_the_nudge_is_appended_through_the_stamping_helper(self):
        """A raw list.append leaves one undated message in a dated transcript."""
        loop = self._apply_all()["round"]
        body = loop[loop.index("if _kanban_halt_nudge:") :]
        self.assertIn("append_message(messages, {", body)
        self.assertNotIn("messages.append(", body)

    def test_the_exit_reason_is_taken_back_off_guardrail_halt(self):
        loop = self._apply_all()["round"]
        body = loop[loop.index("if _kanban_halt_nudge:") :]
        self.assertIn('_turn_exit_reason = "unknown"', body)

    def test_the_search_counter_is_never_reset(self):
        """Resetting it would hand out another 50 searches, not fix the exit."""
        loop = self._apply_all()["round"]
        self.assertNotIn("_turn_web_search_count", loop)

    def test_the_nudge_path_carries_its_own_os_import(self):
        """turn_tool_round.py does not import os; the insert must not assume it."""
        loop = self._apply_all()["round"]
        self.assertIn("import os as _kube_os", loop)
        self.assertNotIn("\n                os.environ", loop)

    def test_the_patched_round_really_continues(self):
        """Run the miniature: a halted worker gets its nudge and a continue verdict."""
        root = stage_tree()
        apply(root)
        sys.modules.setdefault("agent", types.ModuleType("agent"))
        stop = types.ModuleType("agent.kanban_stop")
        stop.build_kanban_stop_nudge = lambda messages, attempts: "finish on the board"
        sys.modules["agent.kanban_stop"] = stop
        hermes_cli = types.ModuleType("hermes_cli")
        hermes_cli.kanban_guardrail_exit = importlib.import_module("kanban_guardrail_exit")
        sys.modules["hermes_cli"] = hermes_cli
        sys.modules["hermes_cli.kanban_guardrail_exit"] = hermes_cli.kanban_guardrail_exit
        try:
            spec = importlib.util.spec_from_file_location("patched_round", root / TOOL_ROUND_RELATIVE)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            class Decision:
                tool_name = "web_search"
                code = "loop_web_search_cap"

            class Agent:
                _tool_guardrail_halt_decision = Decision()
                statuses = []

                def _execute_tool_calls(self, messages):
                    pass

                def _toolguard_controlled_halt_response(self, decision):
                    return "halted"

                def _emit_status(self, text):
                    self.statuses.append(text)

                def _safe_print(self, text):
                    raise AssertionError("the halt text must not be printed on the nudge path")

            agent = Agent()
            messages = []
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_verify"}):
                verdict = module.run_tool_round(
                    agent, messages=messages, final_response=None, _turn_exit_reason="unknown"
                )
            self.assertEqual(verdict.action, "continue")
            self.assertIsNone(verdict.final_response)
            self.assertEqual(verdict._turn_exit_reason, "unknown")
            self.assertIsNone(agent._tool_guardrail_halt_decision)
            self.assertEqual(agent._kanban_stop_nudges, 1)
            self.assertEqual([m["role"] for m in messages], ["assistant", "user"])
            self.assertTrue(messages[-1]["_kanban_stop_synthetic"])
            self.assertIn("timestamp", messages[-1])
        finally:
            for name in ("agent.kanban_stop", "hermes_cli.kanban_guardrail_exit", "hermes_cli"):
                sys.modules.pop(name, None)

    def test_a_missing_anchor_is_fatal_not_silent(self):
        root = stage_tree()
        (root / TOOL_ROUND_RELATIVE).write_text("def run_tool_round():\n    pass\n")
        with self.assertRaises(SystemExit) as ctx:
            apply(root)
        self.assertIn("found 0", str(ctx.exception))

    def test_a_missing_cli_anchor_is_fatal_too(self):
        root = stage_tree()
        (root / CLI_RELATIVE).write_text("def main():\n    pass\n")
        with self.assertRaises(SystemExit) as ctx:
            apply(root)
        self.assertIn("found 0", str(ctx.exception))

    def test_applying_twice_is_refused(self):
        """Deliberately not idempotent: a second run means the anchor moved."""
        root = stage_tree()
        apply(root)
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_failed_worker_turn_on_the_chat_path_exits_nonzero(self):
        """Run the miniature end to end: chat() renders the 401, the
        single-query mode exits 1 after the summary and still finalizes."""
        root = stage_tree()
        apply(root)
        comments = []
        db = board([("t_80ff98c9", "running", 28)])
        connect_mod = types.ModuleType("hermes_cli.kanban_db_connect")
        connect_mod.connect = lambda *a, **k: ClosableConn(db)
        kb_mod = types.ModuleType("hermes_cli.kanban_db")
        kb_mod.add_comment = lambda conn, tid, author, body: comments.append(body)
        kb_mod.block_task = lambda *a, **k: False
        charges = Recorder()
        dispatch_mod = types.ModuleType("hermes_cli.kanban_db_dispatch")
        dispatch_mod._record_task_failure = charges
        hermes_cli = types.ModuleType("hermes_cli")
        hermes_cli.kanban_guardrail_exit = kge
        hermes_cli.kanban_db = kb_mod
        names = {
            "hermes_cli": hermes_cli,
            "hermes_cli.kanban_guardrail_exit": kge,
            "hermes_cli.kanban_db": kb_mod,
            "hermes_cli.kanban_db_connect": connect_mod,
            "hermes_cli.kanban_db_dispatch": dispatch_mod,
        }
        saved = {n: sys.modules.get(n) for n in names}
        sys.modules.update(names)
        try:
            chat_spec = importlib.util.spec_from_file_location("patched_chat", root / CHAT_RELATIVE)
            chat_mod = importlib.util.module_from_spec(chat_spec)
            chat_spec.loader.exec_module(chat_mod)
            cli_spec = importlib.util.spec_from_file_location("patched_cli", root / CLI_RELATIVE)
            cli_mod = importlib.util.module_from_spec(cli_spec)
            cli_spec.loader.exec_module(cli_mod)

            class Turn:
                result = AUTH_RESULT

            class CLI(chat_mod.CLIChatTurnMixin):
                finalized = False

                def chat(self, query, images=None):
                    return self._chat_render_turn(Turn(), None, None)

                def _chat_print_reasoning_box(self, turn):
                    pass

                def _print_exit_summary(self, clear_screen=True):
                    self.summarized = True

            cli = CLI()
            with mock.patch.dict(os.environ, WORKER_ENV):
                with self.assertRaises(SystemExit) as ctx:
                    cli_mod._run_single_query_mode(cli, "work kanban task t_80ff98c9", None, False, False)
            self.assertEqual(ctx.exception.code, 1)
            self.assertTrue(cli.summarized, "the resume summary prints before the exit")
            self.assertTrue(cli.finalized, "the single query is still finalized")
            self.assertEqual(len(comments), 1)
            self.assertIn("failure_reason=auth", comments[0])
            self.assertEqual(len(charges.calls), 1, "the worker charges its own failure")
            self.assertEqual(charges.calls[0][1]["expected_run_id"], 28)

            # A worker whose chat() returned before any turn runs charges its
            # own failure and exits 1, matching the -Q branch (gke-labs/kube-agents#3505).
            class NoTurnCLI(CLI):
                def chat(self, query, images=None):
                    return None

            db.execute(
                "UPDATE tasks SET status = 'running', current_run_id = 28 WHERE id = 't_80ff98c9'"
            )
            no_turn = NoTurnCLI()
            with mock.patch.dict(os.environ, WORKER_ENV):
                with self.assertRaises(SystemExit) as ctx:
                    cli_mod._run_single_query_mode(no_turn, "work kanban task t_80ff98c9", None, False, False)
            self.assertEqual(ctx.exception.code, 1)
            self.assertTrue(no_turn.finalized)
            self.assertEqual(len(comments), 2)
            self.assertIn("ended before any turn ran", comments[1])
            self.assertEqual(len(charges.calls), 2)
            self.assertEqual(charges.calls[1][1]["expected_run_id"], 28)
            self.assertEqual(charges.calls[1][1]["error"], kge.NO_TURN_ERROR)
            self.assertEqual(charges.calls[1][1]["outcome"], kge.NO_TURN_OUTCOME)

            # A worker whose turn succeeded keeps exit 0.
            class DoneTurn:
                result = {"final_response": "14 pods", "completed": True}

            class DoneCLI(CLI):
                def chat(self, query, images=None):
                    return self._chat_render_turn(DoneTurn(), None, None)

            done = DoneCLI()
            with mock.patch.dict(os.environ, WORKER_ENV):
                cli_mod._run_single_query_mode(done, "work kanban task t_80ff98c9", None, False, False)
            self.assertTrue(done.finalized)

            # Not a worker: the same failed turn returns normally (exit 0).
            plain = CLI()
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": ""}):
                cli_mod._run_single_query_mode(plain, "hello", None, False, False)
            self.assertTrue(plain.finalized)
        finally:
            for n, mod in saved.items():
                if mod is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = mod

    def test_the_single_query_exit_follows_the_summary(self):
        cli = self._apply_all()["cli"]
        self.assertLess(
            cli.index("cli._print_exit_summary(clear_screen=False)"),
            cli.index("sys.exit(_kube_kanban_exit_code)"),
        )
        self.assertEqual(cli.count("sys.exit(_kube_kanban_exit_code)"), 1)
        self.assertLess(
            cli.index("sys.exit(_kube_kanban_exit_code)"),
            cli.index("sys.exit(_kube_no_turn_code)"),
        )
        self.assertEqual(cli.count("sys.exit(_kube_no_turn_code)"), 1)

    def test_init_agent_keeps_the_exception_it_printed(self):
        """Run the miniature: a refused init leaves the exception on the CLI."""
        root = stage_tree()
        apply(root)
        setup = (root / SETUP_RELATIVE).read_text()
        self.assertEqual(setup.count(INIT_ERROR_ANCHOR), 1)
        self.assertLess(setup.index(INIT_ERROR_ANCHOR), setup.index("self._kube_agent_init_error = e"))
        spec = importlib.util.spec_from_file_location("patched_setup", root / SETUP_RELATIVE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        error = ValueError("context window of 32,768 tokens")

        class Cli(module.CLIAgentSetupMixin):
            def _build(self):
                raise error

        cli = Cli()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cli._init_agent())
        self.assertIs(getattr(cli, kge.INIT_ERROR_ATTR), error)

    def test_the_inserts_and_the_module_agree_on_the_attribute(self):
        files = self._apply_all()
        self.assertIn(f"self.{kge.INIT_ERROR_ATTR} = e", files["setup"])
        self.assertIn(f'init_error=getattr(cli, "{kge.INIT_ERROR_ATTR}", None)', files["cli"])
        self.assertIn(f"self.{kge.EXIT_CODE_ATTR} = ", files["chat"])
        self.assertIn(f"self.{kge.TURN_SEEN_ATTR} = ", files["chat"])
        self.assertIn(f'getattr(cli, "{kge.EXIT_CODE_ATTR}", None)', files["cli"])
        self.assertIn(f'getattr(cli, "{kge.TURN_SEEN_ATTR}", False)', files["cli"])

    def test_a_raising_rate_limit_block_does_not_skip_the_exit(self):
        """Separate try blocks: one failing hook must not swallow the other."""
        chat = self._apply_all()["chat"]
        render = chat[chat.index("def _chat_render_turn(") : chat.index("def _chat_print_response_panel(")]
        self.assertLess(
            render.index("kanban rate-limit block failed"),
            render.index("close_failed_chat_turn as _kube_close_failed_chat_turn"),
        )

    def test_the_anchors_are_the_ones_the_image_greps_for(self):
        self.assertIn("_turn_exit_reason = \"guardrail_halt\"", HALT_ANCHOR)
        self.assertIn("completed = (", FINALIZER_ANCHOR)
        self.assertIn("classified = classify_api_error(", CLASSIFY_ANCHOR)
        self.assertIn("_exit_code = 0", CLI_ANCHOR)
        self.assertIn("self._chat_print_response_panel(turn, response)", CHAT_ANCHOR)


if __name__ == "__main__":
    unittest.main()

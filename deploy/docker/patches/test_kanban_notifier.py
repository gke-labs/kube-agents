"""Unit tests for the kanban notifier patch installed by deploy/docker/Dockerfile.

Merges what were ``test_kanban_wake_kinds.py`` and ``test_kanban_result_delivery.py``,
and adds :class:`MinimalDiffTest`, which pins what the applier does to upstream's
``gateway/kanban_watchers_notifier.py``: exactly the lines named in the applier are
removed and added, so each behaviour stays visible as one block.
``test_kanban_handoff_clip.py`` stays separate — it tests the shared text
utility, which has no anchor into upstream source.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches
"""

import ast
import asyncio
import contextlib
import difflib
import json
import logging
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from apply_kanban_notifier import (
    BLOCK_REASON_ANCHOR,
    BLOCK_REASON_CALL,
    BLOCK_REASON_PATCHED,
    COMPLETION_ANCHOR,
    COMPLETION_CALL,
    COMPLETION_PATCHED,
    HANDOFF_ANCHOR,
    HANDOFF_PATCHED,
    INCIDENT_ANCHOR,
    INCIDENT_CALL,
    INCIDENT_PATCHED,
    MARKER_CALL,
    RELATIVE,
    TELL_ANCHOR,
    TELL_NONE,
    TELL_PATCHED,
    TELL_WOKEN,
    TRAILER,
    WAKE_ANCHOR,
    WAKE_PATCHED,
    apply,
)
from apply_kanban_progress_lines import SEND_ANCHOR, SEND_PATCHED
from kanban_handoff_clip import DEFAULT_LIMIT, ELLIPSIS, clip_handoff
from kanban_notifier import (
    BLOCK_REASON_MAX_CHARS,
    BLOCK_REASON_PREFIX,
    BLOCK_REASON_WAKE_KINDS,
    COMPLETION_HEAD,
    append_block_reason,
    chat_ux_on,
    gateway_serves,
    DEFAULT_WAKE_KINDS,
    EXPLAINED_KINDS,
    HELD_ATTR,
    HELD_MAX,
    MAX_NOTES,
    NOTE_SIGNATURE,
    RESULT_LIMIT,
    SEPARATOR,
    TELL_ATTEMPTS,
    UNDELIVERED_OUTCOME_KINDS,
    UNSTRUCTURED_MIN_CHARS,
    _warned_config,
    actionable_report,
    completion_note,
    completion_text,
    creator_session_key,
    explained_by_wake,
    handoff_with_result,
    hold_explained,
    note_suppressed_completion,
    resolve_wake_kinds,
    result_block,
    store_incident_report,
    suppressed_kinds,
    tell_unexplained,
    unstructured_result,
    wake_handoff_with_result,
    wake_kinds_for,
)

#: Read as text rather than imported: ``verify_kanban_notifier.py`` runs at the
#: top level against a patched ``/opt/hermes`` and cannot be imported here.
VERIFIER_SOURCE = (Path(__file__).parent / "verify_kanban_notifier.py").read_text()

# The status line the incident actually delivered, and the catalogue it should
# have carried with it.
INCIDENT_SUMMARY = (
    "Successfully inspected and cataloged all 9 active platform-agent-level and "
    "system-wide cron jobs. Compiled their detailed purposes, schedules, and "
    "active configurations."
)
INCIDENT_RESULT = "\n".join(
    f"{i}. cron-job-{i} — schedule `0 {i} * * *` — enabled" for i in range(1, 10)
)

# What agents/chat/config.yaml sets: wake the front door when a card fails,
# never when it succeeds — the notifier has already delivered that summary.
FAILURE_ONLY = ["gave_up", "crashed", "timed_out", "blocked"]


class _Task:
    def __init__(self, result=None):
        self.result = result


def loader(kanban=None, raises=False, not_a_dict=False):
    """Build a load_config callable for a given kanban config subtree."""

    def _load():
        if raises:
            raise RuntimeError("config unreadable")
        if not_a_dict:
            return "not a mapping"
        return {"kanban": kanban} if kanban is not None else {}

    return _load


class Event:
    def __init__(self, kind):
        self.kind = kind


# =============================================================================
# Delivery
# =============================================================================


class ResultBlockTest(unittest.TestCase):
    def test_the_incident_catalogue_is_delivered(self):
        block = result_block(INCIDENT_SUMMARY, INCIDENT_RESULT)
        self.assertTrue(block.startswith(SEPARATOR))
        self.assertIn("cron-job-1", block)
        self.assertIn("cron-job-9", block)
        # Nothing was lost: every line of the catalogue is present.
        for line in INCIDENT_RESULT.splitlines():
            self.assertIn(line, block)

    def test_multi_line_results_survive_whole(self):
        # The failure the summary channel cannot avoid: it keeps only line one.
        self.assertEqual(len(INCIDENT_RESULT.splitlines()), 9)
        block = result_block("status", INCIDENT_RESULT)
        self.assertEqual(len(block.strip().splitlines()), 9)

    def test_an_empty_result_delivers_nothing(self):
        for empty in (None, "", "   ", "\n\t "):
            self.assertEqual(result_block(INCIDENT_SUMMARY, empty), "")

    def test_a_result_already_in_the_status_line_is_not_repeated(self):
        # What happens when a worker puts one body of text in both fields, and
        # when the require-result gate promotes summary into result.
        self.assertEqual(result_block(INCIDENT_SUMMARY, INCIDENT_SUMMARY), "")

    def test_dedup_ignores_whitespace_and_case(self):
        delivered = "Restarted the deployment; 3/3 pods ready"
        self.assertEqual(result_block(delivered, "restarted  the\ndeployment;   3/3 PODS ready"), "")

    def test_a_longer_result_is_delivered_even_if_it_starts_the_same(self):
        delivered = "Found 9 jobs."
        block = result_block(delivered, "Found 9 jobs.\n\n" + INCIDENT_RESULT)
        self.assertIn("cron-job-5", block)

    def test_no_status_line_still_delivers(self):
        for delivered in (None, ""):
            self.assertIn("cron-job-1", result_block(delivered, INCIDENT_RESULT))

    def test_a_runaway_result_is_clipped_and_says_so(self):
        huge = " ".join(f"token{i}" for i in range(20000))
        self.assertGreater(len(huge), RESULT_LIMIT)
        block = result_block("status", huge)
        self.assertIn("clipped", block.lower())
        self.assertIn(str(RESULT_LIMIT), block)

    def test_a_result_at_the_limit_is_not_marked_clipped(self):
        body = "x" * 100
        block = result_block("status", body)
        self.assertNotIn("clipped", block.lower())
        self.assertEqual(block, SEPARATOR + body)

    def test_clipping_never_severs_a_url(self):
        url = "https://github.com/gke-agentic/adamparco-infra/issues/30"
        body = " ".join(f"token{i}" for i in range(20000)) + " " + url
        block = result_block("status", body, limit=200)
        # Either the whole link or none of it — never a prefix that 404s.
        self.assertNotIn("https://github.com/gke-agentic/adamparco-infra/is\n", block)
        self.assertEqual(clip_handoff(body, 200), block[len(SEPARATOR):].split("\n\n[")[0])

    def test_the_budget_leaves_room_under_the_slack_ceiling(self):
        # Slack's adapter chunks at MAX_MESSAGE_LENGTH = 39000. The status line
        # (<=1200), the title (<=120), and the clip marker must all fit too.
        self.assertLess(RESULT_LIMIT + 1200 + 120 + len("[Result clipped at 30000 characters]"), 39000)


def notifier_tail(payload_summary, task):
    """Build the completion message's tail the way the patched notifier does.

    The lines before the call are copied from ``_fmt_completed`` in
    ``gateway/kanban_watchers_notifier.py`` as the applier leaves it — see
    UPSTREAM_NOTIFIER below, which carries the unpatched code at its real
    indentation. They matter to these tests because the ``elif`` is where
    ``handoff`` becomes a clip of the very field this module delivers, and
    testing ``handoff_with_result`` on a status line invented by the test would
    miss that entirely.
    """
    wake_handoff = None
    if payload_summary:
        wake_handoff = clip_handoff(payload_summary)
    elif task and task.result:
        wake_handoff = clip_handoff(task.result)
    handoff = f"\n{wake_handoff}" if wake_handoff is not None else ""
    return handoff_with_result(handoff, task)


def report_of_length(length):
    """A plausible multi-line report of exactly ``length`` characters.

    Real text with whitespace in it, because ``clip_handoff`` cuts on a token
    boundary: a run of one repeated character would take the no-whitespace
    branch and clip somewhere these tests do not mean to exercise.
    """
    lines = []
    while len("\n".join(lines)) < length:
        i = len(lines) + 1
        lines.append(f"{i}. cron-job-{i} — schedule `0 {i} * * *` — enabled")
    body = "\n".join(lines)[:length]
    # An exact cut can land on the newline between two lines, and ``result``
    # is stripped before it is measured, which would put the body one short of
    # the boundary the test is aiming at.
    return body[:-1] + "." if body[-1].isspace() else body


class HandoffWithResultTest(unittest.TestCase):
    def test_a_missing_task_row_leaves_the_status_line_alone(self):
        self.assertEqual(handoff_with_result("\nstatus", None), "\nstatus")

    def test_a_task_without_a_result_attribute_leaves_the_status_line_alone(self):
        self.assertEqual(handoff_with_result("\nstatus", object()), "\nstatus")

    def test_a_raising_task_row_cannot_wedge_the_notifier(self):
        class Exploding:
            @property
            def result(self):
                raise RuntimeError("boom")

        self.assertEqual(handoff_with_result("\nstatus", Exploding()), "\nstatus")

    def test_an_absent_handoff_still_delivers_the_report(self):
        for delivered in (None, ""):
            self.assertIn("cron-job-1", handoff_with_result(delivered, _Task(INCIDENT_RESULT)))

    def test_the_summary_branch_sends_the_report_without_the_status_line(self):
        # The status line and the report's bold lead are one verdict said twice.
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        self.assertNotIn(INCIDENT_SUMMARY, tail)
        self.assertEqual(tail.count(INCIDENT_RESULT), 1)

    def test_a_status_line_the_result_already_holds_is_kept(self):
        status = "\nAll 3 nodes ready."
        self.assertEqual(handoff_with_result(status, _Task("All 3 nodes ready.")), status)


class WakeHandoffWithResultTest(unittest.TestCase):
    """On no-send paths (`api_server` and `delivery_mode="wake"`), `wake_handoff` carries the report."""

    def test_a_push_adapter_with_passive_delivery_keeps_the_short_clip(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        n = types.SimpleNamespace(send_passive=True, wake_agent=True, is_push_adapter=True)
        self.assertEqual(
            wake_handoff_with_result(INCIDENT_SUMMARY, tail, n),
            INCIDENT_SUMMARY,
        )

    def test_a_non_push_adapter_promotes_the_full_report_into_wake_handoff(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        n = types.SimpleNamespace(send_passive=True, wake_agent=True, is_push_adapter=False)
        promoted = wake_handoff_with_result(INCIDENT_SUMMARY, tail, n)
        self.assertEqual(promoted, INCIDENT_RESULT)
        self.assertNotIn(INCIDENT_SUMMARY, promoted)

    def test_a_non_push_adapter_resolved_via_adapter_attribute_promotes_the_report(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        api_adapter = types.SimpleNamespace(supports_async_delivery=False)
        n = types.SimpleNamespace(send_passive=True, wake_agent=True, adapter=api_adapter)
        self.assertEqual(
            wake_handoff_with_result(INCIDENT_SUMMARY, tail, n),
            INCIDENT_RESULT,
        )

    def test_an_api_server_platform_fallback_promotes_the_report(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        n = types.SimpleNamespace(send_passive=True, wake_agent=True, platform_str="api_server")
        self.assertEqual(
            wake_handoff_with_result(INCIDENT_SUMMARY, tail, n),
            INCIDENT_RESULT,
        )

    def test_a_wake_only_subscription_promotes_the_full_report_on_push_adapters(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        n = types.SimpleNamespace(send_passive=False, wake_agent=True, is_push_adapter=True)
        self.assertEqual(
            wake_handoff_with_result(INCIDENT_SUMMARY, tail, n),
            INCIDENT_RESULT,
        )

    def test_a_notify_only_subscription_leaves_wake_handoff_alone(self):
        tail = notifier_tail(INCIDENT_SUMMARY, _Task(INCIDENT_RESULT))
        n = types.SimpleNamespace(send_passive=True, wake_agent=False, is_push_adapter=False)
        self.assertEqual(
            wake_handoff_with_result(INCIDENT_SUMMARY, tail, n),
            INCIDENT_SUMMARY,
        )

    def test_an_empty_handoff_falls_back_to_wake_handoff(self):
        n = types.SimpleNamespace(send_passive=False, wake_agent=True, is_push_adapter=False)
        self.assertEqual(wake_handoff_with_result("summary only", "", n), "summary only")
        self.assertIsNone(wake_handoff_with_result(None, "", n))

    def test_a_raising_notification_cannot_wedge_the_notifier(self):
        class ExplodingNotification:
            @property
            def send_passive(self):
                raise RuntimeError("boom")

        self.assertEqual(
            wake_handoff_with_result("summary", "\n\nreport", ExplodingNotification()),
            "summary",
        )



#: Card ``t_3ba2166a`` as it actually closed on 2026-08-09: a report that meant
#: to have sections and expressed every one of them in a way Slack cannot see.
#: Block Kit renders it as three blocks — two ``section``s and one
#: undifferentiated ``rich_text`` list — against seven for the abridged
#: Markdown below, which keeps three ``header``s, a ``table`` and a ``divider``.
FLAT_RESULT = """=== Wall-Clock Delay Synthesis Report ===

Here is the high-quality analysis of the scheduling latency, active execution
time, and total wall-clock delay for the orchestrated sleep tasks.

1. TIMELINE BREAKDOWN
* Start Epoch (User's Initial Message): 1786236658.839329
* Parent Tasks Claimed/Started:
  - Sleep Task 1 (t_2b8c6e73): 1786236718 (59.16 seconds after start)
  - Sleep Task 2 (t_5372e0ed): 1786236719 (60.16 seconds after start)
  - Sleep Task 3 (t_557a2a6a): 1786236720 (61.16 seconds after start)

2. WALL-CLOCK DELAY CALCULATION
* Formula: End Epoch - Start Epoch
* Total Wall-Clock Delay: 125.798794 seconds (approx 2 minutes, 5.8 seconds)

3. ACTIVE EXECUTION TIME VS. SCHEDULING LATENCY
* Total Active Execution Time (Container Runtimes): 66.638123 seconds
  - Concurrent Sleep Phase: 24.000000 seconds
  - Synthesis Phase: 42.638123 seconds
"""

#: The same report, written the way the persona contract now asks for. Opens at
#: ``##`` and not ``#``: an H1 is a ``top-level-heading`` defect, which is the
#: tier this module warns about, so a fixture named for the well-shaped case
#: must not carry one. ``unstructured_result`` does not look at headings, which
#: is why the H1 this used to open with went unnoticed here.
STRUCTURED_RESULT = """## Wall-Clock Delay Synthesis Report

Analysis of scheduling latency, active execution time and total wall-clock delay.

## Timeline

| Event | Epoch | Offset |
| --- | ---: | ---: |
| Start (user message) | 1786236658.839 | 0.00s |
| Sleep Task 1 claimed | 1786236718 | 59.16s |

---

## Wall-clock delay

- **Formula:** End Epoch - Start Epoch
- **Total:** 125.798794 seconds (approx 2 minutes, 5.8 seconds)
"""


class UnstructuredResultTest(unittest.TestCase):
    """The observation that card ``t_3ba2166a`` would render flat.

    Log-only, so these pin the predicate rather than any change to the message.
    """

    def test_the_card_that_motivated_this_is_flagged(self):
        self.assertTrue(unstructured_result(FLAT_RESULT))

    def test_the_same_report_in_markdown_is_not(self):
        self.assertFalse(unstructured_result(STRUCTURED_RESULT))

    def test_a_short_answer_stays_quiet(self):
        self.assertFalse(unstructured_result("=== Done ===\n1. ALL GOOD"))

    def test_the_floor_is_low_enough_to_see_a_small_report(self):
        """``t_88cdceb1`` was 240 characters and ``t_c60439af`` 189.

        The floor was 600 until 2026-08-08, which put both of the cards that
        prompted this work permanently out of range. Anything at or above the
        floor must be measurable; this pins the floor itself, because raising it
        back over ~200 would silently restore the blind spot.
        """
        self.assertLessEqual(UNSTRUCTURED_MIN_CHARS, 189)
        small = "=== Timing Details ===\n" + ("value line here\n" * 12)
        self.assertGreaterEqual(len(small.strip()), UNSTRUCTURED_MIN_CHARS)
        self.assertTrue(unstructured_result(small))

    def test_long_prose_without_ascii_sections_stays_quiet(self):
        """A narrative answer has no structure to lose, so it is not a defect."""
        prose = ("No drift was found on any cluster in the fleet this morning. " * 20).strip()
        self.assertGreater(len(prose), UNSTRUCTURED_MIN_CHARS)
        self.assertFalse(unstructured_result(prose))

    def test_any_block_level_markdown_suppresses_it(self):
        for structure in ("## Section", "| a | b |", "---", "```py"):
            with self.subTest(structure=structure):
                self.assertFalse(unstructured_result(structure + "\n" + FLAT_RESULT))

    def test_a_missing_result_is_not_a_finding(self):
        for empty in (None, "", "   "):
            with self.subTest(result=empty):
                self.assertFalse(unstructured_result(empty))

    def test_delivery_logs_the_warning_but_sends_the_report_unchanged(self):
        with self.assertLogs("gateway.run", level="WARNING") as captured:
            tail = handoff_with_result("\nstatus", _Task(FLAT_RESULT))
        logged = "\n".join(captured.output)
        self.assertIn("will not render well in chat", logged)
        # The warning names the defect, so a log line is enough to tell which
        # rule fired without going back to the card.
        self.assertIn("ascii-substitute", logged)
        self.assertIn("WALL-CLOCK DELAY CALCULATION", tail)

    def test_the_warning_falls_back_when_the_shared_module_is_absent(self):
        """``gateway`` importing ``tools`` is optional, by construction.

        The richer defect list lives in ``tools/kanban_report_format.py`` and is
        imported lazily inside the warning. These tests run with no ``tools``
        package on the path at all, so this exercise *is* the fallback: the one
        defect this module can name on its own still reaches the log.
        """
        with self.assertLogs("gateway.run", level="WARNING") as captured:
            handoff_with_result("\nstatus", _Task(FLAT_RESULT))
        self.assertIn("ascii-substitute", "\n".join(captured.output))

    def test_a_structured_report_logs_nothing(self):
        logger = logging.getLogger("gateway.run")
        with self.assertNoLogs(logger, level="WARNING"):
            handoff_with_result("\nstatus", _Task(STRUCTURED_RESULT))

    def test_a_raising_result_cannot_wedge_the_delivery_path(self):
        class Exploding:
            @property
            def result(self):
                raise RuntimeError("boom")

        self.assertEqual(handoff_with_result("\nstatus", Exploding()), "\nstatus")


#: Card ``t_c781d6b0``, the sibling a reviewer read as fine: a ``###``, a lead
#: sentence, values in backticks. No defect at either level.
CLEAN_RESULT = """### Sleep Task 1 Completion

The requested sleep of 1 millisecond has been executed. Here are the recorded \
active execution details:

- **Start Unix Epoch:** `1786240527.916398`
- **End Unix Epoch:** `1786240527.9178874`
- **Elapsed Active Execution Time:** `0.001489400863647461` seconds"""

#: A heading over a bare list with raw floats: two defects, neither serious.
#: 189 characters, so comfortably over ``UNSTRUCTURED_MIN_CHARS``.
COSMETIC_RESULT = """### Sleep Task 3 Execution Details
- **Active Start (Unix Epoch):** 1786240531.1585038
- **Active End (Unix Epoch):** 1786240531.1598377
- **Active Duration:** 0.0013339519500732422 seconds"""


@contextlib.contextmanager
def _shared_defect_list_importable():
    """Make ``from tools.kanban_report_format import …`` resolve to the flat module.

    The suite deliberately runs with no ``tools`` package on the path, which is
    what exercises :func:`_log_result_shape`'s fallback. The two-level split
    only exists when the real defect list *is* importable, so this stitches the
    same file in under the name the notifier reaches for at runtime.
    """
    import kanban_report_format

    pkg = types.ModuleType("tools")
    pkg.__path__ = []
    pkg.kanban_report_format = kanban_report_format
    with mock.patch.dict(
        sys.modules,
        {"tools": pkg, "tools.kanban_report_format": kanban_report_format},
    ):
        yield


class ResultShapeLogLevelTest(unittest.TestCase):
    """Two levels, because a log line that argues about taste gets ignored.

    The review finding this answers: the notifier warned on defects nobody needs
    waking for. The answer is not to stop measuring them — it is to say them at
    the level they deserve. Delivery is unaffected either way; by the time this
    runs the card has closed and the report is already on its way.
    """

    def test_a_serious_defect_warns_and_names_the_edit(self):
        with _shared_defect_list_importable():
            with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
                tail = handoff_with_result("\nstatus", _Task(FLAT_RESULT))
        logged = "\n".join(captured.output)
        self.assertIn("ascii-substitute", logged)
        # DEFECT_ADVICE, interpolated: the reader gets the fix, not a complaint.
        self.assertIn("pipe table", logged)
        self.assertIn("WALL-CLOCK DELAY CALCULATION", tail)

    def test_a_cosmetic_defect_does_not_warn(self):
        with _shared_defect_list_importable():
            with self.assertNoLogs("gateway.run", level=logging.WARNING):
                handoff_with_result("\nstatus", _Task(COSMETIC_RESULT))

    def test_a_cosmetic_defect_is_still_recorded_at_info(self):
        # Retiring these two defects was the other way to close the finding.
        # They stay measurable: a bad report read back later still shows why.
        with _shared_defect_list_importable():
            with self.assertLogs("gateway.run", level=logging.INFO) as captured:
                handoff_with_result("\nstatus", _Task(COSMETIC_RESULT))
        logged = "\n".join(captured.output)
        self.assertIn("heading-without-prose", logged)
        self.assertIn("unquoted-numerics", logged)
        self.assertIn("cosmetic", logged)

    def test_the_structured_fixture_never_warns(self):
        """Its raw epochs are a cosmetic defect, and that is the point.

        ``STRUCTURED_RESULT`` is a report a reviewer read as fine, and under the
        shared detector it still carries ``unquoted-numerics``. Warning on it
        would be exactly the noise the finding objected to.
        """
        with _shared_defect_list_importable():
            with self.assertNoLogs("gateway.run", level=logging.WARNING):
                handoff_with_result("\nstatus", _Task(STRUCTURED_RESULT))

    def test_a_clean_report_logs_nothing_at_all(self):
        with _shared_defect_list_importable():
            with self.assertNoLogs("gateway.run", level=logging.INFO):
                handoff_with_result("\nstatus", _Task(CLEAN_RESULT))

    def test_the_fallback_treats_its_one_defect_as_serious(self):
        """Without the shared list the notifier can only see ASCII substitutes.

        That one is in ``SERIOUS_DEFECTS``, so demoting the fallback to INFO
        would silently lose the only finding this module can make unaided.
        """
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            handoff_with_result("\nstatus", _Task(FLAT_RESULT))
        self.assertIn("ascii-substitute", "\n".join(captured.output))

    def test_the_fallback_stays_quiet_on_a_cosmetic_defect(self):
        with self.assertNoLogs("gateway.run", level=logging.INFO):
            handoff_with_result("\nstatus", _Task(COSMETIC_RESULT))


class ClipBoundaryTest(unittest.TestCase):
    """The lengths at which the duplicate-delivery bug switched on.

    Under ``DEFAULT_LIMIT`` the notifier's status line is the whole report, the
    containment test in :func:`result_block` sees it, and nothing is appended.
    Over ``DEFAULT_LIMIT`` the status line is a clipped prefix — the report can
    no longer be found inside it, so the old ``handoff +=`` wiring sent the
    opening of the report and then the report. A 60-line cron catalogue arrived
    with jobs 1 to 19 printed twice.
    """

    LENGTHS = (DEFAULT_LIMIT - 1, DEFAULT_LIMIT, DEFAULT_LIMIT * 4)

    def assert_delivered_once(self, tail, body):
        opening = body.splitlines()[0]
        self.assertEqual(tail.count(body), 1, "the report itself is duplicated")
        self.assertEqual(
            tail.count(opening),
            1,
            "the report's opening lines are duplicated by the clipped status line",
        )

    def test_the_no_summary_branch_delivers_the_report_exactly_once(self):
        for length in self.LENGTHS:
            with self.subTest(length=length):
                body = report_of_length(length)
                self.assertEqual(len(body), length)
                self.assert_delivered_once(notifier_tail(None, _Task(body)), body)

    def test_the_no_summary_branch_drops_the_clip_marker_it_no_longer_needs(self):
        # Over budget the status line is discarded outright, so the reader
        # never sees a "[…]" promising more above text that is already whole.
        body = report_of_length(DEFAULT_LIMIT * 4)
        self.assertIn(ELLIPSIS, clip_handoff(body))
        self.assertNotIn(ELLIPSIS, notifier_tail(None, _Task(body)))

    def test_the_summary_branch_delivers_the_report_exactly_once(self):
        for length in self.LENGTHS:
            with self.subTest(length=length):
                body = report_of_length(length)
                tail = notifier_tail(INCIDENT_SUMMARY, _Task(body))
                self.assertNotIn(INCIDENT_SUMMARY, tail)
                self.assert_delivered_once(tail, body)

    def test_a_status_line_that_is_not_the_report_gives_way_to_it_too(self):
        # A clipped prefix of the report and a separate summary are both a
        # second copy of the verdict the report opens on.
        summary = report_of_length(DEFAULT_LIMIT * 2).replace("cron-job", "audit-step")
        body = report_of_length(DEFAULT_LIMIT * 4)
        tail = notifier_tail(summary, _Task(body))
        self.assertNotIn("audit-step-1 ", tail)
        self.assert_delivered_once(tail, body)


# =============================================================================
# The wake decision
# =============================================================================


class ResolveWakeKindsTest(unittest.TestCase):
    def setUp(self):
        # The degraded-read warnings are one-shot per process; without this
        # the first test to trip one hides it from every test after it.
        _warned_config.clear()

    def test_unset_key_keeps_upstream_behaviour(self):
        self.assertEqual(resolve_wake_kinds(loader({})), DEFAULT_WAKE_KINDS)
        self.assertEqual(resolve_wake_kinds(loader()), DEFAULT_WAKE_KINDS)

    def test_failure_only_config_drops_completed(self):
        kinds = resolve_wake_kinds(loader({"wake_on_events": FAILURE_ONLY}))
        self.assertNotIn("completed", kinds)
        self.assertEqual(set(kinds), set(FAILURE_ONLY))

    def test_explicit_empty_list_disables_the_wake(self):
        self.assertEqual(resolve_wake_kinds(loader({"wake_on_events": []})), ())

    def test_null_value_disables_the_wake(self):
        # `wake_on_events:` with nothing after it parses as None. Read that as
        # the override the user was clearly attempting, not as "unset".
        self.assertEqual(resolve_wake_kinds(loader({"wake_on_events": None})), ())

    def test_a_bare_string_is_accepted_as_one_kind(self):
        self.assertEqual(resolve_wake_kinds(loader({"wake_on_events": "crashed"})), ("crashed",))

    def test_unknown_kinds_are_dropped_and_logged(self):
        cfg = loader({"wake_on_events": ["crashed", "compleeted", "done"]})
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            kinds = resolve_wake_kinds(cfg)
        self.assertEqual(kinds, ("crashed",))
        # The typo has to be visible: an unknown kind never matches a real
        # event, so silently dropping it looks like the wake breaking on its own.
        self.assertIn("compleeted", "\n".join(captured.output))

    def test_duplicates_collapse_and_order_is_preserved(self):
        kinds = resolve_wake_kinds(loader({"wake_on_events": ["blocked", "crashed", "blocked"]}))
        self.assertEqual(kinds, ("blocked", "crashed"))

    def test_wrong_shape_falls_back_to_the_default(self):
        with self.assertLogs("gateway.run", level=logging.WARNING):
            kinds = resolve_wake_kinds(loader({"wake_on_events": {"crashed": True}}))
        self.assertEqual(kinds, DEFAULT_WAKE_KINDS)

    def test_an_unreadable_config_still_wakes_on_failures(self):
        # Failing closed here would mean a crashed card silently never
        # escalating, which is worse than an extra turn on a healthy one.
        with self.assertLogs("gateway.run", level=logging.WARNING):
            self.assertEqual(resolve_wake_kinds(loader(raises=True)), DEFAULT_WAKE_KINDS)
        _warned_config.clear()
        with self.assertLogs("gateway.run", level=logging.WARNING):
            self.assertEqual(resolve_wake_kinds(loader(not_a_dict=True)), DEFAULT_WAKE_KINDS)

    def test_a_degraded_read_says_so_instead_of_looking_like_an_unset_key(self):
        # The failure this catches is silence, not breakage: falling back to
        # DEFAULT_WAKE_KINDS is byte-for-byte what an operator who never set
        # the key gets, so an unreadable config would present as "the narrowing
        # was never configured" while the redundant turn quietly came back.
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            resolve_wake_kinds(loader(raises=True))
        joined = "\n".join(captured.output)
        self.assertIn("config unreadable", joined, "the cause must survive")
        self.assertIn("wake_on_events", joined, "the affected key must be named")

    def test_the_degraded_read_warning_does_not_repeat_every_delivery(self):
        # The notifier polls every 5s per subscription; an unconditional
        # warning here would be the loudest line in the gateway log.
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            for _ in range(20):
                resolve_wake_kinds(loader(raises=True))
        self.assertEqual(len(captured.output), 1)

    def test_an_unset_key_is_not_a_warning(self):
        # The overwhelmingly common case. Warning on it would train operators
        # to ignore the line that matters.
        logging.getLogger("gateway.run").warning("probe")
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            logging.getLogger("gateway.run").warning("probe")
            resolve_wake_kinds(loader({}))
        self.assertEqual(len(captured.output), 1)

    def test_default_set_matches_the_upstream_tuple(self):
        # If a base-image bump adds a wake kind, this test is the reminder to
        # decide whether the front door should wake for it. This is
        # ``_WAKE_KINDS`` in gateway/kanban_watchers_notifier.py at v2026.9.14;
        # verify_kanban_notifier.py checks the same equality against the real
        # module inside the image.
        self.assertEqual(
            DEFAULT_WAKE_KINDS,
            (
                "completed", "gave_up", "crashed", "timed_out", "blocked",
                "review_requested", "changes_requested", "block_loop_detected",
            ),
        )


class WakeKindsForTest(unittest.TestCase):
    def test_matches_the_upstream_expression_by_default(self):
        events = [Event("completed"), Event("commented"), Event("crashed")]
        self.assertEqual(
            wake_kinds_for(events, loader({})),
            {"completed", "crashed"},
        )

    def test_completion_alone_produces_no_wake_under_failure_only(self):
        events = [Event("completed"), Event("commented")]
        self.assertEqual(wake_kinds_for(events, loader({"wake_on_events": FAILURE_ONLY})), set())

    def test_a_failure_in_the_same_batch_still_wakes(self):
        events = [Event("completed"), Event("timed_out")]
        self.assertEqual(
            wake_kinds_for(events, loader({"wake_on_events": FAILURE_ONLY})),
            {"timed_out"},
        )

    def test_events_without_a_kind_are_ignored(self):
        self.assertEqual(wake_kinds_for([object()], loader({})), set())


class Adapter:
    def __init__(self, supports_async_delivery):
        self.supports_async_delivery = supports_async_delivery


class NonPushAdapterTest(unittest.TestCase):
    """The narrowing applies to the push path only.

    Where the notifier skips its own ``send()`` it says the wake self-post IS
    the delivery, so a narrowed set there loses the result instead of saving a
    turn.
    """

    def test_a_non_push_adapter_still_wakes_on_completion(self):
        events = [Event("completed")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(wake_kinds_for(events, cfg, adapter=Adapter(False)), {"completed"})

    def test_a_push_adapter_still_honours_the_narrowed_set(self):
        events = [Event("completed")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(wake_kinds_for(events, cfg, adapter=Adapter(True)), set())

    def test_an_adapter_that_does_not_declare_the_flag_counts_as_push(self):
        # gateway.wake.adapter_supports_push defaults a missing attribute to
        # True; reading it as non-push would restore the redundant turn on
        # every Slack and Google Chat card.
        events = [Event("completed")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(wake_kinds_for(events, cfg, adapter=object()), set())

    def test_an_explicit_empty_list_does_not_silence_the_non_push_path(self):
        # `wake_on_events: []` means "do not re-read an answer already
        # delivered". Nothing was delivered here, so there is no such answer.
        events = [Event("completed")]
        self.assertEqual(
            wake_kinds_for(events, loader({"wake_on_events": []}), adapter=Adapter(False)),
            {"completed"},
        )
        self.assertEqual(
            wake_kinds_for(events, loader({"wake_on_events": []}), adapter=Adapter(True)),
            set(),
        )

    def test_omitting_the_adapter_leaves_the_config_in_charge(self):
        # The notifier always passes it; the default keeps every other caller
        # (and the pre-existing tests above) on the documented config path.
        events = [Event("completed")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(wake_kinds_for(events, cfg), set())


# =============================================================================
# Recording a suppressed completion
# =============================================================================
#
# The incident these cover: task t_a8f58a2a completed at 19:09:43 and its
# 6,191-character report reached the Slack thread at 19:09:44, but because the
# wake was suppressed nothing entered the creator's transcript. At 19:11:30 the
# front door — whose context still ended at ``subscribed: true`` — told the user
# "You'll see the results post here as soon as the agent completes". The answer
# had been on screen for 106 seconds. Nine and three-quarter minutes later it
# finally called kanban_show.


class _Conversation:
    def __init__(self):
        self.sidecar_notes = []


class _State:
    def __init__(self):
        self.conversation = _Conversation()


class _Entry:
    def __init__(self, session_key):
        self.session_key = session_key


class _Store:
    """Stands in for ``gateway.session.SessionStore``.

    Only the id→key mapping matters here. ``verify_kanban_notifier.py`` drives
    the real store, the real ``SessionEntry`` and the real
    ``lookup_by_session_id`` inside the image.
    """

    def __init__(self, mapping=None, raises=False):
        self.mapping = mapping if mapping is not None else {"sid-1": "key-1"}
        self.raises = raises

    def lookup_by_session_id(self, session_id):
        if self.raises:
            raise RuntimeError("session store unavailable")
        if session_id not in self.mapping:
            return None
        return _Entry(self.mapping[session_id])


class _OldStore(_Store):
    """A session store predating ``lookup_by_session_id``."""

    lookup_by_session_id = None


class _Runner:
    """The four ``GatewayRunner`` members this module touches.

    The three sidecar-note methods are transcribed from ``gateway/run.py``
    (``_set_pending_turn_sidecar_notes`` / ``_consume_pending_turn_sidecar_notes``
    / ``_peek_session_state``) — including the setter's early-out on an empty
    list, which is why ``stage_note`` never hands it one.
    """

    def __init__(self, store=None):
        self.session_store = store if store is not None else _Store()
        self._sessions = {}

    def _peek_session_state(self, session_key):
        return self._sessions.get(session_key)

    def _set_pending_turn_sidecar_notes(self, session_key, notes):
        if not session_key or not notes:
            return
        self._sessions.setdefault(session_key, _State()).conversation.sidecar_notes = list(notes)

    def _consume_pending_turn_sidecar_notes(self, session_key):
        state = self._sessions.get(session_key)
        if state is None:
            return []
        staged = state.conversation.sidecar_notes
        state.conversation.sidecar_notes = []
        return list(staged)


class _Card:
    def __init__(
        self,
        session_id="sid-1",
        title="List configured cron jobs",
        status="done",
        card_id="t_a8f58a2a",
    ):
        self.session_id = session_id
        self.title = title
        self.status = status
        self.id = card_id


def sub_for(task_id="t_a8f58a2a"):
    return {"task_id": task_id, "chat_id": "D0BKGRBM6RH"}


# 2026-08-08 19:09:44 UTC — the moment the report reached the thread.
COMPLETED_AT = 1786216184.0

#: Distinguishes "the caller passed no task" from "the caller passed None",
#: which is a case the notifier has to survive and a default cannot express.
UNSET = object()


class UndeliveredOutcomeKindsTest(unittest.TestCase):
    """The review-flow kinds are governed by ``kanban.wake_on_events`` like every
    other kind, and are never recorded as a delivered result.

    The deployed config (agents/chat/config.yaml and the operator default)
    lists the four failure kinds, so on a push adapter a ``review_requested``
    card does not wake the front door. What must not follow from that is a
    note telling the creator the result was "already delivered": the card is
    waiting in ``review``, and nothing was.
    """

    def test_the_three_are_the_upstream_review_flow_kinds(self):
        self.assertEqual(
            UNDELIVERED_OUTCOME_KINDS,
            ("review_requested", "changes_requested", "block_loop_detected"),
        )
        for kind in UNDELIVERED_OUTCOME_KINDS:
            self.assertIn(kind, DEFAULT_WAKE_KINDS)

    def test_review_requested_does_not_wake_on_a_push_adapter_under_the_four_kind_config(self):
        events = [Event("review_requested")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(wake_kinds_for(events, cfg, adapter=Adapter(True)), set())

    def test_the_config_governs_every_review_flow_kind_on_the_push_path(self):
        for kind in UNDELIVERED_OUTCOME_KINDS:
            for kanban in ({"wake_on_events": FAILURE_ONLY}, {"wake_on_events": []},
                           {"wake_on_events": None}):
                self.assertEqual(
                    wake_kinds_for([Event(kind)], loader(kanban), adapter=Adapter(True)),
                    set(),
                    (kind, kanban),
                )
            # Unset, the default set applies and upstream's behaviour holds.
            self.assertEqual(
                wake_kinds_for([Event(kind)], loader({}), adapter=Adapter(True)), {kind}
            )
            self.assertEqual(
                wake_kinds_for([Event(kind)], loader({"wake_on_events": [kind]}),
                               adapter=Adapter(True)),
                {kind},
            )

    def test_review_requested_wakes_where_no_ping_was_sent(self):
        events = [Event("review_requested")]
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        self.assertEqual(
            wake_kinds_for(events, cfg, adapter=Adapter(False)), {"review_requested"}
        )
        self.assertEqual(
            wake_kinds_for(events, cfg, adapter=Adapter(True), passive_delivered=False),
            {"review_requested"},
        )

    def test_the_configured_set_is_still_what_the_operator_wrote(self):
        self.assertEqual(
            set(resolve_wake_kinds(loader({"wake_on_events": FAILURE_ONLY}))),
            set(FAILURE_ONLY),
        )

    def test_a_review_flow_kind_is_never_reported_as_suppressed(self):
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        for kind in UNDELIVERED_OUTCOME_KINDS:
            events = [Event(kind)]
            woken = wake_kinds_for(events, cfg, adapter=Adapter(True))
            self.assertEqual(woken, set(), kind)
            self.assertEqual(suppressed_kinds(events, woken), set(), kind)
        events = [Event("completed"), Event("review_requested")]
        self.assertEqual(suppressed_kinds(events, set()), {"completed"})

    def test_no_completion_note_is_staged_for_a_review_handoff(self):
        _warned_config.clear()
        runner = _Runner()
        for kind in UNDELIVERED_OUTCOME_KINDS:
            staged = note_suppressed_completion(
                runner, [Event(kind)], set(), _Card(), sub_for(), "", now=COMPLETED_AT
            )
            self.assertFalse(staged, kind)
        self.assertEqual(runner._sessions, {})

    def test_the_four_configured_kinds_behave_as_before(self):
        cfg = loader({"wake_on_events": FAILURE_ONLY})
        for kind in FAILURE_ONLY:
            self.assertEqual(wake_kinds_for([Event(kind)], cfg, adapter=Adapter(True)), {kind})
        self.assertEqual(wake_kinds_for([Event("completed")], cfg, adapter=Adapter(True)), set())
        self.assertEqual(
            suppressed_kinds([Event("completed")], wake_kinds_for([Event("completed")], cfg)),
            {"completed"},
        )


class SuppressedKindsTest(unittest.TestCase):
    def test_a_dropped_completion_is_suppressed(self):
        events = [Event("completed"), Event("commented")]
        self.assertEqual(suppressed_kinds(events, set()), {"completed"})

    def test_a_kind_that_still_wakes_is_not_suppressed(self):
        # The wake enters the transcript itself, so it needs no marker.
        events = [Event("completed"), Event("crashed")]
        self.assertEqual(suppressed_kinds(events, {"crashed"}), {"completed"})
        self.assertEqual(suppressed_kinds(events, {"completed", "crashed"}), set())

    def test_upstream_behaviour_suppresses_nothing(self):
        events = [Event("completed"), Event("crashed")]
        woken = wake_kinds_for(events, loader({}))
        self.assertEqual(suppressed_kinds(events, woken), set())

    def test_non_terminal_kinds_are_never_suppressed(self):
        # archived/unblocked are silent by design upstream, not dropped by us.
        for kind in ("commented", "archived", "unblocked", "status"):
            self.assertEqual(suppressed_kinds([Event(kind)], set()), set())

    def test_the_failure_only_config_suppresses_exactly_completion(self):
        events = [Event("completed"), Event("timed_out")]
        woken = wake_kinds_for(events, loader({"wake_on_events": FAILURE_ONLY}))
        self.assertEqual(suppressed_kinds(events, woken), {"completed"})

    def test_junk_inputs_do_not_raise(self):
        self.assertEqual(suppressed_kinds([], None), set())
        self.assertEqual(suppressed_kinds(None, set()), set())
        self.assertEqual(suppressed_kinds([object()], set()), set())


class CompletionNoteTest(unittest.TestCase):
    def note(self, **kw):
        kw.setdefault("kinds", {"completed"})
        kw.setdefault("now", COMPLETED_AT)
        return completion_note(kw.pop("task_id", "t_a8f58a2a"), **kw)

    def test_it_names_the_card_and_the_outcome(self):
        note = self.note(title="List configured cron jobs", status="done")
        self.assertIn("t_a8f58a2a", note)
        self.assertIn("List configured cron jobs", note)
        self.assertIn("completed", note)
        self.assertIn("done", note)

    def test_it_carries_the_time_the_card_finished(self):
        # The gap is the whole complaint: the user waited 9m46s for an answer
        # that was already on screen. A bare "it finished" leaves the agent
        # unable to say how stale its own silence was.
        self.assertIn("2026-08-08 19:09:44 UTC", self.note())

    def test_it_contradicts_the_still_running_guess_explicitly(self):
        # The front door's context ends at `subscribed: true`, so absent a
        # statement to the contrary its default inference is "still running" —
        # which is exactly what it told the user at 19:11:30.
        self.assertIn("NOT still running", self.note())

    def test_it_says_the_result_was_already_delivered(self):
        # Otherwise the marker's own fix is to re-post a 6,191-character report
        # the user is already looking at.
        self.assertIn("already delivered", self.note())

    def test_it_explains_why_the_transcript_has_no_record(self):
        # Without this the agent sees a note contradicted by its own history
        # and has no way to tell which to believe.
        self.assertIn("appears earlier in this transcript", self.note())

    def test_it_points_at_the_tool_that_returns_the_content(self):
        self.assertIn("kanban_show", self.note())

    def test_a_non_default_board_is_named_so_the_lookup_can_succeed(self):
        self.assertIn("(board infra)", self.note(board="infra"))
        self.assertNotIn("board", self.note(board=""))

    def test_every_note_starts_with_the_signature(self):
        for kw in ({}, {"title": ""}, {"status": ""}, {"task_id": ""}):
            self.assertTrue(self.note(**kw).startswith(NOTE_SIGNATURE))

    def test_a_runaway_title_is_clipped_on_a_token_boundary(self):
        # Titles are user-supplied and land in a note that rides the next user
        # message, so an unbounded one is charged to the creator's next turn.
        url = "https://github.com/gke-agentic/adamparco-infra/issues/30"
        note = self.note(title="word " * 400 + url)
        self.assertLess(len(note), 900)
        # Same contract as the status line: a severed link is a dead link, so
        # the URL is dropped whole rather than cut.
        self.assertIn(ELLIPSIS + '")', note)
        self.assertNotIn("github.com", note)

    def test_a_missing_title_is_omitted_rather_than_rendered_empty(self):
        self.assertNotIn('("")', self.note(title=""))
        self.assertNotIn('("None")', self.note(title=None))

    def test_multiple_suppressed_kinds_are_listed_deterministically(self):
        note = self.note(kinds={"timed_out", "completed"})
        self.assertIn("completed, timed_out", note)


class NoteSuppressedCompletionTest(unittest.TestCase):
    def setUp(self):
        _warned_config.clear()
        self.runner = _Runner()

    def record(self, runner=None, events=None, woken=None, task=UNSET, **kw):
        return note_suppressed_completion(
            runner if runner is not None else self.runner,
            events if events is not None else [Event("completed")],
            woken if woken is not None else set(),
            _Card() if task is UNSET else task,
            kw.pop("sub", None) or sub_for(),
            kw.pop("board", ""),
            now=kw.pop("now", COMPLETED_AT),
        )

    # -- the incident ------------------------------------------------------

    def test_the_creators_next_turn_learns_the_card_finished(self):
        self.assertTrue(self.record())
        notes = self.runner._consume_pending_turn_sidecar_notes("key-1")
        self.assertEqual(len(notes), 1)
        self.assertIn("t_a8f58a2a", notes[0])
        self.assertIn("NOT still running", notes[0])

    def test_the_marker_is_one_shot(self):
        # A note replayed on every later turn would be worse than no note: the
        # front door would keep announcing a card it already reported.
        self.record()
        self.assertTrue(self.runner._consume_pending_turn_sidecar_notes("key-1"))
        self.assertEqual(self.runner._consume_pending_turn_sidecar_notes("key-1"), [])

    def test_the_marker_lands_on_the_key_not_the_session_id(self):
        # task.session_id is the persisted id; per-turn state is keyed by the
        # session key. Writing to the id would be a silent no-op forever.
        self.record()
        self.assertIn("key-1", self.runner._sessions)
        self.assertNotIn("sid-1", self.runner._sessions)

    def test_nothing_is_recorded_when_the_wake_still_fires(self):
        self.assertFalse(self.record(woken={"completed"}))
        self.assertEqual(self.runner._sessions, {})

    def test_an_unconfigured_gateway_records_nothing_at_all(self):
        # kanban.wake_on_events unset ⇒ upstream wake set ⇒ nothing suppressed.
        events = [Event("completed"), Event("crashed")]
        self.assertFalse(self.record(events=events, woken=wake_kinds_for(events, loader({}))))
        self.assertEqual(self.runner._sessions, {})

    def test_a_failure_only_gateway_records_the_completion(self):
        events = [Event("completed")]
        woken = wake_kinds_for(events, loader({"wake_on_events": FAILURE_ONLY}))
        self.assertTrue(self.record(events=events, woken=woken))

    # -- independence from the subscription --------------------------------

    def test_the_marker_survives_the_subscription_being_deleted(self):
        # On a terminal event the notifier calls _kanban_unsub moments later
        # and the row is gone. The note is gateway session state and never
        # referred to the row, so deleting it changes nothing.
        sub = sub_for()
        self.record(sub=sub)
        sub.clear()  # what _kanban_unsub amounts to, from the note's point of view
        notes = self.runner._consume_pending_turn_sidecar_notes("key-1")
        self.assertIn("t_a8f58a2a", notes[0])

    # -- sharing the list with upstream ------------------------------------

    def test_upstreams_own_notes_are_not_clobbered(self):
        # _set_pending_turn_sidecar_notes assigns the whole list. The auto-reset
        # notice tells the agent its history is gone; losing it to a kanban
        # marker would be a strictly worse bug than the one being fixed.
        reset = "[System note: The user's previous session expired due to inactivity...]"
        self.runner._set_pending_turn_sidecar_notes("key-1", [reset])
        self.record()
        notes = self.runner._consume_pending_turn_sidecar_notes("key-1")
        self.assertIn(reset, notes)
        self.assertEqual(len(notes), 2)

    def test_the_same_card_is_never_recorded_twice(self):
        self.assertTrue(self.record())
        self.assertFalse(self.record())
        self.assertEqual(len(self.runner._consume_pending_turn_sidecar_notes("key-1")), 1)

    def test_a_card_id_that_prefixes_another_is_still_recorded(self):
        # Dedupe matches on the id plus a trailing space. Without the space,
        # t_a8 finishing first would silence t_a8f58a2a.
        self.assertTrue(self.record(sub=sub_for("t_a8")))
        self.assertTrue(self.record(sub=sub_for("t_a8f58a2a")))
        notes = self.runner._consume_pending_turn_sidecar_notes("key-1")
        self.assertEqual(len(notes), 2)

    def test_our_notes_are_capped_and_upstreams_are_not_evicted(self):
        reset = "[System note: The user's previous session expired...]"
        self.runner._set_pending_turn_sidecar_notes("key-1", [reset])
        for i in range(MAX_NOTES + 4):
            self.record(sub=sub_for(f"t_{i}"))
        notes = self.runner._consume_pending_turn_sidecar_notes("key-1")
        self.assertIn(reset, notes)
        self.assertEqual(len(notes), MAX_NOTES + 1)
        # The most recent completions are the ones kept.
        self.assertTrue(any(f"t_{MAX_NOTES + 3} " in n for n in notes))
        self.assertFalse(any("t_0 " in n for n in notes))

    # -- fail-soft ---------------------------------------------------------

    def test_a_card_with_no_creator_session_records_nothing(self):
        # Cron and CLI cards have no gateway session to tell.
        self.assertFalse(self.record(task=_Card(session_id=None)))
        self.assertEqual(self.runner._sessions, {})

    def test_a_rotated_or_unknown_session_records_nothing(self):
        self.assertFalse(self.record(task=_Card(session_id="sid-gone")))
        self.assertEqual(self.runner._sessions, {})

    def test_a_raising_session_store_does_not_break_delivery(self):
        runner = _Runner(_Store(raises=True))
        with self.assertLogs("gateway.run", level=logging.WARNING):
            self.assertFalse(self.record(runner=runner))

    def test_a_store_without_the_lookup_says_so_once(self):
        runner = _Runner(_OldStore())
        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            for _ in range(20):
                self.record(runner=runner)
        # The notifier polls every 5s; a per-delivery warning would be the
        # loudest line in the log.
        self.assertEqual(len(captured.output), 1)
        self.assertIn("lookup_by_session_id", "\n".join(captured.output))

    def test_a_runner_without_the_sidecar_channel_says_so_once(self):
        class _Bare(_Runner):
            _set_pending_turn_sidecar_notes = None

        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            for _ in range(20):
                self.record(runner=_Bare())
        self.assertEqual(len(captured.output), 1)
        self.assertIn("_set_pending_turn_sidecar_notes", "\n".join(captured.output))

    def test_a_missing_task_row_does_not_raise(self):
        self.assertFalse(self.record(task=None))

    def test_an_exploding_task_row_does_not_raise(self):
        class Exploding:
            @property
            def session_id(self):
                raise RuntimeError("boom")

        with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
            self.assertFalse(self.record(task=Exploding()))
        # The card id has to survive into the warning or the line is unactionable.
        self.assertIn("t_a8f58a2a", "\n".join(captured.output))

    def test_a_successful_record_is_logged_at_info(self):
        # On a narrowed gateway this is the only evidence the creator was told
        # anything; at debug it would be invisible in production.
        with self.assertLogs("gateway.run", level=logging.INFO) as captured:
            self.record()
        joined = "\n".join(captured.output)
        self.assertIn("t_a8f58a2a", joined)
        self.assertIn("key-1", joined)


class CreatorSessionKeyTest(unittest.TestCase):
    def setUp(self):
        _warned_config.clear()

    def test_it_resolves_the_key_behind_the_persisted_id(self):
        runner = _Runner(_Store({"sid-1": "agent:main:slack:dm:T0:D0:1786216044.637229"}))
        self.assertEqual(
            creator_session_key(runner, _Card()),
            "agent:main:slack:dm:T0:D0:1786216044.637229",
        )

    def test_an_entry_without_a_key_resolves_to_nothing(self):
        runner = _Runner(_Store({"sid-1": ""}))
        self.assertEqual(creator_session_key(runner, _Card()), "")

    def test_a_blank_session_id_is_debug_not_a_warning(self):
        # Cron and CLI cards are the common case, not a fault; warning here
        # would put a line in the log every five seconds on a busy board.
        with self.assertLogs("gateway.run", level=logging.DEBUG) as captured:
            self.assertEqual(creator_session_key(_Runner(), _Card(session_id="")), "")
        self.assertEqual([r.levelno for r in captured.records], [logging.DEBUG])

    def test_an_unresolvable_session_id_is_debug_not_a_warning(self):
        with self.assertLogs("gateway.run", level=logging.DEBUG) as captured:
            self.assertEqual(creator_session_key(_Runner(), _Card(session_id="sid-gone")), "")
        self.assertEqual([r.levelno for r in captured.records], [logging.DEBUG])


# =============================================================================
# Storing the report for the reply
# =============================================================================

#: What a Cluster Agent completes an event-triage card with — the shape
#: `session_kv_server._triage_task_body` asks for, abridged.
TRIAGE_REPORT = """\
## What's wrong

The `checkout` deployment cannot schedule: every replica is Pending.

## Why

- The pod requests 8Gi and every node in `default-pool` has 4Gi allocatable
  (`kubectl describe node` → `Allocatable: memory: 3910Mi`).

## What to do

- **Option A (Right-size the request):** drop `resources.requests.memory` to 2Gi.
- **Option B (Add a larger node pool):** create an `e2-standard-8` pool.
- ✅ **Recommended: Option A** — no new capacity to pay for or drain later.
"""

#: The other common completion: a card that did its job and has nothing to
#: apply. Storing this would shadow a real report in the same thread for the
#: whole of CLEANUP_TTL_DAYS, because POST /v1/incidents keeps the first row.
STATUS_ONLY_RESULT = "Checked all 14 clusters. No configuration drift found."


def sub_with_thread(chat_id="D0BKGRBM6RH", thread_id="1786216044.637229"):
    """A subscription row after kanban_event_routing substituted a chat route."""
    return {"task_id": "t_a8f58a2a", "chat_id": chat_id, "thread_id": thread_id}


@contextlib.contextmanager
def captured_post(fail=None):
    """Intercept the loopback POST and collect the urllib Requests it made."""
    posted = []

    def _urlopen(request, timeout=None):
        posted.append(request)
        if fail is not None:
            raise fail
        return contextlib.nullcontext()

    with mock.patch("kanban_notifier.urllib.request.OpenerDirector.open", side_effect=_urlopen):
        yield posted


def posted_body(request):
    return json.loads(request.data.decode())


class ActionableReportTest(unittest.TestCase):
    """The gate on which completions get an `incidents` row."""

    def test_a_triage_report_is_actionable(self):
        self.assertTrue(actionable_report(TRIAGE_REPORT))

    def test_a_status_line_is_not(self):
        # The failure this gate exists for. INSERT OR IGNORE keeps the first
        # report per thread, so a status line stored here is not a wasted row —
        # it is the row a later real report cannot replace.
        self.assertFalse(actionable_report(STATUS_ONLY_RESULT))

    def test_a_single_option_report_is_actionable(self):
        # The shape with no letter in it at all. One sound fix is not "Option
        # A" — the template drops the letter and the Recommended line with it,
        # leaving the call to action as the only thing under the heading. The
        # reply it invites is a bare "apply", which is exactly the reply that
        # needs the row: nothing in the words themselves says which report.
        self.assertTrue(
            actionable_report(
                "## What to do\n\n"
                "- **Proposed fix (Bump the limit):** raise it to 2Gi.\n"
                "- **To authorize:** reply **'apply'** to open a GitOps Pull "
                "Request with this fix.\n"
            )
        )

    def test_the_heading_alone_is_not_enough(self):
        self.assertFalse(actionable_report("## What to do\n\n- Restart the pod.\n"))

    def test_a_call_to_action_above_the_heading_does_not_count(self):
        # The unlettered half of the "under it is literal" rule below. A card
        # quoting an older report's call to action in its prose has nothing of
        # its own to apply, and would take the thread's one INSERT OR IGNORE
        # slot from the report that has.
        self.assertFalse(
            actionable_report(
                "## Why\n\nThe **To authorize:** bullet went unanswered.\n\n"
                "## What to do\n\n- Escalate to the service owner.\n"
            )
        )

    def test_an_option_named_above_the_heading_does_not_count(self):
        # A report whose "What to do" holds only unlettered bullets, but which
        # quotes an earlier report's Option A further up. Searching the whole
        # body would take the thread's one INSERT OR IGNORE slot on a report
        # with nothing to apply, and hold it against the one that has.
        self.assertFalse(
            actionable_report(
                "## Why\n\nThe fix applied as Option A last week has regressed.\n\n"
                "## What to do\n\n- Escalate to the service owner.\n"
            )
        )

    def test_the_word_option_in_prose_is_not_a_label(self):
        # Lowercase, and no heading: an ordinary sentence, not a labelled bullet.
        self.assertFalse(
            actionable_report("There is no good option here; escalate to the owner.")
        )

    def test_authorize_in_prose_is_not_a_call_to_action(self):
        # The counterpart for the unlettered shape. "to authorize" turns up in
        # ordinary remediation prose, and a card that merely mentions it offers
        # a reply nothing to act on — but would still take the thread's one
        # INSERT OR IGNORE slot from the triage report that follows. The colon
        # is what separates the template's bullet label from the preposition.
        self.assertFalse(
            actionable_report(
                "## What to do\n\n"
                "- Escalate to the service owner to authorize the quota increase.\n"
            )
        )

    def test_the_call_to_action_counts_however_it_is_emphasised(self):
        # The template writes **To authorize:** with the colon inside the
        # emphasis, but an agent reproducing a **Label:** bullet moves the
        # marker as readily as not, and italic and __-bold say the same thing.
        # Matching only the template's spelling fails these silently: the
        # single-option shape has no lettered option to fall back on, so the
        # report is delivered, no row is written, and the "apply" it invites
        # arrives with nothing attached.
        for label in (
            "**To authorize:**",
            "**To authorize**:",
            "*To authorize*:",
            "__To authorize__:",
            "To authorize:",
        ):
            with self.subTest(label=label):
                self.assertTrue(
                    actionable_report(
                        "## What to do\n\n"
                        "- **Proposed fix (Bump the limit):** raise it to 2Gi.\n"
                        "- %s reply **'apply'** to open a GitOps Pull Request "
                        "with this fix.\n" % label
                    )
                )

    def test_an_empty_or_missing_result_is_not_actionable(self):
        for result in (None, "", "   ", 0):
            self.assertFalse(actionable_report(result), result)

    def test_the_shared_table_of_reports(self):
        # The table session_kv_server, incident_context and the A2A gateway's
        # ActionableReport are tested on too, so their copies of this check
        # answer as this one does.
        table = json.loads(
            (
                Path(__file__).resolve().parents[3]
                / "agents/platform/plugins/incident_context/testdata/actionable_reports.json"
            ).read_text(encoding="utf-8")
        )
        self.assertTrue(table["cases"])
        for case in table["cases"]:
            with self.subTest(case["name"]):
                self.assertEqual(actionable_report(case["report"]), case["actionable"])

    def test_the_triage_report_corpus(self):
        # The reports in the triage persona's formats, which lib.ActionableReport,
        # incident_context and the bench delivery-contract test read too.
        corpus = json.loads(
            (Path(__file__).resolve().parents[3] / "agents/triage/testdata/triage_reports.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(corpus["cases"])
        for case in corpus["cases"]:
            with self.subTest(case["name"]):
                self.assertEqual(actionable_report(case["text"]), case["actionable"])


class StoreIncidentReportTest(unittest.TestCase):
    def test_a_completed_triage_report_is_stored_against_its_thread(self):
        with captured_post() as posted:
            self.assertTrue(
                store_incident_report(
                    Event("completed"),_Task(TRIAGE_REPORT), sub_with_thread()
                )
            )
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0].full_url, "http://127.0.0.1:8699/v1/incidents")
        self.assertEqual(posted[0].get_method(), "POST")
        body = posted_body(posted[0])
        self.assertEqual(body["chat_id"], "D0BKGRBM6RH")
        self.assertEqual(body["thread_id"], "1786216044.637229")
        # The whole report, not the status line: "apply Option B" has to resolve
        # to the option, and the option is three quarters of the way down.
        self.assertIn("Option B (Add a larger node pool)", body["report"])

    def test_the_row_is_named_kanban_triage(self):
        # An `apply` acts only on rows whose source is on the apply list
        # (session_kv_server.INCIDENT_APPLY_SOURCES); this is the source on it.
        with captured_post() as posted:
            store_incident_report(
                Event("completed"), _Task(TRIAGE_REPORT), sub_with_thread()
            )
        body = posted_body(posted[0])
        self.assertEqual(body["source"], "kanban-triage")
        self.assertNotIn("replace", body, "the thread keeps its first report")

    def test_the_api_key_is_sent(self):
        # Every /v1/incidents route is authenticated. Without the header the
        # POST is a 401 that this function would swallow as a warning, and the
        # row would never exist — the exact failure being fixed, one layer over.
        with mock.patch.dict(os.environ, {"SESSION_KV_API_KEY": "s3cret"}):
            with captured_post() as posted:
                store_incident_report(
                    Event("completed"),_Task(TRIAGE_REPORT), sub_with_thread()
                )
        self.assertEqual(posted[0].get_header("Authorization"), "Bearer s3cret")

    def test_a_status_only_card_stores_nothing(self):
        with captured_post() as posted:
            self.assertFalse(
                store_incident_report(
                    Event("completed"),_Task(STATUS_ONLY_RESULT), sub_with_thread()
                )
            )
        self.assertEqual(posted, [])

    def test_a_status_only_card_does_not_warn(self):
        # Most cards look like this. A warning here would put a line in the log
        # for every ordinary completion on every board.
        with captured_post():
            with self.assertLogs("gateway.run", level=logging.DEBUG) as captured:
                store_incident_report(
                    Event("completed"),_Task(STATUS_ONLY_RESULT), sub_with_thread()
                )
        self.assertEqual([r.levelno for r in captured.records], [logging.DEBUG])

    def test_a_non_terminal_or_failed_card_stores_nothing(self):
        for kind in ("commented", "crashed", "gave_up", "timed_out", "blocked"):
            with captured_post() as posted:
                self.assertFalse(
                    store_incident_report(
                        Event(kind), _Task(TRIAGE_REPORT), sub_with_thread()
                    ),
                    kind,
                )
            self.assertEqual(posted, [], kind)

    def test_the_commented_event_of_a_completed_delivery_stores_nothing(self):
        # The call site runs once per event, inside `for ev in d["events"]:`.
        # A delivery bundling [commented, completed] reaches this function
        # twice; only the second one has sent the report. Deciding from the
        # delivery's whole kind set would store the row on the first pass,
        # before the report the row claims the reader has was posted.
        with captured_post() as posted:
            self.assertFalse(
                store_incident_report(
                    Event("commented"), _Task(TRIAGE_REPORT), sub_with_thread()
                )
            )
        self.assertEqual(posted, [])

    def test_a_wake_only_subscription_stores_nothing(self):
        # delivery_mode="wake" wakes the agent and posts nothing in the thread.
        # There is no delivered report to reply to, and a row written anyway
        # would prepend a report the user never saw to their next message for
        # the whole of the table's retention window.
        with captured_post() as posted:
            with self.assertLogs("gateway.run", level=logging.DEBUG) as captured:
                self.assertFalse(
                    store_incident_report(
                        Event("completed"),
                        _Task(TRIAGE_REPORT),
                        sub_with_thread(),
                        posted=False,
                    )
                )
        self.assertEqual(posted, [])
        self.assertEqual([r.levelno for r in captured.records], [logging.DEBUG])

    def test_an_unthreaded_delivery_warns(self):
        # The by-thread lookup is keyed on both halves, so a report delivered to
        # the channel body can never be found again. Failing open is right;
        # failing open silently is the bug this whole change is about.
        with captured_post() as posted:
            with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
                self.assertFalse(
                    store_incident_report(
                        Event("completed"),
                        _Task(TRIAGE_REPORT),
                        sub_with_thread(thread_id=""),
                    )
                )
        self.assertEqual(posted, [])
        self.assertIn("t_a8f58a2a", captured.output[0])

    def test_a_failed_post_warns_and_does_not_raise(self):
        # An exception escaping here reaches the notifier tick, which rewinds
        # the cursor and re-posts a report the user has already read.
        with captured_post(fail=OSError("connection refused")) as posted:
            with self.assertLogs("gateway.run", level=logging.WARNING) as captured:
                self.assertFalse(
                    store_incident_report(
                        Event("completed"),_Task(TRIAGE_REPORT), sub_with_thread()
                    )
                )
        self.assertEqual(len(posted), 1)
        self.assertIn("t_a8f58a2a", captured.output[0])
        self.assertIn("1786216044.637229", captured.output[0])

    def test_a_hostile_task_object_does_not_raise(self):
        class Exploding:
            @property
            def result(self):
                raise RuntimeError("no result for you")

        with captured_post() as posted:
            with self.assertLogs("gateway.run", level=logging.WARNING):
                self.assertFalse(
                    store_incident_report(
                        Event("completed"),Exploding(), sub_with_thread()
                    )
                )
        self.assertEqual(posted, [])

    def test_a_missing_task_or_subscription_does_not_raise(self):
        with captured_post() as posted:
            self.assertFalse(store_incident_report(Event("completed"), None, None))
        self.assertEqual(posted, [])

    def test_an_oversized_report_is_stored_at_the_delivered_length(self):
        # Storing more than the reader was shown would let the agent answer
        # about options that never reached the thread.
        body = TRIAGE_REPORT + "\n" + ("filler line\n" * 5000)
        self.assertGreater(len(body), RESULT_LIMIT)
        with captured_post() as posted:
            store_incident_report(Event("completed"), _Task(body), sub_with_thread())
        self.assertLessEqual(len(posted_body(posted[0])["report"]), RESULT_LIMIT)

    def test_a_stored_report_says_so_at_info(self):
        # The only positive evidence in the log that turn ② is reachable.
        with captured_post():
            with self.assertLogs("gateway.run", level=logging.INFO) as captured:
                store_incident_report(
                    Event("completed"),_Task(TRIAGE_REPORT), sub_with_thread()
                )
        self.assertEqual([r.levelno for r in captured.records], [logging.INFO])
        self.assertIn("t_a8f58a2a", captured.output[0])


# =============================================================================
# Section 6: quieter delivery on Slack behind KAGE_SLACK_UX
# =============================================================================


class _SlackUxFlag:
    """Fakes ``gateway.slack_ux_reactions`` in ``sys.modules`` with ``enabled()``.

    ``None`` removes the module, which is an image built without it.
    """

    def __init__(self, test, on):
        if on is None:
            modules = {"gateway": None, "gateway.slack_ux_reactions": None}
        else:
            fake = types.SimpleNamespace(enabled=lambda: on)
            modules = {"gateway": types.SimpleNamespace(slack_ux_reactions=fake),
                       "gateway.slack_ux_reactions": fake}
        patcher = mock.patch.dict(sys.modules, modules)
        patcher.start()
        test.addCleanup(patcher.stop)


HEAD = "[kage-management] @platform Kanban t_1d5250e4"
TITLE = "checkout-gateway restarts in seeded-reliability"
HANDOFF = "\nBoth pods have been up for 45h on seeded-a.\n\n---\nReport body"


def upstream_completion(head, title, handoff):
    """Upstream ``_fmt_completed``'s message, spelled as its f-string."""
    return f"✔ {head} done — {title}{handoff}"


def kanban_notifier_envs():
    import kanban_notifier

    return tuple(kanban_notifier.GATEWAY_PLATFORM_ENVS)


class CompletionTextTest(unittest.TestCase):
    def test_the_head_line_constant_is_upstreams(self):
        self.assertEqual(COMPLETION_HEAD.format(head=HEAD, title=TITLE),
                         upstream_completion(HEAD, TITLE, ""))

    def test_flag_off_is_upstreams_message_on_every_platform(self):
        _SlackUxFlag(self, False)
        for platform in ("slack", "google_chat", None):
            for handoff in (HANDOFF, ""):
                self.assertEqual(
                    completion_text(HEAD, TITLE, handoff, platform),
                    upstream_completion(HEAD, TITLE, handoff),
                )

    def test_an_image_without_the_reactions_module_reads_as_flag_off(self):
        _SlackUxFlag(self, None)
        self.assertEqual(completion_text(HEAD, TITLE, HANDOFF, "slack"),
                         upstream_completion(HEAD, TITLE, HANDOFF))

    def test_flag_on_leaves_other_platforms_alone(self):
        # Under today Google Chat is Hermes's own adapter, which takes text as upstream wrote it.
        _SlackUxFlag(self, True)
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertEqual(completion_text(HEAD, TITLE, HANDOFF, "google_chat"),
                             upstream_completion(HEAD, TITLE, HANDOFF))

    def test_flag_on_shapes_google_chat_under_next_as_slack(self):
        # Under next the gateway lays the report out on Google Chat, so its head line
        # goes as on Slack: the report's own first sentence is the headline.
        _SlackUxFlag(self, True)
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "google_chat", "A2A_NOTIFY_CONVERSATIONS": "google_chat"}):
            self.assertEqual(completion_text(HEAD, TITLE, HANDOFF, "google_chat"),
                             completion_text(HEAD, TITLE, HANDOFF, "slack"))

    def test_the_gateway_env_names_are_the_notify_modules(self):
        # kanban_notifier reads the two variables by name (kanban_chat_notify needs Hermes to
        # import), so the names are read off that module's source here to keep the two in step.
        source = ast.parse((Path(__file__).with_name("kanban_chat_notify.py")).read_text(encoding="utf-8"))
        names = {
            node.targets[0].id: node.value.value
            for node in source.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in ("NOTIFY_PLATFORM_ENV", "NOTIFY_CONVERSATIONS_ENV")
        }
        self.assertEqual(kanban_notifier_envs(), (names["NOTIFY_PLATFORM_ENV"], names["NOTIFY_CONVERSATIONS_ENV"]))

    def test_the_gateway_serves_every_platform_a_list_names(self):
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "google_chat,slack", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertTrue(gateway_serves("google_chat"))
            self.assertTrue(gateway_serves("slack"))
            self.assertFalse(gateway_serves("discord"))
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": "slack, google_chat"}):
            self.assertTrue(gateway_serves("google_chat"))
            self.assertTrue(gateway_serves("slack"))

    def test_chat_ux_is_on_for_google_chat_only_where_the_gateway_serves_it(self):
        # Under spec.mode: next the gateway lays chat messages out on Google Chat, so the
        # cards' layouts go to it as to Slack; under today (nothing served) it takes text.
        _SlackUxFlag(self, True)
        served = {"A2A_NOTIFY_PLATFORM": "google_chat", "A2A_NOTIFY_CONVERSATIONS": "google_chat"}
        with mock.patch.dict(os.environ, served):
            self.assertTrue(chat_ux_on("google_chat"))
            self.assertTrue(chat_ux_on("slack"))
            self.assertFalse(chat_ux_on("discord"))
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "slack", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertFalse(chat_ux_on("google_chat"), "the gateway holds Slack: Google Chat is Hermes's, which takes text")
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertFalse(chat_ux_on("google_chat"))
        _SlackUxFlag(self, False)
        with mock.patch.dict(os.environ, served):
            self.assertFalse(chat_ux_on("google_chat"), "the flag governs Google Chat as it governs Slack")

    def test_chat_ux_is_on_for_teams_only_where_the_gateway_serves_it(self):
        # The gateway's Teams backend (the default) renders a card's report as an
        # Adaptive Card, so the completion leads with the report, as on Slack and Google
        # Chat; the Hermes Teams adapter takes text and keeps upstream's head line.
        _SlackUxFlag(self, True)
        served = {"A2A_NOTIFY_PLATFORM": "slack,teams", "A2A_NOTIFY_CONVERSATIONS": "slack,teams"}
        with mock.patch.dict(os.environ, served):
            self.assertTrue(chat_ux_on("teams"))
            self.assertTrue(chat_ux_on("Teams"))
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "slack", "A2A_NOTIFY_CONVERSATIONS": "slack"}):
            self.assertFalse(chat_ux_on("teams"), "Teams on Hermes takes text")
        _SlackUxFlag(self, False)
        with mock.patch.dict(os.environ, served):
            self.assertFalse(chat_ux_on("teams"), "the flag governs Teams as it governs Google Chat")

    def test_a_teams_completion_leads_with_the_report_where_the_gateway_serves_it(self):
        _SlackUxFlag(self, True)
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "teams", "A2A_NOTIFY_CONVERSATIONS": "teams"}):
            text = completion_text("[default] @platform Kanban t_3a3d8871", "List managed GKE clusters", "**Seven clusters.**\n\n| a | b |", "teams")
        self.assertTrue(text.startswith("**Seven clusters.**"), text)
        self.assertNotIn("Kanban t_3a3d8871 done", text)

    def test_a_platform_no_presenter_reads_gets_no_step_line(self):
        # The [next: ...] line is plumbing: Google Chat under today, and Slack with the flag off, show the report alone.
        unserved = mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": ""})
        unserved.start()
        self.addCleanup(unserved.stop)
        stepped = HANDOFF + "\n\n[next: check seeded-a]"
        # In the image slack_moments sits beside the gateway; here the scripts directory stands in.
        scripts = mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"), *sys.path])
        scripts.start()
        self.addCleanup(scripts.stop)
        for flag, platform in ((True, "google_chat"), (False, "slack")):
            with self.subTest(platform=platform, flag=flag):
                _SlackUxFlag(self, flag)
                self.assertEqual(completion_text(HEAD, TITLE, stepped, platform),
                                 upstream_completion(HEAD, TITLE, HANDOFF).rstrip())

    def test_flag_on_slack_drops_the_head_line(self):
        _SlackUxFlag(self, True)
        text = completion_text(HEAD, TITLE, HANDOFF, "slack")
        self.assertEqual(text, HANDOFF.strip())
        self.assertNotIn("done —", text)

    def test_flag_on_slack_keeps_the_head_line_when_there_is_nothing_else(self):
        _SlackUxFlag(self, True)
        for handoff in ("", "\n  \n"):
            self.assertEqual(completion_text(HEAD, TITLE, handoff, "slack"),
                             upstream_completion(HEAD, TITLE, handoff))

    def test_a_flag_read_that_raises_reads_as_off(self):
        def boom():
            raise RuntimeError("env exploded")
        fake = types.SimpleNamespace(enabled=boom)
        with mock.patch.dict(sys.modules, {"gateway": types.SimpleNamespace(slack_ux_reactions=fake),
                                           "gateway.slack_ux_reactions": fake}):
            self.assertEqual(completion_text(HEAD, TITLE, HANDOFF, "slack"),
                             upstream_completion(HEAD, TITLE, HANDOFF))


def _sub(platform="slack", mode="notify+wake"):
    sub = {"task_id": "t_e0c1", "platform": platform, "chat_id": "C1", "thread_id": "1.2"}
    if mode is not None:
        sub["delivery_mode"] = mode
    return sub


class ExplainedByWakeTest(unittest.TestCase):
    def test_flag_on_slack_waking_failure_is_explained(self):
        _SlackUxFlag(self, True)
        for kind in EXPLAINED_KINDS:
            self.assertTrue(explained_by_wake(_sub(), kind, loader({"wake_on_events": FAILURE_ONLY})), kind)

    def test_flag_off_never_explains(self):
        _SlackUxFlag(self, False)
        for kind in EXPLAINED_KINDS:
            self.assertFalse(explained_by_wake(_sub(), kind, loader({"wake_on_events": FAILURE_ONLY})), kind)

    def test_other_platforms_are_never_explained(self):
        # Under today: Google Chat takes the failure line as text, the wake does not explain it.
        _SlackUxFlag(self, True)
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertFalse(explained_by_wake(_sub("google_chat"), "gave_up", loader({"wake_on_events": FAILURE_ONLY})))

    def test_google_chat_under_next_is_explained_as_slack(self):
        # Under next the wake's reply is laid out on Google Chat too, so the failure line
        # is held for it as on Slack rather than posted beside it.
        _SlackUxFlag(self, True)
        with mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "google_chat", "A2A_NOTIFY_CONVERSATIONS": "google_chat"}):
            self.assertTrue(explained_by_wake(_sub("google_chat"), "gave_up", loader({"wake_on_events": FAILURE_ONLY})))

    def test_completion_and_review_kinds_always_post(self):
        _SlackUxFlag(self, True)
        for kind in ("completed",) + UNDELIVERED_OUTCOME_KINDS:
            self.assertFalse(explained_by_wake(_sub(), kind, loader({})), kind)

    def test_a_subscription_that_is_not_woken_keeps_its_line(self):
        # mode="notify" (and the missing mode it defaults to) wakes nobody, so
        # the ping is the only word the thread gets on the failure.
        _SlackUxFlag(self, True)
        for mode in ("notify", None):
            self.assertFalse(explained_by_wake(_sub(mode=mode), "gave_up", loader({"wake_on_events": FAILURE_ONLY})), mode)

    def test_a_kind_the_config_does_not_wake_for_keeps_its_line(self):
        _SlackUxFlag(self, True)
        self.assertFalse(
            explained_by_wake(_sub(), "blocked", loader({"wake_on_events": ["gave_up"]}))
        )
        self.assertTrue(
            explained_by_wake(_sub(), "gave_up", loader({"wake_on_events": ["gave_up"]}))
        )

    def test_the_default_wake_set_explains_every_failure_kind(self):
        _SlackUxFlag(self, True)
        for kind in EXPLAINED_KINDS:
            self.assertTrue(explained_by_wake(_sub(), kind, loader({})), kind)
        self.assertTrue(set(EXPLAINED_KINDS) <= set(DEFAULT_WAKE_KINDS))


class _SendLog:
    """An adapter whose ``send`` records each call, raising or failing on request.

    ``outcome`` answers every call; ``outcomes``, when given, answers the calls
    in order and then falls back to ``outcome``.
    """

    def __init__(self, outcome=None, outcomes=()):
        self.sent = []
        self.outcome = outcome
        self.outcomes = list(outcomes)

    async def send(self, chat_id, message, metadata=None):
        self.sent.append((chat_id, message, metadata))
        outcome = self.outcomes.pop(0) if self.outcomes else self.outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _Scope:
    """An owner scope that records whether a send ran inside it."""

    def __init__(self, adapter):
        self.adapter, self.entered, self.sends_inside = adapter, 0, 0

    def __call__(self):
        scope = self

        class _Ctx:
            async def __aenter__(self):
                scope.entered += 1
                scope.before = len(scope.adapter.sent)

            async def __aexit__(self, *exc):
                scope.sends_inside += len(scope.adapter.sent) - scope.before
                return False

        return _Ctx()


class HeldFailureLinesTest(unittest.TestCase):
    def setUp(self):
        self.runner = types.SimpleNamespace()
        patcher = mock.patch("kanban_notifier.TELL_RETRY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tell(self, adapter, woken, sub=None, scope=None):
        asyncio.run(tell_unexplained(self.runner, adapter, sub or _sub(), woken, scope))

    def test_a_line_the_wake_covered_is_dropped(self):
        hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", {"thread_id": "1.2"})
        adapter = _SendLog()
        self.tell(adapter, {"gave_up"})
        self.assertEqual(adapter.sent, [])
        self.assertEqual(getattr(self.runner, HELD_ATTR), {})

    def test_a_line_no_wake_covered_is_posted_once(self):
        hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", {"thread_id": "1.2"})
        adapter = _SendLog()
        self.tell(adapter, set())
        self.tell(adapter, set())
        self.assertEqual(adapter.sent, [("C1", "✖ gave up", {"thread_id": "1.2"})])

    def test_only_the_kinds_outside_the_wake_are_posted(self):
        hold_explained(self.runner, _sub(), "blocked", 3, "⏸ blocked", None)
        hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", None)
        adapter = _SendLog()
        self.tell(adapter, {"gave_up"})
        self.assertEqual([m for _, m, _ in adapter.sent], ["⏸ blocked"])

    def test_a_replayed_event_is_held_once(self):
        for _ in range(2):
            hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", None)
        adapter = _SendLog()
        self.tell(adapter, set())
        self.assertEqual(len(adapter.sent), 1)

    def test_another_subscription_keeps_its_line(self):
        other = dict(_sub(), task_id="t_other")
        hold_explained(self.runner, other, "gave_up", 7, "✖ other", None)
        adapter = _SendLog()
        self.tell(adapter, set())
        self.assertEqual(adapter.sent, [])
        self.tell(adapter, set(), sub=other)
        self.assertEqual(len(adapter.sent), 1)

    def test_a_failed_post_is_dropped_not_held_for_a_later_delivery(self):
        # The next delivery on the subscription can be the card's completion
        # after "try again"; a re-held line would post under the report.
        for outcome in (RuntimeError("slack down"), types.SimpleNamespace(success=False, error="x")):
            with self.subTest(outcome=outcome):
                self.runner = types.SimpleNamespace()
                hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", None)
                failing = _SendLog(outcome)
                with self.assertLogs("gateway.run", level="WARNING") as captured:
                    self.tell(failing, set())
                self.assertEqual(len(failing.sent), TELL_ATTEMPTS)
                self.assertIn("t_e0c1", captured.output[-1])
                self.assertIn("untold", captured.output[-1])
                adapter = _SendLog()
                self.tell(adapter, {"completed"})
                self.tell(adapter, set())
                self.assertEqual(adapter.sent, [])

    def test_a_post_that_fails_once_is_retried_in_place(self):
        hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", None)
        adapter = _SendLog(outcomes=[RuntimeError("slack 503")])
        self.tell(adapter, set())
        self.assertEqual([m for _, m, _ in adapter.sent], ["✖ gave up", "✖ gave up"])
        self.assertEqual(getattr(self.runner, HELD_ATTR), {})

    def test_the_post_runs_in_the_owner_scope(self):
        hold_explained(self.runner, _sub(), "gave_up", 7, "✖ gave up", None)
        adapter = _SendLog()
        scope = _Scope(adapter)
        self.tell(adapter, set(), scope=scope)
        self.assertEqual((scope.entered, scope.sends_inside), (1, 1))

    def test_nothing_held_sends_nothing_and_never_raises(self):
        adapter = _SendLog(RuntimeError("never called"))
        self.tell(adapter, set())
        self.assertEqual(adapter.sent, [])
        # A runner whose attribute is not a mapping is logged, not raised.
        setattr(self.runner, HELD_ATTR, object())
        with self.assertLogs("gateway.run", level="WARNING"):
            self.tell(adapter, set())

    def test_the_hold_is_bounded(self):
        for i in range(HELD_MAX + 5):
            hold_explained(self.runner, dict(_sub(), task_id=f"t_{i}"), "gave_up", 1, "✖", None)
        held = getattr(self.runner, HELD_ATTR)
        self.assertEqual(len(held), HELD_MAX)
        self.assertNotIn(("t_0", "slack", "C1", "1.2"), held)

    def test_an_evicted_line_is_logged_by_card(self):
        for i in range(HELD_MAX):
            hold_explained(self.runner, dict(_sub(), task_id=f"t_{i}"), "gave_up", 1, "✖", None)
        with self.assertLogs("gateway.run", level="WARNING") as logs:
            hold_explained(self.runner, dict(_sub(), task_id="t_new"), "crashed", 1, "✖", None)
        self.assertIn("gave_up", logs.output[0])
        self.assertIn("t_0", logs.output[0])


# =============================================================================
# The applier
# =============================================================================

# gateway/kanban_watchers_notifier.py reduced to the lines the patch rewrites,
# kept at their real nesting because all six anchors are indentation-
# sensitive: ``_fmt_completed`` is module-level, ``build_wake_text``,
# ``_send_pings`` and ``deliver`` are methods of ``_KanbanNotification``.
# ``deliver``'s wake step is upstream's verbatim, and ``_send_pings`` keeps the
# ping checkpoint that makes a wake retry skip the ping, because
# DeliverEndToEndTest runs this class. The ``return f"✔`` line
# is anchor 4, and the handoff hook has to land between the clip and it, which
# is the whole contract of anchor 1. ``_WAKE_KINDS`` stays at
# module level in the patched file too: ``build_wake_text`` still orders the
# wake text's parts by it.
UPSTREAM_NOTIFIER = '''\
_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected")


def t(key, **kw):
    return key


def _first_line(text, limit):
    lines = text.strip().splitlines()
    return lines[0][:limit] if lines else text[:limit]


def _fmt_completed(ev, n) -> tuple:
    # Prefer the run summary from the event payload; fall back to task.result for legacy rows.
    wake_handoff = None
    payload_summary = _payload(ev, "summary")
    if payload_summary:
        wake_handoff = _first_line(str(payload_summary), 200)
    elif n.task and n.task.result:
        wake_handoff = _first_line(n.task.result, 160)
    handoff = f"\\n{wake_handoff}" if wake_handoff is not None else ""
    return f"✔ {n.head} done — {n.title}{handoff}", wake_handoff, None


class _KanbanNotification:
    def __init__(self, runner, d):
        self.runner = runner
        self.d = d
        self.sub = sub = d["sub"]
        self.task = d["task"]
        self.board_slug = d.get("board")
        self.adapter = None
        self.is_push_adapter = True
        mode = sub.get("delivery_mode") or "notify"
        self.wake_agent = mode in ("notify+wake", "wake")
        self.send_passive = mode != "wake"
        self.wake_kinds = set()
        self.wake_review_detail = None
        self.synth = ""
        self.platform_str = (sub["platform"] or "").lower()

    def build_wake_text(self) -> None:
        task, sub = self.task, self.sub
        self.wake_kinds = {ev.kind for ev in self.d["events"] if ev.kind in _WAKE_KINDS} if self.wake_agent else set()
        if not self.wake_kinds:
            return
        synth = ""
        if self.wake_review_detail:
            synth += "\\n" + t("gateway.kanban.wake.review_detail", reason=self.wake_review_detail)
        self.synth = synth + "\\n\\n" + t("gateway.kanban.wake.guidance")

    async def _send_pings(self) -> bool:
        for ev in self.d["events"]:
            msg = self.format_event(ev)
            if msg is None:
                continue
            if ev.id <= self.sub.get("last_ping_event_id", 0):
                continue
            try:
                await self._send_event(ev, msg)
                self.sub["last_ping_event_id"] = ev.id
                self.clear_failures()
            except Exception as exc:
                await self.delivery_failed(exc)
                return False
        return True

    async def deliver(self) -> None:
        if not await self._send_pings():
            return
        self.build_wake_text()
        wake_kinds, is_push = self.wake_kinds, self.is_push_adapter
        from gateway.wake import WakeNotAccepted

        # A requested wake is required even when its passive ping already landed.
        if wake_kinds:
            try:
                await self.wake()
                self.clear_failures()
            except WakeNotAccepted:
                # Startup / full queue is not a dead destination. Keep the durable
                # subscription alive regardless of how long admission takes.
                await self.rewind()
                return
            except Exception as _wk_err:
                await self._wake_failed(
                    "kanban notifier: wake-only delivery failed for %s (attempt %d/%d): %s" if is_push
                    else "kanban notifier: wake self-post failed for %s (attempt %d/%d): %s",
                    _wk_err,
                )
                return

        # Delivery complete: advance the cursor (the dedup mechanism).
        await self.advance()
        if self.task and self.task.status == "archived":
            await self.unsub()
'''

#: Drifts that break exactly one anchor each, for the tests that need to name
#: which part of the notifier moved.
HANDOFF_DRIFT = ("_first_line(str(payload_summary), 200)", "_first_line(str(payload_summary), 220)")
WAKE_DRIFT = ("if ev.kind in _WAKE_KINDS}", "if ev.kind in _WAKE_KINDS and ev}")
INCIDENT_DRIFT = ("                self.clear_failures()\n", "                self.clear_failures()  # noqa\n")
COMPLETION_DRIFT = ("done — {n.title}{handoff}", "done: {n.title}{handoff}")
TELL_DRIFT = ("            except WakeNotAccepted:\n", "            except WakeNotAccepted as _e:\n")
BLOCK_REASON_DRIFT = ("if self.wake_review_detail:\n", "if self.wake_review_detail is not None:\n")


def patch_tree(source):
    """Write ``source`` as the notifier module under a temp root and patch it."""
    root = Path(tempfile.mkdtemp())
    target = root / RELATIVE
    target.parent.mkdir(parents=True)
    target.write_text(source)
    apply(root)
    return target.read_text()


def _enclosing_method(source, needle):
    """Name of the one ``_KanbanNotification`` method whose source holds ``needle``."""
    holders = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name == "_KanbanNotification":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if needle in ast.get_source_segment(source, item):
                        holders.append(item.name)
    if len(holders) != 1:
        raise AssertionError(f"{needle!r} is in {holders or 'no method'}, expected exactly one")
    return holders[0]


def method_source(source, name):
    """Source of one ``_KanbanNotification`` method in ``source``."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name == "_KanbanNotification":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                    return ast.get_source_segment(source, item)
    raise AssertionError(f"no _KanbanNotification.{name} in source")


class ApplyTest(unittest.TestCase):
    def test_all_six_anchors_match_upstream_exactly_once(self):
        for anchor in (
            HANDOFF_ANCHOR,
            WAKE_ANCHOR,
            INCIDENT_ANCHOR,
            COMPLETION_ANCHOR,
            TELL_ANCHOR,
            BLOCK_REASON_ANCHOR,
        ):
            self.assertEqual(UPSTREAM_NOTIFIER.count(anchor), 1, anchor)

    def test_only_the_completion_anchor_holds_the_message_line(self):
        # The handoff hook appends to its own replacement rather than matching
        # the message f-string. Anchor 4 matches it on purpose, because it is
        # the line KAGE_SLACK_UX changes; an upstream rewording fails the build
        # there, by name, rather than anywhere else.
        self.assertNotIn("✔", HANDOFF_ANCHOR + WAKE_ANCHOR + INCIDENT_ANCHOR)
        self.assertIn("✔", COMPLETION_ANCHOR)

    def test_the_message_is_built_by_completion_text(self):
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertIn(f"return {COMPLETION_CALL}, wake_handoff, None", patched)
        self.assertNotIn('return f"✔ {n.head} done', patched)

    def test_both_of_upstreams_hard_slices_are_replaced(self):
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertIn("wake_handoff = _clip_handoff(payload_summary)", patched)
        self.assertIn("wake_handoff = _clip_handoff(n.task.result)", patched)
        self.assertNotIn("_first_line(str(payload_summary), 200)", patched)
        self.assertNotIn("_first_line(n.task.result, 160)", patched)

    def test_the_hardcoded_set_is_replaced_by_the_helper(self):
        patched = patch_tree(UPSTREAM_NOTIFIER)
        # Both keyword arguments are part of the assertion: the notifier must
        # hand the helper the adapter and the delivery mode, or neither no-send
        # carve-out ever engages.
        self.assertIn(
            'self.d["events"], adapter=self.adapter, passive_delivered=self.send_passive',
            patched,
        )
        self.assertNotIn("in _WAKE_KINDS} if self.wake_agent", patched)
        # Upstream's own per-subscription gate survives the replacement. Losing
        # it would wake a mode="notify" subscriber this patch never had an
        # opinion about.
        self.assertIn("if self.wake_agent", patched)
        self.assertIn("else set()", patched)

    def test_upstreams_wake_tuple_is_left_alone(self):
        # ``build_wake_text`` still orders the wake text's parts by the
        # module-level tuple; only the set comprehension that read it as the
        # wake *decision* is replaced.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertIn("_WAKE_KINDS = (", patched)

    def test_the_hook_lands_after_the_clip_and_before_the_message(self):
        # Ordering is the whole contract: the hook has to see the handoff the
        # clip produced in order to decide the clip was redundant, and the
        # message has to be built from what the hook returned.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        clip = patched.rindex("wake_handoff = _clip_handoff(n.task.result)")
        hook = patched.index("handoff = _kanban_handoff_with_result(handoff, n.task)")
        wake_hook = patched.index(
            "wake_handoff = _kanban_wake_handoff_with_result(wake_handoff, handoff, n)"
        )
        message = patched.index(COMPLETION_CALL)
        self.assertTrue(clip < hook < wake_hook < message)

    def test_the_hook_replaces_the_handoff_rather_than_appending_to_it(self):
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertNotIn("handoff +=", patched)

    def test_one_import_trailer_carries_every_name(self):
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertIn("from gateway.kanban_notifier import", patched)
        for name in (
            "append_block_reason as _kanban_append_block_reason",
            "clip_handoff as _clip_handoff",
            "completion_text as _kanban_completion_text",
            "handoff_with_result as _kanban_handoff_with_result",
            "note_suppressed_completion as _kanban_note_suppressed",
            "store_incident_report as _kanban_store_incident",
            "tell_unexplained as _kanban_tell_unexplained",
            "wake_handoff_with_result as _kanban_wake_handoff_with_result",
            "wake_kinds_for as _wake_kinds_for",
        ):
            self.assertIn(name, patched)
        self.assertEqual(patched.count("from gateway.kanban_notifier import"), 1)

    def test_the_patched_module_still_parses(self):
        ast.parse(patch_tree(UPSTREAM_NOTIFIER))

    def test_a_drifted_handoff_anchor_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*HANDOFF_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("completion handoff", str(ctx.exception))

    def test_a_drifted_wake_anchor_fails_loudly(self):
        # Names the failing anchor: with three edits in one applier, "found 0"
        # on its own would not say which part of the notifier moved.
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*WAKE_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("wake set", str(ctx.exception))

    def test_a_drifted_incident_anchor_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*INCIDENT_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("incident row", str(ctx.exception))

    def test_a_drifted_completion_anchor_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*COMPLETION_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("completion message", str(ctx.exception))

    def test_an_upstream_rename_of_platform_str_fails_loudly(self):
        # The completion call reads n.platform_str, which only the pinned binding guards, and
        # evaluates it before completion_text reads the flag: renamed upstream,
        # every completed event would raise AttributeError with the flag off.
        renamed = UPSTREAM_NOTIFIER.replace("self.platform_str =", "self.platform_name =")
        self.assertNotIn("platform_str", renamed)
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(renamed)
        self.assertIn("platform_str", str(ctx.exception))

    def test_a_platform_str_binding_moved_out_of_init_fails_loudly(self):
        # The line still occurs once, so substitute's count does not see the move.
        binding = '        self.platform_str = (sub["platform"] or "").lower()\n'
        moved = UPSTREAM_NOTIFIER.replace(binding, "").replace(
            "    def build_wake_text(self) -> None:\n        task, sub = self.task, self.sub\n",
            "    def build_wake_text(self) -> None:\n        task, sub = self.task, self.sub\n" + binding,
        )
        self.assertEqual(moved.count(binding), 1)
        self.assertNotIn(binding, method_source(moved, "__init__"))
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(moved)
        self.assertIn("_KanbanNotification.__init__", str(ctx.exception))

    def test_a_platform_str_binding_nested_inside_init_fails_loudly(self):
        # Indented deeper, the pinned line is still a substring and still inside
        # __init__'s span, but some constructions would skip it.
        binding = '        self.platform_str = (sub["platform"] or "").lower()\n'
        nested_line = "    " + binding
        for wrapper in (
            '        if sub.get("platform"):\n',
            "        try:\n",
            "        def _bind():\n",
        ):
            with self.subTest(wrapper=wrapper.strip()):
                tail = "        except KeyError:\n            pass\n" if "try" in wrapper else ""
                nested = UPSTREAM_NOTIFIER.replace(binding, wrapper + nested_line + tail)
                self.assertEqual(nested.count(binding), 1)
                with self.assertRaises(SystemExit) as ctx:
                    patch_tree(nested)
                self.assertIn("_KanbanNotification.__init__", str(ctx.exception))

    def test_a_platform_str_binding_carried_by_another_line_fails_loudly(self):
        # The pinned text in a comment or a string on another assignment's line
        # still counts once and still lands on an Assign at the pinned column.
        binding = '        self.platform_str = (sub["platform"] or "").lower()\n'
        for carrier in (
            "        self.platform = _norm(sub)  # was:" + binding,
            '        self.platform = """' + binding + '        """\n',
        ):
            with self.subTest(carrier=carrier.strip()):
                moved = UPSTREAM_NOTIFIER.replace(binding, carrier)
                self.assertEqual(moved.count(binding), 1)
                with self.assertRaises(SystemExit) as ctx:
                    patch_tree(moved)
                self.assertIn("_KanbanNotification.__init__", str(ctx.exception))

    def test_a_platform_str_binding_python_would_not_keep_or_reach_fails_loudly(self):
        # The pin matches once, but Python keeps the last class and the last
        # __init__, and an early exit skips the binding.
        binding = '        self.platform_str = (sub["platform"] or "").lower()\n'
        header = "class _KanbanNotification:\n    def __init__(self, runner, d):\n"
        for why, shape in (
            ("a second __init__", UPSTREAM_NOTIFIER.replace(
                binding, binding + "\n    def __init__(self, runner, d):\n        self.runner = runner\n")),
            ("__init__ rebound", UPSTREAM_NOTIFIER.replace(binding, binding + "\n    __init__ = object.__init__\n")),
            ("a second class", UPSTREAM_NOTIFIER + "\n\nclass _KanbanNotification:\n    pass\n"),
            ("an early return", UPSTREAM_NOTIFIER.replace(
                header, header + "        if not d:\n            return\n")),
            ("an early raise", UPSTREAM_NOTIFIER.replace(header, header + "        raise TypeError(d)\n")),
            ("a second __init__ under an if", UPSTREAM_NOTIFIER.replace(binding, binding + (
                "\n    if _LEGACY:\n        def __init__(self, runner, d):\n            self.runner = runner\n"))),
            ("__init__ rebound through a tuple", UPSTREAM_NOTIFIER.replace(
                binding, binding + "\n    _, __init__ = 1, object.__init__\n")),
            ("__init__ imported", UPSTREAM_NOTIFIER.replace(
                binding, binding + "\n    from os import getcwd as __init__\n")),
            ("the class imported after it", UPSTREAM_NOTIFIER + "\nfrom gateway.legacy import _KanbanNotification\n"),
            ("the class rebound under a try", UPSTREAM_NOTIFIER + (
                "\ntry:\n    import legacy\nexcept ImportError:\n    _KanbanNotification = None\n")),
            ("the class renamed behind an alias", UPSTREAM_NOTIFIER.replace(
                "class _KanbanNotification:", "class _Notification:") + "\n_KanbanNotification = _Notification\n"),
        ):
            with self.subTest(why):
                self.assertEqual(shape.count(binding), 1)
                with self.assertRaises(SystemExit) as ctx:
                    patch_tree(shape)
                self.assertIn("_KanbanNotification.__init__", str(ctx.exception))

    def test_an_exit_after_the_platform_str_binding_or_in_a_nested_def_passes(self):
        binding = '        self.platform_str = (sub["platform"] or "").lower()\n'
        header = "class _KanbanNotification:\n    def __init__(self, runner, d):\n"
        for shape in (
            UPSTREAM_NOTIFIER.replace(binding, binding + "        if not d:\n            return\n"),
            UPSTREAM_NOTIFIER.replace(header, header + "        def _check():\n            return d\n"),
            # A bare annotation binds nothing.
            UPSTREAM_NOTIFIER.replace(binding, binding + "\n    __init__: object\n"),
        ):
            patch_tree(shape)

    def test_a_drifted_wake_step_anchor_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*TELL_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("held failure lines", str(ctx.exception))

    def test_a_drifted_block_reason_anchor_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            patch_tree(UPSTREAM_NOTIFIER.replace(*BLOCK_REASON_DRIFT))
        self.assertIn("found 0", str(ctx.exception))
        self.assertIn("block reason", str(ctx.exception))

    def test_block_reason_lands_before_wake_guidance_footer(self):
        build_wake = method_source(patch_tree(UPSTREAM_NOTIFIER), "build_wake_text")
        self.assertEqual(build_wake.count(BLOCK_REASON_CALL.strip()), 1)
        self.assertLess(
            build_wake.index(BLOCK_REASON_CALL.strip()),
            build_wake.index('t("gateway.kanban.wake.guidance")'),
        )

    def test_the_held_lines_are_settled_on_every_wake_outcome_but_admission_retry(self):
        deliver = method_source(patch_tree(UPSTREAM_NOTIFIER), "deliver")
        self.assertEqual(deliver.count(TELL_NONE.strip()), 2)
        self.assertEqual(deliver.count(TELL_WOKEN.strip()), 1)
        # Wake admitted: after the wake, inside its try.
        self.assertLess(deliver.index("await self.wake()"), deliver.index(TELL_WOKEN.strip()))
        self.assertLess(deliver.index(TELL_WOKEN.strip()), deliver.index("except WakeNotAccepted:"))
        # WakeNotAccepted keeps the held line for the retry.
        not_accepted = deliver[deliver.index("except WakeNotAccepted:"):deliver.index("except Exception as _wk_err:")]
        self.assertNotIn("_kanban_tell_unexplained", not_accepted)
        # Wake raised: before the failure accounting that may unsubscribe.
        raised = deliver[deliver.index("except Exception as _wk_err:"):]
        self.assertLess(raised.index(TELL_NONE.strip()), raised.index("await self._wake_failed("))

    def test_a_drifted_later_anchor_leaves_the_file_untouched(self):
        # The applier edits a string and writes once at the end, so a failure
        # on a later anchor must not leave the earlier edits on disk.
        drifted = UPSTREAM_NOTIFIER.replace(*INCIDENT_DRIFT)
        root = Path(tempfile.mkdtemp())
        target = root / RELATIVE
        target.parent.mkdir(parents=True)
        target.write_text(drifted)
        with self.assertRaises(SystemExit):
            apply(root)
        self.assertEqual(target.read_text(), drifted)

    def test_applying_twice_fails_rather_than_silently_no_opping(self):
        # Every edited anchor is destroyed by its own replacement (the
        # platform_str pin is not, and passes a re-run), so a re-run
        # would fail on "found 0" anyway — but that message blames upstream
        # drift for what is really a duplicated build step, and the old delivery
        # applier had an anchor that survived patching and did silently stack.
        root = Path(tempfile.mkdtemp())
        target = root / RELATIVE
        target.parent.mkdir(parents=True)
        target.write_text(UPSTREAM_NOTIFIER)
        apply(root)
        with self.assertRaises(SystemExit) as ctx:
            apply(root)
        self.assertIn("already patched", str(ctx.exception))
        patched = target.read_text()
        self.assertEqual(
            patched.count("handoff = _kanban_handoff_with_result(handoff, n.task)"), 1
        )
        self.assertEqual(patched.count("from gateway.kanban_notifier import"), 1)
        self.assertEqual(patched.count(COMPLETION_CALL), 1)

    def test_a_missing_file_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            apply(Path(tempfile.mkdtemp()))
        self.assertIn("does not exist", str(ctx.exception))


def _diff_lines(before, after):
    """(removed, added) lines between two texts, in order, as a unified diff sees them."""
    removed, added = [], []
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0):
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    return removed, added


class MinimalDiffTest(unittest.TestCase):
    """What the applier does to upstream is exactly what its constants say.

    The old ``LegacyEquivalenceTest`` proved the merged applier reproduced three
    superseded appliers byte for byte; those appliers never saw the v2026.9.14
    notifier, so that claim has nothing left to be checked against. What can
    still be pinned is that the patch is *only* its named blocks: the lines
    removed from upstream are the two hard slices, the wake-set comprehension
    and the completion message's return, and the lines added are the
    replacements those six anchors spell out plus the trailer. Anything else — a "while I was in there" — shows
    up here as an unexplained line, which is what a behaviour change wearing a
    refactor's clothes looks like.
    """

    def test_exactly_upstreams_four_lines_are_removed(self):
        removed, _ = _diff_lines(UPSTREAM_NOTIFIER, patch_tree(UPSTREAM_NOTIFIER))
        self.assertEqual(
            removed,
            [
                "        wake_handoff = _first_line(str(payload_summary), 200)",
                "        wake_handoff = _first_line(n.task.result, 160)",
                '    return f"✔ {n.head} done — {n.title}{handoff}", wake_handoff, None',
                '        self.wake_kinds = {ev.kind for ev in self.d["events"] if ev.kind in _WAKE_KINDS} if self.wake_agent else set()',
            ],
        )

    def test_exactly_the_named_blocks_are_added(self):
        _, added = _diff_lines(UPSTREAM_NOTIFIER, patch_tree(UPSTREAM_NOTIFIER))
        expected = []
        for anchor, patched in (
            (HANDOFF_ANCHOR, HANDOFF_PATCHED),
            (WAKE_ANCHOR, WAKE_PATCHED),
            (INCIDENT_ANCHOR, INCIDENT_PATCHED),
            (COMPLETION_ANCHOR, COMPLETION_PATCHED),
            (TELL_ANCHOR, TELL_PATCHED),
            (BLOCK_REASON_ANCHOR, BLOCK_REASON_PATCHED),
        ):
            expected += _diff_lines(anchor, patched)[1]
        expected += TRAILER.splitlines()
        # Multiset rather than order: the file-level diff can align a shared
        # closing paren differently from the per-block one. Order is pinned by
        # the tests below.
        self.assertEqual(sorted(added), sorted(expected))
        self.assertIn(MARKER_CALL.splitlines()[0], added)
        self.assertIn(INCIDENT_CALL.rstrip("\n"), added)

    def test_the_marker_call_is_emitted_exactly_once(self):
        # A second copy would announce the same card twice on one turn, and is
        # what a re-applied patch used to produce before SENTINELS grew a guard
        # for this name.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertEqual(patched.count("_kanban_note_suppressed("), 1)
        self.assertEqual(patched.count("as _kanban_note_suppressed,"), 1)
        self.assertIn(MARKER_CALL, patched)

    def test_the_incident_call_is_emitted_exactly_once(self):
        # A second copy would POST the same row twice per delivery. Harmless
        # against INSERT OR IGNORE, but it would double the loopback traffic on
        # the notifier's poll loop and mask a duplicated build step.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertEqual(patched.count("_kanban_store_incident("), 1)
        self.assertEqual(patched.count("as _kanban_store_incident,"), 1)
        self.assertIn(INCIDENT_CALL, patched)

    def test_the_incident_call_is_passed_this_event_and_not_the_delivery(self):
        # `_send_pings` is the per-event loop, so this call runs once per
        # event. Handed `self.d["events"]` it would fire on a delivery's
        # `commented` event too, writing the row before the `completed`
        # iteration sends the report the row claims the reader has.
        # `posted=self.send_passive` is the other half: with
        # delivery_mode="wake" nothing is posted at all.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        self.assertIn("_kanban_store_incident(ev, self.task, self.sub", patched)
        self.assertNotIn('_kanban_store_incident(self.d["events"]', patched)
        self.assertIn("posted=self.send_passive", INCIDENT_CALL)

    def test_the_incident_call_runs_after_the_report_was_sent(self):
        # The row asserts that the reader HAS this report, so it must follow
        # the await that sent it, inside the same try.
        pings = method_source(patch_tree(UPSTREAM_NOTIFIER), "_send_pings")
        self.assertLess(pings.index("await self._send_event(ev, msg)"), pings.index(INCIDENT_CALL.strip()))
        self.assertLess(pings.index(INCIDENT_CALL.strip()), pings.index("except Exception as exc:"))

    def test_the_marker_sits_in_build_wake_text_after_the_wake_set(self):
        # It subtracts the wake set from what upstream would have woken for, so
        # it cannot run before `self.wake_kinds` is assigned.
        wake = method_source(patch_tree(UPSTREAM_NOTIFIER), "build_wake_text")
        self.assertLess(
            wake.index('self.d["events"], adapter=self.adapter, passive_delivered=self.send_passive'),
            wake.index("_kanban_note_suppressed(\n"),
        )

    def test_the_incident_row_precedes_the_marker_at_runtime(self):
        # The order the two records matter in: the row the *user's* next message
        # needs, then the note the *agent's* next turn needs. The applier decides
        # which method each insert lands in; deliver() -- upstream's, untouched,
        # mirrored by the fixture -- decides the order those methods run. So
        # read the landing methods out of the patched output rather than
        # assuming _send_pings / build_wake_text, and assert deliver() calls
        # the row's method before the marker's.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        row_method = _enclosing_method(patched, INCIDENT_CALL.strip())
        marker_method = _enclosing_method(patched, "_kanban_note_suppressed(")
        self.assertNotEqual(row_method, marker_method)
        deliver = method_source(patched, "deliver")
        self.assertLess(
            deliver.index(f"self.{row_method}()"),
            deliver.index(f"self.{marker_method}()"),
        )

    def test_the_wake_call_carries_the_delivery_mode_argument(self):
        # Without `passive_delivered=` the build narrows the wake for
        # delivery_mode="wake" subscribers, whose wake IS the delivery. It binds
        # upstream's own name for "this mode gets a text ping", not a literal
        # that would silently stop tracking the mode. Asserted on what the
        # applier inserted -- the lines in the output that are not in the
        # fixture -- and on the verifier's check that the name upstream still
        # derives from delivery_mode is the one bound here.
        patched = patch_tree(UPSTREAM_NOTIFIER)
        inserted = [
            line for line in patched.splitlines() if line not in UPSTREAM_NOTIFIER.splitlines()
        ]
        wake_call = [line for line in inserted if "passive_delivered=" in line]
        self.assertEqual(len(wake_call), 1, inserted)
        self.assertIn("passive_delivered=self.send_passive", wake_call[0])
        self.assertIn('self.send_passive = mode != "wake"', VERIFIER_SOURCE)


import kanban_progress_lines  # noqa: E402


class _WakeNotAccepted(Exception):
    """Stands in for ``gateway.wake.WakeNotAccepted``."""


class _Ev:
    def __init__(self, id, kind, payload=None):
        self.id, self.kind, self.payload = id, kind, payload


class _Delivery:
    """The leaves of one ``_KanbanNotification``, recorded, around a fixture class.

    Everything the class under test calls and the fixture leaves out: the ping
    send (through ``kanban_progress_lines.deliver``, as the progress-lines patch
    routes it), the wake, and the cursor and failure accounting.
    """

    def __init__(self, notifier_ns, runner, adapter, sub, events, wake_outcomes):
        base = notifier_ns["_KanbanNotification"]
        record = self

        class Notification(base):
            async def _send_event(self, ev, msg):
                res = await kanban_progress_lines.deliver(
                    self.runner, self.adapter, self.sub, ev.kind, ev, msg, {}, header="h",
                )
                if getattr(res, "success", True) is False:
                    raise RuntimeError("send failed")

            def format_event(self, ev):
                return f"✖ card {ev.kind}"

            async def wake(self):
                record.wakes += 1
                outcome = record.wake_outcomes.pop(0)
                if outcome is not None:
                    raise outcome

            def clear_failures(self):
                record.failures = 0

            async def delivery_failed(self, exc):
                record.failures += 1
                record.rewinds += 1

            async def _wake_failed(self, fmt, exc):
                await self.delivery_failed(exc)

            async def rewind(self):
                record.rewinds += 1

            async def advance(self):
                record.advanced += 1

            async def unsub(self):
                pass

            def _owner_scope(self):
                return contextlib.nullcontext()

        self.cls = Notification
        self.runner, self.adapter, self.sub, self.events = runner, adapter, sub, events
        self.wake_outcomes = list(wake_outcomes)
        self.wakes = self.failures = self.rewinds = self.advanced = 0

    def tick(self):
        """One notifier tick: a fresh object per delivery, as upstream builds it."""
        n = self.cls(self.runner, {"sub": self.sub, "task": None, "events": self.events, "board": None})
        n.adapter, n.is_push_adapter = self.adapter, True
        asyncio.run(n.deliver())


class DeliverEndToEndTest(unittest.TestCase):
    """The patched ``_KanbanNotification.deliver()``, run tick by tick.

    A Slack failure on a ``notify+wake`` subscription, with the config
    agents/chat/config.yaml ships. The wake gate is upstream's code under test
    here, not a patched ``resolve_wake_kinds``, so a wake set that stops holding
    the kind shows up as the line being posted.
    """

    def setUp(self):
        self.reactions = []
        self.flag = False

        async def settle_delegated(adapter, sub, kind, board):
            self.reactions.append(kind)

        reactions = types.SimpleNamespace(enabled=lambda: self.flag, settle_delegated=settle_delegated)
        wake = types.SimpleNamespace(WakeNotAccepted=_WakeNotAccepted, adapter_supports_push=lambda a: True)
        config = types.SimpleNamespace(load_config=lambda: {"kanban": {"wake_on_events": FAILURE_ONLY}})
        notifier_module = sys.modules["kanban_notifier"]
        gateway = types.SimpleNamespace(
            slack_ux_reactions=reactions, wake=wake, kanban_notifier=notifier_module,
        )
        patcher = mock.patch.dict(sys.modules, {
            "gateway": gateway,
            "gateway.slack_ux_reactions": reactions,
            "gateway.wake": wake,
            "gateway.kanban_notifier": notifier_module,
            "hermes_cli": types.SimpleNamespace(config=config),
            "hermes_cli.config": config,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_ticks(self, source, flag, wake_outcomes, ticks=None, events=None):
        self.flag = flag
        ns = {"__name__": "kanban_watchers_notifier_fixture"}
        exec(compile(source, "kanban_watchers_notifier.py", "exec"), ns)
        adapter = _SendLog()
        delivery = _Delivery(
            ns, types.SimpleNamespace(), adapter, _sub(), events or [_Ev(7, "gave_up")], wake_outcomes,
        )
        for _ in range(ticks or len(wake_outcomes)):
            delivery.tick()
        return delivery, [m for _, m, _ in adapter.sent]

    def test_flag_on_a_wake_that_lands_is_the_only_word(self):
        delivery, sent = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [None])
        self.assertEqual(sent, [])
        self.assertEqual(delivery.wakes, 1)
        self.assertEqual(delivery.advanced, 1)
        self.assertEqual(self.reactions, ["gave_up"])

    def test_flag_on_a_wake_that_raises_still_tells_the_thread_once(self):
        # Two failed wakes, then one that lands: the line goes out on the first
        # failure, and neither the retry nor the late wake sends it again.
        delivery, sent = self.run_ticks(
            patch_tree(UPSTREAM_NOTIFIER), True, [RuntimeError("profile gone"), RuntimeError("again"), None],
        )
        self.assertEqual(sent, ["✖ card gave_up"])
        self.assertEqual(delivery.wakes, 3)
        self.assertEqual(delivery.advanced, 1)

    def test_flag_on_a_full_queue_waits_for_the_retry(self):
        delivery, sent = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        self.assertEqual(sent, [])
        self.assertEqual(delivery.failures, 0)
        delivery.wake_outcomes.append(None)
        delivery.tick()
        self.assertEqual([m for _, m, _ in delivery.adapter.sent], [])
        # And a full queue followed by a raise still tells it.
        _, sent = self.run_ticks(
            patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted(), RuntimeError("profile gone")],
        )
        self.assertEqual(sent, ["✖ card gave_up"])

    def test_flag_on_a_later_event_drops_a_line_held_across_a_full_queue(self):
        # Tick 1 holds the failure and the queue refuses the wake. The card is
        # retried and completes before tick 2, whose wake raises: the held line
        # must not post beneath the completion.
        delivery, sent = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        self.assertEqual(sent, [])
        delivery.events.append(_Ev(8, "completed"))
        delivery.wake_outcomes.append(RuntimeError("profile gone"))
        with self.assertLogs("gateway.run", level="WARNING") as logs:
            delivery.tick()
        self.assertEqual([m for _, m, _ in delivery.adapter.sent], ["✖ card completed"])
        self.assertIn("not posting the held gave_up line", "\n".join(logs.output))
        self.assertFalse(getattr(delivery.runner, HELD_ATTR, None))

    def test_flag_on_a_move_to_done_also_drops_the_held_line(self):
        delivery, _ = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        delivery.events.append(_Ev(8, "status", {"status": "done"}))
        delivery.wake_outcomes.append(RuntimeError("profile gone"))
        with self.assertLogs("gateway.run", level="WARNING") as logs:
            delivery.tick()
        self.assertNotIn("✖ card gave_up", [m for _, m, _ in delivery.adapter.sent])
        self.assertIn("not posting the held gave_up line", "\n".join(logs.output))

    def test_flag_on_a_recovery_before_an_admitted_wake_logs_no_untold(self):
        # The retry's wake is admitted and tells the failure: the drop must not
        # claim it went untold.
        delivery, _ = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        delivery.events.append(_Ev(8, "completed"))
        delivery.wake_outcomes.append(None)
        with self.assertLogs("gateway.run", level="WARNING") as logs:
            delivery.tick()
        self.assertEqual([m for _, m, _ in delivery.adapter.sent], ["✖ card completed"])
        self.assertNotIn("untold", "\n".join(logs.output))
        self.assertEqual((delivery.wakes, delivery.advanced), (2, 1))

    def test_flag_on_a_review_handoff_also_drops_the_held_line(self):
        delivery, _ = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        delivery.events.append(_Ev(8, "review_requested"))
        delivery.wake_outcomes.append(RuntimeError("profile gone"))
        with self.assertLogs("gateway.run", level="WARNING"):
            delivery.tick()
        self.assertNotIn("✖ card gave_up", [m for _, m, _ in delivery.adapter.sent])

    def test_flag_on_a_later_move_leaves_the_line_for_a_raising_wake(self):
        # As above, but the card's next event moves it back to running, not
        # to done: the failure is still news, and the raised wake must tell it.
        delivery, sent = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), True, [_WakeNotAccepted()], ticks=1)
        delivery.events.append(_Ev(8, "status", {"status": "running"}))
        delivery.wake_outcomes.append(RuntimeError("profile gone"))
        delivery.tick()
        self.assertEqual([m for _, m, _ in delivery.adapter.sent].count("✖ card gave_up"), 1)
        self.assertFalse(getattr(delivery.runner, HELD_ATTR, None))

    def test_flag_on_a_raising_wake_tells_a_failure_followed_in_its_batch(self):
        # One batch, a crash then a move back to running, and the wake raises.
        _, sent = self.run_ticks(
            patch_tree(UPSTREAM_NOTIFIER), True, [RuntimeError("profile gone")],
            events=[_Ev(7, "crashed"), _Ev(8, "status", {"status": "running"})],
        )
        self.assertIn("✖ card crashed", sent)

    def test_flag_on_two_held_failures_are_both_told_when_the_wake_raises(self):
        # The dispatcher writes timed_out then gave_up back to back; holding
        # the second must not drop the first.
        with self.assertNoLogs("gateway.run", level="WARNING"):
            _, sent = self.run_ticks(
                patch_tree(UPSTREAM_NOTIFIER), True, [RuntimeError("profile gone")],
                events=[_Ev(7, "timed_out"), _Ev(8, "gave_up")],
            )
        self.assertEqual(sent, ["✖ card timed_out", "✖ card gave_up"])

    def test_flag_on_a_wake_set_without_the_kind_posts_the_line(self):
        # The mirror in explained_by_wake predicted a wake; the notifier's own
        # gate did not ask for one. The line is then the only word.
        patched = patch_tree(UPSTREAM_NOTIFIER).replace(
            "if self.wake_agent\n", "if self.wake_agent and False\n", 1,
        )
        delivery, sent = self.run_ticks(patched, True, [], ticks=1)
        self.assertEqual(sent, ["✖ card gave_up"])
        self.assertEqual(delivery.wakes, 0)

    def test_flag_off_matches_upstream_on_every_wake_outcome(self):
        for outcomes in ([None], [RuntimeError("x"), None], [_WakeNotAccepted(), None]):
            with self.subTest(outcomes=outcomes):
                up, up_sent = self.run_ticks(UPSTREAM_NOTIFIER, False, outcomes)
                ours, our_sent = self.run_ticks(patch_tree(UPSTREAM_NOTIFIER), False, outcomes)
                self.assertEqual(our_sent, up_sent)
                self.assertEqual(our_sent, ["✖ card gave_up"])
                self.assertEqual(
                    (ours.wakes, ours.rewinds, ours.advanced), (up.wakes, up.rewinds, up.advanced),
                )
                self.assertFalse(getattr(ours.runner, HELD_ATTR, None))

    def test_patched_fmt_completed_promotes_wake_handoff_only_when_no_passive_ping_is_sent(self):
        ns = {
            "__name__": "kanban_watchers_notifier_fixture",
            "_payload": lambda ev, key: (ev.payload or {}).get(key),
        }
        exec(compile(patch_tree(UPSTREAM_NOTIFIER), "kanban_watchers_notifier.py", "exec"), ns)
        fmt_completed = ns["_fmt_completed"]
        ev = _Ev(9, "completed", {"summary": INCIDENT_SUMMARY})

        push_n = types.SimpleNamespace(
            head="[default] Kanban t_9",
            title="Inspect cron jobs",
            task=_Task(INCIDENT_RESULT),
            platform_str="slack",
            send_passive=True,
            wake_agent=True,
            is_push_adapter=True,
        )
        _, push_wake_handoff, _ = fmt_completed(ev, push_n)
        self.assertEqual(push_wake_handoff, INCIDENT_SUMMARY)

        api_n = types.SimpleNamespace(
            head="[default] Kanban t_9",
            title="Inspect cron jobs",
            task=_Task(INCIDENT_RESULT),
            platform_str="api_server",
            send_passive=True,
            wake_agent=True,
            is_push_adapter=False,
        )
        _, api_wake_handoff, _ = fmt_completed(ev, api_n)
        self.assertEqual(api_wake_handoff, INCIDENT_RESULT)

        wake_only_n = types.SimpleNamespace(
            head="[default] Kanban t_9",
            title="Inspect cron jobs",
            task=_Task(INCIDENT_RESULT),
            platform_str="slack",
            send_passive=False,
            wake_agent=True,
            is_push_adapter=True,
        )
        _, wake_only_handoff, _ = fmt_completed(ev, wake_only_n)
        self.assertEqual(wake_only_handoff, INCIDENT_RESULT)



class VerifierSendAnchorTest(unittest.TestCase):
    """The one literal in ``verify_kanban_notifier.py`` another patch owns.

    The verifier asserts the incident row is written after the report was sent
    by locating the send inside ``_send_event``, and the send it measures against
    is not upstream's ``await adapter.send(`` — ``apply_kanban_progress_lines.py``
    rewrites that line earlier in the same build. Nothing else couples the two
    files, and a mismatch is silent in the worst way: ``str.find`` returns -1,
    the offset comparison fails, and the build reports "the row is written
    before the report was sent" about code whose ordering is fine. That is the
    build this test was written after.
    """

    ANCHOR_PATTERN = r'_send_at = NOTIFIER_SOURCE\.find\("([^"]+)"\)'

    def _anchor(self):
        match = re.search(self.ANCHOR_PATTERN, VERIFIER_SOURCE)
        self.assertIsNotNone(
            match, "verify_kanban_notifier.py no longer derives _send_at this way"
        )
        return match.group(1)

    def test_the_anchor_is_text_the_progress_lines_patch_emits(self):
        self.assertIn(self._anchor(), SEND_PATCHED)

    def test_the_anchor_is_not_the_text_that_patch_replaced(self):
        # Guards the specific regression rather than its shape: reverting to
        # upstream's spelling passes every other test in this file, because no
        # other test in this file reads the progress-lines patch at all.
        self.assertNotIn(self._anchor(), SEND_ANCHOR)

    def test_the_verifier_fails_loudly_when_the_anchor_moves(self):
        self.assertIn(
            "the send this ordering is measured against is still there",
            VERIFIER_SOURCE,
            "without a presence check, a moved anchor is reported as a "
            "wrong-order bug that does not exist",
        )


class AppendBlockReasonTest(unittest.TestCase):
    def _ev(self, kind, payload=None):
        return types.SimpleNamespace(kind=kind, payload=payload)

    def test_appends_reason_for_blocked_and_block_loop_detected(self):
        for kind in BLOCK_REASON_WAKE_KINDS:
            with self.subTest(kind=kind):
                ev = self._ev(kind, {"reason": "NO_REGISTERED_REPO: repo missing"})
                got = append_block_reason([ev], {kind}, "[kanban] Task t_1 blocked.")
                self.assertEqual(
                    got,
                    f"[kanban] Task t_1 blocked.\n{BLOCK_REASON_PREFIX}NO_REGISTERED_REPO: repo missing",
                )

    def test_reads_json_string_payload(self):
        ev = self._ev("blocked", json.dumps({"reason": "needs cluster name"}))
        got = append_block_reason([ev], {"blocked"}, "hdr")
        self.assertEqual(got, f"hdr\n{BLOCK_REASON_PREFIX}needs cluster name")

    def test_uses_newest_blocked_event_reason(self):
        events = [
            self._ev("blocked", {"reason": "older reason"}),
            self._ev("commented", {"reason": "ignored comment"}),
            self._ev("blocked", {"reason": "newer reason"}),
        ]
        got = append_block_reason(events, {"blocked"}, "hdr")
        self.assertEqual(got, f"hdr\n{BLOCK_REASON_PREFIX}newer reason")

    def test_leaves_non_blocked_wake_unchanged(self):
        ev = self._ev("blocked", {"reason": "should not append"})
        self.assertEqual(append_block_reason([ev], {"completed"}, "hdr"), "hdr")

    def test_idempotent_when_reason_line_already_present(self):
        ev = self._ev("blocked", {"reason": "new reason"})
        existing = f"hdr\n{BLOCK_REASON_PREFIX}already there"
        self.assertEqual(append_block_reason([ev], {"blocked"}, existing), existing)

    def test_clips_long_reason_preserving_the_start_at_word_boundary(self):
        prefix = "NO_REGISTERED_REPO: fact and remedy first. "
        ev = self._ev("blocked", {"reason": prefix + ("word " * (BLOCK_REASON_MAX_CHARS // 4))})
        got = append_block_reason([ev], {"blocked"}, "hdr")
        body = got.split(f"\n{BLOCK_REASON_PREFIX}", 1)[1]
        self.assertTrue(body.startswith(prefix))
        self.assertTrue(body.endswith(ELLIPSIS))
        self.assertLessEqual(len(body), BLOCK_REASON_MAX_CHARS)
        # Small positive limit still clips safely instead of returning unclipped text.
        tiny = append_block_reason([self._ev("blocked", {"reason": "abcdef"})], {"blocked"}, "hdr", limit=2)
        self.assertEqual(tiny, f"hdr\n{BLOCK_REASON_PREFIX}ab")

    def test_empty_missing_or_malformed_payload_is_fail_soft(self):
        for payload in (None, {}, {"reason": ""}, {"reason": "   "}, {"reason": 123}, "not-json"):
            with self.subTest(payload=payload):
                ev = self._ev("blocked", payload)
                self.assertEqual(append_block_reason([ev], {"blocked"}, "hdr"), "hdr")
        self.assertEqual(append_block_reason(None, {"blocked"}, "hdr"), "hdr")
        self.assertEqual(append_block_reason([object()], {"blocked"}, "hdr"), "hdr")
        self.assertEqual(append_block_reason([], {"blocked"}, None), "")


if __name__ == "__main__":
    unittest.main()

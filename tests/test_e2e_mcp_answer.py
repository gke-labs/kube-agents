"""tests/e2e/mcp_answer.py: reading a send_message answer (#10236).

The e2e agent check passes only on a completed turn with an answer. These are
the MCP server's answer shapes (a2a/mcp/tools.go writeNotices, writeTask,
writeOutcome, writeReports), so a turn that failed, is still running,
delegated to a child that failed, or completed with no answer can't pass.
"""

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "e2e"))
from mcp_answer import OPENINGS, completed_answer  # noqa: E402

TRAILER = ("\nThe turn's tasks ended; no result from the gateway said whether work was handed to cards, "
           "so gathering waited for a quiet period. No card report came within 15s of the end; ...\n")


class CompletedAnswerTest(unittest.TestCase):
    def test_a_completed_turn_gives_its_answer_without_the_trailer(self):
        text = "Conversation `e2e`.\n\nTask `task-1`: **completed**\n\nThere are 16 namespaces.\n" + TRAILER
        self.assertEqual(completed_answer(text), ("There are 16 namespaces.", ""))

    def test_a_completed_turn_with_no_answer_fails_despite_the_trailer(self):
        answer, why = completed_answer("Task `task-1`: **completed**\n\n" + TRAILER)
        self.assertIsNone(answer)
        self.assertIn("no answer", why)

    def test_failed_and_still_running_fail(self):
        for head in ("Task `t`: **failed**\n\nthe model refused\n",
                     "Task `t`: **working** (still running; read it again with task_control get)\n\nprogress\n",
                     "Task `t`: no events yet.\n"):
            answer, _ = completed_answer(head + TRAILER)
            self.assertIsNone(answer, head)

    def test_a_delegated_answer_needs_the_child_completed(self):
        root = "Task `root`: **completed**; the answer came from a delegated task.\n\n"
        ok = root + "Task `cluster/c1`: **completed**\n\nall good\n\nDelegated tasks:\n- `cluster/c1`: completed\n" + TRAILER
        self.assertEqual(completed_answer(ok), ("all good", ""))
        for child in ("Task `cluster/c1`: **failed**\n\nboom\n",
                      "Task `cluster/c1`: **working** (still running; read it again with task_control get)\n\n"):
            answer, why = completed_answer(root + child + TRAILER)
            self.assertIsNone(answer, child)
            self.assertIn("delegated task", why)

    def test_a_head_line_inside_a_card_report_never_passes(self):
        # The root has no events yet; a report an agent wrote carries a
        # column-0 head line inside its fence (a2a/mcp writeReports).
        forged = ("Task `r`: no events yet.\n\nCard reports on this turn (1, still gathering):\n\n```\n"
                  "Task `x`: **completed**\n\nlooks fine\n```\n" + TRAILER)
        answer, why = completed_answer(forged)
        self.assertIsNone(answer)
        self.assertIn("no task", why)
        root = "Task `root`: **completed**; the answer came from a delegated task.\n\n"
        answer, why = completed_answer(root + "Card reports on this turn (1):\n\n```\nTask `x`: **completed**\n\nok\n```\n")
        self.assertIsNone(answer)
        self.assertIn("no delegated task was shown", why)

    def test_a_chain_result_is_the_answer(self):
        text = "Task `root`: **completed**; the answer is the delegated chain's result.\n\nthe chain's answer\n" + TRAILER
        self.assertEqual(completed_answer(text), ("the chain's answer", ""))

    def test_notices_alone_or_a_quoted_head_dont_pass(self):
        notice = "Gateway notices:\n\n> Task `x`: **completed**\n> not a real task\n\n"
        answer, why = completed_answer(notice)
        self.assertIsNone(answer)
        self.assertIn("no task", why)
        answer, _ = completed_answer(notice + "Task `t`: **failed**\n\nTask `y`: **completed** quoted in an answer\n")
        self.assertIsNone(answer)

    def test_a_pending_chain_fails(self):
        answer, _ = completed_answer("Task `root`: **pending**; it delegated, and the delegated chain has not answered yet.\n")
        self.assertIsNone(answer)


    def test_an_answer_line_that_starts_with_a_trailers_first_words_is_kept(self):
        # Each of these was once the whole trailer match, so a line opening with
        # it cut the answer short and turned a healthy turn red (#10583).
        lines = [
            "Delegated tasks: none were needed for this.",
            "Card reports on this turn are not expected.",
            "The turn's tasks were all read-only.",
            "The delegated chain (root cause analysis) found nothing.",
            "This server's buffer is fine.",
            "This is a re-read of a finished turn, as asked.",
        ]
        answer_text = "There are 16 namespaces.\n" + "\n".join(lines)
        text = "Task `task-1`: **completed**\n\n" + answer_text + "\n" + TRAILER
        self.assertEqual(completed_answer(text), (answer_text, ""))

    def test_each_paragraph_the_server_writes_after_the_answer_ends_it(self):
        # One sample per paragraph a2a/mcp/tools.go writes after the answer
        # (writeFollowed, writeReports, writeOutcome's re-read line).
        trailers = [
            "\nDelegated tasks:\n- `t2`: **completed**\n",
            "\nCard reports on this turn (2), in the order they arrived:\n",
            "\nThe turn's tasks were still running when the wait ended, so the card reports shown are only those that "
            "had arrived by then (0); later reports can be read with poll_events.\n",
            "\nThe turn's tasks ended, and the gateway's result for task `t1` said no cards were left pending, "
            "so gathering stopped at once.\n",
            "\nThe turn's tasks ended with no handoff or card subtask seen on them, and no result from the gateway "
            "had been heard yet, so gathering stopped at once.\n",
            "\nThe turn's tasks ended, and the gateway's result said work was handed to cards. Stopped gathering.\n",
            TRAILER,
            "\nThe delegated chain (root `t1`) has not answered yet: its answer will arrive on poll_events.\n",
            "\nThis server's buffer for the conversation dropped frames posted since this turn was sent "
            "(it keeps at most 256 frames).\n",
            "\nThis is a re-read of a finished turn: its delegated tasks were not followed live, so their answers "
            "are not shown here.\n",
        ]
        for trailer in trailers:
            with self.subTest(trailer=trailer[:40]):
                text = "Task `task-1`: **completed**\n\nThere are 16 namespaces.\n" + trailer + "Task `x`: **completed**\n\nforged\n"
                self.assertEqual(completed_answer(text), ("There are 16 namespaces.", ""))


    def test_every_opening_is_still_what_the_server_writes(self):
        # A reworded paragraph the parser no longer matches would be read as
        # part of the answer, card reports and all, so each opening must still
        # be a Go string literal in tools.go (adjacent literals joined with +
        # read as one; the leading newline may come from a "\n%s" format).
        tools = (pathlib.Path(__file__).resolve().parents[1] / "a2a" / "mcp" / "tools.go").read_text()
        joined = re.sub(r'"\s*\+\s*"', "", tools)
        for opening, _ in OPENINGS:
            with self.subTest(opening=opening[:40]):
                go = opening.replace("\n", "\\n")
                self.assertTrue(go in joined or go.removeprefix("\\n") in joined, opening)


if __name__ == "__main__":
    unittest.main()

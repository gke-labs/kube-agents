"""Unit tests for the saved-tool-result card refusal installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches
"""

import tempfile
import unittest
from pathlib import Path

import apply_kanban_spillover_guard as applier
import kanban_spillover_guard as guard

# The #9314 shape: card t_7757360a on a dev install, 2026-12-11.
FRONT_DOOR_PATH = "/opt/data/cache/spillover/call_7841672636220887002__thought__ZTI0ODMwYTct.txt"
WORKER_PATH = "/opt/data/profiles/platform/cache/spillover/call_43068830851772.txt"
PERSISTED = (
    "<persisted-output>\nThis tool result was too large (184,201 characters, 179.9 KB).\n"
    f"Full output saved to: {FRONT_DOOR_PATH}\n"
)


class TestTheRefusal(unittest.TestCase):
    def test_a_body_naming_the_front_doors_spillover_file_is_refused(self):
        text = guard.refuse_spillover_reference(
            "Find triage task ID", f"Read the JSON file at `{FRONT_DOOR_PATH}`")
        self.assertIn("kanban_create refused", text)
        self.assertIn("body", text)

    def test_the_refusal_says_to_put_the_facts_in_the_card(self):
        text = guard.refuse_spillover_reference("t", FRONT_DOOR_PATH)
        self.assertIn("Put the facts the worker needs into the card's body instead", text)

    def test_the_refusal_offers_a_way_for_a_caller_with_no_file_tools(self):
        """The front door has no read_file or execute_code, so reading the file can't be the only way."""
        text = guard.refuse_spillover_reference("t", FRONT_DOOR_PATH)
        self.assertIn("if you have read_file", text)
        self.assertIn("re-run the call narrower (a smaller limit or a filter)", text)

    def test_the_refusal_does_not_hand_the_lookup_to_the_worker(self):
        """A platform worker has no kanban_list: told to fetch the listing itself, it blocked."""
        text = guard.refuse_spillover_reference("t", FRONT_DOOR_PATH)
        self.assertNotIn("say what to look up", text)
        self.assertIn("Don't ask the worker to fetch it again", text)

    def test_a_worker_profiles_spillover_path_is_refused(self):
        self.assertIsNotNone(guard.refuse_spillover_reference("t", f"See {WORKER_PATH}"))

    def test_a_title_naming_a_spillover_path_is_refused_as_the_title(self):
        text = guard.refuse_spillover_reference(f"Read {WORKER_PATH}", None)
        self.assertIn("title", text)

    def test_a_persisted_output_block_is_refused(self):
        self.assertIsNotNone(guard.refuse_spillover_reference("Summarize", PERSISTED))

    def test_a_persisted_output_tag_alone_is_refused_with_its_own_advice(self):
        """A pasted notice whose path line was cut: say to take the block out, not where the file is."""
        text = guard.refuse_spillover_reference("Summarize", "<persisted-output> preview of the board")
        self.assertIn("carries a `<persisted-output>` block", text)
        self.assertIn("Take the block out", text)
        self.assertNotIn("points at a saved tool result", text)

    def test_the_spillover_directory_without_a_trailing_slash_is_refused(self):
        self.assertIsNotNone(guard.refuse_spillover_reference(
            "t", "ls /opt/data/cache/spillover and read the newest file"))

    def test_a_path_under_the_sandbox_fallback_directory_is_refused(self):
        """Where upstream saves a result when the host-side write fails."""
        self.assertIsNotNone(guard.refuse_spillover_reference("t", "Read /tmp/hermes-results/call_x.txt"))
        self.assertIsNotNone(guard.refuse_spillover_reference("t", "Read /var/tmp/sbx/hermes-results/call_x.txt"))

    def test_the_fallback_directory_without_a_trailing_slash_is_refused(self):
        self.assertIsNotNone(guard.refuse_spillover_reference("t", "ls /tmp/hermes-results and read the newest file"))
        self.assertIsNotNone(guard.refuse_spillover_reference("t", "check /var/tmp/sbx/hermes-results"))


class TestWhatPasses(unittest.TestCase):
    def test_a_body_with_the_content_copied_in_passes(self):
        self.assertIsNone(guard.refuse_spillover_reference(
            "Find the triage card", "The board lists t_1a2b3c4d (drift triage, done)."))

    def test_a_cache_without_the_spillover_directory_passes(self):
        self.assertIsNone(guard.refuse_spillover_reference("Check cache", "/opt/data/cache/models/x.bin"))

    def test_the_word_spillover_alone_passes(self):
        """Compute-class capacity spillover is a real topic for a card."""
        self.assertIsNone(guard.refuse_spillover_reference(
            "Review the CUD exhaustion spillover pattern", "Use capacity-quota-spillover.yaml."))

    def test_a_missing_or_non_text_body_passes(self):
        self.assertIsNone(guard.refuse_spillover_reference("t", None))
        self.assertIsNone(guard.refuse_spillover_reference("t", 42))


class TestTheMarkers(unittest.TestCase):
    def test_outside_hermes_the_fallback_literals_are_used(self):
        paths, tag = guard.markers()
        self.assertEqual(paths, ("cache/spillover", "/hermes-results"))
        self.assertEqual(tag, "<persisted-output>")

    def test_a_results_directory_named_otherwise_passes(self):
        self.assertIsNone(guard.refuse_spillover_reference("t", "Upload the eval results to gs://bench-results/"))


class TestTheApplier(unittest.TestCase):
    HANDLER = (
        "def _handle_create(args: dict, **kw) -> str:\n"
        '    title = _require_text(args, "title")\n'
        f"{applier.ANCHOR}"
        '    with _board(args.get("board")) as (kb, conn):\n'
        "        pass\n"
    )

    def tree(self):
        root = Path(tempfile.mkdtemp())
        (root / "tools").mkdir()
        (root / applier.RELATIVE).write_text(self.HANDLER)
        return root

    def test_the_gate_lands_after_parents_and_before_the_board(self):
        root = self.tree()
        applier.apply(root)
        text = (root / applier.RELATIVE).read_text()
        gate = text.index("_kanban_refuse_spillover_reference(title")
        self.assertLess(text.index(applier.ANCHOR), gate)
        self.assertLess(gate, text.index("with _board("))
        self.assertIn("from tools.kanban_spillover_guard import", text)

    def test_a_second_run_is_refused(self):
        root = self.tree()
        applier.apply(root)
        with self.assertRaises(SystemExit):
            applier.apply(root)

    def test_a_missing_anchor_is_refused(self):
        root = Path(tempfile.mkdtemp())
        (root / "tools").mkdir()
        (root / applier.RELATIVE).write_text("def _handle_create(args):\n    pass\n")
        with self.assertRaises(SystemExit):
            applier.apply(root)


if __name__ == "__main__":
    unittest.main()

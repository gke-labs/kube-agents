"""Unit tests for the spillover re-refusal installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches
"""

import contextvars
import os
import tempfile
import threading
import unittest
from pathlib import Path

import apply_kanban_spillover_refile as applier
import kanban_spillover_refile as refile

LISTING = "\n".join([
    '{"tasks": [',
    '{"id": "t_1a2b3c4d", "title": "Count nodes", "status": "done"},',
    '{"id": "t_5e6f7a8b", "title": "List clusters", "status": "done"}',
    "]}",
])
TITLE = "Summarize recent done cards"
RESTATED = "The user wants a summary of the done cards on the board (up to 200 of them)."


class SpilloverHome(unittest.TestCase):
    """Each test gets its own $HERMES_HOME, whose cache/spillover is the caller's own."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self._env = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)
        self.spill = self.home / "cache" / "spillover"
        self.spill.mkdir(parents=True)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._env

    def saved(self, text: str = LISTING, name: str = "call_123__thought__abc.txt") -> str:
        path = self.spill / name
        path.write_text(text)
        return str(path)

    def refused_then(self, path, *refiles):
        """In one turn: the card naming ``path`` is refused, then each (title, body, assignee) re-file is checked."""

        def turn():
            refile.note_refusal(TITLE, f"Read the JSON file at `{path}` and summarize the done cards.", "platform")
            return [refile.refuse_refile(t, b, a) for t, b, a in refiles]

        return refile.turn_scoped(turn)()


class TestTheReRefusal(SpilloverHome):
    def test_a_refile_with_none_of_the_listing_is_refused_once(self):
        [text] = self.refused_then(self.saved(), (TITLE, RESTATED, "platform"))
        self.assertIn("kanban_create refused: this card is the one just refused", text)

    def test_the_refusal_names_no_tool_the_worker_lacks_and_no_listing_id(self):
        """Shown a real ID, a model could echo it and pass without copying anything."""
        [text] = self.refused_then(self.saved(), (TITLE, RESTATED, "platform"))
        self.assertNotIn("kanban_list", text)
        self.assertNotIn("t_1a2b3c4d", text)
        self.assertNotIn("t_5e6f7a8b", text)
        self.assertIn("they look like `t_` and eight hex digits", text)
        self.assertIn("The worker can't list the board or read your saved copy", text)

    def test_a_refile_carrying_a_task_id_from_the_listing_passes_and_disarms(self):
        results = self.refused_then(
            self.saved(),
            (TITLE, "Summarize: t_5e6f7a8b List clusters (done)", "platform"),
            (TITLE, RESTATED, "platform"),
        )
        self.assertEqual(results, [None, None])

    def test_an_id_in_the_title_counts(self):
        [r] = self.refused_then(self.saved(), (TITLE + " t_1a2b3c4d", RESTATED, "platform"))
        self.assertIsNone(r)

    def test_an_id_not_from_the_listing_does_not_count(self):
        [r] = self.refused_then(self.saved(), (TITLE, RESTATED + " t_deadbeef", "platform"))
        self.assertIsNotNone(r)

    def test_after_one_re_refusal_the_next_refile_goes_through(self):
        """No loop: a model that can't produce the facts still gets its card filed."""
        first, second, third = self.refused_then(self.saved(), *[(TITLE, RESTATED, "platform")] * 3)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertIsNone(third)

    def test_a_second_spillover_refusal_rearms(self):
        path = self.saved()

        def turn():
            out = []
            for _ in range(2):
                refile.note_refusal(TITLE, f"Read {path}", "platform")
                out.append(refile.refuse_refile(TITLE, RESTATED, "platform"))
            return out

        first, second = refile.turn_scoped(turn)()
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)

    def test_a_refile_with_a_reworded_title_but_the_same_body_counts(self):
        path = self.saved()

        def turn():
            refile.note_refusal(TITLE, f"Read {path}. Summarize the done cards: how many, and the five most recent.", "platform")
            return refile.refuse_refile("Board summary", "Summarize the done cards: how many, and the five most recent.", "platform")

        self.assertIsNotNone(refile.turn_scoped(turn)())


    def test_a_refile_of_a_title_that_named_the_saved_path_counts(self):
        """The path's tokens are not part of what a re-file can repeat."""
        path = self.saved()

        def turn():
            refile.note_refusal(f"Summarize the done cards in {path}", None, "platform")
            return refile.refuse_refile("Summarize the done cards", None, "platform")

        self.assertIsNotNone(refile.turn_scoped(turn)())


class TestWhatIsNotARefile(SpilloverHome):
    def test_an_unrelated_card_passes_and_leaves_the_state_armed(self):
        """A fan-out's other card neither spends the re-refusal nor disarms it."""
        unrelated, refiled = self.refused_then(
            self.saved(),
            ("Check node pressure on prod-eu", "Look at kubelet pressure conditions on prod-eu nodes.", "platform"),
            (TITLE, RESTATED, "platform"),
        )
        self.assertIsNone(unrelated)
        self.assertIsNotNone(refiled)

    def test_an_unrelated_card_quoting_a_listing_id_does_not_disarm(self):
        unrelated, refiled = self.refused_then(
            self.saved(),
            ("Look into an old card", "Why did t_1a2b3c4d take so long?", "platform"),
            (TITLE, RESTATED, "platform"),
        )
        self.assertIsNone(unrelated)
        self.assertIsNotNone(refiled)

    def test_one_shared_word_is_not_a_refile(self):
        """A refused title left with one word once the path is out ("Read <path>") doesn't match every card using it."""
        path = self.saved()

        def turn():
            refile.note_refusal(f"Read {path}", None, "platform")
            return refile.refuse_refile("Read the gateway logs for errors", "Check pod logs in kubeagents-system", "platform")

        self.assertIsNone(refile.turn_scoped(turn)())

    def test_a_card_for_another_assignee_is_not_a_refile(self):
        [r] = self.refused_then(self.saved(), (TITLE, RESTATED, "cluster-prod-eu"))
        self.assertIsNone(r)


class TestWhatArmsNothing(SpilloverHome):
    def test_a_saved_file_that_does_not_exist_arms_nothing(self):
        [r] = self.refused_then(str(self.spill / "call_missing.txt"), (TITLE, RESTATED, "platform"))
        self.assertIsNone(r)

    def test_a_saved_result_without_task_ids_arms_nothing(self):
        """A large log or another tool's result: there's no listing to require."""
        [r] = self.refused_then(self.saved("2026-12-11T10:00:00Z ERROR x\n" * 50), (TITLE, RESTATED, "platform"))
        self.assertIsNone(r)

    def test_a_path_followed_by_punctuation_still_arms(self):
        path = self.saved()
        for written in (f"{path}.", f"{path},", f"**{path}**", f"file:{path}", f"({path})",
                        f"**file:{path}**", f"{{file:{path}}}", f"*file:{path}*."):
            with self.subTest(written=written):

                def turn():
                    refile.note_refusal(TITLE, f"Read {written} then summarize", "platform")
                    return refile.refuse_refile(TITLE, RESTATED, "platform")

                self.assertIsNotNone(refile.turn_scoped(turn)())

    def test_a_path_outside_the_callers_spillover_dir_is_not_read(self):
        """Another directory named cache/spillover, a `..` escape: neither is the caller's saved result."""
        elsewhere = Path(tempfile.mkdtemp()) / "cache" / "spillover"
        elsewhere.mkdir(parents=True)
        (elsewhere / "call_x.txt").write_text(LISTING)
        secret = self.home / "secret.txt"
        secret.write_text("t_deadbeef")
        for path in (str(elsewhere / "call_x.txt"), f"{self.spill}/../../secret.txt"):
            with self.subTest(path=path):
                [r] = self.refused_then(path, (TITLE, RESTATED, "platform"))
                self.assertIsNone(r)

    def test_a_sandbox_fallback_path_is_not_read(self):
        """The sandbox's hermes-results isn't in this process; nothing to read there."""
        d = Path(tempfile.mkdtemp()) / "hermes-results"
        d.mkdir()
        (d / "call_x.txt").write_text(LISTING)
        [r] = self.refused_then(str(d / "call_x.txt"), (TITLE, RESTATED, "platform"))
        self.assertIsNone(r)

    def test_a_non_regular_file_is_not_read(self):
        fifo = self.spill / "call_fifo.txt"
        os.mkfifo(fifo)
        [r] = self.refused_then(str(fifo), (TITLE, RESTATED, "platform"))
        self.assertIsNone(r)

    def test_outside_a_turn_nothing_is_kept_or_refused(self):
        refile.note_refusal(TITLE, f"Read {self.saved()}", "platform")
        self.assertIsNone(refile.refuse_refile(TITLE, RESTATED, "platform"))


class TestTurnScope(SpilloverHome):
    def test_a_new_turn_starts_clean(self):
        path = self.saved()
        refile.turn_scoped(lambda: refile.note_refusal(TITLE, f"Read {path}", "platform"))()
        self.assertIsNone(refile.turn_scoped(lambda: refile.refuse_refile(TITLE, RESTATED, "platform"))())

    def test_tool_calls_in_copied_contexts_share_the_turns_state(self):
        """Upstream runs each tool call in a copy of the turn's context."""
        path = self.saved()

        def turn():
            contextvars.copy_context().run(refile.note_refusal, TITLE, f"Read {path}", "platform")
            result = {}
            ctx = contextvars.copy_context()
            worker = threading.Thread(target=lambda: ctx.run(lambda: result.update(r=refile.refuse_refile(TITLE, RESTATED, "platform"))))
            worker.start()
            worker.join()
            return result["r"]

        self.assertIsNotNone(refile.turn_scoped(turn)())

    def test_turn_scoped_restores_the_outer_value(self):
        refile.turn_scoped(lambda: None)()
        self.assertIsNone(refile.current())


class TestTheApplier(unittest.TestCase):
    API = (
        "class APIServerAdapter:\n"
        "    async def _run_agent(self):\n"
        f"{applier.EXECUTOR_ANCHOR}"
    )
    TOOLS = (
        "def _handle_create(args: dict, **kw) -> str:\n"
        '    title = _require_text(args, "title")\n'
        '    assignee = args.get("assignee")\n'
        f"{applier.GATE_ANCHOR}"
        '    with _board(args.get("board")) as (kb, conn):\n'
        "        pass\n"
    )

    def tree(self, api=None, tools=None):
        root = Path(tempfile.mkdtemp())
        (root / "tools").mkdir()
        (root / "gateway" / "platforms").mkdir(parents=True)
        (root / applier.API_RELATIVE).write_text(self.API if api is None else api)
        (root / applier.TOOLS_RELATIVE).write_text(self.TOOLS if tools is None else tools)
        return root

    def test_both_files_are_patched(self):
        root = self.tree()
        applier.apply(root)
        api = (root / applier.API_RELATIVE).read_text()
        tools = (root / applier.TOOLS_RELATIVE).read_text()
        wrap = api.index("_run = _kanban_spill_turn(_run)")
        self.assertLess(wrap, api.index(applier.EXECUTOR_ANCHOR), "the turn is wrapped before the executor call")
        self.assertIn(applier.EXECUTOR_ANCHOR, api, "the executor line itself is unchanged")
        self.assertIn("from tools.kanban_spillover_refile import turn_scoped", api)
        refused = tools.index("return tool_error(_spillover_err)")
        self.assertLess(tools.index('_kanban_spill_note_refusal(title, args.get("body"), assignee)'), refused)
        self.assertLess(refused, tools.index('_kanban_spill_refuse_refile(title, args.get("body"), assignee)'))
        self.assertLess(tools.index("_kanban_spill_refuse_refile(title"), tools.index("with _board("))

    def test_a_second_run_is_refused(self):
        root = self.tree()
        applier.apply(root)
        with self.assertRaises(SystemExit):
            applier.apply(root)

    def test_a_missing_executor_anchor_is_refused(self):
        root = self.tree(api="class APIServerAdapter:\n    pass\n")
        with self.assertRaises(SystemExit):
            applier.apply(root)

    def test_a_missing_spillover_gate_is_refused(self):
        """Without kanban_spillover_guard applied first there's nothing to hook."""
        root = self.tree(tools="def _handle_create(args):\n    pass\n")
        with self.assertRaises(SystemExit):
            applier.apply(root)


if __name__ == "__main__":
    unittest.main()

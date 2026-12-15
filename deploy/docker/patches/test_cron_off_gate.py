"""Tests for the Hermes cron off-switch gate (cron_off_gate.py) and its applier.

The gate module is tested directly. The applier is tested against the text of
``cron/scheduler.py`` it was derived from, as the skip ledger left it, and the
patched excerpt of ``tick`` is then run with stubs. ``verify_cron_off_gate.py``
drives the real ``tick`` in the image build.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import textwrap
import unittest
from pathlib import Path

import cron_off_gate as gate
from apply_cron_off_gate import (
    ADVANCE,
    ADVANCE_PATCHED,
    BUILD_MARKER,
    IMPORT,
    IMPORT_PATCHED,
    RELATIVE,
    apply,
)
from cron_skip_ledger import SKIP_REASONS, SKIP_YIELDED


class GateTest(unittest.TestCase):
    def setUp(self):
        gate._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "yield.json"
        self.env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(self.path)}

    def write(self, doc):
        text = doc if isinstance(doc, str) else json.dumps(doc)
        self.path.write_text(text, encoding="utf-8")
        # A new mtime, as the kubelet's swap gives, even within one clock tick.
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def filter(self, ids, env=None):
        recorded = []
        kept = gate.filter_due([{"id": i} for i in ids], recorded.append, env if env is not None else self.env)
        return [j["id"] for j in kept], recorded

    def test_a_listed_job_is_skipped_and_recorded_and_the_rest_run(self):
        self.write({"yield": ["a"]})
        self.assertEqual(self.filter(["a", "b"]), (["b"], ["a"]))

    def test_without_the_switch_or_a_file_nothing_yields(self):
        self.write({"yield": ["a"]})
        for env in ({}, {gate.SWITCH_ENV: "on", gate.YIELD_FILE_ENV: str(self.path)}, {gate.SWITCH_ENV: gate.SWITCH_OFF}):
            with self.subTest(env=env):
                self.assertEqual(self.filter(["a", "b"], env), (["a", "b"], []))
                self.assertEqual(gate.read_yield_list(env).state, gate.STATE_INACTIVE)

    def test_a_missing_file_runs_everything_silently(self):
        with self.assertNoLogs(gate.logger, logging.WARNING):
            self.assertEqual(self.filter(["a"]), (["a"], []))
        self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_MISSING)

    def test_an_unreadable_file_runs_everything_and_warns_once(self):
        for bad in ("{not json", json.dumps(["a"]), json.dumps({"yield": "a"}), json.dumps({"yield": [1]}),
                    json.dumps({"yield": ["a"], "mark": "a"}), json.dumps({"yield": [""]}),
                    json.dumps({"yield": ["x" * (gate.MAX_ID_LEN + 1)]}),
                    json.dumps({"yield": [f"j{i}" for i in range(gate.MAX_IDS + 1)]})):
            with self.subTest(bad=bad[:40]):
                gate._reset_for_tests()
                self.write(bad)
                with self.assertLogs(gate.logger, logging.WARNING) as logs:
                    self.assertEqual(self.filter(["a"]), (["a"], []))
                    self.write(bad + " ")  # a second change: still one warning per process
                    self.assertEqual(self.filter(["a"]), (["a"], []))
                self.assertEqual(len([r for r in logs.records if r.levelno == logging.WARNING]), 1)
                self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)

    def test_an_oversized_file_is_unreadable(self):
        self.write(json.dumps({"yield": ["a"], "pad": "x" * gate.MAX_FILE_BYTES}))
        with self.assertLogs(gate.logger, logging.WARNING):
            self.assertEqual(gate.read_yield_list(self.env).state, gate.STATE_UNREADABLE)

    def test_a_change_to_the_file_is_picked_up(self):
        self.write({"yield": ["a"]})
        self.assertEqual(self.filter(["a", "b"]), (["b"], ["a"]))
        self.write({"yield": ["b"]})
        self.assertEqual(self.filter(["a", "b"]), (["a"], ["b"]))
        self.write({"yield": []})
        self.assertEqual(self.filter(["a", "b"]), (["a", "b"], []))

    def test_each_yielded_job_is_logged_once_per_change(self):
        self.write({"yield": ["a"]})
        with self.assertLogs(gate.logger, logging.INFO) as logs:
            self.filter(["a"])
            self.filter(["a"])
            self.write({"yield": ["a", "b"]})
            self.filter(["a"])
        self.assertEqual(len([r for r in logs.records if "job a yields" in r.getMessage()]), 2)

    def test_mark_is_kept_within_yield(self):
        self.write({"yield": ["a", "b"], "mark": ["a", "c"]})
        listed = gate.read_yield_list(self.env)
        self.assertEqual((listed.yield_ids, listed.mark_ids), (frozenset({"a", "b"}), frozenset({"a"})))
        self.write({"yield": ["a"]})
        self.assertEqual(gate.read_yield_list(self.env).mark_ids, frozenset())

    def test_the_gate_reads_only_the_operators_list_never_a_jobs_mark(self):
        # A job record carrying the persistent mark, as one planted on the
        # agent-writable volume would: it is not on the list, so it runs.
        self.write({"yield": ["a"]})
        jobs = [{"id": "a"}, {"id": "planted", gate.MARK_FIELD: gate.MARK_VALUE, "enabled": False}]
        recorded = []
        kept = gate.filter_due(jobs, recorded.append, self.env)
        self.assertEqual(([j["id"] for j in kept], recorded), (["planted"], ["a"]))

    def test_a_failing_record_still_skips_the_job(self):
        self.write({"yield": ["a"]})

        def boom(_):
            raise RuntimeError("ledger full")

        kept = gate.filter_due([{"id": "a"}, {"id": "b"}], boom, self.env)
        self.assertEqual([j["id"] for j in kept], ["b"])

    def test_jobs_without_a_string_id_run(self):
        self.write({"yield": ["a"]})
        kept = gate.filter_due([{"id": None}, "not a job", {"id": "a"}], lambda _: None, self.env)
        self.assertEqual(kept, [{"id": None}, "not a job"])

    def test_the_ledger_knows_the_reason(self):
        self.assertEqual(gate.SKIP_YIELDED, SKIP_YIELDED)
        self.assertIn(SKIP_YIELDED, SKIP_REASONS)


# The excerpt of cron/scheduler.py (v2026.9.14 after apply_cron_skip_ledger.py)
# that the two anchors sit in.
SCHEDULER = textwrap.dedent(
    '''\
    from tools.cron_skip_ledger import (
        SKIP_ALREADY_RUNNING,
        SKIP_INTERPRETER_SHUTDOWN,
        record_skip,
    )
    # Response marker that suppresses delivery (output is still saved locally for audit).
    SILENT_MARKER = "[SILENT]"


    def tick(verbose=True, adapters=None, loop=None, sync=True, *, can_dispatch=None):
        try:
            due_jobs = get_due_jobs()
            if not due_jobs:
                _sweep_mcp_orphans()
                return 0

            advance_next_runs([job["id"] for job in due_jobs])

            submitted = []
            for job in due_jobs:
                submitted.append(job["id"])
            return submitted
        finally:
            pass
    '''
)


class ApplierTest(unittest.TestCase):
    def setUp(self):
        gate._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "cron").mkdir()
        (self.root / RELATIVE).write_text(SCHEDULER, encoding="utf-8")

    def read(self):
        return (self.root / RELATIVE).read_text(encoding="utf-8")

    def run_tick(self, source, env):
        calls = {"advanced": [], "skipped": [], "orphans": 0}
        namespace = {
            "get_due_jobs": lambda: [{"id": "yields"}, {"id": "keeps"}],
            "advance_next_runs": lambda ids: calls["advanced"].append(list(ids)),
            "record_skip": lambda job_id, **kw: calls["skipped"].append((job_id, kw)),
            "_cron_off_gate_filter": lambda jobs, record: gate.filter_due(jobs, record, env),
            "SKIP_YIELDED": SKIP_YIELDED,
            "_sweep_mcp_orphans": lambda: calls.__setitem__("orphans", calls["orphans"] + 1),
        }
        # The excerpt's imports are replaced by the namespace above.
        body = source.split('SILENT_MARKER = "[SILENT]"', 1)[1]
        exec(compile(body, RELATIVE, "exec"), namespace)
        return namespace["tick"](), calls

    def test_the_anchors_are_each_in_the_excerpt_once(self):
        for anchor in (IMPORT, ADVANCE):
            self.assertEqual(SCHEDULER.count(anchor), 1, anchor)

    def test_the_patched_tick_skips_after_the_advance_and_records_the_reason(self):
        apply(self.root)
        source = self.read()
        self.assertIn(IMPORT_PATCHED, source)
        self.assertIn(ADVANCE_PATCHED, source)
        listing = self.root / "yield.json"
        listing.write_text(json.dumps({"yield": ["yields"]}), encoding="utf-8")
        env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(listing)}
        submitted, calls = self.run_tick(source, env)
        self.assertEqual(submitted, ["keeps"])
        self.assertEqual(calls["advanced"], [["yields", "keeps"]])
        self.assertEqual(calls["skipped"], [("yields", {"source": "builtin", "reason": SKIP_YIELDED})])

    def test_a_tick_left_with_nothing_returns_as_an_idle_tick(self):
        apply(self.root)
        listing = self.root / "yield.json"
        listing.write_text(json.dumps({"yield": ["yields", "keeps"]}), encoding="utf-8")
        env = {gate.SWITCH_ENV: gate.SWITCH_OFF, gate.YIELD_FILE_ENV: str(listing)}
        submitted, calls = self.run_tick(self.read(), env)
        self.assertEqual((submitted, calls["orphans"]), (0, 1))

    def test_unused_the_patched_tick_runs_what_upstream_runs(self):
        apply(self.root)
        self.assertEqual(self.run_tick(self.read(), {})[0], ["yields", "keeps"])

    def test_a_second_run_is_refused(self):
        apply(self.root)
        with self.assertRaises(SystemExit) as caught:
            apply(self.root)
        self.assertIn(BUILD_MARKER, str(caught.exception))

    def test_a_missing_skip_ledger_import_fails_naming_the_order(self):
        (self.root / RELATIVE).write_text(SCHEDULER.replace("    record_skip,\n", ""), encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            apply(self.root)
        self.assertIn("apply_cron_skip_ledger.py", str(caught.exception))
        self.assertEqual(self.read(), SCHEDULER.replace("    record_skip,\n", ""))

    def test_a_moved_advance_fails_the_build_and_writes_nothing(self):
        moved = SCHEDULER.replace(ADVANCE, '        advance_next_runs(ids)\n')
        (self.root / RELATIVE).write_text(moved, encoding="utf-8")
        with self.assertRaises(SystemExit):
            apply(self.root)
        self.assertEqual(self.read(), moved)


if __name__ == "__main__":
    unittest.main()

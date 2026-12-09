"""Tests for scripts/skill_usage_report.py: skill loads counted from run records."""

from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import skill_usage_report as sur  # noqa: E402

CATALOGUE = {
    "platform": {"fleet-audit", "gke-upgrades", "submit-suggestion"},
    "cluster": {"gke-upgrades", "pod-crashloop-oom"},
    "tse": {"support-escalation-bundle"},
}


def _view(name, agent="platform", file_path=None):
    args = {"name": name}
    if file_path:
        args["file_path"] = file_path
    entry = {"name": "skill_view", "args": args, "status": "completed"}
    if agent:
        entry["agent"] = agent
    return entry


def _record(folder, *trajectory):
    return {"name": "a case", "folder": folder, "trajectory": list(trajectory)}


class SkillUsageReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, relative, records):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(records), encoding="utf-8")
        return path

    def _summary(self):
        return sur.summarize(sur.read(sur.record_files([self.root])), CATALOGUE)

    def test_counts_runs_calls_file_views_and_cases(self):
        self._write(
            "build1/results_case-a_rep1.json",
            [
                _record(
                    "case-a",
                    _view("fleet-audit"),
                    _view("fleet-audit", file_path="references/x.md"),
                    {"name": "kanban_create", "args": {}},
                )
            ],
        )
        self._write("build1/results_case-a_rep2.json", [_record("case-a", _view("fleet-audit"))])
        self._write("run_1/results.json", [_record("tasks/case-b", _view("fleet-audit"))])
        summary = self._summary()
        self.assertEqual(summary["runs"], 3)
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["skill_view_calls"], 4)
        [row] = summary["loaded"]
        self.assertEqual(
            row,
            {
                "tree": "platform",
                "skill": "fleet-audit",
                "runs": 3,
                "calls": 4,
                "file_views": 1,
                "cases": ["case-a", "case-b"],
            },
        )

    def test_never_loaded_lists_each_tree_apart(self):
        # gke-upgrades is in both trees; loading the platform copy leaves the
        # Cluster Agent's copy never loaded.
        self._write("r/results.json", [_record("case-a", _view("gke-upgrades"))])
        summary = self._summary()
        self.assertEqual(summary["never_loaded"]["platform"], ["fleet-audit", "submit-suggestion"])
        self.assertEqual(summary["never_loaded"]["cluster"], ["gke-upgrades", "pod-crashloop-oom"])

    def test_cluster_agent_tag_counts_under_the_cluster_tree(self):
        self._write("r/results.json", [_record("case-a", _view("pod-crashloop-oom", agent="cluster-seeded-a"))])
        summary = self._summary()
        self.assertEqual([(r["tree"], r["skill"]) for r in summary["loaded"]], [("cluster", "pod-crashloop-oom")])
        self.assertNotIn("pod-crashloop-oom", summary["never_loaded"]["cluster"])

    def test_untagged_and_uncatalogued_calls_are_outside(self):
        self._write(
            "r/results.json",
            [
                _record(
                    "case-a",
                    _view("fleet-audit", agent=None),
                    _view("plugin:other-skill"),
                    _view("pod-crashloop-oom"),  # a cluster skill under the platform tag
                )
            ],
        )
        summary = self._summary()
        self.assertEqual(summary["loaded"], [])
        self.assertEqual(
            sorted((r["tree"], r["skill"]) for r in summary["outside"]),
            [("platform", "plugin:other-skill"), ("platform", "pod-crashloop-oom"), ("router", "fleet-audit")],
        )
        self.assertIn("fleet-audit", summary["never_loaded"]["platform"])

    def test_clipped_withheld_and_free_text_names(self):
        self._write(
            "r/results.json",
            [
                _record(
                    "case-a",
                    {"name": "skill_view", "args": {"raw": '{"name": "submit-suggestion"}'}, "agent": "platform"},
                    {"name": "skill_view", "args": {"raw": '{"name": "submit-sugg ...[clipped 9 chars]'}, "agent": "platform"},
                    {"name": "skill_view", "args": "<withheld>", "agent": "platform"},
                    _view("Please load the audit skill"),
                )
            ],
        )
        summary = self._summary()
        self.assertEqual(summary["skill_view_calls"], 4)
        self.assertEqual(summary["unreadable_calls"], 3)
        self.assertEqual([r["skill"] for r in summary["loaded"]], ["submit-suggestion"])
        self.assertEqual(summary["outside"], [])

    def test_skills_list_counts_runs_not_calls(self):
        listing = {"name": "skills_list", "args": {}, "agent": "platform"}
        self._write("r1/results.json", [_record("case-a", listing, listing)])
        self._write("r2/results.json", [_record("case-a")])
        self.assertEqual(self._summary()["skills_list_runs"], 1)

    def test_runs_that_cannot_show_a_worker_load_are_counted(self):
        self._write("r1/results.json", [_record("case-a")])
        self._write("r2/results.json", [_record("case-a", {"name": "kanban_create", "args": {}})])
        self._write("r3/results.json", [_record("case-a", _view("fleet-audit"))])
        summary = self._summary()
        self.assertEqual((summary["empty_runs"], summary["runs_without_worker_calls"]), (1, 2))

    def test_wrapped_skill_views_count(self):
        self._write(
            "r/results.json",
            [
                _record(
                    "case-a",
                    {
                        "name": "tool_call",
                        "args": {"name": "skill_view", "arguments": {"name": "fleet-audit"}},
                        "agent": "platform",
                    },
                    {
                        "name": "tool_call",
                        "args": {
                            "calls": [
                                {"name": "skill_view", "arguments": {"name": "submit-suggestion"}},
                                {"name": "terminal", "arguments": {"command": "true"}},
                            ]
                        },
                        "agent": "platform",
                    },
                    {"name": "tool_call", "args": {"name": "terminal", "arguments": {}}, "agent": "platform"},
                )
            ],
        )
        summary = self._summary()
        self.assertEqual(summary["skill_view_calls"], 2)
        self.assertEqual(sorted(r["skill"] for r in summary["loaded"]), ["fleet-audit", "submit-suggestion"])

    def test_tse_tag_counts_under_the_tse_tree(self):
        self._write("r/results.json", [_record("case-a", _view("support-escalation-bundle", agent="tse"))])
        summary = self._summary()
        self.assertEqual([(r["tree"], r["skill"]) for r in summary["loaded"]], [("tse", "support-escalation-bundle")])
        self.assertEqual(summary["never_loaded"]["tse"], [])

    def test_a_record_without_folder_takes_the_case_from_the_lane_file_name(self):
        self._write("12345/results_case-z_rep1.json", [{"status": "not_run", "trajectory": []}])
        self._write("run_1/results.json", [{"trajectory": []}])
        summary = sur.summarize(sur.read(sur.record_files([self.root])), CATALOGUE)
        self.assertEqual(summary["cases"], 2)
        report = sur.read(sur.record_files([self.root]))
        self.assertEqual(report.cases, {"case-z", "run_1"})

    def test_a_record_copied_under_both_names_counts_once(self):
        records = [_record("case-a", _view("fleet-audit"))]
        self._write("artifacts/run_1/results.json", records)
        self._write("artifacts/results_case-a_rep1.json", records)
        summary = self._summary()
        self.assertEqual((summary["files"], summary["duplicate_files"], summary["runs"]), (1, 1, 1))
        self.assertEqual(summary["loaded"][0]["calls"], 1)

    def test_identical_lane_copies_are_two_runs(self):
        stand_in = [{"status": "not_run", "trajectory": []}]
        self._write("b1/results_case-a_rep1.json", stand_in)
        self._write("b2/results_case-a_rep1.json", stand_in)
        summary = self._summary()
        self.assertEqual((summary["runs"], summary["duplicate_files"]), (2, 0))

    def test_clipped_wrapper_counts_its_recorded_skill_view_as_unreadable(self):
        clipped = {
            "name": "tool_call",
            "args": {"raw": '{"calls": [{"name": "skill_view", "arguments": {"name": "fleet ...[clipped 3000 chars]'},
            "wrapped": ["skill_view", "terminal"],
            "agent": "platform",
        }
        self._write("r/results.json", [_record("case-a", clipped)])
        summary = self._summary()
        self.assertEqual((summary["skill_view_calls"], summary["unreadable_calls"]), (1, 1))

    def test_single_object_calls_is_a_one_call_batch(self):
        wrapper = {
            "name": "tool_call",
            "args": {"name": "skill_view", "calls": {"name": "skill_view", "arguments": {"name": "fleet-audit"}}},
            "agent": "platform",
        }
        self._write("r/results.json", [_record("case-a", wrapper)])
        summary = self._summary()
        self.assertEqual(summary["skill_view_calls"], 1)
        self.assertEqual([r["skill"] for r in summary["loaded"]], ["fleet-audit"])

    def test_wrapped_skills_list_counts(self):
        wrapper = {"name": "tool_call", "args": {"name": "skills_list", "arguments": {}}, "agent": "platform"}
        self._write("r/results.json", [_record("case-a", wrapper)])
        self.assertEqual(self._summary()["skills_list_runs"], 1)

    def test_bad_files_are_skipped_and_files_read_once(self):
        (self.root / "bad").mkdir()
        (self.root / "bad" / "results.json").write_text("{not json", encoding="utf-8")
        good = self._write("good/results.json", [_record("case-a", _view("fleet-audit"))])
        paths = sur.record_files([self.root, self.root / "good", good])
        self.assertEqual(len(paths), 2)
        summary = sur.summarize(sur.read(paths), CATALOGUE)
        self.assertEqual((summary["files"], summary["skipped_files"], summary["runs"]), (1, 1, 1))

    def test_loaded_rows_sort_by_runs_then_calls(self):
        self._write(
            "r1/results.json",
            [_record("case-a", _view("submit-suggestion"), _view("submit-suggestion"), _view("gke-upgrades"))],
        )
        self._write("r2/results.json", [_record("case-b", _view("gke-upgrades"))])
        self.assertEqual([r["skill"] for r in self._summary()["loaded"]], ["gke-upgrades", "submit-suggestion"])

    def test_main_reads_the_real_catalogue(self):
        self._write("r/results.json", [_record("case-a", _view("fleet-audit"))])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sur.main([str(self.root), "--json"]), 0)
        summary = json.loads(out.getvalue())
        self.assertGreater(summary["catalogue"]["platform"], 0)
        self.assertGreater(summary["catalogue"]["cluster"], 0)
        self.assertEqual([r["skill"] for r in summary["loaded"]], ["fleet-audit"])
        self.assertIn("a2a-topics", summary["never_loaded"]["platform"])
        out = io.StringIO()
        with redirect_stdout(out):
            sur.main([str(self.root)])
        self.assertIn("platform\tfleet-audit\t1\t1\t0\tcase-a", out.getvalue())


if __name__ == "__main__":
    unittest.main()

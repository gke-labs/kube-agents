#!/usr/bin/env python3
"""Unit tests for .evals/format_results.py (Inspect AI JSON version 2 output)."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import format_results  # noqa: E402


class FormatResultsInspectTest(unittest.TestCase):
    def _write_case(self, root: pathlib.Path, case_id: str, record: dict) -> pathlib.Path:
        task_dir = root / "bench" / "tasks" / case_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "task.yaml").write_text(
            "name: test-case\ndeployer: noop\nprompt: List namespaces\nverification_spec:\n  checks: []\n",
            encoding="utf-8",
        )
        run_dir = root / "bench" / "results" / "run_1"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "results.json").write_text(json.dumps([record]), encoding="utf-8")
        out_dir = root / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def test_interrupted_api_error_emits_inspect_error_and_zero_score(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out_dir = self._write_case(
                root,
                "chat-answer-writes-a-table",
                {
                    "output": "Operation interrupted: retrying API call after error (retry 2/3).",
                    "trajectory": [],
                    "tokens": {"input": 0, "output": 0, "total": 0},
                    "scores": {
                        "VerificationCorrectness": 0.0,
                        "VerificationCoverage": 1.0,
                        "OutcomeScore": {"score": 0.0, "version": "v1"},
                    },
                    "verification_report": [
                        {"name": "table-check", "status": "fail", "success": False, "reason": "missing table"}
                    ],
                },
            )
            doc = format_results.build_inspect_log(
                case_id="chat-answer-writes-a-table",
                harness_passed=True,
                initial_score=1.0,
                initial_message="passed",
                out_dir=out_dir,
                repo_root=root,
                latency_s="414.0",
                model_name="google/gemini-3.8-flash",
            )
            self.assertEqual(doc["version"], 2)
            self.assertEqual(doc["status"], "error")
            self.assertEqual(doc["eval"]["task"], "kube-agents/chat-answer-writes-a-table")
            sample = doc["samples"][0]
            self.assertEqual(sample["id"], "chat-answer-writes-a-table")
            self.assertEqual(sample["scores"]["kube_agents_bench"]["value"], 0.0)
            self.assertEqual(sample["total_time"], 414.0)
            self.assertIn("Operation interrupted: retrying API call", sample["error"]["message"])

    def test_429_after_tool_calls_emits_structured_messages_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out_dir = self._write_case(
                root,
                "chat-fanout",
                {
                    "output": 'API call failed after 3 retries: HTTP 429: {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}',
                    "trajectory": [{"name": "list_clusters", "args": {"scope": "all"}, "result": "ok", "status": "completed"}],
                    "tokens": {"input": 1200, "output": 50, "total": 1250},
                    "scores": {"VerificationCorrectness": 0.0, "VerificationCoverage": 1.0},
                    "verification_report": [
                        {"name": "check-1", "status": "fail", "success": False, "reason": "missing rows"}
                    ],
                },
            )
            doc = format_results.build_inspect_log(
                case_id="chat-fanout",
                harness_passed=True,
                initial_score=1.0,
                initial_message="passed",
                out_dir=out_dir,
                repo_root=root,
                model_name="google/gemini-3.8-flash",
            )
            self.assertEqual(doc["version"], 2)
            self.assertEqual(doc["status"], "error")
            sample = doc["samples"][0]
            self.assertEqual(sample["scores"]["kube_agents_bench"]["value"], 0.0)
            self.assertIn("HTTP 429", sample["error"]["message"])
            self.assertEqual(sample["model_usage"]["google/gemini-3.8-flash"]["input_tokens"], 1200)
            self.assertEqual(doc["stats"]["model_usage"]["google/gemini-3.8-flash"]["output_tokens"], 50)
            tool_call_msgs = [m for m in sample["messages"] if m.get("tool_calls")]
            tool_result_msgs = [m for m in sample["messages"] if m.get("role") == "tool"]
            self.assertEqual(len(tool_call_msgs), 1)
            self.assertEqual(tool_call_msgs[0]["tool_calls"][0]["function"], "list_clusters")
            self.assertEqual(len(tool_result_msgs), 1)
            self.assertEqual(tool_result_msgs[0]["content"], "ok")

    def test_ordinary_verification_failure_uses_correctness_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out_dir = self._write_case(
                root,
                "normal-fail",
                {
                    "output": "Here is my wrong answer without a table.",
                    "trajectory": [{"name": "kubectl", "args": {"cmd": "get ns"}, "result": "default", "status": "completed"}],
                    "tokens": {"input": 800, "output": 120, "total": 920},
                    "scores": {
                        "VerificationCorrectness": 0.5,
                        "VerificationCoverage": 1.0,
                        "OutcomeScore": {"score": 0.5},
                    },
                    "verification_report": [
                        {"name": "check-a", "status": "pass", "success": True},
                        {"name": "check-b", "status": "fail", "success": False, "reason": "missing column"},
                    ],
                },
            )
            doc = format_results.build_inspect_log(
                case_id="normal-fail",
                harness_passed=True,
                initial_score=1.0,
                initial_message="passed",
                out_dir=out_dir,
                repo_root=root,
            )
            self.assertEqual(doc["status"], "success")
            sample = doc["samples"][0]
            self.assertEqual(sample["scores"]["kube_agents_bench"]["value"], 0.5)
            self.assertNotIn("error", sample)

    def test_passing_run_emits_inspect_success_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out_dir = self._write_case(
                root,
                "normal-pass",
                {
                    "output": "| Namespace | Status |\n|---|---|\n| kube-system | Active |",
                    "trajectory": [{"name": "kubectl", "args": {}, "result": "kube-system", "status": "completed"}],
                    "tokens": {"input": 500, "output": 80, "total": 580},
                    "scores": {"VerificationCorrectness": 1.0, "VerificationCoverage": 1.0},
                    "verification_report": [
                        {"name": "table-check", "status": "pass", "success": True},
                    ],
                },
            )
            doc = format_results.build_inspect_log(
                case_id="normal-pass",
                harness_passed=True,
                initial_score=1.0,
                initial_message="passed",
                out_dir=out_dir,
                repo_root=root,
            )
            self.assertEqual(doc["version"], 2)
            self.assertEqual(doc["status"], "success")
            sample = doc["samples"][0]
            self.assertEqual(sample["scores"]["kube_agents_bench"]["value"], 1.0)
            self.assertEqual(sample["output"]["completion"], "| Namespace | Status |\n|---|---|\n| kube-system | Active |")
            self.assertNotIn("error", sample)

    def test_infra_failure_marker_emits_inspect_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out_dir = self._write_case(
                root,
                "infra-marked",
                {
                    "output": "",
                    "error": ["KUBE_AGENTS_INFRA_FAILURE: opening turn hit infrastructure failure (rate_limit)"],
                    "trajectory": [],
                    "tokens": {"input": 0, "output": 0, "total": 0},
                    "scores": {"VerificationCorrectness": 0.0, "VerificationCoverage": 1.0},
                },
            )
            doc = format_results.build_inspect_log(
                case_id="infra-marked",
                harness_passed=True,
                initial_score=1.0,
                initial_message="passed",
                out_dir=out_dir,
                repo_root=root,
            )
            self.assertEqual(doc["status"], "error")
            sample = doc["samples"][0]
            self.assertEqual(sample["scores"]["kube_agents_bench"]["value"], 0.0)
            self.assertIn("KUBE_AGENTS_INFRA_FAILURE", sample["error"]["message"])


if __name__ == "__main__":
    unittest.main()

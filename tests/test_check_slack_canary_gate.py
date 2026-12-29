"""Unit tests for scripts/release/check_slack_canary_gate.py."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "release"))

import check_slack_canary_gate as gate  # noqa: E402


PREFIX = "gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-slack/"
NOW = 1_800_000_000.0


def _green_summary() -> str:
    return "\n".join(
        [
            json.dumps(
                {
                    "case": "chat-voice-answer-first",
                    "exit": 0,
                    "passed": True,
                    "verification_status": "evaluated",
                    "failed_checks": [],
                    "error": None,
                    "timing": {},
                }
            ),
            json.dumps(
                {
                    "case": "chat-question-asked-to-choose-pauses",
                    "exit": 0,
                    "passed": True,
                    "verification_status": "evaluated",
                    "failed_checks": [],
                    "error": None,
                    "timing": {"slack_then_outcome": "settled"},
                }
            ),
            json.dumps(
                {
                    "case": "chat-voice-capabilities-names-cluster-agents",
                    "exit": 0,
                    "passed": True,
                    "verification_status": "evaluated",
                    "failed_checks": [],
                    "error": None,
                    "timing": {"slack_then_outcome": "settled"},
                }
            ),
        ]
    )


def _fake_gcloud(
    dirs: list[str],
    objects: dict[str, str],
    errors: dict[str, str] | None = None,
):
    error_map = errors or {}

    def _runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["storage", "ls"]:
            return subprocess.CompletedProcess(args, 0, "\n".join(dirs) + "\n", "")
        if args[:2] == ["storage", "cat"]:
            uri = args[2]
            if uri in error_map:
                return subprocess.CompletedProcess(args, 1, "", error_map[uri])
            if uri in objects:
                return subprocess.CompletedProcess(args, 0, objects[uri], "")
            return subprocess.CompletedProcess(args, 1, "", "The following URLs matched no objects")
        raise AssertionError(f"unexpected gcloud args: {args}")

    return _runner


class CheckSlackCanaryGateTest(unittest.TestCase):
    def test_passes_when_last_three_finished_builds_are_green(self) -> None:
        dirs = [f"{PREFIX}101/", f"{PREFIX}102/", f"{PREFIX}103/", f"{PREFIX}104/"]
        objects = {
            # 104 is newest and in flight (no finished.json) so it is skipped.
            f"{PREFIX}103/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}103/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}102/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}102/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}101/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}101/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertTrue(passed, msg)
        self.assertEqual([r["build_id"] for r in results], ["103", "102", "101"])
        self.assertTrue(all(r["passed"] for r in results))

    def test_blocks_when_older_build_is_missing_finished_json(self) -> None:
        dirs = [f"{PREFIX}151/", f"{PREFIX}152/", f"{PREFIX}153/"]
        objects = {
            f"{PREFIX}153/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}153/artifacts/slack-lane/summary.jsonl": _green_summary(),
            # 152 has no finished.json (crashed/evicted) — must fail, not skip.
            f"{PREFIX}151/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}151/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("152", msg)
        self.assertFalse(results[1]["passed"])

    def test_raises_on_transient_gcs_error_instead_of_skipping_newest(self) -> None:
        dirs = [f"{PREFIX}161/", f"{PREFIX}162/", f"{PREFIX}163/", f"{PREFIX}164/"]
        objects = {
            f"{PREFIX}163/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}163/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        errors = {f"{PREFIX}164/finished.json": "ERROR: 503 Service Unavailable"}
        with mock.patch.object(
            gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects, errors=errors)
        ):
            with self.assertRaises(RuntimeError):
                gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

    def test_blocks_when_a_case_is_missing_from_summary(self) -> None:
        dirs = [f"{PREFIX}201/", f"{PREFIX}202/", f"{PREFIX}203/"]
        partial_summary = json.dumps(
            {"case": "chat-voice-answer-first", "exit": 0, "passed": True, "timing": {}}
        )
        objects = {
            f"{PREFIX}203/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}203/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}202/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}202/artifacts/slack-lane/summary.jsonl": partial_summary,
            f"{PREFIX}201/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}201/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("202", msg)
        self.assertIn("missing cases", results[1]["reason"])

    def test_blocks_when_then_case_missing_settled_outcome(self) -> None:
        dirs = [f"{PREFIX}211/", f"{PREFIX}212/", f"{PREFIX}213/"]
        missing_then = "\n".join(
            [
                json.dumps(
                    {"case": "chat-voice-answer-first", "exit": 0, "passed": True, "timing": {}}
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": None,
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}213/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}213/artifacts/slack-lane/summary.jsonl": missing_then,
            f"{PREFIX}212/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}212/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}211/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}211/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("then=None", results[0]["reason"])

    def test_blocks_when_case_passed_is_false_even_with_exit_zero(self) -> None:
        dirs = [f"{PREFIX}215/", f"{PREFIX}216/", f"{PREFIX}217/"]
        failed_verification = "\n".join(
            [
                json.dumps(
                    {
                        "case": "chat-voice-answer-first",
                        "exit": 0,
                        "passed": False,
                        "verification_status": "evaluated",
                        "failed_checks": ["answer_first"],
                        "error": None,
                        "timing": {},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}217/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}217/artifacts/slack-lane/summary.jsonl": failed_verification,
            f"{PREFIX}216/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}216/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}215/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}215/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("217", msg)
        self.assertIn("passed=False", results[0]["reason"])
        self.assertIn("answer_first", results[0]["reason"])

    def test_blocks_when_case_passed_is_missing_or_non_boolean(self) -> None:
        for bad_row in (
            {"case": "chat-voice-answer-first", "exit": 0, "timing": {}},
            {"case": "chat-voice-answer-first", "exit": 0, "passed": 1, "timing": {}},
            {"case": "chat-voice-answer-first", "exit": 0, "passed": "true", "timing": {}},
        ):
            with self.subTest(bad_row=bad_row):
                summary = "\n".join(
                    [
                        json.dumps(bad_row),
                        json.dumps(
                            {
                                "case": "chat-question-asked-to-choose-pauses",
                                "exit": 0,
                                "passed": True,
                                "timing": {"slack_then_outcome": "settled"},
                            }
                        ),
                        json.dumps(
                            {
                                "case": "chat-voice-capabilities-names-cluster-agents",
                                "exit": 0,
                                "passed": True,
                                "timing": {"slack_then_outcome": "settled"},
                            }
                        ),
                    ]
                )
                dirs = [f"{PREFIX}218/", f"{PREFIX}219/", f"{PREFIX}220/"]
                objects = {
                    f"{PREFIX}220/finished.json": json.dumps(
                        {"timestamp": NOW - 3600, "passed": True}
                    ),
                    f"{PREFIX}220/artifacts/slack-lane/summary.jsonl": summary,
                    f"{PREFIX}219/finished.json": json.dumps(
                        {"timestamp": NOW - 90000, "passed": True}
                    ),
                    f"{PREFIX}219/artifacts/slack-lane/summary.jsonl": _green_summary(),
                    f"{PREFIX}218/finished.json": json.dumps(
                        {"timestamp": NOW - 176400, "passed": True}
                    ),
                    f"{PREFIX}218/artifacts/slack-lane/summary.jsonl": _green_summary(),
                }
                with mock.patch.object(
                    gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)
                ):
                    passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)
                self.assertFalse(passed)
                self.assertIn("passed=", results[0]["reason"])

    def test_blocks_on_nonzero_exit_code_alone(self) -> None:
        dirs = [f"{PREFIX}224/", f"{PREFIX}225/", f"{PREFIX}226/"]
        nonzero_exit = "\n".join(
            [
                json.dumps(
                    {"case": "chat-voice-answer-first", "exit": 1, "passed": True, "timing": {}}
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}226/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}226/artifacts/slack-lane/summary.jsonl": nonzero_exit,
            f"{PREFIX}225/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}225/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}224/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}224/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("exit=1", results[0]["reason"])

    def test_blocks_on_boolean_exit_alone(self) -> None:
        dirs = [f"{PREFIX}227/", f"{PREFIX}228/", f"{PREFIX}229/"]
        bool_exit = "\n".join(
            [
                json.dumps(
                    {
                        "case": "chat-voice-answer-first",
                        "exit": False,
                        "passed": True,
                        "timing": {},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}229/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}229/artifacts/slack-lane/summary.jsonl": bool_exit,
            f"{PREFIX}228/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}228/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}227/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}227/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("exit=False", results[0]["reason"])

    def test_blocks_when_finished_json_passed_is_false(self) -> None:
        dirs = [f"{PREFIX}231/", f"{PREFIX}232/", f"{PREFIX}233/"]
        objects = {
            f"{PREFIX}233/finished.json": json.dumps(
                {"timestamp": NOW - 3600, "passed": False, "result": "FAILURE"}
            ),
            f"{PREFIX}233/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}232/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}232/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}231/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}231/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("233", msg)
        self.assertIn("finished.json passed=False", results[0]["reason"])

    def test_escapes_markdown_cells_in_summary(self) -> None:
        dirs = [f"{PREFIX}221/", f"{PREFIX}222/", f"{PREFIX}223/"]
        tricky = "\n".join(
            [
                json.dumps(
                    {"case": "chat-voice-answer-first", "exit": 0, "passed": True, "timing": {}}
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "error: boom | line2\nline3"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}223/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}223/artifacts/slack-lane/summary.jsonl": tricky,
            f"{PREFIX}222/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}222/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}221/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}221/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        summary = gate._format_summary(passed, msg, results)
        row_line = [l for l in summary.splitlines() if l.startswith("| [223]")][0]
        self.assertNotIn("\n", row_line)
        self.assertIn("\\|", row_line)

    def test_same_utc_day_reruns_cannot_wash_out_earlier_red_night(self) -> None:
        # Three green builds all on the same UTC date as NOW (day 0), plus a red build on day -1
        # and a green build on day -2. Deduplicating by UTC calendar date keeps only the newest
        # build per UTC day so day -1's red night is still in the 3-night window.
        day0 = NOW - 3600
        dirs = [
            f"{PREFIX}301/",
            f"{PREFIX}302/",
            f"{PREFIX}303/",
            f"{PREFIX}304/",
            f"{PREFIX}305/",
        ]
        objects = {
            f"{PREFIX}305/finished.json": json.dumps({"timestamp": day0, "passed": True}),
            f"{PREFIX}305/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}304/finished.json": json.dumps({"timestamp": day0 - 1800, "passed": True}),
            f"{PREFIX}304/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}303/finished.json": json.dumps({"timestamp": day0 - 3600, "passed": True}),
            f"{PREFIX}303/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}302/finished.json": json.dumps(
                {"timestamp": day0 - 86400, "passed": False, "result": "FAILURE"}
            ),
            f"{PREFIX}302/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}301/finished.json": json.dumps({"timestamp": day0 - 172800, "passed": True}),
            f"{PREFIX}301/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertEqual([r["build_id"] for r in results], ["305", "302", "301"])
        self.assertIn("302", msg)

    def test_blocks_when_finished_json_timestamp_is_missing_or_non_finite(self) -> None:
        for label, bad_finished in (
            ("missing", json.dumps({"passed": True})),
            ("null", json.dumps({"timestamp": None, "passed": True})),
            ("nan", '{"timestamp": NaN, "passed": true}'),
            ("inf", '{"timestamp": Infinity, "passed": true}'),
            ("neg_inf", '{"timestamp": -Infinity, "passed": true}'),
        ):
            with self.subTest(case=label):
                # Newest build has bad timestamp: must fail rather than bypass staleness check.
                dirs = [f"{PREFIX}311/", f"{PREFIX}312/", f"{PREFIX}313/"]
                objects = {
                    f"{PREFIX}313/finished.json": bad_finished,
                    f"{PREFIX}313/artifacts/slack-lane/summary.jsonl": _green_summary(),
                    f"{PREFIX}312/finished.json": json.dumps(
                        {"timestamp": NOW - 90000, "passed": True}
                    ),
                    f"{PREFIX}312/artifacts/slack-lane/summary.jsonl": _green_summary(),
                    f"{PREFIX}311/finished.json": json.dumps(
                        {"timestamp": NOW - 176400, "passed": True}
                    ),
                    f"{PREFIX}311/artifacts/slack-lane/summary.jsonl": _green_summary(),
                }
                with mock.patch.object(
                    gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)
                ):
                    passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)
                self.assertFalse(passed)
                self.assertFalse(results[0]["passed"])
                self.assertIn("timestamp", results[0]["reason"])

            with self.subTest(case=f"{label}_older"):
                # Older build has bad timestamp: must fail rather than skip deduplication.
                dirs = [f"{PREFIX}321/", f"{PREFIX}322/", f"{PREFIX}323/"]
                objects = {
                    f"{PREFIX}323/finished.json": json.dumps(
                        {"timestamp": NOW - 3600, "passed": True}
                    ),
                    f"{PREFIX}323/artifacts/slack-lane/summary.jsonl": _green_summary(),
                    f"{PREFIX}322/finished.json": bad_finished,
                    f"{PREFIX}322/artifacts/slack-lane/summary.jsonl": _green_summary(),
                    f"{PREFIX}321/finished.json": json.dumps(
                        {"timestamp": NOW - 176400, "passed": True}
                    ),
                    f"{PREFIX}321/artifacts/slack-lane/summary.jsonl": _green_summary(),
                }
                with mock.patch.object(
                    gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)
                ):
                    passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)
                self.assertFalse(passed)
                self.assertFalse(results[1]["passed"])
                self.assertIn("timestamp", results[1]["reason"])

    def test_raises_on_unanchored_not_found_stderr_instead_of_skipping_newest(self) -> None:
        dirs = [f"{PREFIX}331/", f"{PREFIX}332/", f"{PREFIX}333/", f"{PREFIX}334/"]
        objects = {
            f"{PREFIX}333/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}333/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        errors = {f"{PREFIX}334/finished.json": "ERROR: credential file not found"}
        with mock.patch.object(
            gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects, errors=errors)
        ):
            with self.assertRaises(RuntimeError):
                gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

    def test_ignores_non_numeric_directories_from_gcs_listing(self) -> None:
        dirs = [f"{PREFIX}notes/", f"{PREFIX}341/", f"{PREFIX}342/", f"{PREFIX}343/"]
        objects = {
            f"{PREFIX}343/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}343/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}342/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}342/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}341/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}341/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertTrue(passed, msg)
        self.assertEqual([r["build_id"] for r in results], ["343", "342", "341"])

    def test_blocks_when_fewer_distinct_nights_than_required(self) -> None:
        dirs = [f"{PREFIX}351/", f"{PREFIX}352/"]
        objects = {
            f"{PREFIX}352/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}352/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}351/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}351/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("only 2 distinct UTC night(s)", msg)
        self.assertEqual(len(results), 2)

    def test_blocks_when_oldest_build_in_window_has_multi_night_gap(self) -> None:
        # Newest build is fresh (1h old), but an 8-night gap precedes the other two green builds.
        dirs = [f"{PREFIX}361/", f"{PREFIX}362/", f"{PREFIX}363/"]
        objects = {
            f"{PREFIX}363/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}363/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}362/finished.json": json.dumps(
                {"timestamp": NOW - (9 * 86400), "passed": True}
            ),
            f"{PREFIX}362/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}361/finished.json": json.dumps(
                {"timestamp": NOW - (10 * 86400), "passed": True}
            ),
            f"{PREFIX}361/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, _ = gate.check_gate(
                PREFIX, required_nights=3, max_stale_hours=48.0, now_ts=NOW
            )

        self.assertFalse(passed)
        self.assertIn("361", msg)
        self.assertIn("limit 96h", msg)

    def test_blocks_when_non_then_case_reports_unsettled_then_outcome(self) -> None:
        dirs = [f"{PREFIX}371/", f"{PREFIX}372/", f"{PREFIX}373/"]
        bad_non_then = "\n".join(
            [
                json.dumps(
                    {
                        "case": "chat-voice-answer-first",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "error: unexpected"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-question-asked-to-choose-pauses",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
                json.dumps(
                    {
                        "case": "chat-voice-capabilities-names-cluster-agents",
                        "exit": 0,
                        "passed": True,
                        "timing": {"slack_then_outcome": "settled"},
                    }
                ),
            ]
        )
        objects = {
            f"{PREFIX}373/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}373/artifacts/slack-lane/summary.jsonl": bad_non_then,
            f"{PREFIX}372/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}372/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}371/finished.json": json.dumps({"timestamp": NOW - 176400, "passed": True}),
            f"{PREFIX}371/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, _, results = gate.check_gate(PREFIX, required_nights=3, now_ts=NOW)

        self.assertFalse(passed)
        self.assertIn("then='error: unexpected'", results[0]["reason"])

    def test_main_enforces_default_three_nights_and_48h_staleness_without_flags(self) -> None:
        # 1) Red third night must block when main() uses default --required-nights (3).
        dirs_red3 = [f"{PREFIX}381/", f"{PREFIX}382/", f"{PREFIX}383/"]
        objects_red3 = {
            f"{PREFIX}383/finished.json": json.dumps({"timestamp": NOW - 3600, "passed": True}),
            f"{PREFIX}383/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}382/finished.json": json.dumps({"timestamp": NOW - 90000, "passed": True}),
            f"{PREFIX}382/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}381/finished.json": json.dumps(
                {"timestamp": NOW - 176400, "passed": False, "result": "FAILURE"}
            ),
            f"{PREFIX}381/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with (
            mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs_red3, objects_red3)),
            mock.patch.object(gate.time, "time", return_value=NOW),
        ):
            rc = gate.main(["--logs-prefix", PREFIX])
        self.assertNotEqual(rc, 0)

        # 2) Newest build 60h old must block when main() uses default --max-stale-hours (48h).
        stale_60h = NOW - (60 * 3600)
        dirs_stale = [f"{PREFIX}391/", f"{PREFIX}392/", f"{PREFIX}393/"]
        objects_stale = {
            f"{PREFIX}393/finished.json": json.dumps({"timestamp": stale_60h, "passed": True}),
            f"{PREFIX}393/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}392/finished.json": json.dumps(
                {"timestamp": stale_60h - 86400, "passed": True}
            ),
            f"{PREFIX}392/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}391/finished.json": json.dumps(
                {"timestamp": stale_60h - 172800, "passed": True}
            ),
            f"{PREFIX}391/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with (
            mock.patch.object(
                gate, "_run_gcloud", side_effect=_fake_gcloud(dirs_stale, objects_stale)
            ),
            mock.patch.object(gate.time, "time", return_value=NOW),
        ):
            rc = gate.main(["--logs-prefix", PREFIX])
        self.assertNotEqual(rc, 0)

    def test_blocks_when_newest_build_is_stale(self) -> None:
        dirs = [f"{PREFIX}401/", f"{PREFIX}402/", f"{PREFIX}403/"]
        stale = NOW - (50 * 3600)
        objects = {
            f"{PREFIX}403/finished.json": json.dumps({"timestamp": stale, "passed": True}),
            f"{PREFIX}403/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}402/finished.json": json.dumps({"timestamp": stale - 86400, "passed": True}),
            f"{PREFIX}402/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}401/finished.json": json.dumps({"timestamp": stale - 172800, "passed": True}),
            f"{PREFIX}401/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)):
            passed, msg, _ = gate.check_gate(
                PREFIX, required_nights=3, max_stale_hours=48.0, now_ts=NOW
            )

        self.assertFalse(passed)
        self.assertIn("50.0h old", msg)

    def test_main_writes_step_summary_and_returns_zero_on_pass(self) -> None:
        dirs = [f"{PREFIX}601/", f"{PREFIX}602/", f"{PREFIX}603/"]
        objects = {
            f"{PREFIX}603/finished.json": json.dumps({"timestamp": NOW - 100, "passed": True}),
            f"{PREFIX}603/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}602/finished.json": json.dumps({"timestamp": NOW - 86500, "passed": True}),
            f"{PREFIX}602/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}601/finished.json": json.dumps({"timestamp": NOW - 172900, "passed": True}),
            f"{PREFIX}601/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = pathlib.Path(tmp) / "summary.md"
            with (
                mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)),
                mock.patch.object(gate.time, "time", return_value=NOW),
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}),
            ):
                rc = gate.main(["--logs-prefix", PREFIX, "--required-nights", "3"])

            self.assertEqual(rc, 0)
            text = summary_file.read_text(encoding="utf-8")
            self.assertIn("PASS", text)
            self.assertIn("603", text)

    def test_main_returns_nonzero_and_writes_blocked_summary_when_gate_blocks(self) -> None:
        dirs = [f"{PREFIX}611/", f"{PREFIX}612/", f"{PREFIX}613/"]
        objects = {
            f"{PREFIX}613/finished.json": json.dumps(
                {"timestamp": NOW - 100, "passed": False, "result": "FAILURE"}
            ),
            f"{PREFIX}613/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}612/finished.json": json.dumps({"timestamp": NOW - 86500, "passed": True}),
            f"{PREFIX}612/artifacts/slack-lane/summary.jsonl": _green_summary(),
            f"{PREFIX}611/finished.json": json.dumps({"timestamp": NOW - 172900, "passed": True}),
            f"{PREFIX}611/artifacts/slack-lane/summary.jsonl": _green_summary(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = pathlib.Path(tmp) / "summary.md"
            with (
                mock.patch.object(gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, objects)),
                mock.patch.object(gate.time, "time", return_value=NOW),
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}),
            ):
                rc = gate.main(["--logs-prefix", PREFIX, "--required-nights", "3"])

            self.assertNotEqual(rc, 0)
            text = summary_file.read_text(encoding="utf-8")
            self.assertIn("BLOCKED", text)
            self.assertIn("613", text)

    def test_main_returns_nonzero_and_writes_error_summary_on_exception(self) -> None:
        dirs = [f"{PREFIX}621/", f"{PREFIX}622/", f"{PREFIX}623/"]
        errors = {f"{PREFIX}623/finished.json": "ERROR: 503 Service Unavailable"}
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = pathlib.Path(tmp) / "summary.md"
            with (
                mock.patch.object(
                    gate, "_run_gcloud", side_effect=_fake_gcloud(dirs, {}, errors=errors)
                ),
                mock.patch.object(gate.time, "time", return_value=NOW),
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}),
            ):
                rc = gate.main(["--logs-prefix", PREFIX, "--required-nights", "3"])

            self.assertNotEqual(rc, 0)
            text = summary_file.read_text(encoding="utf-8")
            self.assertIn("ERROR", text)
            self.assertIn("503", text)

    def test_load_expected_cases_matches_run_sh_parsing_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases = pathlib.Path(tmp) / "cases.txt"
            cases.write_text(
                "\n".join(
                    [
                        "# full-line comment",
                        "case-a",
                        "case-b then: follow up # hash inside reply",
                        "case-c # then: commented out follow up",
                        "case-d # plain inline comment",
                        "case-e then:",
                        "case-f then: ",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            parsed = gate.load_expected_cases(cases)

        self.assertEqual(
            parsed,
            {
                "case-a": False,
                "case-b": True,
                "case-c": False,
                "case-d": False,
                "case-ethen:": False,
                "case-f": False,
            },
        )


if __name__ == "__main__":
    unittest.main()

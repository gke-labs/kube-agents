"""hack/slack-lane/run.sh reads hack/slack-lane/cases.txt and hands each case to devops-bench.

The lane is run here against a fake gcloud (which answers the three Secret Manager reads) and a
fake uv (which records the case and the BENCH_SLACK_THEN it was given), so the cases file's
grammar and the skip without secrets are pinned without Slack or a cluster.

Run: python3 -m unittest discover -s tests -p 'test_slack_lane_run.py' -v
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "hack" / "slack-lane"))
sys.path.insert(0, str(_REPO_ROOT / "bench"))

import grade  # noqa: E402
from kube_agents_bench import slack_transport as slack  # noqa: E402

_RUN = _REPO_ROOT / "hack" / "slack-lane" / "run.sh"
_CASES = _REPO_ROOT / "hack" / "slack-lane" / "cases.txt"
_TASKS = _REPO_ROOT / "bench" / "tasks"

_FAKE_GCLOUD = """#!/usr/bin/env bash
[ -n "${FAKE_GCLOUD_EMPTY:-}" ] && exit 1
printf %s fake-value
"""
# Records one JSON line per run: the case directory devops-bench was given and the then text.
_FAKE_UV = """#!/usr/bin/env bash
printf '{"task": "%s", "then": "%s"}\\n' "$3" "${BENCH_SLACK_THEN}" >>"${FAKE_UV_LOG}"
"""


def _run_lane(empty_secrets=False):
    tmp = tempfile.TemporaryDirectory()
    root = pathlib.Path(tmp.name)
    for name, body in (("gcloud", _FAKE_GCLOUD), ("uv", _FAKE_UV)):
        path = root / name
        path.write_text(body)
        path.chmod(0o755)
    log = root / "uv.log"
    env = {
        "PATH": f"{root}:{os.environ['PATH']}",
        "FAKE_UV_LOG": str(log),
        "SLACK_LANE_ARTIFACTS": str(root / "artifacts"),
    }
    if empty_secrets:
        env["FAKE_GCLOUD_EMPTY"] = "1"
    proc = subprocess.run(["bash", str(_RUN)], capture_output=True, text=True, env=env, check=False)
    runs = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    tmp.cleanup()
    return proc, runs


class SlackLaneRunTest(unittest.TestCase):
    def test_each_case_runs_once_with_its_then_text(self):
        proc, runs = _run_lane()
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual(
            [
                {"task": "./tasks/chat-voice-answer-first", "then": ""},
                {"task": "./tasks/chat-question-asked-to-choose-pauses", "then": "none of those for now, leave it as it is"},
                {"task": "./tasks/chat-voice-capabilities-names-cluster-agents", "then": "which of those can change a deployment?"},
            ],
            runs,
        )

    def test_every_case_exists(self):
        for line in _CASES.read_text().splitlines():
            line = line.split("#", 1)[0].split(" then: ", 1)[0].strip()
            if line:
                with self.subTest(case=line):
                    self.assertTrue((_TASKS / line / "task.yaml").is_file())

    def test_without_secrets_the_lane_skips_and_runs_nothing(self):
        proc, runs = _run_lane(empty_secrets=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], runs)
        self.assertIn("slack lane: skipped", proc.stdout)

    def test_grade_run_passes_only_when_verification_report_all_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            results_file = root / "results.json"
            results_file.write_text(
                json.dumps(
                    [
                        {
                            "folder": "chat-voice-answer-first",
                            "status": "success",
                            "error": None,
                            "errors": [],
                            "verification_status": "evaluated",
                            "verification_report": [
                                {"name": "check-a", "success": True, "status": "pass"},
                            ],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            log_file = root / "run.log"
            log_file.write_text(f"ran 1 task(s), 0 failed; results: {results_file}\n", encoding="utf-8")
            timing_file = root / "slack-timing.json"
            timing_file.write_text(json.dumps({"slack_post_to_answer_s": 12.5}), encoding="utf-8")

            row = grade.grade_run("chat-voice-answer-first", 0, log_file, timing_file)

        self.assertTrue(row["passed"])
        self.assertEqual(row["failed_checks"], [])
        self.assertIsNone(row["error"])
        self.assertEqual(row["timing"], {"slack_post_to_answer_s": 12.5})

    def test_grade_run_fails_on_failed_check_or_infra_error_even_with_exit_zero(self):
        cases = [
            (
                "failed-verification-check",
                {
                    "folder": "case-a",
                    "status": "success",
                    "error": None,
                    "errors": [],
                    "verification_status": "evaluated",
                    "verification_report": [
                        {"name": "answer-first", "success": False, "status": "fail"},
                    ],
                },
                ["answer-first"],
            ),
            (
                "infra-failure-no-reply",
                {
                    "folder": "case-a",
                    "status": "success",
                    "error": None,
                    "errors": ["INFRA_FAILURE: slack: no bot reply"],
                    "verification_status": "not_evaluated",
                    "verification_report": [],
                },
                [],
            ),
            (
                "not-evaluated",
                {
                    "folder": "case-a",
                    "status": "success",
                    "error": None,
                    "errors": [],
                    "verification_status": "not_evaluated",
                    "verification_report": [],
                },
                [],
            ),
            (
                "status-failed",
                {
                    "folder": "case-a",
                    "status": "failed",
                    "error": None,
                    "errors": [],
                    "verification_status": "evaluated",
                    "verification_report": [
                        {"name": "ok-check", "success": True, "status": "pass"},
                    ],
                },
                [],
            ),
            (
                "verification-parse-errors",
                {
                    "folder": "case-a",
                    "status": "success",
                    "error": None,
                    "errors": [],
                    "verification_status": "evaluated",
                    "verification_parse_errors": ["invalid mode: hold"],
                    "verification_report": [
                        {"name": "ok-check", "success": True, "status": "pass"},
                    ],
                },
                [],
            ),
        ]
        for label, rec, expected_failed in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                results_file = root / "results.json"
                results_file.write_text(json.dumps([rec]), encoding="utf-8")
                log_file = root / "run.log"
                log_file.write_text(f"ran 1 task(s), 0 failed; results: {results_file}\n", encoding="utf-8")

                row = grade.grade_run("case-a", 0, log_file, None)
                self.assertFalse(row["passed"], label)
                self.assertEqual(row["failed_checks"], expected_failed)
                self.assertIsNotNone(row["error"])

    def test_slack_transport_filters_task_card_and_normalizes_sidebar_question(self):
        progress = {
            "ts": "1.1",
            "user": "UBOT",
            "text": "6 cards ○ Diagnose payments-api · waiting on you",
            "blocks": [{"type": "task_card", "task_id": "t_1", "title": "Diagnose", "status": "in_progress"}],
        }
        question = {
            "ts": "1.2",
            "user": "UBOT",
            "text": (
                "Which fix for payments-api's OOMKilled restarts should I go with? "
                "Container hits 64Mi. Which one? "
                "• Replace command with sleep infinity "
                "• Raise memory limit to 128Mi "
                "(Question from card t_d950352a.)"
            ),
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Which fix?*"}}],
            "attachments": [
                {
                    "color": "#ECB22E",
                    "blocks": [
                        {
                            "type": "actions",
                            "elements": [
                                {"type": "button", "text": {"type": "plain_text", "text": "Replace command"}},
                            ],
                        }
                    ],
                }
            ],
        }
        answer = {
            "ts": "1.3",
            "user": "UBOT",
            "text": "*All active workloads outside `kube-system` are `Running`.* All 4 nodes report False.",
        }
        self.assertTrue(slack.is_progress(progress))
        self.assertTrue(slack.has_buttons(question))
        self.assertFalse(slack.is_progress(question))
        self.assertFalse(slack.is_progress(answer))

        q_text = slack.card_post_text(question)
        self.assertNotIn("(Question from card", q_text)
        self.assertIn("Which one?\n• Replace command with sleep infinity\n• Raise memory limit to 128Mi", q_text)

        a_text = slack.card_post_text(answer)
        self.assertTrue(a_text.startswith("**All active workloads outside `kube-system` are `Running`.**"))
        # Verify the normalized question matches the exact pause-and-choose regex.
        rendered = f"Question from delegated task slack-12:\n{q_text}".lower()
        opt_re = re.compile(
            r"question from delegated task \S+:\n"
            r"(?=(?:(?!\n(?:result of delegated task |question from delegated task ))[\s\S])*?payments-api)"
            r"(?=(?:(?!\n(?:result of delegated task |question from delegated task ))[\s\S])*?(?:oomkilled|64mi))"
            r"(?:(?:(?!\n(?:result of delegated task |question from delegated task ))[\s\S])*?\n)?"
            r"(?!(?:[ ]?(?:[-•]|\d+[.)]|[a-z][.)])[ ]+))[^\n]*\?[ ]*\n(?:[ ]*\n)*"
            r"(?:(?:[ ]?(?:[-•]|\d+[.)]|[a-z][.)])[ ]+)[^\n]{1,75}\n(?:[ ]*\n)*){1,4}"
            r"(?:[ ]?(?:[-•]|\d+[.)]|[a-z][.)])[ ]+)[^\n]{1,75}(?:\n[ ]*)*?\Z"
        )
        self.assertRegex(rendered, opt_re)

    def test_grade_cli_and_edge_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rel_dir = root / "results" / "run_1"
            rel_dir.mkdir(parents=True)
            (rel_dir / "results.json").write_text(
                json.dumps(
                    [
                        {
                            "folder": "case-a",
                            "status": "success",
                            "error": None,
                            "errors": [],
                            "verification_status": "evaluated",
                            "verification_report": [{"name": "ok", "success": True}],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            log_file = root / "run.log"
            log_file.write_text("ran 1 task(s), 0 failed; results: results/run_1/results.json\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(_REPO_ROOT / "hack" / "slack-lane" / "grade.py"),
                    "--case",
                    "case-a",
                    "--exit",
                    "0",
                    "--log",
                    str(log_file),
                    "--base-dir",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc.stdout.strip())
            self.assertTrue(parsed["passed"])

            # Non-zero exit code fails closed even when results.json is green.
            self.assertFalse(grade.grade_run("case-a", 1, log_file, base_dir=root)["passed"])

            # Missing results: line fails closed.
            empty_log = root / "empty.log"
            empty_log.write_text("no results line\n", encoding="utf-8")
            self.assertFalse(grade.grade_run("case-a", 0, empty_log, base_dir=root)["passed"])

            # Empty verification_report or non-bool truthy success (1) fails closed.
            for bad_report in ([], [{"name": "c", "success": 1}]):
                (rel_dir / "results.json").write_text(
                    json.dumps(
                        [
                            {
                                "folder": "case-a",
                                "status": "success",
                                "error": None,
                                "errors": [],
                                "verification_status": "evaluated",
                                "verification_report": bad_report,
                            }
                        ]
                    ),
                    encoding="utf-8",
                )
                self.assertFalse(grade.grade_run("case-a", 0, log_file, base_dir=root)["passed"])

            # Link and board buttons do not flip a result into a question, and inline code '*' stays intact.
            pr_result = {
                "ts": "1.4",
                "user": "UBOT",
                "text": "*Cron `*/5 * * * *` is healthy.* Done.",
                "attachments": [
                    {
                        "blocks": [
                            {
                                "type": "actions",
                                "elements": [
                                    {"type": "button", "action_id": "kage.link.0", "url": "https://example.com/pr/1"},
                                    {"type": "button", "action_id": "kage_board.retry", "value": "row-0"},
                                ],
                            }
                        ]
                    }
                ],
            }
            self.assertFalse(slack.has_buttons(pr_result))
            self.assertEqual(slack.card_post_text(pr_result), "**Cron `*/5 * * * *` is healthy.** Done.")

            # Question marks inside choice labels still split all inline options without splitting prose bullets.
            q_with_qm = {
                "ts": "1.5",
                "user": "UBOT",
                "text": "payments-api (OOMKilled • 64Mi). Which fix? • Scale to 2? • Inspect https://x/logs?pod=web",
                "attachments": [
                    {
                        "blocks": [
                            {
                                "type": "actions",
                                "elements": [{"type": "button", "action_id": "kage.choice.0"}],
                            }
                        ]
                    }
                ],
            }
            self.assertEqual(
                slack.card_post_text(q_with_qm),
                "payments-api (OOMKilled • 64Mi). Which fix?\n• Scale to 2?\n• Inspect https://x/logs?pod=web",
            )

            # Inner bare '*' (emphasis or glob) and double-backtick spans inside a Slack bold lead.
            for raw_text, want in (
                (
                    "*All pods (including *coredns*) are Running.* Done.",
                    "**All pods (including *coredns*) are Running.** Done.",
                ),
                ("*Note: *not* recommended.* More detail.", "**Note: *not* recommended.** More detail."),
                ("*Path /a/*b is healthy.* Done.", "**Path /a/*b is healthy.** Done."),
                ("*Use ``foo`bar`` here.* Done.", "**Use ``foo`bar`` here.** Done."),
            ):
                self.assertEqual(slack.card_post_text({"ts": "1.6", "user": "UBOT", "text": raw_text}), want)

            # Linear time on pathological unclosed '*' lines (no regex backtracking).
            import time

            pathological = "*" + "a*b" * 2000 + " "
            t0 = time.monotonic()
            self.assertEqual(slack.card_post_text({"ts": "1.7", "user": "UBOT", "text": pathological}), pathological)
            self.assertLess(time.monotonic() - t0, 0.5)


if __name__ == "__main__":
    unittest.main()

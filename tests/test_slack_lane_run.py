"""hack/slack-lane/run.sh reads hack/slack-lane/cases.txt and hands each case to devops-bench.

The lane is run here against a fake gcloud (which answers the three Secret Manager reads), a fake
uv (which records the case and the BENCH_SLACK_THEN it was given, and can stand in for
devops-bench's run folder) and a fake kubectl (which finds no gateway to scrape), so the cases
file's grammar, the skip without secrets, where each case's record lands and the user token's
reach are pinned without Slack or a cluster.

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
case "$*" in
  *--secret=slack-eval-user-token*) printf %s "${FAKE_USER_TOKEN:-fake-value}" ;;
  *) printf %s fake-value ;;
esac
"""
# Records one JSON line per run: the case directory devops-bench was given and the then text; its
# argv; and one line per run that got the user token in its environment. With
# FAKE_UV_DEFAULT_ROOT set it also stands in for devops-bench's output: a run_fake/ folder with
# the case's record under the --results-root it was given (under FAKE_UV_DEFAULT_ROOT, which
# stands in for bench/results, without one), the results line that names it, then the exit
# FAKE_UV_EXIT, where 1 is a task that raised: a failed record that holds the error.
# FAKE_UV_NO_RECORD writes neither, as devops-bench does on a configuration error.
_FAKE_UV = """#!/usr/bin/env bash
printf '{"task": "%s", "then": "%s"}\\n' "$3" "${BENCH_SLACK_THEN}" >>"${FAKE_UV_LOG}"
printf '%s\\n' "$*" >>"${FAKE_UV_LOG}.argv"
[ "${BENCH_SLACK_USER_TOKEN}" = "${FAKE_USER_TOKEN:-fake-value}" ] && echo got >>"${FAKE_UV_LOG}.token"
[ -n "${FAKE_UV_DEFAULT_ROOT:-}" ] || exit 0
case_id="${3#./tasks/}" root="${FAKE_UV_DEFAULT_ROOT}" failed=0 status=success error=null errors=[]
while [ $# -gt 0 ]; do
  if [ "$1" = --results-root ] && [ $# -gt 1 ]; then root="$2"; fi
  shift
done
if [ "${FAKE_UV_EXIT:-0}" != 0 ]; then failed=1 status=failed error='"the task raised"' errors='["the task raised"]'; fi
if [ -z "${FAKE_UV_NO_RECORD:-}" ]; then
  mkdir -p "${root}/run_fake"
  printf '[{"folder": "%s", "status": "%s", "error": %s, "errors": %s, "verification_status": "evaluated", "verification_report": [{"name": "ok", "success": true}]}]' "${case_id}" "${status}" "${error}" "${errors}" >"${root}/run_fake/results.json"
  echo "ran 1 task(s), ${failed} failed; results: ${root}/run_fake/results.json"
fi
exit "${FAKE_UV_EXIT:-0}"
"""
# Keeps the lane's gateway scrape off whatever cluster the caller's kubeconfig names.
_FAKE_KUBECTL = """#!/usr/bin/env bash
exit 1
"""


def _run_lane(empty_secrets=False, record=False, env=None, seed=(), relative=False):
    """Run the lane against the fakes; return (proc, runs, files).

    record=True has the fake uv stand in for devops-bench's run folder, env adds variables, seed
    lists (path under artifacts/, text) files written before the run, and relative=True names the
    artifacts folder relative to the directory the lane starts in. files maps each file the run left
    in the temporary directory, outside the fakes' bin/, by its path relative to that directory, to
    its text.
    """
    tmp = tempfile.TemporaryDirectory()
    root = pathlib.Path(tmp.name)
    fakes = root / "bin"
    fakes.mkdir()
    for name, body in (("gcloud", _FAKE_GCLOUD), ("uv", _FAKE_UV), ("kubectl", _FAKE_KUBECTL)):
        path = fakes / name
        path.write_text(body)
        path.chmod(0o755)
    log = root / "uv.log"
    artifacts = root / "artifacts"
    for rel, text in seed:
        path = artifacts / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    run_env = {
        "PATH": f"{fakes}:{os.environ['PATH']}",
        "FAKE_UV_LOG": str(log),
        "SLACK_LANE_ARTIFACTS": artifacts.name if relative else str(artifacts),
    }
    if empty_secrets:
        run_env["FAKE_GCLOUD_EMPTY"] = "1"
    if record:
        run_env["FAKE_UV_DEFAULT_ROOT"] = str(root / "default-results")
    run_env.update(env or {})
    proc = subprocess.run(
        ["bash", str(_RUN)], capture_output=True, text=True, env=run_env, cwd=root if relative else None, check=False
    )
    runs = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    files = {
        str(path.relative_to(root)): path.read_text(errors="replace")
        for path in root.rglob("*")
        if path.is_file() and fakes not in path.parents
    }
    tmp.cleanup()
    return proc, runs, files


def _case_ids():
    """The case ids of hack/slack-lane/cases.txt, in order."""
    ids = []
    for line in _CASES.read_text().splitlines():
        line = line.split("#", 1)[0].split(" then: ", 1)[0].strip()
        if line:
            ids.append(line)
    return ids


def _summary_rows(files):
    return [json.loads(line) for line in files["artifacts/summary.jsonl"].splitlines()]


class SlackLaneRunTest(unittest.TestCase):
    def test_each_case_runs_once_with_its_then_text(self):
        proc, runs, _ = _run_lane()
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
        for case_id in _case_ids():
            with self.subTest(case=case_id):
                self.assertTrue((_TASKS / case_id / "task.yaml").is_file())

    def test_without_secrets_the_lane_skips_and_runs_nothing(self):
        proc, runs, _ = _run_lane(empty_secrets=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], runs)
        self.assertIn("slack lane: skipped", proc.stdout)

    def test_each_case_keeps_its_run_folder_in_its_case_folder(self):
        proc, _, files = _run_lane(record=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        for case_id, row in zip(_case_ids(), _summary_rows(files), strict=True):
            with self.subTest(case=case_id):
                record = json.loads(files[f"artifacts/{case_id}/results/run_fake/results.json"])
                self.assertEqual(case_id, record[0]["folder"])
                # grade.py found the record through the results line in the case's run.log.
                self.assertEqual((case_id, True), (row["case"], row["passed"]), row)
        self.assertEqual([], [name for name in files if name.startswith("default-results/")])

    def test_a_run_whose_task_raised_still_keeps_its_run_folder(self):
        # devops-bench prints its results line, then exits 1 when a task raised.
        proc, _, files = _run_lane(record=True, env={"FAKE_UV_EXIT": "1"})
        self.assertEqual(0, proc.returncode, proc.stderr)
        for case_id, row in zip(_case_ids(), _summary_rows(files), strict=True):
            with self.subTest(case=case_id):
                self.assertIn(f"artifacts/{case_id}/results/run_fake/results.json", files)
                self.assertEqual((1, False, "devops-bench exited 1"), (row["exit"], row["passed"], row["error"]))

    def test_a_relative_artifacts_path_is_read_from_where_the_lane_starts(self):
        proc, _, files = _run_lane(record=True, relative=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        for case_id, row in zip(_case_ids(), _summary_rows(files), strict=True):
            with self.subTest(case=case_id):
                self.assertIn(f"artifacts/{case_id}/results/run_fake/results.json", files)
                self.assertTrue(row["passed"], row)

    def test_a_run_that_writes_no_record_leaves_no_earlier_run_folder(self):
        # A configuration error exits 2 before devops-bench writes a record or its results line.
        ids = _case_ids()
        seed = [(f"{c}/results/run_old/results.json", "[]") for c in ids] + [(f"{c}/keep.txt", "kept") for c in ids]
        proc, _, files = _run_lane(record=True, env={"FAKE_UV_NO_RECORD": "1", "FAKE_UV_EXIT": "2"}, seed=seed)
        self.assertEqual(0, proc.returncode, proc.stderr)
        for case_id, row in zip(ids, _summary_rows(files), strict=True):
            with self.subTest(case=case_id):
                self.assertNotIn(f"artifacts/{case_id}/results/run_old/results.json", files)
                self.assertEqual("kept", files.get(f"artifacts/{case_id}/keep.txt"))
                self.assertEqual("devops-bench exited 2", row["error"])

    def test_the_lane_writes_the_user_token_to_no_output_and_no_file(self):
        token = "xoxp-lane-test-token"
        proc, _, files = _run_lane(record=True, env={"FAKE_USER_TOKEN": token})
        self.assertEqual(0, proc.returncode, proc.stderr)
        # Each devops-bench run got the token, in its environment.
        self.assertEqual(len(_case_ids()), files["uv.log.token"].count("got"))
        self.assertNotIn(token, proc.stdout)
        self.assertNotIn(token, proc.stderr)
        for name, text in files.items():
            with self.subTest(file=name):
                self.assertNotIn(token, text)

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

    def test_grade_run_reads_the_whole_results_path(self):
        # The path starts with the caller's artifacts folder, whose name the lane does not choose.
        for folder in ("slack runs", "results.json-archive"):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as tmp:
                run_dir = pathlib.Path(tmp) / folder / "run_1"
                run_dir.mkdir(parents=True)
                results_file = run_dir / "results.json"
                results_file.write_text(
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
                log_file = pathlib.Path(tmp) / "run.log"
                log_file.write_text(f"ran 1 task(s), 0 failed; results: {results_file}\n", encoding="utf-8")

                row = grade.grade_run("case-a", 0, log_file)

                self.assertTrue(row["passed"], row)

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

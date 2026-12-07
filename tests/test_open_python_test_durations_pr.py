"""Tests for scripts/open_python_test_durations_pr.sh, on a fixture repository with a bare origin.

`gh` and `make` are stubs that record their arguments, so nothing reaches GitHub and the fixture
needs no Makefile. The `make` stub prints a comparison written by the real
scripts/python_test_shards.py, so the lines the script reads here have the form the target prints.

The second half holds .github/workflows/python-test-durations-refresh.yml to what the script and
the two make targets need from it: which job holds which token, and what passes between the jobs.

    python3 -m unittest tests.test_open_python_test_durations_pr
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import python_test_shards as shards  # noqa: E402
from check_pr_template import sections as template_sections  # noqa: E402

SCRIPT = "scripts/open_python_test_durations_pr.sh"
DURATIONS = "scripts/python_test_durations.tsv"
BRANCH = "python-test-durations/refresh"
TITLE = "ci(python-tests): re-record the shard durations file"
ISOLATED_ENV_VARS = ("GIT_USER_NAME", "GIT_USER_EMAIL", "STUB_OPEN_PR", "STUB_REPORT", "WORKFLOW_RUN_URL")
TEMPLATE = ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"
WORKFLOW = ROOT / ".github" / "workflows" / "python-test-durations-refresh.yml"
RELABEL_WORKFLOW = ROOT / ".github" / "workflows" / "release-publish.yml"
RELABEL_JOB = "relabel-upgrade-table"
# A heading line as the description writes it, at the level the template gives it.
HEADING_RE = re.compile(r"^(#{2,6}) (.+)$")
# The title form .github/workflows/validate-pr-title.yml accepts.
CONVENTIONAL_TITLE_RE = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([a-z0-9-]+\))?!?: \S.*$"
)
# What GitHub reads as "this pull request closes that issue".
CLOSING_KEYWORD_RE = re.compile(r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+#\d+", re.IGNORECASE)
UX_BOX_TICKED = "- [x] No user-visible change"
BODY_FLAG = " --body "
STUBBED_CALL_PREFIXES = ("gh ", "make ")
NOT_LIVE_TESTED_PREFIX = "Not live-tested: "
LIVE_VALIDATION_HEADING = "### Live validation"
# `make` prints $STUB_REPORT, the comparison; `gh pr list` prints $STUB_OPEN_PR.
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "{log}"
if [ "$(basename "$0")" = make ]; then
  echo "make GH_TOKEN=${{GH_TOKEN:-unset}}" >> "{log}"
  printf '%s\\n' "$STUB_REPORT"
fi
if [ "$(basename "$0")" = gh ] && [ "$1 $2" = "pr list" ]; then printf '%s' "${{STUB_OPEN_PR:-}}"; fi
exit 0
"""
CHECKED_IN = shards.DURATIONS_HEADER + "100\ttests/test_a.py\n90\ttests/test_b.py\n"
RE_RECORDED = CHECKED_IN + "100\ttests/test_c.py\n90\ttests/test_d.py\n"
REPORT_PAST_MARGIN = shards.compare_report([101.0, 283.0], [192.0, 192.0], True)
REPORT_WITHIN_MARGIN = shards.compare_report([195.0, 189.0], [192.0, 192.0], False)
BOT = ["kube-agents-release-bot[bot]", "324943056+kube-agents-release-bot[bot]@users.noreply.github.com"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class OpenPythonTestDurationsPrTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.origin = base / "origin.git"
        git(base, "init", "-q", "--bare", str(self.origin))
        self.work = base / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        git(self.work, "config", "user.name", "fixture")
        git(self.work, "config", "user.email", "fixture@example.invalid")
        (self.work / "scripts").mkdir()
        shutil.copy2(ROOT / SCRIPT, self.work / SCRIPT)
        (self.work / DURATIONS).write_text(CHECKED_IN)
        git(self.work, "add", ".")
        git(self.work, "commit", "-q", "-m", "start")
        git(self.work, "remote", "add", "origin", str(self.origin))
        self.bin = base / "bin"
        self.bin.mkdir()
        self.log = base / "calls.log"
        self.log.touch()
        for tool in ("gh", "make"):
            stub = self.bin / tool
            stub.write_text(STUB.format(log=self.log), encoding="utf-8")
            stub.chmod(0o755)

    def run_script(self, report: str = REPORT_PAST_MARGIN, **env: str) -> subprocess.CompletedProcess:
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GITHUB_", "GIT_AUTHOR_", "GIT_COMMITTER_")) and k not in ISOLATED_ENV_VARS
        }
        clean.pop("GH_TOKEN", None)
        clean.update(PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", STUB_REPORT=report, **env)
        return subprocess.run(["bash", SCRIPT], cwd=self.work, capture_output=True, text=True, env=clean)

    def re_record(self, text: str = RE_RECORDED) -> None:
        (self.work / DURATIONS).write_text(text)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def origin_has_branch(self) -> bool:
        done = subprocess.run(
            ["git", "--git-dir", str(self.origin), "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"],
            capture_output=True,
        )
        return done.returncode == 0

    def origin_git(self, *args: str) -> str:
        return git(self.work, "--git-dir", str(self.origin), *args)

    def body_given_to(self, command: str) -> list[str]:
        """The body lines `command` was handed, up to the next stubbed call or the log's end."""
        lines = self.calls()
        start = next(i for i, line in enumerate(lines) if line.startswith(command))
        rest = lines[start + 1 :]
        end = next((i for i, line in enumerate(rest) if line.startswith(STUBBED_CALL_PREFIXES)), len(rest))
        return [lines[start].split(BODY_FLAG, 1)[1], *rest[:end]]

    def assert_nothing_pushed_or_opened(self) -> None:
        self.assertFalse(self.origin_has_branch())
        self.assertFalse([call for call in self.calls() if call.startswith("gh ")], self.calls())

    def test_a_refresh_past_the_margin_is_pushed_and_a_pull_request_opened(self):
        self.re_record()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.origin_git("show", f"{BRANCH}:{DURATIONS}"), RE_RECORDED)
        self.assertEqual(self.origin_git("show", "--format=", "--name-only", BRANCH).split(), [DURATIONS])
        self.assertEqual(self.origin_git("log", "-1", "--format=%an%n%ae%n%cn%n%ce", BRANCH).splitlines(), BOT * 2)
        self.assertEqual(self.origin_git("log", "-1", "--format=%s", BRANCH).strip(), TITLE)
        create = [call for call in self.calls() if call.startswith("gh pr create")]
        self.assertEqual(len(create), 1, self.calls())
        self.assertIn("--base main", create[0])
        self.assertIn(f"--head {BRANCH}", create[0])
        self.assertIn(f"--title {TITLE}", create[0])
        self.assertIn("make --no-print-directory python-test-durations-compare", self.calls())

    def test_the_title_is_a_conventional_commits_title(self):
        self.assertRegex(TITLE, CONVENTIONAL_TITLE_RE)

    def test_a_refresh_within_the_margin_pushes_nothing_and_opens_nothing(self):
        self.re_record()
        result = self.run_script(REPORT_WITHIN_MARGIN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to open", result.stdout)
        self.assert_nothing_pushed_or_opened()

    def test_an_unchanged_file_asks_nothing_and_opens_nothing(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to open", result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.origin_has_branch())

    def test_a_line_the_recorder_does_not_write_is_refused(self):
        for line in (
            "12\ttests/test_a.py; rm -rf x\n",
            "12\ttests/test_a.sh\n",
            "12 tests/test_a.py\n",
            "twelve\ttests/test_a.py\n",
            "12\t$(id).py\n",
            "\n",
            "[skip ci]\n",
        ):
            with self.subTest(line=line):
                self.log.write_text("", encoding="utf-8")
                self.re_record(RE_RECORDED + line)
                result = self.run_script()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("a line the recorder does not write", result.stderr)
                self.assertEqual(self.calls(), [])
                self.assertFalse(self.origin_has_branch())

    def test_a_comparison_of_another_form_is_refused(self):
        for report in (
            "shard 1/2: 1 s with the checked-in durations, 2 s re-recorded",
            "something else\nrefresh=true",
            "shard 1/2: 1 s with the checked-in durations, 2 s re-recorded <b>\nrefresh=true",
            "",
        ):
            with self.subTest(report=report):
                self.log.write_text("", encoding="utf-8")
                self.re_record()
                result = self.run_script(report)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assert_nothing_pushed_or_opened()

    def test_the_body_answers_every_section_of_the_pull_request_template(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        body = self.body_given_to("gh pr create")
        # The parser `make docs-check-pr-template` uses, so the two cannot read the template differently.
        wanted = [heading for heading, _ in template_sections(TEMPLATE.read_text(encoding="utf-8"))]
        self.assertTrue(wanted, "the template has no sections to hold the body to")
        written = {m.group(2): i for i, line in enumerate(body) if (m := HEADING_RE.match(line))}
        for heading in wanted:
            with self.subTest(heading=heading):
                self.assertIn(heading, written)
                after = [line for line in body[written[heading] + 1 :] if line.strip()]
                self.assertTrue(after and not HEADING_RE.match(after[0]), f"{heading} is left empty")

    def test_the_body_holds_the_shard_table_and_says_a_script_wrote_it(self):
        self.re_record()
        run_url = "https://github.com/gke-labs/kube-agents/actions/runs/1"
        self.assertEqual(self.run_script(WORKFLOW_RUN_URL=run_url).returncode, 0)
        body = self.body_given_to("gh pr create")
        self.assertIn("| shard 1/2 | 101 s | 192 s |", body)
        self.assertIn("| shard 2/2 | 283 s | 192 s |", body)
        self.assertIn("| slowest shard | 283 s | 192 s |", body)
        text = "\n".join(body)
        self.assertIn("no person and no AI agent did", text)
        self.assertIn(run_url, text)
        self.assertNotIn("refresh=", text)
        self.assertIn(UX_BOX_TICKED, body)
        after_live = [line for line in body[body.index(LIVE_VALIDATION_HEADING) + 1 :] if line.strip()]
        self.assertTrue(after_live[0].startswith(NOT_LIVE_TESTED_PREFIX), after_live[0])

    def test_the_body_and_the_title_hold_no_closing_keyword(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertIsNone(CLOSING_KEYWORD_RE.search("\n".join(self.body_given_to("gh pr create"))))
        self.assertIsNone(CLOSING_KEYWORD_RE.search(TITLE))

    def test_a_re_run_updates_the_open_pull_request_and_opens_no_other(self):
        self.re_record()
        result = self.run_script(STUB_OPEN_PR="4242")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("#4242", result.stdout)
        self.assertTrue(self.origin_has_branch())
        edit = [call for call in self.calls() if call.startswith("gh pr edit")]
        self.assertEqual(len(edit), 1, self.calls())
        self.assertIn("gh pr edit 4242 ", edit[0])
        self.assertIn("| slowest shard | 283 s | 192 s |", self.body_given_to("gh pr edit"))
        self.assertFalse([call for call in self.calls() if call.startswith("gh pr create")])

    def test_a_second_refresh_replaces_the_branch(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        git(self.work, "switch", "-q", "main")
        later = RE_RECORDED + "50\ttests/test_e.py\n"
        self.re_record(later)
        self.assertEqual(self.run_script(STUB_OPEN_PR="7").returncode, 0)
        self.assertEqual(self.origin_git("show", f"{BRANCH}:{DURATIONS}"), later)
        self.assertEqual(self.origin_git("rev-list", "--count", BRANCH).strip(), "2")

    def test_the_comparison_never_sees_the_token(self):
        self.re_record()
        result = self.run_script(GH_TOKEN="a-test-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("make GH_TOKEN=unset", self.calls())
        self.assertNotIn("a-test-token", self.log.read_text(encoding="utf-8"))
        self.assertNotIn("a-test-token", result.stdout + result.stderr)

    def test_commit_identity_ignores_caller_git_env_and_honours_git_user_overrides(self):
        self.re_record()
        git(self.work, "config", "author.name", "wrong-config-author")
        result = self.run_script(
            GIT_AUTHOR_NAME="wrong-author",
            GIT_COMMITTER_EMAIL="wrong-committer@example.invalid",
            GIT_USER_NAME="custom-bot[bot]",
            GIT_USER_EMAIL="12345+custom-bot[bot]@users.noreply.github.com",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.origin_git("log", "-1", "--format=%an%n%ae%n%cn%n%ce", BRANCH).splitlines(),
            ["custom-bot[bot]", "12345+custom-bot[bot]@users.noreply.github.com"] * 2,
        )


class WorkflowTest(unittest.TestCase):
    """What python-test-durations-refresh.yml gives each job, and what passes between them."""

    @classmethod
    def setUpClass(cls):
        cls.doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.record = cls.doc["jobs"]["record"]
        cls.open = cls.doc["jobs"]["open-pull-request"]
        # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
        cls.triggers = cls.doc.get("on", cls.doc.get(True))

    @staticmethod
    def token_steps(job: dict) -> list[dict]:
        return [s for s in job["steps"] if "create-github-app-token" in str(s.get("uses", ""))]

    @staticmethod
    def text(job: dict) -> str:
        return yaml.safe_dump(job)

    def test_it_starts_each_week_and_by_hand_and_on_no_pull_request(self):
        self.assertEqual(set(self.triggers), {"schedule", "workflow_dispatch"})
        (entry,) = self.triggers["schedule"]
        minute, hour, day, month, weekday = entry["cron"].split()
        self.assertTrue(minute.isdigit() and hour.isdigit() and weekday.isdigit(), entry)
        self.assertEqual((day, month), ("*", "*"))

    def test_the_workflow_grants_nothing_and_each_job_reads_only(self):
        self.assertEqual(self.doc["permissions"], {})
        self.assertEqual(self.record["permissions"], {"contents": "read", "actions": "read"})
        self.assertEqual(self.open["permissions"], {"contents": "read"})

    def test_every_job_is_guarded_and_timed(self):
        for name, job in self.doc["jobs"].items():
            with self.subTest(job=name):
                self.assertIn("github.repository == 'gke-labs/kube-agents'", job["if"])
                self.assertIn("github.ref == 'refs/heads/main'", job["if"])
                self.assertIsInstance(job["timeout-minutes"], int)

    def test_the_job_that_reads_the_logs_holds_no_app_token(self):
        self.assertEqual(self.token_steps(self.record), [])
        text = self.text(self.record)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("RELEASE_BOT", text)
        ran = [s.get("run", "") for s in self.record["steps"]]
        self.assertIn("make python-test-durations-refresh", ran)
        self.assertTrue(any("make --no-print-directory python-test-durations-compare" in run for run in ran))

    def test_the_pull_request_job_mints_the_relabel_jobs_token_and_runs_only_past_the_margin(self):
        self.assertEqual(self.open["needs"], "record")
        self.assertIn("needs.record.outputs.refresh == 'true'", self.open["if"])
        self.assertEqual(self.record["outputs"]["refresh"], "${{ steps.compare.outputs.refresh }}")
        (step,) = self.token_steps(self.open)
        relabel = yaml.safe_load(RELABEL_WORKFLOW.read_text(encoding="utf-8"))["jobs"][RELABEL_JOB]
        (pattern,) = self.token_steps(relabel)
        self.assertEqual(step["uses"], pattern["uses"])
        self.assertEqual(step["with"], pattern["with"])
        self.assertEqual(
            {k: v for k, v in step["with"].items() if k.startswith("permission-")},
            {"permission-contents": "write", "permission-pull-requests": "write"},
        )
        # Scoped to this repository: the action's default when no owner or repository is named.
        self.assertFalse({"owner", "repositories"} & set(step["with"]))

    def test_the_token_reaches_the_script_alone(self):
        holders = [s for s in self.open["steps"] if "durations-token" in yaml.safe_dump(s.get("env", {}))]
        self.assertEqual([s["run"] for s in holders], [f"./{SCRIPT}"])
        for step in self.open["steps"]:
            if "actions/checkout" in str(step.get("uses", "")):
                self.assertIs(step["with"]["persist-credentials"], False)
        for step in self.record["steps"]:
            if "actions/checkout" in str(step.get("uses", "")):
                self.assertIs(step["with"]["persist-credentials"], False)

    def test_the_file_passes_between_the_jobs_to_the_path_the_script_reads(self):
        (upload,) = [s for s in self.record["steps"] if "upload-artifact" in str(s.get("uses", ""))]
        (download,) = [s for s in self.open["steps"] if "download-artifact" in str(s.get("uses", ""))]
        self.assertEqual(upload["with"]["path"], DURATIONS)
        self.assertEqual(upload["with"]["name"], download["with"]["name"])
        self.assertEqual(download["with"]["path"], str(Path(DURATIONS).parent))
        self.assertEqual(upload["if"], "steps.compare.outputs.refresh == 'true'")
        names = [s.get("name") for s in self.open["steps"]]
        self.assertLess(names.index(download["name"]), names.index("Open or update the pull request"))

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(ROOT / SCRIPT, os.X_OK))


if __name__ == "__main__":
    unittest.main()

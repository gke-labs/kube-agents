"""Tests for scripts/open_python_test_durations_pr.sh, on a fixture repository with a bare origin.

`gh` and `make` are stubs that record their arguments, so nothing reaches GitHub and the fixture
needs no Makefile. The `make` stub prints a comparison written by the real
scripts/python_test_shards.py, so the lines the script reads here have the form the target prints.

The second half holds .github/workflows/python-test-durations-refresh.yml to what the script and
the two make targets need from it: which job holds which token, what passes between the jobs and
where it lands, and what a failed re-record leaves behind.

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
RECORDER = "scripts/python_test_shards.py"
DURATIONS = "scripts/python_test_durations.tsv"
ARTIFACT_FILE = "python_test_durations.tsv"
BRANCH = "python-test-durations/refresh"
TITLE = "ci(python-tests): re-record the shard durations file"
OWNER = "gke-labs"
REPOSITORY = f"{OWNER}/kube-agents"
OURS = f"4242 {REPOSITORY}\n"
ISOLATED_ENV_VARS = (
    "GIT_USER_NAME",
    "GIT_USER_EMAIL",
    "STUB_OPEN_PRS",
    "STUB_REPORT",
    "STUB_LIST_STATUS",
    "PYTHON_TEST_CI_JOBS",
    "WORKFLOW_RUN_URL",
    "GH_TOKEN",
)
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
# `make` prints $STUB_REPORT, the comparison. `gh api` prints $STUB_OPEN_PRS, the open pull
# requests as the script's --jq writes them, and exits $STUB_LIST_STATUS.
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "{log}"
if [ "$(basename "$0")" = make ]; then
  echo "make GH_TOKEN=${{GH_TOKEN:-unset}}" >> "{log}"
  echo "make PYTHON_TEST_CI_JOBS=${{PYTHON_TEST_CI_JOBS-unset}}" >> "{log}"
  printf '%s\\n' "$STUB_REPORT"
fi
if [ "$(basename "$0")" = gh ] && [ "$1" = "api" ]; then
  printf '%s' "${{STUB_OPEN_PRS:-}}"
  exit "${{STUB_LIST_STATUS:-0}}"
fi
exit 0
"""
ENTRIES = "100\ttests/test_a.py\n90\ttests/test_b.py\n"
CHECKED_IN = shards.DURATIONS_HEADER + ENTRIES
RE_RECORDED = CHECKED_IN + "100\ttests/test_c.py\n90\ttests/test_d.py\n"
#: The workers the stand-in's comparison names.
WORKERS = 4
REPORT_PAST_MARGIN = shards.compare_report([101.0, 283.0], [192.0, 192.0], True, WORKERS)
REPORT_WITHIN_MARGIN = shards.compare_report([195.0, 189.0], [192.0, 192.0], False, WORKERS)
BOT = ["kube-agents-release-bot[bot]", "324943056+kube-agents-release-bot[bot]@users.noreply.github.com"]
# The re-record step of the workflow, run here with a stub `make`.
RECORD_STEP = "Re-record the durations file from main's shard logs"
COMPARE_STEP = "Compare the split before and after"
SWEEP_WORKFLOW = ROOT / ".github" / "workflows" / "python-tests.yml"
SHARD_JOB = "test-shard"
WORKERS_VARIABLE = "PYTHON_TEST_CI_JOBS"
#: Stand-ins for the compare step: `nproc` answers a number no runner label has, and
#: `make` records its words and prints a comparison.
STEP_NPROC = "#!/bin/sh\necho 7\n"
STEP_MAKE = """#!/bin/sh
echo "$*" >> "$MAKE_WORDS"
printf '%s\\n' "$STUB_REPORT"
"""
FAILING_MAKE = """#!/bin/sh
echo "run 1: read 5 shard logs"
echo "python_test_durations_refresh.py: 1 of the 5 runs asked for have one green job" >&2
exit 1
"""
PASSING_MAKE = """#!/bin/sh
echo "Wrote the file"
"""
# A grep that cannot read its input, for the line check alone; any other call is the real grep.
REAL_GREP = shutil.which("grep")
UNREADABLE_GREP = f"""#!/bin/sh
case "$1" in -Eavn) exit 2 ;; esac
exec {REAL_GREP} "$@"
"""
NUL = b"\x00"
# A recorder that takes any file, but only from a caller that hands it no token.
RECORDER_REFUSING_A_TOKEN = "import os, sys\nsys.exit(1 if 'GH_TOKEN' in os.environ else 0)\n"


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
        # The script holds the artifact to what the recorder of its checkout writes.
        shutil.copy2(ROOT / RECORDER, self.work / RECORDER)
        (self.work / DURATIONS).write_text(CHECKED_IN)
        git(self.work, "add", ".")
        git(self.work, "commit", "-q", "-m", "start")
        git(self.work, "remote", "add", "origin", str(self.origin))
        self.artifact = base / "artifact"
        self.artifact.mkdir()
        self.bin = base / "bin"
        self.bin.mkdir()
        self.log = base / "calls.log"
        self.log.touch()
        for tool in ("gh", "make"):
            stub = self.bin / tool
            stub.write_text(STUB.format(log=self.log), encoding="utf-8")
            stub.chmod(0o755)

    def run_script(self, report: str = REPORT_PAST_MARGIN, args=None, **env: str) -> subprocess.CompletedProcess:
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GITHUB_", "GIT_AUTHOR_", "GIT_COMMITTER_")) and k not in ISOLATED_ENV_VARS
        }
        clean.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            STUB_REPORT=report,
            GITHUB_REPOSITORY=REPOSITORY,
            GITHUB_REPOSITORY_OWNER=OWNER,
        )
        clean.update(env)
        argv = [str(self.artifact)] if args is None else list(args)
        return subprocess.run(["bash", SCRIPT, *argv], cwd=self.work, capture_output=True, text=True, env=clean)

    def re_record(self, text: str | bytes = RE_RECORDED) -> None:
        data = text if isinstance(text, bytes) else text.encode()
        (self.artifact / ARTIFACT_FILE).write_bytes(data)

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def gh_calls(self, prefix: str = "gh ") -> list[str]:
        return [call for call in self.calls() if call.startswith(prefix)]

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
        self.assertFalse(self.gh_calls(), self.calls())

    def assert_refused_before_anything_ran(self, result: subprocess.CompletedProcess, message: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.origin_has_branch())
        self.assertEqual((self.work / DURATIONS).read_text(), CHECKED_IN)

    # --- the path to a pull request ---

    def test_a_refresh_past_the_margin_is_pushed_and_a_pull_request_opened(self):
        self.re_record()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.origin_git("show", f"{BRANCH}:{DURATIONS}"), RE_RECORDED)
        self.assertEqual(self.origin_git("show", "--format=", "--name-only", BRANCH).split(), [DURATIONS])
        self.assertEqual(self.origin_git("log", "-1", "--format=%an%n%ae%n%cn%n%ce", BRANCH).splitlines(), BOT * 2)
        self.assertEqual(self.origin_git("log", "-1", "--format=%s", BRANCH).strip(), TITLE)
        create = self.gh_calls("gh pr create")
        self.assertEqual(len(create), 1, self.calls())
        self.assertIn(f"--repo {REPOSITORY} ", create[0])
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
        self.re_record(CHECKED_IN)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to open", result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.origin_has_branch())

    # --- what the script takes from the artifact ---

    def test_a_line_the_recorder_does_not_write_is_refused(self):
        for line in (
            "12\ttests/test_a.py; rm -rf x\n",
            "12\ttests/test_a.sh\n",
            "12 tests/test_a.py\n",
            "twelve\ttests/test_a.py\n",
            "12\t$(id).py\n",
            "\n",
            "[skip ci]\n",
            "# a comment below the header\n",
        ):
            with self.subTest(line=line):
                self.re_record(RE_RECORDED + line)
                self.assert_refused_before_anything_ran(self.run_script(), "a line the recorder does not write")

    def test_a_file_the_recorder_would_not_write_back_is_refused(self):
        for entries in (
            "90\ttests/test_b.py\n100\ttests/test_a.py\n",
            "100\ttests/test_a.py\n90\ttests/test_a.py\n",
            f"{shards.MIN_RECORDED_SECONDS - 1}\ttests/test_a.py\n",
            "007\ttests/test_a.py\n",
            "0\ttests/test_a.py\n",
        ):
            with self.subTest(entries=entries):
                self.re_record(shards.DURATIONS_HEADER + entries)
                self.assert_refused_before_anything_ran(self.run_script(), "not one the recorder writes")

    def test_the_recorder_reads_the_file_without_the_token(self):
        (self.work / RECORDER).write_text(RECORDER_REFUSING_A_TOKEN)
        self.re_record()
        result = self.run_script(GH_TOKEN="a-test-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.gh_calls("gh pr create")), 1)

    def test_a_recorder_that_does_not_run_is_a_refusal(self):
        (self.work / RECORDER).write_text("raise SystemExit(3)\n")
        self.re_record(RE_RECORDED)
        self.assert_refused_before_anything_ran(self.run_script(), "not one the recorder writes")

    def test_a_file_without_the_recorders_header_is_refused(self):
        for text in (ENTRIES, "# Another header.\n" + ENTRIES, shards.DURATIONS_HEADER.splitlines(True)[0] + ENTRIES):
            with self.subTest(text=text):
                self.re_record(text)
                self.assert_refused_before_anything_ran(self.run_script(), "does not start with the recorder's header")

    def test_an_empty_file_and_a_file_with_no_entry_are_refused(self):
        self.re_record("")
        self.assert_refused_before_anything_ran(self.run_script(), "is empty")
        self.re_record(shards.DURATIONS_HEADER)
        self.assert_refused_before_anything_ran(self.run_script(), "holds no entry")

    def test_a_nul_in_the_header_is_refused(self):
        # $(head ...) drops a NUL, so a comparison through a command substitution reads these as equal.
        header = shards.DURATIONS_HEADER.encode()
        for data in (header[:10] + NUL + header[10:] + ENTRIES.encode(), header + NUL + ENTRIES.encode()):
            with self.subTest(data=data):
                self.re_record(data)
                self.assert_refused_before_anything_ran(self.run_script(), "the recorder does not write")

    def test_a_nul_between_two_entries_is_refused(self):
        # grep ends a line at a NUL in a binary file, so each half reads as an entry of its own.
        first, second = b"100\ttests/test_a.py", b"90\ttests/test_b.py"
        for data in (first + NUL + second + b"\n", first + b"\n" + NUL + second + b"\n", first + b"\n" + second + NUL):
            with self.subTest(data=data):
                self.re_record(shards.DURATIONS_HEADER.encode() + data)
                self.assert_refused_before_anything_ran(self.run_script(), "the recorder does not write")

    def test_any_other_byte_the_recorder_does_not_write_is_refused(self):
        for extra in (b"12\ttests/test_a.py\r\n", "12\ttests/t\u00e9st.py\n".encode(), b"12\ttests/\x1b[2Ja.py\n", b"\xff\n"):
            with self.subTest(extra=extra):
                self.re_record(RE_RECORDED.encode() + extra)
                self.assert_refused_before_anything_ran(self.run_script(), "the recorder does not write")

    def test_a_last_line_with_no_newline_is_refused(self):
        self.re_record(RE_RECORDED.rstrip("\n"))
        self.assert_refused_before_anything_ran(self.run_script(), "does not end with a newline")

    def test_a_line_check_that_cannot_read_its_input_is_a_refusal(self):
        # Only grep's "no line selected" passes: a grep that fails is not a file with no bad line.
        tools = Path(self.tmp.name, "grep-bin")
        tools.mkdir()
        stub = tools / "grep"
        stub.write_text(UNREADABLE_GREP)
        stub.chmod(0o755)
        self.re_record()
        path = f"{tools}{os.pathsep}{self.bin}{os.pathsep}{os.environ['PATH']}"
        self.assert_refused_before_anything_ran(self.run_script(PATH=path), "a line the recorder does not write")

    def test_the_file_committed_is_the_copy_that_was_checked(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.origin_git("show", f"{BRANCH}:{DURATIONS}").encode(), RE_RECORDED.encode())
        self.assertEqual((self.artifact / ARTIFACT_FILE).read_text(), RE_RECORDED)

    def test_a_missing_file_is_refused(self):
        self.assert_refused_before_anything_ran(self.run_script(), "must hold one regular file")

    def test_a_directory_in_the_files_place_is_refused(self):
        (self.artifact / ARTIFACT_FILE).mkdir()
        self.assert_refused_before_anything_ran(self.run_script(), "must hold one regular file")

    def test_a_symlink_in_the_files_place_is_refused(self):
        target = Path(self.tmp.name, "elsewhere.tsv")
        target.write_text(RE_RECORDED)
        (self.artifact / ARTIFACT_FILE).symlink_to(target)
        self.assert_refused_before_anything_ran(self.run_script(), "must hold one regular file")

    def test_anything_beside_the_file_is_refused_and_not_copied(self):
        for extra in ("open_python_test_durations_pr.sh", "python_test_shards.py", ".hidden", "scripts/x.py"):
            with self.subTest(extra=extra):
                self.re_record()
                path = self.artifact / extra
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("echo replaced\n")
                self.assert_refused_before_anything_ran(self.run_script(), "must hold one regular file")
                self.assertEqual((self.work / SCRIPT).read_bytes(), (ROOT / SCRIPT).read_bytes())
                shutil.rmtree(self.artifact)
                self.artifact.mkdir()

    def test_an_artifact_directory_that_is_not_one_is_refused(self):
        self.re_record()
        link = Path(self.tmp.name, "link")
        link.symlink_to(self.artifact)
        for path in (link, self.artifact / ARTIFACT_FILE, Path(self.tmp.name, "absent")):
            with self.subTest(path=path.name):
                self.assert_refused_before_anything_ran(self.run_script(args=[str(path)]), "is not a directory")

    def test_no_artifact_directory_is_a_usage_error(self):
        for args in ([], [""], [str(self.artifact), "extra"]):
            with self.subTest(args=args):
                result = self.run_script(args=args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_no_repository_is_a_usage_error(self):
        self.re_record()
        result = self.run_script(GITHUB_REPOSITORY="", GITHUB_REPOSITORY_OWNER="")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_the_owner_is_read_from_the_repository_when_it_is_not_given(self):
        self.re_record()
        self.assertEqual(self.run_script(GITHUB_REPOSITORY_OWNER="").returncode, 0)
        self.assertIn(f"head={OWNER}:{BRANCH}", self.gh_calls("gh api")[0])

    # --- the comparison ---

    def test_a_comparison_of_another_form_is_refused(self):
        for report in (
            "shard 1/2: 1 s wall on 4 workers with the checked-in durations, 2 s re-recorded",
            "something else\nrefresh=true",
            "shard 1/2: 1 s wall on 4 workers with the checked-in durations, 2 s re-recorded <b>\nrefresh=true",
            # The sum of seconds, as the comparison once printed it: another unit, not a row.
            "shard 1/2: 1 s with the checked-in durations, 2 s re-recorded\nrefresh=true",
            "shard 1/2: 1 s wall with the checked-in durations, 2 s re-recorded\nrefresh=true",
            # Two numbers of workers in one comparison.
            "shard 1/2: 1 s wall on 4 workers with the checked-in durations, 2 s re-recorded\n"
            "slowest shard: 1 s wall on 2 workers with the checked-in durations, 2 s re-recorded (margin 10%)\n"
            "refresh=true",
            # The answer with no shard above it.
            "refresh=true",
            "",
        ):
            with self.subTest(report=report):
                self.log.write_text("", encoding="utf-8")
                self.re_record()
                result = self.run_script(report)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assert_nothing_pushed_or_opened()

    def test_the_comparison_never_sees_the_token(self):
        self.re_record()
        result = self.run_script(GH_TOKEN="a-test-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("make GH_TOKEN=unset", self.calls())
        self.assertNotIn("a-test-token", self.log.read_text(encoding="utf-8"))
        self.assertNotIn("a-test-token", result.stdout + result.stderr)

    def test_the_comparison_gets_the_workers_the_environment_names(self):
        self.re_record()
        self.assertEqual(self.run_script(PYTHON_TEST_CI_JOBS="4").returncode, 0)
        self.assertIn("make PYTHON_TEST_CI_JOBS=4", self.calls())

    def test_the_comparison_gets_the_makefiles_workers_when_the_environment_names_none(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertIn("make PYTHON_TEST_CI_JOBS=unset", self.calls())

    def test_workers_that_are_not_a_count_stop_the_run_before_make(self):
        """The record job hands the value on, and make expands a variable from the environment."""
        self.re_record()
        for bad in ("", "0", "04", "4 ", "four", "1000", "$(shell id)", "4\n5"):
            with self.subTest(workers=bad):
                result = self.run_script(PYTHON_TEST_CI_JOBS=bad)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("PYTHON_TEST_CI_JOBS is set and is not a count", result.stderr)
                self.assertFalse(self.log.exists() and self.calls(), "no stand-in ran")
                self.assertFalse(self.origin_has_branch())

    # --- the description ---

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
        self.assertIn("| Shard | Split from main's file | Split from the re-recorded file |", body)
        text = "\n".join(body)
        self.assertIn("no person and no AI agent did", text)
        self.assertIn("runs each week and when a person starts it", text)
        self.assertIn(run_url, text)
        self.assertNotIn("refresh=", text)
        self.assertIn(UX_BOX_TICKED, body)
        after_live = [line for line in body[body.index(LIVE_VALIDATION_HEADING) + 1 :] if line.strip()]
        self.assertTrue(after_live[0].startswith(NOT_LIVE_TESTED_PREFIX), after_live[0])

    def test_the_body_names_the_unit_of_the_table(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        text = "\n".join(self.body_given_to("gh pr create"))
        self.assertIn(f"predicted wall seconds of each shard, with {WORKERS} worker(s) to a shard", text)
        self.assertIn("not the sum of its files' seconds", text)
        self.assertIn("predicted sweep seconds from the recorded medians; a job's step takes longer", text)

    def test_a_comparison_for_one_worker_is_read_too(self):
        self.re_record()
        report = shards.compare_report([101.0, 283.0], [192.0, 192.0], True, 1)
        self.assertEqual(self.run_script(report).returncode, 0)
        body = self.body_given_to("gh pr create")
        self.assertIn("| shard 2/2 | 283 s | 192 s |", body)
        self.assertIn("with 1 worker(s) to a shard", "\n".join(body))

    def test_the_body_and_the_title_hold_no_closing_keyword(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        self.assertIsNone(CLOSING_KEYWORD_RE.search("\n".join(self.body_given_to("gh pr create"))))
        self.assertIsNone(CLOSING_KEYWORD_RE.search(TITLE))

    # --- which open pull request is this repository's ---

    def test_the_listing_asks_github_for_this_repositorys_own_branch(self):
        """`<owner>:<branch>` is filtered by GitHub, so no number of fork pull requests from a
        branch of the same name can fill the page ahead of this repository's own."""
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        (listed,) = self.gh_calls("gh api")
        self.assertIn(f"api --method GET repos/{REPOSITORY}/pulls ", listed)
        self.assertIn(f"-f head={OWNER}:{BRANCH}", listed)
        self.assertIn("-f base=main", listed)
        self.assertIn("-f state=open", listed)
        self.assertIn(r'--jq .[] | "\(.number) \(.head.repo.full_name)"', listed)
        self.assertFalse(self.gh_calls("gh pr list"))

    def test_a_re_run_updates_the_open_pull_request_and_opens_no_other(self):
        self.re_record()
        result = self.run_script(STUB_OPEN_PRS=OURS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("#4242", result.stdout)
        self.assertTrue(self.origin_has_branch())
        edit = self.gh_calls("gh pr edit")
        self.assertEqual(len(edit), 1, self.calls())
        self.assertIn(f"gh pr edit 4242 --repo {REPOSITORY} ", edit[0])
        self.assertIn("| slowest shard | 283 s | 192 s |", self.body_given_to("gh pr edit"))
        self.assertFalse(self.gh_calls("gh pr create"))

    def test_a_forks_pull_request_from_a_branch_of_the_same_name_is_passed_over(self):
        self.re_record()
        result = self.run_script(STUB_OPEN_PRS="99 stranger/kube-agents\n" + OURS)
        self.assertEqual(result.returncode, 0, result.stderr)
        (edit,) = self.gh_calls("gh pr edit")
        self.assertIn("gh pr edit 4242 ", edit)
        self.assertFalse(self.gh_calls("gh pr create"))

    def test_with_only_a_forks_pull_request_open_it_opens_its_own_and_edits_none(self):
        for listed in ("99 stranger/kube-agents\n", f"99 {OWNER}/another\n", "99 null\n", "99\n"):
            with self.subTest(listed=listed):
                self.log.write_text("", encoding="utf-8")
                git(self.work, "switch", "-q", "main")
                self.re_record()
                result = self.run_script(STUB_OPEN_PRS=listed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.gh_calls("gh pr edit"), self.calls())
                self.assertEqual(len(self.gh_calls("gh pr create")), 1)

    def test_a_listing_that_fails_opens_nothing(self):
        self.re_record()
        result = self.run_script(STUB_LIST_STATUS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.gh_calls("gh pr create"))
        self.assertFalse(self.gh_calls("gh pr edit"))

    def test_a_second_refresh_replaces_the_branch(self):
        self.re_record()
        self.assertEqual(self.run_script().returncode, 0)
        git(self.work, "switch", "-q", "main")
        later = RE_RECORDED + "50\ttests/test_e.py\n"
        self.re_record(later)
        self.assertEqual(self.run_script(STUB_OPEN_PRS=f"7 {REPOSITORY}\n").returncode, 0)
        self.assertEqual(self.origin_git("show", f"{BRANCH}:{DURATIONS}"), later)
        self.assertEqual(self.origin_git("rev-list", "--count", BRANCH).strip(), "2")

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
        text = yaml.safe_dump(self.record)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("RELEASE_BOT", text)
        ran = [s.get("run", "") for s in self.record["steps"]]
        self.assertTrue(any("make python-test-durations-refresh" in run for run in ran))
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

    def test_a_failed_record_job_does_not_start_the_pull_request_job(self):
        # With no status function in `if`, GitHub adds success(): a failed `needs` skips the job.
        for function in ("always()", "failure()", "cancelled()"):
            with self.subTest(function=function):
                self.assertNotIn(function, self.open["if"])

    def test_only_the_pull_request_job_mints_a_token_or_reads_a_repository_credential(self):
        self.assertEqual(set(self.doc["jobs"]), {"record", "open-pull-request"})
        for name, job in self.doc["jobs"].items():
            if job is self.open:
                continue
            with self.subTest(job=name):
                self.assertEqual(self.token_steps(job), [])
                text = yaml.safe_dump(job)
                self.assertNotIn("secrets.", text)
                self.assertNotIn("RELEASE_BOT", text)
        for step in self.open["steps"]:
            if step not in self.token_steps(self.open):
                self.assertNotIn("secrets.", yaml.safe_dump(step))

    def test_the_pull_request_job_runs_the_code_of_the_commit_the_run_started_on(self):
        # Not the refresh branch, which the token can push to: the token job runs main's script.
        (checkout,) = [s for s in self.open["steps"] if "actions/checkout" in str(s.get("uses", ""))]
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
        self.assertNotIn("repository", checkout["with"])

    def test_the_download_reads_this_runs_artifact_with_the_default_token(self):
        (download,) = [s for s in self.open["steps"] if "download-artifact" in str(s.get("uses", ""))]
        self.assertEqual(set(download["with"]), {"name", "path"})
        self.assertNotIn("env", download)

    def test_the_token_reaches_the_script_alone(self):
        holders = [s for s in self.open["steps"] if "durations-token" in yaml.safe_dump(s.get("env", {}))]
        self.assertEqual([s["run"] for s in holders], [f'./{SCRIPT} "$ARTIFACT_DIR"'])
        # One read of the token in the whole workflow: no `run:` or `with:` takes it inline.
        self.assertEqual(yaml.safe_dump(self.doc).count("steps.durations-token"), 1)
        for job in (self.open, self.record):
            for step in job["steps"]:
                if "actions/checkout" in str(step.get("uses", "")):
                    self.assertIs(step["with"]["persist-credentials"], False)

    def test_the_file_is_downloaded_outside_the_checkout_and_the_script_is_told_where(self):
        (upload,) = [s for s in self.record["steps"] if "upload-artifact" in str(s.get("uses", ""))]
        (download,) = [s for s in self.open["steps"] if "download-artifact" in str(s.get("uses", ""))]
        self.assertEqual(upload["with"]["path"], DURATIONS)
        self.assertEqual(Path(upload["with"]["path"]).name, ARTIFACT_FILE)
        self.assertEqual(upload["with"]["name"], download["with"]["name"])
        self.assertEqual(upload["if"], "steps.compare.outputs.refresh == 'true'")
        where = download["with"]["path"]
        self.assertTrue(where.startswith("${{ runner.temp }}/"), where)
        (script_step,) = [s for s in self.open["steps"] if s.get("run", "").startswith(f"./{SCRIPT}")]
        self.assertEqual(script_step["env"]["ARTIFACT_DIR"], where)
        names = [s.get("name") for s in self.open["steps"]]
        self.assertLess(names.index(download["name"]), names.index(script_step["name"]))

    def test_the_record_job_runs_on_the_shard_jobs_runner(self):
        # So that `nproc` in the compare step is the number of workers a shard has.
        shard_job = yaml.safe_load(SWEEP_WORKFLOW.read_text(encoding="utf-8"))["jobs"][SHARD_JOB]
        self.assertEqual(self.record["runs-on"], shard_job["runs-on"])

    def test_the_pull_request_job_compares_for_the_record_jobs_workers(self):
        self.assertEqual(self.record["outputs"]["workers"], "${{ steps.compare.outputs.workers }}")
        (script_step,) = [s for s in self.open["steps"] if s.get("run", "").startswith(f"./{SCRIPT}")]
        self.assertEqual(script_step["env"][WORKERS_VARIABLE], "${{ needs.record.outputs.workers }}")

    def run_compare_step(self, report: str) -> tuple[subprocess.CompletedProcess, str, str, str]:
        """Run the compare step's script with stand-ins; the result, the summary, the outputs, make's words."""
        (step,) = [s for s in self.record["steps"] if s.get("name") == COMPARE_STEP]
        self.assertEqual(step["id"], "compare")
        self.assertNotIn("shell", step)
        self.assertNotIn("env", step)
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp, "bin")
            tools.mkdir()
            for name, text in (("make", STEP_MAKE), ("nproc", STEP_NPROC)):
                (tools / name).write_text(text)
                (tools / name).chmod(0o755)
            summary, outputs, words = Path(tmp, "summary.md"), Path(tmp, "outputs"), Path(tmp, "words")
            for file in (summary, outputs, words):
                file.touch()
            env = {k: v for k, v in os.environ.items() if k != WORKERS_VARIABLE}
            env.update(
                PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
                GITHUB_STEP_SUMMARY=str(summary),
                GITHUB_OUTPUT=str(outputs),
                MAKE_WORDS=str(words),
                STUB_REPORT=report,
            )
            script = Path(tmp, "step.sh")
            script.write_text(step["run"])
            done = subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, env=env, cwd=tmp)
            return done, summary.read_text(), outputs.read_text(), words.read_text()

    def test_the_compare_step_predicts_for_the_runners_cores_and_hands_the_number_on(self):
        for report, answer in ((REPORT_PAST_MARGIN, "refresh=true"), (REPORT_WITHIN_MARGIN, "refresh=false")):
            with self.subTest(answer=answer):
                done, summary, outputs, words = self.run_compare_step(report)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(words.split(), ["--no-print-directory", "python-test-durations-compare", f"{WORKERS_VARIABLE}=7"])
                self.assertEqual(sorted(outputs.split()), [answer, "workers=7"])
                self.assertIn("slowest shard: ", summary)
                self.assertIn("Predicted sweep seconds from the recorded medians; a job's step takes longer", summary)

    def test_the_compare_step_fails_on_an_answer_it_does_not_know(self):
        done, _, outputs, _ = self.run_compare_step("something else")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertNotIn("refresh=", outputs)

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(ROOT / SCRIPT, os.X_OK))

    def run_record_step(self, make: str) -> tuple[subprocess.CompletedProcess, str]:
        """Run the re-record step's script with a stub `make`; the result and the step summary."""
        (step,) = [s for s in self.record["steps"] if s.get("name") == RECORD_STEP]
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp, "bin")
            tools.mkdir()
            stub = tools / "make"
            stub.write_text(make)
            stub.chmod(0o755)
            summary = Path(tmp, "summary.md")
            summary.touch()
            env = dict(
                os.environ,
                PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
                GITHUB_STEP_SUMMARY=str(summary),
                REFRESH_LOG=str(Path(tmp, "refresh.log")),
            )
            # As Actions runs a `run:` step that names no shell: `bash -e <file>`, with no pipefail
            # (that comes only with an explicit `shell: bash`). The step has no pipeline to need it.
            self.assertNotIn("shell", step)
            script = Path(tmp, "step.sh")
            script.write_text(step["run"])
            done = subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, env=env, cwd=tmp)
            return done, summary.read_text()

    def test_a_re_record_that_fails_fails_the_step_and_the_summary_says_why(self):
        done, summary = self.run_record_step(FAILING_MAKE)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("was not re-recorded, and no pull request was opened", summary)
        self.assertIn("1 of the 5 runs asked for", summary)
        self.assertIn("::error::", done.stdout)
        self.assertIn("1 of the 5 runs asked for", done.stdout)

    def test_a_re_record_that_passes_writes_no_summary(self):
        done, summary = self.run_record_step(PASSING_MAKE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(summary, "")
        self.assertIn("Wrote the file", done.stdout)


if __name__ == "__main__":
    unittest.main()

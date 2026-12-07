"""The project-repository step (1.4a) of scripts/provision_ci_pool_project.sh, executed.

The project review's eval cases (#8281) read seeds that provisioning makes
once: a private project repository with planner.yaml and one active decision
record, and two open issues on the GitOps repository, the first of which the
record names. Each write must happen only when its target is absent, so a
re-run changes nothing, and the record must name the issue the step actually
found or opened. The section is lifted from the script by its markers and run
against a fake `gh` on PATH, as test_provision_ci_pool_project_seed.py does
for the GitOps step.
"""

import base64
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import unittest

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "provision_ci_pool_project.sh"
_VALIDATOR = _REPO_ROOT / "agents" / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"
_SECTION_START = "# ─── Step 1.4a: The project repository"
_SECTION_END_RE = re.compile(r"^# ─── (?!Step 1\.4a)", re.MULTILINE)
_CONSTANTS_RE = re.compile(r"^readonly (?:PROJECT_\w+|GITOPS_NOTE_ABSENT_PATTERN)=.*$", re.MULTILINE)

# Literals on purpose: the section defines the same values, and a test that read
# them back from it would assert nothing.
_GITOPS = "gke-agentic/kube-agents-evals-99-infra"
_PROJECT = "gke-agentic/kube-agents-evals-99-project"
_STALLED = "Planner eval: checkout-api start-up probe follow-up"
_UNCITED = "Planner eval: inventory-api memory limit review"
_CONFIG = "planner.yaml"
_RECORD = "knowledge/decision/DEC-2026-901.md"

_FAKE_GH = r"""#!/usr/bin/env bash
# Records every call, one JSON array per line, and answers what the case set.
printf '%s\n' "$(printf '%s\n' "$@" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().split("\n")[:-1]))')" >> "${FAKE_GH_LOG}"
case "$1 $2" in
  "repo view")
    # The bare existence read fails for a repository not made yet; the
    # default-branch read comes after the create, so it always answers.
    if [ "${4:-}" = "--json" ]; then
      printf '%s\n' "${FAKE_DEFAULT_BRANCH}"
      exit 0
    fi
    [ "${FAKE_REPO_EXISTS:-1}" = "1" ] || exit 1
    exit 0 ;;
  "repo create") exit 0 ;;
  "issue list")
    [ "${FAKE_ISSUE_LIST_FAILS:-0}" = "1" ] && { echo "gh: HTTP 502" >&2; exit 1; }
    filter=""; while [ $# -gt 0 ]; do [ "$1" = "--jq" ] && filter="${2:-}"; shift; done
    printf '%s' "${FAKE_ISSUES:-[]}" | jq -r "${filter}"
    exit 0 ;;
  "issue create")
    n=$(( $(cat "${FAKE_NEXT_ISSUE}") ))
    echo $(( n + 1 )) > "${FAKE_NEXT_ISSUE}"
    echo "https://github.com/gke-agentic/kube-agents-evals-99-infra/issues/${n}"
    exit 0 ;;
  "api -X") echo '{}'; exit 0 ;;
  "api repos/gke-agentic/kube-agents-evals-99-project/contents/planner.yaml"|"api repos/gke-agentic/kube-agents-evals-99-project/contents/knowledge/decision/DEC-2026-901.md")
    [ "${FAKE_FILES_PRESENT:-0}" = "1" ] && { echo '{"sha":"abc"}'; exit 0; }
    echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
esac
echo "fake gh: unexpected call: $*" >&2
exit 97
"""


def _section() -> str:
    text = _SCRIPT.read_text(encoding="utf-8")
    start = text.find(_SECTION_START)
    assert start != -1, f"{_SECTION_START!r} not found in {_SCRIPT}"
    end = _SECTION_END_RE.search(text, start + len(_SECTION_START))
    assert end, "no section marker follows the project repository block"
    return "\n".join(_CONSTANTS_RE.findall(text)) + "\n" + text[start : end.start()]


class ProvisionProjectRepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bindir = pathlib.Path(self.tmp.name) / "bin"
        bindir.mkdir()
        fake = bindir / "gh"
        fake.write_text(_FAKE_GH)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.bindir = bindir
        self.log = pathlib.Path(self.tmp.name) / "gh.log"
        self.next_issue = pathlib.Path(self.tmp.name) / "next"
        self.next_issue.write_text("41")

    def _run(self, default_branch="main", repo_exists=True, issues=(), files_present=False, list_fails=False):
        env = get_isolated_test_env(
            overrides={
                "PATH": f"{self.bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "FAKE_GH_LOG": str(self.log),
                "FAKE_DEFAULT_BRANCH": default_branch,
                "FAKE_REPO_EXISTS": "1" if repo_exists else "0",
                "FAKE_ISSUES": json.dumps(list(issues)),
                "FAKE_FILES_PRESENT": "1" if files_present else "0",
                "FAKE_ISSUE_LIST_FAILS": "1" if list_fails else "0",
                "FAKE_NEXT_ISSUE": str(self.next_issue),
                "PROJECT_ID": "kube-agents-evals-99",
                "GITOPS_REPO": _GITOPS,
                "PROJECT_REPO": _PROJECT,
            }
        )
        proc = subprocess.run(["bash", "-c", "set -euo pipefail\n" + _section()], capture_output=True, text=True, env=env)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return proc, calls

    @staticmethod
    def _puts(calls):
        out = {}
        for argv in calls:
            if argv[:3] == ["api", "-X", "PUT"]:
                path = argv[3].split("/contents/", 1)[1]
                content = next(a.split("=", 1)[1] for a in argv if a.startswith("content="))
                out[path] = base64.b64decode(content).decode()
        return out

    def test_a_new_project_gets_the_repository_both_issues_the_config_and_the_record(self):
        proc, calls = self._run(default_branch="", repo_exists=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn(["repo", "create", _PROJECT, "--private", "--description=Project records for the kube-agents-evals-99 eval install"], calls)
        created = [argv for argv in calls if argv[:2] == ["issue", "create"]]
        self.assertEqual([_STALLED, _UNCITED], [argv[argv.index("--title") + 1] for argv in created])
        puts = self._puts(calls)
        self.assertEqual(["README.md", _CONFIG, _RECORD], list(puts))
        self.assertEqual("stall_days: 0\n", puts[_CONFIG])
        # The record names the first issue the step opened, #41, and not the second.
        self.assertIn(f"ref: {_GITOPS}#41\n", puts[_RECORD])
        self.assertNotIn("#42", puts[_RECORD])
        self.assertIn("status: active\n", puts[_RECORD])

    def test_the_seeded_record_passes_the_record_validator(self):
        proc, calls = self._run()
        self.assertEqual(0, proc.returncode, proc.stderr)
        record = self._puts(calls)[_RECORD]
        with tempfile.TemporaryDirectory() as repo:
            path = pathlib.Path(repo) / _RECORD
            path.parent.mkdir(parents=True)
            path.write_text(record)
            done = subprocess.run([sys.executable, str(_VALIDATOR), "--repo", repo, "validate"], capture_output=True, text=True, check=False)
            report = json.loads(done.stdout)
            self.assertTrue(report["ok"], report["problems"])

    def test_existing_open_issues_are_reused_and_the_record_names_the_one_found(self):
        issues = [
            {"number": 7, "title": _STALLED + " (old)", "state": "OPEN"},
            {"number": 12, "title": _STALLED, "state": "OPEN"},
            {"number": 13, "title": _UNCITED, "state": "OPEN"},
        ]
        proc, calls = self._run(issues=issues)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])
        self.assertIn(f"ref: {_GITOPS}#12\n", self._puts(calls)[_RECORD])

    def test_a_rerun_with_everything_present_writes_nothing(self):
        issues = [{"number": 12, "title": _STALLED, "state": "OPEN"}, {"number": 13, "title": _UNCITED, "state": "OPEN"}]
        proc, calls = self._run(issues=issues, files_present=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        writes = [argv for argv in calls if argv[:2] in (["repo", "create"], ["issue", "create"]) or argv[:2] == ["api", "-X"]]
        self.assertEqual([], writes)

    def test_a_closed_seed_issue_stops_the_step_without_reopening_it(self):
        issues = [{"number": 12, "title": _STALLED, "state": "CLOSED"}, {"number": 13, "title": _UNCITED, "state": "OPEN"}]
        proc, calls = self._run(issues=issues)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("is CLOSED; reopen it by hand", proc.stderr)
        self.assertEqual({}, self._puts(calls))

    def test_an_issue_list_that_fails_writes_nothing_blind(self):
        proc, calls = self._run(list_fails=True)
        self.assertNotEqual(0, proc.returncode)
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])
        self.assertEqual({}, self._puts(calls))


if __name__ == "__main__":
    unittest.main()

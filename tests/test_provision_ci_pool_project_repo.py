"""scripts/provision_ci_pool_project_repo.sh, executed: provisioning's step 1.4a.

The project review's eval cases (#8281) read seeds that provisioning makes
once: a private project repository with planner.yaml and one active decision
record, and two open issues on the GitOps repository, the first of which the
record names. Each write must happen only when its target is absent, so a
re-run changes nothing, and the record must name the issue the step actually
found or opened. The script runs against a fake `gh` on PATH, as
test_provision_ci_pool_project_seed.py does for the GitOps step.
"""

import argparse
import base64
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "provision_ci_pool_project_repo.sh"
_PROVISION = _REPO_ROOT / "scripts" / "provision_ci_pool_project.sh"
_VALIDATOR = _REPO_ROOT / "agents" / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"

# Literals on purpose: the section defines the same values, and a test that read
# them back from it would assert nothing.
_GITOPS = "gke-agentic/kube-agents-evals-99-infra"
_PROJECT = "gke-agentic/kube-agents-evals-99-project"
_STALLED = "Planner eval: checkout-api start-up probe follow-up"
_UNCITED = "Planner eval: inventory-api memory limit review"
_CONFIG = "planner.yaml"
_RECORD = "knowledge/decision/DEC-2026-901.md"
_SKIP = "agent:ignore"
_RESOLVER_TESTS = _REPO_ROOT / "agents" / "platform" / "skills" / "github-issue-resolver" / "scripts" / "test_resolver.py"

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
  "api --paginate")
    # The direct issues read, every page; the REST issues list carries pull
    # requests too, marked by a pull_request key.
    [ "${3:-}" = "repos/gke-agentic/kube-agents-evals-99-infra/issues?state=all&per_page=100" ] || { echo "fake gh: unexpected read $3" >&2; exit 97; }
    [ "${FAKE_ISSUE_LIST_FAILS:-0}" = "1" ] && { echo "gh: HTTP 502" >&2; exit 1; }
    filter=""; while [ $# -gt 0 ]; do [ "$1" = "--jq" ] && filter="${2:-}"; shift; done
    printf '%s' "${FAKE_ISSUES:-[]}" | jq -r "${filter}"
    exit 0 ;;
  "issue create")
    n=$(( $(cat "${FAKE_NEXT_ISSUE}") ))
    echo $(( n + 1 )) > "${FAKE_NEXT_ISSUE}"
    echo "https://github.com/gke-agentic/kube-agents-evals-99-infra/issues/${n}"
    exit 0 ;;
  "api -X")
    case "$4" in */labels) [ "${FAKE_LABEL_FAILS:-0}" = "1" ] && { echo "gh: HTTP 403" >&2; exit 1; } ;; esac
    # Keeps what a PUT wrote, so a read-back answers it.
    for a in "$@"; do case "$a" in content=*) printf '%s' "${a#content=}" > "${FAKE_STORE}/$(basename "$4")" ;; esac; done
    echo '{}'; exit 0 ;;
  "api repos/gke-agentic/kube-agents-evals-99-project/contents/planner.yaml"|"api repos/gke-agentic/kube-agents-evals-99-project/contents/knowledge/decision/DEC-2026-901.md")
    name="$(basename "$2")"
    if [ "${3:-}" = "--jq" ]; then
      # The read-back of the content, base64 as GitHub answers it.
      if [ -f "${FAKE_STORE}/${name}" ]; then cat "${FAKE_STORE}/${name}"; echo; exit 0; fi
      printf -- '---\nid: DEC-2026-901\nsources:\n  - type: issue\n    ref: gke-agentic/kube-agents-evals-99-infra#%s\n---\n' "${FAKE_RECORD_ISSUE:-12}" | base64 | tr -d '\n'; echo
      exit 0
    fi
    [ "${FAKE_FILE_READ_FAILS:-0}" = "1" ] && { echo "gh: HTTP 502" >&2; exit 1; }
    { [ "${FAKE_FILES_PRESENT:-0}" = "1" ] || [ -f "${FAKE_STORE}/${name}" ]; } && { echo '{"sha":"abc"}'; exit 0; }
    echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
esac
echo "fake gh: unexpected call: $*" >&2
exit 97
"""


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

    def _run(self, default_branch="main", repo_exists=True, issues=(), files_present=False, list_fails=False,
             record_issue=12, file_read_fails=False, label_fails=False):
        store = pathlib.Path(self.tmp.name) / "store"
        store.mkdir(exist_ok=True)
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
                "FAKE_STORE": str(store),
                "FAKE_RECORD_ISSUE": str(record_issue),
                "FAKE_FILE_READ_FAILS": "1" if file_read_fails else "0",
                "FAKE_LABEL_FAILS": "1" if label_fails else "0",
            }
        )
        proc = subprocess.run(["bash", str(_SCRIPT), "kube-agents-evals-99"], capture_output=True, text=True, env=env)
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

    @staticmethod
    def _labelled(calls):
        """The issue numbers the script labelled, and with what, in order."""
        out = []
        for argv in calls:
            if argv[:3] == ["api", "-X", "POST"] and argv[3].endswith("/labels"):
                number = int(argv[3].split("/issues/", 1)[1].split("/", 1)[0])
                out.append((number, [a.split("=", 1)[1] for a in argv if a.startswith("labels[]=")]))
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
        # Both issues carry the label the issue watcher skips, put on right after each create.
        self.assertEqual([(41, [_SKIP]), (42, [_SKIP])], self._labelled(calls))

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
            {"number": 7, "title": _STALLED + " (old)", "state": "open"},
            {"number": 9, "title": _STALLED, "state": "open", "pull_request": {"url": "x"}},
            {"number": 12, "title": _STALLED, "state": "open"},
            {"number": 13, "title": _UNCITED, "state": "open"},
        ]
        proc, calls = self._run(issues=issues)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])
        self.assertIn(f"ref: {_GITOPS}#12\n", self._puts(calls)[_RECORD])

    def test_a_rerun_with_everything_present_writes_nothing(self):
        issues = [{"number": 12, "title": _STALLED, "state": "open", "labels": [{"name": "triage"}, {"name": _SKIP}]},
                  {"number": 13, "title": _UNCITED, "state": "open", "labels": [{"name": _SKIP}]}]
        proc, calls = self._run(issues=issues, files_present=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        writes = [argv for argv in calls if argv[:2] in (["repo", "create"], ["issue", "create"]) or argv[:2] == ["api", "-X"]]
        self.assertEqual([], writes)

    def test_a_found_seed_without_the_label_gets_it_and_a_labelled_one_is_left(self):
        # A project seeded before the label existed, or a label someone took off.
        issues = [{"number": 12, "title": _STALLED, "state": "open", "labels": [{"name": "triage"}]},
                  {"number": 13, "title": _UNCITED, "state": "open", "labels": [{"name": _SKIP}]}]
        proc, calls = self._run(issues=issues, files_present=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([(12, [_SKIP])], self._labelled(calls))
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])

    def test_a_label_that_cannot_be_put_on_stops_the_step_before_the_record(self):
        proc, calls = self._run(label_fails=True)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn(f"could not label {_GITOPS}#41 {_SKIP}", proc.stderr)
        self.assertNotIn(_RECORD, self._puts(calls))

    def test_the_issue_watchers_poll_passes_over_the_seeds_the_script_labels(self):
        # The labels come from what the script did, not from this file, and the
        # poll is github-issue-resolver's own, against its own suite's fake forge.
        proc, calls = self._run()
        self.assertEqual(0, proc.returncode, proc.stderr)
        applied = dict(self._labelled(calls))
        spec = importlib.util.spec_from_file_location("_resolver_suite_for_seed_labels", _RESOLVER_TESTS)
        suite = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(suite)
        ledger = suite.issue(5, title="[audit] fleet", labels=["agent:audit"], created="2026-08-01T00:00:00Z")
        seeds = [suite.issue(n, title=t, labels=applied[n], created=f"2026-08-0{n - 39}T00:00:00Z")
                 for n, t in ((41, _STALLED), (42, _UNCITED))]
        own = suite.issue(60, title="checkout-api pods crash-loop", created="2026-08-09T00:00:00Z")

        def poll(rows):
            forge = suite.FakeForge(issues={_GITOPS: rows})
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                with mock.patch.object(suite.vcs_client, "call", forge), \
                        mock.patch.object(suite.resolver, "get_managed_repos", return_value=[_GITOPS]):
                    suite.resolver.handle_poll(argparse.Namespace())
            return json.loads(out.getvalue())

        self.assertEqual("NO_ISSUES", poll([ledger] + seeds)["status"])
        found = poll([ledger] + seeds + [own])
        self.assertEqual(("FOUND", 60), (found["status"], found["issue_number"]))

    def test_a_closed_seed_issue_stops_the_step_without_reopening_it(self):
        issues = [{"number": 12, "title": _STALLED, "state": "closed"}, {"number": 13, "title": _UNCITED, "state": "open"}]
        proc, calls = self._run(issues=issues)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("is closed; reopen it by hand", proc.stderr)
        self.assertEqual({}, self._puts(calls))

    def test_two_issues_with_the_title_stop_the_step(self):
        issues = [{"number": 12, "title": _STALLED, "state": "open"}, {"number": 14, "title": _STALLED, "state": "open"},
                  {"number": 13, "title": _UNCITED, "state": "open"}]
        proc, calls = self._run(issues=issues)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("has 2 open issues titled", proc.stderr)
        self.assertIn("#12 #14", proc.stderr)
        self.assertEqual({}, self._puts(calls))
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])

    def test_a_closed_duplicate_beside_the_open_seed_is_ignored(self):
        # What an operator who followed "close all but one" and kept the issue the record names leaves.
        issues = [{"number": 12, "title": _STALLED, "state": "closed"}, {"number": 14, "title": _STALLED, "state": "open"},
                  {"number": 13, "title": _UNCITED, "state": "open"}]
        proc, calls = self._run(issues=issues, files_present=True, record_issue=14)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])
        self.assertEqual({}, self._puts(calls))

    def test_a_record_naming_another_issue_than_the_open_seed_stops_the_step(self):
        # The operator closed the issue the record names and kept the other.
        issues = [{"number": 12, "title": _STALLED, "state": "closed"}, {"number": 14, "title": _STALLED, "state": "open"},
                  {"number": 13, "title": _UNCITED, "state": "open"}]
        proc, calls = self._run(issues=issues, files_present=True, record_issue=12)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn(f"names {_GITOPS}#12, but the open seed issue is {_GITOPS}#14", proc.stderr)
        self.assertEqual({}, self._puts(calls))

    def test_a_file_read_that_fails_otherwise_than_absent_writes_nothing_blind(self):
        issues = [{"number": 12, "title": _STALLED, "state": "open"}, {"number": 13, "title": _UNCITED, "state": "open"}]
        proc, calls = self._run(issues=issues, file_read_fails=True)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("not seeding it blind", proc.stderr)
        self.assertEqual({}, self._puts(calls))

    def test_an_issue_list_that_fails_writes_nothing_blind(self):
        proc, calls = self._run(list_fails=True)
        self.assertNotEqual(0, proc.returncode)
        self.assertEqual([], [argv for argv in calls if argv[:2] == ["issue", "create"]])
        self.assertEqual({}, self._puts(calls))


    def test_provisioning_runs_it_for_the_project_in_step_1_4a(self):
        text = _PROVISION.read_text(encoding="utf-8")
        self.assertIn('"${SCRIPT_DIR}/provision_ci_pool_project_repo.sh" "${PROJECT_ID}" "${GITOPS_REPO}" "${PROJECT_REPO}"', text)
        self.assertIn('PROJECT_REPO="gke-agentic/${PROJECT_ID}-project"', text)

    def test_a_bad_argument_count_is_refused(self):
        done = subprocess.run(["bash", str(_SCRIPT)], capture_output=True, text=True)
        self.assertEqual(2, done.returncode)


if __name__ == "__main__":
    unittest.main()

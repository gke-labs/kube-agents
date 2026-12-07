"""Unit tests for scripts/release/write_validated_list.sh.

The wrapper the GA release workflow runs after the release is published: it reads the
validated-capabilities lane's builds, writes validated-capabilities.json and attaches it to
the release. It is report-only, so it must never turn a failed or partial read into a list
and must say so with a warning annotation. The bucket is a directory the stub `gcloud` reads,
the release repository is a temporary git repository with GA tags, and the stub `gh` records
its arguments.
"""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "release" / "write_validated_list.sh"
_LOGS_ROOT = "gs://kube-agents-evals-nightly-logs/logs/"
_JOBS = ("ci-kube-agents-validated-capabilities-1", "ci-kube-agents-validated-capabilities-2")
_COMMIT = "6d63ce74a94acc04ad0606c71a96d2679a62d0c9"
_LIST_FILE = "validated-capabilities.json"
_REPO_SLUG = "gke-labs/kube-agents"
# The newest graded release may be at most this many GA releases behind (the script's bound).
_MAX_BEHIND = 14

_STUB_GCLOUD = r"""#!/bin/bash
# gcloud storage over the directory $FAKE_BUCKET, which stands for gs://kube-agents-evals-nightly-logs/logs/.
root="gs://kube-agents-evals-nightly-logs/logs/"
[ "$1" = storage ] || exit 2
verb="$2"; shift 2
local_path() { echo "${FAKE_BUCKET}/${1#"${root}"}"; }
case "$verb" in
  ls)
    [ "${FAKE_FAIL:-}" = ls ] && { echo "ERROR: 403 permission denied" >&2; exit 1; }
    path="$(local_path "$1")"; base="${1%/}/"
    [ -d "${path}" ] || { echo "One or more URLs matched no objects" >&2; exit 1; }
    for entry in "${path}"/*; do
      [ -e "${entry}" ] || continue
      if [ -d "${entry}" ]; then echo "${base}${entry##*/}/"; else echo "${base}${entry##*/}"; fi
    done ;;
  cp)
    [ "${FAKE_FAIL:-}" = cp ] && { echo "ERROR: copy timed out" >&2; exit 1; }
    args=("$@"); dest="${args[${#args[@]}-1]}"
    for ((i = 0; i < ${#args[@]} - 1; i++)); do cp "$(local_path "${args[i]}")" "${dest}/"; done ;;
  *) exit 2 ;;
esac
"""

_STUB_GH = r"""#!/bin/bash
echo "$@" >> "${GH_CALLS}"
[ "${FAKE_FAIL:-}" = gh ] && { echo "gh: HTTP 500" >&2; exit 1; }
exit 0
"""


def _reps(*outcomes):
    return [{"outcome": o, "rung": None} for o in outcomes]


class WriteValidatedListTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.bucket = root / "bucket"
        self.dist = root / "dist"
        self.gh_calls = root / "gh-calls.txt"
        self.repo = root / "repo"
        self.bin_dir = create_minimal_tools_bin(root)
        for tool in ("python3", "git"):
            link = self.bin_dir / tool
            if not link.exists():
                link.symlink_to(shutil.which(tool))
        for name, body in (("gcloud", _STUB_GCLOUD), ("gh", _STUB_GH)):
            path = self.bin_dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("commit", "-q", "--allow-empty", "-m", "start")
        for job in _JOBS:
            (self.bucket / job).mkdir(parents=True)

    def _git(self, *args):
        # A runner has no git identity or signing setup; a developer's machine often has both.
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", *identity, *args], cwd=self.repo, check=True, capture_output=True, env=get_isolated_test_env())

    def tags(self, first, last):
        for minor in range(first, last + 1):
            self._git("tag", f"0.{minor}.0")

    def build(self, job, build, release, cases, finished=True):
        artifacts = self.bucket / job / str(build) / "artifacts"
        artifacts.mkdir(parents=True)
        if finished:
            (artifacts.parent / "finished.json").write_text("{}")
        (artifacts / "release-under-test.json").write_text(json.dumps({"release": release, "commit": _COMMIT}))
        for case, reps in cases.items():
            (artifacts / f"case-{case}.json").write_text(json.dumps({"case": case, "expected_fail": False, "reps": reps}))

    def run_script(self, version, ci=False, fail=""):
        env = get_isolated_test_env(
            overrides={
                "PATH": str(self.bin_dir),
                "FAKE_BUCKET": str(self.bucket),
                "FAKE_FAIL": fail,
                "GH_CALLS": str(self.gh_calls),
                "DIST_DIR": str(self.dist),
                "GITHUB_REPOSITORY": _REPO_SLUG,
                "REPO_ROOT": str(_REPO_ROOT),
                **({"CI": "true"} if ci else {}),
            },
        )
        return subprocess.run(
            ["bash", str(_SCRIPT), version], cwd=self.repo, env=env, capture_output=True, text=True, timeout=120
        )

    def written(self):
        path = self.dist / _LIST_FILE
        return json.loads(path.read_text()) if path.exists() else None

    def gh(self):
        return self.gh_calls.read_text().splitlines() if self.gh_calls.exists() else []

    def graded_weekend(self):
        # Release 0.51.0 graded by both lane jobs; a case that passes 10 of 10 and one that fails.
        for job in _JOBS:
            self.build(job, 100, "0.51.0", {"a": _reps(*["pass"] * 10), "b": _reps(*["fail"] * 10)})

    def test_a_weekday_release_carries_the_last_weekends_list_and_names_its_source(self):
        self.tags(49, 52)
        self.graded_weekend()
        done = self.run_script("0.52.0")
        self.assertEqual(done.returncode, 0, done.stderr)
        doc = self.written()
        self.assertEqual((doc["release"], doc["commit"], doc["cases"]), ("0.51.0", _COMMIT, ["a"]))
        self.assertEqual(self.gh(), [], "a local run attaches nothing")

    def test_in_ci_the_file_is_attached_to_the_release_it_ships_with(self):
        self.tags(49, 52)
        self.graded_weekend()
        done = self.run_script("0.52.0", ci=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.gh(), [f"release upload 0.52.0 {self.dist / _LIST_FILE} --repo {_REPO_SLUG} --clobber"])

    def test_a_release_below_the_newest_tag_carries_no_list(self):
        self.tags(49, 52)
        self.graded_weekend()
        done = self.run_script("0.50.0", ci=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNone(self.written())
        self.assertEqual(self.gh(), [])

    def test_a_failed_read_writes_no_file_and_warns(self):
        self.tags(49, 52)
        self.graded_weekend()
        for fail in ("ls", "cp"):
            with self.subTest(fail=fail):
                done = self.run_script("0.52.0", ci=True, fail=fail)
                self.assertEqual(done.returncode, 1)
                self.assertIn("::warning::The validated list was not written", done.stderr)
                self.assertIsNone(self.written())
                self.assertEqual(self.gh(), [])

    def test_a_build_still_running_writes_no_file(self):
        # A release cut during a weekend build: its case files are written as each case ends.
        self.tags(49, 52)
        for job in _JOBS:
            self.build(job, 100, "0.51.0", {"a": _reps(*["pass"] * 10)})
        self.build(_JOBS[0], 101, "0.51.0", {"a": _reps(*["pass"] * 10)}, finished=False)
        done = self.run_script("0.52.0", ci=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("::warning::", done.stderr)
        self.assertIsNone(self.written())
        self.assertEqual(self.gh(), [])

    def test_a_lane_with_no_build_writes_no_file(self):
        self.tags(49, 52)
        done = self.run_script("0.52.0", ci=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("::warning::", done.stderr)
        self.assertIsNone(self.written())

    def test_a_verdict_older_than_the_bound_writes_no_file(self):
        # The lane stopped: its newest graded release is _MAX_BEHIND + 1 releases behind.
        graded = 10
        self.tags(graded, graded + _MAX_BEHIND + 1)
        for job in _JOBS:
            self.build(job, 100, f"0.{graded}.0", {"a": _reps(*["pass"] * 10)})
        done = self.run_script(f"0.{graded + _MAX_BEHIND + 1}.0", ci=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"{_MAX_BEHIND + 1} releases behind", done.stderr)
        self.assertIsNone(self.written())

    def test_a_verdict_just_inside_the_bound_is_written(self):
        graded = 10
        self.tags(graded, graded + _MAX_BEHIND)
        for job in _JOBS:
            self.build(job, 100, f"0.{graded}.0", {"a": _reps(*["pass"] * 10)})
        done = self.run_script(f"0.{graded + _MAX_BEHIND}.0")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.written()["release"], f"0.{graded}.0")

    def test_a_failed_upload_warns_and_exits_nonzero(self):
        self.tags(49, 52)
        self.graded_weekend()
        done = self.run_script("0.52.0", ci=True, fail="gh")
        self.assertEqual(done.returncode, 1)
        self.assertIn("attaching the file to release 0.52.0 failed", done.stderr)

    def test_the_script_names_no_model_and_writes_only_the_listed_fields(self):
        self.tags(49, 52)
        self.graded_weekend()
        self.run_script("0.52.0")
        self.assertEqual(set(self.written()), {"schema", "release", "commit", "builds", "cases"})


if __name__ == "__main__":
    unittest.main()

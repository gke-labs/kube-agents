"""Tests for how docker-publish-gcp.yml publishes and moves the `:latest` tags (#8791).

Runs go one at a time through a concurrency group with `queue: max`, so every
merged commit publishes and no two runs move a tag at once. Since GitHub does
not promise the order of the queue, the last step points `:latest` at the head
of `main`, not at the run's own commit. These tests hold the group, keep every
`:latest` move in that one step, check that the step names every image the
workflow builds, and run the step's script against a fake `git` and `gcloud`.
"""

import os
import pathlib
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-publish-gcp.yml"
_LATEST_STEP = "Point the latest tags at the head of main"
_REGISTRY = "registry.invalid/project/repo"
_HEAD = "a" * 40
_RUN_SHA = "b" * 40

# A fake `git ls-remote` prints the head it is given; a fake `gcloud` logs each call and
# says an image exists only when its reference is listed in $FAKE_EXISTING.
_FAKE_GIT = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    [ "$1 $2 $3" = "ls-remote origin refs/heads/main" ] || { echo "unexpected git call: $*" >&2; exit 2; }
    [ -n "${FAKE_HEAD}" ] && printf '%s\\trefs/heads/main\\n' "${FAKE_HEAD}"
    exit 0
    """
)
_FAKE_GCLOUD = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    echo "$*" >> "${FAKE_LOG}"
    if [ "$1 $2 $3 $4" = "artifacts docker images describe" ]; then
      grep -qxF "$5" "${FAKE_EXISTING}" && { echo "sha256:0"; exit 0; }
      exit 1
    fi
    exit 0
    """
)


def _workflow():
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _steps():
    return _workflow()["jobs"]["publish-gcp"]["steps"]


def _built_images():
    """Every image the workflow builds, from the commit-SHA reference each build step pushes."""
    text = "\n".join(step.get("run", "") for step in _steps())
    return set(re.findall(r"\$GCP_REGISTRY/([a-z0-9-]+):\$GITHUB_SHA", text))


class WorkflowShapeTest(unittest.TestCase):
    def test_runs_queue_in_one_group_and_none_is_cancelled(self):
        concurrency = _workflow()["concurrency"]
        self.assertEqual(concurrency["group"], "${{ github.workflow }}")
        # Without `queue: max` the group keeps one waiting run and cancels it when the next merge arrives.
        self.assertEqual(concurrency["queue"], "max")
        self.assertNotIn("cancel-in-progress", concurrency)

    def test_only_the_last_step_moves_a_latest_tag(self):
        steps = _steps()
        self.assertEqual(steps[-1]["name"], _LATEST_STEP)
        for step in steps[:-1]:
            self.assertNotIn("tags add", step.get("run", ""), step["name"])
        self.assertIn("tags add", steps[-1]["run"])

    def test_the_last_step_names_every_image_the_workflow_builds(self):
        loop = re.search(r"for image in ([a-z0-9 -]+); do", _steps()[-1]["run"])
        self.assertIsNotNone(loop)
        built = _built_images()
        self.assertEqual(len(built), 7, sorted(built))
        self.assertEqual(set(loop.group(1).split()), built)


class LatestStepTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in (("git", _FAKE_GIT), ("gcloud", _FAKE_GCLOUD)):
            tool = bin_dir / name
            tool.write_text(body, encoding="utf-8")
            tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        self.log = self.dir / "gcloud.log"
        self.existing = self.dir / "existing.txt"
        self.script = _steps()[-1]["run"]
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def run_step(self, head, existing):
        self.existing.write_text("".join(f"{_REGISTRY}/{name}\n" for name in existing), encoding="utf-8")
        self.log.write_text("", encoding="utf-8")
        environment = {
            "PATH": self.path,
            "GCP_REGISTRY": _REGISTRY,
            "GITHUB_SHA": _RUN_SHA,
            "FAKE_HEAD": head,
            "FAKE_LOG": str(self.log),
            "FAKE_EXISTING": str(self.existing),
        }
        completed = subprocess.run(["bash", "-c", self.script], env=environment, capture_output=True, text=True, check=False)
        moves = [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith("artifacts docker tags add")]
        return completed, moves

    def test_latest_points_at_the_head_of_main_and_not_at_the_run_commit(self):
        images = sorted(_built_images())
        completed, moves = self.run_step(_HEAD, [f"{name}:{_HEAD}" for name in images])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [f"artifacts docker tags add {_REGISTRY}/{name}:{_HEAD} {_REGISTRY}/{name}:latest" for name in re.search(r"for image in ([a-z0-9 -]+); do", self.script).group(1).split()])
        self.assertNotIn(_RUN_SHA, "\n".join(moves))

    def test_an_image_the_head_does_not_have_yet_is_left_to_the_heads_own_run(self):
        # A run that ends after a newer merge: the newer commit's run has built only kube-proxy so far.
        completed, moves = self.run_step(_HEAD, [f"kube-proxy:{_HEAD}", f"kube-proxy:{_RUN_SHA}", f"replay-proxy:{_RUN_SHA}"])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [f"artifacts docker tags add {_REGISTRY}/kube-proxy:{_HEAD} {_REGISTRY}/kube-proxy:latest"])
        self.assertIn(f"replay-proxy: no image for {_HEAD} yet, so its own run moves latest.", completed.stdout)

    def test_a_head_that_cannot_be_read_moves_nothing_and_warns(self):
        completed, moves = self.run_step("", [f"kube-proxy:{_HEAD}"])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [])
        self.assertIn("::warning title=latest tags::The head of main could not be read", completed.stdout)

    def test_a_tag_move_that_fails_fails_the_step(self):
        # The step does not hide a failed move: `set -e` ends it, and the run shows red.
        failing = self.dir / "bin" / "gcloud"
        failing.write_text(_FAKE_GCLOUD.rstrip().removesuffix("exit 0").rstrip() + '\necho "tags add failed" >&2\nexit 1\n', encoding="utf-8")
        completed, _ = self.run_step(_HEAD, [f"kube-proxy:{_HEAD}"])
        self.assertNotEqual(completed.returncode, 0)


if __name__ == "__main__":
    unittest.main()

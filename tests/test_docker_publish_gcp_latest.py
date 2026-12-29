"""Tests for how docker-publish-gcp.yml moves the `:latest` tags (#8791).

Main's publish runs go one at a time, the newest waiting run winning, and no
running one is cancelled. The `latest` job runs after the builds, one at a time,
in a concurrency group with `queue: max`, and points `:latest` of the two
images that the builds push by commit SHA alone at the head of `main`. These
tests hold that shape, keep those `:latest` moves out of the build job, check
the job's list against the images the build job tags by SHA alone, and run the
job's script against a fake `git` and `gcloud`.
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
_REGISTRY = "registry.invalid/project/repo"
_HEAD = "a" * 40
_RUN_SHA = "b" * 40
_LOOP_RE = re.compile(r"for image in ([a-z0-9 -]+); do")

# A fake `git ls-remote` prints the head it is given, or fails; a fake `gcloud` logs each call,
# says an image exists only when its reference is listed in $FAKE_EXISTING, and otherwise
# answers with $FAKE_DESCRIBE_ERROR (by default gcloud's own message for a missing image,
# from googlecloudsdk/command_lib/artifacts/docker_util.py: "Image not found.").
_FAKE_GIT = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    [ "$1 $3" = "ls-remote refs/heads/main" ] || { echo "unexpected git call: $*" >&2; exit 2; }
    [ "${FAKE_GIT_FAILS:-}" = 1 ] && { echo "fatal: unable to access" >&2; exit 128; }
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
      echo "${FAKE_DESCRIBE_ERROR:-ERROR: (gcloud.artifacts.docker.images.describe) Image not found.}" >&2
      exit 1
    fi
    if [ "$1 $2 $3 $4" = "artifacts docker tags add" ] && [ "${FAKE_TAGS_FAIL:-}" = 1 ]; then
      echo "ERROR: ALREADY_EXISTS" >&2
      exit 1
    fi
    exit 0
    """
)


def _jobs():
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _latest_script():
    (step,) = [step for step in _jobs()["latest"]["steps"] if "run" in step]
    return step["run"]


def _sha_only_images():
    """The images the build job pushes by `--tag` with the commit SHA alone, so not through a Cloud Build config."""
    text = "\n".join(step.get("run", "") for step in _jobs()["publish-gcp"]["steps"])
    return set(re.findall(r'--tag="\$GCP_REGISTRY/([a-z0-9-]+):\$GITHUB_SHA"', text))


class WorkflowShapeTest(unittest.TestCase):
    def test_main_publishes_run_one_at_a_time_and_the_newest_waiting_run_wins(self):
        # Side-by-side runs died together on flightcontrol timeouts. A run takes about as long as
        # the time between merges, so every waiting run kept (`queue: max`) would fall hours behind:
        # the group keeps one waiting run, and a newer one replaces it.
        workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
        group = workflow["concurrency"]
        self.assertEqual(
            group["group"],
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/main'"
            " && format('{0}-main', github.workflow) || github.run_id }}",
        )
        # A running publish is never cut off mid-push or mid-signature.
        self.assertIs(group["cancel-in-progress"], False)
        self.assertNotIn("queue", group)
        self.assertNotIn("concurrency", workflow["jobs"]["publish-gcp"])

    def test_only_a_push_to_main_starts_it(self):
        # The group queues main alone; a run from anything else gets its own group. Today nothing
        # else starts it: a new trigger should be read against the group above.
        workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
        triggers = workflow.get("on", workflow.get(True))
        self.assertEqual(triggers, {"push": {"branches": ["main"]}})

    def test_the_latest_job_runs_after_the_builds_one_at_a_time_and_none_is_cancelled(self):
        job = _jobs()["latest"]
        self.assertEqual(job["needs"], "publish-gcp")
        # It runs after a failed build too, so the images that did publish still get there; not after a cancel.
        self.assertIn("!cancelled()", job["if"])
        self.assertIn("github.repository == 'gke-labs/kube-agents'", job["if"])
        self.assertEqual(job["concurrency"]["group"], "${{ github.workflow }}-latest")
        # Without `queue: max` the group keeps one waiting job and cancels it when the next arrives.
        self.assertEqual(job["concurrency"]["queue"], "max")
        self.assertNotIn("cancel-in-progress", job["concurrency"])

    def test_the_build_job_moves_no_latest_tag_with_gcloud(self):
        for step in _jobs()["publish-gcp"]["steps"]:
            self.assertNotIn("tags add", step.get("run", ""), step["name"])

    def test_the_latest_job_names_exactly_the_images_that_no_cloud_build_config_tags_latest(self):
        loop = _LOOP_RE.search(_latest_script())
        self.assertIsNotNone(loop)
        sha_only = _sha_only_images()
        self.assertEqual(sha_only, {"pubsub-platform", "gke-stockout-investigator"})
        self.assertEqual(set(loop.group(1).split()), sha_only)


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
        self.script = _latest_script()
        self.images = _LOOP_RE.search(self.script).group(1).split()
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def run_step(self, head, existing, **extra):
        self.existing.write_text("".join(f"{_REGISTRY}/{name}\n" for name in existing), encoding="utf-8")
        self.log.write_text("", encoding="utf-8")
        environment = {
            "PATH": self.path,
            "GCP_REGISTRY": _REGISTRY,
            "GITHUB_SHA": _RUN_SHA,
            "GITHUB_REPOSITORY": "gke-labs/kube-agents",
            "FAKE_HEAD": head,
            "FAKE_LOG": str(self.log),
            "FAKE_EXISTING": str(self.existing),
            **extra,
        }
        completed = subprocess.run(["bash", "-c", self.script], env=environment, capture_output=True, text=True, check=False)
        moves = [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith("artifacts docker tags add")]
        return completed, moves

    def test_latest_points_at_the_head_of_main_and_not_at_the_run_commit(self):
        completed, moves = self.run_step(_HEAD, [f"{name}:{_HEAD}" for name in self.images] + [f"{name}:{_RUN_SHA}" for name in self.images])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [f"artifacts docker tags add {_REGISTRY}/{name}:{_HEAD} {_REGISTRY}/{name}:latest" for name in self.images])
        self.assertNotIn(_RUN_SHA, "\n".join(moves))

    def test_an_image_the_head_does_not_have_yet_is_left_to_the_heads_own_run(self):
        # A run that ends after a newer merge whose own run has published only gke-stockout-investigator so far.
        completed, moves = self.run_step(_HEAD, [f"gke-stockout-investigator:{_HEAD}", f"pubsub-platform:{_RUN_SHA}"])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [f"artifacts docker tags add {_REGISTRY}/gke-stockout-investigator:{_HEAD} {_REGISTRY}/gke-stockout-investigator:latest"])
        self.assertIn(f"pubsub-platform: no image for {_HEAD} yet, so its own run moves latest.", completed.stdout)

    def test_the_api_word_for_a_missing_image_is_read_as_absent_too(self):
        completed, moves = self.run_step(_HEAD, [], FAKE_DESCRIBE_ERROR="ERROR: NOT_FOUND: Requested entity was not found.")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(moves, [])
        self.assertEqual(completed.stdout.count("its own run moves latest"), 2)

    def test_a_lookup_error_other_than_not_found_fails_the_step_and_is_not_read_as_absent(self):
        completed, moves = self.run_step(_HEAD, [], FAKE_DESCRIBE_ERROR="ERROR: PERMISSION_DENIED: the caller does not have permission")
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(moves, [])
        self.assertIn("PERMISSION_DENIED", completed.stderr)
        self.assertNotIn("its own run moves latest", completed.stdout)

    def test_a_head_that_cannot_be_read_moves_nothing_and_warns(self):
        for extra in ({"FAKE_GIT_FAILS": "1"}, {}):
            completed, moves = self.run_step("", [f"pubsub-platform:{_HEAD}"], **extra)
            self.assertEqual(completed.returncode, 0, (extra, completed.stderr))
            self.assertEqual(moves, [])
            self.assertIn("::warning title=latest tags::The head of main could not be read", completed.stdout)

    def test_a_tag_move_that_fails_fails_the_step(self):
        completed, _ = self.run_step(_HEAD, [f"pubsub-platform:{_HEAD}"], FAKE_TAGS_FAIL="1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("ALREADY_EXISTS", completed.stderr)


if __name__ == "__main__":
    unittest.main()

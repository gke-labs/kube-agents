"""No buildx setup in docker-publish-ghcr.yml removes its builder at job end.

    python3 -m unittest tests.test_docker_publish_buildx_cleanup

The setup action's post step otherwise runs `docker buildx rm`, which took a
median of 137 seconds of the Publish Agent Images job, and frees nothing: the
hosted runner is discarded when the job ends. The workflow comment holds the
measurement; this file holds the input, because dropping it fails no build.
"""

import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-publish-ghcr.yml"
_BUILDX_ACTION = "docker/setup-buildx-action@"
# The setup action's input that makes its post step remove the builder.
_CLEANUP_KEY = "cleanup"
# One setup in each publish job today. A floor, so a rename that drops steps
# out of the walk fails here.
_MIN_BUILDX_SETUPS = 2
# The runner that makes the skipped removal safe: GitHub discards it at job end.
# On a runner that stays, the builder container would stay too.
_DISCARDED_RUNNER = "ubuntu-latest"


def _buildx_setups():
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    return [
        (job_name, job, step)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        # GitHub resolves action owners and names case-insensitively.
        if str(step.get("uses", "")).lower().startswith(_BUILDX_ACTION)
    ]


class BuildxCleanupTest(unittest.TestCase):
    def test_no_buildx_setup_removes_its_builder(self):
        setups = _buildx_setups()
        self.assertGreaterEqual(len(setups), _MIN_BUILDX_SETUPS)
        for job_name, job, step in setups:
            with self.subTest(job=job_name, step=step.get("name")):
                self.assertIs(step.get("with", {}).get(_CLEANUP_KEY), False)
                self.assertEqual(job.get("runs-on"), _DISCARDED_RUNNER)


if __name__ == "__main__":
    unittest.main()

"""The Agent Sandbox layer cache: who reads it, who writes it.

`build` in docker-build.yml is a required check that also builds trees that
have not landed (a pull request, a merge-queue run). It reads the cache and
holds no scope that could write it. sandbox-layer-cache.yml writes it, on the
push to main only, from a fresh build. This test holds that split.
"""

import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_READ_WORKFLOW = _WORKFLOWS / "docker-build.yml"
_WRITE_WORKFLOW = _WORKFLOWS / "sandbox-layer-cache.yml"
_READ_JOB = "build"
_WRITE_JOB = "write"
_READ_STEPS = ("Build Agent Sandbox", "Build Agent Sandbox (retry)")
_WRITE_STEP = "Build Agent Sandbox and write its layer cache"
_REF_VARIABLE = "SANDBOX_CACHE_REF"
_REF = "ghcr.io/gke-labs/kube-agents/buildcache/agent-sandbox:main"
# On a pull request and a merge-queue run only: the push to main builds fresh.
_READ_EXPRESSION = (
    """${{ contains(fromJSON('["pull_request", "merge_group"]'), github.event_name)"""
    """ && format('type=registry,ref={0}', env.SANDBOX_CACHE_REF) || '' }}"""
)
_WRITE_EXPRESSION = "type=registry,ref=${{ env.SANDBOX_CACHE_REF }},mode=max"
_CACHE_FROM = "cache-from"
_CACHE_TO = "cache-to"
_REGISTRY_CACHE = "type=registry"
_WRITE_TRIGGERS = {"push": {"branches": ["main"]}}
_WRITE_GUARD = "github.event_name == 'push' && github.ref == 'refs/heads/main' && github.repository == 'gke-labs/kube-agents'"
_WRITE_PERMISSIONS = {"contents": "read", "packages": "write"}
_WRITE_SCOPE = "write"
# Every step of the write job. A step added here runs with `packages: write`.
_WRITE_JOB_STEPS = [
    "Checkout code",
    "Set up Docker Buildx",
    "Log in to GitHub Container Registry",
    _WRITE_STEP,
]
_WRITE_INPUTS = {
    "context": ".",
    "file": "deploy/sandbox/Dockerfile",
    "platforms": "linux/amd64",
    "push": False,
    _CACHE_TO: _WRITE_EXPRESSION,
}
_SAME_IMAGE_KEYS = ("context", "file", "platforms")
_OTHER_IMAGE_KEYS = ("build-args", "target")
# PyYAML reads the bare key `on` as the boolean True.
_ON = True


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _inputs(job: dict, name: str) -> dict:
    return {step.get("name"): step for step in job["steps"]}[name]["with"]


class SandboxCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.read_doc = _doc(_READ_WORKFLOW)
        self.write_doc = _doc(_WRITE_WORKFLOW)
        self.read = self.read_doc["jobs"][_READ_JOB]
        self.write = self.write_doc["jobs"][_WRITE_JOB]

    def test_both_workflows_name_the_one_cache_reference(self) -> None:
        self.assertEqual(self.read_doc["env"][_REF_VARIABLE], _REF)
        self.assertEqual(self.write_doc["env"][_REF_VARIABLE], _REF)

    def test_the_required_job_reads_the_cache_and_cannot_write_it(self) -> None:
        for name in _READ_STEPS:
            inputs = _inputs(self.read, name)
            self.assertEqual(inputs[_CACHE_FROM], _READ_EXPRESSION, name)
            self.assertNotIn(_CACHE_TO, inputs, name)
        for job_name, job in self.read_doc["jobs"].items():
            permissions = {
                **self.read_doc.get("permissions", {}),
                **job.get("permissions", {}),
            }
            self.assertNotIn(_WRITE_SCOPE, permissions.values(), job_name)
            for step in job["steps"]:
                self.assertNotIn(
                    _REGISTRY_CACHE,
                    str(step.get("with", {}).get(_CACHE_TO, "")),
                    step.get("name"),
                )

    def test_the_write_runs_on_the_push_to_main_only(self) -> None:
        self.assertEqual(self.write_doc[_ON], _WRITE_TRIGGERS)
        self.assertEqual(list(self.write_doc["jobs"]), [_WRITE_JOB])
        self.assertEqual(self.write["if"], _WRITE_GUARD)
        self.assertEqual(self.write["permissions"], _WRITE_PERMISSIONS)
        self.assertNotIn(_WRITE_SCOPE, self.write_doc["permissions"].values())

    def test_the_write_job_has_no_step_but_the_build_and_its_setup(self) -> None:
        self.assertEqual(
            [step.get("name") for step in self.write["steps"]], _WRITE_JOB_STEPS
        )
        self.assertFalse(
            [step.get("name") for step in self.write["steps"] if "run" in step]
        )

    def test_the_write_is_a_fresh_build_of_every_stage(self) -> None:
        self.assertEqual(_inputs(self.write, _WRITE_STEP), _WRITE_INPUTS)

    def test_the_read_and_the_write_build_the_same_image(self) -> None:
        read, write = (
            _inputs(self.read, _READ_STEPS[0]),
            _inputs(self.write, _WRITE_STEP),
        )
        for key in _SAME_IMAGE_KEYS:
            self.assertEqual(read.get(key), write.get(key), key)
        for key in _OTHER_IMAGE_KEYS:
            self.assertNotIn(key, read)
            self.assertNotIn(key, write)


if __name__ == "__main__":
    unittest.main()

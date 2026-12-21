"""The Agent Sandbox layer cache in docker-build.yml: who reads it, who writes it.

`build` is a required check that also builds trees that have not landed (a pull
request, a merge-queue run). It reads the cache and holds no scope that could
write it. `sandbox-cache` writes it, on the push to main only, from a fresh
build. This test holds that split.
"""

import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-build.yml"
_READ_JOB = "build"
_WRITE_JOB = "sandbox-cache"
_READ_STEPS = ("Build Agent Sandbox", "Build Agent Sandbox (retry)")
_WRITE_STEPS = (
    "Build Agent Sandbox and write its layer cache",
    "Build Agent Sandbox and write its layer cache (retry)",
)
_REF_VARIABLE = "SANDBOX_CACHE_REF"
_REF_PREFIX = "ghcr.io/gke-labs/kube-agents/"
_REF_EXPRESSION = "env." + _REF_VARIABLE
_REGISTRY_CACHE = "type=registry"
_ACTIONS_CACHE = "type=gha"
_ALL_STAGES = "mode=max"
_CACHE_FROM = "cache-from"
_CACHE_TO = "cache-to"
_SANDBOX_DOCKERFILE = "deploy/sandbox/Dockerfile"
_READ_EVENTS = ("pull_request", "merge_group")
_WRITE_GUARD = "github.event_name == 'push' && github.repository == 'gke-labs/kube-agents'"
_WRITE_PERMISSIONS = {"contents": "read", "packages": "write"}
_WRITE_SCOPE = "write"


def _doc() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text())


def _inputs(job: dict, names: tuple[str, ...]) -> list[dict]:
    by_name = {step.get("name"): step for step in job["steps"]}
    return [by_name[name]["with"] for name in names]


class SandboxCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = _doc()
        self.read = self.doc["jobs"][_READ_JOB]
        self.write = self.doc["jobs"][_WRITE_JOB]

    def test_the_cache_is_one_registry_reference_of_this_repository(self) -> None:
        self.assertTrue(self.doc["env"][_REF_VARIABLE].startswith(_REF_PREFIX), self.doc["env"][_REF_VARIABLE])

    def test_the_required_job_reads_the_cache_and_cannot_write_it(self) -> None:
        for inputs in _inputs(self.read, _READ_STEPS):
            self.assertEqual(inputs["file"], _SANDBOX_DOCKERFILE)
            cache_from = inputs[_CACHE_FROM]
            self.assertIn(_REGISTRY_CACHE, cache_from)
            self.assertIn(_REF_EXPRESSION, cache_from)
            for event in _READ_EVENTS:
                self.assertIn(event, cache_from)
            self.assertNotIn("'push'", cache_from)
            self.assertNotIn(_CACHE_TO, inputs)
        permissions = {**self.doc.get("permissions", {}), **self.read.get("permissions", {})}
        self.assertNotIn(_WRITE_SCOPE, permissions.values(), permissions)
        for step in self.read["steps"]:
            self.assertNotIn(_REGISTRY_CACHE, str(step.get("with", {}).get(_CACHE_TO, "")), step.get("name"))

    def test_the_write_job_runs_on_the_push_to_main_only(self) -> None:
        self.assertEqual(self.write["if"], _WRITE_GUARD)
        self.assertEqual(self.write["permissions"], _WRITE_PERMISSIONS)

    def test_the_write_is_a_fresh_build_of_every_stage(self) -> None:
        for inputs in _inputs(self.write, _WRITE_STEPS):
            self.assertEqual(inputs["file"], _SANDBOX_DOCKERFILE)
            self.assertNotIn(_CACHE_FROM, inputs)
            cache_to = inputs[_CACHE_TO]
            self.assertIn(_REGISTRY_CACHE, cache_to)
            self.assertIn(_REF_EXPRESSION, cache_to)
            self.assertIn(_ALL_STAGES, cache_to)
            self.assertNotIn(_ACTIONS_CACHE, cache_to)
            self.assertIs(inputs["push"], False)

    def test_the_read_and_the_write_build_the_same_image(self) -> None:
        keys = ("context", "file", "platforms")
        read, write = _inputs(self.read, _READ_STEPS)[0], _inputs(self.write, _WRITE_STEPS)[0]
        self.assertEqual({key: read.get(key) for key in keys}, {key: write.get(key) for key in keys})
        self.assertNotIn("build-args", read)
        self.assertNotIn("build-args", write)
        self.assertNotIn("target", read)
        self.assertNotIn("target", write)


if __name__ == "__main__":
    unittest.main()

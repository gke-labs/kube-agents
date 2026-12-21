"""The pool copy of the bench harness job runs its hosted job's steps.

    python3 -m unittest tests.test_bench_tests_pool_copy

`bench-tests-pool.yml` copies the `bench-tests` job of `python-tests.yml` onto
the self-hosted runner pool, to load the pool and to find what fails only
there before the job moves. A copy that drifts measures a different job: this
holds every key of the copy's job to the hosted job's, but for its name, its
runner, the repository guard (a fork has no pool), and the two steps that
restore the pool's Python toolcache, which it holds to the `test-shard` job's
steps of the same names. It also holds that no step of the copy can write a
cache, since a pool job writes no cache a required check restores, and the
triggers, so the copy stays out of the merge queue and off main. The copy is
in no required check's workflow, so `tests/test_merge_group_triggers.py` does
not refuse its pool label. `tests/test_go_tests_pool_copy.py` is the same
guard for the Go jobs' copies.
"""

import pathlib
import unittest

import yaml

_WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
_COPY = _WORKFLOWS / "bench-tests-pool.yml"
_HOSTED = _WORKFLOWS / "python-tests.yml"
_COPY_JOB = "bench-pool"
_HOSTED_JOB = "bench-tests"
#: The job that already runs on the pool, whose toolcache steps the copy takes.
_POOL_JOB = "test-shard"
_POOL_LABEL = "kube-agents-ubuntu-latest"
_HOSTED_LABELS = ("ubuntu-latest", "ubuntu-24.04")
_COPY_NAME_SUFFIX = " on the pool (not required)"
_REPOSITORY_GUARD = "github.repository == 'gke-labs/kube-agents'"
#: The copy's whole trigger: pull requests to main, and nothing that puts it
#: in the merge queue, on main's record, or under a manual run.
_COPY_TRIGGERS = {"pull_request": {"types": ["opened", "synchronize", "reopened"], "branches": ["main"]}}
#: The job keys in which the copy differs from its hosted job.
_JOB_KEYS_THE_COPY_SETS = ("name", "runs-on", "if", "steps")
#: The steps the copy adds, in order, and the step they sit directly before.
_POOL_STEPS = ("Key the pool's Python toolcache", "Restore the pool's Python toolcache")
_STEP_AFTER_THE_POOL_STEPS = "Set up Python"
#: Every other workflow key (env, permissions, concurrency, defaults, ...) is the hosted one.
_WORKFLOW_KEYS_THE_COPY_SETS = ("name", "on", True, "jobs")  # PyYAML reads the key `on` as True
#: The actions the copy may use. None saves a cache: `setup-python` saves one
#: only with a `cache` input, which the test below refuses.
_ACTIONS_THAT_WRITE_NO_CACHE = ("actions/checkout", "actions/cache/restore", "actions/setup-python")
_ACTION_THAT_CACHES_ON_INPUT = "actions/setup-python"
_CACHE_INPUTS = ("cache", "cache-dependency-path")


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _triggers(doc: dict) -> dict:
    # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
    return doc.get("on", doc.get(True))


def _action(step: dict) -> str:
    return str(step["uses"]).split("@")[0]


def _without(job: dict, keys: tuple[str, ...]) -> dict:
    return {key: value for key, value in job.items() if key not in keys}


class BenchTestsPoolCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.copy_doc = _doc(_COPY)
        self.hosted_doc = _doc(_HOSTED)
        self.copy = self.copy_doc["jobs"][_COPY_JOB]
        self.hosted = self.hosted_doc["jobs"][_HOSTED_JOB]

    def test_the_copy_runs_its_hosted_jobs_steps(self) -> None:
        steps = [step for step in self.copy["steps"] if step.get("name") not in _POOL_STEPS]
        self.assertEqual(steps, self.hosted["steps"])

    def test_the_steps_the_copy_adds_are_the_pool_jobs_toolcache_steps(self) -> None:
        pool_steps = {step.get("name"): step for step in self.hosted_doc["jobs"][_POOL_JOB]["steps"]}
        names = [step.get("name") for step in self.copy["steps"]]
        first = names.index(_POOL_STEPS[0])
        self.assertEqual(tuple(names[first : first + len(_POOL_STEPS) + 1]), (*_POOL_STEPS, _STEP_AFTER_THE_POOL_STEPS))
        for name in _POOL_STEPS:
            with self.subTest(step=name):
                self.assertEqual(names.count(name), 1)
                self.assertEqual(self.copy["steps"][names.index(name)], pool_steps[name])
                self.assertNotIn(name, [step.get("name") for step in self.hosted["steps"]])

    def test_the_copy_differs_from_its_hosted_job_in_name_runner_guard_and_steps_only(self) -> None:
        # A job-level `continue-on-error`, `container`, `needs`, `env` or bound
        # on the copy alone would make it a different job.
        self.assertEqual(_without(self.copy, _JOB_KEYS_THE_COPY_SETS), _without(self.hosted, _JOB_KEYS_THE_COPY_SETS))
        self.assertEqual(self.copy["runs-on"], _POOL_LABEL)
        self.assertIn(self.hosted["runs-on"], _HOSTED_LABELS)
        self.assertEqual(self.copy["if"], _REPOSITORY_GUARD)
        self.assertNotIn("if", self.hosted)
        self.assertTrue(self.copy["name"].endswith(_COPY_NAME_SUFFIX), self.copy["name"])
        self.assertNotEqual(self.copy["name"], self.hosted["name"])
        self.assertEqual(
            _without(self.copy_doc, _WORKFLOW_KEYS_THE_COPY_SETS), _without(self.hosted_doc, _WORKFLOW_KEYS_THE_COPY_SETS)
        )

    def test_no_step_of_the_copy_can_write_a_cache(self) -> None:
        for step in self.copy["steps"]:
            if "uses" not in step:
                continue
            with self.subTest(step=step.get("name")):
                self.assertIn(_action(step), _ACTIONS_THAT_WRITE_NO_CACHE)
                if _action(step) == _ACTION_THAT_CACHES_ON_INPUT:
                    for key in _CACHE_INPUTS:
                        self.assertNotIn(key, step.get("with", {}))

    def test_the_copy_is_the_only_job(self) -> None:
        self.assertEqual(list(self.copy_doc["jobs"]), [_COPY_JOB])

    def test_the_copy_has_no_change_filter_because_the_hosted_job_has_none(self) -> None:
        # The hosted workflow starts on every pull request and the job has no
        # filter step; a filter on either side alone is a different load.
        self.assertNotIn("paths", _triggers(self.hosted_doc)["pull_request"])
        self.assertNotIn("paths-ignore", _triggers(self.hosted_doc)["pull_request"])
        for job in (self.copy, self.hosted):
            self.assertFalse([step for step in job["steps"] if "paths-filter" in str(step.get("uses"))])

    def test_the_copy_runs_for_pull_requests_to_main_and_nothing_else(self) -> None:
        self.assertEqual(_triggers(self.copy_doc), _COPY_TRIGGERS)


if __name__ == "__main__":
    unittest.main()

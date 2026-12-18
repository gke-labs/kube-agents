"""Each pool copy of a Go test job runs its hosted job's steps.

`go-tests-pool.yml` copies the `test` job of three workflows onto the
self-hosted runner pool, to load the pool and to find what fails only there
before a job behind a required check moves. A copy that drifts measures a
different job: this holds every key of each copy's job to the hosted job's,
but for its name, its runner, the copy's own line in the change filter, and
the `setup-go` cache, which a copy turns off so that a pool job writes no
cache a required check restores. It also holds the triggers, so the copies
stay out of the merge queue and off main. The copy is in no required check's
workflow, so `tests/test_merge_group_triggers.py` does not refuse its pool
label.
"""

import pathlib
import unittest

import yaml

_WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
_COPY_FILE = "go-tests-pool.yml"
_COPY = _WORKFLOWS / _COPY_FILE
_HOSTED_JOB = "test"
#: The copy's job for each hosted workflow.
_COPIES = {
    "operator-pool": "k8s-operator-test.yml",
    "a2a-pool": "a2a-test.yml",
    "k8sapiproxy-pool": "k8sapiproxy-test.yml",
}
_POOL_LABEL = "kube-agents-ubuntu-latest"
_HOSTED_LABELS = ("ubuntu-latest", "ubuntu-24.04")
#: The copy's whole trigger: pull requests to main, and nothing that puts it
#: in the merge queue, on main's record, or under a manual run.
_COPY_TRIGGERS = {"pull_request": {"types": ["opened", "synchronize", "reopened"], "branches": ["main"]}}
#: The job keys in which a copy differs from its hosted job.
_JOB_KEYS_THE_COPY_SETS = ("name", "runs-on", "steps")
#: The step whose filter decides whether a job does its work.
_FILTER_STEP = "Detect changes"
#: The one path a copy adds to that filter, so a change to the copy runs it.
_COPY_FILTER_PATH = f".github/workflows/{_COPY_FILE}"
#: The action whose post step saves a cache on any event.
_ACTION_THAT_SAVES_A_CACHE = "actions/setup-go"
#: Its inputs that turn the cache on or key it; left out of the step comparison
#: and held by a test of their own.
_CACHE_INPUTS = ("cache", "cache-dependency-path")
#: The workflow keys a copy takes from each hosted workflow unchanged.
_WORKFLOW_KEYS_HELD = ("env", "permissions", "concurrency")


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _is_the_filter(step: dict) -> bool:
    return step.get("name") == _FILTER_STEP


def _filter(job: dict) -> dict:
    """The change filter as the action reads it: its YAML text, parsed."""
    (step,) = [step for step in job["steps"] if _is_the_filter(step)]
    return yaml.safe_load(step["with"]["filters"])


def _saves_a_cache(step: dict) -> bool:
    return str(step.get("uses")).startswith(_ACTION_THAT_SAVES_A_CACHE)


def _comparable(step: dict) -> dict:
    """The step without the two things a copy may change: the change filter's text and the setup-go cache."""
    if not (_is_the_filter(step) or _saves_a_cache(step)):
        return step
    inputs = dict(step["with"])
    for key in ("filters",) if _is_the_filter(step) else _CACHE_INPUTS:
        inputs.pop(key, None)
    return {**step, "with": inputs}


def _without(job: dict, keys: tuple[str, ...]) -> dict:
    return {key: value for key, value in job.items() if key not in keys}


class GoTestsPoolCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.copy = _doc(_COPY)

    def _pairs(self):
        for copy_job, hosted_file in _COPIES.items():
            yield copy_job, self.copy["jobs"][copy_job], _doc(_WORKFLOWS / hosted_file)

    def test_each_copy_runs_its_hosted_jobs_steps(self) -> None:
        for copy_job, copy, hosted in self._pairs():
            hosted_steps = hosted["jobs"][_HOSTED_JOB]["steps"]
            with self.subTest(job=copy_job):
                self.assertEqual(
                    [_comparable(step) for step in copy["steps"]],
                    [_comparable(step) for step in hosted_steps],
                )

    def test_each_copy_filters_on_the_hosted_paths_and_on_the_copy(self) -> None:
        for copy_job, copy, hosted in self._pairs():
            hosted_filter, copy_filter = _filter(hosted["jobs"][_HOSTED_JOB]), _filter(copy)
            with self.subTest(job=copy_job):
                self.assertEqual(list(copy_filter), list(hosted_filter))
                for key, hosted_paths in hosted_filter.items():
                    self.assertNotIn(_COPY_FILTER_PATH, hosted_paths)
                    self.assertEqual(copy_filter[key].count(_COPY_FILTER_PATH), 1)
                    self.assertEqual([path for path in copy_filter[key] if path != _COPY_FILTER_PATH], hosted_paths)

    def test_each_copy_differs_from_its_hosted_job_in_name_runner_and_steps_only(self) -> None:
        # A job-level `if`, `continue-on-error`, `container`, `needs` or bound
        # on a copy alone would make it a different job.
        for copy_job, copy, hosted in self._pairs():
            hosted_job = hosted["jobs"][_HOSTED_JOB]
            with self.subTest(job=copy_job):
                self.assertEqual(_without(copy, _JOB_KEYS_THE_COPY_SETS), _without(hosted_job, _JOB_KEYS_THE_COPY_SETS))
                self.assertEqual(copy["runs-on"], _POOL_LABEL)
                self.assertIn(hosted_job["runs-on"], _HOSTED_LABELS)
                self.assertNotEqual(copy["name"], hosted_job["name"])
                for key in _WORKFLOW_KEYS_HELD:
                    self.assertEqual(self.copy.get(key), hosted.get(key), key)

    def test_each_copy_turns_the_setup_go_cache_off(self) -> None:
        for copy_job, copy, _hosted in self._pairs():
            steps = [step for step in copy["steps"] if _saves_a_cache(step)]
            with self.subTest(job=copy_job):
                self.assertTrue(steps, "the copy has no setup-go step")
                for step in steps:
                    self.assertIs(step["with"].get("cache"), False)
                    self.assertNotIn("cache-dependency-path", step["with"])

    def test_the_copies_are_the_only_jobs(self) -> None:
        self.assertEqual(sorted(self.copy["jobs"]), sorted(_COPIES))

    def test_a_hosted_workflow_has_the_one_job_the_copy_takes(self) -> None:
        for hosted_file in _COPIES.values():
            with self.subTest(workflow=hosted_file):
                self.assertEqual(list(_doc(_WORKFLOWS / hosted_file)["jobs"]), [_HOSTED_JOB])

    def test_the_copies_run_for_pull_requests_to_main_and_nothing_else(self) -> None:
        # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
        self.assertEqual(self.copy.get("on", self.copy.get(True)), _COPY_TRIGGERS)


if __name__ == "__main__":
    unittest.main()

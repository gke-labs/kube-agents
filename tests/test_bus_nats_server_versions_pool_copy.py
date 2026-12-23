"""Each pool copy of a bus nats-server version job runs its hosted job's steps.

`bus-nats-server-versions-pool.yml` copies both jobs of
`bus-nats-server-versions.yml` onto the self-hosted runner pool: the job that
lists the versions and the matrix of test jobs it feeds, under the same job
ids, so `needs` and the expressions that read the list job's outputs are the
hosted ones. A copy that drifts measures a different job: this holds every key
of each copy's job to the hosted job's, but for its name, its runner, the
repository guard, the copy's own line in the change filter, and three steps
that cannot run on the pool as the hosted job writes them:

- `setup-go` caches, and a pool job writes no cache a hosted check restores;
- `actions/cache` saves the nats-server binary in its post step, for the same
  reason the copy only restores it, under the same key;
- the crane install uses `sudo`, and the pool's pods do not run as root.

Each of those differences is held to its exact form, so the hosted job
dropping `sudo` or its cache fails here until the copy drops the difference.
It also holds the triggers, so the copies stay out of the merge queue and off
main. The helpers are in `tests/_pool_copy.py`.
"""

import unittest

from tests import _pool_copy as pool_copy

_HOSTED_FILE = "bus-nats-server-versions.yml"
_COPY_FILE = "bus-nats-server-versions-pool.yml"
#: The copy keeps the hosted job ids, so `needs.versions.outputs.*` reads the same.
_JOBS = ("versions", "test")
#: The job whose steps carry the change filter.
_FILTER_JOB = "versions"
#: The job whose steps differ from the hosted job's beyond the filter.
_TEST_JOB = "test"
_COPY_FILTER_PATH = f".github/workflows/{_COPY_FILE}"
#: What every copy's name ends with, so a reader of a pull request's checks
#: does not take a red copy for a red required check.
_NAME_SUFFIX = " on the pool (not required)"
#: Every other workflow key (env, permissions, concurrency, defaults, ...) is the hosted one.
_WORKFLOW_KEYS_THE_COPY_SETS = ("name", "on", True, "jobs")  # PyYAML reads the key `on` as True
#: A fork has no pool: without the guard its copies would queue for a runner
#: that never comes.
_REPOSITORY_GUARD = "github.repository == 'gke-labs/kube-agents'"
#: The job keys in which a copy differs from its hosted job.
_JOB_KEYS_THE_COPY_SETS = ("name", "runs-on", "if", "steps")
#: The step that installs crane, and the lines of its script the copy replaces:
#: the hosted job installs into a root-owned directory already on PATH.
_CRANE_STEP = "Install crane"
_HOSTED_CRANE_INSTALL = 'sudo install -m 0755 "$RUNNER_TEMP/crane" /usr/local/bin/crane\ncrane version\n'
_COPY_CRANE_INSTALL = (
    'install -D -m 0755 "$RUNNER_TEMP/crane" "$RUNNER_TEMP/bin/crane"\n'
    'echo "$RUNNER_TEMP/bin" >> "$GITHUB_PATH"\n'
    '"$RUNNER_TEMP/bin/crane" version\n'
)
#: The action that restores a cache and saves it in its post step, and the one
#: that only restores, at the same commit.
_CACHE_ACTION = "actions/cache@"
_CACHE_RESTORE_ACTION = "actions/cache/restore@"
#: A command a pool pod cannot run.
_ROOT_COMMAND = "sudo "


def _as_the_copy_runs_it(step: dict) -> dict:
    """A hosted step with the copy's two rewrites applied: the cache action and the crane install."""
    step = dict(step)
    if str(step.get("uses")).startswith(_CACHE_ACTION):
        step["uses"] = step["uses"].replace(_CACHE_ACTION, _CACHE_RESTORE_ACTION, 1)
    if step.get("name") == _CRANE_STEP:
        step["run"] = step["run"].replace(_HOSTED_CRANE_INSTALL, _COPY_CRANE_INSTALL)
    return step


class BusNatsServerVersionsPoolCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.copy = pool_copy._doc(pool_copy._WORKFLOWS / _COPY_FILE)
        self.hosted = pool_copy._doc(pool_copy._WORKFLOWS / _HOSTED_FILE)

    def _pairs(self):
        for job in _JOBS:
            yield job, self.copy["jobs"][job], self.hosted["jobs"][job]

    def test_each_copy_runs_its_hosted_jobs_steps(self) -> None:
        for job, copy, hosted in self._pairs():
            with self.subTest(job=job):
                self.assertEqual(
                    [pool_copy._comparable(step) for step in copy["steps"]],
                    [pool_copy._comparable(_as_the_copy_runs_it(step)) for step in hosted["steps"]],
                )

    def test_the_hosted_job_still_has_each_step_the_copy_rewrites(self) -> None:
        # A rewrite that matches nothing leaves the comparison above passing
        # while the header of the copy describes a difference that is gone.
        steps = self.hosted["jobs"][_TEST_JOB]["steps"]
        (crane,) = [step for step in steps if step.get("name") == _CRANE_STEP]
        self.assertEqual(crane["run"].count(_HOSTED_CRANE_INSTALL), 1)
        self.assertEqual(len([step for step in steps if str(step.get("uses")).startswith(_CACHE_ACTION)]), 1)
        self.assertEqual(len([step for step in steps if pool_copy._saves_a_cache(step)]), 1)

    def test_the_copy_filters_on_the_hosted_paths_and_on_the_copy(self) -> None:
        hosted_filter = pool_copy._filter(self.hosted["jobs"][_FILTER_JOB])
        copy_filter = pool_copy._filter(self.copy["jobs"][_FILTER_JOB])
        self.assertEqual(list(copy_filter), list(hosted_filter))
        for key, hosted_paths in hosted_filter.items():
            self.assertNotIn(_COPY_FILTER_PATH, hosted_paths)
            self.assertEqual(copy_filter[key].count(_COPY_FILTER_PATH), 1)
            self.assertEqual([path for path in copy_filter[key] if path != _COPY_FILTER_PATH], hosted_paths)

    def test_each_copy_differs_from_its_hosted_job_in_name_runner_guard_and_steps_only(self) -> None:
        # `needs`, `strategy`, `env`, `outputs`, a bound or `continue-on-error`
        # on a copy alone would make it a different job.
        for job, copy, hosted in self._pairs():
            with self.subTest(job=job):
                self.assertEqual(
                    pool_copy._without(copy, _JOB_KEYS_THE_COPY_SETS),
                    pool_copy._without(hosted, _JOB_KEYS_THE_COPY_SETS),
                )
                self.assertEqual(copy["runs-on"], pool_copy._POOL_LABEL)
                self.assertIn(hosted["runs-on"], pool_copy._HOSTED_LABELS)
                self.assertEqual(copy["name"], hosted["name"] + _NAME_SUFFIX)
                self.assertEqual(copy["if"], _REPOSITORY_GUARD)
                self.assertNotIn("if", hosted)
        self.assertEqual(
            pool_copy._without(self.copy, _WORKFLOW_KEYS_THE_COPY_SETS),
            pool_copy._without(self.hosted, _WORKFLOW_KEYS_THE_COPY_SETS),
        )
        self.assertNotEqual(self.copy["name"], self.hosted["name"])

    def test_no_copy_writes_a_cache_or_asks_for_root(self) -> None:
        for job, copy, _hosted in self._pairs():
            for step in copy["steps"]:
                with self.subTest(job=job, step=step.get("name")):
                    self.assertFalse(str(step.get("uses")).startswith(_CACHE_ACTION))
                    self.assertNotIn(_ROOT_COMMAND, step.get("run", ""))
                    if pool_copy._saves_a_cache(step):
                        self.assertIs(step["with"].get("cache"), False)
                        self.assertNotIn("cache-dependency-path", step["with"])
        self.assertTrue([step for step in self.copy["jobs"][_TEST_JOB]["steps"] if pool_copy._saves_a_cache(step)])

    def test_the_copies_are_the_only_jobs_and_the_hosted_jobs_all_have_one(self) -> None:
        self.assertEqual(sorted(self.copy["jobs"]), sorted(_JOBS))
        self.assertEqual(sorted(self.hosted["jobs"]), sorted(_JOBS))

    def test_the_copies_run_for_pull_requests_to_main_and_nothing_else(self) -> None:
        # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
        self.assertEqual(self.copy.get("on", self.copy.get(True)), pool_copy._COPY_TRIGGERS)


if __name__ == "__main__":
    unittest.main()

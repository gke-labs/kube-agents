"""The pool copy of the Python shards runs the hosted shards' steps.

`python-tests-pool.yml` copies `python-tests.yml`'s `test-shard` job onto the
self-hosted runner pool to load the pool. A copy that drifts measures a
different job: this holds each step's action, inputs and command, the shard matrix and
the timeout to the hosted job's. The copy uploads no coverage, and it is in no
required check's workflow, so `tests/test_merge_group_triggers.py` does not
refuse its pool label.
"""

import pathlib
import unittest

import yaml

_WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
_HOSTED = _WORKFLOWS / "python-tests.yml"
_COPY = _WORKFLOWS / "python-tests-pool.yml"
_HOSTED_JOB = "test-shard"
_COPY_JOB = "test-shard-pool"
_POOL_LABEL = "kube-agents-ubuntu-latest"
#: The hosted step the copy leaves out: the join reads the hosted shards alone.
_HOSTED_ONLY_STEP = "Upload this shard's coverage"
#: Triggers that would put the copy in the merge queue or on main's record.
_TRIGGERS_THE_COPY_LEAVES_OUT = ("merge_group", "push")
#: Action inputs that turn a cache on. They are left out of the step comparison
#: and held by a test of their own: a pool job writes no cache that the
#: required check restores.
_CACHE_INPUTS = ("cache", "cache-dependency-path")
#: The actions that cache unless told not to; the copy sets `cache: false` on each.
_ACTIONS_THAT_CACHE_BY_DEFAULT = ("actions/setup-go",)


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _job(path: pathlib.Path, job_id: str) -> dict:
    return _doc(path)["jobs"][job_id]


def _inputs(step: dict) -> dict:
    return {key: value for key, value in (step.get("with") or {}).items() if key not in _CACHE_INPUTS}


def _what_runs(job: dict, *, drop: tuple[str, ...] = ()) -> list[tuple]:
    """Each step's name, action, inputs, command, directory, environment and conditions."""
    return [
        (
            step.get("name"),
            step.get("uses"),
            _inputs(step),
            step.get("run"),
            step.get("working-directory"),
            step.get("env"),
            step.get("if"),
            step.get("continue-on-error"),
        )
        for step in job["steps"]
        if step.get("name") not in drop
    ]


class PythonTestsPoolCopyTest(unittest.TestCase):
    def test_the_copy_runs_the_hosted_steps(self) -> None:
        self.assertEqual(
            _what_runs(_job(_COPY, _COPY_JOB)),
            _what_runs(_job(_HOSTED, _HOSTED_JOB), drop=(_HOSTED_ONLY_STEP,)),
        )

    def test_the_copy_runs_the_hosted_shards_under_the_hosted_bound(self) -> None:
        hosted, copy = _job(_HOSTED, _HOSTED_JOB), _job(_COPY, _COPY_JOB)
        self.assertEqual(copy["strategy"], hosted["strategy"])
        self.assertEqual(copy["timeout-minutes"], hosted["timeout-minutes"])
        self.assertEqual(copy["env"], hosted["env"])

    def test_the_copy_turns_every_cache_off(self) -> None:
        for step in _job(_COPY, _COPY_JOB)["steps"]:
            inputs = step.get("with") or {}
            with self.subTest(step=step.get("name")):
                self.assertNotIn("cache-dependency-path", inputs)
                if str(step.get("uses")).startswith(_ACTIONS_THAT_CACHE_BY_DEFAULT):
                    self.assertIs(inputs.get("cache"), False)
                else:
                    self.assertIn(inputs.get("cache"), (None, False))

    def test_the_copy_is_the_only_job_and_runs_on_the_pool(self) -> None:
        jobs = _doc(_COPY)["jobs"]
        self.assertEqual(list(jobs), [_COPY_JOB])
        self.assertEqual(jobs[_COPY_JOB]["runs-on"], _POOL_LABEL)

    def test_the_copy_stays_out_of_the_queue_and_off_main(self) -> None:
        doc = _doc(_COPY)
        # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
        triggers = doc.get("on", doc.get(True))
        for trigger in _TRIGGERS_THE_COPY_LEAVES_OUT:
            self.assertNotIn(trigger, triggers)


if __name__ == "__main__":
    unittest.main()

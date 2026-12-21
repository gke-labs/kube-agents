"""The pool copy of the CodeQL analysis runs its hosted job's steps and uploads nothing.

`codeql-pool.yml` copies two legs of `analyze` in `codeql.yml` onto the
self-hosted runner pool, to load the pool and to find what fails only there
before the job moves. A copy that drifts measures a different job: this holds
every key of the copy's job to the hosted job's, but for its name, its runner,
the legs it takes, and three things it changes on purpose. It turns the
`setup-go` cache off, so that a pool job writes no cache another check
restores. It sets `upload: never` on the analyze step, so that a commit keeps
one analysis per category and the repository's alerts come from the hosted
job alone. And it drops `security-events: write`, which only the upload
needs. It also holds the triggers, so the copy stays off main, the release
branches and the schedule. The copy is in no required check's workflow, so
`tests/test_merge_group_triggers.py` does not refuse its pool label.
"""

import pathlib
import unittest

import yaml

_WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
_COPY = _WORKFLOWS / "codeql-pool.yml"
_HOSTED = _WORKFLOWS / "codeql.yml"
_HOSTED_JOB = "analyze"
_COPY_JOB = "analyze-pool"
#: The legs of the hosted matrix the copy takes: the two longest analyses.
_COPIED_LANGUAGES = ("go", "python")
_POOL_LABEL = "kube-agents-ubuntu-latest"
_HOSTED_LABELS = ("ubuntu-latest", "ubuntu-24.04")
#: What every copy's job name ends with, so the check reads as not required.
_NAME_SUFFIX = " on the pool (not required)"
#: The copy's events and branches; its `paths` are the hosted workflow's.
_COPY_EVENT = "pull_request"
_COPY_TYPES = ["opened", "synchronize", "reopened"]
_COPY_BRANCHES = ["main"]
#: The job keys in which the copy differs from its hosted job.
_JOB_KEYS_THE_COPY_SETS = ("name", "runs-on", "steps", "strategy", "permissions")
#: The action whose post step saves a cache on any event.
_ACTION_THAT_SAVES_A_CACHE = "actions/setup-go"
#: Its inputs that turn the cache on or key it; left out of the step comparison
#: and held by a test of their own.
_CACHE_INPUTS = ("cache", "cache-dependency-path")
#: The action that uploads the analysis, the input that stops it, and the value.
_ACTION_THAT_UPLOADS = "github/codeql-action/analyze"
_UPLOAD_INPUT = "upload"
_NO_UPLOAD = "never"
#: Every action of the CodeQL repository; one that is not `init` or `analyze`
#: (`upload-sarif`) would upload under its own inputs.
_CODEQL_ACTIONS = "github/codeql-action/"
_CODEQL_ACTIONS_THE_COPY_RUNS = ("github/codeql-action/init", _ACTION_THAT_UPLOADS)
#: The scope the upload writes with. The copy holds it read-only, as the hosted
#: job does on a pull request from a fork: the action reads its feature flags
#: with it, and without it the copy would run another analysis than hosted.
_UPLOAD_PERMISSION = "security-events"
_READ_ONLY = "read"
_COPY_PERMISSIONS = {"contents": "read", _UPLOAD_PERMISSION: _READ_ONLY}
#: Every other workflow key (env, permissions, concurrency, defaults, ...) is the hosted one.
_WORKFLOW_KEYS_THE_COPY_SETS = ("name", "on", True, "jobs")  # PyYAML reads the key `on` as True


def _doc(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text())


def _triggers(doc: dict) -> dict:
    # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
    return doc.get("on", doc.get(True))


def _action(step: dict) -> str:
    return str(step.get("uses")).split("@")[0]


def _comparable(step: dict) -> dict:
    """The step without the inputs the copy may change: the setup-go cache and the upload."""
    dropped = {_ACTION_THAT_SAVES_A_CACHE: _CACHE_INPUTS, _ACTION_THAT_UPLOADS: (_UPLOAD_INPUT,)}.get(_action(step))
    if dropped is None:
        return step
    return {**step, "with": {key: value for key, value in step["with"].items() if key not in dropped}}


def _without(job: dict, keys: tuple[str, ...]) -> dict:
    return {key: value for key, value in job.items() if key not in keys}


class CodeqlPoolCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.copy_doc = _doc(_COPY)
        self.hosted_doc = _doc(_HOSTED)
        self.copy = self.copy_doc["jobs"][_COPY_JOB]
        self.hosted = self.hosted_doc["jobs"][_HOSTED_JOB]

    def test_the_copy_runs_the_hosted_jobs_steps(self) -> None:
        self.assertEqual(
            [_comparable(step) for step in self.copy["steps"]],
            [_comparable(step) for step in self.hosted["steps"]],
        )

    def test_the_copy_differs_from_the_hosted_job_in_the_keys_it_sets_only(self) -> None:
        # A job-level `continue-on-error`, `container`, `needs` or bound on the
        # copy alone, or a different `if`, would make it a different job.
        self.assertEqual(_without(self.copy, _JOB_KEYS_THE_COPY_SETS), _without(self.hosted, _JOB_KEYS_THE_COPY_SETS))
        self.assertEqual(self.copy["runs-on"], _POOL_LABEL)
        self.assertIn(self.hosted["runs-on"], _HOSTED_LABELS)
        self.assertEqual(self.copy["name"], self.hosted["name"] + _NAME_SUFFIX)
        self.assertEqual(
            _without(self.copy_doc, _WORKFLOW_KEYS_THE_COPY_SETS), _without(self.hosted_doc, _WORKFLOW_KEYS_THE_COPY_SETS)
        )

    def test_the_copy_takes_its_legs_from_the_hosted_matrix(self) -> None:
        hosted_legs = {leg["language"]: leg for leg in self.hosted["strategy"]["matrix"]["include"]}
        copy_strategy = self.copy["strategy"]
        self.assertEqual(
            copy_strategy,
            {**self.hosted["strategy"], "matrix": {"include": [hosted_legs[name] for name in _COPIED_LANGUAGES]}},
        )

    def test_the_copy_uploads_nothing(self) -> None:
        analyze = [step for step in self.copy["steps"] if _action(step) == _ACTION_THAT_UPLOADS]
        self.assertTrue(analyze, "the copy has no analyze step")
        for step in analyze:
            self.assertEqual(step["with"].get(_UPLOAD_INPUT), _NO_UPLOAD)
        for step in self.copy["steps"]:
            if _action(step).startswith(_CODEQL_ACTIONS):
                self.assertIn(_action(step), _CODEQL_ACTIONS_THE_COPY_RUNS)
        # The hosted job uploads by default; if it stops, the copy's input is
        # no longer the one difference and this test needs another look.
        for step in self.hosted["steps"]:
            self.assertNotIn(_UPLOAD_INPUT, step.get("with", {}))

    def test_the_copy_holds_no_permission_to_upload(self) -> None:
        self.assertEqual(self.copy["permissions"], _COPY_PERMISSIONS)
        self.assertEqual(self.copy["permissions"], {**self.hosted["permissions"], _UPLOAD_PERMISSION: _READ_ONLY})
        self.assertNotIn(_UPLOAD_PERMISSION, self.copy_doc["permissions"])

    def test_the_copy_turns_the_setup_go_cache_off(self) -> None:
        steps = [step for step in self.copy["steps"] if _action(step) == _ACTION_THAT_SAVES_A_CACHE]
        self.assertTrue(steps, "the copy has no setup-go step")
        for step in steps:
            self.assertIs(step["with"].get("cache"), False)
            self.assertNotIn("cache-dependency-path", step["with"])

    def test_the_copy_is_the_only_job(self) -> None:
        self.assertEqual(list(self.copy_doc["jobs"]), [_COPY_JOB])
        self.assertEqual(list(self.hosted_doc["jobs"]), [_HOSTED_JOB])

    def test_the_copy_runs_for_pull_requests_to_main_under_the_hosted_paths_and_nothing_else(self) -> None:
        hosted_paths = _triggers(self.hosted_doc)[_COPY_EVENT]["paths"]
        self.assertEqual(
            _triggers(self.copy_doc),
            {_COPY_EVENT: {"types": _COPY_TYPES, "branches": _COPY_BRANCHES, "paths": hosted_paths}},
        )


if __name__ == "__main__":
    unittest.main()

"""Every workflow behind a required check on `main` declares `merge_group`.

A GitHub merge queue runs the required checks on its own temporary branch and
waits for each one to report there. A required check whose workflow has no
`merge_group` trigger never reports, and the queue holds every group until the
status-check timeout. Nothing else notices the trigger going missing: a
workflow edited without it still runs on every pull request exactly as before.
This roster is the ten required contexts as of the Tide-to-merge-queue
migration (gke-labs/kube-agents#1363), less `cla/google`, which is an external
app's check run rather than a workflow, plus `Run A2A Module Tests`, which
became required on 2026-10-13, and `Run k8s-api-proxy Tests`, on 2026-10-28.
`conformance.yml` joined on 2026-12-11, and its `Security invariants` job became
a required context on 2026-12-15: the trigger had to be on `main` before the
ruleset asked for the check, or the queue stops (gke-labs/kube-agents#8715).
`merge-gate.yml` posts the two checks that stand in for Tide in the queue, and
is held to the same trigger. Every job in these workflows also sets its own
`timeout-minutes`, because the queue holds all merges behind a hung required
job.
"""

import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"

_MERGE_GROUP = "merge_group"
#: The self-hosted runner pool's label. The queue waits for every required
#: check, so a required check on a pool that is down holds every merge.
_POOL_LABEL = "kube-agents-ubuntu-latest"
#: The required-check jobs that run on the pool, each with the exact `runs-on`
#: it must carry: the pool label in this repository and a GitHub-hosted label
#: in a fork, which has no pool. A job on this roster with any other `runs-on`
#: is refused, and so is a pool job that is not on it. A pool that is down
#: holds every merge behind such a job; the rule's answer is to set the job's
#: `runs-on` to the hosted label alone, which this test accepts.
_UPSTREAM = "gke-labs/kube-agents"
_HOSTED_LABEL = "ubuntu-24.04"
_POOL_IN_UPSTREAM_ONLY = f"${{{{ github.repository == '{_UPSTREAM}' && '{_POOL_LABEL}' || '{_HOSTED_LABEL}' }}}}"
_REQUIRED_JOBS_ON_THE_POOL = {
    ("a2a-test.yml", "test"): _POOL_IN_UPSTREAM_ONLY,
    ("k8s-operator-test.yml", "test"): _POOL_IN_UPSTREAM_ONLY,
    ("k8sapiproxy-test.yml", "test"): _POOL_IN_UPSTREAM_ONLY,
    ("python-tests.yml", "test-shard"): _POOL_IN_UPSTREAM_ONLY,
}
#: How a workflow expression starts. A `runs-on` that is one takes its label
#: from somewhere this test does not read, a matrix for example.
_EXPRESSION_OPEN = "${{"
_REQUIRED_CHECK_WORKFLOWS = (
    "a2a-test.yml",
    "actionlint.yml",
    "conformance.yml",
    "docker-build.yml",
    "docs-check.yml",
    "k8s-operator-test.yml",
    "k8sapiproxy-test.yml",
    "prettier.yml",
    "python-tests.yml",
    "validate-pr-title.yml",
    "validate.yml",
)


def _on(path: pathlib.Path):
    doc = yaml.safe_load(path.read_text())
    # PyYAML reads an unquoted `on:` key as the boolean True (YAML 1.1).
    return doc.get("on", doc.get(True))


def _triggers(path: pathlib.Path) -> set[str]:
    on = _on(path)
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(item) for item in on}
    return {str(key) for key in on}


#: The queue's own gate checks. `main`-only, so the release-line test below does not apply.
_GATE_WORKFLOW = "merge-gate.yml"

_PULL_REQUEST = "pull_request"
_RELEASE_LINE_GLOB = "release/**"

#: Well under the 360-minute default. A queue that requires every check holds
#: all merges behind a hung job at its front, so each job carries its own bound.
_MAX_JOB_TIMEOUT_MINUTES = 60


def _timeout_problem(minutes) -> str | None:
    """Why `minutes` is not a usable `timeout-minutes`, or None when it is.

    PyYAML reads `true`, `yes` and `on` as booleans, and `bool` is a subclass of
    `int`, so a typo passes an `int` check alone.
    """
    if minutes is None:
        return "sets no timeout-minutes"
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        return f"sets timeout-minutes to {minutes!r}, not a number of minutes"
    if minutes <= 0:
        return f"sets timeout-minutes to {minutes}, which bounds nothing"
    if minutes > _MAX_JOB_TIMEOUT_MINUTES:
        return f"sets timeout-minutes to {minutes}, over {_MAX_JOB_TIMEOUT_MINUTES}"
    return None


def _pool_problem(job: dict) -> str | None:
    """Why `job` may run on the self-hosted pool, or None when it cannot.

    A `runs-on` that is an expression is refused whatever it resolves to: the
    label then comes from a matrix or an input, and the next edit to that can
    put the job on the pool with `runs-on` unchanged.
    """
    runs_on = str(job.get("runs-on"))
    if _POOL_LABEL in runs_on:
        return f"runs on {_POOL_LABEL}"
    if _EXPRESSION_OPEN in runs_on:
        return f"takes runs-on from the expression {runs_on}"
    if _POOL_LABEL in str(job.get("strategy")):
        return f"names {_POOL_LABEL} in its strategy"
    return None


class MergeGroupTriggerTest(unittest.TestCase):
    def test_required_check_workflows_run_on_merge_group(self) -> None:
        for name in _REQUIRED_CHECK_WORKFLOWS:
            with self.subTest(workflow=name):
                self.assertIn(_MERGE_GROUP, _triggers(_WORKFLOWS / name))

    def test_required_check_workflows_run_for_pull_requests_against_a_release_line(self) -> None:
        """A pull request against a `release/` branch must be able to earn the same contexts.

        Tide reads the target branch's protection, and protection that requires
        a context a workflow never posts holds the pull request forever. A
        workflow whose `pull_request` trigger is filtered to `main` never posts
        on such a pull request. A filter is allowed; one that omits the release
        branches is not.
        """
        for name in _REQUIRED_CHECK_WORKFLOWS:
            with self.subTest(workflow=name):
                on = _on(_WORKFLOWS / name)
                self.assertIn(_PULL_REQUEST, on, f"{name} does not run on pull_request")
                branches = (on[_PULL_REQUEST] or {}).get("branches")
                if branches is not None:
                    self.assertIn(_RELEASE_LINE_GLOB, branches, f"{name} filters pull_request to {branches}")

    def test_every_job_in_the_queue_sets_a_timeout(self) -> None:
        """A job with no `timeout-minutes` runs for 360 minutes when it hangs.

        In the queue a hung required job at the front holds every merge until it
        times out: `Run Python Unit Tests` hung for six hours twice on 2026-10-08.
        Each job's bound is about twice its longest successful job run in the 14
        days before it was set, capped at the ceiling below
        (gke-labs/kube-agents#1363).
        """
        for name in (*_REQUIRED_CHECK_WORKFLOWS, _GATE_WORKFLOW):
            jobs = yaml.safe_load((_WORKFLOWS / name).read_text())["jobs"]
            for job_id, job in jobs.items():
                with self.subTest(workflow=name, job=job_id):
                    self.assertIsNone(_timeout_problem(job.get("timeout-minutes")), f"{name} job {job_id}")

    def test_a_job_in_the_queue_runs_on_the_pool_only_from_the_roster(self) -> None:
        """`.agents/rules/github_actions.md`, "What may run on the self-hosted runner pool"."""
        for name in (*_REQUIRED_CHECK_WORKFLOWS, _GATE_WORKFLOW):
            jobs = yaml.safe_load((_WORKFLOWS / name).read_text())["jobs"]
            for job_id, job in jobs.items():
                with self.subTest(workflow=name, job=job_id):
                    expected = _REQUIRED_JOBS_ON_THE_POOL.get((name, job_id))
                    if expected is None:
                        self.assertIsNone(_pool_problem(job), f"{name} job {job_id}")
                    else:
                        # The hosted label alone is the outage state: one line of the
                        # workflow changes and this roster stays as it is.
                        self.assertIn(job.get("runs-on"), (expected, _HOSTED_LABEL), f"{name} job {job_id}")
                        self.assertNotIn(_POOL_LABEL, str(job.get("strategy")), f"{name} job {job_id}")

    def test_every_job_on_the_roster_exists(self) -> None:
        for name, job_id in _REQUIRED_JOBS_ON_THE_POOL:
            with self.subTest(workflow=name, job=job_id):
                self.assertIn(name, _REQUIRED_CHECK_WORKFLOWS)
                self.assertIn(job_id, yaml.safe_load((_WORKFLOWS / name).read_text())["jobs"])

    def test_a_pool_label_is_found_however_the_job_names_it(self) -> None:
        for runs_on in (_POOL_LABEL, [_POOL_LABEL], ["self-hosted", _POOL_LABEL], "${{ matrix.runner }}"):
            with self.subTest(runs_on=runs_on):
                self.assertIsNotNone(_pool_problem({"runs-on": runs_on}))
        with_matrix = {"runs-on": "ubuntu-latest", "strategy": {"matrix": {"runner": [_POOL_LABEL]}}}
        self.assertIsNotNone(_pool_problem(with_matrix))
        for runs_on in ("ubuntu-latest", "ubuntu-24.04", ["ubuntu-latest"]):
            with self.subTest(runs_on=runs_on):
                self.assertIsNone(_pool_problem({"runs-on": runs_on}))

    def test_a_timeout_that_bounds_nothing_is_refused(self) -> None:
        """A boolean (`true`, `yes`, `on`), zero or a negative number is not a bound."""
        for minutes in (None, True, False, 0, -5, "30", _MAX_JOB_TIMEOUT_MINUTES + 1):
            with self.subTest(minutes=minutes):
                self.assertIsNotNone(_timeout_problem(minutes))
        for minutes in (1, 30, _MAX_JOB_TIMEOUT_MINUTES):
            with self.subTest(minutes=minutes):
                self.assertIsNone(_timeout_problem(minutes))

    def test_the_gate_workflow_runs_on_merge_group_for_main(self) -> None:
        on = _on(_WORKFLOWS / _GATE_WORKFLOW)
        self.assertEqual((on[_MERGE_GROUP] or {}).get("branches"), ["main"])

    def test_merge_group_stays_on_main(self) -> None:
        """The merge queue is `main`'s; a release line merges through Tide alone."""
        for name in _REQUIRED_CHECK_WORKFLOWS:
            with self.subTest(workflow=name):
                on = _on(_WORKFLOWS / name)
                self.assertEqual((on[_MERGE_GROUP] or {}).get("branches"), ["main"])


if __name__ == "__main__":
    unittest.main()

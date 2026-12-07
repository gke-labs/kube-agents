"""release-publish.yml's job that attaches the validated list to the release it just published.

The list is report-only, so the job must never be able to stop, slow or redden a release: it
runs after the release exists, in its own job, bounded and `continue-on-error`, and the
relabel job does not wait on it. Its Google login must be the pinned one the file already
uses, followed by the login that makes the credential active (without it every read of the
lane's bucket runs on anonymous credentials).
"""

import pathlib
import re
import unittest

import yaml

_WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-publish.yml"
_JOB = "publish-validated-list"
_SCRIPT = "./scripts/release/write_validated_list.sh"
# The longest the job may run: the workflow's concurrency group is held until it ends.
_MAX_MINUTES = 10
_PINNED_ACTION_RE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d")


def _jobs():
    return yaml.safe_load(_WORKFLOW.read_text())["jobs"]


class PublishValidatedListJobTest(unittest.TestCase):
    def setUp(self):
        self.jobs = _jobs()
        self.job = self.jobs[_JOB]
        self.steps = self.job["steps"]

    def test_it_runs_only_after_a_release_was_published_by_the_canonical_repository(self):
        self.assertEqual(self.job["needs"], "publish-release")
        condition = " ".join(self.job["if"].split())
        for part in (
            "github.repository == 'gke-labs/kube-agents'",
            "github.ref == 'refs/heads/main'",
            "needs.publish-release.outputs.published == 'true'",
        ):
            self.assertIn(part, condition)

    def test_it_cannot_stop_or_redden_the_release_and_is_bounded(self):
        self.assertIs(self.job["continue-on-error"], True)
        self.assertLessEqual(self.job["timeout-minutes"], _MAX_MINUTES)

    def test_nothing_else_waits_on_it_and_the_publish_job_does_not_run_it(self):
        for name, job in self.jobs.items():
            if name == _JOB:
                continue
            needs = job.get("needs", [])
            self.assertNotIn(_JOB, [needs] if isinstance(needs, str) else needs, name)
        for step in self.jobs["publish-release"]["steps"]:
            self.assertNotIn("write_validated_list", step.get("run", ""))

    def test_the_steps_log_in_before_the_script_reads_the_bucket(self):
        uses = [s.get("uses", "").split("@")[0] for s in self.steps]
        self.assertEqual(uses[:3], ["actions/checkout", "google-github-actions/auth", ""])
        self.assertIn("gcloud auth login --cred-file=", self.steps[2]["run"])
        self.assertIn("GOOGLE_GHA_CREDS_PATH", self.steps[2]["run"])
        self.assertEqual(self.steps[3]["run"], _SCRIPT)
        self.assertEqual(len(self.steps), 4)

    def test_the_checkout_has_the_tags_the_script_counts(self):
        with_ = self.steps[0]["with"]
        self.assertEqual((with_["ref"], with_["fetch-tags"], with_["persist-credentials"]), ("refs/heads/main", True, False))

    def test_the_login_is_the_one_the_publish_job_already_uses(self):
        publish_auth = [s for s in self.jobs["publish-release"]["steps"] if str(s.get("uses", "")).startswith("google-github-actions/auth")]
        self.assertTrue(publish_auth)
        self.assertEqual(self.steps[1]["uses"], publish_auth[0]["uses"])
        for key in ("workload_identity_provider", "service_account"):
            self.assertEqual(self.steps[1]["with"][key], publish_auth[0]["with"][key])

    def test_the_script_step_gets_the_release_and_a_token_that_can_attach_to_it(self):
        env = self.steps[3]["env"]
        self.assertEqual(env["RELEASE_VERSION"], "${{ needs.publish-release.outputs.release_version }}")
        self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(self.job["permissions"], {"contents": "write", "id-token": "write"})

    def test_every_action_the_job_uses_is_pinned_to_a_commit_with_a_version_comment(self):
        raw = _WORKFLOW.read_text().split(f"  {_JOB}:", 1)[1]
        used = re.findall(r"uses: (\S+ # \S+)", raw)
        self.assertEqual(len(used), 2)
        for action in used:
            self.assertRegex(action, _PINNED_ACTION_RE)


if __name__ == "__main__":
    unittest.main()

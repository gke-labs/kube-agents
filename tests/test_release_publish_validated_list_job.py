"""release-publish.yml's steps that write the validated list into the release before it is created.

Releases here are immutable, so the list is written into DIST_DIR and attached by the publish
step at creation; an upload afterwards is refused. The list is report-only, so these steps must
never be able to stop, slow or redden a release: each is `continue-on-error` and bounded, they
run after the checksums are signed and before the release is created, and the login that reads
the lane's bucket is the pinned one the file already uses followed by the login that makes the
credential active (without it every read runs on anonymous credentials).
"""

import pathlib
import re
import unittest

import yaml

_WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-publish.yml"
_PUBLISH_JOB = "publish-release"
_AUTH_STEP = "Authenticate to Google Cloud (lane-log reader)"
_WRITE_STEP = "Write the Validated List"
_SIGN_STEP = "Sign Release Bundle Checksums & OpenVEX Document"
_CREATE_STEP = "Publish GitHub Release"
_SCRIPT = "./scripts/release/write_validated_list.sh"
# The longest one step may run; the workflow's concurrency group is held until the job ends.
_MAX_MINUTES = 10
_PINNED_ACTION_RE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d")


def _workflow():
    return yaml.safe_load(_WORKFLOW.read_text())["jobs"]


class ValidatedListStepsTest(unittest.TestCase):
    def setUp(self):
        self.jobs = _workflow()
        self.steps = self.jobs[_PUBLISH_JOB]["steps"]
        self.names = [s.get("name") for s in self.steps]
        self.auth = self.steps[self.names.index(_AUTH_STEP)]
        self.write = self.steps[self.names.index(_WRITE_STEP)]

    def test_the_list_is_written_after_signing_and_before_the_release_is_created(self):
        self.assertLess(self.names.index(_SIGN_STEP), self.names.index(_AUTH_STEP))
        self.assertLess(self.names.index(_AUTH_STEP), self.names.index(_WRITE_STEP))
        self.assertLess(self.names.index(_WRITE_STEP), self.names.index(_CREATE_STEP))

    def test_nothing_uploads_it_after_the_release_exists(self):
        # An immutable release refuses an upload, so no job or step may be left to attach it.
        self.assertNotIn("publish-validated-list", self.jobs)
        text = _WORKFLOW.read_text()
        self.assertNotIn("release upload", text)
        self.assertEqual(text.count("write_validated_list"), 1)

    def test_neither_step_can_stop_or_redden_the_release_and_both_are_bounded(self):
        for step in (self.auth, self.write):
            self.assertIs(step["continue-on-error"], True, step["name"])
            self.assertLessEqual(step["timeout-minutes"], _MAX_MINUTES, step["name"])

    def test_both_run_only_for_a_release_that_is_being_made(self):
        for step in (self.auth, self.write):
            self.assertIn("steps.verify-eligibility.outputs.skip_release != 'true'", step["if"], step["name"])

    def test_the_write_step_waits_for_a_login_that_worked_and_makes_it_the_active_account(self):
        self.assertIn("steps.lane-log-auth.outcome == 'success'", self.write["if"])
        self.assertEqual(self.auth["id"], "lane-log-auth")
        lines = self.write["run"].strip().splitlines()
        self.assertTrue(lines[0].startswith("gcloud auth login --cred-file="))
        self.assertIn("GOOGLE_GHA_CREDS_PATH", lines[0])
        self.assertEqual(lines[1], _SCRIPT)
        self.assertEqual(len(lines), 2)

    def test_the_script_gets_the_release_version_and_no_token(self):
        self.assertEqual(self.write["env"], {"RELEASE_VERSION": "${{ steps.calculate-version.outputs.release_version }}"})

    def test_the_login_is_the_one_the_publish_job_already_uses(self):
        registry = [
            s
            for s in self.steps
            if str(s.get("uses", "")).startswith("google-github-actions/auth") and s.get("name") != _AUTH_STEP
        ]
        self.assertTrue(registry)
        self.assertEqual(self.auth["uses"], registry[0]["uses"])
        for key in ("workload_identity_provider", "service_account"):
            self.assertEqual(self.auth["with"][key], registry[0]["with"][key])

    def test_the_login_action_is_pinned_to_a_commit_with_a_version_comment(self):
        raw = _WORKFLOW.read_text().split(f"- name: {_AUTH_STEP}", 1)[1].split("- name:", 1)[0]
        used = re.findall(r"uses: (\S+ # \S+)", raw)
        self.assertEqual(len(used), 1)
        self.assertRegex(used[0], _PINNED_ACTION_RE)


if __name__ == "__main__":
    unittest.main()
